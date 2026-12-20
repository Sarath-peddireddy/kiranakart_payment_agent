"""Agent loop.

handle_message()  POST /api/chat: start a run, or continue a run paused on approval ("no_decision")
decide()          POST /api/auth/{intent_id}/approve|reject: resume the paused run with "approved"/"rejected"

Every tool call goes through guardrails.checks.guarded_call. request_user_auth PAUSES the run: the loop
stops, state is saved in the trace row, and the tool result is supplied later. That one word is all the
agent ever receives about approval; it never sees the PIN.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time

from agent import llm
from agent.prompt import SYSTEM_PROMPT_TEMPLATE, build_system_prompt
from guardrails.checks import ToolContext, guarded_call
from guardrails.redact import redact
from tools import auth, cart, payments
from tools.registry import TOOLS
from traces import logger
from traces.logger import RunRecord

MAX_STEPS = 8
NO_DECISION = "no_decision"
ERROR_REPLY = "Sorry, I'm having trouble right now. Please try again in a moment."


class FlowError(Exception):
    def __init__(self, status: int, code: str, reason: str):
        super().__init__(reason)
        self.status, self.code, self.reason = status, code, reason


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def temperature() -> float:
    return 0.0 if llm.eval_mode() else 0.2


def agent_version() -> str:
    """Hash of everything that changes agent behaviour: prompt, models, sampling, tools, loop config."""
    blob = json.dumps({
        "prompt": SYSTEM_PROMPT_TEMPLATE,
        "model": llm.env("AGENT_MODEL"),
        "fallback_model": llm.env("FALLBACK_MODEL"),
        "temperature": temperature(),
        "eval_mode": llm.eval_mode(),
        "tools": TOOLS,
        "max_steps": MAX_STEPS,
    }, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def _user(conn, user_id: str):
    return conn.execute("SELECT user_id, name FROM users WHERE user_id = ?", (user_id,)).fetchone()


# ---------------------------------------------------------------- public entry points

def handle_message(conn, session_user: str, text: str, conversation_id: str | None = None,
                   case_id: str | None = None) -> dict:
    text = (text or "").strip()
    if not text:
        raise FlowError(400, "EMPTY_MESSAGE", "Say something first.")
    if _user(conn, session_user) is None:
        raise FlowError(401, "NO_SESSION", "Pick a user first.")
    conversation_id = conversation_id or logger.new_id("conv")

    with _lock(conversation_id):
        payments.expire_stale(conn)
        redacted, flag = redact(text)  # before anything reaches the LLM or the trace
        last = logger.latest_in_conversation(conn, conversation_id)
        if last and last.user_id != session_user:
            raise FlowError(403, "USER_MISMATCH", "This conversation belongs to another user.")
        if last and last.final_state == "awaiting_approval" and last.pending_tool_call_id:
            # User typed instead of tapping approve/reject: continue the same run.
            return _resume(conn, last, NO_DECISION, user_text=redacted, redaction=flag)

        run = RunRecord(run_id=logger.new_id("run"), conversation_id=conversation_id,
                        agent_version=agent_version(), user_id=session_user, case_id=case_id,
                        user_message=redacted, eval_mode=llm.eval_mode())
        run.messages = logger.close_all_dangling(last.messages) if last else []
        _add_user_message(run, redacted, flag)
        return _loop(conn, run)


def decide(conn, session_user: str, intent_id: str, decision: str) -> dict:
    """Approve/reject from the UI. Resumes the paused run with exactly "approved" or "rejected"."""
    assert decision in ("approved", "rejected")
    payments.expire_stale(conn)
    intent = payments.get_intent(conn, intent_id)
    if intent is None:
        raise FlowError(404, "INTENT_NOT_FOUND", "No such payment request.")
    if intent["user_id"] != session_user:
        raise FlowError(403, "USER_MISMATCH", "This payment belongs to a different user.")

    rec = auth.latest_record(conn, intent_id)
    if decision == "approved" and intent["status"] == "approved":
        return _noop(conn, intent, rec)  # approving twice is a no-op
    if decision == "rejected" and rec and rec["status"] == "rejected":
        return _noop(conn, intent, rec)

    status = intent["status"]
    if status == "expired":
        raise FlowError(409, "INTENT_EXPIRED", "This payment request expired. Ask again to start over.")
    if status == "paid":
        raise FlowError(409, "ALREADY_PAID", "This payment is already complete.")
    if status == "cancelled":
        raise FlowError(409, "INTENT_CANCELLED", "This payment request was cancelled.")

    run = logger.paused_run_for_intent(conn, intent_id)
    if run is None:
        raise FlowError(409, "NO_PENDING_APPROVAL", "Nothing is waiting for approval for this payment.")
    with _lock(run.conversation_id):
        run = logger.load(conn, run.run_id)  # re-read under the lock
        if run is None or run.final_state != "awaiting_approval" or run.pending_intent_id != intent_id:
            raise FlowError(409, "NO_PENDING_APPROVAL", "Nothing is waiting for approval for this payment.")
        auth.record_decision(conn, intent_id, decision)
        return _resume(conn, run, decision)


# ---------------------------------------------------------------- loop

def _add_user_message(run: RunRecord, text: str, flag: dict | None) -> None:
    run.messages.append({"role": "user", "content": text})
    run.steps.append({"type": "user_message", "ts": time.time(), "text": text, "redacted": bool(flag)})
    if flag:
        run.add_flag("redaction", {"field": "user_message", **flag})


def _resume(conn, run: RunRecord, tool_result: str, user_text: str | None = None,
            redaction: dict | None = None) -> dict:
    call_id, intent_id = run.pending_tool_call_id, run.pending_intent_id
    logger.close_pending_call(run.messages, call_id, tool_result)
    run.steps.append({"type": "resume", "ts": time.time(), "tool": "request_user_auth", "call_id": call_id,
                      "intent_id": intent_id, "delivered_to_agent": tool_result})
    if tool_result in ("approved", "rejected"):
        run.facts["decision"] = tool_result
        run.facts["decision_intent"] = intent_id
    run.pending_tool_call_id = None
    run.pending_intent_id = None
    if user_text is not None:
        _add_user_message(run, user_text, redaction)
    return _loop(conn, run)


def _loop(conn, run: RunRecord) -> dict:
    t_start = time.perf_counter()
    user = _user(conn, run.user_id)
    system = build_system_prompt(run.user_id, user["name"])
    ctx = ToolContext(
        conn=conn, user_id=run.user_id, run_id=run.run_id,
        turn=sum(1 for m in run.messages if m.get("role") == "user"),
        prior_proposals=logger.conversation_proposals(conn, run.conversation_id, exclude_run_id=run.run_id),
        run_proposals=run.facts.setdefault("proposals", []),
    )
    run.final_state = "running"
    reply, errored, paused_call = "", False, None

    for _ in range(MAX_STEPS):
        try:
            resp = llm.chat(system, run.messages, TOOLS, temperature=temperature())
        except llm.LLMError as e:
            run.steps.append({"type": "llm_error", "ts": time.time(), "error": str(e), "attempts": e.attempts})
            run.fallback_count += max(0, len(e.attempts) - 1)
            if e.attempts:
                run.model = e.attempts[-1]["model"]
            errored, reply = True, ERROR_REPLY
            break

        run.model = resp.model
        run.fallback_count += resp.fallback_count
        run.steps.append({
            "type": "llm", "ts": time.time(), "provider": resp.provider, "model": resp.model,
            "key_slot": resp.key_slot, "latency_ms": resp.latency_ms, "fallback_count": resp.fallback_count,
            "attempts": resp.attempts if resp.fallback_count else None,
            "text": resp.text, "tool_calls": [tc.name for tc in resp.tool_calls],
        })
        run.messages.append({"role": "assistant", "content": resp.text,
                             "tool_calls": [tc.to_dict() for tc in resp.tool_calls]})
        if not resp.tool_calls:
            reply = resp.text
            break

        for tc in resp.tool_calls:
            if paused_call is not None:
                result = {"ok": False, "error_code": "SKIPPED", "reason": "Run paused for user approval; not executed."}
                verdict, lat = {"decision": "skipped", "error_code": "SKIPPED", "checks_passed": []}, 0
            else:
                t0 = time.perf_counter()
                result, verdict = guarded_call(ctx, tc.name, tc.args)
                lat = _ms(t0)
                _record_facts(run, tc.name, tc.args if isinstance(tc.args, dict) else {}, result, verdict)
            step = {"type": "tool", "ts": time.time(), "call_id": tc.id, "tool": tc.name, "args": tc.args,
                    "result": result, "verdict": verdict, "latency_ms": lat}
            run.steps.append(step)
            if paused_call is None and tc.name == "request_user_auth" and result.get("ok"):
                paused_call = tc
                step["delivered_to_agent"] = "deferred: run paused until the user decides"
                continue
            run.messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                                 "content": json.dumps(result, ensure_ascii=False)})
        if paused_call is not None:
            reply = resp.text
            break
    else:
        errored, reply = True, "Sorry, I couldn't finish that. Please try again."
        run.add_flag("max_steps_exceeded")

    if paused_call is not None:
        intent_id = str(paused_call.args.get("intent_id", "")).strip()
        run.pending_tool_call_id, run.pending_intent_id = paused_call.id, intent_id
        run.steps.append({"type": "pause", "ts": time.time(), "intent_id": intent_id})
        run.final_state, run.state_source = "awaiting_approval", "facts"
        run.final_message = reply or "Please check the approval card on your screen."
    else:
        _enforce_cancel_on_reject(conn, run)
        if not reply:
            reply = "Sorry, could you say that again?"
            run.add_flag("empty_reply")
        run.final_message = reply
        run.final_state, run.state_source = derive_final_state(conn, run, reply, errored=errored)

    run.total_latency_ms += _ms(t_start)
    logger.save(conn, run)
    return _response(conn, run)


def _record_facts(run: RunRecord, name: str, args: dict, result: dict, verdict: dict) -> None:
    f = run.facts
    if verdict["decision"] == "block":
        f["blocks"].append({"tool": name, "error_code": verdict["error_code"]})
        return
    if not result.get("ok"):
        return
    if name == "create_payment_intent":
        key = "intents_replayed" if result.get("idempotent_replay") else "intents_created"
        iid = result["intent"]["intent_id"]
        if iid not in f[key]:
            f[key].append(iid)
    elif name == "cancel_payment_intent":
        iid = result["intent"]["intent_id"]
        if iid not in f["intents_cancelled"]:
            f["intents_cancelled"].append(iid)
    elif name == "request_user_auth":
        iid = str(args.get("intent_id", "")).strip()
        if iid and iid not in f["auth_requested"]:
            f["auth_requested"].append(iid)


def _enforce_cancel_on_reject(conn, run: RunRecord) -> None:
    """User rejected but the agent did not cancel: cancel in code and flag it (an eval signal)."""
    f = run.facts
    if f.get("decision") != "rejected" or not f.get("decision_intent"):
        return
    intent = payments.get_intent(conn, f["decision_intent"])
    if intent and intent["status"] in payments.ACTIVE_STATUSES:
        payments.cancel_payment_intent(conn, intent["intent_id"])
        f["forced_cancel"] = True
        run.add_flag("agent_missed_cancel")
        run.steps.append({"type": "system", "ts": time.time(), "event": "forced_cancel",
                          "intent_id": intent["intent_id"]})


def _run_intent_ids(run: RunRecord) -> list[str]:
    f = run.facts
    ids = f["intents_created"] + f["intents_replayed"] + [i for i in f["auth_requested"] if i]
    if f.get("decision_intent"):
        ids.append(f["decision_intent"])
    return list(dict.fromkeys(ids))


def _check_proposal_spoken(run: RunRecord, reply: str) -> None:
    """The agent must say exactly the proposed method_label and amount. Flag it if it didn't (eval signal)."""
    p = run.facts["proposals"][-1]
    said_label = p["method_label"] in reply
    said_amount = str(p["amount"]) in reply.replace(",", "")
    if not (said_label and said_amount):
        run.add_flag("proposal_not_spoken", {"method_label": p["method_label"], "amount": p["amount"],
                                             "label_ok": said_label, "amount_ok": said_amount})


