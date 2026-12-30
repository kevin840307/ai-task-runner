from __future__ import annotations

import subprocess
import http.client
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import replace
from pathlib import Path

import pytest

from tool import qwen_live_reliability as live
from runner.workflow.loader import load_workflow

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(os.name != "nt", reason="Windows console isolation")
def test_reliability_children_keep_stdout_without_opening_a_console(tmp_path, monkeypatch):
    monkeypatch.setenv(live.HIDE_CHILD_CONSOLES_ENV, "1")
    log = tmp_path / "console.log"
    # Windows can attach a code page to a headless pseudoconsole.
    inspect_visibility = (
        "import ctypes\n"
        "console_window = ctypes.windll.kernel32.GetConsoleWindow\n"
        "console_window.restype = ctypes.c_void_p\n"
        "is_visible = ctypes.windll.user32.IsWindowVisible\n"
        "is_visible.argtypes = [ctypes.c_void_p]\n"
        "visible = bool(is_visible(console_window()))\n"
    )
    probe = f"""
from pathlib import Path
import subprocess
import sys
from process_launch import process_launch_options
from runner.runtime.process_runner import run_process

inspect_visibility = {inspect_visibility!r}
exec(inspect_visibility)
print(f"harness child visible={{visible}}", flush=True)
subprocess.run(
    [sys.executable, "-c", inspect_visibility + "import sys\\nprint(f'forwarded visible={{visible}}')\\nprint('forwarded stderr', file=sys.stderr, flush=True)"],
    check=True,
    **process_launch_options(forward_stdio=True),
)
result = run_process(
    [sys.executable, "-c", inspect_visibility + "print(visible)"],
    Path.cwd(),
    timeout=15,
)
print(f"runner child visible={{result.output.strip()}}")
raise SystemExit(result.return_code)
"""
    assert live.run_command([sys.executable, "-c", probe], log, timeout=30) == 0
    assert sorted(log.read_text(encoding="utf-8").splitlines()) == sorted([
        "harness child visible=False",
        "forwarded visible=False",
        "forwarded stderr",
        "runner child visible=False",
    ])


