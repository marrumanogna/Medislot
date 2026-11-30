"""MediSlot Milestone 6: notification consumer (EventBridge -> SQS -> this Lambda -> SNS).

Runs OUTSIDE the VPC: it needs no database, only the event payload, DynamoDB and SNS.
Exactly-once: a conditional put into the NotificationLog table (key = event id + recipient) is made
BEFORE publishing. A redelivered SQS message or a second dispatcher run hits the condition and is skipped.
If SNS fails the log row is deleted and the message returns to the queue (then the DLQ after retries).
"""

import html
import json
import logging
import os
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)
ENV = os.environ.get("ENVIRONMENT", "dev")
LOG_TTL = 30 * 24 * 3600

_sns = _log = None


def sns():
    global _sns
    _sns = _sns or boto3.client("sns")
    return _sns


def dispatch_log():
    global _log
    _log = _log or boto3.resource("dynamodb").Table(f"MediSlot-{ENV}-NotificationLog")
    return _log


def metric(name, value=1):
    print(json.dumps({"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
        "Namespace": "medislot", "Dimensions": [["Environment"]], "Metrics": [{"Name": name, "Unit": "Count"}]}]},
        "Environment": ENV, name: value}))


def recipients(detail_type, d):
    """The Frozen Rule Set notification matrix."""
    patient, doctor = ("patient", d.get("patient_id")), ("doctor", d.get("doctor_id"))
    if detail_type in ("AppointmentBooked", "AppointmentRescheduled"):
        return [patient, doctor]
    if detail_type == "AppointmentCancelled":
        return [patient] if d.get("status") == "CANCELLED_BY_DOCTOR" else [patient, doctor]
    if detail_type in ("WaitlistOfferIssued", "WaitlistOfferExpired", "ReminderDue"):
        return [patient]
    return []


IST = ZoneInfo("Asia/Kolkata")
SENDER = os.environ.get("SES_SENDER", "")
_ses = None


def ses():
    global _ses
    _ses = _ses or boto3.client("ses")
    return _ses


def when(value):
    """e.g. '01 Dec 2026, 09:00 AM IST' (input is UTC ISO, with or without Z / offset)."""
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
    return local.strftime("%a %d %b %Y, %I:%M %p") + f" (UTC{offset})"


def compose(detail_type, rtype, d):
    """Returns (subject, one-line text, plain body, html body). Layout follows the reminder e-mail design."""
    patient = rtype == "patient"
    by_doctor = d.get("status") == "CANCELLED_BY_DOCTOR"
    closing = ""
    if detail_type == "AppointmentBooked":
        title = "Appointment booked"
        lead = "Your appointment is confirmed." if patient else "A patient has booked an appointment with you."
    elif detail_type == "AppointmentRescheduled":
        title = "Appointment rescheduled"
        lead = "Your appointment has been moved to the time below." if patient else "An appointment on your schedule was rescheduled."
    elif detail_type == "AppointmentCancelled":
        title = "Appointment cancelled"
        lead = ("Your appointment was cancelled by the doctor." if by_doctor else
                "Your appointment has been cancelled." if patient else "A patient cancelled an appointment.")
    elif detail_type == "WaitlistOfferIssued":
        title = "A seat is held for you"
        lead = "A seat has opened up for a slot you were waiting for, and it is being held for you."
        closing = "Please accept the offer before it expires, otherwise the seat passes to the next patient."
    elif detail_type == "WaitlistOfferExpired":
        title = "Your waitlist offer expired"
        lead = "The seat that was held for you was not accepted in time and has been released."
    else:
        hours = d.get("hours_before")
        title = f"Appointment reminder \u2014 {hours} hours" if hours else "Appointment reminder"
        lead = (f"This is a reminder that you have an appointment in approximately {hours} hours."
                if hours else "Your appointment is coming up.")
    rows = []
    if d.get("appointment_id") is not None:
        rows.append(("Appointment ID", str(d["appointment_id"])))
    if d.get("offer_id"):
        rows.append(("Offer", str(d["offer_id"])))
    if d.get("patient_name"):
        rows.append(("Patient", d["patient_name"]))
    if d.get("doctor_name"):
        rows.append(("Doctor", d["doctor_name"]))
    if d.get("specialization"):
        rows.append(("Specialization", d["specialization"]))
    if d.get("consultation"):
        rows.append(("Consultation", d["consultation"]))
    if d.get("slot_start"):
        rows.append(("Start", when(d["slot_start"])))
    if d.get("slot_end"):
        rows.append(("End", when(d["slot_end"])))
    if d.get("expires_at"):
        rows.append(("Respond by", when(d["expires_at"])))
    if d.get("fee") is not None:
        rows.append(("Fee (INR)", str(d["fee"])))
    if detail_type == "AppointmentCancelled" and patient and d.get("refund_amount") is not None:
        rows.append(("Refund (INR)", f"{d.get('refund_amount')} ({d.get('refund_percent')}%)"))
    name = d.get("patient_name") if patient else d.get("doctor_name")
    greeting = f"Dear {name}," if name else "Hello,"
    esc = html.escape
    tr = "".join(f'<tr><td style="padding:8px 12px;color:#555;width:38%">{esc(k)}</td>'
                 f'<td style="padding:8px 12px;color:#111">{esc(v)}</td></tr>' for k, v in rows)
    page = (f'<div style="font-family:Segoe UI,Arial,sans-serif;font-size:15px;color:#222;max-width:640px">'
            f'<h2 style="color:#0f2a3a">MediSlot {esc(title[0].lower() + title[1:] if title.startswith("Appointment") else title)}</h2>'
            f'<p>{esc(greeting)}</p><p>{esc(lead)}</p>'
            + (f'<table style="width:100%;border-collapse:collapse;background:#eef3f8">{tr}</table>' if tr else "")
            + (f'<p>{esc(closing)}</p>' if closing else "")
            + '<p>Open MediSlot to manage your appointment.</p><p>Team MediSlot</p>'
            '<p style="color:#888;font-size:12px">This is an automated message, please do not reply.</p></div>')
    details = "\n".join(f"  {k}: {v}" for k, v in rows)
    plain = (
        f"{greeting}\n\n{lead}\n"
        + (f"\n{details}\n" if details else "")
        + (f"\n{closing}\n" if closing else "")
        + "\nOpen MediSlot to manage your appointment.\nTeam MediSlot"
        + "\n\nThis is an automated message, please do not reply."
    )
    subject = f"MediSlot: {title}"
    return subject, lead + (" " + " | ".join(f"{k}: {v}" for k, v in rows) if rows else ""), plain, page


