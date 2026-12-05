#!/usr/bin/env python3
"""Run one ordinary Project Chat turn through the canonical Agent adapter."""
from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runner.config.defaults import DEFAULT_AGENT_TIMEOUT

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
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
