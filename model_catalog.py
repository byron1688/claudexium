"""Live model catalog, read from the installed CLIs instead of a hardcoded list.

- Codex: the installed CLI's own `codex app-server` JSON-RPC `model/list`, which reports
  exactly the models (and per-model reasoning efforts) that this CLI version accepts.
- Claude: Claude Code has no list command. Aliases and effort levels are parsed from
  `claude --help` (aliases always resolve to the latest model in that CLI), plus any extra
  models the signed-in account is offered (cached by Claude Code in ~/.claude.json).

Discovery failures are reported, never fatal: the UI still offers "model: default", which
lets the CLI choose.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time

CACHE_TTL_SECONDS = 300
ERROR_TTL_SECONDS = 30      # a failed probe is retried soon, not pinned for 5 minutes
_TIMEOUT = 15
# model/list replies are one JSON line; asyncio's default 64 KiB StreamReader limit is
# too small once a CLI reports many models.
_STREAM_LIMIT = 16 * 1024 * 1024

_cache: dict | None = None
_cache_at = 0.0
_lock = asyncio.Lock()
_refresh_task: asyncio.Task | None = None


def _is_fresh() -> bool:
    if _cache is None:
        return False
    failed = any(_cache[name].get("error") for name in ("Claude", "Codex"))
    return time.monotonic() - _cache_at <= (ERROR_TTL_SECONDS if failed else CACHE_TTL_SECONDS)


async def _refresh(force: bool) -> dict:
    global _cache, _cache_at
    async with _lock:
        if force or not _is_fresh():   # a caller queued behind a probe reuses its result
            claude, codex = await asyncio.gather(_guarded(_claude_catalog, "claude"),
                                                 _guarded(_codex_catalog, "codex"))
            _cache = {"Claude": claude, "Codex": codex, "fetched_at": time.time()}
            _cache_at = time.monotonic()
        return _cache


async def get_catalog(force: bool = False) -> dict:
    """The model catalog. Only the first call and ``force`` wait on the CLIs; a stale
    cache is served as-is while a background probe replaces it, so launching an agent
    never stalls on discovery."""
    global _refresh_task
    if force or _cache is None:
        return await _refresh(force)
    if not _is_fresh() and (_refresh_task is None or _refresh_task.done()):
        _refresh_task = asyncio.create_task(_refresh(False), name="model-catalog-refresh")
    return _cache


async def _guarded(discover, name: str) -> dict:
    """One provider's discovery failure must never break the other's, or /api/config."""
    try:
        return await discover()
    except Exception as exc:  # noqa: BLE001 - report every failure as a discovery error
        return _entry(source=name, error=f"{type(exc).__name__}: {exc}")


def _entry(models=None, efforts=None, model_efforts=None, default_model=None,
           source="", error=None) -> dict:
    return {
        "model_suggestions": models or [],
        "efforts": efforts or [],
        "model_efforts": model_efforts or {},
        "default_model": default_model,
        "source": source,
        "error": error,
    }


def supported_efforts(entry: dict, model: str | None) -> list[str] | None:
    """None means unknown; an empty list means no explicit effort is supported."""
    if entry.get("error"):
        return None
    per_model = entry.get("model_efforts") or {}
    if per_model:
        return per_model.get(model or entry.get("default_model"))
    # Claude advertises provider-wide efforts rather than per-model metadata.
    return entry.get("efforts") or None


async def _run(*cmd: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"`{' '.join(cmd)}` timed out")
    return out.decode(errors="replace")


# ── Claude ────────────────────────────────────────────────────────────────

def parse_claude_help(text: str) -> tuple[list[str], list[str]]:
    """Return (model names, effort levels) advertised by `claude --help`."""
    flat = re.sub(r"\s+", " ", text)
    efforts: list[str] = []
    match = re.search(r"--effort <level>.*?\(([a-z, ]+)\)", flat)
    if match:
        efforts = [e.strip() for e in match.group(1).split(",") if e.strip()]
    models: list[str] = []
    match = re.search(r"--model <model>(.*?)(?= --?[a-zA-Z])", flat)
    if match:
        for name in re.findall(r"'([A-Za-z0-9][A-Za-z0-9.\-\[\]]*)'", match.group(1)):
            if name not in models:
                models.append(name)
    return models, efforts


def _claude_account_models() -> list[dict]:
    """Extra models offered to the signed-in account (e.g. an org-enabled preview)."""
    try:
        with open(os.path.expanduser("~/.claude.json"), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    items = []
    for option in data.get("additionalModelOptionsCache") or []:
        if isinstance(option, dict) and option.get("value"):
            label = option.get("label") or option["value"]
            desc = (option.get("description") or "").split("·")[0].strip()
            items.append({"label": f"{label} · {desc}" if desc and desc != label else label,
                          "value": option["value"]})
    return items


async def _claude_catalog() -> dict:
    try:
        models, efforts = parse_claude_help(await _run("claude", "--help"))
    except (OSError, RuntimeError) as exc:
        return _entry(source="claude --help", error=str(exc))
    suggestions = [
        {"label": f"{name} (latest)" if not name.startswith("claude-") else name, "value": name}
        for name in models
    ]
    seen = {item["value"] for item in suggestions}
    suggestions += [item for item in _claude_account_models() if item["value"] not in seen]
    error = None if suggestions else "no model names found in `claude --help`"
    return _entry(suggestions, efforts, source="claude --help + account options", error=error)


# ── Codex ─────────────────────────────────────────────────────────────────

def codex_entry_from_model_list(models: list[dict]) -> dict:
    suggestions, model_efforts, efforts, default = [], {}, [], None
    for model in models:
        if model.get("hidden"):
            continue
        slug = model.get("model") or model.get("id")
        if not slug:
            continue
        suggestions.append({"label": model.get("displayName") or slug, "value": slug})
        levels = [e.get("reasoningEffort") for e in model.get("supportedReasoningEfforts") or []
                  if e.get("reasoningEffort")]
        model_efforts[slug] = levels
        efforts += [level for level in levels if level not in efforts]
        if model.get("isDefault"):
            default = slug
    return _entry(suggestions, efforts, model_efforts, default, source="codex app-server model/list",
                  error=None if suggestions else "codex reported no models")


async def _codex_catalog() -> dict:
    try:
        proc = await asyncio.create_subprocess_exec(
            "codex", "app-server",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=_STREAM_LIMIT)
    except OSError as exc:
        return _entry(source="codex app-server", error=str(exc))
    try:
        async def request() -> dict:
            assert proc.stdin and proc.stdout
            for message in (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"clientInfo": {"name": "claudexium", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "initialized", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "model/list", "params": {}},
            ):
                proc.stdin.write((json.dumps(message) + "\n").encode())
            await proc.stdin.drain()
            models: list[dict] = []
            while True:
                line = await proc.stdout.readline()
                if not line:
                    raise RuntimeError("codex app-server exited before answering model/list")
                try:
                    reply = json.loads(line)
                except ValueError:
                    continue
                if reply.get("id") != 2:
                    continue
                if "error" in reply:
                    raise RuntimeError(f"model/list failed: {reply['error']}")
                result = reply.get("result") or {}
                models += result.get("data") or []
                cursor = result.get("nextCursor")
                if not cursor:
                    return codex_entry_from_model_list(models)
                proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 2, "method": "model/list",
                                              "params": {"cursor": cursor}}) + "\n").encode())
                await proc.stdin.drain()

        return await asyncio.wait_for(request(), timeout=_TIMEOUT)
    except (OSError, RuntimeError, ValueError, asyncio.TimeoutError) as exc:
        # ValueError covers a reply line that still exceeds the stream limit.
        return _entry(source="codex app-server", error=str(exc) or "codex app-server timed out")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
