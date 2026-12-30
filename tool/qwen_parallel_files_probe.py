"""Exercise concurrent source deliveries through the live UI Task service."""
from __future__ import annotations

import ast
import io
import json
import runpy
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from process_launch import process_launch_options
from runner.agent.qwen import ensure_qwen_rules
from runner.workspace import is_technical_artifact
from tool.qwen_probe_write_guard import fixture_write_guard

FILES = {
    "sorting": ("bubble_sort.py", "Define bubble_sort(values) using adjacent swaps. Return a new "
                "ascending list. Preserve the input and handle empty lists, negatives and duplicates. "
                "Do not call sorted or list.sort."),
    "greeting": ("hello.py", 'The entire source should print exactly Hello, world! and a newline.'),
}

@dataclass(frozen=True)
class DeliveryCase:
    tasks: dict[str, tuple[str, str]]
    check: Callable[[Path, str], None]
    seed: dict[str, str] = field(default_factory=dict)
    finalize: Callable[[Path], None] | None = None
    conflict_file: str = ""


def _git(project: Path, *args: str) -> str:
    output = subprocess.check_output(["git", "-C", str(project), *args], encoding="utf-8", **process_launch_options())
    return output if "-z" in args else output.strip()


def _check_disjoint_file(project: Path, item: str) -> None:
    source = project / FILES[item][0]
    if item == "sorting":
        tree = ast.parse(source.read_text(encoding="utf-8"))
        if any((isinstance(node, ast.Name) and node.id == "sorted")
               or (isinstance(node, ast.Attribute) and node.attr == "sort") for node in ast.walk(tree)):
            raise ValueError("Use adjacent swaps rather than Python sorting helpers")
        bubble_sort = runpy.run_path(str(source))["bubble_sort"]
        for values in ([], [1], [3, -2, 3, 1], [5, 4, 3, 2, 1], [0, -1, -1]):
            original = values[:]
            if bubble_sort(values) != sorted(original) or values != original:
                raise ValueError(f"Bubble sort returned a wrong result or modified the input {original}")
    else:
        output = io.StringIO()
        with redirect_stdout(output):
            try:
                runpy.run_path(str(source), run_name="__main__")
            except SystemExit as exc:
                if exc.code not in (None, 0):
                    raise ValueError(f"Greeting exited with code {exc.code}") from exc
        if output.getvalue() != "Hello, world!\n":
            raise ValueError(f"Unexpected greeting: {output.getvalue()!r}")


def _check_added_function(project: Path, item: str) -> None:
    path = project / "shared.py"
    module = ast.parse(path.read_text(encoding="utf-8"))
    if sum(isinstance(node, ast.FunctionDef) and node.name == item for node in module.body) != 1:
        raise ValueError(f"Expected exactly one {item} function")
    namespace = runpy.run_path(str(path))
    expected = {"increment": (4, 0), "double": (6, -2)}[item]
    if tuple(namespace[item](value) for value in (3, -1)) != expected or namespace["identity"](3) != 3:
        raise ValueError(f"Incorrect {item} or changed identity")


def _check_format_change(project: Path, item: str) -> None:
    format_values = runpy.run_path(str(project / "shared.py"))["format_values"]
    if item == "normalize":
        actual = format_values([" b ", "", " c", "a "])
        if sorted(actual.split(", ")) != ["a", "b", "c"] or format_values(["", " "]) != "":
            raise ValueError("format_values must strip whitespace and omit blank entries")
    elif format_values(["b", "a", "b"]) != "a, b, b":
        raise ValueError("format_values must sort ascending and retain duplicates")


def _check_combined_format(project: Path) -> None:
    format_values = runpy.run_path(str(project / "shared.py"))["format_values"]
    if format_values([" z ", " ", " a", " B ", "a "]) != "B, a, a, z":
        raise ValueError("The integrated function must normalize before sorting")


