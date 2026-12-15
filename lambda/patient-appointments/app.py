import hashlib
import json
import logging
import os
import random
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

import boto3
import pymysql
from botocore.exceptions import BotoCoreError, ClientError
from pymysql.cursors import DictCursor
from boto3.dynamodb.conditions import Key
from lambda_metrics import emit_metrics, metric_datum, slot_utilisation_metric


logger = logging.getLogger()
logger.setLevel(logging.INFO)

ENV = os.environ.get("ENV", "dev")
SSM_PREFIX = os.environ["SSM_PREFIX"].rstrip("/")
TIMEZONE = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))

IDEMPOTENCY_TABLE_NAME = os.environ["IDEMPOTENCY_TABLE_NAME"]
EVENT_BUS_NAME = os.environ["EVENT_BUS_NAME"]
WAITLIST_TABLE_NAME = os.environ["WAITLIST_TABLE_NAME"]



IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
BOOKING_MAX_ATTEMPTS = 4
OUTBOX_BATCH_SIZE = 10


ssm = boto3.client("ssm")
secretsmanager = boto3.client("secretsmanager")
dynamodb = boto3.resource("dynamodb")
events = boto3.client("events")
cloudwatch = boto3.client("cloudwatch")
dynamodb_client = boto3.client("dynamodb")

idempotency_table = dynamodb.Table(IDEMPOTENCY_TABLE_NAME)
waitlist_table = dynamodb.Table(WAITLIST_TABLE_NAME)



class ApiError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class WaitlistOfferAppointmentLimitReached(Exception):
    pass


class SlotFullError(ApiError):
    def __init__(self, slot_id):
        super().__init__(409, "This slot is full")
        self.slot_id = slot_id


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(body, default=str),
    }


def short_key(key):
    return f"{key[:8]}..." if key else None


def get_parameter(name):
    result = ssm.get_parameter(
        Name=f"{SSM_PREFIX}/{name}",
        WithDecryption=True,
    )
    return result["Parameter"]["Value"]
MAX_BOOKED_APPOINTMENTS_PER_DOCTOR = int(
    get_parameter("appointments/max-booked-per-doctor")
)
MAX_ACTIVE_WAITLISTS = int(
    get_parameter("waitlist/max-active-per-patient")
)
MAX_ACTIVE_WAITLISTS_PER_DOCTOR = int(
    get_parameter("waitlist/max-active-per-doctor")
)


def get_connection():
    logger.info("Opening database connection.")

    secret_arn = get_parameter("db/secret-arn")
    secret_response = secretsmanager.get_secret_value(SecretId=secret_arn)
    secret_value = secret_response.get("SecretString")

    if not secret_value:
        raise RuntimeError("Database secret is empty")

    try:
        secret = json.loads(secret_value)
        password = secret["password"]
    except (json.JSONDecodeError, KeyError):
        password = secret_value

    connection = pymysql.connect(
        host=get_parameter("db/endpoint"),
        port=int(get_parameter("db/port")),
        user=get_parameter("db/username"),
        password=password,
        database=get_parameter("db/name"),
        charset="utf8mb4",
        cursorclass=DictCursor,
        connect_timeout=10,
        read_timeout=30,
        write_timeout=30,
        autocommit=False,
    )

    logger.info("Database connection established.")
    return connection


def get_method(event):
    method = event.get("httpMethod")
    if not method:
        method = (
            (event.get("requestContext") or {})
            .get("http", {})
            .get("method")
        )
    return method.upper() if isinstance(method, str) else None


def get_patient_id(event):
    authorizer = (
        (event.get("requestContext") or {})
        .get("authorizer", {})
    )
    patient_id = authorizer.get("userId")
    role = authorizer.get("role")

    if not patient_id or str(role).lower() != "patient":
        logger.warning("Patient access denied. user_id=%s role=%s", patient_id, role)
        raise ApiError(403, "Patient access is required")

    return str(patient_id)


def get_header(event, header_name):
    headers = event.get("headers") or {}
    for key, value in headers.items():
        if key.lower() == header_name.lower():
            return value
    return None


def parse_json_body(event):
    raw_body = event.get("body")
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise ApiError(400, "A JSON request body is required")

    try:
        body = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise ApiError(400, "Request body must be valid JSON") from exc

    if not isinstance(body, dict):
        raise ApiError(400, "Request body must be a JSON object")

    return body


def parse_slot_id(event):
    body = parse_json_body(event)
    slot_id = body.get("slot_id")

    if isinstance(slot_id, bool):
        raise ApiError(400, "slot_id must be a positive integer")

    try:
        slot_id = int(slot_id)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "slot_id must be a positive integer") from exc

    if slot_id <= 0:
        raise ApiError(400, "slot_id must be a positive integer")

    return slot_id


def validate_idempotency_key(event):
    key = get_header(event, "Idempotency-Key")

    if not isinstance(key, str) or not key.strip():
        raise ApiError(400, "Idempotency-Key header is required")

    key = key.strip()
    if len(key) > 128:
        raise ApiError(400, "Idempotency-Key must be 128 characters or fewer")

    return key


def request_fingerprint(slot_id):
    canonical = json.dumps(
        {"slot_id": slot_id},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()






def complete_idempotency(key, status_code, body):
    try:
        idempotency_table.update_item(
            Key={"idem_key": key},
            UpdateExpression=(
                "SET #status = :completed, "
                "response_status = :response_status, "
                "response_body = :response_body, "
                "updated_at = :updated_at"
            ),
            ConditionExpression="#status IN (:in_progress, :retryable)",
            ExpressionAttributeNames={
                "#status": "status"
            },
            ExpressionAttributeValues={
                ":completed": "COMPLETED",
                ":in_progress": "IN_PROGRESS",
                ":retryable": "RETRYABLE",
                ":response_status": status_code,
                ":response_body": json.dumps(body, default=str),
                ":updated_at": int(time.time())
            }
        )

        logger.info(
            "Idempotency completed. key=%s response_status=%s",
            short_key(key),
            status_code
        )

    except ClientError as exc:
        error_code = exc.response["Error"]["Code"]

        if error_code == "ConditionalCheckFailedException":
            existing = idempotency_table.get_item(
                Key={"idem_key": key},
                ConsistentRead=True
            ).get("Item")

            # Another execution may already have completed this request.
            if existing and existing.get("status") == "COMPLETED":
                logger.info(
                    "Idempotency was already completed. key=%s",
                    short_key(key)
                )
                return

        logger.exception(
            "Could not complete idempotency record. key=%s",
            short_key(key)
        )
        raise

    except BotoCoreError:
        logger.exception(
            "DynamoDB error while completing idempotency. key=%s",
            short_key(key)
        )
        raise



def mark_idempotency_retryable(key):
    try:
        idempotency_table.update_item(
            Key={"idem_key": key},
            UpdateExpression="SET #status = :retryable, updated_at = :now",
            ConditionExpression="#status = :in_progress",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":retryable": "RETRYABLE",
                ":in_progress": "IN_PROGRESS",
                ":now": int(time.time()),
            },
        )
        logger.warning("Idempotency key marked retryable. key=%s", short_key(key))
    except (BotoCoreError, ClientError):
        logger.exception("Could not mark idempotency key retryable")


