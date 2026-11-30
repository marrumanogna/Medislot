"""MediSlot Milestone 6: notification consumer (EventBridge -> SQS -> this Lambda -> SNS).

Runs OUTSIDE the VPC: it needs no database, only the event payload, DynamoDB and SNS.
Exactly-once: a conditional put into the NotificationLog table (key = event id + recipient) is made
BEFORE publishing. A redelivered SQS message or a second dispatcher run hits the condition and is skipped.
If SNS fails the log row is deleted and the message returns to the queue (then the DLQ after retries).
"""

from html import escape
import json
import logging
import os
import time
from datetime import datetime

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)
ENV = os.environ.get("ENVIRONMENT", "dev")
LOG_TTL = 30 * 24 * 3600

_sns = _log = _ses = None


def sns():
    global _sns
    _sns = _sns or boto3.client("sns")
    return _sns


def ses():
    global _ses
    _ses = _ses or boto3.client("ses")
    return _ses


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


def compose(detail_type, rtype, d):
    """Returns (subject, one-line text, formatted e-mail body)."""
    patient = rtype == "patient"
    rows = []
    if d.get("appointment_id") is not None:
        rows.append(("Appointment", f"#{d['appointment_id']}"))
    if d.get("slot_start"):
        rows.append(("When", when(d["slot_start"])))
    closing = ""
    if detail_type == "AppointmentBooked":
        title = "Appointment booked"
        lead = "Your appointment is confirmed." if patient else "A patient has booked an appointment with you."
    elif detail_type == "AppointmentRescheduled":
        title = "Appointment rescheduled"
        lead = "Your appointment has been moved to the time below." if patient else "An appointment on your schedule was rescheduled."
    elif detail_type == "AppointmentCancelled":
        by_doctor = d.get("status") == "CANCELLED_BY_DOCTOR"
        title = "Appointment cancelled"
        lead = ("Your appointment was cancelled by the doctor." if by_doctor else
                "Your appointment has been cancelled." if patient else "A patient cancelled an appointment.")
        if patient and d.get("refund_amount") is not None:
            rows.append(("Refund", f"{d.get('refund_amount')} ({d.get('refund_percent')}%)"))
    elif detail_type == "WaitlistOfferIssued":
        title = "A seat is held for you"
        lead = "A seat has opened up for a slot you were waiting for, and it is being held for you."
        rows.append(("Offer", str(d.get("offer_id"))))
        if d.get("expires_at"):
            rows.append(("Respond by", when(d["expires_at"])))
        closing = "Please accept the offer before it expires, otherwise the seat passes to the next patient."
    elif detail_type == "WaitlistOfferExpired":
        title = "Your waitlist offer expired"
        lead = "The seat that was held for you was not accepted in time and has been released."
        rows.append(("Offer", str(d.get("offer_id"))))
    else:
        hours = d.get("hours_before")
        title = "Appointment reminder"
        lead = f"Your appointment starts in about {hours} hours." if hours else "Your appointment is coming up."