CASES = {
    "disjoint": DeliveryCase(FILES, _check_disjoint_file),
    "same-file-new-functions": DeliveryCase(
        {
            "increment": ("shared.py", "Append def increment(value) after identity. Return value + 1."),
            "double": ("shared.py", "Append def double(value) after identity. Return value * 2."),
        },
        _check_added_function,
        seed={"shared.py": "def identity(value):\n    return value\n"},
        conflict_file="shared.py",
    ),
    "same-file-same-function": DeliveryCase(
        {
            "normalize": ("shared.py", "Replace the return expression of format_values to strip "
                          "each string and omit empty or whitespace-only entries."),
            "sort": ("shared.py", "Replace the return expression of format_values to sort strings "
                     "ascending, case-sensitively, preserving duplicates and the existing separator."),
        },
        _check_format_change,
        seed={"shared.py": 'def format_values(values):\n    return ", ".join(values)\n'},
        finalize=_check_combined_format,
        conflict_file="shared.py",
    ),
}


DELIVERABLE_CHECK_TIMEOUT = 10


def _check_deliverables(project: Path, variant: str, checked: list[str]) -> None:
    command = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "check-deliverables", variant, *checked]
    try:
        result = subprocess.run(command, cwd=project, capture_output=True, encoding="utf-8", errors="replace",
                                timeout=DELIVERABLE_CHECK_TIMEOUT, **process_launch_options())
    except subprocess.TimeoutExpired:
        names = ", ".join(checked)
        raise ValueError(
            f"Deliverable checks for {names} exceeded {DELIVERABLE_CHECK_TIMEOUT} seconds. "
            "Check that the submitted code terminates on all inputs, including duplicates."
        ) from None
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        raise ValueError(detail[-1] if detail else f"Deliverable checks exited with code {result.returncode}")


def _merge_checks(evidence: Path) -> list[dict]:
    log = evidence / "merge-checks.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


def _wait_for(predicate, deadline: float, detail: str):
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise TimeoutError(detail)


def _fixture_stage(action: str, item: str, target: str, probe: str, variant: str = "disjoint") -> None:
    evidence = Path(probe)
    project = Path.cwd().resolve()
    if action == "ready":
        (evidence / f"ready-{item}").touch()
        _wait_for((evidence / "start").is_file, time.monotonic() + 90, "Both Worktrees did not become ready")
        return
    merged = project == Path(target).resolve()
    if merged:
        _git(project, "rev-parse", "--verify", "MERGE_HEAD")
    case = CASES[variant]
    allowed_file = case.tasks[item][0]
    status = _git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
    unexpected = sorted(
        entry[3:] for entry in status.split("\0") if entry and entry[3:] != allowed_file
        and not (entry.startswith("?? ") and is_technical_artifact(entry[3:]))
    )
    if unexpected:
        raise ValueError(f"Change only {allowed_file} in the checkout root; remove unintended paths: {', '.join(unexpected)}")
    checks = _merge_checks(evidence)
    # A recovery Worktree starts above prior deliveries. An initial concurrent
    # Worktree still starts at the shared base and must validate its own work.
    ancestors = set(_git(project, "rev-list", "HEAD").splitlines()) if checks else set()
    previous_tasks = {check["item"] for check in checks if check["candidate"] in ancestors}
    checked = []
    for name, (filename, _) in case.tasks.items():
        if name == item or name in previous_tasks or (
            merged and not case.conflict_file and (project / filename).is_file()
        ):
            checked.append(name)
    _check_deliverables(project, variant, checked)
    print(f"PASS {', '.join(checked)}")
    if merged:
        with (evidence / "merge-checks.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({"item": item, "checked": checked, "head": _git(project, "rev-parse", "HEAD"),
                                  "candidate": _git(project, "rev-parse", "MERGE_HEAD")}) + "\n")


def _workflow(assets: Path, item: str, project: Path, evidence: Path, timeout: float, variant: str) -> Path:
    prompt = assets / "parallel-files.md"

    def command(action: str) -> list[str]:
        return ["{python}", str(Path(__file__).resolve()), "fixture", action, item, str(project), str(evidence), variant]

    path = assets / f"{item}.yaml"
    path.write_text(yaml.safe_dump({
        "stages": {
            "ready": {"type": "command", "command": command("ready"), "timeout": 100},
            "implement": {"type": "base", "mode": "write", "actor": "executor", "track_changes": True,
                          "session_policy": "fresh", "timeout": timeout, "prompt": prompt.name,
                          "instructions": "Use write_file or edit with the requested filename at the checkout root. "
                                          "Address validation feedback in the requested file. "
                                          "Keep the target checkout untouched. Preserve existing work. Do not use Git."},
            "validate": {"type": "command", "result_kind": "validation", "command": command("check"),
                         "routes": {"fail": "implement"}},
        },
        "flow": ["ready", "implement", "validate"],
    }), encoding="utf-8")
    return path


