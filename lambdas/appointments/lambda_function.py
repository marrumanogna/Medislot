"""MediSlot Milestone 5: booking engine, cancellation and refunds.

Routes (all behind the JWT authorizer; role is re-checked here):
    POST /appointments                         PATIENT  book a slot (Idempotency-Key required)
    GET  /appointments                         any      list the caller's appointments
    GET  /appointments/{appointment_id}        any      detail, scoped to the caller
    DELETE /appointments/{appointment_id}      PATIENT  cancel, refund tier from SSM windows
    GET  /patient/refunds                      PATIENT  refund ledger
    GET  /doctor/appointments                  DOCTOR   list the doctor's appointments
    POST /doctor/slots/{slot_id}/cancel        DOCTOR   cancel a slot, full refund for everyone
    POST /doctor/appointments/{appointment_id}/outcome  DOCTOR  {"outcome": "COMPLETED" | "NO_SHOW"} after the visit starts

Design (see docs/concurrency-design-note.md):
  * The seat counter lives on a DynamoDB slot record guarded by a `version`
    attribute. A seat is taken with a conditional UpdateItem
    (version = :seen AND booked_count < capacity). Losers re-read and retry
    with jittered exponential backoff; retries are published as the
    BookingConflictRetries metric.
  * RDS is the system of record for appointments and the refund ledger.
  * A DynamoDB idempotency store replays the original appointment for a key.
"""

import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from common import logged, body as read_body, config, correlation, dbconn, response

logger = logging.getLogger()
logger.setLevel(logging.INFO)

IST = ZoneInfo("Asia/Kolkata")
ENV = os.environ.get("ENVIRONMENT", "dev")
KEY_RE = re.compile(r"^[A-Za-z0-9._:\-]{8,128}$")

BACKOFF_BASE = float(os.environ.get("BOOKING_BACKOFF_BASE", "0.02"))
BACKOFF_CAP = float(os.environ.get("BOOKING_BACKOFF_CAP", "0.25"))
MIN_ATTEMPTS = int(os.environ.get("BOOKING_MIN_ATTEMPTS", "6"))
IDEMPOTENCY_TTL = 24 * 3600
IN_PROGRESS_STALE = 60

# Frozen Rule Set: >48h 100%, 24-48h 75%, 6-24h 50%, <6h 0%. All values live in SSM.
DEFAULT_REFUND = {
    "t1_hours": 48, "t2_hours": 24, "t3_hours": 6,
    "t1_percent": 100, "t2_percent": 75, "t3_percent": 50, "t4_percent": 0,
}
DEFAULT_LIMITS = {"max_upcoming_per_doctor": 3}
DEFAULT_RESCHEDULE = {"max-count": 2, "cutoff-hours": 6}


_ctx = {"cid": None, "started": None}


def log_event(name, **fields):
    """One structured JSON log line per step. Never raises, never logs secrets or request bodies."""
    try:
        logger.info(json.dumps({"event": name, "env": ENV, "cid": _ctx["cid"], **fields}, default=str))
    except Exception:  # logging must never break a request
        pass


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class VersionConflict(Exception):
    """Conditional write on the slot record lost the race."""


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_ist(value):
    return value.replace(tzinfo=timezone.utc).astimezone(IST).isoformat()


def money(value):
    return str(Decimal(str(value)).quantize(Decimal("0.01")))


# --------------------------------------------------------------------------- #
# Refund tiers (pure, unit tested at every boundary instant)
# --------------------------------------------------------------------------- #

def refund_tier(slot_start, cancelled_at, cfg=None):
    """Return (tier, percent) for a patient cancellation.

    T1: strictly MORE than t1_hours before the start       (default 100 %)
    T2: t2_hours up to and including t1_hours               (default  75 %)
    T3: t3_hours up to just under t2_hours                  (default  50 %)
    T4: less than t3_hours                                  (default   0 %)
    So exactly 48 h is T2, exactly 24 h is T2, exactly 6 h is T3."""
    cfg = cfg or DEFAULT_REFUND
    seconds = (slot_start - cancelled_at).total_seconds()
    if seconds > cfg["t1_hours"] * 3600:
        return "T1", int(cfg["t1_percent"])
    if seconds >= cfg["t2_hours"] * 3600:
        return "T2", int(cfg["t2_percent"])
    if seconds >= cfg["t3_hours"] * 3600:
        return "T3", int(cfg["t3_percent"])
    return "T4", int(cfg["t4_percent"])


def refund_amount(fee, percent):
    return (Decimal(str(fee)) * Decimal(percent) / Decimal(100)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


# --------------------------------------------------------------------------- #
# Configuration from SSM (60 s cache so tuning needs no redeploy)
# --------------------------------------------------------------------------- #

_ssm_cache = {}


def ssm_int(name, default):
    hit = _ssm_cache.get(name)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    try:
        from common import ssm
        value = int(ssm.get_parameter(Name=f"/medislot/{ENV}/{name}")["Parameter"]["Value"])
    except Exception:
        value = default
    _ssm_cache[name] = (time.time(), value)
    return value


def reschedule_config():
    return {k: ssm_int("reschedule/" + k, d) for k, d in DEFAULT_RESCHEDULE.items()}


def refund_config():
    return {
        key: ssm_int("refund/" + key.replace("_", "-"), default)
        for key, default in DEFAULT_REFUND.items()
    }


def limit_config():
    return {
        "max_upcoming_per_doctor": ssm_int(
            "booking/max-upcoming-per-doctor", DEFAULT_LIMITS["max_upcoming_per_doctor"]
        ),
    }


def enforce_limits(upcoming, slot, cfg):
    """`upcoming`: the patient's future CONFIRMED appointments (slot_id, doctor_id).
    Frozen rules: one appointment per slot, at most N upcoming with the same doctor."""
    if any(int(a["slot_id"]) == int(slot["slot_id"]) for a in upcoming):
        raise ApiError(409, "ALREADY_BOOKED", "You already hold a seat in this slot.")
    same_doctor = sum(1 for a in upcoming if int(a["doctor_id"]) == int(slot["doctor_id"]))
    if same_doctor >= cfg["max_upcoming_per_doctor"]:
        raise ApiError(
            422, "LIMIT_PER_DOCTOR",
            f"You can hold at most {cfg['max_upcoming_per_doctor']} upcoming appointments with the same doctor.",
        )


# --------------------------------------------------------------------------- #
# Metrics (CloudWatch Embedded Metric Format: no network call from the VPC)
# --------------------------------------------------------------------------- #

class Metrics:
    namespace = "medislot"

    def count(self, name, value=1, unit="Count", **dims):
        dims = {"Environment": ENV, **dims}
        print(json.dumps({
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": self.namespace,
                    "Dimensions": [list(dims)],
                    "Metrics": [{"Name": name, "Unit": unit}],
                }],
            },
            **dims,
            name: value,
        }))


