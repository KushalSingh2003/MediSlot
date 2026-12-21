import os
import json
import logging
import re
from datetime import date
from decimal import Decimal

import boto3
import pymysql
from pymysql.cursors import DictCursor
from botocore.exceptions import BotoCoreError, ClientError
from boto3.dynamodb.conditions import Key
from lambda_metrics import emit_metrics, metric_datum, slot_utilisation_metric



# =========================================================
# 1. LOGGING AND CONFIGURATION
# =========================================================

logger = logging.getLogger()
logger.setLevel(logging.INFO)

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
dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
dynamodb_client = boto3.client(
    "dynamodb",
    region_name=AWS_REGION
)
sns_client = boto3.client("sns", region_name=AWS_REGION)

WAITLIST_TABLE_NAME = os.environ["WAITLIST_TABLE_NAME"]
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]
waitlist_table = dynamodb.Table(WAITLIST_TABLE_NAME)

ACTIVE_WAITLIST_STATUSES = {"WAITING", "OFFERED"}
ACTIVE_OFFER_STATUSES = {"ACTIVE", "ACCEPTING", "EXPIRING"}


# =========================================================
# 2. RESPONSE HELPERS
# =========================================================

def json_serializer(value):
    if isinstance(value, date):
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
            "Access-Control-Allow-Methods": "GET,POST,DELETE,OPTIONS"
        },
        "body": json.dumps(body, default=json_serializer)
    }


# =========================================================
# 3. DATABASE CONFIGURATION
# =========================================================

def get_ssm_parameter(parameter_name):
    logger.info(
        "Retrieving database configuration parameter: %s",
        parameter_name
    )

    result = ssm.get_parameter(
        Name=parameter_name,
        WithDecryption=True
    )

    return result["Parameter"]["Value"]


def get_database_config():
    logger.info("Loading database configuration from AWS.")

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

    logger.info("Database configuration loaded successfully.")

    return {
        "host": endpoint,
        "port": port,
        "user": username,
        "password": password,
        "database": database
    }


def get_db_connection(autocommit=True):
    config = get_database_config()

    connection = pymysql.connect(
        host=config["host"],
        port=config["port"],
        user=config["user"],
        password=config["password"],
        database=config["database"],
        cursorclass=DictCursor,
        connect_timeout=10,
        read_timeout=20,
        write_timeout=20,
        autocommit=autocommit
    )

    logger.info("MySQL database connection established.")

    return connection


# =========================================================
# 4. VALIDATION
# =========================================================

def validate_blackout_date(value):
    if not isinstance(value, str):
        return None

    value = value.strip()

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None

    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def get_doctor_id(event, request_id):
    authorizer = (
        event.get("requestContext", {})
        .get("authorizer", {})
    )

    user_id = authorizer.get("userId")
    role = authorizer.get("role")

    if not user_id:
        logger.warning(
            "Missing userId in authorizer context. request_id=%s",
            request_id
        )

        return None, response(401, {
            "message": "Unauthorized."
        })

    if not role or str(role).lower() != "doctor":
        logger.warning(
            "Non-doctor attempted to access blackout API. "
            "role=%s request_id=%s",
            role,
            request_id
        )

        return None, response(403, {
            "message": "Only doctors can access this resource."
        })

    logger.info(
        "Doctor authorization successful. doctor_id=%s request_id=%s",
        user_id,
        request_id
    )

    return user_id, None


# =========================================================
# 5. GET BLACKOUT DATES
# =========================================================

