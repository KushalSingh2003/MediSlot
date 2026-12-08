import json
import logging
import os
import uuid
import hashlib
from datetime import datetime, timezone
from decimal import Decimal

import boto3
import pymysql
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    ConnectionClosedError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from pymysql.err import MySQLError
from lambda_metrics import emit_metrics, metric_datum, slot_utilisation_metric


# ---------------------------------------------------------------------------
# Logging and AWS clients
# ---------------------------------------------------------------------------

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ssm = boto3.client("ssm")
secretsmanager = boto3.client("secretsmanager")
events = boto3.client("events")
dynamodb = boto3.resource("dynamodb")
dynamodb_client = boto3.client("dynamodb")

ENV = os.environ.get("ENV", "dev")
SSM_PREFIX = os.environ.get("SSM_PREFIX", f"/medislot/{ENV}")

WAITLIST_TABLE_NAME = os.environ.get("WAITLIST_TABLE_NAME")
IDEMPOTENCY_TABLE_NAME = os.environ.get("IDEMPOTENCY_TABLE_NAME")
EVENT_BUS_NAME = os.environ.get("EVENT_BUS_NAME")

WAITLIST_TABLE = dynamodb.Table(WAITLIST_TABLE_NAME) if WAITLIST_TABLE_NAME else None
IDEMPOTENCY_TABLE = (
    dynamodb.Table(IDEMPOTENCY_TABLE_NAME) if IDEMPOTENCY_TABLE_NAME else None
)
DYNAMODB_SERIALIZER = TypeSerializer()

MAX_RESCHEDULES = 2
MIN_HOURS_BEFORE_APPOINTMENT = 6
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
CLAIM_TTL_SECONDS = 7 * 24 * 60 * 60
RESCHEDULE_CLAIM_PREFIX = "RESCHEDULE_CLAIM#"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class InvalidRequestError(Exception):
    pass


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    pass


class ForbiddenError(Exception):
    pass


class CompensationError(Exception):
    pass


# ---------------------------------------------------------------------------
# Common helpers
# ---------------------------------------------------------------------------

def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(body, default=json_default),
    }


def json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def log_context(request_id, patient_id=None, appointment_id=None):
    return {
        "request_id": request_id,
        "patient_id": patient_id,
        "appointment_id": appointment_id,
    }


def get_http_method(event):
    method = event.get("httpMethod")
    if not method:
        request_context = event.get("requestContext") or {}
        method = ((request_context.get("http") or {}).get("method"))
    return method.upper() if isinstance(method, str) else None


def get_patient_id(event):
    request_context = event.get("requestContext") or {}
    authorizer = request_context.get("authorizer") or {}

    # Supports the userId convention used by the existing MediSlot authorizer,
    # and patientId if the authorizer exposes that name instead.
    patient_id = authorizer.get("patientId") or authorizer.get("userId")
    role = authorizer.get("role")

    if not patient_id:
        raise ForbiddenError("Authenticated patient identity is missing")

    if role and str(role).lower() != "patient":
        raise ForbiddenError("Patient access is required")

    return str(patient_id)


def get_appointment_id(event):
    path_parameters = event.get("pathParameters") or {}
    appointment_id = path_parameters.get("appointmentId")
    if not appointment_id:
        raise InvalidRequestError("appointmentId path parameter is required")

    try:
        appointment_id = int(appointment_id)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError("appointmentId must be a positive integer") from exc

    if appointment_id <= 0:
        raise InvalidRequestError("appointmentId must be a positive integer")
    return appointment_id


def parse_json_body(event):
    raw_body = event.get("body")
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise InvalidRequestError("Request body must be a JSON object")

    try:
        body = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise InvalidRequestError("Request body must contain valid JSON") from exc

    if not isinstance(body, dict):
        raise InvalidRequestError("Request body must be a JSON object")
    return body


def parse_new_slot_id(event):
    body = parse_json_body(event)
    unexpected = set(body) - {"new_slot_id"}
    if unexpected:
        raise InvalidRequestError(
            "Unsupported field(s): " + ", ".join(sorted(unexpected))
        )

    raw_slot_id = body.get("new_slot_id")
    if isinstance(raw_slot_id, bool):
        raise InvalidRequestError("new_slot_id must be a positive integer")

    try:
        slot_id = int(raw_slot_id)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError("new_slot_id must be a positive integer") from exc

    if slot_id <= 0:
        raise InvalidRequestError("new_slot_id must be a positive integer")
    return slot_id


def get_header(event, header_name):
    headers = event.get("headers") or {}
    for key, value in headers.items():
        if key.lower() == header_name.lower():
            return value
    return None


# ---------------------------------------------------------------------------
# Database connection: SSM + Secrets Manager + RDS MySQL
# ---------------------------------------------------------------------------

def get_parameter(name):
    parameter_name = f"{SSM_PREFIX}/db/{name}"
    logger.info("Reading database parameter from SSM: %s", parameter_name)
    result = ssm.get_parameter(Name=parameter_name, WithDecryption=True)
    return result["Parameter"]["Value"]


def get_db_connection(request_id):
    logger.info("DB_CONNECT_START request_id=%s", request_id)

    secret_arn = get_parameter("secret-arn")
    secret_response = secretsmanager.get_secret_value(SecretId=secret_arn)
    secret_string = secret_response.get("SecretString")

    if not secret_string:
        raise RuntimeError("Database secret is empty")

    secret = json.loads(secret_string)
    password = secret.get("password")
    if not isinstance(password, str) or not password:
        raise RuntimeError("Database secret does not contain a password")

    host = get_parameter("endpoint")
    port = int(get_parameter("port"))
    username = get_parameter("username")
    database = get_parameter("name")

    connection = pymysql.connect(
        host=host,
        port=port,
        user=username,
        password=password,
        database=database,
        connect_timeout=10,
        read_timeout=30,
        write_timeout=30,
        autocommit=False,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )

    logger.info("DB_CONNECT_SUCCESS request_id=%s host=%s database=%s",
                request_id, host, database)
    return connection