# --------------------------------------------------------------------------- #
# EventBridge
# --------------------------------------------------------------------------- #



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


class Events:
    def __init__(self):
        self._client = None
        self.cid = None  # correlation id of the request being served

    def publish(self, detail_type, detail):
        if detail_type in ("AppointmentBooked", "AppointmentRescheduled", "AppointmentCancelled", "WaitlistOfferIssued", "WaitlistOfferExpired"):
            detail = notification_details(detail)
        if self.cid:
            detail = {**detail, "correlationId": self.cid}
        try:
            if self._client is None:
                import boto3
                self._client = boto3.client("events")
            out = self._client.put_events(Entries=[{
                "Source": "medislot.appointments",
                "DetailType": detail_type,
                "Detail": json.dumps(detail, default=str),
                "EventBusName": "default",
            }])
            if out.get("FailedEntryCount"):
                logger.error("EventBridge rejected %s: %s", detail_type, out.get("Entries"))
            else:
                log_event("event_published", detail_type=detail_type, slot_id=detail.get("slot_id"),
                          appointment_id=detail.get("appointment_id"), patient_id=detail.get("patient_id"))
        except Exception:
            # The booking is already committed in RDS; never fail the caller.
            logger.exception("Could not publish %s", detail_type)


# --------------------------------------------------------------------------- #
# DynamoDB: slot record with optimistic concurrency (version attribute)
# --------------------------------------------------------------------------- #

def _ddb_table(suffix):
    from common import table
    return table(f"MediSlot-{ENV}-{suffix}")


def _plain(item):
    return {k: (int(v) if isinstance(v, Decimal) else v) for k, v in item.items()}


def _conditional_failed(exc):
    return getattr(exc, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException"


class SlotStore:
    def __init__(self):
        self._t = None

    @property
    def t(self):
        if self._t is None:
            self._t = _ddb_table("Slots")
        return self._t

    def get(self, slot_id):
        item = self.t.get_item(Key={"slot_id": str(slot_id)}, ConsistentRead=True).get("Item")
        return _plain(item) if item else None

    def create(self, slot):
        """Lazily create the slot record from the RDS slot row (idempotent)."""
        start = slot["slot_start"].isoformat()
        try:
            self.t.put_item(
                Item={
                    "slot_id": str(slot["slot_id"]),
                    "doctor_id": int(slot["doctor_id"]),
                    "doctor_date": f"{slot['doctor_id']}#{start[:10]}",
                    "start_at": start,
                    "capacity": int(slot["capacity"]),
                    "booked_count": 0,
                    "held_count": 0,
                    "version": 0,
                    "status": "OPEN",
                },
                ConditionExpression="attribute_not_exists(slot_id)",
            )
        except Exception as exc:
            if not _conditional_failed(exc):
                raise

    def reserve(self, slot_id, seen_version):
        try:
            out = self.t.update_item(
                Key={"slot_id": str(slot_id)},
                UpdateExpression="SET booked_count = booked_count + :one, version = version + :one",
                ConditionExpression="version = :v AND booked_count < #cap AND #s = :open",
                ExpressionAttributeNames={"#s": "status", "#cap": "capacity"},
                ExpressionAttributeValues={":one": 1, ":v": seen_version, ":open": "OPEN"},
                ReturnValues="ALL_NEW",
            )
            return _plain(out["Attributes"])
        except Exception as exc:
            if _conditional_failed(exc):
                raise VersionConflict()
            raise

    def release(self, slot_id, seen_version):
        try:
            out = self.t.update_item(
                Key={"slot_id": str(slot_id)},
                UpdateExpression="SET booked_count = booked_count - :one, version = version + :one",
                ConditionExpression="version = :v AND booked_count > :zero",
                ExpressionAttributeValues={":one": 1, ":v": seen_version, ":zero": 0},
                ReturnValues="ALL_NEW",
            )
            return _plain(out["Attributes"])
        except Exception as exc:
            if _conditional_failed(exc):
                raise VersionConflict()
            raise

    def close(self, slot_id):
        """Terminal: the doctor cancelled the slot. Bumps the version so any
        in-flight reservation loses its conditional write."""
        self.t.update_item(
            Key={"slot_id": str(slot_id)},
            UpdateExpression="SET #s = :closed, booked_count = :zero ADD version :one",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":closed": "CLOSED", ":zero": 0, ":one": 1},
        )


# --------------------------------------------------------------------------- #
# DynamoDB: idempotency store
# --------------------------------------------------------------------------- #

class IdempotencyStore:
    def __init__(self):
        self._t = None

    @property
    def t(self):
        if self._t is None:
            self._t = _ddb_table("Idempotency")
        return self._t

    def begin(self, key, request_hash):
        """None when this call owns the key; otherwise the existing record."""
        now = int(time.time())
        try:
            self.t.put_item(
                Item={
                    "idempotency_key": key, "state": "IN_PROGRESS",
                    "request_hash": request_hash, "locked_at": now,
                    "expires_at": now + IDEMPOTENCY_TTL,
                },
                ConditionExpression=(
                    "attribute_not_exists(idempotency_key) OR "
                    "(#st = :ip AND locked_at < :stale)"
                ),
                ExpressionAttributeNames={"#st": "state"},
                ExpressionAttributeValues={":ip": "IN_PROGRESS", ":stale": now - IN_PROGRESS_STALE},
            )
            log_event("idempotency_key_claimed", key=key)
            return None
        except Exception as exc:
            if not _conditional_failed(exc):
                raise
        item = self.t.get_item(Key={"idempotency_key": key}, ConsistentRead=True).get("Item")
        log_event("idempotency_key_exists", key=key, state=(item or {}).get("state"))
        return _plain(item) if item else self.begin(key, request_hash)

    def complete(self, key, result):
        self.t.update_item(
            Key={"idempotency_key": key},
            UpdateExpression="SET #st = :done, #r = :r",
            ExpressionAttributeNames={"#st": "state", "#r": "result"},
            ExpressionAttributeValues={":done": "COMPLETED", ":r": json.dumps(result, default=str)},
        )

    def abandon(self, key):
        self.t.delete_item(Key={"idempotency_key": key})


# --------------------------------------------------------------------------- #
# RDS repository (system of record)
# --------------------------------------------------------------------------- #

