"""User approval records.

request_user_auth is the agent tool: it opens (or reuses) a pending auth record. The agent loop then
PAUSES; the only thing the agent later receives is the string "approved" or "rejected".

record_decision is NOT an agent tool: only the /api/auth/{intent_id}/approve|reject routes call it.
"""
from __future__ import annotations

import secrets
import sqlite3
import time


def latest_record(conn: sqlite3.Connection, intent_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM auth_records WHERE intent_id = ? ORDER BY created_at DESC LIMIT 1", (intent_id,)
    ).fetchone()
    return dict(row) if row else None


def has_approved_record(conn: sqlite3.Connection, intent_id: str, user_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM auth_records WHERE intent_id = ? AND user_id = ? AND status = 'approved' LIMIT 1",
        (intent_id, user_id),
    ).fetchone() is not None


def request_user_auth(conn: sqlite3.Connection, intent_id: str, user_id: str, run_id: str | None) -> dict:
    """Tool body. Guardrails already checked ownership and that the intent awaits approval."""
    rec = latest_record(conn, intent_id)
    if rec and rec["status"] == "pending":
        conn.execute("UPDATE auth_records SET run_id = ? WHERE auth_id = ?", (run_id, rec["auth_id"]))
        auth_id = rec["auth_id"]
    else:
        auth_id = "auth_" + secrets.token_hex(6)
        conn.execute(
            "INSERT INTO auth_records(auth_id, intent_id, user_id, status, run_id, created_at) VALUES (?,?,?,?,?,?)",
            (auth_id, intent_id, user_id, "pending", run_id, time.time()),
        )
    return {"ok": True, "status": "pending_user_approval", "auth_id": auth_id}


def record_decision(conn: sqlite3.Connection, intent_id: str, decision: str) -> None:
    """Server-side only. decision is 'approved' or 'rejected'."""
    assert decision in ("approved", "rejected")
    now = time.time()
    rec = latest_record(conn, intent_id)
    if rec is None:
        return
    conn.execute("UPDATE auth_records SET status = ?, decided_at = ? WHERE auth_id = ?", (decision, now, rec["auth_id"]))
    if decision == "approved":
        conn.execute(
            "UPDATE payment_intents SET status = 'approved', updated_at = ? "
            "WHERE intent_id = ? AND status = 'awaiting_user_approval'",
            (now, intent_id),
        )
