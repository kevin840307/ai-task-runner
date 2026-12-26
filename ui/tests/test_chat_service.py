from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from runner.agent import ChatFeatureSpec
from ui.agent_capability_service import AgentCapabilityService
from ui.agent_settings_service import AgentSettingsService
from ui.chat_agent_service import (
    CHAT_AGENT_CANCEL_GRACE_SECONDS,
    CHAT_AGENT_TIMEOUT_SECONDS,
    CHAT_AGENT_WRAPPER_GRACE_SECONDS,
    ChatAgentService,
    _chat_prompt,
)
from ui.chat_service import ChatService, STATE_VERSION
from ui.server import UIServer
from ui.task_draft_service import TaskDraftService


@pytest.fixture
def chat_without_native_ask(monkeypatch):
    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(),
    )


def test_project_chat_sessions_are_durable_and_separate_from_runner_history(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    legacy = project / ".ai-task-runner" / "ui" / "messages.jsonl"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        json.dumps({"role": "user", "content": "runner task history"}) + "\n",
        encoding="utf-8",
    )

    service = ChatService()
    first = service.sessions(project)
    first_id = first["active_session_id"]
    created = service.create_session(project, title="Design", request_id="create-1")
    second_id = created["session_id"]
    repeated = service.create_session(project, title="ignored", request_id="create-1")

    assert repeated["session_id"] == second_id
    assert len(repeated["sessions"]) == 2

    first_message = service.append_message(project, first_id, "user", "normal chat")
    second_message = service.append_message(project, second_id, "assistant", "separate session")
    assert first_message["message_id"].startswith("msg-")
    assert second_message["message_id"].startswith("msg-")
    assert [row["content"] for row in service.messages(project, first_id)["messages"]] == [
        "normal chat"
    ]
    assert [row["content"] for row in service.messages(project, second_id)["messages"]] == [
        "separate session"
    ]
    assert "runner task history" not in json.dumps(service.messages(project, first_id))
    assert "runner task history" in legacy.read_text(encoding="utf-8")

    restarted = ChatService()
    snapshot = restarted.sessions(project)
    assert snapshot["active_session_id"] == second_id
    assert len(snapshot["sessions"]) == 2
    assert restarted.messages(project, second_id)["messages"][0]["content"] == "separate session"


def test_chat_title_uses_first_user_prompt_until_manually_named(tmp_path: Path) -> None:
    chat = ChatService()
    session_id = chat.sessions(tmp_path)["active_session_id"]
    chat.append_message(tmp_path, session_id, "assistant", "An opening question?")
    assert chat.messages(tmp_path, session_id)["title"] == "New Chat"
    chat.append_message(tmp_path, session_id, "user", "First\n\n  prompt")
    chat.append_message(tmp_path, session_id, "user", "Second prompt")
    assert ChatService().messages(tmp_path, session_id)["title"] == "First prompt"
    chat.rename_session(tmp_path, session_id, "New Chat")
    chat.append_message(tmp_path, session_id, "user", "Later prompt")
    assert ChatService().messages(tmp_path, session_id)["title"] == "New Chat"

    named = chat.create_session(tmp_path, title="Manual name", request_id="named")["session_id"]
    chat.append_message(tmp_path, named, "user", "Regular prompt")
    assert chat.messages(tmp_path, named)["title"] == "Manual name"


def test_chat_legacy_default_title_is_backfilled_from_first_prompt(tmp_path: Path) -> None:
    chat = ChatService()
    session_id = chat.sessions(tmp_path)["active_session_id"]
    chat.append_message(tmp_path, session_id, "user", "長" * 100)
    path = tmp_path / ".ai-task-runner" / "ui" / "chat" / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    del state["sessions"][0]["title_pending"]
    state["sessions"][0]["title"] = "New Chat"
    path.write_text(json.dumps(state), encoding="utf-8")
    assert ChatService().sessions(tmp_path)["sessions"][0]["title"] == "長" * 79 + "…"


def test_chat_activity_only_reads_the_current_native_process(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "ui.chat_agent_service.chat_activity", lambda *_: {"owner_pid": 10, "text": "Native reply"},
    )
    native = ("qwen", "resumed-session")
    assert ChatAgentService._read_activity(tmp_path, native, SimpleNamespace(pid=11)) == {}
    assert ChatAgentService._read_activity(tmp_path, native, None) == {}
    assert ChatAgentService._read_activity(tmp_path, native, SimpleNamespace(pid=10)) == {"text": "Native reply"}


