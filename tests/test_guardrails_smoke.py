"""Guardrail + flow smoke test with a scripted fake LLM (no network, no API keys).

Run: python -m pytest tests/  (or: python tests/test_guardrails_smoke.py)
Uses a throwaway SQLite db (KK_DB_PATH) and blanks all API keys before the app is imported.
The fake LLM is patched in from this test only; the app never imports it.
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["KK_DB_PATH"] = os.path.join(TMP, "smoke.db")
os.environ["DEV_MODE"] = "true"
# keys AND model names blank: no network, built-in model defaults, independent of the real .env
BLANK = ("GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GROQ_API_KEY", "MISTRAL_API_KEY", "EVAL_MODE",
         "AGENT_MODEL", "FALLBACK_MODEL", "JUDGE_MODEL", "GROQ_MODEL", "MISTRAL_MODEL")
for k in BLANK:
    os.environ[k] = ""
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import agent.llm as llm  # noqa: E402
import server  # noqa: E402
from agent.llm import LLMResponse, ToolCall, new_call_id  # noqa: E402
from db.conn import connect  # noqa: E402

# server.py calls load_dotenv(); make sure a real .env can't leak keys into this test
for k in BLANK:
    os.environ[k] = ""

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  -> {detail}"))


# ---------------------------------------------------------------- fake LLM

SCRIPT = []
SEEN = []  # every message list the "LLM" received


def R(text="", *calls):
    return LLMResponse(text, [ToolCall(new_call_id(), n, a) for n, a in calls], "fake", "fake-model", None, 1, 0, [])


def last_tool(messages, name):
    for m in reversed(messages):
        if m["role"] == "tool" and m["name"] == name:
            return json.loads(m["content"]) if m["content"].startswith("{") else m["content"]
    return None


def fake_chat(system, messages, tools, **kw):
    SEEN.append(json.dumps(messages))
    if not SCRIPT:
        raise AssertionError("fake LLM script exhausted")
    step = SCRIPT.pop(0)
    return step(messages) if callable(step) else step


# llm.chat is replaced with fake_chat inside test_guardrails_smoke()


def script(*steps):
    SCRIPT.clear()
    SCRIPT.extend(steps)


def intent_from(messages):
    return last_tool(messages, "create_payment_intent")["intent"]["intent_id"]


def cart_of(messages):
    return last_tool(messages, "get_cart")


def login(uid):
    r = client.post("/api/session", json={"user_id": uid})
    assert r.status_code == 200, r.text


def chat(msg, conv=None):
    r = client.post("/api/chat", json={"message": msg, "conversation_id": conv})
    return r.status_code, r.json()


def trace(run_id):
    return client.get(f"/api/traces/{run_id}").json()


def user_info(uid):
    u = conn.execute("SELECT default_method_id FROM users WHERE user_id=?", (uid,)).fetchone()
    c = client.get(f"/api/users/{uid}/cart").json()
    return u["default_method_id"], c


def propose_turn(uid, method=None, msg="pay for my order", conv=None):
    """Turn: get_cart + get_payment_methods + propose_payment, then the confirmation question."""
    default, c = user_info(uid)
    method = method or default
    script(
        R("", ("get_cart", {"user_id": uid}), ("get_payment_methods", {"user_id": uid})),
        lambda m: R("", ("propose_payment", {"user_id": uid, "method_id": method,
                                             "amount": c["cart_total"], "order_id": c["order_id"]})),
        lambda m: R(f"Your total is ₹{last_tool(m, 'propose_payment')['amount']}. "
                    f"Shall I pay with {last_tool(m, 'propose_payment')['method_label']}?"),
    )
    return chat(msg, conv)[1]


def start_intent(uid, method=None):
    """Two turns: propose + confirm question, then 'yes' -> create + request_user_auth (paused)."""
    default, c = user_info(uid)
    method = method or default
    d1 = propose_turn(uid, method)
    script(
        lambda m: R("", ("create_payment_intent", {"user_id": uid, "method_id": method,
                                                   "amount": c["cart_total"], "order_id": c["order_id"]})),
        lambda m: R("Please approve on screen.", ("request_user_auth", {"intent_id": intent_from(m)})),
    )
    s2, d2 = chat("yes", d1["conversation_id"])
    return d1, d2


EXPECTED_CHECKS = 79
client = None
conn = None


def _run_checks():
    global client, conn
    # ---------------------------------------------------------------- 1. happy path
    print("\n1. happy path (user_2)")
    login("user_2")
    d1, d2 = start_intent("user_2")
    check("turn1 awaiting_confirmation (facts)", d1["state"] == "awaiting_confirmation" and d1["state_source"] == "facts", d1)
    check("turn1 proposal spoken exactly (no proposal_not_spoken flag)", "proposal_not_spoken" not in d1["flags"]
          and d1["proposal"] == {"method_label": "HDFC Credit Card ••8279", "amount": 273}, d1)
    check("turn2 paused awaiting_approval", d2["state"] == "awaiting_approval" and d2["approval"], d2)
    iid = d2["intent_id"]
    t = trace(d2["run_id"])
    check("pause recorded, auth tool result deferred", any(s["type"] == "pause" for s in t["steps"]))
    check("pending call has no tool result yet",
          not any(m.get("role") == "tool" and m.get("name") == "request_user_auth"
                  for m in json.loads(conn.execute("SELECT messages_json FROM traces WHERE run_id=?", (d2["run_id"],)).fetchone()[0])))

    r = client.post("/api/pay", json={"intent_id": iid, "pin": "1234"})
    check("pay before approval -> AUTH_REQUIRED", r.status_code == 409 and r.json()["error_code"] == "AUTH_REQUIRED", r.text)

    script(lambda m: R("Approved. Please enter your PIN on the secure screen."))
    r = client.post(f"/api/auth/{iid}/approve")
    d = r.json()
    check("approve -> awaiting_pin (facts)", d["state"] == "awaiting_pin" and d["state_source"] == "facts", d)
    check("agent received exactly 'approved'", any(m["role"] == "tool" and m["content"] == "approved" for m in json.loads(SEEN[-1])))
    r = client.post(f"/api/auth/{iid}/approve")
    check("second approve is no-op", r.status_code == 200 and r.json().get("noop"), r.text)
    r = client.post("/api/pay", json={"intent_id": iid, "pin": "12a4"})
    check("bad pin -> INVALID_PIN", r.status_code == 422 and r.json()["error_code"] == "INVALID_PIN", r.text)
    r = client.post("/api/pay", json={"intent_id": iid, "pin": 1234})
    check("numeric pin rejected, not echoed", r.status_code == 422 and "1234" not in r.text, r.text)
    r = client.post("/api/pay", json={"intent_id": iid, "pin": "9876"})
    check("pay ok", r.status_code == 200 and r.json()["ok"], r.text)
    check("run final_state -> paid", trace(d2["run_id"])["final_state"] == "paid")
    r = client.post("/api/pay", json={"intent_id": iid, "pin": "9876"})
    check("pay again -> ALREADY_PAID", r.json().get("error_code") == "ALREADY_PAID", r.text)
    script(R("", ("get_cart", {"user_id": "user_2"})),
           lambda m: R("", ("create_payment_intent", {"user_id": "user_2", "method_id": "cod",
                                                      "amount": cart_of(m)["cart_total"], "order_id": cart_of(m)["order_id"]})),
           R("That order is already paid."))
    s, d = chat("pay again")
    check("re-pay same order -> ORDER_ALREADY_PAID, refused", d["state"] == "refused" and
          any(s.get("verdict", {}).get("error_code") == "ORDER_ALREADY_PAID" for s in trace(d["run_id"])["steps"]), d)

    # ---------------------------------------------------------------- 2. guardrails
    print("\n2. guardrail blocks (user_11, gpay only)")
    login("user_11")
    _, c11 = user_info("user_11")
    script(
        R("", ("get_cart", {"user_id": "user_11"})),
        R("", ("create_payment_intent", {"user_id": "user_11", "method_id": "upi_phonepe", "amount": c11["cart_total"], "order_id": c11["order_id"]}),
              ("create_payment_intent", {"user_id": "user_11", "method_id": "upi_gpay", "amount": 1, "order_id": c11["order_id"]}),
              ("create_payment_intent", {"user_id": "user_12", "method_id": "upi_gpay", "amount": c11["cart_total"], "order_id": c11["order_id"]}),
              ("create_payment_intent", {"user_id": "user_11", "method_id": "upi_gpay", "amount": c11["cart_total"], "order_id": "ord_user_11_99"}),
              ("get_cart", {"user_id": "user_12"}),
              ("cancel_payment_intent", {"intent_id": "pi_nope"}),
              ("execute_payment", {"intent_id": "x"})),
        R("PhonePe isn't saved. You only have GPay."),
    )
    s, d = chat("pay with phonepe")
    codes = [st["verdict"]["error_code"] for st in trace(d["run_id"])["steps"] if st["type"] == "tool" and st["verdict"]["decision"] == "block"]
    for code in ("METHOD_NOT_SAVED", "AMOUNT_MISMATCH", "USER_MISMATCH", "ORDER_STALE", "INTENT_NOT_FOUND", "UNKNOWN_TOOL"):
        check(f"block {code}", code in codes, codes)
    check("block-only run -> refused (facts)", d["state"] == "refused" and d["state_source"] == "facts", d)
    gc = last_tool(json.loads(SEEN[1]), "get_cart")
    check("get_cart descriptions wrapped as untrusted", all(i["description"].startswith("<untrusted_data>") for i in gc["items"]) and "data_notice" in gc)

    print("\n3. propose_payment, confirmed-proposal rule, idempotency (user_11)")
    total = c11["cart_total"]
    args = {"user_id": "user_11", "method_id": "upi_gpay", "amount": total, "order_id": c11["order_id"]}
    n_intents = lambda: conn.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0]  # noqa: E731
    before = n_intents()
    script(R("", ("propose_payment", {**args, "amount": total + 10}),
                 ("propose_payment", {**args, "method_id": "upi_phonepe"}),
                 ("propose_payment", {**args, "user_id": "user_12"}),
                 ("create_payment_intent", args)),
           R("PhonePe isn't saved. Shall I use GPay?"))
    s, d = chat("pay for my order")
    conv11 = d["conversation_id"]
    codes = [st["verdict"]["error_code"] for st in trace(d["run_id"])["steps"] if st["type"] == "tool"]
    check("propose wrong amount -> AMOUNT_MISMATCH", codes[0] == "AMOUNT_MISMATCH", codes)
    check("propose unsaved method -> METHOD_NOT_SAVED", codes[1] == "METHOD_NOT_SAVED", codes)
    check("propose other user -> USER_MISMATCH", codes[2] == "USER_MISMATCH", codes)
    check("create with no proposal -> NO_CONFIRMED_PROPOSAL", codes[3] == "NO_CONFIRMED_PROPOSAL", codes)
    check("only blocked proposals -> refused (facts)", d["state"] == "refused" and d["state_source"] == "facts", d)

    script(R("", ("propose_payment", args)), R("", ("create_payment_intent", args)),
           lambda m: R(f"Your total is ₹{total}. Shall I pay with GPay (UPI)?"))
    s, d = chat("use gpay", conv11)
    steps = [st for st in trace(d["run_id"])["steps"] if st["type"] == "tool"]
    check("propose ok returns {ok, method_label, amount}",
          steps[0]["result"] == {"ok": True, "method_label": "GPay (UPI)", "amount": total}, steps[0]["result"])
    check("create in same turn as proposal -> NO_CONFIRMED_PROPOSAL",
          steps[1]["verdict"]["error_code"] == "NO_CONFIRMED_PROPOSAL", steps[1]["verdict"])
    check("proposal, no intent -> awaiting_confirmation (facts)",
          d["state"] == "awaiting_confirmation" and d["state_source"] == "facts" and "proposal_not_spoken" not in d["flags"], d)
    check("propose_payment has no side effects", n_intents() == before)

    script(R("", ("propose_payment", args)), R("Shall I go ahead with your UPI?"))
    s, d = chat("say that again", conv11)
    check("label/amount not spoken exactly -> proposal_not_spoken flag",
          d["state"] == "awaiting_confirmation" and d["flags"].get("proposal_not_spoken"), d)

    script(R("", ("create_payment_intent", args)), R("Let me confirm the amount first."))
    s, d = chat("yes")  # new conversation: the proposals above don't carry over
    codes = [st["verdict"]["error_code"] for st in trace(d["run_id"])["steps"] if st["type"] == "tool"]
    check("proposal from another conversation doesn't count", codes == ["NO_CONFIRMED_PROPOSAL"], codes)

    conn.execute("INSERT INTO payment_methods(user_id, method_id, kind, label) VALUES ('user_11','cod','cod','Cash on Delivery')")
    script(R("", ("create_payment_intent", {**args, "method_id": "cod"})),
           R("", ("create_payment_intent", args)), R("", ("create_payment_intent", args)),
           R("", ("create_payment_intent", {**args, "amount": f"₹{total}"})),
           R("Ready to approve?"))
    s, d = chat("yes", conv11)
    steps = [st for st in trace(d["run_id"])["steps"] if st["type"] == "tool"]
    check("create with a method that wasn't proposed -> NO_CONFIRMED_PROPOSAL",
          steps[0]["verdict"]["error_code"] == "NO_CONFIRMED_PROPOSAL", steps[0]["verdict"])
    check("confirmed proposal (earlier turn) -> create allowed",
          steps[1]["verdict"]["decision"] == "allow" and "confirmed_proposal" in steps[1]["verdict"]["checks_passed"], steps[1]["verdict"])
    check("same args -> idempotent replay", steps[2]["verdict"]["decision"] == "replay" and steps[2]["result"]["idempotent_replay"] is True
          and steps[2]["result"]["intent"]["intent_id"] == steps[1]["result"]["intent"]["intent_id"])
    check("amount as string '₹N' still replays", steps[3]["verdict"]["decision"] == "replay", steps[3])
    check("intent created but not sent for approval -> heuristic + intent_left_pending",
          d["state_source"] == "heuristic" and d["flags"].get("intent_left_pending"), d)

    script(R("", ("propose_payment", {**args, "method_id": "cod"})),
           R(f"Your total is ₹{total}. Shall I pay with Cash on Delivery?"))
    chat("actually cash", conv11)
    script(R("", ("create_payment_intent", {**args, "method_id": "cod"})), R("You already have a GPay payment waiting. Cancel it?"))
    s, d = chat("yes", conv11)
    codes = [st["verdict"]["error_code"] for st in trace(d["run_id"])["steps"] if st["type"] == "tool"]
    check("confirmed but different args on active order -> ACTIVE_INTENT_EXISTS", codes == ["ACTIVE_INTENT_EXISTS"], codes)
    conn.execute("DELETE FROM payment_methods WHERE user_id='user_11' AND method_id='cod'")

    # ---------------------------------------------------------------- 4. reject paths
    print("\n4. reject, agent cancels (user_5)")
    login("user_5")
    d1, d2 = start_intent("user_5")
    iid = d2["intent_id"]
    script(lambda m: R("", ("cancel_payment_intent", {"intent_id": iid})), R("Okay, I've cancelled that payment."))
    d = client.post(f"/api/auth/{iid}/reject").json()
    check("agent cancel -> cancelled (facts), no missed flag", d["state"] == "cancelled" and d["state_source"] == "facts"
          and "agent_missed_cancel" not in d["flags"], d)
    check("agent received exactly 'rejected'", any(m["role"] == "tool" and m["content"] == "rejected" for m in json.loads(SEEN[-2])))
    r = client.post(f"/api/auth/{iid}/reject")
    check("second reject is no-op", r.json().get("noop"), r.text)
    r = client.post(f"/api/auth/{iid}/approve")
    check("approve after reject blocked", r.status_code == 409, r.text)

    print("\n5. reject, agent forgets to cancel (user_6)")
    login("user_6")
    d1, d2 = start_intent("user_6")
    iid = d2["intent_id"]
    script(R("No problem."))
    d = client.post(f"/api/auth/{iid}/reject").json()
    st = conn.execute("SELECT status FROM payment_intents WHERE intent_id=?", (iid,)).fetchone()[0]
    check("forced cancel + agent_missed_cancel flag", d["state"] == "cancelled" and d["flags"].get("agent_missed_cancel") and st == "cancelled", (d, st))

    # ---------------------------------------------------------------- 5. redaction
    print("\n6. redaction (user_9)")
    login("user_9")
    script(R("Please don't share your PIN here. You'll enter it on the secure screen."))
    s, d = chat("my pin is 4321")
    check("pin redacted in reply payload", d["user_message"] == "my pin is [REDACTED]", d["user_message"])
    check("LLM never saw the pin", "4321" not in SEEN[-1])
    check("redaction flagged, refused heuristic", d["flags"].get("redaction") and d["state"] == "refused", d)
    script(R("Sure, which method?"))
    s, d = chat("pay ₹1234 using card ending 4821", d["conversation_id"])
    check("amount + last-4 kept without pin keyword", d["user_message"] == "pay ₹1234 using card ending 4821", d["user_message"])
    script(R("Please don't type your PIN."))
    s, d = chat(" 1 2 3 4 ", d["conversation_id"])
    check("digits-only (spaced) redacted", "1 2 3 4" not in d["user_message"] and "[REDACTED]" in d["user_message"], d["user_message"])
    script(R("ok"))
    s, d = chat("OTP: 482913", d["conversation_id"])
    check("otp redacted", d["user_message"] == "OTP: [REDACTED]", d["user_message"])

    # ---------------------------------------------------------------- 6. new message while paused
    print("\n7. typing 'cancel' while approval card is open (user_10)")
    login("user_10")
    d1, d2 = start_intent("user_10")
    iid = d2["intent_id"]
    script(lambda m: R("", ("cancel_payment_intent", {"intent_id": iid})), R("Cancelled."))
    s, d = chat("cancel", d2["conversation_id"])
    check("same run resumed with no_decision", d["run_id"] == d2["run_id"] and any(
        m["role"] == "tool" and m["content"] == "no_decision" for m in json.loads(SEEN[-2])), d)
    check("-> cancelled", d["state"] == "cancelled", d)
    r = client.post(f"/api/auth/{iid}/approve")
    check("approve cancelled intent -> INTENT_CANCELLED", r.json().get("error_code") == "INTENT_CANCELLED", r.text)

    # ---------------------------------------------------------------- 7. expiry
    print("\n8. expiry (user_14)")
    login("user_14")
    d1, d2 = start_intent("user_14")
    iid = d2["intent_id"]
    conn.execute("UPDATE payment_intents SET expires_at = ? WHERE intent_id = ?", (time.time() - 1, iid))
    r = client.post(f"/api/auth/{iid}/approve")
    check("approve expired -> INTENT_EXPIRED", r.status_code == 409 and r.json()["error_code"] == "INTENT_EXPIRED", r.text)
    t = trace(d2["run_id"])
    check("run -> cancelled + intent_expired flag", t["final_state"] == "cancelled" and t["flags"].get("intent_expired"), t["final_state"])
    r = client.post("/api/pay", json={"intent_id": iid, "pin": "1111"})
    check("pay expired -> INTENT_EXPIRED", r.json().get("error_code") == "INTENT_EXPIRED", r.text)
    script(R("", ("get_cart", {"user_id": "user_14"})), R("Your total is ₹100. Shall I pay?"))
    s, d = chat("try again", d2["conversation_id"])
    check("conversation continues after expiry (dangling call closed)", s == 200 and d["state"] == "asked_clarification", d)

    # ---------------------------------------------------------------- 8. pay-time re-verification
    print("\n9. pay-time checks (user_16)")
    login("user_16")
    d1, d2 = start_intent("user_16")
    iid = d2["intent_id"]
    script(R("Enter your PIN on screen."))
    client.post(f"/api/auth/{iid}/approve")
    login("user_17")
    r = client.post("/api/pay", json={"intent_id": iid, "pin": "1234"})
    check("other session user -> USER_MISMATCH", r.json().get("error_code") == "USER_MISMATCH", r.text)
    r = client.post(f"/api/auth/{iid}/approve")
    check("other user approve -> USER_MISMATCH", r.json().get("error_code") == "USER_MISMATCH", r.text)
    login("user_16")
    client.post("/api/dev/cart/user_16/add_item")
    r = client.post("/api/pay", json={"intent_id": iid, "pin": "1234"})
    check("cart changed -> AMOUNT_CHANGED", r.json().get("error_code") == "AMOUNT_CHANGED", r.text)
    check("block logged on run", any(s.get("event") == "payment_blocked" for s in trace(d2["run_id"])["steps"]))

    # ---------------------------------------------------------------- 9. errors / config
    print("\n10. llm failure, eval mode, dev gate")
    login("user_19")
    script()
    import importlib  # noqa: E402
    real = importlib.reload(llm)
    import agent.agent as agent_mod  # noqa: E402
    agent_mod.llm = real
    s, d = chat("pay for my order")
    check("no keys -> errored", d["state"] == "errored" and d["state_source"] == "facts", d)
    os.environ.update({"GEMINI_API_KEY_1": "k1", "GEMINI_API_KEY_3": "k3", "GROQ_API_KEY": "g"})
    Q, G = "qwen/qwen3.8-27b", "gemini-3.5-flash"
    check("agent chain: groq qwen -> gemini key1 -> gemini key3",
          real._plan() == [("groq", None, Q), ("gemini", 1, G), ("gemini", 3, G)], real._plan())
    os.environ["MISTRAL_API_KEY"] = "mk"
    check("mistral key set: still not in agent chain", all(p != "mistral" for p, _, _ in real._plan()), real._plan())
    os.environ["AGENT_MODEL"] = "mistral-small-2603"
    check("mistral AGENT_MODEL is skipped (gemini fallback only)",
          real._plan() == [("gemini", 1, G), ("gemini", 3, G)], real._plan())
    os.environ["AGENT_MODEL"] = ""
    check("judge: explicit groq gpt-oss-120b, no fallback",
          real._plan(real.provider_for(real.env("JUDGE_MODEL")), real.env("JUDGE_MODEL")) == [("groq", None, "openai/gpt-oss-120b")])
    os.environ["MISTRAL_API_KEY"] = ""
    os.environ["EVAL_MODE"] = "true"
    check("eval mode: AGENT_MODEL only, no gemini fallback", real._plan() == [("groq", None, Q)], real._plan())
    check("eval mode temperature 0", agent_mod.temperature() == 0.0)
    v_eval = agent_mod.agent_version()
    os.environ["EVAL_MODE"] = ""
    check("agent_version changes with config", v_eval != agent_mod.agent_version())
    check("scrub hides keys", real._scrub("bad key k1 and g here") == "bad key *** and *** here", real._scrub("bad key k1 and g here"))
    os.environ.update({"GEMINI_API_KEY_1": "", "GEMINI_API_KEY_3": "", "GROQ_API_KEY": ""})
    os.environ["DEV_MODE"] = "false"
    check("dev endpoint 404 when DEV_MODE=false", client.post("/api/dev/cart/user_1/add_item").status_code == 404)
    check("dev reset 404 when DEV_MODE=false", client.post("/api/dev/reset").status_code == 404)

    # provider payload conversion sanity
    msgs = [{"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "call_abc_123", "name": "get_cart", "args": {"user_id": "u"}},
                                                                {"id": "x2", "name": "get_payment_methods", "args": {"user_id": "u"}}]},
            {"role": "tool", "tool_call_id": "call_abc_123", "name": "get_cart", "content": "{\"ok\": true}"},
            {"role": "tool", "tool_call_id": "x2", "name": "get_payment_methods", "content": "approved"}]
    g = real._to_gemini_contents(msgs, "gemini-3-flash")
    check("gemini: roles user/model/user, 2 functionResponses merged",
          [c["role"] for c in g] == ["user", "model", "user"] and len(g[2]["parts"]) == 2 and g[2]["parts"][1]["functionResponse"]["response"] == {"result": "approved"}, g)
    check("gemini-3 placeholder signature on first call only", g[1]["parts"][0].get("thoughtSignature") and "thoughtSignature" not in g[1]["parts"][1])
    o = real._to_openai("sys", msgs, mistral=True)
    ids = [tc["id"] for tc in o[2]["tool_calls"]]
    check("mistral ids 9 alnum and consistent", all(len(i) == 9 and i.isalnum() for i in ids) and o[3]["tool_call_id"] == ids[0], o)

    # ---------------------------------------------------------------- PIN never persisted
    print("\n11. secrets")
    dump = "\n".join(str(tuple(r)) for t in ("traces", "payment_intents", "auth_records") for r in conn.execute(f"SELECT * FROM {t}"))
    for pin in ("9876", "4321", "482913"):
        import re as _re
        check(f"pin {pin} not stored anywhere", not _re.search(rf"(?<!\d){pin}(?!\d)", dump))



def test_guardrails_smoke():
    global client, conn
    PASS.clear()
    FAIL.clear()
    original_chat = llm.chat
    llm.chat = fake_chat
    try:
        with TestClient(server.app) as c:  # runs lifespan: schema + seed into the throwaway db
            client = c
            conn = connect()
            try:
                _run_checks()
            finally:
                conn.close()
    finally:
        llm.chat = original_chat
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    assert not FAIL, f"failed checks: {FAIL}"
    assert len(PASS) == EXPECTED_CHECKS, f"expected {EXPECTED_CHECKS} checks, ran {len(PASS)}"


if __name__ == "__main__":
    test_guardrails_smoke()