APPT_SELECT = (
    "SELECT a.appointment_id, a.slot_id, a.doctor_id, a.patient_id, a.consultation_type_id, "
    "a.slot_start, a.slot_end, a.fee, a.status, a.reschedule_count, a.booked_at, a.cancelled_at, a.cancel_reason, "
    "c.name AS consultation_type, dp.full_name AS doctor_name, pt.full_name AS patient_name, "
    "r.amount AS refund_amount, r.refund_percent, r.tier AS refund_tier "
    "FROM appointments a "
    "JOIN consultation_catalogue c ON c.consultation_type_id = a.consultation_type_id "
    "LEFT JOIN doctor_profiles dp ON dp.user_id = a.doctor_id "
    "LEFT JOIN patients pt ON pt.patient_id = a.patient_id "
    "LEFT JOIN refund_ledger r ON r.appointment_id = a.appointment_id "
)


class Repo:
    def __init__(self, conn):
        self.conn = conn
        self.cur = conn.cursor()

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def patient_id(self, user_id):
        self.cur.execute("SELECT patient_id FROM patients WHERE user_id = %s", (user_id,))
        row = self.cur.fetchone()
        return int(row["patient_id"]) if row else None

    def get_slot(self, slot_id):
        self.cur.execute(
            "SELECT s.slot_id, s.doctor_id, s.consultation_type_id, s.slot_start, s.slot_end, "
            "s.status, c.name AS consultation_type, COALESCE(f.capacity, c.capacity) AS capacity, f.fee, dp.full_name AS doctor_name "
            "FROM appointment_slots s "
            "JOIN consultation_catalogue c ON c.consultation_type_id = s.consultation_type_id "
            "LEFT JOIN doctor_consultation_fees f ON f.doctor_id = s.doctor_id "
            " AND f.consultation_type_id = s.consultation_type_id AND f.is_active = 1 "
            "LEFT JOIN doctor_profiles dp ON dp.user_id = s.doctor_id "
            "WHERE s.slot_id = %s",
            (slot_id,),
        )
        return self.cur.fetchone()

    def upcoming(self, patient_id, now):
        self.cur.execute(
            "SELECT slot_id, doctor_id, slot_start, slot_end FROM appointments "
            "WHERE patient_id = %s AND status = 'CONFIRMED' AND slot_start > %s",
            (patient_id, now),
        )
        return self.cur.fetchall()

    def insert_appointment(self, patient_id, slot, key):
        """Returns (appointment, created). A duplicate idempotency key returns the
        existing appointment with created=False."""
        import pymysql
        try:
            self.cur.execute(
                "INSERT INTO appointments (slot_id, doctor_id, patient_id, consultation_type_id, "
                "slot_start, slot_end, fee, status, active_slot_id, idempotency_key) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 'CONFIRMED', %s, %s)",
                (slot["slot_id"], slot["doctor_id"], patient_id, slot["consultation_type_id"],
                 slot["slot_start"], slot["slot_end"], slot["fee"], slot["slot_id"], key),
            )
            return self.get_appointment(self.cur.lastrowid), True
        except pymysql.err.IntegrityError as exc:
            self.conn.rollback()
            text = str(exc)
            if "uq_appt_patient_idem" in text:
                self.cur.execute("SELECT appointment_id FROM appointments WHERE patient_id = %s AND idempotency_key = %s", (patient_id, key))
                return self.get_appointment(self.cur.fetchone()["appointment_id"]), False
            if "uq_appt_patient_active_slot" in text:
                raise ApiError(409, "ALREADY_BOOKED", "You already hold a seat in this slot.")
            raise

    def find_by_key(self, patient_id, key):
        self.cur.execute(
            "SELECT appointment_id FROM appointments WHERE patient_id = %s AND idempotency_key = %s",
            (patient_id, key),
        )
        row = self.cur.fetchone()
        return self.get_appointment(row["appointment_id"]) if row else None

    def set_slot_status(self, slot_id, new, old):
        self.cur.execute(
            "UPDATE appointment_slots SET status = %s WHERE slot_id = %s AND status = %s",
            (new, slot_id, old),
        )

    def get_appointment(self, appointment_id, patient_id=None, doctor_id=None, for_update=False):
        sql, params = APPT_SELECT + "WHERE a.appointment_id = %s ", [appointment_id]
        if patient_id is not None:
            sql, params = sql + "AND a.patient_id = %s ", params + [patient_id]
        if doctor_id is not None:
            sql, params = sql + "AND a.doctor_id = %s ", params + [doctor_id]
        self.cur.execute(sql + ("FOR UPDATE" if for_update else ""), params)
        return self.cur.fetchone()

    def list_appointments(self, patient_id=None, doctor_id=None):
        col, val = ("a.patient_id", patient_id) if patient_id is not None else ("a.doctor_id", doctor_id)
        self.cur.execute(APPT_SELECT + f"WHERE {col} = %s ORDER BY a.slot_start DESC LIMIT 200", (val,))
        return self.cur.fetchall()

    def cancel(self, appt, status, reason, tier, percent, amount):
        """Status change and refund ledger row in the caller's transaction."""
        self.cur.execute(
            "UPDATE appointments SET status = %s, active_slot_id = NULL, "
            "cancelled_at = UTC_TIMESTAMP(), cancel_reason = %s WHERE appointment_id = %s AND status = 'CONFIRMED'",
            (status, reason, appt["appointment_id"]),
        )
        if self.cur.rowcount != 1:
            raise ApiError(409, "ALREADY_CANCELLED", "This appointment is no longer booked.")
        self.cur.execute(
            "INSERT INTO refund_ledger (appointment_id, patient_id, fee, amount, refund_percent, tier, reason) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (appt["appointment_id"], appt["patient_id"], appt["fee"], amount, percent, tier, reason),
        )

    def set_outcome(self, appt, outcome):
        """CONFIRMED -> COMPLETED / NO_SHOW (guarded, so a second call changes nothing)."""
        self.cur.execute(
            "UPDATE appointments SET status = %s, active_slot_id = NULL "
            "WHERE appointment_id = %s AND status = 'CONFIRMED'", (outcome, appt["appointment_id"]),
        )
        if self.cur.rowcount != 1:
            raise ApiError(409, "ALREADY_CLOSED", "This appointment is no longer open.")
        if outcome == "NO_SHOW":
            self.cur.execute(
                "INSERT IGNORE INTO refund_ledger (appointment_id, patient_id, fee, amount, refund_percent, tier, reason) "
                "VALUES (%s, %s, %s, 0, 0, 'NO_SHOW', 'Patient did not attend')",
                (appt["appointment_id"], appt["patient_id"], appt["fee"]),
            )

    def get_doctor_slot(self, slot_id, doctor_id):
        self.cur.execute(
            "SELECT slot_id, doctor_id, slot_start, status FROM appointment_slots "
            "WHERE slot_id = %s AND doctor_id = %s FOR UPDATE", (slot_id, doctor_id),
        )
        return self.cur.fetchone()

    def booked_for_slot(self, slot_id):
        self.cur.execute(APPT_SELECT + "WHERE a.slot_id = %s AND a.status = 'CONFIRMED' FOR UPDATE", (slot_id,))
        return self.cur.fetchall()

    def move_appointment(self, appointment_id, frm, to, count_delta):
        """Single-row move: the patient holds exactly one appointment at every instant.
        Guarded by status and the current slot, so it is safe to call twice."""
        self.cur.execute(
            "UPDATE appointments SET slot_id = %s, doctor_id = %s, consultation_type_id = %s, "
            "slot_start = %s, slot_end = %s, active_slot_id = %s, reschedule_count = reschedule_count + %s "
            "WHERE appointment_id = %s AND status = 'CONFIRMED' AND slot_id = %s",
            (to["slot_id"], to["doctor_id"], to["consultation_type_id"], to["slot_start"], to["slot_end"],
             to["slot_id"], count_delta, appointment_id, frm["slot_id"]),
        )
        return self.cur.rowcount == 1

    def refunds(self, patient_id):
        self.cur.execute(
            "SELECT r.refund_id, r.appointment_id, r.fee, r.amount, r.refund_percent, r.tier, r.reason, "
            "r.created_at, a.slot_start, c.name AS consultation_type, dp.full_name AS doctor_name "
            "FROM refund_ledger r JOIN appointments a ON a.appointment_id = r.appointment_id "
            "JOIN consultation_catalogue c ON c.consultation_type_id = a.consultation_type_id "
            "LEFT JOIN doctor_profiles dp ON dp.user_id = a.doctor_id "
            "WHERE r.patient_id = %s ORDER BY r.refund_id DESC LIMIT 200", (patient_id,),
        )
        return self.cur.fetchall()


