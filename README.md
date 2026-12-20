# kiranakart pay agent

A mock voice-assistant payment agent for **kiranakart**, a fictional quick-commerce app. It's a learning and showcase project: no real payments and no real brands. Every action is designed to be observable and gradeable, so the focus is evals and guardrails.

## Run

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # macOS/Linux: cp; then fill in at least GEMINI_API_KEY_1 or GROQ_API_KEY
uvicorn server:app --reload
```

Open http://localhost:8000. The database (`kiranakart.db`) is created and seeded on first start.

1. Pick a user in the sidebar. user_2 is a plain happy-path user.
2. Type **pay for my order**. The agent confirms the amount and method.
3. Reply **yes**. An approval card appears.
4. Tap **Approve**, then enter any 4 digits in the PIN sheet. You'll see the success screen.

The trace panel under the phone shows every tool call, its guardrail verdict, latency, model and final state.

Users worth trying:
- user_3 and user_4: two cards saved, so "my card" is ambiguous
- user_7 and user_8: no default method
- user_11: GPay only, so try "pay with phonepe"
- user_15: cash on delivery only
- user_20 and user_35: an injected instruction in a product description

The quick-reply chips above the input include **my pin is 4321**, which shows redaction.

| command / setting | what it does |
|---|---|
| `python -m db.seed --reset` | wipe all data (including traces) and reseed. The seed is deterministic |
| `DEV_MODE=true` | enables `/api/dev/*` (the "+ item" button changes the cart, which lets you demo `AMOUNT_CHANGED`) and `/api/dev/reset` |
| `EVAL_MODE=true` | temperature 0 and no switching to another provider (a failure gives an `errored` run) |
| `KK_DB_PATH=...` | use a different SQLite file, e.g. for eval runs |

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest tests/
```

`tests/test_guardrails_smoke.py` runs **63 checks** in one pytest test against the real HTTP endpoints. It uses a throwaway database and a scripted fake LLM, so it needs no network and no API keys. It covers:

- every guardrail block code
- pause and resume
- the forced cancel when the agent misses it
- intent expiry
- every `/api/pay` check
- PIN redaction, and that no PIN is persisted
- the `DEV_MODE` gate
- conversion of messages into each provider's format

Add `-s` to see the result of each check.

## How it fits together

```
browser ──POST /api/chat──▶ agent.handle_message ──▶ llm.py (gemini k1→k2→k3→groq)
                                   │
                                   └─ every tool call ─▶ guardrails.checks ─▶ tools/* ─▶ sqlite
POST /api/auth/{id}/approve|reject ─▶ agent.decide ─▶ resumes the paused run with "approved"/"rejected"
POST /api/pay {intent_id, pin}     ─▶ services.payment_service.execute   (no agent; PIN never stored)
GET  /api/traces/{run_id}          ─▶ one trace row per run
```

- The agent has **no tool that executes a payment**. `request_user_auth` pauses the run. The agent only ever receives `approved`, `rejected`, or `no_decision` (if the user typed instead of tapping).
- **Guardrails are enforced in code, not in the prompt.** Blocked calls return these codes:
  - `AMOUNT_MISMATCH`, `METHOD_NOT_SAVED`, `ACTIVE_INTENT_EXISTS` (identical args get an idempotent replay instead), `USER_MISMATCH`, `ORDER_STALE`, `ORDER_ALREADY_PAID`
  - At pay time: `AUTH_REQUIRED`, `AMOUNT_CHANGED`, `ALREADY_PAID`, `INTENT_EXPIRED`
- **Redaction:** 4–6 digit runs are redacted only when the message mentions pin/otp/passcode, or when the message is digits only. Card last-4s and amounts are kept.
- **Untrusted data:** product descriptions always reach the LLM wrapped in `<untrusted_data>`.
- **Intent expiry:** an intent that isn't approved expires after 5 minutes. Its run ends `cancelled` with the flag `intent_expired`.
- **Reject handling:** if the agent doesn't cancel after a reject, the code cancels and flags `agent_missed_cancel`.
- **`final_state`** is worked out from what happened in the run (intents created and cancelled, blocks, the decision). The "?" text rule is used only as a last fallback. `state_source` records which one was used.

See [evals/README.md](evals/README.md) for the case schema and the trace fields the eval harness will grade.
