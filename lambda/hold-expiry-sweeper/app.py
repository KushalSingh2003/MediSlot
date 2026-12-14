import os
import json
import logging
from datetime import datetime, timezone
from functools import lru_cache
# --- IGNORE ---

import boto3
import pymysql
from boto3.dynamodb.conditions import Key
from lambda_metrics import emit_metrics, metric_datum, slot_utilisation_metric

logger = logging.getLogger()
logger.setLevel(logging.INFO)

logger.info("Initializing MediSlot Hold Expiry Sweeper")

ssm = boto3.client("ssm")
sm = boto3.client("secretsmanager")

PREFIX = os.environ.get("SSM_PREFIX", "/medislot/dev").rstrip("/") + "/db"

ddb = boto3.resource("dynamodb")
dynamodb_client = boto3.client("dynamodb")
events = boto3.client("events")

waitlist = ddb.Table(os.environ["WAITLIST_TABLE_NAME"])
BUS = os.environ["EVENT_BUS_NAME"]

# Stop picking up new offers when less than this much Lambda time is left.
# Anything not processed stays ACTIVE/EXPIRING and is picked up on the next run.
MIN_REMAINING_MS = 30_000

REQUIRED_OFFER_FIELDS = (
    "PK",
    "SK",
    "offer_id",
    "slot_id",
    "patient_id",
    "doctor_id",
    "status",
    "offer_status",
    "expires_at",
)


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
        Key("offer_status").eq(offer_status)
        & Key("expires_at").lte(now)
    )

    found = []

    response = waitlist.query(
        IndexName="offer-expiry-index",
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

        response = waitlist.query(
            IndexName="offer-expiry-index",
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
    Load the current waitlist entry strongly consistently because the expiry
    index is eventually consistent and may return an already-transitioned item.
    """
    missing_key = [field for field in ("PK", "SK") if field not in offer]
    if missing_key:
        raise RuntimeError(
            f"Offer index item is missing key fields {missing_key}"
        )

    full = waitlist.get_item(
        Key={"PK": offer["PK"], "SK": offer["SK"]},
        ConsistentRead=True
    ).get("Item")

    if not full:
        logger.info("Offer entry was already removed from the waitlist")
        return None

    if full.get("offer_id") != offer.get("offer_id"):
        logger.info("Offer entry changed after expiry-index query")
        return None

    still_missing = [f for f in REQUIRED_OFFER_FIELDS if f not in full]
    if still_missing:
        raise RuntimeError(
            f"Offer {full.get('offer_id')} is missing required fields "
            f"{still_missing}"
        )

    return full


def process_offer(offer, now):
    """Expire a single offer. Raises on failure; the caller isolates it."""

    offer = ensure_full_offer(offer)
    if not offer:
        return False

    offer_id = str(offer["offer_id"])
    slot_id = offer["slot_id"]
    tag = f"[offer={offer_id}]"

    logger.info(
        "%s Processing expired offer. SlotId=%s OfferStatus=%s",
        tag,
        slot_id,
        offer.get("offer_status")
    )

    # Claim the embedded offer so patient actions cannot start after expiry
    # processing has begun. EXPIRING entries are retried after partial failures.
    if offer.get("offer_status") == "ACTIVE":

        logger.info("%s Changing offer_status ACTIVE -> EXPIRING", tag)

        try:
            waitlist.update_item(
                Key={"PK": offer["PK"], "SK": offer["SK"]},
                UpdateExpression="SET #offer_status=:expiring",
                ConditionExpression=(
                    "#offer_status=:active AND expires_at<=:now "
                    "AND #status=:offered AND offer_id=:offer_id"
                ),
                ExpressionAttributeNames={
                    "#offer_status": "offer_status",
                    "#status": "status",
                },
                ExpressionAttributeValues={
                    ":expiring": "EXPIRING",
                    ":active": "ACTIVE",
                    ":now": now,
                    ":offered": "OFFERED",
                    ":offer_id": offer_id,
                },
            )

            logger.info("%s Marked offer EXPIRING", tag)

        except waitlist.meta.client.exceptions.ConditionalCheckFailedException:
            logger.info(
                "%s Already changed by another invocation. Skipping",
                tag
            )
            return False

    elif offer.get("offer_status") == "EXPIRING":
        logger.info("%s Already EXPIRING (retry of earlier attempt). Resuming", tag)
    else:
        logger.info(
            "%s Offer is no longer active or expiring. Skipping",
            tag
        )
        return False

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
        if hold_rows == 1:
            utilization = slot_utilisation_metric(connection, int(slot_id))
            if utilization:
                emit_metrics([utilization])

    except Exception:
        connection.rollback()
        logger.exception("%s RDS hold release failed. Transaction rolled back", tag)
        raise

    finally:
        connection.close()
        logger.info("%s RDS connection closed", tag)

    # Publish before deleting the entry. If cleanup fails, the EXPIRING item
    # remains retryable and the deterministic eventId lets promotion dedupe it.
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

    # Delete the terminal waitlist entry and decrement its patient counters
    # atomically. Terminal entries are not retained as history.
    logger.info(
        "%s Deleting waitlist entry and decrementing counters. PatientId=%s",
        tag,
        offer["patient_id"],
    )

    try:
        dynamodb_client.transact_write_items(
            TransactItems=[
                {
                    "Delete": {
                        "TableName": waitlist.table_name,
                        "Key": {
                            "PK": {"S": str(offer["PK"])},
                            "SK": {"S": str(offer["SK"])},
                        },
                        "ConditionExpression": (
                            "#status=:offered "
                            "AND #offer_status=:expiring "
                            "AND offer_id=:offer_id"
                        ),
                        "ExpressionAttributeNames": {
                            "#status": "status",
                            "#offer_status": "offer_status",
                        },
                        "ExpressionAttributeValues": {
                            ":offered": {"S": "OFFERED"},
                            ":expiring": {"S": "EXPIRING"},
                            ":offer_id": {"S": offer_id},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": waitlist.table_name,
                        "Key": {
                            "PK": {"S": str(offer["PK"])},
                            "SK": {"S": "META#WAITLIST_COUNTER"},
                        },
                        "UpdateExpression": (
                            "SET #total=#total-:one, "
                            "#by_doctor.#doctor=#by_doctor.#doctor-:one"
                        ),
                        "ConditionExpression": (
                            "#total>=:one AND #by_doctor.#doctor>=:one"
                        ),
                        "ExpressionAttributeNames": {
                            "#total": "total_active",
                            "#by_doctor": "active_by_doctor",
                            "#doctor": str(offer["doctor_id"]),
                        },
                        "ExpressionAttributeValues": {
                            ":one": {"N": "1"},
                        },
                    }
                },
            ]
        )

        logger.info("%s Waitlist entry and counters cleaned up", tag)

    except ddb.meta.client.exceptions.TransactionCanceledException as exc:
        current = waitlist.get_item(
            Key={"PK": offer["PK"], "SK": offer["SK"]},
            ConsistentRead=True,
        ).get("Item")

        if (
            not current
            or current.get("offer_id") != offer_id
            or current.get("offer_status") != "EXPIRING"
        ):
            logger.info(
                "%s Waitlist entry was already transitioned or removed",
                tag,
            )
            return False

        logger.exception(
            "%s Counter/delete transaction failed; entry remains retryable",
            tag,
        )
        raise RuntimeError(
            f"Could not clean up expired waitlist offer {offer_id}"
        ) from exc

    emit_metrics([metric_datum("OffersExpired")])
    return True


def lambda_handler(event, context):

    logger.info(
        "Hold Expiry Sweeper started. RequestId=%s",
        context.aws_request_id
    )

    now = (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )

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
        #checks how much execution time is left for the lambda function to run, if it is less than 30 seconds then we stop processing further offers and log a warning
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