def claim_idempotency(key, patient_id, fingerprint):
    now = int(time.time())
    item = {
        "idem_key": key,
        "patient_id": patient_id,
        "request_hash": fingerprint,
        "status": "IN_PROGRESS",
        "created_at": now,
        "updated_at": now,
        "ttl": now + IDEMPOTENCY_TTL_SECONDS,
    }

    try:
        idempotency_table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(idem_key) OR #ttl <= :now", # putting a new item if it doesn't exist or if the existing item has expired
            ExpressionAttributeNames={"#ttl": "ttl"}, # these are the attribute names that we are using in the condition expression, since ttl is a reserved word in dynamodb, we need to use an expression attribute name for it
            ExpressionAttributeValues={":now": now},
        )
        logger.info("Idempotency key claimed. key=%s", short_key(key))
        return "CLAIMED", None # none becuase there was no existing item, we just claimed it

    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise

    existing = idempotency_table.get_item(
        Key={"idem_key": key},
        ConsistentRead=True,
    ).get("Item")

    if not existing:
        logger.warning("Idempotency item expired between check and read; retrying claim. key=%s", short_key(key))
        return claim_idempotency(key, patient_id, fingerprint)

    if (
        existing.get("patient_id") != patient_id
        or existing.get("request_hash") != fingerprint
    ):
        logger.warning("Idempotency key reuse mismatch. key=%s patient_id=%s", short_key(key), patient_id)
        raise ApiError(
            409,
            "Idempotency-Key was already used for a different request",
        )

    if existing.get("status") == "COMPLETED":
        logger.info("Idempotency replay of completed request. key=%s", short_key(key))
        return "COMPLETED", existing

    if existing.get("status") == "RETRYABLE":
        try:
            idempotency_table.update_item(
                Key={"idem_key": key},
                UpdateExpression=(
                    "SET #status = :in_progress, "
                    "updated_at = :now, #ttl = :ttl"
                ),
                ConditionExpression="#status = :retryable",
                ExpressionAttributeNames={
                    "#status": "status",
                    "#ttl": "ttl",
                },
                ExpressionAttributeValues={
                    ":in_progress": "IN_PROGRESS",
                    ":retryable": "RETRYABLE",
                    ":now": now,
                    ":ttl": now + IDEMPOTENCY_TTL_SECONDS,
                },
            )
            logger.info("Idempotency key re-claimed after earlier failure. key=%s", short_key(key))
            return "RECLAIMED", None
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    logger.info("Idempotency key already in progress. key=%s", short_key(key))
    return "IN_PROGRESS", existing


def replay_response(item):
    return response(
        int(item["response_status"]),
        json.loads(item["response_body"]),
    )


def get_existing_booking(connection, patient_id, idempotency_key):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                a.appointment_id,
                a.slot_id,
                a.status,
                a.amount,
                s.slot_date,
                s.start_time,
                s.end_time,
                s.doctor_id,
                d.name AS doctor_name,
                s.consultation_type_id
            FROM appointments a
            JOIN appointment_slot s
                ON s.slot_id = a.slot_id
            JOIN doctor d
                ON d.doctor_id = s.doctor_id
            WHERE a.patient_id = %s
            AND a.booking_reference = %s
            LIMIT 1
            
            """,
            (patient_id, idempotency_key),
        )
        return cursor.fetchone()


def appointment_body(row):
    return {
        "appointment_id": row["appointment_id"],
        "slot_id": row["slot_id"],
        "doctor_id": row.get("doctor_id"),
        "consultation_type_id": row.get("consultation_type_id"),
        "status": row["status"],
        "appointment_date": str(row.get("slot_date")),
        "start_time": str(row.get("start_time")),
        "end_time": str(row.get("end_time")),
        "amount": str(row["amount"]),
        "doctor_name": row.get("doctor_name"),
    }


def recover_idempotent_booking(connection, key, patient_id):
    existing = get_existing_booking(connection, patient_id, key)
    if not existing:
        return None

    body = appointment_body(existing)
    complete_idempotency(key, 201, body)
    logger.info("Recovered committed booking. key=%s appointment_id=%s", short_key(key), existing["appointment_id"])
    return response(201, body)

def recover_idempotent_waitlist(key, patient_id, slot_id):
    """
    Recover a waitlist registration when the idempotency
    record is still IN_PROGRESS.
    """

    entries = get_patient_waitlist_entries(patient_id)

    for entry in entries:
        if (
            str(entry.get("slot_id")) == str(slot_id)
            and entry.get("status", "WAITING") in ("WAITING", "OFFERED")
        ):
            body = {
                "message": "You are already on the waitlist for this slot",
                "waitlist_id": entry.get("waitlist_id"),
                "slot_id": slot_id,
                "status": entry.get("status", "WAITING")
            }

            complete_idempotency(key, 202, body)

            logger.info(
                "Recovered waitlist registration. "
                "patient_id=%s slot_id=%s waitlist_id=%s",
                patient_id,
                slot_id,
                entry.get("waitlist_id")
            )

            return response(202, body)

    return None


def insert_outbox_event(cursor, detail_type, detail):
    event_id = str(uuid.uuid4())
    detail = dict(detail)
    detail["eventId"] = event_id

    cursor.execute(
        """
        INSERT INTO event_outbox (
            event_id,
            source,
            detail_type,
            detail_json
        )
        VALUES (%s, %s, %s, %s)
        """,
        (
            event_id,
            "medislot.appointments",
            detail_type,
            json.dumps(detail, default=str),
        ),
    )
    logger.info("Outbox event queued. event_id=%s type=%s", event_id, detail_type)


def dispatch_outbox(connection):
    """
    Publish pending outbox events. Configure a scheduled EventBridge
    invocation of this same Lambda (for example, rate(1 minute)) so
    pending events are retried even when no API requests arrive.
    """
    connection.begin()

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT event_id, source, detail_type, detail_json
                FROM event_outbox
                WHERE published_at IS NULL
                ORDER BY created_at
                LIMIT %s
                FOR UPDATE SKIP LOCKED
                """,
                (OUTBOX_BATCH_SIZE,),
            )
            rows = cursor.fetchall()

            if not rows:
                connection.commit()
                return

            logger.info("Dispatching outbox events. count=%d", len(rows))
            published_count = 0
            failed_count = 0

            entries = []
            for row in rows:
                detail = row["detail_json"]
                if isinstance(detail, str):
                    detail = json.loads(detail)

                entries.append({
                    "EventBusName": EVENT_BUS_NAME,
                    "Source": row["source"],
                    "DetailType": row["detail_type"],
                    "Detail": json.dumps(detail, default=str),
                })

            result = events.put_events(Entries=entries)
            failed = result.get("Entries", [])

            for index, row in enumerate(rows):
                entry_result = failed[index] if index < len(failed) else {}
                if entry_result.get("ErrorCode"):
                    logger.error(
                        "Event delivery failed: event_id=%s code=%s",
                        row["event_id"],
                        entry_result.get("ErrorCode"),
                    )
                    failed_count += 1
                    continue

                cursor.execute(
                    """
                    UPDATE event_outbox
                    SET published_at = UTC_TIMESTAMP()
                    WHERE event_id = %s
                    """,
                    (row["event_id"],),
                )
                published_count += 1

        connection.commit()
        logger.info("Outbox dispatch finished. published=%d failed=%d", published_count, failed_count)

    except Exception:
        connection.rollback()
        logger.exception("Outbox dispatch failed; events remain pending")


def load_refund_policy():
    value = get_parameter("refunds/policy")
    try:
        policy = json.loads(value)
    except json.JSONDecodeError as exc:
        logger.error("Refund policy SSM parameter is not valid JSON")
        raise RuntimeError("Refund policy SSM parameter is invalid JSON") from exc

    logger.info("Refund policy loaded.")
    return policy


def patient_refund_percent(hours_before, policy):
    cancellation = policy["patient_cancellation"]
    thresholds = cancellation["refund_percentages"]

    if hours_before > Decimal(
        str(cancellation["full_refund_above_hours"])
    ):
        return int(thresholds["above_48_hours"]), "FULL"

    if hours_before >= Decimal(
        str(cancellation["refund_75_at_or_above_hours"])
    ):
        return int(thresholds["from_24_to_48_hours"]), "PARTIAL_75"

    if hours_before >= Decimal(
        str(cancellation["refund_50_at_or_above_hours"])
    ):
        return int(thresholds["from_6_to_under_24_hours"]), "PARTIAL_50"

    return int(thresholds["under_6_hours"]), "NONE"


def booking_response(connection, patient_id, key):
    existing = get_existing_booking(connection, patient_id, key)
    if not existing:
        raise RuntimeError("Committed appointment could not be loaded")
    return appointment_body(existing)
def get_patient_waitlist_entries(patient_id):
    entries = []
    last_key = None

    while True:
        params = {
            "KeyConditionExpression": (
                Key("PK").eq(f"PATIENT#{patient_id}")
                & Key("SK").begins_with("WAITLIST#")
            ),
            "ConsistentRead": True,
        }
        if last_key:
            params["ExclusiveStartKey"] = last_key

        result = waitlist_table.query(**params)
        entries.extend(result.get("Items", []))
        last_key = result.get("LastEvaluatedKey")

        if not last_key:
            return entries