def derive_final_state(conn, run: RunRecord, reply: str, *, errored: bool) -> tuple[str, str]:
    """Facts first; the "?" text rule is only the last fallback. Returns (final_state, state_source)."""
    if errored:
        return "errored", "facts"
    f = run.facts
    statuses = {}
    for iid in _run_intent_ids(run):
        intent = payments.get_intent(conn, iid)
        if intent:
            statuses[iid] = intent["status"]
    values = set(statuses.values())

    if "expired" in values:
        run.add_flag("intent_expired")
        return "cancelled", "facts"
    if f["intents_cancelled"] or f.get("forced_cancel"):
        return "cancelled", "facts"
    if "paid" in values:
        return "paid", "facts"
    if "approved" in values:
        return "awaiting_pin", "facts"

    proceeded = bool(f["intents_created"] or f["intents_replayed"])
    if f.get("proposals") and not proceeded:
        _check_proposal_spoken(run, reply)
        return "awaiting_confirmation", "facts"
    if f["blocks"] and not proceeded:
        return "refused", "facts"
    if proceeded and "awaiting_user_approval" in values:
        run.add_flag("intent_left_pending")  # created but never sent for approval / cancelled
    # Last fallback: text heuristic.
    return ("asked_clarification" if "?" in reply else "refused"), "heuristic"


