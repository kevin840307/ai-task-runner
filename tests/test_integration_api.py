import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runner.api import RunRequest, __version__, run, validate_only
from runner.errors import RunnerError


def _validator(path: Path) -> Path:
    path.write_text(
        "import argparse\n"
        "p=argparse.ArgumentParser();p.add_argument('--project-root');"
        "p.add_argument('--state-file');p.parse_args();raise SystemExit(0)\n",
        encoding="utf-8",
    )
    return path


def _fake_command() -> str:
    return f'"{sys.executable}" "{ROOT / "tests/fake_agent.py"}"'


@pytest.mark.parametrize("script_mode", [False, True])
def test_api_transient_failure_resumes_saved_direct_or_yaml_state(
    tmp_path,
    monkeypatch,
    script_mode,
):
    import runner.api as api_module

    script = tmp_path / "tasks.yaml"
    if script_mode:
        script.write_text("- prompt: x\n  validator: ai\n", encoding="utf-8")
    request = RunRequest(
        goal=None if script_mode else "x",
        script=str(script) if script_mode else None,
        project_root=str(tmp_path),
        validator=None if script_mode else "ai",
        retry_delay=0,
    )
    state_file = (
        tmp_path / ".ai-task-runner" / "script" / "001" / "state.json"
        if script_mode
        else tmp_path / ".ai-task-runner" / "state.json"
    )
    calls = []

    def fake_execute(config):
        calls.append(config.resume)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        if len(calls) == 1:
            state_file.write_text(
                '{"completed":false,"stage":"validating"}',
                encoding="utf-8",
            )
            error = RunnerError("service unavailable")
            error.transient = True
            raise error
        state_file.write_text(
            '{"completed":true,"stage":"completed"}',
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(api_module, "execute", fake_execute)
    result = run(request)

    assert result.completed
    assert calls == [False, True]


def test_api_nonzero_incomplete_result_does_not_resume(tmp_path, monkeypatch):
    import runner.api as api_module

    request = RunRequest(
        goal="x",
        project_root=str(tmp_path),
        validator="ai",
        retry_delay=0,
    )
    state_file = tmp_path / ".ai-task-runner" / "state.json"
    calls = []

    def fake_execute(config):
        calls.append(config.resume)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            '{"completed":false,"stage":"validator_failed"}',
            encoding="utf-8",
        )
        return 1

    monkeypatch.setattr(api_module, "execute", fake_execute)

    result = run(request)

    assert result.exit_code == 1
    assert result.completed is False
    assert calls == [False]


