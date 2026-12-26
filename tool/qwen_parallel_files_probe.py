"""Exercise concurrent, non-conflicting deliveries through the live UI Task service."""
from __future__ import annotations

import ast
import json
import runpy
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from process_launch import process_launch_options
from runner.agent.qwen import ensure_qwen_rules
from ui.server import UIState

FILES = {
    "sorting": ("bubble_sort.py", "Define bubble_sort(values) using adjacent swaps. Return a new "
                "ascending list. Preserve the input and handle empty lists, negatives and duplicates. "
                "Do not call sorted or list.sort."),
    "greeting": ("hello.py", 'The entire source should print exactly Hello, world! and a newline.'),
}


def _git(project: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(project), *args], encoding="utf-8", **process_launch_options()).strip()


def _check_file(project: Path, item: str) -> None:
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
        output = subprocess.check_output([sys.executable, str(source)], encoding="utf-8", timeout=10, **process_launch_options())
        if output != "Hello, world!\n":
            raise ValueError(f"Unexpected greeting: {output!r}")


def _wait_for(predicate, deadline: float, detail: str):
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise TimeoutError(detail)


def _fixture_stage(action: str, item: str, target: str, probe: str) -> None:
    evidence = Path(probe)
    project = Path.cwd().resolve()
    if action == "ready":
        (evidence / f"ready-{item}").touch()
        _wait_for((evidence / "start").is_file, time.monotonic() + 90, "Both Worktrees did not become ready")
        return
    merged = project == Path(target).resolve()
    if merged:
        _git(project, "rev-parse", "--verify", "MERGE_HEAD")
    checked = []
    for name, (filename, _) in FILES.items():
        if name == item or (merged and (project / filename).is_file()):
            _check_file(project, name)
            checked.append(name)
    print(f"PASS {', '.join(checked)}")
    if merged:
        with (evidence / "merge-checks.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({"item": item, "checked": checked, "head": _git(project, "rev-parse", "HEAD"),
                                  "candidate": _git(project, "rev-parse", "MERGE_HEAD")}) + "\n")


def _workflow(assets: Path, item: str, project: Path, evidence: Path, timeout: float) -> Path:
    filename, instruction = FILES[item]
    instructions = f"Use write_file to create only {filename}. {instruction} Do not use Git. Reply DONE."
    prompt = assets / "parallel-files.md"

    def command(action: str) -> list[str]:
        return ["{python}", str(Path(__file__).resolve()), "fixture", action, item, str(project), str(evidence)]

    path = assets / f"{item}.yaml"
    path.write_text(yaml.safe_dump({
        "stages": {
            "ready": {"type": "command", "command": command("ready"), "timeout": 100},
            "implement": {"type": "base", "mode": "write", "actor": "executor", "track_changes": True,
                          "session_policy": "fresh", "timeout": timeout, "prompt": prompt.name,
                          "instructions": instructions},
            "validate": {"type": "command", "result_kind": "validation", "command": command("check"),
                         "routes": {"fail": "implement"}},
        },
        "flow": ["ready", "implement", "validate"],
    }), encoding="utf-8")
    return path


def _qwen_interval(workspace: Path, qwen_command: str) -> tuple[float, float]:
    started = {}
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
        elif event.get("type") == "runner.process.exit" and pid in started and event.get("return_code") == 0:
            return started[pid], float(event["timestamp"])
    raise RuntimeError(f"No successful Qwen CLI process recorded in {workspace}")


def run_probe(root: Path, timeout: float, qwen_command: str) -> dict:
    root.mkdir(parents=True, exist_ok=False)
    project, app = root / "project", root / "app"
    project.mkdir()
    assets = app / "runner" / "assets" / "workflows"
    assets.mkdir(parents=True)
    (assets / "parallel-files.md").write_text("{{ instructions }}\n", encoding="utf-8")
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
    _git(project, "add", "QWEN.md")
    _git(project, "commit", "-m", "Parallel delivery fixture")
    base_sha = _git(project, "rev-parse", "HEAD")
    ui = UIState(app)
    ui.add_project(str(project))
    ui.project_preferences.update(project, {"agent": "qwen"})
    ui.global_settings.update({"execution": {"workflow_repair_limit": 1, "auto_merge_worktree": True}})

    def start(item: str) -> dict:
        asset = _workflow(assets, item, project, root, timeout)
        task = ui.tasks.create(project, {
            "title": item,
            "items": [{"title": item, "prompt": f"Implement {FILES[item][0]}",
                       "project": str(project), "workspace": "worktree", "workflow": str(asset)}],
        }, request_id=f"create-{item}")
        return ui.task_runs.start(project, task["task_id"], request_id=f"start-{item}")

    deadline = time.monotonic() + max(180, timeout * 3)
    try:
        with ThreadPoolExecutor(max_workers=len(FILES)) as pool:
            started = list(pool.map(start, FILES))
        workspaces = [row["run"]["workspace"] for row in started]
        if (len({ws["worktree_path"] for ws in workspaces}) != len(FILES)
                or any(ws["task_base_sha"] != base_sha for ws in workspaces)):
            raise RuntimeError("Tasks did not start in distinct Worktrees from one base")
        _wait_for(lambda: all((root / f"ready-{item}").is_file() for item in FILES),
                  deadline, "Concurrent Tasks did not reach the shared start")
        (root / "start").touch()

        def completed(task_id):
            task = ui.task_runs.get(project, task_id)
            return task if task["status"] in {"closed", "paused"} else None

        for row in started:
            result = _wait_for(lambda: completed(row["task_id"]), deadline, "Task delivery timed out")
            run = result["run"]
            if (result["status"] != "closed" or run["phase"] != "merged"
                    or result["merge_failure_count"] != 0
                    or run["workspace_result"]["merge"]["verdict"] != "PASS"):
                raise RuntimeError(f"Disjoint delivery failed for {row['title']}: {run['phase']} {run['error']}")
        checks = [json.loads(line) for line in (root / "merge-checks.jsonl").read_text(encoding="utf-8").splitlines()]
        if len(checks) != len(FILES) or set(checks[-1]["checked"]) != set(FILES):
            raise RuntimeError("The final merge candidate did not validate every deliverable")
        files = sorted(_git(project, "diff", "--name-only", base_sha, "HEAD").splitlines())
        commits = _git(project, "rev-list", "--merges", f"{base_sha}..HEAD").splitlines()
        if files != sorted(spec[0] for spec in FILES.values()) or len(commits) != len(FILES):
            raise RuntimeError(f"Unexpected delivery diff or merge history: {files}, {commits}")
        intervals = [_qwen_interval(Path(ws["project_root"]), qwen_command) for ws in workspaces]
        overlap = min(end for _, end in intervals) - max(begin for begin, _ in intervals)
        if overlap <= 0:
            raise RuntimeError("Qwen CLI processes did not overlap")
        for item, row in zip(FILES, started, strict=True):
            _check_file(project, item)
            ui.task_runs.cleanup(project, row["task_id"], request_id=f"cleanup-{item}")
        report = {"tasks": len(FILES), "files": files, "merge_commits": commits, "merge_checks": checks,
                  "overlap_seconds": round(overlap, 3)}
        (root / "result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report
    finally:
        (root / "start").touch()


if __name__ == "__main__":
    if sys.argv[1] == "fixture":
        _fixture_stage(*sys.argv[2:])
    else:
        print(json.dumps(run_probe(Path(sys.argv[1]).resolve(), float(sys.argv[2]), sys.argv[3])))
