"""Local FastAPI control plane for the Claude/Codex orchestrator."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

import model_catalog
import orchestrator
from orchestrator import AGENT_NAMES, ROLE_NAMES, TaskManager


HERE = os.path.dirname(__file__)
manager = TaskManager()


async def _catalog_efforts(agent_name: str, model: str | None) -> list[str] | None:
    catalog = await model_catalog.get_catalog()
    return model_catalog.supported_efforts(catalog.get(agent_name, {}), model)


orchestrator.EFFORT_RESOLVER = _catalog_efforts

_CLI_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
_CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
_LOOPBACK_NAMES = {"localhost", ""}
_STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}


def _is_loopback_host(hostname: str | None) -> bool:
    """True for localhost / 127.0.0.0/8 / ::1 — the only hosts this tool serves."""
    if hostname is None:
        return False
    host = hostname.strip().strip("[]").lower()
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Defense in depth: refuse to start if configured to bind a non-loopback address
    # (this dashboard drives agents with repo write access and must stay local).
    bind_host = os.environ.get("ACD_BIND_HOST", "127.0.0.1")
    if not _is_loopback_host(bind_host) and os.environ.get("ACD_ALLOW_NONLOCAL") != "1":
        raise RuntimeError(
            f"Refusing to start bound to non-loopback host {bind_host!r}. "
            "This control plane is localhost-only; set ACD_ALLOW_NONLOCAL=1 to override "
            "(not recommended — it exposes agent control to your network)."
        )
    await manager.resume_pending()
    yield
    await manager.shutdown()


app = FastAPI(title="Agentic Control Dashboard", lifespan=lifespan)


@app.middleware("http")
async def guard_local_only(request, call_next):
    # Host is supplied by the client and is not proof that the peer is local. Check
    # the actual socket peer as well, so a server accidentally launched on 0.0.0.0
    # cannot be controlled remotely with a forged `Host: 127.0.0.1` header.
    client_host = request.client.host if request.client else None
    if not _is_loopback_host(client_host):
        return JSONResponse({"detail": "Remote clients are not allowed"}, status_code=403)
    # Trusted-Host check: the Host header must be loopback. This blocks DNS-rebinding
    # (a malicious page pointing an attacker domain at 127.0.0.1) and requests that
    # arrive because the server was accidentally bound to a routable interface.
    if not _is_loopback_host(request.url.hostname):
        return JSONResponse({"detail": "Host not allowed (localhost-only)"}, status_code=421)
    # CSRF: for state-changing requests, any Origin/Referer present must also be
    # loopback. A cross-site page's fetch carries its own (non-loopback) Origin and
    # is refused; same-origin dashboard requests pass.
    if request.method in _STATE_CHANGING:
        for header in ("origin", "referer"):
            value = request.headers.get(header)
            if value and not _is_loopback_host(urlparse(value).hostname):
                return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def local_headers(request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = _CSP
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


class CreateTask(BaseModel):
    repo_path: str = Field(min_length=1, max_length=4096)
    instruction: str = Field(min_length=1, max_length=20_000)
    initial_context: str = Field(default="", max_length=100_000)
    primary_agent: Literal["Claude", "Codex"] = "Claude"
    reviewer_agent: Literal["Claude", "Codex"] = "Codex"
    auto_mode: bool = False
    max_rounds: int = Field(default=12, ge=1, le=200)
    skip_design: bool = False
    allow_build_commands: bool = False

    @field_validator("reviewer_agent")
    @classmethod
    def distinct_roles(cls, value: str, info):
        primary = info.data.get("primary_agent")
        if primary and primary == value:
            raise ValueError("builder and reviewer must be different")
        return value


class Action(BaseModel):
    type: str = Field(min_length=1, max_length=32)
    target: str | None = Field(default=None, max_length=64)
    text: str | None = Field(default=None, max_length=50_000)
    role: str | None = Field(default=None, max_length=32)


@app.get("/")
async def index():
    return FileResponse(os.path.join(HERE, "static", "index.html"))


@app.get("/api/config")
async def get_config(refresh: bool = False):
    # Models come live from the installed CLIs (cached briefly); ?refresh=1 re-probes.
    config = dict(await model_catalog.get_catalog(force=refresh))
    config["load_errors"] = manager.load_errors
    return config


@app.get("/api/tasks")
async def list_tasks():
    return manager.list()


@app.post("/api/tasks")
async def create_task(body: CreateTask):
    repo_path = os.path.realpath(os.path.expanduser(body.repo_path))
    if not os.path.isdir(repo_path):
        raise HTTPException(400, f"repo_path not found: {body.repo_path}")
    try:
        task = await manager.create(
            repo_path,
            body.instruction,
            initial_context=body.initial_context,
            primary_agent=body.primary_agent,
            reviewer_agent=body.reviewer_agent,
            auto_mode=body.auto_mode,
            max_rounds=body.max_rounds,
            skip_design=body.skip_design,
            allow_build_commands=body.allow_build_commands,
        )
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc
    return task.state()


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str):
    task = manager.get(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    return task.state()


@app.get("/api/tasks/{task_id}/events")
async def events(task_id: str):
    task = manager.get(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    queue = task.subscribe()

    async def generate():
        try:
            yield _sse({"type": "state", "state": task.state()})
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield _sse(event)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            task.unsubscribe(queue)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/tasks/{task_id}/action")
async def action(task_id: str, body: Action):
    task = manager.get(task_id)
    if not task:
        raise HTTPException(404, "task not found")

    action_type = body.type
    target = body.target
    action_text = body.text
    if action_type == "message" and body.text:
        command = _parse_slash_command(body.text)
        if command:
            action_type, target = command
            action_text = None

    if action_type == "message" and body.text:
        target, extra = _parse_mention(body.text)
        if target:
            if task.in_design_gate:
                raise HTTPException(409, "Approve or reject the design before directing an agent.")
            _require_runnable(task, extra, body.role)
            if not manager.start_once(
                task_id,
                agent_name=target,
                role=body.role,
                extra=extra,
                user_message=body.text,
            ):
                raise HTTPException(409, "task is already running")
        else:
            task.add_user_message(body.text)
        return {"ok": True, "routed_to": target}

    if action_type == "run":
        if task.in_design_gate:
            raise HTTPException(409, "Approve or reject the design before running the build loop.")
        if target and target not in AGENT_NAMES:
            raise HTTPException(400, "unknown agent")
        if body.role and body.role not in ROLE_NAMES:
            raise HTTPException(400, "unknown role")
        _require_runnable(task, action_text, body.role)
        if not manager.start_once(
            task_id, agent_name=target, role=body.role, extra=action_text
        ):
            raise HTTPException(409, "task is already running")
        return {"ok": True, "running": target or "auto-select", "role": body.role or task.next_role}

    if action_type in ("auto", "resume"):
        if task.in_design_gate:
            raise HTTPException(409, "Approve or reject the design before starting auto mode.")
        if task.auto_block_reason:
            raise HTTPException(409, task.auto_block_reason)
        if not manager.start_auto(task_id):
            raise HTTPException(409, "unable to start auto mode")
        return {"ok": True, "auto_mode": True}

    if action_type == "design":
        if target and target not in AGENT_NAMES:
            raise HTTPException(400, "unknown agent")
        if not manager.start_design(task_id, agent_name=target, extra=action_text):
            raise HTTPException(409, "cannot start a design pass right now")
        return {"ok": True, "designing": target or task.primary_agent}

    if action_type == "approve-design":
        ok, detail = await task.approve_design()
        if not ok:
            raise HTTPException(409, detail)
        # If the task was created unattended, start the loop now that it's approved.
        if task.auto_mode:
            manager.start_auto(task_id)
        return {"ok": True, "detail": detail, "phase": task.phase}

    if action_type == "reject-design":
        ok, detail = task.reject_design(action_text or "")
        if not ok:
            raise HTTPException(409, detail)
        return {"ok": True, "detail": detail, "phase": task.phase}

    if action_type == "refine-design":
        # One step for the design conversation: leave the approval gate and resume the
        # design session with just the human's answer (cheap — no re-scan, no re-send).
        ok, detail = task.reject_design(action_text or "")
        if not ok:
            raise HTTPException(409, detail)
        if not manager.start_design(task_id, extra=action_text or "", resume=True):
            raise HTTPException(409, "cannot start a design pass right now")
        return {"ok": True, "refining": True}

    if action_type == "pause":
        await manager.pause(task_id, cancel_current=False)
        return {"ok": True, "auto_mode": False}

    if action_type == "cancel":
        await manager.pause(task_id, cancel_current=True)
        return {"ok": True, "cancelled": True}

    if action_type == "revert":
        ok, detail = await task.revert_last()
        if not ok:
            raise HTTPException(409, detail)
        return {"ok": True, "detail": detail}

    if action_type == "model":
        if target not in AGENT_NAMES:
            raise HTTPException(400, "unknown agent")
        if not _valid_cli_value(action_text):
            raise HTTPException(400, "invalid model name")
        catalog = await model_catalog.get_catalog()
        task.set_model(target, action_text, supported_efforts=model_catalog.supported_efforts(
            catalog.get(target, {}), action_text))
        return {"ok": True, "models": task.models, "efforts": task.efforts}

    if action_type == "effort":
        if target not in AGENT_NAMES:
            raise HTTPException(400, "unknown agent")
        if not _valid_cli_value(action_text):
            raise HTTPException(400, "invalid effort")
        catalog = await model_catalog.get_catalog()
        supported = model_catalog.supported_efforts(catalog.get(target, {}), task.models[target])
        if action_text and supported is not None and action_text not in supported:
            raise HTTPException(400, "effort is not supported by the selected model")
        task.set_effort(target, action_text)
        return {"ok": True, "efforts": task.efforts}

    if action_type == "roles":
        try:
            task.set_roles(action_text or "", target or "")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "primary_agent": task.primary_agent, "reviewer_agent": task.reviewer_agent}

    if action_type == "retry-provider":
        if target not in AGENT_NAMES:
            raise HTTPException(400, "unknown agent")
        task.provider_states[target].update({
            "status": "available", "retry_at": None, "error": None,
        })
        task._save()
        task._emit_state()
        task.wake()   # an Auto Run waiting on quota re-checks providers immediately
        return {"ok": True}

    if action_type == "set-risk":
        ok, detail = task.set_task_risk(target or "", action_text or "")
        if not ok:
            raise HTTPException(400, detail)
        return {"ok": True, "detail": detail}

    if action_type == "skip-task":
        ok, detail = await task.skip_task_node(target or "")
        if not ok:
            raise HTTPException(409, detail)
        return {"ok": True, "detail": detail}

    if action_type == "force-advance":
        ok, detail = await task.force_advance_node()
        if not ok:
            raise HTTPException(409, detail)
        return {"ok": True, "detail": detail}

    if action_type == "set-build-commands":
        task.set_build_commands(action_text == "true")
        return {"ok": True, "allow_build_commands": task.allow_build_commands}

    if action_type == "set-max-rounds":
        ok, detail = task.set_max_rounds(action_text or "")
        if not ok:
            raise HTTPException(400, detail)
        return {"ok": True, "max_rounds": task.max_rounds}

    if action_type == "reactivate-task":
        ok, detail = await task.reactivate_node(target or "")
        if not ok:
            raise HTTPException(409, detail)
        return {"ok": True, "detail": detail}

    raise HTTPException(400, f"unknown action: {action_type}")


def _require_runnable(task, text: str | None, role: str | None) -> None:
    """409 when nothing can run. A request with text is exempt: it starts a follow-up."""
    reason = task.auto_block_reason
    if reason and not ((text or "").strip() and role in (None, "builder")):
        raise HTTPException(409, f"{reason} To request new work, send `@Claude <request>` or `@Codex <request>`.")


def _valid_cli_value(value: str | None) -> bool:
    """Model/effort names go straight onto a CLI command line; keep them to plain tokens
    so a value can never be read as an option (leading `-`) or carry whitespace."""
    return not value or bool(_CLI_VALUE_RE.fullmatch(value))


def _parse_slash_command(text: str) -> tuple[str, str | None] | None:
    commands = {
        "/auto": ("auto", None),
        "/pause": ("pause", None),
        "/cancel": ("cancel", None),
        "/revert": ("revert", None),
        "/claude": ("run", "Claude"),
        "/codex": ("run", "Codex"),
        "/design": ("design", None),
        "/approve": ("approve-design", None),
        "/reject": ("reject-design", None),
    }
    return commands.get(text.strip().lower())


def _parse_mention(text: str) -> tuple[str | None, str | None]:
    stripped = text.strip()
    for name in AGENT_NAMES:
        tag = "@" + name
        if stripped.lower() == tag.lower() or stripped.lower().startswith(tag.lower() + " "):
            return name, stripped[len(tag):].strip() or None
    return None, text


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
