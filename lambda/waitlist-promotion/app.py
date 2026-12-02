import os
import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
# comment to avoid flake8 error for unused import
import boto3
import pymysql
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

logger.info("Initializing hold-expiry-sweeper")

ssm = boto3.client("ssm")
sm = boto3.client("secretsmanager")

PREFIX = os.environ.get("SSM_PREFIX", "/medislot/dev").rstrip("/") + "/db"

ddb = boto3.resource("dynamodb")
events = boto3.client("events")

waitlist = ddb.Table(os.environ["WAITLIST_TABLE_NAME"])
offers = ddb.Table(os.environ["HOLD_OFFERS_TABLE_NAME"])

BUS = os.environ["EVENT_BUS_NAME"]
HOLD_MINUTES = int(os.environ.get("HOLD_MINUTES", "15"))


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

            marker_id = "EVENT#" + event_id

            try:
                logger.info("Creating event processing marker: %s", marker_id)

                offers.put_item(
                    Item={
                        "offer_id": marker_id,
                        "status": "EVENT_PROCESSING",
                        "ttl": int(datetime.now(timezone.utc).timestamp()) + 86400
                    },
                    ConditionExpression="attribute_not_exists(offer_id)"
                )

                logger.info("Event processing marker created")

            except offers.meta.client.exceptions.ConditionalCheckFailedException:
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

                offers.update_item(
                    Key={"offer_id": marker_id},
                    UpdateExpression="SET #s=:done",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":done": "EVENT_PROCESSED"}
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
                        offers.delete_item(
                            Key={"offer_id": marker_id},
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
        KeyConditionExpression=boto3.dynamodb.conditions.Key(
            "slot_id"
        ).eq(slot_id),
        ConsistentRead=True
    )

    entries = response.get("Items", [])

    while response.get("LastEvaluatedKey"):
        response = waitlist.query(
            KeyConditionExpression=boto3.dynamodb.conditions.Key(
                "slot_id"
            ).eq(slot_id),
            ConsistentRead=True,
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

            try:
                logger.info("Updating waitlist entry to OFFERED")

                waitlist.update_item(
                    Key={
                        "slot_id": slot_id,
                        "joined_key": entry["joined_key"]
                    },
                    UpdateExpression="SET #s=:offered, offer_id=:oid, offered_at=:now",
                    ConditionExpression="#s=:waiting",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={
                        ":offered": "OFFERED",
                        ":waiting": "WAITING",
                        ":oid": offer_id,
                        ":now": now.isoformat()
                    }
                )

                logger.info("Waitlist entry updated successfully")

                logger.info("Creating hold offer in DynamoDB")

                offers.put_item(
                    Item={
                        "offer_id": offer_id,
                        "slot_id": slot_id,
                        "patient_id": str(entry["patient_id"]),
                        "waitlist_id": entry["waitlist_id"],
                        "joined_key": entry["joined_key"],
                        "status": "ACTIVE",
                        "created_at": now.isoformat(),
                        "expires_at": expires.isoformat(),
                        "ttl": int(expires.timestamp()),
                        "source_event_id": event_id
                    },
                    ConditionExpression="attribute_not_exists(offer_id)"
                )

                logger.info("DynamoDB offer created: %s", offer_id)

            except Exception:
                logger.exception("DynamoDB offer creation failed")

                try:
                    # if DynamoDB offer creation fails, we need to restore the waitlist entry back to WAITING and remove the hold from RDS
                    waitlist.update_item(
                        Key={
                            "slot_id": slot_id,
                            "joined_key": entry["joined_key"]
                        },
                        UpdateExpression="SET #s=:waiting REMOVE offer_id, offered_at",
                        ConditionExpression="#s=:offered",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={
                            ":waiting": "WAITING",
                            ":offered": "OFFERED"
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
                            "expiresAt": expires.isoformat()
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
