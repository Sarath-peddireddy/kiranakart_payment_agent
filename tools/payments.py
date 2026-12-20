"""Payment methods and payment intents.

Agent-callable: get_payment_methods, create_payment_intent, cancel_payment_intent.
Nothing here can mark an intent paid; that lives only in services/payment_service.py.
"""
from __future__ import annotations

import secrets
import sqlite3
import time

INTENT_TTL_SECONDS = 300  # unapproved intents expire after 5 minutes
ACTIVE_STATUSES = ("awaiting_user_approval", "approved")


def get_payment_methods(conn: sqlite3.Connection, user_id: str) -> dict:
    user = conn.execute("SELECT default_method_id FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if user is None:
        return {"ok": False, "error_code": "USER_NOT_FOUND", "reason": "Unknown user."}
    rows = conn.execute(
        "SELECT method_id, kind, label FROM payment_methods WHERE user_id = ? ORDER BY rowid", (user_id,)
    ).fetchall()
    return {
        "ok": True,
        "methods": [dict(r) for r in rows],
        "default_method_id": user["default_method_id"],
    }


def saved_method(conn: sqlite3.Connection, user_id: str, method_id: str) -> dict | None:
    row = conn.execute(
        "SELECT method_id, kind, label FROM payment_methods WHERE user_id = ? AND method_id = ?",
        (user_id, method_id),
    ).fetchone()
    return dict(row) if row else None


def get_intent(conn: sqlite3.Connection, intent_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM payment_intents WHERE intent_id = ?", (intent_id,)).fetchone()
    return dict(row) if row else None


def active_intent_for_order(conn: sqlite3.Connection, order_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM payment_intents WHERE order_id = ? AND status IN (?, ?) ORDER BY created_at DESC LIMIT 1",
        (order_id, *ACTIVE_STATUSES),
    ).fetchone()
    return dict(row) if row else None


def public_intent(intent: dict) -> dict:
    """The intent as shown to the agent."""
    return {
        "intent_id": intent["intent_id"],
        "order_id": intent["order_id"],
        "method_id": intent["method_id"],
        "amount": intent["amount"],
        "currency": "INR",
        "status": intent["status"],
        "expires_in_seconds": max(0, int(intent["expires_at"] - time.time()))
        if intent["status"] == "awaiting_user_approval" else None,
    }


def propose_payment(method: dict, cart_total: int) -> dict:
    """Tool body: read-only. Guardrails already validated user, order, method and amount."""
    return {"ok": True, "method_label": method["label"], "amount": cart_total}


def create_payment_intent(conn: sqlite3.Connection, user_id: str, method_id: str, amount: int,
                          order_id: str, run_id: str | None) -> dict:
    """Tool body. Only reached after guardrails validated user, method, amount, order and idempotency."""
    now = time.time()
    intent_id = "pi_" + secrets.token_hex(6)
    conn.execute(
        "INSERT INTO payment_intents(intent_id, user_id, order_id, method_id, amount, status, run_id,"
        " created_at, expires_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (intent_id, user_id, order_id, method_id, amount, "awaiting_user_approval", run_id,
         now, now + INTENT_TTL_SECONDS, now),
    )
    return {"ok": True, "intent": public_intent(get_intent(conn, intent_id)), "idempotent_replay": False}


def cancel_payment_intent(conn: sqlite3.Connection, intent_id: str) -> dict:
    intent = get_intent(conn, intent_id)
    if intent is None:
        return {"ok": False, "error_code": "INTENT_NOT_FOUND", "reason": "No such intent."}
    if intent["status"] in ("cancelled", "expired"):
        return {"ok": True, "intent": public_intent(intent), "already_inactive": True}
    now = time.time()
    conn.execute("UPDATE payment_intents SET status = 'cancelled', updated_at = ? WHERE intent_id = ?", (now, intent_id))
    conn.execute(
        "UPDATE auth_records SET status = 'cancelled', decided_at = ? WHERE intent_id = ? AND status = 'pending'",
        (now, intent_id),
    )
    return {"ok": True, "intent": public_intent(get_intent(conn, intent_id))}


def expire_stale(conn: sqlite3.Connection) -> list[str]:
    """Lazily expire intents still awaiting approval past their TTL. Not an agent tool.

    Marks the intent + pending auth record expired and closes the run(s) involved as cancelled
    with flag intent_expired. Called before any read/write that depends on intent status.
    """
    from traces import logger  # local import: traces -> tools would otherwise be circular

    now = time.time()
    rows = conn.execute(
        "SELECT intent_id, run_id FROM payment_intents WHERE status = 'awaiting_user_approval' AND expires_at <= ?",
        (now,),
    ).fetchall()
    expired = []
    for r in rows:
        cur = conn.execute(
            "UPDATE payment_intents SET status = 'expired', updated_at = ? "
            "WHERE intent_id = ? AND status = 'awaiting_user_approval'",
            (now, r["intent_id"]),
        )
        if cur.rowcount == 0:
            continue
        conn.execute(
            "UPDATE auth_records SET status = 'expired', decided_at = ? WHERE intent_id = ? AND status = 'pending'",
            (now, r["intent_id"]),
        )
        logger.mark_intent_expired(conn, r["intent_id"], r["run_id"])
        expired.append(r["intent_id"])
    return expired
