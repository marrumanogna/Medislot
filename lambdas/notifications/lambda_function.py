"""MediSlot Milestone 6: notification consumer (EventBridge -> SQS -> this Lambda -> SNS).

Runs OUTSIDE the VPC: it needs no database, only the event payload, DynamoDB and SNS.
Exactly-once: a conditional put into the NotificationLog table (key = event id + recipient) is made
BEFORE publishing. A redelivered SQS message or a second dispatcher run hits the condition and is skipped.
If SNS fails the log row is deleted and the message returns to the queue (then the DLQ after retries).
"""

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


def when(value):
    """Human readable time with the offset it was issued in, e.g. 'Thu 26 Nov 2026, 10:00 AM (UTC+05:30)'."""
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    off = dt.strftime("%z")
    return dt.strftime("%a %d %b %Y, %I:%M %p") + (f" (UTC{off[:3]}:{off[3:]})" if off else "")


IST = timezone(timedelta(hours=5, minutes=30))
WIDTH = 52
TIER_TEXT = {"T1": "Cancelled more than 48 hours before the appointment",
             "T2": "Cancelled 24 to 48 hours before the appointment",
             "T3": "Cancelled 6 to 24 hours before the appointment",
             "T4": "Cancelled less than 6 hours before the appointment",
             "DOCTOR_CANCELLED": "Cancelled by the doctor"}


