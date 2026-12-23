import json
import logging
import os
from datetime import date, time, timedelta

import boto3
import pymysql
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ssm = boto3.client("ssm")
secretsmanager = boto3.client("secretsmanager")
lambda_client = boto3.client("lambda")

ENV = os.environ.get("ENV", "dev")
SSM_PREFIX = os.environ.get("SSM_PREFIX", f"/medislot/{ENV}")

WORKING_DAYS = (1, 2, 3, 4, 5)
DAY_NAMES = {
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
}


class InvalidRequestError(Exception):
    pass


class InvalidExistingSchedule(Exception):
    pass


class TemplateSelectionConflict(Exception):
    pass
class ConsultationTypeRequired(Exception):
    pass


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(body, default=str),
    }


def get_parameter(name):
    parameter_name = f"{SSM_PREFIX}/db/{name}"
    result = ssm.get_parameter(
        Name=parameter_name,
        WithDecryption=True,
    )
    return result["Parameter"]["Value"]
def invoke_slot_materializer(doctor_id):
    function_name = os.environ.get(
        "SLOT_MATERIALIZER_FUNCTION_ARN"
    )

    if not function_name:
        raise RuntimeError(
            "SLOT_MATERIALIZER_FUNCTION_ARN is not configured"
        )

    logger.info(
        "Invoking slot materializer. Doctor=%s Function=%s",
        doctor_id,
        function_name,
    )

    result = lambda_client.invoke(
        FunctionName=function_name,
        InvocationType="Event",
        Payload=json.dumps({
            "doctor_id": doctor_id
        }).encode("utf-8"),
    )

    logger.info(
        "Slot materializer invocation accepted. "
        "Doctor=%s StatusCode=%s",
        doctor_id,
        result["StatusCode"],
    )

    if result["StatusCode"] != 202:
        raise RuntimeError(
            "Slot materializer invocation was not accepted"
        )

def get_db_connection():
    secret_arn = get_parameter("secret-arn")
    secret_response = secretsmanager.get_secret_value(
        SecretId=secret_arn
    )
    secret_string = secret_response.get("SecretString")

    if not secret_string:
        raise RuntimeError("Database secret is empty")

    secret = json.loads(secret_string)
    password = secret.get("password")

    if not isinstance(password, str) or not password:
        raise RuntimeError("Database secret does not contain a password")

    return pymysql.connect(
        host=get_parameter("endpoint"),
        port=int(get_parameter("port")),
        user=get_parameter("username"),
        password=password,
        database=get_parameter("name"),
        connect_timeout=10,
        read_timeout=30,
        write_timeout=30,
        autocommit=False,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )


def get_http_method(event):
    method = event.get("httpMethod")

    if not method:
        request_context = event.get("requestContext") or {}
        http_context = request_context.get("http") or {}
        method = http_context.get("method")

    return method.upper() if isinstance(method, str) else None


def get_doctor_id(event):
    request_context = event.get("requestContext") or {}
    authorizer = request_context.get("authorizer") or {}

    doctor_id = authorizer.get("userId")
    role = authorizer.get("role")

    if not doctor_id or str(role).lower() != "doctor":
        raise PermissionError("Doctor access is required")

    return str(doctor_id)


def parse_request_body(event):
    raw_body = event.get("body")

    if not isinstance(raw_body, str) or not raw_body.strip():
        raise InvalidRequestError("Request body must be a JSON object")

    try:
        body = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise InvalidRequestError(
            "Request body must contain valid JSON"
        ) from exc

    if not isinstance(body, dict):
        raise InvalidRequestError("Request body must be a JSON object")

    unexpected_fields = set(body) - {"template_id"}
    if unexpected_fields:
        raise InvalidRequestError(
            "Unsupported field(s): "
            + ", ".join(sorted(unexpected_fields))
        )

    raw_template_id = body.get("template_id")

    if isinstance(raw_template_id, bool):
        raise InvalidRequestError("template_id must be a positive integer")

    if isinstance(raw_template_id, int):
        template_id = raw_template_id
    elif (
        isinstance(raw_template_id, str)
        and raw_template_id.isdigit()
    ):
        template_id = int(raw_template_id)
    else:
        raise InvalidRequestError("template_id must be a positive integer")

    if template_id <= 0:
        raise InvalidRequestError("template_id must be a positive integer")

    return template_id


def parse_iso_date(value, parameter_name):
    if not isinstance(value, str):
        raise InvalidRequestError(
            f"{parameter_name} must use YYYY-MM-DD format"
        )

    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise InvalidRequestError(
            f"{parameter_name} must use YYYY-MM-DD format"
        ) from exc

    if parsed.isoformat() != value:
        raise InvalidRequestError(
            f"{parameter_name} must use YYYY-MM-DD format"
        )

    return parsed


def parse_get_query(event):
    query = event.get("queryStringParameters") or {}

    has_date = "date" in query
    has_range_param = "from" in query or "to" in query

    if has_date and has_range_param:
        raise InvalidRequestError("Use either date or from/to, not both")

    if has_date:
        return "date", parse_iso_date(query["date"], "date"), None

    if "from" not in query or "to" not in query:
        raise InvalidRequestError("Provide date or both from and to")

    start_date = parse_iso_date(query["from"], "from")
    end_date = parse_iso_date(query["to"], "to")

    if end_date < start_date:
        raise InvalidRequestError("to must be on or after from")

    # Inclusive range: a difference of 89 days is 90 calendar days.
    if (end_date - start_date).days > 89:
        raise InvalidRequestError("Date range cannot exceed 90 days")

    return "range", start_date, end_date


