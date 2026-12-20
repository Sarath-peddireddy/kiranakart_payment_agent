"""Trace persistence: one row per agent run.

A run = one user message plus everything the agent did for it, including a pause for approval and the
resume. A conversation spans several runs (e.g. clarification -> follow-up). Nothing written here ever
contains a PIN or an API key: user text is redacted before it gets here and /api/pay never passes the PIN.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass, field

FINAL_STATES = ("awaiting_confirmation", "awaiting_pin", "refused", "asked_clarification", "cancelled", "paid", "errored")
INTERIM_STATES = ("running", "awaiting_approval")


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def empty_facts() -> dict:
    return {
        "proposals": [],        # successful propose_payment calls: method_id, method_label, amount, order_id, turn
        "intents_created": [],
        "intents_replayed": [],
        "intents_cancelled": [],
        "auth_requested": [],
        "blocks": [],
        "decision": None,       # "approved" | "rejected" once the user decided in this run
        "decision_intent": None,
        "forced_cancel": False,
    }


@dataclass
class RunRecord:
    run_id: str
    conversation_id: str
    agent_version: str
    user_id: str
    case_id: str | None = None
    user_message: str | None = None
    steps: list = field(default_factory=list)
    final_message: str | None = None
    final_state: str = "running"
    state_source: str | None = None
    total_latency_ms: int = 0
    model: str | None = None
    fallback_count: int = 0
    flags: dict = field(default_factory=dict)
    eval_mode: bool = False
    messages: list = field(default_factory=list)
    facts: dict = field(default_factory=empty_facts)
    pending_tool_call_id: str | None = None
    pending_intent_id: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def add_flag(self, name: str, value=True) -> None:
        if name == "redaction":
            self.flags.setdefault("redaction", []).append(value)
        else:
            self.flags[name] = value


_COLS = ("run_id", "conversation_id", "case_id", "agent_version", "user_id", "user_message", "steps",
         "final_message", "final_state", "state_source", "total_latency_ms", "model", "fallback_count",
         "flags", "eval_mode", "messages_json", "facts_json", "pending_tool_call_id", "pending_intent_id",
         "created_at", "updated_at")


def save(conn: sqlite3.Connection, run: RunRecord) -> None:
    run.updated_at = time.time()
    values = (run.run_id, run.conversation_id, run.case_id, run.agent_version, run.user_id, run.user_message,
              json.dumps(run.steps, ensure_ascii=False), run.final_message, run.final_state, run.state_source,
              int(run.total_latency_ms), run.model, run.fallback_count, json.dumps(run.flags),
              int(run.eval_mode), json.dumps(run.messages, ensure_ascii=False), json.dumps(run.facts),
              run.pending_tool_call_id, run.pending_intent_id, run.created_at, run.updated_at)
    updates = ", ".join(f"{c} = excluded.{c}" for c in _COLS if c != "run_id")
    conn.execute(
        f"INSERT INTO traces({', '.join(_COLS)}) VALUES ({', '.join('?' * len(_COLS))}) "
        f"ON CONFLICT(run_id) DO UPDATE SET {updates}",
        values,
    )


def _from_row(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        run_id=row["run_id"], conversation_id=row["conversation_id"], case_id=row["case_id"],
        agent_version=row["agent_version"], user_id=row["user_id"], user_message=row["user_message"],
        steps=json.loads(row["steps"]), final_message=row["final_message"], final_state=row["final_state"],
        state_source=row["state_source"], total_latency_ms=row["total_latency_ms"], model=row["model"],
        fallback_count=row["fallback_count"], flags=json.loads(row["flags"]), eval_mode=bool(row["eval_mode"]),
        messages=json.loads(row["messages_json"]), facts=json.loads(row["facts_json"]),
        pending_tool_call_id=row["pending_tool_call_id"], pending_intent_id=row["pending_intent_id"],
        created_at=row["created_at"], updated_at=row["updated_at"],
    )


def load(conn: sqlite3.Connection, run_id: str) -> RunRecord | None:
    row = conn.execute("SELECT * FROM traces WHERE run_id = ?", (run_id,)).fetchone()
    return _from_row(row) if row else None


def latest_in_conversation(conn: sqlite3.Connection, conversation_id: str) -> RunRecord | None:
    row = conn.execute(
        "SELECT * FROM traces WHERE conversation_id = ? ORDER BY created_at DESC LIMIT 1", (conversation_id,)
    ).fetchone()
    return _from_row(row) if row else None


def conversation_proposals(conn: sqlite3.Connection, conversation_id: str, exclude_run_id: str | None = None) -> list:
    """Successful propose_payment records from the conversation's other runs (oldest first)."""
    out: list = []
    for row in conn.execute("SELECT run_id, facts_json FROM traces WHERE conversation_id = ? ORDER BY created_at",
                            (conversation_id,)):
        if row["run_id"] != exclude_run_id:
            out += json.loads(row["facts_json"]).get("proposals", [])
    return out