# --------------------------------------------------------------------------- #
# Serialisers
# --------------------------------------------------------------------------- #

def appointment_view(a, role="PATIENT"):
    out = {
        "appointment_id": int(a["appointment_id"]),
        "slot_id": int(a["slot_id"]),
        "doctor_id": int(a["doctor_id"]),
        "doctor_name": a.get("doctor_name"),
        "consultation_type": a.get("consultation_type"),
        "slot_start": to_ist(a["slot_start"]),
        "slot_end": to_ist(a["slot_end"]),
        "fee": money(a["fee"]),
        "status": a["status"],
        "reschedules_used": int(a.get("reschedule_count") or 0),
        "cancel_reason": a.get("cancel_reason"),
        "refund": None,
    }
    if role == "DOCTOR":
        out["patient_name"] = a.get("patient_name")
    if a.get("refund_tier"):
        out["refund"] = {
            "tier": a["refund_tier"],
            "percent": int(a["refund_percent"]),
            "amount": money(a["refund_amount"]),
        }
    return out


# --------------------------------------------------------------------------- #
# The engine (stores are injected, so tests run without AWS)
# --------------------------------------------------------------------------- #

class Engine:
    def __init__(self, slots, idem, events, metrics, sleep=time.sleep, clock=utcnow):
        self.slots, self.idem, self.events, self.metrics = slots, idem, events, metrics
        self.sleep, self.clock = sleep, clock

    def _backoff(self, attempt):
        self.sleep(random.uniform(0, min(BACKOFF_CAP, BACKOFF_BASE * (2 ** attempt))))

    # -- seats -------------------------------------------------------------- #
    def reserve_seat(self, slot):
        """Optimistic loop. Returns (record, retries). Capacity is enforced by
        the conditional write itself, so it can never be exceeded."""
        sid = slot["slot_id"]
        if self.slots.get(sid) is None:
            self.slots.create(slot)
            log_event("slot_record_created", slot_id=sid, capacity=int(slot["capacity"]))
        attempts = max(MIN_ATTEMPTS, int(slot["capacity"]) + 2)
        retries = 0
        try:
            for attempt in range(attempts):
                item = self.slots.get(sid)
                log_event("seat_attempt", slot_id=sid, attempt=attempt + 1, max_attempts=attempts,
                          seen_version=item["version"], booked=item["booked_count"],
                          held=item.get("held_count", 0), capacity=item["capacity"], status=item["status"])
                if item["status"] != "OPEN":
                    log_event("seat_rejected_unavailable", slot_id=sid, status=item["status"])
                    raise ApiError(409, "SLOT_UNAVAILABLE", "This slot is no longer available.")
                if item["booked_count"] >= item["capacity"]:
                    log_event("seat_rejected_full", slot_id=sid, booked=item["booked_count"], capacity=item["capacity"])
                    self.metrics.count("BookingsRejectedFull", 1)
                    raise ApiError(409, "SLOT_FULL", "This slot is full.")
                try:
                    got = self.slots.reserve(sid, item["version"]), retries
                    log_event("seat_reserved", slot_id=sid, new_version=got[0]["version"],
                              booked=got[0]["booked_count"], capacity=got[0]["capacity"], conflict_retries=retries)
                    return got
                except VersionConflict:
                    retries += 1
                    log_event("seat_version_conflict", slot_id=sid, attempt=attempt + 1, retries_so_far=retries)
                    self._backoff(attempt)
            log_event("seat_busy_gave_up", slot_id=sid, attempts=attempts)
            raise ApiError(409, "SLOT_BUSY", "Too many people are booking this slot right now. Please try again.")
        finally:
            if retries:
                self.metrics.count("BookingConflictRetries", retries)

    def release_seat(self, slot_id):
        """Free one seat (compensation or cancellation). Returns the new record."""
        for attempt in range(8):
            item = self.slots.get(slot_id)
            if not item or item.get("status") != "OPEN" or item["booked_count"] <= 0:
                log_event("seat_release_skipped", slot_id=slot_id, status=(item or {}).get("status"),
                          booked=(item or {}).get("booked_count"))
                return item
            try:
                freed = self.slots.release(slot_id, item["version"])
                log_event("seat_released", slot_id=slot_id, attempt=attempt + 1, booked=freed["booked_count"],
                          capacity=freed["capacity"], new_version=freed["version"])
                return freed
            except VersionConflict:
                log_event("seat_release_conflict", slot_id=slot_id, attempt=attempt + 1)
                self._backoff(attempt)
        self.metrics.count("SeatReleaseFailures", 1)
        logger.error("Could not release seat for slot %s", slot_id)
        return None

    # -- booking ------------------------------------------------------------ #
    def book(self, repo, user_id, slot_id, client_key, request_hash):
        patient_id = repo.patient_id(user_id)
        log_event("book_start", user_id=user_id, patient_id=patient_id, slot_id=slot_id, idempotency_key=client_key)
        if patient_id is None:
            raise ApiError(409, "PROFILE_REQUIRED", "Complete your patient profile before booking.")

        key = f"{user_id}:{client_key}"       #stores this key in dynamodb
        existing = self.idem.begin(key, request_hash)
        if existing is not None:
            if existing.get("request_hash") != request_hash:
                raise ApiError(422, "IDEMPOTENCY_KEY_REUSED", "This Idempotency-Key was used with a different request.")
            if existing.get("state") == "COMPLETED":
                result = json.loads(existing["result"])
                log_event("book_idempotent_replay", slot_id=slot_id, source="dynamodb")
                return 200, {**result, "idempotent_replay": True}
            log_event("book_request_in_progress", slot_id=slot_id)
            raise ApiError(409, "REQUEST_IN_PROGRESS", "The original request is still being processed.")

        prior = repo.find_by_key(patient_id, client_key)
        if prior:  # RDS already holds this key (e.g. the idempotency record was lost)
            result = {"appointment": appointment_view(prior)}
            self.idem.complete(key, result)
            log_event("book_idempotent_replay", slot_id=slot_id, source="rds",
                      appointment_id=int(prior["appointment_id"]))
            return 200, {**result, "idempotent_replay": True}

        seat = None
        try:
            slot = repo.get_slot(slot_id)
            now = self.clock()
            log_event("book_slot_loaded", slot_id=slot_id, found=bool(slot),
                      slot_status=(slot or {}).get("status"), slot_start=(slot or {}).get("slot_start"),
                      capacity=(slot or {}).get("capacity"), fee=(slot or {}).get("fee"))
            if not slot:
                raise ApiError(404, "SLOT_NOT_FOUND", "Slot not found.")
            if slot["slot_start"] <= now:
                raise ApiError(422, "SLOT_IN_PAST", "This slot has already started.")
            if slot["status"] not in ("AVAILABLE", "BOOKED"):
                raise ApiError(409, "SLOT_UNAVAILABLE", "This slot is not open for booking.")
            if slot.get("fee") is None:
                raise ApiError(409, "TYPE_NOT_OFFERED", "The doctor no longer offers this consultation type.")
            enforce_limits(repo.upcoming(patient_id, now), slot, limit_config())

            log_event("book_limits_ok", slot_id=slot_id, patient_id=patient_id)
            seat, _ = self.reserve_seat(slot)
            appt, created = repo.insert_appointment(patient_id, slot, client_key)
            log_event("book_row_inserted", slot_id=slot_id, appointment_id=int(appt["appointment_id"]), created=created)
            if not created:  # RDS already had this key: give the seat back
                self.release_seat(slot_id)
                seat = None
            elif seat["booked_count"] >= seat["capacity"]:
                repo.set_slot_status(slot_id, "BOOKED", "AVAILABLE")
                log_event("book_slot_now_full", slot_id=slot_id)
            repo.commit()
            log_event("book_committed", slot_id=slot_id, appointment_id=int(appt["appointment_id"]))
        except BaseException as exc:
            log_event("book_failed_rolling_back", slot_id=slot_id, error_type=type(exc).__name__,
                      error=str(exc)[:300], seat_held=seat is not None)
            try:
                repo.rollback()
            except Exception:
                pass
            if seat is not None:
                self.release_seat(slot_id)
            self.idem.abandon(key)
            raise

        result = {"appointment": appointment_view(appt)}
        self.idem.complete(key, result)
        log_event("book_done", slot_id=slot_id, appointment_id=int(appt["appointment_id"]), created=created)
        if created:
            self.metrics.count("AppointmentsBooked", 1)
            self.events.publish("AppointmentBooked", {
                "appointment_id": int(appt["appointment_id"]), "slot_id": int(slot_id),
                "doctor_id": int(slot["doctor_id"]), "patient_id": patient_id,
                "consultation_type_id": int(slot["consultation_type_id"]),
                "slot_start": slot["slot_start"].isoformat() + "Z", "fee": money(slot["fee"]),
                "seats_free": int(seat["capacity"]) - int(seat["booked_count"]),
            })
        return (201 if created else 200), {**result, "idempotent_replay": not created}

    # -- cancellation ------------------------------------------------------- #
    def _after_cancel(self, appt, status, tier, percent, amount, reason):
        item = self.release_seat(int(appt["slot_id"]))
        self.events.publish("AppointmentCancelled", {
            "appointment_id": int(appt["appointment_id"]), "slot_id": int(appt["slot_id"]),
            "doctor_id": int(appt["doctor_id"]), "patient_id": int(appt["patient_id"]),
            "status": status, "tier": tier, "refund_percent": percent,
            "refund_amount": money(amount), "reason": reason,
        })
        if item:
            self.events.publish("SlotSeatFreed", {
                "slot_id": int(appt["slot_id"]), "doctor_id": int(appt["doctor_id"]),
                "seats_free": int(item["capacity"]) - int(item["booked_count"]),
                "capacity": int(item["capacity"]),
            })

    def cancel_by_patient(self, repo, user_id, appointment_id, reason=None):
        patient_id = repo.patient_id(user_id)
        appt = repo.get_appointment(appointment_id, patient_id=patient_id, for_update=True) if patient_id else None
        if not appt:
            raise ApiError(404, "APPOINTMENT_NOT_FOUND", "Appointment not found.")
        if appt["status"] != "CONFIRMED":
            log_event("cancel_already_cancelled", appointment_id=int(appointment_id), status=appt["status"])
            return 200, {"appointment": appointment_view(appt), "already_cancelled": True}
        now = self.clock()
        if appt["slot_start"] <= now:
            raise ApiError(409, "TOO_LATE", "This appointment has already started.")
        cfg = refund_config()
        tier, percent = refund_tier(appt["slot_start"], now, cfg)
        amount = refund_amount(appt["fee"], percent)
        log_event("cancel_refund_calculated", appointment_id=int(appt["appointment_id"]),
                  hours_before=round((appt["slot_start"] - now).total_seconds() / 3600, 4),
                  tier=tier, percent=percent, fee=money(appt["fee"]), refund=money(amount), windows=cfg)
        repo.cancel(appt, "CANCELLED_BY_PATIENT", reason or "Cancelled by patient", tier, percent, amount)
        repo.set_slot_status(int(appt["slot_id"]), "AVAILABLE", "BOOKED")
        repo.commit()
        log_event("cancel_committed", appointment_id=int(appt["appointment_id"]), slot_id=int(appt["slot_id"]), tier=tier)
        self.metrics.count("CancellationsByTier", 1, Tier=tier)
        self.metrics.count("RefundAmountTotal", float(amount), unit="None")
        self._after_cancel(appt, "CANCELLED_BY_PATIENT", tier, percent, amount, reason or "Cancelled by patient")
        return 200, {"appointment": appointment_view(repo.get_appointment(appointment_id), "PATIENT"), "already_cancelled": False}

    def cancel_slot_by_doctor(self, repo, doctor_id, slot_id, reason=None):
        slot = repo.get_doctor_slot(slot_id, doctor_id)
        if not slot:
            raise ApiError(404, "SLOT_NOT_FOUND", "Slot not found.")
        if slot["status"] not in ("AVAILABLE", "BOOKED"):
            raise ApiError(409, "SLOT_NOT_CANCELLABLE", "Only published slots can be cancelled.")
        if slot["slot_start"] <= self.clock():
            raise ApiError(409, "TOO_LATE", "This slot has already started.")
        text = reason or "Cancelled by doctor"
        affected = repo.booked_for_slot(slot_id)
        log_event("doctor_slot_cancel_start", slot_id=int(slot_id), doctor_id=int(doctor_id),
                  affected_appointments=len(affected), previous_status=slot["status"])
        for appt in affected:
            repo.cancel(appt, "CANCELLED_BY_DOCTOR", text, "DOCTOR_CANCELLED", 100, refund_amount(appt["fee"], 100))
        repo.set_slot_status(slot_id, "BLOCKED", slot["status"])
        repo.commit()
        self.slots.close(slot_id)  # in-flight reservations lose their conditional write
        log_event("doctor_slot_cancel_committed", slot_id=int(slot_id), refunded=len(affected))
        if affected:
            self.metrics.count("CancellationsByTier", len(affected), Tier="DOCTOR_CANCELLED")
            self.metrics.count("RefundAmountTotal", float(sum(refund_amount(a["fee"], 100) for a in affected)), unit="None")
        for appt in affected:
            amount = refund_amount(appt["fee"], 100)
            self.events.publish("AppointmentCancelled", {
                "appointment_id": int(appt["appointment_id"]), "slot_id": int(slot_id),
                "doctor_id": int(doctor_id), "patient_id": int(appt["patient_id"]),
                "status": "CANCELLED_BY_DOCTOR", "tier": "DOCTOR_CANCELLED",
                "refund_percent": 100, "refund_amount": money(amount), "reason": text,
            })
            self.events.publish("SlotSeatFreed", {"slot_id": int(slot_id), "doctor_id": int(doctor_id), "seats_free": 0, "capacity": 0, "closed": True})
        return 200, {"slot_id": int(slot_id), "cancelled_appointments": len(affected), "refund_percent": 100}

    def mark_outcome(self, repo, doctor_id, appointment_id, outcome):
        """Doctor records whether the patient was seen (COMPLETED) or did not come (NO_SHOW)."""
        appt = repo.get_appointment(appointment_id, doctor_id=doctor_id, for_update=True)
        if not appt:
            raise ApiError(404, "APPOINTMENT_NOT_FOUND", "Appointment not found.")
        if appt["status"] == outcome:
            return 200, {"appointment": appointment_view(appt, "DOCTOR"), "already_marked": True}
        if appt["status"] != "CONFIRMED":
            raise ApiError(409, "ALREADY_CLOSED", "Only confirmed appointments can be marked.")
        if appt["slot_start"] > self.clock():
            raise ApiError(409, "TOO_EARLY", "You can mark the visit once the appointment time has started.")
        repo.set_outcome(appt, outcome)
        repo.commit()
        return 200, {"appointment": appointment_view(repo.get_appointment(appointment_id, doctor_id=doctor_id), "DOCTOR"),
                     "already_marked": False}


