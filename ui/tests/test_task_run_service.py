from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from runner.utils import io_path
from ui import task_run_service
from ui.task_run_service import TaskRunService
from ui.task_service import TaskService
from workspace import WorkspaceBlockedError, PublishResult, WorkspaceError, WorkspaceManager


def _git(path: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=path,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.txt").write_text("base\n", encoding="utf-8")
    workflow = repo / "workflow.yaml"
    workflow.write_text("stages: {}\nflow: []\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _task(
    service: TaskService,
    repo: Path,
    *,
    workspace: str,
    request_id: str | None = None,
    title: str = "Run me",
) -> dict:
    return service.create(
        repo,
        {
            "title": title,
            "items": [{
                "title": "One",
                "prompt": "Implement one",
                "workflow": str(repo / "workflow.yaml"),
                "project": str(repo),
                "workspace": workspace,
            }],
        },
        request_id=request_id or f"create-{workspace}",
    )


def _task_list(
    service: TaskService,
    repo: Path,
    *,
    workspaces: tuple[str, ...] = ("worktree", "worktree"),
) -> dict:
    return service.create(
        repo,
        {
            "title": "Ordered list",
            "items": [
                {
                    "title": f"Item {index + 1}",
                    "prompt": f"Implement item {index + 1}",
                    "workflow": str(repo / "workflow.yaml"),
                    "project": str(repo),
                    "workspace": workspace,
                }
                for index, workspace in enumerate(workspaces)
            ],
        },
        request_id="create-list-" + "-".join(workspaces),
    )


def _service(
    tasks: TaskService,
    repo: Path,
    *,
    runtime: dict,
    launches: list,
    stops: list,
    resumes: list,
    settings: dict | None = None,
    merge_validator=None,
    publish_manager=None,
) -> TaskRunService:
    def launch(project: Path, goal: str | None, **kwargs):
        launches.append((Path(project), goal, dict(kwargs)))
        (Path(project) / "result.txt").write_text("done\n", encoding="utf-8")

    return TaskRunService(
        tasks,
        execution_settings=lambda: dict(settings or {
            "auto_workspace_policy": "busy-worktree",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
        }),
        preferences=lambda _project: {
            "agent": "qwen",
            "model": "model-a",
            "mode": "auto",
            "reasoning": "high",
            "workflow": str(repo / "workflow.yaml"),
        },
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=launch,
        read_runtime=lambda _project, **_kwargs: dict(runtime),
        stop_runtime=lambda project, **_kwargs: stops.append(Path(project)),
        resume_runtime=lambda project, **_kwargs: resumes.append(Path(project)),
        validate_merge=merge_validator,
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
        publish_manager=publish_manager,
        poll_interval=0.05,
        auto_watch=False,
    )


def test_publish_is_explicit_closed_result_action_and_idempotent_by_request(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree", request_id="create-publish")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}

    class Publisher:
        def __init__(self):
            self.calls = []

        def publish(self, prepared, *, branch: str, expected_sha: str):
            self.calls.append((prepared, branch, expected_sha))
            return PublishResult("published", branch, expected_sha)

    publisher = Publisher()
    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=[],
        stops=[],
        resumes=[],
        settings={
            "auto_workspace_policy": "busy-worktree",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
            "auto_merge_worktree": False,
        },
        publish_manager=publisher,
    )

    with pytest.raises(ValueError, match="Closed before Publish"):
        service.publish(repo, created["task_id"], request_id="publish-too-early")
    assert publisher.calls == []

    service.start(repo, created["task_id"], request_id="publish-run")
    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])
    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "worktree_ready"

    published = service.publish(repo, created["task_id"], request_id="publish-1")
    record = published["run"]["workspace_result"]["publish"]
    assert record["status"] == "published"
    assert record["remote"] == "origin"
    assert record["branch"].startswith("local/task/")
    assert record["sha"] == published["run"]["workspace_result"]["snapshot"]["task_snapshot_sha"]
    assert len(publisher.calls) == 1

    repeated = service.publish(repo, created["task_id"], request_id="publish-1")
    assert repeated["run"]["workspace_result"]["publish"] == record
    assert len(publisher.calls) == 1


@pytest.mark.parametrize("completed", [False, True])
def test_delete_inactive_task_removes_its_worktree_in_one_action(tmp_path: Path, completed: bool, monkeypatch):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    task = _task(tasks, repo, workspace="worktree")
    runtime = {"running": True}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])
    started = service.start(repo, task["task_id"], request_id="run-for-delete")
    workspace = started["run"]["workspace"]
    worktree = Path(workspace["worktree_path"])
    with pytest.raises(ValueError, match="Stop the Task"):
        service.delete(repo, task["task_id"], request_id="delete-active")
    runtime.update(running=False, completed=completed, resumable=not completed)
    inactive = service.reconcile(repo, task["task_id"])
    assert inactive["status"] == ("closed" if completed else "paused")
    target_head = _git(repo, "rev-parse", "HEAD").strip()
    if not completed:
        def cleanup_unavailable(_workspace):
            raise WorkspaceError("Workspace is busy")

        with monkeypatch.context() as patches:
            patches.setattr(service._workspaces, "cleanup", cleanup_unavailable)
            with pytest.raises(WorkspaceError, match="Workspace is busy"):
                service.delete(repo, task["task_id"], request_id="delete-once")
        assert tasks.get(repo, task["task_id"])["status"] == "paused"
        assert worktree.is_dir()

    assert service.delete(repo, task["task_id"], request_id="delete-once")["deleted"]
    assert service.delete(repo, task["task_id"], request_id="delete-once")["duplicate"]
    assert not worktree.exists()
    assert subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", "refs/heads/" + workspace["task_branch"]],
        cwd=repo, check=False,
    ).returncode != 0
    assert _git(repo, "rev-parse", "HEAD").strip() == target_head
    assert tasks.list(repo)["tasks"] == []


def test_explicit_workspace_cleanup_preserves_history_and_enables_delete(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree", request_id="create-cleanup")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    started = service.start(repo, created["task_id"], request_id="cleanup-run")
    retained = Path(started["run"]["workspace"]["worktree_path"])
    branch = str(started["run"]["workspace"]["task_branch"])
    assert retained.is_dir()

    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])
    assert closed["status"] == "closed"
    assert closed["edit_policy"]["can_cleanup"] is True
    assert closed["edit_policy"]["can_delete"] is True

    cleaned = service.cleanup(repo, created["task_id"], request_id="cleanup-1")
    assert cleaned["status"] == "closed"
    assert cleaned["workspace_cleanup"]["status"] == "cleaned"
    assert cleaned["edit_policy"]["can_cleanup"] is False
    assert cleaned["edit_policy"]["can_delete"] is True
    assert cleaned["run"]["workspace_result"]["snapshot"]
    assert not retained.exists()
    missing_branch = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/heads/{branch}"],
        cwd=repo,
        text=True,
        capture_output=True,
    )
    assert missing_branch.returncode != 0

    repeated = service.cleanup(repo, created["task_id"], request_id="cleanup-1")
    assert repeated["workspace_cleanup"] == cleaned["workspace_cleanup"]

    deleted = tasks.delete(
        repo,
        created["task_id"],
        request_id="delete-after-cleanup",
    )
    assert deleted["deleted"] is True


