#!/usr/bin/env python3
"""Pluggable LLM runner adapter for PaperStreetAI.

Allows cron jobs, event-watcher, Telegram, and the dashboard to invoke whichever
backend the user prefers via environment variables:
  LLM_RUNNER = agy | claude | codex | ollama | openai-compat
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request


def run_llm(
    prompt: str,
    *,
    runner: str | None = None,
    model: str | None = None,
    timeout: int = 180,
    conversation_id: str | None = None,
) -> dict:
    """Execute a prompt against the configured LLM backend.

    Returns dict: {"ok": bool, "text": str, "conversation_id": str | None, "runner": str, "error": str | None}
    """
    backend = (runner or os.environ.get("LLM_RUNNER") or "agy").strip().lower()
    chosen_model = (model or os.environ.get("LLM_MODEL") or "").strip()

    if backend in ("ollama", "openai-compat"):
        return _run_openai_compat(prompt, backend, chosen_model, timeout)
    if backend == "agy":
        return _run_cli(["agy", "chat", "--print"], prompt, chosen_model, conversation_id, timeout, backend)
    if backend == "claude":
        cmd = ["claude", "-p"]
        if chosen_model:
            cmd += ["--model", chosen_model]
        return _run_plain_cli(cmd, prompt, timeout, backend)
    if backend == "codex":
        cmd = ["codex", "exec"]
        if chosen_model:
            cmd += ["-m", chosen_model]
        return _run_plain_cli(cmd, prompt, timeout, backend)

    return {
        "ok": False,
        "text": "",
        "conversation_id": None,
        "runner": backend,
        "error": f"Unsupported LLM_RUNNER '{backend}'. Use: agy | claude | codex | ollama | openai-compat",
    }


def _run_openai_compat(prompt: str, backend: str, model: str, timeout: int) -> dict:
    base_url = (os.environ.get("OPENAI_BASE_URL") or "http://127.0.0.1:11434/v1").rstrip("/")
    api_key = (os.environ.get("OPENAI_API_KEY") or "ollama").strip()
    target_model = model or os.environ.get("OLLAMA_MODEL") or "llama3.2"
    url = f"{base_url}/chat/completions"
    payload = json.dumps({
        "model": target_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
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
    parser.add_argument("--model", default=None, help="Override LLM_MODEL")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--json", action="store_true", help="Emit JSON result")
    args = parser.parse_args()

    text = args.prompt if args.prompt is not None else sys.stdin.read()
    res = run_llm(text, runner=args.runner, model=args.model, timeout=args.timeout)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    elif res["ok"]:
        print(res["text"])
    else:
        print(f"ERROR ({res['runner']}): {res['error']}", file=sys.stderr)
        sys.exit(1)