def _slot_dict(slot):
    """JSON-safe copy of a slot row for Step Functions payloads."""
    return {
        "slot_id": int(slot["slot_id"]), "doctor_id": int(slot["doctor_id"]),
        "consultation_type_id": int(slot["consultation_type_id"]),
        "slot_start": slot["slot_start"].isoformat(), "slot_end": slot["slot_end"].isoformat(),
        "capacity": int(slot["capacity"]),
    }


def _slot_obj(d):
    return {**d, "slot_start": datetime.fromisoformat(d["slot_start"]), "slot_end": datetime.fromisoformat(d["slot_end"])}


class RescheduleTasks:
    """Task handlers invoked by the Step Functions saga (see docs/m6-design-note.md).

    claim -> commit (RDS row moves; patient now holds target) -> release original seat -> finalize.
    If commit or release fails after the claim, `compensate` moves the row back and frees the target
    seat. The appointment is ONE row, so the patient holds exactly one appointment throughout."""

    def __init__(self, engine):
        self.e = engine

    def claim(self, repo, inp):
        log_event("reschedule_claim_start", appointment_id=inp.get("appointment_id"), target_slot_id=inp.get("target_slot_id"))
        try:
            pid = repo.patient_id(int(inp["user_id"]))
            appt = repo.get_appointment(int(inp["appointment_id"]), patient_id=pid, for_update=True) if pid else None
            if not appt:
                raise ApiError(404, "APPOINTMENT_NOT_FOUND", "Appointment not found.")
            if appt["status"] != "CONFIRMED":
                raise ApiError(409, "NOT_RESCHEDULABLE", "Only confirmed appointments can be rescheduled.")
            cfg, now = reschedule_config(), self.e.clock()
            if int(appt.get("reschedule_count") or 0) >= cfg["max-count"]:
                raise ApiError(422, "RESCHEDULE_LIMIT", f"An appointment can be rescheduled at most {cfg['max-count']} times.")
            if (appt["slot_start"] - now).total_seconds() < cfg["cutoff-hours"] * 3600:
                raise ApiError(422, "RESCHEDULE_TOO_CLOSE", f"Rescheduling is not permitted within {cfg['cutoff-hours']} hours of the start.")
            target_id = int(inp["target_slot_id"])
            if target_id == int(appt["slot_id"]):
                raise ApiError(400, "SAME_SLOT", "Choose a different slot.")
            target = repo.get_slot(target_id)
            if not target:
                raise ApiError(404, "SLOT_NOT_FOUND", "Target slot not found.")
            if target["slot_start"] <= now:
                raise ApiError(422, "SLOT_IN_PAST", "The target slot has already started.")
            if target["status"] not in ("AVAILABLE", "BOOKED"):
                raise ApiError(409, "SLOT_UNAVAILABLE", "The target slot is not open for booking.")
            others = [u for u in repo.upcoming(pid, now) if int(u["slot_id"]) != int(appt["slot_id"])]
            enforce_limits(others, target, limit_config())
            original = repo.get_slot(int(appt["slot_id"]))
            self.e.reserve_seat(target)  # OCC conditional write; 409 SLOT_FULL when full
            log_event("reschedule_claim_ok", appointment_id=int(appt["appointment_id"]),
                      from_slot=int(appt["slot_id"]), to_slot=target_id, reschedules_used=int(appt.get("reschedule_count") or 0))
            return {"ok": True, "appointment_id": int(appt["appointment_id"]), "patient_id": pid,
                    "doctor_id": int(appt["doctor_id"]),
                    "original": _slot_dict(original), "target": _slot_dict(target),
                    "from_start": appt["slot_start"].isoformat()}
        except ApiError as exc:
            repo.rollback()
            log_event("reschedule_claim_rejected", appointment_id=inp.get("appointment_id"), code=exc.code, status=exc.status)
            return {"ok": False, "status": exc.status, "code": exc.code, "message": exc.message}

    def commit(self, repo, inp):
        c = inp["claim"]["value"]
        log_event("reschedule_commit_start", appointment_id=c["appointment_id"],
                  from_slot=c["original"]["slot_id"], to_slot=c["target"]["slot_id"])
        ok = repo.move_appointment(c["appointment_id"], _slot_obj(c["original"]), _slot_obj(c["target"]), 1)
        if not ok:
            repo.rollback()
            raise RuntimeError("Appointment no longer in its original slot")
        item = self.e.slots.get(c["target"]["slot_id"])
        if item and item["booked_count"] >= item["capacity"]:
            repo.set_slot_status(c["target"]["slot_id"], "BOOKED", "AVAILABLE")
        repo.commit()
        log_event("reschedule_commit_done", appointment_id=c["appointment_id"], now_in_slot=c["target"]["slot_id"])
        return {"ok": True}

    def release_original(self, repo, inp):
        c = inp["claim"]["value"]
        log_event("reschedule_release_start", appointment_id=c["appointment_id"], original_slot=c["original"]["slot_id"],
                  fault_injected=bool(inp.get("fail_release")))
        if inp.get("fail_release"):
            raise RuntimeError("Injected failure while releasing the original seat")
        repo.set_slot_status(c["original"]["slot_id"], "AVAILABLE", "BOOKED")  # idempotent
        repo.commit()
        # The seat decrement is the LAST side effect, so a retry can never double-release.
        if self.e.release_seat(c["original"]["slot_id"]) is None:
            raise RuntimeError("Could not release the original seat")
        log_event("reschedule_release_done", appointment_id=c["appointment_id"], original_slot=c["original"]["slot_id"])
        return {"ok": True}

    def compensate(self, repo, inp):
        c = inp["claim"]["value"]
        log_event("reschedule_compensate_start", appointment_id=c["appointment_id"],
                  revert_to_slot=c["original"]["slot_id"], free_slot=c["target"]["slot_id"])
        reverted = repo.move_appointment(c["appointment_id"], _slot_obj(c["target"]), _slot_obj(c["original"]), -1)
        repo.commit()
        self.e.release_seat(c["target"]["slot_id"])
        self.e.metrics.count("ReschedulesCompensated", 1)
        log_event("reschedule_compensate_done", appointment_id=c["appointment_id"], row_moved_back=reverted)
        return {"ok": True, "reverted": reverted}

    def finalize(self, repo, inp):
        c = inp["claim"]["value"]
        log_event("reschedule_finalize", appointment_id=c["appointment_id"], old_slot=c["original"]["slot_id"],
                  new_slot=c["target"]["slot_id"])
        self.e.metrics.count("ReschedulesSucceeded", 1)
        self.e.events.publish("AppointmentRescheduled", {
            "appointment_id": c["appointment_id"], "patient_id": c["patient_id"],
            "doctor_id": c["target"]["doctor_id"], "old_slot_id": c["original"]["slot_id"],
            "new_slot_id": c["target"]["slot_id"], "old_start": c["original"]["slot_start"] + "Z",
            "slot_start": c["target"]["slot_start"] + "Z",
        })
        item = self.e.slots.get(c["original"]["slot_id"])
        if item:
            self.e.events.publish("SlotSeatFreed", {
                "slot_id": c["original"]["slot_id"], "doctor_id": c["original"]["doctor_id"],
                "seats_free": int(item["capacity"]) - int(item["booked_count"]), "capacity": int(item["capacity"]),
            })
        return {"ok": True}

    def run(self, repo, action, inp):
        return getattr(self, action)(repo, inp)


