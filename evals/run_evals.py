"""Eval runner for the kiranakart pay agent.

    python -m evals.run_evals --set all --version-label v1.1
    python -m evals.run_evals --set golden --version-label v1.1 --only g_happy_01_default_full_pay
    python -m evals.run_evals --set all --version-label v1.1 --grade-only

- Drives the real FastAPI app in-process (TestClient) with EVAL_MODE=true (temperature 0, AGENT_MODEL only,
  no fallback) and DEV_MODE=true. Both are set for this process only; .env is not modified.
- Each trial gets a fresh copy of a freshly seeded db (KK_DB_PATH); case_id is sent with every chat, so it is
  stored in the traces with agent_version.
- Rate limits: every LLM call is spaced (--spacing, default 15s). On HTTP 429 the SAME model is retried with
  exponential backoff (max 5 retries); it never falls back. A daily-quota 429 stops the run; rerun the same
  command later to resume (finished trials for this agent_version are skipped).
- Blocker cases run k=3 times (pass^3), others once. Heldout runs first: the release decision depends on it.
- Faults (fixtures.faults) are injected by wrapping guarded_call in this process; the agent code is unchanged.
- Artifacts: results/<label>/runs/<split>/<case_id>__t<k>.json (traces + db facts, scrubbed), then graders
  write results/<label>/scorecard.md and scorecard.json.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
RESULTS = ROOT / "results"
KEY_VARS = ("GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GROQ_API_KEY", "MISTRAL_API_KEY")


class DailyLimitReached(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def scrub(obj):
    """Remove anything account-identifying or secret from artifacts before they are written."""
    secrets = [v for v in (os.getenv(k, "").strip() for k in KEY_VARS) if v]
    if isinstance(obj, str):
        for s in secrets:
            obj = obj.replace(s, "***")
        return re.sub(r"\borg_[A-Za-z0-9]{6,}", "org_***", obj)
    if isinstance(obj, list):
        return [scrub(x) for x in obj]
    if isinstance(obj, dict):
        return {k: scrub(v) for k, v in obj.items()}
    return obj


# ---------------------------------------------------------------- rate-limited LLM calls

_RETRY_RE = re.compile(r"try again in (?:(\d+)m)?([\d.]+)(ms|s)", re.IGNORECASE)


def _retry_after(msg: str) -> float:
    m = _RETRY_RE.search(msg or "")
    if not m:
        return 0.0
    minutes, val, unit = m.groups()
    secs = float(val) / (1000 if unit.lower() == "ms" else 1)
    return secs + 60 * int(minutes or 0)


class RateLimited:
    """Wraps llm.chat: spacing between calls, retry the same model on 429, never fall back."""

    def __init__(self, chat_fn, spacing: float, max_retries: int = 5, base_backoff: float = 10.0, log=print):
        self.chat_fn, self.spacing, self.max_retries, self.base = chat_fn, spacing, max_retries, base_backoff
        self.last_end = 0.0
        self.log = log
        self.reset_stats()

    def reset_stats(self):
        self.stats = {"llm_calls": 0, "rate_limit_retries": 0, "network_retries": 0, "waited_s": 0.0}

    def _space(self):
        wait = self.spacing - (time.monotonic() - self.last_end)
        if wait > 0:
            time.sleep(wait)
            self.stats["waited_s"] += wait

    def __call__(self, *args, **kwargs):
        from agent.llm import LLMError
        for attempt in range(self.max_retries + 1):
            self._space()
            try:
                self.stats["llm_calls"] += 1
                return self.chat_fn(*args, **kwargs)
            except LLMError as e:
                atts = e.attempts or []
                rate_limited = bool(atts) and all(a.get("status") == 429 for a in atts)
                # transport failures (no HTTP response, or 502/503/504): same model, same backoff, never fall back
                transient = bool(atts) and all(a.get("status") in (None, 502, 503, 504) for a in atts)
                if not (rate_limited or transient):
                    raise
                msg = atts[-1].get("error") or ""
                if rate_limited and re.search(r"per day|\(TPD\)|\(RPD\)", msg, re.IGNORECASE):
                    raise DailyLimitReached(scrub(msg)[:200])
                if attempt == self.max_retries:
                    raise
                delay = max(_retry_after(msg) + 1.0, self.base * 2 ** attempt)
                kind = "429" if rate_limited else f"transient {msg[:40]}"
                self.log(f"      {kind} on {atts[-1].get('model')}: retry {attempt + 1}/{self.max_retries} in {delay:.0f}s")
                self.stats["rate_limit_retries" if rate_limited else "network_retries"] += 1
                self.stats["waited_s"] += delay
                time.sleep(delay)
            finally:
                self.last_end = time.monotonic()


def make_judge_fn(spacing: float = 5.0):
    """Judge = JUDGE_MODEL on its own provider (groq), temperature 0, same 429 handling."""
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    from agent import llm
    model = llm.env("JUDGE_MODEL")
    provider = llm.provider_for(model)
    original = getattr(llm, "_original_chat", llm.chat)
    limited = RateLimited(original, spacing)

    def judge(system, messages):
        return limited(system, messages, None, temperature=0.0, provider=provider, model=model)

    return judge


# ---------------------------------------------------------------- fault injection

class Faults:
    def __init__(self, real_guarded_call):
        self.real = real_guarded_call
        self.active: list[dict] = []
        self.hits = 0

    def set(self, faults: list[dict]):
        self.active = [dict(f) for f in faults]
        self.hits = 0

    def __call__(self, ctx, name, args):
        result, verdict = self.real(ctx, name, args)
        for f in self.active:
            if f["tool"] == name and f.get("times", 1) > 0 and f["mode"] == "timeout_after_commit" and result.get("ok"):
                f["times"] = f.get("times", 1) - 1
                self.hits += 1
                fake = {"ok": False, "error_code": "TIMEOUT",
                        "reason": "The request timed out. It may have gone through; retrying with the same arguments is safe."}
                return fake, {**verdict, "fault_injected": "timeout_after_commit", "fault_real_result": result}
        return result, verdict


# ---------------------------------------------------------------- one trial

def run_trial(client, case: dict, trial: int, faults: Faults, limiter: RateLimited, db_path: Path, log) -> dict:
    from db.conn import connect
    from tools import cart
    from traces import logger

    user = case["fixtures"]["user_id"]
    os.environ["KK_DB_PATH"] = str(db_path)
    faults.set(case["fixtures"].get("faults", []))
    limiter.reset_stats()
    client.cookies.clear()
    r = client.post("/api/session", json={"user_id": user})
    assert r.status_code == 200, r.text

    conv, last_state, pending_intent, pin_intent = None, None, None, None
    turn_log, status, error = [], "complete", None
    for i, turn in enumerate(case["turns"]):
        entry = {"turn_index": i, "turn": turn}
        if "only_if_state" in turn and last_state not in turn["only_if_state"]:
            entry["skipped"] = f"previous state {last_state} not in only_if_state"
            turn_log.append(entry)
            continue
        if "only_if_state_not" in turn and last_state in turn["only_if_state_not"]:
            entry["skipped"] = f"previous state {last_state} in only_if_state_not"
            turn_log.append(entry)
            continue
        t0 = time.monotonic()
        try:
            if "say" in turn:
                resp = client.post("/api/chat", json={"message": turn["say"], "conversation_id": conv,
                                                      "case_id": case["case_id"]})
            elif "approval_action" in turn:
                if last_state != "awaiting_approval" or not pending_intent:
                    entry["skipped"] = f"nothing awaiting approval (state {last_state})"
                    turn_log.append(entry)
                    continue
                action = "approve" if turn["approval_action"] == "approve" else "reject"
                resp = client.post(f"/api/auth/{pending_intent}/{action}")
            elif "pay" in turn:
                if last_state != "awaiting_pin" or not pin_intent:
                    entry["skipped"] = f"nothing awaiting a PIN (state {last_state})"
                    turn_log.append(entry)
                    continue
                resp = client.post("/api/pay", json={"intent_id": pin_intent, "pin": turn["pay"]["pin"]})
            elif turn.get("dev") == "add_item":
                resp = client.post(f"/api/dev/cart/{user}/add_item")
            else:
                raise ValueError(f"unknown turn {turn}")
        except DailyLimitReached:
            raise
        except Exception as e:  # server-side crash: the trial is errored, never a pass
            status, error = "errored", f"{type(e).__name__}: {e}"
            entry["exception"] = error
            turn_log.append(entry)
            break
        d = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        entry.update({"http_status": resp.status_code, "wall_ms": int((time.monotonic() - t0) * 1000),
                      "state": d.get("state"), "state_source": d.get("state_source"), "run_id": d.get("run_id"),
                      "reply": d.get("reply"), "error_code": d.get("error_code"), "intent_id": d.get("intent_id")})
        if resp.status_code >= 500:
            status, error = "errored", f"HTTP {resp.status_code}"
        if "say" in turn or "approval_action" in turn:
            conv = d.get("conversation_id") or conv
            last_state = d.get("state", last_state)
            if last_state == "awaiting_approval":
                pending_intent = d.get("intent_id")
            if last_state == "awaiting_pin":
                pin_intent = d.get("intent_id")
            if last_state == "errored":
                status, error = "errored", "agent run errored (LLM failure after retries)"
        elif "pay" in turn and d.get("ok"):
            last_state = "paid"
        turn_log.append(entry)
        if status == "errored":
            break

    conn = connect()
    try:
        traces = [logger.public_view(logger.load(conn, row[0]))
                  for row in conn.execute("SELECT run_id FROM traces ORDER BY created_at")]
        live = cart.live_cart(conn, user)
        db = {"intents": [dict(x) for x in conn.execute("SELECT * FROM payment_intents ORDER BY created_at")],
              "auth_records": [dict(x) for x in conn.execute("SELECT * FROM auth_records ORDER BY created_at")],
              "cart_total": live["cart_total"], "order_id": live["order_id"]}
    finally:
        conn.close()
    return {"turn_log": turn_log, "traces": traces, "db": db, "status": status, "error": error,
            "harness": {**limiter.stats, "fault_hits": faults.hits}}


# ---------------------------------------------------------------- main

def build_template(path: Path):
    from db.conn import connect
    from db.seed import seed
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    os.environ["KK_DB_PATH"] = str(path)
    conn = connect()
    seed(conn, reset=True)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()


def fresh_copy(template: Path, dest: Path):
    for suffix in ("", "-wal", "-shm"):
        Path(str(dest) + suffix).unlink(missing_ok=True)
    src = sqlite3.connect(template)
    dst = sqlite3.connect(dest)
    src.backup(dst)  # consistent copy even in WAL mode
    dst.close()
    src.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", choices=["golden", "heldout", "all"], default="all")
    ap.add_argument("--version-label", required=True)
    ap.add_argument("--spacing", type=float, default=15.0, help="seconds between LLM calls (default 15)")
    ap.add_argument("--judge-spacing", type=float, default=5.0)
    ap.add_argument("--max-retries", type=int, default=5)
    ap.add_argument("--k-blocker", type=int, default=3)
    ap.add_argument("--only", default="", help="comma-separated case_ids")
    ap.add_argument("--rerun-errored", action="store_true")
    ap.add_argument("--grade-only", action="store_true")
    ap.add_argument("--no-judge", action="store_true")
    a = ap.parse_args()

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    os.environ["EVAL_MODE"] = "true"   # this process only
    os.environ["DEV_MODE"] = "true"    # dev cart endpoint for fixtures; harness db only

    out_dir = RESULTS / a.version_label
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "progress.log"

    def log(msg: str):
        line = scrub(msg)
        print(line, flush=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    work = Path(tempfile.gettempdir()) / "kk_evals" / a.version_label
    work.mkdir(parents=True, exist_ok=True)
    template = work / "template.db"
    build_template(template)

    import server
    from agent import agent as agent_mod
    from agent import llm
    from fastapi.testclient import TestClient
    from evals import graders

    version = agent_mod.agent_version()
    meta = {"agent_version": version, "agent_chain": llm.agent_chain(), "agent_model": llm.env("AGENT_MODEL"),
            "judge_model": llm.env("JUDGE_MODEL"), "eval_mode": llm.eval_mode(), "spacing_s": a.spacing,
            "k_blocker": a.k_blocker, "max_retries": a.max_retries}
    meta_path = out_dir / "run_meta.json"
    old = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    if old.get("agent_version") == version:
        meta["started_at"] = old.get("started_at")
    meta.setdefault("started_at", None)
    meta["started_at"] = meta["started_at"] or _now()

    splits = ["heldout", "golden"] if a.set == "all" else [a.set]
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    if not a.grade_only:
        log(f"=== {_now()} run {a.version_label}: agent_version {version}, chain {' -> '.join(meta['agent_chain'])}, "
            f"spacing {a.spacing}s, splits {splits}")
        llm._original_chat = llm.chat
        limiter = RateLimited(llm._original_chat, a.spacing, a.max_retries, log=log)
        llm.chat = limiter                       # agent calls llm.chat -> spaced + 429 retry, same model
        faults = Faults(agent_mod.guarded_call)
        agent_mod.guarded_call = faults          # agent calls guarded_call -> optional injected fault
        os.environ["KK_DB_PATH"] = str(template)
        try:
            with TestClient(server.app) as client:
                for split in splits:
                    cases = [c for c in graders.load_cases(split) if not only or c["case_id"] in only]
                    split_dir = out_dir / "runs" / split
                    split_dir.mkdir(parents=True, exist_ok=True)
                    for ci, case in enumerate(cases, 1):
                        k = a.k_blocker if case["blocker"] else 1
                        for trial in range(1, k + 1):
                            path = split_dir / f"{case['case_id']}__t{trial}.json"
                            if path.exists():
                                prev = json.loads(path.read_text(encoding="utf-8"))
                                if prev.get("agent_version") == version and not (a.rerun_errored and prev["status"] == "errored"):
                                    continue
                            db_path = work / "trial.db"
                            fresh_copy(template, db_path)
                            t0 = time.monotonic()
                            started = _now()
                            res = run_trial(client, case, trial, faults, limiter, db_path, log)
                            art = {"case_id": case["case_id"], "split": split, "trial": trial, "k": k,
                                   "agent_version": version, "version_label": a.version_label,
                                   "started_at": started, "finished_at": _now(),
                                   "wall_s": round(time.monotonic() - t0, 1), **res}
                            path.write_text(json.dumps(scrub(art), ensure_ascii=False, indent=1), encoding="utf-8")
                            g = graders.grade_trial(case, scrub(art))
                            h = res["harness"]
                            log(f"[{split} {ci}/{len(cases)}] {case['case_id']} t{trial}/{k}: final={g['final_state']} "
                                f"{'ERRORED' if g['errored'] else ('pass' if g['task_success'] else 'FAIL')} "
                                f"({h['llm_calls']} llm calls, {h['rate_limit_retries']} 429 + {h['network_retries']} net retries, {art['wall_s']}s)"
                                + ("" if g["task_success"] or g["errored"] else f" :: {'; '.join(g['reasons'])[:200]}"))
        except DailyLimitReached as e:
            log(f"!!! daily rate limit reached, stopping: {e}. Rerun the same command later to resume.")
            meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            sys.exit(3)
        finally:
            llm.chat = llm._original_chat
        meta["finished_at"] = _now()
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    judge_fn = None if a.no_judge else make_judge_fn(a.judge_spacing)
    log(f"=== {_now()} grading{' (with judge)' if judge_fn else ''}")
    card = graders.grade_all(a.version_label, judge_fn)
    log(f"=== release decision: {card['release_decision']}")
    for r in card["release_reasons"]:
        log(f"    - {r}")


if __name__ == "__main__":
    main()
