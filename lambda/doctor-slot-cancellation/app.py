import os
import json
import logging
import boto3
import pymysql

from datetime import date, datetime, time
from decimal import Decimal
from time import sleep
from pymysql.cursors import DictCursor
from botocore.exceptions import BotoCoreError, ClientError
from boto3.dynamodb.conditions import Key
from lambda_metrics import emit_metrics, metric_datum, slot_utilisation_metric


# =========================================================
# LOGGING
# =========================================================

logger = logging.getLogger()
logger.setLevel(logging.INFO)


# =========================================================
# CONFIGURATION
# =========================================================

AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1")
SSM_PREFIX = os.environ.get("SSM_PREFIX", "/medislot/dev")

DB_ENDPOINT_PARAM = f"{SSM_PREFIX}/db/endpoint"
DB_PORT_PARAM = f"{SSM_PREFIX}/db/port"
DB_USERNAME_PARAM = f"{SSM_PREFIX}/db/username"
DB_NAME_PARAM = f"{SSM_PREFIX}/db/name"
DB_SECRET_ARN_PARAM = f"{SSM_PREFIX}/db/secret-arn"

ssm = boto3.client("ssm", region_name=AWS_REGION)
secrets_manager = boto3.client(
    "secretsmanager",
    region_name=AWS_REGION
)


# Unified DynamoDB waitlist table.
dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
dynamodb_client = boto3.client("dynamodb", region_name=AWS_REGION)
sns_client = boto3.client("sns", region_name=AWS_REGION)

WAITLIST_TABLE_NAME = os.environ["WAITLIST_TABLE_NAME"]
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]

waitlist_table = dynamodb.Table(WAITLIST_TABLE_NAME)

ACTIVE_WAITLIST_STATUSES = {"WAITING", "OFFERED"}
ACTIVE_OFFER_STATUSES = {"ACTIVE", "ACCEPTING", "EXPIRING"}
WAITLIST_CLEANUP_MAX_QUERY_PASSES = 6
WAITLIST_CLEANUP_EMPTY_CONFIRMATIONS = 3


# =========================================================
# RESPONSE HELPER
# =========================================================

def json_serializer(value):

    if isinstance(value, (date, datetime, time)):
        return value.isoformat()

    if isinstance(value, Decimal):
        return float(value)

    return str(value)


def response(status_code, body):

    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Access-Control-Allow-Methods": "GET,DELETE,OPTIONS"
        },
        "body": json.dumps(body, default=json_serializer)
    }


# =========================================================
# AWS CONFIGURATION
# =========================================================

def get_ssm_parameter(parameter_name):

    result = ssm.get_parameter(
        Name=parameter_name,
        WithDecryption=True
    )

    return result["Parameter"]["Value"]


def get_database_config():

    endpoint = get_ssm_parameter(DB_ENDPOINT_PARAM)
    port = int(get_ssm_parameter(DB_PORT_PARAM))
    username = get_ssm_parameter(DB_USERNAME_PARAM)
    database = get_ssm_parameter(DB_NAME_PARAM)
    secret_arn = get_ssm_parameter(DB_SECRET_ARN_PARAM)

    secret_response = secrets_manager.get_secret_value(
        SecretId=secret_arn
    )

    secret_value = secret_response.get("SecretString")

    if not secret_value:
        raise ValueError("Database secret is empty.")

    try:
        secret_json = json.loads(secret_value)
        password = secret_json["password"]

    except (json.JSONDecodeError, KeyError):
        password = secret_value

    return {
        "host": endpoint,
        "port": port,
        "user": username,
        "password": password,
        "database": database
    }


# =========================================================
# DATABASE CONNECTION
# =========================================================

def get_db_connection():

    config = get_database_config()

    return pymysql.connect(
        host=config["host"],
        port=config["port"],
        user=config["user"],
        password=config["password"],
        database=config["database"],
        cursorclass=DictCursor,
        connect_timeout=10,
        read_timeout=20,
        write_timeout=20,
        autocommit=False
    )


# =========================================================
# REFUND LEDGER
# =========================================================

