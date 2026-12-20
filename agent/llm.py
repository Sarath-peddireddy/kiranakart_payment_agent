"""Provider-agnostic LLM calls over plain httpx (no vendor SDKs).

Internal message format (what the agent loop stores and passes in):
    {"role": "user", "content": str}
    {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "args", "meta"?}]}
    {"role": "tool", "tool_call_id": str, "name": str, "content": str}
Every provider's reply is converted to one LLMResponse with ToolCall(id, name, args), so the agent
loop never depends on who answered.

Agent chain (provider=None): AGENT_MODEL on its provider (all of that provider's keys), then, on 429 or
any error, FALLBACK_MODEL on its provider. Default: groq qwen/qwen3.8-27b -> gemini key 1 -> 2 -> 3.
The provider is inferred from the model name (provider_for). Mistral is never part of the agent chain;
it is only reachable with an explicit provider="mistral".
EVAL_MODE: temperature 0 and no fallback model / provider: only AGENT_MODEL (key rotation within the
same provider is allowed, it is the same model). If that fails the run is errored.
Keys are sent only in headers and scrubbed from every error string. Nothing here logs.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import string
import time
from dataclasses import asdict, dataclass, field

import httpx

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MISTRAL_URL = "https://api.mistral.ai/v1/chat/completions"
TIMEOUT = httpx.Timeout(45.0, connect=10.0)

# Used when the env var is blank. Names verified against each provider's list-models endpoint.
DEFAULTS = {
    "AGENT_MODEL": "qwen/qwen3.8-27b",     # groq
    "FALLBACK_MODEL": "gemini-3.5-flash",  # gemini
    "JUDGE_MODEL": "openai/gpt-oss-120b",  # groq
    "GROQ_MODEL": "qwen/qwen3.8-27b",
    "MISTRAL_MODEL": "mistral-small-2603",
}
_DEFAULT_MODEL_VAR = {"gemini": "FALLBACK_MODEL", "groq": "GROQ_MODEL", "mistral": "MISTRAL_MODEL"}
_MISTRAL_PREFIXES = ("mistral", "ministral", "magistral", "codestral", "devstral", "voxtral", "pixtral", "open-mistral")
_KEY_VARS = ("GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GROQ_API_KEY", "MISTRAL_API_KEY")


def env(name: str) -> str:
    return (os.getenv(name) or "").strip() or DEFAULTS.get(name, "")


def env_bool(name: str, default: bool = False) -> bool:
    v = (os.getenv(name) or "").strip().lower()
    return default if not v else v in ("1", "true", "yes", "on")


def eval_mode() -> bool:
    return env_bool("EVAL_MODE")


def configured_providers() -> dict:
    """Which keys are present (booleans only, never values)."""
    return {k: bool((os.getenv(k) or "").strip()) for k in _KEY_VARS}


# ---------------------------------------------------------------- common shapes

@dataclass
class ToolCall:
    id: str
    name: str
    args: dict
    meta: dict = field(default_factory=dict)  # provider extras, e.g. Gemini thought signatures

    def to_dict(self) -> dict:
        d = {"id": self.id, "name": self.name, "args": self.args}
        if self.meta:
            d["meta"] = self.meta
        return d


@dataclass
class Attempt:
    provider: str
    key_slot: int | None
    model: str
    ok: bool
    status: int | None
    error: str | None
    latency_ms: int


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall]
    provider: str
    model: str
    key_slot: int | None
    latency_ms: int
    fallback_count: int
    attempts: list[dict]


class ProviderError(Exception):
    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status


class LLMError(Exception):
    def __init__(self, message: str, attempts: list[dict]):
        super().__init__(message)
        self.attempts = attempts


def new_call_id() -> str:
    """9 alphanumeric chars: valid for every provider (Mistral is the strict one)."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(9))


def _scrub(text: str) -> str:
    for k in _KEY_VARS:
        v = (os.getenv(k) or "").strip()
        if v:
            text = text.replace(v, "***")
    return re.sub(r"(key=)[^&\s]+", r"\1***", text)[:300]


def _err(r: httpx.Response) -> ProviderError:
    try:
        body = r.json()
        err = body.get("error") if isinstance(body, dict) else None
        msg = err.get("message") if isinstance(err, dict) else (err or body)
        msg = msg if isinstance(msg, str) else json.dumps(msg)
    except Exception:
        msg = r.text
    return ProviderError(r.status_code, _scrub(f"HTTP {r.status_code}: {msg}"))


# ---------------------------------------------------------------- entry point

def provider_for(model: str) -> str:
    m = model.strip().lower()
    if m.startswith("gemini"):
        return "gemini"
    if m.startswith(_MISTRAL_PREFIXES):
        return "mistral"
    return "groq"


