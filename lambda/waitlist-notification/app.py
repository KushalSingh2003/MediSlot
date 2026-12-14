
import os
import json
import logging
import html
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import boto3
import pymysql
from botocore.exceptions import ClientError, BotoCoreError
from lambda_metrics import emit_metrics, metric_datum

logger = logging.getLogger()
logger.setLevel(logging.INFO)

logger.info("Initializing MediSlot Waitlist Notification Lambda")

ses = boto3.client("ses")
TIMEZONE = ZoneInfo(
    (os.environ.get("TIMEZONE") or "Asia/Kolkata").strip() or "Asia/Kolkata"
)
NOTIFICATION_CLAIM_LEASE_SECONDS = 120
NOTIFICATION_DELIVERY_TTL_SECONDS = 30 * 24 * 60 * 60


class NotificationAlreadyInProgressError(Exception):
    pass


def get_notification_delivery_table():
    table_name = os.environ.get("NOTIFICATION_DELIVERY_TABLE_NAME")
    if not table_name:
        raise RuntimeError("NOTIFICATION_DELIVERY_TABLE_NAME is not configured")
    return boto3.resource("dynamodb").Table(table_name)


def claim_notification_delivery(offer_id):
    table = get_notification_delivery_table()
    now = int(time.time())
    claim_token = str(uuid.uuid4())
    # making sure that no other process is trying to send the notification for the same offer at the same time, if yes then we will skip sending the notification and return None
    item = {
        "offer_id": str(offer_id),
        "status": "IN_PROGRESS",
        "claim_token": claim_token,
        "lease_expires_at": now + NOTIFICATION_CLAIM_LEASE_SECONDS,
        "expires_at": now + NOTIFICATION_DELIVERY_TTL_SECONDS,
    }

    for _ in range(3):
        try:
            table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(offer_id)",
            )
            return claim_token
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") \
                    != "ConditionalCheckFailedException":
                raise

        existing = table.get_item(
            Key={"offer_id": str(offer_id)},
            ConsistentRead=True,
        ).get("Item")
        if not existing:
            continue
        if existing.get("status") == "SENT":
            return None

        try:
            table.update_item(
                Key={"offer_id": str(offer_id)},
                UpdateExpression=(
                    "SET #status = :in_progress, claim_token = :claim_token, "
                    "lease_expires_at = :lease, expires_at = :expires"
                ),
                ConditionExpression=(
                    "#status <> :sent AND lease_expires_at <= :now"
                ),
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":in_progress": "IN_PROGRESS",
                    ":sent": "SENT",
                    ":claim_token": claim_token,
                    ":lease": item["lease_expires_at"],
                    ":expires": item["expires_at"],
                    ":now": now,
                },
            )
            return claim_token
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") \
                    != "ConditionalCheckFailedException":
                raise

            existing = table.get_item(
                Key={"offer_id": str(offer_id)},
                ConsistentRead=True,
            ).get("Item")
            if existing and existing.get("status") == "SENT":
                return None
            raise NotificationAlreadyInProgressError(
                f"Notification for offer {offer_id} is already in progress"
            ) from exc

    raise RuntimeError(
        f"Unable to claim notification delivery for offer {offer_id}"
    )


def mark_notification_sent(offer_id, claim_token, message_id):
    now = int(time.time())
    get_notification_delivery_table().update_item(
        Key={"offer_id": str(offer_id)},
        UpdateExpression=(
            "SET #status = :sent, sent_at = :sent_at, "
            "message_id = :message_id, expires_at = :expires "
            "REMOVE lease_expires_at, claim_token"
        ),
        ConditionExpression="#status = :in_progress AND claim_token = :claim_token",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":sent": "SENT",
            ":in_progress": "IN_PROGRESS",
            ":sent_at": datetime.now(timezone.utc).isoformat(),
            ":message_id": message_id or "unknown",
            ":expires": now + NOTIFICATION_DELIVERY_TTL_SECONDS,
            ":claim_token": claim_token,
        },
    )

# from the notification queue , the offerID and patient ID
def extract_notification_detail(event):
    if not isinstance(event, dict):
        raise ValueError("Notification event must be an object")

    records = event.get("Records")
    if records is not None:
        if len(records) != 1:
            raise ValueError("Notification queue batch must contain one message")
        body = json.loads(records[0]["body"])
        if not isinstance(body, dict):
            raise ValueError("Notification queue message body must be an object")
        event = body

    detail = event.get("detail", event)
    if not isinstance(detail, dict):
        raise ValueError("Notification event detail must be an object")
    return detail


def format_expiration_time(expires_at):
    if not isinstance(expires_at, str):
        raise ValueError("Offer expiry must be an ISO-8601 string")

    expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    if expiry.tzinfo is None:
        raise ValueError("Offer expiry must include a timezone")

    return expiry.astimezone(TIMEZONE).strftime(
        "%d %B %Y at %I:%M:%S %p %Z"
    )


