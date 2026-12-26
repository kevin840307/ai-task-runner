"""Backend bridge from Task orchestration to stable Runner public APIs.

UI owns presentation and Task lifecycle state. This module is the thin backend
boundary that may import Runner public APIs without teaching UI or workspace/
about Runner internals.
"""
from __future__ import annotations

from pathlib import Path
from threading import Lock

from runner.api import RunRequest, validate_only


# In-process Runner plugin and event scopes are shared by these UI workers.
_merge_validation_lock = Lock()


def validate_merge(
    project: Path,
    goal: str,
    *,
    backend: str = "",
    validator: str = "",
    workflow: str = "",
    model: str = "",
    resource_project_root: Path | None = None,
) -> tuple[str, str]:
    """Run validation-only against a prepared merge candidate."""
    with _merge_validation_lock:
        result = validate_only(
            RunRequest(
                goal=goal or "Merge validation",
                project_root=str(Path(project).expanduser().resolve()),
                validator=validator or None,
                workflow_file=workflow or None,
                backend=backend or "qwen",
                agent_args=["--model", model] if model else [],
                auto_register_ui_project=False,
                human_output=False,
            ),
            resource_project_root=resource_project_root,
        )
    return result.verdict, result.detail
