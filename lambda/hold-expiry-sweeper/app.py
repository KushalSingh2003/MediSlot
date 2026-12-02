import os
import json
import logging
from datetime import datetime, timezone
from functools import lru_cache

import boto3
import pymysql
from boto3.dynamodb.conditions import Key

logger = logging.getLogger()
logger.setLevel(logging.INFO)

logger.info("Initializing MediSlot Hold Expiry Sweeper")

ssm = boto3.client("ssm")
sm = boto3.client("secretsmanager")

PREFIX = os.environ.get("SSM_PREFIX", "/medislot/dev").rstrip("/") + "/db"

ddb = boto3.resource("dynamodb")
events = boto3.client("events")

offers = ddb.Table(os.environ["HOLD_OFFERS_TABLE_NAME"])
waitlist = ddb.Table(os.environ["WAITLIST_TABLE_NAME"])
BUS = os.environ["EVENT_BUS_NAME"]

counters = ddb.Table(os.environ["WAITLIST_COUNTER_TABLE_NAME"])
patient_slots = ddb.Table(os.environ["PATIENT_SLOT_WAITLIST_TABLE_NAME"])

# Stop picking up new offers when less than this much Lambda time is left.
# Anything not processed stays ACTIVE/EXPIRING and is picked up on the next run.
MIN_REMAINING_MS = 30_000

REQUIRED_OFFER_FIELDS = ("offer_id", "slot_id", "joined_key", "patient_id", "waitlist_id")


@lru_cache(maxsize=1)
def db_config():
    """Fetch DB settings once per Lambda container (not once per offer)."""
    logger.info("Fetching database configuration from SSM/Secrets Manager (cold fetch)")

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

    config = {
        "host": param("endpoint"),
        "port": int(param("port")),
        "user": param("username"),
        "password": secret["password"],
        "database": param("name"),
    }

    logger.info(
        "Database configuration cached. Host=%s Port=%s Database=%s",
        config["host"],
        config["port"],
        config["database"]
    )
    return config


def db():
    logger.info("Connecting to RDS")

    connection = pymysql.connect(
        **db_config(),
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
        autocommit=False
    )

    logger.info("RDS connection established")
    return connection


def query_expired(offer_status, now):
    """Return all offers with the given status whose expires_at <= now."""
    logger.info("Querying expired offers. Status=%s Now=%s", offer_status, now)

    key_condition = (
        Key("status").eq(offer_status)
        & Key("expires_at").lte(now)
    )

    found = []

    response = offers.query(
        IndexName="status-expiry-index",
        KeyConditionExpression=key_condition
    )
    items = response.get("Items", [])
    found.extend(items)

    logger.info(
        "Initial query returned %d offers for status %s",
        len(items),
        offer_status
    )

    page = 1
    while response.get("LastEvaluatedKey"):
        page += 1
        logger.info("Fetching page %d of expired offers. Status=%s", page, offer_status)

        response = offers.query(
            IndexName="status-expiry-index",
            KeyConditionExpression=key_condition,
            ExclusiveStartKey=response["LastEvaluatedKey"]
        )
        items = response.get("Items", [])
        found.extend(items)

        logger.info(
            "Page %d returned %d offers. Status=%s",
            page,
            len(items),
            offer_status
        )

    return found


def ensure_full_offer(offer):
    """
    The GSI may not project every attribute. If any required field is missing,
    load the full item from the base table instead of crashing with KeyError.
    """
    missing = [f for f in REQUIRED_OFFER_FIELDS if f not in offer]

    if not missing:
        return offer

    offer_id = offer.get("offer_id")

    logger.warning(
        "Offer from index is missing fields %s. Loading full item. OfferId=%s",
        missing,
        offer_id
    )

    full = offers.get_item(
        Key={"offer_id": offer_id},
        ConsistentRead=True
    ).get("Item")

    if not full:
        raise RuntimeError(f"Offer {offer_id} not found in base table")

    still_missing = [f for f in REQUIRED_OFFER_FIELDS if f not in full]
    if still_missing:
        raise RuntimeError(
            f"Offer {offer_id} is missing required fields {still_missing}"
        )

    return full