def test_invalid_run_request_is_rejected_before_workspace_creation(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main", request_id="create-request-guard")
    runtime = {"running": False, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    with pytest.raises(ValueError, match="request_id is required"):
        service.start(repo, created["task_id"], request_id="")

    branches = _git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert not [name for name in branches if name.startswith("local/task/")]
    worktree_root = repo.parent / "worktrees"
    assert not worktree_root.exists() or not any(worktree_root.iterdir())


@pytest.mark.parametrize(("project_state", "code", "message_fragment"), [
    ("ignored", "task_project_not_tracked", "scratch/local-project"),
    ("no_git", "task_project_git_setup_required", "checked-out branch and an initial commit"),
    ("unborn", "task_project_git_setup_required", "no initial commit"),
])
def test_http_run_explains_project_git_prerequisites_without_creating_worktree(
    tmp_path: Path,
    project_state: str,
    code: str,
    message_fragment: str,
):
    import threading
    import urllib.error
    import urllib.request

    from ui.server import UIServer

    repo = _repo(tmp_path)
    project = repo / "scratch" / "local-project" if project_state == "ignored" else tmp_path / "local-project"
    project.mkdir(parents=True)
    (project / "input.txt").write_text("local input\n", encoding="utf-8")
    if project_state == "ignored":
        ignore = repo / ".git" / "info" / "exclude"
        with ignore.open("a", encoding="utf-8") as file:
            file.write("\n/scratch/\n")
    elif project_state == "unborn":
        _git(project, "init", "-b", "main")
    server = UIServer(repo, "127.0.0.1", 0)
    server.state.add_project(str(project))
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, project, workspace="worktree")
    launches = []
    server.state.task_runs = _service(tasks, repo, runtime={}, launches=launches, stops=[], resumes=[])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/api/tasks/run",
            data=json.dumps({
                "project": str(project),
                "task_id": created["task_id"],
                "request_id": "project-preflight",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        assert error.value.code == 409
        payload = json.loads(error.value.read())
        assert payload["code"] == code
        assert payload["retryable"] is False
        assert payload["request_id"] == "project-preflight"
        assert message_fragment in payload["message"]

        assert launches == []
        assert tasks.get(project, created["task_id"])["status"] == "new"
        assert not (tmp_path / "worktrees").exists()
        assert not _git(repo, "branch", "--list", "local/task/*")
        if project_state == "unborn":
            assert not _git(project, "branch", "--list")
        assert (project / "input.txt").read_text(encoding="utf-8") == "local input\n"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_local_task_list_runs_in_project_with_independent_runtime_history(tmp_path: Path):
    project = tmp_path / "plain"
    project.mkdir()
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task_list(tasks, project, workspaces=("auto", "main"))
    other = _task(tasks, project, workspace="auto")
    runtime = {}
    launches = []
    service = _service(tasks, project, runtime=runtime, launches=launches, stops=[], resumes=[], settings={
        "auto_workspace_policy": "always-worktree",
        "allow_concurrent_main_tasks": True,
        "merge_failure_limit": 3,
    })

    options = {row["value"]: row for row in service.workspace_options(project)["options"]}
    assert options["auto"]["reason"] == "local_folder"
    assert options["auto"]["enabled"]
    assert options["main"]["enabled"]
    assert not options["worktree"]["enabled"]
    first = service.start(project, created["task_id"], request_id="local-list")
    assert first["run"]["workspace"]["kind"] == "local"
    assert launches[0][0] == project
    assert len(launches) == 1
    with pytest.raises(WorkspaceBlockedError, match="active.*folder"):
        service.start(project, other["task_id"], request_id="parallel-local")

    runtime.update(completed=True)
    second = service.reconcile(project, created["task_id"])
    assert second["completed_item_count"] == 1
    assert launches[1][0] == project
    assert launches[0][2]["work_dir"] != launches[1][2]["work_dir"]
    closed = service.reconcile(project, created["task_id"])
    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "local_completed"
    assert closed["run"]["workspace_result"] == {"kind": "local", "path": str(project)}
    assert not closed["edit_policy"]["can_cleanup"]
    assert closed["edit_policy"]["can_delete"]
    assert not (project / ".git").exists()
    assert not (tmp_path / "worktrees").exists()


def _wait_for_task(service, project, task_id, predicate, timeout=12):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = service.get(project, task_id)
        if predicate(task):
            return task
        time.sleep(0.05)
    pytest.fail(f"Task did not reach the expected state: {task.get('status')}, {task.get('run')}")


def test_queued_task_waits_for_local_folder_and_preserves_order(tmp_path: Path):
    project = tmp_path / "folder"
    project.mkdir()
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    launches = []
    service = _service(tasks, project, runtime={}, launches=launches, stops=[], resumes=[])
    service._read_runtime = lambda _project, **options: (
        {"completed": not active["busy"], "running": active["busy"]}
        if options else {"running": active["external"]}
    )
    active = {"busy": True, "external": True}
    service._auto_watch = True
    def draft(title):
        return {"title": title, "items": [{
            "title": title, "prompt": title, "workflow": str(project / "workflow.yaml"),
            "project": str(project), "workspace": "auto",
        }]}
    first = service.create_and_enqueue(project, draft("first"), request_id="first", project_id="")
    second = service.create_and_enqueue(project, draft("second"), request_id="second", project_id="")
    assert first["queued"] and second["queued"] and not launches
    active["external"] = False
    _wait_for_task(service, project, first["task_id"], lambda row: row["status"] == "ongoing")
    assert [entry[1] for entry in launches] == ["first"]
    active["busy"] = False
    _wait_for_task(service, project, second["task_id"], lambda row: row["status"] == "closed")
    assert [entry[1] for entry in launches] == ["first", "second"]


def test_watcher_merges_after_dirty_target_is_clean(tmp_path: Path):
    project = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    task = _task(tasks, project, workspace="main")
    runtime = {"running": True}
    service = _service(tasks, project, runtime=runtime, launches=[], stops=[], resumes=[])
    service._auto_watch = True
    service.start(project, task["task_id"], request_id="wait-for-target")
    original = (project / "app.txt").read_bytes()
    (project / "app.txt").write_text("uncommitted user edit", encoding="utf-8")
    runtime.update(running=False, completed=True)
    _wait_for_task(service, project, task["task_id"], lambda row: row["run"]["phase"] == "waiting_target_clean")
    assert not (project / "result.txt").exists()
    (project / "app.txt").write_bytes(original)
    task = _wait_for_task(service, project, task["task_id"], lambda row: row["status"] == "closed")
    assert task["run"]["phase"] == "merged"
    assert (project / "result.txt").read_text(encoding="utf-8") == "done\n"


def test_missing_merge_head_can_be_released_without_removing_worktree(tmp_path: Path):
    project = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    first = _task(tasks, project, workspace="worktree", request_id="orphan")
    second = _task(tasks, project, workspace="worktree", request_id="successor")
    runtime = {"running": True}
    service = _service(tasks, project, runtime=runtime, launches=[], stops=[], resumes=[])
    head = service.start(project, first["task_id"], request_id="orphan-run")
    service.start(project, second["task_id"], request_id="successor-run")
    blocked_file = project / "result.txt"
    blocked_file.write_text("local version", encoding="utf-8")
    runtime.update(running=False, completed=True)
    assert service.reconcile(project, first["task_id"])["run"]["phase"] == "waiting_target_clean"
    waiting = service.reconcile(project, second["task_id"])
    merge = waiting["run"]["workspace_result"]["merge"]
    assert merge["status"] == "pending_merge"
    assert merge["blocking_task_id"] == first["task_id"]
    release = {
        "blocking_task_id": first["task_id"],
        "blocking_run_number": 1,
        "projects": [project],
    }
    with pytest.raises(ValueError, match="preceding Task still exists"):
        service.release_missing_merge_head(project, second["task_id"], **release)

    # Reproduce a restored/cleared Task store with the old Git queue still present.
    store = tasks._load(project)
    store["tasks"] = [row for row in store["tasks"] if row["task_id"] != first["task_id"]]
    tasks._write(project, store)
    updated = service.release_missing_merge_head(project, second["task_id"], **release)
    assert updated["run"]["phase"] == "waiting_target_clean"
    assert blocked_file.read_text(encoding="utf-8") == "local version"
    assert Path(head["run"]["workspace"]["project_root"]).is_dir()
    with pytest.raises(ValueError, match="entry changed"):
        service.release_missing_merge_head(project, second["task_id"], **release)

    blocked_file.unlink()
    assert service.reconcile(project, second["task_id"])["run"]["phase"] == "merged"
    assert blocked_file.read_text(encoding="utf-8") == "done\n"


@pytest.mark.parametrize("legacy_head", [False, True])
def test_restart_releases_only_a_verified_idle_missing_merge_head(tmp_path: Path, legacy_head: bool):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    first = _task(tasks, repo, workspace="worktree", request_id="queue-owner")
    second = _task(tasks, repo, workspace="worktree", request_id="waiting-task")
    runtime = {"running": True}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])
    first_run = service.start(repo, first["task_id"], request_id="owner-run")
    service.start(repo, second["task_id"], request_id="waiting-run")
    local_file = repo / "result.txt"
    local_file.write_text("user edit", encoding="utf-8")
    runtime.update(running=False, completed=True)
    assert service.reconcile(repo, first["task_id"])["run"]["phase"] == "waiting_target_clean"
    assert service.reconcile(repo, second["task_id"])["run"]["phase"] == "pending_merge"
    pending = service.tasks.get(repo, second["task_id"])["run"]["workspace_result"]["merge"]
    assert bool(pending["blocking_project_root"])

    if legacy_head:
        from workspace.merge_queue import MergeQueue
        queue = MergeQueue(repo, "main")
        state = json.loads(queue.path.read_text(encoding="utf-8"))
        state["entries"][0].pop("source_project_root")
        queue.path.write_text(json.dumps(state), encoding="utf-8")

    restarted_tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    restarted = _service(restarted_tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])
    restarted._registered_projects = lambda: [repo]
    assert restarted.reconcile(repo, second["task_id"])["run"]["phase"] == "pending_merge"

    # Losing the Task store entry leaves the original Git Worktree intact.
    store = restarted_tasks._load(repo)
    store["tasks"] = [row for row in store["tasks"] if row["task_id"] != first["task_id"]]
    restarted_tasks._write(repo, store)
    local_file.unlink()
    merge_head = repo / ".git" / "MERGE_HEAD"
    merge_head.write_text(_git(repo, "rev-parse", "HEAD") + "\n", encoding="utf-8")
    assert restarted.reconcile(repo, second["task_id"])["run"]["phase"] == "pending_merge"
    assert merge_head.is_file() and not local_file.exists()
    merge_head.unlink()

    restarted._auto_watch = True
    restarted.recover([repo])
    result = _wait_for_task(restarted, repo, second["task_id"], lambda row: row["status"] == "closed")
    assert result["run"]["phase"] == "merged"
    assert local_file.read_text(encoding="utf-8") == "done\n"
    assert Path(first_run["run"]["workspace"]["project_root"]).is_dir()