# ---------------------------------------------------------------------------
# DynamoDB idempotency and durable saga tracking
# ---------------------------------------------------------------------------

def make_idempotency_key(patient_id, appointment_id, event):
    supplied_key = get_header(event, "Idempotency-Key")
    if not supplied_key:
        # API Gateway request ID makes retries with the same gateway request
        # traceable. Clients should send Idempotency-Key for retry protection
        # across separate HTTP requests.
        supplied_key = (
            (event.get("requestContext") or {}).get("requestId")
            or str(uuid.uuid4())
        )

    raw = f"{patient_id}:{appointment_id}:{supplied_key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def acquire_idempotency(key, request_id):
    if not IDEMPOTENCY_TABLE:
        raise RuntimeError("IDEMPOTENCY_TABLE_NAME is not configured")

    now = int(datetime.now(timezone.utc).timestamp())
    item = {
        "idem_key": key,
        "status": "IN_PROGRESS",
        "request_id": request_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "ttl": now + IDEMPOTENCY_TTL_SECONDS,
    }

    try:
        IDEMPOTENCY_TABLE.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(idem_key)",
        )
        logger.info("IDEMPOTENCY_ACQUIRED request_id=%s key=%s", request_id, key)
        return None
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise

    existing = IDEMPOTENCY_TABLE.get_item(
        Key={"idem_key": key},
        ConsistentRead=True,
    ).get("Item")

    logger.warning("IDEMPOTENCY_DUPLICATE request_id=%s key=%s status=%s",
                   request_id, key, (existing or {}).get("status"))

    if existing and existing.get("status") == "COMPLETED":
        stored = existing.get("response_json")
        if stored:
            return json.loads(stored)

    if existing and existing.get("status") == "RETRYABLE":
        now = datetime.now(timezone.utc)
        try:
            IDEMPOTENCY_TABLE.update_item(
                Key={"idem_key": key},
                UpdateExpression=(
                    "SET #s = :in_progress, request_id = :request_id, "
                    "updated_at = :updated, #ttl = :ttl "
                    "REMOVE #error"
                ),
                ConditionExpression="#s = :retryable",
                ExpressionAttributeNames={
                    "#s": "status",
                    "#ttl": "ttl",
                    "#error": "error_code",
                },
                ExpressionAttributeValues={
                    ":in_progress": "IN_PROGRESS",
                    ":retryable": "RETRYABLE",
                    ":request_id": request_id,
                    ":updated": now.isoformat(),
                    ":ttl": int(now.timestamp()) + IDEMPOTENCY_TTL_SECONDS,
                },
            )
            logger.info("IDEMPOTENCY_RECLAIMED request_id=%s key=%s",
                        request_id, key)
            return None
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") \
                    == "ConditionalCheckFailedException":
                raise ConflictError(
                    "This request is already being processed"
                ) from exc
            raise

    raise ConflictError("This request is already being processed or has failed")


def complete_idempotency(key, response_body, request_id):
    IDEMPOTENCY_TABLE.update_item(
        Key={"idem_key": key},
        UpdateExpression="SET #s = :completed, response_json = :body",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":completed": "COMPLETED",
            ":body": json.dumps(response_body, default=json_default),
        },
    )
    logger.info("IDEMPOTENCY_COMPLETED request_id=%s key=%s", request_id, key)


RETRYABLE_DYNAMODB_ERROR_CODES = {
    "InternalServerError",
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "ServiceUnavailable",
    "ThrottlingException",
}

RETRYABLE_MYSQL_ERROR_CODES = {
    1040,
    1205,
    1213,
    2006,
    2013,
}


def is_retryable_pre_write_error(exc):
    if isinstance(exc, MySQLError):
        error_code = exc.args[0] if exc.args else None
        return error_code in RETRYABLE_MYSQL_ERROR_CODES

    if isinstance(exc, ClientError):
        error_code = exc.response.get("Error", {}).get("Code")
        return error_code in RETRYABLE_DYNAMODB_ERROR_CODES

    return isinstance(
        exc,
        (
            ConnectTimeoutError,
            ConnectionClosedError,
            EndpointConnectionError,
            ReadTimeoutError,
        ),
    )


def mark_idempotency_retryable(key, error_code, request_id):
    now = datetime.now(timezone.utc)
    IDEMPOTENCY_TABLE.update_item(
        Key={"idem_key": key},
        UpdateExpression=(
            "SET #s = :retryable, error_code = :error, "
            "request_id = :request_id, updated_at = :updated, #ttl = :ttl"
        ),
        ConditionExpression="#s = :in_progress",
        ExpressionAttributeNames={"#s": "status", "#ttl": "ttl"},
        ExpressionAttributeValues={
            ":retryable": "RETRYABLE",
            ":in_progress": "IN_PROGRESS",
            ":error": error_code[:100],
            ":request_id": request_id,
            ":updated": now.isoformat(),
            ":ttl": int(now.timestamp()) + IDEMPOTENCY_TTL_SECONDS,
        },
    )
    logger.info("IDEMPOTENCY_MARKED_RETRYABLE request_id=%s key=%s",
                request_id, key)


def fail_idempotency(key, error_code, request_id):
    if not IDEMPOTENCY_TABLE or not key:
        return
    try:
        IDEMPOTENCY_TABLE.update_item(
            Key={"idem_key": key},
            UpdateExpression="SET #s = :failed, error_code = :error",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":failed": "FAILED",
                ":error": error_code[:100],
            },
        )
        logger.warning("IDEMPOTENCY_MARKED_FAILED request_id=%s key=%s",
                       request_id, key)
    except Exception:
        logger.exception("IDEMPOTENCY_UPDATE_FAILED request_id=%s key=%s",
                         request_id, key)