def record_full_refund(cursor, appointment):
    """Record a 100% doctor-cancellation refund; this does not transfer money."""
    refund_amount = Decimal(str(appointment["amount"])).quantize(
        Decimal("0.01")
    )
    if refund_amount < 0:
        raise ValueError("Appointment amount cannot be negative.")

    reason = "Your appointment was cancelled by the doctor"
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
            appointment["appointment_id"],
            appointment["patient_id"],
            100,
            refund_amount,
            reason,
        ),
    )

    return {
        "appointmentId": appointment["appointment_id"],
        "patientId": appointment["patient_id"],
        "refundPercent": 100,
        "refundAmount": str(refund_amount),
        "refundStatus": "RECORDED",
        "reason": reason,
    }


# =========================================================
# WAITLIST AND HOLD-OFFER CLEANUP
# =========================================================

def query_all_waitlist_entries(slot_id):
    """Read every waitlist entry for a slot, including all query pages."""
    entries = []
    last_evaluated_key = None
    slot_id = str(slot_id)

    while True:
        params = {
            "IndexName": "slot-join-index",
            "KeyConditionExpression": Key("GSI1PK").eq(f"SLOT#{slot_id}")
        }

        if last_evaluated_key:
            params["ExclusiveStartKey"] = last_evaluated_key

        result = waitlist_table.query(**params)
        entries.extend(result.get("Items", []))
        last_evaluated_key = result.get("LastEvaluatedKey")

        if not last_evaluated_key:
            break

    return entries


def delete_waitlist_entry_transactionally(entry):
    """
    Delete one unified waitlist entry and update its patient counters atomically.

    One entry per transaction keeps each request well below DynamoDB's
    100-action TransactWriteItems limit and makes retries idempotent:
    the conditional waitlist delete prevents a second counter decrement.
    """
    patient_id = str(entry["patient_id"])
    doctor_id = str(entry["doctor_id"])
    status = str(entry.get("status", "")).upper()
    entry_key = {
        "PK": {"S": str(entry["PK"])},
        "SK": {"S": str(entry["SK"])}
    }

    if status in ACTIVE_WAITLIST_STATUSES:
        transact_items = [
            {
                "Delete": {
                    "TableName": WAITLIST_TABLE_NAME,
                    "Key": entry_key,
                    "ConditionExpression": (
                        "attribute_exists(PK) AND "
                        "#status IN (:waiting, :offered)"
                    ),
                    "ExpressionAttributeNames": {
                        "#status": "status"
                    },
                    "ExpressionAttributeValues": {
                        ":waiting": {"S": "WAITING"},
                        ":offered": {"S": "OFFERED"}
                    }
                }
            },
            {
                "Update": {
                    "TableName": WAITLIST_TABLE_NAME,
                    "Key": {
                        "PK": {"S": f"PATIENT#{patient_id}"},
                        "SK": {"S": "META#WAITLIST_COUNTER"}
                    },
                    "UpdateExpression": (
                        "SET #total = #total - :one, "
                        "#by_doctor.#doctor = "
                        "#by_doctor.#doctor - :one"
                    ),
                    "ConditionExpression": (
                        "#total >= :one AND #by_doctor.#doctor >= :one"
                    ),
                    "ExpressionAttributeNames": {
                        "#total": "total_active",
                        "#by_doctor": "active_by_doctor",
                        "#doctor": doctor_id
                    },
                    "ExpressionAttributeValues": {
                        ":one": {"N": "1"}
                    }
                }
            }
        ]
    else:
        transact_items = [
            {
                "Delete": {
                    "TableName": WAITLIST_TABLE_NAME,
                    "Key": entry_key,
                    "ConditionExpression": "attribute_exists(PK)"
                }
            }
        ]

    try:
        dynamodb_client.transact_write_items(
            TransactItems=transact_items
        )
        return status in ACTIVE_WAITLIST_STATUSES

    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code != "TransactionCanceledException":
            raise

        current_entry = waitlist_table.get_item(
            Key={
                "PK": str(entry["PK"]),
                "SK": str(entry["SK"])
            },
            ConsistentRead=True
        ).get("Item")

        if not current_entry:
            # Another workflow already removed this entry and adjusted its
            # counter in the same transaction.
            return None

        current_status = str(current_entry.get("status", "")).upper()
        if (
            status in ACTIVE_WAITLIST_STATUSES
            and current_status not in ACTIVE_WAITLIST_STATUSES
        ):
            # A terminal entry is not counted. Remove it without decrementing
            # the counter, which the other workflow has already adjusted.
            try:
                dynamodb_client.transact_write_items(
                    TransactItems=[
                        {
                            "Delete": {
                                "TableName": WAITLIST_TABLE_NAME,
                                "Key": entry_key,
                                "ConditionExpression": (
                                    "attribute_exists(PK)"
                                )
                            }
                        }
                    ]
                )
                return False
            except ClientError as retry_exc:
                if retry_exc.response.get("Error", {}).get("Code") != \
                        "TransactionCanceledException":
                    raise

                latest_entry = waitlist_table.get_item(
                    Key={
                        "PK": str(entry["PK"]),
                        "SK": str(entry["SK"])
                    },
                    ConsistentRead=True
                ).get("Item")

                if not latest_entry:
                    return None

                raise

        raise