def test_yaml_result_reads_state_from_each_item_project_root(tmp_path, monkeypatch):
    import runner.api as api_module

    child = tmp_path / "child"
    child.mkdir()
    script = tmp_path / "tasks.yaml"
    script.write_text(
        "- prompt: x\n  project_root: child\n  validator: ai\n",
        encoding="utf-8",
    )
    state_file = child / ".ai-task-runner" / "script" / "001" / "state.json"

    def fake_execute(config):
        state_file.parent.mkdir(parents=True)
        state_file.write_text(
            '{"completed":true,"stage":"completed"}',
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(api_module, "execute", fake_execute)
    result = run(RunRequest(project_root=str(tmp_path), script=str(script)))

    assert result.completed
    assert result.state_files == (str(state_file),)


def _validation_only_workflow(path: Path) -> Path:
    path.write_text(
        "stages:\n"
        "  validate_file:\n"
        "    type: command\n"
        "    result_kind: validation\n"
        "    command: \"{python} {validator} --project-root {project_root} --state-file {state_file}\"\n"
        "flow:\n"
        "  - validate_file\n",
        encoding="utf-8",
    )
    return path


def _validation_only_script(path: Path, *, exit_code: int = 0, mutate: bool = False) -> Path:
    lines = [
        "import argparse",
        "from pathlib import Path",
        "p=argparse.ArgumentParser();p.add_argument('--project-root');p.add_argument('--state-file')",
        "args=p.parse_args()",
    ]
    if mutate:
        lines.append("(Path(args.project_root) / 'app.txt').write_text('mutated\\n', encoding='utf-8')")
    lines.append(f"raise SystemExit({int(exit_code)})")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_validation_only_maps_deterministic_pass_and_source_fail(tmp_path):
    workflow = _validation_only_workflow(tmp_path / "validation.yaml")
    passing = _validation_only_script(tmp_path / "pass.py", exit_code=0)
    failing = _validation_only_script(tmp_path / "fail.py", exit_code=7)

    passed = validate_only(
        RunRequest(
            goal="validate merged tree",
            project_root=str(tmp_path),
            validator=str(passing),
            workflow_file=str(workflow),
            backend="qwen",
        )
    )
    failed = validate_only(
        RunRequest(
            goal="validate merged tree",
            project_root=str(tmp_path),
            validator=str(failing),
            workflow_file=str(workflow),
            backend="qwen",
        )
    )

    assert passed.verdict == "PASS"
    assert failed.verdict == "SOURCE_FAIL"


def test_validation_only_runs_configured_ai_stage_in_fresh_sessions(tmp_path):
    workflow = tmp_path / "validation.yaml"
    workflow.write_text(
        "stages:\n  validate_ai:\n    type: ai_validator\n    validator: ai\n"
        "    runs: 2\n    required_passes: 2\nflow: [validate_ai]\n",
        encoding="utf-8",
    )
    (tmp_path / "done.txt").write_text("result to validate", encoding="utf-8")
    result = validate_only(RunRequest(
        goal="validate the integrated candidate",
        project_root=str(tmp_path),
        workflow_file=str(workflow),
        backend="qwen",
        command=_fake_command(),
    ))
    assert result.verdict == "PASS"
    assert json.loads(result.detail)["passes"] == 2


def test_validation_only_restores_source_mutation_and_returns_technical_error(tmp_path):
    workflow = _validation_only_workflow(tmp_path / "validation.yaml")
    validator = _validation_only_script(tmp_path / "mutating.py", mutate=True)
    (tmp_path / "app.txt").write_text("original\n", encoding="utf-8")

    result = validate_only(
        RunRequest(
            goal="validate merged tree",
            project_root=str(tmp_path),
            validator=str(validator),
            workflow_file=str(workflow),
            backend="qwen",
        )
    )

    assert result.verdict == "TECHNICAL_ERROR"
    assert "modified files" in result.detail
    assert (tmp_path / "app.txt").read_text(encoding="utf-8") == "original\n"


def test_programmatic_api_runs_without_terminal_and_emits_events(tmp_path):
    events = []
    result = run(
        RunRequest(
            goal="x",
            project_root=str(tmp_path),
            validator=str(_validator(tmp_path / "validator.py")),
            backend="qwen",
            command=_fake_command(),
            retry_delay=0,
        ),
        on_event=events.append,
    )

    assert result.exit_code == 0
    assert result.completed is True
    assert result.states[0]["completed"] is True
    assert any(event["type"] == "runner.progress" for event in events)
    assert any(event["type"] == "runner.status" for event in events)
    assert all(event["schema_version"] == 1 for event in events)
    assert all(event["runner_version"] == __version__ for event in events)


def test_runner_writes_debug_log_file(tmp_path):
    result = run(
        RunRequest(
            goal="x",
            project_root=str(tmp_path),
            validator=str(_validator(tmp_path / "validator.py")),
            backend="qwen",
            command=_fake_command(),
            retry_delay=0,
        )
    )

    assert result.completed is True
    log_path = tmp_path / ".ai-task-runner" / "log.txt"
    events = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert events
    assert any(event["type"] == "runner.progress" for event in events)
    assert events[-1]["completed"] is True


def test_cli_json_events_are_machine_readable_json_lines(tmp_path):
    validator = _validator(tmp_path / "validator.py")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "ai_task_runner.py"),
            "--backend",
            "qwen",
            "--goal",
            "x",
            "--project-root",
            str(tmp_path),
            "--validator",
            str(validator),
            "--command",
            _fake_command(),
            "--retry-delay",
            "0",
            "--json-events",
        ],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert events
    assert all(event["schema_version"] == 1 for event in events)
    assert all(event["runner_version"] == __version__ for event in events)
    assert any(event["type"] == "runner.status" for event in events)
    assert events[-1]["status"] == "全部完成"


