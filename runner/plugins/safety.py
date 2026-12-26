"""Optional Git, protected-file, and read-only execution policy."""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from process_launch import process_launch_options

from ..errors import RunnerError
from ..utils import copy_ignore, copy_path, digest, io_path, remove_path
from ..bootstrap import current_runtime
from .runtime import HookViolation

from ..workspace import (
    TECHNICAL_EXCLUDE_DIRS,
    excluded_dirs,
    is_technical_artifact,
    protected_paths as policy_protected_paths,
    restore_project_changes,
    tree_manifest,
)

BLOCKED_GIT_SUBCOMMANDS = frozenset({"add", "commit", "push"})
_VALUE_OPTIONS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace",
    "--super-prefix", "--config-env", "--exec-path",
})
_VALUE_PREFIXES = tuple(option + "=" for option in _VALUE_OPTIONS if option.startswith("--"))
ProtectedData = bytes | Path | None


def git_subcommand(args: list[str]) -> str:
    index = 0
    while index < len(args):
        value = args[index]
        if value in _VALUE_OPTIONS:
            index += 2
            continue
        if value.startswith(_VALUE_PREFIXES) or value.startswith("-"):
            index += 1
            continue
        return value.lower()
    return ""


def _guarded_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    real_git = shutil.which("git", path=env.get("PATH"))
    if not real_git:
        return env
    guard = _guard_dir(Path(real_git).resolve())
    env["PATH"] = str(guard) + os.pathsep + env.get("PATH", "")
    return env


def _guarded_command(command: Sequence[str], environment: Mapping[str, str]) -> list[str]:
    values = list(command)
    if os.name != "nt" or not values:
        return values
    if Path(values[0]).name.lower() not in {"git", "git.exe", "git.cmd"}:
        return values
    guard_root = environment.get("PATH", "").split(os.pathsep, 1)[0]
    wrapper = Path(guard_root) / "git.cmd"
    if wrapper.is_file():
        values[0] = str(wrapper)
    return values


