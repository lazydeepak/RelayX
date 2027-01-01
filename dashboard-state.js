// Shared dashboard state and cross-domain helpers.
// Classic scripts share the page global lexical scope.


const $ = (id) => document.getElementById(id);

let csrf = '';

let dirty = false;

let refreshing = false;

let refreshPending = false;

let previewProjects = [];

let selectedProjectId = null;

let projectDraft = false;

let previewSeeded = false;

let requestBusy = false;

let __postBusyCount = 0;

let csrfPromise = null;

let projectEditing = false;

let focusAfterPost = null;

let lastPostError = null;

let cardBusy = {};

let selectSeq = 0;

let engineState = {};

let pairEngineState = {};

let cockpitPairId = null;

let engineBehaviorState = {};

let cockpitPairPrefs = {};

let lastStatusNowText = '';

let transportSnapshot = null;

let transportBootId = null;

let transportSnapshotSeq = null;

let transportAcceptedAtMs = 0;

let cardExpandedPrefs = {};

let configMounts = {};

let configMountStamps = {};

let projectActivityCache = {};

let navView = 'all';

let displayMode = 'list';

let sortMode = 'lifecycle';

let searchText = '';

let pinnedProjects = {};

let cardSubtabPrefs = {};

let sidebarCollapsed = false;

let pairDrawerCollapsed = false;

let sidebarQuery = '';

let sidebarProjectsSignature = '';

let pageView = 'overview';

let sidebarCollapsedGroups = {};

let lastStatusAt = Date.now();

let activityTabInitialized = false;

let activityTab = 'configuration';

const activityTabStorageKey = 'tb-activity-tab';

let topbarSearchIndex = -1;

let topbarSearchShown = [];

const TRANSPORT_OP_LABELS = { submit: 'Submit', refresh: 'Refresh', verify: 'Verify receipt', reopen: 'Reopen tab', open: 'Open tab', extract: 'Extract', readiness: 'Readiness', title: 'Title', draft: 'Draft', receipt: 'Receipt', 'tab-open': 'Open tab', 'tab-state': 'Tab state' };

const TRANSPORT_STAGE_LABELS = { queued: 'Queued', executing: 'Executing', resolving: 'Resolving tab', focusing: 'Focusing tab', refreshing: 'Refreshing', readiness: 'Checking readiness', feeding: 'Feeding payload', verifying: 'Verifying receipt', terminating: 'Terminating' };

const TRANSPORT_OUTCOME_LABELS = { deferred: 'Deferred (not sent)', completed: 'Completed (non-delivery)', confirmed: 'Confirmed delivery', uncertain: 'Uncertain delivery', timeout: 'Timed out', cancelled: 'Cancelled' };

let agentPromptsLoaded = false;

let agentRuntimeInfo = null;

const AGENT_CATALOG = [
  { id: 'chatgpt', name: 'ChatGPT', status: 'active', summary: 'Browser automation via Chrome for Planner or Worker turns.' },
  { id: 'opencode', name: 'OpenCode', status: 'active', summary: 'Local CLI/server sessions with per-slot model overrides and Recovery Agent.', actionLabel: 'AI Models', actionTab: 'models' },
  { id: 'vscode', name: 'VS Code', status: 'planned', summary: 'IDE extension/session adapter not wired in backend yet.' },
  { id: 'claude', name: 'Claude', status: 'planned', summary: 'Direct Claude adapter not wired in backend yet. Use OpenCode model override for Claude models today.' },
  { id: 'antigravity', name: 'Antigravity', status: 'planned', summary: 'Antigravity adapter not wired in backend yet.' },
  { id: 'gemini', name: 'Gemini', status: 'planned', summary: 'Direct Gemini adapter not wired in backend yet. Use OpenCode model override for Gemini models today.' },
];

let modelFallbackEnabled = false;

let modelRanking = [];

let modelRankingDirty = false;

let modelFallbackDirty = false;

let modelTestSessionDirty = false;

let availableOpencodeModels = [];

let modelSyncBusy = false;

let modelTestResults = {};

let modelTestSessions = [];

let modelTestSessionsLoaded = false;

let modelTestSessionsBusy = false;

let recoveryAgentSession = '';

let recoverySessionDirty = false;

let recoveryAgentSessions = [];

let recoveryAgentSessionsLoaded = false;

let recoveryAgentSessionsBusy = false;

let recoveryAgentSessionsError = '';

let engineBehaviorFormDirty = false;

let devProjectNames = [];

let devProjectsLoaded = false;

let draftEdits = {};

let sessionCache = {};

let sessionQueries = {};

let sessionAllMode = {};

let sessionLoading = {};

let funnelCollapsed = {};

let sessionTried = {};

let projectNotes = {};

let lastEditedProjectId = null;

let editingPairId = null;

let bindingDrawerProjectId = null;

let bindingDrawerPairId = null;

let bindingDrawerReturnFocusEl = null;

let bindingDrawerPaintSessions = null;

let addProjectReturnFocus = null;

let stopAllBusy = false;

const stopProject = (id, pairId) => controlProject('stop', id, 'Stopped', pairId);

const pauseProject = (id, pairId) => controlProject('pause', id, 'Paused', pairId);

const resumeProject = (id, pairId) => controlProject('resume', id, 'Resumed', pairId);

const bindingDrawerCloseBtn = $('binding_drawer_close');

const bindingDrawerOverlayEl = $('binding_drawer_overlay');

let transportPanelHome = null;

const activityTabOrder = ['configuration'];

const startupQueueBtn = $('startup_open_queue');

const forceRestartChromeBtn = $('force_restart_chrome_btn');

const opsRefreshBtn = $('ops_refresh');


const opsEmergencyBtn = $('ops_emergency_stop');

const opsReleaseBtn = $('ops_release_emergency');

const backgroundSubmissionToggle = $('background_submission_toggle');

const backgroundMethodSelect = $('background_method');

let templateDirty = false;

let templateArmed = false;

let templateFile = null;

let templateText = '';

let templateMode = 'edit';

let templateDeleteArmed = {};

let templatePromptsLoaded = false;

const CONFIG_TABS = ['runtime', 'agents', 'models', 'data', 'templates'];

