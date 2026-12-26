"""Subprocess launch options shared by the Runner and its adapters."""

import os
import subprocess


HIDE_CHILD_CONSOLES_ENV = "AI_TASK_RUNNER_HIDE_CHILD_CONSOLES"


def process_launch_options(
    *, new_process_group: bool = False, forward_stdio: bool = False,
) -> dict[str, int | bool]:
    """Keep process-tree ownership and honor background mode on Windows."""
    if os.name != "nt":
        return {"start_new_session": True} if new_process_group else {}

    options: dict[str, int | bool] = {}
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if new_process_group else 0
    if os.environ.get(HIDE_CHILD_CONSOLES_ENV) == "1":
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if forward_stdio:
            # Hidden Windows children need explicit handles to inherit redirected output.
            options.update(stdin=0, stdout=1, stderr=2)
    if flags:
        options["creationflags"] = flags
    return options
