"""MediSlot Milestone 6: scheduled jobs. Every action is safe to run twice.

    {"action": "reminders"}  every 5 min  -> ReminderDue events at 24 h and 2 h before the start
    {"action": "no_show"}    every 15 min -> CONFIRMED appointments 30 min past slot end become NO_SHOW

Reminders are exactly-once: a conditional put on `appointmentId#interval` in the dispatch log is made
before the event is published; a second run finds the row and skips. Thresholds come from SSM.
"""

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

from common import logged, config, dbconn

logger = logging.getLogger()
logger.setLevel(logging.INFO)
ENV = os.environ.get("ENVIRONMENT", "dev")
DEFAULTS = {"reminder/first-hours": 24, "reminder/second-hours": 2, "reminder/catchup-minutes": 30,
            "noshow/grace-minutes": 30}
_cache = {}


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def ssm_int(name):
    """All four thresholds come from one batched SSM call and are cached for 10 minutes (was 1 call per name per run)."""
    hit = _cache.get(name)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    now, prefix = time.time(), f"/medislot/{ENV}/"
    found = {}
    try:
        from common import ssm
        for p in ssm.get_parameters(Names=[prefix + k for k in DEFAULTS])["Parameters"]:
            found[p["Name"][len(prefix):]] = p["Value"]
    except Exception:
        pass
    for k, default in DEFAULTS.items():
        try:
            _cache[k] = (now, int(found[k]))
        except (KeyError, ValueError):
            _cache[k] = (now, default)
    return _cache[name][1]


def metric(name, value=1, unit="Count"):
    print(json.dumps({"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
        "Namespace": "medislot", "Dimensions": [["Environment"]], "Metrics": [{"Name": name, "Unit": unit}]}]},
        "Environment": ENV, name: value}))


class DispatchLog:
    def __init__(self):
        from common import table
        self.t = table(f"MediSlot-{ENV}-NotificationLog")

    def claim(self, key):
        try:
            self.t.put_item(Item={"dispatch_key": key, "created_at": int(time.time()),
                                  "expires_at": int(time.time()) + 30 * 24 * 3600},
                            ConditionExpression="attribute_not_exists(dispatch_key)")
            return True
        except Exception as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def release(self, key):
        self.t.delete_item(Key={"dispatch_key": key})




def notification_details(detail):
    """Best-effort read-only enrichment; never block the original event."""
    conn = None
    try:
        conn = dbconn(config())
        cur = conn.cursor()
        slot_id = detail.get("new_slot_id") or detail.get("slot_id")
        if slot_id is None:
            cur.execute("SELECT slot_id FROM appointments WHERE appointment_id = %s", (detail.get("appointment_id"),))
            row = cur.fetchone()
            slot_id = row["slot_id"] if row else None
        cur.execute("SELECT pt.full_name AS patient_name, dp.full_name AS doctor_name, dp.specialization, "
                    "c.name AS consultation_type, s.slot_start, s.slot_end "
                    "FROM appointment_slots s JOIN consultation_catalogue c ON c.consultation_type_id=s.consultation_type_id "
                    "LEFT JOIN doctor_profiles dp ON dp.user_id=s.doctor_id "
                    "LEFT JOIN patients pt ON pt.patient_id=%s WHERE s.slot_id=%s", (detail.get("patient_id"), slot_id))
        data = cur.fetchone() or {}
        for key in ("slot_start", "slot_end"):
            if data.get(key):
                data[key] = data[key].isoformat() + "Z"
        if detail.get("old_slot_id"):
            cur.execute("SELECT slot_end FROM appointment_slots WHERE slot_id=%s", (detail["old_slot_id"],))
            old = cur.fetchone()
            if old and old.get("slot_end"):
                data["old_end"] = old["slot_end"].isoformat() + "Z"
        return {**detail, "email_details": data}
    except Exception:
        logger.exception("Notification detail enrichment failed")
        return detail
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def publish(detail):
    detail = notification_details(detail)
    import boto3
    out = boto3.client("events").put_events(Entries=[{
        "Source": "medislot.jobs", "DetailType": "ReminderDue", "Detail": json.dumps(detail, default=str),
        "EventBusName": "default"}])
    if out.get("FailedEntryCount"):
        raise RuntimeError("EventBridge rejected the reminder")


