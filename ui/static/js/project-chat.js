import { renderChatAnswer } from "./chat-message-format.js";
import { mergeRuntimeStatus, renderRuntimeStatus, taskRuntimeStatus } from "./runtime-status.js";

const CHAT_DRAFT_PREFIX = "ai-task-runner.chat-draft.v1:";

function requestId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return "chat-" + Date.now() + "-" + Math.random().toString(16).slice(2);
}

export function createProjectChatController({ api, inputDialog, confirmDialog, showToast, showError, autosizeTextarea, openTaskDraft, openTask, openTaskCreateMenu, onPreferencesChanged }) {
  let project = null;
  let sessions = [];
  let activeSessionId = "";
  let composerRevision = 0;
  let historyOffset = null;
  const drawerActions = new Set();
  let eventCursor = 0;
  let lastChatSync = 0;
  let preferences = {};
  let agentCapabilities = [];
  let runnerCapabilities = [];
  let capabilitiesError = "";
  let runnerCapabilitiesError = "";
  let suggestionIndex = 0;
  const taskDraftsBySession = new Map();
  const taskOperations = new Map();
  const activeTaskDraftRequests = new Map();
  let lastTasksSummary = [];
  let renderedMessageScope = "";
  let queueItems = [];
  let queueBusy = false;
  let activeActivity = null;
  let queueRevision = 0;
  const activityExpansion = new Map();
  let turnCancelPending = false;
  let queuePollTimer = 0;
  let runningQueuePoll = null;
  let settingsCatalog = { agents: [], models: [], modes: [], reasoning: [], workflows: [], features: {}, default_agent: "" };
  let settingsLoading = false;
  let queueExpanded = false;
  let editingQueueId = "";
  let editingQueueValue = "";
  let editingQueueError = "";
  let messageRows = [];
  let activeAsk = null;
  const askDrafts = new Map();
  let askVersion = 0;
  const submittingAsks = new Set();
  let preferenceAction = Promise.resolve();

  const byId = (id) => document.getElementById(id);
  const tr = (key, fallback) => window.I18n?.t?.(key, fallback) ?? fallback;
  const trf = (key, values, fallback) => window.I18n?.format?.(key, values, fallback) ?? fallback;

  function projectPath() {
    return String(project?.path || "");
  }

  function composerDraftKey(sessionId = activeSessionId) {
    const projectId = String(project?.project_id || projectPath());
    return projectId && sessionId ? CHAT_DRAFT_PREFIX + JSON.stringify([projectId, sessionId]) : "";
  }

  function saveComposerDraft(key, value) {
    if (!key) return;
    try {
      if (value) localStorage.setItem(key, value);
      else localStorage.removeItem(key);
    } catch (_) {
      // Keep the composer usable when browser storage is unavailable.
    }
  }

  function readComposerDraft(key) {
    try {
      return key ? localStorage.getItem(key) || "" : "";
    } catch (_) {
      return "";
    }
  }

  function setComposerValue(value) {
    const input = byId("projectChatInput");
    if (!input) return;
    input.value = value;
    input.dispatchEvent(new Event("input"));
  }

  function setComposerExpanded(expanded) {
    const dialog = byId("projectChatExpandedEditor");
    const input = byId("projectChatInput");
    if (!dialog || !input || dialog.open === expanded || (expanded && input.disabled)) return;

    const { selectionStart, selectionEnd, selectionDirection, scrollTop } = input;
    if (expanded) {
      panelHideSuggestions();
      input.style.removeProperty("height");
      byId("projectChatExpandedInputSlot").append(input);
      dialog.showModal();
    } else {
      dialog.close();
      byId("projectChatInputSlot").prepend(input);
      autosizeTextarea?.(input, { minHeight: 44, maxHeight: 180 });
    }
    input.focus({ preventScroll: true });
    input.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
    input.scrollTop = scrollTop;
    if (!expanded) renderSuggestions();
  }

  function activateChatSession(sessionId) {
    if (sessionId === activeSessionId) return;
    setComposerExpanded(false);
    activeSessionId = sessionId;
    queueRevision += 1;
    queueBusy = false;
    activeActivity = null;
    renderedMessageScope = "";
    queueExpanded = false;
    messageRows = [];
    setComposerValue(readComposerDraft(composerDraftKey()));
    renderTurnState();
  }

  async function refreshAgentCapabilities({ refresh = false } = {}) {
    const path = projectPath();
    const agent = String(preferences.backend || preferences.agent || "");
    if (!path) {
      agentCapabilities = [];
      capabilitiesError = "";
      renderSuggestions();
      return;
    }
    capabilitiesError = "";
    try {
      const query = new URLSearchParams({ project: path });
      if (agent) query.set("agent", agent);
      if (refresh) query.set("refresh", "1");
      const data = await api("/api/chat/capabilities?" + query.toString(), { timeoutMs: 35000 });
      if (projectPath() !== path) return;
      agentCapabilities = Array.isArray(data.capabilities) ? data.capabilities : [];
    } catch (error) {
      if (projectPath() !== path) return;
      agentCapabilities = [];
      capabilitiesError = String(error?.message || "Capability discovery failed");
    }
    suggestionIndex = 0;
    renderSuggestions();
  }

  async function refreshRunnerCapabilities() {
    const path = projectPath();
    if (!path) {
      runnerCapabilities = [];
      runnerCapabilitiesError = "";
      renderSuggestions();
      return;
    }
    runnerCapabilitiesError = "";
    try {
      const data = await api(
        "/api/chat/system-capabilities?project=" + encodeURIComponent(path),
        { timeoutMs: 15000 },
      );
      if (projectPath() !== path) return;
      runnerCapabilities = Array.isArray(data.capabilities) ? data.capabilities : [];
    } catch (error) {
      if (projectPath() !== path) return;
      runnerCapabilities = [];
      runnerCapabilitiesError = String(error?.message || "Runner capability discovery failed");
    }
    suggestionIndex = 0;
    renderStartActions();
    renderSuggestions();
  }

  function preferenceValue(key, fallback = "") {
    if (key === "agent") return String(preferences.backend || preferences.agent || fallback);
    return String(preferences[key] ?? fallback);
  }

  function normalizePreferences(data = {}) {
    return {
      ...preferences,
      ...data,
      backend: String(data.agent ?? data.backend ?? preferences.backend ?? preferences.agent ?? ""),
      agent: String(data.agent ?? data.backend ?? preferences.agent ?? preferences.backend ?? ""),
      model: String(data.model ?? preferences.model ?? ""),
      mode: String(data.mode ?? preferences.mode ?? "auto"),
      reasoning: String(data.reasoning ?? preferences.reasoning ?? ""),
      workflow: String(data.workflow ?? preferences.workflow ?? ""),
    };
  }

  async function refreshSettingsCatalog({ refresh = false, agent = "", model = "" } = {}) {
    const path = projectPath();
    if (!path) {
      settingsCatalog = { agents: [], models: [], modes: [], reasoning: [], workflows: [], features: {}, default_agent: "" };
      renderSettingsControls();
      return;
    }
    const expected = path;
    const query = new URLSearchParams({ project: path });
    const selectedAgent = String(agent || preferenceValue("agent"));
    const selectedModel = String(model || preferenceValue("model"));
    if (selectedAgent) query.set("agent", selectedAgent);
    if (selectedModel) query.set("model", selectedModel);
    if (refresh) query.set("refresh", "1");
    settingsLoading = true;
    renderSettingsControls();
    try {
      const data = await api("/api/chat/settings-catalog?" + query.toString(), { timeoutMs: 30000 });
      if (projectPath() !== expected) return;
      settingsCatalog = {
        agents: Array.isArray(data.agents) ? data.agents : [],
        models: Array.isArray(data.models) ? data.models : [],
        modes: Array.isArray(data.modes) ? data.modes : [],
        reasoning: Array.isArray(data.reasoning) ? data.reasoning : [],
        workflows: Array.isArray(data.workflows) ? data.workflows : [],
        features: data.features && typeof data.features === "object" ? data.features : {},
        default_agent: String(data.default_agent || ""),
      };
    } catch (error) {
      if (projectPath() !== expected) return;
      showError?.(error.message, "Project Chat settings unavailable");
      settingsCatalog = { ...settingsCatalog, models: [], modes: [], reasoning: [] };
    } finally {
      if (projectPath() === expected) {
        settingsLoading = false;
        renderSettingsControls();
      }
    }
  }

  function addOption(select, value, label, { disabled = false } = {}) {
    const option = document.createElement("option");
    option.value = String(value ?? "");
    option.textContent = String(label ?? value ?? "");
    option.disabled = !!disabled;
    select.appendChild(option);
    return option;
  }

  function fillSelect(select, rows, saved, emptyLabel, mapper = (row) => [row, row], { includeEmpty = true, preserveSaved = false, unavailableLabel = saved + " · unavailable" } = {}) {
    if (!select) return;
    select.innerHTML = "";
    if (includeEmpty) addOption(select, "", emptyLabel);
    for (const row of rows) {
      const [value, label, disabled] = mapper(row);
      addOption(select, value, label, { disabled });
    }
    let values = [...select.options].map((option) => option.value);
    if (saved && !values.includes(saved)) {
      addOption(
        select,
        saved,
        preserveSaved ? String(saved).toUpperCase() : unavailableLabel,
        { disabled: !preserveSaved },
      );
      values = [...select.options].map((option) => option.value);
    }
    select.value = values.includes(saved) ? saved : (includeEmpty ? "" : (values[0] || ""));
    select.disabled = settingsLoading || !project;
  }

  function modeRows() {
    return settingsCatalog.modes.filter((row) => row && row.supported !== false);
  }

  function renderSettingsControls() {
    const agent = byId("projectChatAgentSelect");
    const model = byId("projectChatModelSelect");
    const quick = byId("projectChatModeQuick");
    const mode = byId("projectChatModeSelect");
    const reasoning = byId("projectChatReasoningSelect");
    const workflow = byId("projectChatWorkflowSelect");
    const askEnabled = byId("projectChatAskEnabled");
    if (askEnabled) {
      askEnabled.checked = preferences.chat_ask_enabled !== false;
      askEnabled.disabled = !project;
    }
    const savedAgent = preferenceValue("agent");
    const savedModel = preferenceValue("model");
    const savedMode = preferenceValue("mode", "auto");
    const savedReasoning = preferenceValue("reasoning");
    const savedWorkflow = preferenceValue("workflow");

    fillSelect(
      agent,
      settingsCatalog.agents,
      savedAgent,
      settingsCatalog.default_agent ? "Default · " + settingsCatalog.default_agent : "Runner default",
    );
    fillSelect(model, settingsCatalog.models, savedModel, "Agent default");
    for (const select of [quick, mode]) {
      fillSelect(
        select,
        modeRows(),
        savedMode,
        "",
        (row) => [row.id, String(row.id || "").toUpperCase(), false],
        { includeEmpty: false, preserveSaved: true },
      );
    }
    const sources = preferences.sources || {};
    const labels = {
      global: tr("settings.source_global", "Inherited from global"),
      project: tr("settings.source_project", "Project override"),
      agent: tr("settings.source_agent", "Agent default"),
    };
    document.querySelectorAll("#projectChatSettingsPopover [data-preference-source]").forEach((node) => {
      const source = sources[node.dataset.preferenceSource] || "global";
      node.dataset.source = source;
      node.textContent = labels[source] || labels.global;
    });
    const inherit = byId("projectChatInheritDefaults");
    if (inherit) inherit.disabled = !project || !Object.values(sources).includes("project");
    fillSelect(
      reasoning,
      settingsCatalog.reasoning,
      settingsCatalog.reasoning.some((row) => row.id === savedReasoning) ? savedReasoning : "",
      "Model default",
      (row) => [row.id, row.label || row.id, false],
    );
    if (reasoning && !settingsCatalog.reasoning.length) reasoning.disabled = true;
    fillSelect(
      workflow,
      settingsCatalog.workflows,
      savedWorkflow,
      "Project default",
      (row) => [row.path, row.name + (row.scope ? " · " + row.scope : ""), false],
      { unavailableLabel: (savedWorkflow.split(/[\\/]/).at(-1) || savedWorkflow) + " · " + tr("chat.capability_unavailable", "Unavailable") },
    );
    if (workflow) workflow.title = savedWorkflow;
    const selectedMode = modeRows().find((row) => row.id === savedMode);
    if (quick) {
      quick.title = selectedMode
        ? selectedMode.description + (selectedMode.unsafe ? " · Automatically approves tools." : "")
        : "Permission / approval mode";
      const wrapper = quick.closest(".project-chat-mode-quick");
      if (wrapper) wrapper.title = quick.title;
    }
    const askCapability = byId("projectChatAskCapability");
    const askDescription = byId("projectChatAskDescription");
    const askSupported = settingsCatalog.features?.ask === true;
    if (askCapability) {
      askCapability.textContent = settingsLoading
        ? tr("chat.capability_checking", "Checking…")
        : (askSupported ? tr("chat.capability_native", "Native") : tr("chat.capability_unavailable", "Unavailable"));
    }
    if (askDescription) {
      askDescription.textContent = settingsCatalog.features?.detail || tr("chat.ask_help", "Native Agent clarification transport");
      askDescription.title = askDescription.textContent;
    }
    const settingsButton = byId("projectChatSettingsButton");
    if (settingsButton) settingsButton.disabled = settingsLoading || !project;
    const summary = byId("projectChatAgentModel");
    if (summary) {
      const agentName = savedAgent ? agent?.selectedOptions[0]?.textContent : settingsCatalog.default_agent;
      const modelName = model?.selectedOptions[0]?.textContent;
      const selection = settingsLoading
        ? [savedAgent, savedModel]
        : [agentName, modelName];
      summary.textContent = project
        ? selection.filter(Boolean).join(" · ") || tr("chat.settings_title", "Run settings")
        : "";
      summary.title = summary.textContent;
    }
  }

  function positionSettingsPopover() {
    const panel = byId("projectChatSettingsPopover");
    const button = byId("projectChatSettingsButton");
    if (!panel || !button || panel.hidden) return;
    const rect = button.getBoundingClientRect();
    const pad = 12;
    const gap = 7;
    const width = panel.getBoundingClientRect().width || 430;
    const height = panel.getBoundingClientRect().height || 420;
    const side = Math.max(0, Math.min(pad, (window.innerWidth - width) / 2));
    const left = Math.max(side, Math.min(window.innerWidth - width - side, rect.right - width));
    let top = rect.bottom + gap;
    if (top + height > window.innerHeight - pad) top = Math.max(pad, rect.top - height - gap);
    panel.style.left = Math.round(left) + "px";
    panel.style.top = Math.round(top) + "px";
  }

  function closeSettingsPopover() {
    const panel = byId("projectChatSettingsPopover");
    const button = byId("projectChatSettingsButton");
    if (panel) panel.hidden = true;
    if (button) button.setAttribute("aria-expanded", "false");
  }

  function toggleSettingsPopover(event) {
    event?.stopPropagation();
    const panel = byId("projectChatSettingsPopover");
    const button = byId("projectChatSettingsButton");
    if (!panel || !button || !project) return;
    const opening = panel.hidden;
    if (!opening) return closeSettingsPopover();
    panelHideSuggestions();
    panel.hidden = false;
    button.setAttribute("aria-expanded", "true");
    renderSettingsControls();
    requestAnimationFrame(positionSettingsPopover);
  }

  function queuePreferenceAction(action) {
    const path = projectPath();
    const run = async () => {
      if (path && projectPath() === path) await action();
    };
    preferenceAction = preferenceAction.then(run, run);
    return preferenceAction;
  }

  async function savePreferencePatch(patch, { refreshCatalog = false, refreshCapabilities = false } = {}) {
    const path = projectPath();
    if (!path) return;
    try {
      const data = await api("/api/project/preferences", {
        method: "POST",
        body: JSON.stringify({ project: path, ...patch }),
      });
      if (projectPath() !== path) return;
      preferences = normalizePreferences(data);
      onPreferencesChanged?.(data);
      renderPreferences();
      if (refreshCatalog) await refreshSettingsCatalog({ refresh: true });
      else renderSettingsControls();
      if (refreshCapabilities) await refreshAgentCapabilities({ refresh: true });
    } catch (error) {
      showError?.(error.message, "Project preference update failed");
      await refreshSettingsCatalog({ refresh: true }).catch(() => {});
    }
  }

  async function changeAgent(value) {
    const path = projectPath();
    const nextAgent = String(value || "");
    const catalogQueryAgent = nextAgent || settingsCatalog.default_agent;
    const currentMode = preferenceValue("mode", "auto");
    const patch = { agent: nextAgent, model: "", reasoning: "" };
    try {
      const query = new URLSearchParams({ project: path, agent: catalogQueryAgent, refresh: "1" });
      const data = await api("/api/chat/settings-catalog?" + query.toString(), { timeoutMs: 30000 });
      const modes = Array.isArray(data.modes) ? data.modes.filter((row) => row.supported !== false) : [];
      if (modes.some((row) => row.id === "read") && !modes.some((row) => row.id === currentMode)) {
        patch.mode = "read";
      }
    } catch (_) {}
    if (projectPath() === path) await savePreferencePatch(patch, { refreshCatalog: true, refreshCapabilities: true });
  }

  async function changeModel(value) {
    const path = projectPath();
    const selectedModel = String(value || "");
    const agent = preferenceValue("agent") || settingsCatalog.default_agent;
    let nextReasoning = "";
    try {
      const query = new URLSearchParams({ project: path, agent, model: selectedModel, refresh: "1" });
      const data = await api("/api/chat/settings-catalog?" + query.toString(), { timeoutMs: 30000 });
      const options = Array.isArray(data.reasoning) ? data.reasoning : [];
      const current = preferenceValue("reasoning");
      nextReasoning = options.some((row) => row.id === current)
        ? current
        : String(options.find((row) => row.default)?.id || "");
    } catch (_) {}
    if (projectPath() !== path) return;
    await savePreferencePatch(
      { model: selectedModel, reasoning: nextReasoning },
      { refreshCatalog: true, refreshCapabilities: true },
    );
  }

  function suggestionQuery() {
    const value = String(byId("projectChatInput")?.value || "");
    if (!value || /\s/.test(value)) return null;
    const prefix = value[0];
    if (prefix !== "/" && prefix !== "@") return null;
    return { prefix, query: value.slice(1).toLowerCase() };
  }

  function visibleSuggestions() {
    const context = suggestionQuery();
    if (context === null) return [];
    const source = context.prefix === "@" ? runnerCapabilities : agentCapabilities;
    return source.filter((item) => {
      const haystack = [item.token, item.name, item.description, item.source, item.kind]
        .map((value) => String(value || "").toLowerCase()).join(" ");
      return haystack.includes(context.query);
    });
  }

  function renderSuggestions() {
    const panel = byId("projectChatSuggest");
    const list = byId("projectChatSuggestList");
    const retry = byId("projectChatSuggestRetry");
    if (!panel || !list) return;
    const context = suggestionQuery();
    if (context === null || byId("projectChatExpandedEditor")?.open) {
      panel.hidden = true;
      return;
    }
    const isRunner = context.prefix === "@";
    const title = byId("projectChatSuggestTitle");
    const hint = title?.parentElement?.querySelector("small");
    if (title) title.textContent = isRunner ? tr("chat.runner_suggestions", "Runner Commands / Prompts") : tr("chat.agent_suggestions", "Agent Skills / Commands");
    if (hint) hint.textContent = isRunner ? tr("chat.runner_hint", "@ = AI Task Runner") : tr("chat.agent_hint", "/ = selected Agent");
    const error = isRunner ? runnerCapabilitiesError : capabilitiesError;
    panel.hidden = false;
    if (retry) {
      retry.hidden = !error || isRunner;
      retry.textContent = tr("chat.retry", "Retry");
    }
    list.innerHTML = "";
    if (error) {
      const empty = document.createElement("div");
      empty.className = "project-chat-suggest-empty";
      empty.textContent = error;
      list.appendChild(empty);
      return;
    }
    const values = visibleSuggestions();
    if (!values.length) {
      const empty = document.createElement("div");
      empty.className = "project-chat-suggest-empty";
      empty.textContent = suggestionQuery()?.prefix === "@"
        ? tr("chat.no_runner_suggestions", "No Runner Command / Prompt matches.")
        : tr("chat.no_agent_suggestions", "No Agent Skill / Command matches.");
      list.appendChild(empty);
      return;
    }
    suggestionIndex = Math.max(0, Math.min(suggestionIndex, values.length - 1));
    values.forEach((item, index) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "project-chat-suggest-item";
      button.disabled = !item.enabled || !item.user_invocable;
      button.classList.toggle("active", index === suggestionIndex);
      const copy = document.createElement("span");
      copy.className = "project-chat-suggest-copy";
      const token = document.createElement("span");
      token.className = "project-chat-suggest-token";
      token.textContent = item.token;
      const description = document.createElement("span");
      description.className = "project-chat-suggest-description";
      description.textContent = item.description || (
        item.kind === "skill" ? "Agent Skill"
          : item.kind === "runner_command" ? "Runner command"
          : item.kind === "prompt" ? "Prompt asset"
          : "Agent command"
      );
      copy.append(token, description);
      const meta = document.createElement("span");
      meta.className = "project-chat-suggest-meta";
      meta.textContent = [item.kind, item.source, item.enabled ? item.permission || "available" : item.availability || "disabled"]
        .filter(Boolean).join(" · ");
      button.append(copy, meta);
      button.onmouseenter = () => {
        suggestionIndex = index;
        list.querySelector(".project-chat-suggest-item.active")?.classList.remove("active");
        button.classList.add("active");
      };
      button.onmousedown = (event) => event.preventDefault();
      button.onclick = () => acceptSuggestion(item);
      list.appendChild(button);
    });
    list.querySelector(".project-chat-suggest-item.active")?.scrollIntoView({ block: "nearest" });
  }

  function acceptSuggestion(item) {
    if (!item?.enabled || !item?.user_invocable) return;
    const input = byId("projectChatInput");
    if (!input) return;
    setComposerValue(String(item.token || "") + " ");
    panelHideSuggestions();
    input.focus();
  }

  function panelHideSuggestions() {
    const panel = byId("projectChatSuggest");
    if (panel) panel.hidden = true;
  }

  function clearQueuePoll() {
    if (queuePollTimer) {
      clearTimeout(queuePollTimer);
      queuePollTimer = 0;
    }
  }

  async function refreshChatEvents() {
    const path = projectPath();
    const session = activeSessionId;
    if (!path || !session) {
      eventCursor = 0;
      return { events: [], reset_required: false };
    }
    const expectedProject = path;
    const expectedSession = session;
    const data = await api(
      "/api/chat/events?project=" + encodeURIComponent(path) +
      "&session_id=" + encodeURIComponent(session) +
      "&after=" + encodeURIComponent(String(eventCursor)),
      { timeoutMs: 15000 }
    );
    if (projectPath() !== expectedProject || activeSessionId !== expectedSession) {
      return { events: [], reset_required: false };
    }
    const rows = Array.isArray(data.events) ? data.events : [];
    eventCursor = Number(data.cursor || 0);
    const types = new Set(rows.map((item) => String(item?.type || "")));
    if (data.reset_required || types.has("message_completed") || types.has("message_delta")) {
      await refreshMessages();
    }
    if (types.has("capabilities_updated")) {
      await Promise.all([
        refreshSettingsCatalog(),
        refreshAgentCapabilities({ refresh: true }),
        refreshRunnerCapabilities(),
      ]);
    }
    return data;
  }

  function scheduleQueuePoll() {
    clearQueuePoll();
    if ((!queueBusy && !activeAsk) || !project || !activeSessionId) return;
    const expectedProject = projectPath();
    const expectedSession = activeSessionId;
    if (runningQueuePoll?.project === expectedProject && runningQueuePoll.session === expectedSession) return;
    queuePollTimer = setTimeout(async () => {
      queuePollTimer = 0;
      if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
      const poll = { project: expectedProject, session: expectedSession };
      runningQueuePoll = poll;
      try {
        const wasBusy = queueBusy;
        await refreshQueue().catch(() => {});
        if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
        const now = performance.now();
        if (now - lastChatSync >= 900 || (wasBusy && !queueBusy)) {
          lastChatSync = now;
          const [events] = await Promise.allSettled([refreshChatEvents(), refreshAsk()]);
          if (!queueBusy && events.status === "rejected" && projectPath() === expectedProject && activeSessionId === expectedSession) {
            await refreshMessages().catch(() => {});
          }
        }
      } finally {
        if (runningQueuePoll === poll) runningQueuePoll = null;
        if (projectPath() === expectedProject && activeSessionId === expectedSession) scheduleQueuePoll();
      }
    }, activeAsk ? 900 : 350);
  }

  function renderStartActions() {
    const input = byId("projectChatInput");
    const ask = byId("projectChatStartAsk");
    const skills = byId("projectChatStartSkills");
    const startTask = byId("projectChatStartTask");
    const disabled = !project || input?.disabled;
    if (ask) ask.disabled = disabled;
    if (skills) skills.disabled = disabled || (!!input?.value.trim() && !suggestionQuery());
    if (startTask) startTask.disabled = disabled;
  }

  function renderQueueControls() {
    const toggle = byId("projectChatQueueToggle");
    const list = byId("projectChatQueue");
    const pending = queueItems.length > 0;
    if (!pending) queueExpanded = false;
    toggle.hidden = !pending;
    toggle.setAttribute("aria-expanded", String(queueExpanded));
    list.hidden = !pending || !queueExpanded;
  }

  function renderComposerAction() {
    const input = byId("projectChatInput");
    const hasText = !!input?.value.trim();
    const owner = composerDraftKey();
    const taskOp = taskOperations.get(owner);
    const stoppingDraft = taskOp === "generating" && activeTaskDraftRequests.has(owner);
    const stopping = stoppingDraft || (!taskOp && queueBusy && !hasText);
    const cancelPending = stoppingDraft
      ? !!activeTaskDraftRequests.get(owner)?.cancelPending
      : turnCancelPending;
    const label = stopping ? tr("actions.stop", "Stop")
      : queueBusy ? tr("chat.queue", "Queue") : tr("chat.send", "Send");
    for (const button of [byId("projectChatSendButton"), byId("projectChatExpandedSend")]) {
      if (!button) continue;
      button.disabled = !project || !activeSessionId || (!!taskOp && !stoppingDraft) || (stopping && cancelPending);
      button.setAttribute("aria-busy", String(stopping && cancelPending));
      button.classList.toggle("danger", stopping);
      button.classList.toggle("primary", !stopping);
      button.textContent = label;
      button.title = stopping ? label
        : queueBusy ? tr("chat.queue_hint", "Queue for next turn (Ctrl+Q)") : tr("chat.send_hint", "Send message");
    }
  }

  function syncAskSubmitButtons() {
    const blocked = queueBusy || submittingAsks.has(composerDraftKey());
    byId("projectChatMessages")?.querySelectorAll("[data-ask-submit]").forEach((button) => {
      button.disabled = blocked || button.dataset.ready !== "true";
    });
  }

  function renderTurnState() {
    syncAskSubmitButtons();
    const input = byId("projectChatInput");
    if (!queueBusy) turnCancelPending = false;
    byId("projectChatJumpToAsk").hidden = activeAsk?.status !== "waiting";
    renderQueueControls();
    renderChatActivity();
    renderComposerAction();
    if (input) input.disabled = !project || !activeSessionId || taskOperations.has(composerDraftKey());
    const expand = byId("projectChatExpandInput");
    if (expand) expand.disabled = !project || !activeSessionId || taskOperations.has(composerDraftKey());
    renderStartActions();
    scheduleQueuePoll();
  }

  function activityRows(details) {
    return {
      plan: Array.isArray(details?.plan) ? details.plan : [],
      tools: Array.isArray(details?.tools) ? details.tools : [],
    };
  }

  function askActivity(details, { published = false, answered = false } = {}) {
    if (!Array.isArray(details?.tools) || (!published && !answered)) return details;
    return {
      ...details,
      tools: details.tools.map((tool) => {
        if (tool.name !== "ask_user_question" && tool.name !== "question") return tool;
        if (published && (tool.status === "pending" || tool.status === "in_progress")) {
          return { ...tool, status: "completed" };
        }
        if (answered && tool.status === "failed") {
          return { name: tool.name, status: "skipped" };
        }
        return tool;
      }),
    };
  }

  function renderActivityPanel(panel, details, status = "") {
    const { plan, tools } = activityRows(details);
    const summary = panel.querySelector("summary");
    const label = tr("chat.activity", "Analysis & tools");
    const count = tools.length === 1
      ? tr("chat.activity_one_tool", "1 tool")
      : tools.length ? trf("chat.activity_tool_count", { count: tools.length }, "{count} tools") : "";
    const caption = [label, status || count].filter(Boolean).join(" · ");
    if (summary.textContent !== caption) summary.textContent = caption;
    const content = panel.querySelector(".project-chat-activity-content");
    const sections = [
      ["plan", tr("chat.activity_plan", "Analysis summary"), plan.map((row) => [row.text, row.status, []]),
        tr("chat.activity_no_summary", "The Agent has not shared a public summary.")],
      ["tools", tr("chat.activity_tools", "Tool results"), tools.map((row) => {
        const outcome = [];
        if (Number.isInteger(row.exit_code)) {
          outcome.push(trf("chat.activity_exit", { code: row.exit_code }, "Exit code {code}"));
        }
        if (row.files_changed > 0) {
          outcome.push(trf("chat.activity_files", { count: row.files_changed }, "{count} files changed"));
        }
        return [row.name, row.status, outcome];
      }), tr("chat.activity_no_tools", "No tool activity reported.")],
    ];
    const statusLabels = {
      pending: tr("chat.activity_pending", "Pending"),
      in_progress: tr("chat.activity_running", "Running"),
      completed: tr("chat.activity_completed", "Completed"),
      failed: tr("chat.activity_failed", "Failed"),
      skipped: tr("chat.activity_skipped", "Skipped"),
    };
    const snapshot = JSON.stringify([sections, statusLabels]);
    if (panel.dataset.snapshot === snapshot) return;
    panel.dataset.snapshot = snapshot;
    content.replaceChildren();
    for (const [kind, title, rows, emptyText] of sections) {
      const heading = document.createElement("strong");
      heading.textContent = title;
      content.append(heading);
      if (!rows.length) {
        const note = document.createElement("p");
        note.className = "project-chat-activity-empty";
        note.textContent = emptyText;
        content.append(note);
        continue;
      }
      const list = document.createElement("ul");
      for (const [name, status, outcome] of rows) {
        const item = document.createElement("li");
        item.dataset.status = status;
        const nameNode = document.createElement(kind === "tools" ? "code" : "span");
        nameNode.textContent = name;
        const result = document.createElement("small");
        result.className = "project-chat-activity-outcome";
        result.textContent = [statusLabels[status], ...outcome].filter(Boolean).join(" · ");
        item.append(nameNode, result);
        list.append(item);
      }
      content.append(list);
    }
  }

  function trackActivityExpansion(panel, turn) {
    panel.querySelector("summary").onclick = () => {
      if (turn) activityExpansion.set(turn, !panel.open);
    };
  }

  function addCompletedActivity(message, item) {
    if (message.role !== "assistant" || (!message.turn_id && !message.activity)) return;
    const panel = document.createElement("details");
    panel.className = "project-chat-activity";
    panel.append(document.createElement("summary"));
    const content = document.createElement("div");
    content.className = "project-chat-activity-content";
    panel.append(content);
    const turn = message.turn_id || message.message_id;
    const { plan, tools } = activityRows(message.activity);
    const hasDetails = plan.length > 0 || tools.length > 0;
    panel.open = activityExpansion.get(turn) ?? hasDetails;
    trackActivityExpansion(panel, turn);
    renderActivityPanel(panel, message.activity, hasDetails ? "" : tr("chat.activity_none", "No activity reported"));
    item.append(panel);
  }

  function renderChatActivity() {
    const activity = activeActivity?.project === projectPath()
      && activeActivity.session === activeSessionId ? activeActivity : null;
    const turn = activity?.turn || "";
    const history = byId("projectChatMessages");
    const promptVisible = turn
      ? messageRows.some((row) => row.role === "user" && row.turn_id === turn)
      : !!history.querySelector(".project-chat-pending.user");
    const replySaved = turn && messageRows.some((row) => row.role === "assistant" && row.turn_id === turn);
    const live = queueBusy && promptVisible && !replySaved;
    const height = history.scrollHeight;
    const follow = height - history.scrollTop - history.clientHeight < 96;
    const panel = byId("projectChatLiveActivity");
    const visibilityChanged = panel.hidden !== !live;
    if (visibilityChanged || panel.dataset.turn !== turn) {
      if (turn && live && !panel.hidden && !panel.dataset.turn && !panel.open) {
        activityExpansion.set(turn, false);
      }
      panel.dataset.turn = turn;
      panel.open = live && (activityExpansion.get(turn) ?? true);
      trackActivityExpansion(panel, turn);
    }
    panel.hidden = !live;
    panel.classList.toggle("project-chat-working", live);
    if (live) {
      const status = activity?.phase === "thinking" ? tr("chat.turn_thinking", "Agent is analyzing the question")
        : activity?.tool ? trf("chat.turn_using_tool", { tool: activity.tool }, "Agent is using {tool}")
        : activity?.text ? tr("chat.turn_responding", "Writing a reply")
        : tr("chat.turn_working", "Agent is working");
      const answered = !!turn && messageRows.some((row) => row.turn_id === turn && row.ask_reply);
      renderActivityPanel(panel, askActivity(activity?.details, { answered }), status);
    }
    const liveReply = byId("projectChatLiveReply");
    const liveReplyText = byId("projectChatLiveReplyText");
    if (liveReply && liveReplyText) {
      const preview = live ? activity?.text || "" : "";
      const source = preview.trimStart();
      // The reserved question envelope is rendered as a form when the turn returns.
      const isAsk = /^\x60{3}chat_ask\b/i.test(source) || /^(?:\x60{3}json[^\S\n]*\n\s*)?\{\s*"type"\s*:\s*"chat_ask"/i.test(source);
      const text = isAsk ? "" : preview;
      liveReply.hidden = !text;
      if (liveReplyText.dataset.source !== text) {
        liveReplyText.dataset.source = text;
        renderChatAnswer(liveReplyText, text, { streaming: !!text });
      }
    }
    if (live && follow && history.scrollHeight !== height) {
      const motion = document.documentElement.dataset.motion;
      const reduced = motion === "reduced" || (motion !== "full" && matchMedia("(prefers-reduced-motion: reduce)").matches);
      history.scrollTo({ top: history.scrollHeight, behavior: reduced ? "instant" : "smooth" });
    }
  }

  function renderQueue() {
    const list = byId("projectChatQueueList");
    const count = byId("projectChatQueueCount");
    if (!list || !count) return;
    count.textContent = String(queueItems.length);
    renderQueueControls();
    list.innerHTML = "";
    for (const item of queueItems) {
      const row = document.createElement("div");
      row.className = "project-chat-queue-item";
      if (item.queue_item_id === editingQueueId) {
        row.classList.add("editing");
        const editor = document.createElement("div");
        editor.className = "project-chat-queue-editor";
        const input = document.createElement("textarea");
        input.rows = 2;
        input.value = editingQueueValue;
        input.setAttribute("aria-label", tr("chat.queued_message", "Queued message"));
        input.oninput = () => {
          editingQueueValue = input.value;
          if (editingQueueError && input.value.trim()) {
            editingQueueError = "";
            renderQueue();
            requestAnimationFrame(() => {
              const next = byId("projectChatQueueList")?.querySelector(".project-chat-queue-item.editing textarea");
              if (next) { next.focus(); next.selectionStart = next.selectionEnd = next.value.length; }
            });
          }
        };
        input.onkeydown = (event) => {
          if (event.key === "Escape") {
            event.preventDefault();
            cancelQueueEdit();
          } else if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
            event.preventDefault();
            void saveQueueEdit(item);
          }
        };
        editor.appendChild(input);
        if (editingQueueError) {
          const error = document.createElement("div");
          error.className = "project-chat-queue-error";
          error.textContent = editingQueueError;
          editor.appendChild(error);
        }
        const actions = document.createElement("span");
        actions.className = "project-chat-queue-actions";
        const save = document.createElement("button");
        save.type = "button";
        save.textContent = tr("chat.queue_save", "Save");
        save.onclick = () => void saveQueueEdit(item);
        const cancel = document.createElement("button");
        cancel.type = "button";
        cancel.textContent = tr("chat.queue_cancel", "Cancel");
        cancel.onclick = cancelQueueEdit;
        actions.append(save, cancel);
        row.append(editor, actions);
        requestAnimationFrame(() => input.focus());
      } else {
        const copy = document.createElement("div");
        copy.className = "project-chat-queue-copy";
        copy.textContent = String(item.content || "");
        copy.title = String(item.content || "");
        const actions = document.createElement("span");
        actions.className = "project-chat-queue-actions";
        const edit = document.createElement("button");
        edit.type = "button";
        edit.textContent = tr("chat.queue_edit", "Edit");
        edit.onclick = () => beginQueueEdit(item);
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = tr("chat.queue_delete", "Delete");
        remove.onclick = () => void deleteQueueItem(item);
        actions.append(edit, remove);
        row.append(copy, actions);
      }
      list.appendChild(row);
    }
  }

  function beginQueueEdit(item) {
    editingQueueId = String(item.queue_item_id || "");
    editingQueueValue = String(item.content || "");
    editingQueueError = "";
    renderQueue();
  }

  function cancelQueueEdit() {
    editingQueueId = "";
    editingQueueValue = "";
    editingQueueError = "";
    renderQueue();
  }

  async function saveQueueEdit(item) {
    const next = String(editingQueueValue || "").trim();
    if (!next) {
      editingQueueError = tr("chat.queue_empty", "Queued message cannot be empty.");
      renderQueue();
      return;
    }
    if (next === String(item.content || "").trim()) {
      cancelQueueEdit();
      return;
    }
    try {
      const data = await api("/api/chat/queue/update", {
        method: "POST",
        body: JSON.stringify({
          project: projectPath(),
          session_id: activeSessionId,
          queue_item_id: item.queue_item_id,
          message: next,
        }),
      });
      editingQueueId = "";
      editingQueueValue = "";
      editingQueueError = "";
      applyQueueState(data);
      showToast?.("Queue updated");
    } catch (error) {
      editingQueueError = String(error?.message || "Queue update failed");
      renderQueue();
      showError?.(error.message, "Queue update failed");
    }
  }

  function applyQueueState(data = {}) {
    const next = Array.isArray(data.items) ? data.items : [];
    const queueChanged = JSON.stringify(next) !== JSON.stringify(queueItems);
    queueItems = next;
    if (editingQueueId && !queueItems.some((item) => item.queue_item_id === editingQueueId)) {
      editingQueueId = "";
      editingQueueValue = "";
      editingQueueError = "";
    }
    queueBusy = !!data.busy;
    const activity = data.activity;
    const turn = String(data.dispatching?.turn_id || "");
    const sameTurn = activeActivity?.project === projectPath() && activeActivity.session === activeSessionId
      && activeActivity.turn === turn;
    const hasUpdate = activity && (activity.text || activity.tool || activity.phase || activity.details);
    if (!queueBusy || !turn) activeActivity = null;
    else if (hasUpdate || !sameTurn) activeActivity = {
      project: projectPath(),
      session: activeSessionId,
      turn,
      text: String(activity?.text || ""),
      tool: String(activity?.tool || ""),
      phase: String(activity?.phase || ""),
      details: activity?.details,
    };
    if (queueChanged) renderQueue();
    renderTurnState();
  }

  async function refreshQueue() {
    const path = projectPath();
    if (!path || !activeSessionId) {
      queueItems = [];
      queueBusy = false;
      renderQueue();
      renderTurnState();
      return;
    }
    const expectedProject = path;
    const expectedSession = activeSessionId;
    const revision = queueRevision;
    const data = await api(
      "/api/chat/queue?project=" + encodeURIComponent(path) +
      "&session_id=" + encodeURIComponent(expectedSession),
      { timeoutMs: 15000 }
    );
    const current = () => projectPath() === expectedProject && activeSessionId === expectedSession && revision === queueRevision;
    if (!current()) return;
    const turn = data.dispatching?.turn_id;
    const promptMissing = data.busy && turn && !messageRows.some((row) => row.role === "user" && row.turn_id === turn);
    if (promptMissing || (queueBusy && !data.busy && activeActivity?.text)) {
      await refreshMessages().catch(() => {});
      if (!current()) return;
    }
    applyQueueState(data);
  }

  async function deleteQueueItem(item) {
    try {
      const data = await api("/api/chat/queue/delete", {
        method: "POST",
        body: JSON.stringify({
          project: projectPath(),
          session_id: activeSessionId,
          queue_item_id: item.queue_item_id,
        }),
      });
      applyQueueState(data);
      showToast?.("Queued message deleted");
    } catch (error) {
      showError?.(error.message, "Queue delete failed");
      await refreshQueue().catch(() => {});
    }
  }

  function renderPreferences(next = preferences) {
    preferences = next || {};
    renderSettingsControls();
  }

  function syncPreferences(next) {
    const changed = preferenceValue("agent") !== String(next.backend || "")
      || preferenceValue("model") !== String(next.model || "");
    renderPreferences(next);
    if (changed) void Promise.all([refreshSettingsCatalog(), refreshAgentCapabilities()]);
  }

  function activeSession() {
    return sessions.find((session) => session.session_id === activeSessionId) || null;
  }

  function renderSessions() {
    const select = byId("projectChatSessionSelect");
    if (select) {
      const trigger = select.querySelector(":scope > button");
      select.replaceChildren(...(trigger ? [trigger] : []));
      for (const session of sessions) {
        const option = document.createElement("option");
        option.value = session.session_id;
        option.textContent = session.title || "New Chat";
        option.title = option.textContent;
        select.appendChild(option);
      }
      if (activeSessionId) select.value = activeSessionId;
      select.title = select.selectedOptions[0]?.textContent || "";
      select.disabled = !project || sessions.length === 0;
    }
    const current = activeSession();
    const rename = byId("renameProjectChatButton");
    const remove = byId("deleteProjectChatButton");
    const actions = byId("projectChatSessionActions");
    if (actions) actions.hidden = !project || !current;
    if (rename) rename.disabled = !project || !current;
    if (remove) remove.disabled = !project || !current;
  }

  function activeDrafts() {
    return taskDraftsBySession.get(activeSessionId) || [];
  }

  function findTaskDraft(sessionId, draftId) {
    const rows = taskDraftsBySession.get(sessionId) || [];
    return rows.find((row) => row.draft_id === draftId) || null;
  }

  function updateTaskDraftModel(sessionId, draftId, nextDraft) {
    const rows = taskDraftsBySession.get(sessionId) || [];
    const index = rows.findIndex((row) => row.draft_id === draftId);
    if (index < 0) return false;
    const value = globalThis.structuredClone
      ? globalThis.structuredClone(nextDraft)
      : JSON.parse(JSON.stringify(nextDraft));
    const next = rows.slice();
    next[index] = { ...rows[index], draft: value };
    taskDraftsBySession.set(sessionId, next);
    return true;
  }

  function renderTaskDraftCard(entry, root, before = null) {
    const card = document.createElement("article");
    card.className = "message project-chat-message assistant project-chat-task-draft";
    card.dataset.draftId = entry.draft_id;
    card.dataset.sessionId = String(entry.session_id || activeSessionId || "");
    const draft = entry.draft || {};
    const head = document.createElement("div");
    head.className = "project-chat-task-draft-head";
    const title = document.createElement("div");
    title.innerHTML = "<small>" + tr("chat.task_draft", "TASK DRAFT") + "</small>";
    const strong = document.createElement("strong");
    strong.textContent = String(draft.title || "TaskDraft");
    title.appendChild(strong);
    const meta = document.createElement("span");
    meta.textContent = trf("chat.item_count", { count: Array.isArray(draft.items) ? draft.items.length : 0 }, (Array.isArray(draft.items) ? draft.items.length : 0) + " item(s)");
    head.append(title, meta);

    const items = document.createElement("div");
    items.className = "project-chat-task-draft-items";
    for (const [index, row] of (Array.isArray(draft.items) ? draft.items : []).entries()) {
      const item = document.createElement("div");
      item.className = "project-chat-task-draft-item";
      const label = document.createElement("strong");
      label.textContent = (index + 1) + ". " + String(row.title || "Task");
      const prompt = document.createElement("p");
      prompt.textContent = String(row.prompt || "");
      item.append(label, prompt);
      items.appendChild(item);
    }

    const actions = document.createElement("div");
    actions.className = "project-chat-task-draft-actions";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.textContent = tr("chat.queue_edit", "Edit");
    edit.setAttribute("aria-label", tr("chat.edit_draft", "Edit Draft"));
    edit.onclick = () => {
      const originProject = projectPath();
      const viewSession = activeSessionId;
      const current = findTaskDraft(viewSession, entry.draft_id);
      if (!current) return;
      const ownerSession = String(current.session_id || viewSession || "");
      if (!ownerSession) return;
      openTaskDraft?.({
        project: originProject,
        draft: current.draft,
        workflows: settingsCatalog.workflows,
        returnFocus: edit,
        onSave: async (nextDraft) => {
          const data = await api("/api/chat/task-draft/update", {
            method: "POST",
            body: JSON.stringify({
              project: originProject,
              session_id: ownerSession,
              draft_id: entry.draft_id,
              draft: nextDraft,
            }),
          });
          if (!updateTaskDraftModel(viewSession, entry.draft_id, data.draft)) return;
          if (projectPath() === originProject && activeSessionId === viewSession) renderMessages();
        },
      });
    };
    const create = document.createElement("button");
    create.type = "button";
    create.textContent = tr("chat.create_task", "Create Task");
    create.onclick = () => void createTaskFromDraft(entry.draft_id, create);
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.textContent = tr("chat.dismiss", "Dismiss");
    dismiss.onclick = () => void dismissTaskDraft(entry.draft_id);
    const run = document.createElement("button");
    run.type = "button";
    run.className = "primary";
    run.textContent = tr("task.create_and_run", "Create and run");
    run.onclick = () => void createTaskFromDraft(entry.draft_id, run, true);
    actions.append(edit, run, create, dismiss);
    card.append(head, items, actions);
    root.insertBefore(card, before);
  }

  function setTaskDrawerOpen(open) {
    const drawer = byId("projectChatTaskDrawer");
    const badge = byId("projectChatRunningTasksBadge");
    const restoreFocus = !open && !drawer.hidden && drawer.contains(document.activeElement);
    drawer.hidden = !open;
    badge.setAttribute("aria-expanded", String(open));
    if (open) {
      renderTaskDrawer();
      byId("projectChatTaskDrawerClose").focus();
      void refreshTaskReceipts({ force: true }).catch(() => {});
    } else if (restoreFocus) badge.focus();
  }

  function drawerStatus(task) {
    const primary = taskRuntimeStatus(task);
    return task.status === "closed" && task.run?.workspace_result?.merge ? mergeRuntimeStatus(task) : primary;
  }

  function missingMergeHead(task) {
    const merge = task.run?.workspace_result?.merge;
    return task.run?.phase === "pending_merge" && merge?.blocking_task_id
      && !lastTasksSummary.some((row) => row.task_id === merge.blocking_task_id) ? merge : null;
  }

  function drawerShortcut(task, status) {
    const phase = task.run?.phase || "";
    if (task.status === "ongoing" && phase !== "stopping" && ["running", "recovering", "retrying"].includes(status.key)) {
      return ["stop", tr("actions.stop", "Stop")];
    }
    if (missingMergeHead(task)) return ["merge/release-missing-head", tr("chat.release_missing_merge", "Release missing queue entry")];
    if (task.status === "ongoing" && phase === "worktree_ready") {
      return ["merge", tr("task.merge", "Merge")];
    }
    if (phase.startsWith("waiting_target_") || phase === "pending_merge") {
      return ["merge", tr("chat.retry_merge", "Retry merge")];
    }
    if (task.status === "new" && task.queue_error) return ["run", tr("chat.retry", "Retry")];
    if (task.status === "paused") {
      const resumable = task.runner_runtime?.resumable || ["launch_failed", "recovery_launch_failed"].includes(phase);
      return [resumable ? "resume" : "rerun", tr("chat.retry", "Retry")];
    }
    return null;
  }

  async function runDrawerShortcut(task, action) {
    if (drawerActions.has(task.task_id)) return;
    if (action === "rerun" && !await confirmDialog?.({
      title: tr("chat.retry_task_title", "Rerun from the beginning?"),
      message: task.title,
      confirmLabel: tr("chat.retry", "Retry"),
      danger: true,
    })) return;
    const path = projectPath();
    const blocker = action === "merge/release-missing-head" ? missingMergeHead(task) : null;
    if (action === "merge/release-missing-head" && (!blocker || !await confirmDialog?.({
      title: tr("chat.release_missing_merge_title", "Release an entry for a missing Task?"),
      message: trf("chat.release_missing_merge_detail", { task: blocker.blocking_task_id },
        "Runner will check whether {task} still exists in a registered project. The worktree and branch are retained."),
      confirmLabel: tr("chat.release_missing_merge", "Release missing queue entry"),
    }))) return;
    if (projectPath() !== path || drawerActions.has(task.task_id)) return;
    drawerActions.add(task.task_id);
    renderTaskDrawer();
    try {
      const updated = await api("/api/tasks/" + action, {
        method: "POST",
        body: JSON.stringify({
          project: task.project || path, task_id: task.task_id, request_id: requestId(),
          ...(blocker ? { blocking_task_id: blocker.blocking_task_id, blocking_run_number: blocker.blocking_run_number } : {}),
        }),
      });
      if (projectPath() === path && updated.task_id === task.task_id) {
        renderRunningTasksBadge(lastTasksSummary.map((row) => row.task_id === updated.task_id ? updated : row));
      }
    } catch (error) {
      showError?.(error.message, tr("chat.task_action_failed", "Task action failed"));
    } finally {
      drawerActions.delete(task.task_id);
      if (projectPath() === path) {
        renderTaskDrawer();
        void refreshTaskReceipts({ force: true }).catch(() => {});
      }
    }
  }

  function renderTaskDrawer() {
    if (byId("projectChatTaskDrawer").hidden) return;
    const list = byId("projectChatTaskDrawerList");
    const rows = [...lastTasksSummary].sort((a, b) => Number(b.updated_at || 0) - Number(a.updated_at || 0));
    const active = rows.filter((task) => task.queued || task.queue_error || ["ongoing", "paused"].includes(task.status));
    const completed = rows.filter((task) => task.status === "closed").slice(0, 6);
    const groups = [
      [tr("chat.drawer_active", "Active tasks"), active],
      [tr("chat.drawer_completed", "Recently completed"), completed],
    ];
    const snapshot = JSON.stringify(groups.map(([title, tasks]) => [title, tasks.map((task) => [
      task.task_id, task.title, drawerStatus(task).key, task.run?.phase, task.run?.error, task.queue_error,
      drawerShortcut(task, drawerStatus(task))?.[0], drawerActions.has(task.task_id),
    ])]));
    if (list.dataset.snapshot === snapshot) return;
    list.dataset.snapshot = snapshot;
    const focusedTask = document.activeElement?.closest("[data-task-id]");
    const focusedAction = document.activeElement?.dataset.action;
    list.replaceChildren();
    for (const [label, tasks] of groups) {
      const heading = document.createElement("h3");
      heading.textContent = label;
      list.append(heading);
      if (!tasks.length) {
        const empty = document.createElement("p");
        empty.textContent = tr("chat.drawer_empty", "No tasks");
        list.append(empty);
      }
      for (const task of tasks) {
        const card = document.createElement("article");
        card.dataset.taskId = task.task_id;
        const title = document.createElement("strong");
        title.textContent = task.title || task.task_id;
        const status = drawerStatus(task);
        const badge = document.createElement("span");
        renderRuntimeStatus(badge, status, tr);
        card.append(title, badge);
        const detail = task.run?.error || task.queue_error;
        if (detail) {
          const note = document.createElement("small");
          note.textContent = detail;
          card.append(note);
        }
        const actions = document.createElement("div");
        const view = document.createElement("button");
        view.type = "button";
        view.dataset.action = "view";
        view.textContent = tr("chat.view_task", "View task");
        view.onclick = () => {
          const latest = lastTasksSummary.find((row) => row.task_id === task.task_id) || task;
          openTask?.(latest, { returnFocus: view, workflows: settingsCatalog.workflows, focus: drawerStatus(latest).action });
        };
        actions.append(view);
        const shortcut = drawerShortcut(task, status);
        if (shortcut) {
          const [action, text] = shortcut;
          const button = document.createElement("button");
          button.type = "button";
          button.dataset.action = action;
          button.textContent = text;
          button.disabled = drawerActions.has(task.task_id);
          button.onclick = () => void runDrawerShortcut(task, action);
          actions.append(button);
        }
        card.append(actions);
        list.append(card);
      }
    }
    if (focusedTask && focusedAction) {
      const row = list.querySelector('[data-task-id="' + CSS.escape(focusedTask.dataset.taskId) + '"]');
      (row?.querySelector('[data-action="' + CSS.escape(focusedAction) + '"]') || row?.querySelector("button"))?.focus({ preventScroll: true });
    }
  }

  function renderRunningTasksBadge(tasks = lastTasksSummary) {
    lastTasksSummary = Array.isArray(tasks) ? tasks : [];
    const badge = byId("projectChatRunningTasksBadge");
    badge.hidden = !project;
    const states = lastTasksSummary.map((task) => taskRuntimeStatus(task));
    const warning = states.filter((status, index) => status.tone === "error"
      || status.key === "waiting_validation" || missingMergeHead(lastTasksSummary[index])
      || String(lastTasksSummary[index].run?.phase || "").startsWith("waiting_target_")).length;
    const running = states.filter((status) => ["running", "merging", "recovering", "retrying"].includes(status.key)).length;
    const queued = states.filter((status) => ["queued", "waiting_merge"].includes(status.key)).length;
    badge.dataset.state = warning ? "warning" : running ? "running" : queued ? "queued" : "idle";
    const label = warning ? trf("chat.tasks_attention", { count: warning }, "{count} need attention")
      : running ? trf("chat.tasks_running", { count: running }, "{count} running")
      : queued ? trf("chat.tasks_queued", { count: queued }, "{count} queued")
      : tr("nav.tasks", "Tasks");
    if (badge.textContent !== label) badge.textContent = label;
    badge.title = label;
    renderTaskDrawer();
  }

  function renderTaskActivity() {
    const owner = composerDraftKey();
    const operation = taskOperations.get(owner);
    const progress = byId("projectChatTaskActivity");
    const labels = { generating: "Preparing task draft…", creating: "Creating task…", starting: "Creating and queuing task…" };
    const caption = operation ? tr("chat.task_" + operation, labels[operation]) : "";
    progress.hidden = !operation;
    if (progress.textContent !== caption) progress.textContent = caption;
    byId("projectChatEmptyMessages").hidden = messageRows.length > 0 || activeDrafts().length > 0
      || !!activeAsk || !!operation
      || !!byId("projectChatMessages").querySelector(".project-chat-pending");
    renderRunningTasksBadge(lastTasksSummary);
  }

  async function refreshTaskReceipts({ force = false } = {}) {
    const path = projectPath();
    if (!path) {
      setTaskDrawerOpen(false);
      renderRunningTasksBadge([]);
      return;
    }
    if (!force && document.hidden) return;
    const data = await api("/api/tasks?project=" + encodeURIComponent(path), { timeoutMs: 15000 });
    if (projectPath() !== path) return;
    renderRunningTasksBadge(data.tasks || []);
  }

  function setTaskOperation(owner, operation) {
    if (operation) taskOperations.set(owner, operation);
    else taskOperations.delete(owner);
    if (composerDraftKey() === owner) {
      renderTaskActivity();
      renderTurnState();
    }
  }

  function askAnswerValid(question, value) {
    if (question.kind === "text") return !!String(value || "").trim();
    if (question.kind === "multi_choice") {
      const values = value && typeof value === "object" && Array.isArray(value.values) ? value.values : [];
      return values.length > 0 || !!String(value?.other || "").trim();
    }
    if (value && typeof value === "object" && "other" in value) return !!String(value.other || "").trim();
    return !!(value && typeof value === "object" && String(value.value || "").trim());
  }

  function askOption(label, description, selected, onClick) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "project-chat-ask-option";
    button.setAttribute("aria-pressed", String(selected));
    const copy = document.createElement("span");
    copy.className = "project-chat-ask-option-copy";
    const title = document.createElement("strong");
    title.textContent = label;
    copy.append(title);
    if (description) {
      const detail = document.createElement("small");
      detail.textContent = description;
      copy.append(detail);
    }
    button.append(copy);
    button.onclick = onClick;
    return button;
  }

  function renderAskCard(ask, answered) {
    const questions = ask.questions;
    if (!askDrafts.has(ask.ask_id)) {
      askDrafts.set(ask.ask_id, { index: 0, answers: { ...answered } });
    }
    const draft = askDrafts.get(ask.ask_id);
    const question = questions[draft.index];
    const waiting = activeAsk?.ask_id === ask.ask_id;

    const card = document.createElement("article");
    card.className = "message project-chat-message assistant project-chat-ask";
    card.dataset.askId = ask.ask_id;
    card.dataset.askActive = String(waiting);
    card.dataset.questionId = question.question_id;
    card.dataset.questionKind = question.kind;

    const head = document.createElement("div");
    head.className = "project-chat-ask-head";
    const heading = document.createElement("div");
    const badge = document.createElement("small");
    badge.textContent = waiting ? tr("chat.ask_heading", "Your answer is needed") : tr("chat.ask_history", "Question");
    const title = document.createElement("strong");
    title.textContent = String(question.header || "Question");
    heading.append(badge, title);
    head.append(heading);
    if (questions.length > 1) {
      const progress = document.createElement("span");
      progress.textContent = String(draft.index + 1) + " / " + String(questions.length);
      head.append(progress);
    }

    const prompt = document.createElement("p");
    prompt.className = "project-chat-ask-prompt";
    prompt.tabIndex = -1;
    prompt.textContent = String(question.prompt || "");

    const body = document.createElement("div");
    body.className = "project-chat-ask-body";
    const hint = document.createElement("p");
    hint.className = "project-chat-ask-hint";
    hint.textContent = {
      choice: tr("chat.ask_format_choice", "Choose one option or enter your own answer."),
      multi_choice: tr("chat.ask_format_multi", "Choose one or more options, or add your own answer."),
      text: tr("chat.ask_format_text", "Enter your answer."),
    }[question.kind] || "";
    if (hint.textContent) body.append(hint);
    let updateChoice = null;
    if (question.kind !== "text") {
      const multiple = question.kind === "multi_choice";
      const choices = new Map();
      const custom = document.createElement("textarea");
      custom.className = "project-chat-ask-input";
      custom.rows = 2;
      custom.placeholder = tr("chat.ask_other_placeholder", "Type another answer…");
      custom.setAttribute("aria-label", tr("chat.ask_custom_answer", "Custom answer"));
      const selected = () => draft.answers[question.question_id] || {};
      const setAnswer = (answer) => {
        draft.answers = { ...draft.answers, [question.question_id]: answer };
        updateChoice();
        updateNext();
      };
      for (const option of question.options || []) {
        const button = askOption(option.label || option.value, option.description, false, () => {
          const current = selected();
          if (!multiple) {
            setAnswer({ value: option.value });
            return;
          }
          const values = current.values || [];
          const nextValues = values.includes(option.value)
            ? values.filter((value) => value !== option.value)
            : [...values, option.value];
          setAnswer({ ...current, values: nextValues });
        });
        choices.set(option.value, button);
        body.appendChild(button);
      }
      const other = askOption(tr("chat.ask_other", "Other / custom answer"), "", false, () => {
        const current = selected();
        setAnswer({ ...(multiple ? { values: current.values || [] } : {}), other: current.other || "" });
        custom.focus({ preventScroll: true });
      });
      body.append(other, custom);
      custom.oninput = () => setAnswer({ ...selected(), other: custom.value });
      updateChoice = () => {
        const answer = selected();
        for (const [value, button] of choices) {
          button.setAttribute("aria-pressed", String(multiple ? (answer.values || []).includes(value) : answer.value === value));
        }
        const customSelected = "other" in answer;
        other.setAttribute("aria-pressed", String(customSelected));
        custom.hidden = !customSelected;
        const text = answer.other || "";
        if (custom.value !== text) custom.value = text;
      };
    } else {
      const input = document.createElement("textarea");
      input.className = "project-chat-ask-input";
      input.rows = 3;
      input.placeholder = tr("chat.ask_answer_placeholder", "Type your answer…");
      input.setAttribute("aria-label", tr("chat.ask_text_answer", "Ask text answer"));
      input.value = String(draft.answers[question.question_id] || "");
      input.oninput = () => {
        draft.answers = { ...draft.answers, [question.question_id]: input.value };
        updateNext();
      };
      body.appendChild(input);
    }

    const actions = document.createElement("div");
    actions.className = "project-chat-ask-actions";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.textContent = tr("chat.ask_cancel", "Cancel");
    cancel.onclick = () => void cancelAsk();
    const next = document.createElement("button");
    next.type = "button";
    next.className = "primary project-chat-ask-primary";
    const last = draft.index + 1 === questions.length;
    next.textContent = last ? tr("chat.ask_submit", "Submit") : tr("chat.ask_next", "Next");
    if (last) next.dataset.askSubmit = ask.ask_id;
    function updateNext() {
      const ready = askAnswerValid(question, draft.answers[question.question_id]);
      next.dataset.ready = String(ready);
      next.disabled = !ready || (last && (queueBusy || submittingAsks.has(composerDraftKey())));
    }
    updateNext();
    updateChoice?.();
    next.onclick = () => {
      if (last) {
        void submitAsk(ask, draft);
        return;
      }
      draft.index += 1;
      renderMessages();
    };
    if (waiting) actions.append(cancel);
    if (draft.index > 0) {
      const back = document.createElement("button");
      back.type = "button";
      back.textContent = tr("chat.ask_back", "Previous question");
      back.onclick = () => {
        draft.index -= 1;
        renderMessages();
      };
      actions.append(back);
    }
    actions.append(next);
    card.append(head, prompt, body, actions);
    return card;
  }

  function applyAskState(data = {}) {
    const next = data?.ask && data.ask.status === "waiting" ? data.ask : null;
    if (next?.ask_id === activeAsk?.ask_id) return;
    askVersion += 1;
    activeAsk = next;
    renderTurnState();
    renderMessages();
  }

  async function refreshAsk() {
    const path = projectPath();
    if (!path || !activeSessionId) {
      activeAsk = null;
      return renderMessages();
    }
    const expectedProject = path;
    const expectedSession = activeSessionId;
    const expectedAskVersion = askVersion;
    const data = await api(
      "/api/chat/ask?project=" + encodeURIComponent(path) +
      "&session_id=" + encodeURIComponent(expectedSession),
      { timeoutMs: 15000 },
    );
    if (projectPath() !== expectedProject || activeSessionId !== expectedSession || askVersion !== expectedAskVersion) return;
    applyAskState(data);
  }

  async function submitAsk(ask, draft) {
    const scope = composerDraftKey();
    if (queueBusy || submittingAsks.has(scope)) return;
    submittingAsks.add(scope);
    try {
      await sendChatTurn({ ask_id: ask.ask_id, answers: draft.answers }, () => {});
    } finally {
      submittingAsks.delete(scope);
      renderTurnState();
    }
  }

  async function cancelAsk() {
    const path = projectPath();
    const session = activeSessionId;
    const ask = activeAsk;
    if (!path || !session || !ask || queueBusy || submittingAsks.has(composerDraftKey())) return;
    try {
      const data = await api("/api/chat/ask/cancel", {
        method: "POST",
        body: JSON.stringify({
          project: path,
          session_id: session,
          ask_id: ask.ask_id,
          request_id: requestId(),
        }),
      });
      if (projectPath() !== path || activeSessionId !== session || activeAsk?.ask_id !== ask.ask_id) return;
      applyAskState(data);
      applyQueueState(data);
      await Promise.all([refreshMessages(), refreshQueue()]);
      showToast?.("Question cancelled");
    } catch (error) {
      showError?.(error.message, "Ask cancel failed");
    }
  }

  function renderMessages(rows = messageRows, { preserveAsk = false, refreshCopy = false } = {}) {
    messageRows = Array.isArray(rows) ? rows : [];
    const root = byId("projectChatMessages");
    const empty = byId("projectChatEmptyMessages");
    if (!root || !empty) return;
    const scope = composerDraftKey();
    const sameScope = renderedMessageScope === scope;
    renderedMessageScope = scope;
    const follow = !sameScope || root.scrollHeight - root.scrollTop - root.clientHeight < 96;
    const activeSelector = activeAsk ? `[data-ask-id="${CSS.escape(activeAsk.ask_id)}"]` : "";
    const existingAsk = activeSelector ? root.querySelector(activeSelector) : null;
    const askTop = preserveAsk ? existingAsk?.getBoundingClientRect().top : undefined;
    const stored = new Map();
    root.querySelectorAll(".project-chat-message").forEach((node) => {
      if (sameScope && !refreshCopy && node.dataset.messageId) stored.set(node.dataset.messageId, node);
      else node.remove();
    });
    const drafts = activeDrafts();
    const livePanel = byId("projectChatLiveActivity");
    const replies = new Map();
    const answeredTurns = new Set();
    for (const message of messageRows) {
      if (message.ask_reply) {
        replies.set(message.ask_reply.ask_id, message.ask_reply.answers);
        if (message.turn_id) answeredTurns.add(message.turn_id);
      }
    }
    const rowsToRender = [];
    for (const message of messageRows) {
      const { ask, ...reply } = message;
      if (!ask) {
        if (message.role === "assistant" && answeredTurns.has(message.turn_id)) {
          reply.activity = askActivity(reply.activity, { answered: true });
          rowsToRender.push(reply);
        } else {
          rowsToRender.push(message);
        }
        continue;
      }
      const formText = ask.questions.map((question) => question.prompt).join("\n\n");
      if (reply.content === formText) reply.content = "";
      reply.activity = askActivity(reply.activity, { published: true });
      if (reply.content || reply.activity) rowsToRender.push(reply);
      rowsToRender.push({ message_id: ask.ask_id, ask });
    }
    if (activeAsk && !messageRows.some((message) => message.ask?.ask_id === activeAsk.ask_id)) {
      rowsToRender.push({ message_id: activeAsk.ask_id, ask: activeAsk });
    }
    let cursor = empty.nextElementSibling;
    for (const message of rowsToRender) {
      const ask = message.ask;
      const snapshot = JSON.stringify(ask ? [
        message, ask.ask_id === activeAsk?.ask_id, askDrafts.get(ask.ask_id)?.index || 0,
      ] : message);
      const previous = stored.get(message.message_id);
      stored.delete(message.message_id);
      if (previous?.dataset.snapshot === snapshot) {
        if (previous !== cursor) root.insertBefore(previous, cursor);
        cursor = previous.nextElementSibling;
        continue;
      }
      if (previous === cursor) cursor = cursor.nextElementSibling;
      previous?.remove();
      const item = ask ? renderAskCard(ask, replies.get(ask.ask_id)) : document.createElement("article");
      item.dataset.messageId = message.message_id;
      item.dataset.snapshot = snapshot;
      if (ask) {
        root.insertBefore(item, cursor || livePanel);
        cursor = item.nextElementSibling;
        continue;
      }
      const role = ["user", "assistant", "system"].includes(message.role) ? message.role : "assistant";
      item.className = "message project-chat-message " + role + (role === "assistant" ? " project-chat-answer" : "");
      const meta = document.createElement("div");
      meta.className = "project-chat-message-meta";
      if (role === "assistant") {
        const avatar = document.createElement("span");
        avatar.className = "project-chat-message-avatar";
        avatar.textContent = "AI";
        meta.append(avatar, document.createTextNode(tr("chat.assistant", "Assistant")));
      } else {
        meta.textContent = role === "user" ? "You" : "System";
      }
      const body = document.createElement("div");
      body.className = "message-body";
      const text = String(message.content || "");
      if (role === "assistant") renderChatAnswer(body, text);
      else body.textContent = text;
      item.append(meta);
      addCompletedActivity(message, item);
      if (text) item.append(body);
      root.insertBefore(item, cursor || livePanel);
      cursor = item.nextElementSibling;
    }
    for (const node of stored.values()) node.remove();
    for (const draft of drafts) renderTaskDraftCard(draft, root);
    syncAskSubmitButtons();
    renderTaskActivity();
    renderChatActivity();
    const nextAsk = activeSelector ? root.querySelector(activeSelector) : null;
    if (nextAsk && askTop !== undefined) {
      root.scrollTop += nextAsk.getBoundingClientRect().top - askTop;
    } else {
      const sameQuestion = nextAsk && existingAsk?.dataset.askId === nextAsk.dataset.askId
        && existingAsk.dataset.questionId === nextAsk.dataset.questionId;
      if (!sameQuestion && (nextAsk || follow)) requestAnimationFrame(() => {
        if (nextAsk && nextAsk.offsetHeight > root.clientHeight - 24) {
          root.scrollTop += nextAsk.getBoundingClientRect().top - root.getBoundingClientRect().top - 12;
        } else {
          root.scrollTop = root.scrollHeight;
        }
      });
    }
  }

  async function refreshMessages() {
    const path = projectPath();
    if (!path || !activeSessionId) return renderMessages([]);
    const expectedProject = path;
    const expectedSession = activeSessionId;
    const expectedTitle = activeSession()?.title;
    const data = await api(
      "/api/chat/messages?project=" + encodeURIComponent(path) +
      "&session_id=" + encodeURIComponent(expectedSession),
      { timeoutMs: 15000 }
    );
    if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
    const session = activeSession();
    if (session && session.title === expectedTitle && typeof data.title === "string" && data.title !== session.title) {
      session.title = data.title;
      renderSessions();
    }
    const rows = Array.isArray(data.messages) ? data.messages : [];
    if (renderedMessageScope !== composerDraftKey() || JSON.stringify(rows) !== JSON.stringify(messageRows)) {
      renderMessages(rows, { preserveAsk: true });
    }
  }

  async function refreshSessions() {
    const path = projectPath();
    if (!path) return;
    const expected = path;
    const data = await api("/api/chat/sessions?project=" + encodeURIComponent(path), { timeoutMs: 15000 });
    if (projectPath() !== expected) return;
    sessions = Array.isArray(data.sessions) ? data.sessions : [];
    activateChatSession(String(data.active_session_id || data.session_id || sessions[0]?.session_id || ""));
    eventCursor = 0;
    lastChatSync = 0;
    renderSessions();
    await Promise.all([refreshMessages(), refreshQueue(), refreshAsk()]);
  }

  function renderPendingUser(text) {
    const root = byId("projectChatMessages");
    const empty = byId("projectChatEmptyMessages");
    if (!root) return;
    if (empty) empty.hidden = true;
    const item = document.createElement("article");
    item.className = "message project-chat-message project-chat-pending user";
    const meta = document.createElement("div");
    meta.className = "project-chat-message-meta";
    meta.textContent = "You";
    const body = document.createElement("div");
    body.className = "message-body";
    body.textContent = text;
    item.append(meta, body);
    root.insertBefore(item, byId("projectChatLiveActivity"));
    requestAnimationFrame(() => { root.scrollTop = root.scrollHeight; });
  }

  function taskCommand(text) {
    const value = String(text || "").trim();
    const command = value.match(/^@(task|task-single|task-list)(?=\s|$)([\s\S]*)$/i);
    if (command) {
      const token = command[1].toLowerCase();
      const mode = { task: "auto", "task-single": "single", "task-list": "list" }[token];
      const spec = command[2].trim();
      const run = /^--run(?:\s|$)/i.test(spec);
      return { mode, spec: run ? spec.replace(/^--run(?:\s+|$)/i, "") : spec, token: "@" + token, run };
    }
    // Only a leading, affirmative instruction with a separate task description
    // can bypass normal Agent Chat. Questions, examples and quoted text stay in Chat.
    const chinese = value.match(/^(?:(?:請|请)?\s*(?:(?:幫我|帮我|AI)\s*)?)?(?:建立|新增|创建)(並執行|并执行|並開始執行|并开始执行)?(?:一個|一个|一份|一項|一项)?(任務清單|任务清单|任務|任务)(並執行|并执行|並開始執行|并开始执行)?\s*(?:[：:，,]|內容(?:是|為)|内容(?:是|为))\s*([\s\S]+)$/i);
    if (chinese) return { mode: /清單|清单/.test(chinese[2]) ? "list" : "single", spec: chinese[4], run: Boolean(chinese[1] || chinese[3]) };
    const english = value.match(/^(?:please\s+)?create\s+(and\s+(?:run|execute)\s+)?(?:a\s+)?(task list|task)(\s+and\s+(?:run|execute)(?:\s+it)?)?\s*:\s*([\s\S]+)$/i);
    if (english) return { mode: english[2].toLowerCase() === "task list" ? "list" : "single", spec: english[4], run: Boolean(english[1] || english[3]) };
    return null;
  }

  async function dismissTaskDraft(draftId) {
    const path = projectPath();
    const viewSession = activeSessionId;
    const entry = findTaskDraft(viewSession, draftId);
    const ownerSession = String(entry?.session_id || viewSession || "");
    if (!path || !viewSession || !ownerSession) return;
    try {
      await api("/api/chat/task-draft/dismiss", {
        method: "POST",
        body: JSON.stringify({
          project: path,
          session_id: ownerSession,
          draft_id: draftId,
        }),
      });
      const rows = (taskDraftsBySession.get(viewSession) || []).filter((row) => row.draft_id !== draftId);
      taskDraftsBySession.set(viewSession, rows);
      if (projectPath() === path && activeSessionId === viewSession) renderMessages();
    } catch (error) {
      showError?.(error.message, "Dismiss TaskDraft failed");
    }
  }

  async function createTaskFromDraft(draftId, returnFocus = null, run = false, origin = null) {
    const path = origin?.path || projectPath();
    const viewSession = origin?.session || activeSessionId;
    const owner = origin?.owner || composerDraftKey();
    if (!path || !viewSession) return;
    const entry = findTaskDraft(viewSession, draftId);
    if (!entry) {
      showError?.("TaskDraft is no longer available in this Chat.", "Create Task failed");
      return;
    }
    const ownerSession = String(entry.session_id || viewSession || "");
    if (!ownerSession) return;
    if (entry.creating || (!origin && taskOperations.has(owner))) return;
    entry.creating = true;
    const action = returnFocus instanceof HTMLButtonElement ? returnFocus : null;
    if (action) {
      action.disabled = true;
      action.setAttribute("aria-busy", "true");
    }
    setTaskOperation(owner, run ? "starting" : "creating");
    try {
      const task = await api("/api/tasks/create-from-draft", {
        method: "POST",
        body: JSON.stringify({
          project: path,
          session_id: ownerSession,
          draft_id: entry.draft_id,
          request_id: "create-" + entry.draft_id,
          run,
        }),
      });
      try {
        await api("/api/chat/task-draft/dismiss", {
          method: "POST",
          body: JSON.stringify({
            project: path,
            session_id: ownerSession,
            draft_id: entry.draft_id,
          }),
        });
      } catch (_) {}
      const rows = (taskDraftsBySession.get(viewSession) || []).filter((row) => row.draft_id !== entry.draft_id);
      taskDraftsBySession.set(viewSession, rows);
      void refreshTaskReceipts({ force: true }).catch(() => {});
      if (composerDraftKey() !== owner) return;
      renderMessages();
      if (!run) openTask?.(task, {
        returnFocus: returnFocus?.isConnected ? returnFocus : byId("projectChatInput"),
        workflows: settingsCatalog.workflows,
      });
    } catch (error) {
      showError?.(error.message, "Create Task failed");
    } finally {
      entry.creating = false;
      if (action) {
        action.disabled = false;
        action.removeAttribute("aria-busy");
      }
      setTaskOperation(owner, null);
    }
  }

  async function openAskDemo() {
    const path = projectPath();
    const session = activeSessionId;
    if (!path || !session) return;
    const data = await api("/api/chat/ask/demo", {
      method: "POST",
      body: JSON.stringify({
        project: path,
        session_id: session,
        request_id: requestId(),
      }),
    });
    if (projectPath() !== path || activeSessionId !== session) return;
    applyAskState(data);
  }

  async function generateTaskDraft(command) {
    if (!command.spec) {
      showError?.("Usage: " + (command.token || "@task") + " <spec>", "TaskDraft spec required");
      return;
    }
    const path = projectPath();
    const session = activeSessionId;
    const owner = composerDraftKey();
    const reqId = requestId();
    const controller = new AbortController();
    activeTaskDraftRequests.set(owner, { path, session, requestId: reqId, controller, cancelPending: false });
    setTaskOperation(owner, "generating");
    const thread = byId("projectChatMessages");
    thread.scrollTop = thread.scrollHeight;
    try {
      const data = await api("/api/chat/task-draft", {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({
          project: path,
          session_id: session,
          mode: command.mode,
          spec: command.spec,
          request_id: reqId,
        }),
      });
      const rows = [...(taskDraftsBySession.get(session) || []), data];
      taskDraftsBySession.set(session, rows);
      if (command.run) await createTaskFromDraft(data.draft_id, byId("projectChatInput"), true, { path, session, owner });
      else if (composerDraftKey() === owner) renderMessages();
    } finally {
      if (activeTaskDraftRequests.get(owner)?.requestId === reqId) {
        activeTaskDraftRequests.delete(owner);
      }
      setTaskOperation(owner, null);
    }
  }

  async function cancelTaskDraft() {
    const owner = composerDraftKey();
    const active = activeTaskDraftRequests.get(owner);
    if (!active || active.cancelPending) return;
    active.cancelPending = true;
    renderTurnState();
    try {
      await api("/api/chat/task-draft/cancel", {
        method: "POST",
        body: JSON.stringify({
          project: active.path,
          session_id: active.session,
          request_id: active.requestId,
        }),
      });
    } catch (error) {
      if (activeTaskDraftRequests.get(owner) === active) {
        active.cancelPending = false;
        renderTurnState();
      }
      showError?.(error.message, "Stop TaskDraft generation failed");
      return;
    }
    active.controller.abort();
  }

  async function sendMessage() {
    const input = byId("projectChatInput");
    const draft = String(input?.value || "");
    const text = draft.trim();
    if (!project || !activeSessionId || !text || taskOperations.has(composerDraftKey())) return;
    const command = taskCommand(text);
    const askDemo = /^@ask-demo\s*$/i.test(text);
    const draftKey = composerDraftKey();
    setComposerExpanded(false);
    setComposerValue("");
    const clearedAt = composerRevision;
    const restoreDraft = () => {
      if (composerRevision === clearedAt && composerDraftKey() === draftKey) setComposerValue(draft);
    };
    if (askDemo) {
      try {
        await openAskDemo();
      } catch (error) {
        restoreDraft();
        showError?.(error.message, "Ask demo failed");
      } finally {
        input?.focus();
      }
      return;
    }
    if (command) {
      try {
        await generateTaskDraft(command);
      } catch (error) {
        restoreDraft();
        if (error?.name !== "AbortError" && !error?.cancelled) {
          showError?.(error.message, "TaskDraft generation failed");
        }
      } finally {
        input?.focus();
      }
      return;
    }

    await sendChatTurn({ message: text }, restoreDraft);
  }

  async function sendChatTurn(payload, restoreDraft) {
    const input = byId("projectChatInput");
    const expectedProject = projectPath();
    const expectedSession = activeSessionId;
    if (payload.message && !queueBusy) renderPendingUser(payload.message);
    else {
      const thread = byId("projectChatMessages");
      if (thread) thread.scrollTop = thread.scrollHeight;
    }
    queueRevision += 1;
    if (!queueBusy) activeActivity = null;
    queueBusy = true;
    renderTurnState();
    try {
      const data = await api("/api/chat/turn", {
        method: "POST",
        body: JSON.stringify({
          project: expectedProject,
          session_id: expectedSession,
          ...payload,
          request_id: requestId(),
        }),
      });
      if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
      const savedReply = !data.busy && activeActivity?.text ? refreshMessages() : null;
      if (savedReply) await savedReply.catch(() => {});
      if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
      queueRevision += 1;
      applyQueueState(data);
      await Promise.all([savedReply || refreshMessages(), refreshAsk()]);
      if (data.status === "error" && data.error) {
        showError?.(String(data.error), "Chat turn failed");
      }
    } catch (error) {
      if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
      await Promise.all([
        refreshMessages().catch(() => {}),
        refreshQueue().catch(() => {}),
        refreshAsk().catch(() => {}),
      ]);
      restoreDraft();
      showError?.(error.message, "Chat turn failed");
    } finally {
      if (projectPath() === expectedProject && activeSessionId === expectedSession) {
        input?.focus();
      }
    }
  }

  async function cancelTurn() {
    const expectedProject = projectPath();
    const expectedSession = activeSessionId;
    if (!expectedProject || !expectedSession || !queueBusy || turnCancelPending) return;
    turnCancelPending = true;
    renderTurnState();
    try {
      const data = await api("/api/chat/turn/cancel", {
        method: "POST",
        body: JSON.stringify({
          project: expectedProject,
          session_id: expectedSession,
          request_id: requestId(),
        }),
      });
      if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
      applyQueueState(data);
      await Promise.all([refreshMessages(), refreshQueue(), refreshAsk()]);
    } catch (error) {
      if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
      turnCancelPending = false;
      showError?.(error.message, "Stop Chat turn failed");
    } finally {
      if (projectPath() === expectedProject && activeSessionId === expectedSession) {
        renderTurnState();
      }
    }
  }

  async function createSessionRecord({ title = "" } = {}) {
    const path = projectPath();
    if (!path) throw new Error("Project is required");
    const data = await api("/api/chat/session/create", {
      method: "POST",
      body: JSON.stringify({ project: path, title: String(title || ""), request_id: requestId() }),
    });
    sessions = Array.isArray(data.sessions) ? data.sessions : sessions;
    activateChatSession(String(data.session_id || data.active_session_id || ""));
    queueExpanded = false;
    eventCursor = 0;
    lastChatSync = 0;
    renderSessions();
    await Promise.all([refreshMessages(), refreshQueue(), refreshAsk()]);
    return activeSessionId;
  }

  async function createSession() {
    try {
      await createSessionRecord();
      showToast?.("New Chat created");
    } catch (error) {
      showError?.(error.message, "Create Chat failed");
    }
  }

  async function openMergeChat({ title = "Merge Chat", prompt = "" } = {}) {
    const sessionId = await createSessionRecord({ title });
    const input = byId("projectChatInput");
    if (!input) return sessionId;
    setComposerValue(String(prompt || ""));
    input.focus();
    return sessionId;
  }

  async function selectSession(sessionId) {
    const path = projectPath();
    if (!path || !sessionId || sessionId === activeSessionId) return;
    try {
      const data = await api("/api/chat/session/select", {
        method: "POST",
        body: JSON.stringify({ project: path, session_id: sessionId }),
      });
      sessions = Array.isArray(data.sessions) ? data.sessions : sessions;
      activateChatSession(String(data.active_session_id || sessionId));
      queueExpanded = false;
      eventCursor = 0;
      renderSessions();
      await Promise.all([refreshMessages(), refreshQueue(), refreshAsk()]);
    } catch (error) {
      renderSessions();
      showError?.(error.message, "Open Chat failed");
    }
  }

  async function renameSession(session) {
    const title = await inputDialog?.({
      title: "Rename Chat",
      label: "Chat name",
      value: session.title || "New Chat",
      confirmLabel: "Rename",
    });
    if (!title || title === session.title) return;
    try {
      const data = await api("/api/chat/session/rename", {
        method: "POST",
        body: JSON.stringify({ project: projectPath(), session_id: session.session_id, title }),
      });
      sessions = Array.isArray(data.sessions) ? data.sessions : sessions;
      renderSessions();
      showToast?.("Chat renamed");
    } catch (error) {
      showError?.(error.message, "Rename Chat failed");
    }
  }

  async function deleteSession(session) {
    const ok = await confirmDialog?.({
      title: "Delete Chat?",
      message: "Delete this Chat session and its saved messages?",
      confirmLabel: "Delete Chat",
      danger: true,
    });
    if (!ok) return;
    try {
      const data = await api("/api/chat/session/delete", {
        method: "POST",
        body: JSON.stringify({ project: projectPath(), session_id: session.session_id }),
      });
      sessions = Array.isArray(data.sessions) ? data.sessions : [];
      taskDraftsBySession.delete(session.session_id);
      saveComposerDraft(composerDraftKey(session.session_id), "");
      activateChatSession(String(data.active_session_id || data.session_id || sessions[0]?.session_id || ""));
      queueExpanded = false;
      eventCursor = 0;
      renderSessions();
      await Promise.all([refreshMessages(), refreshQueue(), refreshAsk()]);
      showToast?.("Chat deleted");
    } catch (error) {
      showError?.(error.message, "Delete Chat failed");
    }
  }

  function renderProjectHeader() {
    const name = byId("projectChatName");
    const path = byId("projectChatPath");
    if (name) name.textContent = project?.name || tr("chat.select_project", "Select a project");
    if (path) {
      path.textContent = project?.path
        ? project.path + " · " + tr("chat.project_context", "Project Chat · does not create Runner Task")
        : tr("chat.open_project_hint", "Open a local project folder to begin.");
    }
  }

  async function openProject(nextProject, nextPreferences = {}) {
    if (projectPath() !== String(nextProject?.path || "")) activateChatSession("");
    project = nextProject || null;
    preferences = nextPreferences || {};
    runnerCapabilities = [];
    renderProjectHeader();
    clearQueuePoll();
    eventCursor = 0;
    queueItems = [];
    queueBusy = false;
    activeActivity = null;
    activityExpansion.clear();
    setTaskDrawerOpen(false);
    renderRunningTasksBadge([]);
    renderedMessageScope = "";
    messageRows = [];
    activeAsk = null;
    renderPreferences();
    void Promise.all([
      refreshSettingsCatalog(),
      refreshAgentCapabilities(),
      refreshRunnerCapabilities(),
      refreshTaskReceipts({ force: true }),
    ]);
    const newChat = byId("newProjectChatButton");
    if (newChat) newChat.disabled = !project;
    const newTask = byId("projectChatNewTaskButton");
    if (newTask) newTask.disabled = !project;
    renderQueue();
    renderTurnState();
    if (!project) {
      sessions = [];
      activateChatSession("");
      renderSessions();
      renderMessages([]);
      return;
    }
    await refreshSessions();
  }

  function clearProject() {
    return openProject(null, {});
  }

  byId("projectChatQueueToggle")?.addEventListener("click", () => {
    queueExpanded = !queueExpanded;
    renderQueueControls();
  });
  const sessionActions = byId("projectChatSessionActions");
  function closeSessionActions() {
    if (!sessionActions?.open) return;
    sessionActions.open = false;
    byId("projectChatSessionActionsToggle")?.focus({ preventScroll: true });
  }
  document.addEventListener("pointerdown", (event) => {
    if (sessionActions?.open && !sessionActions.contains(event.target)) sessionActions.open = false;
  });
  sessionActions?.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !sessionActions.open) return;
    event.stopPropagation();
    closeSessionActions();
  });
  byId("newProjectChatButton")?.addEventListener("click", () => void createSession());
  byId("projectChatSessionSelect")?.addEventListener("change", (event) => {
    void selectSession(event.currentTarget.value);
  });
  byId("renameProjectChatButton")?.addEventListener("click", () => {
    closeSessionActions();
    const session = activeSession();
    if (session) void renameSession(session);
  });
  byId("deleteProjectChatButton")?.addEventListener("click", () => {
    closeSessionActions();
    const session = activeSession();
    if (session) void deleteSession(session);
  });
  byId("projectChatNewTaskButton")?.addEventListener("click", (event) => {
    openTaskCreateMenu?.({
      anchor: event.currentTarget,
      project: projectPath(),
      workflows: settingsCatalog.workflows,
      workflow: preferences.workflow,
      prompt: byId("projectChatInput")?.value || "",
    });
  });
  byId("projectChatSettingsButton")?.addEventListener("click", toggleSettingsPopover);
  byId("projectChatSettingsClose")?.addEventListener("click", closeSettingsPopover);
  byId("projectChatAgentSelect")?.addEventListener("change", (event) => {
    const value = event.currentTarget.value;
    void queuePreferenceAction(() => changeAgent(value));
  });
  byId("projectChatModelSelect")?.addEventListener("change", (event) => {
    const value = event.currentTarget.value;
    void queuePreferenceAction(() => changeModel(value));
  });
  for (const id of ["projectChatModeQuick", "projectChatModeSelect"]) {
    byId(id)?.addEventListener("change", (event) => {
      const value = event.currentTarget.value;
      void queuePreferenceAction(() => savePreferencePatch({ mode: value }));
    });
  }
  byId("projectChatInheritDefaults")?.addEventListener("click", () => {
    void queuePreferenceAction(() => savePreferencePatch(
      { inherit_defaults: true }, { refreshCatalog: true, refreshCapabilities: true },
    ));
  });
  byId("projectChatAskEnabled")?.addEventListener("change", (event) => {
    const value = event.currentTarget.checked;
    void queuePreferenceAction(() => savePreferencePatch({ chat_ask_enabled: value }));
  });
  byId("projectChatReasoningSelect")?.addEventListener("change", (event) => {
    const value = event.currentTarget.value;
    void queuePreferenceAction(() => savePreferencePatch({ reasoning: value }));
  });
  byId("projectChatWorkflowSelect")?.addEventListener("change", (event) => {
    const value = event.currentTarget.value;
    void queuePreferenceAction(() => savePreferencePatch({ workflow: value }));
  });
  document.addEventListener("click", (event) => {
    const panel = byId("projectChatSettingsPopover");
    const button = byId("projectChatSettingsButton");
    if (panel && !panel.hidden && !panel.contains(event.target) && !button?.contains(event.target)) closeSettingsPopover();
  });
  document.addEventListener("keydown", (event) => {
    const panel = byId("projectChatSettingsPopover");
    if (event.key === "Escape" && panel && !panel.hidden) closeSettingsPopover();
  });
  window.addEventListener("resize", closeSettingsPopover);
  window.addEventListener("scroll", (event) => {
    const panel = byId("projectChatSettingsPopover");
    if (!(event.target instanceof Node) || !panel?.contains(event.target)) closeSettingsPopover();
  }, true);
  for (const id of ["projectChatSendButton", "projectChatExpandedSend"]) {
    byId(id)?.addEventListener("click", () => {
      const owner = composerDraftKey();
      if (taskOperations.get(owner) === "generating" && activeTaskDraftRequests.has(owner)) void cancelTaskDraft();
      else if (queueBusy && !byId("projectChatInput")?.value.trim()) void cancelTurn();
      else void sendMessage();
    });
  }
  byId("projectChatExpandInput")?.addEventListener("click", () => setComposerExpanded(true));
  byId("projectChatCollapseInput")?.addEventListener("click", () => setComposerExpanded(false));
  byId("projectChatExpandedEditor")?.addEventListener("cancel", (event) => {
    event.preventDefault();
    setComposerExpanded(false);
  });
  byId("projectChatJumpToAsk")?.addEventListener("click", () => {
    const question = activeAsk && byId("projectChatMessages")?.querySelector(
      `[data-ask-id="${CSS.escape(activeAsk.ask_id)}"] .project-chat-ask-prompt`,
    );
    question?.scrollIntoView({ block: "start" });
    question?.focus({ preventScroll: true });
  });
  byId("projectChatStartAsk")?.addEventListener("click", () => byId("projectChatInput")?.focus());
  byId("projectChatStartSkills")?.addEventListener("click", () => {
    const input = byId("projectChatInput");
    if (!input || input.disabled) return;
    if (!input.value.trim() || suggestionQuery()) {
      input.value = "/";
      input.dispatchEvent(new Event("input"));
    }
    input.focus();
  });
  byId("projectChatStartTask")?.addEventListener("click", () => {
    const input = byId("projectChatInput");
    if (!input || input.disabled) return;
    if (!input.value.trim() || suggestionQuery()) {
      input.value = "@task ";
      input.dispatchEvent(new Event("input"));
    }
    input.focus();
  });
  byId("projectChatRunningTasksBadge")?.addEventListener("click", () => {
    setTaskDrawerOpen(byId("projectChatTaskDrawer").hidden);
  });
  byId("projectChatTaskDrawerClose")?.addEventListener("click", () => setTaskDrawerOpen(false));
  byId("projectChatTaskDrawer")?.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      setTaskDrawerOpen(false);
    }
  });
  byId("projectChatInput")?.addEventListener("input", (event) => {
    composerRevision += 1;
    historyOffset = null;
    saveComposerDraft(composerDraftKey(), event.currentTarget.value);
    if (!byId("projectChatExpandedEditor")?.open) {
      autosizeTextarea?.(event.currentTarget, { minHeight: 44, maxHeight: 180 });
    }
    suggestionIndex = 0;
    renderComposerAction();
    renderStartActions();
    renderSuggestions();
  });
  byId("projectChatInput")?.addEventListener("keydown", (event) => {
    if (byId("projectChatExpandedEditor")?.open && event.key === "Enter") {
      if (!event.isComposing && !event.repeat && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        void sendMessage();
      }
      return;
    }
    const input = event.currentTarget;
    const historyKey = event.key === "ArrowUp" || event.key === "ArrowDown";
    if (historyKey && !event.isComposing && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey
      && (historyOffset !== null || (event.key === "ArrowUp" && !input.value.trim()))) {
      const history = messageRows.filter((message) => message.role === "user" && message.content?.trim());
      if (!history.length) return;
      const offset = Math.min(history.length - 1, (historyOffset ?? -1) + (event.key === "ArrowUp" ? 1 : -1));
      event.preventDefault();
      setComposerValue(offset < 0 ? "" : history.at(-offset - 1).content);
      historyOffset = offset < 0 ? null : offset;
      input.setSelectionRange(input.value.length, input.value.length);
      panelHideSuggestions();
      return;
    }
    const panel = byId("projectChatSuggest");
    const values = visibleSuggestions();
    if (panel && !panel.hidden && values.length) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const delta = event.key === "ArrowDown" ? 1 : -1;
        suggestionIndex = (suggestionIndex + delta + values.length) % values.length;
        renderSuggestions();
        return;
      }
      if ((event.key === "Enter" || event.key === "Tab") && !event.isComposing) {
        const item = values[suggestionIndex];
        if (item?.enabled && item?.user_invocable) {
          event.preventDefault();
          acceptSuggestion(item);
          return;
        }
      }
      if (event.key === "Escape") {
        event.preventDefault();
        panelHideSuggestions();
        return;
      }
    }
    if (
      queueBusy &&
      event.ctrlKey &&
      !event.altKey &&
      !event.metaKey &&
      event.key.toLowerCase() === "q" &&
      !event.isComposing
    ) {
      if (String(event.currentTarget.value || "").trim()) {
        event.preventDefault();
        void sendMessage();
      }
      return;
    }
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      void sendMessage();
    }
  });
  byId("projectChatSuggestRetry")?.addEventListener("click", () => void refreshAgentCapabilities({ refresh: true }));
  window.addEventListener("app-language-changed", () => {
    renderProjectHeader();
    renderPreferences();
    renderSessions();
    renderSuggestions();
    renderQueue();
    renderTurnState();
    renderMessages(messageRows, { refreshCopy: true });
  });

  return {
    refreshTaskReceipts,
    openProject,
    clearProject,
    refreshSessions,
    refreshMessages,
    refreshQueue,
    refreshAsk,
    renderPreferences,
    syncPreferences,
    openMergeChat,
    activeSessionId: () => activeSessionId,
  };
}
