"""Public Chat activity shared by live updates and completed messages."""
from __future__ import annotations

import re
from typing import Any


CHAT_PLAN_LIMIT = 12
CHAT_TOOL_LIMIT = 24
CHAT_ACTIVITY_STATUSES = {"pending", "in_progress", "completed", "failed"}


def public_chat_activity(value: Any) -> dict[str, Any]:
    """Keep bounded plan text and structured tool outcomes."""
    if not isinstance(value, dict):
        return {}
    raw_plan = value.get("plan")
    plan = []
    for item in raw_plan[:CHAT_PLAN_LIMIT] if isinstance(raw_plan, list) else ():
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        text = " ".join(item["text"][:480].split())[:240]
        status = item.get("status")
        if text:
            plan.append({
                "text": text,
                "status": status if isinstance(status, str) and status in CHAT_ACTIVITY_STATUSES else "pending",
            })

    raw_tools = value.get("tools")
    tools = []
    for item in raw_tools[-CHAT_TOOL_LIMIT:] if isinstance(raw_tools, list) else ():
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        status = item.get("status")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", name):
            continue
        if not isinstance(status, str) or status not in CHAT_ACTIVITY_STATUSES:
            continue
        row = {"name": name, "status": status}
        exit_code = item.get("exit_code")
        if type(exit_code) is int:
            row["exit_code"] = exit_code
        files_changed = item.get("files_changed")
        if type(files_changed) is int and files_changed > 0:
            row["files_changed"] = files_changed
        tools.append(row)

    if not plan and not tools:
        return {}
    return {"plan": plan, "tools": tools}