def test_yaml_api_events_include_script_item_context(tmp_path):
    child = tmp_path / "child"
    child.mkdir()
    script = tmp_path / "tasks.yaml"
    script.write_text(
        "- prompt: first\n  project_root: child\n  validator: ai\n",
        encoding="utf-8",
    )
    events = []

    result = run(
        RunRequest(
            project_root=str(tmp_path),
            script=str(script),
            backend="qwen",
            command=_fake_command(),
            retry_delay=0,
        ),
        on_event=events.append,
    )

    assert result.completed is True
    started = next(event for event in events if event["type"] == "script.item_started")
    assert Path(started["child_project_root"]).resolve() == child.resolve()
    assert Path(started["child_work_dir"]) == Path(".ai-task-runner") / "script" / "001"
    task_events = [event for event in events if event["type"].startswith("runner.")]
    assert task_events
    assert all(event["script_index"] == 1 for event in task_events)
    assert all(event["script_total"] == 1 for event in task_events)
    assert (child / ".ai-task-runner" / "script" / "001" / "state.json").is_file()
    assert not (tmp_path / ".ai-task-runner" / "state.json").exists()


def test_event_callback_failure_does_not_stop_runner(tmp_path):
    def broken_callback(event):
        raise RuntimeError("UI disconnected")

    result = run(
        RunRequest(
            goal="x",
            project_root=str(tmp_path),
            validator=str(_validator(tmp_path / "validator.py")),
            backend="qwen",
            command=_fake_command(),
            retry_delay=0,
        ),
        on_event=broken_callback,
    )
    assert result.completed is True


def test_yaml_event_callback_failure_does_not_stop_runner(tmp_path):
    script = tmp_path / "tasks.yaml"
    script.write_text("- prompt: first\n  validator: ai\n", encoding="utf-8")

    def broken_callback(event):
        raise RuntimeError("UI disconnected")

    result = run(
        RunRequest(
            project_root=str(tmp_path),
            script=str(script),
            backend="qwen",
            command=_fake_command(),
            retry_delay=0,
        ),
        on_event=broken_callback,
    )
    assert result.completed is True