def lambda_handler(event, context):
    request_id = context.aws_request_id

    logger.info(
        "Notification Lambda started. RequestId=%s",
        request_id
    )

    detail = extract_notification_detail(event)
    offer_id = detail.get("offerId")
    if not offer_id:
        raise ValueError("OfferId missing from notification event")

    claim_token = claim_notification_delivery(offer_id)
    if claim_token is None:
        logger.info(
            "Notification already sent; skipping duplicate. OfferId=%s",
            offer_id,
        )
        return {"sent": True, "duplicate": True}

    try:
        result = send_notification(detail)
        mark_notification_sent(
            offer_id,
            claim_token,
            result.get("messageId"),
        )
        emit_metrics([metric_datum("NotificationsDispatched")])
        logger.info(
            "Notification Lambda completed successfully. RequestId=%s",
            request_id
        )
        return result
    except Exception:
        logger.exception(
            "Notification delivery failed. RequestId=%s OfferId=%s",
            request_id,
            offer_id,
        )
        raise


def send_notification(detail):
    try:
        logger.info(
            "Received offer notification event. PatientId=%s OfferId=%s",
            detail.get("patientId"),
            detail.get("offerId")
        )

        sender = os.environ.get("SES_FROM_ADDRESS", "")

        if not sender:
            raise RuntimeError("SES_FROM_ADDRESS is not configured")

        # Frontend URL is used to create the Confirm and Decline links.
        frontend_base_url = os.environ.get(
            "FRONTEND_BASE_URL", ""
        ).rstrip("/")

        if not frontend_base_url:
            raise RuntimeError("FRONTEND_BASE_URL is not configured")

        offer_id = detail.get("offerId")

        if not offer_id:
            raise ValueError("OfferId missing from notification event")

        # Encode the offer ID so it is safe to use as a URL path segment.
        encoded_offer_id = quote(str(offer_id), safe="")

        confirm_url = (
            f"{frontend_base_url}/patient/waitlist-offer/"
            f"{encoded_offer_id}/confirm"
        )

        decline_url = (
            f"{frontend_base_url}/patient/waitlist-offer/"
            f"{encoded_offer_id}/decline"
        )

        logger.info(
            "Waitlist action URLs generated. OfferId=%s",
            offer_id
        )

        # Fetch patient details from RDS
        logger.info("Initializing database configuration")

        ssm = boto3.client("ssm")
        sm = boto3.client("secretsmanager")

        prefix = (
            os.environ.get("SSM_PREFIX", "/medislot/dev")
            .rstrip("/") + "/db"
        )

        def param(k):
            logger.info("Fetching SSM parameter: %s", k)
            return ssm.get_parameter(
                Name=f"{prefix}/{k}",
                WithDecryption=True
            )["Parameter"]["Value"]

        logger.info("Fetching database secret")

        secret = json.loads(
            sm.get_secret_value(
                SecretId=param("secret-arn")
            )["SecretString"]
        )

        logger.info("Database secret retrieved successfully")

        logger.info("Connecting to RDS")

        conn = pymysql.connect(
            host=param("endpoint"),
            port=int(param("port")),
            user=param("username"),
            password=secret["password"],
            database=param("name"),
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=10
        )

        logger.info("RDS connection established")

        try:
            with conn.cursor() as cur:
                patient_id = detail.get("patientId")

                logger.info(
                    "Looking up patient details. PatientId=%s",
                    patient_id
                )

                cur.execute(
                    "SELECT email,name FROM patients WHERE patient_id=%s",
                    (patient_id,)
                )

                patient = cur.fetchone()

                if not patient:
                    raise RuntimeError(
                        f"Patient not found for notification: {patient_id}"
                    )

                if not patient.get("email"):
                    raise RuntimeError(
                        f"Patient email missing for notification: {patient_id}"
                    )

                logger.info("Patient email retrieved successfully")

        finally:
            conn.close()
            logger.info("RDS connection closed")

        expires_at = detail.get("expiresAt")
        expires = (
            format_expiration_time(expires_at)
            if expires_at
            else "15 minutes from now"
        )

        logger.info(
            "Preparing offer notification. ExpiresAt=%s DisplayExpiry=%s",
            expires_at,
            expires,
        )

        patient_name = patient.get("name") or "there"

        # Escape dynamic values before inserting them into HTML.
        safe_patient_name = html.escape(str(patient_name))
        safe_expires = html.escape(str(expires))
        safe_confirm_url = html.escape(confirm_url, quote=True)
        safe_decline_url = html.escape(decline_url, quote=True)

        text_body = (
            f"Hello {patient_name},\n\n"
            "GOOD NEWS: AN APPOINTMENT SLOT HAS OPENED UP FOR YOU\n"
            "----------------------------------------------------\n"
            "You joined the MediSlot waitlist, and a slot has now become "
            "available. We are holding it for you for a short time.\n\n"
            f"RESPOND BEFORE: {expires}\n\n"
            "WHAT YOU NEED TO DO\n"
            "1. Choose Confirm to book the slot, or Decline to give it up.\n"
            "2. Log in to your MediSlot patient account when asked.\n"
            "3. We will process your response straight away.\n\n"
            f"CONFIRM (book this slot):\n{confirm_url}\n\n"
            f"DECLINE (give up this slot):\n{decline_url}\n\n"
            "IF YOU DO NOT RESPOND\n"
            "The hold will expire and the slot will be offered to the next "
            "patient on the waitlist.\n\n"
            "This is an automated MediSlot notification. "
            "Please do not reply to this email."
        )

        html_body = f"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="light">
    <title>MediSlot Waitlist Offer</title>