def get_patient_offer_entry(patient_id, offer_id):
    for entry in get_patient_waitlist_entries(str(patient_id)):
        if entry.get("offer_id") == offer_id:
            return entry
    return None
def ensure_waitlist_counter(patient_id):
    counter_item = {
        "PK": f"PATIENT#{patient_id}",
        "SK": "META#WAITLIST_COUNTER",
        "entity": "WAITLIST_COUNTER",
        "total_active": 0,
        "active_by_doctor": {},
    }

    try:
        waitlist_table.put_item(
            Item=counter_item,
            ConditionExpression="attribute_not_exists(PK)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != \
                "ConditionalCheckFailedException":
            raise


def add_patient_to_waitlist(connection, patient_id, slot_id):
    patient_id = str(patient_id)
    slot_id = str(slot_id)

    try:
        connection.begin()

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT patient_id
                FROM patients
                WHERE patient_id = %s
                FOR UPDATE
                """,
                (patient_id,),
            )
            if not cursor.fetchone():
                raise ApiError(404, "Patient not found")

            cursor.execute(
                """
                SELECT appointment_id
                FROM appointments
                WHERE patient_id = %s
                  AND slot_id = %s
                  AND status = 'BOOKED'
                LIMIT 1
                """,
                (patient_id, slot_id),
            )
            if cursor.fetchone():
                raise ApiError(
                    409,
                    "You already have an appointment booked for this slot.",
                )

            cursor.execute(
                """
                SELECT doctor_id, status, capacity, booked_count, held_count
                FROM appointment_slot
                WHERE slot_id = %s
                FOR UPDATE
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()

            if not slot:
                raise ApiError(404, "Appointment slot not found")

            is_full = (
                slot["status"] == "FULL"
                or slot["booked_count"] + slot.get("held_count", 0)
                >= slot["capacity"]
            )
            if not is_full:
                if slot["status"] != "AVAILABLE":
                    raise ApiError(409, "This slot is currently unavailable")
                raise ApiError(
                    409,
                    "This slot is now available. Please retry booking.",
                )

        doctor_id = str(slot["doctor_id"])
        patient_pk = f"PATIENT#{patient_id}"
        entry_sk = f"WAITLIST#SLOT#{slot_id}"

        now = datetime.now(timezone.utc)
        joined_at = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
        waitlist_id = str(uuid.uuid4())

        # The counter item must contain an empty map before updating a doctor's
        # nested count. Concurrent initializers are safe due to the condition.
        ensure_waitlist_counter(patient_id)

        try:
            dynamodb_client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": WAITLIST_TABLE_NAME,
                            "Key": {
                                "PK": {"S": patient_pk},
                                "SK": {"S": "META#WAITLIST_COUNTER"},
                            },
                            "UpdateExpression": (
                                "SET #total = #total + :one, "
                                "#by_doctor.#doctor = "
                                "if_not_exists(#by_doctor.#doctor, :zero) + :one"
                            ),
                            "ConditionExpression": (
                                "#total < :max_total AND "
                                "(attribute_not_exists(#by_doctor.#doctor) "
                                "OR #by_doctor.#doctor < :max_doctor)"
                            ),
                            "ExpressionAttributeNames": {
                                "#total": "total_active",
                                "#by_doctor": "active_by_doctor",
                                "#doctor": doctor_id,
                            },
                            "ExpressionAttributeValues": {
                                ":one": {"N": "1"},
                                ":zero": {"N": "0"},
                                ":max_total": {
                                    "N": str(MAX_ACTIVE_WAITLISTS)
                                },
                                ":max_doctor": {
                                    "N": str(MAX_ACTIVE_WAITLISTS_PER_DOCTOR)
                                },
                            },
                        }
                    },
                    {
                        "Put": {
                            "TableName": WAITLIST_TABLE_NAME,
                            "Item": {
                                "PK": {"S": patient_pk},
                                "SK": {"S": entry_sk},
                                "entity": {"S": "WAITLIST_ENTRY"},
                                "patient_id": {"S": patient_id},
                                "slot_id": {"S": slot_id},
                                "doctor_id": {"S": doctor_id},
                                "waitlist_id": {"S": waitlist_id},
                                "status": {"S": "WAITING"},
                                "joined_at": {"S": joined_at},
                                "GSI1PK": {"S": f"SLOT#{slot_id}"},
                                "GSI1SK": {
                                    "S": f"{joined_at}#{waitlist_id}"
                                },
                            },
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    },
                ]
            )

        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != \
                    "TransactionCanceledException":
                raise

            existing = waitlist_table.get_item(
                Key={"PK": patient_pk, "SK": entry_sk},
                ConsistentRead=True,
            ).get("Item")

            if existing:
                raise ApiError(
                    409,
                    "You are already on the waitlist for this slot.",
                )

            counter = waitlist_table.get_item(
                Key={
                    "PK": patient_pk,
                    "SK": "META#WAITLIST_COUNTER",
                },
                ConsistentRead=True,
            ).get("Item", {})

            if int(counter.get("total_active", 0)) >= MAX_ACTIVE_WAITLISTS:
                raise ApiError(
                    409,
                    f"You can have at most {MAX_ACTIVE_WAITLISTS} active waitlists.",
                )

            doctor_counts = counter.get("active_by_doctor", {})
            if int(doctor_counts.get(doctor_id, 0)) >= \
                    MAX_ACTIVE_WAITLISTS_PER_DOCTOR:
                raise ApiError(
                    409,
                    "You have reached the active waitlist limit for this doctor.",
                )

            # A transaction can also cancel due to concurrent writes. Surface
            # unexpected cancellations rather than treating them as success.
            raise

        connection.commit()

    except Exception:
        connection.rollback()
        raise

    return {
        "waitlist_id": waitlist_id,
        "slot_id": slot_id,
        "status": "WAITING",
        "message": "The slot is full. You have been added to the waitlist",
    }