def create_saga_claim(execution_id, patient_id, appointment_id,
                      old_slot_id, new_slot_id, request_id):
    if not IDEMPOTENCY_TABLE:
        raise RuntimeError("IDEMPOTENCY_TABLE_NAME is not configured")

    now = int(datetime.now(timezone.utc).timestamp())
    IDEMPOTENCY_TABLE.put_item(
        Item={
            "idem_key": f"{RESCHEDULE_CLAIM_PREFIX}{execution_id}",
            "record_type": "RESCHEDULE_SAGA_CLAIM",
            "patient_id": patient_id,
            "appointment_id": str(appointment_id),
            "old_slot_id": str(old_slot_id),
            "new_slot_id": str(new_slot_id),
            "status": "STARTED",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "request_id": request_id,
            "ttl": now + CLAIM_TTL_SECONDS,
        },
        ConditionExpression="attribute_not_exists(idem_key)",
    )
    logger.info("SAGA_CLAIM_CREATED request_id=%s execution_id=%s",
                request_id, execution_id)


def update_saga_claim(execution_id, status, request_id, extra=None):
    values = {":status": status}
    expression = "SET #s = :status, updated_at = :updated"
    values[":updated"] = datetime.now(timezone.utc).isoformat()

    names = {"#s": "status"}
    if extra:
        for index, (key, value) in enumerate(extra.items()):
            name_token = f"#n{index}"
            value_token = f":v{index}"
            names[name_token] = key
            values[value_token] = value
            expression += f", {name_token} = {value_token}"

    if not IDEMPOTENCY_TABLE:
        raise RuntimeError("IDEMPOTENCY_TABLE_NAME is not configured")

    IDEMPOTENCY_TABLE.update_item(
        Key={"idem_key": f"{RESCHEDULE_CLAIM_PREFIX}{execution_id}"},
        UpdateExpression=expression,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )
    logger.info("SAGA_STATE_UPDATED request_id=%s execution_id=%s status=%s",
                request_id, execution_id, status)


# ---------------------------------------------------------------------------
# RDS appointment and slot operations
# ---------------------------------------------------------------------------

def acquire_patient_lock(cursor, patient_id, request_id):
    # MySQL named lock prevents two invocations of this Lambda from running
    # concurrent reschedules for the same patient.
    lock_name = f"medislot-reschedule-{patient_id}"[:64]
    cursor.execute("SELECT GET_LOCK(%s, 10) AS lock_result", (lock_name,))
    result = cursor.fetchone()["lock_result"]
    if result != 1:
        logger.warning("PATIENT_LOCK_NOT_ACQUIRED request_id=%s patient_id=%s",
                       request_id, patient_id)
        raise ConflictError("Another appointment update is in progress")
    logger.info("PATIENT_LOCK_ACQUIRED request_id=%s patient_id=%s",
                request_id, patient_id)
    return lock_name


def release_patient_lock(connection, lock_name, request_id):
    if not lock_name or not connection:
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
        logger.info("PATIENT_LOCK_RELEASED request_id=%s", request_id)
    except Exception:
        logger.exception("PATIENT_LOCK_RELEASE_FAILED request_id=%s", request_id)


def load_appointment_for_update(cursor, appointment_id, patient_id):
    logger.info("APPOINTMENT_LOOKUP appointment_id=%s patient_id=%s",
                appointment_id, patient_id)
    #locking the appointment row to avoid concurrent reschedule of the same appointment
    cursor.execute(
        """
        SELECT
            a.appointment_id,
            a.slot_id,
            a.patient_id,
            a.status,
            a.reschedule_count,
            s.doctor_id,
            s.consultation_type_id,
            s.slot_date,
            s.start_time,
            s.end_time
        FROM appointments AS a
        JOIN appointment_slot AS s ON s.slot_id = a.slot_id
        WHERE a.appointment_id = %s
          AND a.patient_id = %s
        FOR UPDATE
        """,
        (appointment_id, patient_id),
    )
    appointment = cursor.fetchone()
    if not appointment:
        raise NotFoundError("Appointment not found")

    if appointment["status"] != "BOOKED":
        raise ConflictError("Only booked appointments can be rescheduled")

    if int(appointment["reschedule_count"]) >= MAX_RESCHEDULES:
        raise ConflictError("Maximum reschedule limit has been reached")
    #query to combine the two queries to check the appointment start time and the remaining time before the appointment
    cursor.execute(
        """
        SELECT
            TIMESTAMP(s.slot_date, s.start_time) AS appointment_start
        FROM appointment_slot AS s
        WHERE s.slot_id = %s
        """,
        (appointment["slot_id"],),
    )
    timing = cursor.fetchone()
    # query to check the remaining time before the appointment
    cursor.execute(
        """
        SELECT
            TIMESTAMPDIFF(
                SECOND,
                NOW(),
                TIMESTAMP(s.slot_date, s.start_time)
            ) AS seconds_remaining
        FROM appointment_slot AS s
        WHERE s.slot_id = %s
        """,
        (appointment["slot_id"],),
    )
    timing = cursor.fetchone()
    if not timing or timing["seconds_remaining"] < MIN_HOURS_BEFORE_APPOINTMENT * 3600:
        raise ConflictError(
            "Appointments cannot be rescheduled within 6 hours of their start time"
        )

    logger.info(
        "APPOINTMENT_VALIDATED appointment_id=%s old_slot_id=%s "
        "reschedule_count=%s",
        appointment_id, appointment["slot_id"], appointment["reschedule_count"]
    )
    return appointment


def load_new_slot_for_update(cursor, new_slot_id):
    cursor.execute(
        """
        SELECT
            slot_id,
            doctor_id,
            consultation_type_id,
            slot_date,
            start_time,
            end_time,
            status,
            capacity,
            booked_count,
            held_count
        FROM appointment_slot
        WHERE slot_id = %s
        FOR UPDATE
        """,
        (new_slot_id,),
    )
    slot = cursor.fetchone()
    if not slot:
        raise NotFoundError("Requested appointment slot was not found")
    return slot