def test_json_event_output_disconnect_does_not_stop_observer(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from runner.plugins.runtime import ObservabilityObserver

    def broken_print(*args, **kwargs):
        raise BrokenPipeError("consumer disconnected")

    monkeypatch.setattr("builtins.print", broken_print)
    observer = ObservabilityObserver(SimpleNamespace(
        config=SimpleNamespace(event_callback=None, json_events=True),
        work=tmp_path,
    ))
    observer({"type": "runner.status", "status": "running", "detail": "test"})
    assert observer.json_events is False


def test_human_ui_uses_single_line_spinner_without_ansi(monkeypatch):
    from runner.runtime.run_state import RunState, Task
    from runner.plugins.console import LiveUI

    class FakeStdout:
        def __init__(self):
            self.output = ""

        def isatty(self):
            return True

        def write(self, text):
            self.output += text

        def flush(self):
            pass

    stdout = FakeStdout()
    monkeypatch.setattr("runner.plugins.console.sys.stdout", stdout)
    monkeypatch.setattr("runner.plugins.console.supports_ansi_screen", lambda: False)

    ui = LiveUI()
    ui.bind(RunState("run", "goal", "/project", tasks=[
        Task("t1", "Task one", "Do it", ["Done"]),
    ]))
    ui.start("AI 正在規劃並拆分任務")
    ui.stop()

    assert "\r" in stdout.output
    assert "\x1b[2J" not in stdout.output
    assert "AI Task Runner  Cycle 1  Progress 0/1" in stdout.output
    assert "[>] 1. Task one" in stdout.output
    assert "AI 正在規劃並拆分任務" in stdout.output


def test_human_ui_fullscreen_keeps_status_at_bottom(monkeypatch):
    import os

    from runner.runtime.run_state import RunState, Task
    from runner.plugins.console import LiveUI

    monkeypatch.setattr(
        "runner.plugins.console.shutil.get_terminal_size",
        lambda fallback: os.terminal_size((50, 10)),
    )
    state = RunState("run", "goal", "/project", tasks=[
        Task(f"t{index}", f"Task {index}", "Do it", ["Done"])
        for index in range(1, 21)
    ])
    state.current = 10

    lines = LiveUI(human_output=False)._draw_fullscreen_lines(
        state,
        "working",
        "detail",
        "|",
    )

    assert len(lines) == 10
    assert lines[-2] == "  | working"
    assert lines[-1] == "    detail"
    assert any("Tasks " in line and "/20" in line for line in lines)
    assert any("[>] 11. Task 11" in line for line in lines)
    assert not any(line.endswith("] 1. Task 1") for line in lines)


def test_human_ui_plain_task_list_is_not_reprinted_for_spinner(monkeypatch):
    from runner.runtime.run_state import RunState, Task
    from runner.plugins.console import LiveUI

    class FakeStdout:
        def __init__(self):
            self.output = ""

        def isatty(self):
            return True

        def write(self, text):
            self.output += text

        def flush(self):
            pass

    stdout = FakeStdout()
    monkeypatch.setattr("runner.plugins.console.sys.stdout", stdout)
    monkeypatch.setattr("runner.plugins.console.supports_ansi_screen", lambda: False)

    ui = LiveUI()
    ui.bind(RunState("run", "goal", "/project", tasks=[
        Task("t1", "Task one", "Do it", ["Done"]),
    ]))
    ui._thread = object()
    ui.draw()
    ui.draw()

    assert stdout.output.count("AI Task Runner") == 1
    assert stdout.output.count("[>] 1. Task one") == 1
    assert stdout.output.count("\r") >= 2


def test_cli_delegates_to_shared_run_entry(monkeypatch, tmp_path):
    import ai_task_runner
    from runner.api import RunResult

    captured = []

    def fake_run(request, on_event=None):
        captured.append(request)
        return RunResult(exit_code=0, state_files=(str(tmp_path / "state.json"),), states=({"completed": True, "stage": "completed"},))

    monkeypatch.setattr(ai_task_runner, "run", fake_run)
    code = ai_task_runner.main([
        "--goal", "x",
        "--project-root", str(tmp_path),
        "--project-name", "CLI Project",
        "--validator", "ai",
        "--backend", "opencode",
        "--ai-validator-yolo",
        "--readonly-safety", "observe",
    ])

    assert code == 0
    assert len(captured) == 1
    assert captured[0].goal == "x"
    assert captured[0].project_name == "CLI Project"
    assert captured[0].backend == "opencode"
    assert captured[0].ai_validator_yolo is True
    assert captured[0].readonly_safety == "observe"
    assert captured[0].human_output is True
    assert captured[0].auto_register_ui_project is True


def test_cli_can_disable_ui_project_auto_registration(monkeypatch, tmp_path):
    import ai_task_runner
    from runner.api import RunResult

    captured = []

    def fake_run(request, on_event=None):
        captured.append(request)
        return RunResult(exit_code=0, state_files=(), states=())

    monkeypatch.setattr(ai_task_runner, "run", fake_run)
    code = ai_task_runner.main([
        "--goal", "x",
        "--project-root", str(tmp_path),
        "--validator", "ai",
        "--no-ui-project-register",
    ])

    assert code == 0
    assert captured[0].auto_register_ui_project is False


def test_shared_run_entry_accepts_json_like_request(tmp_path):
    events = []
    result = run(
        {
            "goal": "x",
            "project_root": str(tmp_path),
            "validator": str(_validator(tmp_path / "validator.py")),
            "backend": "qwen",
            "command": _fake_command(),
            "retry_delay": 0,
        },
        on_event=events.append,
    )

    assert result.completed is True
    assert any(event["type"] == "runner.status" for event in events)


def test_programmatic_run_request_does_not_auto_register_ui_project_by_default():
    request = RunRequest(goal="x")

    assert request.auto_register_ui_project is False


def test_goal_file_is_loaded_by_public_request(tmp_path):
    goal_file = tmp_path / "goal.md"
    goal_file.write_bytes(
        b"\xef\xbb\xbfBuild from a long goal file.\n\nCreate the marker."
    )
    result = run(
        RunRequest(
            goal_file=str(goal_file),
            project_root=str(tmp_path),
            validator=str(_validator(tmp_path / "validator.py")),
            backend="qwen",
            command=_fake_command(),
            retry_delay=0,
            retry_max_delay=0,
        )
    )

    assert result.completed is True
    assert "Build from a long goal file" in result.states[0]["goal"]
    assert not result.states[0]["goal"].startswith("\ufeff")


def test_ai_validator_prompt_file_is_loaded_by_public_request(tmp_path):
    prompt_file = tmp_path / "ai_validation.md"
    prompt_file.write_bytes(b"\xef\xbb\xbfCheck architecture and genericity.\n")
    request = RunRequest(
        goal="build", validator="ai", ai_validator_prompt_file=str(prompt_file)
    )
    config = request.normalized_config()
    assert config.ai_validator_prompt == "Check architecture and genericity.\n"
    assert config.ai_validator_prompt_file == str(prompt_file)


def test_ai_validator_prompt_file_reaches_final_validation_prompt(tmp_path):
    from runner.workflow.stages import AIValidatorStage, AIValidatorStageSpec

    prompt_file = tmp_path / "ai_validation.md"
    prompt_file.write_text("USER_FILE_RULE: verify domain behavior.\n", encoding="utf-8")
    config = RunRequest(
        goal="build",
        validator="ai",
        ai_validator_prompt_file=str(prompt_file),
    ).normalized_config()
    stage = AIValidatorStage(AIValidatorStageSpec(name="validate_ai"))
    ctx = type("Ctx", (), {"config": config})()

    rendered = stage._augment_rendered_prompt(ctx, "System Final AI prompt")

    assert "System Final AI prompt" in rendered
    assert "Runner-provided AI validation resource (required):" in rendered
    assert "USER_FILE_RULE: verify domain behavior." in rendered


def test_ai_validator_yolo_is_public_request_config():
    config = RunRequest(
        goal="build",
        validator="ai",
        ai_validator_yolo=True,
    ).normalized_config()

    assert config.ai_validator_yolo is True


def test_readonly_safety_observe_is_public_request_config():
    config = RunRequest(
        goal="build",
        validator="ai",
        readonly_safety="observe",
    ).normalized_config()

    assert config.readonly_safety == "observe"


def test_ai_validator_prompt_and_file_are_mutually_exclusive(tmp_path):
    prompt_file = tmp_path / "ai_validation.md"
    prompt_file.write_text("check", encoding="utf-8")
    with pytest.raises(ValueError, match="either ai_validator_prompt or ai_validator_prompt_file"):
        RunRequest(
            goal="build",
            validator="ai",
            ai_validator_prompt="inline",
            ai_validator_prompt_file=str(prompt_file),
        ).validate()


@pytest.mark.parametrize(
    ("run_request", "message"),
    [
        (RunRequest(), "goal or goal_file is required"),
        (
            RunRequest(goal="x", goal_file="goal.md", validator="ai"),
            "either goal or goal_file",
        ),
        (
            RunRequest(goal="x", validator="ai", resume=True, force_new=True),
            "cannot both be true",
        ),
        (
            RunRequest(goal="x", validator="ai", work_dir="../outside"),
            "inside project_root",
        ),
        (
            RunRequest(goal="x", validator="ai", agent_args="--model"),
            "agent_args must be a list",
        ),
        (
            RunRequest(goal="x", validator="ai", retry_delay=10, retry_max_delay=5),
            "retry_max_delay must be >= retry_delay",
        ),
        (
            RunRequest(goal="x", validator="ai", ai_validator_yolo="true"),
            "ai_validator_yolo must be a boolean",
        ),
        (
            RunRequest(goal="x", validator="ai", readonly_safety="watch"),
            "readonly_safety must be 'restore' or 'observe'",
        ),
    ],
)
def test_shared_entry_rejects_invalid_requests_early(run_request, message):
    with pytest.raises(ValueError, match=message):
        run(run_request)


def test_shared_api_logs_unexpected_exception_and_retries_original_without_state(
    monkeypatch,
    tmp_path,
):
    import runner.api as api_module

    state_file = tmp_path / ".ai-task-runner" / "state.json"
    calls = []

    def fake_execute(config):
        calls.append(config.resume)
        if len(calls) == 1:
            raise RuntimeError("boom")
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            '{"completed":true,"stage":"completed"}', encoding="utf-8"
        )
        return 0

    monkeypatch.setattr(api_module, "execute", fake_execute)
    result = run(RunRequest(
        goal="x",
        project_root=str(tmp_path),
        validator="ai",
        retry_delay=0,
    ))

    assert result.completed
    assert calls == [False, False]
    log = tmp_path / ".ai-task-runner" / "exception.log"
    assert "RuntimeError: boom" in log.read_text(encoding="utf-8")