def book_appointment(connection, patient_id, slot_id, key):
    last_conflict = False

    for attempt in range(BOOKING_MAX_ATTEMPTS):
        connection.begin()
        logger.info("Booking attempt. patient_id=%s slot_id=%s attempt=%d/%d",
                    patient_id, slot_id, attempt + 1, BOOKING_MAX_ATTEMPTS)

        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT patient_id FROM patients WHERE patient_id = %s FOR UPDATE",
                    (patient_id,),
                )
                if cursor.fetchone() is None:
                    raise ApiError(404, "Patient not found")

            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT
                        s.slot_id,
                        s.doctor_id,
                        s.consultation_type_id,
                        s.slot_date,
                        s.start_time,
                        s.end_time,
                        s.capacity,
                        s.booked_count,
                        s.held_count,
                        s.version,
                        s.status,
                        dct.fee
                    FROM appointment_slot s
                    JOIN doctor_consultation_type dct
                      ON dct.doctor_id = s.doctor_id
                     AND dct.consultation_type_id = s.consultation_type_id
                     AND dct.active = TRUE
                    WHERE s.slot_id = %s
                    """,
                    (slot_id,),
                )
                slot = cursor.fetchone()

                if not slot:
                    raise ApiError(404, "Available slot not found")

                # trying to find out what is the start time of that slot

                appointment_start = (
                    datetime.combine(
                        slot["slot_date"],
                        datetime.min.time(),
                        tzinfo=TIMEZONE,
                    )
                    + slot["start_time"]
                )
                #slot_date 00:00:00 +05:30

                if appointment_start <= datetime.now(TIMEZONE):
                    raise ApiError(409, "This slot is in the past")

                # If the slot has reached its capacity, send the patient to the waitlist.
                if (
                    slot["status"] == "FULL"
                    or slot["booked_count"] + slot.get("held_count", 0) >= slot["capacity"]
                ):
                    logger.info(
                        "Requested slot is full. patient_id=%s slot_id=%s",
                        patient_id,
                        slot_id
                    )
                    raise SlotFullError(slot_id)

                # A slot that is unavailable for another reason should not
                # automatically add the patient to the waitlist.
                if slot["status"] != "AVAILABLE":
                    raise ApiError(409, "This slot is currently unavailable")
                
                cursor.execute(
                        """
                        SELECT COUNT(*) AS booked_count
                        FROM appointments a
                        JOIN appointment_slot s ON s.slot_id = a.slot_id
                        WHERE a.patient_id = %s
                        AND s.doctor_id = %s
                        AND a.status = 'BOOKED'
                        """,
                        (patient_id, slot["doctor_id"]),
                    )
                booked_count = cursor.fetchone()["booked_count"]

                if booked_count >= MAX_BOOKED_APPOINTMENTS_PER_DOCTOR:
                        raise ApiError(
                            409,
                            "You already have 3 booked appointments with this doctor",
                        )
                logger.info(
                    "Attempting to book slot. patient_id=%s slot_id=%s version=%s",
                    patient_id,
                    slot_id,
                    slot["version"],
                )

                cursor.execute(
                    """
                    UPDATE appointment_slot
                    SET booked_count = booked_count + 1,
                        status = CASE
                            WHEN booked_count + held_count + 1 >= capacity THEN 'FULL'
                            ELSE 'AVAILABLE'
                        END,
                        version = version + 1
                    WHERE slot_id = %s
                        AND version = %s
                        AND status = 'AVAILABLE'
                        AND booked_count + held_count < capacity
                    """,
                    (slot_id, slot["version"]),
                )

                if cursor.rowcount != 1:
                    logger.warning("Optimistic lock conflict. slot_id=%s version=%s attempt=%d",
                                   slot_id, slot["version"], attempt + 1)
                    connection.rollback()
                    last_conflict = True
                    emit_metrics([metric_datum("BookingConflictRetries")])
                    
                    if attempt + 1 < BOOKING_MAX_ATTEMPTS:
                        time.sleep(
                            min(0.025 * (2 ** attempt), 0.2)
                            + random.uniform(0, 0.025)
                        )
                        continue
                    break

                cursor.execute(
                    """
                    INSERT INTO appointments (
                        slot_id,
                        patient_id,
                        status,
                        amount,
                        booking_reference
                    )
                    VALUES (%s, %s, 'BOOKED', %s, %s)
                    """,
                    (slot_id, patient_id, slot["fee"], key),
                )
                appointment_id = cursor.lastrowid
                logger.info("Appointment row inserted. appointment_id=%s slot_id=%s amount=%s",
                            appointment_id, slot_id, slot["fee"])

                insert_outbox_event(
                    cursor,
                    "AppointmentBooked",
                    {
                        "appointmentId": appointment_id,
                        "patientId": patient_id,
                        "doctorId": slot["doctor_id"],
                        "slotId": slot_id,
                        "consultationTypeId": slot["consultation_type_id"],
                        "appointmentStart": appointment_start.isoformat(),
                    },
                )

            connection.commit()
            logger.info("Booking committed. appointment_id=%s patient_id=%s", appointment_id, patient_id)
            utilization = slot_utilisation_metric(connection, slot_id)
            metrics = [metric_datum("AppointmentsBooked")]
            if utilization:
                metrics.append(utilization)
            emit_metrics(metrics)
            return booking_response(connection, patient_id, key)

        except ApiError:
            connection.rollback()
            raise
        except Exception:
            logger.error("Booking transaction failed; rolling back. slot_id=%s attempt=%d", slot_id, attempt + 1)
            connection.rollback()
            raise

    if last_conflict:
        logger.warning("Booking attempts exhausted due to contention. slot_id=%s", slot_id)
        # Re-read after the last optimistic-write conflict.
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT capacity, booked_count, held_count, status
                FROM appointment_slot
                WHERE slot_id = %s
                """,
                (slot_id,),
            )
            current = cursor.fetchone()
            if not current:
                raise ApiError(404, "Slot not found")

            if (
                current["status"] == "FULL"
                or current["booked_count"] + current.get("held_count", 0) >= current["capacity"]
            ):
                raise SlotFullError(slot_id)

            if current["status"] != "AVAILABLE":
                raise ApiError(409, "This slot is currently unavailable")

        

        raise ApiError(409, "Booking contention; retry using the same key")

    raise ApiError(409, "Unable to reserve this slot")



def handle_booking(event, patient_id, connection):
    slot_id = parse_slot_id(event)
    key = validate_idempotency_key(event)
    fingerprint = request_fingerprint(slot_id)

    logger.info(
        "Booking request received. patient_id=%s slot_id=%s key=%s",
        patient_id,
        slot_id,
        short_key(key)
    )

    claim_status, item = claim_idempotency(
        key,
        patient_id,
        fingerprint
    )

    if claim_status == "COMPLETED":
        return replay_response(item)

    
    if claim_status in ("IN_PROGRESS", "RECLAIMED"):
        # First check whether the appointment was committed in the database or not
        recovered = recover_idempotent_booking(
            connection,
            key,
            patient_id
        )

        if recovered:
            return recovered

        # If no appointment exists, check whether the patient
        # was successfully added to the waitlist.
        recovered_waitlist = recover_idempotent_waitlist(
            key,
            patient_id,
            slot_id
        )

        if recovered_waitlist:
            return recovered_waitlist

        # Neither operation has completed yet.
        if claim_status == "IN_PROGRESS":
            return response(
                409,
                {
                    "message": (
                        "This booking request is still processing; "
                        "retry with the same key"
                    )
                }
            )


    try:
        body = book_appointment(
            connection,
            patient_id,
            slot_id,
            key
        )

        complete_idempotency(key, 201, body)
        return response(201, body)

    except SlotFullError:
        emit_metrics([metric_datum("BookingsRejectedFull")])
        logger.info(
            "Booking redirected to waitlist. patient_id=%s slot_id=%s",
            patient_id,
            slot_id
        )

        try:
            waitlist_result = add_patient_to_waitlist(
                connection,
                patient_id,
                slot_id
            )

            body = {
                "message": waitlist_result["message"],
                "waitlist_id": waitlist_result["waitlist_id"],
                "slot_id": slot_id,
                "status": waitlist_result["status"]
            }

            complete_idempotency(key, 202, body)
            return response(202, body)

        except ApiError as waitlist_error:
            body = {"message": waitlist_error.message}

            complete_idempotency(
                key,
                waitlist_error.status_code,
                body
            )

            return response(
                waitlist_error.status_code,
                body
            )

        except Exception:
            logger.exception(
                "Failed to add patient to waitlist. "
                "patient_id=%s slot_id=%s",
                patient_id,
                slot_id
            )

            mark_idempotency_retryable(key)

            return response(
                500,
                {
                    "message": (
                        "Unable to add you to the waitlist. "
                        "Please retry using the same Idempotency-Key"
                    )
                }
            )

    except ApiError as exc:
        logger.warning(
            "Booking rejected. status=%s message=%s slot_id=%s key=%s",
            exc.status_code,
            exc.message,
            slot_id,
            short_key(key)
        )

        body = {"message": exc.message}
        complete_idempotency(key, exc.status_code, body)

        return response(exc.status_code, body)

    except Exception:
        logger.exception(
            "Booking failed unexpectedly; attempting recovery. "
            "slot_id=%s key=%s",
            slot_id,
            short_key(key)
        )

        recovered = recover_idempotent_booking(
            connection,
            key,
            patient_id
        )

        if recovered:
            return recovered

        mark_idempotency_retryable(key)
        raise



def list_appointments(connection, patient_id):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                a.appointment_id,
                a.slot_id,
                a.status,
                a.amount,
                a.created_at,
                s.doctor_id,
                d.name AS doctor_name,
                s.consultation_type_id,
                s.slot_date,
                s.start_time,
                s.end_time
            FROM appointments a
            JOIN appointment_slot s ON s.slot_id = a.slot_id
            JOIN doctor d ON d.doctor_id = s.doctor_id
            WHERE a.patient_id = %s
              AND a.hidden_from_patient = FALSE
              AND a.status = 'BOOKED'
            ORDER BY s.slot_date DESC, s.start_time DESC
            LIMIT 20
            """,
            (patient_id,),
        )
        rows = cursor.fetchall()

    logger.info("Appointments listed. patient_id=%s count=%d", patient_id, len(rows))
    return response(200, {
        "appointments": [appointment_body(row) for row in rows],
    })


def get_appointment(connection, patient_id, appointment_id):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                a.appointment_id,
                a.slot_id,
                a.status,
                a.amount,
                a.created_at,
                s.doctor_id,
                s.consultation_type_id,
                s.slot_date,
                s.start_time,
                s.end_time
            FROM appointments a
            JOIN appointment_slot s ON s.slot_id = a.slot_id
            WHERE a.appointment_id = %s
              AND a.patient_id = %s
              AND a.hidden_from_patient = FALSE
            """,
            (appointment_id, patient_id),
        )
        row = cursor.fetchone()

    if not row:
        logger.warning("Appointment not found. appointment_id=%s patient_id=%s", appointment_id, patient_id)
        raise ApiError(404, "Appointment not found")

    return response(200, {"appointment": appointment_body(row)})