const TIMING_FIELDS = ['interval', 'planner_wait_timeout', 'receipt_timeout', 'early_diagnosis_seconds'];

const sidebarSearchInput = $('sidebar_search');

const sidebarHiddenBtn = $('sidebar_selected_hidden');

const mobilePairSelect = $('mobile_pair_select');

const cockpitStartBtn = $('cockpit_start');

const cockpitStopBtn = $('cockpit_stop');

const cockpitPauseBtn = $('cockpit_pause');

const cockpitConfigureBtn = $('cockpit_configure');

const cockpitRefreshBtn = $('cockpit_refresh');

const cockpitOpenBtn = $('cockpit_open');

const cockpitQueueBtn = $('cockpit_queue');

const transportQueueCloseBtn = $('transport_queue_close');

const transportQueueModalEl = $('transport_queue_modal');

const cockpitVerifyBtn = $('cockpit_verify');

const cockpitCopyUrlBtn = $('cockpit_copy_url');

const cockpitViewLastBtn = $('cockpit_view_lastmsg');

const cockpitFlowEl = $('cockpit_flow');

const cockpitFlowMenuEl = $('cockpit_flow_menu');

const sidebarFoldBtn = $('sidebar_fold_toggle');

let pairDrawerOverlayOpen = false;

const pairRailToggleBtn = $('pair_rail_toggle');

const mobileNavToggle = $('mobile_nav_toggle');

const sidebarScrim = $('sidebar_scrim');

const consoleSidebarEl = $('console_sidebar');

const sidebarConfigBtn = $('sidebar_configuration');

const titlebarHome = $('titlebar_home');

const sidebarReload = $('sidebar_reload');

const statusPillBtn = $('status-pill');

const titlebarAttention = $('titlebar_attention');

const topbarSearchInput = $('topbar_search');

const historyRefreshBtn = $('cockpit_history_refresh');

const configOverviewBtn = $('configuration_open_overview');

const bulkFoldProjects = (expanded) => {
  for (const proj of visibleProjectsForNav(previewProjects, projectEngineMap(), navView)) {
    cardExpandedPrefs[proj.id] = expanded;
  }
  persistUi03('tb-ui03-expanded-v2', cardExpandedPrefs);
  renderActiveOverview();
};

const loadPref = (key) => {
  try { return localStorage.getItem(key); } catch (e) { return null; }
};
const loadJsonPref = (key) => {
  try {
    const raw = loadPref(key);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch (e) { return {}; }
};
{
  const savedMode = loadPref('tb-ui03-mode');
  if (['grid', 'list', 'compact'].includes(savedMode)) displayMode = savedMode;
  const savedSort = loadPref('tb-ui03-sort');
  if (['lifecycle', 'attention', 'name'].includes(savedSort)) sortMode = savedSort;
  const savedNav = loadPref('tb-ui03-nav');
  // Running/Inactive are no longer separate nav views: normalize any
  // saved filter from the old sidebar entries back to the full list.
  if (savedNav && !['running', 'inactive'].includes(savedNav)) navView = savedNav;
  pinnedProjects = loadJsonPref('tb-ui03-pins');
  cardExpandedPrefs = loadJsonPref('tb-ui03-expanded-v2');
  cardSubtabPrefs = loadJsonPref('tb-ui03-subtabs');
  sidebarCollapsedGroups = loadJsonPref('tb-ui03-sidebar-groups');
  sidebarCollapsed = loadPref('tb-ui03-sidebar-collapsed') === '1';
  pairDrawerCollapsed = loadPref('tb-ui03-pair-drawer') === '1';
  cockpitPairPrefs = loadJsonPref('tb-ui03-cockpit-pairs');
  const savedPage = loadPref('tb-ui03-page');
  if (['overview', 'projects', 'attention', 'configuration', 'loopguard'].includes(savedPage)) pageView = savedPage;
}



function persistUi03(key, value) {
  try { localStorage.setItem(key, typeof value === 'string' ? value : JSON.stringify(value)); } catch (e) {}
}

function projectEngine(id) { return engineState[id] || null; }

function projectRunning(id) { const s = engineState[id]; return !!s && s.status === 'running'; }

function projectPaused(id) { const s = engineState[id]; return !!s && s.status === 'paused'; }

function projectBusy(id) { const s = engineState[id]; return !!s && !!s.busy; }

function projectError(id) { const s = engineState[id]; return (s && s.error) || null; }

function pairEngine(pairId) {
  return pairId ? (pairEngineState[pairId] || null) : null;
}

function isPairPaused(eng) {
  return !!eng && (eng.status === 'paused' || eng.phase === 'paused'
    || !!(eng.counters && eng.counters.paused));
}

function pairEngFor(project, pair) {
  if (!project) return null;
  if (pair && pair.id) {
    const byPair = pairEngineState[pair.id];
    if (byPair) return byPair;
    if (pair.id === project.active_pair_id) return engineState[project.id] || null;
    return null;
  }
  return engineState[project.id] || null;
}

function engineForPairByIds(projectId, pairId) {
  const project = (previewProjects || []).find((entry) => entry.id === projectId) || null;
  if (pairId) {
    const byPair = pairEngine(pairId);
    if (byPair) return byPair;
    if (project && pairId === project.active_pair_id) return engineState[projectId] || null;
    return null;
  }
  return engineState[projectId] || null;
}

function projectPairEngines(project) {
  const out = {};
  for (const pair of (project.pairs_raw || [])) {
    if (!pairConfigured(pair)) continue;
    const eng = pairEngFor(project, pair);
    if (eng) out[pair.id] = eng;
  }
  if (!Object.keys(out).length) {
    const legacy = engineState[project.id];
    if (legacy) out[project.active_pair_id || ''] = legacy;
  }
  return out;
}

function projectRunningPairCount(project) {
  return Object.values(projectPairEngines(project))
    .filter((eng) => eng.status === 'running' || eng.status === 'starting').length;
}

function projectEngineMap() {
  const map = {};
  for (const project of (previewProjects || [])) {
    const list = Object.values(projectPairEngines(project));
    const activePair = (project.pairs_raw || []).find((entry) => entry.id === project.active_pair_id) || null;
    const base = pairEngFor(project, activePair)
      || list.find((eng) => eng.status === 'running')
      || list.find(isPairPaused)
      || list[0] || engineState[project.id] || null;
    if (!base) continue;
    const running = list.find((eng) => eng.status === 'running' || eng.status === 'starting');
    const paused = list.find((eng) => isPairPaused(eng));
    map[project.id] = { ...base,
      status: running ? running.status : (paused ? 'paused' : base.status),
      error: base.error || (list.find((eng) => eng.error) || {}).error || null,
      unresolved: list.some((eng) => eng.unresolved),
      recovery_open: list.reduce((sum, eng) => sum + (eng.recovery_open || 0), 0) };
  }
  return map;
}

function pairPayload(projectId, pairId) {
  const payload = { project_id: projectId };
  if (pairId) payload.pair_id = pairId;
  return payload;
}

function localTimestamp(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})/.exec(value || '');
  if (!match) return null;
  const [, year, month, day, hour, minute, second] = match.map(Number);
  return new Date(year, month - 1, day, hour, minute, second).getTime();
}