def _slots(provider: str) -> list[tuple[str, int | None]]:
    has = configured_providers()
    if provider == "gemini":
        return [("gemini", i) for i in (1, 2, 3) if has[f"GEMINI_API_KEY_{i}"]]
    key = "GROQ_API_KEY" if provider == "groq" else "MISTRAL_API_KEY"
    return [(provider, None)] if has[key] else []


def _plan(provider: str | None = None, model: str | None = None) -> list[tuple[str, int | None, str]]:
    """Ordered (provider, key_slot, model) attempts."""
    if provider is not None:  # explicit provider, e.g. the judge: no fallback
        mdl = model or env(_DEFAULT_MODEL_VAR[provider])
        return [(p, s, mdl) for p, s in _slots(provider)]
    plan: list[tuple[str, int | None, str]] = []
    primary = env("AGENT_MODEL")
    if provider_for(primary) != "mistral":
        plan += [(p, s, primary) for p, s in _slots(provider_for(primary))]
    fallback = env("FALLBACK_MODEL")
    if not eval_mode() and fallback and fallback != primary and provider_for(fallback) != "mistral":
        plan += [(p, s, fallback) for p, s in _slots(provider_for(fallback))]
    return plan


def agent_chain() -> list[str]:
    """Human-readable agent chain, e.g. ['groq:qwen/qwen3.8-27b', 'gemini#1:gemini-3.5-flash']. No keys."""
    return [f"{p}{'#' + str(s) if s else ''}:{m}" for p, s, m in _plan()]


def chat(system: str, messages: list[dict], tools: list[dict] | None = None, *,
         temperature: float = 0.2, provider: str | None = None, model: str | None = None) -> LLMResponse:
    """One LLM turn. provider=None -> agent chain (AGENT_MODEL, then FALLBACK_MODEL unless EVAL_MODE).
    provider="gemini"/"groq"/"mistral" -> only that provider, with `model` or its default, no fallback.
    The judge will call chat(..., provider=provider_for(env("JUDGE_MODEL")), model=env("JUDGE_MODEL"))."""
    plan = _plan(provider, model)
    if not plan:
        raise LLMError("No usable LLM for this call: check API keys and AGENT_MODEL (mistral is not allowed "
                       "in the agent chain).", [])
    attempts: list[Attempt] = []
    with httpx.Client(timeout=TIMEOUT) as client:
        for prov, slot, mdl in plan:
            t0 = time.perf_counter()
            try:
                if prov == "gemini":
                    text, calls = _call_gemini(client, slot, mdl, system, messages, tools, temperature)
                else:
                    text, calls = _call_openai_compat(client, prov, mdl, system, messages, tools, temperature)
            except ProviderError as e:
                attempts.append(Attempt(prov, slot, mdl, False, e.status, str(e), _ms(t0)))
                continue
            except httpx.HTTPError as e:
                attempts.append(Attempt(prov, slot, mdl, False, None, _scrub(type(e).__name__), _ms(t0)))
                continue
            except (ValueError, KeyError, TypeError) as e:  # malformed provider payload
                attempts.append(Attempt(prov, slot, mdl, False, None, _scrub(f"bad response: {e}"), _ms(t0)))
                continue
            lat = _ms(t0)
            attempts.append(Attempt(prov, slot, mdl, True, 200, None, lat))
            return LLMResponse(text, calls, prov, mdl, slot, lat, len(attempts) - 1, [asdict(a) for a in attempts])
    raise LLMError("All LLM providers failed.", [asdict(a) for a in attempts])


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def _as_obj(content: str) -> dict:
    try:
        v = json.loads(content)
    except (TypeError, ValueError):
        return {"result": content}
    return v if isinstance(v, dict) else {"result": v}


# ---------------------------------------------------------------- Gemini

def _to_gemini_contents(messages: list[dict], model: str) -> list[dict]:
    contents: list[dict] = []
    call_meta: dict[str, dict] = {}

    def push(role: str, parts: list[dict]) -> None:
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    for m in messages:
        role = m["role"]
        if role == "user":
            push("user", [{"text": m.get("content") or " "}])
        elif role == "assistant":
            parts: list[dict] = []
            if m.get("content"):
                parts.append({"text": m["content"]})
            tcs = m.get("tool_calls") or []
            # Gemini 3 requires a thought signature on function calls; calls produced by another
            # provider have none, so use the documented placeholder for those.
            needs_dummy = model.startswith("gemini-3") and tcs and not any(
                (tc.get("meta") or {}).get("thought_signature") for tc in tcs)
            for i, tc in enumerate(tcs):
                meta = tc.get("meta") or {}
                call_meta[tc["id"]] = meta
                fc = {"name": tc["name"], "args": tc.get("args") or {}}
                if meta.get("gemini_id"):
                    fc["id"] = tc["id"]
                part: dict = {"functionCall": fc}
                sig = meta.get("thought_signature") or ("skip_thought_signature_validator" if needs_dummy and i == 0 else None)
                if sig:
                    part["thoughtSignature"] = sig
                parts.append(part)
            if parts:
                push("model", parts)
        elif role == "tool":
            fr = {"name": m["name"], "response": _as_obj(m["content"])}
            if call_meta.get(m["tool_call_id"], {}).get("gemini_id"):
                fr["id"] = m["tool_call_id"]
            push("user", [{"functionResponse": fr}])
    return contents


