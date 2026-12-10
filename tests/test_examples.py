from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from docs.validator_templates.validator_interface import ValidatorReport
from filesystem_paths import io_path
from runner.config.runtime import RuntimeConfig
from runner.script import load_yaml_script
from runner.script import build_script_item_config

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
EXPECTED = {
    "01_basic_command_validator",
    "02_validator_reroute_cycle",
    "03_ai_validator_voting",
    "04_mixed_validation",
    "05_ai_quality_gate",
    "06_yaml_driven_tool",
    "07_blackbox_medium",
    "08_config_driven_data_pipeline",
    "09_config_environment_auditor",
    "10_skill_prompt_review_workflow",
    "11_regression_workflow_demo",
}


@pytest.mark.skipif(os.name != "nt", reason="Windows path limit")
def test_example_validator_report_supports_long_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_TASK_RUNNER_WORK_DIR", raising=False)
    project = tmp_path
    while len(str(project)) < 215:
        project /= "worktree-" + "x" * 21
    io_path(project).mkdir(parents=True)
    report = ValidatorReport(project)

    assert report.finish() == 0
    summary = report.report_dir / "summary.txt"
    assert len(str(summary)) > 260
    assert "VALIDATION_PASSED" in io_path(summary).read_text(encoding="utf-8")


def test_example_inventory_and_batch_launcher():
    available = {p.name for p in EXAMPLES.iterdir() if p.is_dir()}
    assert EXPECTED <= available
    assert (EXAMPLES / "examples.yaml").is_file()
    assert (EXAMPLES / "run_examples.bat").is_file()
    for name in EXPECTED:
        folder = EXAMPLES / name
        assert (folder / "project").is_dir()
        project = folder / "project"
        assert (project / "prompt.md").is_file()
        assert (project / ".ai-task-runner.yaml").is_file()
        assert (folder / "run_example.bat").is_file()