def lock_doctor(cursor, doctor_id):
    cursor.execute(
        """
        SELECT doctor_id
        FROM doctor
        WHERE doctor_id = %s
        FOR UPDATE
        """,
        (doctor_id,),
    )

    if not cursor.fetchone():
        raise LookupError("Doctor not found")

def require_active_consultation_type(cursor, doctor_id):
    cursor.execute(
        """
        SELECT 1
        FROM doctor_consultation_type
        WHERE doctor_id = %s
          AND active = TRUE
        LIMIT 1
        """,
        (doctor_id,),
    )

    if not cursor.fetchone():
        raise ConsultationTypeRequired(
            "Add and activate a consultation type before selecting a shift."
        )

def load_active_template(cursor, template_id):
    cursor.execute(
        """
        SELECT
            template_id,
            name,
            working_start_time,
            working_end_time
        FROM slot_template
        WHERE template_id = %s
          AND is_active = TRUE
        """,
        (template_id,),
    )

    template = cursor.fetchone()

    if not template:
        raise LookupError("Active shift template not found")

    if template["working_end_time"] <= template["working_start_time"]:
        raise InvalidExistingSchedule(
            "Template has invalid working hours"
        )

    return template


def load_existing_shifts(cursor, doctor_id):
    cursor.execute(
        """
        SELECT
            template_id,
            day_of_week,
            start_time,
            end_time
        FROM doctor_shift
        WHERE doctor_id = %s
        ORDER BY day_of_week
        FOR UPDATE
        """,
        (doctor_id,),
    )
    return cursor.fetchall()


