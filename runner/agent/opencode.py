"""OpenCode CLI agent backend."""
from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..config.defaults import DEFAULT_OPENCODE_COMMAND
from ..runtime.process_runner import run_process
from ..workspace import ensure_instruction_file, update_goal_reference
from .backend import BackendError, BackendMode, BackendResult, BaseBackend, CapabilitySpec, ChatFeatureSpec, InteractionMode, InteractionModeSpec, ReasoningOptionSpec

OPENCODE_CONFIG_CONTENT = "OPENCODE_CONFIG_CONTENT"
_PERMISSION_ACTIONS = frozenset({"allow", "ask", "deny"})


def _read_opencode_config(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _configured_opencode_models(root: Path) -> set[str]:
    paths: list[Path] = []
    custom = str(os.environ.get("OPENCODE_CONFIG") or "").strip()
    if custom:
        paths.append(Path(custom).expanduser())
    global_root = Path.home() / ".config" / "opencode"
    paths.extend([global_root / "opencode.json", global_root / "opencode.jsonc"])
    paths.extend([
        root / "opencode.json",
        root / "opencode.jsonc",
        root / ".opencode" / "opencode.json",
        root / ".opencode" / "opencode.jsonc",
    ])

    configs = [_read_opencode_config(path) for path in paths if path.is_file()]
    inline = str(os.environ.get(OPENCODE_CONFIG_CONTENT) or "").strip()
    if inline:
        try:
            value = json.loads(inline)
        except json.JSONDecodeError:
            value = {}
        if isinstance(value, dict):
            configs.append(value)

    values: set[str] = set()
    for config in configs:
        for key in ("model", "small_model"):
            value = config.get(key)
            if isinstance(value, str) and value.strip():
                values.add(value.strip())
        providers = config.get("provider")
        if not isinstance(providers, dict):
            providers = config.get("providers")
        if isinstance(providers, dict):
            for provider_id, provider in providers.items():
                if not isinstance(provider, dict):
                    continue
                models = provider.get("models")
                if isinstance(models, dict):
                    values.update(
                        f"{provider_id}/{model_id}"
                        for model_id in models
                        if str(model_id).strip()
                    )
        agents = config.get("agent")
        if isinstance(agents, dict):
            for agent in agents.values():
                if isinstance(agent, dict):
                    value = agent.get("model")
                    if isinstance(value, str) and value.strip():
                        values.add(value.strip())
    return values




def _opencode_api_request(
    root: Path,
    operation: str,
    *,
    data: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    timeout: int = 15,
) -> Any:
    command = [DEFAULT_OPENCODE_COMMAND, "api", operation]
    for key, value in (params or {}).items():
        command.extend(["--param", f"{key}={value}"])
    if data is not None:
        command.extend([
            "--data",
            json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        ])
    try:
        result = run_process(command, root, timeout)
    except Exception as exc:
        raise BackendError(f"OpenCode API {operation} failed: {exc}") from exc
    if result.return_code or result.timed_out:
        detail = result.output.strip() or f"exit {result.return_code}"
        raise BackendError(f"OpenCode API {operation} failed: {detail[-2000:]}")
    raw = result.output.strip()
    if not raw:
        return None
    value: Any = None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        for line in reversed(raw.splitlines()):
            try:
                value = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if not isinstance(value, dict) or "data" not in value:
        raise BackendError(f"OpenCode API {operation} returned invalid JSON")
    return value.get("data")


def _opencode_api_payload(root: Path, operation: str) -> list[dict[str, Any]]:
    value = _opencode_api_request(root, operation)
    if not isinstance(value, list):
        raise BackendError(
            f"OpenCode capability discovery {operation} returned invalid JSON"
        )
    return [item for item in value if isinstance(item, dict)]


def _opencode_capability_specs(
    commands: Sequence[dict[str, Any]],
    skills: Sequence[dict[str, Any]],
) -> list[CapabilitySpec]:
    result: list[CapabilitySpec] = []
    for item in commands:
        name = str(item.get("name") or "").strip().lstrip("/")
        if not name:
            continue
        source = item.get("source")
        if isinstance(source, dict):
            source = source.get("type") or source.get("name")
        result.append(CapabilitySpec(
            token=f"/{name}",
            name=name,
            description=str(item.get("description") or "").strip(),
            kind="command",
            source=str(source or "opencode"),
            user_invocable=True,
            enabled=True,
            permission="available",
        ))

    for item in skills:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        slash = item.get("userInvocable")
        if slash is None:
            slash = str(metadata.get("opencode/slash") or "").lower() == "true"
        permission = str(item.get("permission") or "unknown").strip().lower()
        enabled = bool(slash) and permission != "deny"
        source = item.get("source")
        if isinstance(source, dict):
            source = source.get("type") or source.get("name")
        result.append(CapabilitySpec(
            token=f"/{name}",
            name=name,
            description=str(item.get("description") or "").strip(),
            kind="skill",
            source=str(source or "opencode"),
            user_invocable=bool(slash),
            enabled=enabled,
            permission=permission,
            availability="available" if enabled else "not_user_invocable",
        ))
    unique: dict[tuple[str, str], CapabilitySpec] = {}
    for item in result:
        unique.setdefault((item.kind, item.name), item)
    return sorted(unique.values(), key=lambda item: (item.token.lower(), item.kind))




def _opencode_reasoning_options(root: Path, model: str) -> tuple[ReasoningOptionSpec, ...]:
    selected = str(model or "").strip().split("#", 1)[0]
    if not selected or "/" not in selected:
        return ()
    provider_id, model_id = selected.split("/", 1)
    try:
        models = _opencode_api_payload(root, "model.list")
    except BackendError:
        return ()
    target: dict[str, Any] | None = None
    for item in models:
        if (
            str(item.get("providerID") or item.get("providerId") or "").strip() == provider_id
            and str(item.get("id") or item.get("modelID") or item.get("modelId") or "").strip() == model_id
        ):
            target = item
            break
    if target is None:
        return ()
    raw_variants = target.get("variants")
    if not isinstance(raw_variants, list):
        return ()
    result: list[ReasoningOptionSpec] = []
    seen: set[str] = set()
    for item in raw_variants:
        if isinstance(item, str):
            variant_id = item.strip()
            description = ""
        elif isinstance(item, dict):
            variant_id = str(item.get("id") or item.get("name") or "").strip()
            description = str(item.get("description") or "").strip()
        else:
            continue
        if not variant_id or variant_id in seen:
            continue
        seen.add(variant_id)
        result.append(ReasoningOptionSpec(
            id=variant_id,
            label=variant_id.replace("-", " ").replace("_", " ").title(),
            native=f"{selected}#{variant_id}",
            description=description or "OpenCode model variant from the current project catalog.",
        ))
    return tuple(result)


class OpenCodeBackend(BaseBackend):
    name = "opencode"
    default_command = DEFAULT_OPENCODE_COMMAND
    supports_sandbox = True

    @classmethod
    def interaction_modes(cls) -> tuple[InteractionModeSpec, ...]:
        return (
            InteractionModeSpec("read", "permission:read-only", "Read-only project inspection; edits and commands are denied."),
            InteractionModeSpec("auto", "--auto", "Auto-approve permission requests that are not explicitly denied."),
            InteractionModeSpec("yolo", "permission:allow", "Allow all OpenCode permissions for this Chat turn.", unsafe=True),
        )

    @classmethod
    def chat_features(cls, root: Path) -> ChatFeatureSpec:
        try:
            _opencode_api_payload(root, "question.request.list")
        except BackendError as exc:
            return ChatFeatureSpec(detail=f"OpenCode question API unavailable: {exc}")
        return ChatFeatureSpec(
            ask=True,
            ask_transport="question_api",
            detail="OpenCode native question.list/reply/reject API is available.",
        )

    @classmethod
    def ensure_native_session(cls, root: Path, session_id: str) -> str:
        existing = str(session_id or "").strip()
        if existing:
            return existing
        value = _opencode_api_request(
            root,
            "session.create",
            data={"title": "AI Task Runner Chat"},
        )
        if not isinstance(value, dict):
            raise BackendError("OpenCode session.create returned invalid data")
        created = str(
            value.get("id")
            or value.get("sessionID")
            or value.get("sessionId")
            or ""
        ).strip()
        if not created:
            raise BackendError("OpenCode session.create did not return a session id")
        return created

    @classmethod
    def pending_native_ask(cls, root: Path, session_id: str) -> dict[str, Any] | None:
        native_session = str(session_id or "").strip()
        if not native_session:
            return None
        value = _opencode_api_request(
            root,
            "session.question.list",
            params={"sessionID": native_session},
        )
        if not isinstance(value, list):
            raise BackendError("OpenCode session.question.list returned invalid data")
        return next(
            (
                item
                for item in value
                if isinstance(item, dict)
                and str(
                    item.get("sessionID")
                    or item.get("sessionId")
                    or item.get("session_id")
                    or ""
                ).strip() == native_session
            ),
            None,
        )

    @classmethod
    def resolve_native_ask(
        cls,
        root: Path,
        session_id: str,
        payload: Any,
        answers: dict[str, Any] | None,
        *,
        cancelled: bool = False,
    ) -> None:
        if not isinstance(payload, dict):
            raise BackendError("OpenCode question payload must be an object")
        question_id = str(
            payload.get("id")
            or payload.get("questionID")
            or payload.get("questionId")
            or payload.get("requestID")
            or ""
        ).strip()
        if not question_id:
            raise BackendError("OpenCode question payload is missing id")
        if cancelled:
            _opencode_api_request(
                root,
                "session.question.reject",
                params={
                    "sessionID": str(session_id),
                    "requestID": question_id,
                },
            )
            return
        response = cls.encode_ask_response(payload, answers)
        _opencode_api_request(
            root,
            "session.question.reply",
            params={
                "sessionID": str(session_id),
                "requestID": question_id,
            },
            data=response,
        )

    @classmethod
    def normalize_ask_request(cls, payload: Any) -> list[dict[str, Any]]:
        if not isinstance(payload, dict):
            raise BackendError("OpenCode question payload must be an object")
        questions = payload.get("questions")
        if not isinstance(questions, list) or not questions:
            raise BackendError("OpenCode question payload is missing questions")
        result: list[dict[str, Any]] = []
        for index, question in enumerate(questions):
            if not isinstance(question, dict):
                raise BackendError("OpenCode question must be an object")
            raw_options = question.get("options")
            rows: list[dict[str, str]] = []
            if isinstance(raw_options, list):
                for option in raw_options:
                    if not isinstance(option, dict):
                        raise BackendError("OpenCode question option must be an object")
                    label = str(option.get("label") or "").strip()
                    if not label:
                        raise BackendError("OpenCode question option label is required")
                    rows.append({
                        "value": label,
                        "label": label,
                        "description": str(option.get("description") or "").strip(),
                    })
            result.append({
                "id": f"q{index + 1}",
                "header": str(question.get("header") or f"Question {index + 1}"),
                "question": str(question.get("question") or ""),
                "kind": (
                    "multi_choice"
                    if question.get("multiple") is True
                    else ("choice" if rows else "text")
                ),
                "options": rows,
            })
        return result

    @classmethod
    def encode_ask_response(
        cls,
        payload: Any,
        answers: dict[str, Any] | None,
        *,
        cancelled: bool = False,
    ) -> dict[str, Any] | None:
        if cancelled:
            return None
        if not isinstance(answers, dict):
            raise BackendError("OpenCode question answers are required")
        questions = cls.normalize_ask_request(payload)
        encoded: list[list[str]] = []
        for question in questions:
            key = question["id"]
            if key not in answers:
                raise BackendError(f"OpenCode question answer is missing: {key}")
            value = answers[key]
            values: list[str] = []
            if question["kind"] == "text":
                text = str(value or "").strip()
                if text:
                    values.append(text)
            elif question["kind"] == "multi_choice":
                if not isinstance(value, dict):
                    raise BackendError(f"OpenCode multi-choice answer is invalid: {key}")
                raw_values = value.get("values", [])
                if isinstance(raw_values, list):
                    values.extend(str(item).strip() for item in raw_values if str(item).strip())
                custom = str(value.get("other") or "").strip()
                if custom:
                    values.append(custom)
            elif isinstance(value, dict) and str(value.get("other") or "").strip():
                values.append(str(value["other"]).strip())
            elif isinstance(value, dict) and str(value.get("value") or "").strip():
                values.append(str(value["value"]).strip())
            if not values:
                raise BackendError(f"OpenCode question answer is empty: {key}")
            encoded.append(values)
        return {"answers": encoded}

    @classmethod
    def configure_interaction_args(
        cls,
        mode: InteractionMode,
        extra_args: Sequence[str],
    ) -> list[str]:
        supported = {item.id for item in cls.interaction_modes()}
        if mode not in supported:
            raise BackendError(f"{cls.name} does not support Chat mode: {mode}")
        result = [value for value in extra_args if str(value) != "--auto"]
        if mode in {"auto", "yolo"}:
            result.append("--auto")
        return result

    @classmethod
    def discover_capabilities(cls, root: Path) -> list[CapabilitySpec]:
        return _opencode_capability_specs(
            _opencode_api_payload(root, "command.list"),
            _opencode_api_payload(root, "skill.list"),
        )

    @classmethod
    def reasoning_options(
        cls,
        root: Path,
        model: str,
    ) -> tuple[ReasoningOptionSpec, ...]:
        return _opencode_reasoning_options(root, model)

    @classmethod
    def available_models(cls, root: Path) -> list[str]:
        # OpenCode owns provider/model resolution. Its models command returns the
        # effective catalog for the current project, so prefer it over duplicating
        # that resolution here. Config parsing is only a bounded fallback.
        try:
            result = run_process([cls.default_command, "models"], root, 5)
        except Exception:
            result = None
        if result is not None and not result.return_code and not result.timed_out:
            return sorted({
                line.strip()
                for line in result.output.splitlines()
                if line.strip() and not line.lstrip().startswith(("#", "["))
            })
        return sorted(_configured_opencode_models(root))

    def configure_reasoning(self, reasoning: str) -> None:
        value = str(reasoning or "").strip()
        if not value:
            self.reasoning = ""
            return
        selected = self.model_from_args(self.extra_args).split("#", 1)[0]
        if not selected:
            raise BackendError("OpenCode reasoning variant requires an explicit model")
        options = self.reasoning_options(self.root, selected)
        if value not in {item.id for item in options}:
            raise BackendError(
                f"opencode model {selected} does not support variant: {value}"
            )
        self.extra_args = self.configure_model_args(
            self.extra_args,
            f"{selected}#{value}",
        )
        self.reasoning = value

    @classmethod
    def configure_args(
        cls,
        mode: BackendMode,
        extra_args: Sequence[str],
        *,
        allow_project_read: bool = False,
    ) -> list[str]:
        """Keep non-interactive OpenCode runs deterministic and permission-safe."""
        result = list(extra_args)
        if "--auto" not in result:
            result.append("--auto")
        return result

    def build_command(self, prompt: str, session_id: str) -> list[str]:
        if not prompt.strip():
            raise BackendError("opencode prompt is empty")
        session_args = ["--session", session_id] if session_id else []
        return [
            *self.base_command,
            "run",
            "--dir",
            str(self.root),
            "--format",
            "json",
            *session_args,
            *self.extra_args,
        ]

    def stdin_prompt(self, prompt: str) -> str:
        return prompt

    def decode(self, raw: str) -> BackendResult:
        values = self.parse_json_events(raw)
        if not values:
            return BackendResult(raw)

        session_id = self.find_session_id(values)
        text = self._find_last_text(values)
        return BackendResult(text if text is not None else raw, session_id)

    def error_output(self, raw: str) -> str:
        values = self.parse_json_events(raw)
        if not values:
            return raw
        return self._find_error_message(values) or self._find_last_text(values) or raw

    def prepare_project(self) -> list[Path]:
        return [ensure_opencode_rules(self.root)]

    def update_goal_reference(self, goal_file: str | None) -> None:
        update_goal_reference(self.root, "AGENTS.md", goal_file)

    def process_environment(self) -> dict[str, str]:
        permission = self._permission_policy()
        if not permission:
            return {}

        content: dict[str, Any] = {}
        raw = os.environ.get(OPENCODE_CONFIG_CONTENT, "").strip()
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as error:
                raise BackendError("invalid OPENCODE_CONFIG_CONTENT") from error
            if not isinstance(parsed, dict):
                raise BackendError("OPENCODE_CONFIG_CONTENT must contain a JSON object")
            content.update(parsed)

        content["permission"] = _merge_permission_cap(content.get("permission"), permission)
        self._apply_agent_permission_cap(content, permission)
        return {OPENCODE_CONFIG_CONTENT: json.dumps(content, separators=(",", ":"))}

    def _permission_policy(self) -> dict[str, Any]:
        if self.interaction_mode == "read":
            return {
                "*": "deny",
                "read": "allow",
                "glob": "allow",
                "grep": "allow",
                "lsp": "allow",
            }
        if self.interaction_mode == "auto":
            return {}
        if self.interaction_mode == "yolo":
            return {"*": "allow"}
        if self.mode in {"no_tool", "evidence_validation"}:
            return {"*": "deny"}
        if self.mode == "planning":
            policy: dict[str, Any] = {"*": "deny"}
            if self.allow_project_read:
                policy.update({
                    "read": "allow",
                    "glob": "allow",
                    "grep": "allow",
                    "lsp": "allow",
                    # Keep the legacy option name for YAML/API compatibility, but
                    # Planning read access is intentionally not project-root scoped.
                    "external_directory": "allow",
                })
            return policy
        if self.mode == "review":
            policy = {
                "edit": "deny",
                "bash": "deny",
                "task": "deny",
            }
            if self.sandbox:
                policy["external_directory"] = "deny"
            return policy
        if self.mode == "validation":
            policy = {"task": "deny"}
            if self.sandbox:
                policy["external_directory"] = "deny"
            return policy
        if self.sandbox:
            # OpenCode has no Qwen-style container flag. Its public isolation
            # primitive is permission policy. Deny subagent delegation too: an
            # OpenCode subagent owns its own permissions and could otherwise
            # bypass the parent agent's external-directory restriction.
            return {"external_directory": "deny", "task": "deny"}
        return {}

    def _apply_agent_permission_cap(
        self,
        content: dict[str, Any],
        permission: dict[str, Any],
    ) -> None:
        """Apply Runner capability limits at the active-agent layer too.

        OpenCode merges per-agent permissions after global permissions, so a
        configured agent can otherwise re-allow an action denied by the Runner.
        Inline config has high precedence, so a partial agent override is enough
        to cap the active agent without replacing its prompt/model settings.
        """
        agents = content.get("agent")
        if agents is None:
            agents = {}
        elif not isinstance(agents, dict):
            raise BackendError("OPENCODE_CONFIG_CONTENT agent must be a JSON object")
        else:
            agents = dict(agents)

        names = set(agents)
        selected = self._selected_agent(content)
        if selected:
            names.add(selected)

        for name in names:
            value = agents.get(name)
            if value is None:
                value = {}
            elif not isinstance(value, dict):
                raise BackendError(
                    f"OPENCODE_CONFIG_CONTENT agent.{name} must be a JSON object"
                )
            else:
                value = dict(value)
            value["permission"] = _merge_permission_cap(value.get("permission"), permission)
            agents[name] = value

        if agents:
            content["agent"] = agents

    def _selected_agent(self, content: dict[str, Any]) -> str:
        for index, value in enumerate(self.extra_args):
            if value == "--agent" and index + 1 < len(self.extra_args):
                return self.extra_args[index + 1].strip()
            if value.startswith("--agent="):
                return value.split("=", 1)[1].strip()
        default_agent = content.get("default_agent")
        if isinstance(default_agent, str) and default_agent.strip():
            return default_agent.strip()
        # OpenCode's default primary agent when no explicit/default agent exists.
        return "build"

    @staticmethod
    def _find_last_text(values: Sequence[Any]) -> str | None:
        texts: list[str] = []
        for value in values:
            items = value if isinstance(value, list) else [value]
            for item in items:
                if not isinstance(item, dict) or item.get("type") != "text":
                    continue
                part = item.get("part")
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif isinstance(item.get("text"), str):
                    texts.append(item["text"])
        return texts[-1] if texts else None

    @staticmethod
    def _find_error_message(values: Sequence[Any]) -> str | None:
        for value in reversed(values):
            items = value if isinstance(value, list) else [value]
            for item in reversed(items):
                if not isinstance(item, dict) or item.get("type") != "error":
                    continue
                error = item.get("error")
                if isinstance(error, dict):
                    data = error.get("data")
                    if isinstance(data, dict) and isinstance(data.get("message"), str):
                        return data["message"]
                    if isinstance(error.get("message"), str):
                        return error["message"]
                if isinstance(error, str):
                    return error
        return None

    @staticmethod
    def extract_diagnostics(values: Sequence[Any], error_text: str = "") -> dict[str, Any]:
        diagnostics = BaseBackend.extract_diagnostics(values, error_text)
        for value in values:
            items = value if isinstance(value, list) else [value]
            for item in items:
                if not isinstance(item, dict) or item.get("type") != "step_finish":
                    continue
                part = item.get("part")
                if not isinstance(part, dict):
                    continue
                tokens = part.get("tokens")
                if not isinstance(tokens, dict):
                    continue
                for source, target in (("input", "input_tokens"), ("output", "output_tokens")):
                    token = tokens.get(source)
                    if isinstance(token, (int, float)):
                        diagnostics[target] = int(token)
                cache = tokens.get("cache")
                if isinstance(cache, dict) and isinstance(cache.get("read"), (int, float)):
                    diagnostics["cache_read_input_tokens"] = int(cache["read"])
                total = sum(
                    int(tokens.get(name, 0))
                    for name in ("input", "output", "reasoning")
                    if isinstance(tokens.get(name, 0), (int, float))
                )
                if total:
                    diagnostics["total_tokens"] = total
        return diagnostics


def _normalize_permission(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        if value not in _PERMISSION_ACTIONS:
            raise BackendError(f"invalid OpenCode permission action: {value}")
        return {"*": value}
    if isinstance(value, dict):
        return dict(value)
    raise BackendError("OpenCode permission must be an action or JSON object")


def _permission_intersection(user_rule: Any, runner_action: str) -> Any:
    """Return a rule no broader than either user policy or Runner cap."""
    if runner_action == "deny":
        return "deny"
    if user_rule is None:
        return runner_action
    if isinstance(user_rule, dict):
        # Runner currently only grants explicit exceptions from a deny-all cap.
        # Keeping a user's granular rule preserves any stricter deny/ask entries.
        return dict(user_rule)
    if isinstance(user_rule, str) and user_rule in _PERMISSION_ACTIONS:
        rank = {"deny": 0, "ask": 1, "allow": 2}
        return user_rule if rank[user_rule] <= rank[runner_action] else runner_action
    return runner_action


def _merge_permission_cap(existing: Any, runner_policy: dict[str, Any]) -> dict[str, Any]:
    """Merge Runner permissions as a capability ceiling, never an expansion."""
    original = _normalize_permission(existing)
    wildcard = runner_policy.get("*")

    if wildcard in _PERMISSION_ACTIONS:
        # A Runner wildcard is authoritative. Explicit Runner exceptions may only
        # restore capability that the user's original policy also permits.
        result: dict[str, Any] = {"*": wildcard}
        for key, runner_action in runner_policy.items():
            if key == "*":
                continue
            user_rule = original.get(key, original.get("*"))
            result[key] = _permission_intersection(user_rule, runner_action)
        return result

    result = dict(original)
    for key, runner_action in runner_policy.items():
        if runner_action == "deny":
            result[key] = "deny"
            continue
        user_rule = original.get(key, original.get("*"))
        result[key] = _permission_intersection(user_rule, runner_action)
    return result


def ensure_opencode_rules(root: Path) -> Path:
    """Create or extend the OpenCode project rule file."""
    return ensure_instruction_file(root, "AGENTS.md")
