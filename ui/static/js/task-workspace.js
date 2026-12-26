import { lifecycleStatus as taskLifecycleStatus, mergeRuntimeStatus, renderRuntimeStatus, runtimeStatus, taskRuntimeStatus } from "./runtime-status.js";
import { appendTaskRuntimeSummary, renderTaskRuntimePanel } from "./task-runtime-panel.js";

function cloneDraft(value) {
  if (globalThis.structuredClone) return globalThis.structuredClone(value);
  return JSON.parse(JSON.stringify(value));
}
function draftSignature(value) { return JSON.stringify(value || {}); }

export function createTaskWorkspaceController({ api, confirmDialog, showError, onTaskChanged, openWorkflow, openPrompts, openMergeChat }) {
  let state = null;
  let pendingUploadActions = Promise.resolve();
  let overlay = null;
  let restoreFocus = null;
  let createMenu = null;
  let createContext = null;
  let taskContextMenu = null;
  let taskContextState = null;
  let workspaceOptionsToken = 0;
  let taskProjectionToken = 0;
  const byId = (id) => document.getElementById(id);
  const tr = (key, fallback) => window.I18n?.t?.(key, fallback) ?? fallback;
  const trf = (key, values, fallback) => window.I18n?.format?.(key, values, fallback) ?? fallback;

  function closeOpenProjectDropdown({ focusInput = false } = {}) {
    if (!overlay) return false;
    const dropdown = overlay.querySelector(".task-workspace-project-dropdown:not([hidden])");
    if (!dropdown) return false;
    dropdown.hidden = true;
    overlay.querySelector(".task-workspace-project-toggle")?.setAttribute("aria-expanded", "false");
    if (focusInput) {
      const input = overlay.querySelector("#taskWorkspaceProject");
      if (input) {
        if (document.activeElement !== input) input.dataset.suppressOpenOnFocus = "true";
        input.focus({ preventScroll: true });
      }
    }
    return true;
  }

  function ensureMounted() {
    if (overlay) return overlay;
    overlay = document.createElement("div");
    overlay.id = "taskWorkspaceOverlay";
    overlay.className = "task-workspace-overlay";
    overlay.hidden = true;
    overlay.innerHTML = `
      <section id="taskWorkspaceShell" class="task-workspace-shell" role="dialog" aria-modal="true" aria-labelledby="taskWorkspaceTitle" tabindex="-1">
        <header class="task-workspace-head">
          <button id="taskWorkspaceHeaderBack" class="task-workspace-back" type="button" aria-label="Back">←</button>
          <div class="task-workspace-heading">
            <small id="taskWorkspaceEyebrow">TASK DRAFT</small>
            <strong id="taskWorkspaceTitle">Edit Task</strong>
            <span id="taskWorkspaceMeta"></span>
          </div>
          <button id="taskWorkspaceRenameList" class="task-workspace-title-edit" type="button" title="Rename list" aria-label="Rename list" hidden>✎</button>
          <div id="taskWorkspaceHeaderActions" class="task-workspace-header-actions" hidden>
            <button id="taskWorkspaceHeaderOpenWorkflow" class="ghost" type="button" hidden>Open Workflow</button>
            <button id="taskWorkspaceHeaderAddTask" type="button">+ Add task</button>
            <button id="taskWorkspaceHeaderMoveExisting" class="ghost" type="button">Move existing</button>
            <button id="taskWorkspaceHeaderYaml" type="button">Edit YAML</button>
            <button id="taskWorkspaceHeaderCancel" type="button">Cancel</button>
            <button id="taskWorkspaceHeaderCreateAndRun" type="button" hidden></button>
            <button id="taskWorkspaceHeaderCreateList" class="primary" type="button">Create Task List</button>
          </div>
          <button id="taskWorkspaceExpand" class="task-workspace-expand" type="button" aria-label="Expand task workspace" aria-pressed="false" title="Expand task workspace">⤢</button>
          <button id="taskWorkspaceClose" class="task-workspace-close" type="button" aria-label="Close task workspace">×</button>
        </header>
        <main id="taskWorkspaceBody" class="task-workspace-body"></main>
        <footer class="task-workspace-foot">
          <button id="taskWorkspaceFooterInfo" type="button" hidden>Back to Info</button>
          <button id="taskWorkspaceFooterBack" type="button">Back</button>
          <button id="taskWorkspaceCreateAndRun" type="button" hidden></button>
          <button id="taskWorkspaceSave" class="primary" type="button">Save draft</button>
        </footer>
      </section>`;
    document.body.appendChild(overlay);
    taskContextMenu = document.createElement("div");
    taskContextMenu.id = "taskWorkspaceContextMenu";
    taskContextMenu.className = "task-workspace-context-menu";
    taskContextMenu.hidden = true;
    taskContextMenu.innerHTML = `
      <div class="task-workspace-context-actions">
        <button type="button" data-task-context-action="edit"><span>Edit</span><kbd>↵</kbd></button>
        <button type="button" data-task-context-action="info"><span>Info</span><kbd>i</kbd></button>
        <button type="button" data-task-context-action="workflow"><span>Open Workflow</span><kbd>↗</kbd></button>
        <div class="task-workspace-context-separator"></div>
        <button type="button" data-task-context-action="remove" class="danger-item"><span>Remove</span><kbd>Del</kbd></button>
      </div>`;
    // Keep the prototype menu z-index, but mount it inside the production
    // Drawer overlay stacking context. The production overlay intentionally
    // sits above Project Chat, so a body-level z-index:320 menu would render
    // underneath it and become non-interactive.
    overlay.appendChild(taskContextMenu);
    taskContextMenu.querySelectorAll("[data-task-context-action]").forEach((button) => {
      button.addEventListener("click", () => {
        if (button.disabled || !taskContextState) return;
        const context = { ...taskContextState };
        const action = button.dataset.taskContextAction;
        hideTaskContextMenu();
        if (action === "edit") {
          editItem(context.index);
          return;
        }
        if (action === "info") {
          showTaskListItemInfo(context.index);
          return;
        }
        if (action === "workflow") {
          const draft = editorDraft();
          const item = draft?.items?.[context.index];
          const workflow = String(item?.workflow || "").trim();
          if (workflow) void openWorkflow?.({ workflow, project: String(item?.project || state?.task?.project || "") });
          return;
        }
        if (action === "remove") removeItem(context.index);
      });
    });
    document.addEventListener("mousedown", (event) => {
      if (!taskContextMenu || taskContextMenu.hidden) return;
      if (taskContextMenu.contains(event.target) || event.target.closest?.(".task-workspace-row-more")) return;
      hideTaskContextMenu();
    });
    window.addEventListener("resize", hideTaskContextMenu);
    window.addEventListener("scroll", hideTaskContextMenu, true);
    overlay.addEventListener("mousedown", (event) => {
      if (!event.target.closest?.(".task-workspace-project-combobox")) closeOpenProjectDropdown();
      if (event.target === overlay) void requestClose();
    });
    byId("taskWorkspaceClose").addEventListener("click", () => void requestClose());
    byId("taskWorkspaceExpand").addEventListener("click", () => setWorkspaceExpanded(!byId("taskWorkspaceShell").classList.contains("expanded")));
    byId("taskWorkspaceHeaderBack").addEventListener("click", () => void handleBack());
    byId("taskWorkspaceRenameList").addEventListener("click", beginTaskListRename);
    byId("taskWorkspaceTitle").addEventListener("keydown", (event) => {
      if (!event.currentTarget.isContentEditable || event.key !== "Enter") return;
      event.preventDefault();
      event.stopPropagation();
      finishTaskListRename(false);
    });
    byId("taskWorkspaceTitle").addEventListener("blur", (event) => {
      if (event.currentTarget.isContentEditable) finishTaskListRename(false);
    });
    byId("taskWorkspaceFooterInfo").addEventListener("click", () => void showTaskInfoFromList());
    byId("taskWorkspaceFooterBack").addEventListener("click", () => void handleBack());
    for (const id of ["taskWorkspaceCreateAndRun", "taskWorkspaceHeaderCreateAndRun"]) {
      byId(id).addEventListener("click", () => void saveWorkspace(true));
    }
    byId("taskWorkspaceSave").addEventListener("click", () => void saveWorkspace());
    byId("taskWorkspaceHeaderOpenWorkflow").addEventListener("click", () => {
      if (state?.route !== "list" || state.kind !== "task") return;
      const items = Array.isArray(state.editDraft?.items) ? state.editDraft.items : (Array.isArray(state.task?.items) ? state.task.items : []);
      const item = Number.isInteger(state.selectedListIndex) ? items[state.selectedListIndex] : null;
      const workflow = String(item?.workflow || "").trim();
      if (!workflow) return;
      void openWorkflow?.({ workflow, project: String(item?.project || state.task?.project || "") });
    });
    byId("taskWorkspaceHeaderAddTask").addEventListener("click", () => {
      if (state?.route !== "list") return;
      if (state.kind === "task") addTaskListItem();
      else addDraftListItem();
    });
    byId("taskWorkspaceHeaderMoveExisting").addEventListener("click", () => {
      if (state?.route === "list" && state.kind === "task") toggleMoveExisting();
    });
    byId("taskWorkspaceHeaderYaml").addEventListener("click", () => {
      if (state?.route === "list") void openYaml();
    });
    byId("taskWorkspaceHeaderCancel").addEventListener("click", () => void handleBack());
    byId("taskWorkspaceHeaderCreateList").addEventListener("click", () => void saveWorkspace());
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && taskContextMenu && !taskContextMenu.hidden) {
        event.preventDefault();
        event.stopImmediatePropagation();
        hideTaskContextMenu();
        return;
      }
      if (!overlay || overlay.hidden) return;
      const moveOverlay = overlay.querySelector(".task-workspace-move-overlay");
      if (event.key === "Escape" && moveOverlay && state?.moveExistingOpen) {
        event.preventDefault();
        event.stopImmediatePropagation();
        closeMoveExistingChooser();
        return;
      }
      if (event.key === "Tab" && !document.querySelector(".ui-dialog-card")) {
        const shell = byId("taskWorkspaceShell");
        const focusScope = moveOverlay || shell;
        const focusable = focusScope
          ? [...focusScope.querySelectorAll('button:not([disabled]):not([hidden]),input:not([disabled]):not([hidden]),textarea:not([disabled]):not([hidden]),select:not([disabled]):not([hidden]),[tabindex]:not([tabindex="-1"]):not([hidden])')]
              .filter((node) => node.offsetParent !== null)
          : [];
        if (!focusable.length) {
          event.preventDefault();
          focusScope?.focus?.({ preventScroll: true });
          return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        const active = document.activeElement;
        if (event.shiftKey && (active === first || !focusScope.contains(active))) {
          event.preventDefault();
          last.focus();
          return;
        }
        if (!event.shiftKey && (active === last || !focusScope.contains(active))) {
          event.preventDefault();
          first.focus();
          return;
        }
      }
      if (event.key !== "Escape") return;
      if (!overlay.contains(event.target)) return;
      const title = byId("taskWorkspaceTitle");
      if (title?.isContentEditable) {
        event.preventDefault();
        event.stopPropagation();
        finishTaskListRename(true);
        return;
      }
      if (closeOpenProjectDropdown({ focusInput: true })) {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      void requestClose();
    }, true);
    return overlay;
  }

  function newRequestId(prefix) {
    return prefix + "-" + (globalThis.crypto?.randomUUID?.() || String(Date.now()) + "-" + Math.random().toString(16).slice(2));
  }

  function newItemId() {
    return "item-" + (globalThis.crypto?.randomUUID?.() || String(Date.now()) + "-" + Math.random().toString(16).slice(2));
  }

  function renderPreservingActiveControl() {
    const active = document.activeElement;
    const activeId = active && typeof active.id === "string" ? active.id : "";
    const projectDropdownWasOpen = activeId === "taskWorkspaceProject"
      && Boolean(overlay?.querySelector(".task-workspace-project-dropdown:not([hidden])"));
    const selection = activeId && typeof active?.selectionStart === "number" && typeof active?.selectionEnd === "number"
      ? { start: active.selectionStart, end: active.selectionEnd, direction: active.selectionDirection || "none" }
      : null;
    render();
    if (!activeId) return;
    const next = byId(activeId);
    if (!next || typeof next.focus !== "function") return;
    if (activeId === "taskWorkspaceProject" && !projectDropdownWasOpen) next.dataset.suppressOpenOnFocus = "true";
    next.focus({ preventScroll: true });
    if (selection && typeof next.setSelectionRange === "function") {
      try {
        next.setSelectionRange(selection.start, selection.end, selection.direction);
      } catch (_) {}
    }
  }

  async function loadProjectOptions() {
    if (!state) return;
    const owner = state;
    owner.projectOptionsLoading = true;
    try {
      const data = await api("/api/projects", { timeoutMs: 15000 });
      if (state !== owner) return;
      owner.projectOptions = Array.isArray(data?.projects) ? data.projects.slice() : [];
    } catch (error) {
      if (state !== owner) return;
      owner.projectOptions = [];
    } finally {
      if (state === owner) {
        owner.projectOptionsLoading = false;
        if (["editor", "list"].includes(state.route)) renderPreservingActiveControl();
      }
    }
  }

  async function loadWorkspaceOptions() {
    if (!state) return;
    const owner = state;
    const token = ++workspaceOptionsToken;
    const editorProject = String(editorDraft()?.items?.[state.index]?.project || "").trim();
    const project = String(editorProject || (state.kind === "task" ? state.task?.project : state.project) || "").trim();
    const taskId = state.kind === "task" ? String(state.task?.task_id || "").trim() : "";
    if (!project) return;
    owner.workspaceOptionsLoading = true;
    owner.workspaceOptionsError = "";
    try {
      const query = new URLSearchParams({ project });
      if (taskId) query.set("task_id", taskId);
      const data = await api("/api/tasks/workspace-options?" + query.toString(), { timeoutMs: 15000 });
      if (state !== owner || token !== workspaceOptionsToken) return;
      owner.workspaceOptions = data && typeof data === "object" ? data : null;
      owner.workspaceOptionsError = "";
    } catch (error) {
      if (state !== owner || token !== workspaceOptionsToken) return;
      owner.workspaceOptions = null;
      owner.workspaceOptionsError = String(error?.message || "Workspace availability unavailable");
    } finally {
      if (state === owner && token === workspaceOptionsToken) {
        owner.workspaceOptionsLoading = false;
        renderPreservingActiveControl();
      }
    }
  }

  function workspaceOption(value) {
    const rows = Array.isArray(state?.workspaceOptions?.options) ? state.workspaceOptions.options : [];
    return rows.find((row) => String(row?.value || "") === String(value || "")) || null;
  }

  function blankItem(project, workflow) {
    return {
      item_id: newItemId(),
      title: "",
      prompt: "",
      goal_file: "",
      ai_validator_prompt: "",
      ai_validator_prompt_file: "",
      workflow: String(workflow || ""),
      project: String(project || ""),
      workspace: "auto",
    };
  }

  function closeCreateMenu() {
    if (createContext?.saving) return;
    if (createMenu?.open) createMenu.close();
    if (createMenu) createMenu.hidden = true;
    createContext = null;
  }

  function ensureCreateMenu() {
    if (createMenu) return createMenu;
    const menu = document.createElement("dialog");
    menu.id = "taskCreateMenu";
    menu.className = "task-create-guide";
    menu.hidden = true;
    menu.setAttribute("aria-labelledby", "taskCreateTitle");
    menu.innerHTML = `
      <div class="task-create-guide-head">
        <h2 id="taskCreateTitle" data-create-copy="task.new">New Task</h2>
        <button id="taskCreateClose" type="button" aria-label="Close">×</button>
      </div>
      <label class="task-create-request">
        <span data-create-copy="task.create_request">What do you want to do?</span>
        <textarea id="taskCreateRequest" rows="4" maxlength="24000" required></textarea>
      </label>
      <div class="task-create-kinds" role="group" aria-labelledby="taskCreateTitle">
        <button type="button" data-task-create-kind="task" aria-pressed="true" data-create-copy="task.create_single">Single task</button>
        <button type="button" data-task-create-kind="list" aria-pressed="false" data-create-copy="task.type_list">Task List</button>
      </div>
      <div class="task-create-list" hidden>
        <div class="task-create-list-items"></div>
        <button id="taskCreateAddItem" type="button" data-create-copy="task.create_add_item">Add another task</button>
      </div>
      <details class="task-create-settings">
        <summary>
          <strong data-create-copy="task.create_settings">Run settings</strong>
          <span class="task-create-setting-preview">
            <span><span data-create-copy="task.workflow">Workflow</span> · <b id="taskCreateWorkflowSummary"></b></span>
            <span><span data-create-copy="chat.agent">Agent</span> · <b id="taskCreateAgentSummary"></b></span>
            <span><span data-create-copy="task.create_workspace">Execution mode</span> · <b id="taskCreateWorkspaceSummary"></b></span>
          </span>
        </summary>
        <div class="task-create-settings-fields">
          <label><span data-create-copy="task.workflow">Workflow</span><select id="taskCreateWorkflow"></select></label>
          <label><span data-create-copy="chat.agent">Agent</span><select id="taskCreateAgent"></select></label>
          <label><span data-create-copy="task.create_workspace">Execution mode</span><select id="taskCreateWorkspace"></select></label>
        </div>
      </details>
      <p id="taskCreateSettingsError" role="status" hidden></p>
      <p class="task-create-error" role="alert" hidden></p>
      <div class="task-create-actions">
        <button id="taskCreateAdvanced" type="button" class="ghost" data-create-copy="task.create_advanced">Advanced editor</button>
        <button id="taskCreateSubmitAndRun" type="button" data-create-copy="task.create_and_run">Create and run</button>
        <button id="taskCreateSubmit" type="button" class="primary">Create Task</button>
      </div>`;
    document.body.appendChild(menu);
    createMenu = menu;
    menu.addEventListener("input", () => {
      menu.querySelector(".task-create-error").hidden = true;
      renderCreateSummary();
    });
    byId("taskCreateAddItem").addEventListener("click", () => addCreateListItem().focus());
    byId("taskCreateAdvanced").addEventListener("click", () => openNew(readCreateOptions()));
    byId("taskCreateSubmitAndRun").addEventListener("click", () => void submitSimpleTask(true));
    byId("taskCreateSubmit").addEventListener("click", () => void submitSimpleTask());
    byId("taskCreateClose").addEventListener("click", closeCreateMenu);
    menu.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeCreateMenu();
    });
    menu.querySelectorAll("[data-task-create-kind]").forEach((button) => {
      button.addEventListener("click", () => {
        if (!createContext || button.disabled) return;
        menu.querySelector(".task-create-error").hidden = true;
        createContext.list = button.dataset.taskCreateKind === "list";
        if (createContext.list && !menu.querySelector(".task-create-list-items textarea")) addCreateListItem();
        renderCreateSummary();
      });
    });
    return menu;
  }

  function syncCreateMenuCopy() {
    if (!createMenu) return;
    createMenu.querySelectorAll("[data-create-copy]").forEach((node) => {
      node.textContent = tr(node.dataset.createCopy, node.textContent);
    });
    byId("taskCreateClose").setAttribute("aria-label", tr("common.close", "Close"));
  }

  function setCreateOptions(id, choices, selected) {
    const select = byId(id);
    select.replaceChildren(...choices.map(({ value, label, disabled }) => {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      option.disabled = !!disabled;
      return option;
    }));
    if (choices.some((option) => option.value === selected)) select.value = selected;
  }

  function addCreateListItem() {
    const row = document.createElement("div");
    const label = document.createElement("label");
    const caption = document.createElement("span");
    caption.dataset.createItemLabel = "";
    const field = document.createElement("textarea");
    field.rows = 2;
    field.maxLength = byId("taskCreateRequest").maxLength;
    label.append(caption, field);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "×";
    remove.setAttribute("aria-label", tr("task.create_remove_item", "Remove task"));
    remove.onclick = () => {
      row.remove();
      const fields = createMenu.querySelectorAll(".task-create-list-items textarea");
      if (!fields.length) addCreateListItem().focus();
      else {
        renderCreateSummary();
        byId("taskCreateAddItem").focus();
      }
    };
    row.append(label, remove);
    createMenu.querySelector(".task-create-list-items").appendChild(row);
    renderCreateSummary();
    return field;
  }

  function readCreateOptions() {
    const fields = [byId("taskCreateRequest")];
    if (createContext.list) fields.push(...createMenu.querySelectorAll(".task-create-list-items textarea"));
    return {
      ...createContext,
      requests: fields.map((field) => field.value.trim()),
      workflow: byId("taskCreateWorkflow").value,
      backend: byId("taskCreateAgent").value,
      workspace: byId("taskCreateWorkspace").value,
    };
  }

  function persistNewTask(project, draft, requestId, run = false) {
    return api("/api/tasks/create", {
      method: "POST",
      body: JSON.stringify({ project, draft, request_id: requestId, run }),
    });
  }

  async function submitSimpleTask(run = false) {
    const context = createContext;
    if (!context || byId("taskCreateSubmit").disabled) return;
    const options = readCreateOptions();
    const fingerprint = JSON.stringify([options.requests, options.workflow, options.backend, options.workspace, run]);
    if (context.fingerprint !== fingerprint) {
      context.fingerprint = fingerprint;
      context.requestId = newRequestId("task-create");
      context.draft = buildNewTaskDraft(options);
    }
    const note = createMenu.querySelector(".task-create-error");
    note.hidden = true;
    context.saving = true;
    renderCreateSummary();
    try {
      const task = await persistNewTask(context.project, context.draft, context.requestId, run);
      context.saving = false;
      closeCreateMenu();
      openTask(task, options);
      byId("taskWorkspaceStartTask")?.focus();
      onTaskChanged?.(task);
    } catch (error) {
      note.textContent = error.message;
      note.hidden = false;
    } finally {
      context.saving = false;
      if (createContext === context) renderCreateSummary();
    }
  }

  function renderCreateSummary() {
    if (!createContext) return;
    for (const field of ["Workflow", "Agent", "Workspace"]) {
      const option = byId("taskCreate" + field).selectedOptions[0];
      byId("taskCreate" + field + "Summary").textContent = option?.textContent || "—";
    }
    const { list, loading, saving } = createContext;
    createMenu.setAttribute("aria-busy", String(!!saving));
    createMenu.querySelector(".task-create-list").hidden = !list;
    createMenu.querySelectorAll("[data-task-create-kind]").forEach((button) => {
      button.disabled = !!saving;
      button.setAttribute("aria-pressed", String((button.dataset.taskCreateKind === "list") === list));
    });
    createMenu.querySelectorAll("[data-create-item-label]").forEach((label, index) => {
      label.textContent = trf("task.create_item_number", { number: index + 2 }, "Task {number}");
    });
    for (const control of createMenu.querySelectorAll("textarea, #taskCreateAddItem, #taskCreateClose, .task-create-list-items button")) {
      control.disabled = !!saving;
    }
    for (const control of createMenu.querySelectorAll("select")) control.disabled = !!(loading || saving);
    const submit = byId("taskCreateSubmit");
    submit.textContent = tr(saving ? "task.creating" : list ? "task.create_list" : "task.create",
      saving ? "Creating…" : list ? "Create Task List" : "Create Task");
    submit.disabled = !!(loading || saving || !byId("taskCreateWorkflow").value || readCreateOptions().requests.some((value) => !value));
    byId("taskCreateSubmitAndRun").disabled = submit.disabled;
    byId("taskCreateAdvanced").disabled = !!(loading || saving);
  }

  async function loadCreateSettings(context) {
    try {
      const query = "?project=" + encodeURIComponent(context.project);
      const [preferences, catalog, workspace] = await Promise.all([
        api("/api/project/preferences" + query),
        api("/api/backends" + query),
        api("/api/tasks/workspace-options" + query),
      ]);
      if (createContext !== context) return;
      context.preferences = preferences;
      const defaultAgent = preferences.agent || catalog.default;
      setCreateOptions("taskCreateAgent", [
        { value: "", label: tr("task.create_project_agent", "Project Agent") + (defaultAgent ? " · " + defaultAgent : "") },
        ...(catalog.backends || []).map((name) => ({ value: name, label: name })),
      ], "");
      const workspaceOptions = (workspace.options || []).map((row) => ({
        value: row.value,
        label: row.reason === "local_folder"
          ? (row.value === "auto" ? "Auto → " : "") + tr("task.workspace_local", "Project folder")
          : row.reason === "git_required"
            ? tr("task.workspace_git_required", "Worktree · Git required")
          : row.value === "auto" && row.effective_mode
          ? "Auto → " + (row.effective_mode === "worktree" ? "Worktree" : "Main")
          : { auto: "Auto", worktree: "Worktree", main: "Main" }[row.value]
            + (row.enabled === false ? " · " + tr("task.create_workspace_busy", "Unavailable now") : ""),
        disabled: row.enabled === false,
      }));
      if (workspaceOptions.length) setCreateOptions("taskCreateWorkspace", workspaceOptions, "auto");
      byId("taskCreateAgent").disabled = false;
      byId("taskCreateWorkspace").disabled = false;
      const workflowSelect = byId("taskCreateWorkflow");
      if (workflowSelect.value === context.initialWorkflow && preferences.workflow) {
        workflowSelect.value = resolveWorkflowSelection(context.workflows, preferences.workflow);
      }
    } catch (error) {
      if (createContext !== context) return;
      const note = byId("taskCreateSettingsError");
      note.textContent = tr("task.create_defaults_unavailable", "Could not confirm the current Agent or execution target. Project defaults will apply.") + " " + error.message;
      note.hidden = false;
    } finally {
      if (createContext === context) {
        context.loading = false;
        renderCreateSummary();
      }
    }
  }

  function openCreateMenu({ anchor, project, workflows = [], prompts = [], workflow = "", prompt = "" }) {
    const projectPath = String(project || "").trim();
    if (!projectPath) {
      showError?.("Select a Project before creating a Task.", "New Task unavailable");
      return;
    }
    const menu = ensureCreateMenu();
    if (menu.open) return;
    syncCreateMenuCopy();
    const rows = workflows.filter((row) => !row?.hidden);
    const initialWorkflow = resolveWorkflowSelection(rows, workflow);
    createContext = { project: projectPath, workflows: rows, prompts, returnFocus: anchor, initialWorkflow, loading: true, list: false };
    setCreateOptions("taskCreateWorkflow", rows.map((row) => ({
      value: String(row.path || row.id || ""),
      label: String(row.display_name || row.name || row.path || ""),
    })), initialWorkflow);
    setCreateOptions("taskCreateAgent", [{ value: "", label: tr("task.create_project_agent", "Project Agent") }], "");
    setCreateOptions("taskCreateWorkspace", [{ value: "auto", label: "Auto" }], "auto");
    byId("taskCreateAgent").disabled = true;
    byId("taskCreateWorkspace").disabled = true;
    const note = byId("taskCreateSettingsError");
    note.textContent = rows.length ? "" : tr("task.create_no_workflow", "No Workflow is available for this Project.");
    note.hidden = !!rows.length;
    byId("taskCreateRequest").value = prompt;
    menu.querySelector(".task-create-list-items").replaceChildren();
    menu.querySelector(".task-create-error").hidden = true;
    menu.querySelector("details").open = false;
    menu.hidden = false;
    menu.showModal();
    byId("taskCreateRequest").focus();
    renderCreateSummary();
    void loadCreateSettings(createContext);
  }

  function isDraftState() { return state?.kind === "draft"; }
  function editorDraft() { return state?.kind === "task" ? state.editDraft : state?.draft; }
  function yamlDirty() {
    return state?.route === "yaml" && String(state.yamlText || "") !== String(state.yamlOriginal || "");
  }

  function isDirty() {
    if (yamlDirty()) return true;
    if (isDraftState()) return draftSignature(state.draft) !== state.original;
    return state?.kind === "task"
      && !!state.editDraft
      && (state.route === "list" || state.route === "editor")
      && draftSignature(state.editDraft) !== state.editOriginal;
  }

  function isNewTaskListDraft() {
    return !!(isDraftState() && state.createOnSave && state.creationKind === "list");
  }

  function isNewTaskListChildEditor() {
    return !!(isNewTaskListDraft() && state.route === "editor" && state.editorReturn === "list");
  }

  function captureNewTaskListChildBaseline() {
    if (!isNewTaskListDraft()) return;
    state.draftChildOriginalDraft = cloneDraft(state.draft);
    state.draftChildOriginalSourceModes = cloneDraft(state.sourceModes || {});
  }

  function clearNewTaskListChildBaseline() {
    if (!state) return;
    state.draftChildOriginalDraft = null;
    state.draftChildOriginalSourceModes = null;
    state.draftEditorOriginal = "";
  }

  function restoreNewTaskListChildBaseline() {
    if (!isNewTaskListDraft() || !state.draftChildOriginalDraft) return;
    state.draft = cloneDraft(state.draftChildOriginalDraft);
    state.sourceModes = cloneDraft(state.draftChildOriginalSourceModes || {});
    state.index = Math.max(0, Math.min(state.index || 0, state.draft.items.length - 1));
    clearNewTaskListChildBaseline();
  }

  function draftChildEditorDirty() {
    return !!(
      isDraftState()
      && state.route === "editor"
      && (isNewTaskListChildEditor() || state.draft.items.length > 1)
      && state.draftEditorOriginal
      && draftSignature(state.draft) !== state.draftEditorOriginal
    );
  }

  function clearDurableTaskEditorBaseline() {
    if (!state) return;
    state.taskEditorOriginalDraft = null;
    state.taskEditorOriginalSourceModes = null;
  }

  function captureDurableTaskEditorBaseline() {
    if (state?.kind !== "task" || !state.editDraft) return;
    state.taskEditorOriginalDraft = cloneDraft(state.editDraft);
    state.taskEditorOriginalSourceModes = cloneDraft(state.sourceModes || {});
  }

  function durableTaskEditorDirty() {
    if (
      state?.kind !== "task"
      || state.route !== "editor"
      || state.editorReturn !== "list"
      || !state.taskEditorOriginalDraft
      || !state.editDraft
    ) return false;
    return (
      draftSignature(state.editDraft) !== draftSignature(state.taskEditorOriginalDraft)
      || JSON.stringify(state.sourceModes || {}) !== JSON.stringify(state.taskEditorOriginalSourceModes || {})
    );
  }

  function restoreDurableTaskEditorBaseline() {
    if (state?.kind !== "task" || !state.taskEditorOriginalDraft) return;
    state.editDraft = cloneDraft(state.taskEditorOriginalDraft);
    state.sourceModes = cloneDraft(state.taskEditorOriginalSourceModes || {});
    state.index = Math.max(0, Math.min(state.index || 0, state.editDraft.items.length - 1));
    clearDurableTaskEditorBaseline();
  }

  async function confirmDiscardIfDirty() {
    if (!isDirty()) return true;
    const durable = state?.kind === "task";
    return !!(await confirmDialog?.({
      title: durable ? "Discard Task changes?" : "Discard TaskDraft changes?",
      message: durable
        ? "Your unsaved Task edits will be lost."
        : "Your unsaved TaskDraft edits will be lost.",
      confirmLabel: "Discard",
      danger: true,
    }));
  }

  async function confirmWorkspaceLeave() {
    if (!draftChildEditorDirty()) return confirmDiscardIfDirty();
    const discardChild = await confirmDialog?.({
      title: "Discard Task changes?",
      message: "Your unsaved Task edits will be lost.",
      confirmLabel: "Discard",
      danger: true,
    });
    if (!discardChild) return false;
    const parentSignature = isNewTaskListChildEditor() && state.draftChildOriginalDraft
      ? draftSignature(state.draftChildOriginalDraft)
      : state.draftEditorOriginal;
    if (parentSignature !== state.original) {
      const discardParent = await confirmDialog?.({
        title: "Discard TaskDraft changes?",
        message: "Your unsaved TaskDraft edits will be lost.",
        confirmLabel: "Discard",
        danger: true,
      });
      if (!discardParent) return false;
    }
    return true;
  }

  async function requestClose() {
    if (!state) return closeNow();
    if (!(await confirmWorkspaceLeave())) return;
    closeNow();
  }

  function renderShellChrome() {
    const shell = byId("taskWorkspaceShell");
    const expand = byId("taskWorkspaceExpand");
    const back = byId("taskWorkspaceHeaderBack");
    const close = byId("taskWorkspaceClose");
    const expanded = !!shell?.classList.contains("expanded");
    const expandLabel = expanded
      ? tr("task.collapse_workspace", "Collapse task workspace")
      : tr("task.expand_workspace", "Expand task workspace");
    if (expand) {
      expand.textContent = expanded ? "⤡" : "⤢";
      expand.title = expandLabel;
      expand.setAttribute("aria-label", expandLabel);
      expand.setAttribute("aria-pressed", String(expanded));
    }
    if (back) back.setAttribute("aria-label", tr("task.back", "Back"));
    if (close) close.setAttribute("aria-label", tr("task.close_workspace", "Close task workspace"));
  }

  function renderHeaderActions() {
    const group = byId("taskWorkspaceHeaderActions");
    if (!group || !state) return;
    const listRoute = state.route === "list";
    const newList = listRoute && state.kind === "draft" && !!state.createOnSave && state.creationKind === "list";
    const durableList = listRoute && state.kind === "task";
    group.hidden = !(newList || durableList);

    const openWorkflowButton = byId("taskWorkspaceHeaderOpenWorkflow");
    const add = byId("taskWorkspaceHeaderAddTask");
    const move = byId("taskWorkspaceHeaderMoveExisting");
    const yaml = byId("taskWorkspaceHeaderYaml");
    const cancel = byId("taskWorkspaceHeaderCancel");
    const create = byId("taskWorkspaceHeaderCreateList");
    const createAndRun = byId("taskWorkspaceHeaderCreateAndRun");
    for (const button of [openWorkflowButton, add, move, yaml, cancel, create, createAndRun]) if (button) button.hidden = true;

    if (newList) {
      if (cancel) {
        cancel.hidden = false;
        cancel.textContent = tr("task.cancel", "Cancel");
      }
      createAndRun.hidden = false;
      createAndRun.textContent = tr("task.create_and_run", "Create and run");
      createAndRun.disabled = !state.draft?.items?.length;
      if (create) {
        create.hidden = false;
        create.textContent = tr("task.create_list", "Create Task List");
        create.disabled = !Array.isArray(state.draft?.items) || state.draft.items.length === 0;
      }
      return;
    }

    if (durableList) {
      const policy = taskEditPolicy(state.task);
      const items = Array.isArray(state.editDraft?.items) ? state.editDraft.items : (Array.isArray(state.task?.items) ? state.task.items : []);
      const selected = Number.isInteger(state.selectedListIndex) ? items[state.selectedListIndex] : null;
      const selectedWorkflow = String(selected?.workflow || "").trim();
      if (openWorkflowButton) {
        openWorkflowButton.hidden = !selectedWorkflow;
        openWorkflowButton.disabled = !selectedWorkflow;
        openWorkflowButton.textContent = tr("task.open_workflow", "Open Workflow");
      }
      // Prototype ownership: Add Task is the stable footer action. Keep the
      // legacy header button hidden so there is only one primary add target.
      if (move) {
        move.hidden = false;
        move.textContent = tr("task.move_existing", "Move existing");
        const dirty = isDirty();
        move.disabled = !policy.can_add_item || dirty;
        move.title = dirty ? "Save Task List changes before moving an existing Task" : (move.disabled ? String(policy.reason || "") : "");
      }
      if (yaml) {
        yaml.hidden = false;
        yaml.textContent = tr("task.edit_yaml", "Edit YAML");
        yaml.disabled = !policy.can_edit_yaml || items.length === 0;
        const blockedItem = Array.isArray(policy.items)
          ? policy.items.find((row) => row?.editable === false || row?.restructure === false)
          : null;
        yaml.title = yaml.disabled
          ? String(policy.reason || blockedItem?.reason || "Task List YAML is not editable in the current lifecycle state")
          : "";
      }
    }
  }

  function setWorkspaceExpanded(expanded) {
    byId("taskWorkspaceShell")?.classList.toggle("expanded", !!expanded);
    renderShellChrome();
  }

  function showNow() {
    setWorkspaceExpanded(false);
    if (overlay) {
      overlay.hidden = false;
      overlay.classList.add("open");
    }
    document.body.classList.add("task-workspace-open");
  }

  function closeNow({ restore = true } = {}) {
    hideTaskContextMenu();
    setWorkspaceExpanded(false);
    if (overlay) {
      overlay.classList.remove("open");
      overlay.hidden = true;
    }
    document.body.classList.remove("task-workspace-open");
    const focus = restore ? restoreFocus : null;
    workspaceOptionsToken += 1;
    taskProjectionToken += 1;
    state = null;
    restoreFocus = null;
    requestAnimationFrame(() => {
      // A close can be followed immediately by opening another Task surface.
      // Never let the stale close callback steal focus from the newly opened
      // prototype-style Task Editor / Task List.
      if (state || !overlay?.hidden) return;
      if (focus && document.contains(focus) && typeof focus.focus === "function") focus.focus();
    });
  }

  function focusEditorTitle() {
    byId("taskWorkspaceItemTitle")?.focus({ preventScroll: true });
  }

  async function openPromptsFromWorkspace() {
    if (typeof openPrompts !== "function") return;
    if (!(await confirmWorkspaceLeave())) return;
    closeNow({ restore: false });
    await openPrompts();
  }

  function promptsButton(id = "taskWorkspaceOpenPrompts") {
    if (typeof openPrompts !== "function") return null;
    const button = document.createElement("button");
    button.id = id;
    button.type = "button";
    button.textContent = tr("task.open_prompts", "Open Prompts");
    button.onclick = () => void openPromptsFromWorkspace();
    return button;
  }

  function touchEditor() {
    if (state?.kind === "task") state.saveRequestId = "";
  }

  function fieldErrorKey(name, index = state?.index || 0) {
    return name === "draftTitle" ? "draftTitle" : String(index) + ":" + name;
  }

  function clearFieldError(name, index = state?.index || 0) {
    if (!state?.fieldErrors) return;
    delete state.fieldErrors[fieldErrorKey(name, index)];
    state.error = "";
  }

  function appendFieldError(field, control, name, index = state?.index || 0) {
    const message = String(state?.fieldErrors?.[fieldErrorKey(name, index)] || "");
    if (!message) return;
    field.classList.add("has-error");
    control.setAttribute("aria-invalid", "true");
    const error = document.createElement("small");
    error.className = "task-workspace-field-error";
    error.id = "taskWorkspaceFieldError-" + fieldErrorKey(name, index).replace(/[^A-Za-z0-9_-]/g, "-");
    error.textContent = message;
    control.setAttribute("aria-describedby", error.id);
    field.appendChild(error);
  }

  function mapFieldError(message) {
    if (!state) return false;
    const text = String(message || "").trim();
    if (!text) return false;
    const itemMatch = text.match(/Task item\s+(\d+)/i);
    const index = itemMatch ? Math.max(0, Number(itemMatch[1]) - 1) : (state.index || 0);
    let field = "";
    if (/TaskDraft title/i.test(text)) field = "draftTitle";
    else if (/Task item\s+\d+\s+title/i.test(text)) field = "title";
    else if (/Task item\s+\d+\s+(prompt|goal_file)/i.test(text)) field = /goal_file/i.test(text) ? "goal_file" : "prompt";
    else if (/AI Validator Prompt/i.test(text)) field = /file/i.test(text) ? "ai_validator_prompt_file" : "ai_validator_prompt";
    else if (/File Validator/i.test(text)) field = "validator";
    else if (/Workflow/i.test(text)) field = "workflow";
    else if (/Project/i.test(text)) field = "project";
    else if (/workspace/i.test(text)) field = "workspace";
    if (!field) {
      state.fieldErrors = {};
      return false;
    }
    state.fieldErrors = { [fieldErrorKey(field, index)]: text };
    if (field !== "draftTitle") {
      const activeItem = editorDraft()?.items?.[index];
      if (activeItem) {
        const source = sourceState(activeItem);
        if (field === "validator") source.editorTab = "validator";
        else if (field === "ai_validator_prompt" || field === "ai_validator_prompt_file") source.editorTab = "ai";
        else if (field === "prompt" || field === "goal_file") source.editorTab = "prompt";
      }
      state.index = index;
      if (state.route === "list") {
        if (isDraftState()) {
          if (isNewTaskListDraft()) captureNewTaskListChildBaseline();
          state.draftEditorOriginal = draftSignature(state.draft);
          state.editorReturn = "list";
        }
        state.editorMode = "edit";
        state.route = "editor";
      }
    }
    return true;
  }

  function syncSingleEditorTitle(draft, item) {
    if (!draft || !item || !Array.isArray(draft.items) || draft.items.length !== 1) return;
    const explicit = String(item.title || "").trim();
    const prompt = String(item.prompt || "").trim().split(/\r?\n/)[0].trim();
    draft.title = explicit || prompt.slice(0, 72) || "New Task";
  }

  function updateItem(index, key, value) {
    const draft = editorDraft();
    const item = draft?.items?.[index];
    if (item) {
      clearFieldError(key, index);
      item[key] = value;
      if (key === "title" || key === "prompt") syncSingleEditorTitle(draft, item);
      touchEditor();
    }
  }

  function managedUploadPath(value) {
    return /(^|[\\/])\.ai-task-runner[\\/]uploads[\\/]/.test(String(value || ""));
  }

  function uploadKind(field) {
    return field === "validator" ? "validator" : field === "ai_validator_prompt_file" ? "ai-validator" : "goal";
  }

  function ensureItemId(item) {
    if (!item.item_id) item.item_id = newItemId();
    return item.item_id;
  }

  function queueUploadCancel(path) {
    const value = String(path || "").trim();
    if (!managedUploadPath(value) || !state) return;
    const project = String(state.task?.project || state.project || "");
    pendingUploadActions = pendingUploadActions
      .then(() => api("/api/tasks/upload/cancel", {
        method: "POST",
        body: JSON.stringify({
          project,
          path: value,
          request_id: newRequestId("task-upload-cancel"),
        }),
      }))
      .catch(() => {});
  }

  async function fileBase64(file) {
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = "";
    const chunk = 0x8000;
    for (let offset = 0; offset < bytes.length; offset += chunk) {
      binary += String.fromCharCode(...bytes.subarray(offset, offset + chunk));
    }
    return btoa(binary);
  }

  function chooseUpload(field, button) {
    const draft = editorDraft();
    const item = draft?.items?.[state?.index ?? -1];
    if (!item || !state) return;
    const picker = document.createElement("input");
    picker.type = "file";
    picker.hidden = true;
    document.body.appendChild(picker);
    picker.addEventListener("change", async () => {
      const file = picker.files?.[0];
      if (!file) { picker.remove(); return; }
      const original = button.textContent;
      button.disabled = true;
      button.textContent = tr("task.uploading", "Uploading…");
      try {
        const previous = String(item[field] || "");
        const data = await api("/api/tasks/upload/stage", {
          method: "POST",
          body: JSON.stringify({
            project: String(item.project || state.task?.project || state.project || ""),
            task_id: String(state.task?.task_id || ""),
            item_id: ensureItemId(item),
            kind: uploadKind(field),
            filename: file.name,
            content_base64: await fileBase64(file),
            request_id: newRequestId("task-upload-stage"),
          }),
        });
        if (previous && previous !== data.path) queueUploadCancel(previous);
        const path = String(data.path || "");
        updateItem(state.index, field, path);
        const source = sourceState(item);
        if (!source.uploadNames) source.uploadNames = {};
        source.uploadNames[field] = file.name;
        if (field === "goal_file") source.promptFile = path;
        else if (field === "ai_validator_prompt_file") source.aiFile = path;
        render();
      } catch (error) {
        state.error = String(error?.message || "Upload failed");
        state.fieldErrors = { [fieldErrorKey(field)]: state.error };
        render();
        showError?.(error.message, "Upload file failed");
      } finally {
        picker.remove();
        if (document.contains(button)) {
          button.disabled = false;
          button.textContent = original;
        }
      }
    }, { once: true });
    picker.click();
  }

  function workflowMeta(value) {
    const selected = String(value || "");
    return (Array.isArray(state?.workflows) ? state.workflows : []).find((row) => {
      const aliases = [row?.path, row?.id, row?.reference, row?.name, row?.display_name].map((entry) => String(entry || ""));
      return aliases.includes(selected);
    }) || null;
  }

  function resolveWorkflowSelection(rows, preferred = "") {
    const selected = String(preferred || "").trim();
    const values = Array.isArray(rows) ? rows : [];
    if (selected) {
      const matched = values.find((row) =>
        [row?.path, row?.id, row?.reference, row?.name, row?.display_name]
          .some((entry) => String(entry || "") === selected)
      );
      if (matched) return String(matched.path || matched.id || selected);
    }
    const fallback = values.find((row) => !row?.hidden) || values[0];
    return String(fallback?.path || fallback?.id || selected);
  }

  function workflowOptions(saved) {
    const result = [], seen = new Set();
    for (const row of (Array.isArray(state?.workflows) ? state.workflows : [])) {
      const value = String(row?.path || row?.id || "");
      if (!value || seen.has(value)) continue;
      seen.add(value);
      result.push({ value, label: String(row?.name || value) });
    }
    if (saved && !seen.has(saved)) result.unshift({ value: saved, label: saved });
    return result;
  }

  function renderDraftTitleField() {
    const wrap = document.createElement("label");
    wrap.className = "task-workspace-field";
    const label = document.createElement("span");
    label.textContent = tr("task.task_title", "Task title");
    const input = document.createElement("input");
    input.id = "taskWorkspaceDraftTitle";
    const draft = editorDraft();
    input.value = String(draft?.title || "");
    input.maxLength = 240;
    input.addEventListener("input", () => {
      clearFieldError("draftTitle");
      draft.title = input.value;
      touchEditor();
    });
    wrap.append(label, input);
    appendFieldError(wrap, input, "draftTitle");
    return wrap;
  }

  function taskEditPolicy(task = state?.task) {
    const policy = task?.edit_policy;
    if (policy && typeof policy === "object" && Array.isArray(policy.items)) return policy;
    return {
      editable: false,
      reason: "Task edit policy is unavailable; reload this Task",
      completed_item_count: 0,
      current_item_index: null,
      can_rename: false,
      can_add_item: false,
      can_edit_yaml: false,
      can_delete: false,
      restart_required: false,
      items: [],
    };
  }

  function taskItemEditPolicy(index, item = null) {
    const policy = taskEditPolicy();
    const itemId = String(item?.item_id || "");
    const matched = itemId
      ? policy.items.find((row) => String(row?.item_id || "") === itemId)
      : policy.items.find((row) => Number(row?.index) === Number(index));
    if (matched) return matched;
    return policy.editable
      ? { item_id: itemId, index, state: "future", editable: true, restructure: true, reason: "" }
      : { item_id: itemId, index, state: "locked", editable: false, restructure: false, reason: policy.reason };
  }

  function moveItemTo(index, targetIndex) {
    const draft = editorDraft();
    const items = draft?.items;
    if (!Array.isArray(items) || index < 0 || index >= items.length || targetIndex < 0 || targetIndex >= items.length) return;
    const insertAt = index < targetIndex ? targetIndex - 1 : targetIndex;
    if (insertAt === index) return;
    if (state?.kind === "task") {
      const currentPolicy = taskItemEditPolicy(index, items[index]);
      const targetPolicy = taskItemEditPolicy(targetIndex, items[targetIndex]);
      if (!currentPolicy.restructure || !targetPolicy.restructure) return;
    }
    const [item] = items.splice(index, 1);
    items.splice(insertAt, 0, item);
    state.selectedListIndex = insertAt;
    touchEditor();
    render();
  }

  function moveItem(index, delta) {
    const draft = editorDraft();
    const items = draft?.items;
    const next = index + delta;
    if (!Array.isArray(items) || next < 0 || next >= items.length) return;
    if (state?.kind === "task") {
      const currentPolicy = taskItemEditPolicy(index, items[index]);
      const targetPolicy = taskItemEditPolicy(next, items[next]);
      if (!currentPolicy.restructure || !targetPolicy.restructure) return;
    }
    const [item] = items.splice(index, 1);
    items.splice(next, 0, item);
    if (state?.kind === "task") state.selectedListIndex = next;
    touchEditor();
    render();
  }

  function removeItem(index) {
    const draft = editorDraft();
    const items = draft?.items;
    if (!Array.isArray(items) || !items.length) return;
    if (state?.kind === "task" && items.length <= 1) return;
    if (state?.kind === "task" && !taskItemEditPolicy(index, items[index]).restructure) return;
    items.splice(index, 1);
    state.index = Math.min(state.index, items.length - 1);
    if (Number.isInteger(state?.listInfoIndex)) {
      if (state.listInfoIndex === index) state.listInfoIndex = null;
      else if (state.listInfoIndex > index) state.listInfoIndex -= 1;
    }
    if (Number.isInteger(state?.selectedListIndex)) {
      if (!items.length) state.selectedListIndex = null;
      else if (state.selectedListIndex === index) state.selectedListIndex = Math.min(index, items.length - 1);
      else if (state.selectedListIndex > index) state.selectedListIndex -= 1;
    }
    touchEditor();
    render();
  }

  function editItem(index) {
    if (state?.kind === "task") {
      beginTaskEdit(index, "list");
      return;
    }
    if (isNewTaskListDraft()) captureNewTaskListChildBaseline();
    state.draftEditorOriginal = draftSignature(state.draft);
    state.editorReturn = "list";
    state.editorMode = "edit";
    state.route = "editor";
    state.index = index;
    render();
    focusEditorTitle();
  }

  function taskMutationBlockedReason(task = state?.task) {
    const policy = taskEditPolicy(task);
    return policy.editable ? "" : String(policy.reason || "Task editing is unavailable");
  }

  function selectTaskListRow(index) {
    if (!state || state.route !== "list") return;
    state.selectedListIndex = Number(index);
    document.querySelectorAll(".task-workspace-list-row").forEach((row, rowIndex) => {
      const selected = rowIndex === state.selectedListIndex;
      row.classList.toggle("selected", selected);
      row.setAttribute("aria-selected", String(selected));
    });
    renderHeaderActions();
  }

  function hideTaskContextMenu() {
    if (!taskContextMenu) return;
    taskContextMenu.hidden = true;
    taskContextState = null;
  }

  function setTaskContextAction(name, { visible = true, enabled = true, label = "" } = {}) {
    const button = taskContextMenu?.querySelector(`[data-task-context-action="${name}"]`);
    if (!button) return;
    button.hidden = !visible;
    button.disabled = !enabled;
    if (label) {
      const span = button.querySelector("span");
      if (span) span.textContent = label;
      button.setAttribute("aria-label", label);
    }
  }

  function positionTaskContextMenu(x, y) {
    if (!taskContextMenu) return;
    taskContextMenu.hidden = false;
    const width = 205;
    const height = 220;
    taskContextMenu.style.left = Math.min(window.innerWidth - width - 8, Math.max(8, Number(x) || 8)) + "px";
    taskContextMenu.style.top = Math.min(window.innerHeight - height - 8, Math.max(8, Number(y) || 8)) + "px";
  }

  function openTaskItemContextMenu(event, index, item, policy, values) {
    if (state?.kind !== "task") return;
    event?.preventDefault?.();
    event?.stopPropagation?.();
    selectTaskListRow(index);
    const workflow = String(item?.workflow || "").trim();
    const canEdit = policy?.editable !== false;
    const canRemove = canEdit && policy?.restructure !== false && values.length > 1;
    taskContextState = { index };
    setTaskContextAction("edit", { visible: true, enabled: canEdit, label: tr("task.edit_action", "Edit") });
    setTaskContextAction("info", { visible: true, enabled: true, label: tr("task.info_action", "Info") });
    setTaskContextAction("workflow", {
      visible: true,
      enabled: Boolean(workflow && workflow !== "—" && workflow !== "Tasks"),
      label: tr("task.open_workflow", "Open Workflow"),
    });
    setTaskContextAction("remove", { visible: true, enabled: canRemove, label: tr("task.remove", "Remove") });
    positionTaskContextMenu(event?.clientX, event?.clientY);
  }

  function renderTaskRows(items, { editable = false, itemPolicies = null, onEdit = null, disabledEditReason = "", listWorkspace = false } = {}) {
    const values = Array.isArray(items) ? items : [];
    const list = document.createElement("div");
    list.className = "task-workspace-list";
    let dragIndex = null;
    const clearDragState = () => {
      dragIndex = null;
      list.querySelectorAll(".task-workspace-list-row").forEach((node) => node.classList.remove("dragging", "drag-over"));
    };

    values.forEach((item, index) => {
      const row = document.createElement("article");
      row.className = "task-workspace-list-row" + (editable || listWorkspace ? "" : " task-workspace-info-row");
      row.classList.toggle("selected", Number.isInteger(state?.selectedListIndex) && state.selectedListIndex === index);
      row.setAttribute("aria-selected", String(Number.isInteger(state?.selectedListIndex) && state.selectedListIndex === index));
      // The accepted prototype only gives durable Task List rows a single-click
      // selection state. New Task List draft rows use double-click/Enter to edit
      // and must not gain a production-only selected highlight on a normal click.
      if (state?.kind === "task") {
        row.addEventListener("click", (event) => {
          if (event.target.closest("button")) return;
          selectTaskListRow(index);
        });
      }
      const rowPolicy = Array.isArray(itemPolicies)
        ? (String(item.item_id || "")
          ? itemPolicies.find((value) => String(value?.item_id || "") === String(item.item_id || ""))
          : itemPolicies[index])
        : null;
      const policy = rowPolicy || { editable: true, restructure: true, reason: "" };
      const rowState = String(rowPolicy?.state || "");
      const stateLabel = ["completed", "current", "future"].includes(rowState)
        ? rowState.toUpperCase()
        : "";
      if (state?.kind === "task") {
        row.classList.toggle("done", rowState === "completed");
        row.classList.toggle("current", rowState === "current");
        row.addEventListener("contextmenu", (event) => openTaskItemContextMenu(event, index, item, policy, values));
      }

      const durableWorkspaceGrip = listWorkspace && state?.kind === "task";
      if (editable || durableWorkspaceGrip) {
        const grip = document.createElement("span");
        grip.className = "task-workspace-drag-grip";
        grip.setAttribute("aria-hidden", "true");
        grip.textContent = state?.kind === "task" ? "⠿" : "⋮⋮";
        row.appendChild(grip);
        row.draggable = editable && policy.restructure !== false;
        if (editable) row.tabIndex = 0;
        if (!row.draggable && policy.reason) row.title = String(policy.reason);
      }

      const number = document.createElement("span");
      number.className = "task-workspace-list-number";
      number.textContent = String(index + 1);

      const copy = document.createElement("div");
      copy.className = "task-workspace-list-copy";
      const title = document.createElement("strong");
      title.textContent = String(item.title || "Task " + (index + 1));
      const meta = document.createElement("small");
      const projectName = String(item.project || "").replace(/[\\/]+$/, "").split(/[\\/]/).filter(Boolean).pop() || String(item.project || "");
      meta.textContent = [projectName, String(item.workflow || "Workflow")].filter(Boolean).join(" · ");
      copy.append(title, meta);
      row.append(number, copy);

      if (editable) {
        row.addEventListener("dblclick", (event) => {
          if (event.target.closest("button")) return;
          if (state?.kind === "task") selectTaskListRow(index);
          if (policy.editable !== false) editItem(index);
        });
        row.addEventListener("keydown", (event) => {
          if (event.target.closest("button, input, select, textarea")) return;
          if (event.key === "Enter" && policy.editable !== false) {
            event.preventDefault();
            editItem(index);
            return;
          }
          if (event.altKey && event.key === "ArrowUp" && index > 0) {
            event.preventDefault();
            moveItem(index, -1);
            return;
          }
          if (event.altKey && event.key === "ArrowDown" && index < values.length - 1) {
            event.preventDefault();
            moveItem(index, 1);
          }
        });
        row.addEventListener("dragstart", (event) => {
          if (event.target.closest("button") || policy.restructure === false) {
            event.preventDefault();
            return;
          }
          dragIndex = index;
          row.classList.add("dragging");
          if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
        });
        row.addEventListener("dragover", (event) => {
          if (dragIndex == null || policy.restructure === false) return;
          if (state?.kind === "task") {
            const sourcePolicy = taskItemEditPolicy(dragIndex, values[dragIndex]);
            if (!sourcePolicy.restructure || !policy.restructure) return;
          }
          event.preventDefault();
          row.classList.add("drag-over");
          if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
        });
        row.addEventListener("dragleave", () => row.classList.remove("drag-over"));
        row.addEventListener("drop", (event) => {
          if (dragIndex == null) return;
          event.preventDefault();
          const source = dragIndex;
          clearDragState();
          moveItemTo(source, index);
        });
        row.addEventListener("dragend", clearDragState);

        const actions = document.createElement("div");
        actions.className = "task-workspace-list-actions";
        const workspaceChip = document.createElement("span");
        workspaceChip.className = "task-workspace-list-chip" + (String(item.workspace || "").toLowerCase() === "worktree" ? " worktree" : "");
        workspaceChip.textContent = String(item.workspace || "auto").toUpperCase();
        actions.appendChild(workspaceChip);
        if (stateLabel) {
          const stateChip = document.createElement("span");
          stateChip.className = "task-workspace-list-state " + String(rowPolicy?.state || "");
          stateChip.textContent = stateLabel;
          actions.appendChild(stateChip);
        }

        if (state?.kind === "task") {
          const more = document.createElement("button");
          more.type = "button";
          more.className = "task-workspace-row-more";
          more.textContent = "⋯";
          more.title = tr("task.more_actions", "More actions");
          more.setAttribute("aria-label", tr("task.more_actions", "More actions"));
          more.onclick = (event) => {
            const rect = more.getBoundingClientRect();
            openTaskItemContextMenu(
              {
                preventDefault: () => event.preventDefault(),
                stopPropagation: () => event.stopPropagation(),
                clientX: rect.right - 4,
                clientY: rect.bottom + 4,
              },
              index,
              item,
              policy,
              values,
            );
          };
          actions.appendChild(more);
        } else {
          const moveUp = document.createElement("button");
          moveUp.type = "button";
          moveUp.className = "task-workspace-row-up";
          moveUp.textContent = "↑";
          moveUp.title = tr("task.move_up", "Move up");
          moveUp.setAttribute("aria-label", tr("task.move_up", "Move up"));
          moveUp.disabled = index === 0 || policy.restructure === false;
          moveUp.onclick = () => moveItem(index, -1);

          const moveDown = document.createElement("button");
          moveDown.type = "button";
          moveDown.className = "task-workspace-row-down";
          moveDown.textContent = "↓";
          moveDown.title = tr("task.move_down", "Move down");
          moveDown.setAttribute("aria-label", tr("task.move_down", "Move down"));
          moveDown.disabled = index === values.length - 1 || policy.restructure === false;
          moveDown.onclick = () => moveItem(index, 1);

          const edit = document.createElement("button");
          edit.type = "button";
          edit.className = "task-workspace-row-edit";
          edit.textContent = tr("task.edit_action", "Edit");
          edit.disabled = policy.editable === false;
          edit.title = edit.disabled ? String(policy.reason || disabledEditReason || "") : "";
          edit.onclick = () => editItem(index);

          const remove = document.createElement("button");
          remove.type = "button";
          remove.className = "danger-item";
          remove.textContent = "×";
          remove.setAttribute("aria-label", tr("task.remove", "Remove"));
          remove.disabled = policy.restructure === false;
          remove.title = remove.disabled && policy.reason ? String(policy.reason) : tr("task.remove", "Remove");
          remove.onclick = () => removeItem(index);

          actions.append(moveUp, moveDown, edit, remove);
        }
        row.appendChild(actions);
      } else if (typeof onEdit === "function" || disabledEditReason) {
        row.addEventListener("dblclick", (event) => {
          if (event.target.closest("button")) return;
          selectTaskListRow(index);
          if (typeof onEdit === "function" && !disabledEditReason) onEdit(index);
        });
        const actions = document.createElement("div");
        actions.className = "task-workspace-list-actions";
        const workspaceChip = document.createElement("span");
        workspaceChip.className = "task-workspace-list-chip" + (String(item.workspace || "").toLowerCase() === "worktree" ? " worktree" : "");
        workspaceChip.textContent = String(item.workspace || "auto").toUpperCase();
        actions.appendChild(workspaceChip);
        if (stateLabel) {
          const stateChip = document.createElement("span");
          stateChip.className = "task-workspace-list-state " + String(rowPolicy?.state || "");
          stateChip.textContent = stateLabel;
          actions.appendChild(stateChip);
        }
        if (state?.kind === "task") {
          const more = document.createElement("button");
          more.type = "button";
          more.className = "task-workspace-row-more";
          more.textContent = "⋯";
          more.title = tr("task.more_actions", "More actions");
          more.setAttribute("aria-label", tr("task.more_actions", "More actions"));
          more.onclick = (event) => {
            const rect = more.getBoundingClientRect();
            openTaskItemContextMenu(
              {
                preventDefault: () => event.preventDefault(),
                stopPropagation: () => event.stopPropagation(),
                clientX: rect.right - 4,
                clientY: rect.bottom + 4,
              },
              index,
              item,
              policy,
              values,
            );
          };
          actions.appendChild(more);
        } else {
          const edit = document.createElement("button");
          edit.type = "button";
          edit.className = "task-workspace-durable-edit";
          edit.textContent = tr("task.edit_action", "Edit");
          if (disabledEditReason) {
            edit.disabled = true;
            edit.title = disabledEditReason;
          } else {
            edit.onclick = () => onEdit(index);
          }
          actions.appendChild(edit);
        }
        row.appendChild(actions);
      }
      list.appendChild(row);
    });
    return list;
  }
  function listInfoRow(grid, labelText, value) {
    const label = document.createElement("span");
    label.textContent = labelText;
    grid.appendChild(label);
    if (value instanceof Node) grid.appendChild(value);
    else {
      const strong = document.createElement("strong");
      strong.textContent = String(value ?? "");
      grid.appendChild(strong);
    }
  }

  function showTaskListItemInfo(index) {
    if (!state || state.kind !== "task" || state.route !== "list") return;
    const items = Array.isArray(state.editDraft?.items)
      ? state.editDraft.items
      : (Array.isArray(state.task?.items) ? state.task.items : []);
    const next = Number(index);
    if (!Number.isInteger(next) || next < 0 || next >= items.length) return;
    state.selectedListIndex = next;
    state.listInfoIndex = next;
    render();
  }

  function taskListInspector(task, items) {
    const index = state?.listInfoIndex;
    if (!Number.isInteger(index) || index < 0 || index >= items.length) return null;
    const item = items[index];
    const policy = taskEditPolicy(task);
    const itemId = String(item?.item_id || "");
    const itemPolicy = Array.isArray(policy.items)
      ? (itemId
        ? policy.items.find((row) => String(row?.item_id || "") === itemId)
        : policy.items[index])
      : null;
    const workflow = workflowMeta(String(item?.workflow || ""));
    const prompt = item?.goal_file
      ? "File · " + String(item.goal_file)
      : (String(item?.prompt || "").trim() ? "Write" : "—");
    const ai = !workflow?.has_ai_validator
      ? "—"
      : String(item?.ai_validator_prompt || "").trim()
        ? "Custom text"
        : String(item?.ai_validator_prompt_file || "").trim()
          ? "File · " + String(item.ai_validator_prompt_file)
          : "Workflow default";
    const workspaceValue = String(item?.workspace || "auto").toLowerCase();
    const workspace = workspaceValue === "worktree"
      ? "WORKTREE"
      : (workspaceValue === "main" ? "Main" : "Auto");
    const runtime = taskRuntimeStatus(task);
    return {
      index,
      item,
      status: task.run?.item_index === index && runtime.action === "merge"
        ? tr(runtime.labelKey, runtime.fallback)
        : String(itemPolicy?.state || "future").replace(/^./, (value) => value.toUpperCase()),
      prompt,
      ai,
      workspace,
      branch: String(item?.branch || "—"),
      path: String(item?.execution_root || item?.executionRoot || "—"),
    };
  }

  function listTitleControl() {
    const draft = editorDraft();
    const wrap = document.createElement("label");
    wrap.className = "task-workspace-list-draft-control";
    const input = document.createElement("input");
    input.id = "taskWorkspaceDraftTitle";
    input.autocomplete = "off";
    input.value = String(draft?.title || "");
    input.maxLength = 240;
    input.addEventListener("input", () => {
      clearFieldError("draftTitle");
      draft.title = input.value;
      touchEditor();
      const shellTitle = byId("taskWorkspaceTitle");
      if (shellTitle) shellTitle.textContent = input.value.trim() || tr("task.new_list", "New Task List");
    });
    wrap.appendChild(input);
    appendFieldError(wrap, input, "draftTitle");
    return wrap;
  }

  function listDraftProjectControl() {
    const select = document.createElement("select");
    select.id = "taskWorkspaceListProject";
    const current = String(state.draft?.project || state.project || "");
    const rows = Array.isArray(state.projectOptions) ? state.projectOptions : [];
    const seen = new Set();
    const add = (value, label) => {
      const path = String(value || "").trim();
      if (!path || seen.has(path)) return;
      seen.add(path);
      const option = document.createElement("option");
      option.value = path;
      option.textContent = String(label || path);
      select.appendChild(option);
    };
    add(current, current);
    for (const row of rows) add(row?.path, [row?.name, row?.path].filter(Boolean).join(" · "));
    select.value = current;
    select.addEventListener("change", () => {
      state.project = select.value;
      state.draft.project = select.value;
      touchEditor();
    });
    return select;
  }

  function moveExistingEligible(task) {
    return Boolean(
      task
      && String(task.task_id || "") !== String(state?.task?.task_id || "")
      && String(task.status || "") === "new"
      && Array.isArray(task.items)
      && task.items.length === 1
      && task.edit_policy?.can_delete === true
      && !task.edit_policy?.can_cleanup
    );
  }

  async function loadMoveExistingCandidates() {
    if (state?.kind !== "task" || !state.task) return;
    const owner = state;
    owner.moveExistingLoading = true;
    owner.moveExistingError = "";
    render();
    try {
      const data = await api("/api/tasks?project=" + encodeURIComponent(String(owner.task.project || "")), { timeoutMs: 15000 });
      if (state !== owner) return;
      owner.moveExistingCandidates = (Array.isArray(data?.tasks) ? data.tasks : []).filter(moveExistingEligible);
      if (owner.moveExistingSelected && !owner.moveExistingCandidates.some((row) => String(row.task_id) === owner.moveExistingSelected)) {
        owner.moveExistingSelected = "";
        owner.moveExistingRequestId = "";
      }
    } catch (error) {
      if (state !== owner) return;
      owner.moveExistingCandidates = [];
      owner.moveExistingError = String(error?.message || "Eligible Tasks failed to load");
    } finally {
      if (state === owner) {
        owner.moveExistingLoading = false;
        render();
      }
    }
  }

  function closeMoveExistingChooser({ restoreFocus = true } = {}) {
    if (!state || state.moveExistingBusy) return;
    state.moveExistingOpen = false;
    state.moveExistingSelected = "";
    state.moveExistingRequestId = "";
    state.moveExistingError = "";
    render();
    if (restoreFocus) {
      requestAnimationFrame(() => byId("taskWorkspaceHeaderMoveExisting")?.focus?.({ preventScroll: true }));
    }
  }

  function toggleMoveExisting() {
    if (state?.kind !== "task" || !state.task || isDirty()) return;
    if (state.moveExistingOpen) {
      closeMoveExistingChooser();
      return;
    }
    state.moveExistingOpen = true;
    state.moveExistingSelected = "";
    state.moveExistingRequestId = "";
    state.moveExistingError = "";
    void loadMoveExistingCandidates();
  }

  async function moveExistingSelected() {
    if (state?.kind !== "task" || !state.task || isDirty()) return;
    const sourceTaskId = String(state.moveExistingSelected || "");
    if (!sourceTaskId || state.moveExistingBusy) return;
    if (!state.moveExistingRequestId) state.moveExistingRequestId = newRequestId("task-move-existing");
    const owner = state;
    owner.moveExistingBusy = true;
    owner.moveExistingError = "";
    render();
    try {
      const updated = await api("/api/tasks/move-existing", {
        method: "POST",
        body: JSON.stringify({
          project: owner.task.project,
          target_task_id: owner.task.task_id,
          source_task_id: sourceTaskId,
          request_id: owner.moveExistingRequestId,
          expected_updated_at: owner.task.updated_at,
        }),
      });
      if (state !== owner) return;
      owner.task = cloneDraft(updated);
      owner.editDraft = taskDraftFromRecord(owner.task);
      owner.editOriginal = draftSignature(owner.editDraft);
      owner.saveRequestId = "";
      owner.moveExistingOpen = false;
      owner.moveExistingSelected = "";
      owner.moveExistingRequestId = "";
      owner.moveExistingCandidates = [];
      owner.moveExistingError = "";
      render();
      await onTaskChanged?.();
      showToast?.(tr("task.move_success", "New Task moved here"));
    } catch (error) {
      if (state !== owner) return;
      owner.moveExistingError = String(error?.message || "Move existing Task failed");
      render();
      showError?.(owner.moveExistingError, "Move existing Task failed");
    } finally {
      if (state === owner) {
        owner.moveExistingBusy = false;
        render();
      }
    }
  }

  function createMoveExistingChooser() {
    const modal = document.createElement("div");
    modal.className = "task-workspace-move-overlay";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-labelledby", "taskWorkspaceMoveTitle");
    modal.tabIndex = -1;
    modal.addEventListener("mousedown", (event) => {
      if (event.target === modal && !state?.moveExistingBusy) closeMoveExistingChooser();
    });

    const chooser = document.createElement("section");
    chooser.className = "task-workspace-move-existing";

    const head = document.createElement("header");
    head.className = "task-workspace-move-head";
    const headCopy = document.createElement("div");
    const title = document.createElement("h2");
    title.id = "taskWorkspaceMoveTitle";
    title.textContent = tr("task.move_existing_title", "Move existing Task");
    const subtitle = document.createElement("p");
    subtitle.textContent = tr("task.move_existing_subtitle", "Move an unused New + Idle Task into this Task List.");
    headCopy.append(title, subtitle);
    const close = document.createElement("button");
    close.type = "button";
    close.className = "task-workspace-move-close";
    close.setAttribute("aria-label", tr("task.close", "Close"));
    close.textContent = "×";
    close.disabled = !!state.moveExistingBusy;
    close.onclick = () => closeMoveExistingChooser();
    head.append(headCopy, close);
    chooser.appendChild(head);

    const body = document.createElement("div");
    body.className = "task-workspace-move-body";
    const note = document.createElement("div");
    note.className = "task-workspace-move-note";
    const strong = document.createElement("strong");
    strong.textContent = tr("task.move_existing_rule", "Only unused New tasks can be moved.");
    const span = document.createElement("span");
    span.textContent = tr("task.move_existing_help", "The original Board card is retired and its Task ID is kept as origin metadata.");
    note.append(strong, span);
    body.appendChild(note);

    const list = document.createElement("div");
    list.className = "task-workspace-move-options";
    if (state.moveExistingLoading) {
      const loading = document.createElement("div");
      loading.className = "task-workspace-move-empty";
      loading.textContent = tr("task.move_loading", "Loading eligible Tasks…");
      list.appendChild(loading);
    } else if (state.moveExistingError) {
      const error = document.createElement("div");
      error.className = "task-workspace-move-empty danger";
      error.textContent = state.moveExistingError;
      list.appendChild(error);
    } else {
      const candidates = Array.isArray(state.moveExistingCandidates) ? state.moveExistingCandidates : [];
      if (!candidates.length) {
        const empty = document.createElement("div");
        empty.className = "task-workspace-move-empty";
        empty.textContent = tr("task.move_empty", "No eligible New tasks. Only standalone New Tasks can be moved.");
        list.appendChild(empty);
      }
      for (const task of candidates) {
        const option = document.createElement("button");
        option.type = "button";
        option.className = "task-workspace-move-option";
        option.classList.toggle("selected", String(task.task_id || "") === String(state.moveExistingSelected || ""));
        option.dataset.moveExistingTaskId = String(task.task_id || "");
        const copy = document.createElement("div");
        const optionTitle = document.createElement("strong");
        optionTitle.textContent = String(task.title || task.task_id || "Task");
        const meta = document.createElement("small");
        meta.textContent = [
          String(task.task_id || ""),
          String(task.project || ""),
          String(task.items?.[0]?.workflow || ""),
        ].filter(Boolean).join(" · ");
        copy.append(optionTitle, meta);
        const status = document.createElement("span");
        status.textContent = "New";
        option.append(copy, status);
        option.addEventListener("click", () => {
          state.moveExistingSelected = String(task.task_id || "");
          state.moveExistingRequestId = "";
          render();
        });
        list.appendChild(option);
      }
    }
    body.appendChild(list);
    chooser.appendChild(body);

    const actions = document.createElement("footer");
    actions.className = "task-workspace-move-actions";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.textContent = tr("task.cancel", "Cancel");
    cancel.disabled = !!state.moveExistingBusy;
    cancel.onclick = () => closeMoveExistingChooser();
    const confirm = document.createElement("button");
    confirm.type = "button";
    confirm.className = "primary";
    confirm.textContent = state.moveExistingBusy ? tr("task.moving", "Moving…") : tr("task.move_here", "Move here");
    confirm.disabled = !state.moveExistingSelected || !!state.moveExistingBusy || !!state.moveExistingLoading;
    confirm.onclick = () => void moveExistingSelected();
    actions.append(cancel, confirm);
    chooser.appendChild(actions);

    modal.appendChild(chooser);
    return modal;
  }

  function createTaskListTools() {
    const wrap = document.createElement("div");
    wrap.className = "task-workspace-list-tools-wrap";
    wrap.hidden = true;
    return wrap;
  }

  function createTaskListAddButton({ enabled = true, first = false, onClick, reason = "" } = {}) {
    const add = document.createElement("button");
    add.id = "taskWorkspaceAddTask";
    add.type = "button";
    add.className = first ? "task-workspace-empty-list-cta" : "task-workspace-add-task-footer";
    if (first) {
      const strong = document.createElement("strong");
      strong.textContent = tr("task.empty_list", "No tasks yet");
      const span = document.createElement("span");
      span.textContent = tr("task.add_first", "+ Add first task");
      add.append(strong, span);
    } else {
      const plus = document.createElement("span");
      plus.className = "task-workspace-add-task-plus";
      plus.textContent = "＋";
      const strong = document.createElement("strong");
      strong.textContent = tr("task.add_label", "Add task");
      add.append(plus, strong);
    }
    add.disabled = !enabled;
    add.title = !enabled ? reason : "";
    if (enabled) add.onclick = onClick;
    return add;
  }

  function buildTaskListPage({ items, editable, canAdd, canYaml, reason = "", durableTask = null } = {}) {
    if (!Number.isInteger(state?.selectedListIndex) || state.selectedListIndex < 0 || state.selectedListIndex >= (items || []).length) {
      state.selectedListIndex = null;
    }
    const page = document.createElement("div");
    page.className = "task-workspace-list-page";

    const main = document.createElement("main");
    main.className = "task-workspace-list-main";
    const intro = document.createElement("div");
    intro.className = "task-workspace-list-intro";
    const introCopy = document.createElement("div");
    const introTitle = document.createElement("strong");
    introTitle.textContent = tr("task.order", "Task order");
    const introText = document.createElement("span");
    introText.textContent = durableTask && String(durableTask.status || "") === "paused"
      ? tr("task.paused_order_desc", "Paused · completed items are locked; current changes require restart.")
      : tr("task.order_desc", "Tasks run from top to bottom inside this Task List.");
    introCopy.append(introTitle, introText);
    const statePill = document.createElement("span");
    statePill.className = "task-workspace-list-state-pill";
    statePill.textContent = editable ? tr("task.editable", "Editable") : tr("task.read_only", "Read-only");
    intro.append(introCopy, statePill);
    main.appendChild(intro);

    const listHost = document.createElement("div");
    listHost.className = "task-workspace-plan-list";
    if (!items.length) {
      const request = state.creationDefaults?.prompt;
      if (request) {
        const preview = document.createElement("p");
        preview.className = "task-workspace-list-request";
        preview.textContent = tr("task.create_list_first", "First task will use this request") + " · " + request;
        listHost.appendChild(preview);
      }
      listHost.appendChild(createTaskListAddButton({
        first: true,
        enabled: canAdd,
        onClick: state.kind === "task" ? addTaskListItem : addDraftListItem,
        reason,
      }));
    } else {
      const policy = durableTask ? taskEditPolicy(durableTask) : null;
      listHost.appendChild(renderTaskRows(items, {
        editable,
        itemPolicies: policy?.items || null,
        disabledEditReason: editable ? "" : reason,
        listWorkspace: true,
      }));
      listHost.appendChild(createTaskListAddButton({
        enabled: canAdd,
        onClick: state.kind === "task" ? addTaskListItem : addDraftListItem,
        reason,
      }));
    }
    main.appendChild(listHost);

    const aside = document.createElement("aside");
    aside.className = "task-workspace-list-side";
    const info = document.createElement("section");
    info.className = "task-workspace-list-side-card";
    const infoTitle = document.createElement("h3");
    const inspector = state.kind === "task" ? taskListInspector(durableTask || {}, items) : null;
    infoTitle.textContent = inspector ? tr("task.item_info", "Task info") : tr("task.list_info", "List info");
    info.classList.toggle("info-active", Boolean(inspector));
    const kv = document.createElement("div");
    kv.className = "task-workspace-list-kv";
    if (state.kind === "draft") {
      listInfoRow(kv, tr("task.title", "Title"), listTitleControl());
      listInfoRow(kv, tr("task.project", "Project"), listDraftProjectControl());
      listInfoRow(kv, tr("task.items_title", "Tasks"), String(items.length));
      listInfoRow(kv, tr("task.state_label", "State"), tr("task.not_created", "Not created"));
    } else if (inspector) {
      listInfoRow(kv, tr("task.item_label", "Task"), String(inspector.item.title || "Task " + String(inspector.index + 1)));
      listInfoRow(kv, tr("task.status_label", "Status"), inspector.status);
      listInfoRow(kv, tr("task.project", "Project"), String(inspector.item.project || "—"));
      listInfoRow(kv, tr("task.workflow", "Workflow"), String(inspector.item.workflow || "—"));
      listInfoRow(kv, tr("task.prompt_source", "Prompt"), inspector.prompt);
      listInfoRow(kv, tr("task.ai_validation", "AI validation"), inspector.ai);
      listInfoRow(kv, tr("task.workspace", "Workspace"), inspector.workspace);
      listInfoRow(kv, tr("task.branch", "Branch"), inspector.branch);
      listInfoRow(kv, tr("task.path", "Path"), inspector.path);
    } else {
      const task = durableTask || {};
      const status = String(task.status || "new");
      const statusLabel = status ? status.charAt(0).toUpperCase() + status.slice(1) : "New";
      const runtimeRaw = String(task.run?.phase || (status === "closed" ? "done" : "idle")).replaceAll("_", " ");
      const runtimeLabels = {
        running: "Running",
        recover: "Recovering",
        stopped: "Stopped",
        done: "Completed",
        idle: "Idle",
        failed: "Failed",
        attention: "Needs Attention",
      };
      const completed = Math.max(0, Number(task.completed_item_count || 0));
      const current = items.length ? Math.min(completed, items.length - 1) + 1 : 0;
      listInfoRow(kv, tr("task.list_label", "List"), String(state.editDraft?.title || task.title || ""));
      listInfoRow(kv, tr("task.status_label", "Status"), statusLabel);
      const runtimeStatus = taskRuntimeStatus(task);
      const runtimeLabel = runtimeStatus.action === "merge"
        ? tr(runtimeStatus.labelKey, runtimeStatus.fallback)
        : runtimeLabels[runtimeRaw] || runtimeRaw;
      listInfoRow(kv, tr("task.runtime_label", "Runtime"), runtimeLabel);
      listInfoRow(kv, tr("task.items_title", "Tasks"), String(items.length));
      listInfoRow(kv, tr("task.progress_label", "Progress"), String(completed) + " / " + String(items.length));
      listInfoRow(kv, tr("task.current_label", "Current"), items.length ? "Task " + String(current) : "—");
    }
    info.append(infoTitle, kv, createTaskListTools({ editable, canYaml, reason }));

    const help = document.createElement("section");
    help.className = "task-workspace-list-side-card task-workspace-list-help";
    const helpTitle = document.createElement("h3");
    helpTitle.textContent = tr("task.quick_use", "Quick use");
    const firstHelp = document.createElement("p");
    const clickHelp = document.createElement("strong");
    clickHelp.textContent = tr("task.quick_use_click", "Click");
    const doubleClickHelp = document.createElement("strong");
    doubleClickHelp.textContent = tr("task.quick_use_double_click", "Double-click");
    firstHelp.append(
      clickHelp,
      document.createTextNode(tr("task.quick_use_after_click", " selects a task · ")),
      doubleClickHelp,
      document.createTextNode(tr("task.quick_use_after_double_click", " edits it.")),
    );
    const secondHelp = document.createElement("p");
    const moreHelp = document.createElement("strong");
    moreHelp.textContent = "⋯";
    secondHelp.append(
      document.createTextNode(tr("task.quick_use_before_more", "Drag the grip to reorder. Right-click or ")),
      moreHelp,
      document.createTextNode(tr("task.quick_use_after_more", " for Info / Workflow / Remove.")),
    );
    help.append(helpTitle, firstHelp, secondHelp);
    aside.append(info, help);

    page.append(main, aside);
    return page;
  }

  function renderList() {
    const body = byId("taskWorkspaceBody");
    body.innerHTML = "";
    const items = Array.isArray(state.draft?.items) ? state.draft.items : [];
    body.appendChild(buildTaskListPage({
      items,
      editable: true,
      canAdd: true,
      canYaml: items.length > 0,
    }));
  }

  function currentProjectPath() {
    return String(state?.task?.project || state?.project || "").trim();
  }

  function captureVisibleEditorInputs(item) {
    if (!state || !item) return;
    const source = sourceState(item);

    const prompt = byId("taskWorkspacePrompt");
    if (prompt && source.promptMode === "write") {
      source.promptText = prompt.value;
      item.prompt = prompt.value;
    }
    const goalFile = byId("taskWorkspaceGoalFile");
    if (goalFile && source.promptMode === "file") {
      source.promptFile = goalFile.value;
      item.goal_file = goalFile.value;
    }
    const promptAsset = byId("taskWorkspacePromptAsset");
    if (promptAsset && source.promptMode === "asset") {
      source.promptAsset = promptAsset.value;
      item.goal_file = promptAsset.value;
    }

    const aiText = byId("taskWorkspaceAiValidatorPromptText");
    if (aiText && source.aiMode === "write") {
      source.aiText = aiText.value;
      item.ai_validator_prompt = aiText.value;
    }
    const aiFile = byId("taskWorkspaceAiValidatorPrompt");
    if (aiFile && source.aiMode === "file") {
      source.aiFile = aiFile.value;
      item.ai_validator_prompt_file = aiFile.value;
    }
    const aiAsset = byId("taskWorkspaceAiValidatorAsset");
    if (aiAsset && source.aiMode === "asset") {
      source.aiAsset = aiAsset.value;
      item.ai_validator_prompt_file = aiAsset.value;
    }

    const validator = byId("taskWorkspaceValidator");
    if (validator) item.validator = validator.value;
  }

  function sourceState(item) {
    if (!state) return {};
    if (!state.sourceModes) state.sourceModes = {};
    const key = ensureItemId(item);
    if (!state.sourceModes[key]) {
      const promptAsset = (state.prompts || []).some((row) => String(row?.path || "") === String(item.goal_file || ""));
      const aiAsset = (state.prompts || []).some((row) => String(row?.path || "") === String(item.ai_validator_prompt_file || ""));
      state.sourceModes[key] = {
        promptMode: item.goal_file ? (promptAsset ? "asset" : "file") : "write",
        promptText: String(item.prompt || ""),
        promptFile: String(item.goal_file || ""),
        promptAsset: promptAsset ? String(item.goal_file || "") : "",
        aiMode: item.ai_validator_prompt
          ? "write"
          : item.ai_validator_prompt_file
            ? (aiAsset ? "asset" : "file")
            : "default",
        aiText: String(item.ai_validator_prompt || ""),
        aiFile: String(item.ai_validator_prompt_file || ""),
        aiAsset: aiAsset ? String(item.ai_validator_prompt_file || "") : "",
        editorTab: "prompt",
        uploadNames: {},
      };
    }
    return state.sourceModes[key];
  }

  async function loadPromptAssets() {
    if (!state || (state.prompts || []).length) return;
    const project = currentProjectPath();
    if (!project) return;
    try {
      const data = await api("/api/studio/files?x=1&project=" + encodeURIComponent(project), { timeoutMs: 15000 });
      if (!state) return;
      state.prompts = Array.isArray(data?.prompts) ? data.prompts.slice() : [];
      state.sourceModes = {};
      render();
    } catch (error) {
      showError?.(error.message, "Prompt assets failed to load");
    }
  }

  function applySourceMode(item, group, mode) {
    const source = sourceState(item);
    if (group === "prompt") {
      const previous = source.promptMode;
      if (previous === "write") source.promptText = String(item.prompt || "");
      else if (previous === "file") source.promptFile = String(item.goal_file || "");
      else if (previous === "asset") source.promptAsset = String(item.goal_file || "");
      // Final feature prototype keeps alternate Prompt sources while the
      // user switches between Write/File/Asset. Do not cancel a staged File
      // merely because another source tab is being previewed; switching back
      // must restore a usable path, not a path whose staged bytes were deleted.
      source.promptMode = mode;
      if (mode === "write") {
        item.prompt = source.promptText;
        item.goal_file = "";
      } else {
        item.prompt = "";
        item.goal_file = mode === "asset" ? source.promptAsset : source.promptFile;
      }
      clearFieldError("prompt");
      clearFieldError("goal_file");
    } else {
      const previous = source.aiMode;
      if (previous === "write") source.aiText = String(item.ai_validator_prompt || "");
      else if (previous === "file") source.aiFile = String(item.ai_validator_prompt_file || "");
      else if (previous === "asset") source.aiAsset = String(item.ai_validator_prompt_file || "");
      // Non-default AI modes retain each other's alternate source just like
      // the feature prototype. "Default" is the one destructive transition:
      // it explicitly discards custom text/file overrides.
      if (previous === "file" && mode === "default" && managedUploadPath(item.ai_validator_prompt_file)) {
        queueUploadCancel(item.ai_validator_prompt_file);
        if (source.uploadNames) delete source.uploadNames.ai_validator_prompt_file;
      }
      source.aiMode = mode;
      if (mode === "default") {
        // Final feature prototype semantics: "Default" discards custom
        // text/file overrides instead of keeping them in a hidden cache that
        // reappears when the user switches back to Write/File.
        source.aiText = "";
        source.aiFile = "";
        item.ai_validator_prompt = "";
        item.ai_validator_prompt_file = "";
      } else if (mode === "write") {
        item.ai_validator_prompt = source.aiText;
        item.ai_validator_prompt_file = "";
      } else {
        item.ai_validator_prompt = "";
        item.ai_validator_prompt_file = mode === "asset" ? source.aiAsset : source.aiFile;
      }
      clearFieldError("ai_validator_prompt");
      clearFieldError("ai_validator_prompt_file");
    }
    touchEditor();
    render();
  }

  function sourceCard(labelText, detailText, group, modes, active) {
    const card = document.createElement("section");
    card.className = "task-workspace-source-card";
    card.dataset.taskSourceCard = group;
    const head = document.createElement("div");
    head.className = "task-workspace-source-head";
    const copy = document.createElement("div");
    const strong = document.createElement("strong");
    strong.textContent = labelText;
    const small = document.createElement("small");
    small.textContent = detailText;
    copy.append(strong, small);
    const tabs = document.createElement("div");
    tabs.className = "task-workspace-source-tabs";
    tabs.dataset.taskSourceGroup = group;
    for (const [value, label] of modes) {
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.taskSourceMode = value;
      button.classList.toggle("active", value === active);
      button.setAttribute("aria-pressed", String(value === active));
      button.textContent = label;
      tabs.appendChild(button);
    }
    head.append(copy, tabs);
    const body = document.createElement("div");
    body.className = "task-workspace-source-body";
    card.append(head, body);
    return { card, body, tabs };
  }

  function sourceModePanel(mode) {
    const panel = document.createElement("div");
    panel.className = "task-workspace-source-mode-panel";
    panel.dataset.sourceMode = mode;
    return panel;
  }

  function sourceModePathPanel(mode, ...controls) {
    const panel = sourceModePanel(mode);
    const row = document.createElement("div");
    row.className = "task-workspace-path-row";
    row.append(...controls.filter(Boolean));
    panel.appendChild(row);
    return panel;
  }

  function sourceMiniAction(button) {
    if (button) button.classList.add("task-workspace-mini-button");
    return button;
  }

  function promptAssetSelect(id, value, onChange) {
    const select = document.createElement("select");
    select.id = id;
    const rows = Array.isArray(state?.prompts) ? state.prompts : [];
    const current = String(value || "");
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = rows.length ? tr("task.select_prompt_asset", "Select Prompt asset") : tr("task.no_prompt_assets", "No Prompt assets loaded");
    select.appendChild(empty);
    for (const row of rows) {
      const option = document.createElement("option");
      option.value = String(row.path || "");
      option.textContent = String(row.display_name || row.name || row.path || "");
      select.appendChild(option);
    }
    if (current && ![...select.options].some((option) => option.value === current)) {
      const option = document.createElement("option");
      option.value = current;
      option.textContent = current;
      select.appendChild(option);
    }
    select.value = current;
    select.addEventListener("change", () => onChange(select.value));
    return select;
  }

  function renderEditor() {
    const body = byId("taskWorkspaceBody");
    body.innerHTML = "";
    const draft = editorDraft();
    if (!draft || !Array.isArray(draft.items) || !draft.items.length) return;
    const item = draft.items[state.index];

    const grid = document.createElement("div");
    grid.className = "task-workspace-grid task-workspace-basics";

    const projectField = document.createElement("label");
    projectField.className = "task-workspace-field task-workspace-project-field";
    const projectLabel = document.createElement("span");
    projectLabel.textContent = tr("task.project", "Project");
    const projectCombo = document.createElement("div");
    projectCombo.className = "task-workspace-project-combobox";
    const project = document.createElement("input");
    project.id = "taskWorkspaceProject";
    project.autocomplete = "off";
    project.placeholder = tr("task.project_placeholder", "Select a project or type a path");
    project.value = String(item.project || state.project || "");
    const projectEditable = state.kind === "draft";
    project.readOnly = !projectEditable;
    project.title = projectEditable
      ? tr("task.project_select_title", "Select a Project or type a local path")
      : tr("task.project_fixed_title", "Existing Task Project is fixed by the durable Task contract");

    const projectToggle = document.createElement("button");
    projectToggle.type = "button";
    projectToggle.className = "task-workspace-project-toggle";
    projectToggle.setAttribute("aria-label", tr("task.project_show_all", "Show all projects"));
    projectToggle.setAttribute("aria-expanded", "false");
    projectToggle.disabled = !projectEditable;
    const chevron = document.createElement("span");
    chevron.className = "task-workspace-project-chevron";
    chevron.setAttribute("aria-hidden", "true");
    projectToggle.appendChild(chevron);

    const projectDropdown = document.createElement("div");
    projectDropdown.className = "task-workspace-project-dropdown";
    projectDropdown.hidden = true;

    const applyProject = (value) => {
      const next = String(value || "").trim();
      project.value = next;
      updateItem(state.index, "project", next);
      if (state.kind === "draft" && state.creationKind === "task") {
        state.project = next;
        state.draft.project = next;
      }
      state.workspaceOptions = null;
      state.workspaceOptionsError = "";
      void loadWorkspaceOptions();
    };
    const renderProjectDropdown = (filter = "") => {
      const query = String(filter || "").trim().toLowerCase();
      const rows = Array.isArray(state.projectOptions) ? state.projectOptions : [];
      projectDropdown.innerHTML = "";
      const filtered = rows.filter((row) => {
        const name = String(row?.name || "");
        const path = String(row?.path || "");
        return !query || name.toLowerCase().includes(query) || path.toLowerCase().includes(query);
      });
      if (!filtered.length) {
        const empty = document.createElement("div");
        empty.className = "task-workspace-project-dropdown-empty";
        empty.textContent = state.projectOptionsLoading ? tr("task.project_loading", "Loading Projects…") : tr("task.project_no_match", "No matching Project. Type a local path.");
        projectDropdown.appendChild(empty);
        return;
      }
      for (const row of filtered) {
        const option = document.createElement("button");
        const rowPath = String(row.path || "");
        option.type = "button";
        option.className = "task-workspace-project-dropdown-option" + (rowPath === String(project.value || "").trim() ? " selected" : "");
        const strong = document.createElement("strong");
        strong.textContent = String(row.name || row.path || "Project");
        const small = document.createElement("small");
        small.textContent = String(row.path || "");
        option.append(strong, small);
        option.addEventListener("mousedown", (event) => event.preventDefault());
        option.addEventListener("click", () => {
          applyProject(rowPath);
          setProjectDropdownOpen(false);
          if (document.activeElement !== project) {
            project.dataset.suppressOpenOnFocus = "true";
            project.focus({ preventScroll: true });
          }
        });
        projectDropdown.appendChild(option);
      }
    };
    const setProjectDropdownOpen = (open, showAll = false) => {
      if (!projectEditable) return;
      if (open) renderProjectDropdown(showAll ? "" : project.value);
      projectDropdown.hidden = !open;
      projectToggle.setAttribute("aria-expanded", String(open));
    };

    projectToggle.addEventListener("click", (event) => {
      event.preventDefault();
      setProjectDropdownOpen(projectDropdown.hidden, true);
    });
    if (projectEditable) {
      project.addEventListener("focus", () => {
        if (project.dataset.suppressOpenOnFocus === "true") {
          delete project.dataset.suppressOpenOnFocus;
          return;
        }
        setProjectDropdownOpen(true, true);
      });
      project.addEventListener("input", () => {
        updateItem(state.index, "project", project.value);
        renderProjectDropdown(project.value);
        setProjectDropdownOpen(true);
      });
      project.addEventListener("change", () => applyProject(project.value));
      projectCombo.addEventListener("focusout", (event) => {
        if (!projectCombo.contains(event.relatedTarget)) setProjectDropdownOpen(false);
      });
      project.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || projectDropdown.hidden) return;
        event.preventDefault();
        event.stopPropagation();
        setProjectDropdownOpen(false);
      });
    }

    projectCombo.append(project, projectToggle, projectDropdown);
    const projectHelp = document.createElement("small");
    projectHelp.className = "task-workspace-field-help";
    projectHelp.textContent = projectEditable
      ? tr("task.project_current_help", "Current Project is used by default · type a local path to override.")
      : tr("task.project_fixed_help", "Project is fixed for an existing durable Task.");
    projectField.append(projectLabel, projectCombo, projectHelp);
    appendFieldError(projectField, project, "project");

    const workflowField = document.createElement("label");
    workflowField.className = "task-workspace-field task-workspace-workflow-field";
    const workflowLabel = document.createElement("span");
    workflowLabel.textContent = tr("task.workflow", "Workflow");
    const workflow = document.createElement("select");
    workflow.id = "taskWorkspaceWorkflow";
    const options = workflowOptions(String(item.workflow || ""));
    for (const row of (options.length ? options : [{ value: String(item.workflow || ""), label: String(item.workflow || "Project default") }])) {
      const option = document.createElement("option");
      option.value = row.value;
      option.textContent = row.label;
      workflow.appendChild(option);
    }
    workflow.value = String(item.workflow || "");
    workflow.addEventListener("change", () => {
      const activeItem = editorDraft()?.items?.[state.index] || item;
      captureVisibleEditorInputs(activeItem);
      const source = sourceState(activeItem);
      updateItem(state.index, "workflow", workflow.value);
      const capability = workflowMeta(workflow.value);

      // Match the final feature editor: changing Workflow only changes which
      // validation controls are visible. File Validator stays available if the
      // user switches back to a Workflow that needs it.
      //
      // AI overrides cannot remain on the canonical item while a Workflow has
      // no AI validator (the backend correctly rejects that combination), so
      // keep the alternate values in source-state and restore them when an
      // AI-capable Workflow is selected again.
      if (source.editorTab === "ai" && !capability?.has_ai_validator) source.editorTab = "prompt";
      if (source.editorTab === "validator" && !capability?.requires_python_validator) source.editorTab = "prompt";

      if (!capability?.has_ai_validator) {
        updateItem(state.index, "ai_validator_prompt", "");
        updateItem(state.index, "ai_validator_prompt_file", "");
      } else if (source.aiMode === "write") {
        updateItem(state.index, "ai_validator_prompt", source.aiText);
        updateItem(state.index, "ai_validator_prompt_file", "");
      } else if (source.aiMode === "file") {
        updateItem(state.index, "ai_validator_prompt", "");
        updateItem(state.index, "ai_validator_prompt_file", source.aiFile);
      } else if (source.aiMode === "asset") {
        updateItem(state.index, "ai_validator_prompt", "");
        updateItem(state.index, "ai_validator_prompt_file", source.aiAsset);
      } else {
        updateItem(state.index, "ai_validator_prompt", "");
        updateItem(state.index, "ai_validator_prompt_file", "");
      }
      render();
    });
    workflowField.append(workflowLabel, workflow);
    appendFieldError(workflowField, workflow, "workflow");

    const titleField = document.createElement("label");
    titleField.className = "task-workspace-field task-workspace-title-field";
    const titleLabel = document.createElement("span");
    titleLabel.className = "task-workspace-field-label";
    titleLabel.append(document.createTextNode(tr("task.title", "Title") + " "));
    const optional = document.createElement("em");
    optional.className = "task-workspace-field-optional";
    optional.textContent = tr("task.optional", "optional");
    titleLabel.appendChild(optional);
    const title = document.createElement("input");
    title.id = "taskWorkspaceItemTitle";
    title.placeholder = tr("task.auto_from_prompt", "Auto from prompt");
    title.value = String(item.title || "");
    title.maxLength = 240;
    title.addEventListener("input", () => updateItem(state.index, "title", title.value));
    titleField.append(titleLabel, title);
    appendFieldError(titleField, title, "title");

    grid.append(projectField, workflowField, titleField);
    body.appendChild(grid);

    const capability = workflowMeta(item.workflow);
    const workflowCaps = document.createElement("div");
    workflowCaps.id = "taskWorkspaceWorkflowCaps";
    workflowCaps.className = "task-workspace-workflow-caps";
    const addCap = (text, neutral = false) => {
      const chip = document.createElement("span");
      chip.className = "task-workspace-cap-chip" + (neutral ? " neutral" : "");
      chip.textContent = text;
      workflowCaps.appendChild(chip);
    };
    if (capability?.requires_python_validator) addCap("File Validator");
    if (capability?.has_ai_validator) addCap("AI Validator");
    if (!workflowCaps.children.length) addCap(tr("task.no_extra_validation", "No extra validation input"), true);
    body.appendChild(workflowCaps);

    const workspaceSection = document.createElement("section");
    workspaceSection.className = "task-workspace-workspace-selector task-workspace-editor-secondary";
    const workspaceHead = document.createElement("div");
    workspaceHead.className = "task-workspace-workspace-head";
    const workspaceCopy = document.createElement("div");
    const workspaceTitle = document.createElement("strong");
    workspaceTitle.textContent = tr("task.workspace", "Workspace");
    const workspaceHelp = document.createElement("small");
    workspaceHelp.textContent = tr("task.workspace_help", "Auto / Main / isolated Worktree");
    workspaceCopy.append(workspaceTitle, workspaceHelp);
    const workspaceRecommended = document.createElement("span");
    workspaceRecommended.className = "task-workspace-workspace-recommended";
    workspaceRecommended.textContent = tr("task.workspace_recommended", "Auto recommended");
    workspaceHead.append(workspaceCopy, workspaceRecommended);

    const workspace = document.createElement("select");
    workspace.id = "taskWorkspaceWorkspace";
    workspace.className = "task-workspace-workspace-native";
    workspace.setAttribute("aria-label", tr("task.workspace", "Workspace"));
    const loadingWorkspace = !!state.workspaceOptionsLoading;
    const workspaceProjectionMissing = !state.workspaceOptions && !loadingWorkspace;
    const workspaceRows = [
      ["auto", tr("task.workspace_auto", "Auto"), tr("task.workspace_auto_desc", "Use the global Auto workspace policy.")],
      ["main", tr("task.workspace_main", "Main"), tr("task.workspace_main_desc", "Run against the Project target workspace when available.")],
      ["worktree", tr("task.workspace_worktree", "Isolated worktree"), tr("task.workspace_worktree_desc", "Create an isolated branch/path for this task.")],
    ];
    for (const [value, label] of workspaceRows) {
      const option = document.createElement("option");
      const availability = workspaceOption(value);
      option.value = value;
      option.textContent = label;
      option.dataset.effectiveMode = String(availability?.effective_mode || "");
      option.dataset.reason = String(availability?.reason || "");
      const failClosed = value !== "worktree" && (loadingWorkspace || workspaceProjectionMissing);
      option.disabled = failClosed || availability?.enabled === false;
      option.title = String(
        availability?.error
        || (loadingWorkspace && value !== "worktree" ? "Checking current Main availability" : "")
        || (workspaceProjectionMissing && value !== "worktree" ? state.workspaceOptionsError || "Workspace availability unavailable" : "")
      );
      workspace.appendChild(option);
    }
    workspace.value = String(item.workspace || "auto");

    const workspaceOptions = document.createElement("div");
    workspaceOptions.className = "task-workspace-workspace-options";
    for (const [value, label, description] of workspaceRows) {
      const availability = workspaceOption(value);
      const option = workspace.querySelector(`option[value="${value}"]`);
      const card = document.createElement("label");
      card.className = "task-workspace-workspace-option" + (value === "worktree" ? " worktree-option" : "");
      card.dataset.workspaceOption = value;
      card.classList.toggle("selected", workspace.value === value);
      card.classList.toggle("disabled", !!option?.disabled);

      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "taskWorkspaceMode";
      radio.value = value;
      radio.checked = workspace.value === value;
      radio.disabled = !!option?.disabled;

      const strong = document.createElement("strong");
      strong.textContent = label;
      const small = document.createElement("small");
      small.textContent = description;
      const status = document.createElement("span");
      status.className = "task-workspace-workspace-status";
      if (loadingWorkspace && value !== "worktree") status.textContent = tr("task.workspace_checking", "Checking…");
      else if (option?.disabled) status.textContent = String(option?.title || tr("chat.capability_unavailable", "Unavailable"));
      else if (availability?.effective_mode) {
        const effective = availability.effective_mode === "main"
          ? tr("task.workspace_main", "Main")
          : tr("task.workspace_worktree", "Isolated worktree");
        status.textContent = value === "auto"
          ? trf("task.workspace_resolves_to", { mode: effective }, "Resolves to " + effective)
          : tr("task.workspace_available", "Available");
      } else status.textContent = value === "worktree"
        ? tr("task.workspace_always_available", "Always available")
        : tr("task.workspace_available", "Available");

      radio.addEventListener("change", () => {
        if (!radio.checked || radio.disabled) return;
        captureVisibleEditorInputs(editorDraft()?.items?.[state.index] || item);
        workspace.value = value;
        updateItem(state.index, "workspace", value);
        render();
      });
      card.append(radio, strong, small, status);
      workspaceOptions.appendChild(card);
    }

    workspace.addEventListener("change", () => {
      captureVisibleEditorInputs(editorDraft()?.items?.[state.index] || item);
      updateItem(state.index, "workspace", workspace.value);
      render();
    });

    const selectedAvailability = workspaceOption(workspace.value);
    const availabilityNote = document.createElement("div");
    availabilityNote.id = "taskWorkspaceWorkspaceAvailability";
    availabilityNote.className = "task-workspace-workspace-preview";
    availabilityNote.classList.toggle("worktree-active", workspace.value === "worktree");
    const previewTitle = document.createElement("strong");
    previewTitle.textContent = workspace.value === "worktree"
      ? tr("task.workspace_isolated_title", "WORKTREE · ISOLATED DEVELOPMENT")
      : tr("task.workspace_execution_preview", "Execution preview");
    const previewCopy = document.createElement("span");
    if (loadingWorkspace) {
      previewCopy.textContent = tr("task.workspace_checking_copy", "Checking current Workspace availability…");
    } else if (state.workspaceOptionsError) {
      previewCopy.textContent = state.workspaceOptionsError + " · " + tr("task.workspace_backend_unknown", "Auto/Main disabled until Backend availability is known.");
    } else if (selectedAvailability?.enabled === false) {
      previewCopy.textContent = String(selectedAvailability.error || tr("task.workspace_choice_unavailable", "This Workspace choice is currently unavailable."));
    } else if (selectedAvailability?.reason === "local_folder") {
      previewCopy.textContent = tr("task.workspace_local_help", "Changes are made directly in the project folder.");
    } else if (selectedAvailability?.effective_mode) {
      const effective = selectedAvailability.effective_mode === "main"
        ? tr("task.workspace_main", "Main")
        : tr("task.workspace_worktree", "Isolated Worktree");
      previewCopy.textContent = workspace.value === "auto"
        ? trf("task.workspace_auto_resolves", { mode: effective }, "Auto currently resolves to " + effective + ".")
        : trf("task.workspace_current", { mode: effective }, "Current effective Workspace: " + effective + ".");
    } else {
      previewCopy.textContent = tr("task.workspace_safe", "Isolated Worktree is always safe to select.");
    }
    availabilityNote.append(previewTitle, previewCopy);
    const autoMergeRow = document.createElement("label");
    autoMergeRow.className = "task-workspace-field task-workspace-auto-merge";
    const autoMergeLabel = document.createElement("span");
    autoMergeLabel.textContent = tr("task.auto_merge", "Worktree auto-merge");
    const autoMergeSelect = document.createElement("select");
    autoMergeSelect.id = "taskWorkspaceAutoMerge";
    for (const [value, label] of [
      ["inherit", tr("task.auto_merge_inherit", "Use global default")],
      ["on", tr("task.auto_merge_on", "Auto-merge when complete")],
      ["off", tr("task.auto_merge_off", "Manual merge (worktree ready)")],
    ]) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      autoMergeSelect.appendChild(option);
    }
    autoMergeSelect.value = String(item.auto_merge || "inherit");
    autoMergeSelect.addEventListener("change", () => {
      captureVisibleEditorInputs(editorDraft()?.items?.[state.index] || item);
      updateItem(state.index, "auto_merge", autoMergeSelect.value);
      render();
    });
    autoMergeRow.append(autoMergeLabel, autoMergeSelect);
    workspaceSection.append(workspaceHead, workspace, workspaceOptions, availabilityNote, autoMergeRow);

    const source = sourceState(item);

    function stagedUploadHint(field, value) {
      const filename = String(source.uploadNames?.[field] || "").trim();
      if (!filename || !managedUploadPath(value)) return null;
      const hint = document.createElement("div");
      hint.className = "task-workspace-file-upload-hint";
      const strong = document.createElement("strong");
      strong.textContent = trf("task.uploaded_file", { name: filename }, "Uploaded · " + filename);
      const span = document.createElement("span");
      span.textContent = tr(
        "task.upload_managed_hint",
        "Managed target path is shown above now; file bytes are copied there when the Task is created/saved.",
      );
      hint.append(strong, span);
      return hint;
    }

    const editorTabs = document.createElement("div");
    editorTabs.id = "taskWorkspaceEditorInputTabs";
    editorTabs.className = "task-workspace-editor-input-tabs";
    editorTabs.setAttribute("role", "tablist");
    editorTabs.setAttribute("aria-label", tr("task.editor_input_tabs", "Task inputs"));

    const availableTabs = [
      ["prompt", tr("task.prompt_source_title", "Task Prompt")],
    ];
    if (capability?.has_ai_validator) {
      availableTabs.push(["ai", tr("task.ai_validation_title", "AI Validation")]);
    }
    if (capability?.requires_python_validator) {
      availableTabs.push(["validator", tr("task.program_validation_title", "Program Validation")]);
    }

    const availableTabKeys = new Set(availableTabs.map(([key]) => key));
    let activeEditorTab = String(source.editorTab || "prompt");
    if (!availableTabKeys.has(activeEditorTab)) {
      activeEditorTab = "prompt";
      source.editorTab = "prompt";
    }

    for (const [key, label] of availableTabs) {
      const button = document.createElement("button");
      button.id = "taskWorkspaceEditorTab-" + key;
      button.type = "button";
      button.className = "task-workspace-editor-input-tab" + (key === activeEditorTab ? " active" : "");
      button.dataset.taskEditorTab = key;
      button.setAttribute("role", "tab");
      button.setAttribute("aria-selected", String(key === activeEditorTab));
      button.textContent = label;
      button.addEventListener("click", () => {
        if (!state) return;
        captureVisibleEditorInputs(editorDraft()?.items?.[state.index] || item);
        source.editorTab = key;
        render();
        window.setTimeout(() => {
          byId("taskWorkspaceEditorTab-" + key)?.focus({ preventScroll: true });
        }, 0);
      });
      editorTabs.appendChild(button);
    }

    const inputGrid = document.createElement("div");
    inputGrid.id = "taskWorkspaceInputGrid";
    inputGrid.className = "task-workspace-input-grid task-workspace-tabbed-input";

    const editorPanel = document.createElement("div");
    editorPanel.id = "taskWorkspaceEditorInputPanel";
    editorPanel.className = "task-workspace-editor-input-panel";
    editorPanel.setAttribute("role", "tabpanel");
    editorPanel.setAttribute("aria-labelledby", "taskWorkspaceEditorTab-" + activeEditorTab);
    inputGrid.appendChild(editorPanel);

    const promptCard = sourceCard(
      tr("task.prompt_source_title", "Task Prompt"),
      tr("task.prompt_source_help", "Choose how this task gets its prompt"),
      "prompt",
      [["write", tr("task.source_write", "Write")], ["file", tr("task.source_file", "File")], ["asset", tr("task.source_asset", "Asset")]],
      source.promptMode,
    );
    promptCard.tabs.querySelectorAll("button").forEach((button) => {
      button.addEventListener("click", async () => {
        const mode = button.dataset.taskSourceMode;
        if (mode === "asset" && !(state.prompts || []).length) await loadPromptAssets();
        if (!state) return;
        applySourceMode(item, "prompt", mode);
      });
    });
    if (source.promptMode === "write") {
      const prompt = document.createElement("textarea");
      prompt.id = "taskWorkspacePrompt";
      prompt.placeholder = tr("task.prompt_placeholder", "Describe what this task should do…");
      prompt.value = String(item.prompt || source.promptText || "");
      prompt.addEventListener("input", () => {
        source.promptText = prompt.value;
        updateItem(state.index, "prompt", prompt.value);
      });
      const panel = sourceModePanel("inline");
      panel.appendChild(prompt);
      promptCard.body.appendChild(panel);
      appendFieldError(promptCard.card, prompt, "prompt");
    } else if (source.promptMode === "file") {
      const input = document.createElement("input");
      input.id = "taskWorkspaceGoalFile";
      input.value = String(item.goal_file || source.promptFile || "");
      input.maxLength = 4096;
      input.placeholder = tr("task.goal_file_alt", "Or type an existing prompt file path");
      input.addEventListener("input", () => {
        const previous = String(item.goal_file || "");
        if (previous !== input.value) {
          queueUploadCancel(previous);
          if (source.uploadNames) delete source.uploadNames.goal_file;
          input.closest(".task-workspace-source-mode-panel")
            ?.querySelector(".task-workspace-file-upload-hint")
            ?.remove();
        }
        source.promptFile = input.value;
        updateItem(state.index, "goal_file", input.value);
      });
      const row = document.createElement("div");
      row.className = "task-workspace-path-row";
      const upload = document.createElement("button");
      upload.type = "button";
      upload.className = "task-workspace-upload";
      upload.dataset.taskUploadField = "goal_file";
      upload.textContent = tr("task.upload_file", "Upload file");
      upload.addEventListener("click", () => chooseUpload("goal_file", upload));
      row.append(input, upload);
      const panel = sourceModePanel("file");
      panel.appendChild(row);
      const uploadHint = stagedUploadHint("goal_file", input.value);
      if (uploadHint) panel.appendChild(uploadHint);
      promptCard.body.appendChild(panel);
      appendFieldError(promptCard.card, input, "goal_file");
    } else {
      const select = promptAssetSelect("taskWorkspaceGoalAsset", item.goal_file || source.promptAsset, (value) => {
        source.promptAsset = value;
        updateItem(state.index, "goal_file", value);
      });
      const prompts = sourceMiniAction(promptsButton("taskWorkspaceGoalAssetOpenPrompts"));
      promptCard.body.appendChild(sourceModePathPanel("asset", select, prompts));
      appendFieldError(promptCard.card, select, "goal_file");
    }
    promptCard.card.classList.add("task-workspace-prompt-source", "task-workspace-task-primary-source");

    function pathControl(id, key, value, placeholder = "Enter file path") {
      const input = document.createElement("input");
      input.id = id;
      input.value = String(value || "");
      input.maxLength = 4096;
      input.placeholder = placeholder;
      input.addEventListener("input", () => {
        const previous = String(editorDraft()?.items?.[state.index]?.[key] || "");
        if (previous !== input.value) {
          queueUploadCancel(previous);
          if (source.uploadNames) delete source.uploadNames[key];
          input.closest(".task-workspace-source-card")
            ?.querySelector(".task-workspace-file-upload-hint")
            ?.remove();
        }
        updateItem(state.index, key, input.value);
      });
      const row = document.createElement("div");
      row.className = "task-workspace-path-row";
      const upload = document.createElement("button");
      upload.type = "button";
      upload.className = "task-workspace-upload";
      upload.dataset.taskUploadField = key;
      upload.textContent = tr("task.upload_file", "Upload file");
      upload.addEventListener("click", () => chooseUpload(key, upload));
      row.append(input, upload);
      return { row, input, uploadHint: stagedUploadHint(key, input.value) };
    }

    let validatorCard = null;
    if (capability?.requires_python_validator) {
      validatorCard = sourceCard(
        tr("task.program_validation_title", "Program Validation"),
        tr("task.program_validation_help", "Provide the validator program required by this Workflow."),
        "validator",
        [],
        "",
      );
      validatorCard.card.classList.add("task-workspace-task-file-source");
      validatorCard.tabs.remove();
      const required = document.createElement("span");
      required.className = "task-workspace-cap-chip task-workspace-required-chip";
      required.textContent = tr("task.required", "Required");
      validatorCard.card.querySelector(".task-workspace-source-head")?.appendChild(required);
      const control = pathControl("taskWorkspaceValidator", "validator", item.validator, "Or type an existing validator path");
      validatorCard.body.appendChild(control.row);
      if (control.uploadHint) validatorCard.body.appendChild(control.uploadHint);
      const validatorNote = document.createElement("p");
      validatorNote.className = "task-workspace-source-note";
      validatorNote.textContent = tr("task.validator_upload_note", "Manual path is used as-is. Upload fills this field with the managed target path immediately; Create/Save copies the uploaded bytes to that path.");
      validatorCard.body.appendChild(validatorNote);
      appendFieldError(validatorCard.card, control.input, "validator");
    }

    let aiCard = null;
    if (capability?.has_ai_validator) {
      aiCard = sourceCard(
        tr("task.ai_validation_title", "AI Validation"),
        source.aiMode === "default"
          ? tr("task.ai_source_default", "Workflow default")
          : tr("task.ai_source_custom", "Custom prompt source"),
        "ai",
        [["default", tr("task.source_default", "Default")], ["write", tr("task.source_write", "Write")], ["file", tr("task.source_file", "File")], ["asset", tr("task.source_asset", "Asset")]],
        source.aiMode,
      );
      aiCard.card.classList.add("task-workspace-task-ai-source");
      aiCard.tabs.querySelectorAll("button").forEach((button) => {
        button.addEventListener("click", async () => {
          const mode = button.dataset.taskSourceMode;
          if (mode === "asset" && !(state.prompts || []).length) await loadPromptAssets();
          if (!state) return;
          applySourceMode(item, "ai", mode);
        });
      });
      if (source.aiMode === "default") {
        const note = document.createElement("div");
        note.className = "task-workspace-compact-default-value";
        const strong = document.createElement("strong");
        strong.textContent = tr("task.ai_workflow_default", "Workflow default");
        const span = document.createElement("span");
        span.textContent = tr("task.ai_no_override", "No override prompt");
        note.append(strong, span);
        const panel = sourceModePanel("default");
        panel.appendChild(note);
        aiCard.body.appendChild(panel);
      } else if (source.aiMode === "write") {
        const textarea = document.createElement("textarea");
        textarea.id = "taskWorkspaceAiValidatorPromptText";
        textarea.placeholder = tr("task.ai_custom_placeholder", "Only add instructions that differ from the workflow default");
        textarea.value = String(item.ai_validator_prompt || source.aiText || "");
        textarea.addEventListener("input", () => {
          source.aiText = textarea.value;
          updateItem(state.index, "ai_validator_prompt", textarea.value);
        });
        const panel = sourceModePanel("inline");
        panel.appendChild(textarea);
        aiCard.body.appendChild(panel);
        appendFieldError(aiCard.card, textarea, "ai_validator_prompt");
      } else if (source.aiMode === "file") {
        const control = pathControl(
          "taskWorkspaceAiValidatorPrompt",
          "ai_validator_prompt_file",
          item.ai_validator_prompt_file || source.aiFile,
          tr("task.ai_file_alt", "Or type an existing AI prompt file path"),
        );
        control.input.addEventListener("input", () => { source.aiFile = control.input.value; });
        const panel = sourceModePanel("file");
        panel.appendChild(control.row);
        if (control.uploadHint) panel.appendChild(control.uploadHint);
        aiCard.body.appendChild(panel);
        appendFieldError(aiCard.card, control.input, "ai_validator_prompt_file");
      } else {
        const select = promptAssetSelect(
          "taskWorkspaceAiValidatorAsset",
          item.ai_validator_prompt_file || source.aiAsset,
          (value) => {
            source.aiAsset = value;
            updateItem(state.index, "ai_validator_prompt_file", value);
          },
        );
        const prompts = sourceMiniAction(promptsButton("taskWorkspaceAiAssetOpenPrompts"));
        aiCard.body.appendChild(sourceModePathPanel("asset", select, prompts));
        appendFieldError(aiCard.card, select, "ai_validator_prompt_file");
      }
    }

    if (activeEditorTab === "ai" && aiCard) editorPanel.appendChild(aiCard.card);
    else if (activeEditorTab === "validator" && validatorCard) editorPanel.appendChild(validatorCard.card);
    else editorPanel.appendChild(promptCard.card);

    body.append(editorTabs, inputGrid);
    body.appendChild(workspaceSection);

    const error = document.createElement("div");
    error.id = "taskWorkspaceError";
    error.className = "task-workspace-error";
    error.hidden = !state.error;
    error.textContent = state.error || "";
    const invalidField = body.querySelector('[aria-invalid="true"]');
    if (state.error && invalidField) {
      const badge = document.createElement("span");
      renderRuntimeStatus(badge, runtimeStatus("validation_failed"), tr);
      error.prepend(badge);
      const jump = document.createElement("button");
      jump.id = "taskWorkspaceInvalidField";
      jump.type = "button";
      jump.textContent = tr("runtime.open_field", "Go to invalid field");
      jump.onclick = () => revealRuntimeTarget(invalidField);
      error.appendChild(jump);
    }
    body.appendChild(error);
    const prompts = promptsButton();
    if (prompts) {
      const actions = document.createElement("div");
      actions.className = "task-workspace-info-actions";
      actions.appendChild(prompts);
      body.appendChild(actions);
    }
  }


  async function refreshTaskProjection() {
    if (state?.kind !== "task") return;
    const owner = state;
    const taskId = String(owner.task?.task_id || "");
    const project = String(owner.task?.project || "");
    if (!taskId || !project) return;
    const token = ++taskProjectionToken;
    try {
      const data = await api("/api/tasks?project=" + encodeURIComponent(project), { timeoutMs: 15000 });
      if (state !== owner || token !== taskProjectionToken) return;
      const latest = (Array.isArray(data?.tasks) ? data.tasks : []).find((row) => String(row?.task_id || "") === taskId);
      if (!latest) throw new Error("Task no longer exists");
      const changed = JSON.stringify(owner.task) !== JSON.stringify(latest) || owner.infoRefreshError;
      owner.task = cloneDraft(latest);
      owner.infoRefreshError = "";
      if (changed && owner.route === "info") render();
    } catch (error) {
      if (state !== owner || token !== taskProjectionToken) return;
      const message = String(error?.message || "Task projection refresh failed");
      if (owner.infoRefreshError === message) return;
      owner.infoRefreshError = message;
      if (owner.route === "info") render();
    }
  }

  function followTaskRun(owner) {
    if (state !== owner || owner.route !== "info" || (!owner.task?.queued && owner.task?.status !== "ongoing")) return;
    window.setTimeout(async () => {
      if (state !== owner || owner.route !== "info") return;
      await refreshTaskProjection();
      if (owner.task?.queued || owner.task?.status === "ongoing") followTaskRun(owner);
      else await onTaskChanged?.();
    }, 1500);
  }

  function revealRuntimeTarget(target) {
    target?.scrollIntoView({ block: "start" });
    target?.focus({ preventScroll: true });
  }

  function showMergeDetails() {
    if (state.tab !== "overview") {
      state.tab = "overview";
      render();
    }
    revealRuntimeTarget(byId("taskWorkspaceMergeDetails"));
  }

  function openValidationStage(stage) {
    const task = state?.task;
    const item = task?.items?.[Number(task.run?.item_index || 0)];
    const workflow = String(item?.workflow || task?.runner_runtime?.workflow || "").trim();
    if (!workflow) return showError?.("Workflow asset is unavailable for this Task.", "Open Workflow failed");
    openWorkflow?.({ workflow, project: item?.project || task.project, stage })
      ?.catch((error) => showError?.(error.message, "Open Workflow failed"));
  }

  function renderTaskInfo() {
    const task = state.task || {};
    const body = byId("taskWorkspaceBody");
    body.innerHTML = "";

    const tabs = document.createElement("div");
    tabs.className = "task-workspace-tabs";
    const tabLabels = {
      overview: tr("task.tab_overview", "Overview"),
      runtime: tr("task.tab_runtime", "Runtime"),
      output: tr("task.tab_output", "Output"),
      history: tr("task.tab_history", "History"),
    };
    for (const id of ["overview", "runtime", "output", "history"]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "task-workspace-tab";
      button.textContent = tabLabels[id];
      button.classList.toggle("active", state.tab === id);
      button.setAttribute("aria-pressed", String(state.tab === id));
      button.onclick = () => {
        state.tab = id;
        render();
        void refreshTaskProjection();
      };
      tabs.appendChild(button);
    }
    body.appendChild(tabs);

    const runtimeActions = { onMerge: showMergeDetails, onStage: openValidationStage };
    if (state.tab !== "overview") {
      renderTaskRuntimePanel({
        tab: state.tab,
        body,
        task,
        tr,
        trf,
        actions: runtimeActions,
        refreshError: state.infoRefreshError || "",
      });
      return;
    }

    const overview = document.createElement("section");
    overview.className = "task-workspace-overview";
    const status = document.createElement("section");
    status.className = "task-workspace-status";
    status.setAttribute("aria-label", tr("task.tab_overview", "Overview"));
    const lifecycle = document.createElement("span");
    lifecycle.className = "task-workspace-status-pill";
    renderRuntimeStatus(lifecycle, taskLifecycleStatus(task.status), tr);
    status.appendChild(lifecycle);
    appendTaskRuntimeSummary(status, task, tr, runtimeActions);
    if (task.queue_error) {
      const error = document.createElement("p");
      error.textContent = task.queue_error;
      status.appendChild(error);
    }
    if (!task.queued && String(task.status || "new") === "new") {
      const run = document.createElement("button");
      run.id = "taskWorkspaceStartTask";
      run.type = "button";
      run.className = "primary";
      run.textContent = tr("task.start_task", "Run Task");
      run.onclick = () => void runTaskLifecycleAction("run");
      status.appendChild(run);
    } else if (canContinueTask(task)) {
      const resume = document.createElement("button");
      resume.id = "taskWorkspaceContinueTask";
      resume.type = "button";
      resume.className = "primary";
      resume.textContent = tr("actions.continue", "Continue");
      resume.onclick = () => void runTaskLifecycleAction("resume");
      status.appendChild(resume);
    }
    overview.appendChild(status);

    const meta = document.createElement("dl");
    meta.className = "task-workspace-meta-grid";
    for (const [label, value, id] of [
      [tr("task.meta_project", "Project"), String(task.project || "")],
      [tr("task.meta_execution_directory", "Execution directory"), String(task.run?.workspace?.project_root || "—"), "taskWorkspaceExecutionDirectory"],
      [tr("task.meta_id", "Task ID"), String(task.task_id || "")],
      [tr("task.meta_type", "Type"), task.kind === "task_list" ? tr("task.type_list", "Task List") : tr("task.type_task", "Task")],
      [tr("task.meta_items", "Items"), String(Array.isArray(task.items) ? task.items.length : 0)],
    ]) {
      const dt = document.createElement("dt"); dt.textContent = label;
      const dd = document.createElement("dd"); dd.textContent = value;
      if (id) dd.id = id;
      meta.append(dt, dd);
    }
    const heading = document.createElement("div");
    heading.className = "task-workspace-intro";
    const headingTitle = document.createElement("strong");
    headingTitle.textContent = tr("task.items_title", "Tasks");
    const headingCopy = document.createElement("span");
    headingCopy.textContent = tr("task.items_canonical", "Canonical ordered items");
    heading.append(headingTitle, headingCopy);
    overview.appendChild(heading);
    overview.appendChild(renderTaskRows(task.items));
    overview.appendChild(meta);

    const workspaceResult = task?.run?.workspace_result && typeof task.run.workspace_result === "object"
      ? task.run.workspace_result
      : null;
    const mergeResult = workspaceResult?.merge && typeof workspaceResult.merge === "object"
      ? workspaceResult.merge
      : null;
    const runtime = taskRuntimeStatus(task);
    if (workspaceResult?.kind === "local") {
      const result = document.createElement("section");
      result.id = "taskWorkspaceMergeDetails";
      result.tabIndex = -1;
      result.className = "task-workspace-result-card";
      const heading = document.createElement("strong");
      heading.textContent = tr("task.workspace_local_result", "Result saved in the project folder");
      const path = document.createElement("code");
      path.textContent = workspaceResult.path;
      result.append(heading, path);
      overview.appendChild(result);
    }
    if (workspaceResult?.snapshot || runtime.action === "merge") {
      const resultCard = document.createElement("section");
      resultCard.id = "taskWorkspaceMergeDetails";
      resultCard.tabIndex = -1;
      resultCard.className = "task-workspace-result-card";
      const resultHead = document.createElement("div");
      resultHead.className = "task-workspace-result-head";
      const resultTitle = document.createElement("strong");
      resultTitle.textContent = tr("task.workspace_result", "Workspace Result");
      const badge = document.createElement("span");
      badge.id = "taskWorkspaceWorktreeBadge";
      badge.className = "task-workspace-worktree-badge";
      const recordedMode = String(workspaceResult?.effective_mode || task?.run?.workspace?.effective_mode || "");
      badge.hidden = !recordedMode;
      badge.textContent = recordedMode.toUpperCase();
      resultHead.append(resultTitle, badge);
      resultCard.appendChild(resultHead);

      const resultMeta = document.createElement("dl");
      resultMeta.className = "task-workspace-result-meta";
      const run = task?.run && typeof task.run === "object" ? task.run : {};
      const prepared = run.workspace && typeof run.workspace === "object" ? run.workspace : {};
      const mergeSource = workspaceResult?.merge_source?.workspace && typeof workspaceResult.merge_source.workspace === "object"
        ? workspaceResult.merge_source.workspace
        : {};
      const itemCount = Array.isArray(task.items) ? task.items.length : 0;
      const itemIndex = Number(run.item_index || 0);
      const runLabel = run.run_number
        ? "Run #" + String(run.run_number) + (itemCount ? " · Item " + String(Math.min(itemIndex + 1, itemCount)) + "/" + String(itemCount) : "")
        : "—";
      for (const [label, value, id] of [
        ["Project", String(task.project || ""), "taskWorkspaceResultProject"],
        ["Task Run", runLabel, "taskWorkspaceRun"],
        ["Target branch", String(mergeSource.target_branch || prepared.target_branch || ""), "taskWorkspaceTargetBranch"],
        ["Source branch", String(mergeSource.task_branch || workspaceResult?.branch || prepared.task_branch || ""), "taskWorkspaceBranch"],
        ["Merge", String(mergeResult?.status || run.phase || "ready"), "taskWorkspaceMergeStatus"],
        ["Merge failures", String(Number(task.merge_failure_count || 0)), "taskWorkspaceMergeFailures"],
      ]) {
        const dt = document.createElement("dt"); dt.textContent = label;
        const dd = document.createElement("dd");
        dd.id = id;
        if (id === "taskWorkspaceMergeStatus") {
          dd.dataset.mergeStatus = value;
          const delivery = document.createElement("span");
          renderRuntimeStatus(delivery, mergeRuntimeStatus(task), tr);
          dd.append(delivery);
        } else {
          dd.textContent = value || "—";
        }
        resultMeta.append(dt, dd);
      }
      resultCard.appendChild(resultMeta);

      const sourceDetails = document.createElement("details");
      sourceDetails.className = "task-workspace-source-details";
      const sourceLabel = document.createElement("summary");
      sourceLabel.textContent = tr("task.source_path", "Source path");
      const sourcePath = document.createElement("code");
      sourcePath.id = "taskWorkspacePath";
      sourcePath.textContent = String(mergeSource.worktree_path || workspaceResult?.path || prepared.worktree_path || "—");
      sourceDetails.append(sourceLabel, sourcePath);
      resultCard.appendChild(sourceDetails);

      const fallback = workspaceResult?.delivery_fallback;
      if (fallback && typeof fallback === "object") {
        const fallbackDetail = document.createElement("p");
        fallbackDetail.id = "taskWorkspaceFallback";
        fallbackDetail.className = "task-workspace-result-detail";
        fallbackDetail.textContent = [
          "Fallback: " + String(fallback.mode || "worktree"),
          String(fallback.reason || ""),
        ].filter(Boolean).join(" · ");
        resultCard.appendChild(fallbackDetail);
      }

      const publishResult = workspaceResult?.publish && typeof workspaceResult.publish === "object"
        ? workspaceResult.publish
        : null;
      if (publishResult) {
        const publishDetail = document.createElement("p");
        publishDetail.id = "taskWorkspacePublishState";
        publishDetail.className = "task-workspace-result-detail";
        publishDetail.textContent = [
          "Publish: " + String(publishResult.status || "unknown"),
          String(publishResult.remote || "origin") + "/" + String(publishResult.branch || ""),
          String(publishResult.detail || ""),
        ].filter(Boolean).join(" · ");
        resultCard.appendChild(publishDetail);
      }

      const conflictFiles = workspaceResult?.last_merge_failure?.conflict_files || mergeResult?.conflict_files;
      if (Array.isArray(conflictFiles) && conflictFiles.length) {
        const conflicts = document.createElement("p");
        conflicts.id = "taskWorkspaceConflicts";
        conflicts.className = "task-workspace-result-detail";
        conflicts.textContent = tr("task.conflicts", "Conflicts") + " · " + conflictFiles.join(", ");
        resultCard.appendChild(conflicts);
        if (workspaceResult?.recovery) {
          const recovery = document.createElement("button");
          recovery.type = "button";
          recovery.textContent = tr("task.recovery_output", "Conflict recovery output");
          recovery.onclick = () => {
            state.tab = "output";
            render();
            void refreshTaskProjection();
          };
          resultCard.appendChild(recovery);
        }
      } else if (mergeResult?.detail || run.error) {
        const detail = document.createElement("p");
        detail.className = "task-workspace-result-detail";
        detail.textContent = String(mergeResult?.detail || run.error);
        resultCard.appendChild(detail);
      }

      const retryAt = Number(workspaceResult?.merge_retry?.retry_at);
      if (mergeResult?.status === "technical_error" && Number.isFinite(retryAt) && retryAt > 0) {
        const retry = document.createElement("p");
        retry.className = "task-workspace-result-detail";
        retry.textContent = trf("task.merge_retry_at", {
          time: new Date(retryAt * 1000).toLocaleTimeString(),
        }, "Next automatic merge attempt at {time}");
        resultCard.appendChild(retry);
      }

      const resultActions = document.createElement("div");
      resultActions.className = "task-workspace-result-actions";
      const merge = document.createElement("button");
      merge.id = "taskWorkspaceMerge";
      merge.type = "button";
      merge.textContent = tr("task.merge", "Merge");
      const mergeStatus = String(mergeResult?.status || "");
      const cleanupComplete = String(task?.workspace_cleanup?.status || "") === "cleaned";
      const mergeBlocked = new Set(["conflict", "source_fail", "technical_error", "validation_required", "waiting_target_history"]);
      merge.disabled = !workspaceResult?.snapshot || cleanupComplete || mergeBlocked.has(mergeStatus) || mergeStatus === "merged" || mergeStatus === "no_changes";
      merge.title = merge.disabled && mergeBlocked.has(mergeStatus)
        ? (mergeStatus === "technical_error" && retryAt > 0
          ? tr("task.merge_retry_scheduled", "Automatic merge retry scheduled")
          : "Resolve this merge state before retrying direct Merge")
        : "";
      merge.onclick = () => void mergeTaskResult();
      resultActions.appendChild(merge);

      const publishable = workspaceResult?.snapshot && !cleanupComplete
        && String(task.status || "") === "closed"
        && new Set(["merged", "no_changes", "worktree_ready"]).has(mergeStatus);
      if (publishable) {
        const publish = document.createElement("button");
        publish.id = "taskWorkspacePublish";
        publish.type = "button";
        publish.textContent = tr("task.publish", "Publish");
        publish.title = tr("task.publish_help", "Push this completed durable result to origin without force");
        publish.onclick = () => void publishTaskResult();
        resultActions.appendChild(publish);
      }

      if (workspaceResult?.snapshot && typeof openMergeChat === "function") {
        const mergeChat = document.createElement("button");
        mergeChat.id = "taskWorkspaceMergeChat";
        mergeChat.type = "button";
        mergeChat.textContent = tr("task.merge_chat", "Merge Chat");
        mergeChat.onclick = () => void openTaskMergeChat();
        resultActions.appendChild(mergeChat);
      }
      resultCard.appendChild(resultActions);
      overview.appendChild(resultCard);
    }

    const policy = taskEditPolicy(task);
    const lifecycleStatus = String(task.status || "new");
    const editable = !!policy.editable;
    const actions = document.createElement("div");
    actions.className = "task-workspace-info-actions";
    const restrictions = [];

    if (policy.can_cleanup && task.status !== "paused") {
      const cleanup = document.createElement("button");
      cleanup.id = "taskWorkspaceCleanupWorktrees";
      cleanup.type = "button";
      cleanup.textContent = tr("task.cleanup_worktrees", "Cleanup Worktrees");
      cleanup.title = tr("task.cleanup_worktrees_help", "Explicitly remove retained Task/Recovery worktrees and local branches");
      cleanup.onclick = () => void cleanupTaskWorkspaces();
      actions.appendChild(cleanup);
    }

    const remove = document.createElement("button");
    remove.id = "taskWorkspaceDeleteTask";
    remove.type = "button";
    remove.className = "danger";
    remove.textContent = tr("task.delete_task", "Delete Task");
    if (policy.can_delete) {
      remove.onclick = () => void deleteTask();
    } else {
      remove.disabled = true;
      remove.title = tr("task.delete_stop_first", "Stop this Task before deleting it.");
      restrictions.push(remove.title);
    }
    actions.appendChild(remove);

    const taskList = Array.isArray(task.items) && task.items.length > 1;
    const edit = document.createElement("button");
    edit.id = taskList ? "taskWorkspaceOpenList" : "taskWorkspaceEditTask";
    edit.type = "button";
    edit.textContent = taskList ? "Open Task List" : "Edit Task";
    if (taskList) {
      edit.onclick = () => beginTaskListEdit();
      edit.textContent = editable ? "Edit Task List" : "Open Task List";
      if (!editable) restrictions.push("Task List is view-only. " + taskMutationBlockedReason(task) + ".");
    } else {
      const itemPolicy = Array.isArray(policy.items) ? policy.items[0] : null;
      if (editable && itemPolicy?.editable !== false) {
        edit.onclick = () => beginTaskEdit(0, "info");
      } else {
        edit.disabled = true;
        edit.title = String(itemPolicy?.reason || taskMutationBlockedReason(task));
        restrictions.push(edit.title + ".");
      }
    }
    actions.appendChild(edit);

    if (lifecycleStatus === "paused") {
      const reset = document.createElement("button");
      reset.id = "taskWorkspaceResetTask";
      reset.type = "button";
      reset.textContent = tr("task.reset", "Reset");
      reset.onclick = () => void runTaskLifecycleAction("reset");
      actions.appendChild(reset);
    }
    if (lifecycleStatus === "paused" || lifecycleStatus === "closed") {
      const rerun = document.createElement("button");
      rerun.id = "taskWorkspaceRerunTask";
      rerun.type = "button";
      rerun.textContent = tr("task.rerun", "Rerun");
      rerun.onclick = () => void runTaskLifecycleAction("rerun");
      actions.appendChild(rerun);
    }

    if (policy.restart_required) {
      restrictions.unshift("Current paused Task configuration changed. Restart the current item instead of resuming its frozen run.");
    }
    if (restrictions.length) {
      const note = document.createElement("p");
      note.className = "task-workspace-action-note";
      note.textContent = [...new Set(restrictions)].join(" ");
      overview.appendChild(note);
    }
    overview.appendChild(actions);
    body.appendChild(overview);
  }

  function taskDraftFromRecord(task) {
    return {
      title: String(task?.title || ""),
      project: String(task?.project || ""),
      items: cloneDraft(task?.items || []),
    };
  }

  function ensureTaskEditDraft() {
    const task = state?.task;
    if (!task || !taskEditPolicy(task).editable) return false;
    if (!state.editDraft) {
      state.editDraft = taskDraftFromRecord(task);
      state.editOriginal = draftSignature(state.editDraft);
      state.saveRequestId = "";
    }
    return true;
  }

  let taskListRenameOriginal = "";

  function finishTaskListRename(cancel = false) {
    const title = byId("taskWorkspaceTitle");
    if (!title?.isContentEditable) return;
    const draft = state?.editDraft;
    const original = taskListRenameOriginal || String(draft?.title || state?.task?.title || "");
    const next = cancel ? original : String(title.textContent || "").trim();
    title.contentEditable = "false";
    title.classList.remove("editing");
    taskListRenameOriginal = "";
    if (!draft || cancel || !next) {
      title.textContent = original;
      return;
    }
    if (next !== String(draft.title || "")) {
      draft.title = next;
      touchEditor();
      const listValue = byId("taskWorkspaceBody")?.querySelector(
        ".task-workspace-list-side-card:not(.info-active) .task-workspace-list-kv strong"
      );
      if (listValue) listValue.textContent = next;
    }
    title.textContent = String(draft.title || next);
  }

  function beginTaskListRename() {
    if (state?.kind !== "task" || state.route !== "list") return;
    const policy = taskEditPolicy(state.task);
    if (!policy.can_rename || !ensureTaskEditDraft()) return;
    const title = byId("taskWorkspaceTitle");
    if (!title) return;
    taskListRenameOriginal = String(state.editDraft?.title || state.task?.title || "");
    title.textContent = taskListRenameOriginal;
    title.contentEditable = "true";
    title.classList.add("editing");
    title.focus({ preventScroll: true });
    const range = document.createRange();
    range.selectNodeContents(title);
    const selection = window.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
  }

  function beginTaskListEdit() {
    state.listReturn = "info";
    state.selectedListIndex = null;
    state.listInfoIndex = null;
    if (!ensureTaskEditDraft()) {
      state.route = "list";
      render();
      return;
    }
    state.editorReturn = "list";
    state.error = "";
    state.route = "list";
    render();
  }

  function addDraftListItem() {
    if (!isDraftState()) return;
    const first = state.draft.items[0] || {};
    // Empty Task List creation has no first item to inherit from. Preserve the
    // Project/Chat workflow resolved at + New time instead of silently taking
    // the first catalog row (which may have different validator requirements).
    const workflow = String(
      first.workflow
      || state.defaultWorkflow
      || state.workflows?.[0]?.path
      || state.workflows?.[0]?.id
      || ""
    );
    if (isNewTaskListDraft()) captureNewTaskListChildBaseline();
    const item = blankItem(state.project, workflow);
    const defaults = state.creationDefaults;
    if (defaults) {
      item.workspace = defaults.workspace;
      if (workflow === state.defaultWorkflow) {
        item.validator = defaults.validator || "";
        item.ai_validator_prompt_file = defaults.aiValidatorPrompt || "";
      }
      if (defaults.backend) item.backend = defaults.backend;
      if (!state.draft.items.length) {
        item.prompt = defaults.prompt;
        item.title = defaults.title;
      }
    }
    state.draft.items.push(item);
    state.index = state.draft.items.length - 1;
    state.error = "";
    state.fieldErrors = {};
    state.draftEditorOriginal = draftSignature(state.draft);
    state.editorReturn = "list";
    state.editorMode = "create";
    state.route = "editor";
    render();
    focusEditorTitle();
  }

  function addTaskListItem() {
    if (!ensureTaskEditDraft() || !taskEditPolicy().can_add_item) return;
    // Prototype creates a child only when the child editor is saved. Keep a
    // pre-create baseline so Back/Close can discard the provisional child.
    captureDurableTaskEditorBaseline();
    const first = state.editDraft.items[0] || {};
    const workflow = String(first.workflow || state.workflows?.[0]?.path || state.workflows?.[0]?.id || "");
    state.editDraft.items.push(blankItem(state.task?.project || "", workflow));
    touchEditor();
    state.index = state.editDraft.items.length - 1;
    state.editorReturn = "list";
    state.editorMode = "create";
    state.error = "";
    state.route = "editor";
    render();
    focusEditorTitle();
  }

  function renderDurableTaskList() {
    const task = state.task || {};
    const body = byId("taskWorkspaceBody");
    body.innerHTML = "";
    const policy = taskEditPolicy(task);
    const editable = policy.editable && ensureTaskEditDraft();
    const items = editable ? state.editDraft.items : (Array.isArray(task.items) ? task.items : []);
    const blockedReason = editable ? "" : taskMutationBlockedReason(task);
    body.appendChild(buildTaskListPage({
      items,
      editable,
      canAdd: editable && policy.can_add_item,
      canYaml: editable && policy.can_edit_yaml,
      reason: blockedReason || policy.reason || "",
      durableTask: task,
    }));
    if (state.moveExistingOpen) overlay.appendChild(createMoveExistingChooser());

    if (policy.restart_required) {
      const note = document.createElement("p");
      note.className = "task-workspace-action-note";
      note.textContent = tr("task.paused_restart_note", "Current paused Task changed · restart required before continuing.");
      body.appendChild(note);
    } else if (!editable) {
      const note = document.createElement("p");
      note.className = "task-workspace-action-note";
      note.textContent = trf("task.list_view_only", { reason: blockedReason }, "Task List is view-only. " + blockedReason + ".");
      body.appendChild(note);
    }
    if (state.error) {
      const error = document.createElement("div");
      error.id = "taskWorkspaceError";
      error.className = "task-workspace-error";
      error.textContent = state.error;
      body.appendChild(error);
    }
  }

  function mergeChatPrompt(task) {
    const run = task?.run && typeof task.run === "object" ? task.run : {};
    const prepared = run.workspace && typeof run.workspace === "object" ? run.workspace : {};
    const result = run.workspace_result && typeof run.workspace_result === "object" ? run.workspace_result : {};
    const merge = result.merge && typeof result.merge === "object" ? result.merge : {};
    const snapshot = result.snapshot && typeof result.snapshot === "object" ? result.snapshot : {};
    const conflicts = Array.isArray(merge.conflict_files) ? merge.conflict_files : [];
    return [
      "Help me integrate this completed AI Task Runner result into the captured Project branch.",
      "Do not restart or redo the original feature development. Preserve the latest Project changes and adapt only the completed Task result needed for integration.",
      "",
      "Task: " + String(task?.title || task?.task_id || ""),
      "Task ID: " + String(task?.task_id || ""),
      "Run: " + String(run.run_number || ""),
      "Project: " + String(task?.project || ""),
      "Target branch: " + String(prepared.target_branch || ""),
      "Task branch: " + String(result.branch || prepared.task_branch || ""),
      "Worktree: " + String(result.path || prepared.worktree_path || ""),
      "Task snapshot: " + String(snapshot.task_snapshot_sha || ""),
      "Merge status: " + String(merge.status || run.phase || ""),
      conflicts.length ? "Conflict files: " + conflicts.join(", ") : "",
      merge.detail ? "Merge detail: " + String(merge.detail) : "",
      "",
      "Inspect the latest Project state and the retained Task worktree/branch, then help resolve only this integration or merge problem safely.",
    ].filter((line) => line !== "").join("\n");
  }

  async function openTaskMergeChat() {
    const task = state?.task;
    if (!task || typeof openMergeChat !== "function") return;
    try {
      await openMergeChat({
        project: String(task.project || ""),
        title: "Merge · " + String(task.title || task.task_id || "Task"),
        prompt: mergeChatPrompt(task),
      });
      closeNow({ restore: false });
    } catch (error) {
      showError?.(error.message, "Open Merge Chat failed");
    }
  }

  async function mergeTaskResult() {
    const task = state?.task;
    if (!task) return;
    const button = byId("taskWorkspaceMerge");
    if (button?.disabled) return;
    if (button) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    }
    try {
      const updated = await api("/api/tasks/merge", {
        method: "POST",
        body: JSON.stringify({ project: task.project, task_id: task.task_id }),
      });
      state.task = cloneDraft(updated);
      state.error = "";
      render();
      await onTaskChanged?.();
    } catch (error) {
      showError?.(error.message, "Merge Task failed");
      render();
    }
  }

  async function publishTaskResult() {
    const task = state?.task;
    if (!task || String(task.status || "") !== "closed") return;
    const run = task.run && typeof task.run === "object" ? task.run : {};
    const result = run.workspace_result && typeof run.workspace_result === "object" ? run.workspace_result : {};
    const merge = result.merge && typeof result.merge === "object" ? result.merge : {};
    const mergeStatus = String(merge.status || run.phase || "");
    if (!["merged", "no_changes", "worktree_ready"].includes(mergeStatus)) return;
    const source = result?.merge_source?.workspace && typeof result.merge_source.workspace === "object"
      ? result.merge_source.workspace
      : {};
    const branch = ["merged", "no_changes"].includes(mergeStatus)
      ? String(source.target_branch || run?.workspace?.target_branch || "")
      : String(source.task_branch || result.branch || run?.workspace?.task_branch || "");
    const ok = await confirmDialog?.({
      title: "Publish completed result to origin?",
      message: "This runs an explicit non-force Git push only. It does not change Task merge/recovery state.",
      details: [
        { label: "Branch:", value: branch || "—" },
        { label: "Task:", value: String(task.title || task.task_id || "") },
      ],
      confirmLabel: "Publish",
    });
    if (!ok) return;

    const button = byId("taskWorkspacePublish");
    if (button) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    }
    try {
      const updated = await api("/api/tasks/publish", {
        method: "POST",
        body: JSON.stringify({
          project: task.project,
          task_id: task.task_id,
          request_id: newRequestId("task-publish"),
        }),
      });
      state.task = cloneDraft(updated);
      state.error = "";
      render();
      const published = updated?.run?.workspace_result?.publish;
      if (published && !["published", "already_published"].includes(String(published.status || ""))) {
        showError?.(String(published.detail || published.status || "Publish failed"), "Publish failed");
      }
      await onTaskChanged?.();
    } catch (error) {
      showError?.(error.message, "Publish failed");
      render();
    }
  }

  async function cleanupTaskWorkspaces() {
    const task = state?.task;
    const policy = taskEditPolicy(task);
    if (!task || !policy.can_cleanup) return;
    const ok = await confirmDialog?.({
      title: "Cleanup retained Task worktrees?",
      message: "This explicitly deletes only AI Task Runner-owned Task/Recovery worktrees and their local branches. Task history is preserved. Remote branches are not deleted.",
      details: [
        { label: "Task:", value: String(task.title || task.task_id || "") },
        { label: "Status:", value: String(task.status || "") },
      ],
      confirmLabel: "Cleanup Worktrees",
      danger: true,
    });
    if (!ok) return;

    const button = byId("taskWorkspaceCleanupWorktrees");
    if (button) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    }
    try {
      const updated = await api("/api/tasks/cleanup", {
        method: "POST",
        body: JSON.stringify({
          project: task.project,
          task_id: task.task_id,
          request_id: newRequestId("task-cleanup"),
        }),
      });
      state.task = cloneDraft(updated);
      state.error = "";
      render();
      await onTaskChanged?.();
    } catch (error) {
      showError?.(error.message, "Cleanup Worktrees failed");
      render();
    }
  }

  function canContinueTask(task) {
    return task?.status === "paused" && !task.restart_required && !!task.runner_runtime?.actions?.resume;
  }

  async function runTaskLifecycleAction(action) {
    const owner = state;
    const task = owner?.task;
    const status = String(task?.status || "");
    const buttonId = {
      run: "taskWorkspaceStartTask",
      resume: "taskWorkspaceContinueTask",
      reset: "taskWorkspaceResetTask",
      rerun: "taskWorkspaceRerunTask",
    }[action];
    if (!buttonId || !task) return;
    if (action === "run" && status !== "new") return;
    if (action === "resume" && !canContinueTask(task)) return;
    if (action === "reset" && status !== "paused") return;
    if (action === "rerun" && !["paused", "closed"].includes(status)) return;

    const startsExecution = action === "run" || action === "resume";
    if (!startsExecution) {
      const completed = status === "closed";
      const options = action === "reset"
        ? {
            title: "Reset paused Task and move it to New?",
            message: "The current resumable run is archived and retained. Progress returns to Task 1; existing worktree/branch output is not deleted.",
            confirmLabel: "Reset & Move to New",
            danger: true,
          }
        : {
            title: completed ? "Rerun this completed Task?" : "Rerun this Task from the beginning?",
            message: completed
              ? "The completed run stays in History. A fresh Task Run/worktree starts again from Task 1."
              : "The current run is archived and retained. A fresh Task Run/worktree starts again from Task 1.",
            confirmLabel: "Rerun",
            danger: true,
          };
      if (!await confirmDialog?.(options) || state !== owner) return;
    }

    const button = byId(buttonId);
    if (button) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    }
    try {
      const updated = await api("/api/tasks/" + action, {
        method: "POST",
        body: JSON.stringify({
          project: task.project,
          task_id: task.task_id,
          request_id: newRequestId("task-" + action),
        }),
      });
      if (state === owner) {
        taskProjectionToken++;
        owner.task = cloneDraft(updated);
        owner.editDraft = null;
        owner.editOriginal = "";
        owner.saveRequestId = "";
        owner.error = "";
        if (startsExecution) owner.tab = "runtime";
        render();
        followTaskRun(owner);
      }
      await onTaskChanged?.();
    } catch (error) {
      const title = {
        run: tr("task.start_failed", "Could not run task"),
        resume: tr("task.resume_failed", "Could not continue task"),
        reset: "Reset Task failed",
        rerun: "Rerun Task failed",
      }[action];
      showError?.(error.message, title);
      if (state === owner) {
        render();
        if (startsExecution) void refreshTaskProjection();
      }
    }
  }

  async function deleteTask() {
    const task = state?.task;
    if (!task || !taskEditPolicy(task).can_delete) return;
    const ok = await confirmDialog?.({
      title: tr("task.delete_task_title", "Delete Task?"),
      message: task.edit_policy?.can_cleanup
        ? tr("task.delete_with_worktrees", "Delete the Task record, its retained worktrees, and their local branches. This also discards changes that exist only in those worktrees.")
        : tr("task.delete_record", "Delete the Task record and its run history."),
      details: [
        { label: "Task ID:", value: String(task.task_id || "") },
        { label: "Name:", value: String(task.title || "") },
        { label: "Project:", value: String(task.project || "") },
      ],
      confirmLabel: tr("task.delete_task", "Delete Task"),
      danger: true,
    });
    if (!ok) return;
    try {
      await api("/api/tasks/delete", {
        method: "POST",
        body: JSON.stringify({
          project: task.project,
          task_id: task.task_id,
          request_id: "task-delete-" + task.task_id,
        }),
      });
      closeNow();
      await onTaskChanged?.();
    } catch (error) {
      showError?.(error.message, "Delete Task failed");
    }
  }

  async function openYaml() {
    if (state?.kind === "task") {
      if (!ensureTaskEditDraft() || !taskEditPolicy().can_edit_yaml) return;
    }
    const draft = editorDraft();
    if (!draft) return;
    try {
      const project = state.kind === "task" ? state.task.project : state.project;
      const data = await api("/api/tasks/yaml/dump", {
        method: "POST",
        body: JSON.stringify({ project, draft }),
      });
      state.yamlText = String(data.content || "");
      state.yamlOriginal = state.yamlText;
      state.yamlReturn = "list";
      state.error = "";
      state.route = "yaml";
      render();
    } catch (error) {
      showError?.(error.message, "Open Task YAML failed");
    }
  }

  function renderYaml() {
    const body = byId("taskWorkspaceBody");
    body.innerHTML = "";
    const intro = document.createElement("div");
    intro.className = "task-workspace-intro";
    intro.innerHTML = "<strong>Task YAML</strong><span>Apply updates the same canonical items[]; Save persists from Task List.</span>";
    body.appendChild(intro);
    const field = document.createElement("label");
    field.className = "task-workspace-field task-workspace-prompt";
    const textarea = document.createElement("textarea");
    textarea.id = "taskWorkspaceYamlText";
    textarea.rows = 22;
    textarea.spellcheck = false;
    textarea.value = String(state.yamlText || "");
    textarea.addEventListener("input", () => {
      state.yamlText = textarea.value;
      state.error = "";
    });
    field.appendChild(textarea);
    body.appendChild(field);
    if (state.error) {
      const error = document.createElement("div");
      error.id = "taskWorkspaceError";
      error.className = "task-workspace-error";
      error.textContent = state.error;
      body.appendChild(error);
    }
    requestAnimationFrame(() => textarea.focus());
  }

  async function applyYaml() {
    if (state?.route !== "yaml") return;
    const project = state.kind === "task" ? state.task.project : state.project;
    const button = byId("taskWorkspaceSave");
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    try {
      const data = await api("/api/tasks/yaml/parse", {
        method: "POST",
        body: JSON.stringify({ project, content: state.yamlText }),
      });
      const parsed = cloneDraft(data.draft || data);
      if (state.kind === "task") {
        state.editDraft = parsed;
        state.sourceModes = {};
        touchEditor();
      } else {
        state.draft = parsed;
        state.sourceModes = {};
      }
      state.yamlOriginal = state.yamlText;
      state.yamlText = "";
      state.route = state.yamlReturn || "list";
      state.error = "";
      render();
    } catch (error) {
      state.error = String(error?.message || "Task YAML is invalid");
      render();
      showError?.(error.message, "Apply Task YAML failed");
    } finally {
      if (button && document.contains(button)) {
        button.disabled = false;
        button.removeAttribute("aria-busy");
      }
    }
  }

  function beginTaskEdit(index, returnRoute) {
    const task = state?.task;
    if (!task || !ensureTaskEditDraft()) return;
    const item = state.editDraft?.items?.[index];
    if (!taskItemEditPolicy(index, item).editable) return;
    state.editorReturn = returnRoute === "list" ? "list" : "info";
    state.editorMode = "edit";
    state.index = Math.max(0, Math.min(Number(index) || 0, state.editDraft.items.length - 1));
    state.saveRequestId = "";
    state.error = "";
    state.fieldErrors = {};
    state.route = "editor";
    render();
    if (state.editorReturn === "list") captureDurableTaskEditorBaseline();
    else clearDurableTaskEditorBaseline();
    focusEditorTitle();
  }

  function render() {
    if (!state || !overlay) return;
    hideTaskContextMenu();
    overlay.querySelector(".task-workspace-move-overlay")?.remove();
    const shell = byId("taskWorkspaceShell");
    const footerInfo = byId("taskWorkspaceFooterInfo");
    const renameList = byId("taskWorkspaceRenameList");
    if (footerInfo) footerInfo.hidden = true;
    if (renameList) renameList.hidden = true;
    const workspaceRoute = ["editor", "list", "yaml"].includes(String(state.route || ""));
    shell?.classList.toggle("workspace-route", workspaceRoute);
    shell?.classList.toggle("task-editor-route", state.route === "editor");
    shell?.classList.toggle("task-list-route", state.route === "list");
    shell?.classList.toggle("task-yaml-route", state.route === "yaml");
    renderShellChrome();
    renderHeaderActions();
    const createAndRun = byId("taskWorkspaceCreateAndRun");
    createAndRun.hidden = true;
    const footer = byId("taskWorkspaceFooterBack")?.closest("footer");
    const save = byId("taskWorkspaceSave");
    const back = byId("taskWorkspaceHeaderBack");
    if (state.kind === "task") {
      const listRoute = state.route === "list";
      const editorRoute = state.route === "editor";
      const yamlRoute = state.route === "yaml";
      if (footer) footer.hidden = !(listRoute || editorRoute || yamlRoute);
      if (save) {
        const canSaveList = listRoute && taskEditPolicy(state.task).editable && !!state.editDraft;
        save.hidden = !(editorRoute || canSaveList || yamlRoute);
        save.textContent = yamlRoute
          ? tr("task.apply_yaml", "Apply YAML")
          : (canSaveList ? tr("task.save_list", "Save Task List") : tr("task.save", "Save Task"));
      }
      const directNewList = listRoute
        && state.listReturn === "close"
        && String(state.task?.status || "").toLowerCase() === "new";
      if (back) back.hidden = directNewList;
      if (footerInfo) {
        footerInfo.hidden = !directNewList;
        footerInfo.textContent = tr("task.back_info", "Back to Info");
      }
      if (renameList) {
        const listPolicy = listRoute ? taskEditPolicy(state.task) : null;
        renameList.hidden = !listRoute || !listPolicy?.can_rename;
        renameList.disabled = !listPolicy?.can_rename;
      }
      byId("taskWorkspaceEyebrow").textContent = yamlRoute
        ? tr("task.yaml", "TASK YAML")
        : (editorRoute ? tr("task.editor", "TASK EDITOR") : (listRoute ? tr("task.list", "TASK LIST") : tr("task.info", "TASK INFO")));
      const taskItems = state.editDraft?.items || state.task?.items || [];
      const shellTitle = byId("taskWorkspaceTitle");
      if (!shellTitle?.isContentEditable) {
        shellTitle.textContent = yamlRoute
          ? "Edit task list YAML"
          : editorRoute
            ? (state.editorMode === "create" ? "New task" : "Edit task")
            : listRoute
              ? String(state.editDraft?.title || state.task?.title || "Task")
              : String(state.task?.title || "Task");
      }
      byId("taskWorkspaceMeta").textContent = yamlRoute
        ? String(state.task?.task_id || "") + " · " + String(state.task?.title || "")
        : editorRoute
          ? String(state.task?.task_id || "") + " · Task " + String(state.index + 1) + " of " + String(taskItems.length)
          : listRoute
            ? [
                String(state.task?.task_id || ""),
                String(state.task?.status || "new").replace(/^./, (value) => value.toUpperCase()),
                String(taskItems.length) + " task" + (taskItems.length === 1 ? "" : "s"),
              ].filter(Boolean).join(" · ")
            : String(state.task?.task_id || "");
      if (yamlRoute) {
        byId("taskWorkspaceFooterBack").textContent = tr("task.back_list", "Back to Task List");
        renderYaml();
      } else if (editorRoute) {
        byId("taskWorkspaceFooterBack").textContent = state.editorReturn === "list" ? tr("task.back_list", "Back to Task List") : tr("task.back_info", "Back to Info");
        renderEditor();
      } else if (listRoute) {
        byId("taskWorkspaceFooterBack").textContent = state.listReturn === "close"
          ? tr("task.back", "Back")
          : tr("task.back_info", "Back to Info");
        renderDurableTaskList();
      } else {
        renderTaskInfo();
      }
      return;
    }
    if (footer) footer.hidden = false;
    const listRoute = state.route === "list";
    const yamlRoute = state.route === "yaml";
    const count = state.draft.items.length;
    const creating = !!state.createOnSave;
    const rootCreateTask = creating && state.creationKind === "task" && state.route === "editor";
    const rootCreateList = creating && state.creationKind === "list" && listRoute;
    const rootCreateListChild = creating && state.creationKind === "list" && state.route === "editor" && state.editorReturn === "list";
    if (back) back.hidden = rootCreateTask || rootCreateList;
    if (save) save.hidden = false;
    byId("taskWorkspaceEyebrow").textContent = yamlRoute ? tr("task.yaml", "TASK YAML") : (listRoute ? tr("task.list", "TASK LIST") : tr("task.editor", "TASK EDITOR"));
    byId("taskWorkspaceTitle").textContent = yamlRoute
      ? "Edit task list YAML"
      : listRoute
        ? String(state.draft.title || (creating ? "New Task List" : "Task List"))
        : (state.editorMode === "edit" ? "Edit task" : "New task");
    byId("taskWorkspaceMeta").textContent = yamlRoute
      ? "Same canonical items[]"
      : rootCreateList
        ? "Draft · not created yet"
        : listRoute
          ? count + " ordered task" + (count === 1 ? "" : "s")
          : rootCreateListChild
            ? (state.editorMode === "edit"
              ? "DRAFT-LIST · Task " + (state.index + 1) + " of " + count
              : "DRAFT-LIST · New child task")
            : rootCreateTask
              ? "New Task"
              : "Task " + (state.index + 1) + " of " + count;
    byId("taskWorkspaceFooterBack").textContent = yamlRoute
      ? tr("task.back_list", "Back to Task List")
      : rootCreateListChild
        ? tr("task.back_list_draft", "Back to Task List Draft")
        : (listRoute
          ? (creating ? tr("task.cancel", "Cancel") : tr("task.back_chat", "Back to Chat"))
          : (count > 1 ? tr("task.back_list", "Back to Task List") : (creating ? tr("task.cancel", "Cancel") : tr("task.back_chat", "Back to Chat"))));
    byId("taskWorkspaceSave").hidden = rootCreateList || (!yamlRoute && !listRoute && count > 1 && !rootCreateListChild);
    byId("taskWorkspaceSave").textContent = yamlRoute
      ? "Apply YAML"
      : rootCreateListChild
        ? (state.editorMode === "edit" ? tr("task.save_changes", "Save changes") : tr("task.create_child", "Create task"))
        : creating
          ? (listRoute ? tr("task.create_list", "Create Task List") : tr("task.create", "Create Task"))
          : tr("task.save_draft", "Save draft");
    byId("taskWorkspaceSave").disabled = Boolean(listRoute && creating && count === 0);
    createAndRun.hidden = !rootCreateTask;
    createAndRun.textContent = tr("task.create_and_run", "Create and run");
    if (yamlRoute) renderYaml(); else if (listRoute) renderList(); else renderEditor();
  }

  async function showTaskInfoFromList() {
    if (!state || state.kind !== "task" || state.route !== "list") return;
    if (!(await confirmDiscardIfDirty())) return;
    state.editDraft = null;
    state.editOriginal = "";
    state.saveRequestId = "";
    state.selectedListIndex = null;
    state.listInfoIndex = null;
    state.listReturn = "info";
    state.route = "info";
    state.tab = "overview";
    render();
  }

  async function handleBack() {
    if (!state) return;
    if (state.route === "yaml") {
      if (yamlDirty()) {
        const ok = await confirmDialog?.({
          title: "Discard unapplied YAML changes?",
          message: "YAML text that has not been applied will be lost.",
          confirmLabel: "Discard",
          danger: true,
        });
        if (!ok) return;
      }
      state.yamlText = "";
      state.yamlOriginal = "";
      state.route = state.yamlReturn || "list";
      state.error = "";
      render();
      return;
    }
    if (state.kind === "task") {
      if (state.route === "editor") {
        if (state.editorReturn === "list") {
          if (durableTaskEditorDirty()) {
            const discard = await confirmDialog?.({
              title: "Discard Task changes?",
              message: "Your unsaved Task edits will be lost.",
              confirmLabel: "Discard",
              danger: true,
            });
            if (!discard) return;
            restoreDurableTaskEditorBaseline();
          } else {
            clearDurableTaskEditorBaseline();
          }
          state.route = "list";
          state.error = "";
          state.fieldErrors = {};
          render();
          return;
        }
        if (!(await confirmDiscardIfDirty())) return;
        state.editDraft = null;
        state.editOriginal = "";
        state.saveRequestId = "";
        state.route = "info";
        state.tab = "overview";
        render();
        return;
      }
      if (state.route === "list") {
        if (!(await confirmDiscardIfDirty())) return;
        const closeList = state.listReturn === "close";
        state.editDraft = null;
        state.editOriginal = "";
        state.saveRequestId = "";
        if (closeList) {
          closeNow();
          return;
        }
        state.route = "info";
        state.tab = "overview";
        render();
        return;
      }
      closeNow();
      return;
    }
    if (isNewTaskListChildEditor()) {
      if (draftChildEditorDirty()) {
        const ok = await confirmDialog?.({
          title: "Discard Task changes?",
          message: "Your unsaved Task edits will be lost.",
          confirmLabel: "Discard",
          danger: true,
        });
        if (!ok) return;
      }
      restoreNewTaskListChildBaseline();
      state.route = "list";
      state.error = "";
      state.fieldErrors = {};
      render();
      return;
    }
    if (state.route === "editor" && state.editorReturn === "list") {
      state.draftEditorOriginal = "";
      state.route = "list";
      state.error = "";
      render();
      return;
    }
    await requestClose();
  }

  function validateSelectedSourceModes() {
    const draft = editorDraft();
    if (!state || !draft || !Array.isArray(draft.items)) return true;
    const modes = state.sourceModes || {};
    for (let index = 0; index < draft.items.length; index += 1) {
      const item = draft.items[index];
      const source = modes[String(item?.item_id || "")];
      if (!source) continue;
      let field = "";
      let message = "";
      if (source.promptMode === "file" && !String(item.goal_file || "").trim()) {
        field = "goal_file";
        message = trf("task.goal_file_required", { index: index + 1 }, `Task item ${index + 1} goal_file is required for File mode`);
      } else if (source.promptMode === "asset" && !String(item.goal_file || "").trim()) {
        field = "goal_file";
        message = trf("task.prompt_asset_required", { index: index + 1 }, `Task item ${index + 1} Prompt asset is required for Asset mode`);
      } else if (source.aiMode === "write" && !String(item.ai_validator_prompt || "").trim()) {
        field = "ai_validator_prompt";
        message = trf("task.ai_text_required", { index: index + 1 }, `Task item ${index + 1} AI Validator Prompt text is required for Write mode`);
      } else if (source.aiMode === "file" && !String(item.ai_validator_prompt_file || "").trim()) {
        field = "ai_validator_prompt_file";
        message = trf("task.ai_file_required", { index: index + 1 }, `Task item ${index + 1} AI Validator Prompt file is required for File mode`);
      } else if (source.aiMode === "asset" && !String(item.ai_validator_prompt_file || "").trim()) {
        field = "ai_validator_prompt_file";
        message = trf("task.ai_asset_required", { index: index + 1 }, `Task item ${index + 1} AI Validator Prompt asset is required for Asset mode`);
      }
      if (!field) continue;
      state.index = index;
      state.error = message;
      state.fieldErrors = { [fieldErrorKey(field, index)]: message };
      if (state.route === "list") {
        if (isDraftState()) {
          if (isNewTaskListDraft()) captureNewTaskListChildBaseline();
          state.draftEditorOriginal = draftSignature(state.draft);
          state.editorReturn = "list";
        }
        state.editorMode = "edit";
        state.route = "editor";
      }
      render();
      return false;
    }
    return true;
  }

  async function saveWorkspace(run = false) {
    if (state?.route === "yaml") return applyYaml();
    if (state?.kind === "task") return saveTaskEdit();
    if (isNewTaskListChildEditor()) return saveNewTaskListChild();
    return saveDraft(run);
  }

  async function saveTaskEdit() {
    if (state?.kind !== "task" || !["list", "editor"].includes(state.route) || !state.editDraft) return;
    if (!validateSelectedSourceModes()) return;
    const button = byId("taskWorkspaceSave");
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    await pendingUploadActions;
    if (!state.saveRequestId) {
      state.saveRequestId = "task-update-" + (globalThis.crypto?.randomUUID?.() || String(Date.now()) + "-" + Math.random().toString(16).slice(2));
    }
    const returnRoute = state.route === "list"
      ? "list"
      : (state.editorReturn === "list" ? "list" : "info");
    try {
      const task = await api("/api/tasks/update", {
        method: "POST",
        body: JSON.stringify({
          project: state.task.project,
          task_id: state.task.task_id,
          draft: state.editDraft,
          request_id: state.saveRequestId,
          expected_updated_at: state.task.updated_at,
        }),
      });
      state.task = cloneDraft(task);
      state.sourceModes = {};
      state.editDraft = null;
      state.editOriginal = "";
      clearDurableTaskEditorBaseline();
      state.saveRequestId = "";
      state.route = returnRoute === "list" && state.task.items.length > 1 ? "list" : "info";
      if (state.route === "list" && taskEditPolicy(state.task).editable) {
        state.editDraft = taskDraftFromRecord(state.task);
        state.editOriginal = draftSignature(state.editDraft);
      }
      state.tab = "overview";
      state.error = "";
      render();
    } catch (error) {
      state.error = String(error?.message || "Task save failed");
      mapFieldError(state.error);
      render();
      showError?.(error.message, "Save Task failed");
    } finally {
      if (button && document.contains(button)) {
        button.disabled = false;
        button.removeAttribute("aria-busy");
      }
    }
  }

  async function saveNewTaskListChild() {
    if (!isNewTaskListChildEditor()) return;
    if (!validateSelectedSourceModes()) return;
    const button = byId("taskWorkspaceSave");
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    await pendingUploadActions;
    try {
      const data = await api("/api/tasks/validate-draft", {
        method: "POST",
        body: JSON.stringify({ project: state.project, draft: state.draft }),
      });
      state.draft = cloneDraft(data.draft || data);
      clearNewTaskListChildBaseline();
      state.route = "list";
      state.error = "";
      state.fieldErrors = {};
      render();
    } catch (error) {
      state.error = String(error?.message || "Task validation failed");
      mapFieldError(state.error);
      render();
      showError?.(error.message, "Save Task failed");
    } finally {
      if (button && document.contains(button)) {
        button.disabled = false;
        button.removeAttribute("aria-busy");
      }
    }
  }

  async function saveDraft(run = false) {
    if (!isDraftState()) return;
    if (state.route === "list" && !state.draft.items.length) {
      state.error = "Task List must contain at least one Task";
      render();
      return;
    }
    if (!validateSelectedSourceModes()) return;
    const button = byId("taskWorkspaceSave");
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    await pendingUploadActions;
    try {
      const data = await api("/api/tasks/validate-draft", {
        method: "POST",
        body: JSON.stringify({ project: state.project, draft: state.draft }),
      });
      const normalized = cloneDraft(data.draft || data);
      if (state.createOnSave) {
        const { project, workflows, prompts, createRequestId } = state;
        const task = await persistNewTask(project, normalized, createRequestId, run);
        const expanded = byId("taskWorkspaceShell").classList.contains("expanded");
        openTask(task, { workflows, prompts, returnFocus: restoreFocus });
        if (expanded) setWorkspaceExpanded(true);
        onTaskChanged?.(task);
        return;
      }
      await state.onSave?.(normalized);
      state.draft = normalized;
      state.original = draftSignature(normalized);
      closeNow();
    } catch (error) {
      state.error = String(error?.message || "TaskDraft validation failed");
      const mapped = mapFieldError(state.error);
      if (!mapped && state.route === "list") {
        if (isDraftState()) state.draftEditorOriginal = draftSignature(state.draft);
        state.route = "editor";
        state.index = 0;
      }
      render();
      showError?.(error.message, "Save TaskDraft failed");
    } finally {
      if (button && document.contains(button)) {
        button.disabled = false;
        button.removeAttribute("aria-busy");
      }
    }
  }

  function buildNewTaskDraft({ project, workflow, requests, backend, workspace, preferences, workflows, list }) {
    const row = workflows.find((entry) => (entry.path || entry.id) === workflow);
    const aliases = [workflow, row?.reference, row?.id, row?.name].filter(Boolean);
    const savedValue = (values) => aliases.map((key) => values?.[key]).find(Boolean) || "";
    const items = requests.map((prompt) => ({
      ...blankItem(project, workflow),
      prompt,
      title: prompt.split(/\r?\n/)[0].trim().slice(0, 240),
      workspace,
      ...(backend ? { backend } : {}),
      validator: savedValue(preferences?.validators),
      ai_validator_prompt_file: savedValue(preferences?.ai_validator_prompts),
    }));
    return {
      schema_version: 1,
      title: items[0]?.title || (list ? tr("task.new_list", "New Task List") : tr("task.new", "New Task")),
      project,
      items,
    };
  }

  function openNew(options) {
    ensureMounted();
    closeCreateMenu();
    const { project: projectPath, workflows: rows, prompts, workflow: defaultWorkflow, requests, list, returnFocus } = options;
    const draft = buildNewTaskDraft({ ...options, requests: list ? requests.filter(Boolean) : requests });
    const first = draft.items[0];
    if (list && draft.items.length === 1) draft.items = [];
    restoreFocus = returnFocus || document.activeElement;
    state = {
      kind: "draft",
      project: projectPath,
      draft,
      original: draftSignature(draft),
      workflows: rows,
      defaultWorkflow,
      creationDefaults: { backend: options.backend, workspace: options.workspace, prompt: first?.prompt || "", title: first?.title || "", validator: first?.validator, aiValidatorPrompt: first?.ai_validator_prompt_file },
      prompts: Array.isArray(prompts) ? prompts.slice() : [],
      sourceModes: {},
      onSave: null,
      createOnSave: true,
      creationKind: list ? "list" : "task",
      editorMode: list ? "" : "create",
      editorReturn: list ? "list" : "close",
      createRequestId: newRequestId("task-create"),
      route: list ? "list" : "editor",
      index: 0,
      error: "",
      fieldErrors: {},
      draftEditorOriginal: "",
      draftChildOriginalDraft: null,
      draftChildOriginalSourceModes: null,
      yamlText: "",
      yamlOriginal: "",
      yamlReturn: "list",
      workspaceOptions: null,
      workspaceOptionsLoading: true,
      workspaceOptionsError: "",
      projectOptions: [],
      projectOptionsLoading: false,
    };
    const newDraftState = state;
    showNow();
    render();
    if (list) {
      window.setTimeout(() => {
        if (state !== newDraftState || state.route !== "list" || state.creationKind !== "list") return;
        const title = byId("taskWorkspaceDraftTitle");
        if (!title) return;
        title.focus({ preventScroll: true });
        title.select?.();
      }, 0);
    } else {
      focusEditorTitle();
    }
    void loadProjectOptions();
    void loadWorkspaceOptions();
  }

  function openDraft({ project, draft, workflows = [], prompts = [], onSave, returnFocus }) {
    ensureMounted();
    const value = cloneDraft(draft || {});
    if (!Array.isArray(value.items) || !value.items.length) {
      showError?.("TaskDraft has no items", "Edit TaskDraft failed");
      return;
    }
    restoreFocus = returnFocus || document.activeElement;
    state = {
      kind: "draft",
      project: String(project || value.project || ""),
      draft: value,
      original: draftSignature(value),
      workflows: Array.isArray(workflows) ? workflows.slice() : [],
      prompts: Array.isArray(prompts) ? prompts.slice() : [],
      sourceModes: {},
      onSave,
      route: value.items.length > 1 ? "list" : "editor",
      editorMode: value.items.length > 1 ? "" : "edit",
      editorReturn: value.items.length > 1 ? "list" : "close",
      index: 0,
      error: "",
      fieldErrors: {},
      draftEditorOriginal: "",
      yamlText: "",
      yamlOriginal: "",
      yamlReturn: "list",
      workspaceOptions: null,
      workspaceOptionsLoading: true,
      workspaceOptionsError: "",
      projectOptions: [],
      projectOptionsLoading: false,
    };
    showNow();
    render();
    if (state.route === "editor") focusEditorTitle();
    void loadProjectOptions();
    void loadWorkspaceOptions();
  }

  function openTask(task, { returnFocus, workflows = [], prompts = [], route = "info", focus = "" } = {}) {
    ensureMounted();
    const value = cloneDraft(task || {});
    if (!value.task_id || !Array.isArray(value.items) || !value.items.length) {
      showError?.("Task record is invalid", "Open Task failed");
      return;
    }
    restoreFocus = returnFocus || document.activeElement;
    const initialRoute = route === "list" ? "list" : "info";
    state = {
      kind: "task",
      task: value,
      workflows: Array.isArray(workflows) ? workflows.slice() : [],
      prompts: Array.isArray(prompts) ? prompts.slice() : [],
      sourceModes: {},
      route: initialRoute,
      listReturn: initialRoute === "list" ? "close" : "info",
      tab: focus === "validation" ? "runtime" : "overview",
      editDraft: null,
      editOriginal: "",
      editorReturn: "info",
      saveRequestId: "",
      error: "",
      fieldErrors: {},
      yamlText: "",
      yamlOriginal: "",
      yamlReturn: "list",
      workspaceOptions: null,
      workspaceOptionsLoading: true,
      workspaceOptionsError: "",
      projectOptions: [],
      projectOptionsLoading: false,
    };
    showNow();
    render();
    followTaskRun(state);
    if (focus === "merge") showMergeDetails();
    if (focus === "validation") revealRuntimeTarget(byId("taskWorkspaceRuntimePanel")?.querySelector(".task-runtime-status-action"));
    void loadProjectOptions();
    void loadWorkspaceOptions();
  }

  window.addEventListener("app-language-changed", () => {
    syncCreateMenuCopy();
    renderCreateSummary();
    if (state && overlay && !overlay.hidden) render();
  });

  return { openDraft, openTask, openNew, openCreateMenu, closeCreateMenu, close: requestClose };
}