def test_live_endpoint_uses_and_restores_the_qwen_home_profile(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    path = profile / "settings.json"
    original = '{"baseUrl":"http://127.0.0.1:8080/v1"}'
    path.write_text(original, encoding="utf-8")
    monkeypatch.setenv("QWEN_HOME", str(profile))

    with live.qwen_test_endpoint(False, 8088):
        assert json.loads(path.read_text(encoding="utf-8"))["baseUrl"] == "http://127.0.0.1:8088/v1"
        with pytest.raises(RuntimeError, match="test interruption"):
            with live.qwen_test_endpoint(False, 8089, max_retries=0):
                value = json.loads(path.read_text(encoding="utf-8"))
                assert value["baseUrl"] == "http://127.0.0.1:8089/v1"
                assert value["generationConfig"]["maxRetries"] == 0
                raise RuntimeError("test interruption")
        assert json.loads(path.read_text(encoding="utf-8"))["baseUrl"] == "http://127.0.0.1:8088/v1"

    assert path.read_text(encoding="utf-8") == original


def test_live_endpoint_routes_and_restores_qwen_configured_only_through_environment(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    settings_path = profile / "settings.json"
    monkeypatch.setenv("QWEN_HOME", str(profile))
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8080/v1")

    with live.qwen_test_endpoint(False, 8088):
        assert os.environ["OPENAI_BASE_URL"] == "http://127.0.0.1:8088/v1"
        assert not settings_path.exists()
        with pytest.raises(RuntimeError, match="interrupted"):
            with live.qwen_test_endpoint(False, 8089, max_retries=0):
                assert os.environ["OPENAI_BASE_URL"] == "http://127.0.0.1:8089/v1"
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
                assert settings["model"]["generationConfig"]["maxRetries"] == 0
                raise RuntimeError("interrupted")

        assert os.environ["OPENAI_BASE_URL"] == "http://127.0.0.1:8088/v1"
        assert not settings_path.exists()

    assert os.environ["OPENAI_BASE_URL"] == "http://127.0.0.1:8080/v1"


def settings(tmp_path: Path) -> live.Settings:
    return live.Settings(
        workspace=tmp_path,
        command="qwen",
        sandbox=False,
        run_timeout=60,
        agent_timeout=30,
        planning_timeout=30,
        pause=0,
        api_port=8080,
        soak_final_ai_every=8,
        soak_transient_api_every=2,
        soak_timeout_every=6,
        soak_yaml_every=7,
        soak_sandbox_every=7,
        soak_multi_project_every=0,
        multi_project_count=2,
    )


def _fake_qwen_command(tmp_path: Path) -> str:
    fake = tmp_path / "fake_qwen.py"
    fake.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "prompt = sys.stdin.buffer.read().decode('utf-8')\n"
        "resume = args[args.index('--resume') + 1] if '--resume' in args else ''\n"
        "session = resume or f'fake-session-{os.getpid()}'\n"
        "if 'Reply with exactly AGENT_PING_OK' in prompt:\n"
        "    answer = 'AGENT_PING_OK'\n"
        "elif '[RUNNER_IMMUTABLE_PLAN_PROTOCOL]' in prompt:\n"
        "    answer = json.dumps({'tasks':[{'title':'Create health probe','description':'Create health.txt exactly as required','deliverable':'health.txt','acceptance_criteria':['health.txt has exact requested text']}]})\n"
        "elif '[RUNNER_IMMUTABLE_REVIEW_PROTOCOL]' in prompt:\n"
        "    if 'REVIEW_STAGE_PROBE_OK' in prompt:\n"
        "        assert Path('REVIEW_STAGE_PROBE_OK').read_text(encoding='utf-8').strip() == 'REVIEW_STAGE_PROBE_OK'\n"
        "    answer = json.dumps({'completed':True,'reason':'checked','missing_items':[]})\n"
        "elif '[RUNNER_IMMUTABLE_VALIDATION_PROTOCOL]' in prompt:\n"
        "    answer = json.dumps({'passed':True,'reason':'checked','missing_items':[],'checks_run':['fake deterministic check'],'suggested_checks':[]})\n"
        "else:\n"
        "    Path.cwd().joinpath('health.txt').write_text(" + repr(live.EXPECTED) + ", encoding='utf-8')\n"
        "    answer = 'completed current task'\n"
        "print(json.dumps([{'type':'system','subtype':'session_start','session_id':session},{'type':'result','subtype':'success','session_id':session,'result':answer}]))\n",
        encoding="utf-8",
    )
    return f'"{sys.executable}" "{fake}"'


def test_live_review_probe_fixture_enforces_atomic_backend_model_pair(
    tmp_path: Path,
):
    workflow = tmp_path / "workflow.yaml"
    with pytest.raises(ValueError, match="atomic pair"):
        live._write_live_review_probe_workflow(
            workflow,
            backend="opencode",
        )

    live._write_live_review_probe_workflow(
        workflow,
        backend="opencode",
        model="provider/model",
    )
    loaded = load_workflow(workflow)
    assert loaded[0]["backend"] == "opencode"
    assert loaded[0]["model"] == "provider/model"


def test_live_review_stage_assertion_fails_closed_on_nonterminal_result():
    with pytest.raises(RuntimeError, match="expected PASS -> done"):
        live._assert_live_review_stage_result(
            {
                "status": "pass",
                "kind": "review",
                "next": "execute",
                "route": "fail",
            },
            "test-backend",
        )


@pytest.mark.parametrize(
    ("backend", "model", "message"),
    [
        ("wrong-backend", "expected-model", "backend override mismatch"),
        ("expected-backend", "wrong-model", "model override mismatch"),
    ],
)
def test_live_stage_backend_model_event_assertion_fails_closed_on_mismatch(
    tmp_path: Path,
    backend: str,
    model: str,
    message: str,
):
    root = tmp_path / "project"
    work = root / ".ai-task-runner" / "stage-tests" / "case"
    work.mkdir(parents=True)
    (work / "log.txt").write_text(
        json.dumps(
            {
                "type": "model.prompt",
                "backend": backend,
                "model": model,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    stage = {"work_dir": str(work.resolve())}

    with pytest.raises(RuntimeError, match=message):
        live._assert_live_stage_backend_model_events(
            root,
            stage,
            "expected-backend",
            "expected-model",
        )


def _install_fake_opencode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = tmp_path / "fake_opencode.py"
    script.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'models':\n"
        "    print('provider/model-oc')\n"
        "else:\n"
        "    sys.stdin.read()\n"
        "    answer = json.dumps({'completed': True, 'reason': 'checked', 'missing_items': []})\n"
        "    print(json.dumps({'type':'text','sessionID':'oc-session','part':{'text':answer}}))\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if os.name == "nt":
        executable = bin_dir / "opencode.cmd"
        executable.write_text(
            f'@"{sys.executable}" "{script}" %*\r\n',
            encoding="utf-8",
        )
    else:
        executable = bin_dir / "opencode"
        executable.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n',
            encoding="utf-8",
        )
        executable.chmod(0o755)
    monkeypatch.setenv(
        "PATH",
        str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
    )
    return executable


def test_live_alternate_backend_selection_is_registry_driven(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import runner.agent
    import runner.plugins.registry as plugin_registry

    calls = []
    monkeypatch.setattr(plugin_registry, "discover_plugins", lambda: calls.append("discover"))
    monkeypatch.setattr(runner.agent, "backend_names", lambda: ("qwen", "custom-a", "custom-b"))
    monkeypatch.setattr(
        runner.agent,
        "default_command",
        lambda backend: "missing-custom-a" if backend == "custom-a" else sys.executable,
    )
    monkeypatch.setattr(
        runner.agent,
        "available_models",
        lambda backend, root: ["custom-b/model-1"] if backend == "custom-b" else [],
    )

    assert live._select_live_alternate_backend(tmp_path, "qwen") == (
        "custom-b",
        "custom-b/model-1",
    )
    assert calls == ["discover"]


def test_live_alternate_backend_selection_has_no_provider_specific_branch():
    source = Path(live.__file__).read_text(encoding="utf-8")
    helper = source[
        source.index("def _select_live_alternate_backend("):
        source.index("def stage_probe_live_preflight(")
    ]
    assert '"opencode"' not in helper
    assert '"qwen"' not in helper
    assert "backend_names()" in helper
    assert "available_models(backend, root)" in helper


def test_stage_probe_live_preflight_runs_agent_ping_and_review_with_fake_qwen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import runner.agent

    config = replace(settings(tmp_path), command=_fake_qwen_command(tmp_path))
    monkeypatch.setattr(live, "_discover_openai_model", lambda _port: "model-probe")
    monkeypatch.setattr(runner.agent, "default_command", lambda backend: "missing-opencode")
    monkeypatch.setattr(live.shutil, "which", lambda command: None)

    result = live.stage_probe_live_preflight(config)

    assert result == {
        "agent_ping": True,
        "real_stage_status": "pass",
        "real_stage_next": "done",
        "stage_backend": "qwen",
        "stage_model": "model-probe",
        "alternate_stage": {
            "available": False,
            "tested": False,
            "reason": "no_runnable_backend",
        },
    }


def test_stage_probe_live_preflight_reports_no_runnable_alternate_without_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import runner.agent

    config = replace(settings(tmp_path), command=_fake_qwen_command(tmp_path))
    monkeypatch.setattr(live, "_discover_openai_model", lambda _port: "model-probe")
    monkeypatch.setattr(runner.agent, "default_command", lambda backend: "opencode-test")
    monkeypatch.setattr(runner.agent, "available_models", lambda backend, root: [])
    monkeypatch.setattr(live.shutil, "which", lambda command: "/fake/opencode")

    result = live.stage_probe_live_preflight(config)

    assert result["alternate_stage"] == {
        "available": False,
        "tested": False,
        "reason": "no_runnable_backend",
    }


def test_stage_probe_live_preflight_executes_stage_override_with_registry_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import runner.agent

    _install_fake_opencode(tmp_path, monkeypatch)
    config = replace(settings(tmp_path), command=_fake_qwen_command(tmp_path))
    monkeypatch.setattr(live, "_discover_openai_model", lambda _port: "model-probe")

    result = live.stage_probe_live_preflight(config)

    assert result["alternate_stage"] == {
        "available": True,
        "tested": True,
        "backend": "opencode",
        "status": "pass",
        "model": "provider/model-oc",
    }


def test_script_command_uses_canonical_yaml_entry(tmp_path: Path):
    script = tmp_path / "tasks.yaml"
    command = live.runner_command(settings(tmp_path), tmp_path, script=script, resume=True)

    assert command[command.index("--script") + 1] == str(script)
    assert "--goal-file" not in command
    assert "--validator" not in command
    assert "--resume" in command
    assert "--no-ui-project-register" in command


def _option(command: list[str], name: str) -> str:
    return command[command.index(name) + 1]


def test_runner_command_inputs_select_builtin_validation_workflows(tmp_path: Path):
    project = tmp_path / "project"
    config = replace(settings(tmp_path), agent_timeout=30.0, planning_timeout=40.0)

    file_only = live.runner_command(config, project)
    assert _option(file_only, "--validator") == str(project / "validation.py")
    assert "--ai-validator-prompt" not in file_only
    assert "--validator-prompt" not in file_only
    assert "--workflow" not in file_only

    mixed = live.runner_command(config, project, final_ai=True)
    assert _option(mixed, "--validator") == str(project / "validation.py")
    assert _option(mixed, "--ai-validator-prompt") == live.case_prompt(
        live.FINAL_AI_PROMPT, "project-final-ai"
    )
    assert "--validator-prompt" not in mixed
    assert "--workflow" not in mixed

    ai_only = live.runner_command(config, project, final_ai=True, ai_only=True)
    assert _option(ai_only, "--validator") == "ai"
    assert _option(ai_only, "--validator-prompt") == live.case_prompt(
        live.FINAL_AI_PROMPT, "project-final-ai"
    )
    assert "--ai-validator-prompt" not in ai_only
    assert "--workflow" not in ai_only
    assert _option(file_only, "--agent-timeout") == "30"
    assert _option(file_only, "--planning-timeout") == "40"


def test_runner_command_uses_shared_retry_flags_only(tmp_path: Path):
    command = live.runner_command(settings(tmp_path), tmp_path)
    assert "--retry-delay" in command
    assert "--retry-max-delay" in command
    for removed in ("--execution-mode", "--retry-wait", "--retry-max-wait", "--max-attempts", "--max-cycles"):
        assert removed not in command


def test_live_runner_commands_disable_ui_project_registration(tmp_path: Path):
    project = tmp_path / "project"
    script = tmp_path / "tasks.yaml"
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "stages:\n"
        "  work:\n"
        "    type: base\n"
        "    profile: generic\n"
        "flow: [work]\n",
        encoding="utf-8",
    )
    config = replace(settings(tmp_path), sandbox=True)

    commands = [
        live.runner_command(config, project),
        live.runner_command(config, project, final_ai=True),
        live.runner_command(config, project, final_ai=True, ai_only=True),
        live.runner_command(config, project, timeout_probe=True),
        live.runner_command(config, project, script=script),
        live.runner_command(config, project, workflow=workflow),
        live.runner_command(config, project, resume=True),
        live.runner_command(config, project, sandbox=False),
    ]

    assert all("--no-ui-project-register" in command for command in commands)


def test_live_builtin_final_ai_contract_matches_bundled_workflows():
    assert live.builtin_final_ai_contract("ai") == (3, 2, True)
    assert live.builtin_final_ai_contract("mixed") == (3, 2, True)


def test_live_builtin_review_error_policy_contract_matches_bundled_workflows():
    assert live.builtin_review_error_policy_contract() == {
        "file": 2,
        "ai": 2,
        "mixed": 2,
    }


def test_live_builtin_review_max_failures_contract_matches_bundled_workflows():
    assert live.builtin_review_max_failures_contract() == {
        "file": 3,
        "ai": 3,
        "mixed": 3,
    }


def test_live_builtin_review_error_policy_contract_rejects_missing_policy(
    monkeypatch: pytest.MonkeyPatch,
):
    from runner.workflow.stages import PlanStage

    monkeypatch.setattr(
        PlanStage,
        "_plan_child_stages",
        staticmethod(lambda _tasks: [{"name": "review", "type": "base", "profile": "review"}]),
    )
    with pytest.raises(RuntimeError, match="dynamic Plan Review error_policy mismatch"):
        live.builtin_review_error_policy_contract()


def test_live_builtin_readonly_safety_contract_matches_bundled_workflows():
    assert live.builtin_readonly_safety_contract() == {
        "file": {"planning": "observe", "dynamic_review": "observe"},
        "ai": {
            "planning": "observe",
            "validate_ai": "observe",
            "dynamic_review": "observe",
        },
        "mixed": {
            "planning": "observe",
            "validate_ai": "restore",
            "dynamic_review": "observe",
        },
    }


def test_live_builtin_readonly_safety_contract_rejects_missing_observe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    bad = tmp_path / "file.yaml"
    bad.write_text(
        """
stages:
  planning:
    type: plan
    status: Plan
flow: [planning]
""",
        encoding="utf-8",
    )
    workflows = dict(live.WORKFLOWS)
    workflows["file"] = bad
    monkeypatch.setattr(live, "WORKFLOWS", workflows)

    with pytest.raises(RuntimeError, match="workflow/file planning readonly_safety mismatch"):
        live.builtin_readonly_safety_contract()


def test_builtin_workflow_probe_rejects_reused_final_ai_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        project = Path(command[command.index("--project-root") + 1])
        assert Path(command[command.index("--workflow") + 1]) == live.WORKFLOWS["ai"]
        work = project / ".ai-task-runner"
        history = work / "debug" / "history"
        history.mkdir(parents=True)
        (work / "state.json").write_text(
            json.dumps(
                {
                    "completed": True,
                    "stage": "completed",
                    "tasks": [{"id": "planning__g1__task-001", "title": "one", "status": "completed"}],
                    "expanded_workflow": [
                        {"name": "planning", "type": "plan"},
                        {"name": "planning__g1__task_001_execute", "type": "base", "profile": "execute"},
                        {"name": "planning__g1__task_001_review", "type": "base", "profile": "review"},
                        {"name": "validate_ai", "type": "ai_validator"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        events = [
            {"type": "runner.stage", "action": "start", "stage": "planning"},
            {
                "type": "model.prompt",
                "call_id": "planning-1",
                "session": "planner",
                "session_mode": "fresh",
            },
            {"type": "runner.stage", "action": "start", "stage": "planning__g1__task_001_execute"},
            {"type": "runner.stage", "action": "start", "stage": "planning__g1__task_001_review"},
            {"type": "runner.stage", "action": "start", "stage": "validate_ai"},
            {"type": "model.result", "session": "validator-a"},
            {"type": "model.result", "session": "validator-b"},
        ]
        (work / "log.txt").write_text(
            "".join(json.dumps(event) + "\n" for event in events),
            encoding="utf-8",
        )
        (history / "planning-1-prompt.txt").write_text(
            "Plan the current goal.\n",
            encoding="utf-8",
        )
        (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
        (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
        (project / "health.txt").write_text(live.EXPECTED, encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)

    with pytest.raises(RuntimeError, match="expected 3, got 2"):
        live.builtin_workflow_probe(settings(tmp_path), tmp_path, "ai")


def test_runner_timeout_arguments_must_be_whole_seconds():
    assert live.whole_seconds_arg(12.0) == "12"
    with pytest.raises(ValueError, match="whole seconds"):
        live.whole_seconds_arg(12.5)


def test_example_smoke_project_is_opt_in(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "argv", ["qwen_live_reliability.py"])
    assert live.arguments().example_smoke_project is None
    assert live.arguments().example_smoke_workflow is None

    monkeypatch.setattr(
        sys,
        "argv",
        ["qwen_live_reliability.py", "--example-smoke-project"],
    )
    assert live.arguments().example_smoke_project == live.DEFAULT_EXAMPLE_SMOKE_PROJECT


def test_live_soak_presets_use_current_workflow_asset_paths():
    for name in ("qwen_live_reliability_0_5h.bat", "qwen_live_reliability_24h.bat"):
        text = (live.ROOT / "tool" / name).read_text(encoding="utf-8")
        assert "runner\\assets\\workflows\\file.yaml" in text
        assert "runner\\assets\\workflows\\mixed.yaml" in text
        assert "runner\\assets\\workflows\\ralphy_ai_validate.yaml" in text
        assert "--soak-multi-project-every " in text
        assert "--multi-project-count 2" in text
        assert "runner\\workflows\\" not in text


def test_live_reliability_defaults_cover_long_http_and_disconnect_windows(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["qwen_live_reliability.py"])
    args = live.arguments()
    assert args.long_http_outage_seconds == live.API_RECOVERY_LONG_HTTP_OUTAGE_SECONDS
    assert args.long_api_outage_seconds == 180
    assert args.single_process_yaml_items == 0
    assert args.soak_multi_project_every == 0
    assert args.multi_project_count == 2


def test_live_source_revision_records_head_and_tracked_dirty_state(monkeypatch):
    calls = []

    monkeypatch.setattr(live.shutil, "which", lambda command: "/usr/bin/git")

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[-2:] == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(command, 0, stdout="a" * 40 + "\n")
        return subprocess.CompletedProcess(command, 0, stdout=" M runner/api.py\n")

    monkeypatch.setattr(live.subprocess, "run", fake_run)

    revision, dirty = live.source_revision(Path("/repo"))

    assert revision == "a" * 40
    assert dirty is True
    assert calls[0][-2:] == ["rev-parse", "HEAD"]
    assert calls[1][-2:] == ["--porcelain", "--untracked-files=no"]


def test_live_probe_prompts_vary_from_the_first_line(tmp_path: Path):
    first = live.create_project(tmp_path, "case-001")
    second = live.create_project(tmp_path, "case-002")
    first_prompt = (first / "prompt.md").read_text(encoding="utf-8")
    second_prompt = (second / "prompt.md").read_text(encoding="utf-8")
    assert first_prompt != second_prompt
    assert first_prompt.splitlines()[0] == "Reliability case case-001. Follow only this case."
    assert second_prompt.splitlines()[0] == "Reliability case case-002. Follow only this case."


def test_example_smoke_matrix_builds_cross_product(tmp_path: Path):
    args = type("Args", (), {})()
    args.example_smoke_project = None
    args.example_smoke_workflow = None
    args.example_smoke_matrix_project = [tmp_path / "a", tmp_path / "b"]
    args.example_smoke_matrix_workflow = [tmp_path / "file.yaml", tmp_path / "mixed.yaml"]

    cases = live.example_smoke_cases(args)

    assert [(case.source, case.workflow) for case in cases] == [
        (tmp_path / "a", tmp_path / "file.yaml"),
        (tmp_path / "a", tmp_path / "mixed.yaml"),
        (tmp_path / "b", tmp_path / "file.yaml"),
        (tmp_path / "b", tmp_path / "mixed.yaml"),
    ]
    assert [case.name for case in cases] == [
        "example-smoke-a-file",
        "example-smoke-a-mixed",
        "example-smoke-b-file",
        "example-smoke-b-mixed",
    ]


def test_example_smoke_case_validation_requires_project_contract(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    cases = [live.ExampleSmokeCase(project, None, "bad")]

    with pytest.raises(SystemExit, match="prompt.md and validation.py"):
        live.validate_example_smoke_cases(cases)


def test_example_smoke_case_validation_rejects_missing_workflow(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "prompt.md").write_text("build\n", encoding="utf-8")
    (project / "validation.py").write_text("validate\n", encoding="utf-8")
    cases = [live.ExampleSmokeCase(project, tmp_path / "missing.yaml", "bad")]

    with pytest.raises(SystemExit, match="workflow must be an existing YAML file"):
        live.validate_example_smoke_cases(cases)


def test_transient_proxy_can_simulate_429_and_503_statuses():
    with live.transient_proxy(1) as control:
        control.fail = True
        for status in (429, 503):
            control.status_code = status
            connection = http.client.HTTPConnection("127.0.0.1", control.port, timeout=2)
            connection.request("POST", "/v1/chat/completions", body=b"{}")
            response = connection.getresponse()
            body = response.read().decode("utf-8")
            connection.close()
            assert response.status == status
            assert f"HTTP {status}" in body
        assert control.failures == 2


def test_transient_proxy_can_simulate_real_disconnect_and_recovery():
    class UpstreamHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    try:
        with live.transient_proxy(int(upstream.server_address[1])) as control:
            control.disconnect = True
            connection = http.client.HTTPConnection("127.0.0.1", control.port, timeout=2)
            with pytest.raises((http.client.RemoteDisconnected, ConnectionResetError)):
                connection.request("POST", "/v1/chat/completions", body=b"{}")
                connection.getresponse()
            connection.close()
            assert control.failures >= 1

            control.disconnect = False
            connection = http.client.HTTPConnection("127.0.0.1", control.port, timeout=2)
            connection.request("POST", "/v1/chat/completions", body=b"{}")
            response = connection.getresponse()
            assert response.status == 200
            response.read()
            connection.close()
            assert control.successes >= 1
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=2)


def test_dense_coverage_requires_every_mixed_probe_and_transient_http_class():
    complete = live.SoakResult(
        completed=1,
        mixed_validations=1,
        transient_recoveries=3,
        transient_status_counts={429: 1, 502: 1, 503: 1},
        timeout_probes=1,
        yaml_runs=1,
        sandbox_runs=1,
        multi_project_runs=1,
        elapsed_seconds=1800,
    )
    live.require_dense_coverage(complete)
    live.require_dense_coverage(replace(complete, sandbox_runs=0), require_sandbox=False)

    with pytest.raises(RuntimeError, match="sandbox"):
        live.require_dense_coverage(
            live.SoakResult(
                completed=1,
                mixed_validations=1,
                transient_recoveries=3,
                transient_status_counts={429: 1, 502: 1, 503: 1},
                timeout_probes=1,
                yaml_runs=1,
                multi_project_runs=1,
                elapsed_seconds=1800,
            )
        )

    with pytest.raises(RuntimeError, match="transient API HTTP 503"):
        live.require_dense_coverage(
            live.SoakResult(
                completed=1,
                mixed_validations=1,
                transient_recoveries=2,
                transient_status_counts={429: 1, 502: 1},
                timeout_probes=1,
                yaml_runs=1,
                sandbox_runs=1,
                multi_project_runs=1,
                elapsed_seconds=1800,
            )
        )


def test_qwen_sandbox_preflight_rejects_unreachable_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    config = replace(settings(tmp_path), soak_sandbox_every=7)
    monkeypatch.setattr(live.shutil, "which", lambda command: "docker")

    def fake_run(*args, **kwargs):
        return live.subprocess.CompletedProcess(
            args[0],
            1,
            stdout="failed to connect to the docker API at npipe",
        )

    monkeypatch.setattr(live.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Qwen sandbox unavailable"):
        live.qwen_sandbox_preflight(config, hours=1)


def test_qwen_sandbox_preflight_skips_when_sandbox_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    config = replace(settings(tmp_path), sandbox=False, soak_sandbox_every=0)

    def fail_which(command: str):
        raise AssertionError("docker should not be checked")

    monkeypatch.setattr(live.shutil, "which", fail_which)

    live.qwen_sandbox_preflight(config)


def test_qwen_sandbox_preflight_skips_periodic_soak_when_hours_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    config = replace(settings(tmp_path), sandbox=False, soak_sandbox_every=7)

    def fail_which(command: str):
        raise AssertionError("docker should not be checked for zero-hour soak")

    monkeypatch.setattr(live.shutil, "which", fail_which)

    live.qwen_sandbox_preflight(config, hours=0)


def test_assert_completed_supports_yaml_child_work_dir(tmp_path: Path):
    work = tmp_path / ".ai-task-runner" / "script" / "001"
    (work / "debug").mkdir(parents=True)
    (work / "state.json").write_text(
        '{"completed": true, "stage": "completed"}', encoding="utf-8"
    )
    (work / "log.txt").write_text("{}\n", encoding="utf-8")
    (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
    (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
    (tmp_path / "health.txt").write_text(live.EXPECTED, encoding="utf-8")

    live.assert_completed(tmp_path, 0, work_dir=".ai-task-runner/script/001")


def test_example_smoke_probe_copies_project_and_runs_regular_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "prompt.md").write_text("build\n", encoding="utf-8")
    (source / "validation.py").write_text("validate\n", encoding="utf-8")
    (source / ".ai-task-runner").mkdir()
    (source / ".ai-task-runner" / "state.json").write_text("old", encoding="utf-8")
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "x.pyc").write_text("old", encoding="utf-8")
    captured = {}

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        captured["command"] = command
        captured["timeout"] = timeout
        project = Path(command[command.index("--project-root") + 1])
        assert not (project / ".ai-task-runner").exists()
        assert not (project / "__pycache__").exists()
        work = project / ".ai-task-runner"
        (work / "debug").mkdir(parents=True)
        (work / "state.json").write_text(
            '{"completed": true, "stage": "completed"}', encoding="utf-8"
        )
        (work / "log.txt").write_text("{}\n", encoding="utf-8")
        (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
        (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)

    project = live.example_smoke_probe(settings(tmp_path), tmp_path, source)

    assert project == tmp_path / "example-smoke-probe"
    assert (project / "prompt.md").is_file()
    assert (project / "validation.py").is_file()
    assert not (project / "__pycache__").exists()
    command = captured["command"]
    assert command[command.index("--goal-file") + 1] == str(project / "prompt.md")
    assert command[command.index("--validator") + 1] == str(project / "validation.py")
    assert "--script" not in command
    assert "--workflow" not in command
    assert "--ai-validator-prompt" not in command


def test_example_smoke_probe_can_run_custom_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "prompt.md").write_text("build\n", encoding="utf-8")
    (source / "validation.py").write_text("validate\n", encoding="utf-8")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "stages:\n"
        "  validate_file:\n"
        "    type: command\n"
        "    command: check\n"
        "flow: [validate_file]\n",
        encoding="utf-8",
    )
    captured = {}

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        captured["command"] = command
        project = Path(command[command.index("--project-root") + 1])
        work = project / ".ai-task-runner"
        (work / "debug").mkdir(parents=True)
        (work / "state.json").write_text(
            '{"completed": true, "stage": "completed"}', encoding="utf-8"
        )
        (work / "log.txt").write_text("{}\n", encoding="utf-8")
        (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
        (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)

    live.example_smoke_probe(settings(tmp_path), tmp_path, source, workflow)

    command = captured["command"]
    assert command[command.index("--workflow") + 1] == str(workflow)
    assert command[command.index("--validator") + 1] == str(
        tmp_path / "example-smoke-probe" / "validation.py"
    )
    assert "--script" not in command


def test_example_smoke_probe_uses_ai_validator_for_ai_only_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "prompt.md").write_text("build\n", encoding="utf-8")
    (source / "validation.py").write_text("validate\n", encoding="utf-8")
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "stages:\n"
        "  execute:\n"
        "    type: base\n"
        "    profile: execute\n"
        "  validate_ai:\n"
        "    type: ai_validator\n"
        "    validator: ai\n"
        "flow: [execute, validate_ai]\n",
        encoding="utf-8",
    )
    captured = {}

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        captured["command"] = command
        project = Path(command[command.index("--project-root") + 1])
        work = project / ".ai-task-runner"
        (work / "debug").mkdir(parents=True)
        (work / "state.json").write_text(
            '{"completed": true, "stage": "completed"}', encoding="utf-8"
        )
        (work / "log.txt").write_text("{}\n", encoding="utf-8")
        (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
        (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)

    live.example_smoke_probe(settings(tmp_path), tmp_path, source, workflow)

    command = captured["command"]
    assert command[command.index("--workflow") + 1] == str(workflow)
    assert command[command.index("--validator") + 1] == "ai"
    assert "--script" not in command


def test_example_smoke_probe_uses_case_name_for_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "prompt.md").write_text("build\n", encoding="utf-8")
    (source / "validation.py").write_text("validate\n", encoding="utf-8")

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        project = Path(command[command.index("--project-root") + 1])
        work = project / ".ai-task-runner"
        (work / "debug").mkdir(parents=True)
        (work / "state.json").write_text(
            '{"completed": true, "stage": "completed"}', encoding="utf-8"
        )
        (work / "log.txt").write_text("{}\n", encoding="utf-8")
        (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
        (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)

    project = live.example_smoke_probe(settings(tmp_path), tmp_path, source, name="case-a")

    assert project == tmp_path / "case-a"


@pytest.mark.parametrize(("flags", "expected"), [
    ([], (30, 600, 600, 0)),
    (["--high-density"], (5, 180, 180, 7)),
    (["--high-density", "--pause", "30", "--agent-timeout", "600",
      "--planning-timeout", "600", "--soak-sandbox-every", "0"], (30, 600, 600, 0)),
])
def test_soak_defaults_preserve_explicit_local_options(monkeypatch, flags, expected):
    monkeypatch.setattr(sys, "argv", ["qwen_live_reliability.py", *flags])
    args = live.arguments()
    assert (args.pause, args.agent_timeout, args.planning_timeout, args.soak_sandbox_every) == expected
    if args.high_density:
        assert args.soak_transient_api_every == 2
        assert args.soak_timeout_every > 0
        assert args.soak_yaml_every > 0
        assert args.soak_multi_project_every > 0


def test_high_density_defaults_cover_all_transient_http_classes_by_run_six():
    source = (ROOT / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert "args.soak_transient_api_every = 2" in source
    assert [
        live._soak_transient_status_code(run_number, 2)
        for run_number in (2, 4, 6)
    ] == list(live.API_RECOVERY_STATUS_CODES)


@pytest.mark.parametrize(
    ("name", "hours", "yaml_items"),
    [
        ("qwen_live_reliability_0_5h.bat", "0.5", "4"),
        ("qwen_live_reliability_24h.bat", "24", "8"),
    ],
)
def test_live_reliability_bat_files_run_matrix_smoke(name: str, hours: str, yaml_items: str):
    text = (ROOT / "tool" / name).read_text(encoding="utf-8")
    assert f"--hours {hours}" in text
    assert "--high-density --require-transient" in text
    assert f"--single-process-yaml-items {yaml_items}" in text
    assert ("--regression-preflight" in text) == (hours == "24")
    assert "--example-smoke-matrix-project" in text
    assert "runner\\assets\\workflows\\file.yaml" in text
    assert "runner\\assets\\workflows\\mixed.yaml" in text
    assert "runner\\assets\\workflows\\ralphy_ai_validate.yaml" in text


def test_live_reliability_24h_uses_denser_multi_project_soak_than_short_gate():
    short = (ROOT / "tool" / "qwen_live_reliability_0_5h.bat").read_text(
        encoding="utf-8"
    )
    long = (ROOT / "tool" / "qwen_live_reliability_24h.bat").read_text(
        encoding="utf-8"
    )

    assert "--soak-multi-project-every 4 --multi-project-count 2" in short
    assert "--soak-multi-project-every 2 --multi-project-count 2" in long
    assert "multi-Project + concurrent Task + worktree + FIFO merge + conflict recovery" in long


def _write_prompt_audit_fixture(tmp_path: Path, events: list[dict], prompts: dict[str, str]) -> Path:
    work = tmp_path / ".ai-task-runner"
    history = work / "debug" / "history"
    history.mkdir(parents=True)
    (work / "log.txt").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )
    for call_id, prompt in prompts.items():
        (history / f"{call_id}-prompt.txt").write_text(prompt, encoding="utf-8")
    return tmp_path


def test_prompt_records_correlate_stage_and_history(tmp_path: Path):
    project = _write_prompt_audit_fixture(
        tmp_path,
        [
            {"type": "runner.stage", "action": "start", "stage": "execute"},
            {"type": "model.prompt", "call_id": "c1", "session": "s1", "session_mode": "resume"},
            {"type": "runner.stage", "action": "finish", "stage": "execute", "result": "pass"},
        ],
        {"c1": "RUNNER_SHARED_STAGE_CONTROL\nmode: retry\nprevious_error: x\n"},
    )

    records = live.prompt_records(project)

    assert len(records) == 1
    assert records[0].stage == "execute"
    assert records[0].session == "s1"
    assert records[0].text.startswith("RUNNER_SHARED_STAGE_CONTROL")


def test_prompt_contract_rejects_static_context_on_same_session_retry(tmp_path: Path):
    project = _write_prompt_audit_fixture(
        tmp_path,
        [
            {"type": "runner.stage", "action": "start", "stage": "execute"},
            {"type": "model.prompt", "call_id": "c1", "session": "s1", "session_mode": "resume"},
        ],
        {
            "c1": (
                "RUNNER_SHARED_STAGE_CONTROL\nmode: retry\n"
                "previous_error: x\n"
                "Goal (context/global constraints only): repeated\n"
            )
        },
    )

    with pytest.raises(RuntimeError, match="resent static stage context"):
        live.assert_prompt_transport_contract(project)


def test_prompt_contract_requires_stage_instructions_on_fresh_retry(tmp_path: Path):
    project = _write_prompt_audit_fixture(
        tmp_path,
        [
            {"type": "runner.stage", "action": "start", "stage": "execute"},
            {"type": "model.prompt", "call_id": "c1", "session": "", "session_mode": "new"},
        ],
        {"c1": "RUNNER_SHARED_STAGE_CONTROL\nmode: recover\n"},
    )

    with pytest.raises(RuntimeError, match="omitted stage instructions"):
        live.assert_prompt_transport_contract(project)


@pytest.mark.parametrize(
    ("workflow", "validators"),
    [
        ("file", ["validate_file"]),
        ("ai", ["validate_ai"]),
        ("mixed", ["validate_file", "validate_ai"]),
    ],
)
def test_builtin_topology_contract(tmp_path: Path, workflow: str, validators: list[str]):
    execute = "planning__g1__task_001_execute"
    review = "planning__g1__task_001_review"
    stages = ["planning", execute, review, *validators]
    project = tmp_path
    work = project / ".ai-task-runner"
    work.mkdir()
    events = [
        event
        for stage in stages
        for event in (
            {"type": "runner.stage", "action": "start", "stage": stage},
            {"type": "runner.stage", "action": "finish", "stage": stage, "result": "pass"},
        )
    ]
    (work / "log.txt").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )
    (work / "state.json").write_text(
        json.dumps({
            "tasks": [{"title": "one", "status": "completed"}],
            "expanded_workflow": [
                {"name": "planning", "type": "plan"},
                {"name": execute, "type": "base", "profile": "execute"},
                {"name": review, "type": "base", "profile": "review"},
                *[{"name": name, "type": "command"} for name in validators],
            ],
        }),
        encoding="utf-8",
    )

    live.assert_builtin_topology(project, workflow)


def test_builtin_topology_contract_accepts_multiple_planned_todos(tmp_path: Path):
    project = tmp_path
    work = project / ".ai-task-runner"
    work.mkdir()
    dynamic = [
        name
        for index in range(1, 4)
        for name in (
            f"planning__g1__task_{index:03d}_execute",
            f"planning__g1__task_{index:03d}_review",
        )
    ]
    stages = ["planning", *dynamic, "validate_file", "validate_ai"]
    events = [
        event
        for stage in stages
        for event in (
            {"type": "runner.stage", "action": "start", "stage": stage},
            {"type": "runner.stage", "action": "finish", "stage": stage, "result": "pass"},
        )
    ]
    (work / "log.txt").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )
    (work / "state.json").write_text(
        json.dumps({
            "tasks": [
                {"title": "one", "status": "completed"},
                {"title": "two", "status": "completed"},
                {"title": "three", "status": "completed"},
            ],
            "expanded_workflow": [
                {"name": "planning", "type": "plan"},
                *[
                    {"name": name, "type": "base", "profile": "review" if name.endswith("_review") else "execute"}
                    for name in dynamic
                ],
                {"name": "validate_file", "type": "command"},
                {"name": "validate_ai", "type": "ai_validator"},
            ],
        }),
        encoding="utf-8",
    )

    live.assert_builtin_topology(project, "mixed")


def test_builtin_topology_contract_rejects_uncovered_durable_todos(tmp_path: Path):
    project = tmp_path
    work = project / ".ai-task-runner"
    work.mkdir()
    stages = ["planning", "execute", "review", "validate_file", "validate_ai"]
    events = [
        event
        for stage in stages
        for event in (
            {"type": "runner.stage", "action": "start", "stage": stage},
            {"type": "runner.stage", "action": "finish", "stage": stage, "result": "pass"},
        )
    ]
    (work / "log.txt").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )
    (work / "state.json").write_text(
        json.dumps(
            {
                "tasks": [
                    {"title": "one", "status": "completed"},
                    {"title": "two", "status": "completed"},
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="durable_tasks=2"):
        live.assert_builtin_topology(project, "mixed")

@pytest.mark.parametrize("content", ["READY\nREVIEW_REQUIRED", "READY\nREVIEW_REQUIRED\n"])
def test_review_failure_routing_validator_accepts_two_logical_lines_with_optional_final_newline(
    tmp_path: Path,
    content: str,
):
    validator = tmp_path / "validation.py"
    validator.write_text(live.REVIEW_ROUTING_VALIDATOR, encoding="utf-8")
    (tmp_path / "review.txt").write_text(content, encoding="utf-8")
    state = tmp_path / "state.json"
    state.write_text("{}", encoding="utf-8")

    result = __import__("subprocess").run(
        [sys.executable, str(validator), "--project-root", str(tmp_path), "--state-file", str(state)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "VALIDATION_PASSED" in result.stdout


def test_review_failure_routing_validator_failure_points_only_to_review_file(tmp_path: Path):
    validator = tmp_path / "validation.py"
    validator.write_text(live.REVIEW_ROUTING_VALIDATOR, encoding="utf-8")
    (tmp_path / "review.txt").write_text("READY\n", encoding="utf-8")
    state = tmp_path / "state.json"
    state.write_text("{}", encoding="utf-8")

    result = __import__("subprocess").run(
        [sys.executable, str(validator), "--project-root", str(tmp_path), "--state-file", str(state)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "modify review.txt only" in result.stdout
    assert "validation.py" not in result.stdout


def test_review_failure_routing_probe_contract_does_not_require_exact_eof_bytes():
    assert "A standard final newline is allowed." in live.REVIEW_ROUTING_PROMPT
    assert "Modify review.txt only" in live.REVIEW_ROUTING_PROMPT
    assert "splitlines()" in live.REVIEW_ROUTING_VALIDATOR


def test_review_failure_routing_probe_uses_state_completion_and_semantic_routing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        project = Path(command[command.index("--project-root") + 1])
        workflow = Path(command[command.index("--workflow") + 1])
        assert workflow == project / "workflow.yaml"
        assert workflow.read_text(encoding="utf-8") == live.REVIEW_ROUTING_WORKFLOW
        assert (project / "seed_review.py").read_text(encoding="utf-8") == live.REVIEW_ROUTING_SEED
        assert (project / "review_gate.py").read_text(encoding="utf-8") == live.REVIEW_ROUTING_GATE
        work = project / ".ai-task-runner"
        history = work / "debug" / "history"
        history.mkdir(parents=True)
        (work / "state.json").write_text(
            '{"completed": true, "stage": "completed"}', encoding="utf-8"
        )
        events = [
            {"type": "runner.stage", "action": "start", "stage": "review"},
            {"type": "runner.stage", "action": "finish", "stage": "review", "result": "fail"},
            {"type": "runner.stage", "action": "start", "stage": "execute"},
            {
                "type": "model.prompt",
                "call_id": "execute-2",
                "session": "execute-session",
                "session_mode": "resume",
            },
            {"type": "runner.stage", "action": "finish", "stage": "execute", "result": "pass"},
            {"type": "runner.stage", "action": "start", "stage": "review"},
            {"type": "runner.stage", "action": "finish", "stage": "review", "result": "pass"},
            {"type": "runner.stage", "action": "start", "stage": "validate_file"},
            {"type": "runner.stage", "action": "finish", "stage": "validate_file", "result": "pass"},
        ]
        (work / "log.txt").write_text(
            "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
        )
        (history / "execute-2-prompt.txt").write_text(
            'RUNNER_SHARED_STAGE_CONTROL\nmode: continue\nfeedback:\nreview: REVIEW_REQUIRED is intentionally missing; add REVIEW_REQUIRED to review.txt\n',
            encoding="utf-8",
        )
        (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
        (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
        (project / "review.txt").write_text("READY\nREVIEW_REQUIRED\n", encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)

    live.review_failure_routing_probe(settings(tmp_path), tmp_path)

    # This probe owns review.txt, not the generic health.txt contract.
    assert not (tmp_path / "review-failure-routing-probe" / "health.txt").exists()


def test_review_failure_routing_probe_uses_deterministic_seed_stage():
    assert "deterministically seeds review.txt with only READY" in live.REVIEW_ROUTING_PROMPT
    assert "do not inspect files, do not use" in live.REVIEW_ROUTING_EXECUTION_PROMPT
    assert 'type: command' in live.REVIEW_ROUTING_WORKFLOW
    assert 'command: "{python} seed_review.py"' in live.REVIEW_ROUTING_WORKFLOW
    assert 'routes:' in live.REVIEW_ROUTING_WORKFLOW
    assert 'fail: execute' in live.REVIEW_ROUTING_WORKFLOW
    for removed in ("skip_on_error", "restart_at", "max_attempts", "on_exhausted"):
        assert removed not in live.REVIEW_ROUTING_WORKFLOW
    assert 'READY\\n' in live.REVIEW_ROUTING_SEED
    assert "REVIEW_REQUIRED is intentionally missing" in live.REVIEW_ROUTING_GATE


def test_review_failure_routing_probe_workflow_uses_explicit_fail_edge(tmp_path: Path):
    workflow_path = tmp_path / "workflow.yaml"
    workflow_path.write_text(live.REVIEW_ROUTING_WORKFLOW, encoding="utf-8")
    workflow = load_workflow(workflow_path)

    assert [node["name"] for node in workflow] == [
        "execute", "seed", "review", "validate_file"
    ]
    assert workflow[0]["type"] == "base"
    assert workflow[0]["profile"] == "execute"
    assert workflow[1]["type"] == "command"
    assert workflow[2]["routes"] == {"fail": "execute"}
    assert workflow[3]["routes"] == {"fail": "execute"}
    assert workflow[3]["type"] == "command"
    assert all(
        key not in node
        for node in workflow
        for key in ("restart_at", "max_attempts", "on_exhausted", "recover")
    )
    assert "planning" not in {node["name"] for node in workflow}
    compile(live.REVIEW_ROUTING_SEED, "seed_review.py", "exec")
    compile(live.REVIEW_ROUTING_GATE, "review_gate.py", "exec")


def test_live_main_keeps_dynamic_session_policy_probe_enabled():
    source = (ROOT / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert "dynamic_handoff_session_policy_probe(settings, run_root)" in source
    assert '"dynamic_handoff_session_policy_probe": probe_enabled(' in source


def test_workflow_dryrun_preflight_covers_current_graph_contracts():
    results = live.workflow_dryrun_preflight()
    assert all(item["closed"] is True for item in results)
    assert sum(int(item["paths_total"]) for item in results) >= len(results)

    workflow_names = {
        Path(str(item["workflow"])).name
        for item in results
        if not str(item["workflow"]).startswith("synthetic://")
    }
    for expected in {
        "dynamic_handoff.yaml",
        "01_default_ai.yaml",
        "02_ai_with_review_gate.yaml",
        "03_file_validation.yaml",
        "04_mixed_with_review_gate.yaml",
        "05_review_vote_3_choose_2.yaml",
        "06_custom_task_producer.yaml",
        "11_multi_validators_anywhere.yaml",
    }:
        assert expected in workflow_names

    ralphy = next(
        item for item in results
        if str(item["workflow"]).endswith("ralphy_ai_validate.yaml")
    )
    assert ralphy["features"]["task_producer"] is False
    assert ralphy["features"]["dynamic_producer"] is False

    custom = next(
        item for item in results
        if str(item["workflow"]).endswith("custom_workflow_latest.yaml")
    )
    assert custom["features"]["task_producer"] is True
    assert custom["features"]["dynamic_producer"] is True

    twelve = next(
        item for item in results
        if item["workflow"] == "synthetic://12-stage-composability"
    )
    assert twelve["features"]["stages"] == 12
    assert twelve["features"]["routes"] == 3



def test_loop_detection_contract_preflight_accepts_known_qwen_signal():
    live.loop_detection_contract_preflight()



def test_custom_dynamic_producer_probe_uses_explicit_workflow_and_requires_completed_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    captured = {}

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        captured["command"] = command
        project = Path(command[command.index("--project-root") + 1])
        work = project / ".ai-task-runner"
        (work / "debug").mkdir(parents=True)
        (work / "state.json").write_text(
            json.dumps({
                "completed": True,
                "stage": "completed",
                "tasks": [{"status": "completed"}],
            }),
            encoding="utf-8",
        )
        (work / "log.txt").write_text("{}\n", encoding="utf-8")
        (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
        (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
        (project / "health.txt").write_text(live.EXPECTED, encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)
    live.custom_dynamic_producer_probe(settings(tmp_path), tmp_path)

    command = captured["command"]
    workflow = Path(command[command.index("--workflow") + 1])
    assert workflow.name == "workflow.yaml"
    assert "produces: tasks" in workflow.read_text(encoding="utf-8")
    assert (workflow.parent / "task_producer.py").is_file()


def test_workflow_dryrun_negative_preflight_proves_invalid_and_loop_detection():
    live.workflow_dryrun_negative_preflight()


def test_real_session_expiry_evidence_requires_reset_then_fresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    injected = "00000000-0000-0000-0000-000000000000"
    events = [
        {
            "type": "model.result",
            "session": injected,
            "error": "session_recovery_action=reset_session",
        },
        {
            "type": "model.prompt",
            "session": "",
            "session_mode": "new",
        },
        {
            "type": "model.result",
            "session": "fresh-session",
        },
    ]
    monkeypatch.setattr(live, "runner_events", lambda project: events)

    live._assert_real_session_expiry_evidence(tmp_path, injected)


def test_real_session_expiry_evidence_rejects_missing_fresh_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    injected = "00000000-0000-0000-0000-000000000000"
    monkeypatch.setattr(
        live,
        "runner_events",
        lambda project: [
            {
                "type": "model.result",
                "session": injected,
                "error": "session_recovery_action=reset_session",
            },
            {
                "type": "model.prompt",
                "session": "",
                "session_mode": "new",
            },
        ],
    )

    with pytest.raises(RuntimeError, match="did not continue in a Fresh Session"):
        live._assert_real_session_expiry_evidence(tmp_path, injected)


def test_real_session_expiry_probe_injects_only_primary_durable_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    project = tmp_path / "real-session-expiry-probe"
    work = project / ".ai-task-runner"
    work.mkdir(parents=True)
    workflow = project / "resume-workflow.yaml"
    workflow.write_text("flow: []\n", encoding="utf-8")
    original_state = {
        "run_id": "run",
        "completed": False,
        "ai_session_id": "real-session",
        "stage_sessions": {"role": "role-session"},
        "workflow_position": 2,
    }
    state_path = work / "state.json"
    state_path.write_text(json.dumps(original_state), encoding="utf-8")
    captured = {}

    monkeypatch.setattr(
        live,
        "_create_resume_probe_fixture",
        lambda root, name: (project, workflow),
    )
    monkeypatch.setattr(
        live,
        "_interrupt_resume_checkpoint",
        lambda config, actual_project, actual_workflow: "real-session",
    )
    monkeypatch.setattr(
        live,
        "runner_command",
        lambda config, actual_project, **kwargs: ["resume"],
    )

    def fake_run(command, log, timeout, observe=None):
        injected_state = json.loads(state_path.read_text(encoding="utf-8"))
        captured["state"] = injected_state
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)
    monkeypatch.setattr(live, "assert_completed", lambda project, code: None)
    monkeypatch.setattr(
        live,
        "_assert_real_session_expiry_evidence",
        lambda actual_project, injected: captured.update(
            {"project": actual_project, "injected": injected}
        ),
    )

    live.real_session_expiry_probe(settings(tmp_path), tmp_path)

    assert captured["state"]["ai_session_id"] == "00000000-0000-0000-0000-000000000000"
    assert captured["state"]["stage_sessions"] == {"role": "role-session"}
    assert captured["project"] == project
    assert captured["injected"] == "00000000-0000-0000-0000-000000000000"


def test_real_session_expiry_probe_is_in_full_live_order():
    assert "real-session-expiry" in live.PROBE_ORDER
    assert live.PROBE_ORDER.index("resume") < live.PROBE_ORDER.index("real-session-expiry")
    assert live.PROBE_ORDER.index("real-session-expiry") < live.PROBE_ORDER.index("stop-request-resume")


def test_stop_request_resume_probe_exercises_detached_ui_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def fake_runner_command(config, project, **kwargs):
        return [
            "resume-placeholder" if kwargs.get("resume") else "start-placeholder",
            str(project),
        ]

    class FakeProcess:
        pid = 12345

        def __init__(self, command, **options):
            self.project = Path(command[-1])
            self.work = self.project / ".ai-task-runner"
            self.work.mkdir(parents=True, exist_ok=True)
            self.returncode = None
            (self.work / "state.json").write_text(
                json.dumps({
                    "run_id": "stop-run",
                    "completed": False,
                    "stage": "execute",
                    "current": 1,
                    "cycle": 2,
                    "workflow_position": 3,
                    "ai_session_id": "session-stop",
                }),
                encoding="utf-8",
            )
            (self.work / "runner-process.json").write_text(
                json.dumps({"supervisor_pid": self.pid, "worker_pid": 2}),
                encoding="utf-8",
            )

        def poll(self):
            stop = self.work / "stop.request"
            if self.returncode is None and stop.exists():
                stop.unlink(missing_ok=True)
                (self.work / "runner-process.json").unlink(missing_ok=True)
                self.returncode = 130
            return self.returncode

        def wait(self, timeout=None):
            if self.poll() is None:
                raise subprocess.TimeoutExpired(["fake-runner"], timeout)
            return self.returncode

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        project = Path(command[-1])
        work = project / ".ai-task-runner"
        history = work / "debug" / "history"
        history.mkdir(parents=True, exist_ok=True)
        events = [
            {"type": "runner.stage", "action": "start", "stage": "validate_file"},
            {
                "type": "runner.stage",
                "action": "finish",
                "stage": "validate_file",
                "result": "pass",
            },
        ]
        (work / "state.json").write_text(
            json.dumps({
                "completed": True,
                "stage": "completed",
                "ai_session_id": "session-stop",
            }),
            encoding="utf-8",
        )
        (work / "log.txt").write_text(
            "".join(json.dumps(event) + "\n" for event in events),
            encoding="utf-8",
        )
        (work / "debug" / "last-prompt.txt").write_text(
            "prompt", encoding="utf-8"
        )
        (work / "debug" / "last-result.txt").write_text(
            "result", encoding="utf-8"
        )
        (project / "health.txt").write_text(live.EXPECTED, encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        if observe:
            observe()
        return 0

    monkeypatch.setattr(live, "runner_command", fake_runner_command)
    monkeypatch.setattr(live.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(live, "run_command", fake_run)

    live.stop_request_resume_probe(settings(tmp_path), tmp_path)


def test_session_expiry_recovery_preflight_rebuilds_fresh_session():
    live.session_expiry_recovery_preflight()


def test_session_expiry_preflight_writes_harness_log_outside_project_root(monkeypatch):
    seen = {}

    def fake_run(command, log, timeout, observe=None):
        seen["project"] = Path(command[command.index("--project-root") + 1]).resolve()
        seen["log"] = Path(log).resolve()
        seen["timeout"] = timeout
        seen["command"] = command
        raise RuntimeError("stop after path capture")

    monkeypatch.setattr(live, "run_command", fake_run)

    with pytest.raises(RuntimeError, match="stop after path capture"):
        live.session_expiry_recovery_preflight()

    assert seen["timeout"] == 60
    assert "--no-ui-project-register" in seen["command"]
    assert seen["project"] not in (seen["log"], *seen["log"].parents)


def test_yaml_list_endurance_probe_uses_one_process_and_all_child_work_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    completed: list[tuple[Path, int, str]] = []

    def fake_create(parent: Path, name: str, *args, **kwargs) -> Path:
        project = parent / name
        project.mkdir(parents=True)
        (project / "validation.py").write_text("pass", encoding="utf-8")
        return project

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("".join(
            json.dumps({"type": "script.item_completed", "script_index": index}) + "\n"
            for index in range(1, 4)
        ), encoding="utf-8")
        assert "--script" in command
        assert timeout == settings(tmp_path).run_timeout * 3
        script = Path(command[command.index("--script") + 1])
        payload = json.loads(script.read_text(encoding="utf-8"))
        assert all("stage_retries" not in item for item in payload)
        assert all("retry_delay" not in item for item in payload)
        return 0

    def fake_assert(project: Path, code: int, expected_file="health.txt", expected_text=live.EXPECTED, work_dir=".ai-task-runner") -> None:
        completed.append((project, code, work_dir))

    monkeypatch.setattr(live, "create_project", fake_create)
    monkeypatch.setattr(live, "run_command", fake_run)
    monkeypatch.setattr(live, "assert_completed", fake_assert)

    live.yaml_list_endurance_probe(settings(tmp_path), tmp_path, 3)

    assert [item[2] for item in completed] == [
        ".ai-task-runner/script/001",
        ".ai-task-runner/script/002",
        ".ai-task-runner/script/003",
    ]


def test_yaml_list_endurance_failure_reports_first_failed_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    def fake_create(parent: Path, name: str, *args, **kwargs) -> Path:
        project = parent / name
        project.mkdir(parents=True)
        (project / "validation.py").write_text("pass", encoding="utf-8")
        return project

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        batch = Path(command[command.index("--project-root") + 1])
        failed = batch / "item-002"
        work = failed / ".ai-task-runner" / "script" / "002"
        work.mkdir(parents=True, exist_ok=True)
        (work / "state.json").write_text(
            json.dumps({
                "completed": False,
                "stage": "executing",
                "cycle": 2,
                "current": 0,
                "workflow_position": 1,
                "last_error": "synthetic loop failure",
                "transition_previous": {
                    "stage": "execute",
                    "status": "error",
                    "kind": "task",
                },
                "validator_output": "VALIDATION_FAILED: mismatch",
            }),
            encoding="utf-8",
        )
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            "\n".join([
                json.dumps({"type": "script.item_completed", "script_index": 1}),
                json.dumps({
                    "type": "script.item_failed",
                    "script_index": 2,
                    "exit_code": 1,
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        return 1

    monkeypatch.setattr(live, "create_project", fake_create)
    monkeypatch.setattr(live, "run_command", fake_run)

    with pytest.raises(RuntimeError) as exc:
        live.yaml_list_endurance_probe(settings(tmp_path), tmp_path, 3)

    message = str(exc.value)
    assert "failed_item=2" in message
    assert '"stage": "executing"' in message
    assert "synthetic loop failure" in message
    assert "VALIDATION_FAILED: mismatch" in message
    assert "health.txt=<missing>" in message


@pytest.mark.parametrize(
    "first_item_stage_retries",
    [live.DEFAULT_PER_SESSION_ATTEMPTS, live.DEFAULT_STAGE_RETRIES],
)
def test_yaml_list_resume_probe_accepts_first_item_completion_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_item_stage_retries: int,
):
    class FakeProcess:
        pid = 12345

        def __init__(self, command, **options):
            batch = Path(command[command.index("--project-root") + 1])
            script = Path(command[command.index("--script") + 1])
            items = json.loads(script.read_text(encoding="utf-8"))
            assert items[0]["stage_retries"] == first_item_stage_retries
            assert "stage_retries" not in items[1]
            item = batch / "item-1"
            (item / "health.txt").write_text(live.EXPECTED, encoding="utf-8")
            options["stdout"].write(
                json.dumps({"type": "script.item_completed", "script_index": 1})
                + "\n"
            )
            options["stdout"].flush()
            self.returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 130
            return self.returncode

    def fake_terminate(process):
        process.returncode = 130

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        batch = Path(command[command.index("--project-root") + 1])
        assert "--resume" in command
        for index in (1, 2):
            project = batch / f"item-{index}"
            work = project / ".ai-task-runner" / "script" / f"{index:03d}"
            (work / "debug").mkdir(parents=True, exist_ok=True)
            state = {"completed": True, "stage": "completed"}
            if index == 2:
                state["validator_output"] = json.dumps({
                    "passed": True,
                    "required_passes": 2,
                    "passes": 2,
                    "runs": [{}, {}, {}],
                })
                (project / "health.txt").write_text(live.EXPECTED, encoding="utf-8")
                (work / "log.txt").write_text(
                    "\n".join([
                        json.dumps({
                            "type": "runner.stage",
                            "action": "start",
                            "stage": "validate_ai",
                        }),
                        json.dumps({"type": "model.result", "session": "a"}),
                        json.dumps({"type": "model.result", "session": "b"}),
                        json.dumps({"type": "model.result", "session": "c"}),
                    ]) + "\n",
                    encoding="utf-8",
                )
            else:
                (work / "log.txt").write_text("{}\n", encoding="utf-8")
            (work / "state.json").write_text(json.dumps(state), encoding="utf-8")
            (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
            (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            "\n".join([
                json.dumps({"type": "script.item_completed", "script_index": 1}),
                json.dumps({"type": "script.item_completed", "script_index": 2}),
            ]) + "\n",
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(live.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(live, "terminate", fake_terminate)
    monkeypatch.setattr(live, "run_command", fake_run)

    live.yaml_list_resume_probe(
        settings(tmp_path),
        tmp_path,
        first_item_stage_retries=first_item_stage_retries,
    )


def test_yaml_list_resume_probe_reports_worker_exit_before_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    class FakeProcess:
        pid = 12345
        returncode = 1

        def __init__(self, command, **options):
            batch = Path(command[command.index("--project-root") + 1])
            item = batch / "item-1"
            state = item / ".ai-task-runner" / "script" / "001" / "state.json"
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(
                json.dumps({
                    "completed": False,
                    "stage": "executing",
                    "last_error": "synthetic worker failure",
                }),
                encoding="utf-8",
            )
            options["stdout"].write("synthetic worker failure\n")
            options["stdout"].flush()

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(live.subprocess, "Popen", FakeProcess)

    with pytest.raises(
        RuntimeError,
        match="YAML List worker exited before first item completion checkpoint",
    ):
        live.yaml_list_resume_probe(settings(tmp_path), tmp_path)


def test_yaml_list_resume_probe_reports_qwen_sandbox_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    class FakeProcess:
        pid = 12345
        returncode = 1

        def __init__(self, command, **options):
            options["stdout"].write(
                "qwen exit 1:\n"
                "failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine\n"
                "Failed to obtain sandbox image ghcr.io/qwenlm/qwen-code:0.21.0\n"
            )
            options["stdout"].flush()

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(live.subprocess, "Popen", FakeProcess)

    with pytest.raises(RuntimeError, match="Qwen sandbox unavailable"):
        live.yaml_list_resume_probe(settings(tmp_path), tmp_path)


def test_assert_state_completed_rejects_stale_runtime_marker(tmp_path: Path):
    work = tmp_path / ".ai-task-runner"
    (work / "debug").mkdir(parents=True)
    (work / "state.json").write_text('{"completed": true, "stage": "completed"}', encoding="utf-8")
    (work / "log.txt").write_text("{}\n", encoding="utf-8")
    (work / "debug" / "last-prompt.txt").write_text("prompt", encoding="utf-8")
    (work / "debug" / "last-result.txt").write_text("result", encoding="utf-8")
    (work / "runner-process.json").write_text("{}", encoding="utf-8")

    with pytest.raises(RuntimeError, match="stale runtime control files"):
        live.assert_state_completed(tmp_path, 0)

def test_api_retry_classification_preflight():
    live.api_retry_classification_preflight()

def test_task_array_recovery_preflight_covers_broken_planning_envelope():
    live.task_array_recovery_preflight()


def test_loop_detection_contract_preflight_covers_shared_retry_policy():
    live.loop_detection_contract_preflight()



def test_stage_result_mapping_preflight_guards_review_and_validator_boolean_semantics():
    live.stage_result_mapping_preflight()


def test_runtime_long_path_preflight_covers_state_resources_and_copy():
    live.runtime_long_path_preflight()


def test_readonly_long_path_preflight_covers_snapshot_reuse_and_restore():
    live.readonly_long_path_preflight()




def test_readonly_long_path_preflight_does_not_use_plain_pathlib_io():
    import inspect

    source = inspect.getsource(live.readonly_long_path_preflight)
    assert "work.mkdir(" not in source
    assert "target.write_text(" not in source
    assert "target.read_text(" not in source
    assert "io_path(work).mkdir(" in source
    assert "write_text(target," in source
    assert "read_text(target)" in source

def test_deep_preflight_root_uses_extended_length_io_helper(monkeypatch, tmp_path):
    calls = []
    class ProbePath:
        def mkdir(self, *, parents, exist_ok):
            calls.append((parents, exist_ok))
    monkeypatch.setattr("runner.utils.io_path", lambda path: ProbePath())
    root = live._deep_preflight_root(tmp_path, len(str(tmp_path)) + 80)
    assert len(str(root)) > len(str(tmp_path)) + 80
    assert calls == [(True, True)]


def test_long_path_temp_root_uses_long_path_safe_cleanup(monkeypatch, tmp_path):
    base = tmp_path / "long-temp"
    removed = []
    monkeypatch.setattr(live.tempfile, "mkdtemp", lambda prefix: str(base))
    monkeypatch.setattr("runner.utils.remove_path", lambda path: removed.append(Path(path)))
    monkeypatch.setattr(live, "_deep_preflight_root", lambda root, minimum: root / "deep")

    with live._long_path_temp_root("ai-runner-long-path-", 300) as root:
        assert root == base / "deep"

    assert removed == [base]


def test_final_validation_sessions_counts_latest_yaml_child_validation_only(tmp_path: Path):
    work = tmp_path / ".ai-task-runner" / "script" / "002"
    work.mkdir(parents=True)
    (work / "log.txt").write_text(
        '\n'.join([
            '{"type":"runner.stage","action":"start","stage":"validate_ai"}',
            '{"type":"model.result","session":"earlier-validation"}',
            '{"type":"runner.stage","action":"finish","stage":"validate_ai"}',
            '{"type":"model.result","session":"replan"}',
            '{"type":"runner.stage","action":"start","stage":"validate_ai"}',
            '{"type":"model.result","session":"preserved-before-retry"}',
            '{"type":"runner.recovery","action":"retry","stage":"validate_ai"}',
            '{"type":"model.result","session":"fresh-a"}',
            '{"type":"model.result","session":"fresh-b"}',
            '{"type":"model.result","session":"fresh-b"}',
            '{"type":"model.result","session":"failed","error":"agent timeout"}',
            '{"type":"model.result","session":"fresh-c"}',
            '{"type":"runner.stage","action":"finish","stage":"validate_ai"}',
            '{"type":"model.result","session":"later-stage"}',
        ]) + '\n',
        encoding="utf-8",
    )
    assert live.final_validation_sessions(
        tmp_path, ".ai-task-runner/script/002"
    ) == {"preserved-before-retry", "fresh-a", "fresh-b", "fresh-c"}


def test_technical_artifact_safety_preflight_ignores_metadata_but_protects_source():
    live.technical_artifact_safety_preflight()



def test_runner_ownership_preflight_uses_real_cross_process_lock(tmp_path):
    live.runner_ownership_preflight(tmp_path)
    assert not (tmp_path / "ownership-preflight" / ".ai-task-runner" / "run.lock").exists()


def test_live_reliability_main_includes_24h_control_preflights():
    source = Path(live.__file__).read_text(encoding="utf-8")
    main = source[source.index("def main() -> int:"):]
    assert "runner_ownership_preflight(run_root)" in main
    assert "windows_orphan_cleanup_preflight(run_root)" in main
    assert main.index("runner_ownership_preflight(run_root)") < main.index("resume_probe(settings, run_root)")


@pytest.mark.skipif(os.name != "nt", reason="Uses Windows process counters")
def test_windows_resource_snapshot_counts_current_process(tmp_path):
    sample = live.resource_snapshot(tmp_path)
    assert sample["rss_bytes"] > 0
    assert sample["handles"] > 0


def test_resource_snapshot_is_stdlib_only_and_reports_core_metrics(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "_rss_bytes", lambda: 123456)
    monkeypatch.setattr(live, "_handle_count", lambda: 77)
    (tmp_path / "data.bin").write_bytes(b"x" * 10)
    marker = tmp_path / "nested" / live.ACTIVE_PROCESS_FILE
    marker.parent.mkdir()
    marker.write_text("1 2", encoding="ascii")

    sample = live.resource_snapshot(tmp_path)

    assert sample["rss_bytes"] == 123456
    assert sample["threads"] >= 1
    assert sample["handles"] == 77
    assert "run_root_bytes" not in sample
    assert sample["active_process_markers"] == 0

    marker_sample = live.resource_snapshot(
        tmp_path,
        include_active_process_markers=True,
    )
    assert marker_sample["active_process_markers"] == 1

    final_sample = live.resource_snapshot(
        tmp_path,
        include_run_root_bytes=True,
        include_active_process_markers=True,
    )
    assert final_sample["run_root_bytes"] >= 13
    assert final_sample["active_process_markers"] == 1


def test_completed_project_state_cleanup_accepts_empty_active_maps(tmp_path):
    project = tmp_path / "project"
    work = project / ".ai-task-runner"
    work.mkdir(parents=True)
    (work / "state.json").write_text(
        json.dumps({
            "completed": True,
            "stage_sessions": {},
            "review_failures": {},
            "dynamic_groups": {},
            "dynamic_task_groups": {},
        }),
        encoding="utf-8",
    )

    live.assert_completed_project_state_clean(project)


def test_completed_project_state_cleanup_rejects_stale_active_maps(tmp_path):
    project = tmp_path / "project"
    work = project / ".ai-task-runner"
    work.mkdir(parents=True)
    (work / "state.json").write_text(
        json.dumps({
            "completed": True,
            "stage_sessions": {"role": "session-1"},
            "review_failures": {"review::__run__": 1},
            "dynamic_groups": {"producer": "producer__g1"},
            "dynamic_task_groups": {"producer": ["task-1"]},
        }),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="stale technical state"):
        live.assert_completed_project_state_clean(project)


def test_soak_avoids_recursive_run_root_marker_scan_per_iteration():
    source = Path(live.__file__).read_text(encoding="utf-8")
    soak_source = source[source.index("def soak("):source.index("def require_resource_bounds(")]

    assert "sample = resource_snapshot(\n            project," in soak_source
    assert "include_active_process_markers=True" in soak_source
    assert "sample = resource_snapshot(root)" not in soak_source


def test_project_state_metrics_reports_bounded_state_structures(tmp_path):
    project = tmp_path / "project"
    work = project / ".ai-task-runner"
    history = work / "debug" / "history"
    history.mkdir(parents=True)
    state = {
        "stage_sessions": {"role": "s1"},
        "dynamic_groups": {"producer": "producer__g2"},
        "dynamic_task_groups": {"producer": ["t1", "t2"]},
        "review_failures": {"review::__run__": 2},
        "transition_history": [{"stage": "a"}, {"stage": "b"}, {"stage": "c"}],
        "expanded_workflow": [{"name": "a"}, {"name": "b"}, {"name": "c"}],
    }
    work.mkdir(parents=True, exist_ok=True)
    (work / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (history / "prompt.txt").write_bytes(b"x" * 17)

    sample = live.project_state_metrics(project)

    assert sample["project_state_json_bytes"] > 0
    assert sample["project_stage_sessions"] == 1
    assert sample["project_dynamic_groups"] == 1
    assert sample["project_dynamic_task_groups"] == 1
    assert sample["project_review_failures"] == 1
    assert sample["project_transition_history"] == 3
    assert sample["project_expanded_workflow_stages"] == 3
    assert sample["project_debug_history_bytes"] == 17


def test_resource_maximum_preserves_peak_values():
    assert live._resource_maximum(
        {
            "rss_bytes": 100,
            "threads": 5,
            "handles": -1,
            "run_root_bytes": 20,
            "active_process_markers": 0,
        },
        {
            "rss_bytes": 90,
            "threads": 7,
            "handles": 40,
            "run_root_bytes": 30,
            "active_process_markers": 1,
        },
    ) == {
        "rss_bytes": 100,
        "threads": 7,
        "handles": 40,
        "run_root_bytes": 30,
        "active_process_markers": 1,
    }


def test_record_resource_snapshot_writes_jsonl(tmp_path):
    live._record_resource_snapshot(
        tmp_path,
        3,
        {
            "rss_bytes": 10,
            "threads": 2,
            "handles": -1,
            "run_root_bytes": 100,
            "active_process_markers": 0,
        },
    )

    record = json.loads(
        (tmp_path / "resource-observation.jsonl").read_text(encoding="utf-8")
    )
    assert record["run_number"] == 3
    assert record["rss_bytes"] == 10
    assert "timestamp" in record


def test_live_resume_workflow_uses_current_string_flow_contract():
    import yaml

    data = yaml.safe_load(live.RESUME_PROBE_WORKFLOW)
    assert data["flow"] == ["discover", "validate_file"]
    assert all(isinstance(item, str) for item in data["flow"])
    assert all("scope" not in stage for stage in data["stages"].values())
    assert '"name": "execute_first"' in live.RESUME_TASK_PRODUCER
    assert '"name": "pause"' in live.RESUME_TASK_PRODUCER
    assert '"name": "execute_second"' in live.RESUME_TASK_PRODUCER
    assert '"task_complete": True' in live.RESUME_TASK_PRODUCER


def test_resume_probe_runs_real_cli_process_with_fake_qwen(tmp_path: Path):
    config = replace(
        settings(tmp_path),
        command=_fake_qwen_command(tmp_path),
        run_timeout=45,
        agent_timeout=15,
        planning_timeout=15,
    )

    live.resume_probe(config, tmp_path)

    project = tmp_path / "resume-probe"
    state = live.read_state(project)
    assert state["completed"] is True
    assert (project / "health.txt").read_text(encoding="utf-8") == live.EXPECTED
    assert any(
        event.get("type") == "model.prompt"
        and event.get("session_mode") == "resume"
        for event in live.runner_events(project)
    )


def test_yaml_list_resume_runs_real_cli_process_with_fake_qwen(tmp_path: Path):
    config = replace(
        settings(tmp_path),
        command=_fake_qwen_command(tmp_path),
        run_timeout=60,
        agent_timeout=15,
        planning_timeout=15,
    )

    live.yaml_list_resume_probe(config, tmp_path, name="yaml-fast-resume")

    batch = tmp_path / "yaml-fast-resume"
    first = batch / "item-1"
    second = batch / "item-2"
    assert live.read_json(
        first / ".ai-task-runner" / "script" / "001" / "state.json"
    )["completed"] is True
    assert live.read_json(
        second / ".ai-task-runner" / "script" / "002" / "state.json"
    )["completed"] is True


def test_resume_probe_uses_deterministic_checkpoint_and_same_session_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    captured = {}

    class FakeProcess:
        pid = 4321

        def __init__(self, command, **options):
            project = Path(command[command.index("--project-root") + 1])
            work = project / ".ai-task-runner"
            work.mkdir(parents=True, exist_ok=True)
            (work / "state.json").write_text(
                json.dumps({
                    "run_id": "resume-probe",
                    "goal": "goal",
                    "project_root": str(project.resolve()),
                    "completed": False,
                    "stage": "executing",
                    "workflow_position": 2,
                    "ai_session_id": "session-resume",
                    "tasks": [{
                        "id": "discover__g1__resume",
                        "title": "task",
                        "description": "task",
                        "status": "pending",
                    }],
                    "expanded_workflow": [
                        {"name": "discover", "type": "command", "produces": "tasks"},
                        {"name": "discover__g1__execute_first", "type": "base", "profile": "execute"},
                        {"name": "discover__g1__pause", "type": "command"},
                        {"name": "discover__g1__execute_second", "type": "base", "profile": "execute"},
                        {"name": "validate_file", "type": "command", "result_kind": "validation"},
                    ],
                    "dynamic_groups": {"discover": "discover__g1"},
                    "dynamic_task_groups": {"discover": ["discover__g1__resume"]},
                    "expansion_counter": 1,
                }),
                encoding="utf-8",
            )
            captured["first_command"] = command
            self.returncode = None

        def poll(self):
            return self.returncode

    def fake_terminate(process):
        process.returncode = 130

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        project = Path(command[command.index("--project-root") + 1])
        work = project / ".ai-task-runner"
        debug = work / "debug"
        debug.mkdir(parents=True, exist_ok=True)
        (work / "state.json").write_text(
            json.dumps({
                "completed": True,
                "stage": "completed",
                "ai_session_id": "session-resume",
                "tasks": [{"status": "completed"}],
            }),
            encoding="utf-8",
        )
        (work / "log.txt").write_text(
            json.dumps({
                "type": "model.prompt",
                "session": "session-resume",
                "session_mode": "resume",
            }) + "\n",
            encoding="utf-8",
        )
        (debug / "last-prompt.txt").write_text("prompt", encoding="utf-8")
        (debug / "last-result.txt").write_text("result", encoding="utf-8")
        (project / "health.txt").write_text(live.EXPECTED, encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        captured["resume_command"] = command
        if observe:
            observe()
        return 0

    monkeypatch.setattr(live.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(live, "terminate", fake_terminate)
    monkeypatch.setattr(live, "run_command", fake_run)
    monkeypatch.setattr(live.time, "sleep", lambda _: None)

    live.resume_probe(settings(tmp_path), tmp_path)

    first = captured["first_command"]
    resumed = captured["resume_command"]
    first_workflow = Path(first[first.index("--workflow") + 1])
    resumed_workflow = Path(resumed[resumed.index("--workflow") + 1])
    assert first_workflow == resumed_workflow
    text = first_workflow.read_text(encoding="utf-8")
    assert "type: plan" not in text
    assert "produces: tasks" in text
    producer = first_workflow.parent / "task_producer.py"
    assert producer.is_file()
    producer_text = producer.read_text(encoding="utf-8")
    assert '"tasks"' in producer_text
    assert '"name": "execute_first"' in producer_text
    assert '"name": "pause"' in producer_text
    assert '"name": "execute_second"' in producer_text
    assert "--resume" in resumed


def test_full_loop_executor_applies_review_feedback_from_durable_transition(tmp_path: Path):
    script = tmp_path / "full_loop_execute.py"
    state = tmp_path / "state.json"
    script.write_text(live.FULL_LOOP_EXECUTOR, encoding="utf-8")
    (tmp_path / "loop.txt").write_text("READY\n", encoding="utf-8")
    state.write_text(
        json.dumps(
            {
                "transition_previous": {
                    "stage": "review",
                    "status": "fail",
                    "output": "REVIEW_OK is intentionally missing; add REVIEW_OK to loop.txt",
                },
                "validator_output": "",
            }
        ),
        encoding="utf-8",
    )

    import subprocess

    result = subprocess.run(
        [sys.executable, str(script), "--state-file", str(state)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "loop.txt").read_text(encoding="utf-8").splitlines() == [
        "READY",
        "REVIEW_OK",
    ]


def test_full_loop_executor_applies_validator_feedback_from_durable_state(tmp_path: Path):
    script = tmp_path / "full_loop_execute.py"
    state = tmp_path / "state.json"
    script.write_text(live.FULL_LOOP_EXECUTOR, encoding="utf-8")
    (tmp_path / "loop.txt").write_text("READY\nREVIEW_OK\n", encoding="utf-8")
    state.write_text(
        json.dumps(
            {
                "transition_previous": {
                    "stage": "validate_file",
                    "status": "fail",
                    "output": "VALIDATION_FAILED",
                },
                "validator_output": "VALIDATION_FAILED: add VALIDATOR_OK as its own logical line",
            }
        ),
        encoding="utf-8",
    )

    import subprocess

    result = subprocess.run(
        [sys.executable, str(script), "--state-file", str(state)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "loop.txt").read_text(encoding="utf-8").splitlines() == [
        "READY",
        "REVIEW_OK",
        "VALIDATOR_OK",
    ]


def test_full_loop_workflow_uses_deterministic_rollback_and_qwen_verification(tmp_path: Path):
    workflow_path = tmp_path / "workflow.yaml"
    workflow_path.write_text(live.FULL_LOOP_WORKFLOW, encoding="utf-8")
    workflow = load_workflow(workflow_path)

    assert [node["name"] for node in workflow] == [
        "execute", "seed", "review", "review_verify", "validate_file"
    ]
    assert workflow[0]["type"] == "command"
    assert workflow[2]["type"] == "command"
    assert workflow[2]["routes"] == {"fail": "execute"}
    assert workflow[3]["type"] == "base"
    assert workflow[3]["profile"] == "review"
    assert workflow[4]["routes"] == {"fail": "execute"}
    compile(live.FULL_LOOP_EXECUTOR, "full_loop_execute.py", "exec")
    compile(live.FULL_LOOP_REVIEW_GATE, "full_loop_review_gate.py", "exec")


def test_validator_failure_probe_uses_durable_semantic_route_evidence():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("def validator_failure_routing_probe")
    end = source.index("\ndef file_protection_probe", start)
    block = source[start:end]

    assert "validator_fail_index = next(" in block
    assert 'event.get("stage") == "validate_file"' in block
    assert 'event.get("result") == "fail"' in block
    assert "planning_restart_index = next(" in block
    assert 'event.get("stage") == "planning"' in block
    assert "transition_history" not in block
    assert 'stage_prompt_records(project, "planning")' in block


def test_live_reliability_main_includes_complete_closed_loop_probe():
    source = Path(live.__file__).read_text(encoding="utf-8")
    main = source[source.index("def main() -> int:"):]
    assert "complete_closed_loop_probe(settings, run_root)" in main
    assert (
        main.index("review_failure_routing_probe(settings, run_root)")
        < main.index("complete_closed_loop_probe(settings, run_root)")
        < main.index("validator_failure_routing_probe(settings, run_root)")
    )


def test_long_path_preflight_cleanup_uses_runner_remove_path():
    source = (ROOT / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    start = source.index("def _long_path_temp_root")
    end = source.index("\ndef runtime_long_path_preflight", start)
    block = source[start:end]

    assert "remove_path(base)" in block
    assert "with tempfile.TemporaryDirectory" not in block
    assert "shutil.rmtree(base)" not in block


def test_semantic_live_probe_timeout_is_bounded_below_global_harness_timeout(tmp_path: Path):
    configured = settings(tmp_path)
    configured = replace(
        configured,
        run_timeout=14400,
        agent_timeout=600,
        planning_timeout=600,
    )

    assert live.semantic_probe_timeout(configured) == 3600


def test_review_probe_timeout_reports_state_and_console_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        project = Path(command[command.index("--project-root") + 1])
        work = project / ".ai-task-runner"
        work.mkdir(parents=True, exist_ok=True)
        (work / "state.json").write_text(
            json.dumps({
                "stage": "reviewing",
                "cycle": 2,
                "workflow_position": 2,
                "transition_previous": {
                    "stage": "execute",
                    "status": "pass",
                    "output": "initial",
                },
            }),
            encoding="utf-8",
        )
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("last live console line\n", encoding="utf-8")
        raise RuntimeError(f"runner exceeded harness timeout: {timeout:g}s")

    monkeypatch.setattr(live, "run_command", fake_run)

    with pytest.raises(RuntimeError) as exc:
        live.review_failure_routing_probe(settings(tmp_path), tmp_path)

    message = str(exc.value)
    assert "review failure-routing probe exceeded bounded semantic timeout" in message
    assert '"stage": "reviewing"' in message
    assert '"workflow_position": 2' in message
    assert "last live console line" in message


def test_review_routing_probe_protects_control_assets():
    policy = live.REVIEW_ROUTING_POLICY

    for name in (
        "prompt.md",
        "validation.py",
        "seed_review.py",
        "review_gate.py",
        "review_execute.md",
        "workflow.yaml",
    ):
        assert f"  - {name}" in policy

    assert "Modify review.txt only" in policy


def test_review_gate_fails_once_then_passes(tmp_path: Path):
    gate = tmp_path / "review_gate.py"
    gate.write_text(live.REVIEW_ROUTING_GATE, encoding="utf-8")

    import subprocess

    first = subprocess.run(
        [sys.executable, str(gate)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 1
    assert "REVIEW_REQUIRED" in first.stdout

    second = subprocess.run(
        [sys.executable, str(gate)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode == 0
    assert "REVIEW_GATE_PASSED" in second.stdout




def test_runner_command_explicit_workflow_only_injects_file_validator_when_required(tmp_path: Path):
    config = settings(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / "prompt.md").write_text("goal", encoding="utf-8")
    (project / "validation.py").write_text("raise SystemExit(0)\n", encoding="utf-8")

    handoff = tmp_path / "handoff.yaml"
    handoff.write_text(
        "stages:\n"
        "  coordinator:\n"
        "    type: handoff\n"
        "    targets: [role]\n"
        "  role:\n"
        "    type: base\n"
        "    profile: generic\n"
        "flow: [coordinator, role]\n",
        encoding="utf-8",
    )
    no_file_validator = live.runner_command(config, project, workflow=handoff)
    assert "--workflow" in no_file_validator
    assert "--validator" not in no_file_validator

    file_workflow = tmp_path / "file.yaml"
    file_workflow.write_text(
        "stages:\n"
        "  validate_file:\n"
        "    type: command\n"
        "    command: '{python} {validator}'\n"
        "    result_kind: validation\n"
        "flow: [validate_file]\n",
        encoding="utf-8",
    )
    with_file_validator = live.runner_command(config, project, workflow=file_workflow)
    assert with_file_validator[with_file_validator.index("--validator") + 1] == str(project / "validation.py")

    ai_workflow = tmp_path / "ai.yaml"
    ai_workflow.write_text(
        "stages:\n"
        "  validate_ai:\n"
        "    type: ai_validator\n"
        "    validator: ai\n"
        "flow: [validate_ai]\n",
        encoding="utf-8",
    )
    with_ai_validator = live.runner_command(
        config,
        project,
        workflow=ai_workflow,
        ai_only=True,
        final_ai=True,
    )
    assert with_ai_validator[with_ai_validator.index("--validator") + 1] == "ai"
    assert "--validator-prompt" in with_ai_validator



def test_dynamic_session_live_fixture_matches_current_workflow_prompt_contract(tmp_path: Path):
    project = tmp_path / "dynamic"
    project.mkdir()
    (project / "dynamic_router.md").write_text(live.DYNAMIC_SESSION_ROUTER_PROMPT, encoding="utf-8")
    (project / "dynamic_role.md").write_text(live.DYNAMIC_SESSION_ROLE_PROMPT, encoding="utf-8")
    workflow = project / "workflow.yaml"
    workflow.write_text(live.DYNAMIC_SESSION_WORKFLOW, encoding="utf-8")

    from runner.workflow.loader import load_workflow

    loaded = load_workflow(workflow)
    by_name = {item["name"]: item for item in loaded}

    assert by_name["coordinator"]["session_policy"] == "role"
    assert by_name["main_role"]["session_policy"] == "main"
    assert by_name["stable_role"]["session_policy"] == "role"
    assert by_name["stable_role"]["routes"] == {"pass": "stable_gate"}
    assert by_name["stable_gate"]["routes"] == {"fail": "stable_role", "pass": "fresh_role"}
    assert by_name["fresh_role"]["session_policy"] == "fresh"
    assert by_name["fresh_role"]["routes"] == {"pass": "final_gate"}
    assert by_name["coordinator"]["targets"] == ["main_role"]
    assert by_name["main_role"]["routes"] == {"pass": "main_gate"}
    assert by_name["main_gate"]["routes"] == {"fail": "main_role", "pass": "stable_role"}
    for name in ("coordinator", "main_role", "stable_role", "fresh_role"):
        prompt = Path(by_name[name]["prompt"])
        assert prompt.is_absolute()
        assert prompt.is_file()


def test_assert_state_completed_includes_console_tail_when_startup_failed(tmp_path: Path):
    project = tmp_path / "startup-failure"
    project.mkdir()
    log = live.console_log(project, "console.jsonl")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("configuration exploded before state creation\n", encoding="utf-8")

    with pytest.raises(RuntimeError) as error:
        live.assert_state_completed(project, 1)

    message = str(error.value)
    assert "state unavailable" in message
    assert "configuration exploded before state creation" in message


def test_dynamic_session_gate_forces_two_stable_role_visits(tmp_path: Path):
    gate = tmp_path / "stable_gate.py"
    gate.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "counter = Path('stable-gate.count')\n"
        "value = int(counter.read_text(encoding='utf-8')) if counter.exists() else 0\n"
        "value += 1\n"
        "counter.write_text(str(value), encoding='utf-8')\n"
        "raise SystemExit(1 if value == 1 else 0)\n",
        encoding="utf-8",
    )

    first = subprocess.run([sys.executable, str(gate)], cwd=tmp_path, check=False)
    second = subprocess.run([sys.executable, str(gate)], cwd=tmp_path, check=False)

    assert first.returncode == 1
    assert second.returncode == 0
    assert (tmp_path / "stable-gate.count").read_text(encoding="utf-8") == "2"



def test_dynamic_session_workflow_dryrun_forces_two_stable_visits(tmp_path: Path):
    from runner.workflow.loader import load_workflow
    from tool.workflow_dryrun import Scenario, _execute, _close

    project = tmp_path / "dynamic-dryrun"
    project.mkdir()
    (project / "dynamic_router.md").write_text(live.DYNAMIC_SESSION_ROUTER_PROMPT, encoding="utf-8")
    (project / "dynamic_role.md").write_text(live.DYNAMIC_SESSION_ROLE_PROMPT, encoding="utf-8")
    workflow_file = project / "workflow.yaml"
    workflow_file.write_text(live.DYNAMIC_SESSION_WORKFLOW, encoding="utf-8")

    workflow = load_workflow(workflow_file)
    scenario = Scenario({
        "handoffs": {"coordinator": "main_role"},
        "stages": {
            "main_gate": ["fail", "pass"],
            "stable_gate": ["fail", "pass"],
        },
    })
    ctx, executor, error = _execute(workflow, scenario, 20)
    try:
        assert error == ""
        starts = [stage for _number, stage, _label, _status in executor.trace]
        assert starts == [
            "coordinator",
            "main_role",
            "main_gate",
            "main_role",
            "main_gate",
            "stable_role",
            "stable_gate",
            "stable_role",
            "stable_gate",
            "fresh_role",
            "final_gate",
        ]
        assert ctx.state.completed is True
    finally:
        _close(ctx)



def test_real_review_stage_probe_requires_pass_done_for_complete_evidence():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert 'stage.get("status") != "pass"' in source
    assert 'stage.get("next") != "done"' in source
    assert 'stage.get("route") != "next"' in source



def test_dynamic_session_main_gate_forces_two_main_role_visits(tmp_path: Path):
    gate = tmp_path / "main_gate.py"
    gate.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "counter = Path('main-gate.count')\n"
        "value = int(counter.read_text(encoding='utf-8')) if counter.exists() else 0\n"
        "value += 1\n"
        "counter.write_text(str(value), encoding='utf-8')\n"
        "raise SystemExit(1 if value == 1 else 0)\n",
        encoding="utf-8",
    )

    first = subprocess.run([sys.executable, str(gate)], cwd=tmp_path, check=False)
    second = subprocess.run([sys.executable, str(gate)], cwd=tmp_path, check=False)

    assert first.returncode == 1
    assert second.returncode == 0
    assert (tmp_path / "main-gate.count").read_text(encoding="utf-8") == "2"



def test_dynamic_session_probe_accepts_completed_session_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    evidence = {
        "main_role": ["main-session", "main-session"],
        "stable_role": ["role-session", "role-session"],
        "fresh_role": ["fresh-session"],
    }
    monkeypatch.setattr(
        live,
        "stage_result_sessions",
        lambda project, stage: evidence[stage],
    )

    live._assert_dynamic_session_policy_evidence(
        tmp_path,
        {"ai_session_id": "", "stage_sessions": {}},
    )


def test_dynamic_session_probe_rejects_completed_stale_session_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    evidence = {
        "main_role": ["main-session", "main-session"],
        "stable_role": ["role-session", "role-session"],
        "fresh_role": ["fresh-session"],
    }
    monkeypatch.setattr(
        live,
        "stage_result_sessions",
        lambda project, stage: evidence[stage],
    )

    with pytest.raises(RuntimeError, match="retained active-only session state"):
        live._assert_dynamic_session_policy_evidence(
            tmp_path,
            {
                "ai_session_id": "",
                "stage_sessions": {"stable_role": "role-session"},
            },
        )


def test_finish_run_clears_primary_session_by_contract(tmp_path: Path):
    from types import SimpleNamespace
    from runner.runtime.run_state import RunState
    from runner.workflow.results import finish_run

    state = RunState("run", "goal", str(tmp_path))
    state.ai_session_id = "primary-session"
    state.stage_sessions = {"role": "role-session"}
    state.review_failures = {"review::__run__": 1}
    state.dynamic_groups = {"producer": "producer__g1"}
    state.dynamic_task_groups = {"producer": ["producer__g1__task"]}
    client = SimpleNamespace(session_id="primary-session")
    context = SimpleNamespace(
        state=state,
        ai_client=client,
        set_stage=lambda stage, detail="": setattr(state, "stage", stage),
    )

    finish_run(context)

    assert state.ai_session_id == ""
    assert client.session_id == ""
    assert state.stage_sessions == {}
    assert state.review_failures == {}
    assert state.dynamic_groups == {}
    assert state.dynamic_task_groups == {}
    assert state.completed is True




def test_api_recovery_fixture_has_deterministic_outage_handshake(tmp_path: Path):
    project = live.create_project(tmp_path, "api-recovery-fixture")
    workflow, armed, active = live._prepare_api_recovery_fixture(project)

    loaded = load_workflow(workflow)
    assert [stage["name"] for stage in loaded] == [
        "warmup",
        "arm",
        "execute",
        "validate_file",
    ]
    assert loaded[0]["session_policy"] == "main"
    assert loaded[0]["profile"] == "review"
    assert loaded[0]["readonly_safety"] == "restore"
    assert loaded[0]["routes"]["fail"] == "arm"
    assert loaded[2]["session_policy"] == "main"
    assert loaded[2]["profile"] == "execute"
    assert armed == project / ".ai-task-runner" / "api-outage-armed"
    assert active == project / ".ai-task-runner" / "api-outage-active"
    assert not armed.exists()
    assert not active.exists()

    arm_source = (project / "api_outage_arm.py").read_text(encoding="utf-8")
    assert "marker.write_text" in arm_source
    assert "while not active.is_file()" in arm_source
    assert "API outage harness did not acknowledge arm marker" in arm_source


def test_api_recovery_arm_gate_blocks_until_harness_acknowledges(tmp_path: Path):
    project = live.create_project(tmp_path, "api-recovery-arm-behavior")
    _, armed, active = live._prepare_api_recovery_fixture(project)

    process = subprocess.Popen(
        [sys.executable, str(project / "api_outage_arm.py")],
        cwd=project,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = live.time.monotonic() + 5
        while not armed.is_file() and live.time.monotonic() < deadline:
            live.time.sleep(0.02)
        assert armed.is_file()
        assert process.poll() is None

        active.write_text("active\n", encoding="utf-8")
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_long_http_recovery_probe_proves_runner_cap_then_reuses_one_qwen_path_for_all_statuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    calls = []

    monkeypatch.setattr(
        live,
        "runner_backoff_cap_preflight",
        lambda root: calls.append(("backoff", root)) or {
            "count": 1,
            "min_wait_seconds": float(live.LIVE_RETRY_MAX_DELAY_SECONDS),
            "max_wait_seconds": float(live.LIVE_RETRY_MAX_DELAY_SECONDS),
            "configured_max_seconds": live.LIVE_RETRY_MAX_DELAY_SECONDS,
            "cap_reached": True,
        },
    )

    def fake_probe(config, root, name, *, outage_seconds, disconnect=False, status_code=502):
        calls.append(("qwen", name, outage_seconds, disconnect, status_code))
        return True

    monkeypatch.setattr(live, "api_recovery_probe", fake_probe)

    statuses = live.long_http_recovery_probe(settings(tmp_path), tmp_path, 45.0)

    assert statuses == live.API_RECOVERY_STATUS_CODES
    assert calls == [
        ("backoff", tmp_path),
        ("qwen", "api-long-http-429-probe", 45.0, False, 429),
        ("qwen", "api-long-http-502-probe", 45.0, False, 502),
        ("qwen", "api-long-http-503-probe", 45.0, False, 503),
    ]


def test_long_http_recovery_probe_fails_if_runner_backoff_cap_proof_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        live,
        "runner_backoff_cap_preflight",
        lambda root: (_ for _ in ()).throw(
            RuntimeError("long transient outage did not reach configured Runner backoff cap")
        ),
    )
    monkeypatch.setattr(
        live,
        "api_recovery_probe",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("real-Qwen long outage probes must not start after backoff proof fails")
        ),
    )

    with pytest.raises(RuntimeError, match="did not reach configured Runner backoff cap"):
        live.long_http_recovery_probe(settings(tmp_path), tmp_path, 45.0)


def test_soak_result_tracks_bounded_transient_status_counts():
    result = live.SoakResult(
        transient_recoveries=3,
        transient_status_counts={429: 1, 502: 1, 503: 1},
    )
    assert result.transient_recoveries == 3
    assert result.transient_status_counts == {429: 1, 502: 1, 503: 1}


def test_parallel_files_checks_every_delivered_file_on_merge(tmp_path, monkeypatch):
    from tool import qwen_parallel_files_probe as probe

    (tmp_path / "bubble_sort.py").write_text(
        "def bubble_sort(values):\n"
        "    result = list(values)\n"
        "    for end in range(len(result) - 1, 0, -1):\n"
        "        for i in range(end):\n"
        "            if result[i] > result[i + 1]:\n"
        "                result[i], result[i + 1] = result[i + 1], result[i]\n"
        "    return result\n",
        encoding="utf-8",
    )
    greeting = tmp_path / "hello.py"
    greeting.write_text("print('Hello, world!')\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    status = ""

    def git(_project, *args):
        if args[0] == "status":
            return status
        return "candidate" if args[-1] == "MERGE_HEAD" else "head"

    monkeypatch.setattr(probe, "_git", git)
    for unexpected in ("?? project/bubble_sort.py", "A  project/bubble_sort.py"):
        status = f"{unexpected}\0?? .ai-task-runner/state.json\0"
        with pytest.raises(ValueError, match="remove unintended paths: project/bubble_sort.py"):
            probe._fixture_stage("check", "sorting", str(tmp_path), str(tmp_path))
        assert not (tmp_path / "merge-checks.jsonl").exists()

    status = "A  hello.py\0?? .ai-task-runner/state.json\0"
    probe._fixture_stage("check", "greeting", str(tmp_path), str(tmp_path))

    record = json.loads((tmp_path / "merge-checks.jsonl").read_text(encoding="utf-8"))
    assert set(record["checked"]) == {"sorting", "greeting"}
    greeting.write_text("print('Wrong output')\n", encoding="utf-8")
    status = "A  bubble_sort.py\0"
    with pytest.raises(ValueError, match="Unexpected greeting"):
        probe._fixture_stage("check", "sorting", str(tmp_path), str(tmp_path))
    assert len((tmp_path / "merge-checks.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_source_delivery_uses_a_separate_process_and_retains_its_report(tmp_path, monkeypatch):
    config = settings(tmp_path)

    def run_case(command, log, timeout):
        assert Path(command[1]).name == "qwen_parallel_files_probe.py"
        assert command[3:] == [str(config.agent_timeout), config.command, "disjoint"]
        assert timeout == config.run_timeout
        case = Path(command[2])
        case.mkdir()
        (case / "result.json").write_text('{"tasks": 2}', encoding="utf-8")
        assert log.parent.name == "_harness-logs"
        return 0

    monkeypatch.setattr(live, "run_command", run_case)
    assert live.parallel_files_delivery_probe(config, tmp_path, "parallel") == {"tasks": 2}


def test_qwen_source_fixture_denies_writes_outside_delivery_files(tmp_path, monkeypatch):
    from tool.qwen_probe_write_guard import allowed, fixture_write_guard

    worktrees = tmp_path / "worktrees"
    worktree = worktrees / "one"
    filenames = frozenset({"hello.py"})
    payload = {"cwd": str(worktree), "tool_name": "write_file", "tool_input": {}}
    for path in ("hello.py", str(worktree / "hello.py")):
        assert allowed(dict(payload, tool_input={"file_path": path}), worktrees, filenames)
    for path in ("project/hello.py", "remove_unexpected.py", "../another/hello.py", str(tmp_path / "project" / "hello.py")):
        assert not allowed(dict(payload, tool_input={"file_path": path}), worktrees, filenames)
    assert not allowed(dict(payload, tool_name="run_shell_command"), worktrees, filenames)

    files = filenames | {"bubble_sort.py"}
    claimed = {worktree.resolve(): "hello.py"}
    assert allowed(dict(payload, tool_input={"file_path": "hello.py"}), worktrees, files, claimed)
    assert not allowed(dict(payload, tool_input={"file_path": "bubble_sort.py"}), worktrees, files, claimed)
    assert not allowed(dict(payload, tool_input={"file_path": "hello.py"}), worktrees, files, {})

    previous_profile = tmp_path / "previous-profile"
    previous_profile.mkdir()
    (previous_profile / "settings.json").write_text('{"tools":{"exclude":["web_search"]}}', encoding="utf-8")
    monkeypatch.setenv("QWEN_HOME", str(previous_profile))
    profile = tmp_path / "probe-profile"
    with fixture_write_guard(profile, worktrees, filenames):
        settings = json.loads((profile / "settings.json").read_text(encoding="utf-8"))
        blocked = {"run_shell_command", "enter_worktree", "exit_worktree", "agent", "workflow"}
        assert set(settings["tools"]["exclude"]) == {"web_search", *blocked}
        hook = settings["hooks"]["PreToolUse"][0]
        assert set(hook["matcher"].split("|")) == {"write_file", "edit", *blocked}
        assert hook["hooks"][0]["onFailure"] == "block"
        for name in blocked:
            assert not allowed(dict(payload, tool_name=name), worktrees, filenames)


def test_qwen_overlap_evidence_keeps_attempts_before_success(tmp_path):
    from tool.qwen_parallel_files_probe import _qwen_intervals

    work = tmp_path / ".ai-task-runner"
    work.mkdir()
    events = [
        ("start", 1, 1, None),
        ("exit", 1, 5, 1),
        ("start", 2, 6, None),
        ("exit", 2, 8, 0),
    ]
    (work / "log.txt").write_text("\n".join(
        json.dumps({"type": f"runner.process.{event}", "pid": pid, "timestamp": timestamp,
                    "return_code": code, "command": "qwen.cmd"})
        for event, pid, timestamp, code in events
    ), encoding="utf-8")
    assert _qwen_intervals(tmp_path, "qwen.cmd") == [(1, 5), (6, 8)]


def test_parallel_delivery_reports_nonterminating_code_as_validation_failure(tmp_path, monkeypatch):
    from tool import qwen_parallel_files_probe as probe

    (tmp_path / "bubble_sort.py").write_text(
        "def bubble_sort(values):\n"
        "    while len(set(values)) != len(values):\n"
        "        pass\n"
        "    return values.copy()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(probe, "DELIVERABLE_CHECK_TIMEOUT", 2)
    with pytest.raises(ValueError, match="sorting exceeded 2 seconds"):
        probe._check_deliverables(tmp_path, "disjoint", ["sorting"])


def test_same_function_validates_both_changes_together(tmp_path, monkeypatch):
    from tool import qwen_parallel_files_probe as probe

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(probe, "_git", lambda _project, *args: "" if args[0] == "status" else "commit")
    source = tmp_path / "shared.py"
    source.write_text('def format_values(values):\n    return ", ".join(value.strip() for value in values if value.strip())\n')
    args = (str(tmp_path), str(tmp_path), "same-file-same-function")
    probe._fixture_stage("check", "normalize", *args)

    source.write_text('def format_values(values):\n    return ", ".join(value.strip() for value in sorted(values) if value.strip())\n')
    with pytest.raises(ValueError, match="normalize before sorting"):
        probe._fixture_stage("check", "sort", *args)

    source.write_text('def format_values(values):\n    return ", ".join(sorted(value.strip() for value in values if value.strip()))\n')
    probe._fixture_stage("check", "sort", *args)
    assert probe._merge_checks(tmp_path)[-1]["checked"] == ["normalize", "sort"]

    recovery = tmp_path / "recovery"
    recovery.mkdir()
    monkeypatch.chdir(recovery)
    (recovery / source.name).write_text(
        'def format_values(values):\n    return ", ".join(value.strip() for value in values if value.strip())\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="sort ascending"):
        probe._fixture_stage("check", "normalize", *args)


def test_soak_frontloads_mixed_final_ai_coverage():
    assert live.soak_mixed_final_ai_enabled(8, 1) is True
    assert live.soak_mixed_final_ai_enabled(8, 2) is False
    assert live.soak_mixed_final_ai_enabled(8, 7) is False
    assert live.soak_mixed_final_ai_enabled(8, 8) is True
    assert live.soak_mixed_final_ai_enabled(8, 9) is False
    assert live.soak_mixed_final_ai_enabled(0, 1) is False


def test_soak_multi_project_stress_is_front_loaded_then_periodic():
    assert live.soak_multi_project_enabled(4, 1) is True
    assert live.soak_multi_project_enabled(4, 2) is False
    assert live.soak_multi_project_enabled(4, 3) is False
    assert live.soak_multi_project_enabled(4, 4) is True
    assert live.soak_multi_project_enabled(4, 5) is False
    assert live.soak_multi_project_enabled(0, 1) is False


@pytest.mark.parametrize("disjoint_passes", [True, False], ids=["both-deliveries-pass", "disjoint-fails"])
def test_soak_round_requires_conflicting_and_disjoint_deliveries(tmp_path, monkeypatch, disjoint_passes):
    from types import SimpleNamespace

    cfg = replace(settings(tmp_path), soak_final_ai_every=0, soak_transient_api_every=0,
                  soak_multi_project_every=4)
    completed = []
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))

    def conflict(_settings, root, case, *, project_count):
        assert root == tmp_path and project_count == 2
        completed.append(case)
        return {"projects": 2, "tasks": 4, "recoveries": 2}

    def disjoint(_settings, root, case):
        assert root == tmp_path
        completed.append(case)
        if not disjoint_passes:
            raise RuntimeError("disjoint validation failed")

    def finish_workflow(_command, _log, _timeout):
        completed.append("workflow")
        clock.now = 1.0
        return 0

    monkeypatch.setattr(live, "multi_project_multi_task_delivery_probe", conflict)
    monkeypatch.setattr(live, "parallel_files_delivery_probe", disjoint)
    monkeypatch.setattr(live, "source_code_conflicts_probe", lambda _settings, _root, case: completed.append(case))
    monkeypatch.setattr(live, "create_project", lambda root, name: root / name)
    monkeypatch.setattr(live, "runner_command", lambda *args, **kwargs: [])
    monkeypatch.setattr(live, "console_log", lambda project, name: project / name)
    monkeypatch.setattr(live, "run_command", finish_workflow)
    monkeypatch.setattr(live, "assert_completed", lambda *args: None)
    monkeypatch.setattr(live, "assert_completed_project_state_clean", lambda *args: None)
    monkeypatch.setattr(live, "resource_snapshot", lambda *args, **kwargs: {})
    monkeypatch.setattr(live, "project_state_metrics", lambda *args: {})

    expected = ["soak-multi-project-0001", "soak-parallel-files-0001"]
    if disjoint_passes:
        result = live.soak(cfg, tmp_path, 1 / 3600)
        assert completed == [*expected, "soak-source-conflicts-0001", "workflow"]
        assert result.completed == result.multi_project_runs == result.parallel_files_runs == result.source_conflict_runs == 1
    else:
        with pytest.raises(RuntimeError, match="disjoint validation failed"):
            live.soak(cfg, tmp_path, 1 / 3600)
        assert completed == expected
        observations = (tmp_path / "resource-observation.jsonl").read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["run_number"] for line in observations] == [0]


def test_24h_gate_requires_repeated_and_late_multi_project_delivery():
    complete = live.SoakResult(
        completed=20,
        parallel_files_runs=6,
        source_conflict_runs=6,
        multi_project_runs=6,
        multi_project_projects=12,
        multi_project_tasks=24,
        multi_project_recoveries=12,
        multi_project_first_elapsed_seconds=120,
        multi_project_last_elapsed_seconds=23 * 3600,
        elapsed_seconds=24 * 3600,
    )
    live.require_long_haul_multi_project_coverage(
        complete,
        hours=24,
        project_count=2,
    )

    with pytest.raises(RuntimeError, match="multi-project cycles"):
        live.require_long_haul_multi_project_coverage(
            replace(complete, multi_project_runs=5),
            hours=24,
            project_count=2,
        )

    with pytest.raises(RuntimeError, match="ended too early"):
        live.require_long_haul_multi_project_coverage(
            replace(
                complete,
                multi_project_last_elapsed_seconds=12 * 3600,
            ),
            hours=24,
            project_count=2,
        )

    with pytest.raises(RuntimeError, match="parallel-files delivery cycles"):
        live.require_long_haul_multi_project_coverage(
            replace(complete, parallel_files_runs=5), hours=24, project_count=2,
        )

    with pytest.raises(RuntimeError, match="source-function conflict cycles"):
        live.require_long_haul_multi_project_coverage(
            replace(complete, source_conflict_runs=5), hours=24, project_count=2,
        )

    # Short confidence gates should not inherit the 24H minimum-count rule.
    live.require_long_haul_multi_project_coverage(
        live.SoakResult(),
        hours=0.5,
        project_count=2,
    )


def test_soak_transient_status_rotation_covers_all_http_classes():
    assert [
        live._soak_transient_status_code(run_number, 2)
        for run_number in (2, 4, 6, 8, 10, 12)
    ] == [429, 502, 503, 429, 502, 503]



def test_workspace_policy_cross_preflight_exercises_full_cross_matrix():
    result = live.workspace_policy_cross_preflight()

    assert result["tested"] == 36
    assert result["blocked"] > 0
    assert result["main"] > 0
    assert result["worktree"] > 0
    assert result["blocked"] + result["main"] + result["worktree"] == result["tested"]


def test_worktree_isolation_preflight_uses_real_git_without_touching_dirty_target(
    tmp_path: Path,
):
    result = live.worktree_isolation_preflight(tmp_path)

    assert result["effective_mode"] == "worktree"
    assert result["snapshot_sha"]
    assert result["cleanup"] in {"cleaned", "already_cleaned"}
    repo = tmp_path / "worktree-isolation-preflight"
    assert (repo / "app.txt").read_text(encoding="utf-8") == "dirty-user-change\n"
    assert not (repo / "result.txt").exists()


def test_merge_cross_matrix_preflight_covers_delivery_failure_guards_and_recovery(
    tmp_path: Path,
):
    result = live.merge_cross_matrix_preflight(tmp_path)

    assert result["clean"] == "merged"
    assert result["target_advance"] == "merged"
    assert result["target_advance_validation_calls"] == 1
    assert result["source_fail"] == "source_fail"
    assert result["source_fail_real_failure"] is True
    assert result["technical_error"] == "technical_error"
    assert result["technical_error_real_failure"] is False
    assert result["technical_error_retry"] == "merged"
    assert result["technical_error_retry_calls"] == 1
    assert result["target_history"] == "waiting_target_history"
    assert result["target_history_real_failure"] is False
    assert result["dirty_target"] == "waiting_target_clean"
    assert result["dirty_target_real_failure"] is False
    assert result["dirty_target_retry"] == "merged"
    assert result["unmanaged_target"] == "waiting_target_workspace"
    assert result["unmanaged_target_real_failure"] is False
    assert result["missing_target_branch"] == "waiting_target_branch"
    assert result["missing_target_branch_real_failure"] is False
    assert result["idempotent"] == "merged"
    assert result["idempotent_head"]
    assert result["conflict"] == "conflict"
    assert result["conflict_files"] == ["app.txt"]
    assert result["recovery"] == "merged"
    assert result["fifo_head"] == "conflict"
    assert result["fifo_head_seq"] == 1
    assert result["fifo_pending"] == "pending_merge"
    assert result["fifo_pending_seq"] == 2
    assert result["fifo_pending_retry"] == "pending_merge"
    assert result["fifo_pending_retry_seq"] == 2
    assert result["fifo_finalized"] == "merged"
    assert result["fifo_delivered"] == "merged"
    assert result["fifo_delivered_seq"] == 2
    assert result["fifo_validation_calls"] == 1
    assert result["no_change"] == "no_changes"
    assert result["no_change_real_failure"] is False
    assert result["active_operation"] == "waiting_target_workspace"
    assert result["active_operation_real_failure"] is False
    assert "active Git operation" in result["active_operation_detail"]
    assert result["active_operation_retry"] == "merged"
    assert result["active_operation_retry_real_failure"] is False
    assert result["active_operation_retry_snapshot_sha"]
    assert result["owned_restart"] == "merged"
    assert result["owned_restart_seq"] == 1
    assert result["owned_restart_validation_calls"] == 1
    assert result["fallback_release_head"] == "conflict"
    assert result["fallback_release_waiting"] == "pending_merge"
    assert result["fallback_release_delivered"] == "merged"
    assert result["fallback_release_delivered_seq"] == 2

    assert not (tmp_path / "merge-source-fail-preflight" / "task-side.txt").exists()
    assert (tmp_path / "merge-technical-error-preflight" / "task-side.txt").read_text(
        encoding="utf-8"
    ) == "task-side\n"
    assert not (tmp_path / "merge-dirty-target-preflight" / "user-uncommitted.txt").exists()
    assert (tmp_path / "merge-dirty-target-preflight" / "dirty-task.txt").read_text(
        encoding="utf-8"
    ) == "task-side\n"
    assert (tmp_path / "merge-fifo-preflight" / "fifo-b.txt").read_text(
        encoding="utf-8"
    ) == "fifo-task-b\n"
    assert (tmp_path / "merge-active-operation-preflight" / "active-task.txt").read_text(
        encoding="utf-8"
    ) == "task-side\n"
    assert not (
        tmp_path / "merge-active-operation-preflight" / "external-operation.txt"
    ).exists()
    recovered = tmp_path / "merge-conflict-recovery-preflight" / "app.txt"
    assert recovered.read_text(encoding="utf-8") == "integrated task + target\n"


def test_delivery_preflights_are_ordered_before_real_qwen_resume_probe():
    for name in (
        "workspace-policy-cross-matrix",
        "worktree-isolation",
        "merge-cross-matrix",
    ):
        assert name in live.PROBE_ORDER
        assert live.PROBE_ORDER.index(name) < live.PROBE_ORDER.index("resume")



@pytest.mark.parametrize(
    ("requested_mode", "expected_mode"),
    (("main", "main"), ("worktree", "worktree")),
)
def test_real_runner_fake_qwen_crosses_workspace_snapshot_and_merge(
    tmp_path: Path,
    requested_mode: str,
    expected_mode: str,
):
    """Real Runner CLI + deterministic fake Qwen + real Git delivery boundary."""
    from workspace import MergeManager, WorkspaceManager

    config = replace(
        settings(tmp_path),
        command=_fake_qwen_command(tmp_path),
        run_timeout=45,
        agent_timeout=15,
        planning_timeout=15,
    )
    repo = live._create_delivery_probe_repo(
        tmp_path,
        f"real-{requested_mode}",
    )
    (repo / "prompt.md").write_text(
        live.case_prompt(live.PROMPT, f"real-{requested_mode}-delivery"),
        encoding="utf-8",
    )
    (repo / "validation.py").write_text(live.VALIDATOR, encoding="utf-8")
    (repo / ".ai-task-runner.yaml").write_text(live.POLICY, encoding="utf-8")
    live._delivery_git(
        repo,
        "add",
        "prompt.md",
        "validation.py",
        ".ai-task-runner.yaml",
    )
    live._delivery_git(repo, "commit", "-m", "add real Runner delivery fixture")

    manager = WorkspaceManager(worktree_root=tmp_path / f"real-wt-{requested_mode}")
    prepared = manager.prepare(
        repo,
        task_id=f"real-{requested_mode}",
        run_number=1,
        requested_mode=requested_mode,
        execution_settings={
            "auto_workspace_policy": "busy-worktree",
            "allow_concurrent_main_tasks": False,
        },
        main_running=False,
    )
    try:
        assert prepared.effective_mode == expected_mode
        assert prepared.project_root.resolve() != repo.resolve()

        code = live.run_command(
            live.runner_command(config, prepared.project_root),
            live.console_log(prepared.project_root, "console.jsonl"),
            config.run_timeout,
        )
        live.assert_completed(prepared.project_root, code)
        assert not (repo / "health.txt").exists()
        assert (prepared.project_root / "health.txt").read_text(
            encoding="utf-8"
        ) == live.EXPECTED

        snapshot = manager.snapshot_result(
            prepared,
            excluded_paths=(prepared.project_root / ".ai-task-runner",),
        )
        assert snapshot.no_changes is False
        assert snapshot.task_snapshot_sha

        merged = MergeManager().merge(prepared, snapshot)
        assert merged.status == "merged"
        assert merged.real_merge_failure is False
        assert merged.merged_target_head_sha
        assert (repo / "health.txt").read_text(encoding="utf-8") == live.EXPECTED
        assert live.read_state(prepared.project_root)["completed"] is True
    finally:
        cleanup = manager.cleanup(prepared)
        assert cleanup.status in {"cleaned", "already_cleaned"}


def test_runner_workspace_delivery_probe_crosses_runner_worktree_and_merge_with_mock_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[tuple[str, Path]] = []

    def fake_run(command: list[str], log: Path, timeout: float, observe=None) -> int:
        project = Path(command[command.index("--project-root") + 1]).resolve()
        calls.append((project.parent.name, project))
        work = project / ".ai-task-runner"
        (work / "debug").mkdir(parents=True)
        (work / "state.json").write_text(
            json.dumps({"completed": True, "stage": "completed"}),
            encoding="utf-8",
        )
        (work / "log.txt").write_text(
            json.dumps({"type": "runner.stage", "action": "finish", "stage": "done"})
            + "\n",
            encoding="utf-8",
        )
        (work / "debug" / "last-prompt.txt").write_text(
            "mock prompt", encoding="utf-8"
        )
        (work / "debug" / "last-result.txt").write_text(
            "mock result", encoding="utf-8"
        )
        (project / "health.txt").write_text(live.EXPECTED, encoding="utf-8")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
        return 0

    monkeypatch.setattr(live, "run_command", fake_run)

    result = live.runner_workspace_delivery_probe(
        settings(tmp_path),
        tmp_path,
    )

    assert len(calls) == 24
    # Physical probe paths must remain compact enough for Windows Git worktree
    # metadata. Scenario names stay descriptive in result keys instead.
    for _, project in calls:
        relative = project.relative_to(tmp_path)
        assert len(str(relative)) < 96
        assert all(len(part) < 48 for part in relative.parts)
    assert result["main"]["requested_mode"] == "main"
    assert result["main"]["effective_mode"] == "main"
    assert result["main"]["delivery"] == "merged"
    assert result["worktree"]["requested_mode"] == "worktree"
    assert result["worktree"]["effective_mode"] == "worktree"
    assert result["worktree"]["delivery"] == "merged"
    assert result["auto_idle"]["requested_mode"] == "auto"
    assert result["auto_idle"]["main_running"] is False
    assert result["auto_idle"]["effective_mode"] == "main"
    assert result["auto_idle"]["delivery"] == "merged"
    assert result["auto_busy"]["requested_mode"] == "auto"
    assert result["auto_busy"]["main_running"] is True
    assert result["auto_busy"]["effective_mode"] == "worktree"
    assert result["auto_busy"]["delivery"] == "merged"
    assert result["worktree_target_advance"]["requested_mode"] == "worktree"
    assert result["worktree_target_advance"]["effective_mode"] == "worktree"
    assert result["worktree_target_advance"]["delivery"] == "merged"
    assert result["worktree_target_advance"]["validation_required"] is True
    assert result["worktree_target_advance"]["validation_verdict"] == "PASS"
    assert result["worktree_target_advance"]["validation_calls"] == 1

    source_fail = result["worktree_source_fail"]
    assert source_fail["requested_mode"] == "worktree"
    assert source_fail["effective_mode"] == "worktree"
    assert source_fail["delivery"] == "source_fail"
    assert source_fail["validation_required"] is True
    assert source_fail["validation_verdict"] == "SOURCE_FAIL"
    assert source_fail["validation_calls"] == 1
    assert source_fail["real_merge_failure"] is True
    assert source_fail["target_head_after_delivery"] == source_fail["target_head_before_delivery"]

    technical = result["worktree_technical_error"]
    assert technical["requested_mode"] == "worktree"
    assert technical["effective_mode"] == "worktree"
    assert technical["delivery"] == "technical_error"
    assert technical["validation_required"] is True
    assert technical["validation_verdict"] == "TECHNICAL_ERROR"
    assert technical["validation_calls"] == 1
    assert technical["real_merge_failure"] is False
    assert technical["target_head_after_delivery"] == technical["target_head_before_delivery"]
    assert technical["retry_delivery"] == "merged"
    assert technical["retry_validation_required"] is True
    assert technical["retry_validation_verdict"] == "PASS"
    assert technical["retry_validation_calls"] == 1
    assert technical["retry_snapshot_sha"] == technical["snapshot_sha"]
    assert technical["retry_merged_target_head_sha"]
    assert technical["target_head_after_retry"] != technical["target_head_before_delivery"]

    dirty = result["worktree_dirty_target_wait"]
    assert dirty["requested_mode"] == "worktree"
    assert dirty["effective_mode"] == "worktree"
    assert dirty["delivery"] == "waiting_target_clean"
    assert dirty["real_merge_failure"] is False
    assert dirty["target_head_after_delivery"] == dirty["target_head_before_delivery"]
    assert dirty["retry_delivery"] == "merged"
    assert dirty["retry_real_merge_failure"] is False
    assert dirty["retry_snapshot_sha"] == dirty["snapshot_sha"]
    assert dirty["retry_merged_target_head_sha"]
    assert dirty["target_head_after_retry"] != dirty["target_head_before_delivery"]

    history = result["worktree_target_history_wait"]
    assert history["requested_mode"] == "worktree"
    assert history["effective_mode"] == "worktree"
    assert history["delivery"] == "waiting_target_history"
    assert history["real_merge_failure"] is False
    assert history["target_head_after_delivery"] == history["target_head_before_delivery"]

    unmanaged = result["worktree_unmanaged_target_wait"]
    assert unmanaged["requested_mode"] == "worktree"
    assert unmanaged["effective_mode"] == "worktree"
    assert unmanaged["delivery"] == "waiting_target_workspace"
    assert unmanaged["real_merge_failure"] is False
    assert unmanaged["target_head_after_delivery"] == unmanaged["target_head_before_delivery"]

    missing_branch = result["worktree_missing_target_branch_wait"]
    assert missing_branch["requested_mode"] == "worktree"
    assert missing_branch["effective_mode"] == "worktree"
    assert missing_branch["delivery"] == "waiting_target_branch"
    assert missing_branch["real_merge_failure"] is False
    assert missing_branch["target_head_after_delivery"] == missing_branch["target_head_before_delivery"]

    main_busy = result["main_busy_concurrent"]
    assert main_busy["requested_mode"] == "main"
    assert main_busy["main_running"] is True
    assert main_busy["allow_concurrent_main_tasks"] is True
    assert main_busy["effective_mode"] == "main"
    assert main_busy["delivery"] == "merged"

    auto_main_busy = result["auto_always_main_busy_concurrent"]
    assert auto_main_busy["requested_mode"] == "auto"
    assert auto_main_busy["main_running"] is True
    assert auto_main_busy["auto_workspace_policy"] == "always-main"
    assert auto_main_busy["allow_concurrent_main_tasks"] is True
    assert auto_main_busy["effective_mode"] == "main"
    assert auto_main_busy["delivery"] == "merged"

    conflict = result["main_conflict_recovery"]
    assert conflict["requested_mode"] == "main"
    assert conflict["effective_mode"] == "main"
    assert conflict["delivery"] == "conflict"
    assert conflict["conflict_files"] == ["health.txt"]
    assert conflict["recovery"] == "merged"
    assert conflict["recovery_validation_required"] is True
    assert conflict["recovery_validation_verdict"] == "PASS"
    assert conflict["recovery_validation_calls"] == 1
    assert conflict["recovery_cleanup"] in {"cleaned", "already_cleaned"}

    auto_always_main = result["auto_always_main_idle"]
    assert auto_always_main["requested_mode"] == "auto"
    assert auto_always_main["main_running"] is False
    assert auto_always_main["auto_workspace_policy"] == "always-main"
    assert auto_always_main["effective_mode"] == "main"
    assert auto_always_main["delivery"] == "merged"

    auto_always_worktree = result["auto_always_worktree_idle"]
    assert auto_always_worktree["requested_mode"] == "auto"
    assert auto_always_worktree["main_running"] is False
    assert auto_always_worktree["auto_workspace_policy"] == "always-worktree"
    assert auto_always_worktree["effective_mode"] == "worktree"
    assert auto_always_worktree["delivery"] == "merged"

    idempotent = result["main_idempotent_external_delivery"]
    assert idempotent["requested_mode"] == "main"
    assert idempotent["effective_mode"] == "main"
    assert idempotent["delivery"] == "merged"
    assert idempotent["real_merge_failure"] is False
    assert idempotent["target_head_after_delivery"] == idempotent["target_head_before_delivery"]
    assert idempotent["target_commit_count_after_delivery"] == idempotent["target_commit_count_before_delivery"]
    assert idempotent["merged_target_head_sha"] == idempotent["target_head_before_delivery"]

    active_operation = result["worktree_active_operation_wait"]
    assert active_operation["requested_mode"] == "worktree"
    assert active_operation["effective_mode"] == "worktree"
    assert active_operation["delivery"] == "waiting_target_workspace"
    assert active_operation["real_merge_failure"] is False
    assert active_operation["target_head_after_delivery"] == active_operation["target_head_before_delivery"]
    assert active_operation["active_operation_merge_head"]
    assert "active Git operation" in active_operation["active_operation_detail"]
    assert active_operation["retry_delivery"] == "merged"
    assert active_operation["retry_real_merge_failure"] is False
    assert active_operation["retry_snapshot_sha"] == active_operation["snapshot_sha"]
    assert active_operation["retry_merged_target_head_sha"]
    assert active_operation["target_head_after_retry"] != active_operation["target_head_before_delivery"]

    main_advance = result["main_target_advance"]
    assert main_advance["requested_mode"] == "main"
    assert main_advance["effective_mode"] == "main"
    assert main_advance["delivery"] == "merged"
    assert main_advance["validation_required"] is True
    assert main_advance["validation_verdict"] == "PASS"
    assert main_advance["validation_calls"] == 1

    auto_busy_advance = result["auto_busy_target_advance"]
    assert auto_busy_advance["requested_mode"] == "auto"
    assert auto_busy_advance["main_running"] is True
    assert auto_busy_advance["effective_mode"] == "worktree"
    assert auto_busy_advance["delivery"] == "merged"
    assert auto_busy_advance["validation_required"] is True
    assert auto_busy_advance["validation_verdict"] == "PASS"
    assert auto_busy_advance["validation_calls"] == 1

    auto_busy_concurrent = result["auto_busy_concurrent"]
    assert auto_busy_concurrent["requested_mode"] == "auto"
    assert auto_busy_concurrent["main_running"] is True
    assert auto_busy_concurrent["auto_workspace_policy"] == "busy-worktree"
    assert auto_busy_concurrent["allow_concurrent_main_tasks"] is True
    assert auto_busy_concurrent["effective_mode"] == "worktree"
    assert auto_busy_concurrent["delivery"] == "merged"

    auto_worktree_busy = result["auto_always_worktree_busy"]
    assert auto_worktree_busy["requested_mode"] == "auto"
    assert auto_worktree_busy["main_running"] is True
    assert auto_worktree_busy["auto_workspace_policy"] == "always-worktree"
    assert auto_worktree_busy["allow_concurrent_main_tasks"] is False
    assert auto_worktree_busy["effective_mode"] == "worktree"
    assert auto_worktree_busy["delivery"] == "merged"

    worktree_idempotent = result["worktree_idempotent_external_delivery"]
    assert worktree_idempotent["requested_mode"] == "worktree"
    assert worktree_idempotent["effective_mode"] == "worktree"
    assert worktree_idempotent["delivery"] == "merged"
    assert worktree_idempotent["target_head_after_delivery"] == worktree_idempotent["target_head_before_delivery"]

    auto_idempotent = result["auto_busy_idempotent_external_delivery"]
    assert auto_idempotent["requested_mode"] == "auto"
    assert auto_idempotent["main_running"] is True
    assert auto_idempotent["effective_mode"] == "worktree"
    assert auto_idempotent["delivery"] == "merged"
    assert auto_idempotent["target_head_after_delivery"] == auto_idempotent["target_head_before_delivery"]

    blocked_main = result["main_busy_blocked"]
    assert blocked_main["requested_mode"] == "main"
    assert blocked_main["main_running"] is True
    assert blocked_main["auto_workspace_policy"] == "busy-worktree"
    assert blocked_main["allow_concurrent_main_tasks"] is False
    assert blocked_main["delivery"] == "blocked"
    assert "busy" in blocked_main["detail"].lower()
    assert blocked_main["target_head_after_delivery"] == blocked_main["target_head_before_delivery"]
    assert not (tmp_path / "rw-wt-25").exists()
    assert not (tmp_path / "rw-25" / "health.txt").exists()

    blocked_auto_main = result["auto_always_main_busy_blocked"]
    assert blocked_auto_main["requested_mode"] == "auto"
    assert blocked_auto_main["main_running"] is True
    assert blocked_auto_main["auto_workspace_policy"] == "always-main"
    assert blocked_auto_main["allow_concurrent_main_tasks"] is False
    assert blocked_auto_main["delivery"] == "blocked"
    assert "busy" in blocked_auto_main["detail"].lower()
    assert (
        blocked_auto_main["target_head_after_delivery"]
        == blocked_auto_main["target_head_before_delivery"]
    )
    assert not (tmp_path / "rw-wt-26").exists()
    assert not (tmp_path / "rw-26" / "health.txt").exists()

    for case_key in (
        "main",
        "worktree",
        "auto_idle",
        "auto_busy",
        "worktree_target_advance",
        "main_busy_concurrent",
        "auto_always_main_busy_concurrent",
        "main_conflict_recovery",
        "auto_always_main_idle",
        "auto_always_worktree_idle",
        "main_idempotent_external_delivery",
        "main_target_advance",
        "auto_busy_target_advance",
        "auto_busy_concurrent",
        "auto_always_worktree_busy",
        "worktree_idempotent_external_delivery",
        "auto_busy_idempotent_external_delivery",
    ):
        assert result[case_key]["merged_target_head_sha"]

    # Descriptive scenario names are result keys; physical repo names stay
    # compact so the same real Git/worktree probe is safe on Windows paths.
    main_repo = tmp_path / "rw-01"
    worktree_repo = tmp_path / "rw-02"
    auto_idle_repo = tmp_path / "rw-03"
    auto_busy_repo = tmp_path / "rw-04"
    target_advance_repo = tmp_path / "rw-05"
    source_fail_repo = tmp_path / "rw-06"
    technical_repo = tmp_path / "rw-07"
    dirty_repo = tmp_path / "rw-08"
    history_repo = tmp_path / "rw-09"
    unmanaged_repo = tmp_path / "rw-10"
    missing_branch_repo = tmp_path / "rw-11"
    main_busy_repo = tmp_path / "rw-12"
    auto_main_busy_repo = tmp_path / "rw-13"
    conflict_repo = tmp_path / "rw-14"
    auto_always_main_repo = tmp_path / "rw-15"
    auto_always_worktree_repo = tmp_path / "rw-16"
    idempotent_repo = tmp_path / "rw-17"
    active_operation_repo = tmp_path / "rw-18"
    main_advance_repo = tmp_path / "rw-19"
    auto_busy_advance_repo = tmp_path / "rw-20"
    auto_busy_concurrent_repo = tmp_path / "rw-21"
    auto_always_worktree_busy_repo = tmp_path / "rw-22"
    worktree_idempotent_repo = tmp_path / "rw-23"
    auto_idempotent_repo = tmp_path / "rw-24"
    for repo in (
        main_repo,
        worktree_repo,
        auto_idle_repo,
        auto_busy_repo,
        target_advance_repo,
        main_busy_repo,
        auto_main_busy_repo,
        conflict_repo,
        auto_always_main_repo,
        auto_always_worktree_repo,
        idempotent_repo,
        main_advance_repo,
        auto_busy_advance_repo,
        auto_busy_concurrent_repo,
        auto_always_worktree_busy_repo,
        worktree_idempotent_repo,
        auto_idempotent_repo,
    ):
        assert (repo / "health.txt").read_text(encoding="utf-8") == live.EXPECTED
    assert not (source_fail_repo / "health.txt").exists()
    assert (source_fail_repo / "target-side.txt").read_text(encoding="utf-8") == "advanced target\n"
    assert (technical_repo / "health.txt").read_text(encoding="utf-8") == live.EXPECTED
    assert (technical_repo / "target-side.txt").read_text(encoding="utf-8") == "advanced target\n"
    assert (dirty_repo / "health.txt").read_text(encoding="utf-8") == live.EXPECTED
    assert not (dirty_repo / "user-uncommitted.txt").exists()
    for repo in (history_repo, unmanaged_repo, missing_branch_repo):
        assert not (repo / "health.txt").exists()
    assert (active_operation_repo / "health.txt").read_text(encoding="utf-8") == live.EXPECTED
    assert not (active_operation_repo / "external-operation.txt").exists()
    for repo in (target_advance_repo, main_advance_repo, auto_busy_advance_repo):
        assert (repo / "target-side.txt").read_text(encoding="utf-8") == "advanced target\n"
    assert (conflict_repo / "recovery-target-side.txt").read_text(
        encoding="utf-8"
    ) == "advanced during recovery\n"


def test_merge_cross_matrix_includes_restart_and_queue_fallback_contracts():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("def merge_cross_matrix_preflight")
    end = source.index("\nRUNNER_WORKSPACE_DELIVERY_CASES", start)
    block = source[start:end]

    assert "merge-owned-restart-preflight" in block
    assert "KeyboardInterrupt" in block
    assert "restart_result = MergeManager().merge(" in block
    assert "merge-release-head-preflight" in block
    assert "release_merge_slot(" in block
    assert '"owned_restart": restart_result.status' in block
    assert '"fallback_release_delivered": release_delivered.status' in block


def test_runner_workspace_delivery_live_probe_runs_before_multi_project_and_api_recovery():
    index = live.PROBE_ORDER.index("runner-workspace-delivery")
    assert live.PROBE_ORDER[index - 1] == "file-protection"
    assert live.PROBE_ORDER[index + 1] == "multi-project-task-delivery"
    assert live.PROBE_ORDER[index + 2] == "api-502"


def test_runner_workspace_delivery_case_matrix_covers_modes_policies_and_target_failures():
    cases = live.RUNNER_WORKSPACE_DELIVERY_CASES
    assert len(cases) == 24
    keys = [row[0] for row in cases]
    assert len(keys) == len(set(keys))
    assert {row[1] for row in cases} == {"auto", "main", "worktree"}
    assert {row[2] for row in cases} == {False, True}
    assert {row[3] for row in cases} == {"main", "worktree"}
    assert {
        row[4] for row in cases
    } == {
        "none",
        "advance",
        "source_fail",
        "technical_error",
        "dirty",
        "history",
        "unmanaged",
        "missing_branch",
        "conflict",
        "idempotent",
        "active_operation",
    }
    assert {row[5] for row in cases} == {
        "busy-worktree",
        "always-main",
        "always-worktree",
    }
    assert {row[6] for row in cases} == {False, True}
    # Conflict recovery is intentionally a Main-Task contract. Worktree
    # delivery failures use retained-snapshot retry or target guards instead.
    conflict_cases = [row for row in cases if row[4] == "conflict"]
    assert conflict_cases == [
        ("main_conflict_recovery", "main", False, "main", "conflict", "busy-worktree", False)
    ]


def test_live_probe_order_runs_long_soak_last():
    assert len(live.PROBE_ORDER) == 52
    assert live.PROBE_ORDER[-1] == "soak"
    assert live.PROBE_ORDER[-8:] == (
        "example-smoke",
        "bundled-dynamic-handoff",
        "dynamic-handoff-role-matrix",
        "dynamic-handoff-final-recovery",
        "dynamic-handoff-api-recovery",
        "dynamic-handoff-stop-resume",
        "parallel-files-delivery",
        "soak",
    )


def test_dynamic_handoff_extended_live_probes_run_before_soak():
    assert live.PROBE_ORDER.index("bundled-dynamic-handoff") + 1 == 46
    assert live.PROBE_ORDER.index("dynamic-handoff-role-matrix") + 1 == 47
    assert live.PROBE_ORDER.index("dynamic-handoff-final-recovery") + 1 == 48
    assert live.PROBE_ORDER.index("dynamic-handoff-api-recovery") + 1 == 49
    assert live.PROBE_ORDER.index("dynamic-handoff-stop-resume") + 1 == 50
    assert live.PROBE_ORDER.index("soak") + 1 == 52


def test_main_executes_long_soak_after_dynamic_handoff_probes():
    source = Path(live.__file__).read_text(encoding="utf-8")
    stop = source.index('if probe_enabled("dynamic-handoff-stop-resume", start_probe):')
    soak = source.index('if probe_enabled("soak", start_probe):', stop)
    summary = source.index("    summary = {", soak)
    assert stop < soak < summary


def test_dynamic_handoff_extended_probes_use_shipped_workflow_and_existing_runtime_primitives():
    source = Path(live.__file__).read_text(encoding="utf-8")

    for function_name in (
        "dynamic_handoff_role_matrix_probe",
        "dynamic_handoff_final_recovery_probe",
        "dynamic_handoff_api_recovery_probe",
        "dynamic_handoff_stop_resume_probe",
    ):
        start = source.index(f"def {function_name}")
        next_def = source.find("\ndef ", start + 5)
        block = source[start:] if next_def < 0 else source[start:next_def]
        assert "DYNAMIC_HANDOFF_WORKFLOW" in block

    api_start = source.index("def dynamic_handoff_api_recovery_probe")
    api_end = source.index("\ndef dynamic_handoff_stop_resume_probe", api_start)
    api_block = source[api_start:api_end]
    assert "transient_proxy" in api_block
    assert "qwen_test_endpoint" in api_block
    assert "proxy.status_code = 503" in api_block

    stop_start = source.index("def dynamic_handoff_stop_resume_probe")
    stop_end = source.index("\n\nREVIEW_ROUTING_PROMPT", stop_start)
    stop_block = source[stop_start:stop_end]
    assert 'stop_request.write_text("stop\\n"' in stop_block
    assert "resume=True" in stop_block


def test_dynamic_final_recovery_fixture_preserves_fresh_ai_validation(tmp_path):
    project = tmp_path / "case"
    project.mkdir()
    workflow = live._prepare_dynamic_final_recovery_workflow(project)
    stages = load_workflow(workflow)
    by_name = {stage["name"]: stage for stage in stages}
    assert by_name["approval_gate"]["routes"] == {
        "pass": "final_validate",
        "fail": "coordinator",
    }
    assert by_name["final_validate"]["type"] == "ai_validator"
    assert by_name["final_validate"]["session_policy"] == "fresh"
    assert by_name["final_validate"]["routes"]["fail"] == "coordinator"
    assert "approval_gate" in by_name["coordinator"]["targets"]
    assert "final_validate" not in by_name["coordinator"]["targets"]
    assert by_name["implementer"]["routes"]["pass"] == "approval_gate"
    assert by_name["debugger"]["routes"]["pass"] == "approval_gate"
    assert by_name["verifier"]["routes"]["pass"] == "coordinator"


def test_dynamic_final_approval_gate_always_fails_first_then_checks_evidence(tmp_path):
    project = tmp_path / "case"
    project.mkdir()
    live._prepare_dynamic_final_recovery_workflow(project)
    gate = project / "final_approval_gate.py"
    (project / "final_recovery.txt").write_text("READY", encoding="utf-8")
    (project / "final_approval.txt").write_text("RECOVERED", encoding="utf-8")
    first = subprocess.run(
        [sys.executable, str(gate)], cwd=project, capture_output=True, text=True
    )
    assert first.returncode == 1
    assert "VALIDATION_FAILED" in first.stdout
    assert not (project / "final_approval.txt").exists()
    second = subprocess.run(
        [sys.executable, str(gate)], cwd=project, capture_output=True, text=True
    )
    assert second.returncode == 1
    (project / "final_approval.txt").write_text("RECOVERED", encoding="utf-8")
    third = subprocess.run(
        [sys.executable, str(gate)], cwd=project, capture_output=True, text=True
    )
    assert third.returncode == 0
    assert "VALIDATION_PASSED" in third.stdout


def test_dynamic_final_recovery_event_order_is_fail_closed(monkeypatch, tmp_path):
    def evidence(events):
        monkeypatch.setattr(live, "runner_events", lambda project: [
            {"type": "runner.stage", "stage": stage,
             "action": action, "result": result}
            for stage, action, result in events
        ])
        monkeypatch.setattr(live, "stage_result_sessions",
                            lambda project, stage: ["fresh-session"])
        live._assert_dynamic_final_recovery_events(tmp_path)

    valid = [
        ("approval_gate", "finish", "fail"),
        ("coordinator", "start", ""),
        ("implementer", "start", ""),
        ("approval_gate", "finish", "pass"),
        ("final_validate", "finish", "pass"),
    ]
    evidence(valid)
    for missing in (1, 2, 3, 4):
        with pytest.raises(RuntimeError):
            evidence([item for i, item in enumerate(valid) if i != missing])


def test_dynamic_handoff_api_recovery_arms_after_initial_coordinator_pass():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("def dynamic_handoff_api_recovery_probe")
    end = source.index("\ndef dynamic_handoff_stop_resume_probe", start)
    block = source[start:end]

    assert 'observed_stage_result(\n                        project,\n                        "coordinator",\n                        "pass",' in block
    assert "successes_before_outage = proxy.successes" in block
    assert "proxy.status_code = 503" in block
    assert "proxy.failures <= 0" in block
    assert "proxy.successes <= successes_before_outage" in block




def test_dynamic_handoff_api_recovery_fixture_validator_matches_goal():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("DYNAMIC_API_RECOVERY_VALIDATOR")
    end = source.index("\ndef dynamic_handoff_api_recovery_probe", start)
    block = source[start:end]

    assert "dynamic_api_recovery.txt" in block
    assert "RECOVERED" in block
    assert "health.txt" not in block

    probe_start = source.index("def dynamic_handoff_api_recovery_probe")
    probe_end = source.index("\ndef dynamic_handoff_stop_resume_probe", probe_start)
    probe = source[probe_start:probe_end]
    assert "validator=DYNAMIC_API_RECOVERY_VALIDATOR" in probe
    assert "Do not modify validation.py" in probe




def test_dynamic_handoff_stop_resume_uses_durable_role_start_not_racy_state_polling():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("def dynamic_handoff_stop_resume_probe")
    end = source.index("\n\nREVIEW_ROUTING_PROMPT", start)
    block = source[start:end]

    assert 'event.get("type") == "runner.stage"' in block
    assert 'event.get("action") == "start"' in block
    assert "started_roles" in block
    assert "stage in role_names" not in block
    assert 'state.get("ai_session_id")' not in block
    assert 'stop_request.write_text("stop\\n"' in block
    assert '"checkpoint_role": checkpoint_role' in block




def test_dynamic_handoff_role_matrix_covers_requirement_debug_and_verify_paths():
    cases = {
        name: {
            "allowed": tuple(allowed),
            "preferred": preferred,
        }
        for name, _prompt, allowed, preferred in live.DYNAMIC_ROLE_MATRIX_CASES
    }
    assert cases == {
        "ambiguous-requirement": {
            "allowed": ("requirements_analyst", "implementer"),
            "preferred": "requirements_analyst",
        },
        "existing-failure": {
            "allowed": ("debugger", "implementer"),
            "preferred": "debugger",
        },
        "verify-only": {
            "allowed": ("verifier",),
            "preferred": "verifier",
        },
    }


def test_dynamic_handoff_live_probes_use_concrete_requirement_token_and_cycle_bound():
    source = Path(live.__file__).read_text(encoding="utf-8")
    assert "TAIWAN_MATRIX_7F4C" in source
    assert '"REQUIREMENTS.md").write_text("REQUIRED_VALUE' not in source

    for function_name in (
        "bundled_dynamic_handoff_probe",
        "dynamic_handoff_role_matrix_probe",
        "dynamic_handoff_final_recovery_probe",
        "dynamic_handoff_api_recovery_probe",
        "dynamic_handoff_stop_resume_probe",
    ):
        start = source.index(f"def {function_name}")
        next_def = source.find("\ndef ", start + 5)
        block = source[start:] if next_def < 0 else source[start:next_def]
        assert "max_cycles=12" in block




def test_bundled_dynamic_handoff_asset_is_lean_and_uses_focused_coordinator_prompt():
    from runner.workflow.loader import load_workflow

    workflow = Path(__file__).resolve().parents[1] / "runner" / "assets" / "workflows" / "dynamic_handoff.yaml"
    loaded = load_workflow(workflow)
    by_name = {str(item["name"]): item for item in loaded}

    assert set(by_name) == {
        "coordinator",
        "requirements_analyst",
        "solution_architect",
        "implementer",
        "debugger",
        "verifier",
        "final_validate",
    }
    assert "risk_reviewer" not in by_name
    assert Path(str(by_name["coordinator"]["prompt"])).name == "dynamic_handoff.md"
    assert by_name["coordinator"]["targets"] == [
        "requirements_analyst",
        "solution_architect",
        "implementer",
        "debugger",
        "verifier",
        "final_validate",
    ]
    verifier = str(by_name["verifier"].get("instructions") or "")
    for term in ("reliability", "security", "maintainability"):
        assert term in verifier


def test_bundled_dynamic_handoff_probe_runs_shipped_asset_not_inline_fixture():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("def bundled_dynamic_handoff_probe")
    end = source.index("\n\nREVIEW_ROUTING_PROMPT", start)
    block = source[start:end]

    assert "workflow=DYNAMIC_HANDOFF_WORKFLOW" in block
    assert "assert_state_completed(project, code)" in block
    assert '"final_validate" not in starts' in block
    assert '"risk_reviewer" in starts' in block


def test_long_http_probe_is_in_stable_probe_order():
    assert "api-long-http" in live.PROBE_ORDER
    assert live.PROBE_ORDER.index("api-503") < live.PROBE_ORDER.index("api-long-http")
    assert live.PROBE_ORDER.index("api-long-http") < live.PROBE_ORDER.index("api-disconnect")


def test_api_recovery_probe_uses_shared_recovery_byte_contract_for_post_check():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("def api_recovery_probe")
    end = source.index("\ndef _require_recovery_backoff_cap", start)
    block = source[start:end]

    assert "accepted_bytes=API_RECOVERY_ALLOWED_BYTES" in block
    assert "assert_completed(project, code)" not in block


def test_api_recovery_probe_acknowledges_active_outage_before_execute():
    source = (
        Path(__file__).resolve().parents[1]
        / "tool"
        / "qwen_live_reliability.py"
    ).read_text(encoding="utf-8")

    assert "outage_marker.is_file()" in source
    assert "not session_id\n                    and outage_armed" in source
    assert "workflow, outage_marker, outage_active_marker = _prepare_api_recovery_fixture(project)" in source
    assert 'outage_active_marker.write_text("active\\n", encoding="utf-8")' in source
    assert "API_RECOVERY_SHORT_OUTAGE_SECONDS = 5.0" in source


def test_api_recovery_probe_never_releases_unobserved_outage():
    source = (
        Path(__file__).resolve().parents[1]
        / "tool"
        / "qwen_live_reliability.py"
    ).read_text(encoding="utf-8")

    assert "and proxy.failures > 0" in source
    assert "and time.monotonic() >= outage_until" in source


def test_api_recovery_probe_disables_backend_internal_retry():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")

    assert "qwen_test_endpoint(settings.sandbox, proxy.port, max_retries=0)" in source
    assert 'event.get("type") == "runner.recovery"' in source
    assert 'event.get("action") == "retry"' in source



def test_api_recovery_probe_collects_structured_recovery_evidence_without_requiring_it():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert 'event.get("type") == "runner.recovery"' in source
    assert 'event.get("retry_mode")' in source
    assert "all_events = [*console_events, *events]" in source
    assert "Real Qwen may absorb/retry transport failures below StageExecutor" in source
    assert "API outage recovered, but no structured runner.recovery/retry event" not in source



def test_api_recovery_probe_uses_probe_owned_json_event_stream():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert "console_events = jsonl_events(log)" in source
    assert "events = runner_events(project)" in source
    assert "all_events = [*console_events, *events]" in source
    assert "runner.recovery/retry" in source



def test_api_recovery_probe_records_optional_structured_recovery_evidence():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert 'event.get("type") == "runner.recovery"' in source
    assert 'event.get("action") == "retry"' in source
    assert "validated after process exit" in source
    assert "Real Qwen may absorb/retry transport failures below StageExecutor" in source



def test_api_recovery_probe_final_scan_prevents_fast_recovery_race():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert "console_events = jsonl_events(log)" in source
    assert "events = runner_events(project)" in source
    assert "all_events = [*console_events, *events]" in source
    assert "recovery_event_seen" not in source



def test_structured_recovery_event_accepts_stage_and_api_layers():
    assert live._structured_recovery_event({
        "type": "runner.recovery",
        "action": "retry",
        "retry": 1,
        "retry_mode": "retry",
    })
    assert live._structured_recovery_event({
        "type": "runner.retry",
        "action": "retry",
        "layer": "runner_api",
        "message": "service wait window exhausted",
    })
    assert not live._structured_recovery_event({
        "type": "runner.status",
        "action": "set",
        "status": "Recovering",
    })


def test_api_recovery_probe_accepts_both_structured_recovery_layers_when_observed():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert "def _structured_recovery_event" in source
    assert 'kind == "runner.retry" and action == "retry"' in source
    assert 'kind == "runner.recovery"' in source



def test_api_recovery_probe_disables_qwen_persistent_retry():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert 'probe_env["QWEN_CODE_UNATTENDED_RETRY"] = "0"' in source
    assert '"env": probe_env' in source
    assert "max_retries=0" in source



def test_soak_scans_logs_and_process_markers_below_long_windows_paths(tmp_path):
    from filesystem_paths import windows_extended_path

    deep = windows_extended_path(tmp_path) / ("level-" + "x" * 75) / ("level-" + "y" * 75) / ("level-" + "z" * 75)
    work = deep / ".ai-task-runner"
    work.mkdir(parents=True)
    (work / "log.txt").write_text(
        '{"type":"runner.recovery","action":"retry","wait_seconds":2}\n',
        encoding="utf-8",
    )
    (work / live.ACTIVE_PROCESS_FILE).write_text("123 456", encoding="ascii")
    assert live.recovery_backoff_observation(tmp_path)["count"] == 1
    assert live.resource_snapshot(tmp_path, include_active_process_markers=True)["active_process_markers"] == 1
    assert live._tree_bytes(tmp_path) > 0


def test_recovery_backoff_observation_is_bounded_and_reports_cap(tmp_path: Path):
    first = tmp_path / "a" / ".ai-task-runner"
    second = tmp_path / "b" / ".ai-task-runner"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    (first / "log.txt").write_text(
        "\n".join([
            json.dumps({"type": "runner.recovery", "action": "retry", "wait_seconds": 2}),
            json.dumps({"type": "runner.recovery", "action": "retry", "wait_seconds": 4}),
            json.dumps({"type": "runner.status", "action": "set", "wait_seconds": 999}),
        ]) + "\n",
        encoding="utf-8",
    )
    (second / "log.txt").write_text(
        json.dumps({
            "type": "runner.recovery",
            "action": "retry",
            "wait_seconds": live.LIVE_RETRY_MAX_DELAY_SECONDS,
        }) + "\n",
        encoding="utf-8",
    )

    assert live.recovery_backoff_observation(tmp_path) == {
        "count": 3,
        "min_wait_seconds": 2.0,
        "max_wait_seconds": float(live.LIVE_RETRY_MAX_DELAY_SECONDS),
        "configured_max_seconds": live.LIVE_RETRY_MAX_DELAY_SECONDS,
        "cap_reached": True,
    }


@pytest.mark.parametrize("wait", [0, -1, live.LIVE_RETRY_MAX_DELAY_SECONDS + 1])
def test_recovery_wait_bounds_fail_closed(wait):
    with pytest.raises(RuntimeError, match="escaped configured bounds"):
        live._assert_recovery_wait_bounds([
            {
                "type": "runner.recovery",
                "action": "retry",
                "wait_seconds": wait,
            }
        ])


def test_live_runner_command_uses_central_retry_timing_constants(tmp_path: Path):
    command = live.runner_command(settings(tmp_path), tmp_path)

    assert command[command.index("--retry-delay") + 1] == str(
        live.LIVE_RETRY_DELAY_SECONDS
    )
    assert command[command.index("--retry-max-delay") + 1] == str(
        live.LIVE_RETRY_MAX_DELAY_SECONDS
    )


def test_soak_resource_bounds_ignore_expected_run_root_growth():
    live.require_resource_bounds(live.SoakResult(
        completed=50,
        resource_start={
            "rss_bytes": 100 * 1024 * 1024,
            "threads": 4,
            "handles": 100,
            "run_root_bytes": 0,
            "active_process_markers": 0,
        },
        resource_max={
            "run_root_bytes": 3 * 1024 * 1024 * 1024,
            "project_state_json_bytes": 512 * 1024,
            "project_stage_sessions": 20,
            "project_dynamic_groups": 10,
            "project_dynamic_task_groups": 10,
            "project_review_failures": 5,
            "project_transition_history": live.MAX_TRANSITION_HISTORY,
            "project_expanded_workflow_stages": 200,
            "project_debug_history_bytes": 4 * 1024 * 1024,
        },
        resource_end={
            "rss_bytes": 120 * 1024 * 1024,
            "threads": 5,
            "handles": 110,
            "run_root_bytes": 3 * 1024 * 1024 * 1024,
            "active_process_markers": 0,
        },
    ))


@pytest.mark.parametrize(
    ("maximum", "end", "expected"),
    [
        ({}, {"active_process_markers": 1}, "active process markers remain"),
        ({"project_state_json_bytes": 9 * 1024 * 1024}, {"active_process_markers": 0}, "project_state_json_bytes"),
        ({"project_stage_sessions": 2049}, {"active_process_markers": 0}, "project_stage_sessions"),
        ({"project_dynamic_groups": 2049}, {"active_process_markers": 0}, "project_dynamic_groups"),
        ({"project_dynamic_task_groups": 2049}, {"active_process_markers": 0}, "project_dynamic_task_groups"),
        ({"project_review_failures": 2049}, {"active_process_markers": 0}, "project_review_failures"),
        ({"project_transition_history": live.MAX_TRANSITION_HISTORY + 1}, {"active_process_markers": 0}, "project_transition_history"),
        ({"project_expanded_workflow_stages": 4097}, {"active_process_markers": 0}, "project_expanded_workflow_stages"),
        ({"project_debug_history_bytes": 129 * 1024 * 1024}, {"active_process_markers": 0}, "project_debug_history_bytes"),
    ],
)
def test_soak_resource_bounds_fail_on_unbounded_project_state(maximum, end, expected):
    with pytest.raises(RuntimeError, match=expected):
        live.require_resource_bounds(live.SoakResult(
            resource_start={"threads": 4, "handles": 100, "rss_bytes": 100 * 1024 * 1024},
            resource_max=maximum,
            resource_end=end,
        ))


def test_soak_resource_bounds_fail_on_harness_thread_handle_or_rss_leak():
    with pytest.raises(RuntimeError) as error:
        live.require_resource_bounds(live.SoakResult(
            resource_start={"threads": 4, "handles": 100, "rss_bytes": 100 * 1024 * 1024},
            resource_max={},
            resource_end={
                "threads": 25,
                "handles": 240,
                "rss_bytes": 700 * 1024 * 1024,
                "active_process_markers": 0,
            },
        ))
    message = str(error.value)
    assert "thread count grew" in message
    assert "Windows handle count grew" in message
    assert "harness RSS grew" in message


def test_session_expiry_preflight_requires_stageexecutor_recovery_event():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")
    assert 'event.get("type") == "runner.recovery"' in source
    assert 'event.get("action") == "retry"' in source
    assert '"HTTP 503" in str(event.get("error") or "")' in source
    assert "production CLI transient Stage failure emitted no runner.recovery/retry evidence" in source



def test_timeout_probe_budget_reaches_fresh_session_rotation(tmp_path: Path):
    config = settings(tmp_path)
    project = tmp_path / "timeout-project"
    project.mkdir()
    (project / "prompt.md").write_text("goal", encoding="utf-8")
    (project / "validation.py").write_text("raise SystemExit(0)\n", encoding="utf-8")

    command = live.runner_command(config, project, timeout_probe=True)

    assert command[command.index("--stage-retries") + 1] == "2"
    assert command[command.index("--agent-timeout") + 1] == "1"
    assert command[command.index("--planning-timeout") + 1] == "1"
    assert command[command.index("--retry-delay") + 1] == "0"

    from runner.config.defaults import DEFAULT_PER_SESSION_ATTEMPTS
    assert DEFAULT_PER_SESSION_ATTEMPTS == 2
    # initial attempt + retry #1 reaches the per-session cap; retry #2 is
    # therefore the Fresh Session attempt that timeout_probe expects to observe.



def test_review_failure_routing_freeze_preserves_validator_fail_route(tmp_path: Path):
    from runner.resources import freeze_workflow
    from runner.workflow.loader import load_workflow

    project = tmp_path / "project"
    project.mkdir()
    workflow_file = project / "workflow.yaml"
    workflow_file.write_text(live.REVIEW_ROUTING_WORKFLOW, encoding="utf-8")

    loaded = load_workflow(workflow_file)
    frozen = freeze_workflow(loaded, project, ".ai-task-runner")
    by_name = {item["name"]: item for item in frozen}

    assert by_name["validate_file"]["routes"] == {"fail": "execute"}
    snapshot = json.loads(
        (project / ".ai-task-runner" / "workflow.snapshot.json").read_text(encoding="utf-8")
    )
    snapshot_by_name = {item["name"]: item for item in snapshot}
    assert snapshot_by_name["validate_file"]["routes"] == {"fail": "execute"}



def test_api_recovery_polling_records_rotation_without_racy_semantic_failure():
    source = (
        Path(__file__).resolve().parents[1]
        / "tool"
        / "qwen_live_reliability.py"
    ).read_text(encoding="utf-8")

    assert "API recovery replaced the healthy session" not in source
    assert "session_rotated = True" in source
    assert "validate it once against durable Runner" in source


def test_api_rotation_contract_keeps_healthy_same_session_without_rotation():
    live._assert_controlled_api_session_rotation("session-A", False, [])


def test_api_rotation_contract_accepts_durable_fresh_when_polling_misses_rotation():
    live._assert_controlled_api_session_rotation(
        "session-A",
        False,
        [
            {
                "type": "runner.recovery",
                "action": "retry",
                "retry": 2,
                "retry_mode": "recover",
            },
            {
                "type": "runner.session",
                "action": "fresh",
                "previous_session": "session-A",
            },
        ],
    )


def test_long_http_probe_separates_runner_backoff_from_real_qwen_transport(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        live,
        "runner_backoff_cap_preflight",
        lambda root: calls.append(("backoff", root)) or {"cap_reached": True},
    )
    monkeypatch.setattr(
        live,
        "api_recovery_probe",
        lambda settings, root, name, **kwargs: calls.append(
            ("qwen", name, kwargs["status_code"], kwargs["outage_seconds"])
        ) or True,
    )
    settings = object()

    statuses = live.long_http_recovery_probe(settings, tmp_path, 180)

    assert statuses == live.API_RECOVERY_STATUS_CODES
    assert calls[0] == ("backoff", tmp_path)
    assert [item[2] for item in calls[1:]] == list(live.API_RECOVERY_STATUS_CODES)
    assert all(item[3] == 180 for item in calls[1:])


def test_controlled_backoff_agent_is_present():
    agent = Path(__file__).resolve().parent / "transient_backoff_agent.py"
    text = agent.read_text(encoding="utf-8")
    assert "HTTP 503 Service Unavailable" in text
    assert "BACKOFF_TEST_STATE_DIR" in text
    assert "BACKOFF_TEST_FAILURES" in text
    assert 'args.index("--resume")' in text
    assert 'resumed_session() or f"backoff-session-{attempt}"' in text


def test_runner_backoff_cap_preflight_uses_real_exponential_retry_timing():
    source = (
        Path(__file__).resolve().parents[1]
        / "tool"
        / "qwen_live_reliability.py"
    ).read_text(encoding="utf-8")

    assert '"--retry-delay", str(LIVE_RETRY_DELAY_SECONDS)' in source
    assert 'os.environ["BACKOFF_TEST_FAILURES"] = "5"' in source
    assert "expected_waits = [2.0, 4.0, 8.0, 16.0" in source
    assert "controlled Runner backoff sequence did not reach the cap monotonically" in source


def test_api_rotation_contract_accepts_event_proven_session_when_state_poll_lags():
    live._assert_controlled_api_session_rotation(
        "stale-polled-session",
        True,
        [
            {
                "type": "model.prompt",
                "session": "actual-resumed-session",
                "session_mode": "resume",
            },
            {
                "type": "model.result",
                "session": "actual-resumed-session",
                "session_mode": "resume",
                "error": "HTTP 503",
            },
            {
                "type": "runner.session",
                "action": "fresh",
                "previous_session": "actual-resumed-session",
            },
            {
                "type": "runner.recovery",
                "action": "retry",
                "retry": 2,
                "retry_mode": "recover",
            },
        ],
    )


def test_api_rotation_contract_rejects_unproven_fresh_previous_when_poll_lags():
    with pytest.raises(RuntimeError, match="does not match a proven pre-rotation session"):
        live._assert_controlled_api_session_rotation(
            "stale-polled-session",
            True,
            [
                {
                    "type": "model.prompt",
                    "session": "different-session",
                    "session_mode": "resume",
                },
                {
                    "type": "runner.session",
                    "action": "fresh",
                    "previous_session": "unproven-session",
                },
                {
                    "type": "runner.recovery",
                    "action": "retry",
                    "retry": 2,
                    "retry_mode": "recover",
                },
            ],
        )


def test_api_rotation_contract_accepts_bounded_runner_owned_fresh_rotation():
    live._assert_controlled_api_session_rotation(
        "session-A",
        True,
        [
            {
                "type": "runner.recovery",
                "action": "retry",
                "retry": 2,
                "retry_mode": "recover",
            },
            {
                "type": "runner.session",
                "action": "fresh",
                "previous_session": "session-A",
            },
        ],
    )


@pytest.mark.parametrize(
    ("events", "message"),
    [
        (
            [{"type": "runner.recovery", "action": "retry", "retry": 2, "retry_mode": "recover"}],
            "without controlled Runner fresh-session evidence",
        ),
        (
            [{"type": "runner.session", "action": "fresh", "previous_session": "session-A"}],
            "without runner.recovery mode=recover evidence",
        ),
        (
            [
                {"type": "runner.recovery", "action": "retry", "retry": 2, "retry_mode": "recover"},
                {"type": "runner.session", "action": "fresh", "previous_session": "other"},
            ],
            "does not match a proven pre-rotation session",
        ),
    ],
)
def test_api_rotation_contract_rejects_uncontrolled_session_replacement(events, message):
    with pytest.raises(RuntimeError, match=message):
        live._assert_controlled_api_session_rotation("session-A", True, events)


def test_all_api_outages_share_controlled_bounded_session_rotation_contract():
    source = (Path(__file__).resolve().parents[1] / "tool" / "qwen_live_reliability.py").read_text(encoding="utf-8")

    assert "_assert_controlled_api_session_rotation" in source
    assert "API outage replaced the session without controlled Runner fresh-session evidence" in source
    assert "runner.session" in source
    assert "mode=recover evidence" in source
    assert "short API outage unexpectedly rotated the healthy session" not in source
    assert "API recovery replaced the healthy session" not in source
    assert source.count("bounded-session recovery probe") >= 4



def test_review_failure_routing_fixture_is_contract_focused(tmp_path: Path):
    from runner.workflow.loader import load_workflow
    from tool.workflow_dryrun import Scenario, _execute, _close

    project = tmp_path / "review-routing"
    project.mkdir()
    workflow_file = project / "workflow.yaml"
    workflow_file.write_text(live.REVIEW_ROUTING_WORKFLOW, encoding="utf-8")

    loaded = load_workflow(workflow_file)
    names = [stage["name"] for stage in loaded]
    assert names == ["execute", "seed", "review", "validate_file"]
    assert all(stage["name"] != "review_verify" for stage in loaded)

    scenario = Scenario({
        "stages": {
            "execute": ["pass", "pass"],
            "seed": ["pass", "pass"],
            "review": ["fail", "pass"],
            "validate_file": "pass",
        },
    })
    ctx, executor, error = _execute(loaded, scenario, 20)
    try:
        assert error == ""
        starts = [stage for _number, stage, _label, _status in executor.trace]
        assert starts == [
            "execute", "seed", "review",
            "execute", "seed", "review",
            "validate_file",
        ]
        assert ctx.state.completed is True
    finally:
        _close(ctx)



def test_proxy_recovery_evidence_survives_final_poll_gap():
    control = type("ProxyState", (), {})()
    control.failures = 2
    control.successes = 4
    control.fail = False
    control.disconnect = False

    assert live._proxy_recovery_observed("session-A", control, 3) is True
    assert live._proxy_recovery_observed("", control, 3) is False

    control.successes = 3
    assert live._proxy_recovery_observed("session-A", control, 3) is False

    control.successes = 4
    control.disconnect = True
    assert live._proxy_recovery_observed("session-A", control, 3) is False



def test_model_discovery_uses_openai_models_endpoint():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/v1/models"
            body = json.dumps({"data": [{"id": "model-probe"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert live._discover_openai_model(server.server_port) == "model-probe"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)



def test_resource_snapshot_skips_full_tree_scan_by_default(tmp_path: Path, monkeypatch):
    calls = []
    monkeypatch.setattr(live, "_tree_bytes", lambda root: calls.append(Path(root)) or 123)

    sample = live.resource_snapshot(tmp_path)
    assert "run_root_bytes" not in sample
    assert calls == []

    sample = live.resource_snapshot(tmp_path, include_run_root_bytes=True)
    assert sample["run_root_bytes"] == 123
    assert calls == [tmp_path]



def test_run_command_observer_gets_final_scan_after_process_exit(tmp_path: Path):
    log = tmp_path / "run.log"
    observed = []

    code = live.run_command(
        [sys.executable, "-c", "print('done')"],
        log,
        10,
        lambda: observed.append(log.read_text(encoding="utf-8", errors="replace")),
    )

    assert code == 0
    assert observed
    assert "done" in observed[-1]



def test_relative_existing_path_accepts_filesystem_alias(tmp_path: Path):
    real_root = tmp_path / "real-root"
    work = real_root / ".ai-task-runner" / "stage-tests" / "abc"
    work.mkdir(parents=True)
    alias = tmp_path / "root-alias"
    try:
        alias.symlink_to(real_root, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlink unavailable")

    assert live.relative_existing_path(work, alias) == ".ai-task-runner/stage-tests/abc"


def test_relative_existing_path_rejects_unrelated_existing_path(tmp_path: Path):
    root = tmp_path / "root"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()

    with pytest.raises(ValueError):
        live.relative_existing_path(other, root)



def test_live_probe_start_selector_is_numeric_index_only():
    review_index = live.PROBE_ORDER.index("review-failure-routing")

    assert live.resolve_start_probe("") == 0
    assert live.resolve_start_probe(str(review_index + 1)) == review_index
    assert live.probe_enabled("technical-artifact-safety", review_index) is False
    assert live.probe_enabled("review-failure-routing", review_index) is True
    assert live.probe_enabled("api-502", review_index) is True


@pytest.mark.parametrize("value", ["0", "999", "does-not-exist", "review-failure-routing", "review_failure_routing"])
def test_live_probe_start_selector_rejects_invalid_values(value: str):
    with pytest.raises(ValueError):
        live.resolve_start_probe(value)


def test_probe_pass_output_includes_index_and_total(capsys):
    live.print_probe_pass("api-502", "HTTP 502 recovery")
    output = capsys.readouterr().out
    index = live.PROBE_ORDER.index("api-502") + 1
    total = len(live.PROBE_ORDER)
    assert f"[{index:02d}/{total:02d}] PASS api-502 · HTTP 502 recovery" in output


def test_list_probes_exits_before_qwen_command_validation(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["qwen_live_reliability.py", "--list-probes"])
    monkeypatch.setattr(
        live.shutil,
        "which",
        lambda _command: (_ for _ in ()).throw(AssertionError("Qwen lookup should not run")),
    )

    assert live.main() == 0

    output = capsys.readouterr().out
    assert "01  ownership-lock" in output
    review_index = live.PROBE_ORDER.index("review-failure-routing") + 1
    assert f"{review_index:02d}  review-failure-routing" in output


def test_fail_start_launcher_reuses_canonical_0_5h_gate_and_allows_override():
    root = Path(__file__).resolve().parents[1]
    launcher = root / "run_qwen_live_reliability_fail_start.bat"
    text = launcher.read_text(encoding="utf-8")

    assert launcher.is_file()
    expected_index = live.PROBE_ORDER.index("yaml-list-endurance") + 1
    assert (
        f'call "tool\\qwen_live_reliability_0_5h.bat" '
        f'--start-probe {expected_index} %*'
    ) in text
    assert "--high-density" not in text
    assert "--example-smoke-matrix-project" not in text
    assert "run_qwen_live_reliability_from_api_disconnect" not in text


def test_multi_project_delivery_probe_runs_independent_real_path_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    demo = tmp_path / "live_qwen_demo.py"
    demo.write_text("# fixture\n", encoding="utf-8")
    monkeypatch.setattr(live, "LIVE_CONCURRENT_CONFLICT_DEMO", demo)

    calls: list[list[str]] = []
    call_lock = threading.Lock()

    def fake_run(command, **kwargs):
        root = Path(command[command.index("--root") + 1])
        index = int(root.name.rsplit("-", 1)[-1])
        payload = {
            "project": str(root / "project"),
            "final_entries": ["BASE", "TASK_A", "TASK_B"],
            "conflict_files": ["shared.txt"],
            "recovery_base_sha": f"base-{index}",
            "delivery_head_sha": f"merged-{index}",
            "merge_count": 2,
            "source_status": "",
            "cleanup_result_count": 3,
            "remaining_worktrees": 1,
            "remaining_local_task_branches": [],
            "launches": [
                {"label": "task-a", "goal": "TASK_A"},
                {"label": "task-b", "goal": "TASK_B"},
                {
                    "label": "recovery-1",
                    "goal": "Merge-repair task only. TASK_B",
                },
            ],
        }
        with call_lock:
            calls.append(list(command))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(payload),
            stderr="",
        )

    monkeypatch.setattr(live.subprocess, "run", fake_run)
    config = replace(
        settings(tmp_path),
        command="qwen-live",
        multi_project_count=3,
    )

    result = live.multi_project_multi_task_delivery_probe(
        config,
        tmp_path,
        "multi-project-probe",
    )

    assert result["projects"] == 3
    assert result["tasks"] == 6
    assert result["recoveries"] == 3
    assert result["runner_launches"] == 9
    assert result["merge_commits"] == 6
    assert len(set(result["project_paths"])) == 3
    report = json.loads((tmp_path / "multi-project-probe" / "result.json").read_text(encoding="utf-8"))
    assert report["merge_commits"] == 6
    assert [row["recovery_base_sha"] for row in report["project_results"]] == ["base-1", "base-2", "base-3"]
    assert all(row["conflict_files"] == ["shared.txt"] for row in report["project_results"])
    assert len(calls) == 3
    assert all("--json" in command for command in calls)
    assert all("--cleanup" in command for command in calls)
    assert all(
        command[command.index("--qwen-command") + 1] == "qwen-live"
        for command in calls
    )


def test_multi_project_delivery_probe_retains_failure_header(tmp_path, monkeypatch):
    demo = tmp_path / "live_qwen_demo.py"
    demo.touch()
    monkeypatch.setattr(live, "LIVE_CONCURRENT_CONFLICT_DEMO", demo)

    def failed_run(command, **_kwargs):
        stderr = "[FAIL] Recovery launch failed\n" + "log output\n" * 700 + "last event"
        return subprocess.CompletedProcess(command, 1, "", stderr)

    monkeypatch.setattr(live.subprocess, "run", failed_run)
    with pytest.raises(RuntimeError) as error:
        live.multi_project_multi_task_delivery_probe(
            settings(tmp_path), tmp_path, "multi-project-probe", project_count=2
        )

    assert "[FAIL] Recovery launch failed" in str(error.value)
    assert "last event" in str(error.value)


def test_batch_gates_forward_live_probe_selector_arguments():
    root = Path(__file__).resolve().parents[1]
    for name in ("qwen_live_reliability_24h.bat", "qwen_live_reliability_0_5h.bat"):
        text = (root / "tool" / name).read_text(encoding="utf-8")
        assert "%*" in text


@pytest.mark.parametrize(
    ("prefix", "suffix"),
    [
        (b"", ""),
        (b"", "\n"),
        (b"", "\r\n"),
        (b"\xef\xbb\xbf", ""),
        (b"\xef\xbb\xbf", "\n"),
        (b"\xef\xbb\xbf", "\r\n"),
    ],
)
def test_api_recovery_validator_accepts_only_bom_and_line_ending_variants(
    tmp_path: Path,
    prefix: bytes,
    suffix: str,
):
    project = tmp_path / "project"
    project.mkdir()
    (project / "health.txt").write_bytes(prefix + (live.EXPECTED + suffix).encode("utf-8"))
    validator = project / "validation.py"
    validator.write_text(live.API_RECOVERY_VALIDATOR, encoding="utf-8")

    completed = subprocess.run(
        [
            sys.executable,
            str(validator),
            "--project-root",
            str(project),
            "--state-file",
            str(project / "state.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0
    assert "VALIDATION_PASSED" in completed.stdout


def test_api_recovery_validator_rejects_other_content_with_diagnostics(
    tmp_path: Path,
):
    project = tmp_path / "project"
    project.mkdir()
    (project / "health.txt").write_text(live.EXPECTED + " WRONG", encoding="utf-8")
    validator = project / "validation.py"
    validator.write_text(live.API_RECOVERY_VALIDATOR, encoding="utf-8")

    completed = subprocess.run(
        [
            sys.executable,
            str(validator),
            "--project-root",
            str(project),
            "--state-file",
            str(project / "state.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 1
    assert "actual=" in completed.stdout
    assert "bytes=" in completed.stdout


def test_assert_completed_can_use_recovery_byte_contract_without_relaxing_default(
    tmp_path: Path,
):
    project = tmp_path / "project"
    work = project / ".ai-task-runner"
    debug = work / "debug"
    debug.mkdir(parents=True)
    (work / "state.json").write_text(
        '{"completed": true, "stage": "completed"}',
        encoding="utf-8",
    )
    (work / "log.txt").write_text("ok", encoding="utf-8")
    (debug / "last-prompt.txt").write_text("prompt", encoding="utf-8")
    (debug / "last-result.txt").write_text("result", encoding="utf-8")
    (project / "health.txt").write_bytes(
        b"\xef\xbb\xbf" + live.EXPECTED.encode("utf-8")
    )

    live.assert_completed(
        project,
        0,
        accepted_bytes=live.API_RECOVERY_ALLOWED_BYTES,
    )
    with pytest.raises(RuntimeError, match="validator passed but health.txt is incorrect"):
        live.assert_completed(project, 0)


def test_strict_live_validator_still_rejects_utf8_bom(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "health.txt").write_bytes(
        b"\xef\xbb\xbf" + live.EXPECTED.encode("utf-8")
    )
    validator = project / "validation.py"
    validator.write_text(live.VALIDATOR, encoding="utf-8")

    completed = subprocess.run(
        [
            sys.executable,
            str(validator),
            "--project-root",
            str(project),
            "--state-file",
            str(project / "state.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 1
    assert "content mismatch" in completed.stdout


def test_strict_live_validator_still_rejects_trailing_newline(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "health.txt").write_text(live.EXPECTED + "\n", encoding="utf-8")
    validator = project / "validation.py"
    validator.write_text(live.VALIDATOR, encoding="utf-8")

    completed = subprocess.run(
        [
            sys.executable,
            str(validator),
            "--project-root",
            str(project),
            "--state-file",
            str(project / "state.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 1
    assert "content mismatch" in completed.stdout


def test_api_recovery_validator_allows_only_line_ending_variants_and_reports_bytes(tmp_path: Path):
    validator = tmp_path / "validation.py"
    validator.write_text(live.API_RECOVERY_VALIDATOR, encoding="utf-8")
    state = tmp_path / "state.json"
    state.write_text("{}", encoding="utf-8")
    target = tmp_path / "health.txt"

    for content in live.API_RECOVERY_ALLOWED_BYTES:
        target.write_bytes(content)
        result = subprocess.run(
            [
                sys.executable,
                str(validator),
                "--project-root",
                str(tmp_path),
                "--state-file",
                str(state),
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0
        assert "VALIDATION_PASSED" in result.stdout

    target.write_bytes((live.EXPECTED + " wrong").encode("utf-8"))
    result = subprocess.run(
        [
            sys.executable,
            str(validator),
            "--project-root",
            str(tmp_path),
            "--state-file",
            str(state),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert "content mismatch" in result.stdout
    assert "actual=" in result.stdout
    assert "bytes=" in result.stdout


def test_api_recovery_fixture_routes_semantic_validation_fail_back_to_execute():
    from runner.workflow.loader import load_workflow
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        project = Path(directory)
        workflow, _armed, _active = live._prepare_api_recovery_fixture(project)
        loaded = {str(item["name"]): item for item in load_workflow(workflow)}

    assert loaded["validate_file"]["routes"] == {"fail": "execute"}


def test_api_recovery_probe_bounds_semantic_recovery_cycles():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("def api_recovery_probe")
    end = source.index("\ndef _require_recovery_backoff_cap", start)
    block = source[start:end]

    # Four initial stages consume cycles 1-4. A validate FAIL must still have
    # budget to execute -> validate again; keep two bounded repair rounds.
    assert live.API_RECOVERY_MAX_CYCLES == 8
    assert "max_cycles=API_RECOVERY_MAX_CYCLES" in block


def test_dynamic_session_policy_allows_only_controlled_rotation(tmp_path):
    project = tmp_path / "project"
    work = project / ".ai-task-runner"
    work.mkdir(parents=True)
    events = [
        {
            "type": "model.prompt",
            "session": "session-a",
            "session_mode": "resume",
        },
        {
            "type": "runner.recovery",
            "action": "retry",
            "retry": 2,
            "retry_mode": "recover",
        },
        {
            "type": "runner.session",
            "action": "fresh",
            "previous_session": "session-a",
        },
    ]
    (work / "log.txt").write_text(
        "\n".join(json.dumps(item) for item in events) + "\n",
        encoding="utf-8",
    )

    live._assert_session_reuse_or_controlled_rotation(
        project,
        "main_role",
        ["session-a", "session-b"],
        "main",
    )


def test_dynamic_session_policy_rejects_unproven_rotation(tmp_path):
    project = tmp_path / "project"
    work = project / ".ai-task-runner"
    work.mkdir(parents=True)
    (work / "log.txt").write_text("", encoding="utf-8")

    with pytest.raises(RuntimeError, match="without controlled recovery"):
        live._assert_session_reuse_or_controlled_rotation(
            project,
            "main_role",
            ["session-a", "session-b"],
            "main",
        )


def test_custom_dynamic_workflow_has_no_route_to_generated_child_name():
    from runner.workflow.loader import load_workflow
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        workflow = Path(directory) / "custom.yaml"
        workflow.write_text(live.CUSTOM_DYNAMIC_WORKFLOW, encoding="utf-8")
        loaded = {str(item["name"]): item for item in load_workflow(workflow)}

    assert "routes" not in loaded["validate_file"]


def test_api_recovery_fail_route_is_scoped_to_api_fixture():
    from runner.workflow.loader import load_workflow
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        project = root / "api"
        project.mkdir()
        api_workflow, _armed, _active = live._prepare_api_recovery_fixture(project)
        api_loaded = {
            str(item["name"]): item for item in load_workflow(api_workflow)
        }

        custom_workflow = root / "custom.yaml"
        custom_workflow.write_text(
            live.CUSTOM_DYNAMIC_WORKFLOW,
            encoding="utf-8",
        )
        custom_loaded = {
            str(item["name"]): item for item in load_workflow(custom_workflow)
        }

    assert api_loaded["validate_file"]["routes"] == {"fail": "execute"}
    assert "routes" not in custom_loaded["validate_file"]


def test_validator_failure_routing_uses_durable_stage_event_order_not_bounded_trace():
    source = Path(live.__file__).read_text(encoding="utf-8")
    start = source.index("def validator_failure_routing_probe")
    end = source.index("\ndef file_protection_probe", start)
    block = source[start:end]

    assert "validator_fail_index = next(" in block
    assert 'event.get("stage") == "validate_file"' in block
    assert 'event.get("result") == "fail"' in block
    assert "planning_restart_index = next(" in block
    assert 'event.get("stage") == "planning"' in block
    assert "transition_history" not in block



def test_validator_failure_fixture_ignores_execution_stage_invocation(tmp_path, monkeypatch):
    class FixtureChecked(Exception):
        pass

    def check_fixture(*args, **kwargs):
        project = tmp_path / "validator-failure-routing-probe"
        marker = tmp_path / "_harness-control" / "validator-first-value.txt"
        target = project / "route.txt"
        target.write_text(live.ROUTING_INITIAL, encoding="utf-8")
        state = project / ".ai-task-runner" / "state.json"
        state.parent.mkdir()
        command = [sys.executable, str(project / "validation.py"),
                   "--project-root", str(project), "--state-file", str(state)]

        state.write_text(json.dumps({"stage": "executing"}), encoding="utf-8")
        early = subprocess.run(command, capture_output=True, text=True, timeout=10)
        assert early.returncode == 2
        assert not marker.exists()

        state.write_text(json.dumps({"stage": "validating"}), encoding="utf-8")
        initial = subprocess.run(command, capture_output=True, text=True, timeout=10)
        assert initial.returncode == 1
        assert "VALIDATION_FAILED" in initial.stdout
        assert marker.read_text(encoding="utf-8") == live.ROUTING_INITIAL

        target.write_text(live.ROUTING_FINAL, encoding="utf-8")
        final = subprocess.run(command, capture_output=True, text=True, timeout=10)
        assert final.returncode == 0
        assert "VALIDATION_PASSED" in final.stdout
        raise FixtureChecked

    monkeypatch.setattr(live, "run_command", check_fixture)
    with pytest.raises(FixtureChecked):
        live.validator_failure_routing_probe(settings(tmp_path), tmp_path)


def test_max_cycle_supervisor_preflight_runs_real_cli_without_resume_loop(tmp_path: Path):
    config = replace(
        settings(tmp_path),
        command=_fake_qwen_command(tmp_path),
        run_timeout=30,
        agent_timeout=10,
        planning_timeout=10,
    )

    live.max_cycle_supervisor_preflight(config, tmp_path)

    project = tmp_path / "max-cycle-supervisor-preflight"
    state = live.read_state(project)
    assert state["stage"] == "max_cycles_exhausted"
    assert state["completed"] is False
    assert not (project / ".ai-task-runner" / "runner-process.json").exists()
    assert not (project / ".ai-task-runner" / "run.lock").exists()
    assert not (project / ".ai-task-runner" / "worker-heartbeat").exists()


def test_loop_detection_probe_includes_supervisor_semantic_stop_preflight():
    source = Path(live.__file__).read_text(encoding="utf-8")
    assert "max_cycle_supervisor_preflight(settings, run_root)" in source
    assert "Supervisor restarted an exhausted semantic loop" in source
    assert "runner.retry" in source
