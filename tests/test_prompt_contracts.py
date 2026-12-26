from pathlib import Path

import pytest

from runner.errors import RunnerError
from runner.prompting import PROMPT_CONTEXT_KEYS, PROMPT_ROOT, prompt_variables, render_prompt
from runner.utils import io_path

SYSTEM_ONLY_KEYS = {"plugin_rules"}
ALLOWED_PROMPT_KEYS = PROMPT_CONTEXT_KEYS | SYSTEM_ONLY_KEYS


def test_all_bundled_prompt_variables_use_managed_contract():
    unknown: dict[str, set[str]] = {}
    for path in PROMPT_ROOT.rglob("*.md"):
        variables = prompt_variables(str(path))
        extra = variables - ALLOWED_PROMPT_KEYS
        if extra:
            unknown[path.relative_to(PROMPT_ROOT).as_posix()] = extra
    assert unknown == {}


def test_prompt_templates_do_not_reference_runtime_internal_objects():
    forbidden = {"state", "args", "scratch", "config"}
    offenders = {}
    for path in PROMPT_ROOT.rglob("*.md"):
        used = prompt_variables(str(path)) & forbidden
        if used:
            offenders[path.relative_to(PROMPT_ROOT).as_posix()] = used
    assert offenders == {}


def test_prompt_templates_use_only_jinja_variable_syntax():
    offenders = []
    for path in PROMPT_ROOT.rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        if "$goal" in text or "$root" in text or "$planning_" in text:
            offenders.append(path.relative_to(PROMPT_ROOT).as_posix())
    assert offenders == []


def test_strict_undefined_fails_fast(tmp_path):
    template = tmp_path / "bad.md"
    template.write_text("{{ missing_value }}", encoding="utf-8")
    with pytest.raises(RunnerError, match="missing_value"):
        render_prompt(str(template), {})


def test_frozen_prompt_can_be_rendered_and_inspected_under_deep_worktree(tmp_path):
    resources = tmp_path
    for index in range(7):
        resources /= f"worktree-{index}-" + "x" * 34
    template = resources / "frozen.md"
    assert len(str(template)) > 260
    io_path(resources).mkdir(parents=True)
    io_path(template).write_text("Verify {{ goal }}.", encoding="utf-8")

    assert render_prompt(str(template), {"goal": "delivery"}) == "Verify delivery."
    assert prompt_variables(str(template)) == {"goal"}


def test_review_prompt_and_protocol_split_role_from_shared_control():
    from runner.prompting import REVIEW_PROTOCOL

    review = (PROMPT_ROOT / "common" / "review.md").read_text(encoding="utf-8")

    assert "current TODO only" in review
    assert "adequate evidence" in review
    assert "Runner shared control" in review
    assert "Do not repeat a previous missing item if it is now satisfied" in review
    assert "Do not modify, repair, write, edit" in REVIEW_PROTOCOL
    assert "Do not inspect workflow, Runner state, prompts, or validator implementation" in REVIEW_PROTOCOL
    assert "Do not repeat the same successful read/tool call" in REVIEW_PROTOCOL
    assert "If a repeated read reports `Unchanged`" in REVIEW_PROTOCOL
    assert "Do not fail for style preferences" in REVIEW_PROTOCOL


def test_immutable_protocols_own_structured_contracts():
    from runner.prompting import (
        PLAN_PROTOCOL, REVIEW_PROTOCOL, VALIDATION_PROTOCOL, STRUCTURED_RETRY_PROTOCOL,
    )

    assert "RUNNER_IMMUTABLE_PLAN_PROTOCOL" in PLAN_PROTOCOL
    assert '"tasks"' in PLAN_PROTOCOL
    assert "Complex, cross-file, cross-module, cross-project" in PLAN_PROTOCOL
    assert "If a repeated read reports `Unchanged`" in PLAN_PROTOCOL
    assert "An empty search result is evidence about the searched scope" in PLAN_PROTOCOL
    assert "RUNNER_IMMUTABLE_REVIEW_PROTOCOL" in REVIEW_PROTOCOL
    assert '"completed"' in REVIEW_PROTOCOL
    assert "RUNNER_IMMUTABLE_VALIDATION_PROTOCOL" in VALIDATION_PROTOCOL
    assert '"passed"' in VALIDATION_PROTOCOL
    assert "If a repeated read reports `Unchanged`" in VALIDATION_PROTOCOL
    assert "RUNNER_IMMUTABLE_STRUCTURED_RETRY" in STRUCTURED_RETRY_PROTOCOL
    assert "never invent a missing item" in STRUCTURED_RETRY_PROTOCOL.lower()

def test_ai_validator_prompt_mode_is_injected_by_stage():
    prompt = (PROMPT_ROOT / "common" / "ai_validator.md").read_text(encoding="utf-8")

    assert "Final validation. This is a fresh independent session." in prompt
    assert "coverage evidence" in prompt
    assert "write small temporary verification scripts" not in prompt
    assert "read-only" not in prompt


def test_planning_contract_is_code_owned_and_duplicate_task_rules_are_removed():
    from runner.prompting import PLAN_PROTOCOL

    assert "observable deliverable" in PLAN_PROTOCOL
    assert "acceptance criteria" in PLAN_PROTOCOL
    assert "Runner owns orchestration" in PLAN_PROTOCOL
    assert not (PROMPT_ROOT / "plan_task_rules.md").exists()