def test_example_python_files_compile():
    files = sorted(EXAMPLES.rglob("*.py"))
    assert files
    for path in files:
        subprocess.run(
            [sys.executable, "-m", "py_compile", str(path)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


def test_examples_yaml_runs_01_to_11_with_per_item_project_roots():
    script = EXAMPLES / "examples.yaml"
    data = yaml.safe_load(script.read_text(encoding="utf-8"))
    assert isinstance(data, list) and len(data) == 11
    for index, item in enumerate(data, 1):
        prefix = f"{index:02d}_"
        goal_file = item.get("goal_file")
        assert isinstance(goal_file, str) and goal_file.strip()
        assert (EXAMPLES / goal_file).is_file()
        project_root = item.get("project_root")
        assert isinstance(project_root, str) and Path(project_root).parent.name.startswith(prefix)
        assert (EXAMPLES / project_root).is_dir()
        validator = item.get("validator")
        assert isinstance(validator, str) and validator.strip()
        if validator != "ai":
            assert (EXAMPLES / validator).is_file()
    assert data[2]["validator"] == "ai" and data[2]["ai_validator_count"] == 3
    for item in [data[2], data[3], data[4], data[7], data[8]]:
        assert item["ai_validator_count"] == 3
        assert "ai_validator_prompt" not in item
        prompt_file = item.get("ai_validator_prompt_file")
        assert isinstance(prompt_file, str) and (EXAMPLES / prompt_file).is_file()
    assert data[9]["workflow_file"] == "../runner/assets/workflows/ralphy_ai_validate.yaml"
    assert (EXAMPLES / data[9]["workflow_file"]).is_file()

    items = load_yaml_script(script)
    config = RuntimeConfig(project_root=str(EXAMPLES), script=str(script))
    workflow = build_script_item_config(config, items[9], 10).workflow
    assert [stage["name"] for stage in workflow] == ["ralphy", "validate_ai"]
    assert workflow[0]["session_policy"] == "fresh"
    assert workflow[1]["session_policy"] == "fresh"
    assert workflow[1]["routes"] == {"fail": "ralphy"}
    assert data[10]["workflow_file"] == "11_regression_workflow_demo/workflow.yaml"
    assert data[10]["validator"] == "ai"
    assert (EXAMPLES / data[10]["workflow_file"]).is_file()
    regression = build_script_item_config(config, items[10], 11).workflow
    assert [stage["name"] for stage in regression] == [
        "project_discovery",
        "review_project_discovery",
        "project_documentation",
        "challenge_review_project_documentation",
        "review_project_documentation",
        "e2e_spec_generation",
        "challenge_review_e2e_spec",
        "review_e2e_spec",
        "verification_design",
        "review_verification_design",
        "regression_dsl_generation",
        "review_regression_dsl",
        "execution_qualification",
        "review_execution_qualification",
        "final_ai_validation",
    ]
    assert [stage.get("label", "") for stage in regression] == [
        "Project Discovery", "Review Project Discovery",
        "Project Documentation", "Challenge Review Project Documentation", "Review Project Documentation",
        "E2E SPEC Generation", "Challenge Review E2E SPEC", "Review E2E SPEC",
        "Verification Design", "Review Verification Design",
        "Regression DSL Generation", "Review Regression DSL",
        "Regression Execution & Qualification", "Review Execution & Qualification",
        "Final AI Validation",
    ]
    routed = {
        stage["name"]: stage.get("routes", {})
        for stage in regression
        if stage.get("routes")
    }
    assert routed["review_project_discovery"] == {"fail": "project_discovery"}
    assert routed["challenge_review_project_documentation"] == {"fail": "project_documentation"}
    assert routed["review_project_documentation"] == {"fail": "project_documentation"}
    assert routed["challenge_review_e2e_spec"] == {"fail": "e2e_spec_generation"}
    assert routed["review_e2e_spec"] == {"fail": "e2e_spec_generation"}
    assert routed["review_verification_design"] == {"fail": "verification_design"}
    assert routed["review_regression_dsl"] == {"fail": "regression_dsl_generation"}
    assert routed["review_execution_qualification"] == {"fail": "execution_qualification"}
    assert routed["final_ai_validation"] == {"fail": "execution_qualification"}


def test_latest_custom_workflow_uses_python_task_producer():
    from runner.workflow.loader import load_workflow

    workflow = load_workflow(EXAMPLES / "custom_workflow_latest.yaml")
    assert [stage["name"] for stage in workflow] == ["discover_tasks", "done"]
    assert workflow[0]["type"] == "command"
    assert workflow[0]["produces"] == "tasks"
    assert workflow[1]["type"] == "command"
    producer = (EXAMPLES / "custom_task_producer.py").read_text(encoding="utf-8")
    assert '"stages"' in producer
    assert '"profile": "execute"' in producer
    assert '"profile": "review"' in producer
    assert '"task_complete": True' in producer


def test_validation_modes_example_maps_to_builtin_workflows():
    script = EXAMPLES / "validation_modes.yaml"
    items = load_yaml_script(script)
    config = RuntimeConfig(project_root=str(EXAMPLES), script=str(script))

    workflows = [
        [stage["name"] for stage in build_script_item_config(config, item, index).workflow]
        for index, item in enumerate(items, 1)
    ]

    assert workflows == [
        ["planning", "validate_file"],
        ["planning", "validate_ai"],
        ["planning", "validate_file", "validate_ai"],
    ]
    assert all("workflow_file" not in item for item in yaml.safe_load(script.read_text()))


def run_validator(name: str) -> subprocess.CompletedProcess[str]:
    folder = EXAMPLES / name
    return subprocess.run(
        [
            sys.executable,
            str(folder / "project" / "validation.py"),
            "--project-root",
            str(folder / "project"),
            "--state-file",
            str(folder / "unused-state.json"),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=30,
    )


def test_starter_states_match_example_purpose():
    # These cases intentionally start incomplete or broken so the Runner has work to do.
    for name in (
        "01_basic_command_validator",
        "02_validator_reroute_cycle",
        "04_mixed_validation",
        "06_yaml_driven_tool",
        "07_blackbox_medium",
        "08_config_driven_data_pipeline",
        "09_config_environment_auditor",
        "10_skill_prompt_review_workflow",
    ):
        result = run_validator(name)
        assert result.returncode != 0, f"starter unexpectedly passed: {name}\n{result.stdout}"
        assert "VALIDATION_FAILED" in result.stdout

    # Example 05 deliberately hard-passes first; its AI semantic gate should catch the sample-specific starter.
    result = run_validator("05_ai_quality_gate")
    assert result.returncode == 0, result.stdout
    assert "VALIDATION_PASSED" in result.stdout


def test_ai_examples_have_visible_custom_prompts():
    for name in ("03_ai_validator_voting", "04_mixed_validation", "05_ai_quality_gate"):
        text = (EXAMPLES / name / "project" / "ai_validation.md").read_text(encoding="utf-8")
        assert len(text.splitlines()) >= 3


def test_blackbox_medium_validator_does_not_inspect_implementation_structure():
    text = (EXAMPLES / "07_blackbox_medium" / "project" / "validation.py").read_text(encoding="utf-8")
    assert "ast." not in text
    assert "inspect." not in text
    assert "class " not in text
    assert "line count" not in text.lower()
    assert "rglob(" not in text


def test_smoke_validators_keep_local_interface_contract():
    entries = []
    for path in (ROOT / "smoke").rglob("*.py"):
        if path.name in {"validator_interface.py", "common.py"}:
            continue
        if path.name in {"validator.py", "validation.py"} or path.name.endswith("_validator.py"):
            entries.append(path)
    assert entries
    for path in entries:
        text = path.read_text(encoding="utf-8")
        assert "validator_interface import" in text, path
        assert "ValidatorReport" in text, path
        assert (path.parent / "validator_interface.py").is_file(), path


def test_smoke_validator_interfaces_provide_actionable_json_diagnostics():
    interfaces = sorted((ROOT / "smoke").rglob("validator_interface.py"))
    assert interfaces
    for path in interfaces:
        text = path.read_text(encoding="utf-8")
        assert "def parse_json(" in text, path
        assert "traceback.format_exc" in text, path


def test_todo_cli_validator_checks_state_after_each_mutation():
    text = (ROOT / "smoke" / "qwen_todo_cli" / "validator.py").read_text(encoding="utf-8")
    assert "read_state(root,db,'after '+" in text
    assert "CLI list and stored JSON differ" in text


def test_python_example_validators_use_shared_validator_report():
    validators = sorted((EXAMPLES).glob("*/project/validation.py"))
    assert validators
    for path in validators:
        text = path.read_text(encoding="utf-8")
        assert "from ai_task_runner_validator import ValidatorReport" in text, path
        assert "ValidatorReport(" in text, path
        assert ".finish()" in text, path
        assert "print('VALIDATION_PASSED')" not in text, path
        assert "print('VALIDATION_FAILED')" not in text, path


def test_example_project_policies_protect_control_files():
    for name in EXPECTED:
        project = EXAMPLES / name / "project"
        policy = yaml.safe_load((project / ".ai-task-runner.yaml").read_text(encoding="utf-8"))
        protected = set(policy.get("protected_paths", []))
        assert "prompt.md" in protected
        if (project / "validation.py").is_file():
            assert "validation.py" in protected
            assert "ai_task_runner_validator.py" in protected
        if (project / "ai_validation.md").is_file():
            assert "ai_validation.md" in protected


def test_executable_example_batches_do_not_use_deleted_runner_contracts():
    batch_files = [
        ROOT / "dryrunexample" / "run_dryrun.bat",
        *sorted((EXAMPLES).glob("**/*.bat")),
    ]
    forbidden = (
        "runner\\workflows\\",
        "--execution-mode",
        "--max-cycles",
        "--max-attempts",
        "--retry-wait",
        "--retry-max-wait",
        "--plan-only",
    )
    offenders = {}
    for path in batch_files:
        text = path.read_text(encoding="utf-8")
        hits = [token for token in forbidden if token in text]
        if hits:
            offenders[path.relative_to(ROOT).as_posix()] = hits
    assert offenders == {}


def test_regression_workflow_demo_mock_contract():
    result = subprocess.run(
        [sys.executable, str(EXAMPLES / "11_regression_workflow_demo" / "test_demo.py")],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90,
    )
    assert result.returncode == 0, result.stdout
    assert "PASS regression workflow demo" in result.stdout


def test_example_temp_runner_copies_only_selected_example_and_preserves_source(tmp_path, monkeypatch):
    from tool import example_temp_runner

    monkeypatch.setenv("AI_TASK_RUNNER_EXAMPLE_TEMP", str(tmp_path))
    original = EXAMPLES / "11_regression_workflow_demo" / "project" / "src" / "calculator.py"
    before = original.read_bytes()
    workspace = example_temp_runner._new_workspace()
    script = example_temp_runner._prepare_script(workspace, "11_regression_workflow_demo")
    target = workspace / "examples" / "11_regression_workflow_demo" / "project" / "src" / "calculator.py"
    target.write_text("changed only in temporary workspace\n", encoding="utf-8")
    assert original.read_bytes() == before
    assert target.read_bytes() != before
    assert script.is_file()
    assert not (workspace / "runner").exists()
    assert not (workspace / "tool").exists()
    assert sorted(path.name for path in (workspace / "examples").iterdir() if path.is_dir()) == ["11_regression_workflow_demo"]


def test_example_temp_runner_defaults_to_repo_example_runs_with_short_workspace_name(tmp_path, monkeypatch):
    from tool import example_temp_runner

    source = tmp_path / "repo"
    examples = source / "examples"
    examples.mkdir(parents=True)
    (examples / "examples.yaml").write_text("[]", encoding="utf-8")
    monkeypatch.delenv("AI_TASK_RUNNER_EXAMPLE_TEMP", raising=False)
    monkeypatch.setattr(example_temp_runner, "SOURCE_ROOT", source)

    workspace = example_temp_runner._new_workspace()

    assert workspace.parent == source / ".example_runs"
    assert workspace.name.startswith("r-")
    assert len(workspace.name) <= 24
    assert (workspace / "examples").is_dir()


def test_example_temp_runner_override_is_exact_base_directory(tmp_path, monkeypatch):
    from tool import example_temp_runner

    override = tmp_path / "custom-runs"
    monkeypatch.setenv("AI_TASK_RUNNER_EXAMPLE_TEMP", str(override))
    workspace = example_temp_runner._new_workspace()
    assert workspace.parent == override.resolve()


def test_example_temp_runner_external_workflow_stays_on_source_repo(tmp_path, monkeypatch):
    from tool import example_temp_runner

    monkeypatch.setenv("AI_TASK_RUNNER_EXAMPLE_TEMP", str(tmp_path))
    workspace = example_temp_runner._new_workspace()
    script = example_temp_runner._prepare_script(workspace, "10_skill_prompt_review_workflow")
    data = yaml.safe_load(script.read_text(encoding="utf-8"))
    workflow = Path(data[0]["workflow_file"])
    assert workflow.is_absolute()
    assert workflow == (ROOT / "runner" / "assets" / "workflows" / "ralphy_ai_validate.yaml").resolve()
    assert not (workspace / "tool").exists()


def test_example_temp_runner_selects_regression_workflow(tmp_path, monkeypatch):
    from tool import example_temp_runner

    monkeypatch.setenv("AI_TASK_RUNNER_EXAMPLE_TEMP", str(tmp_path))
    workspace = example_temp_runner._new_workspace()
    selected = example_temp_runner._prepare_script(workspace, "11_regression_workflow_demo")
    data = yaml.safe_load(selected.read_text(encoding="utf-8"))
    assert len(data) == 1
    assert data[0]["project_root"] == "11_regression_workflow_demo/project"
    assert data[0]["workflow_file"] == "11_regression_workflow_demo/workflow.yaml"


def test_example_bats_use_shared_temp_runner():
    master = (EXAMPLES / "run_examples.bat").read_text(encoding="utf-8")
    assert "example_temp_runner.py" in master and "--all" in master
    for name in EXPECTED:
        text = (EXAMPLES / name / "run_example.bat").read_text(encoding="utf-8")
        assert "example_temp_runner.py" in text
        assert f'--example "{name}"' in text