<<<<<<< HEAD
    # Keep the original machine-readable notification text unchanged.
    text = lead + (" " + " | ".join(f"{k}: {v}" for k, v in rows) if rows else "")

    # Email-only formatting; retain the original machine-readable text.
    data = {**d, **(d.get("email_details") or {})}
    def field(key):
        return str(data.get(key) or "Not available")
    def date_time(key):
        return when(data.get(key)) or "Not available"
    status, action = {
        "AppointmentBooked": ("CONFIRMED", "Please review your appointment schedule."),
        "AppointmentRescheduled": ("RESCHEDULED", "Please follow the new appointment schedule."),
        "AppointmentCancelled": ("CANCELLED", "This appointment is no longer scheduled."),
        "WaitlistOfferIssued": ("ACTION REQUIRED", closing),
        "WaitlistOfferExpired": ("OFFER EXPIRED", "Please check available appointments in MediSlot if you still need a consultation."),
    }.get(detail_type, ("UPCOMING", "Please be ready at the scheduled time."))
    heading = title
    if detail_type == "AppointmentBooked" and d.get("via") == "waitlist":
        heading = "Reserved seat booking confirmed"
        lead = "Your reserved seat has been successfully booked." if patient else "A patient has booked a reserved seat with you."
    if detail_type == "ReminderDue" and d.get("hours_before"):
        heading = f"{d['hours_before']}-hour appointment reminder"
    separator = "--------------------------------------------------"
    recipient_name = data.get('patient_name' if patient else 'doctor_name') or ('Patient' if patient else 'Doctor')
    lines = [f"Hello,", "", separator, "MEDISLOT | Appointment Services", separator,
             "", heading.upper(), f"Status: {status}", "", lead, "",
             "CONSULTATION DETAILS", separator,
             f"Patient name: {field('patient_name')}",
             f"Doctor name: {field('doctor_name')}",
             f"Specialization: {field('specialization')}",
             f"Consultation type: {field('consultation_type')}", "",
             "APPOINTMENT SCHEDULE", separator]
    if detail_type == "AppointmentRescheduled":
        lines.extend([f"Previous start: {date_time('old_start')}", f"Previous end: {date_time('old_end')}", "", "UPDATED SCHEDULE", separator])
    lines.extend([f"Start time: {date_time('slot_start')}", f"End time: {date_time('slot_end')}"])
    if detail_type == "AppointmentBooked" and d.get("fee") is not None:
        lines.extend(["", "BOOKING DETAILS", separator, f"Consultation fee: {d['fee']}"])
    if detail_type == "AppointmentCancelled":
        lines.extend(["", "CANCELLATION DETAILS", separator, "Cancelled by: " + ("Doctor" if d.get("status") == "CANCELLED_BY_DOCTOR" else "Patient")])
        if d.get("reason"):
            lines.append(f"Reason: {d['reason']}")
        if patient and d.get("refund_amount") is not None:
            lines.extend([f"Refund amount: {d['refund_amount']}", f"Refund percentage: {d.get('refund_percent')}%"])
    if detail_type == "WaitlistOfferIssued":
        lines.extend(["", "RESERVATION DETAILS", separator, f"Accept before: {date_time('expires_at')}", "Your seat is held temporarily; booking is not yet confirmed."])
    if detail_type == "WaitlistOfferExpired":
        lines.extend(["", "RESERVATION DETAILS", separator, "The reservation is no longer available."])
    lines.extend(["", "NEXT STEPS", separator, action, "", "Regards,", "The MediSlot Team", "", "Automated notification | please do not reply."])
    body = "\n".join(lines)
    return f"MediSlot: {title}", text, body


def html_email(detail_type, rtype, detail, body):
    """Render the same approved plain-text content as email-safe HTML."""
    lines = body.splitlines()
    heading = lines[6]
    status = lines[7].removeprefix("Status: ")
    color, tint = {
        "CONFIRMED": ("#166534", "#dcfce7"),
        "CANCELLED": ("#b91c1c", "#fee2e2"),
        "OFFER EXPIRED": ("#b91c1c", "#fee2e2"),
        "ACTION REQUIRED": ("#92400e", "#fef3c7"),
        "RESCHEDULED": ("#1d4ed8", "#dbeafe"),
        "UPCOMING": ("#1d4ed8", "#dbeafe"),
    }.get(status, ("#334155", "#e2e8f0"))
    if detail_type == "ReminderDue" and str(detail.get("hours_before")) == "2":
        color, tint = "#92400e", "#fef3c7"
    sections = []
    current = None
    headings = {"CONSULTATION DETAILS", "APPOINTMENT SCHEDULE", "UPDATED SCHEDULE",
                "BOOKING DETAILS", "CANCELLATION DETAILS", "RESERVATION DETAILS", "NEXT STEPS"}
    for line in lines[10:]:
        if line == "Regards,":
            break
        if line in headings:
            current = (line, [])
            sections.append(current)
        elif current and line and not line.startswith("-----"):
            current[1].append(line)
    def row(label, value):
        return (f'<tr><td style="padding:7px 0;color:#64748b;font-size:14px;vertical-align:top">{escape(label)}</td>'
                f'<td align="right" style="padding:7px 0 7px 12px;color:#172033;font-size:14px;font-weight:600;overflow-wrap:anywhere">{escape(value)}</td></tr>')
    chunks = []
    for name, values in sections:
        rows, notes = [], []
        for value in values:
            if ": " in value and name != "NEXT STEPS":
                label, val = value.split(": ", 1)
                if label.startswith("Refund "):
                    continue
                rows.append(row(label, val))
            else:
                notes.append(f'<p style="margin:8px 0;line-height:1.6">{escape(value)}</p>')
        title = "What's next?" if name == "NEXT STEPS" else name.capitalize()
        chunks.append(f'<h2 style="font-size:16px;margin:24px 0 8px;color:#172033">{escape(title)}</h2>'
                      + ('<table role="presentation" width="100%" cellspacing="0" cellpadding="0">'+''.join(rows)+'</table>' if rows else '') + ''.join(notes))
        if name == "CANCELLATION DETAILS" and rtype == "patient" and detail.get("refund_amount") is not None:
            amount = escape(str(detail["refund_amount"]))
            percent = detail.get("refund_percent")
            pct = f'<p style="margin:8px 0 0">{escape(str(percent))}% refund</p>' if percent is not None else ''
            chunks.append(f'<div style="margin:16px 0;padding:16px;border:1px solid #cce4d4;border-radius:12px;color:#166534"><div style="font-size:13px;font-weight:600">REFUND DETAILS</div><div style="font-size:24px;font-weight:700;margin-top:6px">{amount}</div>{pct}</div>')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:16px;background:#f5f7fa;font-family:Arial,sans-serif;color:#172033;font-size:14px">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:680px;background:#ffffff;border:1px solid #dce2e8;border-radius:16px;overflow:hidden">
