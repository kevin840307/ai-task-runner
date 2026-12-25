#!/usr/bin/env python3
"""Generate one structured TaskDraft payload through the canonical Agent adapter."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runner.agent import BackendError, configure_interaction_args, configure_model_args, create_backend
from runner.agent.structured import parse_result, require_object, structured_call
from runner.errors import RunnerError, StructuredOutputError
from tool.task_draft_contract import (
    TASK_DRAFT_AGENT_TIMEOUT_SECONDS,
    TASK_DRAFT_ERROR_CHARS,
)

PROMPT_FILE = ROOT / "ui" / "task_draft_prompt.md"


def _extract_object(text: str) -> dict:
    return parse_result(text, require_object)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--backend", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--reasoning", default="")
    parser.add_argument("--draft-mode", choices=("auto", "single", "list"), required=True)
    args = parser.parse_args(argv)
    try:
        if hasattr(sys.stdin, "buffer"):
            spec = sys.stdin.buffer.read().decode("utf-8").strip()
        else:
            spec = sys.stdin.read().strip()
    except UnicodeDecodeError:
        print(json.dumps({"error": "TaskDraft spec must be UTF-8"}))
        return 2
    if not spec:
        print(json.dumps({"error": "TaskDraft spec is empty"}))
        return 2
    try:
        prompt = (
            PROMPT_FILE.read_text(encoding="utf-8").rstrip()
            + "\n\nSelected mode: " + args.draft_mode
            + "\n\nUser specification:\n" + spec + "\n"
        )
        extra_args = configure_interaction_args(args.backend, "read", [])
        extra_args = configure_model_args(args.backend, extra_args, args.model)
        backend = create_backend(
            args.backend, None, Path(args.project_root).expanduser().resolve(),
            extra_args, timeout=TASK_DRAFT_AGENT_TIMEOUT_SECONDS,
        )
        backend.configure_interaction("read")
        backend.configure_reasoning(args.reasoning)
        session_id = ""

        def ask(text: str) -> str:
            nonlocal session_id
            result = backend.ask(text if session_id or text == prompt else prompt + "\n\n" + text, session_id)
            session_id = getattr(result, "session_id", "") or session_id
            return result.text

        try:
            payload = structured_call(prompt, _extract_object, ask, retries=2)
        except StructuredOutputError:
            if not session_id:
                raise
            session_id = ""
            payload = structured_call(prompt, _extract_object, ask, retries=0)
    except (BackendError, OSError, ValueError, RunnerError) as exc:
        detail = str(exc)
        print(json.dumps({"error": detail[-TASK_DRAFT_ERROR_CHARS:]}, ensure_ascii=False))
        return 1
    print(json.dumps({"draft": payload}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