def cleanup_waitlist_for_slot(slot_id, request_id):
    """
    Remove all waitlist entries for the cancelled slot.

    Each entry deletion and (when applicable) patient-counter decrement are
    one DynamoDB transaction. The slot's offer metadata is part of the entry,
    so deleting the entry also removes its DynamoDB offer state.
    """
    slot_id = str(slot_id)

    logger.info(
        "Starting waitlist cleanup. slot_id=%s request_id=%s",
        slot_id,
        request_id
    )

    entries_deleted = 0
    active_counters_decremented = 0
    offers_deleted = 0
    released_patient_ids = set()
    empty_confirmations = 0
    query_passes = 0

    while (
        query_passes < WAITLIST_CLEANUP_MAX_QUERY_PASSES
        and empty_confirmations < WAITLIST_CLEANUP_EMPTY_CONFIRMATIONS
    ):
        query_passes += 1
        entries = query_all_waitlist_entries(slot_id)

        if not entries:
            empty_confirmations += 1
            if empty_confirmations < WAITLIST_CLEANUP_EMPTY_CONFIRMATIONS:
                sleep(0.5)
            continue

        empty_confirmations = 0

        for entry in entries:
            was_active = delete_waitlist_entry_transactionally(entry)

            if was_active is None:
                continue

            entries_deleted += 1
            released_patient_ids.add(str(entry["patient_id"]))

            if was_active:
                active_counters_decremented += 1
                if (
                    str(entry.get("status", "")).upper() == "OFFERED"
                    and str(entry.get("offer_status", "")).upper()
                    in ACTIVE_OFFER_STATUSES
                ):
                    offers_deleted += 1

    cleanup_complete = (
        empty_confirmations >= WAITLIST_CLEANUP_EMPTY_CONFIRMATIONS
    )
    if not cleanup_complete:
        logger.warning(
            "Waitlist cleanup did not reach repeated empty GSI queries. "
            "Retry/reconciliation is required. slot_id=%s request_id=%s",
            slot_id,
            request_id
        )

    result = {
        "patientsReleased": len(released_patient_ids),
        "entriesDeleted": entries_deleted,
        "activeCountersDecremented": active_counters_decremented,
        "offersDeleted": offers_deleted,
        "cleanupComplete": cleanup_complete
    }

    logger.info(
        "Waitlist cleanup completed. slot_id=%s entries_deleted=%s "
        "patients_released=%s offers_deleted=%s request_id=%s",
        slot_id,
        entries_deleted,
        len(released_patient_ids),
        offers_deleted,
        request_id
    )

    return result


