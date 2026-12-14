import os
import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
# comment to avoid flake8 error for unused import
import boto3
import pymysql
from botocore.exceptions import ClientError
from lambda_metrics import emit_metrics, metric_datum, slot_utilisation_metric

logger = logging.getLogger()
logger.setLevel(logging.INFO)

logger.info("Initializing hold-expiry-sweeper")

ssm = boto3.client("ssm")
sm = boto3.client("secretsmanager")

PREFIX = os.environ.get("SSM_PREFIX", "/medislot/dev").rstrip("/") + "/db"

ddb = boto3.resource("dynamodb")
events = boto3.client("events")

waitlist = ddb.Table(os.environ["WAITLIST_TABLE_NAME"])
promotion_events = ddb.Table(os.environ["PROMOTION_EVENTS_TABLE_NAME"])

BUS = os.environ["EVENT_BUS_NAME"]
HOLD_MINUTES = int(os.environ.get("HOLD_MINUTES", "15"))
EVENT_MARKER_TTL_SECONDS = 30 * 24 * 60 * 60


def db():
    logger.info("Opening database connection")

    def param(k):
        logger.info("Fetching SSM parameter: %s", k)
        return ssm.get_parameter(
            Name=f"{PREFIX}/{k}",
            WithDecryption=True
        )["Parameter"]["Value"]

    secret = json.loads(
        sm.get_secret_value(
            SecretId=param("secret-arn")
        )["SecretString"]
    )

    connection = pymysql.connect(
        host=param("endpoint"),
        port=int(param("port")),
        user=param("username"),
        password=secret["password"],
        database=param("name"),
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
        autocommit=False
    )

    logger.info("Database connection established")
    return connection


def lambda_handler(event, context):
    records = event.get("Records", [])

    logger.info(
        "Hold expiry sweeper started. RequestId=%s Records=%d",
        context.aws_request_id,
        len(records)
    )

    processed = 0

    for record in records:
        message_id = record.get("messageId", "unknown")

        logger.info("Processing SQS message: %s", message_id)

        try:
            body = json.loads(record.get("body", "{}"))
            detail = body.get("detail", body)

            slot_id = str(
                detail.get("slotId")
                or detail.get("slot_id")
                or detail.get("old_slot_id")
                or ""
            )

            event_id = str(
                detail.get("eventId")
                or detail.get("event_id")
                or message_id
            )

            logger.info(
                "Extracted event details. SlotId=%s EventId=%s",
                slot_id,
                event_id
            )

            if not slot_id:
                logger.warning("Ignoring event without slot ID")
                continue

            marker_key = {"event_id": event_id}

            try:
                logger.info("Creating event processing marker: %s", event_id)

                marker_created_at = datetime.now(timezone.utc)
                promotion_events.put_item(
                    Item={
                        **marker_key,
                        "slot_id": slot_id,
                        "status": "EVENT_PROCESSING",
                        "created_at": marker_created_at.isoformat(
                            timespec="seconds"
                        ).replace("+00:00", "Z"),
                        "ttl": (
                            int(marker_created_at.timestamp())
                            + EVENT_MARKER_TTL_SECONDS
                        )
                    },
                    ConditionExpression="attribute_not_exists(event_id)"
                )

                logger.info("Event processing marker created")

            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != \
                        "ConditionalCheckFailedException":
                    raise

                logger.info("Duplicate event ignored: %s", event_id)
                continue

            try:
                logger.info("Starting promotion for slot: %s", slot_id)

                result = promote(slot_id, event_id)

                logger.info(
                    "Promotion completed. SlotId=%s Result=%s",
                    slot_id,
                    result
                )

                promotion_events.update_item(
                    Key=marker_key,
                    UpdateExpression="SET #s=:done",
                    ConditionExpression="#s=:processing",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={
                        ":done": "EVENT_PROCESSED",
                        ":processing": "EVENT_PROCESSING"
                    }
                )

                logger.info("Event marked as EVENT_PROCESSED: %s", event_id)
                processed += 1

            except Exception:
                logger.exception(
                    "Promotion failed. SlotId=%s EventId=%s",
                    slot_id,
                    event_id
                )

                if event_id:
                    try:
                        promotion_events.delete_item(
                            Key=marker_key,
                            ConditionExpression="#s=:processing",
                            ExpressionAttributeNames={"#s": "status"},
                            ExpressionAttributeValues={
                                ":processing": "EVENT_PROCESSING"
                            }
                        )
                        logger.info("Processing marker removed for retry")
                    except Exception:
                        logger.exception("Could not remove processing marker")

                raise

        except Exception:
            logger.exception("Failed processing SQS message: %s", message_id)
            raise

    logger.info(
        "Hold expiry sweeper finished. Processed=%d TotalRecords=%d",
        processed,
        len(records)
    )

    return {
        "statusCode": 200,
        "processed": processed
    }