def validate_new_slot(old_appointment, new_slot):
    if int(old_appointment["slot_id"]) == int(new_slot["slot_id"]):
        raise InvalidRequestError("New slot must be different from the current slot")

    if new_slot["status"] != "AVAILABLE":
        raise ConflictError("Requested slot is not available")

    if int(new_slot["booked_count"]) + int(new_slot.get("held_count", 0)) >= int(new_slot["capacity"]):
        raise ConflictError("Requested slot has no remaining capacity")

    if new_slot["slot_date"] < datetime.now().date():
        raise ConflictError("Cannot reschedule to a slot in the past")

    if (
        str(old_appointment["doctor_id"]) != str(new_slot["doctor_id"])
        or int(old_appointment["consultation_type_id"])
        != int(new_slot["consultation_type_id"])
    ):
        raise ConflictError(
            "New slot must belong to the same doctor and consultation type"
        )


def claim_new_slot(connection, new_slot_id, request_id):
    logger.info("NEW_SLOT_CLAIM_START request_id=%s new_slot_id=%s",
                request_id, new_slot_id)

    try:
        with connection.cursor() as cursor:
            slot = load_new_slot_for_update(cursor, new_slot_id)
            if slot["status"] != "AVAILABLE":
                raise ConflictError("Requested slot is not available")
            if int(slot["booked_count"]) + int(slot.get("held_count", 0)) >= int(slot["capacity"]):
                raise ConflictError("Requested slot has no remaining capacity")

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
                  AND status = 'AVAILABLE'
                  AND booked_count + held_count < capacity
                """,
                (new_slot_id,),
            )
            if cursor.rowcount != 1:
                raise ConflictError("Requested slot was claimed by another patient")

        connection.commit()
        logger.info("NEW_SLOT_CLAIM_SUCCESS request_id=%s new_slot_id=%s",
                    request_id, new_slot_id)
    except Exception:
        connection.rollback()
        logger.exception("NEW_SLOT_CLAIM_FAILED request_id=%s new_slot_id=%s",
                         request_id, new_slot_id)
        raise


def finalize_reschedule(connection, appointment_id, patient_id,
                        expected_old_slot_id, new_slot_id, request_id):
    logger.info("OLD_SLOT_RELEASE_AND_APPOINTMENT_UPDATE_START "
                "request_id=%s appointment_id=%s old_slot_id=%s new_slot_id=%s",
                request_id, appointment_id, expected_old_slot_id, new_slot_id)

    try:
        with connection.cursor() as cursor:
            # Lock rows in deterministic slot order to reduce deadlock risk.
            slot_ids = sorted([int(expected_old_slot_id), int(new_slot_id)])
            cursor.execute(
                """
                SELECT slot_id, capacity, booked_count, status
                FROM appointment_slot
                WHERE slot_id IN (%s, %s)
                ORDER BY slot_id
                FOR UPDATE
                """,
                (slot_ids[0], slot_ids[1]),
            )
            locked_slots = {int(row["slot_id"]): row for row in cursor.fetchall()}

            appointment = load_appointment_for_update(
                cursor, appointment_id, patient_id
            )
            if int(appointment["slot_id"]) != int(expected_old_slot_id):
                raise ConflictError(
                    "Appointment changed during rescheduling; retry the request"
                )

            old_slot = locked_slots.get(int(expected_old_slot_id))
            new_slot = locked_slots.get(int(new_slot_id))
            if not old_slot or not new_slot:
                raise RuntimeError("Could not lock both appointment slots")

            if int(old_slot["booked_count"]) <= 0:
                raise RuntimeError("Original slot has an invalid booked_count")

            cursor.execute(
                """
                UPDATE appointment_slot
                SET booked_count = booked_count - 1,
                    status = CASE
                        WHEN booked_count - 1 + held_count < capacity THEN 'AVAILABLE'
                        ELSE 'FULL'
                    END,
                    version = version + 1
                WHERE slot_id = %s
                  AND booked_count > 0
                """,
                (expected_old_slot_id,),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Could not release original appointment slot")

            cursor.execute(
                """
                UPDATE appointments
                SET slot_id = %s,
                    reschedule_count = reschedule_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE appointment_id = %s
                  AND patient_id = %s
                  AND slot_id = %s
                  AND status = 'BOOKED'
                  AND reschedule_count < %s
                """,
                (
                    new_slot_id,
                    appointment_id,
                    patient_id,
                    expected_old_slot_id,
                    MAX_RESCHEDULES,
                ),
            )
            if cursor.rowcount != 1:
                raise ConflictError("Appointment could not be updated")

            event_id = str(uuid.uuid4())
            event_detail = {
                "event_id": event_id,
                "appointment_id": appointment_id,
                "patient_id": patient_id,
                "old_slot_id": int(expected_old_slot_id),
                "new_slot_id": int(new_slot_id),
                "rescheduled_at": datetime.now(timezone.utc).isoformat(),
            }

            cursor.execute(
                """
                INSERT INTO event_outbox (
                    event_id, source, detail_type, detail_json
                )
                VALUES (%s, %s, %s, %s)
                """,
                (
                    event_id,
                    "medislot.appointments",
                    "AppointmentRescheduled",
                    json.dumps(event_detail),
                ),
            )

            # The old slot has one newly freed seat. Persist the event in the
            # same RDS transaction as the reschedule so the outbox dispatcher
            # can retry publication after transient EventBridge failures.
            seat_freed_event_id = str(uuid.uuid4())
            event_detail["seat_freed_event_id"] = seat_freed_event_id
            seat_freed_detail = {
                "event_id": seat_freed_event_id,
                "eventId": seat_freed_event_id,
                "slot_id": int(expected_old_slot_id),
                "slotId": str(expected_old_slot_id),
                "appointment_id": appointment_id,
                "reason": "APPOINTMENT_RESCHEDULED",
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            }
            cursor.execute(
                "INSERT INTO event_outbox (event_id, source, detail_type, detail_json) VALUES (%s, %s, %s, %s)",
                (seat_freed_event_id, "medislot.appointments", "SlotSeatFreed", json.dumps(seat_freed_detail)),
            )

        connection.commit()
        logger.info(
            "RESCHEDULE_DB_COMMIT_SUCCESS request_id=%s appointment_id=%s "
            "event_id=%s",
            request_id, appointment_id, event_id
        )
        return event_detail

    except Exception:
        connection.rollback()
        logger.exception(
            "OLD_SLOT_RELEASE_OR_APPOINTMENT_UPDATE_FAILED "
            "request_id=%s appointment_id=%s",
            request_id, appointment_id
        )
        raise


def compensate_new_slot(connection, new_slot_id, execution_id, request_id):
    logger.warning(
        "COMPENSATION_START request_id=%s execution_id=%s new_slot_id=%s",
        request_id, execution_id, new_slot_id
    )

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT slot_id, booked_count, capacity
                FROM appointment_slot
                WHERE slot_id = %s
                FOR UPDATE
                """,
                (new_slot_id,),
            )
            slot = cursor.fetchone()
            if not slot:
                raise RuntimeError("New slot not found during compensation")

            if int(slot["booked_count"]) <= 0:
                raise RuntimeError(
                    "New slot booked_count is already zero; cannot compensate safely"
                )

            cursor.execute(
                """
                UPDATE appointment_slot
                SET booked_count = booked_count - 1,
                    status = CASE
                        WHEN booked_count - 1 + held_count < capacity THEN 'AVAILABLE'
                        ELSE 'FULL'
                    END,
                    version = version + 1
                WHERE slot_id = %s
                  AND booked_count > 0
                """,
                (new_slot_id,),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Compensation update did not affect one row")

        connection.commit()
        metrics = [metric_datum("ReschedulesCompensated")]
        utilization = slot_utilisation_metric(connection, new_slot_id)
        if utilization:
            metrics.append(utilization)
        emit_metrics(metrics)
        update_saga_claim(
            execution_id, "COMPENSATED", request_id,
            {"compensated_at": datetime.now(timezone.utc).isoformat()}
        )
        logger.info(
            "COMPENSATION_SUCCESS request_id=%s execution_id=%s new_slot_id=%s",
            request_id, execution_id, new_slot_id
        )
        return True

    except Exception as exc:
        connection.rollback()
        logger.exception(
            "COMPENSATION_FAILED_MANUAL_RECOVERY_REQUIRED "
            "request_id=%s execution_id=%s new_slot_id=%s",
            request_id, execution_id, new_slot_id
        )
        try:
            update_saga_claim(
                execution_id,
                "COMPENSATION_REQUIRED",
                request_id,
                {
                    "compensation_error": str(exc)[:500],
                    "manual_recovery_required": True,
                },
            )
        except Exception:
            logger.exception(
                "SAGA_CLAIM_UPDATE_FAILED_AFTER_COMPENSATION_FAILURE "
                "request_id=%s execution_id=%s",
                request_id, execution_id
            )
        raise CompensationError(
            "Reschedule failed and automatic compensation also failed; "
            "manual reconciliation is required"
        ) from exc


# ---------------------------------------------------------------------------
# EventBridge publishing from the transactional outbox
# ---------------------------------------------------------------------------

def publish_outbox_event(connection, event_detail, request_id):
    if not EVENT_BUS_NAME:
        logger.error("EVENT_BUS_NAME_NOT_CONFIGURED request_id=%s", request_id)
        return False

    event_id = event_detail["event_id"]
    try:
        entries = [{
            "EventBusName": EVENT_BUS_NAME,
            "Source": "medislot.appointments",
            "DetailType": "AppointmentRescheduled",
            "Detail": json.dumps(event_detail),
        }]
        seat_event_id = event_detail.get("seat_freed_event_id")
        if seat_event_id:
            with connection.cursor() as cursor:
                cursor.execute("SELECT detail_json FROM event_outbox WHERE event_id = %s", (seat_event_id,))
                seat_row = cursor.fetchone()
            if seat_row:
                entries.append({"EventBusName": EVENT_BUS_NAME, "Source": "medislot.appointments", "DetailType": "SlotSeatFreed", "Detail": seat_row["detail_json"]})
        result = events.put_events(Entries=entries)

        failed_count = result.get("FailedEntryCount", 0)
        if failed_count:
            logger.error(
                "EVENTBRIDGE_PUBLISH_FAILED request_id=%s event_id=%s result=%s",
                request_id, event_id, result
            )
            return False

        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE event_outbox
                SET published_at = CURRENT_TIMESTAMP
                WHERE event_id IN (%s, %s)
                  AND published_at IS NULL
                """,
                (event_id, event_detail.get("seat_freed_event_id", event_id)),
            )
        connection.commit()

        logger.info("EVENTBRIDGE_PUBLISH_SUCCESS request_id=%s event_id=%s",
                    request_id, event_id)
        return True

    except Exception:
        connection.rollback()
        logger.exception(
            "EVENTBRIDGE_PUBLISH_EXCEPTION_OUTBOX_REMAINS_PENDING "
            "request_id=%s event_id=%s",
            request_id, event_id
        )
        return False


def get_waitlist_entry_for_slot(patient_id, slot_id):
    if not WAITLIST_TABLE:
        raise RuntimeError("WAITLIST_TABLE_NAME is not configured")

    return WAITLIST_TABLE.get_item(
        Key={
            "PK": f"PATIENT#{patient_id}",
            "SK": f"WAITLIST#SLOT#{slot_id}",
        },
        ConsistentRead=True,
    ).get("Item")


def remove_waiting_waitlist_entry(entry):
    if not WAITLIST_TABLE:
        raise RuntimeError("WAITLIST_TABLE_NAME is not configured")
    if entry.get("status") != "WAITING":
        raise ConflictError(
            "A waitlist offer for the destination slot must be actioned first"
        )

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
                            "#status = :waiting "
                            "AND waitlist_id = :waitlist_id"
                        ),
                        "ExpressionAttributeNames": {
                            "#status": "status",
                        },
                        "ExpressionAttributeValues": {
                            ":waiting": {"S": "WAITING"},
                            ":waitlist_id": {"S": str(entry["waitlist_id"])},
                        },
                    }
                },
            ]
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != \
                "TransactionCanceledException":
            raise

        current = WAITLIST_TABLE.get_item(
            Key={"PK": entry["PK"], "SK": entry["SK"]},
            ConsistentRead=True,
        ).get("Item")
        if not current:
            return False
        if current.get("status") != "WAITING":
            raise ConflictError(
                "The destination waitlist entry changed while rescheduling"
            ) from exc
        raise


def restore_waitlist_entry(entry):
    if not WAITLIST_TABLE:
        raise RuntimeError("WAITLIST_TABLE_NAME is not configured")

    existing = WAITLIST_TABLE.get_item(
        Key={"PK": entry["PK"], "SK": entry["SK"]},
        ConsistentRead=True,
    ).get("Item")
    if existing:
        if (
            existing.get("waitlist_id") == entry.get("waitlist_id")
            and existing.get("status") == "WAITING"
        ):
            return
        raise RuntimeError(
            "Cannot restore the original waitlist entry because another "
            "entry now occupies that patient/slot key"
        )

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
                            "SET #total = #total + :one, "
                            "#by_doctor.#doctor = "
                            "if_not_exists(#by_doctor.#doctor, :zero) + :one"
                        ),
                        "ExpressionAttributeNames": {
                            "#total": "total_active",
                            "#by_doctor": "active_by_doctor",
                            "#doctor": doctor_id,
                        },
                        "ExpressionAttributeValues": {
                            ":one": {"N": "1"},
                            ":zero": {"N": "0"},
                        },
                    }
                },
                {
                    "Put": {
                        "TableName": WAITLIST_TABLE_NAME,
                        "Item": {
                            name: DYNAMODB_SERIALIZER.serialize(value)
                            for name, value in entry.items()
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

        current = WAITLIST_TABLE.get_item(
            Key={"PK": entry["PK"], "SK": entry["SK"]},
            ConsistentRead=True,
        ).get("Item")
        if (
            current
            and current.get("waitlist_id") == entry.get("waitlist_id")
            and current.get("status") == "WAITING"
        ):
            return
        raise


# ---------------------------------------------------------------------------
# POST /patients/me/appointments/{appointmentId}/reschedule
# ---------------------------------------------------------------------------

def handle_reschedule(event, connection, patient_id, request_id):
    appointment_id = get_appointment_id(event)
    new_slot_id = parse_new_slot_id(event)
    idem_key = make_idempotency_key(patient_id, appointment_id, event)

    logger.info(
        "RESCHEDULE_REQUEST_START request_id=%s patient_id=%s "
        "appointment_id=%s new_slot_id=%s",
        request_id, patient_id, appointment_id, new_slot_id
    )

    replay = acquire_idempotency(idem_key, request_id)
    if replay is not None:
        logger.info("RESCHEDULE_IDEMPOTENT_REPLAY request_id=%s", request_id)
        return response(200, replay)

    patient_lock_name = None
    new_slot_claimed = False
    database_committed = False
    saga_claim_created = False
    reschedule_writes_started = False
    execution_id = str(uuid.uuid4())
    old_slot_id = None
    target_waitlist_entry = None
    removed_waitlist_entry = None

    try:
        with connection.cursor() as cursor:
            patient_lock_name = acquire_patient_lock(
                cursor, patient_id, request_id
            )
            connection.commit()

        with connection.cursor() as cursor:
            appointment = load_appointment_for_update(
                cursor, appointment_id, patient_id
            )
            old_slot_id = int(appointment["slot_id"])
            new_slot = load_new_slot_for_update(cursor, new_slot_id)
            #basic validation of the new slot to ensure it is different from the old slot, available, and has capacity
            validate_new_slot(appointment, new_slot)

            target_waitlist_entry = get_waitlist_entry_for_slot(
                patient_id,
                new_slot_id,
            )
            if target_waitlist_entry:
                if target_waitlist_entry.get("status") == "OFFERED":
                    raise ConflictError(
                        "You have an active offer for the destination slot. "
                        "Accept or decline it before rescheduling."
                    )
                if target_waitlist_entry.get("status") != "WAITING":
                    raise ConflictError(
                        "The destination waitlist entry is not in a removable state"
                    )
        connection.rollback()  # Release read locks before the claim transaction.
        # this function is used to check if the saga is
        reschedule_writes_started = True
        create_saga_claim(
            execution_id,
            patient_id,
            appointment_id,
            old_slot_id,
            new_slot_id,
            request_id,
        )
        saga_claim_created = True

        claim_new_slot(connection, new_slot_id, request_id)
        new_slot_claimed = True
        update_saga_claim(
            execution_id,
            "NEW_SLOT_CLAIMED",
            request_id,
            {"new_slot_claimed_at": datetime.now(timezone.utc).isoformat()},
        )

        if target_waitlist_entry:
            if remove_waiting_waitlist_entry(target_waitlist_entry):
                removed_waitlist_entry = target_waitlist_entry

        event_detail = finalize_reschedule(
            connection,
            appointment_id,
            patient_id,
            old_slot_id,
            new_slot_id,
            request_id,
        )
        database_committed = True
        metrics = [metric_datum("ReschedulesSucceeded")]
        for changed_slot_id in (old_slot_id, new_slot_id):
            utilization = slot_utilisation_metric(
                connection,
                changed_slot_id,
            )
            if utilization:
                metrics.append(utilization)
        emit_metrics(metrics)

        update_saga_claim(
            execution_id,
            "COMPLETED",
            request_id,
            {"completed_at": datetime.now(timezone.utc).isoformat()},
        )

        event_published = publish_outbox_event(
            connection, event_detail, request_id
        )

        result_body = {
            "message": "Appointment rescheduled successfully",
            "appointment_id": appointment_id,
            "old_slot_id": old_slot_id,
            "new_slot_id": new_slot_id,
            "reschedule_count": int(appointment["reschedule_count"]) + 1,
            "event_published": event_published,
        }

        complete_idempotency(idem_key, result_body, request_id)
        logger.info(
            "RESCHEDULE_SUCCESS request_id=%s execution_id=%s "
            "appointment_id=%s old_slot_id=%s new_slot_id=%s",
            request_id, execution_id, appointment_id, old_slot_id, new_slot_id
        )
        return response(200, result_body)

    except Exception as exc:
        logger.exception(
            "RESCHEDULE_FAILED request_id=%s execution_id=%s "
            "appointment_id=%s old_slot_id=%s new_slot_id=%s",
            request_id, execution_id, appointment_id, old_slot_id, new_slot_id
        )

        compensation_error = None
        if new_slot_claimed and not database_committed:
            try:
                compensate_new_slot(
                    connection, new_slot_id, execution_id, request_id
                )
            except CompensationError as compensation_exc:
                compensation_error = compensation_exc

        if removed_waitlist_entry and not database_committed:
            try:
                restore_waitlist_entry(removed_waitlist_entry)
            except Exception as restore_exc:
                logger.exception(
                    "WAITLIST_RESTORE_FAILED request_id=%s execution_id=%s",
                    request_id,
                    execution_id,
                )
                compensation_error = restore_exc

        if compensation_error:
            try:
                update_saga_claim(
                    execution_id,
                    "COMPENSATION_REQUIRED",
                    request_id,
                    {
                        "recovery_error": str(compensation_error)[:500],
                        "manual_recovery_required": True,
                    },
                )
            except Exception:
                logger.exception(
                    "SAGA_RECOVERY_STATE_UPDATE_FAILED request_id=%s "
                    "execution_id=%s",
                    request_id,
                    execution_id,
                )

            fail_idempotency(
                idem_key, "COMPENSATION_REQUIRED", request_id
            )
            return response(
                500,
                {
                    "code": "RESCHEDULE_COMPENSATION_REQUIRED",
                    "message": (
                        "The reschedule could not be completed and automatic "
                        "recovery failed. Support intervention is required."
                    ),
                    "execution_id": execution_id,
                },
            )

        if saga_claim_created and not database_committed:
            try:
                update_saga_claim(
                    execution_id,
                    "FAILED",
                    request_id,
                    {"failure_reason": str(exc)[:500]},
                )
            except Exception:
                logger.exception("SAGA_FAILURE_STATE_UPDATE_FAILED "
                                 "request_id=%s execution_id=%s",
                                 request_id, execution_id)

        if (
            not reschedule_writes_started
            and is_retryable_pre_write_error(exc)
        ):
            mark_idempotency_retryable(
                idem_key, type(exc).__name__, request_id
            )
        else:
            fail_idempotency(idem_key, type(exc).__name__, request_id)

        if isinstance(exc, (InvalidRequestError,)):
            return response(400, {"message": str(exc)})
        if isinstance(exc, ForbiddenError):
            return response(403, {"message": str(exc)})
        if isinstance(exc, NotFoundError):
            return response(404, {"message": str(exc)})
        if isinstance(exc, ConflictError):
            return response(409, {"message": str(exc)})

        return response(
            500,
            {
                "message": "Unable to reschedule appointment",
                "execution_id": execution_id,
            },
        )

    finally:
        release_patient_lock(connection, patient_lock_name, request_id)


# ---------------------------------------------------------------------------
# GET /patients/me/waitlists
# ---------------------------------------------------------------------------

def handle_get_waitlists(patient_id, request_id, connection):
    if not WAITLIST_TABLE:
        raise RuntimeError("WAITLIST_TABLE_NAME is not configured")

    logger.info(
        "WAITLIST_GET_START request_id=%s patient_id=%s",
        request_id, patient_id
    )

    entries = []
    last_key = None

    while True:
        query_args = {
            "KeyConditionExpression": (
                Key("PK").eq(f"PATIENT#{patient_id}")
                & Key("SK").begins_with("WAITLIST#")
            ),
            "ConsistentRead": True,
        }

        if last_key:
            query_args["ExclusiveStartKey"] = last_key

        result = WAITLIST_TABLE.query(**query_args)
        entries.extend(result.get("Items", []))

        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break

    output = []

    if entries:
        slot_ids = list({
            int(item["slot_id"])
            for item in entries
            if item.get("slot_id") is not None
        })

        slot_details = {}

        if slot_ids:
            placeholders = ", ".join(["%s"] * len(slot_ids))

            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT
                        slot_id,
                        doctor_id,
                        slot_date,
                        start_time,
                        end_time
                    FROM appointment_slot
                    WHERE slot_id IN ({placeholders})
                    """,
                    tuple(slot_ids)
                )

                slot_details = {
                    int(row["slot_id"]): row
                    for row in cursor.fetchall()
                }

        for item in entries:
            slot_id = item.get("slot_id")
            slot = slot_details.get(int(slot_id)) if slot_id is not None else None

            output.append({
                "waitlist_id": item.get("waitlist_id"),
                "patient_id": str(patient_id),
                "slot_id": slot_id,
                "doctor_id": str(slot["doctor_id"]) if slot else None,
                "slot_date": slot["slot_date"].isoformat() if slot else None,
                "start_time": str(slot["start_time"]) if slot else None,
                "end_time": str(slot["end_time"]) if slot else None,
                "joined_at": item.get("joined_at"),
                "status": item.get("status", "WAITING"),
            })

    logger.info(
        "WAITLIST_GET_SUCCESS request_id=%s patient_id=%s count=%s",
        request_id, patient_id, len(output)
    )

    return response(200, {
        "waitlists": output,
        "count": len(output)
    })