def start_reschedule(engine, user_id, appointment_id, target_slot_id, cid, fail_release=False,
                     sfn=None, wait_seconds=24):
    """PATCH handler: start the saga and wait for its outcome (it normally takes ~1-3 s)."""
    import uuid
    if sfn is None:
        import boto3
        sfn = boto3.client("stepfunctions")
    arn = os.environ["RESCHEDULE_STATE_MACHINE_ARN"]
    ex = sfn.start_execution(
        stateMachineArn=arn, name=f"resched-{appointment_id}-{uuid.uuid4().hex}",
        input=json.dumps({"user_id": user_id, "appointment_id": appointment_id,
                          "target_slot_id": target_slot_id, "fail_release": bool(fail_release),
                          "correlationId": cid}),
    )["executionArn"]
    log_event("reschedule_execution_started", execution_arn=ex, appointment_id=appointment_id,
              target_slot_id=target_slot_id, fault_injection=bool(fail_release))
    t0 = time.time()
    deadline = t0 + wait_seconds
    while time.time() < deadline:
        d = sfn.describe_execution(executionArn=ex)
        if d["status"] == "RUNNING":
            time.sleep(0.4)
            continue
        out = json.loads(d.get("output") or "{}") if d["status"] == "SUCCEEDED" else {"status": "FAILED"}
        log_event("reschedule_execution_finished", execution_arn=ex, sfn_status=d["status"],
                  outcome=out.get("status"), waited_ms=int((time.time() - t0) * 1000))
        return ex, out
    log_event("reschedule_execution_pending", execution_arn=ex, waited_ms=int((time.time() - t0) * 1000))
    return ex, {"status": "PENDING"}


