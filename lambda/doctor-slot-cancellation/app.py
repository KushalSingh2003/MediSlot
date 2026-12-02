
# import os
# import json
# import logging
# import boto3
# import pymysql

# from datetime import date, datetime, time
# from decimal import Decimal
# from pymysql.cursors import DictCursor
# from botocore.exceptions import ClientError


# # =========================================================
# # LOGGING
# # =========================================================

# logger = logging.getLogger()
# logger.setLevel(logging.INFO)


# # =========================================================
# # CONFIGURATION
# # =========================================================

# AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1")
# SSM_PREFIX = os.environ.get("SSM_PREFIX", "/medislot/dev")

# DB_ENDPOINT_PARAM = f"{SSM_PREFIX}/db/endpoint"
# DB_PORT_PARAM = f"{SSM_PREFIX}/db/port"
# DB_USERNAME_PARAM = f"{SSM_PREFIX}/db/username"
# DB_NAME_PARAM = f"{SSM_PREFIX}/db/name"
# DB_SECRET_ARN_PARAM = f"{SSM_PREFIX}/db/secret-arn"

# ssm = boto3.client("ssm", region_name=AWS_REGION)
# secrets_manager = boto3.client(
#     "secretsmanager",
#     region_name=AWS_REGION
# )


# # =========================================================
# # RESPONSE HELPER
# # =========================================================

# def json_serializer(value):

#     if isinstance(value, (date, datetime, time)):
#         return value.isoformat()

#     if isinstance(value, Decimal):
#         return float(value)

#     return str(value)


# def response(status_code, body):

#     return {
#         "statusCode": status_code,
#         "headers": {
#             "Content-Type": "application/json",
#             "Access-Control-Allow-Origin": "*",
#             "Access-Control-Allow-Headers": "Content-Type,Authorization",
#             "Access-Control-Allow-Methods": "DELETE,OPTIONS"
#         },
#         "body": json.dumps(body, default=json_serializer)
#     }


# # =========================================================
# # AWS CONFIGURATION
# # =========================================================

# def get_ssm_parameter(parameter_name):

#     result = ssm.get_parameter(
#         Name=parameter_name,
#         WithDecryption=True
#     )

#     return result["Parameter"]["Value"]


# def get_database_config():

#     endpoint = get_ssm_parameter(DB_ENDPOINT_PARAM)
#     port = int(get_ssm_parameter(DB_PORT_PARAM))
#     username = get_ssm_parameter(DB_USERNAME_PARAM)
#     database = get_ssm_parameter(DB_NAME_PARAM)
#     secret_arn = get_ssm_parameter(DB_SECRET_ARN_PARAM)

#     secret_response = secrets_manager.get_secret_value(
#         SecretId=secret_arn
#     )

#     secret_value = secret_response.get("SecretString")

#     if not secret_value:
#         raise ValueError("Database secret is empty.")

#     try:
#         secret_json = json.loads(secret_value)
#         password = secret_json["password"]

#     except (json.JSONDecodeError, KeyError):
#         password = secret_value

#     return {
#         "host": endpoint,
#         "port": port,
#         "user": username,
#         "password": password,
#         "database": database
#     }


# # =========================================================
# # DATABASE CONNECTION
# # =========================================================

# def get_db_connection():

#     config = get_database_config()

#     return pymysql.connect(
#         host=config["host"],
#         port=config["port"],
#         user=config["user"],
#         password=config["password"],
#         database=config["database"],
#         cursorclass=DictCursor,
#         connect_timeout=10,
#         read_timeout=20,
#         write_timeout=20,
#         autocommit=False
#     )


# # =========================================================
# # REFUND LEDGER
# # =========================================================

# def record_full_refund(cursor, appointment):
#     """Record a 100% doctor-cancellation refund; this does not transfer money."""
#     refund_amount = Decimal(str(appointment["amount"])).quantize(
#         Decimal("0.01")
#     )
#     if refund_amount < 0:
#         raise ValueError("Appointment amount cannot be negative.")