def save_weekly_shifts(cursor, doctor_id, template):
    existing_shifts = load_existing_shifts(cursor, doctor_id)

    if existing_shifts:
        existing_template_ids = {
            row["template_id"] for row in existing_shifts
        }

        if len(existing_template_ids) != 1:
            raise InvalidExistingSchedule(
                "Doctor has inconsistent template selections"
            )

        existing_template_id = next(iter(existing_template_ids))

        if existing_template_id != template["template_id"]:
            raise TemplateSelectionConflict(
                "You have already selected another shift template"
            )

        existing_days = set()

        for row in existing_shifts:
            day_of_week = row["day_of_week"]

            if day_of_week not in WORKING_DAYS:
                raise InvalidExistingSchedule(
                    "Doctor has a shift outside Monday to Friday"
                )

            existing_days.add(day_of_week)

        existing_hours = {
            (row["start_time"], row["end_time"])
            for row in existing_shifts
        }

        if len(existing_hours) != 1:
            raise InvalidExistingSchedule(
                "Doctor's weekday shifts have inconsistent hours"
            )

        # Keep the existing saved hours if repairing a partial schedule.
        start_time, end_time = next(iter(existing_hours))
    else:
        existing_days = set()
        start_time = template["working_start_time"]
        end_time = template["working_end_time"]

    missing_days = [
        day for day in WORKING_DAYS
        if day not in existing_days
    ]

    if missing_days:
        cursor.executemany(
            """
            INSERT INTO doctor_shift (
                doctor_id,
                template_id,
                day_of_week,
                start_time,
                end_time
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            [
                (
                    doctor_id,
                    template["template_id"],
                    day,
                    start_time,
                    end_time,
                )
                for day in missing_days
            ],
        )

    return {
        "created_count": len(missing_days),
        "already_configured": not missing_days,
        "start_time": start_time,
        "end_time": end_time,
    }


def get_shift_occurrences(cursor, doctor_id, start_date, end_date):
    cursor.execute(
        """
        SELECT day_of_week, start_time, end_time
        FROM doctor_shift
        WHERE doctor_id = %s
        ORDER BY day_of_week
        """,
        (doctor_id,),
    )

    weekly_shifts = {
        row["day_of_week"]: row
        for row in cursor.fetchall()
    }

    shifts = []
    current_date = start_date

    while current_date <= end_date:
        # Python weekday(): Monday=0; doctor_shift: Monday=1.
        weekday_number = current_date.weekday() + 1
        shift = weekly_shifts.get(weekday_number)

        if shift:
            shifts.append({
                "date": current_date.isoformat(),
                "day": DAY_NAMES[weekday_number],
                "start_time": str(shift["start_time"]),
                "end_time": str(shift["end_time"]),
            })

        current_date += timedelta(days=1)

    return shifts


def get_shift_for_date(cursor, doctor_id, shift_date):
    day_of_week = shift_date.weekday() + 1

    if day_of_week not in WORKING_DAYS:
        return None

    cursor.execute(
        """
        SELECT start_time, end_time
        FROM doctor_shift
        WHERE doctor_id = %s
          AND day_of_week = %s
        """,
        (doctor_id, day_of_week),
    )
    row = cursor.fetchone()

    if not row:
        return None

    return {
        "date": shift_date.isoformat(),
        "day": DAY_NAMES[day_of_week],
        "start_time": str(row["start_time"]),
        "end_time": str(row["end_time"]),
    }
def has_future_booked_appointments(cursor, doctor_id):
    cursor.execute(
        """
        SELECT 1
        FROM appointment_slot AS s
        JOIN appointments AS a
          ON a.slot_id = s.slot_id
        WHERE s.doctor_id = %s
          AND s.slot_date >= CURRENT_DATE
          AND a.status = 'BOOKED'
        LIMIT 1
        FOR UPDATE
        """,
        (doctor_id,),
    )

    return cursor.fetchone() is not None
def is_delete_confirmed(event):
    query = event.get("queryStringParameters") or {}

    return query.get("confirm", "").lower() == "true"


def delete_unbooked_future_slots(cursor, doctor_id):
    """
    Delete only future AVAILABLE slots with no appointment rows.
    The NOT EXISTS condition also protects slots with cancelled or
    historical appointment records that still reference the slot.
    """
    cursor.execute(
        """
        DELETE s
        FROM appointment_slot AS s
        WHERE s.doctor_id = %s
          AND s.slot_date >= CURRENT_DATE
          AND s.status = 'AVAILABLE'
          AND s.booked_count = 0
          AND NOT EXISTS (
              SELECT 1
              FROM appointments AS a
              WHERE a.slot_id = s.slot_id
          )
        """,
        (doctor_id,),
    )
    return cursor.rowcount


def delete_doctor_weekly_shifts(cursor, doctor_id):
    cursor.execute(
        """
        DELETE FROM doctor_shift
        WHERE doctor_id = %s
        """,
        (doctor_id,),
    )
    return cursor.rowcount


def parse_dynamic_shift_body(event):
    raw_body = event.get("body")
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise InvalidRequestError("Request body must be a JSON object")

    try:
        body = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise InvalidRequestError("Request body must contain valid JSON") from exc

    if not isinstance(body, dict):
        raise InvalidRequestError("Request body must be a JSON object")

    allowed_fields = {
        "dayOfWeek",
        "startTime",
        "endTime",
        "consultationTypeIds",
        "isActive",
        "action",
        "shiftId",
    }
    unexpected_fields = set(body) - allowed_fields
    if unexpected_fields:
        raise InvalidRequestError(
            "Unsupported field(s): " + ", ".join(sorted(unexpected_fields))
        )

    day_of_week = body.get("dayOfWeek")
    if isinstance(day_of_week, bool) or not isinstance(day_of_week, int):
        raise InvalidRequestError("dayOfWeek must be an integer from 1 to 7")
    if day_of_week not in range(1, 8):
        raise InvalidRequestError("dayOfWeek must be an integer from 1 to 7")

    times = []
    for field in ("startTime", "endTime"):
        value = body.get(field)
        if not isinstance(value, str):
            raise InvalidRequestError(f"{field} must use HH:MM format")
        try:
            parsed = time.fromisoformat(value)
        except ValueError as exc:
            raise InvalidRequestError(f"{field} must use HH:MM format") from exc
        if parsed.second or parsed.microsecond or parsed.tzinfo:
            raise InvalidRequestError(f"{field} must use HH:MM format")
        times.append(parsed)

    start_time, end_time = times
    if end_time <= start_time:
        raise InvalidRequestError("endTime must be later than startTime")

    type_ids = body.get("consultationTypeIds")
    if not isinstance(type_ids, list) or not type_ids:
        raise InvalidRequestError(
            "Select at least one active consultation type"
        )

    normalized_type_ids = []
    for type_id in type_ids:
        if isinstance(type_id, bool) or not isinstance(type_id, int) or type_id <= 0:
            raise InvalidRequestError(
                "consultationTypeIds must contain positive integers"
            )
        if type_id not in normalized_type_ids:
            normalized_type_ids.append(type_id)

    is_active = body.get("isActive", True)
    if not isinstance(is_active, bool):
        raise InvalidRequestError("isActive must be a boolean")

    return {
        "day_of_week": day_of_week,
        "start_time": start_time,
        "end_time": end_time,
        "consultation_type_ids": normalized_type_ids,
        "is_active": is_active,
    }


def parse_shift_id(event):
    path_parameters = event.get("pathParameters") or {}
    raw_shift_id = path_parameters.get("shiftId")
    try:
        shift_id = int(raw_shift_id)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError("shiftId must be a positive integer") from exc
    if shift_id <= 0:
        raise InvalidRequestError("shiftId must be a positive integer")
    return shift_id


def validate_shift_types(cursor, doctor_id, type_ids):
    placeholders = ", ".join(["%s"] * len(type_ids))
    cursor.execute(
        f"""
        SELECT consultation_type_id
        FROM doctor_consultation_type
        WHERE doctor_id = %s
          AND active = TRUE
          AND consultation_type_id IN ({placeholders})
        """,
        (doctor_id, *type_ids),
    )
    active_type_ids = {
        row["consultation_type_id"] for row in cursor.fetchall()
    }
    if active_type_ids != set(type_ids):
        raise InvalidRequestError(
            "Every selected consultation type must be active for your account"
        )


def validate_shift_overlap(cursor, doctor_id, shift, exclude_shift_id=None):
    sql = """
        SELECT schedule_shift_id
        FROM doctor_schedule_shift
        WHERE doctor_id = %s
          AND day_of_week = %s
          AND is_active = TRUE
          AND is_deleted = FALSE
          AND start_time < %s
          AND end_time > %s
    """
    params = [
        doctor_id,
        shift["day_of_week"],
        shift["end_time"],
        shift["start_time"],
    ]
    if exclude_shift_id is not None:
        sql += " AND schedule_shift_id <> %s"
        params.append(exclude_shift_id)
    sql += " LIMIT 1 FOR UPDATE"
    cursor.execute(sql, tuple(params))
    if cursor.fetchone():
        raise InvalidRequestError(
            "This shift overlaps another active shift on the same day"
        )


def get_shift_impact(cursor, doctor_id, shift_id, schedule_version=None):
    sql = """
        SELECT
            s.slot_id,
            s.slot_date,
            s.start_time,
            s.end_time,
            s.status,
            s.booked_count,
            s.held_count
        FROM appointment_slot s
        INNER JOIN doctor_schedule_shift dynamic_shift
            ON dynamic_shift.schedule_shift_id = s.schedule_shift_id
           AND dynamic_shift.doctor_id = s.doctor_id
           AND dynamic_shift.is_active = TRUE
           AND dynamic_shift.is_deleted = FALSE
        WHERE s.doctor_id = %s
          AND s.schedule_shift_id = %s
          AND s.slot_date >= CURRENT_DATE
          AND (
              s.slot_date > CURRENT_DATE
              OR s.start_time >= CURRENT_TIME
          )
          AND s.status <> 'CLOSED'
    """
    params = [doctor_id, shift_id]
    if schedule_version is not None:
        sql += " AND s.schedule_version = %s"
        params.append(schedule_version)
    sql += " ORDER BY s.slot_date, s.start_time, s.slot_id"
    cursor.execute(sql, tuple(params))
    slots = cursor.fetchall()
    if not slots:
        return []

    slot_ids = [slot["slot_id"] for slot in slots]
    placeholders = ", ".join(["%s"] * len(slot_ids))
    cursor.execute(
        f"""
        SELECT
            a.slot_id,
            a.appointment_id,
            a.patient_id,
            p.name AS patient_name
        FROM appointments a
        LEFT JOIN patients p ON p.patient_id = a.patient_id
        WHERE a.slot_id IN ({placeholders})
          AND a.status = 'BOOKED'
        ORDER BY a.slot_id, a.appointment_id
        """,
        tuple(slot_ids),
    )
    appointments_by_slot = {}
    for appointment in cursor.fetchall():
        appointments_by_slot.setdefault(
            appointment["slot_id"], []
        ).append({
            "appointmentId": appointment["appointment_id"],
            "patientId": appointment["patient_id"],
            "patientName": appointment["patient_name"],
        })

    for slot in slots:
        slot["appointments"] = appointments_by_slot.get(slot["slot_id"], [])
        slot["appointmentIds"] = [
            appointment["appointmentId"]
            for appointment in slot["appointments"]
        ]
    return slots


def get_legacy_slot_impact(cursor, doctor_id):
    cursor.execute(
        """
        SELECT
            s.slot_id,
            s.slot_date,
            s.start_time,
            s.end_time,
            s.status,
            s.booked_count,
            s.held_count
        FROM appointment_slot s
        WHERE s.doctor_id = %s
          AND s.schedule_shift_id = 0
          AND s.slot_date >= CURRENT_DATE
          AND (
              s.slot_date > CURRENT_DATE
              OR s.start_time >= CURRENT_TIME
          )
          AND s.status <> 'CLOSED'
        ORDER BY s.slot_date, s.start_time, s.slot_id
        """,
        (doctor_id,),
    )
    slots = cursor.fetchall()
    if not slots:
        return []

    slot_ids = [slot["slot_id"] for slot in slots]
    placeholders = ", ".join(["%s"] * len(slot_ids))
    cursor.execute(
        f"""
        SELECT
            a.slot_id,
            a.appointment_id,
            a.patient_id,
            p.name AS patient_name
        FROM appointments a
        LEFT JOIN patients p ON p.patient_id = a.patient_id
        WHERE a.slot_id IN ({placeholders})
          AND a.status = 'BOOKED'
        ORDER BY a.slot_id, a.appointment_id
        """,
        tuple(slot_ids),
    )
    appointments_by_slot = {}
    for appointment in cursor.fetchall():
        appointments_by_slot.setdefault(
            appointment["slot_id"], []
        ).append({
            "appointmentId": appointment["appointment_id"],
            "patientId": appointment["patient_id"],
            "patientName": appointment["patient_name"],
        })

    for slot in slots:
        slot["appointments"] = appointments_by_slot.get(slot["slot_id"], [])
        slot["appointmentIds"] = [
            appointment["appointmentId"]
            for appointment in slot["appointments"]
        ]
    return slots


def get_dynamic_shift(cursor, doctor_id, shift_id, for_update=False):
    suffix = " FOR UPDATE" if for_update else ""
    cursor.execute(
        """
        SELECT
            schedule_shift_id,
            day_of_week,
            start_time,
            end_time,
            is_active,
            is_deleted,
            schedule_version
        FROM doctor_schedule_shift
        WHERE schedule_shift_id = %s
          AND doctor_id = %s
          AND is_deleted = FALSE
        """ + suffix,
        (shift_id, doctor_id),
    )
    shift = cursor.fetchone()
    if not shift:
        raise LookupError("Shift not found")

    cursor.execute(
        """
        SELECT
            c.id AS id,
            c.name,
            c.duration_min AS durationMinutes,
            dct.capacity
        FROM doctor_schedule_shift_consultation_type link
        INNER JOIN consultation_type c
            ON c.id = link.consultation_type_id
        INNER JOIN doctor_consultation_type dct
            ON dct.consultation_type_id = link.consultation_type_id
           AND dct.doctor_id = %s
        WHERE link.schedule_shift_id = %s
        ORDER BY link.sort_order, link.consultation_type_id
        """,
        (doctor_id, shift_id),
    )
    shift["consultationTypes"] = cursor.fetchall()
    shift["scheduleShiftId"] = shift.pop("schedule_shift_id")
    shift["dayOfWeek"] = shift.pop("day_of_week")
    shift["startTime"] = str(shift.pop("start_time"))
    shift["endTime"] = str(shift.pop("end_time"))
    shift["isActive"] = bool(shift.pop("is_active"))
    shift["isDeleted"] = bool(shift.pop("is_deleted"))
    shift["scheduleVersion"] = shift.pop("schedule_version")
    return shift


def get_dynamic_shifts(cursor, doctor_id):
    cursor.execute(
        """
        SELECT schedule_shift_id
        FROM doctor_schedule_shift
        WHERE doctor_id = %s
          AND is_deleted = FALSE
        ORDER BY day_of_week, start_time, schedule_shift_id
        """,
        (doctor_id,),
    )
    return [
        get_dynamic_shift(cursor, doctor_id, row["schedule_shift_id"])
        for row in cursor.fetchall()
    ]


def get_dynamic_shift_occurrences(cursor, doctor_id, start_date, end_date):
    rules = get_dynamic_shifts(cursor, doctor_id)
    active_by_day = {}
    for rule in rules:
        if rule["isActive"]:
            active_by_day.setdefault(rule["dayOfWeek"], []).append(rule)

    occurrences = []
    current_date = start_date
    while current_date <= end_date:
        day_number = current_date.isoweekday()
        for rule in active_by_day.get(day_number, []):
            occurrences.append({
                "date": current_date.isoformat(),
                "day": DAY_NAMES.get(day_number, "Sunday"),
                "start_time": rule["startTime"],
                "end_time": rule["endTime"],
                "schedule_shift_id": rule["scheduleShiftId"],
                "consultation_types": rule["consultationTypes"],
            })
        current_date += timedelta(days=1)
    return rules, occurrences


def validate_dynamic_shift_body(event):
    shift = parse_dynamic_shift_body(event)
    return shift


def ensure_shift_has_no_open_slots(cursor, doctor_id, shift_id):
    slots = get_shift_impact(cursor, doctor_id, shift_id)
    if slots:
        return response(
            409,
            {
                "code": "SHIFT_IMPACT_REQUIRES_CONFIRMATION",
                "message": (
                    "Cancel the affected slots after doctor confirmation "
                    "before applying this schedule change."
                ),
                "affectedSlots": slots,
            },
        )
    return None


def save_dynamic_shift(connection, doctor_id, shift):
    with connection.cursor() as cursor:
        lock_doctor(cursor, doctor_id)
        cursor.execute(
            """
            SELECT COUNT(*) AS n
            FROM doctor_schedule_shift
            WHERE doctor_id = %s
            """,
            (doctor_id,),
        )
        if cursor.fetchone()["n"] == 0:
            legacy_slots = get_legacy_slot_impact(cursor, doctor_id)
            if legacy_slots:
                return None, response(
                    409,
                    {
                        "code": "SHIFT_IMPACT_REQUIRES_CONFIRMATION",
                        "message": (
                            "Cancel the affected legacy slots after doctor "
                            "confirmation before creating a dynamic schedule."
                        ),
                        "affectedSlots": legacy_slots,
                    },
                )
        validate_shift_types(
            cursor,
            doctor_id,
            shift["consultation_type_ids"],
        )
        if shift["is_active"]:
            validate_shift_overlap(cursor, doctor_id, shift)

        cursor.execute(
            """
            INSERT INTO doctor_schedule_shift (
                doctor_id,
                day_of_week,
                start_time,
                end_time,
                is_active
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                doctor_id,
                shift["day_of_week"],
                shift["start_time"],
                shift["end_time"],
                shift["is_active"],
            ),
        )
        shift_id = cursor.lastrowid
        cursor.executemany(
            """
            INSERT INTO doctor_schedule_shift_consultation_type (
                schedule_shift_id,
                consultation_type_id,
                sort_order
            )
            VALUES (%s, %s, %s)
            """,
            [
                (shift_id, type_id, sort_order)
                for sort_order, type_id in enumerate(
                    shift["consultation_type_ids"]
                )
            ],
        )
    connection.commit()
    return shift_id, None