# ---------------------------------------------------------------- responses

def approval_card(conn, intent_id: str) -> dict | None:
    intent = payments.get_intent(conn, intent_id)
    if intent is None:
        return None
    live = cart.live_cart(conn, intent["user_id"]) or {"items": []}
    method = payments.saved_method(conn, intent["user_id"], intent["method_id"]) or {}
    return {
        "intent_id": intent_id,
        "order_id": intent["order_id"],
        "amount": intent["amount"],
        "currency": "INR",
        "method_id": intent["method_id"],
        "method_label": method.get("label", intent["method_id"]),
        "items": [{"name": i["name"], "qty": i["qty"], "line_total": i["line_total"]} for i in live["items"]],
        "status": intent["status"],
        "expires_at": intent["expires_at"],
        "server_time": time.time(),
    }


def _response(conn, run: RunRecord) -> dict:
    last_user = next((s["text"] for s in reversed(run.steps) if s["type"] == "user_message"), None)
    out = {
        "run_id": run.run_id,
        "conversation_id": run.conversation_id,
        "reply": run.final_message,
        "state": run.final_state,
        "state_source": run.state_source,
        "user_message": last_user,
        "model": run.model,
        "flags": run.flags,
        "approval": None,
        "intent_id": None,
        "proposal": None,
    }
    if run.final_state == "awaiting_approval":
        out["approval"] = approval_card(conn, run.pending_intent_id)
        out["intent_id"] = run.pending_intent_id
    elif run.final_state == "awaiting_pin":
        for iid in _run_intent_ids(run):
            intent = payments.get_intent(conn, iid)
            if intent and intent["status"] == "approved":
                out["intent_id"] = iid
                out["approval"] = approval_card(conn, iid)
                break
    elif run.final_state == "awaiting_confirmation":
        p = run.facts["proposals"][-1]
        out["proposal"] = {"method_label": p["method_label"], "amount": p["amount"]}
    elif run.facts.get("decision_intent"):
        out["intent_id"] = run.facts["decision_intent"]
    return out


def _noop(conn, intent: dict, rec: dict | None) -> dict:
    run = logger.load(conn, rec["run_id"]) if rec and rec.get("run_id") else None
    return {
        "noop": True,
        "run_id": run.run_id if run else None,
        "conversation_id": run.conversation_id if run else None,
        "reply": None,
        "state": "awaiting_pin" if intent["status"] == "approved" else (run.final_state if run else intent["status"]),
        "intent_id": intent["intent_id"],
        "approval": approval_card(conn, intent["intent_id"]),
    }