#     reason = "Your appointment was cancelled by the doctor"
#     cursor.execute(
#         """
#         INSERT INTO refund_ledger (
#             appointment_id,
#             patient_id,
#             refund_percent,
#             refund_amount,
#             reason
#         )
#         VALUES (%s, %s, %s, %s, %s)
#         """,
#         (
#             appointment["appointment_id"],
#             appointment["patient_id"],
#             100,
#             refund_amount,
#             reason,
#         ),
#     )

#     return {
#         "appointmentId": appointment["appointment_id"],
#         "patientId": appointment["patient_id"],
#         "refundPercent": 100,
#         "refundAmount": str(refund_amount),
#         "refundStatus": "RECORDED",
#         "reason": reason,
#     }


# # =========================================================
# # CANCEL SLOT
# # =========================================================

# def cancel_doctor_slot(doctor_id, slot_id):

#     connection = None

#     try:

#         connection = get_db_connection()

#         with connection.cursor() as cursor:

#             # ---------------------------------------------
#             # STEP 1: START TRANSACTION
#             # ---------------------------------------------

#             connection.begin()

#             # ---------------------------------------------
#             # STEP 2: LOCK SLOT
#             # ---------------------------------------------

#             cursor.execute(
#                 """
#                 SELECT
#                     slot_id,
#                     doctor_id,
#                     slot_date,
#                     start_time,
#                     end_time,
#                     status,
#                     capacity,
#                     booked_count
#                 FROM appointment_slot
#                 WHERE slot_id = %s
#                   AND doctor_id = %s
#                 FOR UPDATE
#                 """,
#                 (slot_id, doctor_id)
#             )

#             slot = cursor.fetchone()

#             if not slot:

#                 connection.rollback()

#                 return {
#                     "success": False,
#                     "statusCode": 404,
#                     "message": "Slot not found for this doctor."
#                 }

#             # ---------------------------------------------
#             # STEP 3: CHECK SLOT STATUS
#             # ---------------------------------------------

#             if slot["status"] == "CLOSED":

#                 connection.rollback()

#                 return {
#                     "success": False,
#                     "statusCode": 409,
#                     "message": "This slot is already closed."
#                 }

#             # ---------------------------------------------
#             # STEP 4: LOCK BOOKED APPOINTMENTS
#             # ---------------------------------------------

#             cursor.execute(
#                 """
#                 SELECT
#                     appointment_id,
#                     patient_id,
#                     slot_id,
#                     status,
#                     amount
#                 FROM appointments
#                 WHERE slot_id = %s
#                   AND status = 'BOOKED'
#                 FOR UPDATE
#                 """,
#                 (slot_id,)
#             )

#             booked_appointments = cursor.fetchall()

#             # ---------------------------------------------
#             # STEP 5: CLOSE THE SLOT
#             # ---------------------------------------------

#             cursor.execute(
#                 """
#                 UPDATE appointment_slot
#                 SET status = 'CLOSED'
#                 WHERE slot_id = %s
#                   AND doctor_id = %s
#                 """,
#                 (slot_id, doctor_id)
#             )

#             # ---------------------------------------------
#             # STEP 6: CANCEL BOOKED APPOINTMENTS
#             # ---------------------------------------------

#             cancelled_count = 0

#             if booked_appointments:

#                 cursor.execute(
#                     """
#                     UPDATE appointments
#                     SET status = 'CANCELLED'
#                     WHERE slot_id = %s
#                       AND status = 'BOOKED'
#                     """,
#                     (slot_id,)
#                 )

#                 cancelled_count = cursor.rowcount

#             refund_results = []

#             if cancelled_count != len(booked_appointments):
#                 raise RuntimeError(
#                     "Not all booked appointments were cancelled."
#                 )

#             for appointment in booked_appointments:
#                 refund_results.append(
#                     record_full_refund(cursor, appointment)
#                 )

#             # ---------------------------------------------
#             # STEP 7: COMMIT TRANSACTION
#             # ---------------------------------------------

#             connection.commit()