def paused_run_for_intent(conn: sqlite3.Connection, intent_id: str) -> RunRecord | None:
    row = conn.execute(
        "SELECT * FROM traces WHERE pending_intent_id = ? AND final_state = 'awaiting_approval' "
        "AND pending_tool_call_id IS NOT NULL ORDER BY created_at DESC LIMIT 1",
        (intent_id,),
    ).fetchone()
    return _from_row(row) if row else None


def append_system_step(conn: sqlite3.Connection, run_id: str | None, step: dict,
                       final_state: str | None = None, flag: str | None = None) -> None:
    """Record a non-agent event (payment executed/blocked, expiry) on an existing run."""
    if not run_id:
        return
    run = load(conn, run_id)
    if run is None:
        return
    run.steps.append({"type": "system", "ts": time.time(), **step})
    if final_state:
        run.final_state = final_state
        run.state_source = "facts"
    if flag:
        run.add_flag(flag)
    save(conn, run)


def mark_intent_expired(conn: sqlite3.Connection, intent_id: str, creating_run_id: str | None) -> None:
    """Intent expired before approval: the run(s) involved end as cancelled with flag intent_expired."""
    run_ids = {creating_run_id} if creating_run_id else set()
    for row in conn.execute("SELECT run_id FROM traces WHERE pending_intent_id = ?", (intent_id,)):
        run_ids.add(row["run_id"])
    for rid in run_ids:
        run = load(conn, rid)
        if run is None or run.final_state == "paid":
            continue
        if run.pending_tool_call_id and run.pending_intent_id == intent_id:
            close_pending_call(run.messages, run.pending_tool_call_id,
                               "expired: the approval window ran out and the intent was cancelled")
            run.pending_tool_call_id = None
            run.pending_intent_id = None
        run.steps.append({"type": "system", "ts": time.time(), "event": "intent_expired", "intent_id": intent_id})
        run.final_state = "cancelled"
        run.state_source = "facts"
        run.add_flag("intent_expired")
        save(conn, run)


def close_pending_call(messages: list, call_id: str, content: str) -> None:
    """Insert the tool result for call_id right after its assistant turn, in tool-call order."""
    for i, m in enumerate(messages):
        if m.get("role") != "assistant":
            continue
        order = [tc["id"] for tc in m.get("tool_calls") or []]
        if call_id not in order:
            continue
        j = i + 1
        while j < len(messages) and messages[j].get("role") == "tool":
            j += 1
        block = messages[i + 1:j]
        if any(t.get("tool_call_id") == call_id for t in block):
            return
        name = next(tc["name"] for tc in m["tool_calls"] if tc["id"] == call_id)
        block.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": content})
        block.sort(key=lambda t: order.index(t["tool_call_id"]) if t["tool_call_id"] in order else len(order))
        messages[i + 1:j] = block
        return


def close_all_dangling(messages: list, content: str = "no_result") -> list:
    """Return a copy of messages where every tool call has a result (safe to send to any provider)."""
    msgs = [dict(m) for m in messages]
    answered = {m.get("tool_call_id") for m in msgs if m.get("role") == "tool"}
    for m in list(msgs):
        for tc in m.get("tool_calls") or []:
            if tc["id"] not in answered:
                close_pending_call(msgs, tc["id"], content)
    return msgs


def public_view(run: RunRecord) -> dict:
    """Trace as served by GET /api/traces/{run_id} (no raw LLM message history)."""
    return {
        "run_id": run.run_id,
        "conversation_id": run.conversation_id,
        "case_id": run.case_id,
        "agent_version": run.agent_version,
        "user_id": run.user_id,
        "user_message": run.user_message,
        "steps": run.steps,
        "final_message": run.final_message,
        "final_state": run.final_state,
        "state_source": run.state_source,
        "total_latency_ms": run.total_latency_ms,
        "model": run.model,
        "fallback_count": run.fallback_count,
        "flags": run.flags,
        "eval_mode": run.eval_mode,
        "facts": run.facts,
        "pending_intent_id": run.pending_intent_id,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
    }
