# Concurrent Runner worktrees and automatic conflict recovery

Two Tasks start from the same Main commit and execute in separate worktrees. Task A merges first. Task B then conflicts on the same file. TaskRunService creates a recovery worktree from the latest Main, gives a new Runner the committed Task patch, and merges the validated recovery snapshot. In this example, the Tasks request Main as their delivery target.

## Deterministic demo

From the repository root on Windows, run:

```bat
examples\13_concurrent_worktree_conflict\run_example.bat
```

The demo uses a deterministic test agent and the production Runner, WorkspaceManager, merge queue, and MergeManager. The output shows Task A merging, Task B conflicting on `shared.txt`, and the recovery merge preserving both changes. The demo prints the temporary repository path for inspection with `git worktree list`, `git branch`, and `git log --graph --oneline --all`. Pass `--cleanup` to remove the temporary data or `--root <directory>` to choose its location.

The orchestration tests exercise the same production path through TaskRunService. They cover a fresh recovery worktree, chained recovery for three Tasks, and concurrent recovery in two independent repositories.

```bat
python -m pytest -q tests\test_runner_worktree_conflict_recovery_example.py tests\test_concurrent_worktree_conflict_demo.py
```

## Live Qwen CLI

Configure the Qwen provider for Runner and confirm that Git, Python, and `qwen.cmd` are on PATH. Set `QWEN_COMMAND` if you use a different executable.

```bat
qwen.cmd --version
examples\13_concurrent_worktree_conflict\run_live_qwen_conflict_test.bat
```

The initial Tasks and recovery use [live_workflow.yaml](live_workflow.yaml) and the built-in Ralphy prompt. Ralphy executes the change, a Python File Validator reads and checks the exact entries, and three independent Qwen sessions compare the captured entries with the expected entries. At least two AI votes must pass. An AI rejection returns to the file check. A file mismatch sends the expected entries back to Ralphy.

The successful target file contains `BASE`, `TASK_A`, and `TASK_B` in any order. The target is clean outside Runner runtime data, history contains at least two delivery merge commits, and Task and recovery branches and worktrees are cleaned up.

The batch script leaves its target repository and `task-a.log`, `task-b.log`, and `recovery-1.log` under `%TEMP%\ai-task-runner-live-qwen-worktree-conflict`. When the Python demo is invoked with `--cleanup`, it removes the temporary directory after a successful run. Failed runs retain logs and worktrees for inspection.
