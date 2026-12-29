#!/usr/bin/env python3
"""Pluggable LLM runner adapter for PaperStreetAI.

Allows cron jobs, event-watcher, Telegram, and the dashboard to invoke whichever
backend the user prefers via environment variables or `llm_routing.json`:
  LLM_RUNNER = agy | claude | codex | ollama | openai-compat | local | auto | cloud | cloud_first
"""

from __future__ import annotations

import json
import os
import sys
import subprocess
import urllib.error
import urllib.request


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

    if backend in ("local", "auto", "cloud_first"):
        if backend == "cloud_first":
            cloud_res = _run_cli(["agy", "chat", "--print"], full_prompt, cloud_model, conversation_id, timeout, "agy")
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
            return _run_cli(["agy", "chat", "--print"], full_prompt, cloud_model, conversation_id, timeout, "agy")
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
        return _run_cli(["agy", "chat", "--print"], full_prompt, chosen_model, conversation_id, timeout, backend)
    if backend == "claude":
        cmd = ["claude", "-p"]
        if chosen_model:
            cmd += ["--model", chosen_model]
        return _run_plain_cli(cmd, full_prompt, timeout, backend)
    if backend == "codex":
        cmd = ["codex", "exec"]
        if chosen_model:
            cmd += ["-m", chosen_model]
        return _run_plain_cli(cmd, full_prompt, timeout, backend)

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


def _run_cli(
    base_cmd: list[str],
    prompt: str,
    model: str,
    conversation_id: str | None,
    timeout: int,
    backend: str,
) -> dict:
    cmd = list(base_cmd)
    if model:
        cmd += ["--model", model]
    if conversation_id:
        cmd += ["--conversation-id", conversation_id]
    cmd.append(prompt)
    return _exec_subprocess(cmd, None, timeout, backend)


def _run_plain_cli(cmd: list[str], prompt: str, timeout: int, backend: str) -> dict:
    return _exec_subprocess(cmd, prompt, timeout, backend)


def _exec_subprocess(cmd: list[str], stdin_text: str | None, timeout: int, backend: str) -> dict:
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=timeout,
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
        temperature=args.temperature,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    elif res["ok"]:
        print(res["text"])
    else:
        print(f"ERROR ({res['runner']}): {res['error']}", file=sys.stderr)
        sys.exit(1)