_engine = None


def get_engine():
    global _engine
    if _engine is None:
        _engine = Engine(SlotStore(), IdempotencyStore(), Events(), Metrics())
    return _engine


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #

def _header(event, name):
    for k, v in (event.get("headers") or {}).items():
        if k.lower() == name.lower():
            return v
    return None


def _int(value, label):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "BAD_REQUEST", f"{label} must be an integer.")


def route(event, repo, engine):
    ctx = (event.get("requestContext") or {}).get("authorizer") or {}
    role, user_id = ctx.get("role"), _int(ctx.get("userId"), "user id")
    method, resource = event.get("httpMethod"), event.get("resource")
    path = event.get("pathParameters") or {}
    payload = read_body(event)
    if payload is None:
        raise ApiError(400, "BAD_JSON", "Request body must be valid JSON.")

    log_event("route", method=method, resource=resource, role=role, user_id=user_id, path_params=path)

    def need(expected):
        if role != expected:
            log_event("role_denied", needed=expected, actual=role, resource=resource)
            raise ApiError(403, "WRONG_ROLE", f"This area is for {expected.lower()}s.")

    if (method, resource) == ("POST", "/appointments"):
        need("PATIENT")
        slot_id = _int(payload.get("slot_id"), "slot_id")
        key = _header(event, "Idempotency-Key") or payload.get("idempotency_key")
        if not key or not KEY_RE.match(str(key)):
            raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "Send an Idempotency-Key of 8-128 letters, digits or . _ : -")
        return engine.book(repo, user_id, slot_id, str(key), f"slot:{slot_id}")

    if (method, resource) in (("GET", "/appointments"), ("GET", "/doctor/appointments")):
        if resource == "/doctor/appointments":
            need("DOCTOR")
        if role == "DOCTOR":
            rows = repo.list_appointments(doctor_id=user_id)
        else:
            pid = repo.patient_id(user_id)
            rows = repo.list_appointments(patient_id=pid) if pid else []
        return 200, {"items": [appointment_view(r, role) for r in rows]}

    if (method, resource) == ("GET", "/appointments/{appointment_id}"):
        aid = _int(path.get("appointment_id"), "appointment_id")
        if role == "DOCTOR":
            appt = repo.get_appointment(aid, doctor_id=user_id)
        else:
            pid = repo.patient_id(user_id)
            appt = repo.get_appointment(aid, patient_id=pid) if pid else None
        if not appt:
            raise ApiError(404, "APPOINTMENT_NOT_FOUND", "Appointment not found.")
        return 200, {"appointment": appointment_view(appt, role)}

    if (method, resource) == ("DELETE", "/appointments/{appointment_id}"):
        need("PATIENT")
        return engine.cancel_by_patient(repo, user_id, _int(path.get("appointment_id"), "appointment_id"), payload.get("reason"))

    if (method, resource) == ("POST", "/doctor/appointments/{appointment_id}/outcome"):
        need("DOCTOR")
        outcome = str(payload.get("outcome", "")).upper()
        if outcome not in ("COMPLETED", "NO_SHOW"):
            raise ApiError(400, "BAD_OUTCOME", "outcome must be COMPLETED or NO_SHOW.")
        return engine.mark_outcome(repo, user_id, _int(path.get("appointment_id"), "appointment_id"), outcome)

    if (method, resource) == ("PATCH", "/appointments/{appointment_id}"):
        need("PATIENT")
        aid = _int(path.get("appointment_id"), "appointment_id")
        target = _int(payload.get("slot_id"), "slot_id")
        fail = (str(_header(event, "X-Medislot-Fail-Release")).lower() == "true"
                and ssm_int("testing/allow-fault-injection", 0) == 1)
        ex, out = start_reschedule(engine, user_id, aid, target, engine.events.cid, fail)
        status = out.get("status")
        if status == "RESCHEDULED":
            pid = repo.patient_id(user_id)
            return 200, {"appointment": appointment_view(repo.get_appointment(aid, patient_id=pid)), "executionArn": ex}
        if status == "REJECTED":
            r = out.get("reason", {})
            raise ApiError(r.get("status", 409), r.get("code", "RESCHEDULE_REJECTED"), r.get("message", "Reschedule rejected."))
        if status == "COMPENSATED":
            pid = repo.patient_id(user_id)
            return 409, {"code": "RESCHEDULE_COMPENSATED",
                         "message": "The reschedule failed and was rolled back; your original appointment is unchanged.",
                         "appointment": appointment_view(repo.get_appointment(aid, patient_id=pid)), "executionArn": ex}
        if status == "PENDING":
            return 202, {"code": "RESCHEDULE_PENDING", "message": "Reschedule is still running.", "executionArn": ex}
        raise ApiError(500, "RESCHEDULE_FAILED", "Reschedule failed.")

    if (method, resource) == ("GET", "/patient/refunds"):
        need("PATIENT")
        pid = repo.patient_id(user_id)
        rows = repo.refunds(pid) if pid else []
        items = [{
            "refund_id": int(r["refund_id"]), "appointment_id": int(r["appointment_id"]),
            "doctor_name": r.get("doctor_name"), "consultation_type": r.get("consultation_type"),
            "slot_start": to_ist(r["slot_start"]), "fee": money(r["fee"]), "amount": money(r["amount"]),
            "percent": int(r["refund_percent"]), "tier": r["tier"], "reason": r.get("reason"),
            "created_at": r["created_at"].replace(tzinfo=timezone.utc).isoformat() if r.get("created_at") else None,
        } for r in rows]
        total = sum((Decimal(i["amount"]) for i in items), Decimal("0.00"))
        return 200, {"items": items, "total_refunded": money(total)}

    if (method, resource) == ("POST", "/doctor/slots/{slot_id}/cancel"):
        need("DOCTOR")
        return engine.cancel_slot_by_doctor(repo, user_id, _int(path.get("slot_id"), "slot_id"), payload.get("reason"))

    raise ApiError(404, "NOT_FOUND", "Route not found.")