def update_dynamic_shift(connection, doctor_id, shift_id, shift):
    with connection.cursor() as cursor:
        lock_doctor(cursor, doctor_id)
        current = get_dynamic_shift(
            cursor,
            doctor_id,
            shift_id,
            for_update=True,
        )
        impact = get_shift_impact(
            cursor,
            doctor_id,
            shift_id,
            current["scheduleVersion"],
        )
        if impact:
            connection.rollback()
            return response(
                409,
                {
                    "code": "SHIFT_IMPACT_REQUIRES_CONFIRMATION",
                    "message": (
                        "Cancel the affected slots after doctor "
                        "confirmation before applying this schedule change."
                    ),
                    "affectedSlots": impact,
                },
            )

        validate_shift_types(
            cursor,
            doctor_id,
            shift["consultation_type_ids"],
        )
        if shift["is_active"]:
            validate_shift_overlap(
                cursor,
                doctor_id,
                shift,
                exclude_shift_id=shift_id,
            )

        reactivating_unchanged_shift = (
            not current["isActive"]
            and shift["is_active"]
            and current["dayOfWeek"] == shift["day_of_week"]
            and current["startTime"] == shift["start_time"].isoformat()
            and current["endTime"] == shift["end_time"].isoformat()
            and {
                item["id"] for item in current["consultationTypes"]
            } == set(shift["consultation_type_ids"])
        )
        new_schedule_version = int(current["scheduleVersion"]) + 1

        cursor.execute(
            """
            UPDATE doctor_schedule_shift
            SET day_of_week = %s,
                start_time = %s,
                end_time = %s,
                is_active = %s,
                schedule_version = %s
            WHERE schedule_shift_id = %s
              AND doctor_id = %s
            """,
            (
                shift["day_of_week"],
                shift["start_time"],
                shift["end_time"],
                shift["is_active"],
                new_schedule_version,
                shift_id,
                doctor_id,
            ),
        )
        cursor.execute(
            """
            DELETE FROM doctor_schedule_shift_consultation_type
            WHERE schedule_shift_id = %s
            """,
            (shift_id,),
        )
        cursor.executemany(
            """
            INSERT INTO doctor_schedule_shift_consultation_type (
                schedule_shift_id,
                consultation_type_id,
                sort_order
            )
            VALUES (%s, %s, %s)
            """,
            [
                (shift_id, type_id, sort_order)
                for sort_order, type_id in enumerate(
                    shift["consultation_type_ids"]
                )
            ],
        )
        if reactivating_unchanged_shift:
            cursor.execute(
                """
                UPDATE appointment_slot AS closed_slot
                LEFT JOIN appointment_slot AS current_slot
                    ON current_slot.doctor_id = closed_slot.doctor_id
                   AND current_slot.slot_date = closed_slot.slot_date
                   AND current_slot.start_time = closed_slot.start_time
                   AND current_slot.end_time = closed_slot.end_time
                   AND current_slot.schedule_shift_id =
                       closed_slot.schedule_shift_id
                   AND current_slot.schedule_version = %s
                INNER JOIN doctor_consultation_type AS active_type
                    ON active_type.doctor_id = closed_slot.doctor_id
                   AND active_type.consultation_type_id =
                       closed_slot.consultation_type_id
                   AND active_type.active = TRUE
                SET closed_slot.schedule_version = %s,
                    closed_slot.status = 'AVAILABLE',
                    closed_slot.capacity = active_type.capacity,
                    closed_slot.booked_count = 0,
                    closed_slot.held_count = 0,
                    closed_slot.hold_expires_at = NULL,
                    closed_slot.version = closed_slot.version + 1
                WHERE closed_slot.doctor_id = %s
                  AND closed_slot.schedule_shift_id = %s
                  AND closed_slot.schedule_version = %s
                  AND closed_slot.status = 'CLOSED'
                  AND closed_slot.held_count = 0
                  AND current_slot.slot_id IS NULL
                  AND (
                      closed_slot.slot_date > CURRENT_DATE
                      OR (
                          closed_slot.slot_date = CURRENT_DATE
                          AND closed_slot.start_time >= CURRENT_TIME
                      )
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM appointments a
                      WHERE a.slot_id = closed_slot.slot_id
                        AND a.status = 'BOOKED'
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM appointment_slot_holds h
                      WHERE h.slot_id = closed_slot.slot_id
                        AND h.status = 'ACTIVE'
                  )
                """,
                (
                    new_schedule_version,
                    new_schedule_version,
                    doctor_id,
                    shift_id,
                    int(current["scheduleVersion"]) - 1,
                ),
            )
    connection.commit()
    return None


