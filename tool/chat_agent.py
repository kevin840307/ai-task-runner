#!/usr/bin/env python3
"""Run one ordinary Project Chat turn through the canonical Agent adapter."""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runner.agent.structured import json_candidates
from runner.config.defaults import DEFAULT_AGENT_TIMEOUT
from runner.runtime.process_runner import terminate_process_tree

from runner.agent import (
    BackendError,
    chat_activity,
    chat_features,
    configure_interaction_args,
    configure_model_args,
    create_backend,
    ensure_native_session,
    is_session_invalid_error,
    normalize_ask_request,
    pending_native_ask,
    resolve_native_ask,
)


DEFAULT_CHAT_AGENT_TIMEOUT = DEFAULT_AGENT_TIMEOUT


def signal_chat_process(process: subprocess.Popen[str], *, force: bool = False) -> None:
    """Ask the Chat subprocess to unwind, with process-tree cleanup as a fallback."""
    if process.poll() is not None:
        return
    if force:
        terminate_process_tree(process)
        return
    try:
        if os.name == "nt" and hasattr(signal, "CTRL_BREAK_EVENT"):
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.terminate()
    except OSError:
        terminate_process_tree(process)


def chat_ask_envelope(text: str) -> dict | None:
    """Identify the reserved response envelope, leaving ordinary replies intact."""
    source = text.strip().lstrip("\ufeff")
    fence = re.match(r"^`{3}(chat_ask|json)[^\S\n]*\n", source, re.IGNORECASE)
    reserved_fence = bool(fence and fence[1].lower() == "chat_ask")
    if fence:
        if source.endswith("\n```"):
            source = source[fence.end():-4]
        elif reserved_fence:
            raise ValueError("Agent Ask is missing its closing fence")
        else:
            return None
    if not reserved_fence and not source.lstrip().startswith("{"):
        return None
    for value in json_candidates(source):
        if isinstance(value, dict) and value.get("type") == "chat_ask":
            if set(value) != {"type", "questions"}:
                raise ValueError("Agent Ask envelope must contain only type and questions")
            return value
    if reserved_fence or re.match(r'^\{\s*"type"\s*:\s*"chat_ask"', source):
        raise ValueError("Agent Ask is missing a valid JSON envelope")
    return None


class _ChatTurnCancelled(Exception):
    pass


def _cancel_turn_signal(_signum, _frame) -> None:
    raise _ChatTurnCancelled()


def _install_cancel_handlers() -> None:
    signal.signal(signal.SIGTERM, _cancel_turn_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _cancel_turn_signal)


def main(argv: list[str] | None = None) -> int:
    _install_cancel_handlers()
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--backend", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--mode", choices=("read", "auto", "yolo"), default="auto")
    parser.add_argument("--reasoning", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--timeout", type=int, default=DEFAULT_CHAT_AGENT_TIMEOUT)
    args = parser.parse_args(argv)

    try:
        prompt = sys.stdin.buffer.read().decode("utf-8")
    except UnicodeDecodeError:
        print(json.dumps({"error": "Chat input must be UTF-8"}))
        return 2
    if not prompt.strip():
        print(json.dumps({"error": "Chat message is empty"}))
        return 2

    project = Path(args.project_root).expanduser().resolve()
    try:
        extra_args = configure_interaction_args(args.backend, args.mode, [])
        extra_args = configure_model_args(args.backend, extra_args, args.model)
        backend = create_backend(
            args.backend,
            None,
            project,
            extra_args,
            timeout=args.timeout,
        )
        backend.configure_interaction(args.mode)
        backend.configure_reasoning(args.reasoning)
        result = backend.ask(prompt, args.session)
    except _ChatTurnCancelled:
        print(json.dumps({"cancelled": True}))
        return 130
    except (BackendError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1

    print(json.dumps({
        "text": result.text,
        "session_id": result.session_id or args.session,
        **({"activity": result.activity} if result.activity else {}),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