#             logger.info(
#                 "Slot cancellation committed. doctor_id=%s "
#                 "slot_id=%s cancelled_appointments=%s",
#                 doctor_id,
#                 slot_id,
#                 cancelled_count
#             )

#         refund_recorded = len(refund_results)

#         # ---------------------------------------------
#         # STEP 8: BUILD RESPONSE
#         # ---------------------------------------------

#         return {
#             "success": True,
#             "statusCode": 200,
#             "message": (
#                 "Slot cancelled and full refund entries recorded. "
#                 "No payment transfer was made."
#             ),
#             "slot": {
#                 "slotId": slot["slot_id"],
#                 "date": slot["slot_date"],
#                 "startTime": slot["start_time"],
#                 "endTime": slot["end_time"],
#                 "status": "CLOSED"
#             },
#             "appointments": {
#                 "cancelled": cancelled_count
#             },
#             "refunds": {
#                 "total": len(booked_appointments),
#                 "recorded": refund_recorded,
#                 "moneyTransferred": False,
#                 "details": refund_results
#             }
#         }

#     except Exception:

#         if connection:
#             connection.rollback()

#         raise

#     finally:

#         if connection:
#             connection.close()


# # =========================================================
# # LAMBDA HANDLER
# # =========================================================

# def lambda_handler(event, context):

#     request_id = getattr(
#         context,
#         "aws_request_id",
#         "unknown"
#     )

#     logger.info(
#         "Doctor slot cancellation request received. request_id=%s",
#         request_id
#     )

#     try:

#         # ---------------------------------------------
#         # STEP 1: HTTP METHOD VALIDATION
#         # ---------------------------------------------

#         http_method = event.get("httpMethod")

#         if http_method == "OPTIONS":
#             return response(200, {"message": "OK"})

#         if http_method != "DELETE":

#             return response(405, {
#                 "message": "Method not allowed."
#             })

#         # ---------------------------------------------
#         # STEP 2: ROUTE VALIDATION
#         # ---------------------------------------------

#         resource = event.get("resource")

#         if resource and resource != "/doctors/me/slots/{slotId}":

#             return response(404, {
#                 "message": "Route not found."
#             })

#         # ---------------------------------------------
#         # STEP 3: AUTHORIZATION
#         # ---------------------------------------------

#         authorizer = (
#             event.get("requestContext", {})
#             .get("authorizer", {})
#         )

#         doctor_id = authorizer.get("userId")
#         role = authorizer.get("role")

#         if not doctor_id:

#             logger.warning(
#                 "Missing doctor identity in authorizer context. "
#                 "request_id=%s",
#                 request_id
#             )

#             return response(401, {
#                 "message": "Unauthorized."
#             })

#         if not role or str(role).lower() != "doctor":

#             logger.warning(
#                 "Non-doctor attempted slot cancellation. "
#                 "request_id=%s",
#                 request_id
#             )

#             return response(403, {
#                 "message": "Only doctors can cancel their slots."
#             })

#         # ---------------------------------------------
#         # STEP 4: SLOT ID VALIDATION
#         # ---------------------------------------------

#         path_parameters = event.get("pathParameters") or {}

#         slot_id = path_parameters.get("slotId")

#         if not slot_id:

#             return response(400, {
#                 "message": "slotId is required."
#             })

#         try:

#             slot_id = int(slot_id)

#             if slot_id <= 0:
#                 raise ValueError()

#         except (ValueError, TypeError):

#             return response(400, {
#                 "message": "slotId must be a positive integer."
#             })

#         logger.info(
#             "Processing slot cancellation. doctor_id=%s "
#             "slot_id=%s request_id=%s",
#             doctor_id,
#             slot_id,
#             request_id
#         )

#         # ---------------------------------------------
#         # STEP 5: CANCEL SLOT
#         # ---------------------------------------------

#         result = cancel_doctor_slot(
#             doctor_id,
#             slot_id
#         )

#         status_code = result.pop("statusCode")

#         return response(status_code, result)