def process_offer(offer, now):
    """Expire a single offer. Raises on failure; the caller isolates it."""

    offer = ensure_full_offer(offer)

    offer_id = offer["offer_id"]
    slot_id = offer["slot_id"]
    tag = f"[offer={offer_id}]"

    logger.info(
        "%s Processing expired offer. SlotId=%s Status=%s",
        tag,
        slot_id,
        offer.get("status")
    )

    # Claim ACTIVE offer for expiry processing
    if offer.get("status") == "ACTIVE":

        logger.info("%s Changing status ACTIVE -> EXPIRING", tag)

        try:
            offers.update_item(
                Key={"offer_id": offer_id},
                UpdateExpression="SET #s=:expiring",
                ConditionExpression="#s=:active AND expires_at<=:now",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":expiring": "EXPIRING",
                    ":active": "ACTIVE",
                    ":now": now
                }
            )

            logger.info("%s Marked EXPIRING", tag)

        except offers.meta.client.exceptions.ConditionalCheckFailedException:
            logger.info(
                "%s Already changed by another invocation. Skipping",
                tag
            )
            return False

    else:
        logger.info("%s Already EXPIRING (retry of earlier attempt). Resuming", tag)

    # Release RDS hold
    logger.info("%s Opening RDS connection to release hold", tag)

    connection = db()

    try:
        connection.begin()

        with connection.cursor() as cur:

            logger.info("%s Releasing ACTIVE hold in appointment_slot_holds", tag)

            cur.execute(
                """
                UPDATE appointment_slot_holds
                SET status='RELEASED'
                WHERE offer_id=%s AND status='ACTIVE'
                """,
                (offer_id,)
            )

            hold_rows = cur.rowcount

            logger.info("%s Hold release affected rows: %d", tag, hold_rows)

            if hold_rows == 1:

                logger.info("%s Decrementing held_count for slot %s", tag, slot_id)

                # MySQL evaluates SET assignments left to right, so by the time
                # CASE runs, held_count is already decremented. No extra "-1".
                cur.execute(
                    """
                    UPDATE appointment_slot
                    SET held_count=GREATEST(held_count-1,0),
                        status=CASE
                            WHEN booked_count+held_count<capacity
                            THEN 'AVAILABLE'
                            ELSE status
                        END,
                        version=version+1
                    WHERE slot_id=%s AND held_count>0
                    """,
                    (int(slot_id),)
                )

                logger.info(
                    "%s Slot held_count update affected rows: %d",
                    tag,
                    cur.rowcount
                )

                if cur.rowcount != 1:
                    raise RuntimeError(
                        "Hold ledger released but slot held_count "
                        "could not be decremented; reconcile required"
                    )

            else:
                logger.info(
                    "%s No ACTIVE RDS hold found. Skipping held_count decrement",
                    tag
                )

        connection.commit()

        logger.info("%s RDS transaction committed", tag)

    except Exception:
        connection.rollback()
        logger.exception("%s RDS hold release failed. Transaction rolled back", tag)
        raise

    finally:
        connection.close()
        logger.info("%s RDS connection closed", tag)

    # Update waitlist entry
    logger.info("%s Updating waitlist entry to OFFER_EXPIRED", tag)

    try:
        waitlist.update_item(
            Key={
                "slot_id": offer["slot_id"],
                "joined_key": offer["joined_key"]
            },
            UpdateExpression="SET #s=:expired, expired_at=:now",
            ConditionExpression="#s=:offered",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":expired": "OFFER_EXPIRED",
                ":offered": "OFFERED",
                ":now": now
            }
        )

        logger.info("%s Waitlist entry marked OFFER_EXPIRED", tag)

    except waitlist.meta.client.exceptions.ConditionalCheckFailedException:
        logger.warning("%s Waitlist entry already transitioned", tag)

    # Update patient counter and uniqueness index
    logger.info(
        "%s Starting DynamoDB counter/uniqueness cleanup. PatientId=%s SlotId=%s",
        tag,
        offer["patient_id"],
        slot_id
    )

    try:
        ddb.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": counters.table_name,
                        "Key": {
                            "patient_id": {
                                "S": str(offer["patient_id"])
                            }
                        },
                        "UpdateExpression": "SET active_count=active_count-:one",
                        "ConditionExpression": "active_count >= :one",
                        "ExpressionAttributeValues": {
                            ":one": {"N": "1"}
                        }
                    }
                },
                {
                    "Delete": {
                        "TableName": patient_slots.table_name,
                        "Key": {
                            "patient_slot_key": {
                                "S": str(offer["patient_id"]) + "#" + str(slot_id)
                            }
                        },
                        "ConditionExpression": "waitlist_id=:wid",
                        "ExpressionAttributeValues": {
                            ":wid": {"S": str(offer["waitlist_id"])}
                        }
                    }
                }
            ]
        )

        logger.info("%s Counter/uniqueness cleanup successful", tag)

    except ddb.meta.client.exceptions.TransactionCanceledException:
        logger.warning(
            "%s Counter/uniqueness cleanup already applied or needs reconciliation",
            tag
        )

    except Exception:
        logger.exception("%s Counter/uniqueness cleanup failed", tag)
        raise

    # Publish SlotSeatFreed event
    logger.info("%s Publishing SlotSeatFreed event", tag)

    publish_result = events.put_events(
        Entries=[
            {
                "EventBusName": BUS,
                "Source": "medislot.appointments",
                "DetailType": "SlotSeatFreed",
                "Detail": json.dumps({
                    "eventId": "hold-expired-" + offer_id,
                    # int() because DynamoDB returns Decimal, which json can't encode
                    "slotId": int(slot_id),
                    "reason": "WAITLIST_HOLD_EXPIRED"
                })
            }
        ]
    )

    logger.info(
        "%s EventBridge response. FailedEntryCount=%s Entries=%s",
        tag,
        publish_result.get("FailedEntryCount"),
        publish_result.get("Entries")
    )

    if publish_result.get("FailedEntryCount", 0):
        raise RuntimeError(
            f"Could not publish seat-freed event for expired offer {offer_id}"
        )

    logger.info("%s SlotSeatFreed event published", tag)

    # Mark offer expired
    logger.info("%s Updating final status to EXPIRED", tag)

    offers.update_item(
        Key={"offer_id": offer_id},
        UpdateExpression="SET #s=:expired, expired_at=:now",
        ConditionExpression="#s=:expiring",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":expired": "EXPIRED",
            ":expiring": "EXPIRING",
            ":now": now
        }
    )

    logger.info("%s Marked EXPIRED", tag)

    return True


