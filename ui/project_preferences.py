"""Durable Project-scoped UI preferences.

The browser keeps only an in-memory projection. This module is the persistence
owner for settings shared by all Chat sessions in one Project, plus the legacy
Runner validator picker values that already belong to that same Project.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from collections.abc import Callable
from typing import Any

from product_settings import default_global_settings

PREFERENCES_FILE = ".ai-task-runner/ui/project-preferences.json"
PREFERENCES_VERSION = 1
VALID_MODES = {"read", "auto", "yolo"}
RUN_FIELDS = ("agent", "model", "mode", "reasoning", "workflow", "chat_ask_enabled")


class ProjectPreferences:
    def __init__(self, global_defaults: Callable[[], dict[str, Any]] = default_global_settings) -> None:
        self._lock = threading.RLock()
        self._global_defaults = global_defaults

    def get(self, project: Path) -> dict[str, Any]:
        with self._lock:
            path = self._path(project)
            value = self._load(path) if path.exists() else self._defaults()
            return self._effective(value, exists=path.exists())

    def update(self, project: Path, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {*RUN_FIELDS, "validators", "ai_validator_prompts", "inherit_defaults"}
        unknown = set(patch) - allowed - {"project"}
        if unknown:
            raise ValueError(f"Unknown Project preference: {sorted(unknown)[0]}")
        with self._lock:
            path = self._path(project)
            value = self._load(path) if path.exists() else self._defaults()
            inherit = patch.get("inherit_defaults", False)
            if not isinstance(inherit, bool):
                raise ValueError("Inherit defaults must be boolean")
            if inherit:
                for field in RUN_FIELDS:
                    value.pop(field, None)
            value.update(self._run_values(patch))
            if "validators" in patch:
                value["validators"] = self._string_map(
                    patch["validators"], "Validator", value_limit=4096
                )
            if "ai_validator_prompts" in patch:
                value["ai_validator_prompts"] = self._string_map(
                    patch["ai_validator_prompts"], "AI validator prompt", value_limit=4096
                )
            self._write(path, value)
            return self._effective(value, exists=True)

    def _load(self, path: Path) -> dict[str, Any]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Project preferences are invalid: {exc}") from exc
        if not isinstance(raw, dict) or raw.get("version") != PREFERENCES_VERSION:
            raise ValueError("Unsupported Project preferences version")
        value = self._defaults()
        value.update(self._run_values(raw))
        value["validators"] = self._string_map(raw.get("validators", {}), "Validator", 4096)
        value["ai_validator_prompts"] = self._string_map(
            raw.get("ai_validator_prompts", {}), "AI validator prompt", 4096
        )
        return value

    def _effective(self, saved: dict[str, Any], *, exists: bool) -> dict[str, Any]:
        global_defaults = self._global_defaults()["defaults"]
        effective = {**global_defaults, **saved}
        sources = {field: "project" if field in saved else "global" for field in RUN_FIELDS}
        # Model identifiers are specific to the backend that advertised them.
        if "model" not in saved and effective["agent"] != global_defaults["agent"]:
            effective["model"] = ""
            sources["model"] = "agent"
        if "reasoning" not in saved and (
            effective["agent"] != global_defaults["agent"] or effective["model"] != global_defaults["model"]
        ):
            effective["reasoning"] = ""
            sources["reasoning"] = "agent"
        return {**effective, "sources": sources, "exists": exists}

    @classmethod
    def _run_values(cls, raw: dict[str, Any]) -> dict[str, Any]:
        value = {}
        for field, limit in (("agent", 120), ("model", 240), ("workflow", 4096), ("reasoning", 120)):
            if field in raw:
                value[field] = cls._text(raw[field], field.capitalize(), limit)
        if "mode" in raw:
            mode = str(raw["mode"] or "").strip().lower()
            if mode not in VALID_MODES:
                raise ValueError("Mode must be read, auto, or yolo")
            value["mode"] = mode
        if "chat_ask_enabled" in raw:
            value["chat_ask_enabled"] = cls._ask_enabled(raw["chat_ask_enabled"])
        return value

    @staticmethod
    def _defaults() -> dict[str, Any]:
        return {"version": PREFERENCES_VERSION, "validators": {}, "ai_validator_prompts": {}}

    @staticmethod
    def _ask_enabled(value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("Chat interactive Ask preference must be a boolean")
        return value

    @staticmethod
    def _text(value: Any, label: str, limit: int) -> str:
        text = str(value or "").strip()
        if len(text) > limit:
            raise ValueError(f"{label} preference is too long")
        return text

    @classmethod
    def _string_map(
        cls,
        value: Any,
        label: str,
        value_limit: int,
    ) -> dict[str, str]:
        if not isinstance(value, dict):
            raise ValueError(f"{label} preferences must be an object")
        result: dict[str, str] = {}
        for raw_key, raw_value in value.items():
            key = cls._text(raw_key, f"{label} key", 4096)
            item = cls._text(raw_value, label, value_limit)
            if key:
                result[key] = item
        return result

    @staticmethod
    def _path(project: Path) -> Path:
        return project / PREFERENCES_FILE

    @staticmethod
    def _write(path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, path)
