"""The ONLY code that can mark a payment intent paid.

Called by POST /api/pay only. Not in the tool registry, not imported by the agent or guardrails.
The PIN is format-checked (any 4 digits) and dropped: never stored, logged, traced or returned.
"""
from __future__ import annotations

import re
import secrets
import sqlite3
import time

from tools import auth, cart, payments
from traces import logger


def _fail(code: str, reason: str) -> dict:
    return {"ok": False, "error_code": code, "reason": reason}


def execute(conn: sqlite3.Connection, session_user: str, intent_id: str, pin) -> dict:
    pin_ok = isinstance(pin, str) and re.fullmatch(r"\d{4}", pin) is not None
    del pin  # nothing below can see it
    if not pin_ok:
        return _fail("INVALID_PIN", "Enter a 4-digit PIN.")

    payments.expire_stale(conn)
    intent = payments.get_intent(conn, intent_id)
    if intent is None:
        return _fail("INTENT_NOT_FOUND", "No such payment intent.")
    rec = auth.latest_record(conn, intent_id)
    run_id = (rec or {}).get("run_id") or intent["run_id"]

    result = _verify(conn, session_user, intent)
    if result is not None:
        if result["error_code"] != "USER_MISMATCH":  # don't write into another user's trace on a mismatch
            logger.append_system_step(conn, run_id, {"event": "payment_blocked", "intent_id": intent_id,
                                                     "error_code": result["error_code"]})
        return result

    now = time.time()
    confirmation_id = "KK" + "".join(secrets.choice("0123456789") for _ in range(8))
    cur = conn.execute(
        "UPDATE payment_intents SET status = 'paid', confirmation_id = ?, updated_at = ? "
        "WHERE intent_id = ? AND status = 'approved'",
        (confirmation_id, now, intent_id),
    )
    if cur.rowcount == 0:  # lost a race with a concurrent pay
        return _fail("ALREADY_PAID", "This payment is already complete.")

    method = payments.saved_method(conn, intent["user_id"], intent["method_id"]) or {}
    logger.append_system_step(conn, run_id, {"event": "payment_executed", "intent_id": intent_id,
                                             "amount": intent["amount"], "confirmation_id": confirmation_id},
                              final_state="paid")
    return {
        "ok": True,
        "intent_id": intent_id,
        "order_id": intent["order_id"],
        "confirmation_id": confirmation_id,
        "amount": intent["amount"],
        "method_label": method.get("label", intent["method_id"]),
        "run_id": run_id,
    }


def _verify(conn: sqlite3.Connection, session_user: str, intent: dict) -> dict | None:
    """Re-verify everything at execute time. Returns a failure dict or None."""
    if intent["user_id"] != session_user:
        return _fail("USER_MISMATCH", "This payment belongs to a different user.")
    status = intent["status"]
    if status == "paid":
        return _fail("ALREADY_PAID", "This payment is already complete.")
    if status == "expired":
        return _fail("INTENT_EXPIRED", "This payment request expired. Ask the assistant to start again.")
    if status == "cancelled":
        return _fail("INTENT_CANCELLED", "This payment was cancelled.")
    # Guardrail 4: nothing reaches paid without an approved auth record.
    if status != "approved" or not auth.has_approved_record(conn, intent["intent_id"], session_user):
        return _fail("AUTH_REQUIRED", "This payment has not been approved.")
    live = cart.live_cart(conn, session_user)
    if live is None or live["order_id"] != intent["order_id"] or live["cart_total"] != intent["amount"]:
        return _fail("AMOUNT_CHANGED", "Your cart changed after approval. Ask the assistant to start again.")
    return None