def test_http_runs_real_command_workflow_in_plain_project(tmp_path: Path):
    import threading
    import time
    import urllib.error
    import urllib.parse
    import urllib.request

    from ui.server import UIServer

    app = tmp_path / "app"
    app.mkdir()
    source = Path(__file__).resolve().parents[2]
    (app / "ai_task_runner.py").write_text(
        "import runpy, sys\n"
        f"sys.path.insert(0, {str(source)!r})\n"
        f"runpy.run_path({str(source / 'ai_task_runner.py')!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    project = tmp_path / "plain"
    project.mkdir()
    (project / "write_result.py").write_text(
        "from pathlib import Path\nPath('result.txt').write_text('done', encoding='utf-8')\n",
        encoding="utf-8",
    )
    workflow = project / "workflow.yaml"
    workflow.write_text(
        "stages:\n  write:\n    type: command\n    status: Run local command\n"
        "    command: ['{python}', '{project_root}/write_result.py']\nflow: [write]\n",
        encoding="utf-8",
    )
    app_workflows = app / "runner" / "assets" / "workflows"
    app_workflows.mkdir(parents=True)
    (app_workflows / workflow.name).write_text(workflow.read_text(encoding="utf-8"), encoding="utf-8")
    server = UIServer(app, "127.0.0.1", 0)
    server.state.add_project(str(project))
    server.state.project_preferences.update(project, {"agent": "qwen"})
    created = server.state.tasks.create(project, {
        "title": "Run local command",
        "items": [{
            "title": "Run local command",
            "prompt": "Run the command in the existing folder",
            "workflow": str(app_workflows / workflow.name),
            "project": str(project),
            "workspace": "auto",
        }],
    }, request_id="create-real-local")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.port}/api/tasks"
        request = urllib.request.Request(
            url + "/run",
            data=json.dumps({
                "project": str(project),
                "task_id": created["task_id"],
                "request_id": "run-real-local",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                started = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            pytest.fail(exc.read().decode("utf-8"))
        assert started["run"]["workspace"]["kind"] == "local"
        query = urllib.parse.urlencode({"project": str(project)})
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            with urllib.request.urlopen(url + "?" + query, timeout=5) as response:
                task = json.loads(response.read())["tasks"][0]
            if task["status"] != "ongoing":
                break
            time.sleep(0.2)
        assert task["status"] == "closed", task
        assert task["runner_runtime"]["completed"]
        assert task["run"]["workspace_result"] == {"kind": "local", "path": str(project)}
        assert (project / "result.txt").read_text(encoding="utf-8") == "done"
        assert not (project / ".git").exists()
        assert not (project / ".ai-task-runner" / "state.json").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("legacy", [False, True])
def test_task_list_waits_for_each_worktree_merge(tmp_path: Path, legacy: bool):
    repo = _repo(tmp_path)
    requirements = lambda _p, _w: {"exists": True}
    tasks = TaskService(workflow_requirements=requirements)
    created = _task_list(tasks, repo)
    task_id = created["task_id"]
    runtime = {"running": True}
    launches = []
    settings = {
        "auto_workspace_policy": "busy-worktree",
        "merge_failure_limit": 3,
        "auto_merge_worktree": False,
    }
    service = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[], settings=settings)
    first = service.start(repo, task_id, request_id="run-list")
    first_root = Path(first["run"]["workspace"]["project_root"])
    (first_root / "result.txt").rename(first_root / "first.txt")

    runtime.update(running=False, completed=True)
    waiting = service.reconcile(repo, task_id)
    assert waiting["status"] == "ongoing"
    assert waiting["run"]["phase"] == "worktree_ready"
    assert waiting["completed_item_count"] == 0
    assert [entry[1] for entry in launches] == ["Implement item 1"]
    assert not (repo / "first.txt").exists()

    if legacy:
        state = tasks._load(repo)
        state["tasks"][0]["completed_item_count"] = 1
        tasks._write(repo, state)

    reopened = TaskService(workflow_requirements=requirements)
    service = _service(reopened, repo, runtime=runtime, launches=launches, stops=[], resumes=[], settings=settings)
    waiting = service.reconcile(repo, task_id)
    assert waiting["run"]["run_number"] == 1
    assert waiting["completed_item_count"] == 0
    with pytest.raises(ValueError, match="between completed Task List items"):
        service.start(repo, task_id, request_id="skip-merge")
    assert len(launches) == 1

    runtime.update(running=True, completed=False)
    second = service.merge(repo, task_id)
    second_root = Path(second["run"]["workspace"]["project_root"])
    assert second["status"] == "ongoing"
    assert second["run"]["run_number"] == 2
    assert second["run"]["item_index"] == 1
    assert second["completed_item_count"] == 1
    assert second_root != first_root
    assert (second_root / "first.txt").read_text(encoding="utf-8") == "done\n"
    assert second["history"][0]["phase"] == "merged"
    assert [entry[1] for entry in launches] == ["Implement item 1", "Implement item 2"]
    assert service.start(repo, task_id, request_id="run-list")["run"]["run_number"] == 2
    assert len(launches) == 2

    runtime.update(running=False, completed=True)
    waiting = service.reconcile(repo, task_id)
    assert waiting["status"] == "ongoing"
    assert waiting["run"]["phase"] == "worktree_ready"
    assert waiting["completed_item_count"] == 1
    if legacy:
        state = reopened._load(repo)
        state["tasks"][0].update(status="closed", completed_item_count=2)
        reopened._write(repo, state)
        waiting = service.get(repo, task_id)
        assert waiting["completed_item_count"] == 1
        assert waiting["status"] == "ongoing"

    closed = service.merge(repo, task_id)
    assert closed["status"] == "closed"
    assert closed["completed_item_count"] == 2
    assert closed["run"]["run_number"] == 2
    assert closed["run"]["phase"] == "merged"
    assert (repo / "result.txt").read_text(encoding="utf-8") == "done\n"


def test_task_list_without_changes_advances_when_automatic_merge_is_off(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    task_id = _task_list(tasks, repo)["task_id"]
    launches = []
    runtime = {"running": True}
    service = _service(
        tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[],
        settings={"auto_workspace_policy": "busy-worktree", "auto_merge_worktree": False},
    )
    first = service.start(repo, task_id, request_id="no-change-run")
    (Path(first["run"]["workspace"]["project_root"]) / "result.txt").unlink()
    runtime.update(running=False, completed=True)
    second = service.reconcile(repo, task_id)
    assert second["run"]["item_index"] == 1
    assert second["completed_item_count"] == 1
    assert second["history"][0]["phase"] == "no_changes"
    assert len(launches) == 2


def test_task_list_conflict_fallback_waits_and_can_merge_after_target_changes(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    task_id = _task_list(tasks, repo)["task_id"]
    launches = []
    runtime = {"running": True}
    service = _service(
        tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[],
        settings={"auto_workspace_policy": "busy-worktree", "merge_failure_limit": 0},
        merge_validator=lambda *_args, **_kwargs: "PASS",
    )
    first = service.start(repo, task_id, request_id="fallback-list")
    first_root = Path(first["run"]["workspace"]["project_root"])
    (first_root / "app.txt").write_text("first change", encoding="utf-8")
    (repo / "app.txt").write_text("conflicting change", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "Conflicting target")
    runtime.update(running=False, completed=True)

    waiting = service.reconcile(repo, task_id)
    assert waiting["run"]["phase"] == "worktree_ready"
    assert waiting["run"]["workspace_result"]["delivery_fallback"]["reason"] == "merge_failure_limit_exceeded"
    assert waiting["completed_item_count"] == 0
    assert service.reconcile(repo, task_id)["run"]["run_number"] == 1
    assert len(launches) == 1

    # Once the target conflict is resolved, a direct merge can deliver the retained run.
    (repo / "app.txt").write_text("first change", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "Resolve conflicting target")
    runtime.update(running=True, completed=False)
    second = service.merge(repo, task_id)
    assert second["run"]["item_index"] == 1
    assert second["completed_item_count"] == 1
    assert second["merge_failure_count"] == 0
    assert second["history"][0]["merge_failure_count"] == 1
    assert second["history"][0]["phase"] == "merged"
    assert "delivery_fallback" not in second["history"][0]["workspace_result"]
    assert len(launches) == 2


def test_task_list_restart_between_children_starts_only_next_child(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task_list(tasks, repo)
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    first_service = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[])

    first = first_service.start(repo, created["task_id"], request_id="run-list-restart")
    first_workspace = dict(first["run"]["workspace"])
    tasks.transition_run(
        repo,
        created["task_id"],
        1,
        phase="merged",
        status="ongoing",
        workspace_result={"merge": {"status": "merged"}},
        completed_item_count=1,
    )

    restarted = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[])
    second = restarted.reconcile(repo, created["task_id"])

    assert second["status"] == "ongoing"
    assert second["run"]["run_number"] == 2
    assert second["run"]["item_index"] == 1
    assert second["completed_item_count"] == 1
    assert second["history"][0]["workspace"] == first_workspace
    assert second["run"]["workspace"]["project_root"] != first_workspace["project_root"]
    assert [entry[1] for entry in launches] == [
        "Implement item 1",
        "Implement item 2",
    ]


def test_restart_relaunches_durable_launching_workspace_without_new_identity(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree")
    manager = WorkspaceManager(worktree_root=repo.parent / "worktrees")
    prepared = manager.prepare(
        repo,
        task_id=created["task_id"],
        run_number=1,
        requested_mode="worktree",
        execution_settings={
            "auto_workspace_policy": "busy-worktree",
            "allow_concurrent_main_tasks": False,
        },
        main_running=False,
    )
    tasks.begin_run(
        repo,
        created["task_id"],
        request_id="durable-before-launch",
        workspace=prepared.as_dict(),
    )
    runtime = {
        "running": False,
        "launching": False,
        "completed": False,
        "resumable": False,
        "stale": False,
        "has_state": False,
        "actions": {},
    }
    launches = []
    restarted = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[])

    running = restarted.reconcile(repo, created["task_id"])

    assert running["status"] == "ongoing"
    assert running["run"]["phase"] == "running"
    assert running["run"]["run_number"] == 1
    assert running["run"]["workspace"] == prepared.as_dict()
    assert len(launches) == 1
    assert launches[0][0] == prepared.project_root
    assert launches[0][1] == "Implement one"


def test_task_and_quick_goal_fail_closed_when_git_preflight_cannot_prepare_worktree(tmp_path: Path):
    repo = _repo(tmp_path)
    _git(repo, "checkout", "--detach")
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    launches = []
    service = _service(
        tasks,
        repo,
        runtime={"running": False, "launching": False, "completed": False, "resumable": False, "actions": {}},
        launches=launches,
        stops=[],
        resumes=[],
        settings={
            "auto_workspace_policy": "always-worktree",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
        },
    )

    created = _task(tasks, repo, workspace="worktree", request_id="preflight-task-create")
    with pytest.raises(WorkspaceError, match="detached HEAD"):
        service.start(repo, created["task_id"], request_id="preflight-task-run")

    unchanged = tasks.get(repo, created["task_id"])
    assert unchanged["status"] == "new"
    assert unchanged["run_count"] == 0
    assert "run" not in unchanged
    assert launches == []

    goal = service.start_goal(
        repo,
        "Quick Goal must fail closed before Runner launch",
        request_id="preflight-goal",
        project_id="project-fixture",
    )
    assert goal["goal_run_started"] is False
    assert "detached HEAD" in goal["goal_run_error"]
    assert goal["status"] == "new"
    assert goal["run_count"] == 0
    assert "run" not in goal
    assert launches == []

    stored = tasks.list(repo)["tasks"]
    assert len(stored) == 2
    assert {row["status"] for row in stored} == {"new"}
    assert not [name for name in _git(repo, "branch", "--format=%(refname:short)").splitlines() if name.startswith("local/task/")]


def test_quick_goal_create_and_run_is_idempotent(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, w: {"exists": Path(w).name == "workflow.yaml"})
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    service = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[])

    first = service.start_goal(
        repo,
        "Implement the quick goal",
        request_id="goal-command-1",
        project_id="project-fixture",
    )
    duplicate = service.start_goal(
        repo,
        "Implement the quick goal",
        request_id="goal-command-1",
        project_id="project-fixture",
    )

    assert first["goal_run_started"] is True
    assert first["status"] == "ongoing"
    assert first["run"]["phase"] == "running"
    assert first["run"]["workspace"]["requested_mode"] == "auto"
    assert first["items"][0]["prompt"] == "Implement the quick goal"
    assert first["items"][0]["workflow"] == str(repo / "workflow.yaml")
    assert duplicate["task_id"] == first["task_id"]
    assert duplicate["run_count"] == 1
    assert len(tasks.list(repo)["tasks"]) == 1
    assert len(launches) == 1


def test_quick_goal_defaults_to_ralphy_and_fails_closed_for_invalid_inputs(tmp_path: Path):
    repo = _repo(tmp_path)
    accepted = []

    def requirements(_project: Path, workflow: str):
        accepted.append(workflow)
        return {
            "exists": workflow == "ralphy_ai_validate.yaml",
            "requires_python_validator": workflow == "validator.workflow.yaml",
        }

    tasks = TaskService(workflow_requirements=requirements)
    service = TaskRunService(
        tasks,
        execution_settings=lambda: {
            "auto_workspace_policy": "busy-worktree",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
        },
        preferences=lambda _project: {"agent": "qwen", "model": "", "mode": "auto", "workflow": ""},
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=lambda *_args, **_kwargs: None,
        read_runtime=lambda _project: {"running": True, "launching": False, "completed": False, "actions": {}},
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
        auto_watch=False,
    )

    with pytest.raises(ValueError, match="@goal spec is required"):
        service.start_goal(repo, "   ", request_id="empty-goal")
    assert tasks.list(repo)["tasks"] == []

    started = service.start_goal(repo, "Fallback workflow", request_id="goal-fallback")
    assert started["items"][0]["workflow"] == "ralphy_ai_validate.yaml"
    assert "ralphy_ai_validate.yaml" in accepted

    missing_tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": False})
    before_missing = missing_tasks.list(repo)["tasks"]
    missing = TaskRunService(
        missing_tasks,
        execution_settings=lambda: {"auto_workspace_policy": "busy-worktree", "merge_failure_limit": 3, "allow_concurrent_main_tasks": False},
        preferences=lambda _project: {"agent": "qwen", "model": "", "mode": "auto", "workflow": "missing.workflow.yaml"},
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=lambda *_args, **_kwargs: None,
        read_runtime=lambda _project: {},
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "missing-worktrees"),
        auto_watch=False,
    )
    with pytest.raises(ValueError, match="Workflow does not exist"):
        missing.start_goal(repo, "Missing workflow", request_id="goal-missing")
    assert missing_tasks.list(repo)["tasks"] == before_missing

    validator_tasks = TaskService(
        workflow_requirements=lambda _p, _w: {"exists": True, "requires_python_validator": True}
    )
    before_validator = validator_tasks.list(repo)["tasks"]
    validator = TaskRunService(
        validator_tasks,
        execution_settings=lambda: {"auto_workspace_policy": "busy-worktree", "merge_failure_limit": 3, "allow_concurrent_main_tasks": False},
        preferences=lambda _project: {"agent": "qwen", "model": "", "mode": "auto", "workflow": "validator.workflow.yaml"},
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=lambda *_args, **_kwargs: None,
        read_runtime=lambda _project: {},
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "validator-worktrees"),
        auto_watch=False,
    )
    with pytest.raises(ValueError, match="File Validator is required"):
        validator.start_goal(repo, "Needs validator", request_id="goal-validator")
    assert validator_tasks.list(repo)["tasks"] == before_validator


def test_quick_goal_uses_saved_validation_inputs_for_selected_workflow(tmp_path: Path):
    repo = _repo(tmp_path)
    workflow = repo / "workflow.yaml"
    validator = repo / "validator.py"
    ai_prompt = repo / "review.md"
    validator.write_text("raise SystemExit(0)\n", encoding="utf-8")
    ai_prompt.write_text("Check the delivered goal.\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Add validation resources")
    tasks = TaskService(workflow_requirements=lambda *_: {
        "exists": True, "requires_python_validator": True, "has_ai_validator": True,
    })
    launches = []
    service = TaskRunService(
        tasks,
        execution_settings=lambda: {
            "auto_workspace_policy": "always-main",
            "allow_concurrent_main_tasks": False,
        },
        preferences=lambda _: {
            "workflow": workflow.name,
            "validators": {str(workflow): str(validator)},
            "ai_validator_prompts": {str(workflow): str(ai_prompt)},
        },
        backend_default=lambda _: "qwen",
        resolve_workflow=lambda _project, _selected: workflow,
        launch=lambda *_args, **kwargs: launches.append(kwargs),
        read_runtime=lambda _: {"running": True},
        stop_runtime=lambda _: None,
        resume_runtime=lambda _: None,
        auto_watch=False,
    )
    started = service.start_goal(repo, "Verify quick goal validation", request_id="goal-validation")
    assert started["goal_run_started"]
    assert started["items"][0]["validator"] == str(validator)
    assert started["items"][0]["ai_validator_prompt_file"] == str(ai_prompt)
    assert len(launches) == 1