def send(event_key, detail_type, rtype, rid, detail):
    """Returns True when sent, False when it was a duplicate."""
    key = f"{event_key}#{rtype}#{rid}"
    try:
        dispatch_log().put_item(
            Item={"dispatch_key": key, "event_type": detail_type, "created_at": int(time.time()),
                  "expires_at": int(time.time()) + LOG_TTL},
            ConditionExpression="attribute_not_exists(dispatch_key)")
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.info("Duplicate notification skipped: key=%s", key)
            return False
        raise
    subject, text, plain, page = compose(detail_type, rtype, detail)
    to = detail.get(f"{rtype}_email")
    try:
        if to and SENDER:  # direct, formatted e-mail to the person concerned
            ses().send_email(
                Source=SENDER, Destination={"ToAddresses": [to]},
                Message={"Subject": {"Data": subject[:200], "Charset": "UTF-8"},
                         "Body": {"Text": {"Data": plain, "Charset": "UTF-8"},
                                  "Html": {"Data": page, "Charset": "UTF-8"}}})
        else:  # no address / sender configured: keep the old topic publish so the event is still recorded
            sns().publish(
                TopicArn=os.environ["PATIENT_TOPIC_ARN" if rtype == "patient" else "DOCTOR_TOPIC_ARN"],
                Subject=subject[:100], MessageStructure="json",
                Message=json.dumps({"default": json.dumps({"event": detail_type, "recipient": rtype, "recipient_id": rid,
                                                           "text": text, "detail": detail}, default=str), "email": plain}),
                MessageAttributes={"event_type": {"DataType": "String", "StringValue": detail_type},
                                   "recipient_id": {"DataType": "String", "StringValue": str(rid)}})
    except Exception:
        dispatch_log().delete_item(Key={"dispatch_key": key})  # let the retry send it
        raise
    metric("NotificationsDispatched")
    logger.info("Notification sent: event=%s recipient=%s#%s via=%s key=%s", detail_type, rtype, rid,
                "ses" if (to and SENDER) else "sns", key)
    return True


def handler(event, context):
    failures = []
    logger.info("Notification batch received: request_id=%s records=%s",
                getattr(context, "aws_request_id", "-"), len(event.get("Records", [])))
    for rec in event.get("Records", []):
        try:
            msg = json.loads(rec["body"])
            dt, detail = msg.get("detail-type"), msg.get("detail") or {}
            if dt == "ReminderDue":
                event_key = f"{detail.get('appointment_id')}#{detail.get('interval')}"
            else:
                event_key = msg.get("id") or rec["messageId"]
            for rtype, rid in recipients(dt, detail):
                if rid is not None:
                    send(event_key, dt, rtype, rid, detail)
        except Exception:
            logger.exception("Notification failed: message_id=%s", rec.get("messageId"))
            failures.append({"itemIdentifier": rec["messageId"]})
    logger.info("Notification batch done: failed=%s", len(failures))
    return {"batchItemFailures": failures}