function formatElapsed(seconds) {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainder = seconds % 60;
  return [hours, minutes, remainder].map((part) => String(part).padStart(2, '0')).join(':');
}

function formatDurationHMS(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return 'Unknown';
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const remainder = total % 60;
  return [hours, minutes, remainder].map((part) => String(part).padStart(2, '0')).join(':');
}

function projectAttention(eng) {
  return !!(eng && (eng.error || eng.unresolved || (eng.recovery_open || 0) > 0
    || (eng.worker_observation && eng.worker_observation.pending_question)));
}

function aggregateProjectCounts(engines) {
  const counts = { running: 0, paused: 0, stopped: 0, attention: 0, total: 0 };
  for (const eng of Object.values(engines || {})) {
    counts.total += 1;
    if (eng && eng.status === 'running') counts.running += 1;
    else if (eng && eng.status === 'paused') counts.paused += 1;
    else counts.stopped += 1;
    if (projectAttention(eng)) counts.attention += 1;
  }
  return counts;
}

function activeOverviewProjects(projects, engines) {
  return (projects || []).filter((project) => {
    const eng = (engines || {})[project.id];
    if (!eng) return false;
    return ['running', 'paused', 'starting'].includes(eng.status) || projectAttention(eng);
  });
}

function projectLifecycleRank(status) {
  return { running: 0, starting: 1, paused: 2, stopped: 3 }[status] ?? 4;
}

function recoveryAge(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  if (value < 90) return `${Math.round(value)}s ago`;
  if (value < 5400) return `${Math.round(value / 60)}m ago`;
  return `${Math.round(value / 3600)}h ago`;
}

function updateText(id, value) {
  const element = $(id);
  if (element && element.textContent !== value) element.textContent = value;
}

function storedActivityTab() {
  try {
    const value = window.localStorage.getItem(activityTabStorageKey);
    return ['recovery', 'journal', 'projects', 'configuration'].includes(value) ? value : null;
  } catch (error) { return null; }
}