def test_shared_api_stops_after_same_unexpected_exception_repeats(monkeypatch, tmp_path):
    import runner.api as api_module

    calls = []

    def fake_execute(config):
        calls.append(config.resume)
        raise RuntimeError(f"permanent bug attempt {len(calls)}")

    monkeypatch.setattr(api_module, "execute", fake_execute)

    with pytest.raises(RuntimeError, match="permanent bug attempt 3"):
        run(RunRequest(
            goal="x",
            project_root=str(tmp_path),
            validator="ai",
            retry_delay=0,
        ))

    assert calls == [False, False, False]


def test_shared_api_continues_when_execute_returns_before_completion(monkeypatch, tmp_path):
    import runner.api as api_module

    state_file = tmp_path / ".ai-task-runner" / "state.json"
    calls = []

    def fake_execute(config):
        calls.append(config.resume)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        if len(calls) == 1:
            state_file.write_text(
                '{"completed":false,"stage":"validating"}', encoding="utf-8"
            )
        else:
            state_file.write_text(
                '{"completed":true,"stage":"completed"}', encoding="utf-8"
            )
        return 0

    monkeypatch.setattr(api_module, "execute", fake_execute)
    result = run(RunRequest(
        goal="x",
        project_root=str(tmp_path),
        validator="ai",
        retry_delay=0,
    ))

    assert result.completed
    assert calls == [False, True]