@pytest.mark.parametrize(
    ("policy", "allow_concurrent", "expected"),
    [
        ("busy-worktree", False, {"auto": (True, "worktree"), "main": (False, ""), "worktree": (True, "worktree")}),
        ("always-main", False, {"auto": (False, ""), "main": (False, ""), "worktree": (True, "worktree")}),
        ("always-worktree", False, {"auto": (True, "worktree"), "main": (False, ""), "worktree": (True, "worktree")}),
        ("busy-worktree", True, {"auto": (True, "worktree"), "main": (True, "main"), "worktree": (True, "worktree")}),
        ("always-main", True, {"auto": (True, "main"), "main": (True, "main"), "worktree": (True, "worktree")}),
        ("always-worktree", True, {"auto": (True, "worktree"), "main": (True, "main"), "worktree": (True, "worktree")}),
    ],
)
def test_workspace_options_reuse_canonical_resolver_for_main_busy_matrix(
    tmp_path: Path,
    policy: str,
    allow_concurrent: bool,
    expected: dict[str, tuple[bool, str]],
):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    running = _task(tasks, repo, workspace="main", request_id=f"workspace-options-running-{policy}-{allow_concurrent}")
    service = _service(
        tasks,
        repo,
        runtime={"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}},
        launches=[],
        stops=[],
        resumes=[],
        settings={
            "auto_workspace_policy": policy,
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": allow_concurrent,
        },
    )
    started = service.start(
        repo,
        running["task_id"],
        request_id=f"workspace-options-run-{policy}-{allow_concurrent}",
    )
    assert started["run"]["workspace"]["effective_mode"] == "main"

    value = service.workspace_options(repo)
    rows = {row["value"]: row for row in value["options"]}

    assert value["main_running"] is True
    assert value["auto_workspace_policy"] == policy
    assert value["allow_concurrent_main_tasks"] is allow_concurrent
    for mode, (enabled, effective_mode) in expected.items():
        assert rows[mode]["enabled"] is enabled
        assert rows[mode]["effective_mode"] == effective_mode
        assert bool(rows[mode]["error"]) is (not enabled)


@pytest.mark.parametrize(
    ("policy", "expected_mode", "expected_started"),
    [
        ("busy-worktree", "worktree", True),
        ("always-worktree", "worktree", True),
        ("always-main", None, False),
    ],
)
def test_quick_goal_main_busy_uses_global_auto_policy(
    tmp_path: Path, policy: str, expected_mode: str | None, expected_started: bool
):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    existing = _task(tasks, repo, workspace="main", request_id=f"existing-{policy}")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=launches,
        stops=[],
        resumes=[],
        settings={
            "auto_workspace_policy": policy,
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
        },
    )
    service.start(repo, existing["task_id"], request_id=f"existing-run-{policy}")

    goal = service.start_goal(repo, "Busy quick goal", request_id=f"goal-busy-{policy}")

    assert goal["goal_run_started"] is expected_started
    if expected_started:
        assert goal["status"] == "ongoing"
        assert goal["run"]["workspace"]["effective_mode"] == expected_mode
        assert len(launches) == 2
    else:
        assert goal["status"] == "new"
        assert "run" not in goal
        assert "busy" in goal["goal_run_error"].lower()
        assert len(launches) == 1
        tasks.transition_run(
            repo, existing["task_id"], 1, phase="stopped", status="paused"
        )
        retried = service.start_goal(repo, "Busy quick goal", request_id=f"goal-busy-{policy}")
        assert retried["task_id"] == goal["task_id"]
        assert retried["goal_run_started"] is True
        assert retried["run"]["workspace"]["effective_mode"] == "main"
        assert len(tasks.list(repo)["tasks"]) == 2


def test_quick_goal_launch_failure_is_durable_paused_and_not_relaunched(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    calls = []

    def fail_launch(project: Path, _goal: str | None, **_kwargs):
        calls.append(Path(project))
        raise RuntimeError("quick goal launch failed")

    service = TaskRunService(
        tasks,
        execution_settings=lambda: {"auto_workspace_policy": "busy-worktree", "merge_failure_limit": 3, "allow_concurrent_main_tasks": False},
        preferences=lambda _project: {"agent": "qwen", "model": "", "mode": "auto", "workflow": str(repo / "workflow.yaml")},
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=fail_launch,
        read_runtime=lambda _project: {"running": False, "launching": False, "completed": False, "actions": {}},
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
        auto_watch=False,
    )

    failed = service.start_goal(repo, "Launch failure", request_id="goal-launch-fail")
    duplicate = service.start_goal(repo, "Launch failure", request_id="goal-launch-fail")

    assert failed["goal_run_started"] is False
    assert failed["status"] == "paused"
    assert failed["run"]["phase"] == "launch_failed"
    assert "quick goal launch failed" in failed["goal_run_error"]
    assert duplicate["task_id"] == failed["task_id"]
    assert duplicate["run"]["workspace"] == failed["run"]["workspace"]
    assert duplicate["goal_run_started"] is False
    assert len(calls) == 1


def test_concurrent_main_tasks_run_in_distinct_isolated_worktrees(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    first = _task(
        tasks,
        repo,
        workspace="main",
        request_id="create-main-a",
        title="Main A",
    )
    second = _task(
        tasks,
        repo,
        workspace="main",
        request_id="create-main-b",
        title="Main B",
    )
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=launches,
        stops=[],
        resumes=[],
        settings={
            "auto_workspace_policy": "always-main",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": True,
        },
    )

    running_a = service.start(repo, first["task_id"], request_id="run-main-a")
    running_b = service.start(repo, second["task_id"], request_id="run-main-b")

    workspace_a = running_a["run"]["workspace"]
    workspace_b = running_b["run"]["workspace"]
    assert running_a["status"] == running_b["status"] == "ongoing"
    assert workspace_a["effective_mode"] == workspace_b["effective_mode"] == "main"
    assert workspace_a["target_branch"] == workspace_b["target_branch"] == "main"
    assert workspace_a["task_branch"] != workspace_b["task_branch"]
    assert workspace_a["project_root"] != workspace_b["project_root"]
    assert launches[0][0] == Path(workspace_a["project_root"])
    assert launches[1][0] == Path(workspace_b["project_root"])
    assert not (repo / "result.txt").exists()


def test_task_run_worktree_closes_as_worktree_ready_without_touching_project(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches, stops, resumes = [], [], []
    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=launches,
        stops=stops,
        resumes=resumes,
        settings={
            "auto_workspace_policy": "busy-worktree",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
            "auto_merge_worktree": False,
        },
    )

    started = service.start(repo, created["task_id"], request_id="run-1")
    assert started["status"] == "ongoing"
    assert started["run"]["run_number"] == 1
    assert started["run"]["workspace"]["effective_mode"] == "worktree"
    assert launches[0][0] != repo
    assert not (repo / "result.txt").exists()

    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])
    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "worktree_ready"
    assert closed["completed_item_count"] == 1
    assert closed["run"]["workspace_result"]["merge"]["status"] == "worktree_ready"
    assert not (repo / "result.txt").exists()

    blocked = repo / "result.txt"
    blocked.write_text("untracked user version", encoding="utf-8")
    service._auto_watch = True
    waiting = service.merge(repo, created["task_id"])
    assert waiting["run"]["phase"] == "waiting_target_clean"
    assert "result.txt" in waiting["run"]["error"]
    assert blocked.read_text(encoding="utf-8") == "untracked user version"
    blocked.unlink()
    merged = _wait_for_task(service, repo, created["task_id"], lambda row: row["status"] == "closed")
    assert merged["run"]["phase"] == "merged"
    assert blocked.read_text(encoding="utf-8") == "done\n"


def test_task_run_worktree_auto_merges_by_default_and_respects_per_task_override(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree", request_id="auto-merge-default")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    service.start(repo, created["task_id"], request_id="run-auto-merge-1")
    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])
    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "merged"
    assert closed["run"]["workspace_result"]["merge"]["status"] == "merged"
    assert (repo / "result.txt").read_text(encoding="utf-8") == "done\n"

    # Per-task auto_merge="off" overrides global auto_merge_worktree=True
    manual_task = tasks.create(
        repo,
        {
            "title": "Manual merge override",
            "items": [{
                "title": "Implement manual",
                "prompt": "Implement manual",
                "workflow": str(repo / "workflow.yaml"),
                "project": str(repo),
                "workspace": "worktree",
                "auto_merge": "off",
            }],
        },
        request_id="create-manual-override",
    )
    runtime.update({"running": True, "completed": False})
    service.start(repo, manual_task["task_id"], request_id="run-manual-override")
    runtime.update({"running": False, "completed": True})
    manual_closed = service.reconcile(repo, manual_task["task_id"])
    assert manual_closed["status"] == "closed"
    assert manual_closed["run"]["phase"] == "worktree_ready"

    # Per-task auto_merge="on" overrides global auto_merge_worktree=False
    off_service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=[],
        stops=[],
        resumes=[],
        settings={
            "auto_workspace_policy": "busy-worktree",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
            "auto_merge_worktree": False,
        },
    )
    on_task = tasks.create(
        repo,
        {
            "title": "Force auto merge override",
            "items": [{
                "title": "Implement force auto",
                "prompt": "Implement force auto",
                "workflow": str(repo / "workflow.yaml"),
                "project": str(repo),
                "workspace": "worktree",
                "auto_merge": "on",
            }],
        },
        request_id="create-on-override",
    )
    runtime.update({"running": True, "completed": False})
    on_started = off_service.start(repo, on_task["task_id"], request_id="run-on-override")
    on_worktree = Path(on_started["run"]["workspace"]["project_root"])
    (on_worktree / "result.txt").write_text("override delivered\n", encoding="utf-8")
    runtime.update({"running": False, "completed": True})
    on_closed = off_service.reconcile(repo, on_task["task_id"])
    assert on_closed["status"] == "closed"
    assert on_closed["run"]["phase"] == "merged"
    assert (repo / "result.txt").read_text(encoding="utf-8") == "override delivered\n"


def test_task_run_main_merges_unchanged_target_and_is_idempotent(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    started = service.start(repo, created["task_id"], request_id="main-run")
    assert started["run"]["workspace"]["effective_mode"] == "main"
    duplicate = service.start(repo, created["task_id"], request_id="main-run")
    assert duplicate["run"]["run_number"] == 1

    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])
    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "merged"
    assert closed["run"]["workspace_result"]["merge"]["status"] == "merged"
    assert (repo / "result.txt").read_text(encoding="utf-8") == "done\n"
    assert _git(repo, "branch", "--show-current") == "main"


def test_main_no_changes_closes_with_explicit_no_changes_phase(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    started = service.start(repo, created["task_id"], request_id="main-no-changes")
    task_root = Path(started["run"]["workspace"]["project_root"])
    (task_root / "result.txt").unlink()
    before_head = _git(repo, "rev-parse", "HEAD")
    before_count = _git(repo, "rev-list", "--count", "HEAD")

    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])

    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "no_changes"
    merge = closed["run"]["workspace_result"]["merge"]
    assert merge["status"] == "no_changes"
    assert merge["merged_target_head_sha"] == before_head
    assert _git(repo, "rev-list", "--count", "HEAD") == before_count


def test_restart_finalizes_already_merged_current_source_without_duplicate_commit(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    started = service.start(repo, created["task_id"], request_id="restart-merged-source")
    manager = WorkspaceManager(worktree_root=repo.parent / "worktrees")
    prepared = manager.restore(started["run"]["workspace"])
    snapshot = manager.snapshot_result(
        prepared,
        excluded_paths=(prepared.project_root / ".ai-task-runner",),
    )
    tasks.transition_run(
        repo,
        created["task_id"],
        prepared.run_number,
        phase="merging",
        status="ongoing",
        workspace_result={
            "snapshot": snapshot.as_dict(),
            "merge_source": {
                "workspace": prepared.as_dict(),
                "snapshot": snapshot.as_dict(),
            },
            "effective_mode": "main",
            "branch": prepared.task_branch,
            "path": str(prepared.worktree_path),
        },
    )

    _git(repo, "merge", "--no-ff", prepared.task_branch, "-m", "external durable delivery")
    before_head = _git(repo, "rev-parse", "HEAD")
    before_count = _git(repo, "rev-list", "--count", "HEAD")

    restarted = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])
    closed = restarted.reconcile(repo, created["task_id"])

    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "merged"
    merge = closed["run"]["workspace_result"]["merge"]
    assert merge["status"] == "merged"
    assert merge["merged_target_head_sha"] == before_head
    assert _git(repo, "rev-parse", "HEAD") == before_head
    assert _git(repo, "rev-list", "--count", "HEAD") == before_count


