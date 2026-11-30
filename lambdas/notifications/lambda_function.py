
"""MediSlot Milestone 6: notification consumer (EventBridge -> SQS -> Lambda -> SNS).

Runs outside the VPC. Uses the event payload, DynamoDB and SNS.

NotificationLog uses a conditional write to prevent duplicate dispatches.
If SNS publishing fails, the log row is deleted so SQS can retry.
"""
import html
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ENV = os.environ.get("ENVIRONMENT", "dev")
LOG_TTL = 30 * 24 * 3600
IST = timezone(timedelta(hours=5, minutes=30))

_sns = None
_log = None


def sns():
    global _sns
    _sns = _sns or boto3.client("sns")
    return _sns


def dispatch_log():
    global _log
    _log = _log or boto3.resource("dynamodb").Table(
        f"MediSlot-{ENV}-NotificationLog"
    )
    return _log


def metric(name, value=1):
    print(json.dumps({
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "medislot",
                "Dimensions": [["Environment"]],
                "Metrics": [{"Name": name, "Unit": "Count"}]
            }]
        },
        "Environment": ENV,
        name: value
    }))


def recipients(detail_type, d):
    """Return recipients according to the notification rule set."""

    patient = ("patient", d.get("patient_id"))
    doctor = ("doctor", d.get("doctor_id"))

    if detail_type in ("AppointmentBooked", "AppointmentRescheduled"):
        return [patient, doctor]

    if detail_type == "AppointmentCancelled":
        if d.get("status") == "CANCELLED_BY_DOCTOR":
            return [patient]
        return [patient, doctor]

    if detail_type in (
        "WaitlistOfferIssued",
        "WaitlistOfferExpired",
        "ReminderDue"
    ):
        return [patient]

    return []


def when(value):
    """Format timestamps in IST with weekday and UTC offset."""

    if not value:
        return ""

    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    local = dt.astimezone(IST)

    offset = local.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}"

    return (
        local.strftime("%a %d %b %Y, %I:%M %p")
        + f" (UTC{offset})"
    )


def compose(detail_type, rtype, d):
    """Return (subject, summary, plain-text body, HTML body)."""

    patient = rtype == "patient"

    rows = [
        (key, value)
        for key, value in (
            ("Appointment ID", d.get("appointment_id")),
            ("Patient", d.get("patient_name")),
            ("Doctor", d.get("doctor_name")),
            ("Specialization", d.get("specialization")),
            ("Consultation", d.get("consultation")),
            ("Start", when(d.get("slot_start"))),
            ("End", when(d.get("slot_end"))),
            ("Fee (INR)", d.get("fee")),
        )
        if value not in (None, "")
    ]

    closing = "Open MediSlot to manage your appointment."
    subject = None

    if detail_type == "AppointmentBooked":
        title = "Appointment booked"
        lead = (
            "Your appointment is confirmed."
            if patient
            else "A patient has booked an appointment with you."
        )

    elif detail_type == "AppointmentRescheduled":
        title = "Appointment rescheduled"
        lead = (
            "Your appointment has been moved to the time below."
            if patient
            else "An appointment on your schedule was rescheduled."
        )

    elif detail_type == "AppointmentCancelled":
        title = "Appointment cancelled"
        by_doctor = d.get("status") == "CANCELLED_BY_DOCTOR"

        lead = (
            "Your appointment was cancelled by the doctor."
            if by_doctor
            else (
                "Your appointment has been cancelled."
                if patient
                else "A patient cancelled an appointment."
            )
        )

        if patient and d.get("refund_amount") is not None:
            refund_percent = d.get("refund_percent")
            refund = str(d.get("refund_amount"))

            if refund_percent is not None:
                refund += f" ({refund_percent}%)"

            rows.append(("Refund", refund))

    elif detail_type == "WaitlistOfferIssued":
        title = "A seat is held for you"
        lead = (
            "A seat has opened up for a slot you were waiting for, "
            "and it is being held for you."
        )

        if d.get("offer_id") is not None:
            rows.append(("Offer", str(d["offer_id"])))

        if d.get("expires_at"):
            rows.append(("Respond by", when(d["expires_at"])))

        closing = (
            "Please accept the offer before it expires, "
            "otherwise the seat passes to the next patient."
        )

    elif detail_type == "WaitlistOfferExpired":
        title = "Your waitlist offer expired"
        lead = (
            "The seat that was held for you was not accepted in time "
            "and has been released."
        )

        if d.get("offer_id") is not None:
            rows.append(("Offer", str(d["offer_id"])))

    else:
        hours = d.get("hours_before")
        title = "Appointment reminder"

        subject = (
            f"MediSlot appointment reminder - {hours} hours"
            if hours
            else None
        )

        lead = (
            f"This is a reminder that you have an appointment "
            f"in approximately {hours} hours."
            if hours
            else "Your appointment is coming up."
        )

    name = (
        d.get("patient_name")
        if patient
        else d.get("doctor_name")
    )

    greeting = f"Dear {name}," if name else "Hello,"

    width = max((len(key) for key, _ in rows), default=0)

    details = "\n".join(
        f"{key.ljust(width)} : {value}"
        for key, value in rows
    )

    body = (
        f"{greeting}\n\n"
        f"{lead}\n"
        + (f"\n{details}\n" if details else "")
        + f"\n{closing}\n\n"
        + "Team MediSlot"
        + "\n\nThis is an automated message, please do not reply."
    )

    summary = lead

    if rows:
        summary += " " + " | ".join(
            f"{key}: {value}"
            for key, value in rows
        )

    # Generate the HTML alternative alongside the plain-text email body.
    esc = html.escape

    html_rows = "".join(
        f'<tr>'
        f'<td style="padding:8px 12px;color:#555;width:38%">'
        f'{esc(str(key))}</td>'
        f'<td style="padding:8px 12px;color:#111">'
        f'{esc(str(value))}</td>'
        f'</tr>'
        for key, value in rows
    )

    page = (
        '<div style="font-family:Segoe UI,Arial,sans-serif;'
        'font-size:15px;color:#222;max-width:640px">'
        f'<h2 style="color:#0f2a3a">MediSlot: {esc(title)}</h2>'
        f'<p>{esc(greeting)}</p>'
        f'<p>{esc(lead)}</p>'
        + (
            f'<table style="width:100%;border-collapse:collapse;'
            f'background:#eef3f8">{html_rows}</table>'
            if html_rows else ""
        )
        + f'<p>{esc(closing)}</p>'
        + '<p>Team MediSlot</p>'
        + '<p style="color:#888;font-size:12px">'
        + 'This is an automated message, please do not reply.'
        + '</p></div>'
    )

    return (
        subject or f"MediSlot: {title}",
        summary,
        body,
        page
    )