def delete_dynamic_shift(connection, doctor_id, shift_id):
    with connection.cursor() as cursor:
        lock_doctor(cursor, doctor_id)
        current = get_dynamic_shift(
            cursor,
            doctor_id,
            shift_id,
            for_update=True,
        )
        impact = get_shift_impact(
            cursor,
            doctor_id,
            shift_id,
            current["scheduleVersion"],
        )
        if impact:
            connection.rollback()
            return response(
                409,
                {
                    "code": "SHIFT_IMPACT_REQUIRES_CONFIRMATION",
                    "message": (
                        "Cancel the affected slots after doctor "
                        "confirmation before removing this shift."
                    ),
                    "affectedSlots": impact,
                },
            )
        cursor.execute(
            """
            UPDATE doctor_schedule_shift
            SET is_active = FALSE,
                is_deleted = TRUE,
                schedule_version = schedule_version + 1
            WHERE schedule_shift_id = %s
              AND doctor_id = %s
            """,
            (shift_id, doctor_id),
        )
    connection.commit()
    return None


def handle_dynamic_shift_request(event, request_id):
    method = get_http_method(event)
    resource = event.get("resource")
    doctor_id = None
    connection = None

    try:
        doctor_id = get_doctor_id(event)
        if method not in ("GET", "POST", "PATCH", "DELETE"):
            return response(405, {"message": "Method not allowed"})

        connection = get_db_connection()
        path_parameters = event.get("pathParameters") or {}

        if resource == "/doctors/me/shifts/preview" and method == "POST":
            body = json.loads(event.get("body") or "{}")
            if not isinstance(body, dict):
                raise InvalidRequestError("Request body must be a JSON object")
            action = body.get("action")
            if action not in ("create", "update", "delete"):
                raise InvalidRequestError(
                    "action must be create, update, or delete"
                )

            if action == "create":
                shift = validate_dynamic_shift_body(event)
                with connection.cursor() as cursor:
                    lock_doctor(cursor, doctor_id)
                    validate_shift_types(
                        cursor,
                        doctor_id,
                        shift["consultation_type_ids"],
                    )
                    if shift["is_active"]:
                        validate_shift_overlap(cursor, doctor_id, shift)
                    cursor.execute(
                        """
                        SELECT COUNT(*) AS n
                        FROM doctor_schedule_shift
                        WHERE doctor_id = %s
                        """,
                        (doctor_id,),
                    )
                    has_dynamic_rules = cursor.fetchone()["n"] > 0
                    affected_slots = (
                        []
                        if has_dynamic_rules
                        else get_legacy_slot_impact(cursor, doctor_id)
                    )
            else:
                try:
                    shift_id = int(body.get("shiftId"))
                except (TypeError, ValueError) as exc:
                    raise InvalidRequestError(
                        "shiftId must be a positive integer"
                    ) from exc
                if shift_id <= 0:
                    raise InvalidRequestError(
                        "shiftId must be a positive integer"
                    )
                with connection.cursor() as cursor:
                    current = get_dynamic_shift(
                        cursor,
                        doctor_id,
                        shift_id,
                    )
                    if action == "update":
                        shift = validate_dynamic_shift_body(event)
                        validate_shift_types(
                            cursor,
                            doctor_id,
                            shift["consultation_type_ids"],
                        )
                        if shift["is_active"]:
                            validate_shift_overlap(
                                cursor,
                                doctor_id,
                                shift,
                                exclude_shift_id=shift_id,
                            )
                    affected_slots = get_shift_impact(
                        cursor,
                        doctor_id,
                        shift_id,
                        current["scheduleVersion"],
                    )

            return response(
                200,
                {
                    "action": action,
                    "affectedSlots": affected_slots,
                    "appointments": sum(
                        len(slot["appointments"]) for slot in affected_slots
                    ),
                    "holds": sum(int(slot["held_count"]) for slot in affected_slots),
                },
            )

        if resource == "/doctors/me/shifts" and method == "GET":
            query = event.get("queryStringParameters") or {}
            if "from" in query and "to" in query:
                start_date = parse_iso_date(query["from"], "from")
                end_date = parse_iso_date(query["to"], "to")
                if end_date < start_date:
                    raise InvalidRequestError("to must be on or after from")
                if (end_date - start_date).days > 89:
                    raise InvalidRequestError(
                        "Date range cannot exceed 90 days"
                    )
            else:
                start_date = date.today()
                end_date = start_date + timedelta(days=29)

            with connection.cursor() as cursor:
                rules, occurrences = get_dynamic_shift_occurrences(
                    cursor,
                    doctor_id,
                    start_date,
                    end_date,
                )
            return response(
                200,
                {
                    "from": start_date.isoformat(),
                    "to": end_date.isoformat(),
                    "rules": rules,
                    "shifts": occurrences,
                },
            )

        if resource == "/doctors/me/shifts" and method == "POST":
            shift = validate_dynamic_shift_body(event)
            shift_id, conflict = save_dynamic_shift(
                connection,
                doctor_id,
                shift,
            )
            if conflict:
                connection.rollback()
                return conflict
            try:
                invoke_slot_materializer(doctor_id)
            except (BotoCoreError, ClientError, RuntimeError):
                logger.exception(
                    "Shift created but materialization could not be queued: "
                    "request_id=%s doctor_id=%s",
                    request_id,
                    doctor_id,
                )
                return response(
                    503,
                    {
                        "code": "SLOT_MATERIALIZATION_QUEUE_FAILED",
                        "message": "Shift saved, but slot generation could not be queued.",
                        "shiftId": shift_id,
                        "shiftSaved": True,
                    },
                )
            return response(
                201,
                {"message": "Shift created", "scheduleShiftId": shift_id},
            )

        if resource == "/doctors/me/shifts/{shiftId}":
            shift_id = parse_shift_id(event)
            if method == "GET":
                with connection.cursor() as cursor:
                    shift = get_dynamic_shift(cursor, doctor_id, shift_id)
                    shift["affectedSlots"] = get_shift_impact(
                        cursor,
                        doctor_id,
                        shift_id,
                        shift["scheduleVersion"],
                    )
                return response(200, {"shift": shift})

            if method == "PATCH":
                shift = validate_dynamic_shift_body(event)
                conflict = update_dynamic_shift(
                    connection,
                    doctor_id,
                    shift_id,
                    shift,
                )
                if conflict:
                    return conflict
                try:
                    invoke_slot_materializer(doctor_id)
                except (BotoCoreError, ClientError, RuntimeError):
                    logger.exception(
                        "Shift updated but materialization could not be queued: "
                        "request_id=%s doctor_id=%s shift_id=%s",
                        request_id,
                        doctor_id,
                        shift_id,
                    )
                    return response(
                        503,
                        {
                            "code": "SLOT_MATERIALIZATION_QUEUE_FAILED",
                            "message": "Shift updated, but slot generation could not be queued.",
                            "shiftSaved": True,
                        },
                    )
                return response(200, {"message": "Shift updated"})

            if method == "DELETE":
                conflict = delete_dynamic_shift(
                    connection,
                    doctor_id,
                    shift_id,
                )
                if conflict:
                    return conflict
                try:
                    invoke_slot_materializer(doctor_id)
                except (BotoCoreError, ClientError, RuntimeError):
                    logger.exception(
                        "Shift removed but materialization could not be queued: "
                        "request_id=%s doctor_id=%s shift_id=%s",
                        request_id,
                        doctor_id,
                        shift_id,
                    )
                    return response(
                        503,
                        {
                            "code": "SLOT_MATERIALIZATION_QUEUE_FAILED",
                            "message": "Shift removed, but slot generation could not be queued.",
                            "shiftSaved": True,
                        },
                    )
                return response(200, {"message": "Shift removed"})

        if resource == "/doctors/me/shifts" and method == "DELETE":
            return response(
                405,
                {"message": "Remove or deactivate a specific shift instead."},
            )

        return response(404, {"message": "Route not found"})

    except PermissionError as exc:
        return response(403, {"message": str(exc)})
    except InvalidRequestError as exc:
        if connection:
            connection.rollback()
        return response(400, {"message": str(exc)})
    except LookupError as exc:
        if connection:
            connection.rollback()
        return response(404, {"message": str(exc)})
    except pymysql.err.IntegrityError as exc:
        if connection:
            connection.rollback()
        if exc.args and exc.args[0] == 1062:
            return response(409, {"message": "Duplicate shift configuration"})
        logger.exception(
            "Dynamic shift constraint error: request_id=%s",
            request_id,
        )
        return response(409, {"message": "Shift data conflicts with database constraints"})
    except (pymysql.MySQLError, BotoCoreError, ClientError):
        if connection:
            connection.rollback()
        logger.exception(
            "Dynamic shift request failed: request_id=%s",
            request_id,
        )
        return response(500, {"message": "Unable to process the shift request"})
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        if connection:
            connection.rollback()
        return response(400, {"message": str(exc)})
    except Exception:
        if connection:
            connection.rollback()
        logger.exception(
            "Unexpected dynamic shift error: request_id=%s",
            request_id,
        )
        return response(500, {"message": "An unexpected error occurred"})
    finally:
        if connection:
            connection.close()