def test_rerun_request_recovers_when_lifecycle_reset_was_durable_before_start(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree", request_id="create-rerun-gap")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    service = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[])

    service.start(repo, created["task_id"], request_id="rerun-gap-first")
    runtime.update({"running": False, "completed": True})
    assert service.reconcile(repo, created["task_id"])["status"] == "closed"

    tasks.reset_to_new(
        repo,
        created["task_id"],
        request_id="rerun-gap-lifecycle",
        action="rerun",
    )
    assert tasks.get(repo, created["task_id"])["status"] == "new"
    assert tasks.run_request(
        repo,
        "task-rerun-" + hashlib.sha256(b"rerun-gap-lifecycle").hexdigest(),
    ) is None

    runtime.update({"running": True, "completed": False})
    resumed = service.rerun(
        repo,
        created["task_id"],
        request_id="rerun-gap-lifecycle",
    )
    assert resumed["status"] == "ongoing"
    assert resumed["run_count"] == 2
    assert len(launches) == 2


def test_task_lifecycle_guards_reject_invalid_status_before_git_side_effects(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree", request_id="create-lifecycle-guard")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    with pytest.raises(ValueError, match="Paused or Closed before Reset"):
        service.reset(repo, created["task_id"], request_id="invalid-reset-new")
    with pytest.raises(ValueError, match="Paused or Closed before Rerun"):
        service.rerun(repo, created["task_id"], request_id="invalid-rerun-new")

    started = service.start(repo, created["task_id"], request_id="guard-run")
    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])
    assert closed["status"] == "closed"
    retained = Path(started["run"]["workspace"]["worktree_path"])

    reset_closed = service.reset(repo, created["task_id"], request_id="reset-closed")
    assert reset_closed["status"] == "new"
    assert "run" not in reset_closed
    assert reset_closed["history"][-1]["run_number"] == 1
    assert reset_closed["history"][-1]["lifecycle_end"] == "reset"
    assert retained.is_dir()


def test_paused_reset_returns_task_to_new_and_retains_archived_workspace(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree", request_id="create-reset")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {"stop": True}}
    launches, stops, resumes = [], [], []
    service = _service(tasks, repo, runtime=runtime, launches=launches, stops=stops, resumes=resumes)

    started = service.start(repo, created["task_id"], request_id="reset-run")
    retained = Path(started["run"]["workspace"]["worktree_path"])
    service.stop(repo, created["task_id"])
    tasks.transition_run(
        repo,
        created["task_id"],
        1,
        phase="stopped",
        status="paused",
    )

    reset = service.reset(repo, created["task_id"], request_id="reset-lifecycle-1")
    assert reset["status"] == "new"
    assert reset["completed_item_count"] == 0
    assert "run" not in reset
    assert reset["history"][-1]["phase"] == "stopped"
    assert reset["history"][-1]["lifecycle_end"] == "reset"
    assert reset["edit_policy"]["can_delete"] is True
    assert retained.is_dir()

    duplicate = service.reset(repo, created["task_id"], request_id="reset-lifecycle-1")
    assert duplicate["status"] == "new"
    assert len(duplicate["history"]) == 1
    with pytest.raises(ValueError, match="explicitly cleaned up before deletion"):
        tasks.delete(repo, created["task_id"], request_id="delete-retained-reset")


def test_rerun_closed_task_uses_fresh_run_workspace_and_is_idempotent(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree", request_id="create-rerun")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=launches,
        stops=[],
        resumes=[],
        settings={
            "auto_workspace_policy": "busy-worktree",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
            "auto_merge_worktree": False,
        },
    )

    first = service.start(repo, created["task_id"], request_id="first-rerun-source")
    original_workspace = Path(first["run"]["workspace"]["worktree_path"])
    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])
    assert closed["status"] == "closed"

    runtime.update({"running": True, "completed": False})
    rerun = service.rerun(repo, created["task_id"], request_id="rerun-lifecycle-1")
    fresh_workspace = Path(rerun["run"]["workspace"]["worktree_path"])
    assert rerun["status"] == "ongoing"
    assert rerun["run_count"] == 2
    assert rerun["run"]["run_number"] == 2
    assert fresh_workspace != original_workspace
    assert original_workspace.is_dir()
    assert fresh_workspace.is_dir()
    assert rerun["history"][-1]["lifecycle_end"] == "rerun"
    assert rerun["history"][-1]["phase"] == "worktree_ready"
    assert len(launches) == 2

    duplicate = service.rerun(repo, created["task_id"], request_id="rerun-lifecycle-1")
    assert duplicate["run_count"] == 2
    assert duplicate["run"]["workspace"]["worktree_path"] == str(fresh_workspace)
    assert len(launches) == 2


@pytest.mark.parametrize("legacy", [False, True], ids=["saved-options", "legacy"])
def test_stop_resume_and_service_restart_reuse_same_workspace_identity(tmp_path: Path, legacy: bool):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {"stop": True}}
    launches, stops, resumes = [], [], []
    first = _service(tasks, repo, runtime=runtime, launches=launches, stops=stops, resumes=resumes)
    started = first.start(repo, created["task_id"], request_id="run-stable")
    workspace = dict(started["run"]["workspace"])

    first.stop(repo, created["task_id"])
    assert stops == [Path(workspace["project_root"])]
    tasks.transition_run(
        repo,
        created["task_id"],
        1,
        phase="stopped",
        status="paused",
    )

    original_options = started["run"]["runtime_options"]
    assert original_options["workflow"] == str(repo / "workflow.yaml")
    assert original_options["model"] == "model-a"
    if legacy:
        persisted = tasks._load(repo)
        persisted["tasks"][0]["run"].pop("runtime_options")
        tasks._write(repo, persisted)

    reopened = TaskService(workflow_requirements=lambda *_: {"exists": True})
    restarted = _service(reopened, repo, runtime=runtime, launches=launches, stops=stops, resumes=resumes)
    if not legacy:
        restarted._preferences = lambda _project: {"agent": "opencode", "model": "changed", "mode": "read"}
    restarted._resume_runtime = lambda project, **kwargs: resumes.append((project, kwargs))
    resumed = restarted.resume(repo, created["task_id"])
    assert resumes == [(Path(workspace["project_root"]), {"runtime_options": original_options})]
    assert resumed["run"]["workspace"] == workspace
    assert resumed["run"]["runtime_options"] == original_options
    assert resumed["run_count"] == 1


@pytest.mark.parametrize("stop_requested", [False, True])
def test_reconcile_resumes_crashed_supervisor_with_saved_task_options(tmp_path: Path, stop_requested: bool):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    task_id = _task(tasks, repo, workspace="worktree")["task_id"]
    runtime = {"running": True}
    resumes = []
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=resumes)
    started = service.start(repo, task_id, request_id="supervisor-crash")
    runtime.update(running=False, stale=True, resumable=True, stop_requested=stop_requested)
    result = service.reconcile(repo, task_id)

    assert result["run"]["workspace"] == started["run"]["workspace"]
    assert result["run_count"] == 1
    if stop_requested:
        assert result["status"] == "paused" and not resumes
    else:
        assert result["status"] == "ongoing"
        assert result["run"]["runtime_options"] == started["run"]["runtime_options"]
        assert resumes == [Path(started["run"]["workspace"]["project_root"])]


