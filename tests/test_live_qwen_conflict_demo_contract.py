from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from runner.prompting import render_prompt
from runner.workflow.loader import load_workflow
from ui.task_service import TaskService

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "examples" / "13_concurrent_worktree_conflict" / "live_qwen_demo.py"
BAT = ROOT / "examples" / "13_concurrent_worktree_conflict" / "run_live_qwen_conflict_test.bat"


def _load_live_demo(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("live_qwen_conflict_demo", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def test_live_qwen_conflict_demo_runs_file_validation_before_independent_ai(
    tmp_path: Path, monkeypatch,
) -> None:
    module = _load_live_demo(monkeypatch)

    ralphy, validate_file, validate_ai = load_workflow(module.LIVE_WORKFLOW)
    assert Path(ralphy["prompt"]).name == "ralphy.md"
    assert validate_file["type"] == "command"
    assert validate_file["routes"]["fail"] == "ralphy"
    assert validate_ai["type"] == "ai_validator"
    assert validate_ai["session_policy"] == "fresh"
    assert validate_ai["allow_project_read"] is False
    assert (validate_ai["runs"], validate_ai["required_passes"]) == (3, 2)
    assert validate_ai["routes"]["fail"] == "validate_file"
    assert Path(validate_ai["prompt"]).name == "verify_live_delivery.md"

    project = module._init_project(tmp_path)
    assert _git(project, "ls-files").splitlines() == ["shared.txt"]
    assert not (project / "live_qwen_workflow.yaml").exists()
    assert not (project / "live_qwen_prompt.md").exists()

    tasks = TaskService(workflow_requirements=lambda _p, _w: {"exists": True})
    task = module._create_task(tasks, project, "TASK_A")
    item = task["items"][0]
    assert Path(item["workflow"]).resolve() == module.LIVE_WORKFLOW.resolve()
    assert item["workspace"] == "main"

    command = module._runner_command(
        project,
        module._task_goal("TASK_A"),
        expected_entries={"BASE", "TASK_A"},
        qwen_command="qwen.cmd",
        timeout=123,
    )
    assert command[command.index("--backend") + 1] == "qwen"
    assert command[command.index("--command") + 1] == "qwen.cmd"
    assert Path(command[command.index("--workflow") + 1]).resolve() == module.LIVE_WORKFLOW.resolve()
    assert Path(command[command.index("--validator") + 1]).resolve() == module.LIVE_VALIDATOR.resolve()
    assert "--validator-arg=BASE" in command
    assert "--validator-arg=TASK_A" in command
    assert command[command.index("--agent-timeout") + 1] == "123"


def test_live_qwen_conflict_bat_calls_real_qwen_not_mock_agent() -> None:
    text = BAT.read_text(encoding="utf-8")
    lowered = text.lower()

    assert "qwen.cmd" in lowered
    assert "live_qwen_demo.py" in lowered
    assert "live_workflow.yaml" in lowered
    assert "mock_agent.py" not in lowered
    assert "conflict_recovery_agent.py" not in lowered
    assert "live_qwen_workflow.yaml" not in lowered


def test_live_qwen_clean_check_ignores_only_runner_runtime_state(tmp_path: Path, monkeypatch) -> None:
    module = _load_live_demo(monkeypatch)
    project = module._init_project(tmp_path)

    runtime = project / ".ai-task-runner" / "ui"
    runtime.mkdir(parents=True)
    (runtime / "tasks.json").write_text('{"tasks": []}\n', encoding="utf-8")

    # This is intentionally the same exception used by production MergeManager:
    # runner-owned lifecycle metadata is allowed to be untracked.
    assert module._source_status_ignoring_runner_runtime(project) == ""

    unexpected = project / "unexpected.txt"
    unexpected.write_text("real source change\n", encoding="utf-8")
    status = module._source_status_ignoring_runner_runtime(project)

    assert "unexpected.txt" in status
    assert ".ai-task-runner" not in status


def test_recovery_file_validator_rejects_dropping_a_delivered_task(tmp_path: Path, monkeypatch) -> None:
    module = _load_live_demo(monkeypatch)
    shared = tmp_path / "shared.txt"
    command = [
        sys.executable,
        str(module.LIVE_VALIDATOR),
        "--project-root", str(tmp_path),
        "--state-file", str(tmp_path / "state.json"),
        "BASE", "TASK_A", "TASK_B",
    ]

    shared.write_text("enabled_tasks=BASE,TASK_B\n", encoding="utf-8")
    failed = subprocess.run(command, capture_output=True, text=True)
    assert failed.returncode == 1
    assert "BASE, TASK_A, TASK_B" in failed.stdout
    assert "Actual entries: BASE, TASK_B" in failed.stdout

    shared.write_text("enabled_tasks=TASK_A,BASE,TASK_B\n", encoding="utf-8")
    passed = subprocess.run(command, capture_output=True, text=True)
    assert passed.returncode == 0
    assert "VALIDATION_PASSED" in passed.stdout
    prompt = load_workflow(module.LIVE_WORKFLOW)[-1]["prompt"]
    rendered = render_prompt(prompt, {
        "rules": "",
        "project": {"root": str(tmp_path)},
        "previous": {"output": passed.stdout},
        "goal": "Read the committed recovery patch before making edits.",
    })
    evidence = json.loads(rendered.strip().splitlines()[-1])
    assert evidence["expected_entries"] == ["BASE", "TASK_A", "TASK_B"]
    assert evidence["observed_entries"] == ["BASE", "TASK_A", "TASK_B"]
    assert "report_dir" not in rendered
    assert "Read the committed recovery patch" not in rendered


def test_live_qwen_conflict_demo_cleans_task_and_recovery_workspaces() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert source.count("service.cleanup(") >= 2
    assert '"worktree", "list", "--porcelain"' in source
    assert '"local/task/"' in source
    assert '"local/recovery/"' in source
    assert '"cleanup_result_count": len(cleanup_rows)' in source
    assert '"remaining_worktrees": len(worktree_paths)' in source