def test_ai_validator_stage_always_injects_run_level_validation_resource():
    from types import SimpleNamespace
    from runner.workflow.stages import AIValidatorStage, AIValidatorStageSpec

    stage = AIValidatorStage(AIValidatorStageSpec(name="validate_ai"))
    ctx = SimpleNamespace(config=SimpleNamespace(ai_validator_prompt="CHECK_MAGIC_BUSINESS_RULE", ai_validator_yolo=False))
    custom_template_output = "Custom validator template that forgot validation.instructions."
    rendered = stage._augment_rendered_prompt(ctx, custom_template_output)

    assert "CHECK_MAGIC_BUSINESS_RULE" in rendered
    assert "Runner final validation mode: read-only" in rendered
    assert "Runner-provided AI validation resource (required):" in rendered
    assert stage._augment_rendered_prompt(ctx, rendered) == rendered


def test_ai_validator_stage_injects_yolo_validation_mode():
    from types import SimpleNamespace
    from runner.workflow.stages import AIValidatorStage, AIValidatorStageSpec

    stage = AIValidatorStage(AIValidatorStageSpec(name="validate_ai", ai_validator_yolo=True))
    ctx = SimpleNamespace(config=SimpleNamespace(ai_validator_prompt="", ai_validator_yolo=False))
    rendered = stage._augment_rendered_prompt(ctx, "Validator template")

    assert "Runner final validation mode: YOLO verification is enabled" in rendered
    assert "write small temporary verification scripts" in rendered
    assert "execute build/code/test commands" in rendered
    assert "coverage validation" in rendered
    assert "Do not create scratch files beside project files" in rendered


def test_shared_stage_control_has_only_continue_retry_recover_modes():
    from types import SimpleNamespace
    from runner.workflow.stages.base_stage import BaseStage, BaseStageSpec
    from runner.workflow.stages import StageExecution, StageResult

    stage = BaseStage(BaseStageSpec(name="execute", prompt="common/execution.md"))
    task = SimpleNamespace(last_review=None)
    state = SimpleNamespace(validator_output="", tasks=[task], current=0)
    client = SimpleNamespace(session_id="session-1")
    ctx = SimpleNamespace(
        execution=StageExecution(),
        task=task,
        state=state,
        scratch={"prompt_contracts": {"execute": ("common/execution.md", "session-1")}},
    )

    review_failure = StageResult(
        "review",
        "fail",
        data={
            "completed": False,
            "reason": "missing check",
            "missing_items": ["x"],
        },
        kind="review",
    )
    continued = stage._shared_control_prompt(ctx, review_failure, client)
    assert "mode: continue" in continued
    assert "mode: repair" not in continued
    assert "feedback:" in continued
    assert "Review: missing check" in continued

    ctx.execution = StageExecution(attempt=2, retry_mode="retry", previous_error="boom")
    retried = stage._shared_control_prompt(ctx, None, client)
    assert "mode: retry" in retried
    assert "previous_error: boom" in retried

    ctx.execution = StageExecution(attempt=3, retry_mode="recover", previous_error="crash")
    recovered = stage._shared_control_prompt(ctx, None, SimpleNamespace(session_id=""))
    assert "mode: recover" in recovered
    assert "same_session: false" in recovered
    assert "if the Stage needs evidence that is missing" in recovered


def test_prompt_contract_memory_is_bounded_per_static_prompt_identity():
    from types import SimpleNamespace
    from runner.workflow.stages.base_stage import BaseStage, BaseStageSpec

    scratch = {}
    first = BaseStage(BaseStageSpec(name="worker_a", prompt="common/execution.md"))
    second = BaseStage(BaseStageSpec(name="worker_b", prompt="common/execution.md"))
    ctx = SimpleNamespace(scratch=scratch)

    client = SimpleNamespace(session_id="")
    for index in range(100):
        client.session_id = f"session-{index}"
        first._remember_prompt(ctx, client)

    client.session_id = "other-session"
    second._remember_prompt(ctx, client)

    assert scratch["prompt_contracts"] == {
        ("generic", "common/execution.md", "", "", ""): "other-session",
    }


def test_obsolete_alternate_stage_prompts_are_removed():
    forbidden = {
        "execution_continue.md",
        "review_continue.md",
        "plan_finalize_same_session.md",
        "planning_rules.md",
    }
    assert not any(path.name in forbidden for path in PROMPT_ROOT.rglob("*.md"))


def test_plan_stage_uses_plan_wire_protocol_before_dynamic_expansion():
    from runner.workflow.stages import PlanStage, PlanStageSpec

    stage = PlanStage(PlanStageSpec(name="planning"))
    prompt = stage._with_immutable_protocol("Plan work.")

    assert "[RUNNER_IMMUTABLE_PLAN_PROTOCOL]" in prompt
    assert "[RUNNER_IMMUTABLE_DYNAMIC_TASKS_PROTOCOL]" not in prompt
    assert stage.result_kind == "tasks"
    assert stage.protocol_kind == "plan_tasks"



def test_save_prompt_validates_jinja_and_expected_hash(tmp_path):
    from runner.prompting import save_prompt
    from runner.resources import read_text

    prompt = tmp_path / "editable.md"
    first_hash = save_prompt(prompt, "Hello {{ goal }}\n")
    assert read_text(prompt) == ("Hello {{ goal }}\n", first_hash)

    second_hash = save_prompt(
        prompt,
        "Updated {{ project.root }}\n",
        expected_hash=first_hash,
    )
    assert second_hash != first_hash
    assert prompt.read_text(encoding="utf-8") == "Updated {{ project.root }}\n"

    with pytest.raises(RunnerError, match="resource changed since it was read"):
        save_prompt(prompt, "stale write", expected_hash=first_hash)

    with pytest.raises(RunnerError, match="invalid prompt template"):
        save_prompt(prompt, "{% if goal %}missing endif")
    assert prompt.read_text(encoding="utf-8") == "Updated {{ project.root }}\n"