function render(data) {
  lastStatusAt = Date.now();
  const active = data.status === 'running';
  const starting = data.status === 'starting';
  document.body.classList.toggle('relay-running', active);
  document.body.classList.toggle('relay-starting', starting);
  const turn = data.turn || {};
  const pending = data.pending;
  if (data.settings) {
    // Projects own three fixed pair slots; the list shows the current pair.
    previewProjects = (data.projects || []).map((p) => {
      const pairs = p.pairs || [];
      const activePair = pairs.find((x) => x.id === p.active_pair_id)
        || pairs.find((x) => x.slot === 'development') || pairs[0] || {};
      return {id:p.id,name:p.name,
        planner:activePair.planner_url || '', worker:activePair.worker_session || '',
        auto_resume:!!p.auto_resume, detail:(p.detail || {}),
        pairTitle:activePair.title || activePair.conversation_title || null, pair_name:activePair.name || null,
        active_pair_id:p.active_pair_id || activePair.id || null,
        active_slot:activePair.slot || null, pairs_raw:pairs,
        archived_pairs:Array.isArray(p.archived_pairs) ? p.archived_pairs : []};
    });
    selectedProjectId = data.selected_project_id || null;
    engineState = data.engines || {};
    pairEngineState = data.pair_engines || {};
    previewSeeded = true;
    renderProjects();
  }
  const acceptedTransport = acceptTransportSnapshot(
    { boot_id: transportBootId, seq: transportSnapshotSeq, acceptedAtMs: transportAcceptedAtMs },
    data.transport, Date.now());
  if (acceptedTransport.accepted) {
    transportSnapshot = data.transport;
    transportBootId = acceptedTransport.prev.boot_id;
    transportSnapshotSeq = acceptedTransport.prev.seq;
    transportAcceptedAtMs = acceptedTransport.prev.acceptedAtMs;
  }
  renderActiveOverview();
  const transportModalEl = $('transport_queue_modal');
  if (pageView === 'configuration' || (transportModalEl && transportModalEl.hidden === false)) renderTransportPanel();
  if (pageView === 'loopguard' && typeof renderLoopguardPage === 'function') renderLoopguardPage();
  const phase = inferPhase(data);
  const held = data.unresolved && typeof data.unresolved === 'object' ? data.unresolved : null;
  const directionLabel = (direction) => direction === 'planner_to_worker' ? 'Planner → Worker' : direction === 'worker_to_planner' ? 'Worker → Planner' : direction === 'terminalbot_to_planner' ? 'RelayX → Planner' : 'Unknown';
  $('status').textContent = starting ? 'Starting…' : active ? 'Running' : 'Stopped';
  $('status').className = 'value ' + (starting ? 'state' : active ? 'ok' : 'state');
  $('health').textContent = starting ? 'Start is in progress: verifying the Planner tab and Worker session before the relay loop begins.' : active ? 'Live ChatGPT/OpenCode messaging is enabled.' : 'Automation does not start automatically.';
  const aggregateNow = Object.keys(pairEngineState).length
    ? aggregateProjectCounts(pairEngineState) : aggregateProjectCounts(engineState);
  const healthAttention = aggregateNow.attention > 0 || !!held;
  $('health_state').textContent = data.error ? 'Error' : healthAttention ? 'Connected · attention required' : 'Connected';
  $('health_state').className = `health-state ${data.error ? 'error' : healthAttention ? 'warn' : 'ok'}`;
  $('errors').textContent = data.error || 'No current runtime error';
  $('errors').className = 'value ' + (data.error ? 'error' : '');
  if (!recoverySessionDirty) recoveryAgentSession = data.master_worker_session || '';
  if (typeof renderRecoverySessionOptions === 'function') renderRecoverySessionOptions();
  $('master_status').textContent = data.master_worker_session
    ? `Recovery Agent (existing session): ${data.master_worker_session} · approved stop: ${data.master_approved_stop ? 'yes' : 'no'}`
    : 'Recovery Agent not configured.';
  const backgroundToggle = $('background_submission_toggle');
  if (backgroundToggle) {
    const view = backgroundSubmissionView(data);
    backgroundToggle.setAttribute('aria-checked', String(view.on));
    const backgroundState = backgroundToggle.querySelector('.toggle-state');
    if (backgroundState) backgroundState.textContent = view.state;
    const backgroundStatus = $('background_submission_status');
    if (backgroundStatus) backgroundStatus.textContent = view.effective;
    const backgroundMethodSelect = $('background_method');
    if (backgroundMethodSelect) {
      const methodView = backgroundMethodView(data);
      backgroundMethodSelect.value = methodView.method;
      const methodStatus = $('background_method_status');
      if (methodStatus) methodStatus.textContent = methodView.effective;
    }
  }
  const tq = data.transport_queue_tuning || null;
  if (tq) {
    const coalesceToggle = $('transport_coalesce_toggle');
    if (coalesceToggle && document.activeElement !== coalesceToggle) {
      coalesceToggle.setAttribute('aria-checked', String(!!tq.coalesce_duplicates));
      const coalesceState = coalesceToggle.querySelector('.toggle-state');
      if (coalesceState) coalesceState.textContent = tq.coalesce_duplicates ? 'On' : 'Off';
    }
    const setTqInput = (id, value) => {
      const el = $(id);
      if (el && document.activeElement !== el && value != null) el.value = value;
    };
    setTqInput('transport_max_waiters', tq.max_waiters_per_project);
    setTqInput('transport_excessive_wait', tq.excessive_wait_seconds);
    setTqInput('transport_hold_timeout', tq.hold_timeout_seconds);
    setTqInput('transport_terminating_grace', tq.terminating_grace_seconds);
    const tqStatus = $('transport_queue_status');
    if (tqStatus) {
      tqStatus.textContent = `Effective: max queued per project ${tq.max_waiters_per_project} · hold ${tq.hold_timeout_seconds}s · grace ${tq.terminating_grace_seconds}s · excessive ${tq.excessive_wait_seconds}s · coalesce ${tq.coalesce_duplicates ? 'on' : 'off'}`;
    }
    const tqDefaultInfo = $('transport_queue_default_info');
    if (tqDefaultInfo) {
      const tqDefault = data.transport_queue_default || null;
      tqDefaultInfo.textContent = tqDefault
        ? `Reset target: your saved default (${tqDefault.saved_at ? new Date(tqDefault.saved_at * 1000).toLocaleString() : 'saved'})`
        : 'Reset target: factory defaults';
    }
  }
  const eb = data.engine_behavior || null;
  if (eb) {
    engineBehaviorState = eb;
    const setEbToggle = (id, on) => {
      const el = $(id);
      if (!el || document.activeElement === el) return;
      el.setAttribute('aria-checked', String(!!on));
      const st = typeof el.querySelector === 'function' ? el.querySelector('.toggle-state') : null;
      if (st) st.textContent = on ? 'On' : 'Off';
    };
    const setEbInput = (id, value) => {
      const el = $(id);
      if (el && document.activeElement !== el && value != null) el.value = value;
    };
    if (!engineBehaviorFormDirty) {
      setEbToggle('engine_behavior_start_heal_toggle', eb.start_heal_preflight);
      setEbToggle('engine_behavior_start_kickoff_toggle', eb.start_kickoff_enabled);
      setEbToggle('engine_behavior_resume_reverify_toggle', eb.resume_reverify);
      setEbToggle('engine_behavior_stop_clear_toggle', eb.stop_clear_paused_position);
      setEbToggle('engine_behavior_recovery_delegate_toggle', eb.recovery_delegate_master);
      setEbToggle('engine_behavior_planner_recovery_toggle', eb.planner_local_recovery);
      setEbToggle('engine_behavior_retry_clear_toggle', eb.retry_clear_cooldowns);
      setEbToggle('engine_behavior_loop_detector_toggle', eb.loop_detector_enabled);
      setEbToggle('engine_behavior_loop_detector_notify_toggle', eb.loop_detector_notify_ends);
      setEbToggle('engine_behavior_monitoring_toggle', eb.monitoring_enabled);
      const monActionEl = $('engine_behavior_monitoring_action');
      if (monActionEl && document.activeElement !== monActionEl && eb.monitoring_action) {
        monActionEl.value = eb.monitoring_action;
      }
      setEbInput('engine_behavior_monitoring_ticks', eb.monitoring_persistent_ticks);
      setEbInput('engine_behavior_monitoring_phase_long', eb.monitoring_phase_long_seconds);
      setEbInput('engine_behavior_monitoring_pending_long', eb.monitoring_pending_long_seconds);
      setEbInput('engine_behavior_monitoring_browser_op_long', eb.monitoring_browser_op_long_seconds);
      setEbInput('engine_behavior_monitoring_worker_idle', eb.monitoring_worker_idle_seconds);
      const ebText = $('engine_behavior_kickoff_text');
      if (ebText && document.activeElement !== ebText) ebText.value = eb.kickoff_prompt_text || '';
      setEbInput('engine_behavior_worker_wait', eb.worker_wait_timeout_seconds);
      setEbInput('engine_behavior_planner_stall', eb.planner_stall_timeout_seconds);
    }
    const ebDefaultInfo = $('engine_behavior_default_info');
    if (ebDefaultInfo) {
      const ebDefault = data.engine_behavior_default || null;
      ebDefaultInfo.textContent = ebDefault
        ? `Reset target: your saved default (${ebDefault.saved_at ? new Date(ebDefault.saved_at * 1000).toLocaleString() : 'saved'})`
        : 'Reset target: factory defaults';
    }
    const backupsList = $('engine_behavior_backups_list');
    if (backupsList && typeof backupsList.replaceChildren === 'function'
        && typeof document.createElement === 'function') {
      const backups = Array.isArray(data.engine_behavior_backups) ? data.engine_behavior_backups : [];
      if (!backups.length) {
        backupsList.replaceChildren(Object.assign(document.createElement('span'),
          { className: 'sub', textContent: 'No backups saved yet.' }));
      } else {
        backupsList.replaceChildren(...backups.map((b) => {
          const row = document.createElement('div');
          row.className = 'project-row startup-auto-row';
          const label = document.createElement('span');
          label.className = 'sub';
          label.textContent = `${b.name || 'Backup'}${b.saved_at ? ` · ${new Date(b.saved_at * 1000).toLocaleString()}` : ''}`;
          const restoreBtn = document.createElement('button');
          restoreBtn.type = 'button';
          restoreBtn.className = 'btn small-btn ghost';
          restoreBtn.textContent = 'Restore';
          restoreBtn.dataset.backupAction = 'restore';
          restoreBtn.dataset.backupName = b.name || '';
          const deleteBtn = document.createElement('button');
          deleteBtn.type = 'button';
          deleteBtn.className = 'btn small-btn danger';
          deleteBtn.textContent = 'Delete';
          deleteBtn.dataset.backupAction = 'delete';
          deleteBtn.dataset.backupName = b.name || '';
          row.append(label, restoreBtn, deleteBtn);
          return row;
        }));
      }
    }
    const flowList = $('engine_flow_steps_list');
    if (flowList && typeof flowList.replaceChildren === 'function'
        && typeof document.createElement === 'function') {
      const flowProject = (previewProjects || []).find((p) => p.id === selectedProjectId) || null;
      const flowPair = flowProject
        ? ((flowProject.pairs_raw || []).find((x) => x.id === cockpitPairId)
          || (flowProject.pairs_raw || []).find((x) => x.id === flowProject.active_pair_id) || null)
        : null;
      const flowEng = flowProject && flowPair && typeof pairEngFor === 'function'
        ? pairEngFor(flowProject, flowPair) : null;
      const flowSteps = flowEng && Array.isArray(flowEng.flow_steps) && flowEng.flow_steps.length
        ? flowEng.flow_steps
        : (flowEng && Array.isArray(flowEng.start_steps) ? flowEng.start_steps : []);
      const flowKind = (flowEng && flowEng.flow_kind)
        || (flowSteps.length && !(flowEng && Array.isArray(flowEng.flow_steps) && flowEng.flow_steps.length) ? 'start' : '');
      const flowTitleEl = $('engine_flow_title');
      if (flowTitleEl) {
        flowTitleEl.textContent = flowSteps.length
          ? `Last flow: ${flowKind} (selected slot)` : 'Last flow';
      }
      if (flowSteps.length) {
        const flowIcons = { done: '✓', active: '●', pending: '○', failed: '✗', skipped: '⊘' };
        flowList.replaceChildren(...flowSteps.map((s) => {
          const li = document.createElement('li');
          li.className = `start-step is-${s.state || 'pending'}`;
          li.textContent = `${flowIcons[s.state] || '○'} ${s.label || s.id}${s.detail ? ` — ${s.detail}` : ''}`;
          return li;
        }));
      } else {
        flowList.replaceChildren(Object.assign(document.createElement('li'),
          { className: 'start-step', textContent: 'No flow recorded yet in this dashboard session.' }));
      }
      const flowNarr = $('engine_flow_narration');
      if (flowNarr && typeof flowNarrationText === 'function') {
        flowNarr.textContent = flowNarrationText(flowSteps,
          flowEng ? { ...flowEng, flow_kind: flowEng.flow_kind || flowKind } : {},
          data.transport || null);
      }
    }
  }
  const issues = data.master_issues || [];
  $('master_issues').textContent = issues.length
    ? issues.map(i => `${new Date(i.time*1000).toLocaleTimeString()} · ${i.issue}`).join(' | ')
    : 'No master issues.';
  const chat = data.master_chat || [];
  $('master_chat').replaceChildren(...(chat.length ? chat.slice().reverse().map(message => {
    const row = document.createElement('div');
    row.className = 'chat-row';
    const heading = document.createElement('b');
    heading.textContent = `${message.direction === 'outgoing' ? 'RelayX → Recovery Agent' : 'Recovery Agent → RelayX'} · ${new Date(message.time*1000).toLocaleTimeString()} · ${message.status}`;
    const body = document.createElement('div');
    body.className = 'chat-row-body';
    body.textContent = message.text;
    row.append(heading, body);
    return row;
  }) : [Object.assign(document.createElement('div'), {className:'sub', textContent:'No Recovery Agent messages yet.'})]));
  // Historical unresolved evidence is an audit signal, not a configuration lock.
  // Only an actively running relay locks configuration controls.
  const locked = active;
  // Replacing a binding is allowed live via the card funnel; Verify still
  // needs a stopped relay. Everything else stays locked.
  for (const id of ['history_retention_days','master_worker_session']) {
    const el = $(id);
    if (el) el.disabled = locked || requestBusy;
  }
  for (const id of ['save_compliance','save_master']) {
    const el = $(id);
    if (el) el.disabled = locked || requestBusy;
  }
  if (typeof renderStartupControls === 'function') renderStartupControls(data, locked);
  if (typeof renderOperationsControls === 'function') renderOperationsControls();
  if (data.agent_runtime) agentRuntimeInfo = data.agent_runtime;
  if (typeof renderAgentControls === 'function') renderAgentControls(locked);
  if (typeof loadTemplates === 'function') loadTemplates();
  if (!dirty && data.settings) {
    if ($('history_retention_days')) $('history_retention_days').value = data.history_retention_days == null ? '' : data.history_retention_days;
    if (data.runtime_tuning) renderTimingFields(data.runtime_tuning);
  }
  if (data.settings) {
    if (!modelFallbackDirty) modelFallbackEnabled = !!data.model_fallback_enabled;
    if (!modelRankingDirty) {
      modelRanking = Array.isArray(data.model_allowlist) ? data.model_allowlist.map((s) => String(s).trim()).filter(Boolean) : [];
    }
    const testSessionEl = $('model_test_session');
    if (!modelTestSessionDirty && testSessionEl && document.activeElement !== testSessionEl) {
      testSessionEl.value = data.model_test_session || '';
    }
    if (typeof renderTestSessionOptions === 'function') renderTestSessionOptions();
    if (typeof renderModelRanking === 'function') renderModelRanking(locked);
  }
  $('clock').textContent = data.now || '';
  lastStatusNowText = data.now || '';
  const configStateEl = $('configuration_state');
  if (configStateEl) {
    updateText('configuration_state', active ? 'Locked while running' : 'Editable while stopped');
    configStateEl.className = `summary-state ${active ? 'locked' : 'editable'}`;
  }
  const configOverviewBtn = $('configuration_open_overview');
  if (configOverviewBtn) configOverviewBtn.hidden = !active;
  // projects_state is owned by renderProjects (per-project status).
  // The toolbar badge carries the editable/locked label; the notice only
  // explains consequences so the same phrase never appears twice.
  const configurationNotice = active
    ? '<strong>Automation is running.</strong> Stop or pause it before changing connections, projects, or compliance settings. Appearance and browser settings remain available.'
    : 'Historical delivery evidence remains visible for audit, but it does not prevent configuration edits.';
  const configNoticeEl = $('configuration_notice');
  if (configNoticeEl && configNoticeEl.innerHTML !== configurationNotice) configNoticeEl.innerHTML = configurationNotice;
}

