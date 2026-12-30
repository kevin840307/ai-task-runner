"""Loopback Qwen PreToolUse hook for the isolated source-delivery fixtures."""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from runner.agent.qwen import qwen_user_settings_path


# Only Runner owns branch creation and Worktree switching in these fixtures.
# Qwen's delegation tools can also start their own Worktrees.
FIXTURE_BLOCKED_TOOLS = ("run_shell_command", "enter_worktree", "exit_worktree", "agent", "workflow")


def allowed(
    payload: dict, worktrees: Path, filenames: frozenset[str], task_files: dict[Path, str] | None = None,
) -> bool:
    if payload.get("tool_name") not in {"write_file", "edit"}:
        return False
    cwd = payload.get("cwd")
    file_path = (payload.get("tool_input") or {}).get("file_path")
    if not cwd or not file_path:
        return False
    root = Path(cwd).resolve()
    target = (root / file_path).resolve()
    if root.parent != worktrees.resolve() or target.parent != root:
        return False
    return target.name == task_files.get(root) if task_files is not None else target.name in filenames


@contextmanager
def fixture_write_guard(
    profile: Path, worktrees: Path, filenames: frozenset[str], *, task_files: dict[Path, str] | None = None,
):
    tally = {"allowed": 0, "denied": 0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(size)) if 0 < size <= 1024 * 1024 else {}
                permitted = allowed(payload, worktrees, filenames, task_files)
            except (OSError, RuntimeError, TypeError, ValueError, AttributeError):
                permitted = False
            decision = "allow" if permitted else "deny"
            with lock:
                tally["allowed" if permitted else "denied"] += 1
            output = json.dumps({"hookSpecificOutput": {
                "permissionDecision": decision,
                "permissionDecisionReason": (
                    "Use write_file or edit only on the file requested for this Worktree, at its root."
                ),
            }}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)

        def log_message(self, *_args):
            pass

    source = qwen_user_settings_path()
    settings = json.loads(source.read_text(encoding="utf-8-sig")) if source.is_file() else {}
    tools = settings.setdefault("tools", {})
    tools["exclude"] = list(dict.fromkeys([*(tools.get("exclude") or []), *FIXTURE_BLOCKED_TOOLS]))
    previous_home = os.environ.get("QWEN_HOME")
    profile.mkdir()
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/pre-tool-use"
        settings.setdefault("security", {})["allowedHttpHookUrls"] = [url]
        settings["hooks"] = {
            "PreToolUse": [{
                "matcher": "|".join(("write_file", "edit", *FIXTURE_BLOCKED_TOOLS)),
                "hooks": [{"type": "http", "url": url, "onFailure": "block"}],
            }],
        }
        (profile / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        os.environ["QWEN_HOME"] = str(profile)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield tally
        finally:
            server.shutdown()
            thread.join()
            if previous_home is None:
                os.environ.pop("QWEN_HOME", None)
            else:
                os.environ["QWEN_HOME"] = previous_home
            (profile.parent / "write-guard.json").write_text(json.dumps(tally), encoding="utf-8")