def promote(slot_id, event_id):
    logger.info("Querying waitlist for slot: %s", slot_id)
    # get all the wailtist patients for that particular slot and then promote the first patient in the list to hold the slot capacity

    response = waitlist.query(
        IndexName="slot-join-index",
        KeyConditionExpression=boto3.dynamodb.conditions.Key(
            "GSI1PK"
        ).eq(f"SLOT#{slot_id}")
    )

    entries = response.get("Items", [])

    while response.get("LastEvaluatedKey"):
        response = waitlist.query(
            IndexName="slot-join-index",
            KeyConditionExpression=boto3.dynamodb.conditions.Key(
                "GSI1PK"
            ).eq(f"SLOT#{slot_id}"),
            ExclusiveStartKey=response["LastEvaluatedKey"]
        )
        entries += response.get("Items", [])

    logger.info(
        "Waitlist query completed. SlotId=%s EntriesFound=%d",
        slot_id,
        len(entries)
    )

    for entry in entries:
        if entry.get("status") != "WAITING":
            logger.info(
                "Skipping waitlist entry. Status=%s",
                entry.get("status")
            )
            continue

        now = datetime.now(timezone.utc)
        expires = now + timedelta(minutes=HOLD_MINUTES)
        offer_id = uuid.uuid4().hex
        offered_at = now.isoformat(
            timespec="microseconds"
        ).replace("+00:00", "Z")
        expires_at = expires.isoformat(
            timespec="microseconds"
        ).replace("+00:00", "Z")

        logger.info(
            "Eligible patient found. SlotId=%s OfferId=%s",
            slot_id,
            offer_id
        )

        connection = db()

        try:
            logger.info("Starting RDS transaction")
            connection.begin()

            with connection.cursor() as cur:
                logger.info("Attempting to reserve slot capacity")
                # reserving the 

                cur.execute(
                    """
                    UPDATE appointment_slot
                    SET held_count=held_count+1,
                        status=CASE
                            WHEN booked_count+held_count+1>=capacity
                            THEN 'FULL'
                            ELSE 'AVAILABLE'
                        END,
                        version=version+1
                    WHERE slot_id=%s
                      AND status IN ('AVAILABLE','FULL')
                      AND booked_count+held_count<capacity
                    """,
                    (int(slot_id),)
                )

                logger.info(
                    "Slot reservation update affected rows: %d",
                    cur.rowcount
                )

                if cur.rowcount != 1:
                    connection.rollback()
                    logger.warning(
                        "No capacity available for slot: %s",
                        slot_id
                    )
                    return False

                logger.info("Inserting appointment slot hold")

                cur.execute(
                    """
                    INSERT INTO appointment_slot_holds
                    (offer_id,slot_id,patient_id,status,expires_at)
                    VALUES (%s,%s,%s,'ACTIVE',%s)
                    """,
                    (
                        offer_id,
                        int(slot_id),
                        str(entry["patient_id"]),
                        expires.replace(tzinfo=None)
                    )
                )

            connection.commit()
            logger.info("RDS hold committed. OfferId=%s", offer_id)
            utilization = slot_utilisation_metric(connection, int(slot_id))
            if utilization:
                emit_metrics([utilization])

            try:
                logger.info("Updating waitlist entry to OFFERED")

                waitlist.update_item(
                    Key={
                        "PK": entry["PK"],
                        "SK": entry["SK"]
                    },
                    UpdateExpression=(
                        "SET #status=:offered, offer_id=:offer_id, "
                        "offered_at=:now, offer_status=:active, "
                        "expires_at=:expires, source_event_id=:event_id"
                    ),
                    ConditionExpression="#status=:waiting",
                    ExpressionAttributeNames={
                        "#status": "status"
                    },
                    ExpressionAttributeValues={
                        ":offered": "OFFERED",
                        ":waiting": "WAITING",
                        ":offer_id": offer_id,
                        ":now": offered_at,
                        ":active": "ACTIVE",
                        ":expires": expires_at,
                        ":event_id": event_id
                    }
                )

                logger.info("Waitlist entry updated successfully")

            except Exception:
                logger.exception("Could not update waitlist entry to OFFERED")

                try:
                    current_entry = waitlist.get_item(
                        Key={
                            "PK": entry["PK"],
                            "SK": entry["SK"]
                        },
                        ConsistentRead=True
                    ).get("Item")

                    if (
                        current_entry
                        and current_entry.get("offer_id") == offer_id
                        and current_entry.get("offer_status") == "ACTIVE"
                    ):
                        waitlist.update_item(
                            Key={
                                "PK": entry["PK"],
                                "SK": entry["SK"]
                            },
                            UpdateExpression=(
                                "SET #status=:waiting "
                                "REMOVE offer_id, offered_at, offer_status, "
                                "expires_at, source_event_id"
                            ),
                            ConditionExpression=(
                                "#status=:offered AND "
                                "offer_id=:offer_id AND "
                                "offer_status=:active"
                            ),
                            ExpressionAttributeNames={
                                "#status": "status"
                            },
                            ExpressionAttributeValues={
                                ":waiting": "WAITING",
                                ":offered": "OFFERED",
                                ":offer_id": offer_id,
                                ":active": "ACTIVE"
                            }
                        )
                        logger.info("Waitlist entry restored to WAITING")

                except Exception:
                    logger.exception("Could not restore waitlist entry")

                connection.begin()

                with connection.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE appointment_slot_holds
                        SET status='RELEASED'
                        WHERE offer_id=%s AND status='ACTIVE'
                        """,
                        (offer_id,)
                    )

                    if cur.rowcount == 1:
                        cur.execute(
                            """
                            UPDATE appointment_slot
                            SET held_count=GREATEST(held_count-1,0),
                                version=version+1
                            WHERE slot_id=%s
                            """,
                            (int(slot_id),)
                        )

                connection.commit()
                logger.info("RDS hold compensation completed")
                utilization = slot_utilisation_metric(
                    connection,
                    int(slot_id),
                )
                if utilization:
                    emit_metrics([utilization])
                continue

            logger.info("Publishing WaitlistOfferCreated to EventBridge")

            event_response = events.put_events(
                Entries=[
                    {
                        "EventBusName": BUS,
                        "Source": "medislot.waitlist",
                        "DetailType": "WaitlistOfferCreated",
                        "Detail": json.dumps({
                            "offerId": offer_id,
                            "slotId": slot_id,
                            "patientId": str(entry["patient_id"]),
                            "waitlistId": entry["waitlist_id"],
                            "expiresAt": expires_at
                        })
                    }
                ]
            )

            logger.info(
                "EventBridge response: FailedEntryCount=%s Entries=%s",
                event_response.get("FailedEntryCount"),
                event_response.get("Entries")
            )

            if event_response.get("FailedEntryCount", 0) > 0:
                raise RuntimeError("EventBridge failed to publish WaitlistOfferCreated")

            logger.info(
                "Created offer successfully. OfferId=%s SlotId=%s",
                offer_id,
                slot_id
            )

            emit_metrics([metric_datum("WaitlistPromotions")])
            return True

        except Exception:
            connection.rollback()
            logger.exception("Promotion transaction failed for slot: %s", slot_id)
            raise

        finally:
            connection.close()
            logger.info("Database connection closed")

    logger.info("No eligible WAITING entries found for slot: %s", slot_id)
    return False