function projectDetailText(detail) {
  const chatgpt = (detail && detail.chatgpt_project) || {};
  const worker = (detail && detail.worker) || {};
  const parts = [];
  if (chatgpt.slug) parts.push(`GPT ${chatgpt.slug}`);
  else parts.push('no ChatGPT project');
  if (worker.directory) parts.push(worker.directory);
  else parts.push('no working directory');
  parts.push(`identity ${detail?.identity_status || 'incomplete'}`);
  return parts.join(' · ');
}

function newPreviewId() {
  let id;
  do { id = 'preview-' + (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`); }
  while (previewProjects.some((project) => project.id === id));
  return id;
}

function renderProjects() {
  // Post-action refresh entry point (UI-02B consolidation): the project
  // workspaces own rendering now. Rebuild a mounted funnel only when the
  // session cache changed underneath it and the operator is not mid-edit
  // inside that project's funnel.
  renderActiveOverview();
  for (const id of Object.keys(configMounts)) {
    if (id === '__draft__') continue;
    const mount = configMounts[id];
    const activeEl = document.activeElement;
    const editingInside = !!(activeEl && typeof mount.contains === 'function'
      && mount.contains(activeEl) && /^(INPUT|SELECT|TEXTAREA)$/.test(activeEl.tagName || ''));
    if (!editingInside && sessionStampFor(id) !== (configMountStamps[id] || '')) {
      delete configMounts[id];
      delete configMountStamps[id];
      mountProjectConfig(id, true);
    }
  }
}

async function refresh() {
  if (refreshing) { refreshPending = true; return; }
  refreshing = true;
  try {
    do {
      refreshPending = false;
      let controller = null;
      let timer = null;
      if (typeof AbortController === 'function') {
        controller = new AbortController();
        timer = setTimeout(() => { try { controller.abort(); } catch (e) {} }, 15000);
      }
      try {
        const response = await fetch('/api/status', controller ? { cache: 'no-store', signal: controller.signal } : { cache: 'no-store' });
        if (!response.ok) throw new Error(`Status request failed (${response.status})`);
        render(await response.json());
      } finally {
        if (timer) clearTimeout(timer);
      }
    } while (refreshPending);
  } catch (error) {
    const detail = error instanceof TypeError
      ? `Dashboard connection failed before an HTTP response (${location.origin}/api/status). The server may be stopped or unreachable. Browser detail: ${error.message}`
      : `Dashboard status request failed: ${error.message || error}`;
    $('health_state').textContent = 'Error';
    $('health_state').className = 'health-state error';
    $('errors').textContent = detail;
    $('errors').className = 'value error';
    // A failed poll means the last accepted transport snapshot may be stale;
    // force the panel to Unknown rather than presenting old state as live.
    transportAcceptedAtMs = 0;
    renderTransportPanel();
  } finally { refreshing = false; }
}

function showResult(text, resultTarget, isError) {
  if ($('message')) $('message').textContent = text;
  if (!resultTarget) return;
  const el = $(resultTarget);
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('error', !!isError);
  el.classList.toggle('ok', !isError);
}

const __confirmArms = {};

function confirmArmActive(key) {
  return !!key && (__confirmArms[key] || 0) > Date.now();
}

function confirmArmStart(key, ms, onExpire) {
  if (!key) return false;
  const windowMs = ms || 5000;
  const until = Date.now() + windowMs;
  __confirmArms[key] = until;
  if (typeof setTimeout === 'function') {
    setTimeout(() => {
      if (__confirmArms[key] === until) {
        delete __confirmArms[key];
        if (typeof onExpire === 'function') onExpire();
      }
    }, windowMs);
  }
  return true;
}

function confirmArmClear(key) {
  if (key) delete __confirmArms[key];
}

function fetchCsrfToken() {
  if (!csrfPromise) {
    csrfPromise = (async () => {
      try {
        const response = await fetch('/api/csrf', { cache: 'no-store' });
        const data = await response.json();
        if (data && data.csrf) csrf = data.csrf;
      } catch (e) {}
      return csrf;
    })();
    csrfPromise.then(() => { csrfPromise = null; }, () => { csrfPromise = null; });
  }
  return csrfPromise;
}

function isDialogOpen(el) {
  if (!el) return false;
  if (el.tagName === 'DIALOG' && typeof el.open === 'boolean') return !!el.open;
  return !el.hidden;
}

function openDialogElement(el) {
  if (!el) return;
  if (el.tagName === 'DIALOG' && typeof el.showModal === 'function') {
    if (!el.open) {
      try { el.showModal(); } catch (e) { el.hidden = false; }
    }
    return;
  }
  el.hidden = false;
}

function closeDialogElement(el) {
  if (!el) return;
  if (el.tagName === 'DIALOG' && typeof el.close === 'function' && el.open) {
    try { el.close(); return; } catch (e) {}
  }
  el.hidden = true;
}

// Per-end result text for loop_detector_notify responses. The endpoint
// returns ok=true even when one side failed (planner/worker fields carry
// 'queued' | 'already pending' | 'delivered' | 'failed: ...'), so callers
// must read these fields instead of relying on the ok flag. Returns ''
// for a missing result (HTTP-level failure is handled by the caller).
function notifyResultText(result) {
  if (!result) return '';
  const sideText = (side, value, queuedText) => {
    const v = String(value || '').trim();
    if (!v) return `${side}: no status returned`;
    if (v === 'queued') return `${side}: ${queuedText}`;
    if (v === 'already pending') return `${side}: hold message already pending`;
    if (v === 'delivered' || v.startsWith('delivered')) return `${side}: delivered`;
    if (v.startsWith('failed')) return `${side} FAILED (${v.replace(/^failed:?\s*/, '') || 'send failed'})`;
    return `${side}: ${v}`;
  };
  const planner = sideText('Planner', result.planner, 'queued (submitted at next Planner boundary)');
  const worker = sideText('Worker', result.worker, 'queued (delivery attempted when Worker is idle)');
  const plannerFailed = String(result.planner || '').trim().startsWith('failed');
  const workerFailed = String(result.worker || '').trim().startsWith('failed');
  const prefix = plannerFailed && workerFailed ? 'Notify FAILED'
    : (plannerFailed || workerFailed) ? 'Notify PARTIAL' : 'Notify result';
  return `${prefix} — ${planner}; ${worker}`;
}

async function post(path, data = {}, resultTarget = null, quiet = false, errSlot = null) {
  // errSlot optionally captures THIS call's error: concurrent quiet posts
  // otherwise race on the shared lastPostError
  // and misattribute per-project failures. Single-call flows keep using
  // the global exactly as before.
  if (!quiet) { __postBusyCount += 1; requestBusy = true; renderProjects(); }
  if (!quiet && $('message')) $('message').textContent = 'Working…';
  lastPostError = null;
  if (errSlot) errSlot.error = null;
  try {
    let response = await fetch(path, { method: 'POST', headers: {
      'Content-Type': 'application/json', 'X-CSRF-Token': csrf, 'Origin': location.origin,
    }, body: JSON.stringify(data) });
    if (response.status === 403) {
      await fetchCsrfToken();
      response = await fetch(path, { method: 'POST', headers: {
        'Content-Type': 'application/json', 'X-CSRF-Token': csrf, 'Origin': location.origin,
      }, body: JSON.stringify(data) });
    }
    const result = await response.json();
    if (!response.ok && !result.error) result.error = `Request ${path} failed with HTTP ${response.status}`;
    const fieldMessages = result.field_errors ? Object.values(result.field_errors).filter(Boolean) : [];
    const specificError = fieldMessages.length ? `${result.error || 'Validation failed'}: ${fieldMessages.join(' ')}` : null;
    showResult(specificError || result.error || result.warning || result.message || (result.ok ? 'Completed.' : 'Request completed.'),
               resultTarget, !!result.error);
    if (!result.ok) lastPostError = specificError || result.error || `Request failed (${response.status})`;
    if (errSlot && lastPostError) errSlot.error = lastPostError;
    if (result.field_errors) {
      const card = lastEditedProjectId
        ? document.querySelector(`[data-project-id="${lastEditedProjectId}"]`)
        : (projectDraft ? $('add_project_mount') : document.querySelector('.project-list-item.selected'));
      for (const [key, message] of Object.entries(result.field_errors)) {
        if (card && card.querySelector(`[data-error="${key}"]`)) {
          setCardError(card, key, message);
          if (!focusAfterPost) focusAfterPost = null;
        }
      }
    }
    return result.ok ? result : null;
  } catch (error) {
    lastPostError = error instanceof TypeError
      ? `Request ${path} failed before an HTTP response (${location.origin}${path}). The server may be stopped or unreachable. Browser detail: ${error.message}`
      : `Request ${path} failed: ${error.message || error}`;
    showResult(lastPostError, resultTarget, true);
    if (errSlot) errSlot.error = lastPostError;
    return null;
  }
  finally {
    if (!quiet) {
      __postBusyCount = Math.max(0, __postBusyCount - 1);
      requestBusy = __postBusyCount > 0;
    }
    await refresh();
  }
}

async function copySlotDiagnostics() {
  const ctx = typeof selectedSlotForOps === 'function' ? selectedSlotForOps() : { project: null, pair: null, eng: {} };
  const eng = (ctx && ctx.eng) || {};
  const payload = {
    project_id: ctx.project ? ctx.project.id : selectedProjectId,
    pair_id: ctx.pair ? ctx.pair.id : (typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null),
    slot: ctx.pair ? (ctx.pair.slot || ctx.pair.name || null) : null,
    status: eng.status || null,
    phase: eng.phase || null,
    pending: eng.pending_detail || eng.pending || null,
    unresolved: eng.unresolved_detail || eng.unresolved || null,
    error: eng.error || null,
    recovery_open: eng.recovery_open || 0,
    counters: eng.counters || null,
    planner_wait_seconds_remaining: eng.planner_wait_seconds_remaining ?? null,
    loop_detector: eng.loop_detector ? eng.loop_detector.config || null : null,
    monitoring: eng.monitoring ? eng.monitoring.config || null : null,
  };
  const text = JSON.stringify(payload, null, 2);
  if (typeof copyBindingText === 'function') {
    await copyBindingText(text, null);
  } else if (typeof navigator !== 'undefined' && navigator.clipboard) {
    try { await navigator.clipboard.writeText(text); } catch (e) {}
  }
  if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object' && selectedProjectId) {
    projectNotes[selectedProjectId] = 'Slot diagnostics JSON copied.';
  }
  if (typeof renderActiveOverview === 'function') renderActiveOverview();
}

function feedArmKeyFor(projectId, pairId) {
  return `feed:${projectId || ''}:${pairId || ''}`;
}

// Originating-surface result lines: Attention actions report on the
// Attention page itself (the global #message banner lives in the Overview
// section, hidden while Attention is open), and Cockpit/flow-menu actions
// report in the Cockpit status area instead of only the global banner.
function showAttentionResult(text) {
  if (typeof $ !== 'function') return;
  const el = $('attention_result');
  if (el) el.textContent = text || '';
}

function cockpitSlotAttribution(projectId, pairId) {
  if (!projectId) return '';
  try {
    const projs = (typeof previewProjects !== 'undefined' && Array.isArray(previewProjects)) ? previewProjects : null;
    const proj = projs ? projs.find((p) => p && p.id === projectId) : null;
    if (!proj) return String(projectId).slice(0, 8);
    const pairs = proj.pairs_raw || [];
    const pair = pairId ? pairs.find((x) => x && x.id === pairId) : null;
    const slotName = pair ? (pair.name || pair.slot || '') : (proj.pair_name || proj.active_slot || '');
    return slotName ? `${proj.name} · ${slotName}` : String(proj.name || projectId).slice(0, 40);
  } catch (e) {
    return String(projectId).slice(0, 8);
  }
}

function showCockpitActionResult(text, projectId, pairId) {
  if (typeof $ !== 'function') return;
  const label = projectId && typeof cockpitSlotAttribution === 'function' ? cockpitSlotAttribution(projectId, pairId) : '';
  const attributed = label ? `${label}: ${text || ''}` : (text || '');
  const el = $('cockpit_action_result');
  if (el) el.textContent = attributed;
  const legacy = $('cockpit_kickoff_status');
  if (legacy) legacy.textContent = attributed;
}

async function deliverUnresolvedAction(projectId, pairId, operationId) {
  if (typeof post !== 'function' || !projectId) return null;
  const payload = pairPayload(projectId, pairId);
  if (operationId) payload.id = operationId;
  const slot = {};
  const result = await post('/api/deliver_unresolved', payload, null, true, slot);
  const noteText = result
    ? 'Manual delivery of the pending payload started — watch Current Activity.'
    : `Deliver pending payload failed: ${slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'unknown error'}`;
  if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') projectNotes[projectId] = noteText;
  showAttentionResult(noteText);
  showCockpitActionResult(noteText, projectId, pairId);
  if (typeof renderActiveOverview === 'function') renderActiveOverview();
  return result;
}

async function verifyReceiptAction(projectId, pairId, operationId) {
  if (typeof post !== 'function' || !projectId) return null;
  const payload = pairPayload(projectId, pairId);
  if (operationId) payload.id = operationId;
  const slot = {};
  const result = await post('/api/verify_receipt', payload, null, true, slot);
  const noteText = result && result.ok
    ? 'Pending receipt verified — delivery confirmed without resending.'
    : `Receipt not confirmed — fence unchanged: ${(result && (result.reason || result.error)) || slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'no receipt observed'}`;
  if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') projectNotes[projectId] = noteText;
  showAttentionResult(noteText);
  showCockpitActionResult(noteText, projectId, pairId);
  if (typeof renderActiveOverview === 'function') renderActiveOverview();
  return result;
}

async function feedAwaitingReportAction(projectId, pairId) {
  if (typeof post !== 'function' || !projectId) return null;
  const payload = pairPayload(projectId, pairId);
  const slot = {};
  const result = await post('/api/feed_awaiting_report', payload, null, true, slot);
  const noteText = result && result.ok
    ? 'Finished Worker report will be delivered to Planner by the resumed relay.'
    : `Feed Worker report failed: ${slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'unknown error'}`;
  if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') projectNotes[projectId] = noteText;
  showAttentionResult(noteText);
  showCockpitActionResult(noteText, projectId, pairId);
  if (typeof renderActiveOverview === 'function') renderActiveOverview();
  return result;
}

async function discardAwaitingAction(projectId, pairId) {
  if (typeof post !== 'function' || !projectId) return null;
  const payload = pairPayload(projectId, pairId);
  const slot = {};
  const result = await post('/api/clear_awaiting_worker', payload, null, true, slot);
  const noteText = result && result.ok
    ? 'Awaiting Worker report discarded — pair paused at the Planner boundary.'
    : `Discard awaiting failed: ${slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'unknown error'}`;
  if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') projectNotes[projectId] = noteText;
  showAttentionResult(noteText);
  showCockpitActionResult(noteText, projectId, pairId);
  if (typeof renderActiveOverview === 'function') renderActiveOverview();
  return result;
}

async function retryNowAction(projectId, pairId, successNote) {
  if (typeof post !== 'function' || !projectId) return null;
  const payload = pairPayload(projectId, pairId);
  const slot = {};
  const result = await post('/api/retry_now', payload, null, true, slot);
  const noteText = result && result.ok
    ? (successNote || 'Retry requested — the current step resumes now.')
    : `Retry now failed: ${(result && (result.error || result.status)) || slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'unknown error'}`;
  if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') projectNotes[projectId] = noteText;
  showAttentionResult(noteText);
  showCockpitActionResult(noteText, projectId, pairId);
  if (typeof renderActiveOverview === 'function') renderActiveOverview();
  return result;
}

async function feedAwaitingWithArm(btn, restoreLabel) {
  if (!selectedProjectId || typeof post !== 'function') return null;
  const pairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
  const key = feedArmKeyFor(selectedProjectId, pairId);
  const restore = restoreLabel || 'Feed report';
  if (typeof confirmArmActive !== 'function' || !confirmArmActive(key)) {
    if (typeof confirmArmStart === 'function') {
      confirmArmStart(key, 5000, () => { if (btn) btn.textContent = restore; });
    }
    if (btn) btn.textContent = 'Confirm feed report';
    return null;
  }
  if (typeof confirmArmClear === 'function') confirmArmClear(key);
  if (btn) btn.textContent = restore;
  return feedAwaitingReportAction(selectedProjectId, pairId);
}