<tr><td style="background:#e8f0f8;padding:18px 20px;color:#204d76"><span style="font-size:22px;font-weight:700">&#9825; MediSlot</span><div style="font-size:12px;margin-top:4px">Appointment Services</div></td></tr>
<tr><td style="padding:22px 20px"><span style="display:inline-block;background:{tint};color:{color};border-radius:12px;padding:5px 9px;font-size:12px;font-weight:700">{escape(heading)}</span>
<h1 style="font-size:20px;margin:18px 0 10px">{escape(lines[0])}</h1><p style="line-height:1.6">{escape(lines[9])}</p>
{''.join(chunks)}<p style="margin-top:24px">Regards,</p><p style="font-weight:600">The MediSlot Team</p></td></tr>
<tr><td align="center" style="border-top:1px solid #e5e7eb;padding:16px;color:#64748b;font-size:12px">Automated notification | Please do not reply.</td></tr>
</table></td></tr></table></body></html>"""
=======
    labels = {"Appointment": "Appointment ID", "When": "Date & time", "Offer": "Offer ID"}
    line = "-" * 40
    drows = [(labels.get(k, k), v) for k, v in rows]
    width = max([len(k) for k, _ in drows] or [0])
    details = "\n".join(f"  {k.ljust(width)} : {v}" for k, v in drows)
    body = (f"MediSlot | Appointment Services\n{'=' * 40}\n\n[ {title.upper()} ]\n\nHello,\n\n{lead}\n\n"
            + (f"APPOINTMENT DETAILS\n{line}\n{details}\n{line}\n\n" if details else "")
            + (f"{closing}\n\n" if closing else "")
            + f"Regards,\nThe MediSlot Team\n\n{'=' * 40}\nAutomated notification | Please do not reply.")
    return f"MediSlot: {title}", lead + (" " + " | ".join(f"{k}: {v}" for k, v in rows) if rows else ""), body
>>>>>>> 746825d (Update notification email format)


def send(event_key, detail_type, rtype, rid, detail):
    sent = send_channel(event_key, detail_type, rtype, rid, detail)
    address = os.environ.get("PATIENT_NOTIFICATION_EMAIL" if rtype == "patient" else "DOCTOR_NOTIFICATION_EMAIL")
    if address:
        sent = send_channel(event_key, detail_type, rtype, rid, detail, address) or sent
    return sent


def send_channel(event_key, detail_type, rtype, rid, detail, address=None):
    """Returns True when sent, False when it was a duplicate."""
    key = f"{event_key}#{rtype}#{rid}" + ("#ses" if address else "")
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
        if address:
            ses().send_email(Source=os.environ["SES_SENDER_EMAIL"], Destination={"ToAddresses": [address]},
                             Message={"Subject": {"Data": subject, "Charset": "UTF-8"},
                                      "Body": {"Text": {"Data": email_body, "Charset": "UTF-8"},
                                               "Html": {"Data": html_email(detail_type, rtype, detail, email_body), "Charset": "UTF-8"}}})
        else:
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
    if not address:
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