#     except pymysql.err.OperationalError:

#         logger.exception(
#             "Database operational error during slot cancellation. "
#             "request_id=%s",
#             request_id
#         )

#         return response(503, {
#             "message": "Database temporarily unavailable."
#         })

#     except pymysql.MySQLError:

#         logger.exception(
#             "MySQL error during slot cancellation. request_id=%s",
#             request_id
#         )

#         return response(500, {
#             "message": "Failed to cancel the slot."
#         })

#     except ClientError:

#         logger.exception(
#             "AWS configuration error during slot cancellation. "
#             "request_id=%s",
#             request_id
#         )

#         return response(500, {
#             "message": "Unable to initialize database connection."
#         })

#     except Exception:

#         logger.exception(
#             "Unexpected error during slot cancellation. "
#             "request_id=%s",
#             request_id
#         )

#         return response(500, {
#             "message": "An unexpected error occurred."
#         })

import os
import json
import logging
import boto3
import pymysql

from datetime import date, datetime, time
from decimal import Decimal
from pymysql.cursors import DictCursor
from botocore.exceptions import ClientError
from boto3.dynamodb.conditions import Key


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


# DynamoDB tables used by the waitlist workflow.
dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
dynamodb_client = boto3.client("dynamodb", region_name=AWS_REGION)

WAITLIST_TABLE_NAME = os.environ["WAITLIST_TABLE_NAME"]
WAITLIST_COUNTER_TABLE_NAME = os.environ["WAITLIST_COUNTER_TABLE_NAME"]
PATIENT_SLOT_WAITLIST_TABLE_NAME = os.environ["PATIENT_SLOT_WAITLIST_TABLE_NAME"]
HOLD_OFFERS_TABLE_NAME = os.environ["HOLD_OFFERS_TABLE_NAME"]

waitlist_table = dynamodb.Table(WAITLIST_TABLE_NAME)
waitlist_counter_table = dynamodb.Table(WAITLIST_COUNTER_TABLE_NAME)
patient_slot_waitlist_table = dynamodb.Table(PATIENT_SLOT_WAITLIST_TABLE_NAME)
hold_offers_table = dynamodb.Table(HOLD_OFFERS_TABLE_NAME)

ACTIVE_WAITLIST_STATUSES = {"WAITING", "OFFERED"}
ACTIVE_OFFER_STATUSES = {"ACTIVE", "ACCEPTING", "EXPIRING"}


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
            "Access-Control-Allow-Methods": "DELETE,OPTIONS"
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
            "KeyConditionExpression": Key("slot_id").eq(slot_id)
        }

        if last_evaluated_key:
            params["ExclusiveStartKey"] = last_evaluated_key

        result = waitlist_table.query(**params)
        entries.extend(result.get("Items", []))
        last_evaluated_key = result.get("LastEvaluatedKey")

        if not last_evaluated_key:
            break

    return entries


def query_all_hold_offers(slot_id):
    """Read every hold offer for a slot through the slot-index GSI."""
    offers = []
    last_evaluated_key = None
    slot_id = str(slot_id)

    while True:
        params = {
            "IndexName": "slot-index",
            "KeyConditionExpression": Key("slot_id").eq(slot_id)
        }

        if last_evaluated_key:
            params["ExclusiveStartKey"] = last_evaluated_key

        result = hold_offers_table.query(**params)
        offers.extend(result.get("Items", []))
        last_evaluated_key = result.get("LastEvaluatedKey")

        if not last_evaluated_key:
            break

    return offers


