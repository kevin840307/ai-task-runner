const statuses = {
  queued: ["info", "task.queued", "Queued"],
  idle: ["neutral", "tasks.runtime_idle", "Idle"],
  running: ["info", "tasks.runtime_running", "Running"],
  waiting_answer: ["warning", "chat.turn_waiting_answer", "Waiting for your answer"],
  waiting_merge: ["warning", "tasks.runtime_waiting_merge", "Waiting to merge"],
  waiting_validation: ["warning", "runtime.waiting_validation", "Waiting for validation"],
  merging: ["info", "tasks.runtime_merging", "Merging"],
  recovering: ["warning", "tasks.runtime_conflict", "Resolving conflict"],
  retrying: ["warning", "runtime.retrying", "Recovering"],
  merge_conflict: ["error", "runtime.merge_conflict", "Merge conflict"],
  worktree_ready: ["success", "runtime.worktree_ready", "Worktree ready"],
  merged: ["success", "runtime.merged", "Merged"],
  no_changes: ["neutral", "runtime.no_changes", "No changes to merge"],
  validation_failed: ["error", "runtime.validation_failed", "Validation failed"],
  repair_limit: ["error", "runtime.repair_limit", "Workflow repair limit reached"],
  attention: ["error", "tasks.runtime_attention", "Needs attention"],
  retained: ["warning", "tasks.runtime_unmerged", "Worktree retained"],
  stopped: ["neutral", "tasks.runtime_stopped", "Stopped"],
  completed: ["success", "tasks.runtime_done", "Completed"],
  todo: ["neutral", "tasks.column_todo", "To Do"],
  doing: ["info", "tasks.column_doing", "In Progress"],
  paused: ["warning", "tasks.column_paused", "Paused"],
};

export function runtimeStatus(key, action = "") {
  const [tone, labelKey, fallback] = statuses[key] || statuses.idle;
  return { key, action, tone, labelKey, fallback };
}

export function renderRuntimeStatus(node, status, tr) {
  node.classList.add("runtime-status");
  node.dataset.runtimeState = status.key;
  node.dataset.runtimeTone = status.tone;
  node.textContent = tr(status.labelKey, status.fallback);
}

export function lifecycleStatus(value) {
  const keys = { new: "todo", ongoing: "doing", paused: "paused", closed: "completed" };
  return runtimeStatus(keys[value] || "todo");
}

export function validationStage(task) {
  const last = task?.runner_runtime?.last_transition;
  const current = last?.kind === "validation" && String(last.status).toLowerCase() === "fail" ? last.stage : "";
  return String(current || task?.runner_runtime?.last_validation_failure?.stage || "").trim();
}

export function taskRuntimeStatus(task) {
  if (task?.queued) return runtimeStatus("queued");
  if (task?.queue_error && !task?.run) return runtimeStatus("attention");
  const run = task?.run || {};
  const runtime = task?.runner_runtime || {};
  const merge = run.workspace_result?.merge || {};
  const phase = String(run.phase || "");
  if (phase === "worktree_ready" && task?.status === "ongoing") {
    return runtimeStatus(merge.attempt_status === "source_fail" ? "validation_failed" : "waiting_merge", "merge");
  }
  if (run.workspace_result?.delivery_fallback?.reason === "merge_failure_limit_exceeded") return runtimeStatus("retained", "merge");
  if (task?.status === "closed") return runtimeStatus("completed");
  if (phase === "max_cycles_exhausted" || runtime.stage === "max_cycles_exhausted") return runtimeStatus("repair_limit", "validation");
  if (phase === "conflict_recovery") return runtimeStatus("recovering", "merge");
  if (phase === "conflict" || merge.status === "conflict") return runtimeStatus("merge_conflict", "merge");
  if (phase === "merging") return runtimeStatus("merging", "merge");
  if (phase === "pending_merge" || phase.startsWith("waiting_target_")) return runtimeStatus("waiting_merge", "merge");
  if (phase === "validation_required") return runtimeStatus("waiting_validation", "merge");
  if (phase === "source_fail" || merge.status === "source_fail") return runtimeStatus("validation_failed", "merge");
  if (validationStage(task)) return runtimeStatus("validation_failed", "validation");
  if (["needs_attention", "launch_failed", "recovery_launch_failed", "technical_error"].includes(phase)) return runtimeStatus("attention");
  if (runtime.status === "recovering") return runtimeStatus("retrying");
  if (task?.status === "paused" || runtime.status === "stopped") return runtimeStatus("stopped");
  if (runtime.status === "needs_attention") return runtimeStatus("attention");
  if (task?.status === "ongoing" || runtime.running || runtime.launching || runtime.status === "running") return runtimeStatus("running");
  if (runtime.completed || runtime.status === "completed") return runtimeStatus("completed");
  return runtimeStatus("idle");
}

export function mergeRuntimeStatus(task) {
  const run = task?.run || {};
  const key = run.workspace_result?.merge?.status || run.phase;
  if (key === "worktree_ready" && task?.status === "ongoing") return taskRuntimeStatus(task);
  if (["worktree_ready", "merged", "no_changes"].includes(key)) return runtimeStatus(key);
  return taskRuntimeStatus(task);
}