</head>
<body style="margin:0; padding:0; background-color:#efe7d8; font-family:'Segoe UI', Arial, Helvetica, sans-serif; color:#22262d;">

    <!-- Hidden preview text shown in the inbox list -->
    <div style="display:none; max-height:0; overflow:hidden; opacity:0; font-size:1px; line-height:1px; color:#efe7d8;">
        A slot has opened up for you. Respond before {safe_expires} or it goes to the next patient.
    </div>

    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#efe7d8;">
        <tr>
            <td align="center" style="padding:28px 12px;">

                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:600px; background-color:#f8f4ec; border:1px solid #ddd2bd; border-radius:16px; overflow:hidden;">

                    <!-- Header -->
                    <tr>
                        <td align="center" style="background-color:#22262d; padding:26px 24px;">
                            <span style="font-size:30px; font-weight:700; letter-spacing:0.5px; color:#f8f4ec;">Medi</span><span style="font-size:30px; font-weight:700; letter-spacing:0.5px; color:#6ea3ff;">Slot</span>
                        </td>
                    </tr>

                    <!-- Action banner -->
                    <tr>
                        <td align="center" style="background-color:#2f6fdb; padding:26px 28px;">
                            <div style="font-size:12px; font-weight:700; letter-spacing:2px; color:#cfe0ff; text-transform:uppercase; margin-bottom:8px;">
                                Action needed
                            </div>
                            <div style="font-size:26px; line-height:1.3; font-weight:700; color:#ffffff;">
                                A slot has opened up for you
                            </div>
                        </td>
                    </tr>

                    <!-- Body -->
                    <tr>
                        <td style="padding:32px 32px 8px;">

                            <p style="margin:0 0 14px; font-size:16px; line-height:1.6; color:#22262d;">
                                Hello <strong>{safe_patient_name}</strong>,
                            </p>

                            <p style="margin:0 0 22px; font-size:15px; line-height:1.7; color:#4b4639;">
                                You joined the MediSlot waitlist, and an appointment slot has now
                                become available. We are holding it for you for a short time so
                                you can decide.
                            </p>

                            <!-- Deadline box -->
                            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 26px;">
                                <tr>
                                    <td style="background-color:#22262d; border-radius:10px; padding:18px 22px;">
                                        <div style="font-size:11px; font-weight:700; letter-spacing:2px; color:#6ea3ff; text-transform:uppercase; margin-bottom:6px;">
                                            Respond before
                                        </div>
                                        <div style="font-size:20px; font-weight:700; color:#f8f4ec;">
                                            {safe_expires}
                                        </div>
                                    </td>
                                </tr>
                            </table>

                            <!-- Steps -->
                            <div style="font-size:13px; font-weight:700; letter-spacing:1.5px; color:#22262d; text-transform:uppercase; margin-bottom:14px;">
                                What you need to do
                            </div>

                            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 8px;">
                                <tr>
                                    <td width="40" valign="top" style="padding:0 0 14px;">
                                        <div style="width:28px; height:28px; line-height:28px; text-align:center; border-radius:14px; background-color:#2f6fdb; color:#ffffff; font-weight:700; font-size:14px;">1</div>
                                    </td>
                                    <td valign="top" style="padding:3px 0 14px; font-size:15px; line-height:1.6; color:#22262d;">
                                        Choose <strong>Confirm</strong> to book the slot, or
                                        <strong>Decline</strong> to give it up.
                                    </td>
                                </tr>
                                <tr>
                                    <td width="40" valign="top" style="padding:0 0 14px;">
                                        <div style="width:28px; height:28px; line-height:28px; text-align:center; border-radius:14px; background-color:#2f6fdb; color:#ffffff; font-weight:700; font-size:14px;">2</div>
                                    </td>
                                    <td valign="top" style="padding:3px 0 14px; font-size:15px; line-height:1.6; color:#22262d;">
                                        Log in to your <strong>MediSlot patient account</strong>
                                        when asked.
                                    </td>
                                </tr>
                                <tr>
                                    <td width="40" valign="top" style="padding:0 0 6px;">
                                        <div style="width:28px; height:28px; line-height:28px; text-align:center; border-radius:14px; background-color:#2f6fdb; color:#ffffff; font-weight:700; font-size:14px;">3</div>
                                    </td>
                                    <td valign="top" style="padding:3px 0 6px; font-size:15px; line-height:1.6; color:#22262d;">
                                        We process your response straight away.
                                    </td>
                                </tr>
                            </table>

                        </td>
                    </tr>

                    <!-- Buttons -->
                    <tr>
                        <td align="center" style="padding:18px 32px 10px;">
                            <table role="presentation" cellpadding="0" cellspacing="0" border="0">
                                <tr>
                                    <td align="center" style="border-radius:8px; background-color:#2f6fdb;">
                                        <a href="{safe_confirm_url}" style="display:inline-block; padding:15px 38px; font-size:16px; font-weight:700; color:#ffffff; text-decoration:none; border-radius:8px;">
                                            &#10003;&nbsp; Confirm slot
                                        </a>
                                    </td>
                                    <td width="14" style="font-size:0; line-height:0;">&nbsp;</td>
                                    <td align="center" style="border-radius:8px; border:2px solid #22262d; background-color:#f8f4ec;">
                                        <a href="{safe_decline_url}" style="display:inline-block; padding:13px 34px; font-size:16px; font-weight:700; color:#22262d; text-decoration:none; border-radius:8px;">
                                            Decline
                                        </a>
                                    </td>
                                </tr>
                            </table>
                        </td>
                    </tr>

                    <!-- If no response -->
                    <tr>
                        <td style="padding:22px 32px 8px;">
                            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                                <tr>
                                    <td style="background-color:#ffffff; border:1px solid #ddd2bd; border-left:5px solid #22262d; border-radius:8px; padding:16px 18px;">
                                        <div style="font-size:14px; font-weight:700; color:#22262d; margin-bottom:4px;">
                                            If you do not respond
                                        </div>
                                        <div style="font-size:14px; line-height:1.6; color:#4b4639;">
                                            The hold will expire and the slot will be offered to the
                                            next patient on the waitlist.
                                        </div>
                                    </td>
                                </tr>
                            </table>
                        </td>
                    </tr>

                    <!-- Fallback links -->
                    <tr>
                        <td style="padding:22px 32px 28px;">
                            <p style="margin:0 0 8px; font-size:13px; line-height:1.6; color:#6b6558;">
                                If the buttons do not work, copy these links into your browser:
                            </p>
                            <p style="margin:0 0 6px; font-size:12px; line-height:1.6; color:#6b6558; overflow-wrap:anywhere; word-break:break-all;">
                                <strong style="color:#22262d;">Confirm:</strong>
                                <a href="{safe_confirm_url}" style="color:#2f6fdb;">{safe_confirm_url}</a>
                            </p>
                            <p style="margin:0; font-size:12px; line-height:1.6; color:#6b6558; overflow-wrap:anywhere; word-break:break-all;">
                                <strong style="color:#22262d;">Decline:</strong>
                                <a href="{safe_decline_url}" style="color:#2f6fdb;">{safe_decline_url}</a>
                            </p>
                        </td>
                    </tr>

                    <!-- Footer -->
                    <tr>
                        <td align="center" style="background-color:#22262d; padding:20px 24px;">
                            <p style="margin:0 0 4px; font-size:12px; color:#c9c1b0;">
                                This is an automated MediSlot notification. Please do not reply to this email.
                            </p>
                            <p style="margin:0; font-size:12px; color:#8f8878;">
                                &copy; MediSlot. All rights reserved.
                            </p>
                        </td>
                    </tr>

                </table>

            </td>
        </tr>
    </table>

</body>
</html>
"""

        logger.info("Sending notification through Amazon SES")

        response = ses.send_email(
            Source=sender,
            Destination={
                "ToAddresses": [patient["email"]]
            },
            Message={
                "Subject": {
                    "Data": "Action needed: a MediSlot appointment slot is open for you"
                },
                "Body": {
                    "Text": {
                        "Data": text_body,
                        "Charset": "UTF-8"
                    },
                    "Html": {
                        "Data": html_body,
                        "Charset": "UTF-8"
                    }
                }
            }
        )

        logger.info(
            "SES accepted notification. MessageId=%s PatientId=%s",
            response.get("MessageId"),
            detail.get("patientId")
        )

        return {
            "sent": True,
            "messageId": response.get("MessageId")
        }

    except (ClientError, BotoCoreError):
        logger.exception("AWS service error during notification processing")
        raise

    except Exception:
        logger.exception("Unexpected notification processing error")
        raise