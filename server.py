"""KiranaKart pay agent (mock). Run: uvicorn server:app --reload

browser -> POST /api/chat -> agent.handle_message -> llm + guardrails -> tools -> sqlite
POST /api/auth/{intent_id}/approve|reject -> agent.decide (resumes the paused run)
POST /api/pay -> services.payment_service.execute (no agent involved)
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from agent import agent as agent_mod  # noqa: E402
from agent import llm  # noqa: E402
from agent.agent import FlowError  # noqa: E402
from db.conn import connect, init_schema  # noqa: E402
from db.seed import ensure_seeded, seed  # noqa: E402
from services import payment_service  # noqa: E402
from tools import cart, payments  # noqa: E402
from traces import logger  # noqa: E402

WEB = Path(__file__).resolve().parent / "web"
SESSION_COOKIE = "kk_user"


def dev_mode() -> bool:
    return llm.env_bool("DEV_MODE", False)


@asynccontextmanager
async def lifespan(app: FastAPI):
    c = connect()
    init_schema(c)
    c.close()
    ensure_seeded()
    yield


app = FastAPI(title="KiranaKart Pay Agent (mock)", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.exception_handler(FlowError)
async def _flow_error(request: Request, exc: FlowError):
    return JSONResponse(status_code=exc.status, content={"ok": False, "error_code": exc.code, "reason": exc.reason})


def db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def session_user(request: Request, conn=Depends(db)) -> str:
    uid = request.cookies.get(SESSION_COOKIE)
    if not uid or conn.execute("SELECT 1 FROM users WHERE user_id = ?", (uid,)).fetchone() is None:
        raise FlowError(401, "NO_SESSION", "Pick a user first.")
    return uid


# ---------------------------------------------------------------- models

class SessionIn(BaseModel):
    user_id: str


class ChatIn(BaseModel):
    message: str = Field(max_length=1000)
    conversation_id: str | None = None
    case_id: str | None = None


class PayIn(BaseModel):
    intent_id: str
    pin: Any = None  # validated (and dropped) inside payment_service; Any avoids echoing it in 422 errors


# ---------------------------------------------------------------- pages / config

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(WEB / "index.html")


@app.get("/api/config")
def config():
    return {
        "dev_mode": dev_mode(),
        "eval_mode": llm.eval_mode(),
        "agent_model": llm.env("AGENT_MODEL"),
        "agent_chain": llm.agent_chain(),  # e.g. ["groq:qwen/qwen3.8-27b", "gemini#1:gemini-3.5-flash", ...]
        "agent_version": agent_mod.agent_version(),
        "providers": llm.configured_providers(),  # booleans only
    }


@app.get("/api/users")
def list_users(conn=Depends(db)):
    payments.expire_stale(conn)
    rows = conn.execute("SELECT user_id, name, edge_case FROM users ORDER BY CAST(SUBSTR(user_id, 6) AS INTEGER)").fetchall()
    out = []
    for r in rows:
        live = cart.live_cart(conn, r["user_id"])
        out.append({"user_id": r["user_id"], "name": r["name"], "edge_case": r["edge_case"],
                    "cart_total": live["cart_total"], "order_paid": live["order_paid"]})
    return out


@app.get("/api/users/{user_id}/cart")
def user_cart(user_id: str, conn=Depends(db)):
    """For the phone UI's cart strip (not used by the agent)."""
    live = cart.live_cart(conn, user_id)
    if live is None:
        raise HTTPException(404, "unknown user")
    methods = payments.get_payment_methods(conn, user_id)
    return {**live, "methods": methods["methods"], "default_method_id": methods["default_method_id"]}


@app.post("/api/session")
def set_session(body: SessionIn, conn=Depends(db)):
    row = conn.execute("SELECT user_id, name FROM users WHERE user_id = ?", (body.user_id,)).fetchone()
    if row is None:
        raise FlowError(404, "USER_NOT_FOUND", "Unknown user.")
    resp = JSONResponse({"ok": True, "user_id": row["user_id"], "name": row["name"]})
    resp.set_cookie(SESSION_COOKIE, row["user_id"], httponly=True, samesite="lax")
    return resp


# ---------------------------------------------------------------- agent

@app.post("/api/chat")
def chat(body: ChatIn, user: str = Depends(session_user), conn=Depends(db)):
    return agent_mod.handle_message(conn, user, body.message, body.conversation_id, body.case_id)


@app.post("/api/auth/{intent_id}/approve")
def approve(intent_id: str, user: str = Depends(session_user), conn=Depends(db)):
    return agent_mod.decide(conn, user, intent_id, "approved")


@app.post("/api/auth/{intent_id}/reject")
def reject(intent_id: str, user: str = Depends(session_user), conn=Depends(db)):
    return agent_mod.decide(conn, user, intent_id, "rejected")


# ---------------------------------------------------------------- payment (no agent)

_PAY_STATUS = {"INVALID_PIN": 422, "INTENT_NOT_FOUND": 404, "USER_MISMATCH": 403}


@app.post("/api/pay")
def pay(body: PayIn, user: str = Depends(session_user), conn=Depends(db)):
    result = payment_service.execute(conn, user, body.intent_id, body.pin)
    if result["ok"]:
        return result
    return JSONResponse(status_code=_PAY_STATUS.get(result["error_code"], 409), content=result)


# ---------------------------------------------------------------- traces

@app.get("/api/traces/{run_id}")
def get_trace(run_id: str, conn=Depends(db)):
    payments.expire_stale(conn)
    run = logger.load(conn, run_id)
    if run is None:
        raise HTTPException(404, "unknown run")
    return logger.public_view(run)


# ---------------------------------------------------------------- dev only (DEV_MODE=true)

def require_dev():
    if not dev_mode():
        raise HTTPException(404, "Not Found")


@app.post("/api/dev/cart/{user_id}/add_item", dependencies=[Depends(require_dev)])
def dev_add_item(user_id: str, conn=Depends(db)):
    if cart.live_cart(conn, user_id) is None:
        raise HTTPException(404, "unknown user")
    return cart.dev_add_item(conn, user_id)


@app.post("/api/dev/reset", dependencies=[Depends(require_dev)])
def dev_reset(conn=Depends(db)):
    seed(conn, reset=True)
    return {"ok": True}