def send(event_key, detail_type, rtype, rid, detail):
    """Send one notification and skip duplicate events."""

    key = f"{event_key}#{rtype}#{rid}"

    try:
        dispatch_log().put_item(
            Item={
                "dispatch_key": key,
                "event_type": detail_type,
                "created_at": int(time.time()),
                "expires_at": int(time.time()) + LOG_TTL,
            },
            ConditionExpression="attribute_not_exists(dispatch_key)"
        )

    except ClientError as exc:
        if (
            exc.response["Error"]["Code"]
            == "ConditionalCheckFailedException"
        ):
            logger.info(
                "Duplicate notification skipped: key=%s",
                key
            )
            return False

        raise

    try:
        # compose() must be inside this try block. If formatting fails, remove
        # the idempotency record so SQS can retry the notification.
        subject, text, email_body, html_body = compose(
            detail_type,
            rtype,
            detail
        )

        # SNS email subscriptions receive the plain-text email alternative.
        # Include the HTML alternative in the default JSON payload for any
        # downstream consumer that supports rich email rendering.
        sns().publish(
            TopicArn=os.environ[
                "PATIENT_TOPIC_ARN"
                if rtype == "patient"
                else "DOCTOR_TOPIC_ARN"
            ],
            Subject=subject[:100],
            MessageStructure="json",
            Message=json.dumps({
                "default": json.dumps({
                    "event": detail_type,
                    "recipient": rtype,
                    "recipient_id": rid,
                    "text": text,
                    "html": html_body,
                    "detail": detail
                }, default=str),
                "email": email_body
            }),
            MessageAttributes={
                "event_type": {
                    "DataType": "String",
                    "StringValue": detail_type
                },
                "recipient_id": {
                    "DataType": "String",
                    "StringValue": str(rid)
                }
            }
        )

    except Exception:
        # Allow the next SQS delivery to retry instead of being discarded as
        # a duplicate after a failed compose/publish attempt.
        dispatch_log().delete_item(
            Key={"dispatch_key": key}
        )
        raise

    metric("NotificationsDispatched")

    logger.info(
        "Notification sent: event=%s recipient=%s#%s key=%s",
        detail_type,
        rtype,
        rid,
        key
    )

    return True


def handler(event, context):
    """Process SQS notification messages with partial batch failure support."""

    failures = []

    logger.info(
        "Notification batch received: request_id=%s records=%s",
        getattr(context, "aws_request_id", "-"),
        len(event.get("Records", []))
    )

    for rec in event.get("Records", []):
        try:
            msg = json.loads(rec["body"])

            detail_type = msg.get("detail-type")
            detail = msg.get("detail") or {}
            logger.info(
                "Notification routing: event=%s patient_id_present=%s "
                "doctor_id_present=%s detail_keys=%s",
                detail_type,
                detail.get("patient_id") is not None,
                detail.get("doctor_id") is not None,
                sorted(detail.keys())
            )
            if detail_type == "ReminderDue":
                event_key = (
                    f"{detail.get('appointment_id')}"
                    f"#{detail.get('interval')}"
                )
            else:
                event_key = msg.get("id") or rec["messageId"]

            for rtype, rid in recipients(detail_type, detail):
                if rid is not None:
                    send(
                        event_key,
                        detail_type,
                        rtype,
                        rid,
                        detail
                    )

        except Exception:
            logger.exception(
                "Notification failed: message_id=%s",
                rec.get("messageId")
            )

            failures.append({
                "itemIdentifier": rec["messageId"]
            })

    logger.info(
        "Notification batch done: failed=%s",
        len(failures)
    )

    return {"batchItemFailures": failures}