def get_blackouts(doctor_id, request_id):
    connection = None

    logger.info(
        "Fetching blackout dates. doctor_id=%s request_id=%s",
        doctor_id,
        request_id
    )

    try:
        connection = get_db_connection()

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    id AS blackoutId,
                    blackout_date AS blackoutDate
                FROM blackout
                WHERE doctor_id = %s
                ORDER BY blackout_date ASC
                """,
                (doctor_id,)
            )

            rows = cursor.fetchall()

        blackouts = [
            {
                "blackoutId": row["blackoutId"],
                "blackoutDate": row["blackoutDate"]
            }
            for row in rows
        ]

        logger.info(
            "Blackout dates fetched successfully. "
            "doctor_id=%s count=%d request_id=%s",
            doctor_id,
            len(blackouts),
            request_id
        )

        return response(200, {
            "message": "Doctor blackout dates fetched successfully.",
            "totalBlackouts": len(blackouts),
            "blackouts": blackouts
        })

    finally:
        if connection:
            connection.close()
            logger.info(
                "Database connection closed after fetching blackouts. "
                "request_id=%s",
                request_id
            )
# =========================================================
# CLEANUP WAITLIST ENTRIES FOR BLACKOUT SLOTS
# =========================================================


def delete_slot_waitlist_entries(slot_id, doctor_id, cursor, request_id):
    """
    Deletes EVERYTHING tied to a slot's waitlist as one all-or-nothing unit.

    Atomicity design:
      * MySQL changes are made first on the caller's cursor and are NOT
        committed here.
      * All DynamoDB changes go into ONE transact_write_items call, which is
        atomic by itself, and it runs LAST.
      * Any failure raises. The caller must rollback its MySQL connection on
        exception and commit only after this function returns.
      * Every DynamoDB action is conditioned on the state we read, so if
        anything changed in between (status moved, offer created or expired),
        the whole DynamoDB transaction is cancelled and the caller rolls back.
    """

    slot_id_str = str(slot_id)

    logger.info(
        "Starting complete waitlist cleanup. slot_id=%s request_id=%s",
        slot_id_str,
        request_id
    )

    # -------------------------------------------------
    # STEP 1: GET ALL WAITLIST ENTRIES FOR THIS SLOT
    # The unified table's slot GSI is eventually consistent.
    # -------------------------------------------------

    waitlist_entries = []
    result = waitlist_table.query(
        IndexName="slot-join-index",
        KeyConditionExpression=Key("GSI1PK").eq(f"SLOT#{slot_id_str}")
    )
    waitlist_entries.extend(result.get("Items", []))

    while result.get("LastEvaluatedKey"):
        result = waitlist_table.query(
            IndexName="slot-join-index",
            KeyConditionExpression=Key("GSI1PK").eq(
                f"SLOT#{slot_id_str}"
            ),
            ExclusiveStartKey=result["LastEvaluatedKey"]
        )
        waitlist_entries.extend(result.get("Items", []))

    logger.info(
        "Found records for slot. slot_id=%s waitlist=%d",
        slot_id_str,
        len(waitlist_entries)
    )

    # -------------------------------------------------
    # STEP 2: PREPARE DYNAMODB TRANSACTION
    # -------------------------------------------------

    transact_items = []
    active_entries_by_patient = {}
    active_count_decremented = 0
    active_offers_deleted = 0

    for entry in waitlist_entries:

        patient_id = str(entry["patient_id"])
        raw_status = entry.get("status")
        status = str(raw_status or "").upper()

        # Delete waitlist entry, only if it is still in the state we read.
        # If the status changed meanwhile, the whole transaction is cancelled
        # (otherwise the counter decrement below could be wrong).
        waitlist_delete = {
            "Delete": {
                "TableName": waitlist_table.name,
                "Key": {
                    "PK": {"S": str(entry["PK"])},
                    "SK": {"S": str(entry["SK"])}
                }
            }
        }

        if raw_status is not None:
            waitlist_delete["Delete"]["ConditionExpression"] = "#s = :status"
            waitlist_delete["Delete"]["ExpressionAttributeNames"] = {
                "#s": "status"
            }
            waitlist_delete["Delete"]["ExpressionAttributeValues"] = {
                ":status": {"S": str(raw_status)}
            }
        else:
            waitlist_delete["Delete"]["ConditionExpression"] = (
                "attribute_not_exists(#s)"
            )
            waitlist_delete["Delete"]["ExpressionAttributeNames"] = {
                "#s": "status"
            }

        transact_items.append(waitlist_delete)

        # Decrement counter only for active entries
        if status in ACTIVE_WAITLIST_STATUSES:
            entry_doctor_id = str(entry["doctor_id"])
            if entry_doctor_id != str(doctor_id):
                raise ValueError(
                    "Waitlist entry doctor does not match the blackout owner."
                )

            active_entries_by_patient[patient_id] = (
                active_entries_by_patient.get(patient_id, 0) + 1
            )
            active_count_decremented += 1

            if (
                status == "OFFERED"
                and str(entry.get("offer_status", "")).upper()
                in ACTIVE_OFFER_STATUSES
            ):
                active_offers_deleted += 1

    # One counter update per patient avoids targeting the same item more than
    # once in a DynamoDB transaction when multiple slots are in the blackout.
    for patient_id, decrement in active_entries_by_patient.items():
        transact_items.append({
            "Update": {
                "TableName": waitlist_table.name,
                "Key": {
                    "PK": {"S": f"PATIENT#{patient_id}"},
                    "SK": {"S": "META#WAITLIST_COUNTER"}
                },
                "UpdateExpression": (
                    "SET #total = #total - :count, "
                    "#by_doctor.#doctor = "
                    "#by_doctor.#doctor - :count"
                ),
                "ConditionExpression": (
                    "#total >= :count AND #by_doctor.#doctor >= :count"
                ),
                "ExpressionAttributeNames": {
                    "#total": "total_active",
                    "#by_doctor": "active_by_doctor",
                    "#doctor": str(doctor_id)
                },
                "ExpressionAttributeValues": {
                    ":count": {"N": str(decrement)}
                }
            }
        })

    # DynamoDB TransactWriteItems supports a maximum of 100 actions.
    # This check runs BEFORE any write, so nothing is changed if it fails.
    if len(transact_items) > 100:

        raise ValueError(
            f"Too many DynamoDB transaction actions for slot {slot_id_str}: "
            f"{len(transact_items)}. Cleanup must be split into a "
            "recovery-safe workflow."
        )

    # -------------------------------------------------
    # STEP 3: RELEASE ACTIVE HOLDS IN MYSQL TRANSACTION
    # (uncommitted: the caller commits or rolls back)
    # -------------------------------------------------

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

    active_sql_holds = cursor.fetchall()

    released_hold_count = len(active_sql_holds)

    if released_hold_count > 0:

        cursor.execute(
            """
            UPDATE appointment_slot_holds
            SET status = 'RELEASED'
            WHERE slot_id = %s
              AND status = 'ACTIVE'
            """,
            (slot_id,)
        )

        if cursor.rowcount != released_hold_count:
            raise RuntimeError(
                f"Could not release all active holds for slot {slot_id_str}"
            )

        cursor.execute(
            """
            UPDATE appointment_slot
            SET held_count = held_count - %s
            WHERE slot_id = %s
              AND held_count >= %s
            """,
            (
                released_hold_count,
                slot_id,
                released_hold_count
            )
        )

        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Could not correctly update held_count for slot {slot_id_str}"
            )

    # -------------------------------------------------
    # STEP 4: EXECUTE DYNAMODB TRANSACTION (LAST)
    # All-or-nothing. If it fails, nothing was applied in DynamoDB and the
    # exception makes the caller roll back the MySQL changes from Step 4.
    # -------------------------------------------------

    if transact_items:

        try:
            dynamodb_client.transact_write_items(
                TransactItems=transact_items
            )

        except ClientError as exc:

            logger.exception(
                "DynamoDB cleanup transaction failed. Nothing was applied in "
                "DynamoDB; MySQL changes must be rolled back by the caller. "
                "slot_id=%s actions=%d reasons=%s request_id=%s",
                slot_id_str,
                len(transact_items),
                exc.response.get("CancellationReasons"),
                request_id
            )

            raise

    logger.info(
        "Complete waitlist cleanup completed. "
        "slot_id=%s waitlist_deleted=%d "
        "active_counters_decremented=%d "
        "offers_deleted=%d holds_released=%d request_id=%s",
        slot_id_str,
        len(waitlist_entries),
        active_count_decremented,
        active_offers_deleted,
        released_hold_count,
        request_id
    )

    return {
        "waitlistDeleted": len(waitlist_entries),
        "activeCountersDecremented": active_count_decremented,
        "offersDeleted": active_offers_deleted,
        "holdsReleased": released_hold_count
    }


# =========================================================
# 6. CREATE BLACKOUT AND CANCEL APPOINTMENTS
# =========================================================

def publish_blackout_notification(
    doctor_id,
    blackout_id,
    blackout_date,
    slot_details,
    cancelled_count,
    waitlist_cleanup,
    request_id
):
    """Email the blackout and affected-slot summary through SNS."""
    if slot_details:
        slot_lines = [
            (
                f"- Slot {slot['slotId']}: {slot['date']} "
                f"{slot['startTime']}-{slot['endTime']} (CLOSED)"
            )
            for slot in slot_details
        ]
    else:
        slot_lines = ["- No generated slots existed for this date."]

    message = "\n".join([
        "A doctor blackout was created in MediSlot.",
        "",
        f"Doctor ID: {doctor_id}",
        f"Blackout ID: {blackout_id}",
        f"Blackout date: {blackout_date}",
        f"Appointments cancelled: {cancelled_count}",
        f"Waitlist entries removed: {waitlist_cleanup['waitlistDeleted']}",
        (
            "Active waitlist offers closed: "
            f"{waitlist_cleanup['offersDeleted']}"
        ),
        f"Active slot holds released: {waitlist_cleanup['holdsReleased']}",
        "",
        "Slots closed:",
        *slot_lines,
        "",
        f"Request ID: {request_id}"
    ])

    try:
        result = sns_client.publish(
            TopicArn=SNS_TOPIC_ARN,
            Subject=f"MediSlot blackout created: {blackout_date}",
            Message=message
        )
        logger.info(
            "Blackout notification published to SNS. blackout_id=%s "
            "message_id=%s request_id=%s",
            blackout_id,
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
            "Could not publish blackout notification. "
            "blackout_id=%s request_id=%s",
            blackout_id,
            request_id
        )
        return {"status": "FAILED"}


def preview_blackout(doctor_id, blackout_date, request_id):
    connection = None
    try:
        connection = get_db_connection()
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id
                FROM blackout
                WHERE doctor_id = %s
                  AND blackout_date = %s
                """,
                (doctor_id, blackout_date),
            )
            if cursor.fetchone():
                return response(409, {
                    "code": "BLACKOUT_ALREADY_EXISTS",
                    "message": "This date is already marked unavailable.",
                })

            cursor.execute(
                """
                SELECT
                    slot_id,
                    slot_date,
                    start_time,
                    end_time,
                    status,
                    held_count
                FROM appointment_slot
                WHERE doctor_id = %s
                  AND slot_date = %s
                ORDER BY start_time, slot_id
                """,
                (doctor_id, blackout_date),
            )
            slots = cursor.fetchall()
            slot_ids = [row["slot_id"] for row in slots]
            appointments = []
            if slot_ids:
                placeholders = ", ".join(["%s"] * len(slot_ids))
                cursor.execute(
                    f"""
                    SELECT
                        a.appointment_id,
                        a.patient_id,
                        p.name AS patient_name,
                        a.slot_id,
                        s.start_time,
                        s.end_time
                    FROM appointments a
                    INNER JOIN appointment_slot s
                        ON s.slot_id = a.slot_id
                    INNER JOIN patients p
                        ON p.patient_id = a.patient_id
                    WHERE a.slot_id IN ({placeholders})
                      AND a.status = 'BOOKED'
                    ORDER BY s.start_time, a.appointment_id
                    """,
                    tuple(slot_ids),
                )
                appointments = cursor.fetchall()

        return response(200, {
            "success": True,
            "preview": True,
            "blackoutDate": blackout_date,
            "slots": [
                {
                    "slotId": row["slot_id"],
                    "date": row["slot_date"],
                    "startTime": row["start_time"],
                    "endTime": row["end_time"],
                    "heldCount": row["held_count"],
                }
                for row in slots
            ],
            "slotIds": slot_ids,
            "appointments": [
                {
                    "appointmentId": row["appointment_id"],
                    "patientId": row["patient_id"],
                    "patientName": row["patient_name"],
                    "slotId": row["slot_id"],
                    "startTime": row["start_time"],
                    "endTime": row["end_time"],
                }
                for row in appointments
            ],
            "appointmentIds": [
                row["appointment_id"] for row in appointments
            ],
            "holds": sum(int(row["held_count"]) for row in slots),
        })
    finally:
        if connection:
            connection.close()