def hide_appointment(connection, patient_id, appointment_id):
    logger.info(
        "Hiding appointment from patient list. patient_id=%s appointment_id=%s",
        patient_id,
        appointment_id,
    )

    connection.begin()

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT hidden_from_patient
                FROM appointments
                WHERE appointment_id = %s
                  AND patient_id = %s
                FOR UPDATE
                """,
                (appointment_id, patient_id),
            )
            appointment = cursor.fetchone()

            if not appointment:
                raise ApiError(404, "Appointment not found")

            if not appointment["hidden_from_patient"]:
                cursor.execute(
                    """
                    UPDATE appointments
                    SET hidden_from_patient = TRUE
                    WHERE appointment_id = %s
                      AND patient_id = %s
                    """,
                    (appointment_id, patient_id),
                )

        connection.commit()

    except Exception:
        connection.rollback()
        raise

    return response(
        200,
        {
            "message": "Appointment removed from your list",
            "appointment_id": int(appointment_id),
        },
    )


def cancel_appointment(connection, patient_id, appointment_id):
    logger.info("Cancellation requested. patient_id=%s appointment_id=%s", patient_id, appointment_id)

    policy = load_refund_policy()
    connection.begin()

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    a.appointment_id,
                    a.slot_id,
                    a.patient_id,
                    a.status,
                    a.amount,
                    s.doctor_id,
                    s.slot_date,
                    s.start_time,
                    s.end_time
                FROM appointments a
                JOIN appointment_slot s ON s.slot_id = a.slot_id
                WHERE a.appointment_id = %s
                  AND a.patient_id = %s
                FOR UPDATE
                """,
                (appointment_id, patient_id),
            )
            appointment = cursor.fetchone()

            if not appointment:
                raise ApiError(404, "Appointment not found")

            if appointment["status"] == "CANCELLED":
                cursor.execute(
                    """
                    SELECT refund_percent, refund_amount
                    FROM refund_ledger
                    WHERE appointment_id = %s
                    """,
                    (appointment_id,),
                )
                existing_refund = cursor.fetchone()
                logger.info("Cancellation is a repeat; returning existing refund. appointment_id=%s", appointment_id)
                connection.commit()
                return response(200, {
                    "message": "Appointment is already cancelled",
                    "appointment_id": appointment_id,
                    "refund": existing_refund,
                })

            if appointment["status"] != "BOOKED":
                raise ApiError(409, "Appointment cannot be cancelled")

            appointment_start = (
                datetime.combine(
                    appointment["slot_date"],
                    datetime.min.time(),
                    tzinfo=TIMEZONE,
                )
                + appointment["start_time"]
            )
            now = datetime.now(TIMEZONE)

            if appointment_start <= now:
                raise ApiError(409, "Past appointments cannot be cancelled")

            hours_before = Decimal(
                str((appointment_start - now).total_seconds())
            ) / Decimal("3600")

            refund_percent, tier = patient_refund_percent(
                hours_before,
                policy,
            )
            amount = Decimal(str(appointment["amount"]))
            refund_amount = (
                amount * Decimal(refund_percent) / Decimal("100")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            logger.info("Refund calculated. appointment_id=%s hours_before=%.1f tier=%s percent=%s amount=%s refund=%s",
                        appointment_id, hours_before, tier, refund_percent, amount, refund_amount)

            cursor.execute(
                """
                UPDATE appointments
                SET status = 'CANCELLED  ',
                    updated_at = CURRENT_TIMESTAMP
                WHERE appointment_id = %s
                  AND patient_id = %s
                  AND status = 'BOOKED'
                """,
                (appointment_id, patient_id),
            )
            if cursor.rowcount != 1:
                raise ApiError(409, "Appointment was already changed")

            cursor.execute(
                """
                UPDATE appointment_slot
                SET booked_count = booked_count - 1,
                    status = CASE
                        WHEN booked_count - 1 + held_count < capacity THEN 'AVAILABLE'
                        ELSE status
                    END,
                    version = version + 1
                WHERE slot_id = %s
                  AND booked_count > 0
                """,
                (appointment["slot_id"],),
            )
            if cursor.rowcount != 1:
                logger.error("Could not release slot seat. slot_id=%s appointment_id=%s",
                             appointment["slot_id"], appointment_id)
                raise RuntimeError("Could not release the reserved slot seat")

            cursor.execute(
                """
                INSERT INTO refund_ledger (
                    appointment_id,
                    patient_id,
                    refund_percent,
                    refund_amount,
                    reason
                )
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    appointment_id,
                    patient_id,
                    refund_percent,
                    refund_amount,
                    f"Cancelled By You",
                ),
            )
            logger.info("Refund ledger entry created. appointment_id=%s refund_amount=%s", appointment_id, refund_amount)

            common_detail = {
                "appointmentId": appointment_id,
                "patientId": patient_id,
                "doctorId": appointment["doctor_id"],
                "slotId": appointment["slot_id"],
                "refundAmount": str(refund_amount),
                "refundPercent": refund_percent,
                "refundTier": tier,
            }

            insert_outbox_event(
                cursor,
                "AppointmentCancelled",
                common_detail,
            )
            logger.info(
                "AppointmentCancelled event inserted into event_outbox. "
                "appointment_id=%s slot_id=%s",
                appointment_id,
                appointment["slot_id"],

            )
            if hours_before >= Decimal("1"):
                insert_outbox_event(
                    cursor,
                    "SlotSeatFreed",
                    {
                        "appointmentId": appointment_id,
                        "patientId": patient_id,
                        "doctorId": appointment["doctor_id"],
                        "slotId": appointment["slot_id"],
                        "slotDate": str(appointment["slot_date"]),
                        "startTime": str(appointment["start_time"]),
                        "endTime": str(appointment["end_time"]),
                    },
                )
            logger.info(
                "SlotSeatFreed event inserted into event_outbox. "
                "appointment_id=%s slot_id=%s",
                appointment_id,
                appointment["slot_id"],
            )

        connection.commit()
        logger.info("Cancellation committed. appointment_id=%s slot_id=%s", appointment_id, appointment["slot_id"])
        metrics = [
            metric_datum(
                "CancellationsByTier",
                dimensions={"Tier": tier},
            ),
            metric_datum("RefundAmountTotal", refund_amount, "None"),
        ]
        utilization = slot_utilisation_metric(
            connection,
            appointment["slot_id"],
        )
        if utilization:
            metrics.append(utilization)
        emit_metrics(metrics)

    except ApiError:
        connection.rollback()
        raise
    except Exception:
        logger.error("Cancellation transaction failed; rolling back. appointment_id=%s", appointment_id)
        connection.rollback()
        raise

    

    return response(200, {
        "message": "Appointment cancelled",
        "appointment_id": appointment_id,
        "refund_percent": refund_percent,
        "refund_amount": str(refund_amount),
        "refund_tier": tier,
    })


def list_refunds(connection, patient_id):
    with connection.cursor() as cursor:
        cursor.execute(

            """
                SELECT
                    r.refund_id,
                    r.appointment_id,
                    r.refund_percent,
                    r.refund_amount,
                    r.reason,
                    r.created_at,
                    d.name AS doctor_name
                FROM refund_ledger r
                JOIN appointments a
                    ON a.appointment_id = r.appointment_id
                JOIN appointment_slot s
                    ON s.slot_id = a.slot_id
                JOIN doctor d
                    ON d.doctor_id = s.doctor_id
                WHERE r.patient_id = %s
                ORDER BY r.created_at DESC
                LIMIT 100
            """,
            (patient_id,),
        )
        rows = cursor.fetchall()

    logger.info("Refunds listed. patient_id=%s count=%d", patient_id, len(rows))
    return response(200, {"refunds": rows})


def dispatch_outbox_event(event):
    connection = get_connection()
    try:
        dispatch_outbox(connection)
    finally:
        connection.close()

    return response(200, {"message": "Outbox dispatch completed"})



def list_waitlist_offers(connection, patient_id):
    now = datetime.now(timezone.utc)
    entries = get_patient_waitlist_entries(str(patient_id))
    active_offers = []

    for item in entries:
        if (
            item.get("status") != "OFFERED"
            or item.get("offer_status") != "ACTIVE"
        ):
            continue

        offer_id = item.get("offer_id")
        slot_id = item.get("slot_id")
        expires_text = item.get("expires_at")

        if not offer_id or not slot_id or not expires_text:
            raise RuntimeError(
                "Offered waitlist entry is missing offer_id, slot_id, "
                "or expires_at"
            )

        try:
            expires_at = datetime.fromisoformat(
                str(expires_text).replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid expires_at for waitlist offer {offer_id}"
            ) from exc

        if expires_at.tzinfo is None:
            raise RuntimeError(
                f"expires_at has no timezone for waitlist offer {offer_id}"
            )

        if expires_at.astimezone(timezone.utc) > now:
            active_offers.append((expires_at, item))

    active_offers.sort(key=lambda pair: pair[0])

    offers_out = []

    with connection.cursor() as cursor:
        for _, item in active_offers:
            cursor.execute(
                """
                SELECT s.slot_id, s.doctor_id, s.consultation_type_id,
                       s.slot_date, s.start_time, s.end_time,
                       d.name AS doctor_name
                FROM appointment_slot s
                JOIN doctor d ON d.doctor_id = s.doctor_id
                WHERE s.slot_id = %s
                """,
                (int(item["slot_id"]),),
            )
            slot = cursor.fetchone()

            if not slot:
                raise RuntimeError(
                    f"Slot {item['slot_id']} for offer {item['offer_id']} "
                    "was not found"
                )

            offers_out.append({
                "offer_id": item["offer_id"],
                "slot_id": item["slot_id"],
                "doctor_id": slot["doctor_id"],
                "doctor_name": slot.get("doctor_name"),
                "slot_date": str(slot["slot_date"]),
                "start_time": str(slot["start_time"]),
                "end_time": str(slot["end_time"]),
                "expires_at": item["expires_at"],
                "waitlist_id": item.get("waitlist_id"),
            })

    return response(200, {"offers": offers_out})

def remove_active_waitlist_entry(entry, expected_offer_status):
    doctor_id = str(entry["doctor_id"])

    try:
        dynamodb_client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": WAITLIST_TABLE_NAME,
                        "Key": {
                            "PK": {"S": entry["PK"]},
                            "SK": {"S": "META#WAITLIST_COUNTER"},
                        },
                        "UpdateExpression": (
                            "SET #total = #total - :one, "
                            "#by_doctor.#doctor = #by_doctor.#doctor - :one"
                        ),
                        "ConditionExpression": (
                            "#total >= :one AND #by_doctor.#doctor >= :one"
                        ),
                        "ExpressionAttributeNames": {
                            "#total": "total_active",
                            "#by_doctor": "active_by_doctor",
                            "#doctor": doctor_id,
                        },
                        "ExpressionAttributeValues": {
                            ":one": {"N": "1"},
                        },
                    }
                },
                {
                    "Delete": {
                        "TableName": WAITLIST_TABLE_NAME,
                        "Key": {
                            "PK": {"S": entry["PK"]},
                            "SK": {"S": entry["SK"]},
                        },
                        "ConditionExpression": (
                            "#status = :offered "
                            "AND offer_status = :expected "
                            "AND offer_id = :offer_id"
                        ),
                        "ExpressionAttributeNames": {
                            "#status": "status",
                        },
                        "ExpressionAttributeValues": {
                            ":offered": {"S": "OFFERED"},
                            ":expected": {"S": expected_offer_status},
                            ":offer_id": {"S": entry["offer_id"]},
                        },
                    }
                },
            ]
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != \
                "TransactionCanceledException":
            raise

        current = waitlist_table.get_item(
            Key={"PK": entry["PK"], "SK": entry["SK"]},
            ConsistentRead=True,
        ).get("Item")
        if current:
            raise


def remove_all_waitlist_entries_for_slot(slot_id):
    slot_pk = f"SLOT#{slot_id}"
    entries = []
    last_key = None

    while True:
        query_args = {
            "IndexName": "slot-join-index",
            "KeyConditionExpression": Key("GSI1PK").eq(slot_pk),
        }
        if last_key:
            query_args["ExclusiveStartKey"] = last_key

        page = waitlist_table.query(**query_args)
        entries.extend(page.get("Items", []))
        last_key = page.get("LastEvaluatedKey")

        if not last_key:
            break

    removed_count = 0

    for indexed_entry in entries:
        key = {
            "PK": indexed_entry["PK"],
            "SK": indexed_entry["SK"],
        }

        # Re-read strongly because the GSI result may be stale or promotion
        # may have changed WAITING to OFFERED since the index query.
        for attempt in range(5):
            entry = waitlist_table.get_item(
                Key=key,
                ConsistentRead=True,
            ).get("Item")

            if not entry:
                break

            if entry.get("entity") != "WAITLIST_ENTRY":
                raise RuntimeError(
                    f"Unexpected item in slot index for slot {slot_id}"
                )

            doctor_id = str(entry["doctor_id"])
            status = entry["status"]
            waitlist_id = entry["waitlist_id"]

            delete_condition = (
                "#status = :status AND waitlist_id = :waitlist_id"
            )
            delete_values = {
                ":status": {"S": status},
                ":waitlist_id": {"S": str(waitlist_id)},
            }

            if entry.get("offer_id") is not None:
                delete_condition += " AND offer_id = :offer_id"
                delete_values[":offer_id"] = {
                    "S": str(entry["offer_id"])
                }
            else:
                delete_condition += " AND attribute_not_exists(offer_id)"

            try:
                dynamodb_client.transact_write_items(
                    TransactItems=[
                        {
                            "Update": {
                                "TableName": WAITLIST_TABLE_NAME,
                                "Key": {
                                    "PK": {"S": entry["PK"]},
                                    "SK": {
                                        "S": "META#WAITLIST_COUNTER"
                                    },
                                },
                                "UpdateExpression": (
                                    "SET #total = #total - :one, "
                                    "#by_doctor.#doctor = "
                                    "#by_doctor.#doctor - :one"
                                ),
                                "ConditionExpression": (
                                    "#total >= :one AND "
                                    "#by_doctor.#doctor >= :one"
                                ),
                                "ExpressionAttributeNames": {
                                    "#total": "total_active",
                                    "#by_doctor": "active_by_doctor",
                                    "#doctor": doctor_id,
                                },
                                "ExpressionAttributeValues": {
                                    ":one": {"N": "1"},
                                },
                            }
                        },
                        {
                            "Delete": {
                                "TableName": WAITLIST_TABLE_NAME,
                                "Key": {
                                    "PK": {"S": entry["PK"]},
                                    "SK": {"S": entry["SK"]},
                                },
                                "ConditionExpression": delete_condition,
                                "ExpressionAttributeNames": {
                                    "#status": "status",
                                },
                                "ExpressionAttributeValues": delete_values,
                            }
                        },
                    ]
                )
                removed_count += 1
                break

            except ClientError as exc:
                error_code = exc.response.get("Error", {}).get("Code")
                if error_code != "TransactionCanceledException":
                    raise

                latest = waitlist_table.get_item(
                    Key=key,
                    ConsistentRead=True,
                ).get("Item")

                # Another operation already removed this entry.
                if not latest:
                    break

                if attempt == 4:
                    raise

    logger.info(
        "Removed waitlist entries for slot. slot_id=%s count=%d",
        slot_id,
        removed_count,
    )
    return removed_count


def accept_waitlist_offer(connection, patient_id, offer_id):
    patient_id = str(patient_id)
    offer_id = str(offer_id)
    now = datetime.now(timezone.utc)

    # Reuse the same reference on retries, including when the appointment
    # committed but waitlist cleanup did not.
    booking_reference = str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"medislot-waitlist:{offer_id}")

    )
    # Check if the patient already has an appointment for this offer check if yes then delete all the wailtilist people , this is also the retry path

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT appointment_id, slot_id
            FROM appointments
            WHERE patient_id = %s
              AND booking_reference = %s
            LIMIT 1
            """,
            (patient_id, booking_reference),
        )
        existing_appointment = cursor.fetchone()

    if existing_appointment:
        remove_all_waitlist_entries_for_slot(
            existing_appointment["slot_id"]
        )
        return response(
            200,
            {
                "message": "Offer already accepted",
                "appointment_id": int(
                    existing_appointment["appointment_id"]
                ),
            },
        )

    entry = get_patient_offer_entry(patient_id, offer_id)
    if not entry:
        raise ApiError(404, "Waitlist offer not found")

    if (
        entry.get("status") != "OFFERED"
        or entry.get("offer_status") != "ACTIVE"
    ):
        raise ApiError(409, "This offer is no longer available")

    expires_text = entry.get("expires_at")
    if not expires_text:
        raise RuntimeError(f"Waitlist offer {offer_id} has no expires_at")

    try:
        expires_at = datetime.fromisoformat(
            str(expires_text).replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise RuntimeError(
            f"Invalid expires_at for waitlist offer {offer_id}"
        ) from exc

    if expires_at.tzinfo is None:
        raise RuntimeError(
            f"expires_at has no timezone for waitlist offer {offer_id}"
        )

    if expires_at.astimezone(timezone.utc) <= now:
        raise ApiError(410, "This offer has expired")

    slot_id = int(entry["slot_id"])

    try:
        connection.begin()

        with connection.cursor() as cursor:
            # locking the patinet rows
            cursor.execute(
                """
                SELECT patient_id
                FROM patients
                WHERE patient_id = %s
                FOR UPDATE
                """,
                (patient_id,),
            )
            if not cursor.fetchone():
                raise ApiError(404, "Patient not found")

            cursor.execute(
                """
                SELECT appointment_id, slot_id
                FROM appointments
                WHERE patient_id = %s
                  AND booking_reference = %s
                LIMIT 1
                FOR UPDATE
                """,
                (patient_id, booking_reference),
            )
            existing_appointment = cursor.fetchone()

        if existing_appointment:
            connection.commit()
            remove_all_waitlist_entries_for_slot(
                existing_appointment["slot_id"]
            )
            return response(
                200,
                {
                    "message": "Offer already accepted",
                    "appointment_id": int(
                        existing_appointment["appointment_id"]
                    ),
                },
            )

        with connection.cursor() as cursor:
            # locking the slot rows
            cursor.execute(
                """
                SELECT slot_id, doctor_id, consultation_type_id,
                       slot_date, start_time, capacity, booked_count,
                       held_count
                FROM appointment_slot
                WHERE slot_id = %s
                FOR UPDATE
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
            if not slot:
                raise ApiError(404, "Appointment slot not found")

            appointment_start = (
                datetime.combine(
                    slot["slot_date"],
                    datetime.min.time(),
                    tzinfo=TIMEZONE,
                )
                + slot["start_time"]
            )

            cursor.execute(
                """
                SELECT offer_id, patient_id, expires_at
                FROM appointment_slot_holds
                WHERE slot_id = %s
                  AND status = 'ACTIVE'
                FOR UPDATE
                """,
                (slot_id,),
            )
            active_holds = cursor.fetchall()

            accepted_hold = next(
                (
                    hold
                    for hold in active_holds
                    if str(hold["offer_id"]) == offer_id
                    and str(hold["patient_id"]) == patient_id
                ),
                None,
            )
            if not accepted_hold:
                raise ApiError(409, "This offer is no longer available")

            hold_expires_at = accepted_hold["expires_at"]
            if hold_expires_at.tzinfo is not None:
                hold_expires_at = hold_expires_at.astimezone(
                    timezone.utc
                ).replace(tzinfo=None)

            if hold_expires_at <= now.replace(tzinfo=None):
                raise ApiError(410, "This offer has expired")

            active_hold_count = len(active_holds)
            if (
                active_hold_count == 0
                or slot["held_count"] < active_hold_count
            ):
                raise RuntimeError(
                    f"Active holds do not match held_count for slot {slot_id}"
                )

            cursor.execute(
                """
                SELECT COUNT(*) AS booked_count
                FROM appointments a
                JOIN appointment_slot s ON s.slot_id = a.slot_id
                WHERE a.patient_id = %s
                  AND s.doctor_id = %s
                  AND a.status = 'BOOKED'
                """,
                (patient_id, slot["doctor_id"]),
            )
            booked_count = cursor.fetchone()["booked_count"]
            # checking whether the patient has already booked the maximum number of appointments for this doctor
            # if it is over the limit then the offer is automatically declined and the next patient in the waitlist is offered the appointment
            if booked_count >= MAX_BOOKED_APPOINTMENTS_PER_DOCTOR:
                raise WaitlistOfferAppointmentLimitReached()

            cursor.execute(
                """
                SELECT fee
                FROM doctor_consultation_type
                WHERE doctor_id = %s
                  AND consultation_type_id = %s
                """,
                (slot["doctor_id"], slot["consultation_type_id"]),
            )
            consultation_type = cursor.fetchone()
            if not consultation_type:
                raise ApiError(409, "Consultation type is unavailable")

            # Consume this patient's hold and release any other outstanding
            # holds for this slot before deleting all its waitlist entries.
            cursor.execute(
                """
                UPDATE appointment_slot_holds
                SET status = CASE
                    WHEN offer_id = %s THEN 'CONSUMED'
                    ELSE 'RELEASED'
                END
                WHERE slot_id = %s
                  AND status = 'ACTIVE'
                """,
                (offer_id, slot_id),
            )
            if cursor.rowcount != active_hold_count:
                raise ApiError(409, "The slot offers changed; please retry")

            cursor.execute(
                """
                UPDATE appointment_slot
                SET status = CASE
                        WHEN booked_count + held_count - %s + 1 >= capacity
                            THEN 'FULL'
                        ELSE 'AVAILABLE'
                    END,
                    held_count = held_count - %s,
                    booked_count = booked_count + 1,
                    version = version + 1
                WHERE slot_id = %s
                  AND held_count >= %s
                  AND booked_count + held_count <= capacity
                """,
                (
                    active_hold_count,
                    active_hold_count,
                    slot_id,
                    active_hold_count,
                ),
            )
            if cursor.rowcount != 1:
                raise ApiError(409, "The reserved seat could not be confirmed")

            cursor.execute(
                """
                INSERT INTO appointments (
                    slot_id, patient_id, status, amount, booking_reference
                )
                VALUES (%s, %s, 'BOOKED', %s, %s)
                """,
                (
                    slot_id,
                    patient_id,
                    consultation_type["fee"],
                    booking_reference,
                ),
            )
            appointment_id = cursor.lastrowid

            insert_outbox_event(
                cursor,
                "AppointmentBooked",
                {
                    "appointmentId": appointment_id,
                    "patientId": patient_id,
                    "doctorId": slot["doctor_id"],
                    "slotId": slot_id,
                    "consultationTypeId": slot["consultation_type_id"],
                    "appointmentStart": appointment_start.isoformat(),
                },
            )

        connection.commit()

    except WaitlistOfferAppointmentLimitReached:
        connection.rollback()
        logger.info(
            "Declining waitlist offer because patient reached the "
            "per-doctor appointment limit. patient_id=%s offer_id=%s",
            patient_id,
            offer_id,
        )
        return decline_waitlist_offer(
            connection,
            patient_id,
            offer_id,
            auto_decline_message=(
                "This offer was declined because you have reached the "
                f"maximum of {MAX_BOOKED_APPOINTMENTS_PER_DOCTOR} booked "
                "appointments with this doctor. The next patient will be "
                "offered the seat."
            ),
        )
    except Exception:
        connection.rollback()
        raise

    utilization = slot_utilisation_metric(connection, slot_id)
    metrics = [metric_datum("AppointmentsBooked")]
    if utilization:
        metrics.append(utilization)
    emit_metrics(metrics)

    # This removes the accepted patient's entry and every other waitlist
    # entry for the slot, decrementing each affected patient's counters.
    remove_all_waitlist_entries_for_slot(slot_id)

    return response(
        201,
        {
            "message": "Waitlist offer accepted and appointment booked",
            "appointment_id": int(appointment_id),
        },
    )


def decline_waitlist_offer(
    connection,
    patient_id,
    offer_id,
    auto_decline_message=None,
):
    patient_id = str(patient_id)
    offer_id = str(offer_id)
    now = datetime.now(timezone.utc)

    entry = get_patient_offer_entry(patient_id, offer_id)
    if not entry:
        raise ApiError(404, "Waitlist offer not found")

    if (
        entry.get("status") != "OFFERED"
        or entry.get("offer_status") != "ACTIVE"
    ):
        raise ApiError(409, "This offer is no longer available")

    expires_text = entry.get("expires_at")
    if not expires_text:
        raise RuntimeError(f"Waitlist offer {offer_id} has no expires_at")

    try:
        expires_at = datetime.fromisoformat(
            str(expires_text).replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise RuntimeError(
            f"Invalid expires_at for waitlist offer {offer_id}"
        ) from exc

    if expires_at.tzinfo is None:
        raise RuntimeError(
            f"expires_at has no timezone for waitlist offer {offer_id}"
        )

    if expires_at.astimezone(timezone.utc) <= now:
        raise ApiError(410, "This offer has expired")

    slot_id = int(entry["slot_id"])
    already_terminal = False

    try:
        connection.begin()

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT slot_id, doctor_id, slot_date, start_time, end_time
                FROM appointment_slot
                WHERE slot_id = %s
                FOR UPDATE
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
            if not slot:
                raise ApiError(404, "Appointment slot not found")

            cursor.execute(
                """
                SELECT status, expires_at
                FROM appointment_slot_holds
                WHERE offer_id = %s
                  AND patient_id = %s
                  AND slot_id = %s
                FOR UPDATE
                """,
                (offer_id, patient_id, slot_id),
            )
            hold = cursor.fetchone()
            if not hold:
                raise ApiError(404, "Waitlist offer hold not found")

            if hold["status"] in ("CONSUMED", "RELEASED"):
                already_terminal = True
            elif hold["status"] != "ACTIVE":
                raise ApiError(409, "This offer is no longer available")

            if not already_terminal:
                hold_expires_at = hold["expires_at"]
                if hold_expires_at.tzinfo is not None:
                    hold_expires_at = hold_expires_at.astimezone(
                        timezone.utc
                    ).replace(tzinfo=None)

                if hold_expires_at <= now.replace(tzinfo=None):
                    raise ApiError(410, "This offer has expired")

                cursor.execute(
                    """
                    UPDATE appointment_slot_holds
                    SET status = 'RELEASED'
                    WHERE offer_id = %s
                      AND patient_id = %s
                      AND status = 'ACTIVE'
                    """,
                    (offer_id, patient_id),
                )
                if cursor.rowcount != 1:
                    raise ApiError(409, "This offer was already actioned")

                cursor.execute(
                    """
                    UPDATE appointment_slot
                    SET status = CASE
                            WHEN booked_count + held_count - 1 < capacity
                                THEN 'AVAILABLE'
                            ELSE status
                        END,
                        held_count = held_count - 1,
                        version = version + 1
                    WHERE slot_id = %s
                      AND held_count > 0
                    """,
                    (slot_id,),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        f"Could not release the reserved seat for offer {offer_id}"
                    )

                insert_outbox_event(
                    cursor,
                    "SlotSeatFreed",
                    {
                        "slotId": slot_id,
                        "doctorId": slot["doctor_id"],
                        "slotDate": str(slot["slot_date"]),
                        "startTime": str(slot["start_time"]),
                        "endTime": str(slot["end_time"]),
                        "reason": "WAITLIST_OFFER_DECLINED",
                    },
                )

        if already_terminal:
            connection.rollback()
            remove_active_waitlist_entry(entry, "ACTIVE")
            return response(
                200,
                {"message": "Offer is no longer active"},
            )

        connection.commit()

    except Exception:
        connection.rollback()
        raise

    utilization = slot_utilisation_metric(connection, slot_id)
    if utilization:
        emit_metrics([utilization])

    remove_active_waitlist_entry(entry, "ACTIVE")

    if auto_decline_message:
        dispatch_outbox(connection)
        return response(409, {"message": auto_decline_message})

    return response(
        200,
        {"message": "Offer declined. The next patient will be offered the seat."},
    )


def lambda_handler(event, context):
    request_id = getattr(context, "aws_request_id", "unknown")
    logger.info("Patient appointments request: request_id=%s", request_id)

    # Configure an EventBridge schedule to invoke this same Lambda
    # periodically so pending outbox events are retried.
    if event.get("source") == "aws.events":
        logger.info("Scheduled outbox dispatch triggered. request_id=%s", request_id)
        return dispatch_outbox_event(event)

    connection = None

    try:
        method = get_method(event)
        if method not in ("GET", "POST", "DELETE"):
            logger.warning("Method not allowed. method=%s request_id=%s", method, request_id)
            return response(405, {"message": "Method not allowed"})

        patient_id = get_patient_id(event)
        path_parameters = event.get("pathParameters") or {}
        appointment_id = path_parameters.get("appointmentId")
        offer_id = path_parameters.get("offerId")
        resource_path = event.get("resource") or event.get("path") or event.get("rawPath") or ""
        is_hide_request = resource_path.rstrip("/").endswith("/hide")
        logger.info("Request authorised. method=%s patient_id=%s appointment_id=%s request_id=%s",
                    method, patient_id, appointment_id, request_id)

        connection = get_connection()

        if "/waitlist-offers" in resource_path:
            if method == "GET":
                result = list_waitlist_offers(connection, patient_id)
            elif method == "POST" and offer_id:
                action = resource_path.rstrip("/").split("/")[-1]
                if action == "accept":
                    result = accept_waitlist_offer(connection, patient_id, str(offer_id))
                elif action == "decline":
                    result = decline_waitlist_offer(connection, patient_id, str(offer_id))
                else:
                    raise ApiError(404, "Unknown waitlist offer action")
            else:
                raise ApiError(405, "Method not allowed for waitlist offers")
        elif method == "POST" and is_hide_request:
            if not appointment_id:
                raise ApiError(400, "appointmentId path parameter is required")
            result = hide_appointment(
                connection,
                patient_id,
                int(appointment_id),
            )
        elif method == "POST":
            result = handle_booking(event, patient_id, connection)
        elif method == "DELETE":
            if not appointment_id:
                raise ApiError(400, "appointmentId path parameter is required")
            result = cancel_appointment(
                connection,
                patient_id,
                int(appointment_id),
            )
        elif appointment_id:
            result = get_appointment(
                connection,
                patient_id,
                int(appointment_id),
            )
        elif "/refunds" in (
            event.get("resource")
            or event.get("path")
            or event.get("rawPath")
            or ""
        ):
            result = list_refunds(connection, patient_id)
        else:
            result = list_appointments(connection, patient_id)

                # Dispatch pending outbox events immediately after a successful
        # write operation (booking, cancellation, or waitlist action).
        if (
            result["statusCode"] < 400
            and method in ("POST", "DELETE")
            and not is_hide_request
        ):
            logger.info(
                "API operation successful. Starting immediate outbox dispatch. "
                "method=%s request_id=%s",
                method,
                request_id
            )

            dispatch_outbox(connection)

        logger.info(
            "Request completed. method=%s status=%s request_id=%s",
            method,
            result["statusCode"],
            request_id
        )

        return result

        # Outbox delivery is handled by the scheduled dispatcher. Returning
        # immediately keeps booking/cancellation API latency independent of EventBridge.
        

    except ApiError as exc:
        logger.warning("Request rejected. status=%s message=%s request_id=%s",
                       exc.status_code, exc.message, request_id)
        return response(exc.status_code, {"message": exc.message})

    except (pymysql.MySQLError, BotoCoreError, ClientError):
        logger.exception("Patient appointment service error: request_id=%s", request_id)
        return response(500, {"message": "Unable to process the request"})

    except Exception:
        logger.exception("Unexpected patient appointment error: request_id=%s", request_id)
        return response(500, {"message": "An unexpected error occurred"})

    finally:
        if connection:
            connection.close()