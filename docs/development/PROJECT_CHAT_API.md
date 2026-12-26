# Project Chat API Contract

Project Chat is the ordinary conversation surface. It shares the existing UI server and Agent adapter boundary, but it does not execute Runner workflows or own Runner runtime state.

## Ownership

```text
Project Chat UI
  -> UIServer
     -> ChatService          durable sessions/messages/queue/Ask/events
     -> ChatAgentService     one ordinary Agent turn + cancellation
     -> Agent capability/settings services
     -> TaskDraftService     transient TaskDraft generation

Explicit Task Create / Run
  -> Task service / Runner public boundary
```

Ordinary Chat goes to the selected Agent. A clear instruction such as `@task <request>`, `@task-list <request>`, or “create a task: request” generates a draft. Adding `--run` to a task command or asking “create and run a task list: request” authorizes draft validation, creation, and queuing. The Agent asks when the request is unclear.

Select an Agent skill or run it by typing its native slash command. Chat sends the command and arguments through the selected Agent session. Qwen's `/goal <condition>` runs a native Agent goal in Chat. `/goal` shows its status and `/goal clear` clears it. Chat streams public replies and saves the native goal outcome, including a pause when the Agent cannot continue. `@goal` goes to the selected Agent. Qwen treats it as an alias for its native `/goal`.

## Durable identity and state

Chat sessions, messages, turns, Queue items, Ask requests, and TaskDrafts use backend-issued stable IDs. Mutating requests use `request_id` where the operation can be retried, so HTTP retries do not silently duplicate durable work.

Chat state is stored per Project under `.ai-task-runner/ui/chat/`. Message history is separate from Runner Task history.

## Main HTTP surfaces

| Capability | Surface |
| --- | --- |
| Session list/create/select/rename/delete | `/api/chat/sessions`, `/api/chat/session/*` |
| Message history | `/api/chat/messages` |
| Ordinary Agent turn / cancel | `/api/chat/turn`, `/api/chat/turn/cancel` |
| Queue/status | `/api/chat/queue`, `/api/chat/queue/*` |
| Ask read/submit/cancel | `/api/chat/ask`, `/api/chat/ask/*` |
| Durable event cursor | `/api/chat/events` |
| TaskDraft generate/update/dismiss | `/api/chat/task-draft*` |
| TaskDraft validate/create | `/api/tasks/validate-draft`, `/api/tasks/create-from-draft` |
| Explicit Quick Goal create + run | `/api/tasks/goal` |
| Workspace choice projection | `/api/tasks/workspace-options` |
| Task Workspace result / direct merge / explicit Publish / cleanup | `/api/tasks`, `/api/tasks/merge`, `/api/tasks/publish`, `/api/tasks/cleanup` |
| Project Agent/Model/Mode/Reasoning/Workflow | Project preferences + backend capability/catalog APIs |

Project run preferences inherit the current global defaults until a Project saves an override. The preferences response exposes per-field sources as `global`, `project`, or `agent`. Backend-specific settings use Agent defaults when the selected Agent or model makes the global value inapplicable. Posting `inherit_defaults: true` clears Project run overrides and preserves validator configuration.

The event feed is bounded durable polling because the existing UI already owns non-overlapping polling. It does not introduce a second SSE/WebSocket connection manager, and Chat events remain separate from Runner runtime events.

While a Qwen turn is active, its queue status can include a bounded preview of public reply text and the current tool category. The preview is scoped to the running turn and cleared when the turn ends. The final reply is saved through the existing message flow.

Queue order is intentionally service-owned FIFO. Edit/delete are public operations; there is no reorder endpoint because the product contract does not allow user sorting. Merge preflight/status is returned through the canonical Task Workspace result used by `/api/tasks/merge`; Merge Chat builds its handoff prompt from that same Task result instead of maintaining a duplicate merge-context API. Publish is an explicit, separate result action and is never invoked by the normal Task lifecycle. Workspace cleanup is also explicit and separate: Reset/Rerun archive retained Run history, Cleanup removes only ownership-verified Task/Recovery worktrees and local branches while keeping Task history, and A paused or completed Task can be deleted in one confirmed action. The delete operation first cleans up retained, ownership-verified Task/Recovery worktrees and local branches. If cleanup fails, the Task record remains available for retry. The target branch and Project files stay in place. The Task Editor does not duplicate Workspace policy: `/api/tasks/workspace-options` projects Auto/Main/Isolated availability directly from the canonical backend resolver, including current Main occupancy and the Global concurrent-Main setting.

