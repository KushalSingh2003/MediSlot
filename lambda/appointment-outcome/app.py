import json
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
import pymysql
from botocore.exceptions import ClientError
from pymysql.cursors import DictCursor
from lambda_metrics import emit_metrics, metric_datum
# just a temporary fix to avoid circular import issues, will be refactored later

logger = logging.getLogger()
logger.setLevel(logging.INFO)

AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1")
SSM_PREFIX = os.environ.get("SSM_PREFIX", "/medislot/dev").rstrip("/")
DB_PARAMETER_PREFIX = f"{SSM_PREFIX}/db"
TIMEZONE = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))
OUTCOME_GRACE_MINUTES = 30

ssm = boto3.client("ssm", region_name=AWS_REGION)
secrets_manager = boto3.client("secretsmanager", region_name=AWS_REGION)


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Access-Control-Allow-Methods": "POST,OPTIONS",
        },
        "body": json.dumps(body, default=str),
    }


def get_ssm_parameter(name):
    result = ssm.get_parameter(
        Name=f"{DB_PARAMETER_PREFIX}/{name}",
        WithDecryption=True,
    )
    return result["Parameter"]["Value"]


def get_db_connection():
    secret_arn = get_ssm_parameter("secret-arn")
    secret_string = secrets_manager.get_secret_value(
        SecretId=secret_arn,
    )["SecretString"]

    try:
        password = json.loads(secret_string)["password"]
    except (json.JSONDecodeError, KeyError, TypeError):
        password = secret_string

    return pymysql.connect(
        host=get_ssm_parameter("endpoint"),
        port=int(get_ssm_parameter("port")),
        user=get_ssm_parameter("username"),
        password=password,
        database=get_ssm_parameter("name"),
        cursorclass=DictCursor,
        connect_timeout=10,
        read_timeout=20,
        write_timeout=20,
        autocommit=False,
    )


def update_appointment_outcome(connection, doctor_id, appointment_id, outcome):
    connection.begin()

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.status, aps.slot_date, aps.start_time, aps.end_time
                FROM appointments a
                JOIN appointment_slot aps ON aps.slot_id = a.slot_id
                WHERE a.appointment_id = %s
                  AND aps.doctor_id = %s
                FOR UPDATE
                """,
                (appointment_id, doctor_id),
            )
            appointment = cursor.fetchone()

            if not appointment:
                connection.rollback()
                return response(404, {"message": "Appointment not found"})

            if appointment["status"] != "BOOKED":
                connection.rollback()
                return response(
                    409,
                    {"message": "Only booked appointments can be marked"},
                )

            slot_start = (
                datetime.combine(
                    appointment["slot_date"],
                    datetime.min.time(),
                    tzinfo=TIMEZONE,
                )
                + appointment["start_time"]
            )
            slot_end = (
                datetime.combine(
                    appointment["slot_date"],
                    datetime.min.time(),
                    tzinfo=TIMEZONE,
                )
                + appointment["end_time"]
            )
            outcome_available_at = slot_end + timedelta(
                minutes=OUTCOME_GRACE_MINUTES
            )

            now = datetime.now(TIMEZONE)
            if now < slot_start:
                connection.rollback()
                return response(
                    409,
                    {
                        "message": "The outcome can be recorded after the appointment slot starts.",
                        "availableAt": slot_start.isoformat(),
                    },
                )

            if now > outcome_available_at:
                connection.rollback()
                return response(
                    409,
                    {
                        "message": (
                            "The outcome window has ended. The appointment "
                            "will be marked completed automatically."
                        ),
                        "availableAt": outcome_available_at.isoformat(),
                    },
                )

            cursor.execute(
                """
                UPDATE appointments
                SET status = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE appointment_id = %s
                  AND status = 'BOOKED'
                """,
                (outcome, appointment_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"Appointment {appointment_id} outcome was not updated"
                )

        connection.commit()
        emit_metrics([
            metric_datum(
                "NoShowRate",
                100 if outcome == "NO_SHOW" else 0,
                "Percent",
            )
        ])

    except Exception:
        connection.rollback()
        raise

    return response(
        200,
        {
            "message": f"Appointment marked {outcome.replace('_', ' ').lower()}",
            "appointmentId": appointment_id,
            "status": outcome,
        },
    )


def auto_complete_expired_appointments(connection):
    cutoff = (
        datetime.now(TIMEZONE) - timedelta(minutes=OUTCOME_GRACE_MINUTES)
    ).replace(tzinfo=None)

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE appointments a
                JOIN appointment_slot aps ON aps.slot_id = a.slot_id
                SET a.status = 'COMPLETED',
                    a.updated_at = CURRENT_TIMESTAMP
                WHERE a.status = 'BOOKED'
                  AND (
                    aps.slot_date < %s
                    OR (
                        aps.slot_date = %s
                        AND aps.end_time < %s
                    )
                  )
                """,
                (cutoff.date(), cutoff.date(), cutoff.time()),
            )
            completed_count = cursor.rowcount

        connection.commit()
        logger.info(
            "Auto-completed appointments with expired outcome windows. "
            "count=%d cutoff=%s",
            completed_count,
            cutoff.isoformat(),
        )
        return completed_count
    except Exception:
        connection.rollback()
        raise


def lambda_handler(event, context):
    request_id = getattr(context, "aws_request_id", "unknown")
    method = event.get("httpMethod")
    resource = event.get("resource")

    if (
        event.get("source") == "aws.events"
        and event.get("detail-type") == "Scheduled Event"
    ):
        connection = get_db_connection()
        try:
            return {
                "completedCount": auto_complete_expired_appointments(
                    connection
                )
            }
        finally:
            connection.close()

    if method == "OPTIONS":
        return response(200, {"message": "OK"})

    if method != "POST":
        return response(405, {"message": "Method not allowed"})

    if resource and resource != "/doctors/me/appointments/{id}/outcome":
        return response(404, {"message": "Route not found"})

    authorizer = (
        event.get("requestContext", {})
        .get("authorizer", {})
    )
    doctor_id = authorizer.get("userId")
    role = authorizer.get("role")

    if not doctor_id:
        return response(401, {"message": "Unauthorized"})

    if not role or str(role).lower() != "doctor":
        return response(403, {"message": "Only doctors can update outcomes"})

    path_parameters = event.get("pathParameters") or {}
    try:
        appointment_id = int(path_parameters.get("id", ""))
    except (TypeError, ValueError):
        return response(400, {"message": "A valid appointment id is required"})

    if appointment_id <= 0:
        return response(400, {"message": "A valid appointment id is required"})

    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return response(400, {"message": "Request body must be valid JSON"})

    if not isinstance(body, dict):
        return response(400, {"message": "Request body must be a JSON object"})

    outcome = str(body.get("outcome", "")).strip().upper()
    if outcome not in {"COMPLETED", "NO_SHOW"}:
        return response(
            400,
            {"message": "Outcome must be COMPLETED or NO_SHOW"},
        )

    connection = None
    try:
        connection = get_db_connection()
        result = update_appointment_outcome(
            connection,
            doctor_id,
            appointment_id,
            outcome,
        )
        logger.info(
            "Appointment outcome request completed. "
            "doctor_id=%s appointment_id=%s outcome=%s request_id=%s",
            doctor_id,
            appointment_id,
            outcome,
            request_id,
        )
        return result
    except (ClientError, pymysql.err.MySQLError):
        logger.exception(
            "Could not update appointment outcome. "
            "appointment_id=%s request_id=%s",
            appointment_id,
            request_id,
        )
        return response(500, {"message": "Unable to update appointment outcome"})
    finally:
        if connection:
            connection.close()