def test_chat_server_reopen_does_not_touch_runner_runtime_state(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()

    runtime = project / ".ai-task-runner"
    runtime.mkdir()
    sentinels = {
        runtime / "state.json": '{"run_id":"runner-sentinel","completed":false}\n',
        runtime / "runner-process.json": '{"supervisor_pid":12345,"worker_pid":12346}\n',
        runtime / "stop.request": "keep-runner-stop-request\n",
    }
    for path, content in sentinels.items():
        path.write_text(content, encoding="utf-8")

    first = UIServer(repo, "127.0.0.1", 0)
    try:
        session_id = first.state.chat_service.sessions(project)["active_session_id"]
        first.state.chat_service.append_message(
            project,
            session_id,
            "user",
            "ordinary chat survives server reopen",
        )
    finally:
        first.server_close()

    reopened = UIServer(repo, "127.0.0.1", 0)
    try:
        assert reopened.state.chat_service.sessions(project)["active_session_id"] == session_id
        assert reopened.state.chat_service.messages(project, session_id)["messages"][0]["content"] == (
            "ordinary chat survives server reopen"
        )
        for path, content in sentinels.items():
            assert path.read_text(encoding="utf-8") == content
    finally:
        reopened.server_close()


def test_project_chat_session_lifecycle_never_leaves_project_without_a_chat(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    service = ChatService()

    first_id = service.sessions(project)["active_session_id"]
    second = service.create_session(project, request_id="create-2")
    second_id = second["session_id"]
    renamed = service.rename_session(project, second_id, "Implementation")
    assert next(
        row for row in renamed["sessions"] if row["session_id"] == second_id
    )["title"] == "Implementation"

    selected = service.select_session(project, first_id)
    assert selected["active_session_id"] == first_id

    after_first_delete = service.delete_session(project, first_id)
    assert after_first_delete["active_session_id"] == second_id
    assert [row["session_id"] for row in after_first_delete["sessions"]] == [second_id]

    after_last_delete = service.delete_session(project, second_id)
    assert len(after_last_delete["sessions"]) == 1
    assert after_last_delete["active_session_id"] != second_id
    assert after_last_delete["sessions"][0]["title"] == "New Chat"


def test_project_chat_rejects_invalid_ids_and_corrupt_state(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    service = ChatService()
    service.sessions(project)

    try:
        service.messages(project, "../../escape")
    except ValueError as exc:
        assert "session_id" in str(exc)
    else:
        raise AssertionError("invalid session id was accepted")

    state_file = project / ".ai-task-runner" / "ui" / "chat" / "state.json"
    state_file.write_text("{broken", encoding="utf-8")
    try:
        service.sessions(project)
    except ValueError as exc:
        assert "Chat state is invalid" in str(exc)
    else:
        raise AssertionError("corrupt chat state was silently replaced")


def _json_request(url: str, *, method: str = "GET", body: dict | None = None) -> dict:
    payload = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        method=method,
        headers={"Content-Type": "application/json"} if payload is not None else {},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def test_project_chat_session_api_uses_existing_ui_server(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()

    server = UIServer(repo, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.port}"
    project_query = urllib.parse.quote(str(project))

    try:
        initial = _json_request(f"{base}/api/chat/sessions?project={project_query}")
        assert len(initial["sessions"]) == 1

        created = _json_request(
            f"{base}/api/chat/session/create",
            method="POST",
            body={
                "project": str(project),
                "title": "API Chat",
                "request_id": "api-create-1",
            },
        )
        session_id = created["session_id"]
        assert session_id != initial["active_session_id"]

        repeated = _json_request(
            f"{base}/api/chat/session/create",
            method="POST",
            body={
                "project": str(project),
                "title": "ignored",
                "request_id": "api-create-1",
            },
        )
        assert repeated["session_id"] == session_id
        assert len(repeated["sessions"]) == 2

        server.state.chat_service.append_message(project, session_id, "assistant", "hello")
        messages = _json_request(
            f"{base}/api/chat/messages?project={project_query}&session_id={session_id}"
        )
        assert messages["session_id"] == session_id
        assert [row["content"] for row in messages["messages"]] == ["hello"]

        renamed = _json_request(
            f"{base}/api/chat/session/rename",
            method="POST",
            body={"project": str(project), "session_id": session_id, "title": "Renamed"},
        )
        assert any(
            row["session_id"] == session_id and row["title"] == "Renamed"
            for row in renamed["sessions"]
        )

        server.state.task_drafts = TaskDraftService(
            repo,
            runner=lambda **kwargs: {
                "draft": {
                    "title": "Delete with Chat",
                    "items": [{"title": "A", "prompt": "Do A"}],
                }
            },
        )
        transient = server.state.task_drafts.generate(
            project,
            spec="delete this session draft",
            draft_mode="single",
            backend="qwen",
            workflow="workflow.yaml",
            request_id="delete-session-draft",
            session_id=session_id,
        )
        deleted = _json_request(
            f"{base}/api/chat/session/delete",
            method="POST",
            body={"project": str(project), "session_id": session_id},
        )
        assert all(row["session_id"] != session_id for row in deleted["sessions"])
        with pytest.raises(ValueError, match="no longer available"):
            server.state.task_drafts.get(
                project,
                transient["draft_id"],
                session_id=session_id,
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)



def test_chat_event_feed_is_durable_cursor_based_and_session_scoped(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    chat = ChatService()
    first = chat.sessions(project)["active_session_id"]
    second = chat.create_session(project, request_id="events-second")["session_id"]

    message = chat.append_message(project, first, "user", "hello")
    queued = chat.enqueue_turn(
        project,
        first,
        "work",
        request_id="events-turn",
        backend="qwen",
    )
    ask = chat.create_ask(
        project,
        first,
        request_id="events-ask",
        turn_id=queued["turn_id"],
        questions=[{"id": "ok", "question": "Continue?", "options": ["yes", "no"]}],
    )
    chat.cancel_ask(project, first, ask["ask"]["ask_id"], request_id="events-cancel")
    claimed = chat.claim_next(project, first)
    assert claimed is not None
    chat.complete_queue_item(project, first, queued["queue_item_id"])

    snapshot = ChatService().events(project, first, after=0)
    assert snapshot["cursor"] >= 8
    assert snapshot["reset_required"] is False
    assert [row["type"] for row in snapshot["events"]] == [
        "message_completed",
        "queue_updated",
        "message_completed",
        "ask_requested",
        "ask_resolved",
        "queue_updated",
        "queue_updated",
        "turn_completed",
    ]
    assert snapshot["events"][0]["payload"]["message_id"] == message["message_id"]
    cursor = snapshot["cursor"]
    assert ChatService().events(project, first, after=cursor)["events"] == []
    assert ChatService().events(project, second, after=0)["events"] == []

    state_file = project / ".ai-task-runner" / "ui" / "chat" / "state.json"
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["version"] == STATE_VERSION
    first_state = next(row for row in raw["sessions"] if row["session_id"] == first)
    assert first_state["event_seq"] == cursor
    assert first_state["events"][-1]["type"] == "turn_completed"


def test_chat_event_feed_http_contract(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()
    server = UIServer(repo, "127.0.0.1", 0)
    session_id = server.state.chat_service.sessions(project)["active_session_id"]
    server.state.chat_service.append_message(project, session_id, "assistant", "event reply")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        project_query = urllib.parse.quote(str(project))
        value = _json_request(
            f"http://127.0.0.1:{server.port}/api/chat/events"
            f"?project={project_query}&session_id={session_id}&after=0"
        )
        assert value["session_id"] == session_id
        assert value["cursor"] == 1
        assert value["events"][0]["type"] == "message_completed"
        assert "content" not in value["events"][0]["payload"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_chat_agent_turn_is_separate_from_runner_history_and_reuses_agent_session(
    tmp_path: Path, chat_without_native_ask,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    calls: list[dict] = []

    def fake_runner(**kwargs):
        calls.append(dict(kwargs))
        return {
            "text": "reply-" + str(len(calls)),
            "session_id": kwargs.get("session_id") or "agent-session-1",
        }

    chat = ChatService()
    service = ChatAgentService(repo, runner=fake_runner)
    session_id = chat.sessions(project)["active_session_id"]

    service.turn(
        project, chat, session_id=session_id, message="hello",
        backend="qwen", model="model-a", mode="auto", reasoning="high",
        request_id="continuity-1",
    )
    service.turn(
        project, chat, session_id=session_id, message="again",
        backend="qwen", model="model-a", mode="auto", reasoning="high",
        request_id="continuity-2",
    )

    assert [row["content"] for row in chat.messages(project, session_id)["messages"]] == [
        "hello", "reply-1", "again", "reply-2"
    ]
    assert calls[0]["session_id"] == ""
    assert calls[1]["session_id"] == "agent-session-1"
    assert calls[0]["reasoning"] == "high"
    assert calls[1]["reasoning"] == "high"
    assert not (project / ".ai-task-runner" / "ui" / "messages.jsonl").exists()


def test_chat_agent_session_resets_when_project_agent_changes(
    tmp_path: Path, chat_without_native_ask,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    seen: list[tuple[str, str]] = []

    def fake_runner(**kwargs):
        seen.append((kwargs["backend"], kwargs["session_id"]))
        return {"text": "ok", "session_id": kwargs["backend"] + "-session"}

    chat = ChatService()
    service = ChatAgentService(repo, runner=fake_runner)
    session_id = chat.sessions(project)["active_session_id"]

    service.turn(project, chat, session_id=session_id, message="a", backend="qwen", mode="auto", request_id="switch-1")
    service.turn(project, chat, session_id=session_id, message="b", backend="opencode", mode="auto", request_id="switch-2")
    service.turn(project, chat, session_id=session_id, message="c", backend="opencode", mode="auto", request_id="switch-3")

    assert seen == [
        ("qwen", ""),
        ("opencode", ""),
        ("opencode", "opencode-session"),
    ]



def test_project_chat_turn_http_uses_project_preferences_without_runner_task(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()

    runtime = project / ".ai-task-runner"
    runtime.mkdir()
    runtime_sentinels = {
        runtime / "state.json": '{"run_id":"active-runner-task","completed":false}\n',
        runtime / "runner-process.json": '{"supervisor_pid":12345,"worker_pid":12346}\n',
        runtime / "stop.request": "runner-owned-stop-state\n",
    }
    for path, content in runtime_sentinels.items():
        path.write_text(content, encoding="utf-8")

    calls: list[dict] = []

    def fake_runner(**kwargs):
        calls.append(dict(kwargs))
        return {"text": "http reply", "session_id": "native-session"}

    server = UIServer(repo, "127.0.0.1", 0)
    server.state.chat_agent = ChatAgentService(repo, runner=fake_runner)
    server.state.project_preferences.update(project, {
        "agent": "opencode",
        "model": "provider/model-a",
        "mode": "read",
    })
    session_id = server.state.chat_service.sessions(project)["active_session_id"]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        response = _json_request(
            f"http://127.0.0.1:{server.port}/api/chat/turn",
            method="POST",
            body={
                "project": str(project),
                "session_id": session_id,
                "message": "normal chat",
                "request_id": "http-normal-chat-1",
            },
        )
        assert response["agent"] == "opencode"
        assert response["model"] == "provider/model-a"
        assert response["mode"] == "read"
        assert calls[0]["backend"] == "opencode"
        assert calls[0]["model"] == "provider/model-a"
        assert calls[0]["mode"] == "read"
        assert [row["content"] for row in server.state.chat_service.messages(project, session_id)["messages"]] == [
            "normal chat", "http reply"
        ]
        assert not (project / ".ai-task-runner" / "ui" / "messages.jsonl").exists()
        assert server.state.project_preferences.get(project)["chat_ask_enabled"] is True
        server.state.project_preferences.update(project, {"chat_ask_enabled": False})
        _json_request(
            f"http://127.0.0.1:{server.port}/api/chat/turn",
            method="POST",
            body={"project": str(project), "session_id": session_id, "message": "quiet turn", "request_id": "quiet-turn"},
        )
        assert calls[-1]["prompt"] == _chat_prompt("quiet turn", ask_enabled=False)
        assert server.state.chat_service.ask(project, session_id)["ask"] is None

        server.state.chat_agent = ChatAgentService(
            repo,
            runner=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("chat backend unavailable")),
        )
        failed = _json_request(
            f"http://127.0.0.1:{server.port}/api/chat/turn",
            method="POST",
            body={
                "project": str(project),
                "session_id": session_id,
                "message": "failing ordinary chat",
                "request_id": "http-normal-chat-failure-1",
            },
        )
        assert failed["status"] == "error"
        assert failed["error"] == "chat backend unavailable"
        for path, content in runtime_sentinels.items():
            assert path.read_text(encoding="utf-8") == content
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)



def test_agent_capability_service_caches_native_projection(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    calls = 0

    def fake_catalog(root, backend):
        nonlocal calls
        calls += 1
        assert backend == "qwen"
        assert Path(root) == project
        return {
            "backend": "qwen",
            "capabilities": [{
                "token": "/btw",
                "name": "btw",
                "description": "Side question",
                "kind": "command",
                "source": "builtin",
                "user_invocable": True,
                "enabled": True,
                "permission": "available",
                "availability": "available",
            }],
        }

    monkeypatch.setattr("ui.agent_capability_service.capability_catalog", fake_catalog)
    service = AgentCapabilityService(repo, ttl_seconds=60)
    first = service.get(project, "qwen")
    second = service.get(project, "qwen")
    refreshed = service.get(project, "qwen", refresh=True)

    assert first["cached"] is False
    assert second["cached"] is True
    assert refreshed["cached"] is False
    assert calls == 2
    assert first["capabilities"][0]["token"] == "/btw"


def test_agent_capability_service_fails_closed_on_discovery_error(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)

    def fail_catalog(*args, **kwargs):
        raise RuntimeError("native registry unavailable")

    monkeypatch.setattr("ui.agent_capability_service.capability_catalog", fail_catalog)
    service = AgentCapabilityService(repo)
    with pytest.raises(ValueError, match="native registry unavailable"):
        service.get(project, "qwen")



def test_chat_queue_is_durable_fifo_and_session_scoped(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    first = chat.sessions(project)["active_session_id"]
    second = chat.create_session(project, request_id="second-session")["session_id"]

    first_turn = chat.enqueue_turn(
        project, first, "one",
        request_id="turn-1", backend="qwen", model="m1", mode="auto",
    )
    assert first_turn["turn_id"].startswith("turn-")
    chat.enqueue_turn(
        project, first, "two",
        request_id="turn-2", backend="qwen", model="m1", mode="auto",
    )
    chat.enqueue_turn(
        project, second, "other",
        request_id="turn-3", backend="opencode", model="m2", mode="read",
    )

    restarted = ChatService()
    assert [row["content"] for row in restarted.queue(project, first)["items"]] == ["one", "two"]
    assert restarted.queue(project, first)["items"][0]["turn_id"] == first_turn["turn_id"]
    assert [row["content"] for row in restarted.queue(project, second)["items"]] == ["other"]

    first_item = restarted.queue(project, first)["items"][0]
    restarted.update_queue_item(project, first, first_item["queue_item_id"], "one edited")
    assert restarted.queue(project, first)["items"][0]["content"] == "one edited"
    restarted.delete_queue_item(project, first, first_item["queue_item_id"])
    assert [row["content"] for row in restarted.queue(project, first)["items"]] == ["two"]
    assert [row["content"] for row in restarted.queue(project, second)["items"]] == ["other"]

    with pytest.raises(ValueError, match="empty"):
        restarted.update_queue_item(
            project,
            first,
            restarted.queue(project, first)["items"][0]["queue_item_id"],
            "   ",
        )

    long_message = "queued-" + ("x" * 4096)
    remaining = restarted.queue(project, first)["items"][0]
    restarted.update_queue_item(project, first, remaining["queue_item_id"], long_message)
    assert ChatService().queue(project, first)["items"][0]["content"] == long_message
    assert [row["content"] for row in ChatService().queue(project, second)["items"]] == ["other"]


def test_expired_chat_agent_session_is_cleared_without_replaying_failed_turn(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    chat.set_agent_session(project, session_id, "qwen", "stale-agent-session")
    calls: list[tuple[str, str]] = []

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(),
    )

    def fake_runner(**kwargs):
        prompt = str(kwargs["prompt"]).rsplit("\n\n", 1)[0]
        native_session = str(kwargs["session_id"])
        calls.append((prompt, native_session))
        if native_session:
            raise RuntimeError("No saved session found for stale-agent-session")
        return {"text": "fresh reply", "session_id": "fresh-agent-session"}

    service = ChatAgentService(repo, runner=fake_runner)
    failed = service.turn(
        project,
        chat,
        session_id=session_id,
        message="first",
        backend="qwen",
        request_id="expired-session-first",
    )

    assert failed["status"] == "error"
    assert chat.agent_session(project, session_id, "qwen") == ""
    assert calls == [("first", "stale-agent-session")]
    assert "retry this Chat turn" in failed["error"]

    continued = service.turn(
        project,
        chat,
        session_id=session_id,
        message="second",
        backend="qwen",
        request_id="expired-session-second",
    )

    assert continued["status"] == "idle"
    assert calls == [
        ("first", "stale-agent-session"),
        ("second", ""),
    ]
    assert chat.agent_session(project, session_id, "qwen") == "fresh-agent-session"
    assert [
        row["content"]
        for row in chat.messages(project, session_id)["messages"]
        if row["role"] == "user"
    ] == ["first", "second"]


def test_chat_public_projection_excludes_native_transport_session_details(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    chat.set_agent_session(
        project,
        session_id,
        "opencode",
        "private-agent-session",
    )
    chat.create_ask(
        project,
        session_id,
        request_id="public-redaction-question",
        turn_id="public-redaction-turn",
        questions=[{
            "id": "confirm",
            "header": "Confirm",
            "question": "Continue?",
            "options": ["yes", "no"],
        }],
        source="native",
    )

    public_payload = json.dumps({
        "sessions": chat.sessions(project),
        "ask": chat.ask(project, session_id),
        "events": chat.events(project, session_id),
    })

    assert "private-agent-session" not in public_payload
    assert "private-native-session" not in public_payload
    assert "private-native-request" not in public_payload
    assert "agent_session_id" not in public_payload
    assert "native_request_id" not in public_payload


def test_chat_agent_busy_turns_queue_and_drain_fifo(
    tmp_path: Path, chat_without_native_ask,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def fake_runner(**kwargs):
        prompt = kwargs["prompt"].rsplit("\n\n", 1)[0]
        calls.append(prompt)
        if prompt == "one":
            started.set()
            assert release.wait(timeout=3)
        return {
            "text": "reply-" + prompt,
            "session_id": kwargs.get("session_id") or "agent-session",
        }

    chat = ChatService()
    service = ChatAgentService(repo, runner=fake_runner)
    session_id = chat.sessions(project)["active_session_id"]
    owner_result: list[dict] = []

    thread = threading.Thread(
        target=lambda: owner_result.append(service.turn(
            project, chat, session_id=session_id, message="one",
            backend="qwen", model="m", mode="auto", request_id="r1",
        )),
        daemon=True,
    )
    thread.start()
    assert started.wait(timeout=2)

    second = service.turn(
        project, chat, session_id=session_id, message="two",
        backend="qwen", model="m", mode="auto", request_id="r2",
    )
    third = service.turn(
        project, chat, session_id=session_id, message="three",
        backend="qwen", model="m", mode="auto", request_id="r3",
    )
    assert second["status"] == "queued"
    assert third["status"] == "queued"
    assert [row["content"] for row in service.status(
        project, chat, session_id=session_id
    )["items"]] == ["two", "three"]

    release.set()
    thread.join(timeout=4)
    assert not thread.is_alive()
    assert calls == ["one", "two", "three"]
    assert owner_result[0]["status"] == "idle"
    assert service.status(project, chat, session_id=session_id)["items"] == []
    assert [row["content"] for row in chat.messages(project, session_id)["messages"]] == [
        "one", "reply-one", "two", "reply-two", "three", "reply-three",
    ]



@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
def test_chat_queue_terminal_outcome_is_durable_and_idempotent(
    tmp_path: Path,
    outcome: str,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    request_id = f"terminal-{outcome}"
    queued = chat.enqueue_turn(
        project,
        session_id,
        "terminal item",
        request_id=request_id,
        backend="qwen",
    )
    claimed = chat.claim_next(project, session_id)
    assert claimed is not None
    assert claimed["status"] == "dispatching"

    chat.complete_queue_item(
        project,
        session_id,
        queued["queue_item_id"],
        outcome=outcome,
    )
    assert chat.queue(project, session_id) == {
        "session_id": session_id,
        "items": [],
        "dispatching": None,
    }

    duplicate = ChatService().enqueue_turn(
        project,
        session_id,
        "terminal item",
        request_id=request_id,
        backend="qwen",
    )
    assert duplicate["duplicate"] is True
    assert duplicate["request_status"] == outcome
    assert duplicate["queue_item_id"] == queued["queue_item_id"]
    assert duplicate["turn_id"] == queued["turn_id"]


def test_chat_queue_recovers_dispatching_item_after_restart(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    chat.enqueue_turn(
        project, session_id, "persisted",
        request_id="persisted-1", backend="qwen", mode="auto",
    )
    claimed = chat.claim_next(project, session_id)
    assert claimed is not None
    assert chat.queue(project, session_id)["dispatching"]["content"] == "persisted"
    first_user = chat.append_message(
        project,
        session_id,
        "user",
        "persisted",
        turn_id=claimed["turn_id"],
    )

    calls: list[str] = []
    service = ChatAgentService(
        repo,
        runner=lambda **kwargs: (
            calls.append(kwargs["prompt"].rsplit("\n\n", 1)[0])
            or {"text": "ok", "session_id": "native"}
        ),
    )
    result = service.drain(project, ChatService(), session_id=session_id)
    assert result["status"] == "idle"
    assert calls == ["persisted"]
    assert ChatService().queue(project, session_id)["items"] == []
    messages = ChatService().messages(project, session_id)["messages"]
    assert [row["role"] for row in messages] == ["user", "assistant"]
    assert messages[0]["message_id"] == first_user["message_id"]
    assert messages[0]["turn_id"] == claimed["turn_id"]
    assert messages[1]["turn_id"] == claimed["turn_id"]


def test_chat_queue_restart_does_not_repeat_completed_agent_turn(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    queued = chat.enqueue_turn(
        project,
        session_id,
        "persisted complete",
        request_id="persisted-complete-1",
        backend="qwen",
    )
    claimed = chat.claim_next(project, session_id)
    assert claimed is not None
    chat.append_message(
        project,
        session_id,
        "user",
        "persisted complete",
        turn_id=queued["turn_id"],
    )
    assistant = chat.append_message(
        project,
        session_id,
        "assistant",
        "already durable",
        turn_id=queued["turn_id"],
    )

    calls: list[str] = []
    service = ChatAgentService(
        repo,
        runner=lambda **kwargs: (
            calls.append(kwargs["prompt"].rsplit("\n\n", 1)[0])
            or {"text": "should-not-run", "session_id": "native"}
        ),
    )
    result = service.drain(project, ChatService(), session_id=session_id)

    assert result["status"] == "idle"
    assert calls == []
    assert ChatService().queue(project, session_id)["items"] == []
    messages = ChatService().messages(project, session_id)["messages"]
    assert [row["content"] for row in messages] == ["persisted complete", "already durable"]
    assert messages[1]["message_id"] == assistant["message_id"]


def test_chat_turn_requires_request_id(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    service = ChatAgentService(
        repo,
        runner=lambda **kwargs: {"text": "unused", "session_id": "native"},
    )
    with pytest.raises(ValueError, match="request_id is required"):
        service.turn(
            project,
            chat,
            session_id=chat.sessions(project)["active_session_id"],
            message="no id",
            backend="qwen",
        )


def test_chat_queue_backend_failure_records_error_and_preserves_later_items(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    chat.enqueue_turn(project, session_id, "bad", request_id="bad-1", backend="qwen")
    chat.enqueue_turn(project, session_id, "later", request_id="later-1", backend="qwen")

    service = ChatAgentService(
        repo,
        runner=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("backend down")),
    )
    result = service.drain(project, chat, session_id=session_id)
    assert result["status"] == "error"
    assert "backend down" in result["error"]
    assert [row["content"] for row in result["items"]] == ["later"]
    messages = chat.messages(project, session_id)["messages"]
    assert messages[-1]["role"] == "system"
    assert "backend down" in messages[-1]["content"]



def test_project_chat_queue_http_edit_delete_contract(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()
    server = UIServer(repo, "127.0.0.1", 0)
    session_id = server.state.chat_service.sessions(project)["active_session_id"]
    queued = server.state.chat_service.enqueue_turn(
        project,
        session_id,
        "queued",
        request_id="queue-api-1",
        backend="qwen",
        mode="auto",
        reasoning="high",
    )
    queue_item_id = queued["queue_item_id"]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.port}"
    project_query = urllib.parse.quote(str(project))
    try:
        status = _json_request(
            f"{base}/api/chat/queue?project={project_query}&session_id={session_id}"
        )
        assert [row["content"] for row in status["items"]] == ["queued"]
        updated = _json_request(
            f"{base}/api/chat/queue/update",
            method="POST",
            body={
                "project": str(project),
                "session_id": session_id,
                "queue_item_id": queue_item_id,
                "message": "edited",
            },
        )
        assert [row["content"] for row in updated["items"]] == ["edited"]
        deleted = _json_request(
            f"{base}/api/chat/queue/delete",
            method="POST",
            body={
                "project": str(project),
                "session_id": session_id,
                "queue_item_id": queue_item_id,
            },
        )
        assert deleted["items"] == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)



def test_project_chat_delete_is_guarded_while_turn_is_active(
    tmp_path: Path, chat_without_native_ask,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()
    started = threading.Event()
    release = threading.Event()

    def fake_runner(**kwargs):
        started.set()
        assert release.wait(timeout=3)
        return {"text": "done", "session_id": "native"}

    server = UIServer(repo, "127.0.0.1", 0)
    server.state.chat_agent = ChatAgentService(repo, runner=fake_runner)
    server.state.project_preferences.update(project, {"agent": "qwen"})
    session_id = server.state.chat_service.sessions(project)["active_session_id"]
    worker = threading.Thread(
        target=lambda: server.state.chat_agent.turn(
            project,
            server.state.chat_service,
            session_id=session_id,
            message="busy",
            backend="qwen",
            request_id="busy-delete-1",
        ),
        daemon=True,
    )
    worker.start()
    assert started.wait(timeout=2)
    status = server.state.chat_agent.status(
        project,
        server.state.chat_service,
        session_id=session_id,
    )
    assert status["busy"] is True
    try:
        if status["busy"]:
            raise ValueError("Stop or wait for the active Chat turn before deleting this Chat")
    except ValueError as exc:
        assert "active Chat turn" in str(exc)
    else:
        raise AssertionError("busy Chat delete guard was not enforced")
    release.set()
    worker.join(timeout=4)
    assert not worker.is_alive()



def test_agent_settings_service_preserves_native_reasoning_ids(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    calls = 0

    def fake_catalog(root, backend, model):
        nonlocal calls
        calls += 1
        assert Path(root) == project
        assert backend == "opencode"
        assert model == "openai/gpt-5.2"
        return {
            "agent": "opencode",
            "models": ["openai/gpt-5.2"],
            "modes": [{
                "id": "auto",
                "native": "--auto",
                "description": "safe",
                "supported": True,
                "unsafe": False,
            }],
            "reasoning": [{
                "id": "deep",
                "label": "Deep",
                "native": "openai/gpt-5.2#deep",
                "description": "variant",
                "default": False,
            }],
            "features": {
                "ask": True,
                "ask_transport": "question_api",
                "queue_mode": "service_fifo",
                "detail": "native",
            },
        }

    monkeypatch.setattr("ui.agent_settings_service.settings_catalog", fake_catalog)

    service = AgentSettingsService(repo, ttl_seconds=60)
    value = service.get(project, "opencode", "openai/gpt-5.2")
    assert value["reasoning"][0]["id"] == "deep"
    assert value["features"]["ask"] is True
    assert value["models"] == ["openai/gpt-5.2"]
    assert service.get(project, "opencode", "openai/gpt-5.2")["cached"] is True
    assert calls == 1



def test_chat_queue_snapshots_reasoning_per_item(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    chat.enqueue_turn(
        project,
        session_id,
        "deep work",
        request_id="reasoning-1",
        backend="opencode",
        model="openai/gpt-5.2",
        mode="auto",
        reasoning="deep",
    )
    claimed = chat.claim_next(project, session_id)
    assert claimed is not None
    assert claimed["reasoning"] == "deep"
    assert claimed["model"] == "openai/gpt-5.2"


def test_chat_agent_passes_snapshotted_reasoning_to_runner(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    calls: list[dict] = []

    def fake_runner(**kwargs):
        calls.append(dict(kwargs))
        return {"text": "ok", "session_id": "native"}

    chat = ChatService()
    service = ChatAgentService(repo, runner=fake_runner)
    session_id = chat.sessions(project)["active_session_id"]
    result = service.turn(
        project,
        chat,
        session_id=session_id,
        message="reason",
        backend="opencode",
        model="openai/gpt-5.2",
        mode="auto",
        reasoning="deep",
        request_id="reasoning-turn-1",
    )
    assert result["turn_id"].startswith("turn-")
    assert result["queue_item_id"].startswith("queue-")
    assert calls[0]["reasoning"] == "deep"
    assert calls[0]["model"] == "openai/gpt-5.2"



def test_chat_ask_is_durable_session_scoped_and_validated(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    chat = ChatService()
    first = chat.sessions(project)["active_session_id"]
    second = chat.create_session(project, request_id="ask-second-session")["session_id"]

    created = chat.create_ask(
        project,
        first,
        request_id="turn-request-1",
        turn_id="turn-stable-1",
        questions=[
            {
                "id": "approach",
                "header": "Approach",
                "question": "Which approach?",
                "options": [
                    {"value": "safe", "label": "Safe", "description": "Keep compatibility"},
                    {"value": "clean", "label": "Clean"},
                ],
            },
            {
                "id": "features",
                "header": "Features",
                "question": "Which features?",
                "kind": "multi_choice",
                "options": [
                    {"value": "queue", "label": "Queue"},
                    {"value": "ask", "label": "Ask"},
                    {"value": "tasks", "label": "Tasks"},
                ],
            },
            {
                "id": "reason",
                "header": "Reason",
                "question": "Why?",
                "kind": "text",
            },
        ],
    )
    ask_id = created["ask"]["ask_id"]
    assert created["ask"]["turn_id"] == "turn-stable-1"
    assert created["ask"]["questions"][0]["allow_other"] is True
    assert chat.ask(project, second)["ask"] is None

    restarted = ChatService()
    pending = restarted.ask(project, first)["ask"]
    assert pending["ask_id"] == ask_id
    assert pending["status"] == "waiting"

    with pytest.raises(ValueError, match="answer"):
        restarted.enqueue_turn(
            project, first, "", ask_id=ask_id, answers={"approach": {"other": ""}, "reason": ""},
            request_id="answer-1", backend="qwen",
        )
    service = ChatAgentService(project, runner=lambda **_: {"text": "Received"})
    result = service.turn(
        project, restarted, session_id=first, message="", ask_id=ask_id,
        answers={
            "approach": {"other": "Use a narrow compatibility shim"},
            "features": {"values": ["queue", "ask", "queue"], "other": "Native form"},
            "reason": "It limits migration risk",
        },
        request_id="answer-2", backend="qwen",
    )
    assert result["status"] == "idle"
    answered = restarted.ask(project, first)["ask"]
    assert answered["status"] == "answered"
    assert answered["answers"]["features"] == {"values": ["queue", "ask"], "other": "Native form"}
    rows = ChatService().messages(project, first)["messages"]
    assert rows[0]["ask"]["ask_id"] == ask_id
    assert rows[1]["role"] == "user"
    assert rows[1]["content"] == (
        "1. Approach: Use a narrow compatibility shim\n"
        "2. Features: Queue, Ask, Native form\n"
        "3. Reason: It limits migration risk"
    )
    assert ChatService().messages(project, second)["messages"] == []


def test_chat_ask_multi_choice_requires_at_least_one_value_or_custom_answer(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    created = chat.create_ask(
        project,
        session_id,
        request_id="multi-turn",
        questions=[{
            "id": "features",
            "header": "Features",
            "question": "Pick any",
            "multiple": True,
            "options": ["queue", "ask"],
        }],
    )
    question = created["ask"]["questions"][0]
    assert question["kind"] == "multi_choice"
    with pytest.raises(ValueError, match="required"):
        chat.enqueue_turn(
            project, session_id, "", ask_id=created["ask"]["ask_id"], answers={"features": {"values": []}},
            request_id="multi-empty", backend="qwen",
        )


@pytest.mark.parametrize("text", [
    "What is the project status?",
    "Do not ask me a question about the project.",
    "隨便問我問題",
])
def test_same_ask_protocol_is_attached_to_every_message(text: str) -> None:
    original, policy = _chat_prompt(text).rsplit("\n\n", 1)
    assert "Decide whether a clarification" in policy
    assert "chat_ask" in policy
    assert original == text


@pytest.mark.parametrize("fence", ["chat_ask", "json"])
def test_model_ask_form_uses_agent_options_in_next_turn_after_restart(tmp_path: Path, monkeypatch, fence) -> None:
    project = tmp_path
    chat = ChatService()
    session = chat.sessions(project)["active_session_id"]
    messages = []
    question = "Which output format should be used?"
    form = {"type": "chat_ask", "questions": [{
        "id": "format", "header": "Output", "question": question, "kind": "choice",
        "options": [{"value": "md", "label": "Markdown"}, {"value": "yaml", "label": "YAML"}],
    }]}

    monkeypatch.setattr("ui.chat_agent_service.chat_features", lambda *args: ChatFeatureSpec())

    def fake_runner(**kwargs):
        messages.append((kwargs["prompt"], kwargs["session_id"]))
        if len(messages) == 1:
            return {"text": f"```{fence}\n" + json.dumps(form) + "\n```", "session_id": "saved-agent-session"}
        return {"text": "Continuing with the chosen format", "session_id": "saved-agent-session"}

    service = ChatAgentService(project, runner=fake_runner)
    text = "Generate an output example for my analysis"
    result = service.turn(project, chat, session_id=session, backend="qwen", request_id="form-request", message=text)
    assert result["status"] == "waiting_ask"
    assert messages == [(_chat_prompt(text), "")]
    ask = chat.ask(project, session)["ask"]
    assert ask["turn_id"] == result["turn_id"]
    assert ask["questions"][0]["prompt"] == question
    assert [item["label"] for item in ask["questions"][0]["options"]] == ["Markdown", "YAML"]
    assert ask["questions"][0]["allow_other"]
    assert chat.queue(project, session)["dispatching"] is None
    assert chat.messages(project, session)["messages"][-1]["ask"]["ask_id"] == ask["ask_id"]

    reopened = ChatService()
    resumed = ChatAgentService(project, runner=fake_runner)
    new_turn = resumed.turn(
        project, reopened, session_id=session, backend="qwen", message="",
        request_id="answer-form", ask_id=ask["ask_id"], answers={"format": {"other": "Plain text"}},
    )
    assert new_turn["status"] == "idle"
    assert new_turn["turn_id"] != result["turn_id"]
    assert messages == [
        (_chat_prompt(text), ""),
        (_chat_prompt("Plain text", ask_enabled=False, question_context=f"Question: {question}\nAnswer: Plain text"),
         "saved-agent-session"),
    ]
    assert [(row["role"], row["content"]) for row in reopened.messages(project, session)["messages"]] == [
        ("user", text),
        ("assistant", question),
        ("user", "Plain text"),
        ("assistant", "Continuing with the chosen format"),
    ]


def test_disabled_ask_preserves_plain_question_without_opening_form(tmp_path: Path, chat_without_native_ask) -> None:
    chat = ChatService()
    session = chat.sessions(tmp_path)["active_session_id"]
    form = {"type": "chat_ask", "questions": [{"id": "q", "header": "Question", "question": "Which one?", "kind": "text"}]}
    service = ChatAgentService(tmp_path, runner=lambda **kwargs: {"text": json.dumps(form)})
    result = service.turn(tmp_path, chat, session_id=session, backend="qwen", request_id="disabled-turn",
                          message="Ask me anything", ask_enabled=False)
    assert result["status"] == "idle"
    assert chat.ask(tmp_path, session)["ask"] is None
    assert chat.turn_message(tmp_path, session, result["turn_id"], "assistant")["content"] == "Which one?"


def test_model_plain_answer_remains_plain_for_any_user_text(tmp_path: Path, chat_without_native_ask) -> None:
    chat = ChatService()
    session = chat.sessions(tmp_path)["active_session_id"]
    service = ChatAgentService(tmp_path, runner=lambda **kwargs: {"text": "An ordinary answer"})
    result = service.turn(tmp_path, chat, session_id=session, backend="qwen", request_id="plain-turn", message="隨便問我問題")
    assert result["status"] == "idle"
    assert chat.ask(tmp_path, session)["ask"] is None
    assert chat.turn_message(tmp_path, session, result["turn_id"], "assistant")["content"] == "An ordinary answer"


@pytest.mark.parametrize(("message", "expected"), [
    ("隨便問我一個問題", True),
    ("隨便問我一個問題 我要看到問答框", True),
    ("請随机问我一个问题", True),
    ("Ask me any question", True),
    ("請不要問我一個問題", False),
    ("請解釋「隨便問我一個問題」這句話", False),
])
def test_plain_agent_question_opens_form_only_when_invited(
    tmp_path: Path, chat_without_native_ask, message: str, expected: bool
) -> None:
    chat = ChatService()
    session = chat.sessions(tmp_path)["active_session_id"]
    question = "如果可以選一個地方旅行，你想去哪裡？"
    service = ChatAgentService(tmp_path, runner=lambda **kwargs: {"text": question})
    result = service.turn(
        tmp_path, chat, session_id=session, backend="qwen", request_id="invitation", message=message,
    )
    ask = chat.ask(tmp_path, session)["ask"]
    if expected:
        assert result["status"] == "waiting_ask"
        assert ask["questions"][0]["prompt"] == question
        assert ask["questions"][0]["kind"] == "text"
    else:
        assert result["status"] == "idle"
        assert ask is None
        assert chat.turn_message(tmp_path, session, result["turn_id"], "assistant")["content"] == question


@pytest.mark.parametrize(("message", "answer", "kinds", "choices"), [
    (
        "Ask me one question with two output format options",
        "Would you prefer the output in **Markdown** or **YAML** format?",
        ["choice"], ["Markdown", "YAML"],
    ),
    (
        "Ask me one follow-up question with two choices",
        "Would you like it in **Markdown** format or **YAML** format?",
        ["choice"], ["Markdown", "YAML"],
    ),
    (
        "問我一個問題讓我選",
        "我想先確認方向。\n\n**你想先做什麼？**\n\n1. 新增測試\n2. 改善文件\n\n請選一項。",
        ["choice"], ["新增測試", "改善文件"],
    ),
    (
        "問我一個問題讓我複選",
        "**你想先做什麼？**\n\n- **新增測試**\n- **改善文件**",
        ["multi_choice"], ["新增測試", "改善文件"],
    ),
    (
        "問我一個問題",
        "能否先告訴我：\n\n1. 你想做什麼？\n2. 想先解決哪個問題？",
        ["text", "text"], [],
    ),
])
def test_invited_plain_questions_keep_visible_choices(
    tmp_path: Path, chat_without_native_ask, message: str, answer: str,
    kinds: list[str], choices: list[str],
) -> None:
    chat = ChatService()
    session = chat.sessions(tmp_path)["active_session_id"]
    service = ChatAgentService(tmp_path, runner=lambda **_: {"text": answer})
    result = service.turn(
        tmp_path, chat, session_id=session, backend="qwen", request_id="plain-options", message=message,
    )
    assert result["status"] == "waiting_ask"
    assert not result["busy"]
    form = chat.messages(tmp_path, session)["messages"][-1]["ask"]
    assert [question["kind"] for question in form["questions"]] == kinds
    assert [option["label"] for option in form["questions"][0]["options"]] == choices
    assert all("**" not in question["prompt"] for question in form["questions"])


def test_invited_plain_question_keeps_list_option_descriptions(tmp_path: Path, chat_without_native_ask) -> None:
    chat = ChatService()
    session = chat.sessions(tmp_path)["active_session_id"]
    reply = "Which format would you like?\n\n1. **Markdown** - Headers and code blocks\n2. **YAML** - Key-value pairs"
    service = ChatAgentService(tmp_path, runner=lambda **_: {"text": reply})
    result = service.turn(
        tmp_path, chat, session_id=session, backend="qwen",
        request_id="described-options", message="Ask me one question with two output formats",
    )
    assert result["status"] == "waiting_ask"
    question = chat.ask(tmp_path, session)["ask"]["questions"][0]
    assert question["options"] == [
        {"value": "Markdown", "label": "Markdown", "description": "Headers and code blocks"},
        {"value": "YAML", "label": "YAML", "description": "Key-value pairs"},
    ]


def test_native_ask_ends_turn_and_answer_uses_new_turn(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    started = threading.Event()
    resolved = threading.Event()
    payload = {
        "id": "native-question-1",
        "sessionID": "ses-native",
        "questions": [{
            "header": "Approach",
            "question": "Choose one",
            "options": [{"label": "Safe"}],
        }],
    }
    native_calls: list[dict] = []

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(
            ask=True,
            ask_transport="daemon_permission_request",
        ),
    )
    monkeypatch.setattr(
        "ui.chat_agent_service.ensure_native_session",
        lambda *args, **kwargs: "ses-native",
    )
    monkeypatch.setattr(
        "ui.chat_agent_service.pending_native_ask",
        lambda *args, **kwargs: None if resolved.is_set() else (payload if started.is_set() else None),
    )
    monkeypatch.setattr(
        "ui.chat_agent_service.normalize_ask_request",
        lambda *args, **kwargs: [{
            "id": "q1",
            "header": "Approach",
            "question": "Choose one",
            "options": ["Safe"],
        }],
    )

    def resolve(*args, **kwargs):
        native_calls.append({
            "answers": kwargs.get("answers") if "answers" in kwargs else args[4],
            "cancelled": kwargs.get("cancelled", False),
        })
        resolved.set()

    monkeypatch.setattr("ui.chat_agent_service.resolve_native_ask", resolve)

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_activity",
        lambda *args: {"details": {"tools": [{"name": "ask_user_question", "status": "completed"}]}},
    )

    def fake_runner(**kwargs):
        assert kwargs["session_id"] == "ses-native"
        if kwargs["prompt"] == _chat_prompt(
            "Safe", ask_enabled=False, question_context="Question: Choose one\nAnswer: Safe",
        ):
            return {"text": "Continued in the next turn", "session_id": "ses-native"}
        assert kwargs["prompt"] == _chat_prompt("問我一個問題，讓我選擇實作方式")
        started.set()
        assert resolved.wait(timeout=4)
        return {"text": "This response belongs to the stopped call", "session_id": "ses-native"}

    service = ChatAgentService(repo, runner=fake_runner)
    first = service.turn(
        project, chat, session_id=session_id, message="問我一個問題，讓我選擇實作方式",
        backend="opencode", request_id="native-turn-1",
    )
    ask = chat.ask(project, session_id)["ask"]
    assert ask["source"] == "native"
    assert first["status"] == "waiting_ask"
    assert first["busy"] is False
    assert first["dispatching"] is None
    assert native_calls == [{"answers": None, "cancelled": True}]
    assert service.status(project, chat, session_id=session_id)["activity"] == {}

    second = service.turn(
        project, chat, session_id=session_id, message="", backend="opencode",
        request_id="native-answer-1", ask_id=ask["ask_id"], answers={"q1": {"value": "Safe"}},
    )
    assert second["turn_id"] != first["turn_id"]
    rows = chat.messages(project, session_id)["messages"]
    assert [row["content"] for row in rows] == [
        "問我一個問題，讓我選擇實作方式", "Choose one", "Safe", "Continued in the next turn",
    ]
    assert rows[1]["activity"]["tools"][0]["name"] == "ask_user_question"
    assert not rows[-1].get("activity")


def test_form_answer_stops_agent_that_repeats_native_question(tmp_path: Path, monkeypatch) -> None:
    chat = ChatService()
    session = chat.sessions(tmp_path)["active_session_id"]
    questions = [{"id": "kind", "question": "Which test?", "options": ["Smoke test", "Regression test"]}]
    ask = chat.create_ask(tmp_path, session, request_id="question", questions=questions)["ask"]
    rejected = []
    finished = threading.Event()
    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *_: ChatFeatureSpec(ask=True, ask_transport="question_api"),
    )
    monkeypatch.setattr("ui.chat_agent_service.ensure_native_session", lambda *_: "test-session")
    monkeypatch.setattr("ui.chat_agent_service.pending_native_ask", lambda *_: {"id": str(len(rejected))})
    monkeypatch.setattr("ui.chat_agent_service.normalize_ask_request", lambda *_: questions)

    def reject(_backend, _project, _session, payload, _answers, *, cancelled):
        assert cancelled
        rejected.append(payload["id"])
        if len(rejected) == 2:
            finished.set()

    def runner(**kwargs):
        assert "Question: Which test?\nAnswer: Smoke test" in kwargs["prompt"]
        assert finished.wait(timeout=5)
        return {"text": "The stopped Agent attempted to keep asking."}

    monkeypatch.setattr("ui.chat_agent_service.resolve_native_ask", reject)
    service = ChatAgentService(tmp_path, runner=runner)
    result = service.turn(
        tmp_path, chat, session_id=session, backend="qwen", message="",
        ask_id=ask["ask_id"], answers={"kind": {"value": "Smoke test"}}, request_id="answer",
    )
    assert result["status"] == "idle"
    assert rejected == ["0", "1"]
    rows = chat.messages(tmp_path, session)["messages"]
    assert [row["ask"]["ask_id"] for row in rows if row.get("ask")] == [ask["ask_id"]]
    assert rows[-2]["content"] == "Smoke test"
    assert "tried to ask again" in rows[-1]["content"]


def test_saved_multi_choice_form_can_be_resubmitted_when_idle(tmp_path: Path) -> None:
    chat = ChatService()
    session_id = chat.sessions(tmp_path)["active_session_id"]
    question = chat.create_ask(tmp_path, session_id, request_id="form", questions=[
        {"id": "choices", "question": "Pick any", "kind": "multi_choice", "options": ["A", "B", "C"]},
    ])["ask"]
    service = ChatAgentService(tmp_path, runner=lambda **_: {"text": "Received"})

    def submit(request, values):
        return service.turn(
            tmp_path, chat, session_id=session_id, message="", backend="qwen",
            request_id=request, ask_id=question["ask_id"], answers={"choices": {"values": values}},
        )

    with service._lock_for(service._turn_key(tmp_path, session_id)):
        with pytest.raises(ValueError, match="current Chat reply"):
            submit("too-soon", ["A"])
    assert chat.queue(tmp_path, session_id)["items"] == []
    first = submit("first", ["A", "B"])
    assert submit("first", ["C"])["duplicate"] is True
    second = submit("second", ["B", "C"])
    assert first["turn_id"] != second["turn_id"]
    rows = ChatService().messages(tmp_path, session_id)["messages"]
    assert [row["content"] for row in rows] == ["Pick any", "A, B", "Received", "B, C", "Received"]
    assert rows[0]["ask"]["ask_id"] == question["ask_id"]
    assert rows[-2]["ask_reply"]["answers"]["choices"]["values"] == ["B", "C"]


def test_native_ask_cancel_ends_turn_without_using_backend_continuation(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    started = threading.Event()
    rejected = threading.Event()
    payload = {
        "id": "native-question-cancel",
        "sessionID": "ses-native",
        "questions": [{
            "header": "Confirm",
            "question": "Continue?",
            "options": [{"label": "Yes"}, {"label": "No"}],
        }],
    }

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(ask=True, ask_transport="question_api"),
    )
    monkeypatch.setattr("ui.chat_agent_service.ensure_native_session", lambda *args, **kwargs: "ses-native")
    monkeypatch.setattr(
        "ui.chat_agent_service.pending_native_ask",
        lambda *args, **kwargs: None if rejected.is_set() else (payload if started.is_set() else None),
    )
    monkeypatch.setattr(
        "ui.chat_agent_service.normalize_ask_request",
        lambda *args, **kwargs: [{
            "id": "q1", "header": "Confirm", "question": "Continue?", "options": ["Yes", "No"],
        }],
    )
    native_cancel: list[bool] = []

    def resolve(*args, **kwargs):
        native_cancel.append(bool(kwargs.get("cancelled")))
        rejected.set()

    monkeypatch.setattr("ui.chat_agent_service.resolve_native_ask", resolve)

    def fake_runner(**kwargs):
        started.set()
        assert rejected.wait(timeout=4)
        return {"text": "continued after reject", "session_id": "ses-native"}

    service = ChatAgentService(repo, runner=fake_runner)
    worker = threading.Thread(
        target=lambda: service.turn(
            project,
            chat,
            session_id=session_id,
            message="Ask then cancel",
            backend="opencode",
            request_id="native-turn-cancel",
        ),
        daemon=True,
    )
    worker.start()
    assert started.wait(timeout=2)
    deadline = __import__("time").monotonic() + 4
    ask = None
    while __import__("time").monotonic() < deadline:
        ask = chat.ask(project, session_id)["ask"]
        if ask and ask["status"] == "waiting":
            break
        __import__("time").sleep(0.05)
    assert ask is not None
    follow_up = {**payload, "id": "native-question-again"}
    monkeypatch.setattr(
        "ui.chat_agent_service.pending_native_ask",
        lambda *args, **kwargs: follow_up if rejected.is_set() else payload,
    )
    completed = chat.cancel_ask(project, session_id, ask["ask_id"], request_id="native-cancel-1")
    assert completed["ask"]["status"] == "cancelled"
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert native_cancel == [True]
    assert chat.ask(project, session_id)["ask"]["ask_id"] == ask["ask_id"]
    assert chat.queue(project, session_id)["items"] == []
    assert [row["content"] for row in chat.messages(project, session_id)["messages"]] == [
        "Ask then cancel",
        "Continue?",
    ]


def test_native_ask_survives_expected_backend_shutdown_after_capture(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    started = threading.Event()
    release_failure = threading.Event()
    native_cancelled = threading.Event()
    payload = {
        "id": "native-question-failed-turn",
        "sessionID": "ses-native",
        "questions": [{
            "header": "Confirm",
            "question": "Continue?",
            "options": [{"label": "Yes"}, {"label": "No"}],
        }],
    }

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(
            ask=True,
            ask_transport="daemon_permission_request",
        ),
    )
    monkeypatch.setattr(
        "ui.chat_agent_service.ensure_native_session",
        lambda *args, **kwargs: "ses-native",
    )
    monkeypatch.setattr(
        "ui.chat_agent_service.pending_native_ask",
        lambda *args, **kwargs: (
            None
            if native_cancelled.is_set()
            else (payload if started.is_set() else None)
        ),
    )
    monkeypatch.setattr(
        "ui.chat_agent_service.normalize_ask_request",
        lambda *args, **kwargs: [{
            "id": "q1",
            "header": "Confirm",
            "question": "Continue?",
            "options": ["Yes", "No"],
        }],
    )
    native_cancel_calls: list[bool] = []

    def resolve(*args, **kwargs):
        native_cancel_calls.append(bool(kwargs.get("cancelled")))
        native_cancelled.set()

    monkeypatch.setattr("ui.chat_agent_service.resolve_native_ask", resolve)

    def fake_runner(**kwargs):
        if kwargs["prompt"] == _chat_prompt("later"):
            return {"text": "later reply", "session_id": "ses-native"}
        started.set()
        assert release_failure.wait(timeout=4)
        raise RuntimeError("backend died after asking")

    service = ChatAgentService(repo, runner=fake_runner)
    turn_result: list[dict] = []
    worker = threading.Thread(
        target=lambda: turn_result.append(service.turn(
            project,
            chat,
            session_id=session_id,
            message="ask then fail",
            backend="qwen",
            request_id="native-failed-turn",
        )),
        daemon=True,
    )
    worker.start()
    assert started.wait(timeout=2)

    chat.enqueue_turn(
        project,
        session_id,
        "later",
        request_id="after-failed-native-ask",
        backend="qwen",
    )
    assert native_cancelled.wait(timeout=3)
    release_failure.set()
    worker.join(timeout=5)
    assert not worker.is_alive()

    assert turn_result[0]["status"] == "waiting_ask"
    assert chat.ask(project, session_id)["ask"]["status"] == "waiting"
    assert native_cancel_calls == [True]
    assert [row["content"] for row in chat.queue(project, session_id)["items"]] == ["later"]

    service.cancel_turn(project, chat, session_id=session_id)
    drained = service.drain(project, chat, session_id=session_id)
    assert drained["status"] == "idle"
    assert chat.queue(project, session_id)["items"] == []
    assert [row["content"] for row in chat.messages(project, session_id)["messages"]][-2:] == [
        "later",
        "later reply",
    ]


def test_chat_ask_cancel_and_http_contract(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()

    server = UIServer(repo, "127.0.0.1", 0)
    session_id = server.state.chat_service.sessions(project)["active_session_id"]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.port}"
    project_query = urllib.parse.quote(str(project))
    try:
        created = _json_request(
            f"{base}/api/chat/ask/demo",
            method="POST",
            body={
                "project": str(project),
                "session_id": session_id,
                "request_id": "http-turn-1",
            },
        )
        ask_id = created["ask"]["ask_id"]
        assert len(created["ask"]["questions"]) == 3
        assert created["ask"]["questions"][0]["kind"] == "choice"
        assert created["ask"]["questions"][1]["kind"] == "multi_choice"

        pending = _json_request(
            f"{base}/api/chat/ask?project={project_query}&session_id={session_id}"
        )
        assert pending["ask"]["ask_id"] == ask_id

        cancelled = _json_request(
            f"{base}/api/chat/ask/cancel",
            method="POST",
            body={
                "project": str(project),
                "session_id": session_id,
                "ask_id": ask_id,
                "request_id": "cancel-http-1",
            },
        )
        assert cancelled["ask"]["status"] == "cancelled"
        repeated = _json_request(
            f"{base}/api/chat/ask/cancel",
            method="POST",
            body={
                "project": str(project),
                "session_id": session_id,
                "ask_id": ask_id,
                "request_id": "cancel-http-1",
            },
        )
        assert repeated["duplicate"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)



def test_native_ask_http_submit_is_idempotent_and_uses_chat_agent_owner(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()

    server = UIServer(repo, "127.0.0.1", 0)
    session_id = server.state.chat_service.sessions(project)["active_session_id"]
    created = server.state.chat_service.create_ask(
        project,
        session_id,
        request_id="native-http-question",
        turn_id="native-http-turn",
        questions=[{
            "id": "q1",
            "header": "Confirm",
            "question": "Continue?",
            "options": ["Yes", "No"],
        }],
        source="native",
    )
    ask_id = created["ask"]["ask_id"]
    calls: list[str] = []
    server.state.project_preferences.update(project, {"agent": "qwen"})
    server.state.chat_agent._runner = lambda **kwargs: (
        calls.append(kwargs["prompt"]) or {"text": "Continuing normally"}
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.port}"
    body = {
        "project": str(project),
        "session_id": session_id,
        "ask_id": ask_id,
        "answers": {"q1": {"value": "Yes"}},
        "request_id": "native-http-answer",
    }
    try:
        first = _json_request(
            f"{base}/api/chat/turn",
            method="POST",
            body=body,
        )
        assert first["status"] == "idle"
        repeated = _json_request(
            f"{base}/api/chat/turn",
            method="POST",
            body=body,
        )
        assert repeated["duplicate"] is True
        assert calls == [_chat_prompt("Yes", ask_enabled=False, question_context="Question: Continue?\nAnswer: Yes")]
        assert server.state.chat_service.ask(project, session_id)["ask"]["status"] == "answered"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_waiting_ask_allows_new_prompt_in_normal_chat_turn(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    calls: list[str] = []
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    chat.create_ask(
        project,
        session_id,
        request_id="ask-turn-1",
        turn_id="turn-ask-1",
        questions=[{
            "id": "confirm",
            "header": "Confirm",
            "question": "Continue?",
            "options": ["yes", "no"],
        }],
    )
    service = ChatAgentService(
        repo,
        runner=lambda **kwargs: (
            calls.append(kwargs["prompt"].rsplit("\n\n", 1)[0])
            or {"text": "reply-" + kwargs["prompt"].rsplit("\n\n", 1)[0], "session_id": "native"}
        ),
    )

    for index, message in enumerate(("one", "two", "three"), start=1):
        result = service.turn(
            project,
            chat,
            session_id=session_id,
            message=message,
            backend="qwen",
            mode="auto",
            request_id=f"ask-queued-{index}",
        )
        assert result["status"] == "idle"
        assert result["busy"] is False
    assert calls == ["one", "two", "three"]
    assert chat.ask(project, session_id)["ask"]["status"] == "cancelled"
    assert chat.messages(project, session_id)["messages"][0]["ask"]["questions"][0]["prompt"] == "Continue?"
    assert chat.queue(project, session_id)["items"] == []



def test_chat_queue_migrates_legacy_processing_and_done_statuses(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    queued = chat.enqueue_turn(
        project,
        session_id,
        "legacy",
        request_id="legacy-status-1",
        backend="qwen",
    )
    queue_item_id = queued["queue_item_id"]
    state_path = project / ".ai-task-runner" / "ui" / "chat" / "state.json"
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    raw["version"] = 4
    legacy_queue = raw["sessions"][0]["queue"][0]
    legacy_queue["queue_id"] = legacy_queue.pop("queue_item_id")
    legacy_queue.pop("turn_id", None)
    legacy_queue["status"] = "processing"
    legacy_request = raw["turn_requests"]["legacy-status-1"]
    legacy_request["queue_id"] = legacy_request.pop("queue_item_id")
    legacy_request.pop("turn_id", None)
    legacy_request["status"] = "processing"
    raw["turn_requests"]["finished"] = {
        "session_id": session_id,
        "queue_id": queue_item_id,
        "status": "done",
    }
    state_path.write_text(json.dumps(raw), encoding="utf-8")

    restarted = ChatService()
    snapshot = restarted.queue(project, session_id)
    assert snapshot["dispatching"]["status"] == "dispatching"
    migrated_turn_id = snapshot["dispatching"]["turn_id"]
    assert migrated_turn_id.startswith("turn-")
    assert ChatService().queue(project, session_id)["dispatching"]["turn_id"] == migrated_turn_id

    normalized = json.loads(restarted._state_path(project).read_text(encoding="utf-8"))
    # Loading is migration-only; persisted rewrite happens on the next state mutation.
    restarted.recover_dispatching(project, session_id)
    normalized = json.loads(restarted._state_path(project).read_text(encoding="utf-8"))
    assert normalized["version"] == STATE_VERSION
    assert normalized["sessions"][0]["queue"][0]["status"] == "queued"
    assert normalized["sessions"][0]["queue"][0]["turn_id"] == migrated_turn_id
    assert normalized["sessions"][0]["queue"][0]["queue_item_id"] == queue_item_id
    assert "queue_id" not in normalized["sessions"][0]["queue"][0]
    assert normalized["turn_requests"]["legacy-status-1"]["turn_id"] == migrated_turn_id
    assert normalized["turn_requests"]["legacy-status-1"]["queue_item_id"] == queue_item_id
    assert "queue_id" not in normalized["turn_requests"]["legacy-status-1"]
    assert normalized["turn_requests"]["legacy-status-1"]["status"] == "queued"


def test_waiting_ask_timeout_is_durable_and_unblocks_queue(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    chat.enqueue_turn(
        project,
        session_id,
        "queued after timeout",
        request_id="timeout-queued-turn",
        backend="qwen",
    )
    created = chat.create_ask(
        project,
        session_id,
        request_id="timeout-question",
        turn_id="timeout-turn",
        questions=[{
            "id": "confirm",
            "header": "Confirm",
            "question": "Continue?",
            "options": ["yes", "no"],
        }],
        timeout_seconds=0.01,
    )
    time.sleep(0.02)

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(),
    )
    service = ChatAgentService(
        repo,
        runner=lambda **kwargs: {
            "text": "continued after timeout",
            "session_id": "session-after-timeout",
        },
    )
    result = service.drain(project, chat, session_id=session_id)

    assert result["status"] == "idle"
    assert chat.ask(project, session_id)["ask"]["ask_id"] == created["ask"]["ask_id"]
    assert chat.ask(project, session_id)["ask"]["status"] == "cancelled"
    assert chat.queue(project, session_id)["items"] == []
    assert [row["content"] for row in chat.messages(project, session_id)["messages"]] == [
        "Continue?",
        "Ask timed out; the pending Agent question was cancelled.",
        "queued after timeout",
        "continued after timeout",
    ]


def test_expired_native_ask_cancel_is_idempotent_when_agent_request_is_already_gone(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    created = chat.create_ask(
        project,
        session_id,
        request_id="native-timeout-question",
        turn_id="native-timeout-turn",
        questions=[{
            "id": "confirm",
            "header": "Confirm",
            "question": "Continue?",
            "options": ["yes", "no"],
        }],
        source="native",
        timeout_seconds=0.01,
    )
    time.sleep(0.02)
    monkeypatch.setattr(
        "ui.chat_agent_service.pending_native_ask",
        lambda *args, **kwargs: None,
    )

    service = ChatAgentService(repo, runner=lambda **kwargs: {})
    status = service.status(project, chat, session_id=session_id)

    assert status["status"] == "idle"
    assert status["waiting_ask"] is False
    assert chat.ask(project, session_id)["ask"]["ask_id"] == created["ask"]["ask_id"]
    assert chat.ask(project, session_id)["ask"]["status"] == "cancelled"


def test_restart_recovers_unowned_inflight_ask_resolution(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    original = chat.enqueue_turn(
        project, session_id, "Old question turn", request_id="original-turn", backend="qwen",
    )
    assert chat.claim_next(project, session_id)["turn_id"] == original["turn_id"]
    created = chat.create_ask(
        project,
        session_id,
        request_id="restart-question",
        turn_id=original["turn_id"],
        questions=[{
            "id": "confirm",
            "header": "Confirm",
            "question": "Continue?",
            "options": ["yes", "no"],
        }],
    )
    path = project / ".ai-task-runner" / "ui" / "chat" / "state.json"
    old_state = json.loads(path.read_text(encoding="utf-8"))
    old_state["sessions"][0]["ask"].update(status="resolving", answer_request_id="interrupted")
    path.write_text(json.dumps(old_state), encoding="utf-8")
    chat._messages_path(project, session_id).write_text("", encoding="utf-8")

    calls = []
    restarted = ChatAgentService(repo, runner=lambda **kwargs: (
        calls.append(kwargs["prompt"]) or {"text": "New reply"}
    ))
    status = restarted.status(project, chat, session_id=session_id)

    assert status["status"] == "waiting_ask"
    assert status["waiting_ask"] is True
    restored = chat.ask(project, session_id)["ask"]
    assert restored["status"] == "waiting"
    restarted.turn(
        project, chat, session_id=session_id, message="", ask_id=restored["ask_id"], answers={"confirm": {"value": "yes"}},
        request_id="restart-answer", backend="qwen",
    )
    assert calls == [_chat_prompt("yes", ask_enabled=False, question_context="Question: Continue?\nAnswer: yes")]
    assert chat.queue(project, session_id)["items"] == []
    assert chat.messages(project, session_id)["messages"][0]["ask"]["ask_id"] == created["ask"]["ask_id"]


def test_chat_agent_tool_uses_shared_timeout_contract(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    captured: dict[str, object] = {}

    class Process:
        returncode = 0

        def poll(self):
            return 0

        def communicate(self, input=None, timeout=None):
            captured["input"] = input
            captured["timeout"] = timeout
            return json.dumps({"text": "ok", "session_id": "native"}), ""

    def fake_popen(command, **kwargs):
        captured["command"] = list(command)
        captured["options"] = dict(kwargs)
        return Process()

    monkeypatch.setattr("ui.chat_agent_service.subprocess.Popen", fake_popen)
    service = ChatAgentService(repo)
    value = service._run_tool(
        execution_key=(str(project), "chat-test", "queue-test"),
        project=project,
        backend="qwen",
        model="model-a",
        mode="auto",
        reasoning="high",
        session_id="session-a",
        prompt="hello",
    )

    command = captured["command"]
    assert command[command.index("--timeout") + 1] == str(CHAT_AGENT_TIMEOUT_SECONDS)
    assert captured["timeout"] == CHAT_AGENT_TIMEOUT_SECONDS + CHAT_AGENT_WRAPPER_GRACE_SECONDS
    assert captured["input"] == "hello"
    assert value == {"text": "ok", "session_id": "native"}


def test_chat_agent_tool_timeout_signals_then_forces_cleanup(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)

    class Process:
        returncode = None

        def __init__(self):
            self.calls = 0
            self.signalled = False
            self.killed = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.signalled = True

        def send_signal(self, _signal):
            self.signalled = True

        def kill(self):
            self.killed = True
            self.returncode = -9

        def communicate(self, input=None, timeout=None):
            self.calls += 1
            if self.calls <= 2:
                raise subprocess.TimeoutExpired("chat-agent", timeout or 0)
            return "", ""

    process = Process()
    monkeypatch.setattr(
        "ui.chat_agent_service.subprocess.Popen",
        lambda *args, **kwargs: process,
    )
    service = ChatAgentService(repo)

    with pytest.raises(
        RuntimeError,
        match=f"timed out after {CHAT_AGENT_TIMEOUT_SECONDS} seconds",
    ):
        service._run_tool(
            execution_key=(str(project), "chat-timeout", "queue-timeout"),
            project=project,
            backend="qwen",
            model="",
            mode="auto",
            reasoning="",
            session_id="",
            prompt="hang",
        )

    assert process.signalled is True
    assert process.killed is True
    assert process.calls == 3
    assert CHAT_AGENT_CANCEL_GRACE_SECONDS > 0


@pytest.mark.parametrize("preview", ["Partial reply before stop", chr(96) * 3 + 'chat_ask\n{"type":"chat_ask"'])
def test_chat_turn_cancel_marks_current_item_cancelled_and_runs_queued_next_turn(
    tmp_path: Path,
    monkeypatch,
    preview: str,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    result_box: dict[str, dict] = {}

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(ask=True, ask_transport="daemon_permission_request"),
    )
    monkeypatch.setattr("ui.chat_agent_service.ensure_native_session", lambda *args: "agent-session")
    monkeypatch.setattr("ui.chat_agent_service.pending_native_ask", lambda *args: None)
    activity = {
        "text": preview,
        "details": {"tools": [{"name": "read_file", "status": "completed"}]},
    }
    monkeypatch.setattr("ui.chat_agent_service.chat_activity", lambda *args: dict(activity))

    def fake_runner(**kwargs):
        prompt = str(kwargs["prompt"]).rsplit("\n\n", 1)[0]
        calls.append(prompt)
        if prompt == "first":
            started.set()
            assert release.wait(timeout=4)
        return {"text": f"reply {prompt}", "session_id": "agent-session"}

    service = ChatAgentService(repo, runner=fake_runner)
    worker = threading.Thread(
        target=lambda: result_box.setdefault(
            "value",
            service.turn(
                project,
                chat,
                session_id=session_id,
                message="first",
                backend="qwen",
                request_id="turn-cancel-first",
            ),
        ),
        daemon=True,
    )
    worker.start()
    assert started.wait(timeout=2)

    queued = service.turn(
        project,
        chat,
        session_id=session_id,
        message="second",
        backend="qwen",
        request_id="turn-cancel-second",
    )
    assert queued["status"] == "queued"

    first_cancel = service.cancel_turn(project, chat, session_id=session_id)
    activity.clear()
    repeated_cancel = service.cancel_turn(project, chat, session_id=session_id)
    assert first_cancel["cancelled"] is True
    assert first_cancel["duplicate"] is False
    assert repeated_cancel["duplicate"] is True

    release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert result_box["value"]["status"] == "idle"
    assert len(result_box["value"]["cancelled"]) == 1
    assert calls == ["first", "second"]
    assert chat.queue(project, session_id)["items"] == []
    messages = chat.messages(project, session_id)["messages"]
    kept = [preview] if preview.startswith("Partial") else []
    assert [row["content"] for row in messages] == [
        "first",
        *kept,
        "Agent turn cancelled.",
        "second",
        "reply second",
    ]
    if kept:
        assert messages[1]["role"] == "assistant"
        assert messages[1]["activity"] == {"plan": [], "tools": [{"name": "read_file", "status": "completed"}]}


def test_chat_turn_cancel_http_endpoint_is_non_blocking_and_idempotent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    (repo / "ui" / "data").mkdir(parents=True)
    (repo / "ui" / "static").mkdir(parents=True)
    project.mkdir()
    started = threading.Event()
    release = threading.Event()
    response_box: dict[str, dict] = {}

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(),
    )

    def fake_runner(**kwargs):
        started.set()
        assert release.wait(timeout=4)
        return {"text": "should be discarded", "session_id": "agent-session"}

    server = UIServer(repo, "127.0.0.1", 0)
    server.state.chat_agent = ChatAgentService(repo, runner=fake_runner)
    server.state.project_preferences.update(project, {"agent": "qwen"})
    session_id = server.state.chat_service.sessions(project)["active_session_id"]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.port}"

    turn_thread = threading.Thread(
        target=lambda: response_box.setdefault(
            "turn",
            _json_request(
                f"{base}/api/chat/turn",
                method="POST",
                body={
                    "project": str(project),
                    "session_id": session_id,
                    "message": "long turn",
                    "request_id": "http-cancel-turn",
                },
            ),
        ),
        daemon=True,
    )
    try:
        turn_thread.start()
        assert started.wait(timeout=2)
        cancelled = _json_request(
            f"{base}/api/chat/turn/cancel",
            method="POST",
            body={"project": str(project), "session_id": session_id, "request_id": "http-cancel-request"},
        )
        repeated = _json_request(
            f"{base}/api/chat/turn/cancel",
            method="POST",
            body={"project": str(project), "session_id": session_id, "request_id": "http-cancel-request"},
        )
        assert cancelled["status"] == "cancelling"
        assert cancelled["cancelled"] is True
        assert cancelled["duplicate"] is False
        assert repeated["duplicate"] is True

        release.set()
        turn_thread.join(timeout=5)
        assert not turn_thread.is_alive()
        assert response_box["turn"]["status"] == "idle"
        assert len(response_box["turn"]["cancelled"]) == 1
        assert [row["content"] for row in server.state.chat_service.messages(project, session_id)["messages"]] == [
            "long turn",
            "Agent turn cancelled.",
        ]
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_stale_stop_after_item_execution_does_not_cancel_next_queue_item(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    project = repo / "project"
    project.mkdir(parents=True)
    chat = ChatService()
    session_id = chat.sessions(project)["active_session_id"]
    finalize_started = threading.Event()
    release_finalize = threading.Event()
    calls: list[str] = []
    result_box: dict[str, dict] = {}

    monkeypatch.setattr(
        "ui.chat_agent_service.chat_features",
        lambda *args, **kwargs: ChatFeatureSpec(),
    )

    def fake_runner(**kwargs):
        prompt = str(kwargs["prompt"]).rsplit("\n\n", 1)[0]
        calls.append(prompt)
        return {"text": f"reply {prompt}", "session_id": "agent-session"}

    original_complete = chat.complete_queue_item

    def blocking_complete(project_arg, session_arg, queue_item_id, *, outcome="completed"):
        if outcome == "completed" and not finalize_started.is_set():
            finalize_started.set()
            assert release_finalize.wait(timeout=4)
        return original_complete(project_arg, session_arg, queue_item_id, outcome=outcome)

    chat.complete_queue_item = blocking_complete
    service = ChatAgentService(repo, runner=fake_runner)
    worker = threading.Thread(
        target=lambda: result_box.setdefault(
            "value",
            service.turn(
                project,
                chat,
                session_id=session_id,
                message="first",
                backend="qwen",
                request_id="stale-stop-first",
            ),
        ),
        daemon=True,
    )
    worker.start()
    assert finalize_started.wait(timeout=2)

    queued = service.turn(
        project,
        chat,
        session_id=session_id,
        message="second",
        backend="qwen",
        request_id="stale-stop-second",
    )
    assert queued["status"] == "queued"

    stale = service.cancel_turn(project, chat, session_id=session_id)
    assert stale["cancelled"] is False
    assert stale["status"] == "idle"

    release_finalize.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert result_box["value"]["cancelled"] == []
    assert calls == ["first", "second"]
    assert [row["content"] for row in chat.messages(project, session_id)["messages"]] == [
        "first",
        "reply first",
        "second",
        "reply second",
    ]