def publish_slot_cancellation_notification(
    doctor_id,
    slot,
    cancelled_count,
    holds_released,
    cleanup_complete,
    request_id
):
    """Send an SNS email notification for a committed slot cancellation."""
    message = "\n".join([
        "A doctor cancelled an appointment slot in MediSlot.",
        "",
        f"Doctor ID: {doctor_id}",
        f"Slot ID: {slot['slot_id']}",
        f"Date: {slot['slot_date']}",
        f"Start time: {slot['start_time']}",
        f"End time: {slot['end_time']}",
        f"Booked appointments cancelled: {cancelled_count}",
        f"Active holds released: {holds_released}",
        (
            "Waitlist cleanup: complete"
            if cleanup_complete
            else "Waitlist cleanup: pending"
        ),
        f"Request ID: {request_id}"
    ])

    try:
        result = sns_client.publish(
            TopicArn=SNS_TOPIC_ARN,
            Subject="MediSlot doctor slot cancellation",
            Message=message
        )
        logger.info(
            "Slot cancellation email published to SNS. slot_id=%s "
            "message_id=%s request_id=%s",
            slot["slot_id"],
            result.get("MessageId"),
            request_id
        )
        emit_metrics([metric_datum("NotificationsDispatched")])
        return {
            "status": "SENT",
            "messageId": result.get("MessageId")
        }

    except (BotoCoreError, ClientError):
        logger.exception(
            "Could not publish slot cancellation email. slot_id=%s "
            "request_id=%s",
            slot["slot_id"],
            request_id
        )
        return {"status": "FAILED"}


# =========================================================
# CANCEL SLOT
# =========================================================