def create_blackout(
    doctor_id,
    blackout_date,
    request_id,
    expected_slot_ids=None,
    expected_appointment_ids=None,
):
    connection = None
    transaction_committed = False

    logger.info(
        "Starting blackout creation. doctor_id=%s date=%s request_id=%s",
        doctor_id,
        blackout_date,
        request_id
    )

    try:
        connection = get_db_connection(autocommit=False)

        logger.info(
            "Starting blackout database transaction. request_id=%s",
            request_id
        )

        with connection.cursor() as cursor:

            # -------------------------------------------------
            # STEP 1: INSERT BLACKOUT
            # -------------------------------------------------

            logger.info(
                "Creating blackout record. doctor_id=%s date=%s",
                doctor_id,
                blackout_date
            )

            cursor.execute(
                """
                INSERT INTO blackout (
                    doctor_id,
                    blackout_date
                )
                VALUES (%s, %s)
                """,
                (doctor_id, blackout_date)
            )

            blackout_id = cursor.lastrowid

            logger.info(
                "Blackout record inserted. blackout_id=%s request_id=%s",
                blackout_id,
                request_id
            )

            # -------------------------------------------------
            # STEP 2: LOCK ALL SLOTS FOR THAT DATE
            # -------------------------------------------------

            logger.info(
                "Locking doctor's slots. doctor_id=%s date=%s",
                doctor_id,
                blackout_date
            )

            cursor.execute(
                """
                SELECT
                    slot_id,
                    slot_date,
                    start_time,
                    end_time,
                    status
                FROM appointment_slot
                WHERE doctor_id = %s
                  AND slot_date = %s
                FOR UPDATE
                """,
                (doctor_id, blackout_date)
            )

            slots = cursor.fetchall()

            slot_ids = [
                row["slot_id"]
                for row in slots
            ]
            slot_details = [
                {
                    "slotId": row["slot_id"],
                    "date": row["slot_date"],
                    "startTime": row["start_time"],
                    "endTime": row["end_time"],
                    "status": "CLOSED"
                }
                for row in slots
            ]

            logger.info(
                "Slots retrieved and locked. doctor_id=%s "
                "date=%s total_slots=%d request_id=%s",
                doctor_id,
                blackout_date,
                len(slot_ids),
                request_id
            )

            if (
                expected_slot_ids is not None
                and not slot_ids
                and (expected_slot_ids or expected_appointment_ids)
            ):
                connection.rollback()
                return response(409, {
                    "code": "BLACKOUT_IMPACT_CHANGED",
                    "message": (
                        "Slots or appointments changed after the preview. "
                        "Review the updated impact."
                    ),
                })

            cancelled_count = 0
            cancelled_appointment_ids = []
            booked_appointments = []
            refund_results = []
            closed_slot_count = 0
            waitlist_cleanup = {
                "waitlistDeleted": 0,
                "activeCountersDecremented": 0,
                "offersDeleted": 0,
                "holdsReleased": 0
            }

            # -------------------------------------------------
            # STEP 3: LOCK AND IDENTIFY BOOKED APPOINTMENTS
            # -------------------------------------------------

            if slot_ids:

                placeholders = ",".join(
                    ["%s"] * len(slot_ids)
                )

                logger.info(
                    "Finding booked appointments for blackout. "
                    "doctor_id=%s slot_count=%d request_id=%s",
                    doctor_id,
                    len(slot_ids),
                    request_id
                )

                cursor.execute(
                    f"""
                    SELECT
                        appointment_id,
                        patient_id,
                        slot_id,
                        amount
                    FROM appointments
                    WHERE slot_id IN ({placeholders})
                      AND status = 'BOOKED'
                    FOR UPDATE
                    """,
                    tuple(slot_ids)
                )

                booked_appointments = cursor.fetchall()

                if expected_slot_ids is not None:
                    actual_slot_ids = sorted(int(slot_id) for slot_id in slot_ids)
                    actual_appointment_ids = sorted(
                        int(row["appointment_id"])
                        for row in booked_appointments
                    )
                    if (
                        actual_slot_ids != sorted(expected_slot_ids)
                        or actual_appointment_ids
                        != sorted(expected_appointment_ids or [])
                    ):
                        connection.rollback()
                        return response(409, {
                            "code": "BLACKOUT_IMPACT_CHANGED",
                            "message": (
                                "Slots or appointments changed after the "
                                "preview. Review the updated impact."
                            ),
                        })

                cancelled_appointment_ids = [
                    row["appointment_id"]
                    for row in booked_appointments
                ]

                logger.info(
                    "Booked appointments identified. "
                    "doctor_id=%s booked_count=%d request_id=%s",
                    doctor_id,
                    len(booked_appointments),
                    request_id
                )

                # -------------------------------------------------
                # STEP 4: CANCEL BOOKED APPOINTMENTS
                # -------------------------------------------------

                if cancelled_appointment_ids:

                    logger.info(
                        "Cancelling booked appointments. "
                        "doctor_id=%s count=%d request_id=%s",
                        doctor_id,
                        len(cancelled_appointment_ids),
                        request_id
                    )

                    cursor.execute(
                        f"""
                        UPDATE appointments
                        SET status = 'CANCELLED'
                        WHERE appointment_id IN (
                            {",".join(["%s"] * len(cancelled_appointment_ids))}
                        )
                          AND status = 'BOOKED'
                        """,
                        tuple(cancelled_appointment_ids)
                    )

                    cancelled_count = cursor.rowcount

                    logger.info(
                        "Appointment cancellation completed. "
                        "doctor_id=%s cancelled_count=%d request_id=%s",
                        doctor_id,
                        cancelled_count,
                        request_id
                    )

                else:
                    logger.info(
                        "No booked appointments found for this date. "
                        "doctor_id=%s date=%s request_id=%s",
                        doctor_id,
                        blackout_date,
                        request_id
                    )

                # -------------------------------------------------
                # STEP 4A: RECORD FULL REFUNDS IN THE SAME TRANSACTION
                # -------------------------------------------------

                if cancelled_count != len(booked_appointments):
                    raise RuntimeError(
                        "Not all booked appointments were cancelled."
                    )

                for appointment in booked_appointments:
                    refund_amount = Decimal(
                        str(appointment["amount"])
                    ).quantize(Decimal("0.01"))
                    if refund_amount < 0:
                        raise ValueError(
                            "Appointment amount cannot be negative."
                        )

                    reason = "The doctor has marked this date as unavailable"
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

                    refund_results.append({
                        "appointmentId": appointment["appointment_id"],
                        "patientId": appointment["patient_id"],
                        "refundPercent": 100,
                        "refundAmount": str(refund_amount),
                        "refundStatus": "RECORDED",
                        "reason": reason,
                    })

                # -------------------------------------------------
                # STEP 5: CLOSE ALL SLOTS
                # -------------------------------------------------

                logger.info(
                    "Closing slots for blackout date. "
                    "doctor_id=%s date=%s request_id=%s",
                    doctor_id,
                    blackout_date,
                    request_id
                )

                cursor.execute(
                    f"""
                    UPDATE appointment_slot
                    SET status = 'CLOSED'
                    WHERE slot_id IN ({placeholders})
                      AND status <> 'CLOSED'
                    """,
                    tuple(slot_ids)
                )

                closed_slot_count = cursor.rowcount
                # -------------------------------------------------