def _guard_dir(real_git: Path) -> Path:
    key = hashlib.sha256(f"{real_git}\0{sys.executable}".encode()).hexdigest()[:20]
    root = Path(tempfile.gettempdir()) / f"ai-task-runner-git-guard-{key}"
    root.mkdir(parents=True, exist_ok=True)
    helper = root / "guard.py"
    package_root = Path(__file__).resolve().parents[2]
    helper.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(package_root)!r})\n"
        "from runner.plugins.safety import _guard_main\n"
        "if __name__ == '__main__': raise SystemExit(_guard_main())\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = root / "git.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{helper}" "{real_git}" %*\r\n', encoding="utf-8")
    else:
        wrapper = root / "git"
        wrapper.write_text(
            "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " "
            + shlex.quote(str(helper)) + " " + shlex.quote(str(real_git)) + ' "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return root


def _guard_main() -> int:
    import subprocess
    if len(sys.argv) < 2:
        return 2
    real_git, args = sys.argv[1], sys.argv[2:]
    subcommand = git_subcommand(args)
    if subcommand in BLOCKED_GIT_SUBCOMMANDS:
        print(f"AI Task Runner blocked 'git {subcommand}': human review is required.", file=sys.stderr)
        return 126
    return subprocess.run([real_git, *args], check=False, **process_launch_options(forward_stdio=True)).returncode


def runner_source_files() -> list[Path]:
    package_root = Path(__file__).resolve().parents[1]
    root = package_root.parent
    result = [package_root]
    entry = root / "ai_task_runner.py"
    if entry.is_file():
        result.insert(0, entry)
    return result


def normalize_paths(paths: Sequence[Path]) -> list[Path]:
    roots: list[Path] = []
    for path in sorted({Path(value).resolve() for value in paths}, key=lambda value: (len(value.parts), str(value))):
        if not any(path == root or root in path.parents for root in roots):
            roots.append(path)
    return roots


def _technical_copy_ignore(source: str, names: list[str]) -> list[str]:
    base = Path(source)
    ignored: list[str] = []
    for name in names:
        child = base / name
        try:
            is_dir = child.is_dir() and not child.is_symlink()
        except OSError:
            is_dir = False
        if is_technical_artifact(Path(name), is_dir=is_dir) or (
            child.is_symlink() and name.casefold() in TECHNICAL_EXCLUDE_DIRS
        ):
            ignored.append(name)
    return ignored


def _directory_manifest(path: Path) -> dict[str, tuple[str, str | None]]:
    return tree_manifest(path, set(TECHNICAL_EXCLUDE_DIRS))


def _protected_digest(path: Path) -> str | None:
    source = io_path(path)
    if is_technical_artifact(Path(path.name), is_dir=source.is_dir() if source.exists() else None):
        return "technical-artifact"
    if not source.exists() and not source.is_symlink():
        return None
    if source.is_dir() and not source.is_symlink():
        payload = json.dumps(_directory_manifest(path), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(("dir\0" + payload).encode()).hexdigest()
    return digest(path)


def _snapshot_data(path: Path) -> ProtectedData:
    source = io_path(path)
    if is_technical_artifact(Path(path.name), is_dir=source.is_dir() if source.exists() else None):
        return None
    if not source.exists() and not source.is_symlink():
        return None
    if source.is_dir() and not source.is_symlink():
        backup_root = Path(tempfile.mkdtemp(prefix="ai-task-runner-protect-"))
        backup = backup_root / "snapshot"
        shutil.copytree(source, io_path(backup), symlinks=True, ignore=_technical_copy_ignore)
        return backup
    return source.read_bytes()


def snapshot(paths: Sequence[Path]) -> dict[Path, tuple[str | None, ProtectedData]]:
    return {path: (_protected_digest(path), _snapshot_data(path)) for path in paths}


def changed_snapshot_paths(saved: dict[Path, tuple[str | None, ProtectedData]]) -> list[str]:
    return [str(path) for path, (old_hash, _data) in saved.items() if _protected_digest(path) != old_hash]


def _restore_directory(path: Path, backup: Path) -> None:
    target_io = io_path(path)
    if not target_io.is_dir() or target_io.is_symlink():
        if target_io.exists() or target_io.is_symlink():
            remove_path(path)
        copy_path(backup, path)
        return
    before = _directory_manifest(backup)
    after = _directory_manifest(path)
    changed = sorted(relative for relative in set(before) | set(after) if before.get(relative) != after.get(relative))
    if changed:
        restore_project_changes(path, backup, changed)


def restore_changed(saved: dict[Path, tuple[str | None, ProtectedData]]) -> list[str]:
    changed: list[str] = []
    backup_roots = [old_data.parent for _path, (_hash, old_data) in saved.items() if isinstance(old_data, Path)]
    try:
        for path, (old_hash, old_data) in saved.items():
            if _protected_digest(path) == old_hash:
                continue
            changed.append(str(path))
            path_io = io_path(path)
            if old_data is None:
                if not is_technical_artifact(Path(path.name), is_dir=path_io.is_dir() if path_io.exists() else None):
                    remove_path(path)
                continue
            if isinstance(old_data, Path):
                _restore_directory(path, old_data)
                continue
            if path_io.exists() or path_io.is_symlink():
                remove_path(path)
            io_path(path.parent).mkdir(parents=True, exist_ok=True)
            path_io.write_bytes(old_data)
        return changed
    finally:
        for backup_root in backup_roots:
            shutil.rmtree(backup_root, ignore_errors=True)


def _readonly_safety_mode(context=None) -> str:
    stage_value = getattr(getattr(context, "stage", None), "readonly_safety", "")
    if stage_value:
        return str(stage_value)
    try:
        runtime = current_runtime()
    except RuntimeError:
        return "restore"
    return str(getattr(runtime.config, "readonly_safety", "restore") or "restore")


@dataclass
class _Token:
    protected_snapshot: dict[Any, Any]
    before: dict[str, tuple[str, str | None]] | None = None
    backup: Path | None = None
    readonly: bool = False


@dataclass
class _ReadonlyBaseline:
    backup: Path
    manifest: dict[str, tuple[str, str | None]]


class SafetyHook:
    def __init__(self) -> None:
        self._baseline_root = Path(tempfile.mkdtemp(prefix="ai-task-runner-readonly-cache-"))
        self._baselines: dict[str, _ReadonlyBaseline] = {}
        self._baseline_lock = threading.RLock()
        atexit.register(shutil.rmtree, self._baseline_root, ignore_errors=True)

    @staticmethod
    def _baseline_key(root: Path) -> str:
        return os.path.normcase(os.path.abspath(str(root)))

    def _baseline_for(self, context) -> _ReadonlyBaseline:
        key = self._baseline_key(context.root)
        with self._baseline_lock:
            cached = self._baselines.get(key)
            if cached is not None:
                return cached
            excluded = excluded_dirs(context.root, context.work)
            backup = self._baseline_root / hashlib.sha256(key.encode()).hexdigest()[:20]
            if io_path(backup).exists():
                remove_path(backup)
            shutil.copytree(io_path(context.root), io_path(backup), symlinks=True, ignore=copy_ignore(excluded))
            cached = _ReadonlyBaseline(backup=backup, manifest=tree_manifest(context.root, excluded))
            self._baselines[key] = cached
            return cached

    def _sync_baseline(self, context, before: dict[str, tuple[str, str | None]]) -> None:
        key = self._baseline_key(context.root)
        with self._baseline_lock:
            cached = self._baselines.get(key)
            if cached is None:
                return
            excluded = excluded_dirs(context.root, context.work)
            after = tree_manifest(context.root, excluded)
            changed = sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))
            for relative in sorted((Path(path) for path in changed), key=lambda value: len(value.parts), reverse=True):
                remove_path(cached.backup / relative)
            for relative in sorted((Path(path) for path in changed), key=lambda value: len(value.parts)):
                source = context.root / relative
                source_io = io_path(source)
                if source_io.exists() or source_io.is_symlink():
                    copy_path(source, cached.backup / relative)
            cached.manifest = after

    def _protected(self, root: Path) -> list[Path]:
        runtime = current_runtime()
        config = runtime.config
        values: list[Path] = [*runner_source_files(), *runtime.resources]
        for value in (config.goal_file, config.ai_validator_prompt_file):
            if value:
                values.append(Path(value).resolve())
        if config.validator and str(config.validator).lower() != "ai":
            values.append(Path(config.validator).resolve())
        values.append(root / config.work_dir / "state.json")
        values.extend(policy_protected_paths(root))
        values.extend(Path(value).resolve() for value in config.protect_files)
        protected: list[Path] = []
        for path in normalize_paths(values):
            try:
                relative = path.relative_to(root)
            except ValueError:
                protected.append(path)
                continue
            source = io_path(path)
            if is_technical_artifact(
                relative,
                is_dir=source.is_dir() if source.exists() else None,
            ):
                continue
            protected.append(path)
        return protected

    def before_execution(self, context) -> _Token:
        protected_snapshot = snapshot(self._protected(context.root))
        key = self._baseline_key(context.root)
        if context.mode == "readonly":
            baseline = self._baseline_for(context)
            before = tree_manifest(context.root, excluded_dirs(context.root, context.work))
            return _Token(protected_snapshot, before, baseline.backup, True)
        with self._baseline_lock:
            cached = self._baselines.get(key)
        before = tree_manifest(context.root, excluded_dirs(context.root, context.work)) if cached is not None else None
        return _Token(protected_snapshot, before, cached.backup if cached is not None else None, False)

    def wrap_change_detector(self, context, token: _Token, base):
        def changed() -> bool:
            protected_changed = changed_snapshot_paths(token.protected_snapshot)
            if protected_changed:
                raise RunnerError("protected file modified during model call: " + ", ".join(protected_changed))
            return base()
        return changed

    def after_execution(self, context, token: _Token) -> list[HookViolation]:
        project_changed: list[str] = []
        observed_only = False
        protected_changed: list[str] = []
        try:
            if token.before is not None and token.backup is not None:
                if token.readonly:
                    after = tree_manifest(context.root, excluded_dirs(context.root, context.work))
                    project_changed = sorted(
                        path for path in set(token.before) | set(after)
                        if token.before.get(path) != after.get(path)
                    )
                    if project_changed:
                        if _readonly_safety_mode(context) == "observe":
                            observed_only = True
                        else:
                            restore_project_changes(context.root, token.backup, project_changed)
                else:
                    self._sync_baseline(context, token.before)
        finally:
            protected_changed = restore_changed(token.protected_snapshot)
        if observed_only and token.before is not None:
            self._sync_baseline(context, token.before)
        violations: list[HookViolation] = []
        if protected_changed:
            violations.append(HookViolation("protected file modified and restored: " + ", ".join(protected_changed), "protected", tuple(protected_changed)))
        if project_changed:
            action = "observed and not restored" if observed_only else "restored"
            violations.append(HookViolation(f"{context.actor} modified files and they were {action}: " + ", ".join(project_changed), "readonly", tuple(project_changed)))
        return violations

    def process_environment(self, environment):
        return _guarded_environment(environment)

    def process_command(self, command, environment):
        return _guarded_command(command, environment)

    def instructions(self, root: Path) -> str:
        protected = self._protected(root)
        if not protected:
            return ""
        try:
            sandbox = bool(getattr(current_runtime().config, "sandbox", False))
        except RuntimeError:
            sandbox = False
        project = root.resolve()
        display_paths: list[str] = []
        external_protected = False
        for path in protected:
            resolved = path.resolve()
            if sandbox:
                try:
                    display_paths.append(resolved.relative_to(project).as_posix())
                except ValueError:
                    external_protected = True
            else:
                display_paths.append(resolved.as_posix())
        if sandbox and external_protected:
            display_paths.insert(
                0,
                "<runner source outside project; host path intentionally hidden in sandbox>",
            )
        paths = "\n".join(f"- {value}" for value in dict.fromkeys(display_paths))
        return (
            "Safety rules:\n"
            "- Never modify runner state, runner source, validator inputs, backend-owned rules, or other protected paths listed below.\n"
            "- Never run `git add`, `git commit`, or `git push`; Git acceptance and publication are human-review actions. Read-only Git commands are allowed.\n"
            "Protected runner-owned paths (do not modify):\n" + paths
        )


def register(runtime) -> None:
    runtime.hooks.add(SafetyHook())


__all__ = ["BLOCKED_GIT_SUBCOMMANDS", "SafetyHook", "git_subcommand", "normalize_paths", "register", "restore_changed", "runner_source_files", "snapshot"]
