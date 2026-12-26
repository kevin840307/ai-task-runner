"""Ordinary Project Chat execution service."""
from __future__ import annotations

import json
import re
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tool.chat_agent import (
    DEFAULT_CHAT_AGENT_TIMEOUT,
    chat_activity,
    chat_ask_envelope,
    chat_features,
    is_session_invalid_error,
    ensure_native_session,
    normalize_ask_request,
    pending_native_ask,
    resolve_native_ask,
    signal_chat_process,
)

from .chat_ask import MAX_PROMPT, MODEL_ASK_SOURCE, normalize_agent_questions
from .chat_service import ChatService


CHAT_AGENT_TIMEOUT_SECONDS = DEFAULT_CHAT_AGENT_TIMEOUT
CHAT_AGENT_WRAPPER_GRACE_SECONDS = 60
CHAT_AGENT_CANCEL_GRACE_SECONDS = 5
CHAT_AGENT_ERROR_CHARS = 4000

_CHAT_ASK_INSTRUCTION = (
    "Decide whether a clarification or a question for the user is needed. "
    "A direct request to ask the user a question counts as needing their answer. "
    "For that request, choose a topic and open the interactive question immediately. "
    "Use choices unless the user requests a different format. "
    "Do not answer a direct request to ask a question with a question written only in ordinary text. "
    "Whenever you need the user's answer, call the native `ask_user_question` tool (or equivalent) if available. "
    "If you cannot use the tool, your entire reply must be a ```chat_ask fenced JSON block. "
    "The Chat client renders the JSON as a form. Follow this schema: "
    '{"type":"chat_ask","questions":[{"id":"string","header":"string","question":"string",'
    '"kind":"choice|multi_choice|text","options":[{"value":"string","label":"string","description":"string"}]}]}. '
    "Write questions in the user's language. Choose one kind per question. Omit options for text, "
    "or provide 1 to 4 choices with optional descriptions. Wait for the answers before continuing. "
    "Reply in ordinary text when you do not need the user to answer."
)


_ASK_PREVIEW = re.compile(
    r'^\x60{3}chat_ask\b|^(?:\x60{3}json[^\S\n]*\n\s*)?\{\s*"type"\s*:\s*"chat_ask"',
    re.IGNORECASE,
)


_ASK_INVITATION = re.compile(
    r"^(?:(?:請|请|現在|现在|先|你可以|你能不能)\s*)*(?:(?:隨便|随便|任意|隨機|随机|直接|來|来)\s*)?"
    r"問我(?=\s|[一兩两幾几个個題题問问题些]|[，。！!？?、]|$)"
    r"|^(?:(?:please|can you|could you)\s+)?ask me(?:\s+(?:a|one|any|some|anything|something|\d+)\b|[.!?]|$)",
    re.IGNORECASE,
)


def _invited_plain_question(message: str, answer: str) -> list[dict[str, str]] | None:
    """Keep the Agent's question when an invitation gets an ordinary reply."""
    if not _ASK_INVITATION.match(message.strip().replace("问", "問")):
        return None
    lines = [line.strip() for line in answer.splitlines() if line.strip().endswith(("?", "？"))]
    if len(lines) != 1 or len(lines[0]) > MAX_PROMPT:
        return None
    question = lines[0]
    header = "提問" if re.search(r"[㐀-鿿]", question) else "Question"
    return [{"id": "question", "header": header, "question": question, "kind": "text"}]


def _chat_prompt(message: str, *, ask_enabled: bool = True) -> str:
    policy = _CHAT_ASK_INSTRUCTION if ask_enabled else (
        "Interactive Chat questions are disabled for this turn. Reply in ordinary text. "
        "Do not use the native user-question tool or return a chat_ask form."
    )
    if message.lstrip().startswith(("/", "@goal")):
        return message
    task_policy = (
        "Handle ordinary chat, skills and Agent requests normally. Do not create or launch Runner Tasks via tools. "
        "If the user might be asking for a Runner Task or Task List but the action or authorization is unclear, ask what they want. "
        "If they clearly ask for a Runner Task but their wording did not invoke it, ask them to confirm with "
        "'@task <request>' or '@task-list <request>'. Include '--run' after the command only if they also explicitly want it to start."
    )
    return message + "\n\n" + policy + "\n" + task_policy