The Chat composer submits text as the current Ask answer while a question is waiting. Queued turns resume after the Ask is resolved and the active turn completes. The inline Analysis and tools panel stays visible throughout a turn. It expands as the turn starts, shows public summaries and tool results as the Agent shares them, and remains available with the reply.

While preparing a task draft, Chat shows a working indicator. Create and run queues the task and leaves a status card in the open Chat. Create Task saves the task for later. The Tasks page retains the task and its run history after a reload.

Chat locks the composer while generating a draft and keeps Stop available. A format error permits up to two corrections in the same Agent session and one fresh attempt within the original time limit. Draft validation remains mandatory before creation. The Chat header Tasks button opens a side drawer with current and recent tasks. The drawer marks blocked merges and offers applicable stop and retry actions. A manually requested merge that is blocked by target changes resumes automatically when the target becomes clean.

A pending merge identifies the Task at the front of the queue. The service automatically releases a missing Task's entry after checking its recorded project store, or the registered project stores for older entries, and verifying the exact queue head is idle and the target has no active Git operation. The next Task resumes normal merge preflight. The retained worktree and branch stay available. The Chat Tasks drawer can also request the same check through `/api/tasks/merge/release-missing-head`.

Technical merge failures retry with a delay that grows from 5 seconds to at most 60 seconds. The next attempt time is stored with the Task so reopening Runner continues the same merge. These failures do not consume the conflict recovery limit.

A Task List waits when its current item has changes retained in a Worktree. The item counts as completed after the retained result merges into the target branch, then Runner starts the next item automatically. An item with no changes, or a local item that writes directly to the project folder, can advance on completion.

Automatic conflict recovery applies to both Main and Worktree tasks once delivery starts. Runner prepares an isolated repair worktree from the latest target commit, runs the Task's Workflow with the conflicting Task diff, and retries delivery. The configured merge failure limit controls when Runner retains a result for inspection. If a Task supervisor exits unexpectedly, the Task service resumes the saved run when the old worker is no longer active. An explicit stop remains paused.

## Cancel, reconnect, and restart

- Turn cancellation is idempotent for the active turn and also cancels a waiting Ask. Stopping a streaming turn saves the public reply preview received so far in Chat history.
- Agent subprocess timeouts are bounded; cancellation unwinds through the canonical backend process runner so child process trees are cleaned up.
- Client disconnect only stops writing that HTTP response. It does not erase durable Chat state.
- After restart, an unowned `dispatching` Queue item is recovered to `queued` before drain. A turn whose assistant message is already durable is not sent to the Agent again.
- An interrupted Ask resolution returns to `waiting`; an expired Ask is durably cancelled. A follow-up native question can appear after an answer is saved. Cancelling the question ends the current turn. Any separate queued messages are processed in order.
- If a persisted native Agent session no longer exists, Chat reuses the canonical `runner.agent.is_session_invalid_error` classifier and compare-and-clears only that stale session pointer. The failed turn is not replayed automatically because an Agent turn may have tool side effects. The next explicit turn starts fresh.

## Public projection and sensitive data

Public Session, Ask, Queue, and Event responses are explicit projections. Native Agent session IDs and native Ask transport request IDs are internal state and are not returned by those projections.

Chat API responses must not expose full system prompts, credentials, API keys, or process environment material. Provider-specific native payloads stay behind the Agent adapter boundary; the browser receives normalized capability/Ask data only.

## Tests

`ui/tests/test_chat_service.py` covers service and HTTP contracts including session CRUD, durable Queue recovery, resend idempotency, cancellation, Ask timeout/recovery, event cursors, stale Agent-session recovery, and public projection redaction. Browser fixtures reuse the same production ChatService and TaskDraftService schema owners.