def run_reminders(cur, log, now=None, publisher=publish, hours=None, catchup=None):
    now = now or utcnow()
    hours = hours or (ssm_int("reminder/first-hours"), ssm_int("reminder/second-hours"))
    catchup = catchup if catchup is not None else ssm_int("reminder/catchup-minutes")
    sent = 0
    logger.info("Reminder run started: env=%s now=%s hours=%s catchup_minutes=%s", ENV, now.isoformat(), list(hours), catchup)
    for h in hours:
        upper, lower = now + timedelta(hours=h), now + timedelta(hours=h) - timedelta(minutes=catchup)
        cur.execute("SELECT appointment_id, patient_id, doctor_id, slot_start FROM appointments "
                    "WHERE status = 'CONFIRMED' AND slot_start > %s AND slot_start <= %s AND slot_start > %s",
                    (now, upper, lower))
        due = cur.fetchall()
        logger.info("Reminder window: hours_before=%s window=(%s, %s] appointments_due=%s", h, lower.isoformat(), upper.isoformat(), len(due))
        for a in due:
            interval = f"REMINDER_{h}H"
            key = f"{a['appointment_id']}#{interval}"
            if not log.claim(key):
                logger.info("Reminder skipped (already dispatched): key=%s", key)
                continue
            try:
                publisher({"appointment_id": int(a["appointment_id"]), "patient_id": int(a["patient_id"]),
                           "doctor_id": int(a["doctor_id"]), "slot_start": a["slot_start"].isoformat() + "Z",
                           "hours_before": h, "interval": interval})
            except Exception:
                logger.exception("Reminder publish failed, dispatch claim released: key=%s", key)
                log.release(key)
                raise
            logger.info("Reminder published: key=%s appointment_id=%s patient_id=%s doctor_id=%s", key, a["appointment_id"], a["patient_id"], a["doctor_id"])
            sent += 1
    logger.info("Reminder run finished: env=%s sent=%s", ENV, sent)
    return sent


def run_no_show(conn, cur, now=None, grace=None):
    now = now or utcnow()
    grace = grace if grace is not None else ssm_int("noshow/grace-minutes")
    cur.execute("SELECT appointment_id, patient_id, fee FROM appointments WHERE status = 'CONFIRMED' AND slot_end < %s",
                (now - timedelta(minutes=grace),))
    marked = 0
    stale = cur.fetchall()
    logger.info("No-show sweep started: env=%s grace_minutes=%s stale_confirmed=%s", ENV, grace, len(stale))
    for a in stale:
        cur.execute("UPDATE appointments SET status = 'NO_SHOW', active_slot_id = NULL "
                    "WHERE appointment_id = %s AND status = 'CONFIRMED'", (a["appointment_id"],))
        if cur.rowcount == 1:
            cur.execute("INSERT IGNORE INTO refund_ledger (appointment_id, patient_id, fee, amount, refund_percent, tier, reason) "
                        "VALUES (%s, %s, %s, 0, 0, 'NO_SHOW', 'Patient did not attend')",
                        (a["appointment_id"], a["patient_id"], a["fee"]))
            marked += 1
            logger.info("Appointment marked NO_SHOW: appointment_id=%s patient_id=%s", a["appointment_id"], a["patient_id"])
        else:
            logger.info("No-show skipped (status changed meanwhile): appointment_id=%s", a["appointment_id"])
    conn.commit()
    logger.info("No-show sweep finished: env=%s marked=%s", ENV, marked)
    if marked:  # the table-wide rate can only change when something was marked, so skip the aggregate on empty runs
        cur.execute("SELECT SUM(status = 'NO_SHOW') AS ns, SUM(status IN ('NO_SHOW', 'COMPLETED')) AS done FROM appointments")
        row = cur.fetchone() or {}
        if row.get("done"):
            metric("NoShowRate", round(100.0 * float(row["ns"] or 0) / float(row["done"]), 2), "Percent")
    return marked


def handler(event, context):
    action = (event or {}).get("action")
    logger.info("Scheduled job invoked: env=%s action=%s", ENV, action)
    conn = dbconn(config())
    try:
        cur = conn.cursor()
        if action == "reminders":
            return {"reminders_sent": run_reminders(cur, DispatchLog())}
        if action == "no_show":
            return {"no_show_marked": run_no_show(conn, cur)}
        logger.error("Unknown scheduled job action: %r", action)
        raise ValueError(f"Unknown action {action!r}")
    finally:
        conn.close()
        logger.info("Scheduled job finished: action=%s database connection closed", action)


handler = logged(handler)