# ---------------------------------------------------------------------------
# DELETE /patients/me/waitlists/{waitlistId}
# ---------------------------------------------------------------------------


def handle_delete_waitlist(event, patient_id, request_id):
    if not WAITLIST_TABLE:
        raise RuntimeError("WAITLIST_TABLE_NAME is not configured")

    path_parameters = event.get("pathParameters") or {}
    waitlist_id = path_parameters.get("waitlistId")

    if not waitlist_id:
        raise InvalidRequestError(
            "waitlistId path parameter is required"
        )

    patient_id = str(patient_id)

    match = None
    last_key = None
    while True:
        query_args = {
            "KeyConditionExpression": (
                Key("PK").eq(f"PATIENT#{patient_id}")
                & Key("SK").begins_with("WAITLIST#")
            ),
            "ConsistentRead": True,
        }
        if last_key:
            query_args["ExclusiveStartKey"] = last_key

        result = WAITLIST_TABLE.query(**query_args)
        for item in result.get("Items", []):
            if str(item.get("waitlist_id")) == str(waitlist_id):
                match = item
                break

        if match:
            break

        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break

    if not match:
        raise NotFoundError("Waitlist entry not found")

    if match.get("status") != "WAITING":
        raise InvalidRequestError(
            "Only a waiting entry can be removed at this stage."
        )

    slot_id = str(match["slot_id"])
    doctor_id = str(match["doctor_id"])

    try:
        dynamodb_client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": WAITLIST_TABLE_NAME,
                        "Key": {
                            "PK": {"S": f"PATIENT#{patient_id}"},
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
                    },
                },
                {
                    "Delete": {
                        "TableName": WAITLIST_TABLE_NAME,
                        "Key": {
                            "PK": {"S": match["PK"]},
                            "SK": {"S": match["SK"]},
                        },
                        "ConditionExpression": (
                            "#status = :waiting "
                            "AND waitlist_id = :waitlist_id"
                        ),
                        "ExpressionAttributeNames": {
                            "#status": "status",
                        },
                        "ExpressionAttributeValues": {
                            ":waiting": {"S": "WAITING"},
                            ":waitlist_id": {"S": str(waitlist_id)},
                        },
                    },
                },
            ]
        )

    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == \
                "TransactionCanceledException":
            current = WAITLIST_TABLE.get_item(
                Key={"PK": match["PK"], "SK": match["SK"]},
                ConsistentRead=True,
            ).get("Item")
            if not current:
                raise NotFoundError("Waitlist entry not found") from exc
            if current.get("status") != "WAITING":
                raise InvalidRequestError(
                    "Only a waiting entry can be removed at this stage."
                ) from exc

        logger.exception(
            "Failed to remove waitlist entry. patient_id=%s waitlist_id=%s",
            patient_id,
            waitlist_id
        )
        raise

    logger.info(
        "Waitlist entry removed. patient_id=%s slot_id=%s waitlist_id=%s",
        patient_id,
        slot_id,
        waitlist_id
    )

    return response(
        200,
        {"message": "Waitlist entry removed successfully"}
    )