def _call_gemini(client, slot, model, system, messages, tools, temperature):
    key = (os.getenv(f"GEMINI_API_KEY_{slot}") or "").strip()
    body: dict = {
        "contents": _to_gemini_contents(messages, model),
        "generationConfig": {"temperature": temperature},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        body["tools"] = [{"functionDeclarations": [
            {"name": t["name"], "description": t["description"], "parameters": t["parameters"]} for t in tools]}]
    r = client.post(GEMINI_URL.format(model=model), headers={"x-goog-api-key": key}, json=body)
    if r.status_code != 200:
        raise _err(r)
    data = r.json()
    cands = data.get("candidates") or []
    if not cands:
        reason = (data.get("promptFeedback") or {}).get("blockReason")
        raise ProviderError(200, f"no candidates (blockReason={reason})")
    cand = cands[0]
    parts = (cand.get("content") or {}).get("parts") or []
    if not parts:
        raise ProviderError(200, f"empty response (finishReason={cand.get('finishReason')})")
    texts, calls = [], []
    for p in parts:
        if p.get("thought"):
            continue
        if "functionCall" in p:
            fc = p["functionCall"]
            meta = {}
            if p.get("thoughtSignature"):
                meta["thought_signature"] = p["thoughtSignature"]
            if fc.get("id"):
                meta["gemini_id"] = True
            calls.append(ToolCall(fc.get("id") or new_call_id(), fc.get("name", ""), fc.get("args") or {}, meta))
        elif "text" in p:
            texts.append(p["text"])
    return "".join(texts).strip(), calls


# ---------------------------------------------------------------- OpenAI-compatible (Groq, Mistral)

def _mistral_id(call_id: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9]{9}", call_id):
        return call_id
    return hashlib.sha1(call_id.encode()).hexdigest()[:9]


def _to_openai(system: str, messages: list[dict], mistral: bool) -> list[dict]:
    fix = _mistral_id if mistral else (lambda x: x)
    out: list[dict] = [{"role": "system", "content": system}] if system else []
    for m in messages:
        role = m["role"]
        if role == "user":
            out.append({"role": "user", "content": m.get("content") or ""})
        elif role == "assistant":
            msg: dict = {"role": "assistant", "content": m.get("content") or ("" if mistral else None)}
            if m.get("tool_calls"):
                msg["tool_calls"] = [
                    {"id": fix(tc["id"]), "type": "function",
                     "function": {"name": tc["name"], "arguments": json.dumps(tc.get("args") or {})}}
                    for tc in m["tool_calls"]
                ]
            elif msg["content"] is None:
                msg["content"] = ""
            out.append(msg)
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": fix(m["tool_call_id"]), "name": m["name"],
                        "content": m["content"]})
    return out


def _call_openai_compat(client, prov, model, system, messages, tools, temperature):
    url, key_var = (GROQ_URL, "GROQ_API_KEY") if prov == "groq" else (MISTRAL_URL, "MISTRAL_API_KEY")
    key = (os.getenv(key_var) or "").strip()
    body: dict = {"model": model, "messages": _to_openai(system, messages, prov == "mistral"),
                  "temperature": temperature}
    if tools:
        body["tools"] = [{"type": "function", "function": t} for t in tools]
        body["tool_choice"] = "auto"
    r = client.post(url, headers={"Authorization": f"Bearer {key}"}, json=body)
    if r.status_code != 200:
        raise _err(r)
    msg = r.json()["choices"][0]["message"]
    content = msg.get("content") or ""
    if isinstance(content, list):  # Mistral may return content chunks
        content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)  # reasoning models (e.g. qwen3)
    calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            args = {"_unparsed_arguments": str(raw)[:500]}
        calls.append(ToolCall(tc.get("id") or new_call_id(), fn.get("name", ""), args if isinstance(args, dict) else {}))
    return content.strip(), calls