def _qwen_intervals(workspace: Path, qwen_command: str) -> list[tuple[float, float]]:
    started = {}
    intervals = []
    succeeded = False
    log = workspace / ".ai-task-runner" / "log.txt"
    for line in log.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("command") != Path(qwen_command).name:
            continue
        pid = event.get("pid")
        if event.get("type") == "runner.process.start":
            started[pid] = float(event["timestamp"])
        elif event.get("type") == "runner.process.exit" and pid in started:
            intervals.append((started.pop(pid), float(event["timestamp"])))
            succeeded |= event.get("return_code") == 0
    if not succeeded:
        raise RuntimeError(f"No successful Qwen CLI process recorded in {workspace}")
    return intervals


def run_probe(root: Path, timeout: float, qwen_command: str, *, variant: str = "disjoint") -> dict:
    root.mkdir(parents=True, exist_ok=False)
    project = root / "project"
    filenames = frozenset(filename for filename, _ in CASES[variant].tasks.values())
    # Shared-file cases also need to authorize the same file in later recovery Worktrees.
    task_files = {} if len(filenames) > 1 else None
    with fixture_write_guard(
        root / "qwen-profile", root / ".worktrees" / project.name, filenames, task_files=task_files,
    ) as writes:
        report = _run_fixture(root, timeout, qwen_command, variant, task_files)
    if not writes["allowed"]:
        raise RuntimeError("Qwen did not use the fixture's write guard")
    report["guarded_writes"] = writes
    (root / "result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def _run_fixture(
    root: Path, timeout: float, qwen_command: str, variant: str, task_files: dict[Path, str] | None,
) -> dict:
    from ui.server import UIState

    case = CASES[variant]
    project, app = root / "project", root / "app"
    project.mkdir()
    assets = app / "runner" / "assets" / "workflows"
    assets.mkdir(parents=True)
    (assets / "parallel-files.md").write_text(
        "{{ rules }}\n\n{{ goal }}\n\n{{ instructions }}\n",
        encoding="utf-8",
    )
    (app / "ai_task_runner.py").write_text(
        f"import runpy, sys\nsys.path.insert(0, {str(ROOT)!r})\n"
        f"sys.argv.extend(['--command', {qwen_command!r}])\n"
        f"runpy.run_path({str(ROOT / 'ai_task_runner.py')!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    _git(project, "init", "-b", "main")
    _git(project, "config", "user.name", "Runner Reliability Fixture")
    _git(project, "config", "user.email", "runner-test@example.invalid")
    ensure_qwen_rules(project)
    for filename, contents in case.seed.items():
        (project / filename).write_text(contents, encoding="utf-8")
    _git(project, "add", "QWEN.md", *case.seed)
    _git(project, "commit", "-m", "Parallel delivery fixture")
    base_sha = _git(project, "rev-parse", "HEAD")
    ui = UIState(app)
    ui.add_project(str(project))
    ui.project_preferences.update(project, {"agent": "qwen"})
    ui.global_settings.update({"execution": {"auto_merge_worktree": True}})

    def start(item: str) -> dict:
        asset = _workflow(assets, item, project, root, timeout, variant)
        filename, instruction = case.tasks[item]
        task = ui.tasks.create(project, {
            "title": item,
            "items": [{"title": item, "prompt": f"Edit only {filename}. {instruction}",
                       "project": str(project), "workspace": "worktree", "workflow": str(asset)}],
        }, request_id=f"create-{item}")
        return ui.task_runs.start(project, task["task_id"], request_id=f"start-{item}")

    deadline = time.monotonic() + max(180, timeout * 3)
    started = []
    try:
        with ThreadPoolExecutor(max_workers=len(case.tasks)) as pool:
            started = list(pool.map(start, case.tasks))
        workspaces = [row["run"]["workspace"] for row in started]
        if (len({ws["worktree_path"] for ws in workspaces}) != len(case.tasks)
                or any(ws["task_base_sha"] != base_sha for ws in workspaces)):
            raise RuntimeError("Tasks did not start in distinct Worktrees from one base")
        if task_files is not None:
            task_files.update(
                (Path(ws["project_root"]).resolve(), case.tasks[item][0])
                for item, ws in zip(case.tasks, workspaces, strict=True)
            )
        _wait_for(lambda: all((root / f"ready-{item}").is_file() for item in case.tasks),
                  deadline, "Concurrent Tasks did not reach the shared start")
        (root / "start").touch()

        def completed(task_id):
            task = ui.task_runs.get(project, task_id)
            run = task["run"]
            if (task["status"] in {"closed", "paused"} or run["phase"] == "waiting_target_clean"
                    or (run["workspace_result"] or {}).get("delivery_fallback")):
                return task
            return None

        recoveries = []
        for row in started:
            result = _wait_for(lambda: completed(row["task_id"]), deadline, "Task delivery timed out")
            run = result["run"]
            workspace_result = run["workspace_result"]
            if (result["status"] != "closed" or run["phase"] != "merged"
                    or workspace_result["merge"]["verdict"] != "PASS"):
                raise RuntimeError(f"{variant} delivery failed for {row['title']}: {run['phase']} {run['error']}")
            if result["merge_failure_count"]:
                failure = workspace_result.get("last_merge_failure", {})
                recovery = workspace_result.get("recovery", {})
                recovery_base = recovery.get("workspace", {}).get("task_base_sha")
                if (result["merge_failure_count"] != 1 or recovery.get("status") != "completed"
                        or failure.get("status") != "conflict"
                        or failure.get("conflict_files") != [case.conflict_file]
                        or not recovery_base or recovery_base != failure.get("target_head_sha")):
                    raise RuntimeError(f"Unexpected merge recovery for {row['title']}: {failure}")
                recoveries.append({"task": row["title"], "file": case.conflict_file, "base": recovery_base})
        checks = _merge_checks(root)
        if len(checks) != len(case.tasks) or set(checks[-1]["checked"]) != set(case.tasks):
            raise RuntimeError("The final merge candidate did not validate every deliverable")
        if len(recoveries) != bool(case.conflict_file):
            raise RuntimeError(f"Unexpected conflict count for {variant}: {recoveries}")
        if recoveries and recoveries[0]["base"] != _git(project, "rev-parse", "HEAD^1"):
            raise RuntimeError("Recovered delivery was not merged on the latest target")
        files = sorted(_git(project, "diff", "--name-only", base_sha, "HEAD").splitlines())
        commits = _git(project, "rev-list", "--merges", f"{base_sha}..HEAD").splitlines()
        if files != sorted({spec[0] for spec in case.tasks.values()}) or len(commits) != len(case.tasks):
            raise RuntimeError(f"Unexpected delivery diff or merge history: {files}, {commits}")
        attempts = [_qwen_intervals(Path(ws["project_root"]), qwen_command) for ws in workspaces]
        overlap = max(
            min(end for _, end in intervals) - max(begin for begin, _ in intervals)
            for intervals in product(*attempts)
        )
        if overlap <= 0:
            raise RuntimeError("Qwen CLI processes did not overlap")
        _check_deliverables(project, variant, list(case.tasks))
        for item, row in zip(case.tasks, started, strict=True):
            ui.task_runs.cleanup(project, row["task_id"], request_id=f"cleanup-{item}")
        report = {"variant": variant, "tasks": len(case.tasks), "files": files, "merge_commits": commits,
                  "merge_checks": checks, "recoveries": recoveries,
                  "overlap_seconds": round(overlap, 3)}
        return report
    finally:
        (root / "start").touch()
        for row in started:
            task_id = row["task_id"]
            try:
                if ui.tasks.get(project, task_id)["status"] == "ongoing":
                    ui.task_runs.stop(project, task_id)
            except Exception as exc:
                print(f"Could not stop fixture task {task_id}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    if sys.argv[1] == "fixture":
        _fixture_stage(*sys.argv[2:])
    elif sys.argv[1] == "check-deliverables":
        case = CASES[sys.argv[2]]
        checked = sys.argv[3:]
        project = Path.cwd()
        for name in checked:
            case.check(project, name)
        if case.finalize is not None and set(checked) == set(case.tasks):
            case.finalize(project)
    else:
        variant = sys.argv[4] if len(sys.argv) > 4 else "disjoint"
        print(json.dumps(run_probe(Path(sys.argv[1]).resolve(), float(sys.argv[2]), sys.argv[3], variant=variant)))