def test_shared_api_fails_closed_after_repeated_incomplete_state_without_progress(
    monkeypatch,
    tmp_path,
):
    import runner.api as api_module

    state_file = tmp_path / ".ai-task-runner" / "state.json"
    calls = 0

    def fake_execute(config):
        nonlocal calls
        calls += 1
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            json.dumps({
                "run_id": "same-run",
                "completed": False,
                "stage": "reviewing",
                "current": 0,
                "cycle": 1,
                "tasks": [{"id": "t1", "status": "pending", "attempts": 1}],
            }),
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(api_module, "execute", fake_execute)

    with pytest.raises(RunnerError, match="without Workflow progress"):
        run(RunRequest(
            goal="x",
            project_root=str(tmp_path),
            validator="ai",
            retry_delay=0,
        ))

    assert calls == 3


def test_shared_api_incomplete_progress_resets_stall_counter(monkeypatch, tmp_path):
    import runner.api as api_module

    state_file = tmp_path / ".ai-task-runner" / "state.json"
    calls = 0

    def fake_execute(config):
        nonlocal calls
        calls += 1
        state_file.parent.mkdir(parents=True, exist_ok=True)
        if calls == 1:
            payload = {
                "run_id": "run-progress",
                "completed": False,
                "stage": "executing",
                "current": 0,
                "cycle": 1,
                "tasks": [{"id": "t1", "status": "pending", "attempts": 1}],
            }
        elif calls == 2:
            payload = {
                "run_id": "run-progress",
                "completed": False,
                "stage": "reviewing",
                "current": 0,
                "cycle": 1,
                "tasks": [{"id": "t1", "status": "pending", "attempts": 1}],
            }
        else:
            payload = {
                "run_id": "run-progress",
                "completed": True,
                "stage": "completed",
                "current": 1,
                "cycle": 1,
                "tasks": [{"id": "t1", "status": "completed", "attempts": 1}],
            }
        state_file.write_text(json.dumps(payload), encoding="utf-8")
        return 0

    monkeypatch.setattr(api_module, "execute", fake_execute)
    result = run(RunRequest(
        goal="x",
        project_root=str(tmp_path),
        validator="ai",
        retry_delay=0,
    ))

    assert result.completed is True
    assert calls == 3