def test_launch_failure_pauses_and_retry_reuses_same_run_workspace(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree")
    calls = []

    def failing_launch(project: Path, goal: str | None, **kwargs):
        calls.append(Path(project))
        if len(calls) == 1:
            raise RuntimeError("launch failed")

    service = TaskRunService(
        tasks,
        execution_settings=lambda: {
            "auto_workspace_policy": "busy-worktree",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
        },
        preferences=lambda _project: {"agent": "qwen", "model": "", "mode": "auto"},
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=failing_launch,
        read_runtime=lambda _project: {"running": True, "launching": False, "completed": False, "actions": {}},
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
        auto_watch=False,
    )

    try:
        service.start(repo, created["task_id"], request_id="launch-fail")
    except RuntimeError:
        pass
    else:
        raise AssertionError("launch failure must propagate")
    paused = tasks.get(repo, created["task_id"])
    assert paused["status"] == "paused"
    assert paused["run"]["phase"] == "launch_failed"
    original_workspace = dict(paused["run"]["workspace"])

    resumed = service.resume(repo, created["task_id"])
    assert resumed["status"] == "ongoing"
    assert resumed["run_count"] == 1
    assert resumed["run"]["workspace"] == original_workspace
    assert calls[0] == calls[1]


def test_main_target_advance_fails_closed_at_validation_required(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    service.start(repo, created["task_id"], request_id="advanced-main")
    (repo / "target.txt").write_text("target advanced\n", encoding="utf-8")
    _git(repo, "add", "target.txt")
    _git(repo, "commit", "-m", "advance target")

    runtime.update({"running": False, "completed": True})
    waiting = service.reconcile(repo, created["task_id"])
    assert waiting["status"] == "ongoing"
    assert waiting["run"]["phase"] == "validation_required"
    assert waiting["run"]["workspace_result"]["merge"]["validation_required"] is True
    assert not (repo / "result.txt").exists()


def test_main_target_advance_runs_validation_only_callback_before_commit(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main", request_id="create-validated-main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    validations = []

    def validate(project: Path, goal: str, **kwargs):
        validations.append((Path(project), goal, dict(kwargs)))
        assert (Path(project) / "result.txt").read_text(encoding="utf-8") == "done\n"
        assert (Path(project) / "target.txt").read_text(encoding="utf-8") == "target advanced\n"
        return "PASS"

    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=[],
        stops=[],
        resumes=[],
        merge_validator=validate,
    )
    service.start(repo, created["task_id"], request_id="validated-main")
    (repo / "target.txt").write_text("target advanced\n", encoding="utf-8")
    _git(repo, "add", "target.txt")
    _git(repo, "commit", "-m", "advance target")
    runtime.update({"running": False, "completed": True})

    closed = service.reconcile(repo, created["task_id"])

    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "merged"
    assert closed["run"]["workspace_result"]["merge"]["verdict"] == "PASS"
    assert len(validations) == 1
    assert validations[0][1] == "Implement one"
    assert validations[0][2]["workflow"] == str(repo / "workflow.yaml")


@pytest.mark.parametrize("pass_merge", [True, False], ids=["passes", "rejected"])
def test_configured_merge_validator_checks_same_base_candidate(tmp_path: Path, pass_merge: bool):
    from runner.resources import freeze_workflow
    from runner.workflow.loader import load_workflow
    from task_backend import validate_merge

    repo = _repo(tmp_path)
    validator = tmp_path / "candidate_check.py"
    calls = tmp_path / "calls.txt"
    validator.write_text(
        "from pathlib import Path\n"
        "assert Path('result.txt').read_text(encoding='utf-8') == 'done\\n'\n"
        f"with Path({str(calls)!r}).open('a') as log: log.write('checked\\n')\n"
        "print('Package contract mismatch')\n"
        f"raise SystemExit({0 if pass_merge else 1})\n",
        encoding="utf-8",
    )
    workflow = tmp_path / "candidate_workflow.yaml"
    workflow.write_text(
        "stages:\n  check:\n    type: command\n    result_kind: validation\n"
        f"    command: ['{{python}}', {json.dumps(validator.as_posix())}]\nflow: [check]\n",
        encoding="utf-8",
    )
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    created = tasks.create(
        repo, {"title": "check candidate", "items": [
            {"title": "check candidate", "prompt": "Write result", "workflow": str(workflow),
             "project": str(repo), "workspace": "worktree"}
        ]}, request_id="create-candidate",
    )
    runtime = {"running": True}
    service = _service(
        tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[], merge_validator=validate_merge,
        settings={"auto_workspace_policy": "busy-worktree", "merge_failure_limit": 0},
    )
    original_head = _git(repo, "rev-parse", "HEAD")
    started = service.start(repo, created["task_id"], request_id="run-candidate")
    worktree = Path(started["run"]["workspace"]["project_root"])
    freeze_workflow(load_workflow(workflow), worktree, ".ai-task-runner")
    workflow.unlink()

    runtime.update(running=False, completed=True)
    finished = service.reconcile(repo, created["task_id"])
    assert calls.read_text(encoding="utf-8") == "checked\n"
    if pass_merge:
        assert finished["status"] == "closed"
        assert finished["run"]["phase"] == "merged"
        assert (repo / "result.txt").is_file()
    else:
        assert finished["status"] == "ongoing"
        assert finished["completed_item_count"] == 0
        assert finished["run"]["phase"] == "worktree_ready"
        assert "Package contract mismatch" in finished["run"]["error"]
        assert _git(repo, "rev-parse", "HEAD") == original_head
        assert not (repo / "result.txt").exists()
        assert (worktree / "result.txt").is_file()
        assert not (repo / ".git" / "MERGE_HEAD").exists()


def test_merge_validation_source_fail_counts_once_and_starts_recovery(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main", request_id="create-source-fail")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=launches,
        stops=[],
        resumes=[],
        merge_validator=lambda _project, _goal, **_kwargs: "SOURCE_FAIL",
    )

    service.start(repo, created["task_id"], request_id="source-fail-run")
    (repo / "target.txt").write_text("target advanced\n", encoding="utf-8")
    _git(repo, "add", "target.txt")
    _git(repo, "commit", "-m", "advance target")
    runtime.update({"running": False, "completed": True})

    recovering = service.reconcile(repo, created["task_id"])

    assert recovering["status"] == "ongoing"
    assert recovering["run"]["phase"] == "conflict_recovery"
    assert recovering["merge_failure_count"] == 1
    failure = recovering["run"]["workspace_result"]["last_merge_failure"]
    assert failure["status"] == "source_fail"
    assert failure["verdict"] == "SOURCE_FAIL"
    assert recovering["run"]["workspace_result"]["recovery"]["status"] == "running"
    assert "Merge-repair task only" in launches[-1][1]


@pytest.mark.parametrize("restart", [False, True])
def test_merge_validation_technical_error_retries_without_conflict_recovery(
    tmp_path: Path, monkeypatch, restart: bool,
):
    import time

    initial_time = time.time()
    resumed_at = None

    def retry_clock():
        if resumed_at is None:
            return initial_time
        return initial_time + time.monotonic() - resumed_at

    monkeypatch.setattr(task_run_service, "time", SimpleNamespace(time=retry_clock, sleep=time.sleep))
    monkeypatch.setattr(task_run_service, "MERGE_RETRY_INITIAL_SECONDS", 0.5)
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda *_: {"exists": True})
    task = _task(tasks, repo, workspace="worktree")
    runtime = {"running": True}
    attempts = []

    def validate(_project, _goal, **_kwargs):
        attempts.append(1)
        return "PASS" if len(attempts) == 3 else "TECHNICAL_ERROR"

    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[], merge_validator=validate)
    service.start(repo, task["task_id"], request_id="technical-validation-run")
    (repo / "target.txt").write_text("target advanced\n", encoding="utf-8")
    _git(repo, "add", "target.txt")
    _git(repo, "commit", "-m", "advance target")
    runtime.update(running=False, completed=True)

    blocked = service.reconcile(repo, task["task_id"])
    assert blocked["status"] == "ongoing"
    assert blocked["run"]["phase"] == "technical_error"
    assert blocked["merge_failure_count"] == 0
    result = blocked["run"]["workspace_result"]
    assert "recovery" not in result
    assert result["merge_retry"]["delay"] == 0.5
    assert not (repo / "result.txt").exists()

    if restart:
        reopened = TaskService(workflow_requirements=lambda *_: {"exists": True})
        service = _service(reopened, repo, runtime={}, launches=[], stops=[], resumes=[], merge_validator=validate)
    assert service.reconcile(repo, task["task_id"])["run"]["workspace_result"]["merge_retry"] == result["merge_retry"]
    assert len(attempts) == 1

    service._auto_watch = True
    resumed_at = time.monotonic()
    service.recover([repo])
    _wait_for_task(service, repo, task["task_id"], lambda row: (
        row["run"]["workspace_result"].get("merge_retry", {}).get("delay") == 1.0
    ))
    merged = _wait_for_task(service, repo, task["task_id"], lambda row: row["status"] == "closed")
    assert merged["run"]["phase"] == "merged"
    assert merged["run"]["run_number"] == blocked["run"]["run_number"]
    assert merged["merge_failure_count"] == 0
    assert "merge_retry" not in merged["run"]["workspace_result"]
    assert len(attempts) == 3
    assert _git(repo, "rev-list", "--count", "--merges", "HEAD") == "1"
    assert (repo / "target.txt").is_file() and (repo / "result.txt").is_file()