# STEP 5A: CLEAN UP WAITLISTS FOR ALL CLOSED SLOTS
# -------------------------------------------------

                for slot_id in slot_ids:

                    cleanup_result = delete_slot_waitlist_entries(
                        slot_id,
                        doctor_id,
                        cursor,
                        request_id
                    )

                    waitlist_cleanup["waitlistDeleted"] += (
                        cleanup_result["waitlistDeleted"]
                    )

                    waitlist_cleanup["activeCountersDecremented"] += (
                        cleanup_result["activeCountersDecremented"]
                    )

                    waitlist_cleanup["offersDeleted"] += (
                        cleanup_result["offersDeleted"]
                    )

                    waitlist_cleanup["holdsReleased"] += (
                        cleanup_result["holdsReleased"]
                    )

                logger.info(
                    "Slot closure completed. "
                    "doctor_id=%s closed_count=%d request_id=%s",
                    doctor_id,
                    closed_slot_count,
                    request_id
                )

            else:
                logger.info(
                    "No generated slots found for blackout date. "
                    "doctor_id=%s date=%s request_id=%s",
                    doctor_id,
                    blackout_date,
                    request_id
                )

        # -----------------------------------------------------
        # STEP 6: COMMIT TRANSACTION
        # -----------------------------------------------------

        logger.info(
            "Committing blackout transaction. "
            "doctor_id=%s blackout_id=%s request_id=%s",
            doctor_id,
            blackout_id,
            request_id
        )

        connection.commit()
        transaction_committed = True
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
        for slot_id in slot_ids:
            utilization = slot_utilisation_metric(connection, slot_id)
            if utilization:
                metrics.append(utilization)
        emit_metrics(metrics)
        notification = publish_blackout_notification(
            doctor_id,
            blackout_id,
            blackout_date,
            slot_details,
            cancelled_count,
            waitlist_cleanup,
            request_id
        )

        logger.info(
            "Blackout transaction committed successfully. "
            "doctor_id=%s blackout_id=%s date=%s "
            "cancelled_appointments=%d closed_slots=%d request_id=%s",
            doctor_id,
            blackout_id,
            blackout_date,
            cancelled_count,
            closed_slot_count,
            request_id
        )

        return response(201, {
            "success": True,
            "message": (
                "Blackout created; associated appointments were cancelled "
                "and full refund entries were recorded in the ledger. "
                "No payment transfer was made."
            ),
            "blackout": {
                "blackoutId": blackout_id,
                "blackoutDate": blackout_date
            },
            "slots": {
                "totalFound": len(slot_ids),
                "closed": closed_slot_count,
                "details": slot_details
            },
            "appointments": {
                "cancelled": cancelled_count,
                "appointmentIds": cancelled_appointment_ids
            },
            "refunds": {
                "total": len(booked_appointments),
                "recorded": len(refund_results),
                "moneyTransferred": False,
                "details": refund_results
            },
            "waitlistCleanup": waitlist_cleanup,
            "notification": notification
        })

    except Exception:
        if connection and not transaction_committed:
            logger.exception(
                "Blackout transaction failed. Rolling back. "
                "doctor_id=%s date=%s request_id=%s",
                doctor_id,
                blackout_date,
                request_id
            )

            connection.rollback()

            logger.warning(
                "Blackout transaction rolled back. "
                "doctor_id=%s date=%s request_id=%s",
                doctor_id,
                blackout_date,
                request_id
            )

        raise

    finally:
        if connection:
            connection.close()

            logger.info(
                "Database connection closed after blackout creation. "
                "request_id=%s",
                request_id
            )