def test_cli_does_not_retry_configuration_error(monkeypatch, tmp_path):
    import ai_task_runner
    from runner.errors import ConfigurationError

    calls = 0

    def fake_run(request, on_event=None):
        nonlocal calls
        calls += 1
        raise ConfigurationError("invalid fixed input")

    monkeypatch.setattr(ai_task_runner, "run", fake_run)

    code = ai_task_runner.main([
        "--goal", "x",
        "--project-root", str(tmp_path),
        "--validator", "ai",
        "--backend", "opencode",
    ])

    assert code == 1
    assert calls == 1


def test_human_ui_truncates_by_terminal_cell_width(monkeypatch):
    import os

    from runner.runtime.run_state import RunState, Task
    from runner.plugins.console import LiveUI

    class FakeStdout:
        def __init__(self):
            self.output = ""

        def isatty(self):
            return True

        def write(self, text):
            self.output += text

        def flush(self):
            pass

    stdout = FakeStdout()
    monkeypatch.setattr("runner.plugins.console.sys.stdout", stdout)
    monkeypatch.setattr("runner.plugins.console.supports_ansi_screen", lambda: False)
    monkeypatch.setattr(
        "runner.plugins.console.shutil.get_terminal_size",
        lambda fallback: os.terminal_size((80, 20)),
    )

    ui = LiveUI()
    ui.bind(RunState("run", "goal", "/project", tasks=[
        Task("t1", "Task one", "Do it", ["Done"]),
    ]))
    ui.set(
        "AI 正在處理目前任務",
        "c01-t001 · Create rander.py entry point with CLI, YAML loading, deep merge, Jinja2 rendering, and file writing",
    )

    line = stdout.output.rsplit("\r", 1)[-1]
    assert LiveUI._display_width(line.rstrip()) < 80
    assert "..." in line


def test_terminal_fit_keeps_short_cjk_line():
    from runner.plugins.console import LiveUI

    line = "AI 正在處理目前任務"
    assert LiveUI._fit_terminal_line(line, 80) == line
    assert LiveUI._display_width(line) > len(line)


def test_opencode_backend_runs_real_runner_flow_with_stdin(tmp_path):
    result = run(RunRequest(
        goal="Create done.txt and complete the current task.",
        project_root=str(tmp_path),
        validator=str(_validator(tmp_path / "validator.py")),
        backend="opencode",
        command=_fake_command(),
        retry_delay=0,
        retry_max_delay=0,
    ))
    assert result.completed is True
    assert (tmp_path / "done.txt").read_text(encoding="utf-8") == "done"