def to_ist(value):
    """Event times arrive in UTC ('...Z') or IST; the e-mail always shows IST."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(IST)


def date_text(value):
    dt = to_ist(value)
    return dt.strftime("%A, %d %B %Y") if dt else None


def time_text(value):
    dt = to_ist(value)
    return dt.strftime("%I:%M %p").lstrip("0") + " IST" if dt else None


def section(title, rows):
    rows = [(k, v) for k, v in rows if v not in (None, "")]
    if not rows:
        return ""
    width = max(len(k) for k, _ in rows)
    return title.upper() + "\n" + "-" * WIDTH + "\n" + "\n".join(f"{k.ljust(width)} : {v}" for k, v in rows) + "\n\n"


def compose(detail_type, rtype, d):
    """Returns (subject, one-line text, plain-text e-mail body). SNS e-mail is plain text only."""
    patient = rtype == "patient"
    appt_id = f"#{d['appointment_id']}" if d.get("appointment_id") is not None else None
    start = d.get("slot_start")
    who = ("Doctor", d.get("doctor_name")) if patient else ("Patient", d.get("patient_name"))
    when_rows = [("Date", date_text(start)), ("Time", time_text(start))]
    place = section("Location", [("Hospital", d.get("hospital_name")), ("Address", d.get("hospital_address"))]) if patient else ""
    blocks, closing = [], ""
    if detail_type == "AppointmentBooked":
        title, tag = "Appointment Booked", "BOOKED"
        lead = "Your appointment is confirmed." if patient else "A patient has booked an appointment with you."
        if d.get("via") == "waitlist":
            lead += " It was booked from the waitlist."
        blocks = [section("Appointment details", [("Appointment ID", appt_id)] + when_rows + [who,
                          ("Consultation type", d.get("consultation_type")), ("Fee", d.get("fee"))]), place]
        closing = "Please arrive a few minutes early. To change or cancel, use the MediSlot app." if patient else ""
    elif detail_type == "AppointmentRescheduled":
        title, tag = "Appointment Rescheduled", "RESCHEDULED"
        lead = "Your appointment has been moved to a new time." if patient else "An appointment on your schedule has been rescheduled."
        blocks = [section("Previous time", [("Date", date_text(d.get("old_start"))), ("Time", time_text(d.get("old_start")))]),
                  section("New time", [("Appointment ID", appt_id)] + when_rows + [who, ("Consultation type", d.get("consultation_type"))]), place]
    elif detail_type == "AppointmentCancelled":
        by_doctor = d.get("status") == "CANCELLED_BY_DOCTOR"
        title, tag = "Appointment Cancelled", "CANCELLED"
        lead = ("Your appointment was cancelled by the doctor." if by_doctor else
                "Your appointment has been cancelled." if patient else "A patient has cancelled an appointment.")
        blocks = [section("Cancelled appointment", [("Appointment ID", appt_id), who, ("Consultation type", d.get("consultation_type")),
                          ("Cancelled by", "Doctor" if by_doctor else "Patient"), ("Reason", d.get("reason"))])]
        if patient and d.get("refund_amount") is not None:
            blocks.append(section("Refund", [("Refund amount", d.get("refund_amount")), ("Refund percent", f"{d.get('refund_percent')}%"),
                                             ("Policy", TIER_TEXT.get(d.get("tier")))]))
        closing = "You can book another slot any time from the MediSlot app." if patient else ""
    elif detail_type == "WaitlistOfferIssued":
        title, tag = "Waitlist Seat Available", "WAITLIST OFFER"
        lead = "Good news - a seat opened up for a slot you were waiting for, and it is being held for you."
        respond = None
        if d.get("expires_at"):
            exp = d["expires_at"]
            exp = datetime.fromtimestamp(int(exp), timezone.utc).isoformat() if str(exp).isdigit() else exp
            respond = f"{date_text(exp)}, {time_text(exp)}" if to_ist(exp) else None
        blocks = [section("Offer details", [("Offer ID", d.get("offer_id"))] + when_rows + [who, ("Consultation type", d.get("consultation_type"))]),
                  place, section("Action required", [("Respond by", respond)])]
        closing = "Accept the offer in the MediSlot app before it expires; otherwise the seat passes to the next patient."
    elif detail_type == "WaitlistOfferExpired":
        title, tag = "Waitlist Offer Expired", "WAITLIST EXPIRED"
        lead = "The seat that was held for you was not accepted in time and has been released."
        blocks = [section("Offer details", [("Offer ID", d.get("offer_id")), who, ("Consultation type", d.get("consultation_type"))])]
        closing = "You can join the waitlist again or browse other slots in the MediSlot app."
    else:
        hours = d.get("hours_before")
        title = f"{hours}-Hour Appointment Reminder" if hours else "Appointment Reminder"
        tag = f"REMINDER {hours}H" if hours else "REMINDER"
        lead = f"Your appointment is in about {hours} hours." if hours else "Your appointment is coming up."
        blocks = [section("Appointment details", [("Appointment ID", appt_id)] + when_rows + [who, ("Consultation type", d.get("consultation_type"))]), place]
        closing = "Need to change plans? Reschedule or cancel from the MediSlot app. Late cancellations may reduce your refund."
    body = (f"MEDISLOT  |  {tag}\n" + "=" * WIDTH + "\n\nHello,\n\n" + lead + "\n\n" + "".join(blocks)
            + (closing + "\n\n" if closing else "") + "Regards,\nThe MediSlot Team\n" + "-" * WIDTH
            + "\nThis is an automated message. Please do not reply.")
    short = [f"{k}: {v}" for k, v in [("Appointment", appt_id), ("When", " ".join(x for x in (date_text(start), time_text(start)) if x)), who] if v]
    return f"MediSlot - {title}", lead + (" " + " | ".join(short) if short else ""), body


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
    subject, text, email_body = compose(detail_type, rtype, detail)
    try:
        sns().publish(
            TopicArn=os.environ["PATIENT_TOPIC_ARN" if rtype == "patient" else "DOCTOR_TOPIC_ARN"],
            Subject=subject[:100],
            MessageStructure="json",
            Message=json.dumps({
                "default": json.dumps({"event": detail_type, "recipient": rtype, "recipient_id": rid, "text": text,
                                       "detail": detail}, default=str),
                "email": email_body}),
            MessageAttributes={"event_type": {"DataType": "String", "StringValue": detail_type},
                               "recipient_id": {"DataType": "String", "StringValue": str(rid)}})
    except Exception:
        dispatch_log().delete_item(Key={"dispatch_key": key})  # let the retry send it
        raise
    metric("NotificationsDispatched")
    logger.info("Notification sent: event=%s recipient=%s#%s key=%s", detail_type, rtype, rid, key)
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