def lambda_handler(event, context):

    logger.info(
        "Hold Expiry Sweeper started. RequestId=%s",
        context.aws_request_id
    )

    # NOTE: expires_at is compared as a string, so it must be stored in exactly
    # this format (isoformat with +00:00). A "Z" suffix would break the compare.
    now = datetime.now(timezone.utc).isoformat()

    logger.info("Current UTC time: %s", now)

    # Find expired ACTIVE and EXPIRING offers
    expired = []
    for offer_status in ("ACTIVE", "EXPIRING"):
        expired.extend(query_expired(offer_status, now))

    logger.info("Total expired offers found: %d", len(expired))

    count = 0
    skipped = 0
    failed_ids = []
    unprocessed = 0

    for index, offer in enumerate(expired):

        remaining_ms = context.get_remaining_time_in_millis()
        print(f"Remaining time: {remaining_ms}ms")
        # this check is to ensure that we don't run out of time and leave offers unprocessed. If the remaining time is less than the minimum required, we stop processing further offers and log a warning.
        if remaining_ms < MIN_REMAINING_MS:
            unprocessed = len(expired) - index
            logger.warning(
                "Low remaining time (%dms). Stopping early. Unprocessed=%d "
                "(they will be picked up on the next run)",
                remaining_ms,
                unprocessed
            )
            break

        offer_id = offer.get("offer_id")

        try:
            if process_offer(offer, now):
                count += 1
            else:
                skipped += 1

        except Exception:
            failed_ids.append(offer_id)
            logger.exception(
                "[offer=%s] Failed to expire offer. Continuing with next offer",
                offer_id
            )

    logger.info(
        "Hold Expiry Sweeper completed. Expired=%d Skipped=%d Failed=%d "
        "Unprocessed=%d TotalFound=%d",
        count,
        skipped,
        len(failed_ids),
        unprocessed,
        len(expired)
    )

    if failed_ids:
        logger.error("Failed offer ids: %s", failed_ids)
        # Raise after the loop so healthy offers are processed first,
        # while alarms/retries still fire.
        raise RuntimeError(
            f"{len(failed_ids)} offer(s) failed to expire: {failed_ids}"
        )

    return {
        "expiredOffers": count,
        "skipped": skipped,
        "unprocessed": unprocessed
    }