def preview_doctor_slot(doctor_id, slot_id):
    connection = None
    try:
        connection = get_db_connection()
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    slot_id,
                    slot_date,
                    start_time,
                    end_time,
                    status,
                    capacity,
                    booked_count,
                    held_count
                FROM appointment_slot
                WHERE slot_id = %s
                  AND doctor_id = %s
                """,
                (slot_id, doctor_id),
            )
            slot = cursor.fetchone()
            if not slot:
                return {
                    "success": False,
                    "statusCode": 404,
                    "message": "Slot not found for this doctor.",
                }

            cursor.execute(
                """
                SELECT
                    a.appointment_id,
                    a.patient_id,
                    p.name AS patient_name,
                    a.amount
                FROM appointments a
                INNER JOIN patients p
                    ON p.patient_id = a.patient_id
                WHERE a.slot_id = %s
                  AND a.status = 'BOOKED'
                ORDER BY a.appointment_id
                """,
                (slot_id,),
            )
            appointments = cursor.fetchall()

            cursor.execute(
                """
                SELECT COUNT(*) AS n
                FROM appointment_slot_holds
                WHERE slot_id = %s
                  AND status = 'ACTIVE'
                """,
                (slot_id,),
            )
            active_holds = int(cursor.fetchone()["n"])

        waitlist_entries = query_all_waitlist_entries(slot_id)
        active_waitlist_entries = [
            entry
            for entry in waitlist_entries
            if str(entry.get("status", "")).upper()
            in ACTIVE_WAITLIST_STATUSES
        ]
        return {
            "success": True,
            "statusCode": 200,
            "slot": {
                "slotId": slot["slot_id"],
                "date": slot["slot_date"],
                "startTime": slot["start_time"],
                "endTime": slot["end_time"],
                "status": slot["status"],
                "capacity": slot["capacity"],
            },
            "appointments": [
                {
                    "appointmentId": row["appointment_id"],
                    "patientId": row["patient_id"],
                    "patientName": row["patient_name"],
                    "amount": row["amount"],
                }
                for row in appointments
            ],
            "appointmentIds": [
                row["appointment_id"] for row in appointments
            ],
            "holds": {"active": active_holds},
            "waitlist": {
                "active": len(active_waitlist_entries),
                "entries": len(waitlist_entries),
            },
        }
    finally:
        if connection:
            connection.close()


def cancel_doctor_slot(
    doctor_id,
    slot_id,
    request_id,
    expected_appointment_ids=None,
    expected_active_holds=None,
):
    """
    Cancel a doctor's slot and booked appointments in one MySQL transaction.
    Release SQL holds in that same transaction, then clean DynamoDB waitlist
    data. If DynamoDB cleanup fails, the slot remains CLOSED and the response
    reports cleanupPending so the operation can safely be retried.
    """

    connection = None

    try:
        connection = get_db_connection()

        with connection.cursor() as cursor:
            # ---------------------------------------------
            # STEP 1: START TRANSACTION
            # ---------------------------------------------

            connection.begin()

            # ---------------------------------------------
            # STEP 2: LOCK SLOT
            # ---------------------------------------------

            cursor.execute(
                """
                SELECT
                    slot_id,
                    doctor_id,
                    slot_date,
                    start_time,
                    end_time,
                    status,
                    capacity,
                    booked_count,
                    held_count
                FROM appointment_slot
                WHERE slot_id = %s
                  AND doctor_id = %s
                FOR UPDATE
                """,
                (slot_id, doctor_id)
            )

            slot = cursor.fetchone()

            if not slot:
                connection.rollback()
                return {
                    "success": False,
                    "statusCode": 404,
                    "message": "Slot not found for this doctor."
                }

            was_already_closed = str(slot["status"]).upper() == "CLOSED"

            # Do not return early for an already-closed slot. A previous
            # attempt may have closed MySQL successfully but failed during
            # DynamoDB cleanup. Continuing makes the operation retryable.

            # ---------------------------------------------
            # STEP 3: LOCK BOOKED APPOINTMENTS
            # ---------------------------------------------

            cursor.execute(
                """
                SELECT
                    appointment_id,
                    patient_id,
                    slot_id,
                    status,
                    amount
                FROM appointments
                WHERE slot_id = %s
                  AND status = 'BOOKED'
                FOR UPDATE
                """,
                (slot_id,)
            )

            booked_appointments = cursor.fetchall()

            if expected_appointment_ids is not None:
                current_ids = sorted(
                    int(row["appointment_id"])
                    for row in booked_appointments
                )
                if current_ids != sorted(expected_appointment_ids):
                    connection.rollback()
                    return {
                        "success": False,
                        "statusCode": 409,
                        "code": "SLOT_IMPACT_CHANGED",
                        "message": (
                            "Appointments changed after the preview. "
                            "Review the updated impact before confirming."
                        ),
                        "appointmentIds": current_ids,
                    }

            # ---------------------------------------------
            # STEP 4: CLOSE THE SLOT
            # ---------------------------------------------

            cursor.execute(
                """
                UPDATE appointment_slot
                SET status = 'CLOSED',
                    version = version + 1
                WHERE slot_id = %s
                  AND doctor_id = %s
                  AND status <> 'CLOSED'
                """,
                (slot_id, doctor_id)
            )

            # ---------------------------------------------
            # STEP 5: CANCEL BOOKED APPOINTMENTS
            # ---------------------------------------------

            cancelled_count = 0

            if booked_appointments:
                cursor.execute(
                    """
                    UPDATE appointments
                    SET status = 'CANCELLED'
                    WHERE slot_id = %s
                      AND status = 'BOOKED'
                    """,
                    (slot_id,)
                )

                cancelled_count = cursor.rowcount

            if cancelled_count != len(booked_appointments):
                raise RuntimeError(
                    "Not all booked appointments were cancelled."
                )

            refund_results = []

            for appointment in booked_appointments:
                refund_results.append(
                    record_full_refund(cursor, appointment)
                )

            # ---------------------------------------------
            # STEP 6: RELEASE ACTIVE SQL HOLDS
            # ---------------------------------------------

            cursor.execute(
                """
                SELECT offer_id
                FROM appointment_slot_holds
                WHERE slot_id = %s
                  AND status = 'ACTIVE'
                FOR UPDATE
                """,
                (slot_id,)
            )

            active_holds = cursor.fetchall()
            holds_released = len(active_holds)
            if (
                expected_active_holds is not None
                and holds_released != expected_active_holds
            ):
                connection.rollback()
                return {
                    "success": False,
                    "statusCode": 409,
                    "code": "SLOT_IMPACT_CHANGED",
                    "message": (
                        "Active holds changed after the preview. "
                        "Review the updated impact before confirming."
                    ),
                    "appointmentIds": [
                        int(row["appointment_id"])
                        for row in booked_appointments
                    ],
                    "activeHolds": holds_released,
                }

            if holds_released:
                cursor.execute(
                    """
                    UPDATE appointment_slot_holds
                    SET status = 'RELEASED'
                    WHERE slot_id = %s
                      AND status = 'ACTIVE'
                    """,
                    (slot_id,)
                )

                if cursor.rowcount != holds_released:
                    raise RuntimeError(
                        "Not all active slot holds could be released."
                    )

                cursor.execute(
                    """
                    UPDATE appointment_slot
                    SET held_count = held_count - %s,
                        version = version + 1
                    WHERE slot_id = %s
                      AND held_count >= %s
                    """,
                    (holds_released, slot_id, holds_released)
                )

                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "Active holds were released but held_count "
                        "could not be reconciled."
                    )

            # ---------------------------------------------
            # STEP 7: COMMIT MYSQL TRANSACTION
            # ---------------------------------------------

            connection.commit()

            logger.info(
                "MySQL slot cancellation committed. doctor_id=%s "
                "slot_id=%s cancelled_appointments=%s holds_released=%s "
                "request_id=%s",
                doctor_id,
                slot_id,
                cancelled_count,
                holds_released,
                request_id
            )

        metrics = []
        if cancelled_count:
            metrics.append(metric_datum(
                "CancellationsByTier",
                cancelled_count,
                dimensions={"Tier": "FULL"},
            ))
        refund_total = sum(
            (Decimal(str(refund["refundAmount"])) for refund in refund_results),
            Decimal("0"),
        )
        if refund_total:
            metrics.append(metric_datum(
                "RefundAmountTotal",
                refund_total,
                "None",
            ))
        utilization = slot_utilisation_metric(connection, slot_id)
        if utilization:
            metrics.append(utilization)
        emit_metrics(metrics)

        # ---------------------------------------------
        # STEP 8: CLEAN DYNAMODB WAITLIST AND OFFERS
        # ---------------------------------------------

        try:
            waitlist_cleanup = cleanup_waitlist_for_slot(
                slot_id,
                request_id
            )

        except Exception:
            # MySQL is already committed. Do not pretend it rolled back.
            # Keep the slot CLOSED and report that DynamoDB cleanup needs
            # a retry/reconciliation.
            logger.exception(
                "Slot is CLOSED but DynamoDB waitlist cleanup failed. "
                "Cleanup must be retried. doctor_id=%s slot_id=%s "
                "request_id=%s",
                doctor_id,
                slot_id,
                request_id
            )

            waitlist_cleanup = {
                "patientsReleased": 0,
                "entriesDeleted": 0,
                "activeCountersDecremented": 0,
                "offersDeleted": 0,
                "cleanupComplete": False
            }

        refund_recorded = len(refund_results)
        cleanup_complete = waitlist_cleanup["cleanupComplete"]
        notification = (
            {"status": "SKIPPED", "reason": "Slot was already closed"}
            if was_already_closed
            else publish_slot_cancellation_notification(
                doctor_id,
                slot,
                cancelled_count,
                holds_released,
                cleanup_complete,
                request_id
            )
        )

        if cleanup_complete:
            message = (
                "Slot cancelled successfully. Booked appointments were "
                "cancelled, full refund entries were recorded, active holds "
                "were released, and waitlist patients were removed. "
                "No payment transfer was made."
            )
        else:
            message = (
                "Slot was cancelled and MySQL changes were committed, "
                "but waitlist cleanup is pending. Retry/reconciliation is "
                "required. No payment transfer was made."
            )

        return {
            "success": True,
            "statusCode": 200,
            "message": message,
            "cleanupPending": not cleanup_complete,
            "slot": {
                "slotId": slot["slot_id"],
                "date": slot["slot_date"],
                "startTime": slot["start_time"],
                "endTime": slot["end_time"],
                "status": "CLOSED",
                "wasAlreadyClosed": was_already_closed
            },
            "appointments": {
                "cancelled": cancelled_count
            },
            "refunds": {
                "total": len(booked_appointments),
                "recorded": refund_recorded,
                "moneyTransferred": False,
                "details": refund_results
            },
            "holds": {
                "released": holds_released
            },
            "waitlistCleanup": waitlist_cleanup,
            "notification": notification
        }

    except Exception:
        if connection:
            connection.rollback()
        raise

    finally:
        if connection:
            connection.close()


# =========================================================
# LAMBDA HANDLER
# =========================================================

def lambda_handler(event, context):

    request_id = getattr(
        context,
        "aws_request_id",
        "unknown"
    )

    logger.info(
        "Doctor slot cancellation request received. request_id=%s",
        request_id
    )

    try:

        # ---------------------------------------------
        # STEP 1: HTTP METHOD VALIDATION
        # ---------------------------------------------

        http_method = event.get("httpMethod")

        if http_method == "OPTIONS":
            return response(200, {"message": "OK"})

        if http_method not in {"GET", "DELETE"}:

            return response(405, {
                "message": "Method not allowed."
            })

        # ---------------------------------------------
        # STEP 2: ROUTE VALIDATION
        # ---------------------------------------------

        resource = event.get("resource")

        if resource and resource != "/doctors/me/slots/{slotId}":

            return response(404, {
                "message": "Route not found."
            })

        # ---------------------------------------------
        # STEP 3: AUTHORIZATION
        # ---------------------------------------------

        authorizer = (
            event.get("requestContext", {})
            .get("authorizer", {})
        )

        doctor_id = authorizer.get("userId")
        role = authorizer.get("role")

        if not doctor_id:

            logger.warning(
                "Missing doctor identity in authorizer context. "
                "request_id=%s",
                request_id
            )

            return response(401, {
                "message": "Unauthorized."
            })

        if not role or str(role).lower() != "doctor":

            logger.warning(
                "Non-doctor attempted slot cancellation. "
                "request_id=%s",
                request_id
            )

            return response(403, {
                "message": "Only doctors can cancel their slots."
            })

        # ---------------------------------------------
        # STEP 4: SLOT ID VALIDATION
        # ---------------------------------------------

        path_parameters = event.get("pathParameters") or {}

        slot_id = path_parameters.get("slotId")

        if not slot_id:

            return response(400, {
                "message": "slotId is required."
            })

        try:

            slot_id = int(slot_id)

            if slot_id <= 0:
                raise ValueError()

        except (ValueError, TypeError):

            return response(400, {
                "message": "slotId must be a positive integer."
            })

        logger.info(
            "Processing slot cancellation. doctor_id=%s "
            "slot_id=%s request_id=%s",
            doctor_id,
            slot_id,
            request_id
        )

        if http_method == "GET":
            result = preview_doctor_slot(doctor_id, slot_id)
            status_code = result.pop("statusCode")
            return response(status_code, result)

        try:
            body = json.loads(event.get("body") or "{}")
        except (json.JSONDecodeError, TypeError):
            return response(400, {"message": "Invalid JSON request body."})
        if not isinstance(body, dict) or body.get("confirmed") is not True:
            return response(
                400,
                {"message": "Explicit confirmation is required to cancel a slot."},
            )
        expected_appointment_ids = body.get("expectedAppointmentIds")
        if not isinstance(expected_appointment_ids, list):
            return response(
                400,
                {"message": "expectedAppointmentIds must be an array."},
            )
        try:
            expected_appointment_ids = [
                int(appointment_id)
                for appointment_id in expected_appointment_ids
            ]
        except (TypeError, ValueError):
            return response(
                400,
                {"message": "expectedAppointmentIds must contain integers."},
            )
        if any(appointment_id <= 0 for appointment_id in expected_appointment_ids):
            return response(
                400,
                {"message": "expectedAppointmentIds must contain positive integers."},
            )
        expected_active_holds = body.get("expectedActiveHolds")
        if (
            isinstance(expected_active_holds, bool)
            or not isinstance(expected_active_holds, int)
            or expected_active_holds < 0
        ):
            return response(
                400,
                {"message": "expectedActiveHolds must be a non-negative integer."},
            )

        # ---------------------------------------------
        # STEP 5: CANCEL SLOT
        # ---------------------------------------------

        result = cancel_doctor_slot(
            doctor_id,
            slot_id,
            request_id,
            expected_appointment_ids,
            expected_active_holds,
        )

        status_code = result.pop("statusCode")

        return response(status_code, result)

    except pymysql.err.OperationalError:

        logger.exception(
            "Database operational error during slot cancellation. "
            "request_id=%s",
            request_id
        )

        return response(503, {
            "message": "Database temporarily unavailable."
        })

    except pymysql.MySQLError:

        logger.exception(
            "MySQL error during slot cancellation. request_id=%s",
            request_id
        )

        return response(500, {
            "message": "Failed to cancel the slot."
        })

    except ClientError:

        logger.exception(
            "AWS configuration error during slot cancellation. "
            "request_id=%s",
            request_id
        )

        return response(500, {
            "message": "Unable to initialize database connection."
        })

    except Exception:

        logger.exception(
            "Unexpected error during slot cancellation. "
            "request_id=%s",
            request_id
        )

        return response(500, {
            "message": "An unexpected error occurred."
        })