def test_real_merge_failure_over_limit_falls_back_to_retained_worktree(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    settings = {
        "auto_workspace_policy": "busy-worktree",
        "merge_failure_limit": 0,
        "allow_concurrent_main_tasks": False,
    }
    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=[],
        stops=[],
        resumes=[],
        settings=settings,
    )

    started = service.start(repo, created["task_id"], request_id="merge-failure")
    task_root = Path(started["run"]["workspace"]["project_root"])
    (task_root / "app.txt").write_text("task side\n", encoding="utf-8")
    (repo / "app.txt").write_text("target side\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "target side")

    runtime.update({"running": False, "completed": True})
    fallback = service.reconcile(repo, created["task_id"])
    assert fallback["status"] == "closed"
    assert fallback["run"]["phase"] == "worktree_ready"
    assert fallback["merge_failure_count"] == 1
    result = fallback["run"]["workspace_result"]
    assert result["merge"]["status"] == "worktree_ready"
    assert result["merge"]["attempt_status"] == "conflict"
    assert result["delivery_fallback"] == {
        "mode": "isolated_worktree",
        "reason": "merge_failure_limit_exceeded",
    }
    assert result["last_merge_failure"]["source_branch"] == started["run"]["workspace"]["task_branch"]
    assert (repo / "app.txt").read_text(encoding="utf-8") == "target side\n"
    assert (task_root / "app.txt").read_text(encoding="utf-8") == "task side\n"


def test_real_merge_failure_runs_incremental_recovery_and_retries_latest_source(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    service = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[])

    started = service.start(repo, created["task_id"], request_id="merge-recovery")
    original_root = Path(started["run"]["workspace"]["project_root"])
    original_branch = started["run"]["workspace"]["task_branch"]
    (original_root / "app.txt").write_text("task side\n", encoding="utf-8")
    (repo / "app.txt").write_text("target side\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "target side")
    latest_target = _git(repo, "rev-parse", "HEAD")

    runtime.update({"running": False, "completed": True})
    recovering = service.reconcile(repo, created["task_id"])
    assert recovering["status"] == "ongoing"
    assert recovering["run"]["phase"] == "conflict_recovery"
    assert recovering["merge_failure_count"] == 1
    recovery = recovering["run"]["workspace_result"]["recovery"]
    recovery_root = Path(recovery["workspace"]["project_root"])
    recovery_branch = recovery["workspace"]["task_branch"]
    assert recovery_branch.startswith(f"local/recovery/{created['task_id']}-r1-f1")
    assert recovery["workspace"]["task_base_sha"] == latest_target
    assert recovery_root != original_root
    assert (original_root / "app.txt").read_text(encoding="utf-8") == "task side\n"
    assert (recovery_root / "app.txt").read_text(encoding="utf-8") == "target side\n"
    assert "task side" in Path(recovery["patch_path"]).read_text(encoding="utf-8")
    assert "Merge-repair task only" in launches[-1][1]
    assert "Original Task base SHA" in launches[-1][1]
    assert "Committed Task snapshot SHA" in launches[-1][1]
    assert "Latest target HEAD" in launches[-1][1]
    assert "app.txt" in launches[-1][1]
    assert "Delivery status: conflict" in launches[-1][1]
    assert "The Runner owns staging, commits, and delivery" in launches[-1][1]
    assert "and then commit the result" not in launches[-1][1]

    (recovery_root / "app.txt").write_text("integrated task + target\n", encoding="utf-8")
    closed = service.reconcile(repo, created["task_id"])
    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "merged"
    result = closed["run"]["workspace_result"]
    assert result["merge"]["status"] == "merged"
    assert result["merge_source"]["workspace"]["task_branch"] == recovery_branch
    assert result["merge_source"]["workspace"]["task_branch"] != original_branch
    assert (repo / "app.txt").read_text(encoding="utf-8") == "integrated task + target\n"
    assert (original_root / "app.txt").read_text(encoding="utf-8") == "task side\n"


def test_merge_recovery_can_deliver_renamed_file_without_replaying_original_task(
    tmp_path: Path,
):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(
        tasks,
        repo,
        workspace="main",
        request_id="create-recovery-rename",
    )
    runtime = {
        "running": True,
        "launching": False,
        "completed": False,
        "resumable": False,
        "actions": {},
    }
    launches = []
    service = _service(
        tasks,
        repo,
        runtime=runtime,
        launches=launches,
        stops=[],
        resumes=[],
        merge_validator=lambda _project, _goal, **_kwargs: "PASS",
    )

    started = service.start(
        repo,
        created["task_id"],
        request_id="recovery-rename-run",
    )
    source_root = Path(started["run"]["workspace"]["project_root"])
    (source_root / "app.txt").write_text("task side\n", encoding="utf-8")
    (repo / "app.txt").write_text("target side\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "create rename recovery conflict")

    runtime.update({"running": False, "completed": True})
    recovering = service.reconcile(repo, created["task_id"])
    assert recovering["run"]["phase"] == "conflict_recovery"
    recovery = recovering["run"]["workspace_result"]["recovery"]
    recovery_root = Path(recovery["workspace"]["project_root"])
    recovery_branch = recovery["workspace"]["task_branch"]

    runtime.update({"running": True, "completed": False})
    moved = recovery_root / "src" / "app.txt"
    moved.parent.mkdir(parents=True, exist_ok=True)
    (recovery_root / "app.txt").rename(moved)
    moved.write_text("integrated after move\n", encoding="utf-8")

    runtime.update({"running": False, "completed": True})
    closed = service.reconcile(repo, created["task_id"])

    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "merged"
    assert closed["merge_failure_count"] == 1
    result = closed["run"]["workspace_result"]
    assert result["merge_source"]["workspace"]["task_branch"] == recovery_branch
    assert not (repo / "app.txt").exists()
    assert (repo / "src" / "app.txt").read_text(encoding="utf-8") == "integrated after move\n"
    assert (source_root / "app.txt").read_text(encoding="utf-8") == "task side\n"
    assert len(launches) == 2


def test_service_restart_resumes_same_merge_recovery_workspace_without_losing_progress(
    tmp_path: Path,
):
    repo = _repo(tmp_path)
    requirements = lambda _p, _w: {"exists": True}
    tasks = TaskService(workflow_requirements=requirements)
    created = _task(
        tasks,
        repo,
        workspace="main",
        request_id="create-recovery-restart",
    )
    runtimes: dict[Path, dict] = {}
    launches = []
    resumes = []

    def launch(project: Path, goal: str | None, **kwargs):
        root = Path(project).resolve()
        launches.append((root, goal, dict(kwargs)))
        runtimes[root] = {
            "running": True,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }

    def read_runtime(project: Path):
        return dict(runtimes.get(Path(project).resolve(), {
            "running": False,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }))

    def resume_runtime(project: Path, *, runtime_options: dict[str, str]):
        root = Path(project).resolve()
        assert runtime_options["workflow"] == str(repo / "workflow.yaml")
        resumes.append(root)
        runtimes[root] = {
            "running": True,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }

    def make_service(task_service: TaskService) -> TaskRunService:
        return TaskRunService(
            task_service,
            execution_settings=lambda: {
                "auto_workspace_policy": "always-main",
                "merge_failure_limit": 3,
                "allow_concurrent_main_tasks": False,
            },
            preferences=lambda _project: {
                "agent": "qwen",
                "model": "",
                "mode": "auto",
                "reasoning": "medium",
                "workflow": str(repo / "workflow.yaml"),
            },
            backend_default=lambda _project: "qwen",
            resolve_workflow=lambda _project, selected: Path(selected),
            launch=launch,
            read_runtime=read_runtime,
            stop_runtime=lambda _project: None,
            resume_runtime=resume_runtime,
            validate_merge=lambda _project, _goal, **_kwargs: "PASS",
            workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
            auto_watch=False,
        )

    service = make_service(tasks)
    started = service.start(
        repo,
        created["task_id"],
        request_id="recovery-restart-run",
    )
    source_root = Path(started["run"]["workspace"]["project_root"])
    (source_root / "app.txt").write_text("task side\n", encoding="utf-8")
    (repo / "app.txt").write_text("target side\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "create restart recovery conflict")
    runtimes[source_root] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }

    recovering = service.reconcile(repo, created["task_id"])
    recovery = recovering["run"]["workspace_result"]["recovery"]
    recovery_root = Path(recovery["workspace"]["project_root"])
    recovery_branch = recovery["workspace"]["task_branch"]
    progress = recovery_root / "repair-progress.txt"
    progress.write_text("preserve this repair progress\n", encoding="utf-8")

    runtimes[recovery_root] = {
        "running": False,
        "launching": False,
        "completed": False,
        "resumable": True,
        "actions": {"resume": True},
    }
    stopped = service.reconcile(repo, created["task_id"])
    assert stopped["status"] == "paused"
    assert stopped["run"]["phase"] == "recovery_stopped"
    assert stopped["run"]["workspace_result"]["recovery"]["status"] == "stopped"

    restarted_tasks = TaskService(workflow_requirements=requirements)
    restarted = make_service(restarted_tasks)
    resumed = restarted.resume(repo, created["task_id"])

    assert resumed["status"] == "ongoing"
    assert resumed["run"]["phase"] == "conflict_recovery"
    resumed_recovery = resumed["run"]["workspace_result"]["recovery"]
    assert resumed_recovery["workspace"]["task_branch"] == recovery_branch
    assert Path(resumed_recovery["workspace"]["project_root"]) == recovery_root
    assert progress.read_text(encoding="utf-8") == "preserve this repair progress\n"
    assert resumes == [recovery_root]
    assert len(launches) == 2

    (recovery_root / "app.txt").write_text("integrated after restart\n", encoding="utf-8")
    runtimes[recovery_root] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }
    closed = restarted.reconcile(repo, created["task_id"])

    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "merged"
    assert closed["merge_failure_count"] == 1
    assert closed["run"]["workspace_result"]["merge_source"]["workspace"]["task_branch"] == recovery_branch
    assert (repo / "app.txt").read_text(encoding="utf-8") == "integrated after restart\n"
    assert (recovery_root / "repair-progress.txt").read_text(
        encoding="utf-8"
    ) == "preserve this repair progress\n"


def test_target_advance_during_merge_recovery_revalidates_latest_integrated_tree(
    tmp_path: Path,
):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(
        tasks,
        repo,
        workspace="main",
        request_id="create-recovery-target-advance",
    )
    runtimes: dict[Path, dict] = {}
    launches = []
    validations = []

    def launch(project: Path, goal: str | None, **kwargs):
        root = Path(project).resolve()
        launches.append((root, goal, dict(kwargs)))
        runtimes[root] = {
            "running": True,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }

    def read_runtime(project: Path):
        return dict(runtimes.get(Path(project).resolve(), {
            "running": False,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }))

    def validate(project: Path, goal: str, **kwargs):
        root = Path(project)
        validations.append((root, goal, dict(kwargs)))
        assert (root / "app.txt").read_text(encoding="utf-8") == "integrated repair\n"
        assert (root / "late-target.txt").read_text(encoding="utf-8") == "late target\n"
        return "PASS"

    service = TaskRunService(
        tasks,
        execution_settings=lambda: {
            "auto_workspace_policy": "always-main",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
        },
        preferences=lambda _project: {
            "agent": "qwen",
            "model": "",
            "mode": "auto",
            "reasoning": "medium",
            "workflow": str(repo / "workflow.yaml"),
        },
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=launch,
        read_runtime=read_runtime,
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        validate_merge=validate,
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
        auto_watch=False,
    )

    started = service.start(
        repo,
        created["task_id"],
        request_id="recovery-target-advance-run",
    )
    source_root = Path(started["run"]["workspace"]["project_root"])
    (source_root / "app.txt").write_text("task side\n", encoding="utf-8")
    (repo / "app.txt").write_text("target side\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "create recovery conflict")
    runtimes[source_root] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }

    recovering = service.reconcile(repo, created["task_id"])
    assert recovering["run"]["phase"] == "conflict_recovery"
    assert recovering["merge_failure_count"] == 1
    recovery = recovering["run"]["workspace_result"]["recovery"]
    recovery_root = Path(recovery["workspace"]["project_root"])
    recovery_branch = recovery["workspace"]["task_branch"]
    recovery_base = recovery["workspace"]["task_base_sha"]
    assert _git(repo, "rev-parse", "HEAD") == recovery_base

    (recovery_root / "app.txt").write_text("integrated repair\n", encoding="utf-8")
    (repo / "late-target.txt").write_text("late target\n", encoding="utf-8")
    _git(repo, "add", "late-target.txt")
    _git(repo, "commit", "-m", "advance target during recovery")
    advanced_target = _git(repo, "rev-parse", "HEAD")
    assert advanced_target != recovery_base

    runtimes[recovery_root] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }
    closed = service.reconcile(repo, created["task_id"])

    assert closed["status"] == "closed"
    assert closed["run"]["phase"] == "merged"
    assert closed["merge_failure_count"] == 1
    result = closed["run"]["workspace_result"]
    assert result["merge_source"]["workspace"]["task_branch"] == recovery_branch
    assert result["merge_source"]["workspace"]["task_base_sha"] == recovery_base
    assert result["merge"]["target_head_sha"] == advanced_target
    assert result["merge"]["validation_required"] is True
    assert result["merge"]["verdict"] == "PASS"
    assert len(validations) == 1
    assert (repo / "app.txt").read_text(encoding="utf-8") == "integrated repair\n"
    assert (repo / "late-target.txt").read_text(encoding="utf-8") == "late target\n"
    assert len(launches) == 2


def test_merge_failure_limit_three_recovers_first_three_and_falls_back_on_fourth(
    tmp_path: Path,
):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(
        tasks,
        repo,
        workspace="main",
        request_id="create-failure-limit-boundary",
    )
    runtimes: dict[Path, dict] = {}
    launches = []

    def launch(project: Path, goal: str | None, **kwargs):
        root = Path(project).resolve()
        launches.append((root, goal, dict(kwargs)))
        runtimes[root] = {
            "running": True,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }

    def read_runtime(project: Path):
        return dict(runtimes.get(Path(project).resolve(), {
            "running": False,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }))

    service = TaskRunService(
        tasks,
        execution_settings=lambda: {
            "auto_workspace_policy": "always-main",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": False,
        },
        preferences=lambda _project: {
            "agent": "qwen",
            "model": "",
            "mode": "auto",
            "reasoning": "medium",
            "workflow": str(repo / "workflow.yaml"),
        },
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=launch,
        read_runtime=read_runtime,
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        validate_merge=lambda _project, _goal, **_kwargs: "PASS",
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
        auto_watch=False,
    )

    started = service.start(
        repo,
        created["task_id"],
        request_id="failure-limit-boundary-run",
    )
    source_root = Path(started["run"]["workspace"]["project_root"])
    (source_root / "app.txt").write_text("task side 1\n", encoding="utf-8")
    (repo / "app.txt").write_text("target side 1\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "target conflict 1")
    runtimes[source_root] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }

    current = service.reconcile(repo, created["task_id"])
    assert current["status"] == "ongoing"
    assert current["run"]["phase"] == "conflict_recovery"
    assert current["merge_failure_count"] == 1
    assert current["run"]["workspace_result"]["recovery"]["failure_number"] == 1

    latest_recovery_root = None
    latest_recovery_branch = ""
    for failure_number in range(2, 5):
        recovery = current["run"]["workspace_result"]["recovery"]
        latest_recovery_root = Path(recovery["workspace"]["project_root"])
        latest_recovery_branch = recovery["workspace"]["task_branch"]
        (latest_recovery_root / "app.txt").write_text(
            f"recovery side {failure_number}\n",
            encoding="utf-8",
        )
        (repo / "app.txt").write_text(
            f"target side {failure_number}\n",
            encoding="utf-8",
        )
        _git(repo, "add", "app.txt")
        _git(repo, "commit", "-m", f"target conflict {failure_number}")
        runtimes[latest_recovery_root] = {
            "running": False,
            "launching": False,
            "completed": True,
            "resumable": False,
            "actions": {},
        }

        current = service.reconcile(repo, created["task_id"])
        assert current["merge_failure_count"] == failure_number
        if failure_number <= 3:
            assert current["status"] == "ongoing"
            assert current["run"]["phase"] == "conflict_recovery"
            next_recovery = current["run"]["workspace_result"]["recovery"]
            assert next_recovery["failure_number"] == failure_number
            assert Path(next_recovery["workspace"]["project_root"]) != latest_recovery_root
        else:
            assert current["status"] == "closed"
            assert current["run"]["phase"] == "worktree_ready"

    assert latest_recovery_root is not None
    result = current["run"]["workspace_result"]
    assert result["delivery_fallback"] == {
        "mode": "isolated_worktree",
        "reason": "merge_failure_limit_exceeded",
    }
    assert result["merge"]["status"] == "worktree_ready"
    assert result["merge_source"]["workspace"]["task_branch"] == latest_recovery_branch
    assert Path(result["merge_source"]["workspace"]["project_root"]) == latest_recovery_root
    assert "merge_failure_limit" not in current
    assert len(launches) == 4


def test_reset_abandons_conflict_recovery_and_releases_main_merge_queue(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    first = _task(
        tasks,
        repo,
        workspace="main",
        request_id="create-reset-conflict",
        title="Conflict head",
    )
    runtime = {
        "running": True,
        "launching": False,
        "completed": False,
        "resumable": False,
        "actions": {},
    }
    launches = []
    service = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[])

    started = service.start(repo, first["task_id"], request_id="reset-conflict-run")
    original_root = Path(started["run"]["workspace"]["project_root"])
    (original_root / "app.txt").write_text("task side\n", encoding="utf-8")
    (repo / "app.txt").write_text("target side\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "target side")

    runtime.update({"running": False, "completed": True})
    recovering = service.reconcile(repo, first["task_id"])
    assert recovering["run"]["phase"] == "conflict_recovery"
    recovery_root = Path(
        recovering["run"]["workspace_result"]["recovery"]["workspace"]["project_root"]
    )
    assert recovery_root.is_dir()

    runtime.update({
        "running": False,
        "completed": False,
        "resumable": True,
        "actions": {"resume": True},
    })
    paused = service.reconcile(repo, first["task_id"])
    assert paused["status"] == "paused"
    assert paused["run"]["phase"] == "recovery_stopped"

    reset = service.reset(
        repo,
        first["task_id"],
        request_id="reset-conflict-lifecycle",
    )
    assert reset["status"] == "new"
    assert original_root.is_dir()
    assert recovery_root.is_dir()

    second = _task(
        tasks,
        repo,
        workspace="main",
        request_id="create-after-reset",
        title="Next Main",
    )
    runtime.update({
        "running": True,
        "completed": False,
        "resumable": False,
        "actions": {},
    })
    service.start(repo, second["task_id"], request_id="after-reset-run")
    runtime.update({"running": False, "completed": True})
    delivered = service.reconcile(repo, second["task_id"])
    assert delivered["status"] == "closed"
    assert delivered["run"]["phase"] == "merged"
    assert delivered["run"]["workspace_result"]["merge"]["status"] == "merged"


def test_merge_queue_head_holds_turn_during_runner_conflict_recovery(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    first = _task(tasks, repo, workspace="main", request_id="queue-recovery-a", title="Queue A")
    second = _task(tasks, repo, workspace="main", request_id="queue-recovery-b", title="Queue B")
    runtimes: dict[Path, dict] = {}
    launches = []

    def launch(project: Path, goal: str | None, **kwargs):
        root = Path(project).resolve()
        launches.append((root, goal, dict(kwargs)))
        runtimes[root] = {
            "running": True,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }

    def read_runtime(project: Path):
        return dict(runtimes.get(Path(project).resolve(), {
            "running": False,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }))

    service = TaskRunService(
        tasks,
        execution_settings=lambda: {
            "auto_workspace_policy": "always-main",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": True,
        },
        preferences=lambda _project: {
            "agent": "qwen",
            "model": "",
            "mode": "auto",
            "reasoning": "medium",
            "workflow": str(repo / "workflow.yaml"),
        },
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=launch,
        read_runtime=read_runtime,
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        validate_merge=lambda _project, _goal, **_kwargs: "PASS",
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
        auto_watch=False,
    )

    started_a = service.start(repo, first["task_id"], request_id="queue-recovery-run-a")
    started_b = service.start(repo, second["task_id"], request_id="queue-recovery-run-b")
    root_a = Path(started_a["run"]["workspace"]["project_root"])
    root_b = Path(started_b["run"]["workspace"]["project_root"])
    assert root_a != root_b

    (root_a / "app.txt").write_text("task a side\n", encoding="utf-8")
    (root_b / "b.txt").write_text("task b\n", encoding="utf-8")
    (repo / "app.txt").write_text("target side\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "advance target against queue head")

    runtimes[root_a] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }
    recovering = service.reconcile(repo, first["task_id"])
    assert recovering["run"]["phase"] == "conflict_recovery"
    assert recovering["run"]["workspace_result"]["merge"]["merge_queue_seq"] == 1
    recovery_root = Path(
        recovering["run"]["workspace_result"]["recovery"]["workspace"]["project_root"]
    )
    assert runtimes[recovery_root]["running"] is True

    runtimes[root_b] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }
    waiting = service.reconcile(repo, second["task_id"])
    assert waiting["run"]["phase"] == "pending_merge"
    assert waiting["run"]["workspace_result"]["merge"]["merge_queue_seq"] == 2
    assert not (repo / "b.txt").exists()

    (recovery_root / "app.txt").write_text("integrated task a + target\n", encoding="utf-8")
    runtimes[recovery_root] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }
    closed_a = service.reconcile(repo, first["task_id"])
    assert closed_a["status"] == "closed"
    assert closed_a["run"]["phase"] == "merged"

    closed_b = service.reconcile(repo, second["task_id"])
    assert closed_b["status"] == "closed"
    assert closed_b["run"]["phase"] == "merged"
    assert (repo / "b.txt").read_text(encoding="utf-8") == "task b\n"
    assert (repo / "app.txt").read_text(encoding="utf-8") == "integrated task a + target\n"


def test_task_run_request_is_durable_and_idempotent(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="worktree")
    workspace = {
        "task_id": created["task_id"],
        "run_number": 1,
        "project_root": str(repo.parent / "worktrees" / "x"),
    }
    first = tasks.begin_run(repo, created["task_id"], request_id="req-1", workspace=workspace)
    duplicate = tasks.begin_run(repo, created["task_id"], request_id="req-1", workspace=workspace)
    assert first["duplicate"] is False
    assert duplicate["duplicate"] is True
    raw = json.loads(tasks._state_path(repo).read_text(encoding="utf-8"))
    assert raw["run_requests"]["req-1"]["run_number"] == 1


def test_retry_same_run_request_does_not_prepare_second_workspace(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    launches = []
    service = _service(tasks, repo, runtime=runtime, launches=launches, stops=[], resumes=[])

    first = service.start(repo, created["task_id"], request_id="stable-start")
    second = service.start(repo, created["task_id"], request_id="stable-start")

    assert first["run"]["run_number"] == 1
    assert second["run"]["run_number"] == 1
    assert second["run"]["workspace"] == first["run"]["workspace"]
    assert len(launches) == 1
    branches = _git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert [name for name in branches if name.startswith("local/task/")] == [
        first["run"]["workspace"]["task_branch"]
    ]


def test_reconcile_reuses_persisted_snapshot_instead_of_turning_pending_delivery_into_no_changes(tmp_path: Path):
    repo = _repo(tmp_path)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    created = _task(tasks, repo, workspace="main")
    runtime = {"running": True, "launching": False, "completed": False, "resumable": False, "actions": {}}
    service = _service(tasks, repo, runtime=runtime, launches=[], stops=[], resumes=[])

    service.start(repo, created["task_id"], request_id="stable-snapshot")
    (repo / "target.txt").write_text("target advanced\n", encoding="utf-8")
    _git(repo, "add", "target.txt")
    _git(repo, "commit", "-m", "advance target")

    runtime.update({"running": False, "completed": True})
    first = service.reconcile(repo, created["task_id"])
    assert first["run"]["phase"] == "validation_required"
    first_snapshot = dict(first["run"]["workspace_result"]["snapshot"])
    assert first_snapshot["no_changes"] is False

    second = service.reconcile(repo, created["task_id"])
    assert second["status"] == "ongoing"
    assert second["run"]["phase"] == "validation_required"
    assert second["run"]["workspace_result"]["snapshot"] == first_snapshot
    assert second["run"]["workspace_result"]["merge"]["status"] == "validation_required"
    assert not (repo / "result.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy path length limit")
def test_recovery_patch_uses_logical_path_beyond_windows_limit(tmp_path: Path):
    project = tmp_path
    while len(str(project)) < 239:
        project /= "worktree-" + "x" * 21
    io_path(project).mkdir(parents=True)

    patch = TaskRunService._write_recovery_patch(SimpleNamespace(project_root=project), 1, "task diff")

    assert len(str(patch)) > 260
    assert patch == project / ".ai-task-runner" / "ui" / "merge-recovery" / "f1.patch"
    assert io_path(patch).read_text(encoding="utf-8") == "task diff"


@pytest.mark.parametrize(("workspace", "legacy_failure"), [("main", False), ("worktree", False), ("worktree", True)])
def test_two_concurrent_tasks_same_file_auto_recover_and_merge(
    tmp_path: Path, workspace: str, legacy_failure: bool, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    repo = _repo(tmp_path)
    concurrent_launches = Barrier(2)
    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    first = _task(
        tasks,
        repo,
        workspace=workspace,
        request_id="same-file-a",
        title="Concurrent A",
    )
    second = _task(
        tasks,
        repo,
        workspace=workspace,
        request_id="same-file-b",
        title="Concurrent B",
    )
    runtimes: dict[Path, dict] = {}
    launches = []

    def launch(project: Path, goal: str | None, **kwargs):
        root = Path(project).resolve()
        launches.append((root, goal, dict(kwargs)))
        if not (goal or "").startswith("Merge-repair task only"):
            concurrent_launches.wait(timeout=15)
        runtimes[root] = {
            "running": True,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }

    def read_runtime(project: Path):
        return dict(runtimes.get(Path(project).resolve(), {
            "running": False,
            "launching": False,
            "completed": False,
            "resumable": False,
            "actions": {},
        }))

    service = TaskRunService(
        tasks,
        execution_settings=lambda: {
            "auto_workspace_policy": "always-main",
            "merge_failure_limit": 3,
            "allow_concurrent_main_tasks": True,
        },
        preferences=lambda _project: {
            "agent": "qwen",
            "model": "",
            "mode": "auto",
            "reasoning": "medium",
            "workflow": str(repo / "workflow.yaml"),
        },
        backend_default=lambda _project: "qwen",
        resolve_workflow=lambda _project, selected: Path(selected),
        launch=launch,
        read_runtime=read_runtime,
        stop_runtime=lambda _project: None,
        resume_runtime=lambda _project: None,
        validate_merge=lambda _project, _goal, **_kwargs: "PASS",
        workspace_manager=WorkspaceManager(worktree_root=repo.parent / "worktrees"),
        auto_watch=False,
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        future_a = pool.submit(service.start, repo, first["task_id"], request_id="same-file-run-a")
        future_b = pool.submit(service.start, repo, second["task_id"], request_id="same-file-run-b")
        running_a = future_a.result(timeout=30)
        running_b = future_b.result(timeout=30)
    root_a = Path(running_a["run"]["workspace"]["project_root"])
    root_b = Path(running_b["run"]["workspace"]["project_root"])

    assert root_a != root_b
    assert running_a["run"]["workspace"]["task_base_sha"] == running_b["run"]["workspace"]["task_base_sha"]

    (root_a / "app.txt").write_text("base\ntask-a: enabled\n", encoding="utf-8")
    (root_b / "app.txt").write_text("base\ntask-b: enabled\n", encoding="utf-8")

    runtimes[root_a] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }
    closed_a = service.reconcile(repo, first["task_id"])
    assert closed_a["status"] == "closed"
    assert closed_a["run"]["phase"] == "merged"
    assert (repo / "app.txt").read_text(encoding="utf-8") == "base\ntask-a: enabled\n"

    runtimes[root_b] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }
    if legacy_failure:
        def old_recovery_guard(*_args, **_kwargs):
            raise WorkspaceError("Merge recovery is only valid for effective Main Tasks")

        with monkeypatch.context() as patches:
            patches.setattr(service._workspaces, "prepare_recovery", old_recovery_guard)
            service._watch_loop(repo, second["task_id"], (str(repo), second["task_id"]))
        blocked = tasks.get(repo, second["task_id"])
        assert blocked["status"] == "paused"
        assert blocked["run"]["phase"] == "needs_attention"
        assert blocked["merge_failure_count"] == 1
        service.recover([repo])
        assert tasks.get(repo, second["task_id"])["run"]["phase"] == "merging"

    recovering_b = service.reconcile(repo, second["task_id"])
    assert recovering_b["status"] == "ongoing"
    assert recovering_b["run"]["phase"] == "conflict_recovery"
    assert recovering_b["merge_failure_count"] == 1
    assert recovering_b["run"]["workspace_result"]["merge"]["status"] == "conflict"
    assert recovering_b["run"]["workspace_result"]["merge"]["conflict_files"] == ["app.txt"]

    recovery = recovering_b["run"]["workspace_result"]["recovery"]
    assert recovery["workspace"]["effective_mode"] == workspace
    assert recovery["workspace"]["task_base_sha"] == _git(repo, "rev-parse", "HEAD")
    recovery_root = Path(recovery["workspace"]["project_root"])
    assert recovery_root != root_b
    assert (recovery_root / "app.txt").read_text(encoding="utf-8") == "base\ntask-a: enabled\n"
    patch_path = Path(recovery["patch_path"])
    assert patch_path.name == "f1.patch"
    assert "task-b: enabled" in patch_path.read_text(encoding="utf-8")
    assert "Merge-repair task only" in launches[-1][1]

    (recovery_root / "app.txt").write_text(
        "base\ntask-a: enabled\ntask-b: enabled\n",
        encoding="utf-8",
    )
    runtimes[recovery_root] = {
        "running": False,
        "launching": False,
        "completed": True,
        "resumable": False,
        "actions": {},
    }

    closed_b = service.reconcile(repo, second["task_id"])
    assert closed_b["status"] == "closed"
    assert closed_b["run"]["phase"] == "merged"
    assert closed_b["merge_failure_count"] == 1
    assert closed_b["run"]["workspace_result"]["merge"]["status"] == "merged"
    assert closed_b["run"]["workspace_result"]["merge_source"]["workspace"]["task_branch"].startswith(
        f"local/recovery/{second['task_id']}-r1-f1"
    )
    assert (repo / "app.txt").read_text(encoding="utf-8") == (
        "base\ntask-a: enabled\ntask-b: enabled\n"
    )
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