def delete_waitlist_entry_transactionally(entry, slot_id):
    """
    Delete one waitlist entry and its uniqueness record atomically.
    Decrement active_count only for WAITING/OFFERED entries.

    One entry per transaction keeps each request well below DynamoDB's
    100-action TransactWriteItems limit and makes retries idempotent:
    the conditional waitlist delete prevents a second counter decrement.
    """
    patient_id = str(entry["patient_id"])
    joined_key = str(entry["joined_key"])
    slot_id = str(slot_id)
    status = str(entry.get("status", "")).upper()

    transact_items = [
        {
            "Delete": {
                "TableName": WAITLIST_TABLE_NAME,
                "Key": {
                    "slot_id": {"S": slot_id},
                    "joined_key": {"S": joined_key}
                },
                "ConditionExpression": "attribute_exists(joined_key)"
            }
        },
        {
            "Delete": {
                "TableName": PATIENT_SLOT_WAITLIST_TABLE_NAME,
                "Key": {
                    "patient_slot_key": {
                        "S": f"{patient_id}#{slot_id}"
                    }
                }
            }
        }
    ]

    if status in ACTIVE_WAITLIST_STATUSES:
        transact_items.append(
            {
                "Update": {
                    "TableName": WAITLIST_COUNTER_TABLE_NAME,
                    "Key": {
                        "patient_id": {"S": patient_id}
                    },
                    "UpdateExpression": (
                        "SET active_count = active_count - :one"
                    ),
                    "ConditionExpression": "active_count >= :one",
                    "ExpressionAttributeValues": {
                        ":one": {"N": "1"}
                    }
                }
            }
        )

    dynamodb_client.transact_write_items(
        TransactItems=transact_items
    )

    return status in ACTIVE_WAITLIST_STATUSES


def delete_active_hold_offer(offer):
    """
    Delete only live/in-progress offers.
    Accepted or otherwise terminal offers are retained as audit history.
    """
    offer_id = str(offer["offer_id"])
    status = str(offer.get("status", "")).upper()

    if status not in ACTIVE_OFFER_STATUSES:
        return False

    try:
        hold_offers_table.delete_item(
            Key={"offer_id": offer_id},
            ConditionExpression="#status IN (:active, :accepting, :expiring)",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":active": "ACTIVE",
                ":accepting": "ACCEPTING",
                ":expiring": "EXPIRING"
            }
        )
        return True

    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")

        if error_code == "ConditionalCheckFailedException":
            # Another workflow may have accepted/expired the offer first.
            logger.warning(
                "Hold offer changed before cleanup; retaining current state. "
                "offer_id=%s",
                offer_id
            )
            return False

        raise


def cleanup_waitlist_for_slot(slot_id, request_id):
    """
    Remove all waitlist entries for the cancelled slot.

    Each entry's deletion, uniqueness-key deletion and (when applicable)
    patient counter decrement are one DynamoDB transaction. Offers are
    then deleted if they are still ACTIVE/ACCEPTING/EXPIRING.

    The function is safe to retry after a partial failure: already-deleted
    entries are no longer returned by the next query.
    """
    slot_id = str(slot_id)

    logger.info(
        "Starting waitlist cleanup. slot_id=%s request_id=%s",
        slot_id,
        request_id
    )

    entries = query_all_waitlist_entries(slot_id)
    entries_deleted = 0
    active_counters_decremented = 0
    released_patient_ids = set()

    for entry in entries:
        was_active = delete_waitlist_entry_transactionally(
            entry,
            slot_id
        )

        entries_deleted += 1
        released_patient_ids.add(str(entry["patient_id"]))

        if was_active:
            active_counters_decremented += 1

    offers = query_all_hold_offers(slot_id)
    offers_deleted = 0

    for offer in offers:
        if delete_active_hold_offer(offer):
            offers_deleted += 1

    result = {
        "patientsReleased": len(released_patient_ids),
        "entriesDeleted": entries_deleted,
        "activeCountersDecremented": active_counters_decremented,
        "offersDeleted": offers_deleted,
        "cleanupComplete": True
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


# =========================================================
# CANCEL SLOT
# =========================================================

def cancel_doctor_slot(doctor_id, slot_id, request_id):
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
            "waitlistCleanup": waitlist_cleanup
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

        if http_method != "DELETE":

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

        # ---------------------------------------------
        # STEP 5: CANCEL SLOT
        # ---------------------------------------------

        result = cancel_doctor_slot(
            doctor_id,
            slot_id,
            request_id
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