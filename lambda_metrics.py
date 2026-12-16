import logging
import os

import boto3
import pymysql
from botocore.exceptions import BotoCoreError, ClientError
# just a temporary fix to avoid circular import issues, will be refactored later
# just another temporary fix to avoid circular import issues, will be refactored later


logger = logging.getLogger(__name__)
cloudwatch = boto3.client("cloudwatch")


# buidling a metric
def metric_datum(name, value=1, unit="Count", dimensions=None):
    datum = {
        "MetricName": name,
        "Value": float(value),
        "Unit": unit,
    }
    if dimensions:
        datum["Dimensions"] = [
            {"Name": key, "Value": str(dimension_value)}
            for key, dimension_value in dimensions.items()
        ]
    return datum


def emit_metrics(metric_data):
    if not metric_data:
        return

    namespace = os.environ.get("METRIC_NAMESPACE")
    if not namespace:
        logger.error(
            "METRIC_NAMESPACE is not configured; business metrics were not sent."
        )
        return

    for offset in range(0, len(metric_data), 1000):
        batch = metric_data[offset:offset + 1000]
        try:
            cloudwatch.put_metric_data(
                Namespace=namespace,
                MetricData=batch,
            )
        except (BotoCoreError, ClientError):
            logger.exception(
                "Could not publish CloudWatch business metrics. "
                "namespace=%s metric_count=%d",
                namespace,
                len(batch),
            )


def slot_utilisation_metric(connection, slot_id):
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT doctor_id, capacity, booked_count, held_count, status
                FROM appointment_slot
                WHERE slot_id = %s
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
    except pymysql.err.MySQLError:
        logger.exception(
            "Could not read slot state for utilisation metric. slot_id=%s",
            slot_id,
        )
        return None

    if not slot:
        logger.warning(
            "Slot not found for utilisation metric. slot_id=%s",
            slot_id,
        )
        return None

    capacity = int(slot["capacity"])
    if capacity <= 0:
        logger.error(
            "Invalid slot capacity for utilisation metric. "
            "slot_id=%s capacity=%s",
            slot_id,
            capacity,
        )
        return None

    if str(slot["status"]).upper() == "CLOSED":
        utilisation_percent = 0
    else:
        utilisation_percent = (
            int(slot["booked_count"]) + int(slot["held_count"])
        ) / capacity * 100

    return metric_datum(
        "SlotUtilisationPercent",
        utilisation_percent,
        "Percent",
        {
            "SlotId": slot_id,
            "DoctorId": slot["doctor_id"],
        },
    )
