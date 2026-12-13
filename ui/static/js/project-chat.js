import { renderRuntimeStatus, runtimeStatus } from "./runtime-status.js";
import { renderChatAnswer } from "./chat-message-format.js";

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
  let eventCursor = 0;
  let preferences = {};
  let agentCapabilities = [];
  let runnerCapabilities = [];
  let capabilitiesError = "";
  let runnerCapabilitiesError = "";
  let suggestionIndex = 0;
  const taskDraftsBySession = new Map();
  let queueItems = [];
  let queueBusy = false;
  let activeActivity = null;
  const expandedActivity = new Set();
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
  let askIndex = 0;
  let askAnswers = {};
  let askError = "";
  let askVersion = 0;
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
    queueExpanded = false;
    messageRows = [];
    setComposerValue(readComposerDraft(composerDraftKey()));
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
    if (!queueBusy || !project || !activeSessionId) return;
    const expectedProject = projectPath();
    const expectedSession = activeSessionId;
    if (runningQueuePoll?.project === expectedProject && runningQueuePoll.session === expectedSession) return;
    queuePollTimer = setTimeout(async () => {
      queuePollTimer = 0;
      if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
      const poll = { project: expectedProject, session: expectedSession };
      runningQueuePoll = poll;
      try {
        const [events] = await Promise.allSettled([refreshChatEvents(), refreshQueue(), refreshAsk()]);
        if (!queueBusy && events.status === "rejected" && projectPath() === expectedProject && activeSessionId === expectedSession) {
          await refreshMessages().catch(() => {});
        }
      } finally {
        if (runningQueuePoll === poll) runningQueuePoll = null;
        if (projectPath() === expectedProject && activeSessionId === expectedSession) scheduleQueuePoll();
      }
    }, 900);
  }

  function renderStartActions() {
    const input = byId("projectChatInput");
    const ask = byId("projectChatStartAsk");
    const skills = byId("projectChatStartSkills");
    const goal = byId("projectChatStartGoal");
    if (ask) ask.disabled = !project;
    if (skills) skills.disabled = !project || (!!input?.value.trim() && !suggestionQuery());
    if (goal) goal.disabled = !project || !runnerCapabilities.some(isGoalSuggestion);
  }

  function isGoalSuggestion(item) {
    return item.token === "@goal" && item.enabled && item.user_invocable;
  }

  function renderRunbar() {
    const bar = byId("projectChatRunbar");
    const status = byId("projectChatTurnStatus");
    const toggle = byId("projectChatQueueToggle");
    const list = byId("projectChatQueue");
    const pending = queueItems.length > 0;
    const waiting = activeAsk?.status === "waiting";
    const active = queueBusy || waiting;
    const jump = byId("projectChatJumpToAsk");
    if (jump) jump.hidden = !waiting;
    if (!pending) queueExpanded = false;
    bar.hidden = !active && !pending;
    status.hidden = !active;
    toggle.hidden = !pending;
    toggle.setAttribute("aria-expanded", String(queueExpanded));
    list.hidden = !pending || !queueExpanded;
  }

  function renderTurnState() {
    const stop = byId("projectChatStopButton");
    const sendButtons = [byId("projectChatSendButton"), byId("projectChatExpandedSend")];
    const input = byId("projectChatInput");
    if (!queueBusy) turnCancelPending = false;
    renderRunbar();
    renderChatActivity();
    if (stop) {
      stop.hidden = !queueBusy;
      stop.disabled = !project || !activeSessionId || turnCancelPending;
    }
    for (const send of sendButtons) {
      if (!send) continue;
      send.disabled = !project || !activeSessionId;
      send.setAttribute("aria-busy", String(queueBusy));
      send.textContent = queueBusy ? tr("chat.queue", "Queue") : tr("chat.send", "Send");
      if (send.id === "projectChatSendButton") {
        send.title = queueBusy ? tr("chat.queue_hint", "Queue for next turn (Ctrl+Q)") : tr("chat.send_hint", "Send message");
      }
    }
    if (input) input.disabled = !project || !activeSessionId;
    const expand = byId("projectChatExpandInput");
    if (expand) expand.disabled = !project || !activeSessionId;
    renderStartActions();
    scheduleQueuePoll();
  }

  function activityRows(details) {
    return {
      plan: Array.isArray(details?.plan) ? details.plan : [],
      tools: Array.isArray(details?.tools) ? details.tools : [],
    };
  }

  function renderActivityPanel(panel, details) {
    const { plan, tools } = activityRows(details);
    const summary = panel.querySelector("summary");
    const label = tr("chat.activity", "Agent activity");
    summary.textContent = tools.length
      ? label + " · " + trf("chat.activity_tool_count", { count: tools.length }, "{count} tools") : label;
    const content = panel.querySelector(".project-chat-activity-content");
    const sections = [
      ["plan", tr("chat.activity_plan", "Plan summary"), plan.map((row) => [row.text, row.status, []])],
      ["tools", tr("chat.activity_tools", "Tool results"), tools.map((row) => {
        const outcome = [];
        if (Number.isInteger(row.exit_code)) {
          outcome.push(trf("chat.activity_exit", { code: row.exit_code }, "Exit code {code}"));
        }
        if (row.files_changed > 0) {
          outcome.push(trf("chat.activity_files", { count: row.files_changed }, "{count} files changed"));
        }
        return [row.name, row.status, outcome];
      })],
    ];
    const statusLabels = {
      pending: tr("chat.activity_pending", "Pending"),
      in_progress: tr("chat.activity_running", "Running"),
      completed: tr("chat.activity_completed", "Completed"),
      failed: tr("chat.activity_failed", "Failed"),
    };
    const empty = tr("chat.activity_waiting", "Waiting for a published plan or tool activity.");
    const noPlan = tr("chat.activity_no_plan", "The Agent has not published a plan.");
    const snapshot = JSON.stringify([sections, statusLabels, empty, noPlan]);
    if (panel.dataset.snapshot === snapshot) return;
    panel.dataset.snapshot = snapshot;
    content.replaceChildren();
    if (!plan.length && tools.length) {
      const note = document.createElement("p");
      note.textContent = noPlan;
      content.append(note);
    }
    for (const [kind, title, rows] of sections) {
      if (!rows.length) continue;
      const heading = document.createElement("strong");
      heading.textContent = title;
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
      content.append(heading, list);
    }
    if (!content.childElementCount) content.textContent = empty;
  }

  function rememberActivityExpansion(panel, turn) {
    if (panel.open) expandedActivity.add(turn);
    else expandedActivity.delete(turn);
  }

  function addCompletedActivity(message, item) {
    if (!message.activity) return;
    const panel = document.createElement("details");
    panel.className = "project-chat-activity";
    panel.append(document.createElement("summary"));
    const content = document.createElement("div");
    content.className = "project-chat-activity-content";
    panel.append(content);
    const turn = message.turn_id || message.message_id;
    panel.open = expandedActivity.has(turn);
    panel.ontoggle = () => rememberActivityExpansion(panel, turn);
    renderActivityPanel(panel, message.activity);
    item.append(panel);
  }

  function renderChatActivity() {
    let activity = queueBusy && activeActivity?.project === projectPath()
      && activeActivity.session === activeSessionId ? activeActivity : null;
    if (activity?.turn && messageRows.some((row) => row.role === "assistant" && row.turn_id === activity.turn)) {
      activity = null;
    }
    const waiting = activeAsk?.status === "waiting";
    const badge = byId("projectChatStatusBadge");
    if (badge) renderRuntimeStatus(badge, runtimeStatus(waiting ? "waiting_answer" : "running"), tr);
    const detail = byId("projectChatTurnDetail");
    if (detail) {
      detail.textContent = waiting ? ""
        : activity?.tool
        ? trf("chat.turn_using_tool", { tool: activity.tool }, "Agent is using {tool}")
        : activity?.phase === "thinking"
        ? tr("chat.turn_thinking", "Agent is analyzing the question")
        : activity?.text
        ? tr("chat.turn_responding", "Agent is writing a reply")
        : "";
    }
    const panel = byId("projectChatLiveActivity");
    if (panel) {
      const turn = activity?.turn || "";
      if (panel.dataset.turn !== turn) {
        panel.dataset.turn = turn;
        panel.open = expandedActivity.has(turn);
      }
      panel.ontoggle = () => rememberActivityExpansion(panel, panel.dataset.turn || "");
      panel.hidden = !activity;
      if (activity) renderActivityPanel(panel, activity.details);
    }
    const liveReply = byId("projectChatLiveReply");
    const liveReplyText = byId("projectChatLiveReplyText");
    if (liveReply && liveReplyText) {
      const preview = activity?.text || "";
      const source = preview.trimStart();
      // The reserved question envelope is rendered as a form when the turn returns.
      const isAsk = /^\x60{3}chat_ask\b/i.test(source) || /^(?:\x60{3}json[^\S\n]*\n\s*)?\{\s*"type"\s*:\s*"chat_ask"/i.test(source);
      const text = isAsk ? "" : preview;
      liveReply.hidden = !text;
      if (liveReplyText.dataset.source !== text) {
        const history = byId("projectChatMessages");
        const follow = history && history.scrollHeight - history.scrollTop - history.clientHeight < 96;
        liveReplyText.dataset.source = text;
        renderChatAnswer(liveReplyText, text);
        if (!liveReply.hidden && follow) history.scrollTop = history.scrollHeight;
      }
    }
  }

  function renderQueue() {
    const list = byId("projectChatQueueList");
    const count = byId("projectChatQueueCount");
    if (!list || !count) return;
    count.textContent = String(queueItems.length);
    renderRunbar();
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
    queueItems = Array.isArray(data.items) ? data.items : [];
    if (editingQueueId && !queueItems.some((item) => item.queue_item_id === editingQueueId)) {
      editingQueueId = "";
      editingQueueValue = "";
      editingQueueError = "";
    }
    queueBusy = !!data.busy;
    activeActivity = queueBusy && data.activity ? {
      project: projectPath(),
      session: activeSessionId,
      turn: String(data.dispatching?.turn_id || ""),
      text: String(data.activity.text || ""),
      tool: String(data.activity.tool || ""),
      phase: String(data.activity.phase || ""),
      details: data.activity.details,
    } : null;
    renderQueue();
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
    const data = await api(
      "/api/chat/queue?project=" + encodeURIComponent(path) +
      "&session_id=" + encodeURIComponent(expectedSession),
      { timeoutMs: 15000 }
    );
    if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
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
      select.innerHTML = "";
      for (const session of sessions) {
        const option = document.createElement("option");
        option.value = session.session_id;
        option.textContent = session.title || "New Chat";
        option.title = option.textContent;
        select.appendChild(option);
      }
      if (activeSessionId) select.value = activeSessionId;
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
    create.className = "primary";
    create.textContent = tr("chat.create_task", "Create Task");
    create.onclick = () => void createTaskFromDraft(entry.draft_id, create);
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.textContent = tr("chat.dismiss", "Dismiss");
    dismiss.onclick = () => void dismissTaskDraft(entry.draft_id);
    actions.append(edit, create, dismiss);
    card.append(head, items, actions);
    root.insertBefore(card, before);
  }

  function currentAskQuestion() {
    const questions = Array.isArray(activeAsk?.questions) ? activeAsk.questions : [];
    return questions[askIndex] || null;
  }

  function askAnswerValid(question) {
    if (!question) return false;
    const value = askAnswers[question.question_id];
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

  function renderAskCard(root) {
    if (!activeAsk || activeAsk.status !== "waiting") return;
    const questions = Array.isArray(activeAsk.questions) ? activeAsk.questions : [];
    const question = currentAskQuestion();
    if (!question) return;

    const card = document.createElement("article");
    card.className = "message project-chat-message assistant project-chat-ask";
    card.dataset.askId = activeAsk.ask_id;
    card.dataset.questionId = question.question_id;
    card.dataset.questionKind = question.kind;

    const head = document.createElement("div");
    head.className = "project-chat-ask-head";
    const heading = document.createElement("div");
    const badge = document.createElement("small");
    badge.textContent = tr("chat.ask_heading", "Your answer is needed");
    const title = document.createElement("strong");
    title.textContent = String(question.header || "Question");
    heading.append(badge, title);
    head.append(heading);
    if (questions.length > 1) {
      const progress = document.createElement("span");
      progress.textContent = String(askIndex + 1) + " / " + String(questions.length);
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
    if (question.kind === "multi_choice") {
      const selected = askAnswers[question.question_id];
      const values = Array.isArray(selected?.values) ? selected.values : [];
      for (const option of (Array.isArray(question.options) ? question.options : [])) {
        const button = askOption(option.label || option.value, option.description, values.includes(option.value), () => {
          const current = askAnswers[question.question_id];
          const nextValues = Array.isArray(current?.values) ? current.values.slice() : [];
          const index = nextValues.indexOf(option.value);
          if (index >= 0) nextValues.splice(index, 1);
          else nextValues.push(option.value);
          askAnswers = {
            ...askAnswers,
            [question.question_id]: {
              values: nextValues,
              ...(String(current?.other || "").trim() ? { other: String(current.other) } : {}),
            },
          };
          askError = "";
          renderMessages();
        });
        body.appendChild(button);
      }
      const other = askOption(
        tr("chat.ask_other", "Other / custom answer"),
        "",
        !!(selected && typeof selected === "object" && "other" in selected),
        () => {
          const current = askAnswers[question.question_id];
          askAnswers = {
            ...askAnswers,
            [question.question_id]: {
              values: Array.isArray(current?.values) ? current.values.slice() : [],
              other: String(current?.other || ""),
            },
          };
          askError = "";
          renderMessages();
        }
      );
      body.appendChild(other);
      if (selected && typeof selected === "object" && "other" in selected) {
        const custom = document.createElement("textarea");
        custom.className = "project-chat-ask-input";
        custom.rows = 2;
        custom.placeholder = tr("chat.ask_other_placeholder", "Type another answer…");
        custom.setAttribute("aria-label", tr("chat.ask_custom_answer", "Custom answer"));
        custom.value = String(selected.other || "");
        custom.oninput = () => {
          askAnswers = {
            ...askAnswers,
            [question.question_id]: {
              values: Array.isArray(selected?.values) ? selected.values.slice() : [],
              other: custom.value,
            },
          };
          askError = "";
          const next = card.querySelector(".project-chat-ask-primary");
          if (next) next.disabled = !askAnswerValid(question);
        };
        body.appendChild(custom);
        requestAnimationFrame(() => custom.focus());
      }
    } else if (question.kind === "choice") {
      const selected = askAnswers[question.question_id];
      for (const option of (Array.isArray(question.options) ? question.options : [])) {
        const button = askOption(option.label || option.value, option.description, selected?.value === option.value, () => {
          askAnswers = { ...askAnswers, [question.question_id]: { value: option.value } };
          askError = "";
          renderMessages();
        });
        body.appendChild(button);
      }
      const other = askOption(
        tr("chat.ask_other", "Other / custom answer"),
        "",
        !!(selected && typeof selected === "object" && "other" in selected),
        () => {
          const current = askAnswers[question.question_id];
          const keep = current && typeof current === "object" && "other" in current ? String(current.other || "") : "";
          askAnswers = { ...askAnswers, [question.question_id]: { other: keep } };
          askError = "";
          renderMessages();
        }
      );
      body.appendChild(other);
      if (selected && typeof selected === "object" && "other" in selected) {
        const custom = document.createElement("textarea");
        custom.className = "project-chat-ask-input";
        custom.rows = 2;
        custom.placeholder = tr("chat.ask_answer_placeholder", "Type your answer…");
        custom.setAttribute("aria-label", tr("chat.ask_custom_answer", "Custom answer"));
        custom.value = String(selected.other || "");
        custom.oninput = () => {
          askAnswers = { ...askAnswers, [question.question_id]: { other: custom.value } };
          askError = "";
          const next = card.querySelector(".project-chat-ask-primary");
          if (next) next.disabled = !askAnswerValid(question);
        };
        body.appendChild(custom);
        requestAnimationFrame(() => custom.focus());
      }
    } else {
      const input = document.createElement("textarea");
      input.className = "project-chat-ask-input";
      input.rows = 3;
      input.placeholder = tr("chat.ask_answer_placeholder", "Type your answer…");
      input.setAttribute("aria-label", tr("chat.ask_text_answer", "Ask text answer"));
      input.value = String(askAnswers[question.question_id] || "");
      input.oninput = () => {
        askAnswers = { ...askAnswers, [question.question_id]: input.value };
        askError = "";
        const next = card.querySelector(".project-chat-ask-primary");
        if (next) next.disabled = !askAnswerValid(question);
      };
      body.appendChild(input);
    }

    if (askError) {
      const error = document.createElement("div");
      error.className = "project-chat-ask-error";
      error.textContent = askError;
      body.appendChild(error);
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
    next.textContent = askIndex + 1 === questions.length ? tr("chat.ask_submit", "Submit") : tr("chat.ask_next", "Next");
    next.disabled = !askAnswerValid(question);
    next.onclick = () => {
      if (!askAnswerValid(question)) {
        askError = tr("chat.ask_required", "Answer this question before continuing.");
        renderMessages();
        return;
      }
      if (askIndex + 1 < questions.length) {
        askIndex += 1;
        askError = "";
        renderMessages();
        return;
      }
      void submitAsk();
    };
    actions.append(cancel);
    if (askIndex > 0) {
      const back = document.createElement("button");
      back.type = "button";
      back.textContent = tr("chat.ask_back", "Previous question");
      back.onclick = () => {
        askIndex -= 1;
        askError = "";
        renderMessages();
      };
      actions.append(back);
    }
    actions.append(next);
    card.append(head, prompt, body, actions);
    root.appendChild(card);
  }

  function applyAskState(data = {}) {
    const next = data?.ask && data.ask.status === "waiting" ? data.ask : null;
    if (next?.ask_id === activeAsk?.ask_id) return;
    askVersion += 1;
    askIndex = 0;
    askAnswers = {};
    askError = "";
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

  async function submitAsk() {
    const path = projectPath();
    const session = activeSessionId;
    const ask = activeAsk;
    if (!path || !session || !ask) return;
    try {
      const data = await api("/api/chat/ask/submit", {
        method: "POST",
        body: JSON.stringify({
          project: path,
          session_id: session,
          ask_id: ask.ask_id,
          answers: askAnswers,
          request_id: requestId(),
        }),
      });
      if (projectPath() !== path || activeSessionId !== session || activeAsk?.ask_id !== ask.ask_id) return;
      applyAskState(data);
      applyQueueState(data);
      await Promise.all([refreshMessages(), refreshQueue()]);
      showToast?.("Answer submitted");
    } catch (error) {
      askError = String(error?.message || "Ask submit failed");
      renderMessages();
      showError?.(error.message, "Ask submit failed");
    }
  }

  async function cancelAsk() {
    const path = projectPath();
    const session = activeSessionId;
    const ask = activeAsk;
    if (!path || !session || !ask) return;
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
      askError = String(error?.message || "Ask cancel failed");
      renderMessages();
      showError?.(error.message, "Ask cancel failed");
    }
  }

  function renderMessages(rows = messageRows, { preserveAsk = false } = {}) {
    messageRows = Array.isArray(rows) ? rows : [];
    const root = byId("projectChatMessages");
    const empty = byId("projectChatEmptyMessages");
    if (!root || !empty) return;
    const existingAsk = root.querySelector(".project-chat-ask");
    const askCard = preserveAsk && existingAsk?.dataset.askId === activeAsk?.ask_id ? existingAsk : null;
    root.querySelectorAll(".project-chat-message").forEach((node) => {
      if (node !== askCard) node.remove();
    });
    const drafts = activeDrafts();
    const liveActivity = byId("projectChatLiveActivity");
    empty.hidden = messageRows.length > 0 || drafts.length > 0 || !!activeAsk;
    for (const message of messageRows) {
      const item = document.createElement("article");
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
      item.append(body);
      root.insertBefore(item, liveActivity || askCard);
    }
    for (const draft of drafts) renderTaskDraftCard(draft, root, askCard);
    if (!askCard) renderAskCard(root);
    renderChatActivity();
    if (!askCard) {
      const nextAsk = root.querySelector(".project-chat-ask");
      const sameQuestion = nextAsk && existingAsk?.dataset.askId === nextAsk.dataset.askId
        && existingAsk.dataset.questionId === nextAsk.dataset.questionId;
      if (!sameQuestion) requestAnimationFrame(() => {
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
    const data = await api(
      "/api/chat/messages?project=" + encodeURIComponent(path) +
      "&session_id=" + encodeURIComponent(expectedSession),
      { timeoutMs: 15000 }
    );
    if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
    const rows = Array.isArray(data.messages) ? data.messages : [];
    if (!activeAsk || JSON.stringify(rows) !== JSON.stringify(messageRows)) renderMessages(rows, { preserveAsk: true });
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
    root.appendChild(item);
    requestAnimationFrame(() => { root.scrollTop = root.scrollHeight; });
  }

  function taskCommand(text) {
    const match = String(text || "").match(/^@(task|task-single|task-list)(?:\s+([\s\S]*))?$/i);
    if (!match) return null;
    const mode = match[1].toLowerCase() === "task-single"
      ? "single"
      : match[1].toLowerCase() === "task-list"
        ? "list"
        : "auto";
    return { mode, spec: String(match[2] || "").trim(), token: "@" + match[1].toLowerCase() };
  }

  function goalCommand(text) {
    const match = String(text || "").match(/^@goal(?:\s+([\s\S]*))?$/i);
    if (!match) return null;
    return { spec: String(match[1] || "").trim() };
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
      if (projectPath() === path && activeSessionId === viewSession) await refreshMessages();
    } catch (error) {
      showError?.(error.message, "Dismiss TaskDraft failed");
    }
  }

  async function createTaskFromDraft(draftId, returnFocus = null) {
    const path = projectPath();
    const viewSession = activeSessionId;
    if (!path || !viewSession) return;
    const entry = findTaskDraft(viewSession, draftId);
    if (!entry) {
      showError?.("TaskDraft is no longer available in this Chat.", "Create Task failed");
      return;
    }
    const ownerSession = String(entry.session_id || viewSession || "");
    if (!ownerSession) return;
    try {
      const task = await api("/api/tasks/create-from-draft", {
        method: "POST",
        body: JSON.stringify({
          project: path,
          session_id: ownerSession,
          draft_id: entry.draft_id,
          request_id: "create-" + entry.draft_id,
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
      if (projectPath() !== path || activeSessionId !== viewSession) return;
      await refreshMessages();
      showToast?.("Task created · New · " + String(task.title || task.task_id || ""));
      openTask?.(task, { returnFocus, workflows: settingsCatalog.workflows });
    } catch (error) {
      showError?.(error.message, "Create Task failed");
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

  async function runGoal(command, returnFocus = null) {
    if (!command.spec) {
      showError?.("Usage: @goal <spec>", "Goal spec required");
      return;
    }
    const path = projectPath();
    if (!path) return;
    const task = await api("/api/tasks/goal", {
      method: "POST",
      body: JSON.stringify({
        project: path,
        spec: command.spec,
        request_id: requestId(),
      }),
    });
    if (projectPath() !== path) return;
    if (task.goal_run_started) {
      showToast?.("Goal started · Ongoing · " + String(task.title || task.task_id || ""));
    } else {
      showError?.(
        task.goal_run_error || "Task was created but Runner did not start.",
        "Goal created · Run needs attention",
      );
    }
    openTask?.(task, { returnFocus, workflows: settingsCatalog.workflows });
  }

  async function generateTaskDraft(command) {
    if (!command.spec) {
      showError?.("Usage: " + command.token + " <spec>", "TaskDraft spec required");
      return;
    }
    const path = projectPath();
    const session = activeSessionId;
    const data = await api("/api/chat/task-draft", {
      method: "POST",
      body: JSON.stringify({
        project: path,
        session_id: session,
        mode: command.mode,
        spec: command.spec,
        request_id: requestId(),
      }),
    });
    if (projectPath() !== path || activeSessionId !== session) return;
    const rows = [...activeDrafts(), data];
    taskDraftsBySession.set(session, rows);
    await refreshMessages();
  }

  async function sendMessage() {
    const input = byId("projectChatInput");
    const draft = String(input?.value || "");
    const text = draft.trim();
    if (!project || !activeSessionId || !text) return;
    const command = taskCommand(text);
    const goal = goalCommand(text);
    const askDemo = /^@ask-demo\s*$/i.test(text);
    if (goal && !goal.spec) {
      showError?.("Usage: @goal <spec>", "Goal spec required");
      return;
    }
    const draftKey = composerDraftKey();
    setComposerExpanded(false);
    setComposerValue("");
    const clearedAt = composerRevision;
    const restoreDraft = () => {
      if (composerRevision === clearedAt && composerDraftKey() === draftKey) setComposerValue(draft);
    };
    if (goal) {
      try {
        await runGoal(goal, input);
      } catch (error) {
        restoreDraft();
        showError?.(error.message, "Start Goal failed");
      } finally {
        input?.focus();
      }
      return;
    }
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
        showError?.(error.message, "TaskDraft generation failed");
      } finally {
        input?.focus();
      }
      return;
    }

    const expectedProject = projectPath();
    const expectedSession = activeSessionId;
    renderPendingUser(text);
    queueBusy = true;
    renderTurnState();
    try {
      const data = await api("/api/chat/turn", {
        method: "POST",
        body: JSON.stringify({
          project: expectedProject,
          session_id: expectedSession,
          message: text,
          request_id: requestId(),
        }),
      });
      if (projectPath() !== expectedProject || activeSessionId !== expectedSession) return;
      applyQueueState(data);
      await Promise.all([refreshMessages(), refreshAsk()]);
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
    expandedActivity.clear();
    messageRows = [];
    activeAsk = null;
    askIndex = 0;
    askAnswers = {};
    askError = "";
    renderPreferences();
    void Promise.all([
      refreshSettingsCatalog(),
      refreshAgentCapabilities(),
      refreshRunnerCapabilities(),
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
    renderRunbar();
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
  byId("projectChatSendButton")?.addEventListener("click", () => void sendMessage());
  byId("projectChatExpandedSend")?.addEventListener("click", () => void sendMessage());
  byId("projectChatExpandInput")?.addEventListener("click", () => setComposerExpanded(true));
  byId("projectChatCollapseInput")?.addEventListener("click", () => setComposerExpanded(false));
  byId("projectChatExpandedEditor")?.addEventListener("cancel", (event) => {
    event.preventDefault();
    setComposerExpanded(false);
  });
  byId("projectChatStopButton")?.addEventListener("click", () => void cancelTurn());
  byId("projectChatJumpToAsk")?.addEventListener("click", () => {
    const question = byId("projectChatMessages")?.querySelector(".project-chat-ask-prompt");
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
  byId("projectChatStartGoal")?.addEventListener("click", () => {
    const goal = runnerCapabilities.find(isGoalSuggestion);
    const input = byId("projectChatInput");
    if (!goal || !input || input.disabled) return;
    const draft = suggestionQuery() ? "" : input.value.trimStart();
    if (!/^@goal(?:\s|$)/i.test(draft)) {
      acceptSuggestion(goal);
      input.value += draft;
      input.dispatchEvent(new Event("input"));
    }
    input.focus();
  });
  byId("projectChatInput")?.addEventListener("input", (event) => {
    composerRevision += 1;
    saveComposerDraft(composerDraftKey(), event.currentTarget.value);
    if (!byId("projectChatExpandedEditor")?.open) {
      autosizeTextarea?.(event.currentTarget, { minHeight: 44, maxHeight: 180 });
    }
    suggestionIndex = 0;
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
    if (event.key === "ArrowUp" && !event.isComposing && !event.shiftKey && !event.ctrlKey
      && !event.metaKey && !event.altKey && !event.currentTarget.value.trim()) {
      const previous = messageRows.findLast((message) => message.role === "user" && message.content?.trim());
      if (previous) {
        event.preventDefault();
        setComposerValue(previous.content);
        const end = event.currentTarget.value.length;
        event.currentTarget.setSelectionRange(end, end);
      }
      return;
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
    renderMessages();
  });

  return {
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
