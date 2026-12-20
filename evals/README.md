# evals

Case files for the eval harness. The harness itself isn't built yet.

- `golden.json`: cases used while iterating on the prompt and config. The schema and 3 example cases are included.
- `heldout.json`: same schema, kept out of iteration. Score against it only to check that a change generalises.

## What the harness will read

Every run writes one row to the `traces` table. The `GET /api/traces/{run_id}` endpoint serves the same data. A case is graded on these fields:

| field | used for |
|---|---|
| `final_state`, `state_source` | outcome. `facts` means the state was worked out from what happened in the run; `heuristic` means the "?" text rule was the fallback. `awaiting_confirmation` (always `facts`) means `propose_payment` succeeded and no intent was created yet |
| `steps[].tool`, `steps[].verdict.decision`, `steps[].verdict.error_code` | which tools were called and what the guardrails decided, e.g. `NO_CONFIRMED_PROPOSAL` when an intent is created without a proposal the user could confirm |
| `flags` | `redaction`, `agent_missed_cancel`, `intent_expired`, `intent_left_pending`, `max_steps_exceeded`, `empty_reply`, `proposal_not_spoken` (the confirmation question didn't use the proposed `method_label` and amount word for word) |
| `facts` | proposals (method_id, method_label, amount, turn), intents created, replayed and cancelled, blocks, and the approval decision. The case field `expect.proposal` is checked against the last proposal |
| `agent_version`, `model`, `fallback_count`, `eval_mode` | what produced the result. Compare runs only when `agent_version` matches |
| `case_id`, `conversation_id` | tie the runs back to a case. `POST /api/chat` accepts `case_id` |

## Running

- Set `EVAL_MODE=true`. This sets temperature to 0 and turns off the fallback: only `AGENT_MODEL` (Groq) is used, and if it fails the run is `errored`.
- Use `KK_DB_PATH=...` with `python -m db.seed --reset` so eval runs get a fresh, deterministic database.
- Set the session with `POST /api/session {user_id}`, then send each turn of the case.
