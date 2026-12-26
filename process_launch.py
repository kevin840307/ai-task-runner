"""Subprocess launch options shared by the Runner and its adapters."""

import os
import subprocess


HIDE_CHILD_CONSOLES_ENV = "AI_TASK_RUNNER_HIDE_CHILD_CONSOLES"


def process_launch_options(*, new_process_group: bool = False) -> dict[str, int | bool]:
    """Keep process-tree ownership and honor background mode on Windows."""
    if os.name != "nt":
        return {"start_new_session": True} if new_process_group else {}

    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if new_process_group else 0
    if os.environ.get(HIDE_CHILD_CONSOLES_ENV) == "1":
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": flags} if flags else {}