def handler(event, context):
    if isinstance(event, dict) and event.get("task"):  # Step Functions saga task
        _ctx["cid"] = event.get("correlationId")
        t0 = time.time()
        log_event("saga_task_start", task=event["task"], appointment_id=event.get("appointment_id"))
        conn = dbconn(config())
        try:
            repo = Repo(conn)
            engine = get_engine()
            engine.events.cid = event.get("correlationId")
            result = RescheduleTasks(engine).run(repo, event["task"], event)
            log_event("saga_task_end", task=event["task"], duration_ms=int((time.time() - t0) * 1000), result=result)
            return result
        except Exception as exc:
            logger.exception("Saga task %s failed (%s)", event.get("task"), event.get("correlationId"))
            log_event("saga_task_failed", task=event.get("task"), error_type=type(exc).__name__, error=str(exc)[:300])
            raise
        finally:
            conn.close()
    cid = correlation(event)
    _ctx["cid"] = cid
    started = time.time()
    log_event("request_start", method=event.get("httpMethod"), resource=event.get("resource"),
              has_idempotency_key=bool(_header(event, "Idempotency-Key")),
              request_id=(event.get("requestContext") or {}).get("requestId"))
    conn = None
    try:
        conn = dbconn(config())
        engine = get_engine()
        engine.events.cid = cid
        status, result = route(event, Repo(conn), engine)
        log_event("request_end", status=status, duration_ms=int((time.time() - started) * 1000))
        return response(status, {**result, "correlationId": cid})
    except ApiError as exc:
        log_event("request_rejected", status=exc.status, code=exc.code, message=exc.message,
                  duration_ms=int((time.time() - started) * 1000))
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return response(exc.status, {"message": exc.message, "code": exc.code, "correlationId": cid})
    except Exception:
        logger.exception("Appointments request failed (%s)", cid)
        log_event("request_failed", status=500, duration_ms=int((time.time() - started) * 1000))
        return response(500, {"message": "Appointment request failed", "correlationId": cid})
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


handler = logged(handler)