# ---------------------------------------------------------------------------
# Lambda entry point
# --------------------------------------------------------------------------------------

def lambda_handler(event, context):
    request_id = getattr(context, "aws_request_id", "unknown")
    connection = None
    patient_id = None

    logger.info("REQUEST_RECEIVED request_id=%s", request_id)

    try:
        method = get_http_method(event)
        path = event.get("path") or ""
        logger.info("REQUEST_ROUTING request_id=%s method=%s path=%s",
                    request_id, method, path)

        if method not in ("POST", "GET", "DELETE"):
            return response(405, {"message": "Method not allowed"})

        patient_id = get_patient_id(event)
        logger.info("PATIENT_AUTHENTICATED request_id=%s patient_id=%s",
                    request_id, patient_id)

        if method == "GET":
            connection = get_db_connection(request_id)

            return handle_get_waitlists(
                patient_id,
                request_id,
                connection
            )

        if method == "DELETE":
            return handle_delete_waitlist(event, patient_id, request_id)

        # POST reschedule uses RDS and DynamoDB coordination tables.
        appointment_id = get_appointment_id(event)
        connection = get_db_connection(request_id)
        return handle_reschedule(event, connection, patient_id, request_id)

    except ForbiddenError as exc:
        logger.warning("REQUEST_FORBIDDEN request_id=%s reason=%s",
                       request_id, str(exc))
        return response(403, {"message": str(exc)})

    except InvalidRequestError as exc:
        logger.warning("REQUEST_INVALID request_id=%s reason=%s",
                       request_id, str(exc))
        return response(400, {"message": str(exc)})

    except NotFoundError as exc:
        logger.warning("RESOURCE_NOT_FOUND request_id=%s reason=%s",
                       request_id, str(exc))
        return response(404, {"message": str(exc)})

    except ConflictError as exc:
        logger.warning("REQUEST_CONFLICT request_id=%s reason=%s",
                       request_id, str(exc))
        return response(409, {"message": str(exc)})

    except (MySQLError, BotoCoreError, ClientError):
        if connection:
            connection.rollback()
        logger.exception("AWS_OR_DATABASE_ERROR request_id=%s patient_id=%s",
                         request_id, patient_id)
        return response(500, {"message": "Unable to process the request"})

    except Exception:
        if connection:
            connection.rollback()
        logger.exception("UNEXPECTED_ERROR request_id=%s patient_id=%s",
                         request_id, patient_id)
        return response(500, {"message": "An unexpected error occurred"})

    finally:
        if connection:
            try:
                connection.close()
                logger.info("DB_CONNECTION_CLOSED request_id=%s", request_id)
            except Exception:
                logger.exception("DB_CONNECTION_CLOSE_FAILED request_id=%s",
                                 request_id)