class ChatTurnCancelled(RuntimeError):
    """The user explicitly stopped the active ordinary Chat turn."""


class ChatAgentService:
    """Coordinate one Agent turn without creating or touching Runner Tasks."""

    def __init__(
        self,
        repo_root: Path,
        *,
        runner: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).expanduser().resolve()
        self._runner = runner
        self._locks_guard = threading.Lock()
        self._locks: dict[tuple[str, str], threading.Lock] = {}
        self._turn_guard = threading.Lock()
        self._active_items: dict[tuple[str, str], str] = {}
        self._active_processes: dict[tuple[str, str, str], subprocess.Popen[str]] = {}
        self._active_native_sessions: dict[tuple[str, str, str], tuple[str, str]] = {}
        self._cancelled_turns: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._ask_resolution_guard = threading.Lock()
        self._ask_resolutions: set[tuple[str, str, str, str]] = set()

    def turn(
        self,
        project: Path,
        chat: ChatService,
        *,
        session_id: str,
        message: str,
        backend: str,
        model: str = "",
        mode: str = "auto",
        reasoning: str = "",
        ask_enabled: bool = True,
        request_id: str = "",
    ) -> dict[str, Any]:
        text = str(message or "").strip()
        if not text:
            raise ValueError("Chat message is empty")
        if mode not in {"read", "auto", "yolo"}:
            raise ValueError("Unsupported Chat mode")
        agent = str(backend or "").strip()
        if not agent:
            raise ValueError("Chat Agent is required")
        request = str(request_id or "").strip()
        if not request:
            raise ValueError("request_id is required")
        queued = chat.enqueue_turn(
            project,
            session_id,
            text,
            request_id=request,
            backend=agent,
            model=str(model or "").strip(),
            mode=mode,
            reasoning=str(reasoning or "").strip(),
            ask_enabled=ask_enabled,
        )
        key = self._turn_key(project, session_id)
        lock = self._lock_for(key)
        metadata = {
            "agent": agent,
            "model": str(model or "").strip(),
            "mode": mode,
            "reasoning": str(reasoning or "").strip(),
        }
        pending_ask = self._recover_stale_ask(project, chat, session_id)
        if isinstance(pending_ask, dict) and pending_ask.get("status") == "waiting":
            return {
                **queued,
                **metadata,
                "status": "waiting_ask",
                "busy": True,
                "waiting_ask": True,
            }
        if not lock.acquire(blocking=False):
            return {
                **queued,
                **metadata,
                "status": "queued",
                "busy": True,
            }
        try:
            return {
                **self._drain_locked(project, chat, session_id),
                **metadata,
                "queue_item_id": queued["queue_item_id"],
                "turn_id": queued["turn_id"],
                "duplicate": queued["duplicate"],
                "request_status": queued["request_status"],
            }
        finally:
            lock.release()

    def drain(
        self,
        project: Path,
        chat: ChatService,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        pending_ask = self._recover_stale_ask(project, chat, session_id)
        if isinstance(pending_ask, dict) and pending_ask.get("status") == "waiting":
            return {
                **chat.queue(project, session_id),
                "status": "waiting_ask",
                "busy": True,
                "waiting_ask": True,
            }
        key = self._turn_key(project, session_id)
        lock = self._lock_for(key)
        if not lock.acquire(blocking=False):
            return {**chat.queue(project, session_id), "status": "busy", "busy": True}
        try:
            return self._drain_locked(project, chat, session_id)
        finally:
            lock.release()

    def status(
        self,
        project: Path,
        chat: ChatService,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        key = self._turn_key(project, session_id)
        lock = self._lock_for(key)
        snapshot = chat.queue(project, session_id)
        pending_ask = self._recover_stale_ask(project, chat, session_id)
        waiting_ask = isinstance(pending_ask, dict) and pending_ask.get("status") == "waiting"
        busy = lock.locked() or waiting_ask
        dispatching = snapshot["dispatching"]
        with self._turn_guard:
            item_id = dispatching["queue_item_id"] if dispatching else ""
            execution_key = (*key, item_id)
            active_native = self._active_native_sessions.get(execution_key)
            cancelled_activity = self._cancelled_turns.get(execution_key)
        activity = cancelled_activity if cancelled_activity is not None else self._read_activity(project, active_native)
        return {
            **snapshot,
            "activity": activity,
            "status": "waiting_ask" if waiting_ask else ("busy" if lock.locked() else "idle"),
            "busy": busy,
            "waiting_ask": waiting_ask,
        }

    def cancel_turn(
        self,
        project: Path,
        chat: ChatService,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        pending = self._recover_stale_ask(project, chat, session_id)
        if isinstance(pending, dict) and pending.get("status") == "waiting":
            result = self._complete_ask(
                project, chat, session_id=session_id,
                ask_id=str(pending["ask_id"]),
                request_id=f"turn-cancel-{pending['ask_id']}",
                cancelled=True,
            )
            queue = self.drain(project, chat, session_id=session_id)
            return {**queue, "cancelled": result["ask"]["status"] == "cancelled", "duplicate": result["duplicate"]}

        active, duplicate, process = self._mark_turn_cancelled(project, session_id)
        if process is not None:
            signal_chat_process(process)
        return {
            **chat.queue(project, session_id),
            "status": "cancelling" if active else "idle",
            "busy": active,
            "cancelled": active,
            "duplicate": duplicate,
        }

    def _mark_turn_cancelled(
        self, project: Path, session_id: str, *, queue_item_id: str | None = None,
    ) -> tuple[bool, bool, subprocess.Popen[str] | None]:
        key = self._turn_key(project, session_id)
        with self._turn_guard:
            active_id = self._active_items.get(key)
            if not active_id or (queue_item_id is not None and active_id != queue_item_id):
                return False, False, None
            execution_key = (*key, active_id)
            duplicate = execution_key in self._cancelled_turns
            if not duplicate:
                native = self._active_native_sessions.get(execution_key)
                self._cancelled_turns[execution_key] = self._read_activity(project, native)
            return True, duplicate, self._active_processes.get(execution_key)

    @staticmethod
    def _read_activity(project: Path, native: tuple[str, str] | None) -> dict[str, Any]:
        if not native:
            return {}
        try:
            backend, session = native
            return chat_activity(backend, project, session)
        except Exception:
            # Visibility failures must never prevent stopping the Agent.
            return {}

    def _drain_locked(
        self,
        project: Path,
        chat: ChatService,
        session_id: str,
    ) -> dict[str, Any]:
        chat.recover_dispatching(project, session_id)
        session_key = self._turn_key(project, session_id)
        processed: list[str] = []
        cancelled: list[str] = []
        failure = ""
        while True:
            item = chat.claim_next(project, session_id)
            if item is None:
                break
            execution_key = (*session_key, str(item["queue_item_id"]))
            self._begin_execution(session_key, execution_key)
            cancelled_during_execution = False
            try:
                completed = self._execute_item(
                    project,
                    chat,
                    session_id,
                    item,
                    execution_key=execution_key,
                )
            except ChatTurnCancelled:
                completed = False
                cancelled_during_execution = True
            except Exception as exc:
                self._close_execution(session_key, execution_key)
                failure = str(exc) or exc.__class__.__name__
                ask_cleanup_error = self._cancel_failed_turn_native_ask(
                    project,
                    chat,
                    session_id=session_id,
                    turn_id=str(item["turn_id"]),
                )
                if ask_cleanup_error:
                    failure += f"\nNative Ask cleanup: {ask_cleanup_error}"
                chat.append_message(
                    project,
                    session_id,
                    "system",
                    f"Agent error: {failure}",
                    turn_id=str(item["turn_id"]),
                )
                chat.complete_queue_item(
                    project,
                    session_id,
                    item["queue_item_id"],
                    outcome="failed",
                )
                break
            stopped_activity = self._close_execution(session_key, execution_key)
            was_cancelled = cancelled_during_execution or stopped_activity is not None
            if not completed and not was_cancelled:
                return {
                    **chat.queue(project, session_id),
                    "status": "waiting_ask",
                    "busy": True,
                    "waiting_ask": True,
                    "processed": processed,
                    "cancelled": cancelled,
                    "error": "",
                }
            if was_cancelled:
                if not completed:
                    pending = chat.ask(project, session_id).get("ask")
                    if pending and pending["turn_id"] == item["turn_id"] and pending["status"] == "waiting":
                        chat.cancel_ask(
                            project, session_id, pending["ask_id"], request_id=f"turn-cancel-{pending['ask_id']}",
                        )
                if not completed and stopped_activity:
                    preview = str(stopped_activity.get("text") or "").strip()
                    if preview and not _ASK_PREVIEW.match(preview):
                        chat.append_message(
                            project,
                            session_id,
                            "assistant",
                            preview,
                            turn_id=str(item["turn_id"]),
                            activity=stopped_activity.get("details"),
                        )
                chat.append_message(
                    project,
                    session_id,
                    "system",
                    "Agent turn cancelled.",
                    turn_id=str(item["turn_id"]),
                )
                chat.complete_queue_item(
                    project,
                    session_id,
                    item["queue_item_id"],
                    outcome="cancelled",
                )
                cancelled.append(item["queue_item_id"])
                continue
            chat.complete_queue_item(project, session_id, item["queue_item_id"])
            processed.append(item["queue_item_id"])
        return {
            **chat.queue(project, session_id),
            "status": "error" if failure else "idle",
            "busy": False,
            "processed": processed,
            "cancelled": cancelled,
            "error": failure,
        }

    def _execute_item(
        self,
        project: Path,
        chat: ChatService,
        session_id: str,
        item: dict[str, Any],
        *,
        execution_key: tuple[str, str, str],
    ) -> bool:
        agent = str(item.get("backend") or "").strip()
        if not agent:
            raise ValueError("Queued Chat turn is missing Agent")
        mode = str(item.get("mode") or "auto")
        if mode not in {"read", "auto", "yolo"}:
            raise ValueError("Queued Chat turn has unsupported mode")
        model = str(item.get("model") or "").strip()
        reasoning = str(item.get("reasoning") or "").strip()
        turn_id = str(item["turn_id"])
        if chat.turn_message(project, session_id, turn_id, "assistant") is not None:
            return True
        prompt = str(item["content"])
        previous_session = chat.agent_session(project, session_id, agent)
        chat.append_message(
            project,
            session_id,
            "user",
            prompt,
            turn_id=turn_id,
        )
        ask = chat.ask(project, session_id).get("ask")
        if ask and ask["turn_id"] == turn_id:
            if ask["status"] == "cancelled":
                raise ChatTurnCancelled()
            if ask["status"] in {"waiting", "resolving"}:
                return False
        ask_replies = item.get("ask_replies") or []
        if ask_replies:
            answers = json.dumps(ask_replies[-1:] if previous_session else ask_replies, ensure_ascii=False)
            continuation = "Continue the original request using these answers the user submitted:\n" + answers
            prompt = continuation if previous_session else prompt + "\n\n" + continuation
        ask_enabled = item.get("ask_enabled", True)
        prompt = _chat_prompt(prompt, ask_enabled=ask_enabled)
        features = chat_features(agent, project)
        native_bridge = bool(
            features.ask
            and str(features.ask_transport or "").strip()
        )
        used_session = previous_session
        try:
            if native_bridge:
                native_session = ensure_native_session(
                    agent,
                    project,
                    previous_session,
                )
                if not native_session:
                    raise RuntimeError(
                        f"{agent} native Ask requires a stable Agent session"
                    )
                used_session = native_session
                chat.set_agent_session(project, session_id, agent, native_session)
                with self._turn_guard:
                    self._active_native_sessions[execution_key] = (agent, native_session)
                result = self._run_with_native_ask_bridge(
                    project,
                    chat,
                    session_id,
                    item,
                    prompt=prompt,
                    backend=agent,
                    model=model,
                    mode=mode,
                    reasoning=reasoning,
                    native_session=native_session,
                    execution_key=execution_key,
                )
            else:
                result = self._invoke_runner(
                    execution_key,
                    project=project,
                    backend=agent,
                    model=model,
                    mode=mode,
                    reasoning=reasoning,
                    session_id=previous_session,
                    prompt=prompt,
                )
        except Exception as exc:
            if used_session and is_session_invalid_error(str(exc)):
                chat.clear_agent_session(
                    project,
                    session_id,
                    agent,
                    expected_agent_session_id=used_session,
                )
                detail = str(exc).strip() or "Agent session is unavailable"
                raise RuntimeError(
                    detail
                    + "\nSaved Agent session was cleared; retry this Chat turn "
                    "to start a fresh Agent session."
                ) from exc
            raise
        answer = str(result.get("text") or "").strip()
        if not answer:
            raise RuntimeError("Chat Agent returned an empty response")
        next_session = str(
            result.get("session_id")
            or (native_session if native_bridge else previous_session)
        ).strip()
        if next_session:
            chat.set_agent_session(project, session_id, agent, next_session)
        form = chat_ask_envelope(answer)
        raw_questions = form["questions"] if form is not None else None
        if form is None and ask_enabled and not ask_replies:
            current_ask = chat.ask(project, session_id).get("ask")
            if not current_ask or current_ask["turn_id"] != turn_id:
                raw_questions = _invited_plain_question(str(item["content"]), answer)
        if raw_questions is not None:
            questions = normalize_agent_questions(raw_questions)
            if ask_enabled:
                chat.create_ask(
                    project, session_id,
                    request_id=f"agent-form-{turn_id}-{len(ask_replies)}",
                    turn_id=turn_id,
                    source=MODEL_ASK_SOURCE,
                    questions=questions,
                )
                return False
            answer = "\n\n".join(question["prompt"] for question in questions)
        chat.append_message(
            project,
            session_id,
            "assistant",
            answer,
            turn_id=turn_id,
            activity=result.get("activity"),
        )
        return True

    @staticmethod
    def _native_request_id(payload: dict[str, Any]) -> str:
        return str(
            payload.get("id")
            or payload.get("questionID")
            or payload.get("questionId")
            or payload.get("requestID")
            or payload.get("requestId")
            or ""
        ).strip()

    def _run_with_native_ask_bridge(
        self,
        project: Path,
        chat: ChatService,
        session_id: str,
        item: dict[str, Any],
        *,
        prompt: str,
        backend: str,
        model: str,
        mode: str,
        reasoning: str,
        native_session: str,
        execution_key: tuple[str, str, str],
    ) -> dict[str, Any]:
        result_box: dict[str, Any] = {}
        done = threading.Event()

        def worker() -> None:
            try:
                result_box["value"] = self._invoke_runner(
                    execution_key,
                    project=project,
                    backend=backend,
                    model=model,
                    mode=mode,
                    reasoning=reasoning,
                    session_id=native_session,
                    prompt=prompt,
                )
            except BaseException as exc:  # hand back to the owning Chat turn
                result_box["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(
            target=worker,
            name=f"chat-{backend}-turn",
            daemon=True,
        )
        thread.start()
        seen: set[str] = set()
        bridge_error: Exception | None = None
        while not done.wait(0.5):
            if self._is_turn_cancelled(execution_key):
                continue
            try:
                payload = pending_native_ask(
                    backend,
                    project,
                    native_session,
                )
            except Exception:
                # Discovery can be transient while the native client/server changes
                # state. The owning Agent process retains its own timeout/cleanup.
                continue
            if not isinstance(payload, dict) or self._is_turn_cancelled(execution_key):
                continue
            native_request = self._native_request_id(payload)
            if not native_request or native_request in seen:
                continue
            try:
                if not item.get("ask_enabled", True):
                    resolve_native_ask(backend, project, native_session, payload, None, cancelled=True)
                    seen.add(native_request)
                    continue
                questions = normalize_ask_request(backend, payload)
                ask_request = "native-" + uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{backend}:{native_session}:{native_request}",
                ).hex
                published = chat.create_ask(
                    project,
                    session_id,
                    request_id=ask_request,
                    turn_id=str(item.get("turn_id") or ask_request),
                    questions=questions,
                    source="native",
                    backend=backend,
                    agent_session_id=native_session,
                    native_request_id=native_request,
                )
                if published.get("deferred"):
                    continue
                seen.add(native_request)
            except Exception as exc:
                bridge_error = exc
                try:
                    resolve_native_ask(
                        backend,
                        project,
                        native_session,
                        payload,
                        None,
                        cancelled=True,
                    )
                except Exception:
                    pass
                seen.add(native_request)

        thread.join(timeout=1)
        if self._is_turn_cancelled(execution_key):
            raise ChatTurnCancelled()
        error = result_box.get("error")
        if isinstance(error, BaseException):
            raise error
        if bridge_error is not None:
            raise RuntimeError(
                f"Native Ask bridge failed: {bridge_error}"
            ) from bridge_error
        value = result_box.get("value")
        if not isinstance(value, dict):
            raise RuntimeError("Chat Agent returned invalid result")
        return value

    def _resolution_key(
        self,
        project: Path,
        session_id: str,
        ask_id: str,
        request_id: str,
    ) -> tuple[str, str, str, str]:
        return (
            str(project.resolve()),
            str(session_id),
            str(ask_id),
            str(request_id),
        )

    def _recover_stale_ask(
        self,
        project: Path,
        chat: ChatService,
        session_id: str,
    ) -> dict[str, Any] | None:
        pending = chat.ask(project, session_id).get("ask")
        if not isinstance(pending, dict):
            return pending
        if pending.get("status") == "resolving":
            context = chat.ask_context(
                project,
                session_id,
                str(pending.get("ask_id") or ""),
            )
            key = self._resolution_key(
                project,
                session_id,
                context["ask_id"],
                str(context.get("answer_request_id") or ""),
            )
            with self._ask_resolution_guard:
                active = key in self._ask_resolutions
            if active:
                return pending
            pending = chat.recover_ask_resolution(
                project,
                session_id,
                context["ask_id"],
            ).get("ask")
        if (
            isinstance(pending, dict)
            and pending.get("status") == "waiting"
            and float(pending.get("expires_at") or 0.0) > 0.0
            and float(pending["expires_at"]) <= time.time()
        ):
            request_id = f"timeout-{pending['ask_id']}"
            result = self._complete_ask(
                project,
                chat,
                session_id=session_id,
                ask_id=str(pending["ask_id"]),
                request_id=request_id,
                cancelled=True,
            )
            if not result.get("duplicate"):
                chat.append_message(
                    project,
                    session_id,
                    "system",
                    "Ask timed out; the pending Agent question was cancelled.",
                )
            return result.get("ask")
        return pending

    def _cancel_failed_turn_native_ask(
        self,
        project: Path,
        chat: ChatService,
        *,
        session_id: str,
        turn_id: str,
    ) -> str:
        """Cancel only the stale Native Ask owned by a failed Agent turn."""
        pending = chat.ask(project, session_id).get("ask")
        if (
            not isinstance(pending, dict)
            or pending.get("status") != "waiting"
            or str(pending.get("turn_id") or "") != str(turn_id or "")
            or str(pending.get("source") or "") != "native"
        ):
            return ""

        ask_id = str(pending.get("ask_id") or "")
        request_id = f"failed-turn-{ask_id}"
        try:
            self._complete_ask(
                project,
                chat,
                session_id=session_id,
                ask_id=ask_id,
                request_id=request_id,
                cancelled=True,
            )
            return ""
        except Exception as native_error:
            # The owning Agent turn has already failed. If its native bridge died
            # first, do not leave the durable UI Ask blocking this Chat for hours.
            current = chat.ask(project, session_id).get("ask")
            if (
                not isinstance(current, dict)
                or str(current.get("ask_id") or "") != ask_id
                or current.get("status") in {"answered", "cancelled"}
            ):
                return ""
            if current.get("status") != "waiting":
                return str(native_error)
            try:
                chat.cancel_ask(
                    project,
                    session_id,
                    ask_id,
                    request_id=request_id + "-durable",
                )
                return ""
            except Exception as durable_error:
                return (
                    f"{native_error}; durable cancel failed: {durable_error}"
                )

    def complete_ask(
        self,
        project: Path,
        chat: ChatService,
        *,
        session_id: str,
        ask_id: str,
        request_id: str,
        answers: Any = None,
        cancelled: bool = False,
    ) -> dict[str, Any]:
        self._recover_stale_ask(project, chat, session_id)
        return self._complete_ask(
            project,
            chat,
            session_id=session_id,
            ask_id=ask_id,
            request_id=request_id,
            answers=answers,
            cancelled=cancelled,
        )

    def _complete_ask(
        self,
        project: Path,
        chat: ChatService,
        *,
        session_id: str,
        ask_id: str,
        request_id: str,
        answers: Any = None,
        cancelled: bool = False,
    ) -> dict[str, Any]:
        key = self._resolution_key(
            project,
            session_id,
            ask_id,
            request_id,
        )
        with self._ask_resolution_guard:
            owned = key not in self._ask_resolutions
            if owned:
                self._ask_resolutions.add(key)
        try:
            started = chat.begin_ask_resolution(
                project,
                session_id,
                ask_id,
                answers,
                request_id=request_id,
                cancelled=cancelled,
            )
            if started.get("duplicate"):
                return started
            stopping = False
            if cancelled:
                item = chat.queue(project, session_id).get("dispatching")
                if item and item["turn_id"] == started["ask"]["turn_id"]:
                    stopping, _, process = self._mark_turn_cancelled(
                        project, session_id, queue_item_id=item["queue_item_id"],
                    )
                    if process is not None:
                        signal_chat_process(process)
            try:
                self.resolve_ask(
                    project,
                    chat,
                    session_id=session_id,
                    ask_id=ask_id,
                    cancelled=cancelled,
                )
            except Exception:
                if not stopping:
                    chat.abort_ask_resolution(project, session_id, ask_id, request_id=request_id)
                    raise
            return chat.finish_ask_resolution(project, session_id, ask_id, request_id=request_id)
        finally:
            if owned:
                with self._ask_resolution_guard:
                    self._ask_resolutions.discard(key)

    def resolve_ask(
        self,
        project: Path,
        chat: ChatService,
        *,
        session_id: str,
        ask_id: str,
        cancelled: bool = False,
    ) -> None:
        context = chat.ask_context(project, session_id, ask_id)
        if context.get("source") != "native":
            return
        backend = str(context.get("backend") or "").strip()
        native_session = str(
            context.get("agent_session_id") or ""
        ).strip()
        native_request = str(
            context.get("native_request_id") or ""
        ).strip()
        if not backend or not native_session or not native_request:
            raise RuntimeError("Native Ask context is incomplete")
        payload = pending_native_ask(
            backend,
            project,
            native_session,
        )
        if not isinstance(payload, dict):
            if cancelled:
                return
            raise RuntimeError(
                "Native Ask is no longer pending in the Agent service"
            )
        if self._native_request_id(payload) != native_request:
            if cancelled:
                return
            raise RuntimeError(
                "Native Ask request no longer matches the durable Chat state"
            )
        resolve_native_ask(
            backend,
            project,
            native_session,
            payload,
            context.get("answers"),
            cancelled=cancelled,
        )

    @staticmethod
    def _turn_key(project: Path, session_id: str) -> tuple[str, str]:
        return (str(project.resolve()), str(session_id))

    def _begin_execution(
        self,
        session_key: tuple[str, str],
        execution_key: tuple[str, str, str],
    ) -> None:
        with self._turn_guard:
            self._active_items[session_key] = execution_key[2]

    def _close_execution(
        self,
        session_key: tuple[str, str],
        execution_key: tuple[str, str, str],
    ) -> dict[str, Any] | None:
        with self._turn_guard:
            cancelled = self._cancelled_turns.pop(execution_key, None)
            if self._active_items.get(session_key) == execution_key[2]:
                self._active_items.pop(session_key, None)
            self._active_processes.pop(execution_key, None)
            self._active_native_sessions.pop(execution_key, None)
            return cancelled

    def _invoke_runner(
        self,
        execution_key: tuple[str, str, str],
        **kwargs: Any,
    ) -> dict[str, Any]:
        if self._is_turn_cancelled(execution_key):
            raise ChatTurnCancelled()
        if self._runner is None:
            result = self._run_tool(execution_key=execution_key, **kwargs)
        else:
            result = self._runner(**kwargs)
        if self._is_turn_cancelled(execution_key):
            raise ChatTurnCancelled()
        return result

    def _is_turn_cancelled(self, key: tuple[str, str, str]) -> bool:
        with self._turn_guard:
            return key in self._cancelled_turns

    def _lock_for(self, key: tuple[str, str]) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def _run_tool(
        self,
        *,
        execution_key: tuple[str, str, str],
        project: Path,
        backend: str,
        model: str,
        mode: str,
        reasoning: str,
        session_id: str,
        prompt: str,
    ) -> dict[str, Any]:
        command = [
            sys.executable,
            str(self.repo_root / "tool" / "chat_agent.py"),
            "--project-root",
            str(project),
            "--backend",
            backend,
            "--mode",
            mode,
            "--timeout",
            str(CHAT_AGENT_TIMEOUT_SECONDS),
        ]
        if model:
            command.extend(["--model", model])
        if reasoning:
            command.extend(["--reasoning", reasoning])
        if session_id:
            command.extend(["--session", session_id])
        options: dict[str, Any] = {
            "cwd": self.repo_root,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "encoding": "utf-8",
        }
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        process = subprocess.Popen(command, **options)
        with self._turn_guard:
            self._active_processes[execution_key] = process
            cancel_now = execution_key in self._cancelled_turns
        if cancel_now:
            signal_chat_process(process)
        try:
            stdout, stderr = process.communicate(
                input=prompt,
                timeout=CHAT_AGENT_TIMEOUT_SECONDS + CHAT_AGENT_WRAPPER_GRACE_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            signal_chat_process(process)
            try:
                process.communicate(timeout=CHAT_AGENT_CANCEL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            raise RuntimeError(
                f"Chat Agent timed out after {CHAT_AGENT_TIMEOUT_SECONDS} seconds"
            ) from exc
        finally:
            with self._turn_guard:
                if self._active_processes.get(execution_key) is process:
                    self._active_processes.pop(execution_key, None)

        if self._is_turn_cancelled(execution_key):
            raise ChatTurnCancelled()
        raw = stdout.strip()
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            detail = stderr.strip() or raw or f"exit {process.returncode}"
            raise RuntimeError(
                f"Chat Agent returned invalid output: {detail[-CHAT_AGENT_ERROR_CHARS:]}"
            ) from exc
        if process.returncode or payload.get("error"):
            detail = str(
                payload.get("error")
                or stderr
                or f"exit {process.returncode}"
            ).strip()
            detail = detail or "Chat Agent failed"
            raise RuntimeError(detail[-CHAT_AGENT_ERROR_CHARS:])
        if not isinstance(payload, dict):
            raise RuntimeError("Chat Agent returned invalid result")
        return payload
