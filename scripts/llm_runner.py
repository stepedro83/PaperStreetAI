#!/usr/bin/env python3
"""Pluggable LLM runner adapter for PaperStreetAI.

Allows cron jobs, event-watcher, Telegram, custom import/weave, and the dashboard
to invoke whichever backend the user prefers via environment variables or
`llm_routing.json`:
  LLM_RUNNER = agy | claude | codex | ollama | openai-compat | local | auto | cloud | cloud_first
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

_STRIP_SECRET_ENV_KEYS = (
    "HA_TOKEN",
    "MOBILE_API_TOKEN",
    "TELEGRAM_BOT_TOKEN",
    "TG_API_HASH",
    "TG_API_ID",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "SEND_CONFIRM_SECRET",
    "GEMINI_API_KEY",
    "SIP_PASSWORD",
    "RADARR_API_KEY",
    "SONARR_API_KEY",
    "LIDARR_API_KEY",
)


def _load_local_cfg() -> dict:
    try:
        from paperstreet import local_llm_ctl
        return local_llm_ctl.load_routing()
    except Exception:
        return {}


def _resolve_local_base_url(cfg: dict) -> str:
    addr = str(cfg.get("llm_server_address") or os.environ.get("LLM_SERVER_ADDRESS") or "").strip().rstrip("/")
    port = int(cfg.get("llm_server_port") or os.environ.get("LLM_SERVER_PORT") or 8080)
    if addr:
        if addr.startswith("http://") or addr.startswith("https://"):
            return addr if addr.endswith("/v1") else f"{addr}/v1"
        if ":" in addr and not addr.startswith("["):
            return f"http://{addr}/v1"
        return f"http://{addr}:{port}/v1"
    return (os.environ.get("OPENAI_BASE_URL") or "http://127.0.0.1:11434/v1").rstrip("/")


def _prepare_env(env: dict | None, strip_secrets: bool) -> dict[str, str]:
    eff = dict(env) if env is not None else os.environ.copy()
    if strip_secrets:
        for k in _STRIP_SECRET_ENV_KEYS:
            eff.pop(k, None)
    home_bin = os.path.expanduser("~/.local/bin")
    eff["PATH"] = f"{home_bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:{eff.get('PATH', '')}"
    return eff


def run_llm(
    prompt: str,
    *,
    runner: str | None = None,
    role: str | None = None,
    model: str | None = None,
    system: str | None = None,
    timeout: int = 180,
    conversation_id: str | None = None,
    temperature: float = 0.2,
    cwd: str | None = None,
    env: dict | None = None,
    strip_secrets: bool = False,
    effort: str | None = None,
) -> dict:
    """Execute a prompt against the configured LLM backend.

    Returns dict: {"ok": bool, "text": str, "conversation_id": str | None, "runner": str, "error": str | None}
    """
    cfg = _load_local_cfg()
    backend = (runner or "").strip().lower()
    if not backend and role in ("agents", "backfill"):
        backend = str(cfg.get(f"{role}_mode") or "").strip().lower()
    if not backend:
        backend = (os.environ.get("LLM_RUNNER") or "agy").strip().lower()
    if backend == "cloud":
        backend = "agy"
    elif backend == "strata":
        backend = "local"

    chosen_model = (model or os.environ.get("LLM_MODEL") or "").strip()
    local_model = chosen_model or str(cfg.get("local_model") or os.environ.get("OLLAMA_MODEL") or "local-model")
    cloud_model = chosen_model or str(cfg.get("cloud_model") or "")
    full_prompt = f"{system.strip()}\n\n{prompt}" if system and system.strip() else prompt
    eff_env = _prepare_env(env, strip_secrets=strip_secrets)

    if backend in ("local", "auto", "cloud_first"):
        if backend == "cloud_first":
            cloud_res = _run_agy(full_prompt, cloud_model, conversation_id, timeout, cwd=cwd, env=eff_env, effort=effort)
            if cloud_res["ok"]:
                return cloud_res
        base_url = _resolve_local_base_url(cfg)
        api_key = (
            os.environ.get("LLM_SERVER_API_KEY", "").strip()
            or os.environ.get("OPENAI_API_KEY", "").strip()
            or "local"
        )
        local_res = _run_openai_compat(
            prompt,
            backend="local",
            model=local_model,
            timeout=timeout,
            base_url=base_url,
            api_key=api_key,
            system=system,
            temperature=temperature,
        )
        if local_res["ok"] or backend == "local":
            return local_res
        if backend == "auto":
            return _run_agy(full_prompt, cloud_model, conversation_id, timeout, cwd=cwd, env=eff_env, effort=effort)
        return local_res

    if backend in ("ollama", "openai-compat"):
        return _run_openai_compat(
            prompt,
            backend=backend,
            model=chosen_model or os.environ.get("OLLAMA_MODEL") or "llama3.2",
            timeout=timeout,
            system=system,
            temperature=temperature,
        )
    if backend == "agy":
        return _run_agy(full_prompt, chosen_model, conversation_id, timeout, cwd=cwd, env=eff_env, effort=effort)
    if backend == "claude":
        return _run_claude(full_prompt, chosen_model, conversation_id, timeout, cwd=cwd, env=eff_env)
    if backend == "codex":
        cmd = ["codex", "exec"]
        if chosen_model:
            cmd += ["-m", chosen_model]
        return _exec_subprocess(cmd, full_prompt, timeout, backend, cwd=cwd, env=eff_env)

    return {
        "ok": False,
        "text": "",
        "conversation_id": None,
        "runner": backend,
        "error": f"Unsupported LLM_RUNNER '{backend}'. Use: agy | claude | codex | ollama | openai-compat | local | auto | cloud_first",
    }


def _run_openai_compat(
    prompt: str,
    backend: str,
    model: str,
    timeout: int,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    system: str | None = None,
    temperature: float = 0.2,
) -> dict:
    url_base = (base_url or os.environ.get("OPENAI_BASE_URL") or "http://127.0.0.1:11434/v1").rstrip("/")
    key = (api_key if api_key is not None else (os.environ.get("OPENAI_API_KEY") or "ollama")).strip()
    url = f"{url_base}/chat/completions"
    messages = []
    if system and system.strip():
        messages.append({"role": "system", "content": system.strip()})
    messages.append({"role": "user", "content": prompt})
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"]
        return {"ok": True, "text": text, "conversation_id": None, "runner": backend, "error": None}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "text": "", "conversation_id": None, "runner": backend, "error": f"HTTP {exc.code}: {exc.reason}"}
    except Exception as exc:
        return {"ok": False, "text": "", "conversation_id": None, "runner": backend, "error": str(exc)}


def _parse_json_output(raw: str) -> dict | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    for candidate in (raw, raw.splitlines()[-1].strip()):
        if candidate.startswith("{") and candidate.endswith("}"):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    return None


def _run_agy(
    prompt: str,
    model: str,
    conversation_id: str | None,
    timeout: int,
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    effort: str | None = None,
    _retried: bool = False,
) -> dict:
    agy_bin = os.environ.get("AGY_BIN", os.path.expanduser("~/.local/bin/agy"))
    cmd = [
        agy_bin,
        "--mode", "auto",
        "--dangerously-skip-permissions",
        "--settings", json.dumps({"permissions": {"allow": ["mcp(*)"]}}),
        "--output-format", "json",
        "--print-timeout", f"{max(30, int(timeout) - 20)}s",
    ]
    if conversation_id:
        cmd += ["--conversation", conversation_id]
    if model:
        cmd += ["--model", model]
        if effort and not model.endswith(("-low", "-medium", "-high", "-xhigh")):
            cmd += ["--effort", effort]
    elif effort:
        cmd += ["--effort", effort]
    cmd += ["--print", prompt]

    res = _exec_subprocess(cmd, None, timeout, "agy", cwd=cwd, env=env)
    parsed = _parse_json_output(res["text"])
    if parsed:
        err_msg = str(parsed.get("error") or "")
        if (
            conversation_id
            and not _retried
            and parsed.get("status") == "ERROR"
            and "not found" in err_msg.lower()
            and "conversation" in err_msg.lower()
        ):
            return _run_agy(prompt, model, None, timeout, cwd=cwd, env=env, effort=effort, _retried=True)
        new_cid = (
            parsed.get("conversation_id")
            or parsed.get("conversationId")
            or parsed.get("session_id")
            or conversation_id
        )
        txt = (
            parsed.get("result")
            or parsed.get("response")
            or parsed.get("text")
            or parsed.get("content")
            or ""
        )
        res["text"] = str(txt).strip()
        res["conversation_id"] = new_cid
        if err_msg and not res["text"]:
            res["error"] = err_msg
            res["ok"] = False
    return res


def _run_claude(
    prompt: str,
    model: str,
    conversation_id: str | None,
    timeout: int,
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    _retried: bool = False,
) -> dict:
    claude_bin = os.environ.get("CLAUDE_BIN", "claude")
    cmd = [claude_bin, "-p", "--output-format", "json", "--dangerously-skip-permissions"]
    if model:
        cmd += ["--model", model]
    if conversation_id:
        cmd += ["--resume", conversation_id]
    res = _exec_subprocess(cmd, prompt, timeout, "claude", cwd=cwd, env=env)
    if not res["ok"] and conversation_id and not _retried:
        err_low = (res.get("error") or "").lower()
        if "no conversation" in err_low or "not found" in err_low or "session" in err_low:
            return _run_claude(prompt, model, None, timeout, cwd=cwd, env=env, _retried=True)
    parsed = _parse_json_output(res["text"])
    if parsed:
        new_cid = parsed.get("session_id") or parsed.get("conversation_id") or conversation_id
        txt = parsed.get("result") or parsed.get("response") or parsed.get("text") or ""
        res["text"] = str(txt).strip()
        res["conversation_id"] = new_cid
        if parsed.get("is_error"):
            res["ok"] = False
            res["error"] = str(txt or parsed.get("error") or "claude error")[:500]
    return res


def _exec_subprocess(
    cmd: list[str],
    stdin_text: str | None,
    timeout: int,
    backend: str,
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> dict:
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=timeout,
            cwd=cwd,
            env=env,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return {"ok": False, "text": "", "conversation_id": None, "runner": backend, "error": err[:500]}
        return {"ok": True, "text": (proc.stdout or "").strip(), "conversation_id": None, "runner": backend, "error": None}
    except FileNotFoundError:
        return {
            "ok": False,
            "text": "",
            "conversation_id": None,
            "runner": backend,
            "error": f"CLI binary '{cmd[0]}' not found in PATH",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "text": "", "conversation_id": None, "runner": backend, "error": f"Timed out after {timeout}s"}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="PaperStreetAI pluggable LLM runner")
    parser.add_argument("prompt", nargs="?", help="Prompt text (or read from stdin)")
    parser.add_argument("--runner", default=None, help="Override LLM_RUNNER")
    parser.add_argument("--role", default=None, help="Routing role (agents|backfill)")
    parser.add_argument("--system", default=None, help="Optional system prompt")
    parser.add_argument("--temperature", type=float, default=0.2)
    parser.add_argument("--model", default=None, help="Override LLM_MODEL")
    parser.add_argument("--conversation-id", default=None, help="Resume conversation/session id")
    parser.add_argument("--cwd", default=None, help="Working directory for CLI backends")
    parser.add_argument("--strip-secrets", action="store_true", help="Strip secret env vars before CLI exec")
    parser.add_argument("--effort", default=None, help="Optional effort level (agy)")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--json", action="store_true", help="Emit JSON result")
    args = parser.parse_args()

    text = args.prompt if args.prompt is not None else sys.stdin.read()
    res = run_llm(
        text,
        runner=args.runner,
        role=args.role,
        model=args.model,
        system=args.system,
        timeout=args.timeout,
        conversation_id=args.conversation_id,
        temperature=args.temperature,
        cwd=args.cwd,
        strip_secrets=args.strip_secrets,
        effort=args.effort,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    elif res["ok"]:
        print(res["text"])
    else:
        print(f"ERROR ({res['runner']}): {res['error']}", file=sys.stderr)
        sys.exit(1)