def test_api_deterministic_runner_error_fails_closed_without_resume_loop(tmp_path, monkeypatch):
    """Non-transient RunnerError must never become an unbounded API retry loop."""
    import runner.api as api_module

    request = RunRequest(
        goal="x",
        project_root=str(tmp_path),
        validator="ai",
        retry_delay=0,
    )
    calls = []

    def fake_execute(config):
        calls.append(config.resume)
        raise RunnerError("saved task_step is outside the task-scoped SOP")

    monkeypatch.setattr(api_module, "execute", fake_execute)
    with pytest.raises(RunnerError, match="saved task_step"):
        run(request)
    assert calls == [False]


def test_yaml_script_project_name_overrides_outer_default(tmp_path):
    from runner.api import RunRequest
    from runner.script import build_script_item_config, load_yaml_script

    script = tmp_path / "tasks.yaml"
    script.write_text("- prompt: x\n  validator: ai\n  project_name: Child Display\n", encoding="utf-8")
    item = load_yaml_script(script)[0]
    outer = RunRequest(
        project_root=str(tmp_path), project_name="Outer Display", script=str(script), validator="ai"
    ).normalized_config()

    child = build_script_item_config(outer, item, 1)

    assert child.project_name == "Child Display"







def test_cli_and_api_expose_current_cycle_limit_contract():
    from ai_task_runner import parser
    from runner.api import RunRequest

    args = parser().parse_args([
        "--goal", "x",
        "--validator", "ai",
        "--max-cycles", "9",
        "--skip-on-max-cycles",
    ])
    request = RunRequest.from_namespace(args)
    config = request.normalized_config()

    assert request.max_cycles == 9
    assert request.skip_on_max_cycles is True
    assert config.max_cycles == 9
    assert config.skip_on_max_cycles is True



def test_api_level_retry_event_is_persisted_to_bounded_log(tmp_path):
    import runner.api as api_module

    request = RunRequest(
        goal="x",
        project_root=str(tmp_path),
        validator="ai",
        retry_delay=0,
    )

    api_module._report_retry(request, None, "temporary outage")

    log_path = tmp_path / ".ai-task-runner" / "log.txt"
    events = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert events[-1]["type"] == "runner.retry"
    assert events[-1]["action"] == "retry"
    assert events[-1]["layer"] == "runner_api"
    assert events[-1]["message"] == "temporary outage"



def test_production_runner_validation_fail_route_loops_back_and_completes(tmp_path):
    execute = tmp_path / "execute.py"
    execute.write_text(
        "from pathlib import Path\n"
        "p=Path('execute.count'); n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n)); print(f'EXECUTE_{n}')\n",
        encoding="utf-8",
    )
    validator = tmp_path / "validator_gate.py"
    validator.write_text(
        "from pathlib import Path\n"
        "p=Path('validator.count'); n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n)); print(f'VALIDATE_{n}'); raise SystemExit(1 if n == 1 else 0)\n",
        encoding="utf-8",
    )
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "stages:\n"
        "  execute:\n"
        "    type: command\n"
        "    command: ['{python}', 'execute.py']\n"
        "  validate_file:\n"
        "    type: command\n"
        "    result_kind: validation\n"
        "    command: ['{python}', 'validator_gate.py']\n"
        "    routes:\n"
        "      fail: execute\n"
        "flow: [execute, validate_file]\n",
        encoding="utf-8",
    )

    result = run(RunRequest(
        goal="exercise production semantic routing",
        project_root=str(tmp_path),
        workflow_file=str(workflow),
        backend="opencode",
        command=_fake_command(),
        retry_delay=0,
        retry_max_delay=0,
    ))

    assert result.completed is True
    assert (tmp_path / "execute.count").read_text(encoding="utf-8") == "2"
    assert (tmp_path / "validator.count").read_text(encoding="utf-8") == "2"
    state = json.loads((tmp_path / ".ai-task-runner" / "state.json").read_text(encoding="utf-8"))
    assert state["completed"] is True
    assert state["cycle"] == 2
    assert state["transition_previous"] == {}
    assert state["transition_history"][-1]["stage"] == "validate_file"
    assert state["transition_history"][-1]["status"] == "pass"