def lambda_handler(event, context):
    request_id = getattr(context, "aws_request_id", "unknown")
    resource = event.get("resource")
    if resource in {
        "/doctors/me/shifts",
        "/doctors/me/shifts/{shiftId}",
        "/doctors/me/shifts/preview",
    }:
        return handle_dynamic_shift_request(event, request_id)

    connection = None
    doctor_id = None

    try:
        method = get_http_method(event)

        if method not in ("POST", "GET", "DELETE"):
            return response(405, {"message": "Method not allowed"})

        doctor_id = get_doctor_id(event)

        # Validate input before connecting to the database.
        if method == "POST":
            template_id = parse_request_body(event)
        elif method == "GET":
            query_type, first_date, second_date = parse_get_query(event)

        connection = get_db_connection()

        if method == "POST":
            with connection.cursor() as cursor:
                lock_doctor(cursor, doctor_id)
                require_active_consultation_type(cursor, doctor_id)
                template = load_active_template(cursor, template_id)
                result = save_weekly_shifts(
                    cursor,
                    doctor_id,
                    template,
                )

            connection.commit()
            try:
                invoke_slot_materializer(doctor_id)
            except (BotoCoreError, ClientError, RuntimeError):
                logger.exception(
                    "Shift saved, but materializer invocation failed: "
                    "request_id=%s doctor_id=%s",
                    request_id,
                    doctor_id,
                )

                return response(
                    503,
                    {
                        "code": "SLOT_MATERIALIZATION_QUEUE_FAILED",
                        "message": (
                            "Your shift schedule was saved, "
                            "but slot generation could not be queued. "
                            "Please contact support."
                        ),
                        "shift_saved": True,
                    },
                )
            

            status_code = 200 if result["already_configured"] else 201
            message = (
                "This shift template is already selected"
                if result["already_configured"]
                else "Weekly shift schedule saved"
            )

            return response(
                status_code,
                {
                    "message": message,
                    "template": {
                        "template_id": template["template_id"],
                        "name": template["name"],
                        "working_start_time": str(result["start_time"]),
                        "working_end_time": str(result["end_time"]),
                    },
                    "working_days": [
                        {
                            "day_of_week": day,
                            "day": DAY_NAMES[day],
                        }
                        for day in WORKING_DAYS
                    ],
                    "rows_created": result["created_count"],
                },
            )

        if method == "GET":
            with connection.cursor() as cursor:
                if query_type == "date":
                    shift = get_shift_for_date(
                        cursor,
                        doctor_id,
                        first_date,
                    )
                    return response(200, {"shift": shift})

                shifts = get_shift_occurrences(
                    cursor,
                    doctor_id,
                    first_date,
                    second_date,
                )

            return response(
                200,
                {
                    "from": first_date.isoformat(),
                    "to": second_date.isoformat(),
                    "shifts": shifts,
                },
            )

        # DELETE: remove this doctor's selection, not the shared template.
        with connection.cursor() as cursor:
            lock_doctor(cursor, doctor_id)
            has_bookings = has_future_booked_appointments(cursor, doctor_id)
            if has_bookings:    
                return response(
                    409,
                    {
                        "code": "FUTURE_BOOKED_APPOINTMENTS",
                        "message": (
                            "You have future booked appointments , you cannot change your shift timings. Please cancel your appointments before changing your shift timings."
                            
                        ),
                    },
                )

            slots_deleted = delete_unbooked_future_slots(
                cursor,
                doctor_id,
            )
            shifts_deleted = delete_doctor_weekly_shifts(
                cursor,
                doctor_id,
            )

        connection.commit()

        return response(
            200,
            {
                "message": (
                    "Your selected shift template was removed. "
                    "You can now select another template."
                ),
                "shift_rows_deleted": shifts_deleted,
                "unbooked_future_slots_deleted": slots_deleted,
                "booked_appointments_preserved": True,
            },
        )

    except PermissionError as exc:
        return response(403, {"message": str(exc)})

    except InvalidRequestError as exc:
        return response(400, {"message": str(exc)})
    except ConsultationTypeRequired as exc:
        if connection:
            connection.rollback()

        return response(
            409,
            {
                "code": "CONSULTATION_TYPE_REQUIRED",
                "message": str(exc),
            },
        )

    except TemplateSelectionConflict as exc:
        if connection:
            connection.rollback()
        return response(409, {"message": str(exc)})

    except InvalidExistingSchedule:
        if connection:
            connection.rollback()
        logger.exception(
            "Invalid doctor schedule: request_id=%s",
            request_id,
        )
        return response(
            409,
            {"message": "Existing shift data is inconsistent"},
        )

    except LookupError as exc:
        if connection:
            connection.rollback()
        return response(404, {"message": str(exc)})

    except pymysql.err.IntegrityError as exc:
        if connection:
            connection.rollback()

        if exc.args and exc.args[0] == 1062:
            return response(
                409,
                {"message": "A weekday shift already exists"},
            )

        logger.exception(
            "Shift database constraint error: request_id=%s",
            request_id,
        )
        return response(
            409,
            {"message": "Shift data conflicts with database constraints"},
        )

    except (pymysql.MySQLError, BotoCoreError, ClientError):
        if connection:
            connection.rollback()
        logger.exception(
            "Shift database or AWS error: request_id=%s",
            request_id,
        )
        return response(
            500,
            {"message": "Unable to process the shift request"},
        )

    except Exception:
        if connection:
            connection.rollback()
        logger.exception(
            "Unexpected shift request error: request_id=%s",
            request_id,
        )
        return response(
            500,
            {"message": "An unexpected error occurred"},
        )

    finally:
        if connection:
            connection.close()