# =========================================================
# 7. DELETE BLACKOUT
# =========================================================

def delete_blackout(doctor_id, blackout_id, request_id):
    connection = None

    logger.info(
        "Deleting blackout. doctor_id=%s blackout_id=%s request_id=%s",
        doctor_id,
        blackout_id,
        request_id
    )

    try:
        connection = get_db_connection()

        with connection.cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM blackout
                WHERE id = %s
                  AND doctor_id = %s
                """,
                (blackout_id, doctor_id)
            )

            deleted_count = cursor.rowcount

        if deleted_count == 0:
            logger.warning(
                "Blackout not found for deletion. "
                "doctor_id=%s blackout_id=%s request_id=%s",
                doctor_id,
                blackout_id,
                request_id
            )

            return response(404, {
                "message": "Blackout date not found."
            })

        logger.info(
            "Blackout deleted successfully. "
            "doctor_id=%s blackout_id=%s request_id=%s",
            doctor_id,
            blackout_id,
            request_id
        )

        return response(200, {
            "success": True,
            "message": "Blackout date deleted successfully.",
            "blackoutId": blackout_id,
            "note": "Previously closed slots and cancelled appointments are not automatically restored."
        })

    finally:
        if connection:
            connection.close()

            logger.info(
                "Database connection closed after blackout deletion. "
                "request_id=%s",
                request_id
            )


# =========================================================
# 8. LAMBDA HANDLER
# =========================================================

def lambda_handler(event, context):
    request_id = getattr(
        context,
        "aws_request_id",
        "unknown"
    )

    logger.info(
        "Doctor blackout request received. request_id=%s",
        request_id
    )

    try:

        # -------------------------------------------------
        # HTTP METHOD VALIDATION
        # -------------------------------------------------

        http_method = event.get("httpMethod")

        logger.info(
            "Request method received. method=%s request_id=%s",
            http_method,
            request_id
        )

        if http_method == "OPTIONS":
            logger.info(
                "CORS preflight request received. request_id=%s",
                request_id
            )

            return response(200, {
                "message": "OK"
            })

        if http_method not in {"GET", "POST", "DELETE"}:
            logger.warning(
                "Unsupported HTTP method. method=%s request_id=%s",
                http_method,
                request_id
            )

            return response(405, {
                "message": "Method not allowed."
            })

        # -------------------------------------------------
        # ROUTE VALIDATION
        # -------------------------------------------------

        resource = event.get("resource")

        allowed_resources = {
            "/doctors/me/blackouts",
            "/doctors/me/blackouts/{blackoutId}"
        }

        if resource and resource not in allowed_resources:
            logger.warning(
                "Invalid resource requested. resource=%s request_id=%s",
                resource,
                request_id
            )

            return response(404, {
                "message": "Route not found."
            })

        # -------------------------------------------------
        # AUTHORIZATION
        # -------------------------------------------------

        doctor_id, auth_error = get_doctor_id(
            event,
            request_id
        )

        if auth_error:
            return auth_error

        # -------------------------------------------------
        # GET BLACKOUTS
        # -------------------------------------------------

        if http_method == "GET":

            if resource and resource != "/doctors/me/blackouts":
                return response(404, {
                    "message": "Route not found."
                })

            return get_blackouts(
                doctor_id,
                request_id
            )

        # -------------------------------------------------
        # CREATE BLACKOUT
        # -------------------------------------------------

        if http_method == "POST":

            if resource and resource != "/doctors/me/blackouts":
                return response(404, {
                    "message": "Route not found."
                })

            logger.info(
                "Processing create blackout request. "
                "doctor_id=%s request_id=%s",
                doctor_id,
                request_id
            )

            try:
                body = json.loads(event.get("body") or "{}")
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Invalid JSON body received. request_id=%s",
                    request_id
                )

                return response(400, {
                    "message": "Invalid JSON request body."
                })

            blackout_date = validate_blackout_date(
                body.get("blackoutDate")
            )

            if not blackout_date:
                logger.warning(
                    "Invalid blackout date received. "
                    "doctor_id=%s request_id=%s",
                    doctor_id,
                    request_id
                )

                return response(400, {
                    "message": "A valid blackoutDate is required in YYYY-MM-DD format."
                })

            logger.info(
                "Blackout date validated. doctor_id=%s date=%s request_id=%s",
                doctor_id,
                blackout_date,
                request_id
            )

            if body.get("preview") is True:
                return preview_blackout(
                    doctor_id,
                    blackout_date,
                    request_id,
                )

            if body.get("confirmed") is not True:
                return response(400, {
                    "message": "Explicit confirmation is required to add a blackout.",
                })

            raw_slot_ids = body.get("expectedSlotIds")
            raw_appointment_ids = body.get("expectedAppointmentIds")
            if not isinstance(raw_slot_ids, list) or not isinstance(
                raw_appointment_ids, list
            ):
                return response(400, {
                    "message": (
                        "expectedSlotIds and expectedAppointmentIds must be arrays."
                    ),
                })
            try:
                expected_slot_ids = [int(value) for value in raw_slot_ids]
                expected_appointment_ids = [
                    int(value) for value in raw_appointment_ids
                ]
            except (TypeError, ValueError):
                return response(400, {
                    "message": "Expected slot and appointment IDs must be integers.",
                })
            if any(value <= 0 for value in expected_slot_ids + expected_appointment_ids):
                return response(400, {
                    "message": "Expected IDs must be positive integers.",
                })

            return create_blackout(
                doctor_id,
                blackout_date,
                request_id,
                expected_slot_ids,
                expected_appointment_ids,
            )

        # -------------------------------------------------
        # DELETE BLACKOUT
        # -------------------------------------------------

        if http_method == "DELETE":

            if resource and resource != "/doctors/me/blackouts/{blackoutId}":
                return response(404, {
                    "message": "Route not found."
                })

            path_parameters = event.get("pathParameters") or {}

            blackout_id_value = path_parameters.get("blackoutId")

            try:
                blackout_id = int(blackout_id_value)

                if blackout_id <= 0:
                    raise ValueError()

            except (TypeError, ValueError):
                logger.warning(
                    "Invalid blackout ID. value=%s request_id=%s",
                    blackout_id_value,
                    request_id
                )

                return response(400, {
                    "message": "A valid blackoutId is required."
                })

            return delete_blackout(
                doctor_id,
                blackout_id,
                request_id
            )

    except pymysql.err.IntegrityError as exc:

        if exc.args and exc.args[0] == 1062:
            logger.warning(
                "Duplicate blackout date rejected. request_id=%s",
                request_id
            )

            return response(409, {
                "message": "A blackout already exists for this date."
            })

        logger.exception(
            "Database integrity error. request_id=%s",
            request_id
        )

        return response(500, {
            "message": "Database integrity error."
        })

    except pymysql.err.OperationalError:
        logger.exception(
            "Database operational error. request_id=%s",
            request_id
        )

        return response(503, {
            "message": "Database temporarily unavailable."
        })

    except pymysql.MySQLError:
        logger.exception(
            "MySQL error while processing blackout. request_id=%s",
            request_id
        )

        return response(500, {
            "message": "Failed to process blackout request."
        })

    except (ClientError, ValueError):
        logger.exception(
            "AWS configuration or secret retrieval error. "
            "request_id=%s",
            request_id
        )

        return response(500, {
            "message": "Unable to initialize database connection."
        })

    except Exception:
        logger.exception(
            "Unexpected blackout error. request_id=%s",
            request_id
        )

        return response(500, {
            "message": "An unexpected error occurred."
        })
