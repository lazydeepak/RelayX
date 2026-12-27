let csrf = '';
let dirty = false;
let refreshing = false;
let observedRunStartedAt = null;
let observedRunKey = null;
let previewProjects = [];
let selectedProjectId = null;
let projectDraft = false;
let previewSeeded = false;
let requestBusy = false;
let autoResumeBusy = false;
let projectEditing = false;
let focusAfterPost = null;
let lastPostError = null;
// Multi-project UI state. Selection (selectedProjectId) is independent of
// selectedProjectId (expanded card); cardBusy tracks in-flight per-project
// requests so one card never blocks another; engineState mirrors the
// backend engines map for per-card status.
let cardBusy = {};
let selectSeq = 0;
let engineState = {};
// Per-slot engine summaries keyed by pair_id (data.pair_engines): every
// configured fixed slot runs independently, so several slots of one
// project can be running at once. engineState above stays the legacy
// per-project ACTIVE-pair summary. cockpitPairId is the slot the
// Overview cockpit is showing (null = the project's active pair).
let pairEngineState = {};
let cockpitPairId = null;
// Last viewed slot per project (localStorage presentation preference only).
// Viewing a slot never makes it current; this only restores what the
// cockpit was showing after a reload.
let cockpitPairPrefs = {};
// Transport snapshot acceptance (t2b): ordering by (boot_id, snapshot_seq);
// freshness by client monotonic receipt time. See acceptTransportSnapshot.
let lastStatusNowText = '';
let transportSnapshot = null;
let transportBootId = null;
let transportSnapshotSeq = null;
let transportAcceptedAtMs = 0;
// Manual expand/collapse overrides for active-overview cards (UI-02A);
// absent entries fall back to lifecycle-based defaults on every render.
let cardExpandedPrefs = {};
// Configuration funnel mount preservation across poll rebuilds (UI-03B).
let configMounts = {};
let configMountStamps = {};
let projectActivityCache = {};
// UI-03 presentation preferences (localStorage only; never automation state).
let navView = 'all';
// Projects is a scan-and-operate list (workflow order top-to-bottom), so
// the first view defaults to single-column list rows; a saved display
// preference still wins.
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
try {
  const savedMode = localStorage.getItem('tb-ui03-mode');
  if (['grid', 'list', 'compact'].includes(savedMode)) displayMode = savedMode;
  const savedSort = localStorage.getItem('tb-ui03-sort');
  if (['lifecycle', 'attention', 'name'].includes(savedSort)) sortMode = savedSort;
  const savedNav = localStorage.getItem('tb-ui03-nav');
  // Running/Inactive are no longer separate nav views: normalize any
  // saved filter from the old sidebar entries back to the full list.
  if (savedNav && !['running', 'inactive'].includes(savedNav)) navView = savedNav;
  pinnedProjects = JSON.parse(localStorage.getItem('tb-ui03-pins') || '{}');
  cardExpandedPrefs = JSON.parse(localStorage.getItem('tb-ui03-expanded-v2') || '{}');
  cardSubtabPrefs = JSON.parse(localStorage.getItem('tb-ui03-subtabs') || '{}');
  sidebarCollapsedGroups = JSON.parse(localStorage.getItem('tb-ui03-sidebar-groups') || '{}');
  sidebarCollapsed = localStorage.getItem('tb-ui03-sidebar-collapsed') === '1';
  pairDrawerCollapsed = localStorage.getItem('tb-ui03-pair-drawer') === '1';
  cockpitPairPrefs = JSON.parse(localStorage.getItem('tb-ui03-cockpit-pairs') || '{}');
  const savedPage = localStorage.getItem('tb-ui03-page');
  if (['overview', 'projects', 'attention', 'configuration'].includes(savedPage)) pageView = savedPage;
} catch (e) { /* private mode / quota / node harness: in-memory defaults */ }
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
// Per-project aggregate map for nav/filter/sort helpers, which take an
// engines-by-project map: a project counts as running when ANY of its
// slots runs (even a standby slot), and attention when any slot needs it.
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
async function activatePair(projectId, pairId, slotLabel) {
  const slot = {};
  const result = await post('/api/projects/pair/activate', { project_id: projectId, pair_id: pairId }, null, true, slot);
  projectNotes[projectId] = result
    ? `${slotLabel || 'Slot'} is now the current slot. Other running slots keep running.`
    : `Make current failed: ${slot.error || lastPostError || 'unknown error'}`;
  if (result) { editingPairId = null; delete draftEdits[projectId]; }
  renderActiveOverview();
}
let activityTabInitialized = false;
let activityTab = 'configuration';
const activityTabStorageKey = 'tb-activity-tab';
const $ = (id) => document.getElementById(id);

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
function visibleProjectsForNav(projects, engines, view) {
  const list = projects || [];
  if (view && view.startsWith('project:')) {
    const id = view.slice('project:'.length);
    return list.filter((project) => project.id === id);
  }
  if (view === 'inactive') {
    return list.filter((project) => {
      const eng = (engines || {})[project.id];
      return !eng || !['running', 'paused', 'starting'].includes(eng.status);
    });
  }
  if (view === 'attention') {
    return list.filter((project) => projectAttention((engines || {})[project.id]));
  }
  if (view === 'all') return list.slice();
  return list.filter((project) => {
    const eng = (engines || {})[project.id];
    return eng && ['running', 'starting'].includes(eng.status);
  });
}
function projectLifecycleRank(status) {
  return { running: 0, starting: 1, paused: 2, stopped: 3 }[status] ?? 4;
}
function sortProjectsForDisplay(list, engines, mode, pinned) {
  return (list || []).slice().sort((a, b) => {
    const pa = pinned && pinned[a.id] ? 0 : 1;
    const pb = pinned && pinned[b.id] ? 0 : 1;
    if (pa !== pb) return pa - pb;
    const ea = (engines || {})[a.id] || {};
    const eb = (engines || {})[b.id] || {};
    if (mode === 'attention') {
      const aa = projectAttention(ea); const ab = projectAttention(eb);
      if (aa !== ab) return aa ? -1 : 1;
    }
    if (mode === 'name') return displayName(a, list).localeCompare(displayName(b, list));
    const rank = projectLifecycleRank(ea.status) - projectLifecycleRank(eb.status);
    if (rank) return rank;
    return displayName(a, list).localeCompare(displayName(b, list));
  });
}
function applyProjectSearch(list, query) {
  const q = String(query || '').trim().toLowerCase();
  if (!q) return (list || []).slice();
  return (list || []).filter((project) => {
    const pairHaystack = (project.pairs_raw || []).map((pair) => [
      pair.name, pair.slot, pair.title, pair.conversation_title,
      pair.planner_url, pair.worker_title, pair.worker_session,
    ].filter(Boolean).join(' ')).join(' ');
    const haystack = `${project.name || ''} ${project.pair_name || ''} ${project.pairTitle || ''} ${project.planner || ''} ${project.worker || ''} ${pairHaystack}`.toLowerCase();
    return haystack.includes(q);
  });
}
// Title bar search index: page views, projects and configured slots. Every
// whitespace-separated token must match, so "bot dev" finds the Bot Dev slot.
function topbarSearchItems(projects, query) {
  const tokens = String(query || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!tokens.length) return [];
  const matches = (text) => tokens.every((token) => text.toLowerCase().includes(token));
  const views = [
    { view: 'overview', label: 'Overview' },
    { view: 'attention', label: 'Attention' },
    { view: 'projects', label: 'Projects' },
    { view: 'configuration', label: 'Configuration' },
  ];
  const items = [];
  for (const entry of views) {
    if (matches(`${entry.label} page view`)) {
      items.push({ key: `view:${entry.view}`, label: entry.label, sub: 'Page', view: entry.view });
    }
  }
  for (const project of (projects || [])) {
    const name = String(project.name || 'Project');
    const projectText = [name, project.pair_name, project.pairTitle, 'project'].filter(Boolean).join(' ');
    if (matches(projectText)) {
      items.push({ key: `project:${project.id}`, label: name, sub: 'Project',
        projectId: project.id, pairId: project.active_pair_id || '', dest: 'overview' });
    }
    for (const pair of (project.pairs_raw || [])) {
      if (!pair || !pair.id) continue;
      const slot = formatSlotName(pair);
      const text = [name, slot, pair.name, pair.slot, pair.title, pair.conversation_title, pair.worker_session]
        .filter(Boolean).join(' ');
      if (!matches(text)) continue;
      items.push({ key: `pair:${project.id}:${pair.id}`, label: `${name} · ${slot}`,
        sub: pair.title || pair.conversation_title || 'Slot',
        projectId: project.id, pairId: pair.id, dest: 'overview' });
    }
  }
  return items.slice(0, 12);
}
let topbarSearchIndex = -1;
let topbarSearchShown = [];
function closeTopbarSearch(clear = false) {
  const input = $('topbar_search');
  const list = $('topbar_search_results');
  if (clear && input) input.value = '';
  topbarSearchIndex = -1;
  topbarSearchShown = [];
  if (list) { list.textContent = ''; list.hidden = true; }
  if (input) {
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  }
}
function renderTopbarSearch() {
  const input = $('topbar_search');
  const list = $('topbar_search_results');
  if (!input || !list) return;
  const query = input.value || '';
  if (!query.trim()) { closeTopbarSearch(false); return; }
  topbarSearchShown = topbarSearchItems(previewProjects, query);
  if (topbarSearchShown.length) {
    topbarSearchIndex = Math.min(Math.max(topbarSearchIndex, 0), topbarSearchShown.length - 1);
  } else {
    topbarSearchIndex = -1;
  }
  list.textContent = '';
  if (!topbarSearchShown.length) {
    const empty = document.createElement('li');
    empty.className = 'topbar-search-empty';
    empty.setAttribute('role', 'presentation');
    empty.textContent = 'No matching project, slot or view';
    list.append(empty);
  }
  topbarSearchShown.forEach((item, i) => {
    const option = document.createElement('li');
    option.id = `topbar_opt_${i}`;
    option.setAttribute('role', 'option');
    option.setAttribute('aria-selected', i === topbarSearchIndex ? 'true' : 'false');
    const label = document.createElement('span');
    label.textContent = item.label;
    const sub = document.createElement('span');
    sub.className = 'topbar-search-sub';
    sub.textContent = item.sub;
    option.append(label, sub);
    option.onmousedown = (event) => event.preventDefault();
    option.onclick = () => activateTopbarSearchItem(item);
    list.append(option);
  });
  list.hidden = false;
  input.setAttribute('aria-expanded', 'true');
  if (topbarSearchIndex >= 0) input.setAttribute('aria-activedescendant', `topbar_opt_${topbarSearchIndex}`);
  else input.removeAttribute('aria-activedescendant');
}
function activateTopbarSearchItem(item) {
  closeTopbarSearch(true);
  const input = $('topbar_search');
  if (input) input.blur();
  if (!item) return;
  if (item.view) {
    pageView = item.view;
    persistUi03('tb-ui03-page', pageView);
    if (item.view === 'projects' && navView !== 'all') { navView = 'all'; persistUi03('tb-ui03-nav', navView); }
    renderProjectNav(); renderActiveOverview();
    return;
  }
  void selectSidebarPair(item.projectId, item.pairId || '', item.dest || 'overview');
}
function dynamicProjectTabs(projects, engines, currentNav) {
  const dyn = (projects || []).filter((project) => {
    const eng = (engines || {})[project.id];
    return eng && ['running', 'paused'].includes(eng.status);
  });
  if (currentNav && currentNav.startsWith('project:')) {
    const id = currentNav.slice('project:'.length);
    const current = (projects || []).find((project) => project.id === id);
    if (current && !dyn.some((project) => project.id === id)) dyn.push(current);
  }
  return dyn;
}
function applyPageVisibility() {
  const overviewSection = $('overview_section');
  if (overviewSection) overviewSection.hidden = pageView !== 'projects';
  const secondary = $('secondary_grid');
  if (secondary) secondary.hidden = pageView !== 'configuration';
  // Landing directly on Configuration (saved page) must unhide its
  // panel: the section starts hidden in markup and only the sidebar
  // click used to reveal it, leaving a blank page otherwise.
  if (pageView === 'configuration' && typeof selectActivityTab === 'function') {
    selectActivityTab('configuration');
  }
  for (const [id, page] of [['page_attention', 'attention']]) {
    const el = $(id);
    if (el) el.hidden = pageView !== page;
  }
}
async function openSlotConfiguration(projectId, pairId) {
  closeSidebarMobile();
  delete draftEdits[projectId];
  delete configMounts[projectId];
  delete configMountStamps[projectId];
  cardExpandedPrefs[projectId] = true;
  persistUi03('tb-ui03-expanded-v2', cardExpandedPrefs);
  cardSubtabPrefs[projectId] = 'configuration';
  persistUi03('tb-ui03-subtabs', cardSubtabPrefs);
  pageView = 'projects';
  persistUi03('tb-ui03-page', pageView);
  if (navView !== 'all') { navView = 'all'; persistUi03('tb-ui03-nav', navView); }
  if (selectedProjectId !== projectId) await selectProject(projectId);
  // Assign after selectProject: a successful selection clears
  // editingPairId, which would otherwise drop the slot target and
  // retarget the save to the project's active (development) pair.
  editingPairId = pairId || null;
  renderProjectNav();
  renderActiveOverview();
  const row = typeof document.querySelector === 'function'
    ? document.querySelector(`#active_overview_list [data-project-id="${projectId}"]`) : null;
  if (row && row.scrollIntoView) row.scrollIntoView({ block: 'start' });
}
function updateAttentionPage() {
  const wrap = $('attention_list');
  const countEl = $('attention_page_count');
  if (!wrap || typeof wrap.replaceChildren !== 'function') return;
  const items = [];
  for (const project of previewProjects || []) {
    const pname = displayName(project, previewProjects);
    const pairEngines = projectPairEngines(project);
    for (const [pairId, eng] of Object.entries(pairEngines)) {
      const pair = (project.pairs_raw || []).find((entry) => entry.id === pairId) || {};
      const slotLabel = formatSlotName(pair);
      const titlePrefix = formatSlotIdentity(project, pair);
      if (eng.unresolved) {
        const ud = eng.unresolved_detail || {};
        const dirText = ud.direction === 'worker_to_planner' ? 'Worker report to Planner'
          : ud.direction === 'planner_to_worker' ? 'Planner prompt to Worker' : '';
        const baseDetail = ud.reason || eng.extraction || 'Reconciliation required.';
        const detailParts = [baseDetail];
        if (dirText) detailParts.push(dirText);
        if (ud.stage) detailParts.push(`stage ${ud.stage}`);
        detailParts.push(ud.operation_id
          ? 'Payload preserved — Start fresh begins a new session; it is never resent.'
          : 'Start fresh begins a new session.');
        items.push({ projectId: project.id, pairId: pairId || undefined, tone: 'error', unresolved: true,
          operationId: ud.operation_id || (eng.unresolved && typeof eng.unresolved === 'object' ? eng.unresolved.operation_id : undefined),
          payloadText: typeof ud.text === 'string' && ud.text ? ud.text : null,
          payloadBytes: typeof ud.payload_bytes === 'number' ? ud.payload_bytes : null,
          payloadSha: typeof ud.payload_sha256 === 'string' ? ud.payload_sha256 : null,
          title: `${titlePrefix} — Delivery unresolved`,
          detail: detailParts.join(' · ') });
      }
      const recoveryRequests = (eng.recovery_requests && eng.recovery_requests.length
        ? eng.recovery_requests : (eng.recovery_history || []).filter((req) => req.status === 'open'));
      for (const req of recoveryRequests) {
        if (req.status && req.status !== 'open') continue;
        items.push({ projectId: project.id, pairId: pairId || undefined, tone: 'warning', recoveryId: req.id,
          title: `${titlePrefix} — ${phaseLabel(req.phase || '') || 'Recovery needed'}`,
          detail: `${req.issue || ''} · ${req.assignee === 'operator' ? 'Needs operator' : 'Recovery Agent engaged'}`.trim() });
      }
      if (eng.error) {
        items.push({ projectId: project.id, pairId: pairId || undefined, tone: 'error', retryable: true,
          title: `${titlePrefix} — ${eng.error}`, detail: 'Runtime error on this slot.' });
      }
    }
  }
  if (countEl) {
    const pairCount = new Set(items.map((item) => `${item.projectId}:${item.pairId || ''}`)).size;
    countEl.textContent = `${items.length} open item${items.length === 1 ? '' : 's'} across ${pairCount} slot${pairCount === 1 ? '' : 's'}`;
  }
  if (!items.length) {
    const empty = document.createElement('div');
    const emptyText = document.createElement('div');
    emptyText.className = 'sub';
    emptyText.textContent = 'No operator attention items.';
    const emptyActions = document.createElement('div');
    emptyActions.className = 'attention-item-actions';
    const allBtn = document.createElement('button');
    allBtn.type = 'button';
    allBtn.className = 'btn ghost small-btn';
    allBtn.textContent = 'View all projects';
    allBtn.onclick = () => {
      pageView = 'projects';
      navView = 'all';
      if (typeof persistUi03 === 'function') { persistUi03('tb-ui03-page', pageView); persistUi03('tb-ui03-nav', navView); }
      if (typeof renderProjectNav === 'function') renderProjectNav();
      if (typeof renderActiveOverview === 'function') renderActiveOverview();
    };
    emptyActions.append(allBtn);
    empty.append(emptyText, emptyActions);
    wrap.replaceChildren(empty);
    return;
  }
  wrap.replaceChildren(...items.map((item) => {
    const row = document.createElement('div');
    row.className = `attention-item${item.tone === 'error' ? ' tone-error' : ''}`;
    const title = document.createElement('div');
    title.className = 'attention-item-title';
    title.textContent = item.title;
    const detail = document.createElement('div');
    detail.className = 'attention-item-detail';
    detail.textContent = item.detail;
    const actions = document.createElement('div');
    actions.className = 'attention-item-actions';
    if (item.unresolved) {
      // An unresolved delivery dead-ended here with only "Open project".
      // Deliver pending payload is the operator override to send the
      // preserved payload now (two-step confirm; backend receipt-checks
      // first); Start fresh discards the attempt (evidence kept, payload
      // never resent). Both lifecycle calls pin this item's slot.
      let deliverArmed = false;
      let deliverTimer = null;
      const deliverBtn = item.operationId ? document.createElement('button') : null;
      if (deliverBtn) {
      deliverBtn.type = 'button';
      deliverBtn.className = 'btn small-btn danger';
      deliverBtn.textContent = 'Deliver pending payload';
      deliverBtn.title = 'Operator override: deliver the preserved unconfirmed payload now. If the original already arrived without a confirmed receipt, this can duplicate the delivery. RelayX first checks read-only for a receipt and will not resend if one is proven.';
      deliverBtn.onclick = async (event) => {
        event.stopPropagation();
        if (!deliverArmed) {
          deliverArmed = true;
          deliverBtn.textContent = 'Confirm delivery — may duplicate';
          if (typeof deliverBtn.setAttribute === 'function') deliverBtn.setAttribute('aria-label', 'Confirm delivery of pending payload — may duplicate if the original already arrived');
          if (typeof setTimeout === 'function') {
            deliverTimer = setTimeout(() => {
              deliverArmed = false;
              deliverBtn.textContent = 'Deliver pending payload';
              if (typeof deliverBtn.setAttribute === 'function') deliverBtn.setAttribute('aria-label', 'Deliver pending payload');
            }, 5000);
          }
          return;
        }
        if (deliverTimer && typeof clearTimeout === 'function') clearTimeout(deliverTimer);
        deliverArmed = false;
        const payload = { project_id: item.projectId };
        if (item.pairId) payload.pair_id = item.pairId;
        if (item.operationId) payload.id = item.operationId;
        const slot = {};
        const result = await post('/api/deliver_unresolved', payload, null, true, slot);
        projectNotes[item.projectId] = result
          ? 'Manual delivery of the pending payload started — watch Current Activity.'
          : `Deliver pending payload failed: ${slot.error || lastPostError || 'unknown error'}`;
        renderActiveOverview();
        if (typeof updateAttentionPage === 'function') updateAttentionPage();
      };
      actions.append(deliverBtn);
      const verifyBtn = document.createElement('button');
      verifyBtn.type = 'button';
      verifyBtn.className = 'btn ghost small-btn';
      verifyBtn.textContent = 'Verify receipt';
      verifyBtn.title = 'Read-only check of the destination for the pending receipt. Confirms the delivery if found — never resends, dispatches, or starts the pair.';
      verifyBtn.onclick = async (event) => {
        event.stopPropagation();
        const payload = { project_id: item.projectId };
        if (item.pairId) payload.pair_id = item.pairId;
        if (item.operationId) payload.id = item.operationId;
        const slot = {};
        const result = await post('/api/verify_receipt', payload, null, true, slot);
        projectNotes[item.projectId] = result && result.ok
          ? 'Pending receipt verified — delivery confirmed without resending.'
          : `Receipt not confirmed — fence unchanged: ${(result && (result.reason || result.error)) || slot.error || lastPostError || 'no receipt observed'}`;
        renderActiveOverview();
        if (typeof updateAttentionPage === 'function') updateAttentionPage();
      };
      actions.append(verifyBtn);
      }
      if (!deliverBtn) {
        // Awaiting-worker fence (no payload operation): the break-in is
        // discarding the awaiting record, evidence retained.
        let discardArmed = false;
        let discardTimer = null;
        const discardBtn = document.createElement('button');
        discardBtn.type = 'button';
        discardBtn.className = 'btn small-btn danger';
        discardBtn.textContent = 'Discard awaiting report';
        discardBtn.title = 'Operator break-in: archive the awaiting-Worker fence as evidence and pause at the Planner boundary.';
        discardBtn.onclick = async (event) => {
          event.stopPropagation();
          if (!discardArmed) {
            discardArmed = true;
            discardBtn.textContent = 'Confirm discard awaiting';
            if (typeof discardBtn.setAttribute === 'function') discardBtn.setAttribute('aria-label', 'Confirm discard awaiting Worker report');
            if (typeof setTimeout === 'function') {
              discardTimer = setTimeout(() => {
                discardArmed = false;
                discardBtn.textContent = 'Discard awaiting report';
                if (typeof discardBtn.setAttribute === 'function') discardBtn.setAttribute('aria-label', 'Discard awaiting report');
              }, 5000);
            }
            return;
          }
          if (discardTimer && typeof clearTimeout === 'function') clearTimeout(discardTimer);
          discardArmed = false;
          const payload = { project_id: item.projectId };
          if (item.pairId) payload.pair_id = item.pairId;
          const slot = {};
          const result = await post('/api/clear_awaiting_worker', payload, null, true, slot);
          projectNotes[item.projectId] = result && result.ok
            ? 'Awaiting Worker report discarded — pair paused at the Planner boundary.'
            : `Discard awaiting failed: ${slot.error || lastPostError || 'unknown error'}`;
          renderActiveOverview();
          if (typeof updateAttentionPage === 'function') updateAttentionPage();
        };
        actions.append(discardBtn);
      }
      const startBtn = document.createElement('button');
      startBtn.type = 'button';
      startBtn.className = 'btn small-btn primary';
      startBtn.textContent = 'Start fresh';
      startBtn.title = 'Start a new session with a fresh Planner kickoff. The unconfirmed payload is kept in the journal as evidence and is never resent.';
      startBtn.onclick = (event) => {
        event.stopPropagation();
        if (typeof startProject === 'function') startProject(item.projectId, item.pairId || null);
      };
      actions.append(startBtn);
      const plannerBtn = document.createElement('button');
      plannerBtn.type = 'button';
      plannerBtn.className = 'btn ghost small-btn';
      plannerBtn.textContent = 'Open Planner';
      plannerBtn.title = 'Open the Planner conversation to inspect the connection before deciding.';
      plannerBtn.onclick = (event) => {
        event.stopPropagation();
        if (typeof connectionAction === 'function') connectionAction('open_planner', item.projectId, 'Planner tab opened', item.pairId || null);
      };
      actions.append(plannerBtn);
    }
    if (item.retryable) {
      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'btn small-btn';
      retryBtn.textContent = 'Retry now';
      retryBtn.title = 'Break in and retry the current step immediately: clears automatic waits/backoffs while running, or resumes the paused turn while paused.';
      retryBtn.onclick = async (event) => {
        event.stopPropagation();
        const payload = { project_id: item.projectId };
        if (item.pairId) payload.pair_id = item.pairId;
        const slot = {};
        const result = await post('/api/retry_now', payload, null, true, slot);
        projectNotes[item.projectId] = result && result.ok
          ? 'Retry requested — the current step resumes now.'
          : `Retry now failed: ${(result && (result.error || result.status)) || slot.error || lastPostError || 'unknown error'}`;
        renderActiveOverview();
        if (typeof updateAttentionPage === 'function') updateAttentionPage();
      };
      actions.append(retryBtn);
    }
    const openBtn = document.createElement('button');
    openBtn.type = 'button';
    openBtn.className = 'btn ghost small-btn';
    openBtn.textContent = 'Open project';
    openBtn.onclick = (event) => {
      event.stopPropagation();
      void selectSidebarPair(item.projectId, item.pairId || '', 'projects');
    };
    actions.append(openBtn);
    if (item.recoveryId) {
      const handleBtn = document.createElement('button');
      handleBtn.type = 'button';
      handleBtn.className = 'btn small-btn';
      handleBtn.textContent = 'Mark handled';
      handleBtn.onclick = async (event) => {
        event.stopPropagation();
        const slot = {};
        const dismissPayload = { id: item.recoveryId, project_id: item.projectId };
        if (item.pairId) dismissPayload.pair_id = item.pairId;
        const result = await post('/api/recovery_dismiss', dismissPayload, null, true, slot);
        projectNotes[item.projectId] = result ? 'Recovery request marked handled.'
          : `Recovery dismiss failed: ${slot.error || lastPostError || 'unknown error'}`;
        renderActiveOverview();
      };
      actions.append(handleBtn);
    }
    row.append(title, detail, actions);
    if (item.unresolved && item.payloadText) {
      const payloadDetails = document.createElement('details');
      payloadDetails.className = 'cockpit-now-payload attention-payload';
      const payloadSummary = document.createElement('summary');
      payloadSummary.textContent = `Pending payload — exact text to deliver (${item.payloadBytes ?? item.payloadText.length} bytes${item.payloadSha ? ` · sha256 ${String(item.payloadSha).slice(0, 12)}` : ''})`;
      const payloadPre = document.createElement('pre');
      payloadPre.className = 'payload-view';
      payloadPre.textContent = item.payloadText;
      const copyPayloadBtn = document.createElement('button');
      copyPayloadBtn.type = 'button';
      copyPayloadBtn.className = 'btn small-btn ghost payload-copy-btn';
      copyPayloadBtn.textContent = 'Copy payload';
      copyPayloadBtn.onclick = () => {
        if (typeof copyBindingText === 'function') void copyBindingText(item.payloadText, copyPayloadBtn);
      };
      payloadDetails.append(payloadSummary, payloadPre, copyPayloadBtn);
      row.append(payloadDetails);
    }
    return row;
  }));
}
function updateSnapshotAge() {
  const snapshotEl = $('sidebar_snapshot_age');
  if (!snapshotEl) return;
  const ageMs = Date.now() - lastStatusAt;
  snapshotEl.textContent = relativeTime(lastStatusAt);
  if (snapshotEl.classList) snapshotEl.classList.toggle('stale', ageMs > 6000);
  snapshotEl.title = ageMs > 6000 ? 'Status snapshot is stale — last successful poll was over 6s ago' : 'Last successful status poll';
}
function closeSidebarMobile() {
  const sidebar = $('console_sidebar');
  if (sidebar && sidebar.classList) sidebar.classList.remove('is-mobile-open');
  const toggle = $('mobile_nav_toggle');
  if (toggle) toggle.setAttribute('aria-expanded', 'false');
  const hint = $('mobile_nav_hint');
  if (hint) hint.textContent = 'Menu';
  pairDrawerOverlayOpen = false;
  const rail = $('pair_rail');
  if (rail && rail.classList) rail.classList.remove('is-overlay-open');
  const scrim = $('sidebar_scrim');
  if (scrim) scrim.hidden = true;
}
async function selectSidebarPair(projectId, pairId, dest = 'overview') {
  closeSidebarMobile();
  delete draftEdits[projectId];
  delete configMounts[projectId];
  delete configMountStamps[projectId];
  cardExpandedPrefs[projectId] = true;
  persistUi03('tb-ui03-expanded-v2', cardExpandedPrefs);
  pageView = dest;
  persistUi03('tb-ui03-page', pageView);
  if (dest === 'projects') {
    cardSubtabPrefs[projectId] = 'overview';
    persistUi03('tb-ui03-subtabs', cardSubtabPrefs);
    if (navView !== 'all') { navView = 'all'; persistUi03('tb-ui03-nav', navView); }
  }
  if (selectedProjectId !== projectId) await selectProject(projectId);
  // Assign after selectProject (see openSlotConfiguration): a successful
  // selection clears editingPairId/cockpitPairId.
  editingPairId = pairId || null;
  if (pairId && dest === 'overview') {
    cockpitPairId = pairId;
    cockpitPairPrefs[projectId] = pairId;
    persistUi03('tb-ui03-cockpit-pairs', cockpitPairPrefs);
  }
  renderProjectNav();
  renderActiveOverview();
  const selector = dest === 'overview' ? '#cockpit_panel'
    : `#active_overview_list [data-project-id="${projectId}"]`;
  const row = typeof document.querySelector === 'function' ? document.querySelector(selector) : null;
  if (row && row.scrollIntoView) row.scrollIntoView({ block: 'start' });
}
function updateMobilePairSelector() {
  const selectorEl = $('mobile_pair_selector');
  if (selectorEl && selectorEl.classList) {
    selectorEl.classList.toggle('is-hidden-by-page', !['overview', 'projects'].includes(pageView));
  }
  const select = $('mobile_pair_select');
  const tabsWrap = $('mobile_pair_tabs');
  const note = $('mobile_pair_note');
  if (!select || !tabsWrap) return;
  const snapshotCurrent = Date.now() - lastStatusAt <= 6000;
  const sel = (previewProjects || []).find((project) => project.id === selectedProjectId);
  // One selected slot, not every pair of the selected project: the native
  // select and the tab row must agree with the cockpit's current pair.
  const currentPairId = sel
    ? ((sel.pairs_raw || []).some((pair) => pair.id === cockpitPairId)
      ? cockpitPairId : (sel.active_pair_id || ''))
    : '';
  if (typeof select.replaceChildren === 'function') {
    const placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.textContent = 'Choose a slot…';
    placeholder.disabled = true;
    const parts = [placeholder];
    for (const project of previewProjects || []) {
      const pairs = (project.pairs_raw && project.pairs_raw.length ? project.pairs_raw
        : [{ id: project.active_pair_id || '', slot: project.active_slot || 'development',
             name: project.pair_name || 'Development', title: project.pairTitle,
             conversation_title: project.pairTitle, planner_url: project.planner,
             worker_session: project.worker }]);
      if (!pairs.length) continue;
      const group = document.createElement('optgroup');
      group.setAttribute('label', project.name || 'Project');
      for (const pair of pairs) {
        const opt = document.createElement('option');
        opt.value = `${project.id}:${pair.id}`;
        const label = formatSlotName(pair);
        const rawTitle = String(pair.title || '').replace(/\s+/g, ' ').trim();
        const shortTitle = rawTitle.length > 36 ? `${rawTitle.slice(0, 35).trimEnd()}…` : rawTitle;
        const suffix = shortTitle ? ` · ${shortTitle}` : (pairConfigured(pair) ? '' : ' · not configured');
        opt.textContent = `${label}${suffix}`;
        if (rawTitle) opt.title = `${label} · ${rawTitle}`;
        group.append(opt);
      }
      parts.push(group);
    }
    select.replaceChildren(...parts);
    select.value = sel ? `${sel.id}:${currentPairId}` : '';
  }
  const tabs = [];
  if (snapshotCurrent) {
    for (const project of previewProjects || []) {
      for (const [pairId, eng] of Object.entries(projectPairEngines(project))) {
        // One tone per tab, worst first: unresolved delivery and engine
        // error outrank recovery attention, which outranks an intentional
        // pause, which outranks healthy running/starting.
        let tone = null;
        if (eng.unresolved) tone = 'held';
        else if (eng.error) tone = 'error';
        else if (projectAttention(eng)) tone = 'attention';
        else if (eng.status === 'paused' || isPairPaused(eng)) tone = 'paused';
        else if (eng.status === 'running' || eng.status === 'starting') tone = 'live';
        if (!tone) continue;
        const pair = (project.pairs_raw || []).find((entry) => entry.id === pairId) || {};
        tabs.push({ project, pair, tone, eng });
      }
    }
    tabs.sort((a, b) => {
      const rank = { held: 0, error: 1, attention: 2, paused: 3, live: 4 };
      return (rank[a.tone] - rank[b.tone])
        || String(a.project.name || '').localeCompare(String(b.project.name || ''));
    });
  }
  if (typeof tabsWrap.replaceChildren === 'function') {
    tabsWrap.replaceChildren(...tabs.map(({ project, pair, tone, eng }) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      const isCurrent = project.id === selectedProjectId && pair.id === currentPairId;
      const isStarting = tone === 'live' && eng.status === 'starting';
      btn.className = `coord-mobile-tab is-${tone}` + (isStarting ? ' is-starting' : '')
        + (isCurrent ? ' is-selected' : '');
      btn.setAttribute('aria-pressed', String(isCurrent));
      btn.setAttribute('data-tone', tone);
      // Color is never the only signal: name the state (and any open
      // recovery actions) in words for assistive tech and the dot tooltip.
      const toneLabel = tone === 'held' ? 'unresolved delivery'
        : tone === 'error' ? 'error'
        : tone === 'attention' ? 'needs attention'
        : tone === 'paused' ? 'paused'
        : isStarting ? 'starting' : 'running';
      const recoveryCount = Number(eng.recovery_open || 0);
      const stateText = `${formatSlotIdentity(project, pair)} · ${toneLabel}`
        + (recoveryCount > 0
          ? ` · ${recoveryCount} recovery action${recoveryCount === 1 ? '' : 's'} open` : '');
      btn.setAttribute('aria-label', stateText);
      const dot = document.createElement('span');
      dot.className = `project-dot tone-${tone}`;
      dot.setAttribute('aria-hidden', 'true');
      dot.title = stateText;
      const text = document.createElement('span');
      text.className = 'mobile-tab-text';
      const projLabel = document.createElement('span');
      projLabel.className = 'mobile-tab-project';
      projLabel.textContent = project.name || 'Project';
      const slotLabel = document.createElement('span');
      slotLabel.className = 'mobile-tab-slot';
      slotLabel.textContent = formatSlotName(pair);
      text.append(projLabel, slotLabel);
      btn.append(dot, text);
      btn.onclick = (event) => { event.stopPropagation(); void selectSidebarPair(project.id, pair.id || '', 'overview'); };
      return btn;
    }));
  }
  if (note) note.hidden = snapshotCurrent;
  tabsWrap.hidden = !snapshotCurrent || tabs.length === 0;
}
function renderProjectNav() {
  const navScrollEl = $('workspace_navigation');
  const navScrollTop = navScrollEl ? navScrollEl.scrollTop : 0;
  const counts = Object.keys(pairEngineState).length
    ? aggregateProjectCounts(pairEngineState) : aggregateProjectCounts(engineState);
  const sidebar = $('console_sidebar');
  if (sidebar && sidebar.classList) sidebar.classList.toggle('is-collapsed', sidebarCollapsed);
  // The project/slot drawer belongs to Overview only: every other tab
  // gets the full width (UI-05).
  const pairRailEl = $('pair_rail');
  if (pairRailEl && pairRailEl.dataset) {
    pairRailEl.dataset.railHidden = pageView !== 'overview' ? 'true' : 'false';
  }
  if (typeof applyPairDrawerState === 'function') applyPairDrawerState();
  const foldBtn = $('sidebar_fold_toggle');
  if (foldBtn) {
    foldBtn.setAttribute('aria-expanded', String(!sidebarCollapsed));
    const foldLabel = $('sidebar_fold_label');
    if (foldLabel) foldLabel.textContent = sidebarCollapsed ? 'Expand navigation' : 'Fold navigation';
  }
  if (typeof document.querySelectorAll === 'function') {
    document.querySelectorAll('[data-nav-view], [data-page-view]').forEach((btn) => {
      const active = btn.dataset.pageView
        ? (btn.dataset.pageView === pageView && (!btn.dataset.navView || btn.dataset.navView === navView))
        : btn.dataset.navView === navView;
      if (active) btn.setAttribute('aria-current', 'page');
      else if (btn.removeAttribute) btn.removeAttribute('aria-current');
    });
    document.querySelectorAll('[data-display-mode]').forEach((btn) => {
      btn.setAttribute('aria-pressed', String(btn.dataset.displayMode === displayMode));
    });
  }
  const attentionCount = counts.attention || 0;
  for (const badgeId of ['sidebar_attention_badge', 'attention_badge']) {
    const badge = $(badgeId);
    if (badge) { badge.textContent = attentionCount || ''; badge.hidden = !attentionCount; }
  }
  const titlebarAttention = $('titlebar_attention');
  if (titlebarAttention) {
    titlebarAttention.setAttribute('data-tone', attentionCount ? 'attention' : '');
  }
  const runningProjects = (previewProjects || []).filter((project) =>
    Object.values(projectPairEngines(project)).some((eng) =>
      ['running', 'paused', 'starting'].includes(eng.status) || isPairPaused(eng)));
  for (const badgeId of ['sidebar_running_badge']) {
    const badge = $(badgeId);
    if (badge) { badge.textContent = runningProjects.length || ''; badge.hidden = !runningProjects.length; }
  }
  const runningCountEl = $('sidebar_running_count');
  if (runningCountEl) runningCountEl.textContent = `${counts.running || 0} / ${(previewProjects || []).length}`;
  updateSnapshotAge();
  const selectedProject = (previewProjects || []).find((project) => project.id === selectedProjectId) || null;
  // Top-bar responsiveness: abbreviated view prefixes on narrow screens,
  // full words on wide ones (slot identity itself is already short).
  const narrowCrumb = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    && window.matchMedia('(max-width: 760px)').matches;
  const crumbViewLabel = (view) => (narrowCrumb
    ? ({ all: 'Proj', running: 'Run', inactive: 'Inactive' }[view] || null)
    : ({ all: 'Projects', running: 'Running', inactive: 'Inactive' }[view] || null));
  const crumb = $('titlebar_crumb');
  if (crumb && !['overview', 'projects'].includes(pageView)) {
    crumb.textContent = { attention: 'Attention', configuration: 'Configuration' }[pageView] || 'Overview';
  } else if (crumb) {
    if (navView && navView.startsWith('project:')) {
      const byId = (previewProjects || []).find((project) => project.id === navView.slice('project:'.length));
      crumb.textContent = byId ? displayName(byId, previewProjects) : 'Overview';
    } else if (selectedProject) {
      const viewedPair = (selectedProject.pairs_raw || []).find((pair) => pair.id === cockpitPairId) || null;
      const identity = formatSlotIdentity(selectedProject, viewedPair);
      const viewLabel = pageView === 'projects' ? crumbViewLabel(navView) : null;
      crumb.textContent = viewLabel ? `${viewLabel} · ${identity}` : identity;
    } else {
      crumb.textContent = { all: 'Overview', running: crumbViewLabel('running') || 'Running', inactive: 'Inactive', attention: 'Attention' }[navView] || 'Overview';
    }
  }
  const mobileCurrent = $('mobile_nav_current');
  if (mobileCurrent) {
    const mobileCurrentPair = selectedProject
      ? ((selectedProject.pairs_raw || []).find((pair) => pair.id === cockpitPairId)
        || (selectedProject.pairs_raw || []).find((pair) => pair.id === selectedProject.active_pair_id)
        || null)
      : null;
    const mobileIdentity = selectedProject ? formatSlotIdentity(selectedProject, mobileCurrentPair) : 'Overview';
    mobileCurrent.textContent = pageView !== 'projects'
      ? ({ overview: mobileIdentity, attention: 'Attention', configuration: 'Configuration' }[pageView] || 'Overview')
      : (selectedProject && navView === 'all' ? `${crumbViewLabel('all') || 'Projects'} · ${mobileIdentity}`
        : ({ all: 'Overview', running: crumbViewLabel('running') || 'Running', inactive: 'Inactive', attention: 'Attention' }[navView] || 'Overview'));
  }
  const wrap = $('sidebar_projects');
  const snapshotCurrent = Date.now() - lastStatusAt <= 6000;
  if (wrap && typeof wrap.replaceChildren === 'function') {
    const needle = sidebarQuery.trim().toLowerCase();
    let groups = (previewProjects || []).map((project) => {
      const eng = engineState[project.id] || {};
      const pairs = (project.pairs_raw && project.pairs_raw.length ? project.pairs_raw
        : [{ id: project.active_pair_id || '', slot: project.active_slot || 'development',
             name: project.pair_name || 'Development', title: project.pairTitle,
             conversation_title: project.pairTitle, planner_url: project.planner,
             worker_session: project.worker }]);
      const matches = !needle || String(project.name || '').toLowerCase().includes(needle)
        || pairs.some((pair) => [pair.name, pair.slot, pair.title, pair.conversation_title,
             pair.planner_url, pair.worker_title, pair.worker_session]
            .filter(Boolean).join(' ').toLowerCase().includes(needle));
      const pairEngines = {};
      for (const pair of pairs) {
        const peng = pairEngFor(project, pair);
        if (peng) pairEngines[pair.id] = peng;
      }
      const runningPairs = Object.values(pairEngines)
        .filter((peng) => peng.status === 'running' || peng.status === 'starting').length;
      const pausedPairs = Object.values(pairEngines)
        .filter((peng) => isPairPaused(peng)).length;
      return { project, eng, pairs, matches, pairEngines,
               collapsed: !!sidebarCollapsedGroups[project.id],
               running: runningPairs || ((eng.status === 'running' || eng.status === 'starting') ? 1 : 0),
               paused: pausedPairs || (isPairPaused(eng) && !Object.keys(pairEngines).length ? 1 : 0),
               configured: pairs.filter((pair) => pairConfigured(pair)).length,
               attention: Object.values(pairEngines).filter((peng) => projectAttention(peng)).length
                 || (projectAttention(eng) && !Object.keys(pairEngines).length ? 1 : 0) };
    }).filter((group) => group.matches);
    groups.sort((a, b) => {
      const rank = (group) => group.attention ? 0 : group.running ? 1 : 2;
      return rank(a) - rank(b) || String(a.project.name || '').localeCompare(String(b.project.name || ''));
    });
    const totalPairs = groups.reduce((sum, group) => sum + group.pairs.length, 0);
    const runningTotal = groups.reduce((sum, group) => sum + group.running, 0);
    const countEl = $('sidebar_pairs_count');
    if (countEl) countEl.textContent = snapshotCurrent
      ? `${runningTotal} running · ${totalPairs} total` : `${totalPairs} configured`;
    const selectedProject = (previewProjects || []).find((project) => project.id === selectedProjectId) || null;
    const selectedVisible = !!(selectedProject && groups.some((group) => group.project.id === selectedProject.id
      && !group.collapsed && group.pairs.some((pair) => pair.id === selectedProject.active_pair_id)));
    const hiddenBtn = $('sidebar_selected_hidden');
    if (hiddenBtn) {
      const show = !!selectedProject && !selectedVisible;
      hiddenBtn.hidden = !show;
      hiddenBtn.textContent = show ? `Selected: ${displayName(selectedProject, previewProjects)} — show` : '';
    }
    const signature = JSON.stringify(groups.map((group) => [
      group.project.id, group.project.name, group.collapsed, group.running, group.paused, group.attention,
      group.eng.status, group.eng.phase, group.eng.error, group.eng.unresolved, group.eng.recovery_open,
      group.pairs.map((pair) => [pair.id, pair.name, pair.slot, pair.title, pair.conversation_title,
        pair.planner_url, pair.worker_title, pair.worker_session,
        pair.activity && pair.activity.exchanges, pair.activity && pair.activity.last_confirmed_at,
        (group.pairEngines[pair.id] || {}).status, (group.pairEngines[pair.id] || {}).phase]),
    ])) + '|' + snapshotCurrent + '|' + selectedProjectId + '|' + needle;
    if (!wrap.dataset) wrap.dataset = {};
    if (wrap.dataset.signature === signature) {
      groups = null;
    }
    if (groups === null) {
      // Unchanged since last render: keep existing DOM (hover/focus stable).
    } else if (!groups.length) {
      wrap.dataset.signature = signature;
      const empty = document.createElement('div');
      empty.className = 'sub sidebar-empty';
      empty.textContent = needle ? 'No projects or slots match this search.' : 'No project slots configured.';
      wrap.replaceChildren(empty);
    } else {
      wrap.dataset.signature = signature;
      wrap.replaceChildren(...groups.map((group) => {
        const project = group.project;
        const eng = group.eng;
        const section = document.createElement('section');
        section.className = 'sidebar-pair-group';
        section.setAttribute('aria-label', `Project ${project.name || 'project'}`);
        const head = document.createElement('button');
        head.type = 'button';
        head.className = 'sidebar-group-head';
        head.setAttribute('aria-expanded', String(!group.collapsed));
        const titleRow = document.createElement('span');
        titleRow.className = 'sidebar-group-title';
        const chevron = document.createElement('span');
        chevron.className = 'sidebar-group-chevron';
        chevron.textContent = group.collapsed ? '+' : '−';
        chevron.setAttribute('aria-hidden', 'true');
        const groupName = document.createElement('span');
        groupName.className = 'nav-label';
        groupName.textContent = project.name || 'Project';
        const statusChip = document.createElement('span');
        const groupStatusLabel = group.attention ? 'Attention'
          : group.running ? 'Running'
          : group.paused ? 'Paused'
          : 'Idle';
        const groupStatusTone = group.attention ? 'bad'
          : group.running ? 'live'
          : group.paused ? 'warn'
          : '';
        statusChip.className = 'chip sidebar-group-status nav-label' + (groupStatusTone ? ` ${groupStatusTone}` : '');
        statusChip.textContent = groupStatusLabel;
        titleRow.append(chevron, groupName, statusChip);
        const countRow = document.createElement('span');
        countRow.className = 'sidebar-group-count nav-label';
        countRow.textContent = `${group.running} running · ${group.configured}/${group.pairs.length}${group.attention ? ` · ${group.attention} attention` : ''}`;
        head.append(titleRow, countRow);
        head.onclick = (event) => {
          event.stopPropagation();
          sidebarCollapsedGroups[project.id] = !group.collapsed;
          persistUi03('tb-ui03-sidebar-groups', sidebarCollapsedGroups);
          renderProjectNav();
        };
        section.append(head);
        if (!group.collapsed) {
          const pairsWrap = document.createElement('div');
          pairsWrap.className = 'sidebar-group-pairs';
          // Highlight the slot the cockpit is viewing, not only the
          // project's active pair (viewing never makes a slot current).
          const viewedPairId = project.id === selectedProjectId
            ? (group.pairs.some((entry) => entry.id === cockpitPairId) ? cockpitPairId : project.active_pair_id)
            : null;
          for (const pair of group.pairs) {
            const configured = pairConfigured(pair);
            const isCurrent = pair.id === project.active_pair_id;
            const peng = group.pairEngines[pair.id] || (isCurrent ? eng : null);
            let tone = 'stopped';
            let statusLabel = 'Stopped';
            let liveLabel = false;
            // Runtime and attention are orthogonal: the dot/label show the
            // runtime state; attention gets its own badge below.
            const needsAttention = snapshotCurrent && peng && projectAttention(peng);
            if (!snapshotCurrent) { tone = 'unverified'; statusLabel = 'Unverified'; }
            else if (peng && isPairPaused(peng)) { tone = 'paused'; statusLabel = 'Paused'; liveLabel = true; }
            else if (peng && (peng.status === 'running' || peng.status === 'starting')) {
              tone = 'live'; liveLabel = true;
              const phase = phaseLabel(peng.phase || peng.status || '');
              const next = peng.expected_speaker
                ? ` · Next: ${String(peng.expected_speaker).charAt(0).toUpperCase()}${String(peng.expected_speaker).slice(1)}` : '';
              const up = peng.counters && peng.counters.run_elapsed_seconds != null
                ? ` · up ${formatDurationHMS(peng.counters.run_elapsed_seconds)}` : '';
              statusLabel = `${phase}${next}${up}`;
            } else if (isCurrent) { tone = 'stopped'; statusLabel = 'Stopped'; }
            // Uniform exchange count for every configured slot, including
            // zero ("0 exchanges"), so rows are comparable at a glance.
            const exchanges = configured && pair.activity
              && pair.activity.exchanges != null ? pair.activity.exchanges : null;
            if (liveLabel) {
              if (exchanges !== null) statusLabel += ` · ${exchanges} exchanges`;
            } else if (exchanges !== null) {
              statusLabel = `Stopped · ${exchanges} exchanges`;
              if (!peng) tone = 'standby';
            }
            else if (configured && !liveLabel && !snapshotCurrent) { /* unverified above */ }
            else if (configured && !peng) { tone = 'standby'; statusLabel = 'Standby'; }
            else if (configured && isCurrent) { tone = 'stopped'; statusLabel = 'Stopped'; }
            else if (configured) { tone = 'standby'; }
            else { tone = 'stopped'; statusLabel = 'Not configured'; }
            const selectedContext = pair.id === viewedPairId;
            const slotName = formatSlotName(pair);
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'sidebar-pair-card'
              + (tone === 'live' ? ' is-running' : tone === 'paused' ? ' is-paused' : '')
              + (needsAttention ? ' is-attention' : '')
              + (selectedContext ? ' is-selected' : '');
            btn.setAttribute('data-project-id', project.id);
            if (pair.id) btn.setAttribute('data-pair-id', pair.id);
            if (selectedContext) btn.setAttribute('aria-current', 'true');
            btn.setAttribute('aria-label', `${project.name || 'Project'} · ${slotName}${pair.title ? ` — ${pair.title}` : ''}, ${statusLabel}`);
            btn.title = `${project.name || ''} · ${slotName}${pair.title ? ` · ${pair.title}` : ''}${pair.planner_url ? ` · ${pair.planner_url}` : ''}`;
            const top = document.createElement('span');
            top.className = 'sidebar-pair-top';
            const dot = document.createElement('span');
            dot.className = `project-dot tone-${tone}`;
            dot.setAttribute('aria-hidden', 'true');
            // The dot is the only visible mark in the collapsed rail: give
            // it the full identity as a hover tooltip.
            dot.title = `${project.name || 'Project'} · ${slotName} · ${statusLabel}`;
            const slotEl = document.createElement('span');
            slotEl.className = 'nav-label sidebar-pair-slot';
            slotEl.textContent = slotName;
            top.append(dot, slotEl);
            const convTitle = pair.title || pair.conversation_title || '';
            if (convTitle) {
              const convEl = document.createElement('span');
              convEl.className = 'nav-label sidebar-pair-conv';
              convEl.textContent = convTitle;
              top.append(convEl);
            }
            const statusRow = document.createElement('span');
            statusRow.className = 'sidebar-pair-status';
            const statusText = document.createElement('span');
            statusText.className = `tone-${tone}`;
            statusText.textContent = statusLabel;
            statusRow.append(statusText);
            if (needsAttention) {
              const att = document.createElement('span');
              att.className = 'sidebar-pair-attention';
              att.textContent = 'Attention';
              statusRow.append(att);
            }
            if (selectedContext) {
              const arrow = document.createElement('span');
              arrow.textContent = '→';
              arrow.setAttribute('aria-hidden', 'true');
              statusRow.append(arrow);
            }
            btn.append(top, statusRow);
            btn.onclick = (event) => {
              event.stopPropagation();
              if (configured) {
                // In-place Overview scope switch; never mutates `current`.
                void selectSidebarPair(project.id, pair.id || '', 'overview');
              } else {
                // Unconfigured: initial-setup drawer over Overview (UI-04A).
                void openBindingDrawer(project.id, pair.id || '', btn);
              }
            };
            pairsWrap.append(btn);
          }
          const addSlotBtn = document.createElement('button');
          addSlotBtn.type = 'button';
          addSlotBtn.className = 'sidebar-pair-card sidebar-add-slot-btn';
          addSlotBtn.setAttribute('aria-label', `Add slot to ${project.name || 'project'}`);
          addSlotBtn.textContent = '+ Add slot';
          addSlotBtn.onclick = async (event) => {
            event.stopPropagation();
            const rawName = typeof window.prompt === 'function'
              ? window.prompt(`New slot name for ${project.name || 'project'}:`)
              : '';
            const slotName = String(rawName || '').trim();
            if (!slotName) return;
            addSlotBtn.disabled = true;
            try {
              const res = await post('/api/projects/slot/add', { project_id: project.id, name: slotName });
              if (!res || !res.ok) return;
              const newPairId = res.pair && res.pair.id ? res.pair.id : '';
              await refresh();
              if (newPairId) {
                void openBindingDrawer(project.id, newPairId, addSlotBtn);
              }
            } finally {
              addSlotBtn.disabled = false;
            }
          };
          pairsWrap.append(addSlotBtn);
          section.append(pairsWrap);
        }
        return section;
      }));
    }
  }
  updateMobilePairSelector();
  applyPageVisibility();
  updateAttentionPage();
  if (navScrollEl) navScrollEl.scrollTop = navScrollTop;
  const sortSel = $('project_sort');
  if (sortSel) sortSel.value = sortMode;
}
const TRANSPORT_OP_LABELS = { submit: 'Submit', refresh: 'Refresh', verify: 'Verify receipt', reopen: 'Reopen tab', open: 'Open tab', extract: 'Extract', readiness: 'Readiness', title: 'Title', draft: 'Draft', receipt: 'Receipt', 'tab-open': 'Open tab', 'tab-state': 'Tab state' };
const TRANSPORT_STAGE_LABELS = { queued: 'Queued', executing: 'Executing', resolving: 'Resolving tab', focusing: 'Focusing tab', refreshing: 'Refreshing', readiness: 'Checking readiness', feeding: 'Feeding payload', verifying: 'Verifying receipt', terminating: 'Terminating' };
const TRANSPORT_OUTCOME_LABELS = { deferred: 'Deferred (not sent)', completed: 'Completed (non-delivery)', confirmed: 'Confirmed delivery', uncertain: 'Uncertain delivery', timeout: 'Timed out', cancelled: 'Cancelled' };
function transportLabel(value, labels) {
  return (value && labels[value]) || 'Unknown';
}
function acceptTransportSnapshot(prev, transport, nowMs) {
  if (!transport || transport.available === false) return { accepted: false, prev };
  const boot = transport.boot_id;
  const seq = transport.snapshot_seq;
  if (!boot || !Number.isInteger(seq)) return { accepted: false, prev };
  if (prev && prev.boot_id === boot && Number.isInteger(prev.seq) && seq <= prev.seq) {
    return { accepted: false, prev };
  }
  return { accepted: true, prev: { boot_id: boot, seq, acceptedAtMs: nowMs } };
}
function transportIsStale(state, nowMs) {
  return !state || !state.acceptedAtMs || (nowMs - state.acceptedAtMs) > 5000;
}
function isHistoricalOutcome(outcome, engine) {
  if (!outcome) return false;
  if (!engine) return true;
  return outcome.binding_id !== engine.binding_id || outcome.generation !== engine.generation;
}
function transportQueueRows(transport, projectsById) {
  const names = projectsById || {};
  const nameOf = (id) => (names[id] && names[id].name) || 'Unknown project';
  const owner = transport && transport.owner ? {
    project_id: transport.owner.project_id, name: nameOf(transport.owner.project_id),
    operation: transport.owner.operation,
    operationLabel: transportLabel(transport.owner.operation, TRANSPORT_OP_LABELS),
    stage: transport.owner.stage,
    stageLabel: transportLabel(transport.owner.stage, TRANSPORT_STAGE_LABELS),
    elapsedSeconds: (transport.snapshot_at != null && transport.owner.started_at != null)
      ? Math.max(0, transport.snapshot_at - transport.owner.started_at) : null,
    request_id: transport.owner.request_id, attempt_id: transport.owner.attempt_id,
    binding_id: transport.owner.binding_id, deadline_at: transport.owner.deadline_at,
    planner_url: transport.owner.planner_url, worker_session: transport.owner.worker_session,
  } : null;
  const pending = ((transport && transport.pending) || []).map((entry) => ({
    position: entry.position, project_id: entry.project_id, name: nameOf(entry.project_id),
    operation: entry.operation,
    operationLabel: transportLabel(entry.operation, TRANSPORT_OP_LABELS),
    waitSeconds: (transport.snapshot_at != null && entry.enqueued_at != null)
      ? Math.max(0, transport.snapshot_at - entry.enqueued_at) : null,
    request_id: entry.request_id, binding_id: entry.binding_id,
    planner_url: entry.planner_url, worker_session: entry.worker_session,
    wait_deadline_at: entry.wait_deadline_at != null ? entry.wait_deadline_at : null,
  }));
  return { owner, pending };
}

function inferPhase(data) {
  const pending = data.pending;
  return data.phase || (pending?.direction === 'planner_to_worker' ? 'delivering_to_worker' :
    pending?.direction === 'worker_to_planner' ? 'delivering_to_planner' :
      data.status === 'running' && data.expected_turn === 'worker' ? 'waiting_for_worker' :
        data.status === 'running' ? 'waiting_for_planner' : 'stopped');
}
function phaseLabel(phase) {
  const labels = {
    delivering_to_worker: 'Planner → Worker · delivering',
    waiting_for_worker: 'Worker · waiting for completion',
    delivering_to_planner: 'Worker → Planner · delivering',
    waiting_for_planner: 'Planner · waiting for response',
    waiting_for_planner_completion: 'Planner · response generating',
    waiting_for_planner_ready: 'Worker report queued · waiting for Planner readiness',
    planner_ready_timeout: 'Planner readiness timed out · report not sent',
    planner_readiness_error: 'Planner readiness check failed · report not sent',
    processing_planner: 'Planner · processing message',
    planner_timeout: 'Planner · response window expired',
    planner_awaiting_authorization: 'Planner · awaiting authorization',
    planner_recovery_wait: 'Planner · local recovery waiting',
    verifying: 'Verifying delivery receipt',
    prepared: 'Prepared · waiting to send',
    submitting: 'Submitting',
    worker_prompt_unavailable: 'Worker prompt not available · relay paused',
    unresolved: 'Delivery unresolved · durable fence; reconciliation required',
     starting: 'Starting · verifying connections',
     paused: 'Gracefully paused',
     stopped: 'Stopped',
     planner: 'Planner',
     worker: 'Worker',
   };
   return labels[phase] || String(phase || '').replace(/_/g, ' ').replace(/\b\w/g, (character) => character.toUpperCase());
}
function stageLabel(stage) {
  return String(stage || 'idle').replace(/_/g, ' ').replace(/\b\w/g, (character) => character.toUpperCase());
}
// Planner 429 cooldown as already reported by /api/status: reason, remaining
// time, and retry attempt. No extra probe or poll is added here.
function plannerCooldownText(cooldown) {
  if (!cooldown || !cooldown.active) return '';
  const reasons = {
    'confirmed-429': 'HTTP 429 confirmed',
    'load-limit': 'Load limit',
    'inferred': 'Rate limit inferred',
  };
  const reason = reasons[cooldown.reason] || 'Rate limited';
  const remaining = cooldown.remaining_seconds != null
    ? `${formatDurationHMS(cooldown.remaining_seconds)} left` : 'cooling down';
  const attempt = cooldown.attempt ? `attempt ${cooldown.attempt}` : '';
  return ['Rate limited', reason, remaining, attempt].filter(Boolean).join(' · ');
}
// Background submission toggle: pure view mapping and save interaction so
// rendering, ON/OFF payloads and failed saves are testable without a DOM.
function backgroundSubmissionView(data) {
  const on = !!(data && data.background_submission);
  return { on, state: on ? 'On' : 'Off',
    effective: `Effective mode: ${on ? 'background' : 'foreground'}` };
}
// Resume presentation: available only for a paused/restored turn and never
// while a delivery needs reconciliation. Start stays the fresh alternative.
function resumeView(eng) {
  const resume = (eng && eng.resume) || {};
  const reconciliation = !!(resume.reconciliation_required || (eng && eng.unresolved));
  return {
    available: !!resume.available && !reconciliation,
    restored: !!resume.restored,
    savedPhase: resume.saved_phase || null,
    expected: resume.expected_speaker || (eng && eng.expected_speaker) || null,
    status: resume.status || 'none',
    reason: reconciliation ? 'Reconciliation required before Resume'
      : (resume.reason || ''),
  };
}
async function toggleBackgroundSubmission(toggle, postFn) {
  const current = !!(toggle && toggle.getAttribute('aria-checked') === 'true');
  const result = await postFn('/api/settings', { background_submission: !current });
  if (!result) return { ok: false, attempted: !current };
  return { ok: true, enabled: !!result.background_submission };
}
// Submission method is independent of the mode toggle; Enter stays default.
function backgroundMethodView(data) {
  const method = data && data.background_method === 'enter' ? 'enter' : 'dom-click';
  return { method,
    label: method === 'dom-click' ? 'Send button click (recommended)' : 'Enter',
    effective: `Effective method: ${method === 'dom-click' ? 'send button click' : 'Enter'}` };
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
function selectActivityTab(tab, userSelected = false) {
  const tabs = [['configuration', 'configuration_tab', 'configuration_section']];
  const selected = tabs.some(([name]) => name === tab) ? tab : 'configuration';
  for (const [name, tabId, panelId] of tabs) {
    const isSelected = name === selected;
    $(tabId).setAttribute('aria-selected', String(isSelected));
    $(tabId).tabIndex = isSelected ? 0 : -1;
    $(panelId).hidden = !isSelected;
  }
  activityTab = selected;
  if (userSelected) {
    activityTabInitialized = true;
    try { window.localStorage.setItem(activityTabStorageKey, selected); } catch (error) {}
  }
}
function renderStartupControls(data, locked) {
  const list = $('startup_auto_resume_list');
  if (list && typeof list.replaceChildren === 'function') {
    // Rebuild only when the project set / toggles / lock state changes,
    // so the 2s poll does not steal focus from a toggle being operated.
    const signature = (previewProjects || [])
      .map((project) => `${project.id}:${project.auto_resume ? 1 : 0}`)
      .join('|') + `|locked:${locked ? 1 : 0}|busy:${requestBusy ? 1 : 0}`;
    if (!list.dataset) list.dataset = {};
    if (list.dataset.signature !== signature) {
      list.dataset.signature = signature;
      list.replaceChildren(...(previewProjects || []).map((project) => {
        const row = document.createElement('div');
        row.className = 'project-row startup-auto-row';
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'toggle';
        btn.setAttribute('role', 'switch');
        btn.setAttribute('aria-checked', String(!!project.auto_resume));
        btn.disabled = !!locked || !!requestBusy;
        btn.title = `Auto-resume ${project.name || 'project'} on dashboard restart`;
        btn.setAttribute('aria-label', btn.title);
        const knob = document.createElement('span');
        knob.className = 'toggle-knob';
        const state = document.createElement('span');
        state.className = 'toggle-state';
        state.textContent = project.auto_resume ? 'On' : 'Off';
        btn.append(knob, state);
        btn.onclick = async () => {
          btn.disabled = true;
          await post('/api/settings', { auto_resume: !project.auto_resume, project_id: project.id });
          await refresh();
        };
        const label = document.createElement('span');
        label.className = 'sub';
        label.textContent = `${project.name || '(unnamed project)'} — auto-resume`;
        row.append(btn, label);
        return row;
      }));
    }
  }
  const runtimeLine = $('startup_runtime_line');
  if (runtimeLine && data) {
    const t = data.transport;
    const owner = t && t.owner
      ? `${t.owner.project_id || ''} · ${transportLabel(t.owner.operation, TRANSPORT_OP_LABELS)} · ${transportLabel(t.owner.stage, TRANSPORT_STAGE_LABELS)}`
      : 'no owner';
    runtimeLine.textContent = `Runtime: ${data.runtime || 'unknown'} · Transport: ${owner} · Queue: ${(t && t.pending || []).length}`;
    if (data.runtime) runtimeLine.title = data.runtime;
  }
}
function selectedSlotForOps() {
  const project = (previewProjects || []).find((entry) => entry.id === selectedProjectId) || null;
  if (!project) return { project: null, pair: null, eng: {} };
  const pairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
  const pair = (project.pairs_raw || []).find((entry) => entry.id === pairId)
    || (project.pairs_raw || []).find((entry) => entry.id === project.active_pair_id)
    || (project.pairs_raw || [])[0] || null;
  const eng = (pair && typeof pairEngFor === 'function' ? pairEngFor(project, pair) : null)
    || engineState[project.id] || {};
  return { project, pair, eng };
}
async function reviveUnresolvedTurn(triggerBtn) {
  if (typeof post !== 'function' || typeof selectedProjectId === 'undefined' || !selectedProjectId) return;
  if (triggerBtn) {
    if (!triggerBtn.dataset) triggerBtn.dataset = {};
    const armed = Number(triggerBtn.dataset.reviveArmUntil || 0) > Date.now();
    if (!armed) {
      triggerBtn.dataset.reviveArmUntil = String(Date.now() + 10000);
      triggerBtn.dataset.reviveLabel = triggerBtn.textContent || '';
      triggerBtn.textContent = 'Confirm revive — pause, deliver, resume';
      if (typeof setTimeout === 'function') {
        setTimeout(() => {
          if (triggerBtn.dataset) triggerBtn.dataset.reviveArmUntil = '0';
          if (triggerBtn.dataset && triggerBtn.dataset.reviveLabel) triggerBtn.textContent = triggerBtn.dataset.reviveLabel;
        }, 10000);
      }
      return;
    }
    triggerBtn.dataset.reviveArmUntil = '0';
    if (triggerBtn.dataset.reviveLabel) triggerBtn.textContent = triggerBtn.dataset.reviveLabel;
  }
  const noteRevive = (msg) => {
    if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
      projectNotes[selectedProjectId] = msg;
    }
    if (typeof renderActiveOverview === 'function') renderActiveOverview();
  };
  const revivePayload = (withId) => {
    const p = typeof pairPayload === 'function'
      ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
      : { project_id: selectedProjectId };
    if (withId && typeof selectedSlotForOps === 'function') {
      const nowEng = selectedSlotForOps().eng || {};
      const opId = (nowEng.unresolved_detail && nowEng.unresolved_detail.operation_id)
        || (nowEng.unresolved && typeof nowEng.unresolved === 'object' ? nowEng.unresolved.operation_id : null);
      if (opId) p.id = opId;
    }
    return p;
  };
  const waitForEng = async (predicate, timeoutMs, stepMs) => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (typeof refresh === 'function') await refresh();
      const nowEng = typeof selectedSlotForOps === 'function' ? (selectedSlotForOps().eng || {}) : {};
      if (predicate(nowEng)) return nowEng;
      await new Promise((resolve) => setTimeout(resolve, stepMs));
    }
    return null;
  };
  try {
    let slotNow = typeof selectedSlotForOps === 'function' ? (selectedSlotForOps().eng || {}) : {};
    if (slotNow.status === 'running' || slotNow.status === 'starting') {
      noteRevive('Revive: pausing at the fence…');
      const pauseSlot = {};
      const pauseResult = await post('/api/pause', revivePayload(false), null, true, pauseSlot);
      if (!pauseResult) throw new Error(pauseSlot.error || lastPostError || 'pause failed');
      const pausedEng = await waitForEng((eng) => eng.status !== 'running' && eng.status !== 'starting', 120000, 1000);
      if (!pausedEng) throw new Error('loop did not pause at the fence; use Stop, then Deliver, then Resume');
    }
    noteRevive('Revive: delivering pending payload (receipt-checked)…');
    const deliverStartedSec = Date.now() / 1000;
    const deliverSlot = {};
    const deliverResult = await post('/api/deliver_unresolved', revivePayload(true), null, true, deliverSlot);
    if (!deliverResult || deliverResult.ok === false) {
      throw new Error(deliverSlot.error || lastPostError || 'deliver failed');
    }
    const deliveredEng = await waitForEng((eng) => {
      if (!eng.unresolved) return true;
      const reason = String((eng.unresolved_detail && eng.unresolved_detail.reason) || '');
      const refencedAt = eng.unresolved_detail && eng.unresolved_detail.operator_redelivery_at;
      // Only abort on a re-fence stamped by THIS attempt; a stale
      // "Manual redelivery failed" reason from an earlier attempt must
      // not abort the chain while its own attempt is still running.
      if (reason.startsWith('Manual redelivery failed')
          && typeof refencedAt === 'number' && refencedAt >= deliverStartedSec - 2) throw new Error(reason);
      return false;
    }, 600000, 2000);
    if (!deliveredEng) throw new Error('delivery still in progress after 600s; check Current Activity before resuming manually');
    noteRevive('Revive: delivery confirmed — resuming turn…');
    const resumeSlot = {};
    const resumeResult = await post('/api/resume', revivePayload(false), null, true, resumeSlot);
    if (!resumeResult) throw new Error(resumeSlot.error || lastPostError || 'resume failed');
    noteRevive('Revive complete: turn resumed — target response expected next.');
  } catch (err) {
    noteRevive(`Revive stopped safely: ${err && err.message ? err.message : err}`);
  }
  if (typeof renderActiveOverview === 'function') renderActiveOverview();
}
function renderOperationsControls() {
  const { project, pair, eng } = selectedSlotForOps();
  const statusLine = $('operations_status_line');
  const emergencyBtn = $('ops_emergency_stop');
  const releaseBtn = $('ops_release_emergency');
  const emergency = !!(eng && eng.emergency_stopped);
  const active = !!(eng && (eng.status === 'running' || eng.status === 'starting' || eng.status === 'paused' || isPairPaused(eng)));
  if (statusLine) {
    statusLine.textContent = project
      ? `Selected slot: ${displayName(project, previewProjects)} · ${emergency ? 'EMERGENCY STOPPED (journal hold)' : (eng.status || 'not started')}${eng.phase ? ` · ${phaseLabel(eng.phase) || eng.phase}` : ''}`
      : 'Selected slot: none';
  }
  if (emergencyBtn) {
    const armed = emergencyBtn.dataset && Number(emergencyBtn.dataset.armUntil || 0) > Date.now();
    emergencyBtn.disabled = !project || !active || emergency || requestBusy;
    emergencyBtn.textContent = armed ? 'Confirm emergency stop' : 'Emergency stop selected slot';
    emergencyBtn.title = 'Interrupt the selected slot now and set a journal emergency hold (released explicitly below)';
  }
  if (releaseBtn) {
    releaseBtn.disabled = !project || !emergency || requestBusy;
    releaseBtn.title = emergency
      ? 'Re-verify destinations, clear the emergency hold, and stay stopped (Start remains explicit)'
      : 'No emergency hold on the selected slot';
  }
}
function renderProjectAdminList(locked) {
  const list = $('project_admin_list');
  if (!list || typeof list.replaceChildren !== 'function') return;
  const signature = (previewProjects || [])
    .map((project) => `${project.id}:${project.name || ''}`)
    .join('|') + `|locked:${locked ? 1 : 0}|busy:${requestBusy ? 1 : 0}`;
  if (!list.dataset) list.dataset = {};
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  list.replaceChildren(...(previewProjects || []).map((project) => {
    const row = document.createElement('div');
    row.className = 'project-row startup-auto-row project-admin-row';
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'project-name-input';
    input.value = project.name || '';
    input.disabled = !!locked || !!requestBusy;
    input.setAttribute('aria-label', `Name for ${project.name || 'project'}`);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn small-btn';
    btn.textContent = 'Rename';
    btn.disabled = !!locked || !!requestBusy;
    btn.title = `Rename ${project.name || 'project'} (pinned by id)`;
    btn.onclick = async () => {
      const name = input.value.trim();
      if (!name || name === project.name) return;
      btn.disabled = true;
      input.disabled = true;
      await post('/api/project_name', { id: project.id, name });
      await refresh();
    };
    row.append(input, btn);
    return row;
  }));
}
let agentPromptsLoaded = false;
let agentRuntimeInfo = null;
function renderAgentPromptList(containerId, entries) {
  const wrap = $(containerId);
  if (!wrap || typeof wrap.replaceChildren !== 'function') return;
  if (!entries || !entries.length) {
    wrap.replaceChildren(Object.assign(document.createElement('div'), { className: 'sub', textContent: 'No prompt files.' }));
    return;
  }
  wrap.replaceChildren(...entries.map((entry) => {
    const row = document.createElement('div');
    row.className = 'project-row startup-auto-row';
    const label = document.createElement('span');
    label.className = 'sub';
    label.textContent = entry.label || entry.id || 'Prompt';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn small-btn ghost';
    btn.textContent = 'Copy';
    btn.title = 'Copy prompt text to the clipboard';
    btn.onclick = () => { if (typeof copyBindingText === 'function') void copyBindingText(entry.text || '', btn); };
    row.append(label, btn);
    return row;
  }));
}
const AGENT_CATALOG = [
  { id: 'chatgpt', name: 'ChatGPT', status: 'active', summary: 'Browser automation via Chrome for Planner or Worker turns.', actionLabel: 'Submission settings', actionFocus: 'cfg-browser' },
  { id: 'opencode', name: 'OpenCode', status: 'active', summary: 'Local CLI/server sessions with per-slot model overrides and Recovery Agent.', actionLabel: 'AI Models', actionTab: 'models' },
  { id: 'vscode', name: 'VS Code', status: 'planned', summary: 'IDE extension/session adapter not wired in backend yet.' },
  { id: 'claude', name: 'Claude', status: 'planned', summary: 'Direct Claude adapter not wired in backend yet. Use OpenCode model override for Claude models today.' },
  { id: 'antigravity', name: 'Antigravity', status: 'planned', summary: 'Antigravity adapter not wired in backend yet.' },
  { id: 'gemini', name: 'Gemini', status: 'planned', summary: 'Direct Gemini adapter not wired in backend yet. Use OpenCode model override for Gemini models today.' },
];
function renderAgentCatalog() {
  const grid = $('agent_catalog_grid');
  if (!grid || typeof grid.replaceChildren !== 'function') return;
  const counts = {
    chatgpt: { planner: 0, worker: 0 },
    opencode: { planner: 0, worker: 0 },
  };
  for (const proj of (previewProjects || [])) {
    for (const p of (proj.pairs_raw || [])) {
      if (!pairConfigured(p)) continue;
      const pKind = (p.planner_kind || 'chatgpt') === 'opencode' ? 'opencode' : 'chatgpt';
      const wKind = (p.worker_kind || 'opencode') === 'chatgpt' ? 'chatgpt' : 'opencode';
      counts[pKind].planner += 1;
      counts[wKind].worker += 1;
    }
  }
  const allowCount = (typeof modelRanking !== 'undefined' && Array.isArray(modelRanking)) ? modelRanking.filter((s) => /^[^\s/]+\/[^\s]+/.test(String(s || '').trim())).length : 0;
  const bgToggle = $('background_submission_toggle');
  const bgOn = !!(bgToggle && bgToggle.getAttribute('aria-checked') === 'true');
  const bgMethodEl = $('background_method');
  const bgMethod = bgMethodEl && bgMethodEl.value === 'enter' ? 'Enter' : 'Send click';
  const recoveryEl = $('master_worker_session');
  const recoveryId = recoveryEl && recoveryEl.value ? recoveryEl.value.trim() : '';
  const { eng: selEng } = typeof selectedSlotForOps === 'function' ? selectedSlotForOps() : {};
  const activeModel = (selEng && selEng.worker_model) || 'session default';
  const sig = [
    counts.chatgpt.planner, counts.chatgpt.worker,
    counts.opencode.planner, counts.opencode.worker,
    allowCount, bgOn ? 1 : 0, bgMethod, recoveryId, activeModel,
    JSON.stringify(agentRuntimeInfo || null),
  ].join('|');
  if (!grid.dataset) grid.dataset = {};
  if (grid.dataset.signature === sig) return;
  grid.dataset.signature = sig;
  grid.replaceChildren(...AGENT_CATALOG.map((agent) => {
    const card = document.createElement('div');
    card.className = 'agent-card' + (agent.status === 'planned' ? ' is-planned' : '');
    const head = document.createElement('div');
    head.className = 'agent-card-head';
    const name = document.createElement('span');
    name.className = 'agent-card-name';
    name.textContent = agent.name;
    const chip = document.createElement('span');
    chip.className = 'chip' + (agent.status === 'active' ? ' live' : '');
    chip.textContent = agent.status === 'active' ? 'Active' : 'Planned';
    head.append(name, chip);
    const desc = document.createElement('div');
    desc.className = 'sub';
    desc.textContent = agent.summary;
    const meta = document.createElement('div');
    meta.className = 'agent-card-meta';
    if (agent.id === 'chatgpt') {
      meta.textContent = `Planner ${counts.chatgpt.planner} · Worker ${counts.chatgpt.worker} · ${bgOn ? 'Background' : 'Foreground'} · ${bgMethod}`;
    } else if (agent.id === 'opencode') {
      meta.textContent = `Planner ${counts.opencode.planner} · Worker ${counts.opencode.worker} · Model: ${activeModel} · Allowlist: ${allowCount} · Recovery: ${recoveryId ? recoveryId.slice(0, 12) + '…' : 'not set'}`;
    } else {
      meta.textContent = 'Adapter pending';
    }
    card.append(head, desc, meta);
    const rt = (typeof agentRuntimeInfo === 'object' && agentRuntimeInfo) ? agentRuntimeInfo[agent.id] : null;
    if (rt && agent.status === 'active') {
      const specs = document.createElement('div');
      specs.className = 'agent-card-specs';
      const rows = agent.id === 'chatgpt'
        ? [
          ['CDP', `127.0.0.1:${rt.cdp_port ?? 9223}`],
          ['Profile', rt.profile || '~/.terminalbot/chrome-profile'],
          ['LaunchAgent', rt.launch_agent || 'com.relayx.chrome'],
        ]
        : [
          ['Binary', rt.bin || 'opencode'],
          ['Delivery', rt.worker_delivery || 'http_prompt'],
        ];
      for (const [k, v] of rows) {
        const line = document.createElement('div');
        line.className = 'agent-spec-row';
        const keyEl = document.createElement('span');
        keyEl.className = 'agent-spec-key';
        keyEl.textContent = k;
        const valEl = document.createElement('span');
        valEl.className = 'agent-spec-val mono';
        valEl.textContent = v;
        valEl.title = v;
        line.append(keyEl, valEl);
        specs.append(line);
      }
      card.append(specs);
    }
    if (agent.actionLabel) {
      const actions = document.createElement('div');
      actions.className = 'agent-card-actions';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn small-btn ghost';
      btn.textContent = agent.actionLabel;
      btn.onclick = () => {
        if (agent.actionTab && typeof selectConfigTab === 'function') {
          selectConfigTab(agent.actionTab, true);
        } else if (agent.actionFocus) {
          const target = $(agent.actionFocus);
          if (target && typeof target.scrollIntoView === 'function') target.scrollIntoView({ block: 'center' });
          const sel = target && typeof target.querySelector === 'function' ? target.querySelector('select') : null;
          if (sel && typeof sel.focus === 'function') sel.focus();
        }
      };
      actions.append(btn);
      card.append(actions);
    }
    return card;
  }));
}
let modelFallbackEnabled = false;
let modelRanking = [];
let modelRankingDirty = false;
let availableOpencodeModels = [];
let modelSyncBusy = false;
let modelTestResults = {};
let modelTestSessions = [];
let modelTestSessionsLoaded = false;
let modelTestSessionsBusy = false;
function renderTestSessionOptions() {
  const sel = $('model_test_session_select');
  const input = $('model_test_session');
  if (!sel || typeof sel.replaceChildren !== 'function') return;
  const currentVal = input && typeof input.value === 'string' ? input.value.trim() : '';
  const opts = [Object.assign(document.createElement('option'), { value: '', textContent: modelTestSessions.length ? 'Select OpenCode session…' : 'No sessions loaded yet' })];
  for (const s of modelTestSessions) {
    const sid = String(s.session_id || '').trim();
    if (!sid) continue;
    const title = String(s.title || '').trim();
    const opt = document.createElement('option');
    opt.value = sid;
    opt.textContent = title ? `${title} · ${sid}` : sid;
    opts.push(opt);
  }
  sel.replaceChildren(...opts);
  if (currentVal && modelTestSessions.some((s) => String(s.session_id || '').trim() === currentVal)) {
    sel.value = currentVal;
  }
}
async function loadModelTestSessions(force) {
  if (modelTestSessionsBusy || (modelTestSessionsLoaded && !force)) return;
  const line = $('agent_status_line');
  modelTestSessionsBusy = true;
  if (line && force) line.textContent = 'Loading OpenCode sessions…';
  try {
    const resp = await fetch('/api/worker_sessions', { cache: 'no-store' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) throw new Error(data.error || `HTTP ${resp.status}`);
    const rows = Array.isArray(data.sessions) ? data.sessions.slice() : [];
    rows.sort((a, b) => (b.updated || 0) - (a.updated || 0));
    modelTestSessions = rows;
    modelTestSessionsLoaded = true;
    renderTestSessionOptions();
    if (line && force) line.textContent = `Loaded ${rows.length} OpenCode session${rows.length === 1 ? '' : 's'}.`;
  } catch (err) {
    if (line && force) line.textContent = `Could not load sessions: ${err.message || err}`;
  } finally {
    modelTestSessionsBusy = false;
  }
}
function splitModelRef(entry) {
  const raw = String(entry || '').trim();
  const hash = raw.indexOf('#');
  if (hash === -1) return { base: raw, variant: '' };
  return { base: raw.slice(0, hash).trim(), variant: raw.slice(hash + 1).trim() };
}
function joinModelRef(base, variant) {
  const b = String(base || '').trim();
  const v = String(variant || '').trim();
  return v ? `${b}#${v}` : b;
}
function isFreeModelId(modelId) {
  return /(?:^|[:\-_/])free(?:$|[:\-_/])/i.test(splitModelRef(modelId).base);
}
function moveModelToRank(fromIdx, rawRank) {
  if (!modelRanking.length || fromIdx < 0 || fromIdx >= modelRanking.length) return;
  const parsed = Number.parseInt(String(rawRank), 10);
  if (!Number.isFinite(parsed)) return;
  const clamped = Math.max(1, Math.min(modelRanking.length, parsed));
  const targetIdx = clamped - 1;
  if (targetIdx === fromIdx) return;
  const copy = modelRanking.slice();
  const [item] = copy.splice(fromIdx, 1);
  copy.splice(targetIdx, 0, item);
  modelRanking = copy;
  modelRankingDirty = true;
}
function updateModelDatalist() {
  const dl = $('model_ranking_datalist');
  if (!dl || typeof dl.replaceChildren !== 'function') return;
  dl.replaceChildren(...availableOpencodeModels.map((modelId) => {
    const opt = document.createElement('option');
    opt.value = modelId;
    return opt;
  }));
}
async function fetchAllOpencodeModels(forceRefresh) {
  const line = $('agent_status_line');
  modelSyncBusy = true;
  if (line) line.textContent = 'Fetching models from OpenCode…';
  try {
    const url = forceRefresh ? '/api/worker_models?refresh=1' : '/api/worker_models';
    const resp = await fetch(url, { cache: 'no-store' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    const list = Array.isArray(data.models) ? data.models.map((s) => String(s).trim()).filter(Boolean) : [];
    availableOpencodeModels = Array.from(new Set(list));
    updateModelDatalist();
    return availableOpencodeModels;
  } catch (err) {
    if (line) line.textContent = `Could not sync OpenCode models: ${err.message || err}`;
    return null;
  } finally {
    modelSyncBusy = false;
  }
}
async function testSingleModel(modelRef, locked) {
  const line = $('agent_status_line');
  const sessionInput = $('model_test_session');
  const sessionId = sessionInput && typeof sessionInput.value === 'string' ? sessionInput.value.trim() : '';
  if (!sessionId) {
    modelTestResults[modelRef] = { status: 'fail', latency_ms: 0, detail: 'Set a Test session ID first.' };
    if (line) line.textContent = 'Set a dedicated Test session ID above before testing (prevents creating new OpenCode sessions).';
    if (sessionInput && typeof sessionInput.focus === 'function') sessionInput.focus();
    renderModelRanking(locked);
    return;
  }
  modelTestResults[modelRef] = { status: 'testing', latency_ms: 0, detail: 'Testing…' };
  if (line) line.textContent = `Testing ${modelRef} in ${sessionId}…`;
  renderModelRanking(locked);
  try {
    const resp = await fetch('/api/test_worker_model', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': typeof csrf === 'string' ? csrf : '',
        'Origin': location.origin,
      },
      body: JSON.stringify({ model: modelRef, session_id: sessionId }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const msg = data.error || data.detail || `HTTP ${resp.status}`;
      modelTestResults[modelRef] = { status: 'fail', latency_ms: 0, detail: msg };
      if (line) line.textContent = `${modelRef} failed: ${msg}`;
    } else if (data.ok) {
      modelTestResults[modelRef] = { status: 'ok', latency_ms: data.latency_ms || 0, detail: data.detail || 'OK' };
      const secs = ((data.latency_ms || 0) / 1000).toFixed(1);
      if (line) line.textContent = `${modelRef} works (${secs}s).`;
    } else {
      const msg = data.detail || 'Probe failed';
      modelTestResults[modelRef] = { status: 'fail', latency_ms: data.latency_ms || 0, detail: msg };
      if (line) line.textContent = `${modelRef} failed: ${msg}`;
    }
  } catch (err) {
    const msg = err.message || String(err);
    modelTestResults[modelRef] = { status: 'fail', latency_ms: 0, detail: msg };
    if (line) line.textContent = `${modelRef} failed: ${msg}`;
  }
  renderModelRanking(locked);
}
function renderModelRanking(locked) {
  const toggle = $('model_fallback_toggle');
  if (toggle) {
    toggle.setAttribute('aria-checked', modelFallbackEnabled ? 'true' : 'false');
    const st = typeof toggle.querySelector === 'function' ? toggle.querySelector('.toggle-state') : null;
    if (st) st.textContent = modelFallbackEnabled ? 'On' : 'Off';
    toggle.disabled = !!requestBusy;
    if (!toggle.onclick) {
      toggle.onclick = () => {
        modelFallbackEnabled = !modelFallbackEnabled;
        modelRankingDirty = true;
        renderModelRanking(locked);
      };
    }
  }
  const fbStatus = $('model_fallback_status');
  if (fbStatus) {
    fbStatus.textContent = modelFallbackEnabled
      ? (modelRanking.length
          ? `Fallback preference saved as On (${modelRanking.length} ranked). Automation switches down this rank order on quota, rate-limit, or token-limit errors.`
          : 'Fallback is On, but no models are ranked yet. Add or sync models below.')
      : 'Fallback is off — RelayX will not impose a model order from here yet.';
  }
  const list = $('model_ranking_list');
  if (list && typeof list.replaceChildren === 'function') {
    const testSig = modelRanking.map((m) => {
      const r = modelTestResults[m];
      return r ? `${r.status}:${r.latency_ms}` : '';
    }).join(',');
    const sig = `${modelRanking.join('\n')}|busy:${requestBusy || modelSyncBusy ? 1 : 0}|t:${testSig}`;
    if (!list.dataset) list.dataset = {};
    if (list.dataset.signature !== sig) {
      list.dataset.signature = sig;
      if (!modelRanking.length) {
        list.replaceChildren(Object.assign(document.createElement('div'), {
          className: 'sub',
          textContent: 'No ranked models yet. Click "Sync from OpenCode" or add provider/model entries below.',
        }));
      } else {
        list.replaceChildren(...modelRanking.map((modelId, idx) => {
          const { base, variant } = splitModelRef(modelId);
          const row = document.createElement('div');
          row.className = 'model-rank-row';
          const rankInput = document.createElement('input');
          rankInput.type = 'number';
          rankInput.className = 'model-rank-input';
          rankInput.min = '1';
          rankInput.max = String(modelRanking.length);
          rankInput.value = String(idx + 1);
          rankInput.setAttribute('aria-label', `Rank for ${modelId}`);
          rankInput.disabled = !!requestBusy || !!modelSyncBusy;
          const commitRank = () => {
            const before = modelRanking.join('\n');
            moveModelToRank(idx, rankInput.value);
            if (modelRanking.join('\n') !== before) {
              renderModelRanking(locked);
            } else {
              rankInput.value = String(idx + 1);
            }
          };
          rankInput.onchange = commitRank;
          rankInput.onkeydown = (event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              commitRank();
            }
          };
          const name = document.createElement('span');
          name.className = 'model-rank-name';
          name.textContent = base;
          name.title = modelId;
          const variantInput = document.createElement('input');
          variantInput.type = 'text';
          variantInput.className = 'model-variant-input';
          variantInput.setAttribute('list', 'model_variant_datalist');
          variantInput.placeholder = 'variant';
          variantInput.value = variant;
          variantInput.setAttribute('aria-label', `Variant for ${base}`);
          variantInput.title = 'Optional thinking/variant level (e.g. low, medium, high)';
          variantInput.disabled = !!requestBusy || !!modelSyncBusy;
          const commitVariant = () => {
            const nextRef = joinModelRef(base, variantInput.value);
            if (nextRef !== modelId) {
              const copy = modelRanking.slice();
              copy[idx] = nextRef;
              modelRanking = copy;
              modelRankingDirty = true;
              renderModelRanking(locked);
            }
          };
          variantInput.onchange = commitVariant;
          variantInput.onkeydown = (event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              commitVariant();
            }
          };
          const actions = document.createElement('span');
          actions.className = 'model-rank-actions';
          if (isFreeModelId(base)) {
            const freeTag = document.createElement('span');
            freeTag.className = 'model-free-tag';
            freeTag.textContent = 'free';
            actions.append(freeTag);
          }
          const testRes = modelTestResults[modelId];
          if (testRes) {
            const badge = document.createElement('span');
            badge.className = `model-test-badge is-${testRes.status}`;
            if (testRes.status === 'testing') {
              badge.textContent = 'testing…';
            } else if (testRes.status === 'ok') {
              badge.textContent = `OK ${((testRes.latency_ms || 0) / 1000).toFixed(1)}s`;
            } else {
              badge.textContent = 'fail';
            }
            badge.title = testRes.detail || '';
            actions.append(badge);
          }
          const testBtn = document.createElement('button');
          testBtn.type = 'button';
          testBtn.className = 'btn small-btn ghost model-test-btn';
          testBtn.textContent = 'Test';
          testBtn.title = `Send a quick test prompt to ${modelId}`;
          testBtn.setAttribute('aria-label', `Test ${modelId}`);
          testBtn.disabled = !!requestBusy || !!modelSyncBusy || (testRes && testRes.status === 'testing');
          testBtn.onclick = () => { void testSingleModel(modelId, locked); };
          const upBtn = document.createElement('button');
          upBtn.type = 'button';
          upBtn.className = 'btn small-btn ghost';
          upBtn.textContent = '↑';
          upBtn.title = 'Move up';
          upBtn.setAttribute('aria-label', `Move ${modelId} up`);
          upBtn.disabled = idx === 0 || !!requestBusy || !!modelSyncBusy;
          upBtn.onclick = () => {
            moveModelToRank(idx, idx);
            renderModelRanking(locked);
          };
          const downBtn = document.createElement('button');
          downBtn.type = 'button';
          downBtn.className = 'btn small-btn ghost';
          downBtn.textContent = '↓';
          downBtn.title = 'Move down';
          downBtn.setAttribute('aria-label', `Move ${modelId} down`);
          downBtn.disabled = idx >= modelRanking.length - 1 || !!requestBusy || !!modelSyncBusy;
          downBtn.onclick = () => {
            moveModelToRank(idx, idx + 2);
            renderModelRanking(locked);
          };
          const rmBtn = document.createElement('button');
          rmBtn.type = 'button';
          rmBtn.className = 'btn small-btn ghost';
          rmBtn.textContent = '×';
          rmBtn.title = 'Remove';
          rmBtn.setAttribute('aria-label', `Remove ${modelId}`);
          rmBtn.disabled = !!requestBusy || !!modelSyncBusy;
          rmBtn.onclick = () => {
            modelRanking = modelRanking.filter((_, i) => i !== idx);
            modelRankingDirty = true;
            renderModelRanking(locked);
          };
          actions.append(testBtn, upBtn, downBtn, rmBtn);
          row.append(rankInput, name, variantInput, actions);
          return row;
        }));
      }
    }
  }
  const addInput = $('model_ranking_input');
  const addBtn = $('model_ranking_add');
  if (addBtn && !addBtn.onclick) {
    const doAdd = () => {
      const raw = addInput && typeof addInput.value === 'string' ? addInput.value.trim() : '';
      if (!raw) return;
      if (!modelRanking.includes(raw)) {
        modelRanking = modelRanking.concat(raw);
        modelRankingDirty = true;
      }
      if (addInput) addInput.value = '';
      renderModelRanking(locked);
    };
    addBtn.onclick = doAdd;
    if (addInput && !addInput.onkeydown) {
      addInput.onkeydown = (event) => {
        if (event.key === 'Enter') {
          event.preventDefault();
          doAdd();
        }
      };
    }
  }
  const syncBtn = $('sync_opencode_models');
  if (syncBtn) {
    syncBtn.disabled = !!requestBusy || !!modelSyncBusy;
    if (!syncBtn.onclick) {
      syncBtn.onclick = async () => {
        renderModelRanking(locked);
        const fetched = await fetchAllOpencodeModels(true);
        const line = $('agent_status_line');
        if (fetched !== null) {
          if (!fetched.length) {
            if (line) line.textContent = 'OpenCode returned no models; existing list kept unchanged.';
          } else {
            const availSet = new Set(fetched);
            const kept = [];
            const keptBases = new Set();
            let removed = 0;
            for (const entry of modelRanking) {
              const { base } = splitModelRef(entry);
              if (availSet.has(base)) {
                kept.push(entry);
                keptBases.add(base);
              } else {
                removed += 1;
              }
            }
            let added = 0;
            for (const m of fetched) {
              if (!keptBases.has(m)) {
                keptBases.add(m);
                kept.push(m);
                added += 1;
              }
            }
            if (added > 0 || removed > 0) {
              modelRanking = kept;
              modelRankingDirty = true;
            }
            const freeCount = fetched.filter(isFreeModelId).length;
            if (line) line.textContent = `Synced ${fetched.length} OpenCode models (${added} added, ${removed} removed, ${freeCount} free). Save ranking to persist.`;
          }
        }
        renderModelRanking(locked);
      };
    }
  }
  const freeBtn = $('enable_free_models');
  if (freeBtn) {
    freeBtn.disabled = !!requestBusy || !!modelSyncBusy;
    if (!freeBtn.onclick) {
      freeBtn.onclick = async () => {
        const line = $('agent_status_line');
        let pool = availableOpencodeModels.length ? availableOpencodeModels : await fetchAllOpencodeModels(true);
        if (pool === null) {
          renderModelRanking(locked);
          return;
        }
        const combined = [];
        const seenBases = new Set();
        for (const entry of modelRanking) {
          const { base } = splitModelRef(entry);
          if (!seenBases.has(base)) { seenBases.add(base); combined.push(entry); }
        }
        for (const m of pool) {
          if (!seenBases.has(m)) { seenBases.add(m); combined.push(m); }
        }
        const freeOnes = combined.filter(isFreeModelId);
        const paidOnes = combined.filter((m) => !isFreeModelId(m));
        if (!freeOnes.length) {
          if (line) line.textContent = 'No models marked "free" were found in the synced list.';
          renderModelRanking(locked);
          return;
        }
        modelRanking = freeOnes.concat(paidOnes);
        modelRankingDirty = true;
        if (line) line.textContent = `Enabled ${freeOnes.length} free model(s) at top of ranking. Save ranking to persist.`;
        renderModelRanking(locked);
      };
    }
  }
  const testSessSel = $('model_test_session_select');
  if (testSessSel) {
    testSessSel.disabled = !!requestBusy || !!modelTestSessionsBusy;
    if (!testSessSel.onchange) {
      testSessSel.onchange = () => {
        const sid = testSessSel.value.trim();
        const input = $('model_test_session');
        if (sid && input) {
          input.value = sid;
          modelRankingDirty = true;
        }
      };
    }
  }
  const loadSessBtn = $('load_test_sessions');
  if (loadSessBtn) {
    loadSessBtn.disabled = !!requestBusy || !!modelTestSessionsBusy;
    if (!loadSessBtn.onclick) {
      loadSessBtn.onclick = () => { void loadModelTestSessions(true); };
    }
  }
  const saveBtn = $('save_model_ranking');
  if (saveBtn) {
    saveBtn.disabled = !!requestBusy || !!modelSyncBusy;
    if (!saveBtn.onclick) {
      saveBtn.onclick = async () => {
        const line = $('agent_status_line');
        const sessionInput = $('model_test_session');
        const result = await post('/api/settings', {
          model_allowlist: modelRanking.join('\n'),
          model_fallback_enabled: modelFallbackEnabled,
          model_test_session: sessionInput && typeof sessionInput.value === 'string' ? sessionInput.value.trim() : '',
        }, line);
        if (result && result.ok) {
          modelRankingDirty = false;
          if (line) line.textContent = modelFallbackEnabled
            ? 'Saved model ranking (fallback preference On; auto-switch not yet enforced).'
            : 'Saved model ranking (fallback stays Off).';
        }
      };
    }
  }
}
function renderAgentControls(locked) {
  if (typeof renderAgentCatalog === 'function') renderAgentCatalog();
  if (typeof renderModelRanking === 'function') renderModelRanking(locked);
  const { project, pair, eng } = typeof selectedSlotForOps === 'function' ? selectedSlotForOps() : {};
  // --- Worker model for the selected slot (pinned change) ---
  const modelRow = $('agent_model_row');
  if (modelRow && typeof modelRow.replaceChildren === 'function') {
    const pairKey = project && pair ? `${project.id}:${pair.id || ''}` : '';
    const currentModel = (eng && eng.worker_model) || '';
    if (!modelRow.dataset) modelRow.dataset = {};
    if (modelRow.dataset.pairKey !== pairKey) {
      modelRow.dataset.pairKey = pairKey;
      modelRow.replaceChildren();
      if (project && pair) {
        const label = document.createElement('span');
        label.className = 'sub';
        label.setAttribute('data-agent-current', '1');
        label.textContent = `Worker model: ${currentModel || 'session default'}`;
        const select = document.createElement('select');
        select.className = 'agent-model-select';
        select.setAttribute('aria-label', 'Worker model for selected slot');
        const fallbackModels = (typeof modelRanking !== 'undefined' && Array.isArray(modelRanking))
          ? modelRanking.map((s) => String(s || '').trim()).filter((s) => /^[^\s/]+\/[^\s]+/.test(s))
          : [];
        const fillModels = (models) => {
          const opts = [];
          const seen = new Set();
          const addOpt = (value, text) => {
            if (seen.has(value)) return;
            seen.add(value);
            const opt = document.createElement('option');
            opt.value = value;
            opt.textContent = text;
            opts.push(opt);
          };
          if (currentModel) addOpt(currentModel, `${currentModel} (current)`);
          addOpt('', 'Session default (clear override)');
          for (const m of models) addOpt(m, m);
          select.replaceChildren(...opts);
          select.value = currentModel;
        };
        fillModels(fallbackModels);
        const applyBtn = document.createElement('button');
        applyBtn.type = 'button';
        applyBtn.className = 'btn small-btn';
        applyBtn.textContent = 'Apply model';
        applyBtn.title = 'Change the Worker model for subsequent deliveries on this slot';
        applyBtn.onclick = async () => {
          const line = $('agent_status_line');
          const payload = { project_id: project.id, model: select.value || '' };
          if (pair.id) payload.pair_id = pair.id;
          applyBtn.disabled = true;
          const slot = {};
          const result = await post('/api/change_worker_model', payload, null, true, slot);
          if (line) line.textContent = result && result.ok
            ? `Worker model changed to ${result.model || 'session default'} (applies to subsequent deliveries).${result.warning ? ' Warning: ' + result.warning : ''}`
            : `Change model failed: ${slot.error || lastPostError || 'unknown error'}`;
          if (typeof refresh === 'function') await refresh();
        };
        modelRow.append(label, select, applyBtn);
        try {
          if (typeof fetch === 'function') {
            const qs = new URLSearchParams();
            qs.set('project_id', project.id);
            if (pair.id) qs.set('pair_id', pair.id);
            const fetchKey = `wm:${qs.toString()}`;
            const burst = window.__workerModelsFetchKey === fetchKey
              && Date.now() - (window.__workerModelsFetchedAt || 0) < 2000;
            window.__workerModelsFetchKey = fetchKey;
            window.__workerModelsFetchedAt = burst ? window.__workerModelsFetchedAt : Date.now();
            if (!burst) fetch(`/api/worker_models?${qs.toString()}`, { cache: 'no-store' })
              .then((r) => (r && r.ok ? r.json() : null))
              .then((data) => {
                if (!data || !Array.isArray(data.models) || !data.models.length) return;
                if (modelRow.dataset.pairKey !== pairKey) return;
                fillModels(data.models.filter((m) => typeof m === 'string' && /^[^\s/]+\/[^\s]+$/.test(m)));
                const cur = data.current || currentModel;
                if (cur) select.value = [...select.options].some((o) => o.value === cur) ? cur : select.value;
                window.__workerModelsFetchedAt = Date.now();
              })
              .catch(() => {});
          }
        } catch (e) { /* allowlist fallback already rendered */ }
      } else {
        modelRow.append(Object.assign(document.createElement('div'), { className: 'sub', textContent: 'No slot selected.' }));
      }
    } else if (project && pair) {
      const cur = modelRow.querySelector('[data-agent-current]');
      if (cur) cur.textContent = `Worker model: ${currentModel || 'session default'}`;
      const applyBtn = modelRow.querySelector('button');
      if (applyBtn) applyBtn.disabled = !!requestBusy;
    }
  }
  // --- Slot bindings for the selected project ---
  const bindings = $('agent_binding_list');
  if (bindings && typeof bindings.replaceChildren === 'function') {
    const signature = project
      ? `${project.id}|${(project.pairs_raw || []).map((p) => `${p.id}:${p.title || ''}:${p.worker_title || ''}:${p.worker_session || ''}`).join('|')}|locked:${locked ? 1 : 0}`
      : 'none';
    if (!bindings.dataset) bindings.dataset = {};
    if (bindings.dataset.signature !== signature) {
      bindings.dataset.signature = signature;
      if (!project) {
        bindings.replaceChildren(Object.assign(document.createElement('div'), { className: 'sub', textContent: 'No project selected.' }));
      } else {
        bindings.replaceChildren(...(project.pairs_raw || []).map((slotPair) => {
          const configured = typeof pairConfigured === 'function' ? pairConfigured(slotPair) : !!slotPair.planner_url;
          const row = document.createElement('div');
          row.className = 'project-row startup-auto-row';
          const label = document.createElement('span');
          label.className = 'sub';
          label.textContent = configured
            ? `${formatSlotName(slotPair)} · Planner (${slotPair.planner_kind === 'opencode' ? 'OpenCode' : 'ChatGPT'}) ${slotPair.title ? `“${slotPair.title}”` : 'configured'} · Worker (${slotPair.worker_kind === 'chatgpt' ? 'ChatGPT' : 'OpenCode'}) ${slotPair.worker_title ? `“${slotPair.worker_title}”` : slotPair.worker_session ? 'linked' : 'missing'}${(pairEngFor(project, slotPair) && pairEngFor(project, slotPair).worker_model) ? ` · Model ${pairEngFor(project, slotPair).worker_model}` : ''}`
            : `${formatSlotName(slotPair)} · Not configured yet`;
          const rotateBtn = document.createElement('button');
          rotateBtn.type = 'button';
          rotateBtn.className = 'btn small-btn ghost';
          rotateBtn.textContent = configured ? 'Rotate binding' : 'Configure slot';
          rotateBtn.disabled = !!locked || !!requestBusy;
          rotateBtn.onclick = (event) => {
            event.stopPropagation();
            if (typeof openBindingDrawer === 'function') void openBindingDrawer(project.id, slotPair.id || '', rotateBtn);
          };
          const overviewBtn = document.createElement('button');
          overviewBtn.type = 'button';
          overviewBtn.className = 'btn small-btn ghost';
          overviewBtn.textContent = 'Overview';
          overviewBtn.onclick = (event) => {
            event.stopPropagation();
            if (typeof selectSidebarPair === 'function') void selectSidebarPair(project.id, slotPair.id || '', 'overview');
          };
          row.append(label, rotateBtn, overviewBtn);
          return row;
        }));
      }
    }
  }
  // --- Operator prompt files (fetched once) ---
  if (!agentPromptsLoaded && typeof fetch === 'function') {
    agentPromptsLoaded = true;
    try {
      fetch('/api/prompts', { cache: 'no-store' })
        .then((r) => (r && r.ok ? r.json() : null))
        .then((data) => {
          if (!data) return;
          renderAgentPromptList('agent_planner_prompts', data.prompts);
          renderAgentPromptList('agent_worker_prompts', data.worker_prompts);
        })
        .catch(() => {});
    } catch (e) { /* lists stay empty */ }
  }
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
  renderTransportPanel();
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
  if (!dirty) {
    $('master_worker_session').value = data.master_worker_session || '';
  }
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
  if (typeof renderProjectAdminList === 'function') renderProjectAdminList(locked);
  if (data.agent_runtime) agentRuntimeInfo = data.agent_runtime;
  if (typeof renderAgentControls === 'function') renderAgentControls(locked);
  if (typeof loadTemplates === 'function') loadTemplates();
  if (!dirty && data.settings) {
    if ($('history_retention_days')) $('history_retention_days').value = data.history_retention_days == null ? '' : data.history_retention_days;
    if (data.runtime_tuning) renderTimingFields(data.runtime_tuning);
  }
  if (!modelRankingDirty && data.settings) {
    modelFallbackEnabled = !!data.model_fallback_enabled;
    modelRanking = Array.isArray(data.model_allowlist) ? data.model_allowlist.map((s) => String(s).trim()).filter(Boolean) : [];
    const testSessionEl = $('model_test_session');
    if (testSessionEl && document.activeElement !== testSessionEl) testSessionEl.value = data.model_test_session || '';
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
// ---- Ground-zero project cards: one card per project, funnel inside the selected card.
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
// UI-04A unified binding drawer state (presentation only; the save path is
// still commitProject/verifyProject against draftEdits + editingPairId).
let bindingDrawerProjectId = null;
let bindingDrawerPairId = null;
let bindingDrawerReturnFocusEl = null;
let bindingDrawerPaintSessions = null;
let addProjectReturnFocus = null;
let stopAllBusy = false;
function formatSlotName(pairOrName) {
  const raw = typeof pairOrName === 'string'
    ? pairOrName
    : ((pairOrName && (pairOrName.slot || pairOrName.name)) || '');
  const key = String(raw).trim().toLowerCase();
  if (key === 'development' || key === 'dev') return 'Dev';
  if (key === 'misc' || key === 'misc works' || key === 'misc_works' || key === 'misc-works') return 'Misc';
  if (key === 'reviewer' || key === 'review' || key === 'rev') return 'Rev';
  const fallback = typeof pairOrName === 'string'
    ? pairOrName
    : ((pairOrName && (pairOrName.name || pairOrName.slot)) || '');
  return String(fallback || 'Dev').trim();
}
function formatSlotIdentity(project, pair) {
  const proj = String((project && project.name) || 'Project').trim();
  const slot = formatSlotName(pair || (project && (project.active_slot || project.pair_name)) || '');
  return `${proj}.${slot}`;
}
function pairConfigured(pair) {
  if (!pair) return false;
  const planner = pair.planner_kind === 'opencode' ? pair.planner_session : pair.planner_url;
  const worker = pair.worker_kind === 'chatgpt' ? pair.worker_url : pair.worker_session;
  return !!(planner && worker);
}
function getEdit(project, isDraft) {
  const key = isDraft ? '__draft__' : project.id;
  if (!draftEdits[key]) {
    const targetPair = (!isDraft && editingPairId)
      ? ((project.pairs_raw || []).find((pair) => pair.id === editingPairId) || null) : null;
    const pairKind = targetPair && targetPair.planner_kind === 'opencode' ? 'opencode' : 'chatgpt';
    const workerKind = targetPair && targetPair.worker_kind === 'chatgpt' ? 'chatgpt' : 'opencode';
    draftEdits[key] = isDraft
      ? { name: '', planner_kind: 'chatgpt', planner_url: '', planner_session: '', worker_kind: 'opencode', worker_url: '', worker_session: '', auto_resume: false }
      : { name: project.name || '',
          planner_kind: pairKind,
          planner_url: targetPair ? (targetPair.planner_url || '') : (project.planner || ''),
          planner_session: targetPair ? (targetPair.planner_session || '') : '',
          worker_kind: workerKind,
          worker_url: targetPair ? (targetPair.worker_url || '') : '',
          worker_session: targetPair ? (targetPair.worker_session || '') : (project.worker || ''),
          auto_resume: !!project.auto_resume };
  }
  return draftEdits[key];
}
function syncEditFromProject(project) {
  const edit = getEdit(project, false);
  if (!projectEditing || lastEditedProjectId !== project.id) {
    const targetPair = editingPairId
      ? ((project.pairs_raw || []).find((pair) => pair.id === editingPairId) || null) : null;
    edit.name = project.name || '';
    edit.planner_kind = targetPair && targetPair.planner_kind === 'opencode' ? 'opencode' : 'chatgpt';
    edit.planner_url = targetPair ? (targetPair.planner_url || '') : (project.planner || '');
    edit.planner_session = targetPair ? (targetPair.planner_session || '') : '';
    edit.worker_kind = targetPair && targetPair.worker_kind === 'chatgpt' ? 'chatgpt' : 'opencode';
    edit.worker_url = targetPair ? (targetPair.worker_url || '') : '';
    edit.worker_session = targetPair ? (targetPair.worker_session || '') : (project.worker || '');
    edit.auto_resume = !!project.auto_resume;
  }
}
function shortId(value) { return (value || '').slice(0, 12); }
function relativeTime(epochSeconds) {
  let epoch = Number(epochSeconds) || 0;
  if (epoch >= 1e12) epoch = Math.floor(epoch / 1000); // OpenCode reports milliseconds
  if (!epoch) return '';
  const delta = Math.max(0, Date.now() / 1000 - epoch);
  if (delta < 90) return 'just now';
  if (delta < 5400) return `${Math.round(delta / 60)}m ago`;
  if (delta < 86400 * 2) return `${Math.round(delta / 3600)}h ago`;
  return new Date(epoch * 1000).toLocaleString();
}
function shortPlanner(project) {
  if (project.pairTitle) return `Planner “${project.pairTitle}”`;
  const url = project.planner || '';
  const conv = (url.split('/c/')[1] || url).split(/[?#]/)[0];
  return conv ? `Planner c/${conv.slice(0, 8)}…` : 'no planner';
}
function pairLabel(project) {
  if (!project) return '';
  if (project.pair_name) return project.pair_name;
  if (project.pairTitle) return `“${project.pairTitle}”`;
  const url = project.planner || '';
  const conv = (url.split('/c/')[1] || url).split(/[?#]/)[0];
  const bits = [];
  if (conv) bits.push(`c/${conv.slice(0, 8)}…`);
  if (project.worker) bits.push(`Worker ${shortId(project.worker)}…`);
  return bits.join(' · ');
}
function displayName(project, peers) {
  const base = (project && project.name) || 'project';
  const label = pairLabel(project);
  if (!label) return base;
  let suffix = label;
  const pool = peers || (typeof previewProjects !== 'undefined' ? previewProjects : []);
  const collides = (pool || []).some((other) => other !== project && other.id !== project.id
    && other.name === project.name && pairLabel(other) === label);
  if (collides) {
    const slug = ((project.detail || {}).chatgpt_project || {}).slug || '';
    const sameSlug = (pool || []).some((other) => other !== project && other.id !== project.id
      && other.name === project.name && pairLabel(other) === label
      && (((other.detail || {}).chatgpt_project || {}).slug || '') === slug);
    if (slug && !sameSlug) suffix = `${label} · GPT ${slug}`;
    else {
      const conv = ((project.planner || '').split('/c/')[1] || '').split(/[?#]/)[0];
      if (conv) suffix = `${label} · c/${conv.slice(0, 8)}…`;
    }
  }
  return `${base} · ${suffix}`;
}
function draftSlotNoticeText(edit) {
  if (!edit) return '';
  const pool = (typeof previewProjects !== 'undefined' ? previewProjects : []) || [];
  const gid = (((edit.planner_url || '').match(/\/g\/(g-p-[^/]+)-[^/]+\//) || [])[1] || '').toLowerCase();
  const matched = pool.find((project) => project.name === edit.name
    && (!gid || ((((project.detail || {}).chatgpt_project || {}).id || '').toLowerCase() === gid)));
  if (!matched) return '';
  const free = (matched.pairs_raw || []).find((pair) => !pairConfigured(pair) && pair.slot !== 'development')
    || (matched.pairs_raw || []).find((pair) => !pairConfigured(pair));
  return free
    ? `${matched.name} already exists — Save will configure its ${free.name || free.slot} pair.`
    : `${matched.name} already exists and all three pairs are configured — rotate a binding instead.`;
}
function cardMetaText(project) {
  const detail = project.detail || {};
  const chatgpt = detail.chatgpt_project || {};
  const worker = detail.worker || {};
  const bits = [];
  bits.push(chatgpt.slug ? `GPT ${chatgpt.slug}` : 'no ChatGPT project');
  if (project.pair_name) bits.push(project.pair_name);
  bits.push(shortPlanner(project));
  bits.push(project.worker ? `Worker ${shortId(project.worker)}…` : 'no worker');
  bits.push(worker.directory || 'no working directory');
  bits.push(detail.verified_at ? `verified ${new Date(detail.verified_at * 1000).toLocaleString()}` : 'not yet verified');
  bits.push(`${(project.archived_pairs || []).length} archived`);
  if (project.auto_resume) bits.push('auto-resume on');
  return bits.join(' · ');
}
function projectNameOptions(current) {
  const seen = new Set();
  const options = [];
  for (const name of [current, ...devProjectNames]) {
    if (!name || seen.has(name)) continue;
    seen.add(name);
    const option = document.createElement('option');
    option.value = name;
    option.textContent = name;
    options.push(option);
  }
  return options;
}
async function loadDevProjects() {
  if (devProjectsLoaded) return devProjectNames;
  try {
    const response = await fetch('/api/dev_projects', { cache: 'no-store' });
    const data = await response.json();
    if (data.ok && Array.isArray(data.projects)) {
      devProjectNames = data.projects;
      devProjectsLoaded = true;
    }
  } catch (error) {}
  return devProjectNames;
}
function setCardError(card, key, message) {
  const el = card.querySelector(`[data-error="${key}"]`);
  if (el) el.textContent = message || '';
  const input = card.querySelector(`[data-field="${key}"]`);
  if (input) { if (message) input.setAttribute('aria-invalid', 'true'); else input.removeAttribute('aria-invalid'); }
}
async function selectProject(id) {
  if (projectDraft || requestBusy) return;
  if (projectEditing && dirty && !confirm('Switch projects and discard your unsaved edits?')) return;
  const mine = ++selectSeq;
  const result = await post('/api/projects/select', { id });
  if (result && mine === selectSeq) { projectDraft = false; projectEditing = false; dirty = false; editingPairId = null; cockpitPairId = cockpitPairPrefs[id] || null; selectedProjectId = id; lastEditedProjectId = null; delete funnelCollapsed[id]; await refresh(); }
}
async function startOneProject(id, pairId) {
  // One Start with the target captured up front (project + optional
  // slot). Already-running counts as done; anything else reports
  // per-project without touching other cards or other slots.
  if (!id || projectDraft) return { ok: false, error: 'No project' };
  const eng = engineForPairByIds(id, pairId);
  if (eng && eng.status === 'running') { projectNotes[id] = 'Already running.'; return { ok: true, already: true }; }
  if (cardBusy[id]) return { ok: false, error: 'Start already in progress' };
  cardBusy[id] = true; renderProjects();
  const slot = {};
  try {
    const result = await post('/api/start', pairPayload(id, pairId), null, true, slot);
    if (result) { projectNotes[id] = 'Started.'; return { ok: true }; }
    if (/already running/i.test(slot.error || '')) { projectNotes[id] = 'Already running.'; return { ok: true, already: true }; }
    const err = slot.error || 'Start failed';
    projectNotes[id] = `Start failed: ${err}`;
    return { ok: false, error: err };
  } finally { delete cardBusy[id]; }
}
async function startProject(id, pairId) {
  if (!id || projectDraft || requestBusy) return;
  const result = await startOneProject(id, pairId);
  if (result && result.ok !== undefined) renderProjects();
}
async function controlProject(action, id, label, pairId) {
  if (!id || projectDraft || requestBusy || cardBusy[id]) return null;
  cardBusy[id] = true; renderProjects();
  try {
    const result = await post(`/api/${action}`, pairPayload(id, pairId), null, true);
    projectNotes[id] = result ? `${label}.` : `${label} failed: ${lastPostError || 'unknown error'}`;
    renderProjects();
    return result;
  } finally { delete cardBusy[id]; }
}
const stopProject = (id, pairId) => controlProject('stop', id, 'Stopped', pairId);
const pauseProject = (id, pairId) => controlProject('pause', id, 'Paused', pairId);
const resumeProject = (id, pairId) => controlProject('resume', id, 'Resumed', pairId);
function funnelErrorElement(key) {
  // UI-04A: while the binding drawer is open for this project, commit/verify
  // errors surface inside the drawer instead of the (removed) inline funnel.
  if (key !== '__draft__' && typeof bindingDrawerProjectId !== 'undefined'
      && bindingDrawerProjectId === key) {
    const drawerErr = $('binding_drawer_error');
    if (drawerErr) return drawerErr;
  }
  const root = key === '__draft__' ? $('add_project_mount')
    : findByDataConfigMount($('active_overview_list'), key);
  return root && root.querySelector ? root.querySelector('.funnel-error') : null;
}
function showFunnelError(key, message) {
  const el = funnelErrorElement(key);
  if (!el) return;
  el.textContent = message || '';
  if (message && typeof el.scrollIntoView === 'function') {
    try { el.scrollIntoView({ block: 'nearest' }); } catch (e) {}
  }
}
// Duplicate-binding guard (shared by the Planner-field live hint and
// the Save pre-check): a URL/worker already bound to ANOTHER configured
// slot is reported by its slot + project name and blocks the save.
// The slot being edited is never retargeted implicitly.
function duplicateBindingMessage(projectId, values, onlyField) {
  const normalizeUrl = (url) => String(url || '').trim().toLowerCase().replace(/\/+$/, '');
  const project = (previewProjects || []).find((entry) => entry.id === projectId) || null;
  const targetPairId = editingPairId || (project ? project.active_pair_id : null);
  for (const proj of previewProjects || []) {
    for (const pair of proj.pairs_raw || []) {
      if (!pairConfigured(pair)) continue;
      if (proj.id === projectId && pair.id === targetPairId) continue;
      const where = `${formatSlotName(pair)} slot of ${proj.name || 'project'}`;
      if ((!onlyField || onlyField === 'planner_url') && values.planner_kind !== 'opencode' && values.planner_url
          && normalizeUrl(pair.planner_url) === normalizeUrl(values.planner_url)) {
        return `Planner URL is already bound to the ${where}. Use a different conversation, or edit that slot instead.`;
      }
      if ((!onlyField || onlyField === 'planner_session') && values.planner_kind === 'opencode' && values.planner_session
          && (pair.planner_session || '').trim() === values.planner_session) {
        return `Planner session is already bound to the ${where}. Pick a different session, or edit that slot instead.`;
      }
      if ((!onlyField || onlyField === 'worker_session') && (values.worker_kind || 'opencode') === 'opencode' && values.worker_session
          && (pair.worker_session || '').trim() === (values.worker_session || '').trim()) {
        return `Worker session is already bound to the ${where}. Pick a different session, or edit that slot instead.`;
      }
      if ((!onlyField || onlyField === 'worker_url') && values.worker_kind === 'chatgpt' && values.worker_url
          && normalizeUrl(pair.worker_url) === normalizeUrl(values.worker_url)) {
        return `Worker URL is already bound to the ${where}. Use a different conversation, or edit that slot instead.`;
      }
    }
  }
  return '';
}
async function commitProject(projectId, isDraft) {
  const key = isDraft ? '__draft__' : projectId;
  const edit = draftEdits[key] || { name: '', planner_kind: 'chatgpt', planner_url: '', planner_session: '', worker_session: '', auto_resume: false };
  lastEditedProjectId = isDraft ? null : projectId;
  const values = { name: (edit.name || '').trim(), planner_kind: edit.planner_kind || 'chatgpt', planner_url: (edit.planner_url || '').trim(), planner_session: (edit.planner_session || '').trim(), worker_kind: edit.worker_kind || 'opencode', worker_url: (edit.worker_url || '').trim(), worker_session: (edit.worker_session || '').trim(), auto_resume: !!edit.auto_resume };
  const plannerReady = values.planner_kind === 'opencode' ? values.planner_session : values.planner_url;
  const workerReady = values.worker_kind === 'opencode' ? values.worker_session : values.worker_url;
  if (!values.name || !plannerReady || !workerReady) {
    projectNotes[key] = 'Pick a project folder, then fill the Planner endpoint and Worker session.';
    showFunnelError(key, projectNotes[key]);
    renderProjects();
    return;
  }
  const dupMessage = duplicateBindingMessage(isDraft ? null : projectId, values, null);
  if (dupMessage) {
    projectNotes[key] = dupMessage;
    showFunnelError(key, dupMessage);
    renderProjects();
    return;
  }
  const payload = { ...values,
    planner: values.planner_kind === 'opencode'
      ? { kind: 'opencode', session: values.planner_session }
      : { kind: 'chatgpt', url: values.planner_url },
    worker: values.worker_kind === 'opencode'
      ? { kind: 'opencode', session: values.worker_session }
      : { kind: 'chatgpt', url: values.worker_url } };
  if (values.planner_kind !== 'opencode' && edit.planner_title && edit.planner_title_url === values.planner_url) {
    payload.conversation_title = edit.planner_title;
  }
  if (!isDraft) { payload.id = projectId; if (editingPairId) payload.pair_id = editingPairId; }
  const knownIds = new Set((previewProjects || []).map((proj) => proj.id));
  const slot = {};
  const result = await post('/api/projects/save', payload, null, true, slot);
  if (!result) {
    showFunnelError(key, slot.error || lastPostError || 'Save failed — check the fields above.');
    return;
  }
  showFunnelError(key, '');
  if (isDraft) {
    delete configMounts['__draft__'];
    delete configMountStamps['__draft__'];
  }
  delete draftEdits[key];
  delete projectNotes[key];
  editingPairId = null;
  projectDraft = false; projectEditing = false; dirty = false;
  await refresh();
  if (isDraft) {
    const created = (previewProjects || []).find((proj) => !knownIds.has(proj.id));
    if (created) {
      pinnedProjects[created.id] = true;
      persistUi03('tb-ui03-pins', pinnedProjects);
      selectedProjectId = created.id;
      projectNotes[created.id] = 'Project created — press Start fresh on the Dev card to begin.';
    }
  }
}
async function verifyProject(projectId, isDraft) {
  const key = isDraft ? '__draft__' : projectId;
  const edit = draftEdits[key] || {};
  const plannerKind = edit.planner_kind || 'chatgpt';
  const payload = { planner_kind: plannerKind,
    planner_url: (edit.planner_url || '').trim(),
    planner_session: (edit.planner_session || '').trim(),
    planner: plannerKind === 'opencode'
      ? { kind: 'opencode', session: (edit.planner_session || '').trim() }
      : { kind: 'chatgpt', url: (edit.planner_url || '').trim() },
    worker_kind: edit.worker_kind || 'opencode',
    worker_url: (edit.worker_url || '').trim(),
    worker_session: (edit.worker_session || '').trim(),
    worker: (edit.worker_kind || 'opencode') === 'opencode'
      ? { kind: 'opencode', session: (edit.worker_session || '').trim() }
      : { kind: 'chatgpt', url: (edit.worker_url || '').trim() } };
  if (!isDraft) { payload.project_id = projectId; if (editingPairId) payload.pair_id = editingPairId; }
  const result = await post('/api/verify', payload, null, true);
  projectNotes[key] = result ? 'Verified — detail refreshed.' : ($('message').textContent || 'Verification failed.');
  renderProjects();
}
async function loadSessionsFor(projectId, isDraft, force) {
  const key = isDraft ? '__draft__' : projectId;
  if (sessionLoading[key]) return;
  sessionTried[key] = true;
  const project = isDraft ? null : previewProjects.find((p) => p.id === projectId);
  const detail = (project && project.detail) || {};
  const directory = (!sessionAllMode[key] && detail.worker && detail.worker.directory) ? detail.worker.directory : '';
  // New drafts without a folder derive scope from the picked folder instead.
  const draftDir = isDraft && draftEdits[key] && draftEdits[key].name ? `/Users/lazydeepak/dev/${draftEdits[key].name}` : '';
  const scope = directory || draftDir;
  if (sessionCache[key] && !force) { renderProjects(); return; }
  sessionLoading[key] = true;
  renderProjects();
  try {
    const url = `/api/worker_sessions${(!sessionAllMode[key] && scope) ? `?directory=${encodeURIComponent(scope)}` : ''}`;
    const response = await fetch(url, { cache: 'no-store' });
    const data = await response.json();
    if (!data.ok) throw new Error(data.error || 'session lookup failed');
    const currentId = isDraft ? '' : (((project.pairs_raw || [])[0] || {}).worker_session || project.worker || '');
    const rows = (data.sessions || []).slice();
    rows.sort((a, b) => {
      const ac = a.session_id === currentId ? 0 : 1;
      const bc = b.session_id === currentId ? 0 : 1;
      if (ac !== bc) return ac - bc;
      return (b.updated || 0) - (a.updated || 0);
    });
    sessionCache[key] = rows;
    projectNotes[key] = rows.length ? `${rows.length} session${rows.length === 1 ? '' : 's'} loaded${(!sessionAllMode[key] && scope) ? ` under ${scope}` : ''}.` : `No worker sessions found${(!sessionAllMode[key] && scope) ? ` under ${scope}` : ''}.`;
  } catch (error) {
    projectNotes[key] = `Worker session lookup failed: ${error.message || error}`;
  } finally {
    sessionLoading[key] = false;
    renderProjects();
  }
}
function markCardDirty(card, isDraft) {
  // The status poll skips re-rendering while the operator types, so flip
  // the Save label and reveal Discard immediately without a rebuild.
  if (!card) return;
  if (!isDraft) {
    const save = card.querySelector('.binding-save');
    if (save) save.textContent = 'Save changes';
    const discard = card.querySelector('.binding-discard');
    if (discard) discard.hidden = false;
  }
}
function buildSessionList(project, isDraft, card, onChange, field = 'worker_session', options = {}) {
  const roleLabel = options.roleLabel || 'Worker';
  const echoSelector = options.echoSelector || '.worker-echo';
  const key = isDraft ? '__draft__' : project.id;
  const wrap = document.createElement('div');
  wrap.className = 'project-sessions';
  const toolbar = document.createElement('div');
  toolbar.className = 'project-row';
  const scope = document.createElement('span');
  scope.className = 'sub';
  const detail = (project && project.detail) || {};
  const dir = (detail.worker && detail.worker.directory) || (isDraft && draftEdits[key].name ? `/Users/lazydeepak/dev/${draftEdits[key].name}` : '');
  scope.textContent = sessionAllMode[key] ? 'All recent sessions (any folder)' : (dir ? `Sessions in ${dir}` : 'All recent sessions (pick a folder to scope)');
  toolbar.append(scope);
  const spacer = document.createElement('span');
  spacer.className = 'grow';
  toolbar.append(spacer);
  const refreshBtn = document.createElement('button');
  refreshBtn.type = 'button';
  refreshBtn.className = 'btn ghost small-btn';
  refreshBtn.textContent = sessionLoading[key] ? 'Loading…' : 'Refresh';
  refreshBtn.disabled = !!sessionLoading[key] || !previewSeeded || requestBusy;
  refreshBtn.onclick = async () => { await loadSessionsFor(project ? project.id : null, isDraft, true); if (typeof onChange === 'function') onChange(); else if (isDraft) mountDraftConfig(); else if (project && configMounts[project.id]) mountProjectConfig(project.id, true); };
  toolbar.append(refreshBtn);
  const allLabel = document.createElement('label');
  allLabel.className = 'project-check';
  const allBox = document.createElement('input');
  allBox.type = 'checkbox';
  allBox.checked = !!sessionAllMode[key];
  allBox.setAttribute('aria-label', 'Show all sessions');
  allBox.onchange = async () => { sessionAllMode[key] = allBox.checked; delete sessionCache[key]; delete sessionTried[key]; await loadSessionsFor(project ? project.id : null, isDraft, true); if (typeof onChange === 'function') onChange(); else if (isDraft) mountDraftConfig(); else if (project && configMounts[project.id]) mountProjectConfig(project.id, true); };
  allLabel.append(allBox, document.createTextNode(' All sessions'));
  toolbar.append(allLabel);
  wrap.append(toolbar);
  const search = document.createElement('input');
  search.placeholder = 'Filter by title or ID';
  search.setAttribute('aria-label', 'Search sessions');
  search.value = sessionQueries[key] || '';
  search.disabled = !previewSeeded || requestBusy;
  search.oninput = () => { sessionQueries[key] = search.value; paintSessionRows(); };
  wrap.append(search);
  const list = document.createElement('div');
  list.className = 'session-list';
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', `${roleLabel} sessions`);
  wrap.append(list);
  const rows = sessionCache[key];
  function paintSessionRows() {
    const q = (sessionQueries[key] || '').toLowerCase();
    list.replaceChildren();
    const currentId = isDraft ? '' : ((draftEdits[key] || {})[field] || (field === 'worker_session' ? project.worker : '') || '');
    if (!rows) {
      const hint = document.createElement('div');
      hint.className = 'sub session-hint';
      const hintText = document.createElement('span');
      // Never tell the operator to press Refresh when a binding is already
      // selected (auto-load covers the drawer; the funnel keeps Refresh).
      hintText.textContent = sessionLoading[key] ? `Loading ${roleLabel.toLowerCase()} sessions…`
        : (currentId ? 'Current binding session selected — loading available sessions…' : 'No sessions loaded yet — press Refresh.');
      hint.append(hintText);
      if (!sessionLoading[key]) {
        const retryBtn = document.createElement('button');
        retryBtn.type = 'button';
        retryBtn.className = 'btn ghost small-btn';
        retryBtn.textContent = 'Retry';
        retryBtn.onclick = async () => { await loadSessionsFor(project ? project.id : null, isDraft, true); if (typeof onChange === 'function') onChange(); else if (isDraft) mountDraftConfig(); else if (project && configMounts[project.id]) mountProjectConfig(project.id, true); };
        hint.append(retryBtn);
      }
      list.append(hint);
      return;
    }
    const ordered = rows.slice().sort((a, b) => {
      const ac = a.session_id === currentId ? 0 : 1;
      const bc = b.session_id === currentId ? 0 : 1;
      if (ac !== bc) return ac - bc;
      return (b.updated || 0) - (a.updated || 0);
    });
    const filtered = ordered.filter((s) => !q || `${s.title || ''} ${s.session_id || ''}`.toLowerCase().includes(q));
    if (!filtered.length) {
      const hint = document.createElement('div');
      hint.className = 'sub';
      hint.textContent = 'No sessions match. Clear the search or press Refresh.';
      list.append(hint);
      return;
    }
    for (const s of filtered.slice(0, 30)) {
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'session-row' + (s.session_id === (draftEdits[key] || {})[field] ? ' picked' : '');
      row.setAttribute('role', 'option');
      row.setAttribute('aria-selected', String(s.session_id === (draftEdits[key] || {})[field]));
      row.tabIndex = -1;
      const title = document.createElement('span');
      title.className = 'session-title';
      title.textContent = s.title || s.session_id;
      const meta = document.createElement('span');
      meta.className = 'session-meta';
      meta.textContent = `${(s.session_id || '').slice(0, 12)}…${s.busy ? ' · busy' : ''}${s.updated ? ` · ${relativeTime(s.updated)}` : ''}${sessionAllMode[key] && s.directory ? ` · ${s.directory}` : ''}`;
      row.append(title, meta);
      if (s.session_id === currentId) {
        const cur = document.createElement('span');
        cur.className = 'chip live';
        cur.textContent = 'current binding';
        row.append(cur);
      }
      row.onclick = () => {
        draftEdits[key] = { ...(draftEdits[key] || {}), [field]: s.session_id };
        // Picking a session on a folder-less draft suggests that folder.
        if (isDraft && !draftEdits[key].name && s.directory) {
          const base = String(s.directory).split('/').filter(Boolean).pop();
          if (base && devProjectNames.includes(base)) draftEdits[key].name = base;
        }
        projectEditing = true; dirty = true; lastEditedProjectId = isDraft ? null : project.id;
        if (typeof onChange === 'function') { onChange('pick'); return; }
        renderProjects();
        if (isDraft) mountDraftConfig();
        else if (configMounts[project.id]) mountProjectConfig(project.id, true);
      };
      list.append(row);
    }
    const visibleRows = [...list.children].filter((node) => (node.tagName || '').toLowerCase() === 'button');
    if (visibleRows.length) {
      const preferred = visibleRows.find((node) => (node.className || '').includes('picked')) || visibleRows[0];
      preferred.tabIndex = 0;
    }
    list.onkeydown = (event) => {
      if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
      const rowsNow = [...list.children].filter((node) => (node.tagName || '').toLowerCase() === 'button');
      if (!rowsNow.length) return;
      event.preventDefault();
      let index = rowsNow.indexOf(document.activeElement);
      index = event.key === 'Home' ? 0 : event.key === 'End' ? rowsNow.length - 1
        : Math.max(0, Math.min(rowsNow.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1)));
      rowsNow.forEach((node, i) => { node.tabIndex = i === index ? 0 : -1; });
      rowsNow[index].focus();
    };
  }
  paintSessionRows();
  const manual = document.createElement('details');
  manual.className = 'project-manual';
  const summary = document.createElement('summary');
  summary.textContent = 'Enter a session ID manually';
  const manualInput = document.createElement('input');
  manualInput.placeholder = 'ses_…';
  manualInput.setAttribute('aria-label', `${roleLabel} session ID manually`);
  manualInput.value = '';
  manualInput.oninput = () => {
    draftEdits[key] = { ...(draftEdits[key] || {}), [field]: manualInput.value.trim() };
    if (typeof onChange === 'function') onChange('manual');
    projectEditing = true; dirty = true; markCardDirty(card, isDraft);
    const echo = card && card.querySelector ? card.querySelector(echoSelector) : null;
    if (echo) echo.textContent = manualInput.value.trim() ? `Selected: ${manualInput.value.trim().slice(0, 18)}…` : `No ${roleLabel.toLowerCase()} session selected yet.`;
  };
  manual.append(summary, manualInput);
  wrap.append(manual);
  return wrap;
}
async function verifyEndpoint(role, edit, project, isDraft, pairId, button, titleEl, errorEl) {
  const isPlanner = role === 'planner';
  const kind = edit[`${role}_kind`] || (isPlanner ? 'chatgpt' : 'opencode');
  const url = ((isPlanner ? edit.planner_url : edit.worker_url) || '').trim();
  const sessionId = ((isPlanner ? edit.planner_session : edit.worker_session) || '').trim();
  if (kind === 'opencode' ? !sessionId : !url) {
    titleEl.textContent = kind === 'opencode' ? `Enter a ${role} session first.` : `Enter a ${role} URL first.`;
    return;
  }
  // A stale async answer must never overwrite a newer selection.
  const generation = (edit[`${role}_verify_seq`] || 0) + 1;
  edit[`${role}_verify_seq`] = generation;
  const previous = button.textContent;
  button.disabled = true; button.textContent = 'Verifying…';
  const slot = {};
  const payload = {
    [`${role}_kind`]: kind, [`${role}_url`]: url, [`${role}_session`]: sessionId,
    [role]: kind === 'opencode'
      ? { kind: 'opencode', session: sessionId }
      : { kind: 'chatgpt', url },
    planner_kind: edit.planner_kind || 'chatgpt',
    planner_url: (edit.planner_url || '').trim(),
    planner_session: (edit.planner_session || '').trim(),
    worker_kind: edit.worker_kind || 'opencode',
    worker_url: (edit.worker_url || '').trim(),
    worker_session: (edit.worker_session || '').trim(),
    planner: (edit.planner_kind || 'chatgpt') === 'opencode'
      ? { kind: 'opencode', session: (edit.planner_session || '').trim() }
      : { kind: 'chatgpt', url: (edit.planner_url || '').trim() },
    worker: (edit.worker_kind || 'opencode') === 'opencode'
      ? { kind: 'opencode', session: (edit.worker_session || '').trim() }
      : { kind: 'chatgpt', url: (edit.worker_url || '').trim() },
  };
  if (!isDraft) { payload.project_id = project.id; if (pairId) payload.pair_id = pairId; }
  const result = await post('/api/verify', payload, null, true, slot);
  if (edit[`${role}_verify_seq`] !== generation) return;
  button.disabled = false; button.textContent = previous;
  if (result && result.ok) {
    edit[`${role}_verified`] = true;
    edit[`${role}_title`] = result[`${role}_title`] || result.conversation_title || result.title || null;
    edit[`${role}_title_url`] = kind === 'chatgpt' ? url : sessionId;
    titleEl.textContent = edit[`${role}_title`]
      ? `“${edit[`${role}_title`]}”` : `Verified ${kind} endpoint`;
    if (errorEl) errorEl.textContent = '';
  } else {
    edit[`${role}_verified`] = false;
    delete edit[`${role}_title`]; delete edit[`${role}_title_url`];
    titleEl.textContent = 'Verification failed';
    if (errorEl) errorEl.textContent = slot.error || lastPostError || 'Verification failed';
  }
}
function buildFunnel(project, isDraft, card) {
  const key = isDraft ? '__draft__' : project.id;
  const edit = getEdit(project || {}, isDraft);
  const targetPair = (!isDraft && editingPairId)
    ? (((project && project.pairs_raw) || []).find((pair) => pair.id === editingPairId) || null) : null;
  const targetSlotLabel = targetPair ? (targetPair.name || targetPair.slot || '') : '';
  const funnel = document.createElement('div');
  funnel.className = 'project-funnel';
  // Step 1 — folder is the root: fixes directory, expected GPT, session scope.
  const s1 = document.createElement('section');
  s1.className = 'funnel-step';
  const t1 = document.createElement('h3');
  t1.className = 'funnel-title';
  t1.append(Object.assign(document.createElement('span'), { className: 'funnel-n', textContent: '1' }), document.createTextNode('Project folder'));
  s1.append(t1);
  const folderLabel = document.createElement('label');
  folderLabel.className = 'project-field';
  const folderHint = document.createElement('span');
  folderHint.className = 'project-errors';
  folderHint.textContent = '/dev folder — picked, never typed';
  const folderSelect = document.createElement('select');
  folderSelect.setAttribute('aria-label', 'Project folder');
  folderSelect.dataset.field = 'name';
  folderSelect.disabled = !previewSeeded || requestBusy || !!targetPair;
  const empty = document.createElement('option');
  empty.value = '';
  empty.textContent = 'Pick a project folder…';
  folderSelect.append(empty, ...projectNameOptions(edit.name));
  folderSelect.value = edit.name || '';
  folderSelect.onchange = () => { edit.name = folderSelect.value; projectEditing = true; dirty = true; lastEditedProjectId = isDraft ? null : project.id; delete sessionCache[key]; delete sessionTried[key]; renderProjects(); if (isDraft) mountDraftConfig(); else if (configMounts[project.id]) mountProjectConfig(project.id, true); };
  const nameErr = document.createElement('span');
  nameErr.className = 'project-errors';
  nameErr.dataset.error = 'name';
  nameErr.id = `funnel-name-error-${key}`;
  folderSelect.setAttribute('aria-describedby', nameErr.id);
  folderLabel.append(folderHint, folderSelect, nameErr);
  s1.append(folderLabel);
  const facts = document.createElement('div');
  facts.className = 'project-facts';
  const detail = (project && project.detail) || {};
  const gpt = (detail.chatgpt_project || {}).slug || '—';
  const dir = (detail.worker && detail.worker.directory) || (edit.name ? `/Users/lazydeepak/dev/${edit.name}` : '—');
  const ocp = (detail.worker && detail.worker.opencode_project_id) || 'not yet';
  const slotGptSlug = (((edit.planner_url || '').match(/\/g\/g-p-[^/]+-([^/]+)\//) || [])[1] || '');
  facts.textContent = targetPair
    ? `${targetSlotLabel} · GPT ${slotGptSlug || gpt} · /dev/${edit.name || '—'} · pair binding`
    : `GPT ${gpt} · ${dir} · OpenCode project ${ocp} · ${detail.verified_at ? `verified ${new Date(detail.verified_at * 1000).toLocaleString()}` : 'not yet verified'}`;
  s1.append(facts);
  // Step 1b — slot is a first-class field like the folder: the binding
  // below edits exactly the selected slot. Changing it reloads the
  // Planner/Worker fields from that slot (unsaved edits ask first), so
  // the target can never silently drift to the active pair.
  if (!isDraft && project) {
    const slotLabelEl = document.createElement('label');
    slotLabelEl.className = 'project-field';
    const slotHint = document.createElement('span');
    slotHint.className = 'project-errors';
    slotHint.textContent = 'Slot — Planner/Worker below edit this pair';
    const slotSelect = document.createElement('select');
    slotSelect.setAttribute('aria-label', 'Pair slot');
    slotSelect.dataset.field = 'pair_id';
    slotSelect.disabled = !previewSeeded || requestBusy;
    for (const pair of (project.pairs_raw || [])) {
      const opt = document.createElement('option');
      opt.value = pair.id || '';
      opt.textContent = `${formatSlotName(pair)}${pair.id === project.active_pair_id ? ' (current)' : ''}${pairConfigured(pair) ? '' : ' — not configured'}`;
      slotSelect.append(opt);
    }
    const shownPairId = targetPair ? targetPair.id : (project.active_pair_id || '');
    slotSelect.value = shownPairId;
    const slotErr = document.createElement('span');
    slotErr.className = 'project-errors';
    slotErr.dataset.error = 'pair_id';
    slotErr.id = `funnel-slot-error-${key}`;
    slotSelect.setAttribute('aria-describedby', slotErr.id);
    slotSelect.onchange = () => {
      const nextId = slotSelect.value || null;
      if (nextId === shownPairId) return;
      const base = targetPair ? targetPair
        : { planner_url: project.planner || '', worker_session: project.worker || '' };
      const editNow = draftEdits[key] || {};
      const dirtyEdit = (editNow.planner_url || '') !== (base.planner_url || '')
        || (editNow.worker_session || '') !== (base.worker_session || '');
      if (dirtyEdit && typeof confirm === 'function'
          && !confirm('Switch slot and discard unsaved Planner/Worker edits for this slot?')) {
        slotSelect.value = shownPairId;
        return;
      }
      editingPairId = nextId;
      delete draftEdits[key];
      projectEditing = false; dirty = false; lastEditedProjectId = null;
      delete sessionCache[key]; delete sessionTried[key];
      renderProjects();
      if (configMounts[project.id]) mountProjectConfig(project.id, true);
    };
    slotLabelEl.append(slotHint, slotSelect, slotErr);
    s1.append(slotLabelEl);
  }
  const autoRow = document.createElement('div');
  autoRow.className = 'project-row';
  const autoBtn = document.createElement('button');
  autoBtn.type = 'button';
  autoBtn.className = 'toggle';
  autoBtn.setAttribute('role', 'switch');
  autoBtn.setAttribute('aria-checked', String(!!edit.auto_resume));
  autoBtn.disabled = isDraft || !previewSeeded || requestBusy;
  const knob = document.createElement('span');
  knob.className = 'toggle-knob';
  const state = document.createElement('span');
  state.className = 'toggle-state';
  state.textContent = edit.auto_resume ? 'On' : 'Off';
  autoBtn.append(knob, state);
  autoBtn.onclick = async () => {
    if (isDraft) return;
    const next = !(draftEdits[key] || {}).auto_resume;
    draftEdits[key].auto_resume = next;
    await post('/api/settings', { auto_resume: next });
    await refresh();
  };
  const autoLabel = document.createElement('span');
  autoLabel.className = 'sub';
  autoLabel.textContent = 'Auto-resume after restart (selected project only)';
  autoRow.append(autoBtn, autoLabel);
  s1.append(autoRow);
  const idLine = document.createElement('div');
  idLine.className = 'project-idline sub';
  idLine.textContent = isDraft ? 'Project ID: assigned on save' : `Project ID: ${project.id}`;
  s1.append(idLine);
  funnel.append(s1);
  // Step 2 — planner must live inside the folder's GPT.
  const s2 = document.createElement('section');
  s2.className = 'funnel-step';
  const t2 = document.createElement('h3');
  t2.className = 'funnel-title';
  t2.append(Object.assign(document.createElement('span'), { className: 'funnel-n', textContent: '2' }), document.createTextNode('Planner endpoint (REV)'));
  s2.append(t2);
  const isOpenCodePlanner = (edit.planner_kind || 'chatgpt') === 'opencode';
  const agentLabel = document.createElement('label');
  agentLabel.className = 'project-field';
  agentLabel.textContent = 'Planner Agent';
  const agentSelect = document.createElement('select');
  agentSelect.dataset.field = 'planner_kind';
  for (const [value, label] of [['chatgpt', 'ChatGPT'], ['opencode', 'OpenCode']]) {
    const option = document.createElement('option');
    option.value = value; option.textContent = label; agentSelect.append(option);
  }
  agentSelect.value = isOpenCodePlanner ? 'opencode' : 'chatgpt';
  agentSelect.disabled = !previewSeeded || requestBusy;
  agentSelect.onchange = () => {
    edit.planner_kind = agentSelect.value;
    edit.planner_verified = false;
    delete edit.planner_title; delete edit.planner_title_url;
    projectEditing = true; dirty = true; lastEditedProjectId = isDraft ? null : project.id;
    markCardDirty(card, isDraft);
    // Remount the editor so the Agent-dependent controls update immediately.
    if (isDraft) mountDraftConfig();
    else if (project && configMounts[project.id]) mountProjectConfig(project.id, true);
    else renderProjects();
  };
  agentLabel.append(agentSelect);
  s2.append(agentLabel);
  const plannerLabel = document.createElement('label');
  plannerLabel.className = 'project-field';
  const plannerHint = document.createElement('span');
  plannerHint.className = 'project-errors';
  plannerHint.textContent = isOpenCodePlanner ? 'Planner session (OpenCode)' : 'Planner URL';
  const plannerInput = document.createElement('input');
  plannerInput.dataset.field = 'planner_url';
  plannerInput.autocomplete = 'off'; plannerInput.spellcheck = false; plannerInput.autocapitalize = 'none'; plannerInput.inputMode = 'url';
  plannerInput.value = edit.planner_url || '';
  // Live replacement: the selected card's Planner/Worker stay editable
  // while running (Save swaps without stopping). Everything structural —
  // folder, new projects, switching, Verify — stays stopped-only.
  plannerInput.disabled = !previewSeeded || requestBusy || isOpenCodePlanner;
  plannerInput.oninput = () => {
    edit.planner_url = plannerInput.value;
    edit.planner_verified = false;
    delete edit.planner_title; delete edit.planner_title_url;
    plannerErr.textContent = duplicateBindingMessage(
      isDraft ? null : project.id, { planner_url: plannerInput.value }, 'planner_url');
    if (edit.planner_title_url && edit.planner_title_url !== plannerInput.value.trim()) {
      delete edit.planner_title;
      delete edit.planner_title_url;
    }
    projectEditing = true; dirty = true; lastEditedProjectId = isDraft ? null : project.id; markCardDirty(card, isDraft);
    if (isDraft) {
      const notice = card && typeof card.querySelector === 'function' ? card.querySelector('.draft-slot-notice') : null;
      if (notice) notice.textContent = typeof draftSlotNoticeText === 'function' ? draftSlotNoticeText(edit) : '';
    }
  };
  const plannerErr = document.createElement('span');
  plannerErr.className = 'project-errors';
  plannerErr.dataset.error = 'planner_url';
  plannerErr.id = `funnel-planner-error-${key}`;
  plannerInput.setAttribute('aria-describedby', plannerErr.id);
  const plannerRow = document.createElement('div');
  plannerRow.className = 'planner-url-row';
  plannerRow.hidden = isOpenCodePlanner;
  const verifyUrlBtn = document.createElement('button');
  verifyUrlBtn.type = 'button';
  verifyUrlBtn.className = 'btn small-btn';
  verifyUrlBtn.textContent = 'Verify';
  verifyUrlBtn.title = 'Verify this Planner URL and load its conversation title';
  verifyUrlBtn.disabled = !previewSeeded || requestBusy;
  plannerRow.append(plannerInput, verifyUrlBtn);
  const sessionRow = document.createElement('div');
  if (isOpenCodePlanner) {
    sessionRow.append(buildSessionList(project, isDraft, card,
      () => { edit.planner_verified = false; }, 'planner_session',
      { echoSelector: '.planner-echo', roleLabel: 'Planner' }));
  }
  plannerLabel.append(plannerHint, plannerRow, sessionRow, plannerErr);
  s2.append(plannerLabel);
  const titleRow = document.createElement('div');
  titleRow.className = 'project-row';
  const basePlanner = targetPair ? (targetPair.planner_url || '')
    : (project && project.planner ? project.planner.trim() : '');
  const plannerChanged = (edit.planner_url || '').trim() !== basePlanner.trim();
  const titleText = document.createElement('span');
  const verifiedTitle = (edit.planner_title && edit.planner_title_url === (edit.planner_url || '').trim()) ? edit.planner_title : null;
  titleText.textContent = isOpenCodePlanner
    ? (edit.planner_session ? `Session ${edit.planner_session.slice(0, 18)}…` : 'Enter a REV session first.')
    : (verifiedTitle
      ? `“${verifiedTitle}”`
      : (plannerChanged
        ? 'New URL — conversation title loads on Save.'
        : (targetPair
          ? (targetPair.title ? `“${targetPair.title}”` : 'Title loads after Verify.')
          : ((project && project.pairTitle) ? `“${project.pairTitle}”` : 'Title loads after Verify.'))));
  const gptBadge = document.createElement('span');
  gptBadge.className = 'chip' + (((detail.chatgpt_project || {}).slug) ? ' live' : '');
  gptBadge.textContent = (detail.chatgpt_project || {}).slug ? `GPT ${detail.chatgpt_project.slug}` : 'GPT unknown';
  gptBadge.hidden = isOpenCodePlanner;
  titleRow.append(titleText, gptBadge);
  s2.append(titleRow);
  verifyUrlBtn.onclick = async () => {
    await verifyEndpoint('planner', edit, project, isDraft, editingPairId,
      verifyUrlBtn, titleText, plannerErr);
  };
  funnel.append(s2);
  // Step 3 — worker sessions scoped by the folder directory (server-side).
  const s3 = document.createElement('section');
  s3.className = 'funnel-step';
  const t3 = document.createElement('h3');
  t3.className = 'funnel-title';
  t3.append(Object.assign(document.createElement('span'), { className: 'funnel-n', textContent: '3' }), document.createTextNode('Worker endpoint (DEV)'));
  s3.append(t3);
  const isOpenCodeWorker = (edit.worker_kind || 'opencode') === 'opencode';
  const workerAgentLabel = document.createElement('label');
  workerAgentLabel.className = 'project-field';
  workerAgentLabel.textContent = 'Worker Agent';
  const workerAgentSelect = document.createElement('select');
  workerAgentSelect.dataset.field = 'worker_kind';
  for (const [value, label] of [['opencode', 'OpenCode'], ['chatgpt', 'ChatGPT']]) {
    const option = document.createElement('option');
    option.value = value; option.textContent = label; workerAgentSelect.append(option);
  }
  workerAgentSelect.value = isOpenCodeWorker ? 'opencode' : 'chatgpt';
  workerAgentSelect.disabled = !previewSeeded || requestBusy;
  workerAgentSelect.onchange = () => {
    edit.worker_kind = workerAgentSelect.value;
    edit.worker_verified = false;
    delete edit.worker_title; delete edit.worker_title_url;
    projectEditing = true; dirty = true; lastEditedProjectId = isDraft ? null : project.id;
    markCardDirty(card, isDraft);
    if (isDraft) mountDraftConfig();
    else if (project && configMounts[project.id]) mountProjectConfig(project.id, true);
    else renderProjects();
  };
  workerAgentLabel.append(workerAgentSelect);
  s3.append(workerAgentLabel);
  if (isOpenCodeWorker) {
    s3.append(buildSessionList(project, isDraft, card));
  } else {
    const workerUrlInput = document.createElement('input');
    workerUrlInput.dataset.field = 'worker_url';
    workerUrlInput.autocomplete = 'off'; workerUrlInput.spellcheck = false; workerUrlInput.inputMode = 'url';
    workerUrlInput.placeholder = 'https://chatgpt.com/…/c/… (DEV conversation)';
    workerUrlInput.value = edit.worker_url || '';
    workerUrlInput.disabled = !previewSeeded || requestBusy;
    workerUrlInput.oninput = () => {
      edit.worker_url = workerUrlInput.value;
      edit.worker_verified = false;
      delete edit.worker_title; delete edit.worker_title_url;
      projectEditing = true; dirty = true; lastEditedProjectId = isDraft ? null : project.id;
      markCardDirty(card, isDraft);
    };
    const workerUrlRow = document.createElement('div');
    workerUrlRow.className = 'planner-url-row';
    workerUrlRow.append(workerUrlInput);
    s3.append(workerUrlRow);
  }
  const workerErr = document.createElement('span');
  workerErr.className = 'project-errors';
  workerErr.dataset.error = 'worker_session';
  workerErr.id = `funnel-worker-error-${key}`;
  const manualSessionInput = card && typeof card.querySelector === 'function'
    ? card.querySelector('input[aria-label="Worker session ID manually"]') : null;
  if (manualSessionInput) manualSessionInput.setAttribute('aria-describedby', workerErr.id);
  const workerEcho = document.createElement('div');
  workerEcho.className = 'sub worker-echo';
  workerEcho.textContent = edit.worker_session ? `Selected: ${edit.worker_session.slice(0, 18)}…` : 'No worker session selected yet.';
  s3.append(workerErr, workerEcho);
  const workerVerifyRow = document.createElement('div');
  workerVerifyRow.className = 'project-row';
  const workerVerifyBtn = document.createElement('button');
  workerVerifyBtn.type = 'button'; workerVerifyBtn.className = 'btn small-btn';
  workerVerifyBtn.textContent = 'Verify';
  workerVerifyBtn.disabled = !previewSeeded || requestBusy;
  const workerTitleText = document.createElement('span');
  workerTitleText.className = 'sub';
  workerTitleText.textContent = edit.worker_verified
    ? (edit.worker_title ? `“${edit.worker_title}”` : 'Verified')
    : 'Not verified yet.';
  workerVerifyRow.append(workerVerifyBtn, workerTitleText);
  s3.append(workerVerifyRow);
  workerVerifyBtn.onclick = async () => {
    await verifyEndpoint('worker', edit, project, isDraft, editingPairId,
      workerVerifyBtn, workerTitleText, workerErr);
  };
  funnel.append(s3);
  // Step 4 — save (archives previous binding only on change) + verify + start.
  const s4 = document.createElement('section');
  s4.className = 'funnel-step';
  const t4 = document.createElement('h3');
  t4.className = 'funnel-title';
  t4.append(Object.assign(document.createElement('span'), { className: 'funnel-n', textContent: '4' }), document.createTextNode('Binding'));
  s4.append(t4);
  const funnelError = document.createElement('div');
  funnelError.className = 'sub funnel-error';
  funnelError.setAttribute('role', 'alert');
  s4.append(funnelError);
  const summary = document.createElement('div');
  summary.className = 'binding-summary';
  const wTitle = (sessionCache[key] || []).find((s) => s.session_id === edit.worker_session);
  const summaryPlanner = ((edit.planner_url || '').trim() !== basePlanner.trim())
    ? shortPlanner({ pairTitle: '', planner: edit.planner_url || '' })
    : shortPlanner({ pairTitle: targetPair ? (targetPair.title || '') : ((project && project.pairTitle) || ''), planner: edit.planner_url || '' });
  const summaryPlannerText = edit.planner_kind === 'opencode'
    ? `${edit.planner_title || shortId(edit.planner_session) || '—'}`
    : summaryPlanner;
  const summaryWorkerText = edit.worker_kind === 'chatgpt'
    ? `${edit.worker_title || shortId(edit.worker_url) || '—'}`
    : `“${(wTitle && wTitle.title) || edit.worker_session || '—'}”`;
  summary.textContent = `${targetPair ? `${targetSlotLabel} · ` : ''}${edit.name || '(pick a folder)'} · `
    + `Planner ${edit.planner_kind || 'chatgpt'}: ${summaryPlannerText} · `
    + `Worker ${edit.worker_kind || 'opencode'}: ${summaryWorkerText} · /dev/${edit.name || '…'}`;
  s4.append(summary);
  const availability = document.createElement('div');
  availability.className = 'sub';
  const configuredNow = Boolean(
    ((edit.planner_kind || 'chatgpt') === 'opencode' ? (edit.planner_session || '').trim() : (edit.planner_url || '').trim())
    && ((edit.worker_kind || 'opencode') === 'chatgpt' ? (edit.worker_url || '').trim() : (edit.worker_session || '').trim()));
  const verifiedNow = Boolean(edit.planner_verified && edit.worker_verified);
  const automaticText = ((edit.planner_kind || 'chatgpt') === 'chatgpt'
    && (edit.worker_kind || 'opencode') === 'opencode')
    ? 'Automatic relay available'
    : 'Automatic relay pending behavioral-policy approval';
  availability.textContent = `${configuredNow ? 'Configured' : 'Not configured'} · `
    + `${verifiedNow ? 'Verified' : 'Not verified'} · ${automaticText}`;
  s4.append(availability);
  const slotNotice = document.createElement('div');
  slotNotice.className = 'sub draft-slot-notice';
  slotNotice.textContent = isDraft && typeof draftSlotNoticeText === 'function' ? draftSlotNoticeText(edit) : '';
  s4.append(slotNotice);
  const actions = document.createElement('div');
  actions.className = 'project-actions';
  const saveBtn = document.createElement('button');
  saveBtn.type = 'button';
  saveBtn.className = 'btn small-btn primary binding-save';
  const isDirty = !isDraft && projectEditing && lastEditedProjectId === project.id;
  saveBtn.textContent = isDraft ? 'Save Draft'
    : (targetPair ? `Save ${targetSlotLabel} binding` : (isDirty ? 'Save changes' : 'Save project'));
  saveBtn.disabled = !previewSeeded || requestBusy || !!cardBusy[isDraft ? '__draft__' : project.id];
  saveBtn.onclick = () => commitProject(project ? project.id : null, isDraft);
  const verifyBtn = document.createElement('button');
  verifyBtn.type = 'button';
  verifyBtn.className = 'btn ghost small-btn';
  verifyBtn.textContent = 'Verify connections';
  verifyBtn.disabled = isDraft || !previewSeeded || requestBusy || !!cardBusy[key] || (!isDraft && projectRunning(project.id));
  verifyBtn.title = isDraft ? 'Save the project before verifying' : (projectRunning(project.id) ? 'Stop this project before verifying' : 'Verify connections');
  verifyBtn.onclick = () => verifyProject(project ? project.id : null, isDraft);
  actions.append(saveBtn, verifyBtn);
  if (isDraft) {
    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'btn ghost small-btn';
    cancelBtn.textContent = 'Cancel';
    cancelBtn.onclick = () => { projectDraft = false; delete draftEdits['__draft__']; delete projectNotes['__draft__']; renderProjects(); };
    actions.append(cancelBtn);
  } else if (!isDraft) {
    const discardBtn = document.createElement('button');
    discardBtn.type = 'button';
    discardBtn.className = 'btn ghost small-btn binding-discard';
    discardBtn.textContent = 'Discard edits';
    discardBtn.hidden = !(projectEditing && lastEditedProjectId === project.id);
    discardBtn.onclick = () => { delete draftEdits[project.id]; projectEditing = false; dirty = false; renderProjects(); };
    actions.append(discardBtn);
  }
  const note = document.createElement('span');
  note.className = 'project-note';
  note.textContent = projectNotes[key] || 'Saving a changed binding archives the old one as history.';
  actions.append(note);
  s4.append(actions);
  funnel.append(s4);
  // Step 5 — history, read-only, last.
  const s5 = document.createElement('section');
  s5.className = 'funnel-step';
  const archived = (project && project.archived_pairs) || [];
  const det = document.createElement('details');
  det.className = 'project-history';
  if (!archived.length) det.open = false;
  const sum = document.createElement('summary');
  sum.textContent = `Archived bindings (${archived.length}) — read-only history`;
  det.append(sum);
  if (!archived.length) {
    const empty = document.createElement('div');
    empty.className = 'sub';
    empty.textContent = 'No archived bindings yet. Replacing this binding archives the previous one here.';
    det.append(empty);
  } else {
    for (const row of archived.slice().reverse()) {
      const item = document.createElement('div');
      item.className = 'history-row';
      const when = row.archived_at ? new Date(row.archived_at * 1000).toLocaleString() : 'date unknown';
      item.textContent = `Archived · ${row.title || row.planner_url || 'untitled binding'} · ${(row.worker_session || '').slice(0, 18)}… · ${when} · ${row.reason || 'archived'}`;
      item.title = `${row.planner_url || ''}\n${row.worker_session || ''}`;
      det.append(item);
    }
  }
  s5.append(det);
  funnel.append(s5);
  return funnel;
}

// UI-04A: attention reasons that gate the binding drawer behind a warning
// banner + explicit confirm. Derived only from fields already in the
// status payload (engine state, recovery requests, snapshot freshness).
function bindingDrawerAttentionReasons(project, pair, eng) {
  const reasons = [];
  if (!eng) return reasons;
  if (eng.unresolved) reasons.push('UNRESOLVED delivery');
  if (eng.status === 'starting') reasons.push('starting');
  else if (eng.status === 'running') reasons.push('running');
  if (eng.status === 'stopping' || eng.phase === 'stopping') reasons.push('stop in progress (stop-timeout)');
  if (typeof isPairPaused === 'function' && isPairPaused(eng)) reasons.push('paused mid-turn');
  if (eng.error) reasons.push(`error: ${eng.error}`);
  const requests = Array.isArray(eng.recovery_requests) ? eng.recovery_requests : [];
  if (requests.some((req) => req && req.status === 'open' && req.agent_status === 'unverified')) reasons.push('unverified recovery');
  if (requests.some((req) => req && req.status === 'open' && req.agent_status === 'unresolved')) reasons.push('unresolved recovery');
  if ((eng.recovery_open || 0) > 0 && !reasons.some((r) => r.includes('recovery'))) {
    reasons.push(`${eng.recovery_open} open recovery action${eng.recovery_open === 1 ? '' : 's'}`);
  }
  if (typeof lastStatusAt === 'number' && Date.now() - lastStatusAt > 6000) reasons.push('status snapshot unverified (stale)');
  return reasons;
}
async function copyBindingText(text, btn) {
  const label = btn ? btn.textContent : 'Copy';
  try {
    if (typeof navigator === 'undefined' || !navigator.clipboard || !navigator.clipboard.writeText) throw new Error('clipboard unavailable');
    await navigator.clipboard.writeText(text || '');
    if (btn) btn.textContent = 'Copied';
  } catch (e) {
    if (btn) btn.textContent = 'Copy failed';
  }
  if (btn && typeof setTimeout === 'function') setTimeout(() => { btn.textContent = label; }, 1200);
}
function closeBindingDrawer(restoreFocus) {
  const overlay = $('binding_drawer_overlay');
  if (overlay) overlay.hidden = true;
  bindingDrawerPaintSessions = null;
  const trigger = bindingDrawerReturnFocusEl;
  const pid = bindingDrawerProjectId;
  const pairId = bindingDrawerPairId;
  bindingDrawerProjectId = null;
  bindingDrawerPairId = null;
  bindingDrawerReturnFocusEl = null;
  if (restoreFocus === false) return;
  if (trigger && typeof trigger.focus === 'function') {
    if (trigger.isConnected !== false) {
      try { trigger.focus(); } catch (e) {}
      return;
    }
    // The trigger row was re-rendered while the drawer was open (polls, the
    // session auto-load): refocus the replacement for the same pair +
    // label, preferring a visible one (hidden-tab copies cannot take focus).
    try {
      const candidates = [];
      const scopes = [];
      if (pairId && typeof document.querySelectorAll === 'function') {
        scopes.push(...document.querySelectorAll(`[data-pair-id="${pairId}"]`));
      }
      if (pid && typeof document.querySelectorAll === 'function') {
        scopes.push(...document.querySelectorAll(`[data-project-id="${pid}"]`));
      }
      for (const scope of scopes) {
        const btns = scope.querySelectorAll ? scope.querySelectorAll('button') : [];
        for (const btn of btns) {
          if (btn.textContent === trigger.textContent && !candidates.includes(btn)) candidates.push(btn);
        }
        if (scope.textContent === trigger.textContent && typeof scope.focus === 'function' && !candidates.includes(scope)) candidates.push(scope);
      }
      const visible = candidates.find((btn) => typeof btn.getClientRects === 'function' && btn.getClientRects().length > 0);
      const target = visible || candidates[0] || null;
      if (target && typeof target.focus === 'function') { target.focus(); return; }
      if (trigger.id && typeof document.getElementById === 'function') {
        const byId = document.getElementById(trigger.id);
        if (byId && typeof byId.focus === 'function') byId.focus();
      }
    } catch (e) {}
  }
}
// One shared slide-over drawer for every Rotate/Configure entry point.
// Never changes pageView: opening/closing keeps the operator on the tab
// they started from. The backend save still requires the target project to
// be the selected one, so a non-selected target is selected first (that is
// a selection change only, not a navigation).
async function openBindingDrawer(projectId, pairId, triggerEl) {
  if (!projectId) return;
  bindingDrawerReturnFocusEl = triggerEl
    || (typeof document !== 'undefined' && document.activeElement && document.activeElement !== document.body ? document.activeElement : null);
  closeSidebarMobile();
  if (selectedProjectId !== projectId) await selectProject(projectId);
  // Assign after selectProject: a successful selection clears
  // editingPairId, exactly as in openSlotConfiguration.
  editingPairId = pairId || null;
  delete draftEdits[projectId];
  buildBindingDrawer(projectId, pairId || null);
  const overlay = $('binding_drawer_overlay');
  if (overlay) overlay.hidden = false;
  const firstField = typeof document.querySelector === 'function'
    ? document.querySelector('#binding_planner_input') : null;
  if (firstField && typeof firstField.focus === 'function') {
    try { firstField.focus(); } catch (e) {}
  }
  // Auto-load the Worker session list for this project's folder scope.
  const project = (previewProjects || []).find((entry) => entry.id === projectId);
  if (project) {
    void loadSessionsFor(projectId, false, false).then(() => {
      if (bindingDrawerProjectId === projectId && typeof bindingDrawerPaintSessions === 'function') bindingDrawerPaintSessions();
    });
  }
}
function buildBindingDrawer(projectId, pairId) {
  const project = (previewProjects || []).find((entry) => entry.id === projectId) || null;
  if (!project) return;
  const pairs = project.pairs_raw || [];
  const pair = pairs.find((entry) => entry.id === pairId)
    || pairs.find((entry) => entry.id === project.active_pair_id) || pairs[0] || {};
  const resolvedPairId = pair.id || pairId || null;
  bindingDrawerProjectId = project.id;
  bindingDrawerPairId = resolvedPairId;
  const key = project.id;
  const edit = getEdit(project, false);
  const eng = pairEngFor(project, pair) || {};
  const configured = pairConfigured(pair);
  const slotLabel = formatSlotName(pair);
  const reasons = bindingDrawerAttentionReasons(project, pair, eng);
  const needsConfirm = reasons.length > 0;
  const detail = project.detail || {};
  // --- header: Project · Slot · Pair ID (+copy), runtime/attention badges ---
  const drawerTitle = $('binding_drawer_title');
  if (drawerTitle) drawerTitle.textContent = configured ? 'Rotate binding' : 'Configure slot';
  const subtitle = $('binding_drawer_subtitle');
  if (subtitle && typeof subtitle.replaceChildren === 'function') {
    const subText = document.createElement('span');
    subText.textContent = `${project.name || 'Project'} · ${slotLabel} · Pair ${resolvedPairId || '—'}`;
    const copyPairBtn = document.createElement('button');
    copyPairBtn.type = 'button';
    copyPairBtn.className = 'btn small-btn ghost binding-copy-btn';
    copyPairBtn.textContent = 'Copy';
    copyPairBtn.title = resolvedPairId || '';
    copyPairBtn.setAttribute('aria-label', `Copy pair ID ${resolvedPairId || ''}`);
    copyPairBtn.onclick = () => { void copyBindingText(resolvedPairId || '', copyPairBtn); };
    subtitle.replaceChildren(subText, copyPairBtn);
  }
  const badges = $('binding_drawer_badges');
  if (badges && typeof badges.replaceChildren === 'function') {
    const stale = Date.now() - lastStatusAt > 6000;
    const runtimeText = !configured ? 'Not configured'
      : stale ? 'Unverified'
      : isPairPaused(eng) ? 'Paused'
      : eng.status === 'starting' ? 'Starting'
      : eng.status ? (eng.status[0].toUpperCase() + eng.status.slice(1)) : 'Stopped';
    const runtimeChip = document.createElement('span');
    runtimeChip.className = 'chip' + (eng.status === 'running' || eng.status === 'starting' ? ' live' : isPairPaused(eng) ? ' warn' : '');
    runtimeChip.textContent = runtimeText;
    badges.replaceChildren(runtimeChip);
    if (configured && (projectAttention(eng) || needsConfirm)) {
      const attChip = document.createElement('span');
      attChip.className = 'chip bad';
      attChip.textContent = 'Attention';
      badges.append(attChip);
    }
    if (pair.id && pair.id === project.active_pair_id) {
      const curChip = document.createElement('span');
      curChip.className = 'chip live';
      curChip.textContent = 'Current';
      badges.append(curChip);
    }
  }
  const banner = $('binding_drawer_banner');
  if (banner) {
    if (needsConfirm) {
      banner.hidden = false;
      banner.textContent = `Attention before rotating: ${reasons.join(' · ')}. Rotating archives the current binding and preserves in-flight evidence as history (never re-sent); the new destinations are admitted as a fresh run.`;
    } else {
      banner.hidden = true;
      banner.textContent = '';
    }
  }
  // --- footer wiring (confirm step arms only for attention pairs) ---
  const saveBtn = $('binding_drawer_save');
  const verifyBtn = $('binding_drawer_verify');
  const cancelBtn = $('binding_drawer_cancel');
  const confirmBox = $('binding_drawer_confirm');
  const confirmYes = $('binding_drawer_confirm_yes');
  const confirmNo = $('binding_drawer_confirm_no');
  const statusEl = $('binding_drawer_status');
  const primaryLabel = configured ? 'Rotate & archive' : 'Save binding';
  let confirmArmed = false;
  const disarmConfirm = () => {
    if (!confirmArmed) return;
    confirmArmed = false;
    if (confirmBox) confirmBox.hidden = true;
    if (saveBtn) saveBtn.textContent = primaryLabel;
  };
  if (saveBtn) saveBtn.textContent = primaryLabel;
  if (verifyBtn) verifyBtn.textContent = 'Verify destinations';
  if (cancelBtn) cancelBtn.textContent = 'Cancel';
  if (confirmBox) confirmBox.hidden = true;
  if (statusEl) statusEl.textContent = '';
  // --- body sections ---
  const body = $('binding_drawer_body');
  if (!body || typeof body.replaceChildren !== 'function') return;
  const mkSection = (headingText) => {
    const sec = document.createElement('section');
    sec.className = 'binding-drawer-section';
    if (headingText) {
      const h = document.createElement('h3');
      h.className = 'binding-drawer-section-title';
      h.textContent = headingText;
      sec.append(h);
    }
    return sec;
  };
  const mkRow = (labelText, valueText, valueTitle, mono) => {
    const row = document.createElement('div');
    row.className = 'binding-tech-row';
    const lab = document.createElement('span');
    lab.className = 'sub binding-tech-label';
    lab.textContent = labelText;
    const val = document.createElement('span');
    val.className = 'binding-tech-value' + (mono ? ' mono' : '');
    val.textContent = valueText;
    if (valueTitle) val.title = valueTitle;
    row.append(lab, val);
    return row;
  };
  // Current binding (read-only): destination names, nickname preserved.
  const currentSec = mkSection('Current binding');
  if (configured) {
    const mkCurrentRow = (labelText, nameText, subText, copyText, copyLabel) => {
      const row = document.createElement('div');
      row.className = 'binding-current-row';
      const lab = document.createElement('span');
      lab.className = 'binding-current-label';
      lab.textContent = labelText;
      const valWrap = document.createElement('span');
      valWrap.className = 'binding-current-value';
      const nameEl = document.createElement('span');
      nameEl.className = 'binding-current-name';
      nameEl.textContent = nameText;
      valWrap.append(nameEl);
      if (subText) {
        const subEl = document.createElement('span');
        subEl.className = 'sub binding-current-sub';
        subEl.textContent = subText;
        valWrap.append(subEl);
      }
      const copyBtn = document.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 'btn small-btn ghost binding-copy-btn';
      copyBtn.textContent = 'Copy';
      copyBtn.title = copyText || '';
      copyBtn.setAttribute('aria-label', copyLabel);
      copyBtn.onclick = () => { void copyBindingText(copyText || '', copyBtn); };
      row.append(lab, valWrap, copyBtn);
      return row;
    };
    const plannerName = pair.title ? `“${pair.title}”` : shortPlanner({ pairTitle: '', planner: pair.planner_url || '' });
    const workerName = pair.worker_title ? `“${pair.worker_title}”`
      : (pair.worker_session ? shortId(pair.worker_session) : '—');
    const workerSub = pair.worker_session ? `${pair.worker_session.slice(0, 18)}…` : '';
    currentSec.append(
      mkCurrentRow('Planner', plannerName, '', pair.planner_url || '', `Copy Planner URL for ${slotLabel}`),
      mkCurrentRow('Worker', workerName, workerSub, pair.worker_session || '', `Copy Worker session ID for ${slotLabel}`));
  } else {
    const empty = document.createElement('div');
    empty.className = 'sub';
    empty.textContent = `No current binding for this slot yet — initial setup. Saving creates the first binding for ${slotLabel}; there is no previous binding for this slot to archive.`;
    currentSec.append(empty);
  }
  // Technical details (collapsed): raw identifiers only.
  const techDet = document.createElement('details');
  techDet.className = 'binding-technical';
  const techSum = document.createElement('summary');
  techSum.textContent = 'Technical details';
  techDet.append(techSum);
  techDet.append(
    mkRow('Planner URL', pair.planner_url || '—', pair.planner_url || '', true),
    mkRow('Worker session', pair.worker_session || '—', pair.worker_session || '', true),
    mkRow('Pair ID', resolvedPairId || '—', '', true),
    mkRow('Binding UUID', eng.binding_id || '—', '', true),
    mkRow('Generation', eng.generation != null ? String(eng.generation) : '—', '', true),
    mkRow('OpenCode project', (detail.worker && detail.worker.opencode_project_id) || '—', '', true),
    mkRow('Project ID', project.id, '', true));
  currentSec.append(techDet);
  // New binding: Planner field (replace only, keep-only, or both with Worker).
  const newSec = mkSection('New binding');
  const drawerErrorEl = $('binding_drawer_error');
  if (drawerErrorEl) drawerErrorEl.textContent = '';
  const plannerLabelEl = document.createElement('label');
  plannerLabelEl.className = 'project-field';
  const plannerHint = document.createElement('span');
  plannerHint.className = 'project-errors';
  plannerHint.textContent = configured
    ? 'Planner URL — paste a new conversation to replace, or keep the current URL'
    : 'Planner URL — the new conversation for this slot';
  const plannerInput = document.createElement('input');
  plannerInput.id = 'binding_planner_input';
  plannerInput.dataset.field = 'planner_url';
  plannerInput.autocomplete = 'off'; plannerInput.spellcheck = false; plannerInput.autocapitalize = 'none'; plannerInput.inputMode = 'url';
  plannerInput.placeholder = 'https://chatgpt.com/g/…/c/…';
  plannerInput.value = edit.planner_url || '';
  plannerInput.disabled = !previewSeeded || requestBusy;
  const plannerErr = document.createElement('span');
  plannerErr.className = 'project-errors';
  plannerErr.dataset.error = 'planner_url';
  plannerErr.id = 'binding_drawer_planner_error';
  plannerInput.setAttribute('aria-describedby', plannerErr.id);
  plannerInput.oninput = () => {
    edit.planner_url = plannerInput.value;
    plannerErr.textContent = duplicateBindingMessage(projectId, { planner_url: plannerInput.value }, 'planner_url');
    if (edit.planner_title_url && edit.planner_title_url !== plannerInput.value.trim()) {
      delete edit.planner_title;
      delete edit.planner_title_url;
    }
    projectEditing = true; dirty = true; lastEditedProjectId = projectId;
    disarmConfirm();
  };
  const plannerRow = document.createElement('div');
  plannerRow.className = 'planner-url-row';
  const plannerVerifyBtn = document.createElement('button');
  plannerVerifyBtn.type = 'button';
  plannerVerifyBtn.className = 'btn small-btn';
  plannerVerifyBtn.textContent = 'Verify';
  plannerVerifyBtn.title = 'Verify this Planner URL and load its conversation title';
  plannerVerifyBtn.disabled = !previewSeeded || requestBusy;
  plannerRow.append(plannerInput, plannerVerifyBtn);
  plannerLabelEl.append(plannerHint, plannerRow, plannerErr);
  newSec.append(plannerLabelEl);
  const titleRow = document.createElement('div');
  titleRow.className = 'project-row';
  const basePlanner = (pair.planner_url || '').trim();
  const plannerChanged = (edit.planner_url || '').trim() !== basePlanner;
  const titleText = document.createElement('span');
  const verifiedTitle = (edit.planner_title && edit.planner_title_url === (edit.planner_url || '').trim()) ? edit.planner_title : null;
  titleText.textContent = verifiedTitle
    ? `“${verifiedTitle}”`
    : (plannerChanged
      ? 'New URL — conversation title loads on Verify.'
      : (pair.title ? `“${pair.title}”` : 'Title loads after Verify.'));
  const gptBadge = document.createElement('span');
  const detailSlug = ((detail.chatgpt_project || {}).slug) || '';
  const urlSlug = (((edit.planner_url || '').match(/\/g\/g-p-[^/]+-([^/]+)\//) || [])[1] || '');
  gptBadge.className = 'chip' + ((detailSlug || urlSlug) ? ' live' : '');
  gptBadge.textContent = (detailSlug || urlSlug) ? `GPT ${detailSlug || urlSlug}` : 'GPT unknown';
  titleRow.append(titleText, gptBadge);
  newSec.append(titleRow);
  // Worker session: reuse the shared session list (auto-loaded on open).
  const workerHeading = document.createElement('h4');
  workerHeading.className = 'binding-drawer-subheading';
  workerHeading.textContent = 'Worker session';
  newSec.append(workerHeading);
  const sessionStatus = document.createElement('div');
  sessionStatus.className = 'sub binding-session-status';
  newSec.append(sessionStatus);
  const sessionsMount = document.createElement('div');
  sessionsMount.id = 'binding_drawer_sessions';
  sessionsMount.className = 'binding-drawer-sessions';
  newSec.append(sessionsMount);
  const workerErr = document.createElement('span');
  workerErr.className = 'project-errors';
  workerErr.dataset.error = 'worker_session';
  workerErr.id = 'binding_drawer_worker_error';
  const workerEcho = document.createElement('div');
  workerEcho.className = 'sub worker-echo';
  workerEcho.textContent = edit.worker_session ? `Selected: ${edit.worker_session.slice(0, 18)}…` : 'No worker session selected yet.';
  newSec.append(workerErr, workerEcho);
  const paintSessions = () => {
    if (typeof sessionsMount.replaceChildren !== 'function') return;
    sessionStatus.replaceChildren();
    const failureNote = String(projectNotes[key] || '');
    if (sessionLoading[key]) {
      sessionStatus.textContent = 'Loading worker sessions…';
    } else if (failureNote.startsWith('Worker session lookup failed')) {
      const txt = document.createElement('span');
      txt.textContent = failureNote;
      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'btn ghost small-btn';
      retryBtn.textContent = 'Retry';
      retryBtn.onclick = async () => {
        await loadSessionsFor(projectId, false, true);
        if (bindingDrawerProjectId === projectId) paintSessions();
      };
      sessionStatus.append(txt, retryBtn);
    }
    const drawerEl = $('binding_drawer');
    sessionsMount.replaceChildren(buildSessionList(project, false, drawerEl, (kind) => {
      disarmConfirm();
      paintSessions();
      if (kind === 'pick' && typeof sessionsMount.querySelector === 'function') {
        const picked = sessionsMount.querySelector('.session-row.picked');
        if (picked && typeof picked.focus === 'function') { try { picked.focus(); } catch (e) {} }
      }
    }));
    const editNow = draftEdits[key] || edit;
    workerEcho.textContent = editNow.worker_session ? `Selected: ${editNow.worker_session.slice(0, 18)}…` : 'No worker session selected yet.';
  };
  bindingDrawerPaintSessions = paintSessions;
  paintSessions();
  const counterNote = document.createElement('div');
  counterNote.className = 'sub binding-counter-note';
  counterNote.textContent = 'Counters on rotate: Cycle resets to 0 for the new run. Total is per Planner conversation — keeping the same Planner URL keeps its Total, a brand-new conversation starts at Total 0, and reusing a previous conversation restores its own Total.';
  newSec.append(counterNote);
  // Project settings (temporary, collapsed): folder/slot/auto-resume live
  // here until UI-04B moves them into the Project/Slot Edit view.
  const settingsDet = document.createElement('details');
  settingsDet.className = 'binding-project-settings';
  const settingsSum = document.createElement('summary');
  settingsSum.textContent = 'Project settings (temporary)';
  settingsDet.append(settingsSum);
  const folderHint = document.createElement('span');
  folderHint.className = 'project-errors';
  folderHint.textContent = '/dev folder — picked, never typed';
  const folderSelect = document.createElement('select');
  folderSelect.setAttribute('aria-label', 'Project folder');
  folderSelect.dataset.field = 'name';
  folderSelect.disabled = !previewSeeded || requestBusy || !!resolvedPairId;
  folderSelect.append(...projectNameOptions(edit.name));
  folderSelect.value = edit.name || '';
  folderSelect.onchange = () => {
    edit.name = folderSelect.value;
    projectEditing = true; dirty = true; lastEditedProjectId = projectId;
    delete sessionCache[key]; delete sessionTried[key];
    paintSessions();
    void loadSessionsFor(projectId, false, false).then(() => { if (bindingDrawerProjectId === projectId) paintSessions(); });
  };
  const folderLabelEl = document.createElement('label');
  folderLabelEl.className = 'project-field';
  folderLabelEl.append(folderHint, folderSelect);
  settingsDet.append(folderLabelEl);
  const slotHint = document.createElement('span');
  slotHint.className = 'project-errors';
  slotHint.textContent = 'Slot — Planner/Worker in this drawer edit this pair';
  const slotSelect = document.createElement('select');
  slotSelect.setAttribute('aria-label', 'Pair slot');
  slotSelect.dataset.field = 'pair_id';
  slotSelect.disabled = !previewSeeded || requestBusy;
  for (const entry of pairs) {
    const opt = document.createElement('option');
    opt.value = entry.id || '';
    opt.textContent = `${formatSlotName(entry)}${entry.id === project.active_pair_id ? ' (current)' : ''}${pairConfigured(entry) ? '' : ' — not configured'}`;
    slotSelect.append(opt);
  }
  slotSelect.value = resolvedPairId || '';
  slotSelect.onchange = () => {
    const nextId = slotSelect.value || null;
    if (nextId === resolvedPairId) return;
    const editNow = draftEdits[key] || {};
    const dirtyEdit = (editNow.planner_url || '') !== (pair.planner_url || '')
      || (editNow.worker_session || '') !== (pair.worker_session || '');
    if (dirtyEdit && typeof confirm === 'function'
        && !confirm('Switch slot and discard unsaved Planner/Worker edits for this slot?')) {
      slotSelect.value = resolvedPairId || '';
      return;
    }
    editingPairId = nextId;
    delete draftEdits[key];
    projectEditing = false; dirty = false; lastEditedProjectId = null;
    delete sessionCache[key]; delete sessionTried[key];
    buildBindingDrawer(projectId, nextId);
    const overlay = $('binding_drawer_overlay');
    if (overlay) overlay.hidden = false;
    const freshSlot = typeof document.querySelector === 'function'
      ? document.querySelector('#binding_drawer_body select[aria-label="Pair slot"]') : null;
    if (freshSlot && typeof freshSlot.focus === 'function') { try { freshSlot.focus(); } catch (e) {} }
    void loadSessionsFor(projectId, false, false).then(() => {
      if (bindingDrawerProjectId === projectId && typeof bindingDrawerPaintSessions === 'function') bindingDrawerPaintSessions();
    });
  };
  const slotLabelEl = document.createElement('label');
  slotLabelEl.className = 'project-field';
  slotLabelEl.append(slotHint, slotSelect);
  settingsDet.append(slotLabelEl);
  const autoRow = document.createElement('div');
  autoRow.className = 'project-row';
  const autoBtn = document.createElement('button');
  autoBtn.type = 'button';
  autoBtn.className = 'toggle';
  autoBtn.setAttribute('role', 'switch');
  autoBtn.setAttribute('aria-checked', String(!!edit.auto_resume));
  autoBtn.disabled = !previewSeeded || requestBusy;
  const knob = document.createElement('span');
  knob.className = 'toggle-knob';
  const autoState = document.createElement('span');
  autoState.className = 'toggle-state';
  autoState.textContent = edit.auto_resume ? 'On' : 'Off';
  autoBtn.append(knob, autoState);
  autoBtn.onclick = async () => {
    const next = !(draftEdits[key] || {}).auto_resume;
    draftEdits[key].auto_resume = next;
    await post('/api/settings', { auto_resume: next });
    autoBtn.setAttribute('aria-checked', String(!!next));
    autoState.textContent = next ? 'On' : 'Off';
  };
  const autoLabel = document.createElement('span');
  autoLabel.className = 'sub';
  autoLabel.textContent = 'Auto-resume after restart (selected project only)';
  autoRow.append(autoBtn, autoLabel);
  settingsDet.append(autoRow);
  const idLine = document.createElement('div');
  idLine.className = 'project-idline sub';
  idLine.textContent = `Project ID: ${project.id}`;
  settingsDet.append(idLine);
  newSec.append(settingsDet);
  // Archived bindings (collapsed, bottom): compact rows, full history on Endpoints.
  const archived = Array.isArray(project.archived_pairs) ? project.archived_pairs : [];
  const histDet = document.createElement('details');
  histDet.className = 'binding-history project-history';
  const histSum = document.createElement('summary');
  histSum.textContent = `Archived bindings (${archived.length})`;
  histDet.append(histSum);
  if (!archived.length) {
    const empty = document.createElement('div');
    empty.className = 'sub';
    empty.textContent = 'No archived bindings yet. Replacing this binding archives the previous one here.';
    histDet.append(empty);
  } else {
    for (const row of archived.slice().reverse()) {
      const item = document.createElement('div');
      item.className = 'history-row binding-history-row';
      const when = row.archived_at ? new Date(row.archived_at * 1000).toLocaleString() : 'date unknown';
      const plannerLabel = row.title ? `“${row.title}”` : shortPlanner({ pairTitle: '', planner: row.planner_url || '' });
      const workerLabel = row.worker_title ? `Worker “${row.worker_title}”` : `Worker ${shortId(row.worker_session || '')}…`;
      const archSlot = row.name || row.slot || '';
      item.textContent = `${when}${archSlot ? ` · ${archSlot}` : ''} · ${plannerLabel} · ${workerLabel} · ${row.reason || 'archived'}`;
      item.title = `${row.planner_url || ''}\n${row.worker_session || ''}`;
      histDet.append(item);
    }
  }
  body.replaceChildren(currentSec, newSec, histDet);
  // --- verify + save actions (existing handlers only) ---
  const verifyDestinations = async () => {
    const editNow = draftEdits[key] || edit;
    const url = (plannerInput.value || '').trim();
    const sess = (editNow.worker_session || '').trim();
    if (!url) { if (statusEl) statusEl.textContent = 'Enter a Planner URL first.'; return; }
    if (verifyBtn) { verifyBtn.disabled = true; verifyBtn.textContent = 'Verifying…'; }
    if (statusEl) statusEl.textContent = 'Verifying both destinations…';
    const slot = {};
    const payload = { planner_url: url, worker_session: sess, project_id: projectId };
    if (resolvedPairId) payload.pair_id = resolvedPairId;
    const result = await post('/api/verify', payload, null, true, slot);
    if (verifyBtn) { verifyBtn.disabled = false; verifyBtn.textContent = 'Verify destinations'; }
    if (result && result.ok) {
      const loadedTitle = result.conversation_title || result.title || null;
      editNow.planner_title = loadedTitle;
      editNow.planner_title_url = url;
      titleText.textContent = loadedTitle ? `“${loadedTitle}”` : 'Verified — title not available';
      const slugMatch = url.match(/\/g\/([^/]+)\//);
      if (slugMatch) { gptBadge.textContent = `GPT ${slugMatch[1]}`; gptBadge.className = 'chip live'; }
      plannerErr.textContent = '';
      if (statusEl) statusEl.textContent = 'Verified — both destinations check out. Saving is still required to apply a changed binding.';
    } else {
      delete editNow.planner_title;
      delete editNow.planner_title_url;
      titleText.textContent = 'Verification failed';
      plannerErr.textContent = slot.error || lastPostError || 'Verification failed';
      if (statusEl) statusEl.textContent = slot.error || lastPostError || 'Verification failed.';
    }
  };
  if (verifyBtn) verifyBtn.onclick = () => { void verifyDestinations(); };
  plannerVerifyBtn.onclick = () => { void verifyDestinations(); };
  const doSaveBinding = async () => {
    if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = 'Saving…'; }
    await commitProject(projectId, false);
    if (!draftEdits[projectId]) { closeBindingDrawer(); return; }
    if (saveBtn) { saveBtn.disabled = false; saveBtn.textContent = primaryLabel; }
  };
  if (saveBtn) {
    saveBtn.disabled = !previewSeeded || requestBusy || !!cardBusy[projectId];
    saveBtn.onclick = () => {
      if (needsConfirm && !confirmArmed) {
        confirmArmed = true;
        if (confirmBox) confirmBox.hidden = false;
        if (confirmYes) confirmYes.textContent = primaryLabel;
        saveBtn.textContent = 'Review warning to confirm';
        if (confirmYes && typeof confirmYes.focus === 'function') { try { confirmYes.focus(); } catch (e) {} }
        return;
      }
      void doSaveBinding();
    };
  }
  if (confirmYes) confirmYes.onclick = () => { void doSaveBinding(); };
  if (confirmNo) confirmNo.onclick = () => { disarmConfirm(); if (saveBtn && typeof saveBtn.focus === 'function') saveBtn.focus(); };
  if (cancelBtn) cancelBtn.onclick = () => closeBindingDrawer();
}
const bindingDrawerCloseBtn = $('binding_drawer_close');
if (bindingDrawerCloseBtn) bindingDrawerCloseBtn.onclick = () => closeBindingDrawer();
const bindingDrawerOverlayEl = $('binding_drawer_overlay');
if (bindingDrawerOverlayEl && typeof bindingDrawerOverlayEl.addEventListener === 'function') {
  bindingDrawerOverlayEl.addEventListener('click', (event) => {
    if (event.target === bindingDrawerOverlayEl) closeBindingDrawer();
  });
}
if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('keydown', (event) => {
    const overlay = $('binding_drawer_overlay');
    if (!overlay || overlay.hidden) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeBindingDrawer();
      return;
    }
    if (event.key !== 'Tab') return;
    const drawer = $('binding_drawer');
    if (!drawer || typeof drawer.querySelectorAll !== 'function') return;
    const focusables = [...drawer.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')]
      .filter((el) => !el.disabled && typeof el.getClientRects === 'function' && el.getClientRects().length > 0);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });
}
function plannerObservationView(eng) {
  const obs = (eng && eng.planner_observation) || {};
  const observedAt = Number(obs.observed_at) || 0;
  const ageSeconds = observedAt ? Math.max(0, Math.round(Date.now() / 1000 - observedAt)) : null;
  // An old probe must not drive a live animation: mark it stale and stop
  // claiming the Planner is currently generating.
  const fresh = ageSeconds !== null && ageSeconds <= 45;
  const busy = obs.state === 'busy' || obs.busy === true;
  const ready = obs.state === 'ready' || obs.ready === true;
  const known = !!(obs.state && obs.state !== 'unknown');
  const ageText = ageSeconds === null ? 'never observed'
    : ageSeconds < 90 ? `${ageSeconds}s ago` : `${Math.round(ageSeconds / 60)}m ago`;
  if (known && busy) {
    return { state: obs.state, busy, ready, ageSeconds, ageText, fresh, known,
             label: fresh ? 'Generating' : `Busy · ${ageText}`,
             tone: fresh ? 'active' : 'held' };
  }
  if (known && ready) {
    return { state: obs.state, busy, ready, ageSeconds, ageText, fresh, known,
             label: fresh ? 'Waiting' : `Ready · ${ageText}`, tone: 'info' };
  }
  return { state: obs.state || 'unknown', busy, ready, ageSeconds, ageText, fresh, known,
           label: 'Unavailable', tone: 'held' };
}
function projectFlowStates(eng) {
  const pending = (eng && eng.pending_detail) || null;
  const dir = pending ? pending.direction : null;
  const obs = (eng && eng.worker_observation) || {};
  const expected = (eng && eng.expected_speaker) || null;
  const lastDir = eng && eng.last_confirmed_delivery ? eng.last_confirmed_delivery.direction : null;
  const plannerView = plannerObservationView(eng);
  const workerBusyOnHandoff = dir === 'planner_to_worker' && obs.state === 'busy';
  const plannerOut = workerBusyOnHandoff ? 'Delivered'
    : dir === 'planner_to_worker' ? 'Sending'
    : dir === 'terminalbot_to_planner' ? 'Requesting prompt'
    : expected === 'worker' || lastDir === 'planner_to_worker' ? 'Delivered' : 'Idle';
  const worker = obs.pending_question ? 'Question pending'
    : obs.state === 'busy' ? (eng && (eng.status === 'running' || eng.status === 'starting') ? 'Executing' : 'Busy · relay stopped')
    : dir === 'planner_to_worker' ? 'Receiving payload'
    : expected === 'worker' ? 'Expected' : 'Idle';
  const isStopped = !eng || eng.status === 'stopped';
  const plannerBack = dir === 'worker_to_planner'
    ? (pending.submission_attempted ? 'Verifying' : 'Queued · not sent')
    : workerBusyOnHandoff ? 'Idle'
    : expected === 'planner' ? (isStopped ? 'Idle' : plannerView.label)
    : lastDir === 'worker_to_planner' ? 'Delivered'
    : lastDir === 'planner_to_worker' ? 'Received' : 'Idle';
  return [
    { label: 'Planner', state: plannerOut },
    { label: 'Worker', state: worker },
    { label: 'Planner verdict', state: plannerBack,
      tone: expected === 'planner' && !isStopped ? plannerView.tone : undefined },
  ];
}
function projectActiveSpeaker(eng) {
  const obs = (eng && eng.worker_observation) || {};
  if (obs.pending_question) return 'Worker · Question pending';
  if (obs.state === 'busy') return 'Worker · Busy';
  if (eng && eng.phase === 'waiting_for_planner_completion') return 'Planner · Working';
  const pending = (eng && eng.pending_detail) || null;
  if (eng && pending && pending.direction === 'worker_to_planner') {
    return pending.submission_attempted ? 'Worker report · verifying' : 'Worker report · queued';
  }
  if (obs.state === 'idle') return 'Worker · Idle';
  return 'Unknown';
}
function projectConfidence(eng) {
  if (eng && eng.unresolved) return 'Unresolved';
  if (eng && eng.pending_detail) return 'Pending confirmation';
  if (eng && eng.last_confirmed_delivery) return 'Confirmed';
  return 'No active delivery';
}
function cardDefaultExpanded(eng) {
  // Compact first view: no card auto-expands from lifecycle alone. The
  // selected project's card expands (see renderActiveOverview); every
  // other project starts as a one-line scan row unless the operator
  // expanded it explicitly. Kept as a hook so defaults stay in one place.
  return false;
}
// Human-readable backend operation derived only from actual engine
// phase/stage/observation values already in the status payload; unknown
// values fall back to the existing extraction text, never invented states.
function backendOperationLabel(eng) {
  if (!eng) return '—';
  if (eng.unresolved) return 'Delivery unresolved; awaiting reconciliation';
  const phase = eng.phase || '';
  const stage = eng.pending_detail ? eng.pending_detail.stage : null;
  const dir = eng.pending_detail ? eng.pending_detail.direction : eng.pending;
  switch (phase) {
    case 'starting': return 'Verifying connections';
    case 'waiting_for_planner': return 'Polling Planner for a new response';
    case 'waiting_for_planner_completion': return 'Observing Planner generation';
    case 'processing_planner': return 'Extracting prompt from Planner response';
    case 'waiting_for_worker': return eng.worker_observation && eng.worker_observation.pending_question ? 'Worker question pending; awaiting answer' : eng.worker_observation && eng.worker_observation.busy ? 'Polling Worker status' : 'Waiting for Worker report';
    case 'planner_recovery_wait': return 'Recovering Planner connection';
    case 'worker_recovery_wait': return 'Recovering Worker connection';
    case 'master_worker_resolving': return 'Recovery Agent resolving';
    case 'planner_timeout': return 'Planner response window expired; recovering';
    case 'planner_awaiting_authorization': return 'Waiting for owner authorization';
    case 'worker_prompt_unavailable': return 'Worker prompt not available';
    case 'planner_ready_timeout':
    case 'planner_readiness_error': return 'Planner composer readiness failed';
    default: break;
  }
  if (dir === 'planner_to_worker') {
    if (stage === 'preparing') return 'Validating Worker destination';
    if (stage === 'verifying') return 'Checking Worker receipt';
    if (stage === 'submitting') return 'Submitting prompt to Worker';
    return 'Delivering prompt to Worker';
  }
  if (dir === 'worker_to_planner' || dir === 'terminalbot_to_planner') {
    if (stage === 'waiting_for_planner_ready') return 'Queued for Planner submission';
    if (stage === 'verifying') return 'Checking Planner receipt';
    if (stage === 'submitting') return 'Submitting report to Planner';
    return 'Preparing Planner submission';
  }
  if (phase === 'delivering_to_worker') return 'Submitting prompt to Worker';
  if (phase === 'delivering_to_planner') return 'Submitting report to Planner';
  if (phase === 'paused') return 'Paused at safe boundary';
  if (phase === 'stopped') return 'Not running';
  return eng.extraction && eng.extraction !== 'Idle' ? eng.extraction : '—';
}
function transportStateForProject(projectId) {
  const t = transportSnapshot;
  if (!t || t.available === false || transportIsStale({ acceptedAtMs: transportAcceptedAtMs }, Date.now())) return 'Unavailable';
  if (t.owner && t.owner.project_id === projectId) {
    return `Owner · ${transportLabel(t.owner.operation, TRANSPORT_OP_LABELS)} · ${transportLabel(t.owner.stage, TRANSPORT_STAGE_LABELS)}`;
  }
  const queued = (t.pending || []).find((entry) => entry.project_id === projectId);
  if (queued) {
    const wait = (t.snapshot_at != null && queued.enqueued_at != null)
      ? formatDurationHMS(Math.max(0, t.snapshot_at - queued.enqueued_at)) : null;
    return `Queued #${queued.position}${wait ? ` · waiting ${wait}` : ''}`;
  }
  return 'Not required';
}
function liveStateWaitingReason(eng) {
  if (eng.error) return `Error: ${eng.error}`;
  if (eng.unresolved_detail && eng.unresolved_detail.reason) return String(eng.unresolved_detail.reason);
  if (eng.planner_wait_seconds_remaining != null) return `Planner response window ${formatDurationHMS(eng.planner_wait_seconds_remaining)} remaining`;
  if (eng.pending_detail && eng.pending_detail.stage) return stageLabel(eng.pending_detail.stage);
  if (eng.extraction && eng.extraction !== 'Idle') return eng.extraction;
  return '—';
}
function liveStateRetryText(eng, projectId) {
  if (eng.planner_wait_seconds_remaining != null) return `Planner wait ${formatDurationHMS(eng.planner_wait_seconds_remaining)} remaining`;
  const t = transportSnapshot;
  const queued = t && Array.isArray(t.pending) ? t.pending.find((e) => e.project_id === projectId) : null;
  if (queued) {
    const wait = (t.snapshot_at != null && queued.enqueued_at != null) ? formatDurationHMS(Math.max(0, t.snapshot_at - queued.enqueued_at)) : null;
    return `Transport queue #${queued.position}${wait ? ` · waiting ${wait}` : ''}`;
  }
  return '—';
}
function liveStateDetail(project, eng) {
  const active = eng && (['running', 'paused', 'starting'].includes(eng.status) || eng.unresolved || eng.error);
  if (!active) return null;
  const wrap = document.createElement('div');
  wrap.className = 'live-state-detail';
  wrap.setAttribute('aria-label', `${displayName(project, previewProjects)} live state`);
  const last = eng.recent_activity && eng.recent_activity[0];
  const delivery = eng.unresolved
    ? 'Unresolved — evidence preserved'
    : (eng.pending_detail && eng.pending_detail.stage)
      ? `${stageLabel(eng.pending_detail.stage)} · not yet confirmed`
      : eng.last_confirmed_delivery ? 'Previous handoff confirmed' : (eng.delivery || '—');
  const expected = eng.expected_speaker
    ? String(eng.expected_speaker).charAt(0).toUpperCase() + String(eng.expected_speaker).slice(1) : '—';
  const rows = [
    ['Current turn', String(projectActiveSpeaker(eng) || '—')],
    ['Phase', `${phaseLabel(eng.phase || '') || 'Unknown'}${eng.phase_elapsed_seconds != null ? ` · ${formatDurationHMS(eng.phase_elapsed_seconds)}` : ''}`],
    ['Backend operation', backendOperationLabel(eng)],
    ['Planner probe', (() => { const view = plannerObservationView(eng); return `${view.state}${view.busy ? ' · busy' : view.ready ? ' · ready' : ''} · ${view.ageText}`; })()],
    ['Expected next', expected],
    ['Browser transport', transportStateForProject(project.id)],
    ['Delivery', delivery],
    ['Waiting reason', liveStateWaitingReason(eng)],
    ['Retry', liveStateRetryText(eng, project.id)],
    ...(() => {
      const view = resumeView(eng);
      const rows = [];
      if (view.available) {
        rows.push(['Resume', `available${view.restored ? ' · restored turn' : ''}${view.savedPhase ? ` · saved phase ${phaseLabel(view.savedPhase) || view.savedPhase}` : ''}${view.expected ? ` · expected ${view.expected}` : ''}`]);
      }
      if (view.reason) rows.push(['Resume blocked', view.reason]);
      if (view.restored) rows.push(['Restoration', view.status]);
      return rows;
    })(),
    ...(eng.send_diagnosis && eng.send_diagnosis.message ? [['Send diagnosis', eng.send_diagnosis.message]] : []),
    ...(plannerCooldownText(eng.planner_cooldown) ? [['Planner cooldown', plannerCooldownText(eng.planner_cooldown)]] : []),
    ['Last transition', last && last.message ? `${last.time || ''} · ${String(last.message).slice(0, 140)}` : '—'],
    ['Backend state identifier', eng.phase || '—', true],
  ];
  for (const [label, value, mono] of rows) {
    const row = document.createElement('div');
    row.className = 'live-state-row';
    const lab = document.createElement('span');
    lab.className = 'live-state-label';
    lab.textContent = label;
    const val = document.createElement('span');
    val.className = 'live-state-value' + (mono ? ' mono' : '');
    val.textContent = value;
    row.append(lab, val);
    wrap.append(row);
  }
  return wrap;
}
function currentActivityText(project, eng) {
  const t = transportSnapshot;
  if (t && t.owner && t.owner.project_id === project.id) {
    return `${transportLabel(t.owner.operation, TRANSPORT_OP_LABELS)} · ${transportLabel(t.owner.stage, TRANSPORT_STAGE_LABELS)}`;
  }
  const queued = t && Array.isArray(t.pending) ? t.pending.find((entry) => entry.project_id === project.id) : null;
  if (queued) return `Waiting for transport · Position ${queued.position}`;
  if (eng && eng.error) return 'Error';
  if (eng && eng.unresolved) return 'Unresolved delivery';
  const phaseText = phaseLabel((eng && eng.phase) || '') || (eng && eng.status) || 'Unknown';
  const expectedText = eng && eng.expected_speaker
    ? ` · Expected ${String(eng.expected_speaker).charAt(0).toUpperCase()}${String(eng.expected_speaker).slice(1)}` : '';
  const stageText = eng && eng.pending_detail && eng.pending_detail.stage
    ? ` · ${stageLabel(eng.pending_detail.stage)}` : '';
  return `${phaseText}${expectedText}${stageText}`;
}
async function connectionAction(action, id, label, pairId) {
  if (!id || projectDraft || requestBusy || cardBusy[id]) return;
  cardBusy[id] = true; renderProjects();
  const slot = {};
  const payload = { project_id: id };
  if (pairId) payload.pair_id = pairId;
  try {
    const result = await post(`/api/${action}`, payload, null, true, slot);
    projectNotes[id] = result ? `${label}.` : `${label} failed: ${slot.error || lastPostError || 'unknown error'}`;
  } finally {
    delete cardBusy[id];
    renderProjects();
    renderActiveOverview();
  }
}
function findByDataConfigMount(root, id) {
  if (!root) return null;
  if (typeof root.getAttribute === 'function' && root.getAttribute('data-config-mount') === id) return root;
  if (root.attrs && root.attrs['data-config-mount'] === id) return root;
  for (const child of root.children || []) {
    const found = findByDataConfigMount(child, id);
    if (found) return found;
  }
  return null;
}
function mountProjectConfig(id, force = false, select = true) {
  const proj = (previewProjects || []).find((entry) => entry.id === id);
  if (!proj) return;
  if (select && selectedProjectId !== id) selectProject(id);
  const mount = findByDataConfigMount($('active_overview_list'), id);
  if (!mount) return;
  if (!force && configMounts[id]) {
    mount.append(configMounts[id]);
    configMountStamps[id] = sessionStampFor(id);
    return;
  }
  const funnel = buildFunnel(proj, false, mount);
  mount.replaceChildren(funnel);
  configMounts[id] = funnel;
  configMountStamps[id] = sessionStampFor(id);
}
function mountDraftConfig() {
  const mount = $('add_project_mount');
  if (!mount) return;
  const funnel = buildFunnel(null, true, mount);
  mount.replaceChildren(funnel);
  configMounts['__draft__'] = funnel;
  configMountStamps['__draft__'] = sessionStampFor('__draft__');
}
function sessionStampFor(key) {
  return ((sessionCache && sessionCache[key]) || []).map((row) => row.session_id || '').join(',');
}
async function loadProjectActivity(id) {
  try {
    const response = await fetch(`/api/projects/${encodeURIComponent(id)}/activity?limit=100`, { cache: 'no-store' });
    const data = await response.json();
    if (data && data.ok && Array.isArray(data.activity)
        && (previewProjects || []).some((proj) => proj.id === id)) {
      projectActivityCache[id] = data.activity;
      renderActiveOverview();
    }
  } catch (e) { /* bounded recent preview remains visible */ }
}
function focusSignature(node) {
  return [node.tagName || '', node.id || '', (node.dataset && node.dataset.field) || '',
    node.getAttribute && node.getAttribute('data-nav-view') || '',
    node.getAttribute && node.getAttribute('data-project-id') || '',
    node.getAttribute && node.getAttribute('aria-label') || '',
    (node.textContent || '').trim().slice(0, 40)].join('|');
}
function captureListFocus(list) {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const sidebarEl = el.closest ? el.closest('#console_sidebar') : null;
  const rowEl = el.closest ? el.closest('.active-row') : null;
  const inList = !!(list && typeof list.contains === 'function' && list.contains(el));
  if (!inList && !sidebarEl) return null;
  const scope = rowEl || sidebarEl || list;
  if (!scope || typeof scope.querySelectorAll !== 'function') return null;
  const signature = focusSignature(el);
  const candidates = [...scope.querySelectorAll('button, input, select, textarea, [tabindex]')]
    .filter((node) => focusSignature(node) === signature);
  const selection = (typeof el.selectionStart === 'number' && typeof el.selectionEnd === 'number')
    ? { start: el.selectionStart, end: el.selectionEnd } : null;
  return { projectId: rowEl ? rowEl.getAttribute('data-project-id')
             : (el.getAttribute ? el.getAttribute('data-project-id') : null),
           scopeKind: rowEl ? 'card' : (sidebarEl ? 'sidebar' : 'list'),
           signature, occurrence: Math.max(0, candidates.indexOf(el)), selection };
}
function restoreListFocus(list, capture) {
  if (!capture) return;
  let scope = null;
  if (capture.scopeKind === 'sidebar') {
    scope = typeof document.getElementById === 'function' ? document.getElementById('console_sidebar') : null;
  } else if (capture.projectId && list && typeof list.querySelector === 'function') {
    scope = list.querySelector(`[data-project-id="${capture.projectId}"]`);
  }
  if (!scope) scope = list;
  if (!scope || typeof scope.querySelectorAll !== 'function') return;
  const candidates = [...scope.querySelectorAll('button, input, select, textarea, [tabindex]')]
    .filter((node) => focusSignature(node) === capture.signature);
  const target = candidates[capture.occurrence] || candidates[0];
  if (!target || typeof target.focus !== 'function') return;
  target.focus({ preventScroll: true });
  if (capture.selection && typeof target.setSelectionRange === 'function') {
    try { target.setSelectionRange(capture.selection.start, capture.selection.end); } catch (e) {}
  }
}
function pendingDirectionTarget(eng) {
  const direction = eng && eng.pending_detail && eng.pending_detail.direction;
  if (direction === 'planner_to_worker') return 'worker';
  if (direction === 'worker_to_planner') return 'planner';
  return null;
}
// Inputs that actually change the rendered flow (see projectFlowStates and
// buildRelayFlowSvg). Used to skip redundant SVG rebuilds so CSS animations
// keep their timeline across status polls.
function flowPairFor(project) {
  const pairs = (project && project.pairs_raw) || [];
  const wanted = typeof cockpitPairId !== 'undefined' ? cockpitPairId : null;
  return pairs.find((pair) => pair.id === wanted)
    || pairs.find((pair) => pair.id === (project && project.active_pair_id))
    || pairs[0] || {};
}
function flowSignature(project, eng) {
  const pending = (eng && eng.pending_detail) || null;
  const obs = (eng && eng.worker_observation) || {};
  const plannerView = plannerObservationView(eng);
  const flowPair = flowPairFor(project);
  return JSON.stringify([
    project.id, project.name || '',
    flowPair.id || '', flowPair.planner_kind || '', flowPair.worker_kind || '',
    eng && eng.status, eng && eng.expected_speaker,
    pending ? [pending.direction, pending.stage, !!pending.submission_attempted] : null,
    obs.state,
    obs.pending_question ? [obs.pending_question.part_id, obs.pending_question.header] : null,
    plannerView.state, plannerView.busy, plannerView.ready, plannerView.fresh,
    plannerView.ageSeconds === null ? null : Math.floor(plannerView.ageSeconds / 60),
    ((eng && eng.last_confirmed_delivery) || {}).direction || null,
    !!(eng && eng.unresolved),
  ]);
}
function buildRelayFlowSvg(project, eng) {
  const NS = 'http://www.w3.org/2000/svg';
  const el = (tag, attrs = {}, text = null) => {
    const node = document.createElementNS(NS, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key === 'className' ? 'class' : key, value);
    if (text !== null) node.textContent = text;
    return node;
  };
  const threeStates = projectFlowStates(eng);
  // Two agents, two nodes: only the Planner and the Worker work at a
  // time, so the third "Planner verdict" step folds back onto the
  // Planner node (its verdict/generating state) and direction lives
  // on the two arcs between the nodes.
  const pendingDir0 = (eng && eng.pending_detail) || null;
  const plannerViewNow = typeof plannerObservationView === 'function' ? plannerObservationView(eng) : null;
  const plannerBackActive = (pendingDir0 && pendingDir0.direction === 'worker_to_planner')
    || (eng && eng.expected_speaker === 'planner'
      && ((plannerViewNow && plannerViewNow.known) || threeStates[0].state === 'Idle'));
  const states = [
    { label: 'Planner', state: plannerBackActive ? threeStates[2].state : threeStates[0].state,
      tone: plannerBackActive ? threeStates[2].tone : undefined },
    { label: 'Worker', state: threeStates[1].state },
  ];
  // Node icons follow each endpoint's Agent kind, not its seat: a
  // ChatGPT endpoint always gets the conversation bubble and an
  // OpenCode endpoint the terminal, whichever role it fills.
  const flowPair = flowPairFor(project);
  const plannerKind = flowPair.planner_kind === 'opencode' ? 'opencode' : 'chatgpt';
  const workerKind = flowPair.worker_kind === 'chatgpt' ? 'chatgpt' : 'opencode';
  const kindForIndex = (index) => (index === 1 ? workerKind : plannerKind);
  const pending = (eng && eng.pending_detail) || null;
  const unresolved = !!(eng && eng.unresolved);
  const reducedMotion = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const toneFor = (state, index) => {
    if (unresolved) return 'error';
    if (['Delivered', 'Confirmed', 'Received'].includes(state)) return 'good';
    if (['Sending', 'Requesting prompt', 'Executing', 'Busy', 'Receiving payload', 'Verifying'].includes(state)
      || (index === 1 && String(state).startsWith('Busy'))) return 'active';
    if (state === 'Question pending' || String(state).startsWith('Queued') || String(state).startsWith('Busy')) return 'held';
    if (['Expected', 'Waiting'].includes(state)) return 'info';
    return 'idle';
  };
  const svg = el('svg', { className: 'tb-flow-svg', viewBox: '0 0 640 232', role: 'group',
    'aria-label': `${project.name || 'Project'} relay flow: ${states.map((node) => `${node.label} ${node.state}`).join(', ')}` });
  const defs = el('defs');
  const halo = el('radialGradient', { id: 'tbflow-halo' });
  halo.append(el('stop', { offset: '0%', className: 'tb-stop-halo-0' }),
    el('stop', { offset: '70%', className: 'tb-stop-halo-1' }),
    el('stop', { offset: '100%', className: 'tb-stop-halo-2' }));
  const ring = el('linearGradient', { id: 'tbflow-ring', x1: '0%', y1: '0%', x2: '100%', y2: '100%' });
  ring.append(el('stop', { offset: '0%', className: 'tb-stop-ring-0' }),
    el('stop', { offset: '100%', className: 'tb-stop-ring-1' }));
  const nodeGrad = el('radialGradient', { id: 'tbflow-node', cx: '38%', cy: '32%', r: '75%' });
  nodeGrad.append(el('stop', { offset: '0%', className: 'tb-stop-node-0' }),
    el('stop', { offset: '100%', className: 'tb-stop-node-1' }));
  defs.append(halo, ring, nodeGrad);
  svg.append(defs);
  const centers = [160, 480];
  const centerY = 106;
  const stageNames = ['PROMPT / VERDICT', 'EXECUTION'];
  const edgePath = (fromX, toX, arc) => {
    const forward = toX > fromX;
    const startX = forward ? fromX + 58 : fromX - 58;
    const endX = forward ? toX - 58 : toX + 58;
    const midX = (startX + endX) / 2;
    return `M ${startX} ${centerY} C ${midX - 40} ${centerY + arc}, ${midX + 40} ${centerY + arc}, ${endX} ${centerY}`;
  };
  const drawEdge = (fromIndex, toIndex, caption, active, held, arc) => {
    const fromX = centers[fromIndex];
    const toX = centers[toIndex];
    const forward = toX > fromX;
    const path = edgePath(fromX, toX, arc);
    const midX = (fromX + toX) / 2;
    const tone = held ? 'held' : unresolved ? 'error' : active ? 'active' : 'idle';
    const group = el('g', { className: `tb-flow-edge tb-flow-edge--${tone}` });
    group.append(el('path', { className: 'tb-flow-edge-base', d: path }));
    if (active && !held && !unresolved) {
      group.append(el('path', { className: 'tb-flow-stream', d: path }));
      if (!reducedMotion) {
        for (const begin of ['0s', '-1.4s']) {
          const particle = el('circle', { className: 'tb-flow-particle', r: '3' });
          const motion = el('animateMotion', { dur: '2.8s', begin, repeatCount: 'indefinite', path });
          particle.append(motion);
          group.append(particle);
        }
      }
    }
    const arrowX = forward ? toX - 58 : toX + 58;
    group.append(el('path', { className: 'tb-flow-arrow', d: forward
      ? `M ${arrowX - 8} ${centerY - 6} L ${arrowX} ${centerY} L ${arrowX - 8} ${centerY + 6}`
      : `M ${arrowX + 8} ${centerY - 6} L ${arrowX} ${centerY} L ${arrowX + 8} ${centerY + 6}` }));
    group.append(el('text', { className: 'tb-edge-caption', x: String(midX), y: arc < 0 ? '68' : '152' }, caption));
    return group;
  };
  svg.append(drawEdge(0, 1, 'Planner → Worker', pending && pending.direction === 'planner_to_worker', unresolved, -34));
  svg.append(drawEdge(1, 0, 'Worker → Planner', pending && pending.direction === 'worker_to_planner', unresolved, 34));
  // The active node's step number becomes its live timer (phase elapsed,
  // ticked in place by tickFlowTimer so polls don't restart animations);
  // inactive nodes carry no number. Falls back to the step number when
  // no elapsed value is available yet.
  const activeIndex = unresolved ? 0
    : (eng && eng.expected_speaker === 'worker' ? 1 : 0);
  // While live, the timer shows the current phase duration ticking.
  // Once stopped/paused/fenced it persists the last turn's runtime
  // (backend freezes turn elapsed at pause/stop) instead of counting
  // time-since-stop, until the next turn starts.
  const livePhase = eng && (eng.status === 'running' || eng.status === 'starting');
  const turnSeconds = eng && eng.counters && eng.counters.turn_elapsed_seconds != null
    ? Number(eng.counters.turn_elapsed_seconds) : null;
  // Idle/stopped pairs must not show a growing timer: only the frozen
  // last-turn runtime counts, and with no turn elapsed known there is
  // no timer at all (never fall back to time-since-stop phase elapsed).
  const rawPhaseSeconds = livePhase && eng.phase_elapsed_seconds != null ? Number(eng.phase_elapsed_seconds)
    : turnSeconds;
  const timerSeconds = rawPhaseSeconds !== null && Number.isFinite(rawPhaseSeconds) ? Math.max(0, rawPhaseSeconds) : null;
  const timerText = timerSeconds !== null
    ? (typeof formatDurationHMS === 'function' ? formatDurationHMS(timerSeconds) : String(timerSeconds)) : null;
  centers.forEach((x, index) => {
    const node = states[index] || { label: '', state: 'Idle' };
    const tone = node.tone || toneFor(node.state, index);
    const kind = kindForIndex(index);
    const group = el('g', { className: `tb-node tb-node--${tone} tb-node--${kind}` });
    // Nodes are menu triggers (the menu itself is HTML beside the SVG).
    group.setAttribute('role', 'button');
    group.setAttribute('tabindex', '0');
    group.setAttribute('aria-haspopup', 'menu');
    group.setAttribute('aria-expanded', 'false');
    group.setAttribute('aria-label', `${index === 1 ? flowEndpointLabel(flowPair, 'worker') : flowEndpointLabel(flowPair, 'planner')} actions`);
    group.setAttribute('data-flow-seat', index === 1 ? 'worker' : 'planner');
    group.setAttribute('data-flow-index', String(index));
    if (index === activeIndex && (timerText || livePhase)) {
      group.append(el('text',
        { className: timerText ? 'tb-step tb-step-timer' : 'tb-step', x: String(x), y: '26' },
        timerText || `0${index + 1}`));
    }
    // The soft halo is a live/attention signal: an idle node keeps only its
    // hairline track so all-idle flows do not glow identically.
    if (['active', 'good', 'held', 'error'].includes(tone)) {
      group.append(el('circle', { className: 'tb-flow-halo', cx: String(x), cy: String(centerY), r: '66' }));
    }
    group.append(el('circle', { className: 'tb-flow-track', cx: String(x), cy: String(centerY), r: '51' }));
    if (tone === 'active' && !reducedMotion) {
      const orbit = el('g', { className: 'tb-flow-orbit' });
      orbit.append(el('circle', { className: 'tb-flow-orbit__glow', cx: String(x), cy: String(centerY), r: '50' }));
      orbit.append(el('circle', { className: 'tb-flow-orbit__trail', cx: String(x), cy: String(centerY), r: '50',
        transform: `rotate(-90 ${x} ${centerY})` }));
      orbit.append(el('circle', { className: 'tb-flow-orbit__arc', cx: String(x), cy: String(centerY), r: '50',
        transform: `rotate(-90 ${x} ${centerY})` }));
      orbit.append(el('circle', { className: 'tb-flow-orbit__head-bloom', cx: String(x), cy: String(centerY - 50), r: '7' }));
      orbit.append(el('circle', { className: 'tb-flow-orbit__head', cx: String(x), cy: String(centerY - 50), r: '3.6' }));
      group.append(orbit);
    } else {
      group.append(el('circle', { className: 'tb-flow-standby', cx: String(x), cy: String(centerY), r: '51' }));
    }
    group.append(el('circle', { className: 'tb-flow-core', cx: String(x), cy: String(centerY), r: '39' }));
    group.append(el('circle', { cx: String(x), cy: String(centerY), r: '33', fill: 'none', stroke: 'var(--hairline)', 'stroke-width': '1' }));
    const icon = el('g', { className: `tb-icon tb-icon--${kind}`, transform: `translate(${x} ${centerY})` });
    if (kind === 'opencode') {
      icon.append(el('rect', { x: '-11', y: '-9', width: '22', height: '17', rx: '2' }));
      icon.append(el('path', { d: 'M -6 -3 L -1 1 L -6 5' }));
      icon.append(el('path', { d: 'M 1 5 L 7 5' }));
    } else {
      icon.append(el('path', { d: 'M -10 -8 L 10 -8 L 10 4 L 2 4 L -4 9 L -4 4 L -10 4 Z' }));
    }
    group.append(icon);
    if (tone === 'good') {
      const badgeX = x + 27;
      const badgeY = centerY + 27;
      if (!reducedMotion) {
        group.append(el('circle', { className: 'tb-flow-confirm-outer', cx: String(x), cy: String(centerY), r: '61' }));
        group.append(el('circle', { className: 'tb-flow-confirm-inner', cx: String(x), cy: String(centerY), r: '53' }));
      }
      group.append(el('circle', { className: 'tb-flow-check', cx: String(badgeX), cy: String(badgeY), r: '8' }));
      group.append(el('path', { className: 'tb-flow-check-mark', d: `M ${badgeX - 4} ${badgeY} L ${badgeX - 1} ${badgeY + 3} L ${badgeX + 4} ${badgeY - 3}` }));
    } else if (tone === 'held' || tone === 'error') {
      const badgeX = x + 27;
      const badgeY = centerY + 27;
      group.append(el('circle', { className: 'tb-flow-question', cx: String(badgeX), cy: String(badgeY), r: '8' }));
      group.append(el('text', { className: 'tb-flow-question-mark', x: String(badgeX), y: String(badgeY + 4) }, '?'));
    }
    const nodeName = index === 1 ? flowEndpointLabel(flowPair, 'worker') : flowEndpointLabel(flowPair, 'planner');
    group.append(el('text', { className: 'tb-node-name', x: String(x), y: '181' },
      nodeName.length > 16 ? `${nodeName.slice(0, 15)}…` : nodeName));
    group.append(el('text', { className: 'tb-node-stage', x: String(x), y: '199' }, stageNames[index] || ''));
    group.append(el('text', { className: 'tb-node-status', x: String(x), y: '217' }, node.state));
    svg.append(group);
  });
  if (svg.dataset && timerText) {
    svg.dataset.phaseBase = String(timerSeconds);
    svg.dataset.phaseAt = (eng && (eng.status === 'running' || eng.status === 'starting')) ? String(Date.now()) : '';
  }
  return svg;
}
function flowEndpointLabel(pair, seat) {
  // Actual endpoint name for one seat, whatever its Agent kind: stored
  // endpoint titles win, then a short session/conversation id, then the
  // role word for a seat that is not configured yet.
  pair = pair || {};
  const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
  const shorten = (value) => {
    const text = clean(value);
    return text.length > 28 ? `${text.slice(0, 27).trimEnd()}…` : text;
  };
  const isPlanner = seat === 'planner';
  const kind = isPlanner
    ? (pair.planner_kind === 'opencode' ? 'opencode' : 'chatgpt')
    : (pair.worker_kind === 'chatgpt' ? 'chatgpt' : 'opencode');
  const role = isPlanner ? 'Planner' : 'Worker';
  if (kind === 'opencode') {
    const title = clean(isPlanner
      ? (pair.planner_title || pair.title || pair.conversation_title)
      : pair.worker_title);
    if (title) return shorten(title);
    const session = clean(isPlanner ? pair.planner_session : pair.worker_session);
    if (session) return shorten(session.length > 12 ? `${session.slice(0, 12)}…` : session);
    return role;
  }
  const title = clean(isPlanner
    ? (pair.title || pair.conversation_title) : pair.worker_title);
  if (title) return shorten(title);
  const match = String((isPlanner ? pair.planner_url : pair.worker_url) || '').match(/\/c\/([^/?#]+)/);
  return match ? `c/${match[1].slice(0, 8)}…` : role;
}
function flowTitleText(pair) {
  const planner = flowEndpointLabel(pair, 'planner');
  const worker = flowEndpointLabel(pair, 'worker');
  return `${planner} ↔ ${worker}`;
}
function closeFlowNodeMenu(restoreFocus) {
  const menu = $('cockpit_flow_menu');
  if (!menu || menu.hidden) return;
  menu.hidden = true;
  menu._preserveOnRebuild = false;
  const trigger = menu._flowTrigger || null;
  menu._flowTrigger = null;
  if (trigger && typeof trigger.setAttribute === 'function') trigger.setAttribute('aria-expanded', 'false');
  if (restoreFocus && trigger && typeof trigger.focus === 'function') trigger.focus();
}
function openFlowNodeMenu(seat, index, trigger) {
  // HTML popover anchored in the flow section (never inside the SVG,
  // which clips and scales); items forward to the existing cockpit
  // buttons so labels, disabled state and actions stay in one place.
  const menu = $('cockpit_flow_menu');
  const itemsEl = $('cockpit_flow_menu_items');
  if (!menu || !itemsEl) return;
  if (trigger && menu._flowTrigger === trigger && !menu.hidden) {
    closeFlowNodeMenu(false);
    return;
  }
  const project = (previewProjects || []).find((entry) => entry.id === selectedProjectId) || null;
  const pair = project ? flowPairFor(project) : {};
  const titleEl = $('cockpit_flow_menu_title');
  if (titleEl) titleEl.textContent = flowEndpointLabel(pair, seat);
  const actions = seat === 'planner'
    ? [['Refresh Planner', 'cockpit_refresh'], ['Open Planner', 'cockpit_open'], ['Configure slot', 'cockpit_configure']]
    : [['Start', 'cockpit_start'], ['Pause', 'cockpit_pause'], ['Stop', 'cockpit_stop'], ['Configure slot', 'cockpit_configure']];
  const makeItem = (label, sourceId, onClick, forceDisabled, extraClass, titleText) => {
    const source = sourceId ? $(sourceId) : null;
    const item = document.createElement('button');
    item.type = 'button';
    item.className = 'cockpit-flow-menu-item' + (extraClass ? ` ${extraClass}` : '');
    item.setAttribute('role', 'menuitem');
    item.textContent = label;
    if (titleText) item.title = titleText;
    item.disabled = !!forceDisabled || !!(source && source.disabled);
    item.onclick = () => {
      if (onClick) { onClick(); return; }
      closeFlowNodeMenu(false);
      if (source && typeof source.click === 'function') source.click();
    };
    return item;
  };
  const items = actions.map(([fallback, id]) => {
    const source = $(id);
    const mirrorLabel = id === 'cockpit_start' || id === 'cockpit_pause';
    const label = mirrorLabel && source && source.textContent ? source.textContent : fallback;
    return makeItem(label, id, null, false);
  });
  // Planner-bound templates + free-form custom message. Sending durably
  // queues the text (journaled); the relay submits it (receipt-verified)
  // at the next Planner boundary — including after a later Start when
  // the slot is currently stopped/paused or a delivery is pending.
  if (seat === 'planner') {
    const sendPlannerText = async (templateId, text) => {
      closeFlowNodeMenu(false);
      if (!selectedProjectId || typeof post !== 'function') return;
      const slot = {};
      const payload = { project_id: selectedProjectId, message: text, template_id: templateId };
      const pinnedPairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
      if (pinnedPairId) payload.pair_id = pinnedPairId;
      const result = await post('/api/send_planner_message', payload, null, true, slot);
      projectNotes[selectedProjectId] = result && result.ok
        ? (result.message || 'Custom Planner message queued.')
        : `Send to Planner failed: ${slot.error || lastPostError || 'unknown error'}`;
      if (typeof renderActiveOverview === 'function') renderActiveOverview();
    };
    // Prompt files (prompts/*.txt) served by /api/prompts; the fallback
    // mirrors the original three so the menu works before first fetch.
    const PROMPT_FALLBACK = [
      { id: 'next-worker-prompt', label: 'Ask for next Worker prompt', text: 'Please generate the next Worker prompt.' },
      { id: 'continue-priority', label: 'Continue highest-priority job', text: 'Please continue with the highest-priority queued job that needs no new owner authorization. If none exists, say so explicitly.' },
      { id: 'queue-summary', label: 'Queue & priorities summary', text: 'Please summarize the current job queue, priorities, and any decision still waiting on the owner.' },
    ];
    const showPromptChoices = () => {
      menu._preserveOnRebuild = true;
      const originalTitle = titleEl ? titleEl.textContent : '';
      if (titleEl) titleEl.textContent = 'Prompts — send to Planner';
      const renderPrompts = (list) => {
        const promptItems = list.map((p) => makeItem(p.label, null, () => { void sendPlannerText(p.id, p.text); }));
        promptItems.push(makeItem('← Back', null, () => {
          menu._preserveOnRebuild = false;
          if (titleEl) titleEl.textContent = originalTitle;
          if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...items);
          if (items[0] && typeof items[0].focus === 'function') items[0].focus();
        }));
        if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...promptItems);
        if (promptItems[0] && typeof promptItems[0].focus === 'function') promptItems[0].focus();
      };
      renderPrompts(PROMPT_FALLBACK);
      try {
        const fetched = fetch('/api/prompts', { cache: 'no-store' });
        if (fetched && typeof fetched.then === 'function') {
          fetched.then((r) => (r && r.ok ? r.json() : null)).then((data) => {
            if (!data || !Array.isArray(data.prompts) || !data.prompts.length) return;
            if (!menu || menu.hidden) return;
            if (titleEl && !String(titleEl.textContent || '').startsWith('Prompts')) return;
            renderPrompts(data.prompts.filter((p) => p && typeof p.text === 'string' && p.text.trim())
              .map((p) => ({ id: p.id || p.label, label: p.label || p.id, text: p.text })));
          }).catch(() => {});
        }
      } catch (e) { /* fallback list already rendered */ }
    };
    items.push(makeItem('Prompts…', null, showPromptChoices, false, '',
      'Operator prompt files (prompts/) — selected prompt is sent to the Planner'));
    items.push(makeItem('Custom message…', null, async () => {
      const text = typeof window !== 'undefined' && typeof window.prompt === 'function'
        ? window.prompt('Custom message to Planner', '') : null;
      if (text && text.trim()) await sendPlannerText('custom', text.trim());
      else closeFlowNodeMenu(false);
    }));
    items.push(makeItem('Copy Planner URL', 'cockpit_copy_url', null, false, '',
      'Copy the Planner conversation URL for this slot'));
    items.push(makeItem('View last message', 'cockpit_view_lastmsg', null, false, '',
      'View the last Planner/Worker message for this slot'));
  }
  // Error-state recovery controls, only while this slot actually needs
  // attention. Retry never re-sends an unresolved delivery: when one is
  // held the retry item is shown disabled with the reason instead.
  const eng = project && typeof pairEngFor === 'function' ? (pairEngFor(project, pair) || {}) : {};
  if (seat !== 'planner') {
    // Operator → Worker direct prompts (prompts/worker/*.txt): durably
    // queued for the next Worker boundary while running or while a
    // delivery is pending/fenced; submitted directly (receipt-verified)
    // while stopped with nothing pending.
    const sendWorkerText = async (templateId, text) => {
      closeFlowNodeMenu(false);
      if (!selectedProjectId || typeof post !== 'function') return;
      const payload = { project_id: selectedProjectId, message: text, template_id: templateId };
      const pinnedPairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
      if (pinnedPairId) payload.pair_id = pinnedPairId;
      const slot = {};
      const result = await post('/api/send_worker_message', payload, null, true, slot);
      projectNotes[selectedProjectId] = result && result.ok
        ? (result.queued ? 'Worker message queued.' : 'Worker message submitted.')
        : `Send to Worker failed: ${slot.error || lastPostError || 'unknown error'}`;
      if (typeof renderActiveOverview === 'function') renderActiveOverview();
    };
    const WORKER_PROMPT_FALLBACK = [
      { id: 'continue-task', label: 'Continue current task', text: 'Continue with the current task. If you are blocked, report the blocker explicitly instead of guessing.' },
      { id: 'report-status', label: 'Report status', text: 'Report your current status: what is done, what is in flight, and what is blocked.' },
      { id: 'next-step', label: 'State next step', text: 'State the single next step you will take, then proceed with it if the current task is complete.' },
      { id: 'summarize-work', label: 'Summarize work', text: 'Summarize the work completed so far in this session, including changed files and verification results.' },
    ];
    const showWorkerPromptChoices = () => {
      menu._preserveOnRebuild = true;
      const originalTitle = titleEl ? titleEl.textContent : '';
      if (titleEl) titleEl.textContent = 'Worker prompts — send to Worker';
      const renderWorkerPrompts = (list) => {
        const promptItems = list.map((p) => makeItem(p.label, null, () => { void sendWorkerText(p.id, p.text); }));
        promptItems.push(makeItem('← Back', null, () => {
          menu._preserveOnRebuild = false;
          if (titleEl) titleEl.textContent = originalTitle;
          if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...items);
          if (items[0] && typeof items[0].focus === 'function') items[0].focus();
        }));
        if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...promptItems);
        if (promptItems[0] && typeof promptItems[0].focus === 'function') promptItems[0].focus();
      };
      renderWorkerPrompts(WORKER_PROMPT_FALLBACK);
      try {
        const fetched = fetch('/api/prompts', { cache: 'no-store' });
        if (fetched && typeof fetched.then === 'function') {
          fetched.then((r) => (r && r.ok ? r.json() : null)).then((data) => {
            if (!data || !Array.isArray(data.worker_prompts) || !data.worker_prompts.length) return;
            if (!menu || menu.hidden) return;
            if (titleEl && !String(titleEl.textContent || '').startsWith('Worker prompts')) return;
            renderWorkerPrompts(data.worker_prompts.filter((p) => p && typeof p.text === 'string' && p.text.trim())
              .map((p) => ({ id: p.id || p.label, label: p.label || p.id, text: p.text })));
          }).catch(() => {});
        }
      } catch (e) { /* fallback list already rendered */ }
    };
    // Pending Worker question (question-tool form): answering it here
    // resumes the blocked Worker turn in place via session.form.reply.
    const pendingQ = eng.worker_observation && eng.worker_observation.pending_question;
    if (pendingQ) {
      const answerQuestion = async (label) => {
        closeFlowNodeMenu(false);
        if (!selectedProjectId || typeof post !== 'function') return;
        const payload = { project_id: selectedProjectId, option_label: label, form_id: pendingQ.form_id || '' };
        const pinnedPairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
        if (pinnedPairId) payload.pair_id = pinnedPairId;
        const slot = {};
        const result = await post('/api/answer_worker_question', payload, null, true, slot);
        projectNotes[selectedProjectId] = result && result.ok
          ? `Worker question answered: ${label}`
          : `Answer Worker question failed: ${slot.error || lastPostError || 'unknown error'}`;
        if (typeof renderActiveOverview === 'function') renderActiveOverview();
      };
      const showQuestionChoices = () => {
        menu._preserveOnRebuild = true;
        const originalTitle = titleEl ? titleEl.textContent : '';
        if (titleEl) titleEl.textContent = `Worker question — ${pendingQ.header || ''}`;
        const restoreMain = () => {
          menu._preserveOnRebuild = false;
          if (titleEl) titleEl.textContent = originalTitle;
          if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...items);
          if (items[0] && typeof items[0].focus === 'function') items[0].focus();
        };
        const opts = (pendingQ.questions && pendingQ.questions[0] && pendingQ.questions[0].options) || pendingQ.options || [];
        const qItems = [];
        qItems.push(makeItem(String(pendingQ.question || 'Worker question pending').slice(0, 140), null, null, true, '', pendingQ.context || pendingQ.question || ''));
        for (const opt of opts) {
          qItems.push(makeItem(opt.label || '', null, () => { void answerQuestion(opt.label); },
            !pendingQ.form_id, '', opt.description || ''));
        }
        qItems.push(makeItem('← Back', null, restoreMain));
        if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...qItems);
        const focusTarget = qItems.find((item) => !item.disabled) || qItems[qItems.length - 1];
        if (focusTarget && typeof focusTarget.focus === 'function') focusTarget.focus();
      };
      items.push(makeItem('Answer Worker question…', null, showQuestionChoices, false, '',
        pendingQ.question || 'Worker is waiting for an answer'));
    }
    items.push(makeItem('Prompts…', null, showWorkerPromptChoices, false, '',
      'Operator prompt files (prompts/worker/) — selected prompt is sent directly to the Worker'));
  }
  if (seat !== 'planner') {
    // Operator break-in for the Worker seat: change the session model for
    // subsequent deliveries. Choices come from the approved allowlist
    // (Configuration text, kept current by status polls); the backend
    // re-validates against the saved allowlist.
    const showModelChoices = () => {
      // Poll-driven flow rebuilds close this menu on signature change;
      // while picking a model, survive rebuilds until Back/apply/close.
      menu._preserveOnRebuild = true;
      const originalTitle = titleEl ? titleEl.textContent : '';
      const currentModel = eng.worker_model || '';
      if (titleEl) titleEl.textContent = `Worker model — current: ${currentModel || 'session default'}`;
      const restoreMain = () => {
        menu._preserveOnRebuild = false;
        if (titleEl) titleEl.textContent = originalTitle;
        if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...items);
        if (items[0] && typeof items[0].focus === 'function') items[0].focus();
      };
      const applyModel = async (model) => {
        closeFlowNodeMenu(false);
        if (!selectedProjectId || typeof post !== 'function') return;
        const payload = { project_id: selectedProjectId, model: model || '' };
        const pinnedPairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
        if (pinnedPairId) payload.pair_id = pinnedPairId;
        const slot = {};
        const result = await post('/api/change_worker_model', payload, null, true, slot);
        projectNotes[selectedProjectId] = result && result.ok
          ? `Worker model changed to ${result.model || 'session default'} (applies to subsequent deliveries).`
          : `Change model failed: ${slot.error || lastPostError || 'unknown error'}`;
        if (typeof renderActiveOverview === 'function') renderActiveOverview();
      };
      const fallbackModels = (typeof modelRanking !== 'undefined' && Array.isArray(modelRanking))
        ? modelRanking.map((s) => String(s || '').trim()).filter((s) => /^[^\s/]+\/[^\s]+/.test(s)) : [];
      const filterInput = document.createElement('input');
      filterInput.type = 'text';
      filterInput.className = 'cockpit-flow-filter';
      filterInput.placeholder = 'Filter models…';
      if (typeof filterInput.setAttribute === 'function') filterInput.setAttribute('aria-label', 'Filter models');
      let modelEntries = [];
      const applyModelFilter = () => {
        const q = String(filterInput.value || '').trim().toLowerCase();
        for (const entry of modelEntries) entry.btn.hidden = !!q && !entry.model.toLowerCase().includes(q);
      };
      filterInput.oninput = applyModelFilter;
      const renderModelList = (models) => {
        const modelItems = [];
        modelEntries = [];
        for (const m of models) {
          const item = makeItem(m === currentModel ? `${m} (current)` : m, null,
            () => { void applyModel(m); }, m === currentModel, '',
            'Applies to subsequent Worker deliveries');
          modelEntries.push({ btn: item, model: m });
          modelItems.push(item);
        }
        modelItems.push(makeItem('Custom model…', null, async () => {
          const m = typeof window !== 'undefined' && typeof window.prompt === 'function'
            ? window.prompt('Worker model (provider/model)', currentModel || '') : null;
          if (m && m.trim()) await applyModel(m.trim());
          else restoreMain();
        }));
        if (currentModel) {
          modelItems.push(makeItem('Use session default', null, () => { void applyModel(''); }, false, '',
            'Clear the override; the Worker session’s own model applies'));
        }
        modelItems.push(makeItem('← Back', null, restoreMain));
        const children = models.length > 12 ? [filterInput, ...modelItems] : modelItems;
        if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...children);
        applyModelFilter();
        const focusTarget = models.length > 12 ? filterInput : modelItems[0];
        if (focusTarget && typeof focusTarget.focus === 'function') focusTarget.focus();
      };
      renderModelList(fallbackModels);
      // Prefer the live installed-model list when the backend provides it;
      // the allowlist remains the validation source server-side.
      try {
        const qs = new URLSearchParams();
        if (selectedProjectId) qs.set('project_id', selectedProjectId);
        const pinnedFlowPairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
        if (pinnedFlowPairId) qs.set('pair_id', pinnedFlowPairId);
        const fetched = fetch(`/api/worker_models?${qs.toString()}`, { cache: 'no-store' });
        if (fetched && typeof fetched.then === 'function') {
          fetched.then((r) => (r && r.ok ? r.json() : null)).then((data) => {
            if (!data || !Array.isArray(data.models) || !data.models.length) return;
            const menuNow = typeof $ === 'function' ? $('cockpit_flow_menu') : null;
            if (!menuNow || menuNow.hidden) return;
            if (titleEl && !String(titleEl.textContent || '').startsWith('Worker model')) return;
            renderModelList(data.models.filter((m) => typeof m === 'string' && /^[^\s/]+\/[^\s]+$/.test(m)));
          }).catch(() => {});
        }
      } catch (e) { /* fallback list already rendered */ }
    };
    items.push(makeItem('Change model…', null, showModelChoices, false, '',
      `Current Worker model: ${eng.worker_model || 'session default'} — applies to subsequent deliveries`));
  }
  const inError = !!(eng.error || eng.unresolved || (eng.recovery_open || 0) > 0 || eng.pending_detail);
  if (seat === 'planner' && eng.duplicate_prompt_sha256) {
    items.push(makeItem('Allow duplicate prompt (override)', null, () => {
      closeFlowNodeMenu(false);
      if (selectedProjectId && typeof connectionAction === 'function') {
        void connectionAction('allow_duplicate', selectedProjectId,
          'Duplicate prompt allowed', cockpitPairIdForSelected());
      }
    }, false, 'is-danger'));
  }
  if (inError && seat === 'planner' && pair.planner_kind !== 'opencode' && pair.planner_url) {
    items.push(makeItem('Close & reopen Planner tab', null, () => {
      closeFlowNodeMenu(false);
      if (selectedProjectId && typeof connectionAction === 'function') {
        void connectionAction('reopen_planner', selectedProjectId,
          'Planner tab closed and reopened', cockpitPairIdForSelected());
      }
    }, false, 'is-danger'));
  }
  if (inError) {
    if (eng.unresolved) {
      items.push(makeItem('Resume turn (revive)', 'cockpit_pause', null, false, '',
        'Guided revive: Pause at the fence, receipt-checked Deliver, then Resume this turn (two-click confirm)'));
    } else if (typeof isPairPaused === 'function' && isPairPaused(eng)) {
      items.push(makeItem('Retry · Resume turn flow', 'cockpit_pause'));
    } else if (eng.error && eng.status === 'stopped') {
      items.push(makeItem('Retry · Start fresh', 'cockpit_start'));
    } else if (eng.error && seat === 'planner') {
      items.push(makeItem('Retry · Refresh Planner', 'cockpit_refresh'));
    } else if (eng.error) {
      items.push(makeItem('Retry · Pause after current turn', 'cockpit_pause'));
    }
    if (eng.unresolved || (eng.recovery_open || 0) > 0) {
      items.push(makeItem('Review on Attention page', null, () => {
        closeFlowNodeMenu(false);
        pageView = 'attention';
        if (typeof persistUi03 === 'function') persistUi03('tb-ui03-page', 'attention');
        if (typeof renderProjectNav === 'function') renderProjectNav();
        if (typeof renderActiveOverview === 'function') renderActiveOverview();
      }));
    }
    const openRequest = (eng.recovery_requests || []).find((req) => req && req.id && (!req.status || req.status === 'open'));
    if (openRequest) {
      items.push(makeItem('Mark recovery handled', null, async () => {
        closeFlowNodeMenu(false);
        if (!selectedProjectId || typeof post !== 'function') return;
        const slot = {};
        const payload = { id: openRequest.id, project_id: selectedProjectId };
        if (pair.id) payload.pair_id = pair.id;
        const result = await post('/api/recovery_dismiss', payload, null, true, slot);
        projectNotes[selectedProjectId] = result ? 'Recovery request marked handled.'
          : `Recovery dismiss failed: ${slot.error || lastPostError || 'unknown error'}`;
        if (typeof renderActiveOverview === 'function') renderActiveOverview();
      }));
    }
  }
  if (typeof itemsEl.replaceChildren === 'function') itemsEl.replaceChildren(...items);
  else items.forEach((item) => itemsEl.append(item));
  menu.className = `cockpit-flow-menu is-pos-${index}`;
  menu._flowTrigger = trigger || null;
  if (trigger && typeof trigger.setAttribute === 'function') trigger.setAttribute('aria-expanded', 'true');
  menu.hidden = false;
  const first = items.find((item) => !item.disabled);
  if (first && typeof first.focus === 'function') first.focus();
}
function tickFlowTimer() {
  // Advance the flow timer between status polls from the last snapshot
  // base; paused/stopped snapshots carry no turnAt and stay frozen.
  // The active node's step timer ticks from its own phase base the same way.
  if (typeof document !== 'undefined' && typeof document.querySelector === 'function') {
    const nodeTimer = document.querySelector('.tb-step-timer');
    const svgEl = nodeTimer ? nodeTimer.ownerSVGElement : null;
    const ds = svgEl ? svgEl.dataset : null;
    if (nodeTimer && ds) {
      const base = Number(ds.phaseBase);
      if (Number.isFinite(base)) {
        const at = Number(ds.phaseAt);
        const elapsed = base + (at ? Math.max(0, Math.floor((Date.now() - at) / 1000)) : 0);
        nodeTimer.textContent = formatDurationHMS(elapsed);
      }
    }
  }
  const el = $('cockpit_flow_timer');
  if (!el || el.hidden || !el.dataset) return;
  const base = Number(el.dataset.turnBase);
  const at = Number(el.dataset.turnAt);
  if (!Number.isFinite(base) || !at) return;
  const elapsed = base + Math.max(0, Math.floor((Date.now() - at) / 1000));
  el.textContent = `${el.dataset.baseLabel || 'Turn'} ${formatDurationHMS(elapsed)} · ${el.dataset.phaseText || ''}`;
}
function updateCockpit() {
  const panel = $('cockpit_panel');
  if (!panel) return;
  const project = (previewProjects || []).find((entry) => entry.id === selectedProjectId) || null;
  if (!project || pageView !== 'overview') { panel.hidden = true; return; }
  // Restore the slot this project was last viewed in. A stale id (rotated
  // pair) falls back to the project's active pair below.
  if (cockpitPairId && !(project.pairs_raw || []).some((entry) => entry.id === cockpitPairId)) cockpitPairId = null;
  if (!cockpitPairId) {
    const savedPair = cockpitPairPrefs[project.id];
    if (savedPair && (project.pairs_raw || []).some((entry) => entry.id === savedPair)) cockpitPairId = savedPair;
  }
  // The cockpit follows the slot chosen in the pair selector/sidebar;
  // with none chosen it shows the project's active (current) pair.
  const pair = ((project.pairs_raw || []).find((entry) => entry.id === cockpitPairId)
    || (project.pairs_raw || []).find((entry) => entry.id === project.active_pair_id) || {});
  const eng = pairEngFor(project, pair) || {};
  panel.hidden = false;
  const titleEl = $('cockpit_title');
  if (titleEl) titleEl.textContent = formatSlotIdentity(project, pair);
  const flowTitleEl = $('cockpit_flow_title');
  if (flowTitleEl) {
    const flowTitle = flowTitleText(pair);
    if (flowTitleEl.textContent !== flowTitle) flowTitleEl.textContent = flowTitle;
    flowTitleEl.title = flowTitle;
  }
  const identity = $('cockpit_identity');
  if (identity) {
    const line = `${formatSlotIdentity(project, pair)}${(pair.id || project.active_pair_id) ? ` · ${pair.id || project.active_pair_id}` : ''}`;
    identity.textContent = line;
    identity.title = line;
  }
  // Slot switcher: the cockpit can follow any configured slot of the
  // selected project, not just the active pair. Picking a slot only
  // changes what the cockpit shows - it never starts, stops, or makes
  // that slot current.
  const slotSelect = $('cockpit_slot');
  if (slotSelect) {
    const projectGroups = (previewProjects && previewProjects.length ? previewProjects : [project]).map((proj) => {
      const pairs = (proj.pairs_raw && proj.pairs_raw.length ? proj.pairs_raw
        : [{ id: proj.active_pair_id || '', slot: proj.active_slot || 'development',
             name: proj.pair_name || 'Development', title: proj.pairTitle,
             conversation_title: proj.pairTitle, planner_url: proj.planner,
             worker_session: proj.worker }]);
      return { proj, pairs };
    }).filter((group) => group.pairs.length > 0);
    const labelFor = (proj, entry) => {
      const peng = pairEngFor(proj, entry);
      const stateText = peng
        ? (isPairPaused(peng) ? 'paused' : (peng.status || ''))
        : (pairConfigured(entry) ? 'standby' : 'not configured');
      return `${formatSlotName(entry)}${proj.id === project.id && entry.id === project.active_pair_id ? ' (current)' : ''}${stateText ? ` · ${stateText}` : ''}`;
    };
    const flatEntries = [];
    for (const group of projectGroups) {
      for (const entry of group.pairs) flatEntries.push({ proj: group.proj, entry });
    }
    if (typeof slotSelect.replaceChildren === 'function') {
      // Keep the option nodes across polls (relabel in place): replacing them
      // every ~2s closes an open native dropdown mid-selection.
      if (!slotSelect.dataset) slotSelect.dataset = {};
      const optionsKey = flatEntries.map(({ proj, entry }) => `${proj.id}:${entry.id || ''}`).join('|');
      if (slotSelect.dataset.optionsKey === optionsKey
          && slotSelect.options && slotSelect.options.length === flatEntries.length) {
        flatEntries.forEach(({ proj, entry }, index) => {
          const opt = slotSelect.options[index];
          if (opt) { opt.value = `${proj.id}:${entry.id || ''}`; opt.textContent = labelFor(proj, entry); }
        });
      } else {
        const groups = projectGroups.map(({ proj, pairs }) => {
          const groupEl = document.createElement('optgroup');
          groupEl.setAttribute('label', proj.name || 'Project');
          for (const entry of pairs) {
            const opt = document.createElement('option');
            opt.value = `${proj.id}:${entry.id || ''}`;
            opt.textContent = labelFor(proj, entry);
            groupEl.append(opt);
          }
          return groupEl;
        });
        slotSelect.replaceChildren(...groups);
        slotSelect.dataset.optionsKey = optionsKey;
      }
      slotSelect.value = `${project.id}:${pair.id || project.active_pair_id || ''}`;
    }
    slotSelect.onchange = () => {
      const raw = slotSelect.value || '';
      const colonIdx = raw.indexOf(':');
      const targetProjectId = colonIdx === -1 ? selectedProjectId : raw.slice(0, colonIdx);
      const targetPairId = colonIdx === -1 ? raw : raw.slice(colonIdx + 1);
      if (targetProjectId && targetProjectId !== selectedProjectId) {
        void selectSidebarPair(targetProjectId, targetPairId || '', 'overview');
      } else {
        cockpitPairId = targetPairId || null;
        if (targetPairId && selectedProjectId) {
          cockpitPairPrefs[selectedProjectId] = targetPairId;
          persistUi03('tb-ui03-cockpit-pairs', cockpitPairPrefs);
        }
        renderActiveOverview();
      }
    };
  }
  const countersEl = $('cockpit_counters');
  if (countersEl) {
    const counters = eng.counters || {};
    const exchanges = pair.activity && pair.activity.exchanges;
    countersEl.textContent = [
      counters.cycle_count != null ? `Cycle ${counters.cycle_count}` : null,
      counters.total_cycle_count != null ? `Total ${counters.total_cycle_count}` : null,
      counters.turn_elapsed_seconds != null ? `Turn ${formatDurationHMS(counters.turn_elapsed_seconds)}` : null,
      counters.run_elapsed_seconds != null ? `Elapsed ${formatDurationHMS(counters.run_elapsed_seconds)}` : null,
      exchanges ? `${exchanges} exchanges` : null,
      exchanges >= 150 ? 'Planner rotation due (~150 exchanges)' : null,
    ].filter(Boolean).join(' · ');
    // Same turn timer, beside the flow animation: snapshot value now,
    // then tickFlowTimer advances it locally while running/starting.
    const flowTimerEl = $('cockpit_flow_timer');
    if (flowTimerEl) {
      if (!flowTimerEl.dataset) flowTimerEl.dataset = {};
      const turnSeconds = Number(counters.turn_elapsed_seconds);
      const baseLabel = counters.turn_elapsed_seconds != null ? 'Turn'
        : counters.run_elapsed_seconds != null ? 'Elapsed' : null;
      const baseSeconds = baseLabel === 'Turn' ? turnSeconds : Number(counters.run_elapsed_seconds);
      if (baseLabel && Number.isFinite(baseSeconds)) {
        const ticking = eng.status === 'running' || eng.status === 'starting';
        flowTimerEl.dataset.turnBase = String(baseSeconds);
        flowTimerEl.dataset.turnAt = ticking ? String(Date.now()) : '';
        flowTimerEl.dataset.baseLabel = baseLabel;
        flowTimerEl.dataset.phaseText = phaseLabel(eng.phase || eng.status || '');
        flowTimerEl.hidden = false;
        flowTimerEl.textContent = `${baseLabel} ${formatDurationHMS(baseSeconds)} · ${flowTimerEl.dataset.phaseText}`;
      } else {
        flowTimerEl.hidden = true;
        flowTimerEl.dataset.turnAt = '';
      }
    }
  }
  const busyNow = !!cardBusy[project.id] || !!requestBusy;
  const startBtn = $('cockpit_start');
  if (startBtn) {
    startBtn.textContent = eng.status === 'starting' ? 'Starting…'
      : eng.status === 'running' ? 'Running' : 'Start fresh';
    startBtn.disabled = busyNow || eng.status === 'running' || eng.status === 'starting';
    startBtn.title = eng.status === 'running' || eng.status === 'starting'
      ? 'Already running — Stop or Pause to change state'
      : eng.status === 'paused'
        ? 'Start fresh — discard the paused turn position and begin a new session with a fresh Planner kickoff (evidence kept, never re-sent). Use Resume turn flow to continue the paused turn instead.'
        : 'Start fresh — new session with a fresh Planner kickoff; Cycle resets, unconfirmed deliveries kept as evidence, never re-sent';
  }
  const stopBtn = $('cockpit_stop');
  if (stopBtn) {
    stopBtn.textContent = cardBusy[project.id] && eng.status === 'running' ? 'Stopping…' : 'Stop';
    stopBtn.disabled = busyNow || !['running', 'paused', 'starting'].includes(eng.status);
    stopBtn.title = 'Stop relay transport — ends the run; afterwards use Start fresh (Resume needs a paused turn)';
  }
  updateCockpitDetails(project, eng, pair);
  updateCockpitNow(eng, pair);
  const configureBtn = $('cockpit_configure');
  if (configureBtn) {
    const configuredPair = pairConfigured(pair);
    configureBtn.textContent = configuredPair ? 'Rotate binding' : 'Configure slot';
    configureBtn.disabled = !!cardBusy[project.id] || !!requestBusy || isPairPaused(eng) || eng.status === 'starting';
    configureBtn.title = isPairPaused(eng)
      ? 'Stop or resume this pair before editing its binding'
      : `${configuredPair ? 'Rotate binding for' : 'Configure'} ${formatSlotIdentity(project, pair)}`;
  }
  const pauseBtn = $('cockpit_pause');
  if (pauseBtn) {
    const paused = isPairPaused(eng);
    const reviveArmed = !!(pauseBtn.dataset && Number(pauseBtn.dataset.reviveArmUntil || 0) > Date.now());
    pauseBtn.textContent = reviveArmed ? 'Confirm revive — pause, deliver, resume'
      : eng.unresolved && (eng.status === 'running' || paused) ? 'Resume turn (revive)'
      : paused ? 'Resume turn flow'
      : eng.status === 'running' ? 'Pause after current turn' : 'Pause unavailable';
    pauseBtn.hidden = !(eng.status === 'running' || paused);
    pauseBtn.disabled = !(eng.status === 'running' || paused) || !!cardBusy[project.id] || !!requestBusy;
    pauseBtn.title = eng.unresolved && (eng.status === 'running' || paused)
      ? 'Resume turn (revive) — Pause at the fence, receipt-checked Deliver, then Resume this exact turn; aborts safely at any failed step'
      : paused ? 'Resume turn flow — continue the remembered paused turn, no fresh kickstart; refused while a delivery is unresolved'
      : eng.status === 'running' ? 'Pause after current turn — drains to a safe boundary, then Resume continues this exact turn'
      : 'LinkGuard becomes active when this relay is running';
  }
  for (const [buttonId, action] of [['cockpit_refresh', 'refresh_planner'], ['cockpit_open', 'open_planner'], ['cockpit_verify', 'verify']]) {
    const btn = $(buttonId);
    if (btn) btn.disabled = !!cardBusy[project.id] || !!requestBusy || (action === 'verify' && eng.status === 'running');
  }
  const flowEl = $('cockpit_flow');
  if (flowEl && typeof flowEl.replaceChildren === 'function') {
    // Rebuild only when the flow's inputs change. The status poll re-renders
    // every ~2s; replacing the SVG each time restarted its orbit/stream CSS
    // animations mid-loop (measured: 4 resets in 8s).
    if (!flowEl.dataset) flowEl.dataset = {};
    const flowSig = flowSignature(project, eng);
    if (flowEl.dataset.flowSignature === flowSig) {
      // unchanged: keep the live SVG and its animation timeline
    } else if (typeof document.createElementNS === 'function') {
      flowEl.replaceChildren(buildRelayFlowSvg(project, eng));
      flowEl.dataset.flowSignature = flowSig;
      const flowMenuEl = $('cockpit_flow_menu');
      if (flowMenuEl && !flowMenuEl._preserveOnRebuild && typeof closeFlowNodeMenu === 'function') closeFlowNodeMenu(false);
    } else {
      const nodes = [];
      projectFlowStates(eng).forEach((node, index) => {
        if (index > 0) {
          const arrow = document.createElement('span');
          arrow.className = 'active-flow-arrow';
          arrow.textContent = '→';
          nodes.push(arrow);
        }
        const cell = document.createElement('div');
        cell.className = 'active-flow-node';
        if (typeof cell.setAttribute === 'function') {
          cell.setAttribute('role', 'button');
          cell.setAttribute('tabindex', '0');
          cell.setAttribute('aria-haspopup', 'menu');
          cell.setAttribute('aria-expanded', 'false');
          cell.setAttribute('data-flow-seat', index === 1 ? 'worker' : 'planner');
          cell.setAttribute('data-flow-index', String(index));
        }
        const label = document.createElement('strong');
        label.textContent = node.label;
        const state = document.createElement('span');
        state.textContent = node.state;
        cell.append(label, state);
        nodes.push(cell);
      });
      flowEl.replaceChildren(...nodes);
      flowEl.dataset.flowSignature = flowSig;
      const flowMenuEl2 = $('cockpit_flow_menu');
      if (flowMenuEl2 && !flowMenuEl2._preserveOnRebuild && typeof closeFlowNodeMenu === 'function') closeFlowNodeMenu(false);
    }
  }
  const flowCaption = $('cockpit_flow_caption');
  if (flowCaption) {
    const expected = eng.expected_speaker
      ? `${String(eng.expected_speaker).charAt(0).toUpperCase()}${String(eng.expected_speaker).slice(1)}`
      : (pendingDirectionTarget(eng) || 'unavailable');
    const detail = eng.unresolved
      ? 'Delivery unresolved — held'
      : (eng.extraction && eng.extraction !== 'Idle' ? eng.extraction : 'Relay evidence source not reported');
    flowCaption.textContent = `Expected next · ${expected} · ${detail}`;
  }
  const endpoints = $('cockpit_endpoints');
  if (endpoints && typeof endpoints.replaceChildren === 'function') {
    const obs = eng.worker_observation || {};
    const workerLabel = obs.state === 'busy' ? 'Busy' : obs.state === 'idle' ? 'Idle' : 'Unknown';
    const snapshotCurrent = Date.now() - lastStatusAt <= 6000;
    const items = [
      (() => {
        const pObs = eng.planner_observation || {};
        const pAge = pObs.observed_at ? Math.max(0, Math.round(Date.now() / 1000 - Number(pObs.observed_at))) : null;
        const pAgeText = pAge !== null ? `last checked ${recoveryAge(pAge)}` : 'not probed yet';
        if (!project.planner) {
          return { label: 'Planner', value: 'Not configured', tone: 'warning', aria: 'Planner: Not configured.' };
        }
        if (pObs.state === 'busy') {
          return { label: 'Planner', value: 'Busy', tone: 'good',
            aria: `Planner: Busy (${pAgeText}).`, title: `Planner probe: Busy · ${pAgeText}` };
        }
        if (pObs.state === 'ready') {
          return { label: 'Planner', value: 'Ready', tone: 'info',
            aria: `Planner: Ready (${pAgeText}).`, title: `Planner probe: Ready · ${pAgeText}` };
        }
        return { label: 'Planner', value: 'Configured', tone: 'info',
          aria: `Planner: Configured (${pAgeText}).`, title: `Planner configured · ${pAgeText}` };
      })(),
      { label: 'Worker', value: workerLabel,
        tone: obs.state === 'busy' ? 'good' : obs.state === 'idle' ? 'info' : 'muted',
        aria: `Worker: ${workerLabel}.` },
      { label: 'Delivery', value: projectConfidence(eng),
        tone: eng.unresolved ? 'error' : eng.pending_detail ? 'warning' : eng.last_confirmed_delivery ? 'good' : 'muted',
        aria: `Delivery: ${projectConfidence(eng)}.` },
      { label: 'Snapshot', value: snapshotCurrent ? 'Current' : 'Stale',
        tone: snapshotCurrent ? 'good' : 'warning',
        aria: `Pair snapshot: ${snapshotCurrent ? 'current' : 'stale'}.` },
    ];
    endpoints.replaceChildren(...items.map((item) => {
      const wrap = document.createElement('span');
      wrap.className = `ovx-endpoint-item ovx-endpoint-item--${item.tone}`;
      wrap.setAttribute('aria-label', item.aria);
      if (item.title) wrap.title = item.title;
      const dot = document.createElement('span');
      dot.className = 'ovx-endpoint-dot';
      dot.setAttribute('aria-hidden', 'true');
      const lab = document.createElement('span');
      lab.className = 'ovx-endpoint-label';
      lab.textContent = item.label;
      const strong = document.createElement('strong');
      strong.textContent = item.value;
      wrap.append(dot, lab, strong);
      return wrap;
    }));
  }
  const activity = $('cockpit_activity');
  if (activity && typeof activity.replaceChildren === 'function') {
    const rows = (eng.recent_activity || []).slice(0, 4);
    if (!rows.length) {
      const empty = document.createElement('div');
      empty.className = 'sub';
      empty.textContent = 'No recent activity recorded.';
      activity.replaceChildren(empty);
    } else {
      activity.replaceChildren(...rows.map((row) => {
        const wrap = document.createElement('div');
        wrap.className = 'cockpit-activity-row';
        const time = document.createElement('span');
        time.className = 'cockpit-activity-time';
        time.textContent = row.time || '';
        const kind = document.createElement('span');
        kind.className = 'cockpit-activity-kind';
        kind.textContent = row.kind || 'Event';
        const msg = document.createElement('span');
        msg.className = 'cockpit-activity-msg';
        msg.textContent = row.message || '';
        wrap.append(time, kind, msg);
        return wrap;
      }));
    }
  }
}
function updateCockpitDetails(project, eng, pair) {
  const details = $('cockpit_details');
  if (!details || typeof details.replaceChildren !== 'function') return;
  const pendingStage = (eng.pending_detail && eng.pending_detail.stage) || null;
  const lines = [
    `Active: ${projectActiveSpeaker(eng)} · Expected: ${eng.expected_speaker || 'Unknown'} · Phase: ${phaseLabel(eng.phase || '') || 'Unknown'} · Stage: ${pendingStage ? stageLabel(pendingStage) : (eng.delivery || 'Idle')} · Delivery confidence: ${projectConfidence(eng)}`,
    `Relay health: ${eng.error ? 'Error' : projectAttention(eng) ? 'Attention required' : 'Healthy'} · ${eng.unresolved ? 'Unresolved delivery' : 'No unresolved delivery'} · ${eng.recovery_open ? `Recovery: ${eng.recovery_open} action${eng.recovery_open === 1 ? '' : 's'}` : 'No recovery actions'}`,
    `Worker model: ${eng.worker_model || 'session default'}`,
  ];
  const rows = lines.map((line) => {
    const div = document.createElement('div');
    div.className = 'sub cockpit-detail-line';
    div.textContent = line;
    return div;
  });
  if (typeof liveStateDetail === 'function') {
    const liveState = liveStateDetail(project, eng);
    if (liveState) rows.push(liveState);
  }
  details.replaceChildren(...rows);
}
function closeReceiptMenu() {
  // Closes both cockpit-card menus (receipt chip + header ⋯ button).
  const menu = (typeof document !== 'undefined' && typeof document.querySelector === 'function')
    ? document.querySelector('#cockpit_now_receipt_menu') : null;
  if (menu) menu.hidden = true;
  const cardMenu = (typeof document !== 'undefined' && typeof document.querySelector === 'function')
    ? document.querySelector('#cockpit_now_card_menu') : null;
  if (cardMenu) cardMenu.hidden = true;
  const chip = typeof $ === 'function' ? $('cockpit_now_receipt') : null;
  if (chip && typeof chip.setAttribute === 'function') chip.setAttribute('aria-expanded', 'false');
  const cardBtn = typeof $ === 'function' ? $('cockpit_now_menu_btn') : null;
  if (cardBtn && typeof cardBtn.setAttribute === 'function') cardBtn.setAttribute('aria-expanded', 'false');
}
function updateCockpitNow(eng, pair) {
  const model = cockpitNowModel(eng, pair);
  const title = $('cockpit_now_title');
  if (title) title.textContent = model.title;
  const summary = $('cockpit_now_summary');
  if (summary) summary.textContent = model.summary;
  // Shared menu builder for the receipt chip and the header ⋯ button:
  // items delegate to the card's action buttons so arm/confirm semantics
  // stay in one place. Built lazily on open from the latest model.
  const buildCockpitMenuItems = () => {
    const items = [];
    const cardBtn = (label) => {
      if (typeof document.querySelectorAll !== 'function') return null;
      return [...document.querySelectorAll('#cockpit_now_actions .btn')]
        .find((b) => b.innerText.trim() === label) || null;
    };
    const delegate = (label, fallbackId) => {
      const card = cardBtn(label);
      if (card && typeof card.click === 'function') { card.click(); return true; }
      const fb = fallbackId ? $(fallbackId) : null;
      if (fb && typeof fb.click === 'function') { fb.click(); return true; }
      return false;
    };
    const menuItem = (label, className, title, handler) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = className;
      btn.textContent = label;
      if (title) btn.title = title;
      if (typeof btn.setAttribute === 'function') btn.setAttribute('role', 'menuitem');
      btn.onclick = handler;
      items.push(btn);
      return btn;
    };
    const closeThen = (fn) => () => {
      if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
      fn();
    };
    if (model.unconfigured) {
      menuItem('Configure slot', 'btn small-btn primary', 'Bind a Planner conversation and Worker session for this slot.',
        closeThen(() => delegate('Configure slot', 'cockpit_configure')));
      menuItem('Open Planner', 'btn small-btn ghost', 'Open the Planner conversation to inspect the connection.',
        closeThen(() => delegate('Open Planner', 'cockpit_open')));
    } else if (model.unresolved) {
      if (model.operationId) {
        let deliverArmed = false;
        const deliverItem = menuItem('Deliver pending payload', 'btn small-btn danger',
          'Operator override: deliver the preserved unconfirmed payload now. May duplicate if the original already arrived.',
          () => {
            if (!deliverArmed) {
              deliverArmed = true;
              deliverItem.textContent = 'Confirm delivery — may duplicate';
              return;
            }
            if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
            delegate('Deliver pending payload', null);
            delegate('Deliver pending payload', null);
          });
        menuItem('Verify receipt', 'btn small-btn ghost',
          'Read-only check of the destination for the pending receipt. Confirms if found — never resends.',
          closeThen(() => delegate('Verify receipt', null)));
      } else {
        let feedArmed = false;
        const feedItem = menuItem('Feed Worker report to Planner', 'btn small-btn primary',
          'Preserve the finished Worker report and deliver it to the Planner via the resumed relay.',
          () => {
            if (!feedArmed) {
              feedArmed = true;
              feedItem.textContent = 'Confirm feed Worker report';
              return;
            }
            if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
            delegate('Feed Worker report to Planner', null);
            delegate('Feed Worker report to Planner', null);
          });
        let discardArmed = false;
        const discardItem = menuItem('Discard awaiting report', 'btn small-btn danger',
          'Operator break-in: archive the awaiting-Worker fence as evidence and pause at the Planner boundary.',
          () => {
            if (!discardArmed) {
              discardArmed = true;
              discardItem.textContent = 'Confirm discard awaiting';
              return;
            }
            if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
            delegate('Discard awaiting report', null);
            delegate('Discard awaiting report', null);
          });
      }
      menuItem('Start fresh', 'btn small-btn primary', 'Start a new session with a fresh Planner kickoff.',
        closeThen(() => delegate('Start fresh', 'cockpit_start')));
      menuItem('Review on Attention', 'btn small-btn ghost', 'Open the Attention page for this slot’s full history.',
        closeThen(() => delegate('Review on Attention', null)));
      menuItem('Open Planner', 'btn small-btn ghost', 'Open the Planner conversation to inspect the connection.',
        closeThen(() => delegate('Open Planner', 'cockpit_open')));
    } else if (model.startable) {
      menuItem('Start fresh', 'btn small-btn primary', 'Start a new session with a fresh Planner kickoff.',
        closeThen(() => delegate('Start fresh', 'cockpit_start')));
    } else if (model.retryable) {
      menuItem('Retry now', 'btn small-btn primary', 'Break in and retry the current step immediately.',
        closeThen(() => delegate('Retry now', null)));
    } else {
      menuItem('Open Planner', 'btn small-btn ghost', 'Open the Planner conversation.',
        closeThen(() => delegate('Open Planner', 'cockpit_open')));
      menuItem('Refresh Planner', 'btn small-btn ghost', 'Reload the Planner tab and re-verify the conversation.',
        closeThen(() => delegate('Refresh Planner', 'cockpit_refresh')));
      menuItem('Verify connection', 'btn small-btn ghost', 'Verify Planner conversation and Worker session identities.',
        closeThen(() => delegate('Verify connection', 'cockpit_verify')));
    }
    menuItem('Copy Planner URL', 'btn small-btn ghost', 'Copy the Planner conversation URL for this slot.',
      closeThen(() => {
        const url = typeof selectedPlannerUrl === 'function' ? selectedPlannerUrl() : '';
        if (url && typeof copyBindingText === 'function') void copyBindingText(url, null);
        if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object'
            && typeof selectedProjectId !== 'undefined' && selectedProjectId) {
          projectNotes[selectedProjectId] = url ? 'Planner URL copied.' : 'No Planner URL configured for this slot.';
        }
      }));
    const viewLastItem = menuItem('View last message', 'btn small-btn ghost', 'Show the last confirmed message text in the card.',
      closeThen(() => { if (typeof openLastMessageViewer === 'function') openLastMessageViewer(); }));
    viewLastItem.disabled = !model.lastMessage;
    return items;
  };
  const openCockpitMenu = (menuEl, triggerEl) => {
    if (!menuEl || typeof document.createElement !== 'function') return;
    if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
    const items = buildCockpitMenuItems();
    if (typeof menuEl.replaceChildren === 'function') menuEl.replaceChildren(...items);
    else if (typeof menuEl.append === 'function') { menuEl.children = []; items.forEach((b) => menuEl.append(b)); }
    menuEl.hidden = false;
    if (triggerEl && typeof triggerEl.setAttribute === 'function') triggerEl.setAttribute('aria-expanded', 'true');
    if (items[0] && typeof items[0].focus === 'function') items[0].focus();
  };
  const receipt = $('cockpit_now_receipt');
  if (receipt) {
    receipt.hidden = !model.receipt;
    if (model.receipt) {
      receipt.textContent = model.receipt.text;
      receipt.className = `chip cockpit-now-receipt tone-${model.receipt.tone}`;
      if (typeof receipt.setAttribute === 'function') {
        receipt.setAttribute('aria-haspopup', 'menu');
        receipt.setAttribute('aria-expanded', 'false');
      }
    } else if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
    // The chip is a menu button, not a passive label: it opens the same
    // operator actions as the card below, delegating to those buttons so
    // arm/confirm semantics stay in one place. Built lazily on open from
    // the latest model closure.
    receipt.onclick = () => {
      const menu = $('cockpit_now_receipt_menu');
      if (!menu) return;
      if (!menu.hidden) { if (typeof closeReceiptMenu === 'function') closeReceiptMenu(); return; }
      openCockpitMenu(menu, receipt);
    };
  }
  const cardMenuBtn = $('cockpit_now_menu_btn');
  if (cardMenuBtn) {
    if (typeof cardMenuBtn.setAttribute === 'function') cardMenuBtn.setAttribute('aria-haspopup', 'menu');
    cardMenuBtn.onclick = () => {
      const menu = $('cockpit_now_card_menu');
      if (!menu) return;
      if (!menu.hidden) { if (typeof closeReceiptMenu === 'function') closeReceiptMenu(); return; }
      openCockpitMenu(menu, cardMenuBtn);
    };
  }
  const health = $('cockpit_now_health');
  if (health) health.textContent = model.health || '';
  const healthRow = $('cockpit_now_health_row');
  if (healthRow) healthRow.hidden = !model.health;
  const action = $('cockpit_now_action');
  if (action) action.textContent = model.action || '';
  const actionRow = $('cockpit_now_action_row');
  if (actionRow) actionRow.hidden = !model.action;
  const stuckEl = $('cockpit_now_stuck');
  if (stuckEl) stuckEl.textContent = model.stuck || '';
  const stuckRow = $('cockpit_now_stuck_row');
  if (stuckRow) stuckRow.hidden = !model.stuck;
  const next = $('cockpit_now_next');
  if (next) next.textContent = model.next || '';
  const actionsEl = $('cockpit_now_actions');
  if (actionsEl) {
    // Unresolved deliveries used to dead-end in this card (text only, no
    // way forward). Surface the operator's real options here: Start fresh
    // is the path past the fence (journal evidence kept, payload never
    // resent); the other two are inspection. Buttons delegate to the
    // quick-action buttons so disabled/busy state stays in one place,
    // and only rebuild when that state changes so focus survives polls.
    const startBtn = $('cockpit_start');
    const openBtn = $('cockpit_open');
    const startDisabled = !!(startBtn && startBtn.disabled);
    const openDisabled = !!(openBtn && openBtn.disabled);
    const configureDisabled = (() => {
      const cb = $('cockpit_configure');
      return !!(cb && cb.disabled);
    })();
    const actionsKey = model.unconfigured
      ? `unconfigured|${configureDisabled}|${openDisabled}`
      : (model.unresolved
        ? `unresolved|${model.operationId ? 'op' : 'no-op'}|${startDisabled}|${openDisabled}|${requestBusy}`
        : (model.startable ? `start|${startDisabled}`
          : (model.retryable ? `retry|${startDisabled}` : 'hidden')));
    if (actionsEl._actionsKey !== actionsKey) {
      actionsEl._actionsKey = actionsKey;
      if (model.unresolved && typeof document.createElement === 'function') {
        const makeActionButton = (label, className, title, onclick, disabled) => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = className;
          btn.textContent = label;
          btn.title = title;
          btn.disabled = !!disabled;
          btn.onclick = onclick;
          return btn;
        };
        // Operator override: deliver the preserved payload now. RelayX
        // never resends on its own — this two-step confirm is the
        // operator's explicit call, duplicate risk included (the backend
        // receipt-first check still avoids resending what provably landed).
        const postDeliverUnresolved = async () => {
          if (typeof post !== 'function' || typeof selectedProjectId === 'undefined' || !selectedProjectId) return;
          const payload = typeof pairPayload === 'function'
            ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
            : { project_id: selectedProjectId };
          if (model.operationId) payload.id = model.operationId;
          const slot = {};
          const result = await post('/api/deliver_unresolved', payload, null, true, slot);
          if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
            projectNotes[selectedProjectId] = result
              ? 'Manual delivery of the pending payload started — watch Current Activity.'
              : `Deliver pending payload failed: ${slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'unknown error'}`;
          }
          if (typeof renderActiveOverview === 'function') renderActiveOverview();
        };
        let deliverArmed = false;
        let deliverTimer = null;
        const deliverBtn = makeActionButton('Deliver pending payload', 'btn small-btn danger',
          'Operator override: deliver the preserved unconfirmed payload now. If the original already arrived without a confirmed receipt, this can duplicate the delivery. RelayX first checks read-only for a receipt and will not resend if one is proven.',
          () => {
            if (!deliverArmed) {
              deliverArmed = true;
              deliverBtn.textContent = 'Confirm delivery — may duplicate';
              if (typeof deliverBtn.setAttribute === 'function') deliverBtn.setAttribute('aria-label', 'Confirm delivery of pending payload — may duplicate if the original already arrived');
              if (typeof setTimeout === 'function') {
                deliverTimer = setTimeout(() => {
                  deliverArmed = false;
                  deliverBtn.textContent = 'Deliver pending payload';
                  if (typeof deliverBtn.setAttribute === 'function') deliverBtn.setAttribute('aria-label', 'Deliver pending payload');
                }, 5000);
              }
              return;
            }
            if (deliverTimer && typeof clearTimeout === 'function') clearTimeout(deliverTimer);
            deliverArmed = false;
            void postDeliverUnresolved();
          }, startDisabled);
        const startFreshBtn = makeActionButton('Start fresh', 'btn small-btn primary',
          'Start a new session with a fresh Planner kickoff. The unconfirmed payload is kept in the journal as evidence and is never resent.',
          () => { const b = $('cockpit_start'); if (b && typeof b.click === 'function') b.click(); }, startDisabled);
        const attentionBtn = makeActionButton('Review on Attention', 'btn small-btn ghost',
          'Open the Attention page for this slot’s full unresolved history.',
          () => {
            pageView = 'attention';
            if (typeof persistUi03 === 'function') persistUi03('tb-ui03-page', 'attention');
            if (typeof renderProjectNav === 'function') renderProjectNav();
            if (typeof renderActiveOverview === 'function') renderActiveOverview();
          }, false);
        const openPlannerBtn = makeActionButton('Open Planner', 'btn small-btn ghost',
          'Open the Planner conversation to inspect the connection before deciding.',
          () => { const b = $('cockpit_open'); if (b && typeof b.click === 'function') b.click(); }, openDisabled);
        // Receipt verification is the read-only sibling of delivery: it
        // confirms without resending when the receipt is now observable.
        const verifyBtn = makeActionButton('Verify receipt', 'btn small-btn ghost',
          'Read-only check of the destination for the pending receipt. Confirms the delivery if found — never resends, dispatches, or starts the pair.',
          async () => {
            if (typeof post !== 'function' || typeof selectedProjectId === 'undefined' || !selectedProjectId) return;
            const payload = typeof pairPayload === 'function'
              ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
              : { project_id: selectedProjectId };
            if (model.operationId) payload.id = model.operationId;
            const slot = {};
            const result = await post('/api/verify_receipt', payload, null, true, slot);
            if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
              projectNotes[selectedProjectId] = result && result.ok
                ? 'Pending receipt verified — delivery confirmed without resending.'
                : `Receipt not confirmed — fence unchanged: ${(result && (result.reason || result.error)) || slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'no receipt observed'}`;
            }
            if (typeof renderActiveOverview === 'function') renderActiveOverview();
          }, startDisabled);
        // Awaiting-worker fences carry no payload operation to deliver or
        // verify; instead offer the discard break-in for that fence.
        let feedArmed = false;
        let feedTimer = null;
        const feedBtn = makeActionButton('Feed Worker report to Planner', 'btn small-btn primary',
          'Preserve the finished Worker report: archive the awaiting fence as evidence, resume expecting the Worker, and let the relay deliver the existing report to the Planner and capture its reply.',
          () => {
            if (!feedArmed) {
              feedArmed = true;
              feedBtn.textContent = 'Confirm feed Worker report';
              if (typeof feedBtn.setAttribute === 'function') feedBtn.setAttribute('aria-label', 'Confirm feed Worker report to Planner');
              if (typeof setTimeout === 'function') {
                feedTimer = setTimeout(() => {
                  feedArmed = false;
                  feedBtn.textContent = 'Feed Worker report to Planner';
                  if (typeof feedBtn.setAttribute === 'function') feedBtn.setAttribute('aria-label', 'Feed Worker report to Planner');
                }, 5000);
              }
              return;
            }
            if (feedTimer && typeof clearTimeout === 'function') clearTimeout(feedTimer);
            feedArmed = false;
            void (async () => {
              if (typeof post !== 'function' || typeof selectedProjectId === 'undefined' || !selectedProjectId) return;
              const payload = typeof pairPayload === 'function'
                ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
                : { project_id: selectedProjectId };
              const slot = {};
              const result = await post('/api/feed_awaiting_report', payload, null, true, slot);
              if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
                projectNotes[selectedProjectId] = result && result.ok
                  ? 'Finished Worker report will be delivered to Planner by the resumed relay.'
                  : `Feed Worker report failed: ${slot.error || lastPostError || 'unknown error'}`;
              }
              if (typeof renderActiveOverview === 'function') renderActiveOverview();
            })();
          }, startDisabled);
        let discardBtn = null;
        if (!model.operationId) {
          let discardArmed = false;
          let discardTimer = null;
          discardBtn = makeActionButton('Discard awaiting report', 'btn small-btn danger',
            'Operator break-in: archive the awaiting-Worker fence as evidence and pause at the Planner boundary.',
            () => {
              if (!discardArmed) {
                discardArmed = true;
                discardBtn.textContent = 'Confirm discard awaiting';
                if (typeof discardBtn.setAttribute === 'function') discardBtn.setAttribute('aria-label', 'Confirm discard awaiting Worker report');
                if (typeof setTimeout === 'function') {
                  discardTimer = setTimeout(() => {
                    discardArmed = false;
                    discardBtn.textContent = 'Discard awaiting report';
                    if (typeof discardBtn.setAttribute === 'function') discardBtn.setAttribute('aria-label', 'Discard awaiting report');
                  }, 5000);
                }
                return;
              }
              if (discardTimer && typeof clearTimeout === 'function') clearTimeout(discardTimer);
              discardArmed = false;
              void (async () => {
                if (typeof post !== 'function' || typeof selectedProjectId === 'undefined' || !selectedProjectId) return;
                const payload = typeof pairPayload === 'function'
                  ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
                  : { project_id: selectedProjectId };
                const slot = {};
                const result = await post('/api/clear_awaiting_worker', payload, null, true, slot);
                if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
                  projectNotes[selectedProjectId] = result && result.ok
                    ? 'Awaiting Worker report discarded — pair paused at the Planner boundary.'
                    : `Discard awaiting failed: ${slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'unknown error'}`;
                }
                if (typeof renderActiveOverview === 'function') renderActiveOverview();
              })();
            }, startDisabled);
        }
        // Guided manual shift for a fenced payload: the shared revive
        // chain (also wired to the Resume button in this state).
        let reviveBtn = null;
        if (model.operationId) {
          reviveBtn = makeActionButton('Revive turn (pause \u2192 deliver \u2192 resume)', 'btn small-btn primary',
            'Guided revive: Pause at the fence (loop exits to a paused boundary; turn preserved), then Deliver pending payload (receipt-checked first, sent once), then Resume. Aborts safely at the paused/fenced state if any step fails.',
            () => { if (typeof reviveUnresolvedTurn === 'function') void reviveUnresolvedTurn(reviveBtn); }, !!requestBusy);
        }
        const actionButtons = model.operationId
          ? [reviveBtn, deliverBtn, verifyBtn, startFreshBtn, attentionBtn, openPlannerBtn]
          : [feedBtn, discardBtn, startFreshBtn, attentionBtn, openPlannerBtn];
        if (typeof actionsEl.replaceChildren === 'function') actionsEl.replaceChildren(...actionButtons);
        else if (typeof actionsEl.append === 'function') actionButtons.forEach((btn) => actionsEl.append(btn));
        actionsEl.hidden = false;
      } else if (model.unconfigured && typeof document.createElement === 'function') {
        // Unconfigured slot: the honest primary action is binding it; the
        // quick-action Start would only error server-side.
        const configureBtn2 = document.createElement('button');
        configureBtn2.type = 'button';
        configureBtn2.className = 'btn small-btn primary';
        configureBtn2.textContent = 'Configure slot';
        configureBtn2.title = 'Bind a Planner conversation and Worker session for this slot.';
        configureBtn2.disabled = configureDisabled;
        configureBtn2.onclick = () => { const b = $('cockpit_configure'); if (b && typeof b.click === 'function') b.click(); };
        if (typeof actionsEl.replaceChildren === 'function') actionsEl.replaceChildren(configureBtn2);
        else if (typeof actionsEl.append === 'function') actionsEl.append(configureBtn2);
        actionsEl.hidden = false;
      } else if (model.startable && typeof document.createElement === 'function') {
        // Stopped card used to be text-only ("Start fresh to relay again")
        // while the real button sat in the quick actions above. Mirror it
        // here, delegating to cockpit_start so state stays in one place.
        const startBtn2 = document.createElement('button');
        startBtn2.type = 'button';
        startBtn2.className = 'btn small-btn primary';
        startBtn2.textContent = 'Start fresh';
        startBtn2.title = 'Start a new session with a fresh Planner kickoff; Cycle resets, unconfirmed deliveries kept as evidence, never re-sent automatically.';
        startBtn2.disabled = startDisabled;
        startBtn2.onclick = () => { const b = $('cockpit_start'); if (b && typeof b.click === 'function') b.click(); };
        if (typeof actionsEl.replaceChildren === 'function') actionsEl.replaceChildren(startBtn2);
        else if (typeof actionsEl.append === 'function') actionsEl.append(startBtn2);
        actionsEl.hidden = false;
      } else if (model.retryable && typeof document.createElement === 'function') {
        // Operator break-in for waits/extraction: while running this
        // clears automatic deadlines/backoffs so the current step retries
        // on the next loop iteration; while paused it resumes the
        // remembered turn (extraction continues from the same position).
        const retryBtn = document.createElement('button');
        retryBtn.type = 'button';
        retryBtn.className = 'btn small-btn primary';
        retryBtn.textContent = 'Retry now';
        retryBtn.title = 'Break in and retry the current step immediately: clears automatic waits/backoffs while running, or resumes the paused turn (extraction continues) while paused.';
        retryBtn.disabled = startDisabled;
        retryBtn.onclick = async () => {
          if (typeof post !== 'function' || typeof selectedProjectId === 'undefined' || !selectedProjectId) return;
          const payload = typeof pairPayload === 'function'
            ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
            : { project_id: selectedProjectId };
          const slot = {};
          const result = await post('/api/retry_now', payload, null, true, slot);
          if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
            projectNotes[selectedProjectId] = result && result.ok
              ? 'Retry requested — the current step resumes now.'
              : `Retry now failed: ${(result && (result.error || result.status)) || slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'unknown error'}`;
          }
          if (typeof renderActiveOverview === 'function') renderActiveOverview();
        };
        if (typeof actionsEl.replaceChildren === 'function') actionsEl.replaceChildren(retryBtn);
        else if (typeof actionsEl.append === 'function') actionsEl.append(retryBtn);
        actionsEl.hidden = false;
      } else {
        if (typeof actionsEl.replaceChildren === 'function') actionsEl.replaceChildren();
        actionsEl.hidden = true;
      }
    }
  }
  // Exact preserved payload, collapsed by default: the operator should
  // be able to read precisely what Deliver pending payload would send.
  // Rebuilt only when the operation changes so an open viewer (and its
  // scroll position) survives status polls.
  const payloadEl = $('cockpit_now_payload');
  if (payloadEl) {
    const payloadKey = model.operationId && model.payloadText ? model.operationId : '';
    if ((payloadEl._payloadKey || '') !== payloadKey) {
      payloadEl._payloadKey = payloadKey;
      if (payloadKey && typeof document.createElement === 'function') {
        const details = document.createElement('details');
        details.className = 'cockpit-now-payload';
        const summary = document.createElement('summary');
        summary.textContent = `Pending payload — exact text to deliver (${model.payloadBytes ?? model.payloadText.length} bytes${model.payloadSha ? ` · sha256 ${String(model.payloadSha).slice(0, 12)}` : ''})`;
        const pre = document.createElement('pre');
        pre.className = 'payload-view';
        pre.textContent = model.payloadText;
        const copyPayloadBtn = document.createElement('button');
        copyPayloadBtn.type = 'button';
        copyPayloadBtn.className = 'btn small-btn ghost payload-copy-btn';
        copyPayloadBtn.textContent = 'Copy payload';
        copyPayloadBtn.onclick = () => {
          if (typeof copyBindingText === 'function') void copyBindingText(model.payloadText, copyPayloadBtn);
        };
        details.append(summary, pre, copyPayloadBtn);
        if (typeof payloadEl.replaceChildren === 'function') payloadEl.replaceChildren(details);
        else if (typeof payloadEl.append === 'function') payloadEl.append(details);
        payloadEl.hidden = false;
      } else {
        if (typeof payloadEl.replaceChildren === 'function') payloadEl.replaceChildren();
        payloadEl.hidden = true;
      }
    }
  }
  // Last confirmed message viewer (opened from the receipt menu or the
  // Verify & binding overflow). Same rebuild-only-on-change discipline.
  const lastMsgEl = $('cockpit_now_lastmsg');
  if (lastMsgEl) {
    const lm = model.lastMessage;
    const lmKey = lm ? `${lm.operationId || ''}|${lm.confirmedAt || ''}|${lm.text.length}` : '';
    if ((lastMsgEl._lastMsgKey || '') !== lmKey) {
      lastMsgEl._lastMsgKey = lmKey;
      if (lmKey && typeof document.createElement === 'function') {
        const dirLabel = lm.direction === 'worker_to_planner' ? 'Worker → Planner'
          : lm.direction === 'planner_to_worker' ? 'Planner → Worker'
          : lm.direction === 'terminalbot_to_planner' ? 'RelayX → Planner' : 'Message';
        const whenText = lm.confirmedAt ? ` · confirmed ${new Date(lm.confirmedAt * 1000).toLocaleString()}` : '';
        const details = document.createElement('details');
        details.className = 'cockpit-now-payload';
        const summary = document.createElement('summary');
        summary.textContent = `Last message — ${dirLabel}${whenText} (${lm.bytes} bytes${lm.sha ? ` · sha256 ${String(lm.sha).slice(0, 12)}` : ''})`;
        const pre = document.createElement('pre');
        pre.className = 'payload-view';
        pre.textContent = lm.text;
        const copyMsgBtn = document.createElement('button');
        copyMsgBtn.type = 'button';
        copyMsgBtn.className = 'btn small-btn ghost payload-copy-btn';
        copyMsgBtn.textContent = 'Copy message';
        copyMsgBtn.onclick = () => {
          if (typeof copyBindingText === 'function') void copyBindingText(lm.text, copyMsgBtn);
        };
        details.append(summary, pre, copyMsgBtn);
        if (typeof lastMsgEl.replaceChildren === 'function') lastMsgEl.replaceChildren(details);
        else if (typeof lastMsgEl.append === 'function') lastMsgEl.append(details);
        lastMsgEl.hidden = false;
      } else {
        if (typeof lastMsgEl.replaceChildren === 'function') lastMsgEl.replaceChildren();
        lastMsgEl.hidden = true;
      }
    }
  }
}
function cockpitNowModel(eng, pair) {
  const configured = !(pair && typeof pairConfigured === 'function') || pairConfigured(pair);
  const e = eng || {};
  const pending = e.pending_detail || null;
  const dir = pending ? pending.direction : null;
  const stage = pending ? pending.stage : null;
  const obs = e.worker_observation || {};
  const paused = isPairPaused(e);
  const unresolved = !!e.unresolved;
  const error = e.error ? String(e.error) : '';
  const recovery = Number(e.recovery_open) || 0;
  const expected = e.expected_speaker || null;
  const plannerWait = e.planner_wait_seconds_remaining;
  const unresolvedOperationId = (e.unresolved_detail && e.unresolved_detail.operation_id)
    || (unresolved && typeof e.unresolved === 'object' ? e.unresolved.operation_id : null) || null;
  const payloadDetail = (e.unresolved_detail && typeof e.unresolved_detail === 'object') ? e.unresolved_detail : {};
  const payloadText = unresolvedOperationId && typeof payloadDetail.text === 'string' && payloadDetail.text ? payloadDetail.text : null;
  const payloadBytes = typeof payloadDetail.payload_bytes === 'number' ? payloadDetail.payload_bytes
    : (payloadText ? payloadText.length : null);
  const payloadSha = typeof payloadDetail.payload_sha256 === 'string' ? payloadDetail.payload_sha256 : null;
  const lastMsgDetail = (e.last_message_detail && typeof e.last_message_detail === 'object') ? e.last_message_detail : null;
  const lastMessage = lastMsgDetail && typeof lastMsgDetail.text === 'string' && lastMsgDetail.text ? {
    text: lastMsgDetail.text,
    direction: lastMsgDetail.direction || null,
    operationId: lastMsgDetail.operation_id || null,
    confirmedAt: typeof lastMsgDetail.confirmed_at === 'number' ? lastMsgDetail.confirmed_at : null,
    bytes: typeof lastMsgDetail.payload_bytes === 'number' ? lastMsgDetail.payload_bytes : lastMsgDetail.text.length,
    sha: typeof lastMsgDetail.payload_sha256 === 'string' ? lastMsgDetail.payload_sha256 : null,
  } : null;
  let title = 'Relay idle';
  let summary = 'No relay operation is in progress.';
  let receipt = null;
  let next = 'Start fresh to begin a new session';
  if (!configured) {
    title = 'Slot not configured';
    summary = 'This slot has no Planner conversation or Worker session bound yet. Configure it to start relaying.';
    receipt = null;
    next = 'Configure slot → bind Planner conversation + Worker session';
  } else if (unresolved) {
    title = 'Delivery unresolved';
    summary = 'The last delivery could not be confirmed. The payload is preserved and will not be resent automatically.';
    receipt = { text: 'Unresolved', tone: 'bad' };
    next = (e.status === 'running' || e.status === 'starting')
      ? 'Pause at fence → Deliver pending payload → Resume → target responds'
      : 'Deliver pending payload → Resume → target responds · Start fresh → new session';
  } else if (paused) {
    title = 'Paused at a safe boundary';
    summary = 'No delivery is in flight. Resume continues the remembered turn; Start fresh begins a new session.';
    receipt = { text: 'Paused', tone: 'paused' };
    next = 'Resume → continue this turn · Start fresh → new session';
  } else if (e.status === 'starting') {
    title = 'Starting relay';
    summary = 'Verifying the Planner and Worker connections before the relay loop begins.';
    next = 'Admission completes → relay begins';
  } else if (e.status === 'stopped') {
    title = obs.state === 'busy' ? 'Relay stopped · Worker still running' : 'Relay stopped';
    summary = obs.state === 'busy'
      ? 'The Worker turn continues, but no relay operation is running.'
      : 'No relay operation is running.';
    next = 'Start fresh to relay again';
  } else if (pending && dir === 'planner_to_worker') {
    title = stage === 'submitting' ? 'Sending prompt to Worker'
      : stage === 'verifying' ? 'Verifying Worker receipt'
      : stage === 'preparing' ? 'Preparing Worker delivery' : 'Delivering prompt to Worker';
    summary = stage === 'verifying'
      ? 'The prompt was submitted; RelayX is checking the Worker receipt.'
      : stage === 'submitting'
        ? 'RelayX submitted the Planner prompt and is verifying the Worker receipt.'
        : 'RelayX is delivering the Planner prompt to the Worker.';
    if (obs.state === 'busy') summary += ' The Worker session is busy; the receipt is not confirmed yet.';
    receipt = { text: 'Receipt pending', tone: 'pending' };
    next = 'Confirm Worker receipt → wait for the Worker to finish';
  } else if (pending && (dir === 'worker_to_planner' || dir === 'terminalbot_to_planner')) {
    const what = dir === 'worker_to_planner' ? 'Worker report' : 'Planner request';
    title = stage === 'waiting_for_planner_ready' ? 'Waiting for Planner readiness'
      : stage === 'submitting' ? `Sending ${what} to Planner`
      : stage === 'verifying' ? 'Verifying Planner receipt' : 'Delivering message to Planner';
    summary = stage === 'waiting_for_planner_ready'
      ? `The ${what} is queued and will be submitted when the Planner composer is ready.`
      : `RelayX is submitting the ${what} to the Planner and verifying the receipt.`;
    receipt = { text: 'Receipt pending', tone: 'pending' };
    next = stage === 'waiting_for_planner_ready'
      ? 'Planner ready → submit → confirm receipt'
      : 'Confirm Planner receipt → wait for the next Planner prompt';
  } else if (obs.state === 'busy') {
    title = 'Worker executing';
    summary = 'RelayX is waiting for the Worker to finish this turn. No delivery is in flight.';
    next = 'Worker finishes → RelayX sends the report to Planner';
  } else if (expected === 'planner') {
    const plannerView = plannerObservationView(e);
    title = 'Waiting for Planner';
    summary = plannerWait != null
      ? `The Planner response window has ${formatDurationHMS(plannerWait)} remaining.`
      : plannerView.busy && plannerView.fresh ? 'ChatGPT is generating a response.'
      : plannerView.ready && plannerView.fresh ? 'ChatGPT is ready; waiting for a completed response.'
      : plannerView.known ? `Planner state is stale: last observed ${plannerView.state}, ${plannerView.ageText}.`
      : 'No Planner observation is available; waiting for the next completed message.';
    next = 'Planner replies with the next Worker prompt';
  } else if (expected === 'worker') {
    title = 'Waiting for Worker';
    summary = 'RelayX is waiting for the Worker to complete its turn.';
    next = 'Worker finishes → RelayX sends the report to Planner';
  }
  let stuck = '';
  if (unresolved) {
    const stuckParts = [];
    if (e.status === 'running' || e.status === 'starting') {
      stuckParts.push(`loop parked at fence${e.phase_elapsed_seconds != null ? ` · ${formatDurationHMS(e.phase_elapsed_seconds)}` : ''}`);
    }
    if (payloadDetail.direction) stuckParts.push(payloadDetail.direction === 'planner_to_worker' ? 'Planner → Worker' : payloadDetail.direction === 'worker_to_planner' ? 'Worker → Planner' : String(payloadDetail.direction));
    if (payloadDetail.stage) stuckParts.push(`stage ${payloadDetail.stage}`);
    if (payloadDetail.reason) stuckParts.push(String(payloadDetail.reason).slice(0, 120));
    stuckParts.push(`expected ${expected || 'unknown'}`);
    stuckParts.push(`Worker ${obs.state || 'unknown'}`);
    stuck = stuckParts.join(' · ');
  }
  const healthParts = [];
  if (unresolved) healthParts.push('Attention: unresolved delivery');
  if (error) healthParts.push(`Error: ${error}`);
  if (recovery) healthParts.push(`${recovery} Recovery action${recovery === 1 ? '' : 's'} open`);
  const health = healthParts.join(' · ');
  let action = '';
  if (unresolved) action = (e.status === 'running' || e.status === 'starting')
    ? 'Revive without losing this turn: Pause at the fence (loop exits to a paused boundary; turn, watermarks, and baselines preserved), then Deliver pending payload (receipt-checked first, sent once), then Resume. Start fresh abandons the turn instead; the payload stays as journal evidence and is never resent.'
    : 'Deliver pending payload (receipt-checked first; sent once only if not already landed), then Resume to continue this turn. Start fresh begins a new session instead; the payload stays in the journal as evidence and is never resent.';
  else if (error) action = 'Stop or Refresh Planner; check Relay Details for the exact error.';
  else if (paused) action = 'Resume to continue this turn, or Start fresh to begin a new session.';
  else if (recovery) action = 'Review the Recovery request on the Attention page.';
  return { title, summary, receipt, health, action, next, stuck, unresolved, operationId: unresolvedOperationId,
           retryable: paused || !!error,
           startable: e.status === 'stopped' && !unresolved && !paused && configured,
           unconfigured: !configured,
           payloadText, payloadBytes, payloadSha, lastMessage };
}
function updateStopAllButton() {
  const btn = $('stop_all_projects');
  if (!btn) return;
  const active = (previewProjects || []).reduce((sum, project) =>
    sum + Object.values(projectPairEngines(project)).filter((eng) =>
      ['running', 'paused', 'starting'].includes(eng.status) || isPairPaused(eng)).length, 0);
  btn.disabled = !!stopAllBusy || !!projectDraft || active === 0;
  // An armed confirmation owns the label/title until it disarms.
  if (btn.dataset && btn.dataset.armed === 'true') return;
  btn.title = active ? `Stop all ${active} active pair(s)` : 'No running pairs to stop';
}
function updateRelayNotifications() {
  const strip = $('relay_notifications');
  if (!strip) return;
  // Relay notifications are operational context: on the Configuration,
  // Help, and Projects pages they are noise/duplication (Projects cards
  // carry the per-project status scan). Hidden there, restored elsewhere.
  const hideForPage = typeof pageView !== 'undefined'
    && (pageView === 'configuration' || pageView === 'projects');
  if (hideForPage) { strip.hidden = true; return; }
  strip.hidden = false;
  const lines = [];
  for (const project of previewProjects || []) {
   for (const [pairId, eng] of Object.entries(projectPairEngines(project))) {
    const active = ['running', 'paused', 'starting'].includes(eng.status) || isPairPaused(eng);
    if (!active && !eng.unresolved && !eng.error && !(eng.recovery_open > 0)) continue;
    const pair = (project.pairs_raw || []).find((entry) => entry.id === pairId) || {};
    const slotLabel = formatSlotName(pair);
    const counters = eng.counters || {};
    // displayName already ends with the slot label for titled pairs
    // ("Bot · Development"): never print it twice.
    const pairLabelText = formatSlotIdentity(project, pair);
    const parts = [pairLabelText, phaseLabel(eng.phase || eng.status || 'Unknown')];
    const cooldownText = plannerCooldownText(eng.planner_cooldown);
    if (cooldownText) parts.push(cooldownText);
    if (eng.expected_speaker) {
      const expected = String(eng.expected_speaker);
      parts.push(`Expected ${expected.charAt(0).toUpperCase()}${expected.slice(1)}`);
    }
    const stage = (eng.pending_detail && eng.pending_detail.stage) || eng.delivery || '';
    if (stage && stage !== 'Idle') parts.push(stageLabel(stage));
    const backendOp = backendOperationLabel(eng);
    if (backendOp && backendOp !== '—') parts.push(backendOp);
    if (eng.phase_elapsed_seconds != null) parts.push(`Phase ${formatDurationHMS(eng.phase_elapsed_seconds)}`);
    const tstate = transportStateForProject(project.id);
    if (tstate && tstate !== 'Not required') parts.push(`Transport: ${tstate}`);
    if (counters.turn_elapsed_seconds != null) parts.push(`Turn ${formatDurationHMS(counters.turn_elapsed_seconds)}`);
    parts.push(`Cycle ${counters.cycle_count ?? 'Unknown'} · Total ${counters.total_cycle_count ?? 'Unknown'}`);
    if (eng.extraction && eng.extraction !== 'Idle' && eng.extraction !== backendOp) parts.push(eng.extraction);
    const lastActivity = eng.recent_activity && eng.recent_activity[0];
    if (lastActivity && lastActivity.message) {
      const lastText = String(lastActivity.message);
      parts.push(`Last: ${lastText.length > 80 ? `${lastText.slice(0, 80)}…` : lastText}`);
    }
    if (eng.unresolved) parts.push('Unresolved delivery');
    lines.push(parts.join(' · '));
   }
  }
  if (!lines.length) lines.push('No pair is running.');
  const fresh = $('relay_notifications_freshness');
  if (fresh) fresh.textContent = lastStatusNowText ? `Observed ${lastStatusNowText}` : '';
  const signature = lines.join('\n');
  if (!strip.dataset) strip.dataset = {};
  if (strip.dataset.signature === signature) return;
  strip.dataset.signature = signature;
  const container = $('relay_notification_lines');
  if (container && typeof container.replaceChildren === 'function') {
    strip.hidden = false;
    if (!strip._expandedTickerLines) strip._expandedTickerLines = new Set();
    const expandedTickerLines = strip._expandedTickerLines;
    container.replaceChildren(...lines.map((line) => {
      const row = document.createElement('div');
      // Lines re-render on every status poll as timers advance; expansion
      // is keyed by pair identity so it survives re-renders.
      const lineKey = line.split(' · ')[0].trim();
      const isExpanded = expandedTickerLines.has(lineKey);
      row.className = isExpanded ? 'relay-notification-line is-expanded' : 'relay-notification-line';
      row.textContent = line;
      // Phones clamp the line to a few rows: tap/Enter expands it in place
      // (the title attribute stays as the desktop hover fallback).
      row.title = line;
      row.tabIndex = 0;
      if (typeof row.setAttribute === 'function') {
        row.setAttribute('role', 'button');
        row.setAttribute('aria-expanded', String(isExpanded));
        row.setAttribute('aria-label', `${lineKey} status — activate to ${isExpanded ? 'collapse' : 'expand'} the full line`);
      }
      const toggleTickerLine = () => {
        const nowExpanded = !expandedTickerLines.has(lineKey);
        if (nowExpanded) expandedTickerLines.add(lineKey); else expandedTickerLines.delete(lineKey);
        row.className = nowExpanded ? 'relay-notification-line is-expanded' : 'relay-notification-line';
        if (typeof row.setAttribute === 'function') row.setAttribute('aria-expanded', String(nowExpanded));
      };
      row.onclick = toggleTickerLine;
      row.onkeydown = (event) => {
        if (event && (event.key === 'Enter' || event.key === ' ')) {
          if (typeof event.preventDefault === 'function') event.preventDefault();
          toggleTickerLine();
        }
      };
      return row;
    }));
  }
}
function renderActiveOverview() {
  const focusCapture = captureListFocus($('active_overview_list'));
  const scrollCapture = (typeof window !== 'undefined' && typeof window.scrollY === 'number') ? window.scrollY : null;
  const counts = Object.keys(pairEngineState).length
    ? aggregateProjectCounts(pairEngineState) : aggregateProjectCounts(engineState);
  const ovTitle = $('active-overview-title');
  if (ovTitle) {
    ovTitle.textContent = navView === 'all' ? 'Projects'
      : navView === 'inactive' ? 'Inactive projects'
      : navView === 'attention' ? 'Attention'
      : 'Active automation';
  }
  const firstRunBanner = $('first_run_banner');
  if (firstRunBanner) firstRunBanner.hidden = (previewProjects || []).length > 0;
  const summary = $('active_overview_summary');
  if (summary) {
    // Same wording as the header pill: only non-zero counts.
    const summaryParts = [
      counts.running ? `${counts.running} running` : null,
      counts.paused ? `${counts.paused} paused` : null,
      counts.attention ? `${counts.attention} attention` : null,
    ].filter(Boolean);
    summary.textContent = summaryParts.length ? summaryParts.join(' · ') : 'No project is active.';
    // Attention is a warning state, not neutral chrome: the summary turns
    // amber instead of staying muted/cyan when a slot needs an operator.
    if (summary.setAttribute) summary.setAttribute('data-tone', counts.attention ? 'attention' : 'none');
  }
  const sel = (previewProjects || []).find((proj) => proj.id === selectedProjectId);
  const selName = sel ? (sel.name || '') : '';
  updateRelayNotifications();
  updateCockpit();
  updateStopAllButton();
  renderProjectNav();
  const addModal = $('add_project_modal');
  if (addModal) addModal.hidden = !projectDraft;
  if (!projectDraft && configMounts['__draft__']) {
    delete configMounts['__draft__'];
    delete configMountStamps['__draft__'];
    const draftMountEl = $('add_project_mount');
    if (draftMountEl) draftMountEl.replaceChildren();
  }
  const list = $('active_overview_list');
  if (!list) return;
  // Mount the Add-project draft funnel before the empty-rows early return:
  // on Overview (and any empty filtered view) there are no project rows, but
  // the modal above still needs its form — previously this left an empty
  // "New project" shell that only worked from the Projects page.
  if (projectDraft && !configMounts['__draft__'] && typeof mountDraftConfig === 'function') {
    mountDraftConfig();
  }
  const visible = pageView === 'overview'
    ? []
    : applyProjectSearch(visibleProjectsForNav(previewProjects, projectEngineMap(), navView), searchText);
  const rows = sortProjectsForDisplay(visible, projectEngineMap(), sortMode, pinnedProjects);
  list.className = 'active-overview-list mode-' + displayMode;
  if (!rows.length) {
    // An empty filtered view must not dead-end: offer the way out inline.
    const emptyView = document.createElement('div');
    const emptyText = document.createElement('div');
    emptyText.className = 'sub';
    emptyText.textContent = 'No projects in this view.';
    const emptyActions = document.createElement('div');
    emptyActions.className = 'attention-item-actions';
    const navBtn = (label, targetPage, targetNav) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn small-btn ghost';
      btn.textContent = label;
      btn.onclick = () => {
        pageView = targetPage;
        if (typeof persistUi03 === 'function') persistUi03('tb-ui03-page', pageView);
        if (targetNav) { navView = targetNav; if (typeof persistUi03 === 'function') persistUi03('tb-ui03-nav', navView); }
        if (typeof closeSidebarMobile === 'function') closeSidebarMobile();
        if (typeof renderProjectNav === 'function') renderProjectNav();
        if (typeof renderActiveOverview === 'function') renderActiveOverview();
      };
      return btn;
    };
    if (searchText) {
      const clearBtn = document.createElement('button');
      clearBtn.type = 'button';
      clearBtn.className = 'btn small-btn ghost';
      clearBtn.textContent = 'Clear search';
      clearBtn.onclick = () => {
        searchText = '';
        const searchInput = $('project_search');
        if (searchInput) searchInput.value = '';
        renderActiveOverview();
      };
      emptyActions.append(clearBtn);
    }
    emptyActions.append(navBtn('View all projects', 'projects', 'all'));
    if (counts.attention) emptyActions.append(navBtn(`Review Attention (${counts.attention})`, 'attention', null));
    emptyView.append(emptyText, emptyActions);
    list.replaceChildren(emptyView);
    restoreListFocus(list, focusCapture);
    if (scrollCapture !== null && typeof window !== 'undefined' && typeof window.scrollTo === 'function'
        && Math.abs(window.scrollY - scrollCapture) > 1) window.scrollTo(0, scrollCapture);
    return;
  }
  const items = rows.map((project) => {
    const eng = engineState[project.id] || {};
    const counters = eng.counters || {};
    const expanded = project.id in cardExpandedPrefs ? cardExpandedPrefs[project.id]
      : (project.id === selectedProjectId || cardDefaultExpanded(eng));
    const row = document.createElement('div');
    row.className = 'active-row' + (project.id === selectedProjectId ? ' selected' : '');
    row.setAttribute('data-project-id', project.id);
    const main = document.createElement('div');
    main.className = 'active-row-main';
    const name = document.createElement('h3');
    name.className = 'active-row-title';
    name.textContent = project.name || '(unnamed project)';
    name.title = cardMetaText(project);
    const slotChip = document.createElement('span');
    slotChip.className = 'chip slot-chip';
    slotChip.textContent = project.pair_name || project.active_slot || '';
    slotChip.title = displayName(project, previewProjects);
    if (!slotChip.textContent) slotChip.hidden = true;
    const runningPairCount = projectRunningPairCount(project);
    const anyPairAttention = Object.values(projectPairEngines(project)).some((entry) => projectAttention(entry));
    const chip = document.createElement('span');
    chip.className = 'chip ' + (runningPairCount ? 'live' : isPairPaused(eng) || eng.status === 'paused' ? 'warn' : anyPairAttention ? 'bad' : '');
    chip.textContent = runningPairCount > 0 ? `${runningPairCount} running`
      : eng.status === 'starting' ? 'Starting' : (eng.status ? eng.status[0].toUpperCase() + eng.status.slice(1) : 'Unknown');
    const selChip = document.createElement('span');
    selChip.className = 'chip' + (project.id === selectedProjectId ? ' live' : '');
    selChip.textContent = project.id === selectedProjectId ? 'Selected' : 'Not selected';
    const meta = document.createElement('div');
    meta.className = 'sub';
    const configuredCount = (project.pairs_raw || []).filter((pair) => pairConfigured(pair)).length;
    meta.textContent = `Cycle ${counters.cycle_count ?? 'Unknown'} · Total ${counters.total_cycle_count ?? 'Unknown'} · Elapsed ${formatDurationHMS(counters.run_elapsed_seconds)} · Turn ${formatDurationHMS(counters.turn_elapsed_seconds)} · ${configuredCount}/${(project.pairs_raw || []).length} slots${runningPairCount > 1 ? ` · ${runningPairCount} slots running` : ''} · ${currentActivityText(project, eng)}`;
    main.append(name, slotChip, chip, selChip, meta);
    const pname = displayName(project, previewProjects);
    const busy = !!cardBusy[project.id] || requestBusy;
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'btn small-btn';
    toggle.textContent = expanded ? 'Collapse' : 'Expand';
    toggle.title = `${expanded ? 'Collapse' : 'Expand'} ${pname}`;
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.onclick = (event) => {
      event.stopPropagation();
      cardExpandedPrefs[project.id] = !expanded;
      persistUi03('tb-ui03-expanded-v2', cardExpandedPrefs);
      renderActiveOverview();
    };
    const pinBtn = document.createElement('button');
    pinBtn.type = 'button';
    pinBtn.className = 'btn small-btn';
    pinBtn.textContent = pinnedProjects[project.id] ? 'Unpin' : 'Pin';
    pinBtn.title = `${pinnedProjects[project.id] ? 'Unpin' : 'Pin'} ${pname}`;
    pinBtn.setAttribute('aria-pressed', String(!!pinnedProjects[project.id]));
    pinBtn.onclick = (event) => {
      event.stopPropagation();
      if (pinnedProjects[project.id]) delete pinnedProjects[project.id];
      else pinnedProjects[project.id] = true;
      persistUi03('tb-ui03-pins', pinnedProjects);
      renderActiveOverview();
    };
    const header = document.createElement('div');
    header.className = 'active-row-header';
    header.append(main, pinBtn, toggle);
    const body = document.createElement('div');
    body.className = 'active-row-body';
    body.className = 'active-row-body' + (expanded ? '' : ' is-collapsed');
    // --- flow (always visible) ---
    const flow = document.createElement('div');
    flow.className = 'active-flow';
    flow.setAttribute('role', 'group');
    flow.setAttribute('aria-label', `${pname} Planner to Worker to Planner flow`);
    projectFlowStates(eng).forEach((node, index) => {
      if (index > 0) {
        const arrow = document.createElement('span');
        arrow.className = 'active-flow-arrow';
        arrow.textContent = '→';
        flow.append(arrow);
      }
      const cell = document.createElement('div');
      cell.className = 'active-flow-node';
      const nodeLabel = document.createElement('strong');
      nodeLabel.textContent = node.label;
      const nodeState = document.createElement('span');
      nodeState.textContent = node.state;
      cell.append(nodeLabel, nodeState);
      flow.append(cell);
    });
    // --- one-line status scan (always): readout + relay health merged.
    // The full live-state grid and evidence lines live on Overview
    // (selected pair) — not duplicated here. ---
    const readout = document.createElement('div');
    readout.className = 'sub active-readout';
    const pendingStage = eng.pending_detail ? eng.pending_detail.stage : null;
    const healthState = eng.error ? 'Error' : projectAttention(eng) ? 'Attention required' : 'Healthy';
    const healthParts = [
      `Relay health: ${healthState}`,
      eng.error ? `Connection error: ${eng.error}` : 'Connected',
      eng.unresolved ? 'Unresolved delivery' : 'No unresolved delivery',
      eng.recovery_open ? `Recovery: ${eng.recovery_open} action${eng.recovery_open === 1 ? '' : 's'}` : 'No recovery actions',
    ];
    const pendingQuestion = eng.worker_observation && eng.worker_observation.pending_question;
    readout.textContent = `Active: ${projectActiveSpeaker(eng)} · Expected: ${eng.expected_speaker || 'Unknown'} · Phase: ${phaseLabel(eng.phase || '') || 'Unknown'} · Stage: ${pendingStage ? stageLabel(pendingStage) : (eng.delivery || 'Idle')} · Delivery confidence: ${projectConfidence(eng)}${eng.planner_wait_seconds_remaining != null ? ` · Planner wait ${formatDurationHMS(eng.planner_wait_seconds_remaining)} remaining` : ''}${pendingQuestion ? ' · Worker question pending' : ''} · ${healthParts.join(' · ')}`;
    // --- controls (always) ---
    const mk = (label, fn, disabled) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn small-btn' + (label === 'Start' ? ' primary' : '');
      btn.textContent = label;
      btn.disabled = !!disabled;
      const tip = { Start: 'Start fresh — new session + Planner kickoff; Cycle resets, paused turn position discarded',
        Pause: 'Pause after current turn — drains to a safe boundary; Resume continues this turn',
        Resume: 'Resume paused turn — continues the remembered turn, no fresh kickstart',
        Stop: 'Stop — ends the run; afterwards use Start fresh, Resume is unavailable' }[label] || label;
      btn.title = `${tip} · ${pname}`;
      btn.setAttribute('aria-label', `${label} ${pname}`);
      btn.onclick = (event) => { event.stopPropagation(); fn(); };
      return btn;
    };
    const lifecycle = document.createElement('div');
    lifecycle.className = 'active-row-actions';
    const activePairId = project.active_pair_id || null;
    lifecycle.append(mk('Start', () => startProject(project.id, activePairId), busy || eng.status === 'running' || eng.status === 'starting'));
    lifecycle.append(mk('Pause', () => pauseProject(project.id, activePairId), busy || eng.status !== 'running'));
    lifecycle.append(mk('Resume', () => resumeProject(project.id, activePairId), busy || !isPairPaused(eng)));
    lifecycle.append(mk('Stop', () => stopProject(project.id, activePairId), busy || !(['running', 'paused', 'starting'].includes(eng.status) || isPairPaused(eng))));
    const connection = document.createElement('div');
    connection.className = 'active-row-actions';
    connection.append(mk('Verify connection', () => connectionAction('verify', project.id, 'Verified', activePairId), busy));
    connection.append(mk('Open Planner', () => connectionAction('open_planner', project.id, 'Planner tab opened', activePairId), busy));
    connection.append(mk('Refresh Planner', () => connectionAction('refresh_planner', project.id, 'Planner tab refreshed', activePairId), busy));
    // --- per-slot rows: every fixed slot runs independently; unconfigured
    // slots stay visible with their Configure action (UI-04A/04B). ---
    const slotsWrap = document.createElement('div');
    slotsWrap.className = 'pair-slots';
    slotsWrap.setAttribute('aria-label', `${pname} slots`);
    const slotPairs = (project.pairs_raw && project.pairs_raw.length ? project.pairs_raw
      : [{ id: project.active_pair_id || '', slot: project.active_slot || 'development',
           name: project.pair_name || 'Development', title: project.pairTitle,
           planner_url: project.planner, worker_session: project.worker }]);
    for (const pair of slotPairs) {
      const slotConfigured = pairConfigured(pair);
      const peng = pairEngFor(project, pair) || {};
      const pPaused = isPairPaused(peng);
      const pRunning = peng.status === 'running' || peng.status === 'starting';
      const slotRow = document.createElement('div');
      slotRow.className = 'pair-slot-row' + (pair.id === project.active_pair_id ? ' current' : '')
        + (pRunning ? ' is-running' : '')
        + (pPaused ? ' is-paused' : '')
        + (projectAttention(peng) ? ' is-attention' : '');
      slotRow.setAttribute('data-project-id', project.id);
      if (pair.id) slotRow.setAttribute('data-pair-id', pair.id);
      const slotHead = document.createElement('div');
      slotHead.className = 'pair-slot-head';
      const slotTitle = document.createElement('strong');
      slotTitle.textContent = formatSlotName(pair);
      const runChip = document.createElement('span');
      runChip.className = 'chip' + (pRunning ? ' live' : pPaused ? ' warn' : projectAttention(peng) ? ' bad' : '');
      runChip.textContent = !slotConfigured ? 'Not configured'
        : peng.status === 'starting' ? 'Starting'
        : pPaused ? 'Paused'
        : peng.status === 'running' ? 'Running'
        : peng.status ? 'Stopped' : 'Stopped';
      slotHead.append(slotTitle, runChip);
      const slotActions = document.createElement('div');
      slotActions.className = 'active-row-actions';
      const mkSlot = (label, fn, disabled) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn small-btn' + (label === 'Start' ? ' primary' : '');
        btn.textContent = label;
        btn.disabled = !!disabled;
        btn.title = `${label} ${pair.name || pair.slot || 'pair'} · ${pname}`;
        btn.setAttribute('aria-label', `${label} ${pair.name || pair.slot || 'pair'} · ${pname}`);
        btn.onclick = (event) => { event.stopPropagation(); fn(); };
        return btn;
      };
      // Per-slot binding entry (UI-04A): opens the shared drawer scoped to
      // THIS slot — never a project-level button after the last row.
      const bindingBtn = document.createElement('button');
      bindingBtn.type = 'button';
      bindingBtn.className = 'btn small-btn ghost slot-binding-btn';
      bindingBtn.textContent = slotConfigured ? 'Rotate binding' : 'Configure slot';
      bindingBtn.disabled = busy || pPaused || peng.status === 'starting';
      bindingBtn.title = pPaused
        ? 'Stop or resume this pair before editing its binding'
        : `${slotConfigured ? 'Rotate binding for' : 'Configure'} ${pair.name || pair.slot || 'pair'} · ${pname}`;
      bindingBtn.setAttribute('aria-label', `${bindingBtn.textContent} ${pair.name || pair.slot || 'pair'} · ${pname}`);
      bindingBtn.onclick = (event) => {
        event.stopPropagation();
        void openBindingDrawer(project.id, pair.id || '', bindingBtn);
      };
      slotActions.append(bindingBtn);
      if (slotConfigured && pair.id && typeof selectSidebarPair === 'function') {
        const overviewBtn = document.createElement('button');
        overviewBtn.type = 'button';
        overviewBtn.className = 'btn ghost small-btn slot-overview-btn';
        overviewBtn.textContent = 'Overview';
        overviewBtn.title = `Inspect ${pair.name || pair.slot || 'pair'} · ${pname} in Overview`;
        overviewBtn.setAttribute('aria-label', `Overview ${pair.name || pair.slot || 'pair'} · ${pname}`);
        overviewBtn.onclick = (event) => {
          event.stopPropagation();
          selectSidebarPair(project.id, pair.id, 'overview');
        };
        slotActions.append(overviewBtn);
      }
      if (slotConfigured) {
        slotActions.append(mkSlot('Start', () => startProject(project.id, pair.id), busy || peng.status === 'running' || peng.status === 'starting'));
        slotActions.append(mkSlot('Pause', () => pauseProject(project.id, pair.id), busy || peng.status !== 'running'));
        slotActions.append(mkSlot('Resume', () => resumeProject(project.id, pair.id), busy || !pPaused));
        slotActions.append(mkSlot('Stop', () => stopProject(project.id, pair.id), busy || !(pRunning || pPaused)));
      }
      if (slotConfigured && pair.id !== project.active_pair_id) {
        const mkCurrent = document.createElement('button');
        mkCurrent.type = 'button';
        mkCurrent.className = 'btn small-btn';
        mkCurrent.textContent = 'Make current';
        mkCurrent.disabled = busy;
        mkCurrent.title = `Make ${pair.name || pair.slot} the current slot (other running slots keep running)`;
        mkCurrent.onclick = (event) => { event.stopPropagation(); void activatePair(project.id, pair.id, pair.name || pair.slot); };
        slotActions.append(mkCurrent);
      }
      // Endpoint summary on the slot row itself (the old Endpoints page
      // duplicated these rows): planner conversation + worker identity.
      const slotMeta = document.createElement('div');
      slotMeta.className = 'sub slot-endpoint-summary';
      slotMeta.textContent = slotConfigured
        ? `${pair.title ? `“${pair.title}”` : 'Planner configured'} · Worker ${pair.worker_title ? `“${pair.worker_title}”` : pair.worker_session ? 'linked' : 'missing'}`
        : 'Not configured yet';
      if (pair.planner_url) slotMeta.title = pair.planner_url;
      slotRow.append(slotHead, slotMeta, slotActions);
      slotsWrap.append(slotRow);
    }
    // Add-slot affordance on the card itself: the rail copy is unreachable
    // at <=1020px where the pair rail is hidden.
    const addSlotBtn = document.createElement('button');
    addSlotBtn.type = 'button';
    addSlotBtn.className = 'btn small-btn ghost';
    addSlotBtn.textContent = '+ Add slot';
    addSlotBtn.disabled = busy;
    addSlotBtn.title = `Add a custom slot to ${pname}`;
    addSlotBtn.onclick = async (event) => {
      event.stopPropagation();
      const rawName = typeof window.prompt === 'function'
        ? window.prompt(`New slot name for ${pname}:`)
        : '';
      const slotName = String(rawName || '').trim();
      if (!slotName) return;
      addSlotBtn.disabled = true;
      try {
        const res = await post('/api/projects/slot/add', { project_id: project.id, name: slotName });
        if (!res || !res.ok) return;
        const newPairId = res.pair && res.pair.id ? res.pair.id : '';
        await refresh();
        if (newPairId) void openBindingDrawer(project.id, newPairId, addSlotBtn);
      } finally {
        addSlotBtn.disabled = false;
      }
    };
    slotsWrap.append(addSlotBtn);
    // --- connected views, linked not duplicated: monitoring details
    // (live-state grid, raw IDs, evidence lines) live on Overview for
    // the selected pair. This card stays scan-and-operate: flow, one
    // status line, actions, slot rows, then a link onward. ---
    const links = document.createElement('div');
    links.className = 'active-row-actions project-links';
    const overviewLink = document.createElement('button');
    overviewLink.type = 'button';
    overviewLink.className = 'btn small-btn ghost';
    overviewLink.textContent = 'Open in Overview';
    overviewLink.title = `Monitor ${pname} in Overview (live state, flow actions, evidence)`;
    overviewLink.setAttribute('aria-label', `Open ${pname} in Overview`);
    overviewLink.onclick = (event) => {
      event.stopPropagation();
      if (typeof selectSidebarPair === 'function') void selectSidebarPair(project.id, activePairId || '', 'overview');
    };
    links.append(overviewLink);
    const bodyKids = [flow, readout, lifecycle, connection, slotsWrap, links];
    body.append(...bodyKids);
    row.append(header, body);
    row.onclick = () => { if (!projectDraft && !requestBusy && !cardBusy[project.id]) selectProject(project.id); };
    return row;
  });
  // Preserve every mounted configuration editor across poll rebuilds:
  // detach each live funnel node, then re-home it into its project's
  // fresh placeholder. Mounts are tracked per project (D1), so opening
  // one project's editor can never evict another's.
  for (const [key, node] of Object.entries(configMounts)) {
    if (key === '__draft__') continue;
    if (node && typeof node.remove === 'function') node.remove();
  }
  for (const [key, node] of Object.entries(configMounts)) {
    if (key === '__draft__') continue;
    for (const item of items) {
      const mount = findByDataConfigMount(item, key);
      if (mount) { mount.append(node); break; }
    }
  }
  list.replaceChildren(...items);
  if (projectDraft && !configMounts['__draft__']) {
    mountDraftConfig();
  }
  // UI-04A: existing-project binding edits mount in the shared drawer, not
  // inline; only the Add-project draft funnel mounts here.
  restoreListFocus(list, focusCapture);
  if (scrollCapture !== null && typeof window !== 'undefined' && typeof window.scrollTo === 'function'
      && Math.abs(window.scrollY - scrollCapture) > 1) window.scrollTo(0, scrollCapture);
}
function renderTransportPanel() {
  const ownerLine = $('transport_owner_line');
  const queueList = $('transport_queue_list');
  const outcomeLine = $('transport_outcome_line');
  if (!ownerLine || !queueList) return;
  const stale = transportIsStale({ acceptedAtMs: transportAcceptedAtMs }, Date.now());
  const t = transportSnapshot;
  if (stale || !t || t.available === false) {
    ownerLine.textContent = 'Unknown';
    const staleQueueBtn = typeof $ === 'function' ? $('cockpit_queue') : null;
    if (staleQueueBtn) {
      staleQueueBtn.textContent = 'Queue';
      if (staleQueueBtn.classList && typeof staleQueueBtn.classList.toggle === 'function') {
        staleQueueBtn.classList.toggle('danger', false);
      }
    }

    queueList.replaceChildren(Object.assign(document.createElement('span'), { className: 'sub', textContent: 'Transport status unavailable or stale.' }));
    if (outcomeLine) outcomeLine.textContent = '';
    const staleOwnerActions = $('transport_owner_actions');
    if (staleOwnerActions) staleOwnerActions.replaceChildren();
    const staleFenceLine = $('transport_fence_line');
    if (staleFenceLine) staleFenceLine.textContent = '';
    const staleMetricsLine = $('transport_metrics_line');
    if (staleMetricsLine) staleMetricsLine.textContent = '';
    return;
  }
  const byId = {};
  for (const proj of previewProjects || []) byId[proj.id] = proj;
  const rows = transportQueueRows(t, byId);
  const queueBtn = typeof $ === 'function' ? $('cockpit_queue') : null;
  if (queueBtn) {
    queueBtn.textContent = rows.pending.length ? `Queue (${rows.pending.length})` : 'Queue';
    const stuck = !!(rows.owner && (rows.owner.stage === 'terminating'
      || (rows.owner.deadline_at != null && t.snapshot_at != null && t.snapshot_at > rows.owner.deadline_at)));
    if (queueBtn.classList && typeof queueBtn.classList.toggle === 'function') {
      queueBtn.classList.toggle('danger', stuck);
    }
    queueBtn.title = stuck
      ? 'Browser transport stuck (owner terminating/overdue) — click to open queue'
      : 'Open browser transport queue';
  }
  // Operator queue overrides (confirm-arm survives re-renders via a
  // global stamp; the second click within 10s executes).
  const findEntryPair = (entry) => {
    if (!entry) return null;
    for (const proj of previewProjects || []) {
      for (const pair of proj.pairs_raw || []) {
        if ((pair.planner_url || '') === (entry.planner_url || '')
          && (pair.worker_session || '') === (entry.worker_session || '')) {
          return { projectId: proj.id, pairId: pair.id };
        }
      }
    }
    return null;
  };
  const overrideBtn = (label, armedLabel, titleText, entry, action, extra) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn small-btn danger';
    btn.textContent = label;
    btn.title = titleText;
    const pair = entry ? findEntryPair(entry)
      : (typeof selectedProjectId !== 'undefined' && selectedProjectId
        ? { projectId: selectedProjectId, pairId: typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null }
        : null);
    btn.disabled = !pair || typeof post !== 'function';
    if (!pair) btn.title = 'Pair for this queue entry not found';
    const key = `${action}:${(extra && (extra.request_id || extra.attempt_id)) || (entry && entry.request_id) || 'global'}`;
    btn.onclick = async () => {
      const arm = globalThis.__transportOverrideArm || null;
      if (!arm || arm.key !== key || Date.now() - arm.at > 10000) {
        globalThis.__transportOverrideArm = { key, at: Date.now() };
        btn.textContent = armedLabel;
        return;
      }
      globalThis.__transportOverrideArm = null;
      const payload = { project_id: pair.projectId, ...(pair.pairId ? { pair_id: pair.pairId } : {}), ...(extra || {}) };
      const slot = {};
      const result = await post(action, payload, null, true, slot);
      if (outcomeLine) {
        outcomeLine.textContent = result && result.ok
          ? (result.message || 'Queue override applied.')
          : `Queue override failed: ${slot.error || lastPostError || 'unknown error'}`;
      }
      if (typeof refresh === 'function') refresh();
    };
    return btn;
  };
  const transportPanel = $('transport_panel');
  if (transportPanel && transportPanel.classList) {
    transportPanel.classList.toggle('is-empty', !rows.owner && rows.pending.length === 0);
  }
  ownerLine.textContent = rows.owner
    ? `Current owner: ${rows.owner.name} \u00b7 ${rows.owner.operationLabel} \u00b7 ${rows.owner.stageLabel} \u00b7 ${formatDurationHMS(rows.owner.elapsedSeconds)}${rows.owner.deadline_at != null && t.snapshot_at != null ? (rows.owner.deadline_at >= t.snapshot_at ? ` \u00b7 deadline in ${formatDurationHMS(rows.owner.deadline_at - t.snapshot_at)}` : ` \u00b7 overdue ${formatDurationHMS(t.snapshot_at - rows.owner.deadline_at)}`) : ''}`
    : 'No current transport owner';
  const ownerActions = $('transport_owner_actions');
  if (ownerActions) {
    const o = rows.owner;
    const overdue = !!(o && o.deadline_at != null && t.snapshot_at != null && t.snapshot_at > o.deadline_at);
    ownerActions.replaceChildren(...(o && (o.stage === 'terminating' || overdue)
      ? [overrideBtn('Retire stuck owner', 'Confirm retire owner',
          'Operator override: retire this wedged transport owner so the queue can move',
          o, '/api/retire_transport_owner', { attempt_id: o.attempt_id || '', request_id: o.request_id || '' })]
      : []));
  }
  const fenceLine = $('transport_fence_line');
  if (fenceLine) {
    const fence = t.metrics && t.metrics.termination_fence;
    if (fence) {
      fenceLine.textContent = `Termination fence: ${fence.detail || ''}`;
      fenceLine.append(overrideBtn('Clear fence', 'Confirm clear fence',
        'Kill the fenced process group and clear the termination fence',
        null, '/api/clear_termination_fence', {}));
    } else {
      fenceLine.textContent = '';
    }
  }
  if (rows.pending.length) {
    queueList.replaceChildren(...rows.pending.map((entry) => {
      const line = document.createElement('div');
      const excessive = entry.waitSeconds != null && entry.waitSeconds >= 60;
      line.className = 'transport-queue-row' + (excessive ? ' is-excessive' : '');
      let suffix = excessive ? ' \u00b7 excessive wait' : '';
      if (entry.wait_deadline_at != null && t.snapshot_at != null) {
        const remaining = entry.wait_deadline_at - t.snapshot_at;
        suffix += remaining >= 0 ? ` \u00b7 expires in ${formatDurationHMS(remaining)}` : ' \u00b7 expired';
      }
      line.textContent = `Position ${entry.position} \u2014 ${entry.name} \u00b7 ${entry.operationLabel} \u00b7 waiting ${formatDurationHMS(entry.waitSeconds)}${suffix}`;
      line.append(overrideBtn('Cancel wait', 'Confirm cancel',
        'Operator override: cancel this queued transport wait',
        entry, '/api/cancel_transport_waiter', { request_id: entry.request_id || '' }));
      return line;
    }));
  } else {
    queueList.replaceChildren(Object.assign(document.createElement('span'), { className: 'sub', textContent: 'No projects waiting for browser transport.' }));
  }
  const metricsLine = $('transport_metrics_line');
  if (metricsLine) {
    const m = t.metrics || {};
    const executedTotal = m.executed && typeof m.executed === 'object'
      ? Object.values(m.executed).reduce((sum, value) => sum + (Number(value) || 0), 0) : 0;
    const metricParts = [];
    if (executedTotal) metricParts.push(`Executed ${executedTotal}`);
    if (m.coalesced) metricParts.push(`Coalesced ${m.coalesced}`);
    if (m.cancelled) metricParts.push(`Cancelled ${m.cancelled}`);
    if (m.expired) metricParts.push(`Expired ${m.expired}`);
    if (m.excessive_wait) metricParts.push(`Excessive waits ${m.excessive_wait}`);
    if (m.fairness_rejected) metricParts.push(`Fairness-rejected ${m.fairness_rejected}`);
    if (m.oldest_wait_seconds != null) metricParts.push(`Oldest wait ${formatDurationHMS(m.oldest_wait_seconds)}`);
    metricsLine.textContent = metricParts.join(' \u00b7 ');
  }
  if (outcomeLine) {
    const outcome = t.last_outcome;
    if (outcome) {
      const eng = engineState[outcome.project_id];
      const hist = isHistoricalOutcome(outcome, eng);
      const outcomeProject = byId[outcome.project_id] || {};
      const pname = outcomeProject.name ? displayName(outcomeProject, previewProjects) : 'Unknown project';
      outcomeLine.textContent = `Last outcome: ${transportLabel(outcome.outcome, TRANSPORT_OUTCOME_LABELS)} \u00b7 ${pname}${hist ? ' \u00b7 historical (previous generation)' : ''}${outcome.detail ? ` \u00b7 ${outcome.detail}` : ''}`;
    } else {
      outcomeLine.textContent = '';
    }
  }
}
let transportPanelHome = null;
function openTransportQueueOverlay() {
  const modal = $('transport_queue_modal');
  const body = $('transport_queue_overlay_body');
  const panel = $('transport_panel');
  if (!modal || !body || !panel) return;
  if (!transportPanelHome) {
    transportPanelHome = { parent: panel.parentNode, next: panel.nextSibling };
  }
  body.appendChild(panel);
  modal.hidden = false;
  if (typeof renderTransportPanel === 'function') renderTransportPanel();
  const closeBtn = $('transport_queue_close');
  if (closeBtn && typeof closeBtn.focus === 'function') closeBtn.focus();
}
function closeTransportQueueOverlay() {
  const modal = $('transport_queue_modal');
  const panel = $('transport_panel');
  if (panel && transportPanelHome && transportPanelHome.parent) {
    transportPanelHome.parent.insertBefore(panel, transportPanelHome.next || null);
  }
  if (modal) modal.hidden = true;
}
function closeAddProjectModal() {
  const returnFocus = addProjectReturnFocus;
  addProjectReturnFocus = null;
  projectDraft = false; projectEditing = false; dirty = false;
  delete draftEdits['__draft__'];
  delete configMounts['__draft__'];
  delete configMountStamps['__draft__'];
  const modal = $('add_project_modal');
  if (modal) modal.hidden = true;
  const mount = $('add_project_mount');
  if (mount) mount.replaceChildren();
  renderActiveOverview();
  if (returnFocus && typeof returnFocus.focus === 'function') returnFocus.focus();
}
function startAddProject() {
  if (projectDraft) {
    commitProject(null, true);
    return;
  }
  addProjectReturnFocus = (document.activeElement && document.activeElement !== document.body)
    ? document.activeElement : $('nav_add_project');
  projectDraft = true; projectEditing = true; dirty = false;
  navView = 'all';
  persistUi03('tb-ui03-nav', navView);
  draftEdits['__draft__'] = { name: '', planner_url: '', worker_session: '', auto_resume: false };
  delete sessionCache['__draft__'];
  renderProjects();
  const firstField = document.querySelector('#add_project_mount select, #add_project_mount input');
  if (firstField && typeof firstField.focus === 'function') firstField.focus();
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
  if (refreshing) return;
  refreshing = true;
  try {
    const response = await fetch('/api/status', { cache: 'no-store' });
    if (!response.ok) throw new Error(`Status request failed (${response.status})`);
    render(await response.json());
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

async function post(path, data = {}, resultTarget = null, quiet = false, errSlot = null) {
  // errSlot optionally captures THIS call's error: concurrent quiet posts
  // otherwise race on the shared lastPostError
  // and misattribute per-project failures. Single-call flows keep using
  // the global exactly as before.
  const buttons = [];
  if (!quiet) { requestBusy = true; renderProjects(); }
  buttons.forEach((button) => { button.disabled = true; });
  if (!quiet && $('message')) $('message').textContent = 'Working…';
  lastPostError = null;
  if (errSlot) errSlot.error = null;
  try {
    let response = await fetch(path, { method: 'POST', headers: {
      'Content-Type': 'application/json', 'X-CSRF-Token': csrf, 'Origin': location.origin,
    }, body: JSON.stringify(data) });
    if (response.status === 403) {
      try { csrf = (await (await fetch('/api/csrf', { cache: 'no-store' })).json()).csrf; } catch (e) {}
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
    if (path === '/api/settings' && result.ok) dirty = false;
    return result.ok ? result : null;
  } catch (error) {
    lastPostError = error instanceof TypeError
      ? `Request ${path} failed before an HTTP response (${location.origin}${path}). The server may be stopped or unreachable. Browser detail: ${error.message}`
      : `Request ${path} failed: ${error.message || error}`;
    showResult(lastPostError, resultTarget, true);
    if (errSlot) errSlot.error = lastPostError;
    return null;
  }
  finally { if (!quiet) requestBusy = false; await refresh(); }
}

const activityTabOrder = ['configuration'];
for (const [index, tabName] of activityTabOrder.entries()) {
  const tabId = `${tabName}_tab`;
  $(tabId).addEventListener('click', () => selectActivityTab(tabName, true));
  $(tabId).addEventListener('keydown', (event) => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const nextIndex = event.key === 'Home' ? 0 : event.key === 'End' ? activityTabOrder.length - 1 : Math.max(0, Math.min(activityTabOrder.length - 1, index + (event.key === 'ArrowLeft' ? -1 : 1)));
    const next = activityTabOrder[nextIndex];
    selectActivityTab(next, true);
    $(`${next}_tab`).focus();
  });
}
$('save_master').onclick = () => post('/api/settings', { master_worker_session: $('master_worker_session').value }, $('master_status'));
const startupQueueBtn = $('startup_open_queue');
if (startupQueueBtn) startupQueueBtn.onclick = () => openTransportQueueOverlay();
const opsRefreshBtn = $('ops_refresh');
if (opsRefreshBtn) opsRefreshBtn.onclick = () => { if (typeof refresh === 'function') void refresh(); };
const opsStopAllBtn = $('ops_stop_all');
if (opsStopAllBtn) opsStopAllBtn.onclick = () => {
  const titlebarStopAll = $('stop_all_projects');
  if (titlebarStopAll && typeof titlebarStopAll.click === 'function') titlebarStopAll.click();
};
const opsEmergencyBtn = $('ops_emergency_stop');
if (opsEmergencyBtn) opsEmergencyBtn.onclick = async () => {
  if (!opsEmergencyBtn.dataset) opsEmergencyBtn.dataset = {};
  const armed = Number(opsEmergencyBtn.dataset.armUntil || 0) > Date.now();
  if (!armed) {
    opsEmergencyBtn.dataset.armUntil = String(Date.now() + 10000);
    opsEmergencyBtn.textContent = 'Confirm emergency stop';
    return;
  }
  opsEmergencyBtn.dataset.armUntil = '0';
  opsEmergencyBtn.textContent = 'Emergency stop selected slot';
  const { project, pair } = typeof selectedSlotForOps === 'function' ? selectedSlotForOps() : {};
  if (!project) return;
  const payload = { project_id: project.id };
  if (pair && pair.id) payload.pair_id = pair.id;
  const slot = {};
  const result = await post('/api/emergency_stop', payload, null, true, slot);
  const line = $('operations_status_line');
  if (line) line.textContent = result && result.ok
    ? 'Emergency stop applied to the selected slot (journal hold set).'
    : `Emergency stop failed: ${slot.error || lastPostError || 'unknown error'}`;
  if (typeof refresh === 'function') await refresh();
};
const opsReleaseBtn = $('ops_release_emergency');
if (opsReleaseBtn) opsReleaseBtn.onclick = async () => {
  const { project, pair } = typeof selectedSlotForOps === 'function' ? selectedSlotForOps() : {};
  if (!project) return;
  const payload = { project_id: project.id };
  if (pair && pair.id) payload.pair_id = pair.id;
  opsReleaseBtn.disabled = true;
  const slot = {};
  const result = await post('/api/release_emergency_stop', payload, null, true, slot);
  const line = $('operations_status_line');
  if (line) line.textContent = result && result.ok
    ? 'Emergency hold released after destination checks; slot stays stopped until Start.'
    : `Release failed: ${slot.error || lastPostError || 'unknown error'}`;
  if (typeof refresh === 'function') await refresh();
};
const backgroundSubmissionToggle = $('background_submission_toggle');
if (backgroundSubmissionToggle) backgroundSubmissionToggle.onclick = async () => {
  const result = await toggleBackgroundSubmission(backgroundSubmissionToggle, post);
  const status = $('background_submission_status');
  if (status && !result.ok) status.textContent = `Save failed: ${lastPostError || 'unknown error'}`;
};
const backgroundMethodSelect = $('background_method');
if (backgroundMethodSelect) backgroundMethodSelect.onchange = () => {
  void post('/api/settings', { background_method: backgroundMethodSelect.value }, $('background_method_status'));
};
// Database management panel: setup, integrity, backup/download,
// import/export (staged; applied at the next dashboard start), repair.
// Mutating actions reuse post() (CSRF + same-origin); downloads are plain
// same-origin GET anchors. Import/VACUUM/repair require no running pairs.
function formatDatabaseBytes(value) {
  const n = Number(value) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}
function databaseActionsState(db) {
  const initialized = !!(db && db.initialized);
  const running = Number((db && db.running_count) || 0);
  return {
    initialized,
    running,
    canInit: !initialized,
    canRepair: initialized && !running,
    canVerify: initialized,
    canVacuum: initialized && !running,
    canBackup: initialized,
    canDownload: initialized,
    canImport: !running,
  };
}
function renderDatabasePanel(db) {
  if (typeof $ !== 'function') return;
  const fields = $('database_fields');
  if (!fields) return;
  const state = databaseActionsState(db);
  const counts = (db && db.counts) || {};
  const line = $('database_status_line');
  if (line) line.textContent = !state.initialized
    ? 'Database not initialized — run setup to create it (existing JSON files migrate once).'
    : `SQLite database · ${counts.journals || 0} journals · ${counts.ledgers || 0} ledgers · ${formatDatabaseBytes(db.size_bytes)}${(db && db.error) ? ` · error: ${db.error}` : ''}`;
  const migrated = db && db.migrated_at ? new Date(db.migrated_at * 1000).toLocaleString() : '—';
  const staged = (db && db.staged_import) || 'none';
  const last = (db && db.last_staged_import) || null;
  const rows = [
    ['Path', (db && db.path) || '—'],
    ['Status', state.initialized ? 'Initialized' : 'Not initialized'],
    ['Size', `${formatDatabaseBytes(db && db.size_bytes)} (WAL ${formatDatabaseBytes(db && db.wal_bytes)}, SHM ${formatDatabaseBytes(db && db.shm_bytes)})`],
    ['Journal mode', (db && db.journal_mode) || '—'],
    ['Schema version', (db && db.schema_version) != null ? String(db.schema_version) : '—'],
    ['Migrated from JSON', migrated],
    ['Settings rows', counts.settings != null ? String(counts.settings) : '—'],
    ['Staged import', staged],
    ['Last staged apply', last ? (last.applied ? `applied (${last.kind || 'import'})` : `not applied${last.rejected ? `: ${last.rejected}` : ''}`) : '—'],
    ['Running pairs', String(state.running)],
  ];
  if (typeof fields.replaceChildren === 'function') fields.replaceChildren();
  else if (Array.isArray(fields.children)) fields.children = [];
  for (const [label, value] of rows) {
    const row = document.createElement('div');
    row.className = 'sub';
    row.textContent = `${label}: ${value}`;
    fields.appendChild(row);
  }
  const setBtn = (id, mutate) => { const el = $(id); if (el) mutate(el); };
  setBtn('database_init_btn', (el) => { el.hidden = !state.canInit; el.disabled = !state.canInit; });
  setBtn('database_repair_btn', (el) => { el.hidden = !state.initialized; el.disabled = !state.canRepair; });
  setBtn('database_verify_btn', (el) => { el.disabled = !state.canVerify; });
  setBtn('database_vacuum_btn', (el) => { el.disabled = !state.canVacuum; el.title = state.initialized && state.running ? 'Stop all running pairs first' : ''; });
  setBtn('database_backup_btn', (el) => { el.disabled = !state.canBackup; });
  const setLinkEnabled = (el, enabled) => {
    if (typeof el.setAttribute === 'function') el.setAttribute('aria-disabled', String(!enabled));
    if (el.classList) el.classList.toggle('is-disabled', !enabled);
    el.tabIndex = enabled ? 0 : -1;
  };
  setBtn('database_download_link', (el) => setLinkEnabled(el, state.canDownload));
  setBtn('database_export_link', (el) => setLinkEnabled(el, state.canDownload));
  setBtn('database_import_btn', (el) => { el.disabled = !state.canImport; el.title = state.running ? 'Stop all running pairs first' : ''; });
  const backups = $('database_backups');
  if (backups) {
    if (typeof backups.replaceChildren === 'function') backups.replaceChildren();
    else if (Array.isArray(backups.children)) backups.children = [];
    const list = (db && db.backups) || [];
    if (!list.length) {
      const empty = document.createElement('div');
      empty.className = 'sub';
      empty.textContent = 'No server backups yet.';
      backups.appendChild(empty);
    }
    for (const backup of list) {
      const row = document.createElement('div');
      row.className = 'sub';
      const when = backup.modified_at ? new Date(backup.modified_at * 1000).toLocaleString() : '—';
      row.textContent = `${backup.name} · ${formatDatabaseBytes(backup.size_bytes)} · ${when} `;
      const download = document.createElement('a');
      download.textContent = 'Download';
      download.setAttribute('href', `/api/database/download?name=${encodeURIComponent(backup.name)}`);
      download.setAttribute('download', backup.name);
      row.appendChild(download);
      row.appendChild(document.createTextNode(' · '));
      const del = document.createElement('button');
      del.type = 'button';
      del.className = 'btn small-btn danger';
      del.textContent = 'Delete';
      del.onclick = () => { void databaseAction('/api/database/backup_delete', { name: backup.name }, 'Backup deleted.'); };
      row.appendChild(del);
      backups.appendChild(row);
    }
  }
}
async function refreshDatabasePanel() {
  if (typeof $ !== 'function' || !$('database_fields')) return;
  try {
    const response = await fetch('/api/database/status', { cache: 'no-store' });
    const db = await response.json();
    if (response.ok) renderDatabasePanel(db);
  } catch (e) { /* panel keeps its last rendered state */ }
}
async function databaseAction(path, payload, successText) {
  const slot = {};
  const result = await post(path, payload || {}, null, true, slot);
  const line = $('database_result');
  if (line) line.textContent = result && result.ok && !slot.error
    ? (result.message || successText)
    : `Database action failed: ${slot.error || lastPostError || 'unknown error'}`;
  await refreshDatabasePanel();
  return result;
}
async function stageDatabaseImportFile(file) {
  const line = typeof $ === 'function' ? $('database_result') : null;
  if (!file) return;
  const name = String(file.name || '').toLowerCase();
  const kind = name.endsWith('.db') ? 'database' : 'export';
  if (!name.endsWith('.db') && !name.endsWith('.json')) {
    if (line) line.textContent = 'Import failed: choose a .db database or a .json export file.';
    return;
  }
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Stage this import? It is validated now and applied at the next dashboard start, after the current database is backed up.')) return;
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = '';
  const chunk = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(offset, offset + chunk));
  }
  const encoded = typeof btoa === 'function' ? btoa(binary) : '';
  if (!encoded) { if (line) line.textContent = 'Import failed: could not encode the selected file.'; return; }
  await databaseAction('/api/database/import',
    { kind, filename: file.name, contents_b64: encoded },
    'Import staged. Restart the dashboard to apply it.');
}
if ($('database_init_btn')) $('database_init_btn').onclick = () => { void databaseAction('/api/database/init', {}, 'Database initialized.'); };
if ($('database_repair_btn')) $('database_repair_btn').onclick = () => {
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Stage a repair? At the next dashboard start the current database is preserved under backups/ and re-initialized from any frozen JSON files. Journal rows written after the JSON migration survive only in the preserved file.')) return;
  void databaseAction('/api/database/repair', {}, 'Repair staged for the next dashboard start.');
};
if ($('database_verify_btn')) $('database_verify_btn').onclick = async () => {
  const slot = {};
  const result = await post('/api/database/verify', {}, null, true, slot);
  const line = $('database_result');
  if (line) line.textContent = result && result.integrity
    ? (result.integrity.ok ? 'Integrity check passed.'
      : `Integrity check FAILED: ${(result.integrity.messages || []).join('; ')}`)
    : `Verify failed: ${slot.error || lastPostError || 'unknown error'}`;
  await refreshDatabasePanel();
};
if ($('database_vacuum_btn')) $('database_vacuum_btn').onclick = () => { void databaseAction('/api/database/vacuum', {}, 'VACUUM complete; all rows preserved.'); };
if ($('database_backup_btn')) $('database_backup_btn').onclick = () => { void databaseAction('/api/database/backup', {}, 'Backup created under runtime backups/.'); };
if ($('database_import_btn')) $('database_import_btn').onclick = () => {
  const input = $('database_import_file');
  void stageDatabaseImportFile(input && input.files ? input.files[0] : null);
};
$('save_compliance').onclick = () => post('/api/settings', { history_retention_days: $('history_retention_days').value }, $('compliance_status'));

let templateDirty = false;
let templateArmed = false;
let templateFile = null;
let templateText = '';
let templateMode = 'edit';
let templateDeleteArmed = {};
let templatePromptsLoaded = false;
const CONFIG_TABS = ['runtime', 'agents', 'models', 'data', 'templates'];
function selectConfigTab(key, persist = false) {
  const tab = CONFIG_TABS.includes(key) ? key : 'runtime';
  if (tab === 'templates' && typeof loadTemplates === 'function') loadTemplates();
  if (tab === 'agents' && typeof renderAgentCatalog === 'function') renderAgentCatalog();
  if (tab === 'models') {
    if (typeof renderModelRanking === 'function') renderModelRanking(typeof currentUiLocked === 'function' ? currentUiLocked() : false);
    if (typeof loadModelTestSessions === 'function') void loadModelTestSessions(false);
  }
  document.querySelectorAll('[data-config-tab]').forEach((button) => {
    const on = button.dataset.configTab === tab;
    button.setAttribute('aria-selected', String(on));
    button.tabIndex = on ? 0 : -1;
    button.classList.toggle('active', on);
  });
  CONFIG_TABS.forEach((name) => { const panel = $(`cfg-group-${name}`); if (panel) panel.hidden = name !== tab; });  if (persist) persistUi03('tb-ui03-cfgtab', tab);
}
document.querySelectorAll('[data-config-tab]').forEach((button, index, all) => {
  button.onclick = () => selectConfigTab(button.dataset.configTab, true);
  button.onkeydown = (event) => {
    if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return;
    event.preventDefault();
    const next = all[(index + (event.key === 'ArrowRight' ? 1 : all.length - 1)) % all.length];
    next.focus();
    selectConfigTab(next.dataset.configTab, true);
  };
});
selectConfigTab((() => { try { return localStorage.getItem('tb-ui03-cfgtab') || 'runtime'; } catch (e) { return 'runtime'; } })());

document.querySelectorAll('[data-config-go]').forEach((button) => {
  button.onclick = () => {
    const target = button.dataset.configGo;
    if (target === 'add-project') { startAddProject(); return; }
    pageView = target;
    persistUi03('tb-ui03-page', pageView);
    if (target === 'projects' && navView !== 'all') { navView = 'all'; persistUi03('tb-ui03-nav', navView); }
    renderProjectNav(); renderActiveOverview();
    if (window.scrollTo) window.scrollTo({ top: 0 });
  };
});

const TIMING_FIELDS = ['interval', 'planner_wait_timeout', 'receipt_timeout', 'early_diagnosis_seconds'];
function readTimingFields() {
  const tuning = {};
  for (const key of TIMING_FIELDS) {
    const el = $(`timing_${key}`);
    const value = el ? el.value.trim() : '';
    tuning[key] = value === '' ? null : value;
  }
  return tuning;
}
function renderTimingFields(tuning) {
  for (const key of TIMING_FIELDS) {
    const el = $(`timing_${key}`);
    if (el && document.activeElement !== el) el.value = tuning[key] ?? '';
  }
}
$('save_timing').onclick = () => post('/api/settings', { runtime_tuning: readTimingFields() }, $('timing_status'));
$('reset_timing').onclick = () => post('/api/settings', { runtime_tuning: {} }, $('timing_status'));


async function copyTemplateText(rawText, label, statusEl) {
  const target = statusEl || $('templates_status');
  try {
    if (navigator && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(String(rawText || ''));
    } else {
      const tmp = document.createElement('textarea');
      tmp.value = String(rawText || '');
      document.body.appendChild(tmp);
      tmp.select();
      document.execCommand('copy');
      tmp.remove();
    }
    if (target) target.textContent = `Copied ${label || 'template'}.`;
  } catch (err) {
    if (target) target.textContent = `Copy failed: ${err.message || err}`;
  }
}
function closeTemplateEditor(force) {
  if (!force && templateDirty && !confirm('Discard unsaved changes?')) return;
  const editor = $('cfg-template-editor');
  if (editor) editor.hidden = true;
  if (typeof document.querySelectorAll === 'function') {
    document.querySelectorAll('.template-file.is-active').forEach((node) => {
      if (node.classList) node.classList.remove('is-active');
    });
  }
  templateFile = null;
  templateMode = 'edit';
  templateDirty = false;
  templateArmed = false;
}
function openTemplateEditor(file, listEl, worker, mode) {
  if (templateDirty && !confirm('Discard unsaved changes to this template?')) return;
  templateMode = mode === 'create' ? 'create' : 'edit';
  const relPath = file.path || `${worker ? 'worker/' : ''}${file.id}.txt`;
  templateFile = { path: relPath, name: file.name || file.id || '', seat: worker ? 'worker' : 'planner', worker };
  templateText = file.text || '';
  if (typeof document.querySelectorAll === 'function') {
    document.querySelectorAll('.template-file').forEach((node) => {
      if (node.classList) node.classList.toggle('is-active', node.dataset && node.dataset.templatePath === relPath);
    });
  }
  const titleEl = $('template-editor-title');
  if (titleEl) titleEl.textContent = templateMode === 'create' ? 'New template' : 'View / Edit template';
  const pathEl = $('template_editor_path');
  if (pathEl) pathEl.textContent = templateMode === 'create' ? `prompts/${worker ? 'worker/' : ''}${templateFile.name || 'new-template'}.txt` : `prompts/${relPath}`;
  const textarea = $('template_editor_text');
  if (textarea) { textarea.value = file.text || ''; }
  templateDirty = false;
  templateArmed = false;
  const editor = $('cfg-template-editor');
  if (editor) editor.hidden = false;
  const status = $('template_editor_status');
  if (status) status.textContent = '';
  if (textarea && typeof textarea.focus === 'function') textarea.focus();
}
function renderTemplateList(listEl, entries, worker) {
  if (!listEl || typeof listEl.replaceChildren !== 'function') return;
  listEl.replaceChildren();
  if (!entries || !entries.length) {
    const empty = document.createElement('div');
    empty.className = 'sub';
    empty.textContent = 'No template files found.';
    listEl.append(empty);
    return;
  }
  for (const file of entries) {
    const relPath = file.path || `${worker ? 'worker/' : ''}${file.id}.txt`;
    const row = document.createElement('div');
    row.className = 'template-row';
    const mainBtn = document.createElement('button');
    mainBtn.type = 'button';
    mainBtn.className = 'btn small-btn ghost template-file' + (templateFile && templateFile.path === relPath ? ' is-active' : '');
    if (mainBtn.dataset) mainBtn.dataset.templatePath = relPath;
    mainBtn.textContent = file.label || file.id;
    mainBtn.title = `View / edit prompts/${relPath}`;
    mainBtn.onclick = () => openTemplateEditor(file, listEl, worker, 'edit');

    const actions = document.createElement('span');
    actions.className = 'template-row-actions';

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'btn small-btn ghost';
    copyBtn.textContent = 'Copy';
    copyBtn.title = `Copy prompts/${relPath}`;
    copyBtn.onclick = () => { void copyTemplateText(file.text, file.label || file.id, $('templates_status')); };

    const editBtn = document.createElement('button');
    editBtn.type = 'button';
    editBtn.className = 'btn small-btn ghost';
    editBtn.textContent = 'Edit';
    editBtn.title = `View / edit prompts/${relPath}`;
    editBtn.onclick = () => openTemplateEditor(file, listEl, worker, 'edit');

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'btn small-btn ghost';
    delBtn.textContent = templateDeleteArmed[relPath] ? 'Confirm?' : 'Delete';
    delBtn.title = `Delete prompts/${relPath}`;
    delBtn.onclick = async () => {
      if (!templateDeleteArmed[relPath]) {
        templateDeleteArmed[relPath] = true;
        delBtn.textContent = 'Confirm?';
        setTimeout(() => {
          if (templateDeleteArmed[relPath]) {
            delete templateDeleteArmed[relPath];
            delBtn.textContent = 'Delete';
          }
        }, 4000);
        return;
      }
      delete templateDeleteArmed[relPath];
      const slot = {};
      const result = await post('/api/prompts/delete', { path: relPath }, null, true, slot);
      const status = $('templates_status');
      if (result && result.ok && result.prompts) {
        if (status) status.textContent = `Deleted prompts/${relPath}.`;
        renderTemplateList($('templates_planner_list'), result.prompts.prompts, false);
        renderTemplateList($('templates_worker_list'), result.prompts.worker_prompts, true);
        if (templateFile && templateFile.path === relPath) closeTemplateEditor(true);
      } else if (status) {
        status.textContent = `Delete failed: ${slot.error || lastPostError || 'unknown error'}`;
      }
    };

    actions.append(copyBtn, editBtn, delBtn);
    row.append(mainBtn, actions);
    listEl.append(row);
  }
}
function loadTemplates() {
  if (!templatePromptsLoaded && typeof fetch === 'function') {
    templatePromptsLoaded = true;
    fetch('/api/prompts', { cache: 'no-store' })
      .then((r) => (r && r.ok ? r.json() : null))
      .then((data) => {
        if (!data) { templatePromptsLoaded = false; return; }
        renderTemplateList($('templates_planner_list'), data.prompts, false);
        renderTemplateList($('templates_worker_list'), data.worker_prompts, true);
        const status = $('templates_status');
        if (status) status.textContent = 'Select Copy, View/Edit, or Delete on any template.';
      })
      .catch(() => { templatePromptsLoaded = false; });
  }
}
if ($('template_add_btn')) {
  $('template_add_btn').onclick = () => {
    const nameInput = $('template_new_name');
    const seatSelect = $('template_new_seat');
    const rawName = nameInput && typeof nameInput.value === 'string' ? nameInput.value.trim() : '';
    const seat = seatSelect && seatSelect.value === 'worker' ? 'worker' : 'planner';
    if (!rawName) {
      const status = $('templates_status');
      if (status) status.textContent = 'Enter a template name first.';
      if (nameInput && typeof nameInput.focus === 'function') nameInput.focus();
      return;
    }
    const clean = rawName.replace(/\.txt$/i, '');
    openTemplateEditor(
      { id: clean, name: clean, path: `${seat === 'worker' ? 'worker/' : ''}${clean}.txt`, text: '' },
      null,
      seat === 'worker',
      'create'
    );
  };
}
if ($('template_new_name')) {
  $('template_new_name').onkeydown = (event) => {
    if (event.key === 'Enter' && $('template_add_btn')) {
      event.preventDefault();
      $('template_add_btn').click();
    }
  };
}
if ($('template_editor_text')) {
  $('template_editor_text').oninput = () => { templateDirty = true; templateArmed = false; };
}
if ($('template_editor_copy')) {
  $('template_editor_copy').onclick = () => {
    const textarea = $('template_editor_text');
    const label = templateFile ? templateFile.path : 'template';
    void copyTemplateText(textarea ? textarea.value : '', label, $('template_editor_status'));
  };
}
if ($('template_close_x')) $('template_close_x').onclick = () => closeTemplateEditor(false);
$('template_cancel').onclick = () => closeTemplateEditor(false);
if ($('cfg-template-editor')) {
  $('cfg-template-editor').onclick = (event) => {
    if (event.target === $('cfg-template-editor')) closeTemplateEditor(false);
  };
}
if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('keydown', (event) => {
    const editor = $('cfg-template-editor');
    if (event.key === 'Escape' && editor && !editor.hidden) {
      closeTemplateEditor(false);
    }
  });
}
$('template_save').onclick = async () => {
  const textarea = $('template_editor_text');
  if (!templateFile || !textarea) return;
  if (!templateArmed) {
    templateArmed = true;
    const status = $('template_editor_status');
    if (status) status.textContent = 'Click Save template again to confirm.';
    setTimeout(() => {
      templateArmed = false;
      if (status && status.textContent === 'Click Save template again to confirm.') status.textContent = '';
    }, 4000);
    return;
  }
  const isCreate = templateMode === 'create';
  const payload = isCreate
    ? { seat: templateFile.seat || 'planner', name: templateFile.name || templateFile.path, text: textarea.value }
    : { path: templateFile.path, text: textarea.value };
  const slot = {};
  const result = isCreate
    ? await post('/api/prompts/create', payload, null, true, slot)
    : await post('/api/prompts/save', payload, null, true, slot);
  const status = $('template_editor_status');
  templateArmed = false;
  if (result && result.ok) {
    if (status) status.textContent = `Saved prompts/${templateFile.path}.`;
    templateMode = 'edit';
    templateDirty = false;
    templatePromptsLoaded = false;
    agentPromptsLoaded = false;
    if (isCreate && $('template_new_name')) $('template_new_name').value = '';
    loadTemplates();
    if (result.prompts) {
      renderTemplateList($('templates_planner_list'), result.prompts.prompts, false);
      renderTemplateList($('templates_worker_list'), result.prompts.worker_prompts, true);
      renderAgentPromptList('agent_planner_prompts', result.prompts.prompts);
      renderAgentPromptList('agent_worker_prompts', result.prompts.worker_prompts);
    }
  } else if (status) {
    status.textContent = `Save failed: ${slot.error || lastPostError || 'unknown error'}`;
  }
};
$('approve_stop').onclick = () => {
  if (!selectedProjectId) {
    const status = $('master_status');
    if (status) status.textContent = 'Select a project before approving a stop.';
    return;
  }
  void post('/api/approve_stop', { project_id: selectedProjectId }, $('master_status'));
};
if ($('nav_add_project')) $('nav_add_project').onclick = () => startAddProject();
if ($('projects_add_project')) $('projects_add_project').onclick = () => startAddProject();
if ($('first_run_add')) $('first_run_add').onclick = () => startAddProject();

const sidebarSearchInput = $('sidebar_search');
if (sidebarSearchInput) sidebarSearchInput.oninput = () => {
  sidebarQuery = sidebarSearchInput.value || '';
  renderProjectNav();
};
const sidebarHiddenBtn = $('sidebar_selected_hidden');
if (sidebarHiddenBtn) sidebarHiddenBtn.onclick = () => {
  sidebarQuery = '';
  if (sidebarSearchInput) sidebarSearchInput.value = '';
  if (selectedProjectId) delete sidebarCollapsedGroups[selectedProjectId];
  renderProjectNav();
};
const mobilePairSelect = $('mobile_pair_select');
if (mobilePairSelect) mobilePairSelect.onchange = () => {
  const [projectId, pairId] = String(mobilePairSelect.value || '').split(':');
  if (projectId) void selectSidebarPair(projectId, pairId || '');
};
function selectedPlannerUrl() {
  const project = (previewProjects || []).find((entry) => entry.id === selectedProjectId) || null;
  if (!project) return '';
  const pairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
  const pairs = project.pairs_raw || [];
  const pair = pairs.find((entry) => entry.id === pairId)
    || pairs.find((entry) => entry.id === project.active_pair_id) || null;
  return (pair && pair.planner_url) || project.planner || '';
}
function openLastMessageViewer() {
  const wrap = typeof $ === 'function' ? $('cockpit_now_lastmsg') : null;
  if (!wrap || typeof wrap.querySelector !== 'function') return;
  const details = wrap.querySelector('details');
  if (details) {
    details.open = true;
    if (typeof details.scrollIntoView === 'function') details.scrollIntoView({ block: 'center' });
  }
}
function cockpitPairIdForSelected() {
  const project = (previewProjects || []).find((entry) => entry.id === selectedProjectId) || null;
  if (!project) return null;
  const pair = ((project.pairs_raw || []).find((entry) => entry.id === cockpitPairId)
    || (project.pairs_raw || []).find((entry) => entry.id === project.active_pair_id));
  return pair && pair.id ? pair.id : null;
}
const cockpitStartBtn = $('cockpit_start');
if (cockpitStartBtn) cockpitStartBtn.onclick = () => {
  if (selectedProjectId) startProject(selectedProjectId, cockpitPairIdForSelected());
};
const cockpitStopBtn = $('cockpit_stop');
if (cockpitStopBtn) cockpitStopBtn.onclick = () => {
  if (selectedProjectId) stopProject(selectedProjectId, cockpitPairIdForSelected());
};
const cockpitPauseBtn = $('cockpit_pause');
if (cockpitPauseBtn) cockpitPauseBtn.onclick = () => {
  const id = selectedProjectId;
  if (!id) return;
  const pairId = cockpitPairIdForSelected();
  const eng = engineForPairByIds(id, pairId) || {};
  // In the stuck (fenced) state this button is the Resume affordance:
  // it runs the guided revive process instead of a plain pause/resume.
  if (eng.unresolved && typeof reviveUnresolvedTurn === 'function') {
    void reviveUnresolvedTurn(cockpitPauseBtn);
  } else if (isPairPaused(eng)) resumeProject(id, pairId);
  else if (eng.status === 'running') pauseProject(id, pairId);
};
const cockpitConfigureBtn = $('cockpit_configure');
if (cockpitConfigureBtn) cockpitConfigureBtn.onclick = () => {
  const project = (previewProjects || []).find((entry) => entry.id === selectedProjectId);
  if (project) void openBindingDrawer(project.id, cockpitPairIdForSelected() || project.active_pair_id || '', cockpitConfigureBtn);
};
const cockpitRefreshBtn = $('cockpit_refresh');
if (cockpitRefreshBtn) cockpitRefreshBtn.onclick = () => {
  if (selectedProjectId) connectionAction('refresh_planner', selectedProjectId, 'Planner tab refreshed', cockpitPairIdForSelected());
};
const cockpitOpenBtn = $('cockpit_open');
if (cockpitOpenBtn) cockpitOpenBtn.onclick = () => {
  if (selectedProjectId) connectionAction('open_planner', selectedProjectId, 'Planner tab opened', cockpitPairIdForSelected());
};
const cockpitQueueBtn = $('cockpit_queue');
if (cockpitQueueBtn) cockpitQueueBtn.onclick = () => openTransportQueueOverlay();
const transportQueueCloseBtn = $('transport_queue_close');
if (transportQueueCloseBtn) transportQueueCloseBtn.onclick = () => closeTransportQueueOverlay();
const transportQueueModalEl = $('transport_queue_modal');
if (transportQueueModalEl) transportQueueModalEl.onclick = (event) => {
  if (event.target && event.target.id === 'transport_queue_modal') closeTransportQueueOverlay();
}
if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    const modal = $('transport_queue_modal');
    if (modal && !modal.hidden) closeTransportQueueOverlay();
  });
}
const cockpitVerifyBtn = $('cockpit_verify');
if (cockpitVerifyBtn) cockpitVerifyBtn.onclick = () => {
  if (selectedProjectId) connectionAction('verify', selectedProjectId, 'Verified', cockpitPairIdForSelected());
};
const cockpitCopyUrlBtn = $('cockpit_copy_url');
if (cockpitCopyUrlBtn) cockpitCopyUrlBtn.onclick = () => {
  const url = selectedPlannerUrl();
  if (url && typeof copyBindingText === 'function') void copyBindingText(url, cockpitCopyUrlBtn);
};
const cockpitViewLastBtn = $('cockpit_view_lastmsg');
if (cockpitViewLastBtn) cockpitViewLastBtn.onclick = () => { openLastMessageViewer(); };
// Flow node tap/keyboard menu: nodes are triggers only; the menu is the
// HTML popover beside the SVG and forwards to the cockpit buttons above.
const cockpitFlowEl = $('cockpit_flow');
if (cockpitFlowEl && typeof cockpitFlowEl.addEventListener === 'function') {
  const flowNodeFromEvent = (event) => {
    const target = event.target;
    return target && typeof target.closest === 'function'
      ? target.closest('[data-flow-seat]') : null;
  };
  const openFromFlowNode = (event) => {
    const node = flowNodeFromEvent(event);
    if (!node || typeof node.getAttribute !== 'function') return;
    const seat = node.getAttribute('data-flow-seat') || 'planner';
    const index = Number(node.getAttribute('data-flow-index') || 0);
    openFlowNodeMenu(seat, index, node);
  };
  cockpitFlowEl.addEventListener('click', (event) => {
    if (!flowNodeFromEvent(event)) return;
    event.stopPropagation();
    openFromFlowNode(event);
  });
  cockpitFlowEl.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    if (!flowNodeFromEvent(event)) return;
    event.preventDefault();
    openFromFlowNode(event);
  });
}
const cockpitFlowMenuEl = $('cockpit_flow_menu');
if (cockpitFlowMenuEl && typeof document.addEventListener === 'function') {
  document.addEventListener('click', (event) => {
    const menu = $('cockpit_flow_menu');
    const flow = $('cockpit_flow');
    if (!menu || menu.hidden) return;
    // A click whose handler re-rendered the menu (Change model submenu)
    // arrives here detached; not an outside click.
    if (event.target && event.target.isConnected === false) return;
    if (typeof menu.contains === 'function' && menu.contains(event.target)) return;
    if (flow && typeof flow.contains === 'function' && flow.contains(event.target)) return;
    closeFlowNodeMenu(false);
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') closeFlowNodeMenu(true);
  });
}
if (typeof document.querySelectorAll === 'function') {
  document.querySelectorAll('[data-nav-view]').forEach((btn) => {
    btn.onclick = () => {
      navView = btn.dataset.navView;
      persistUi03('tb-ui03-nav', navView);
      if (!btn.dataset.pageView) { pageView = 'projects'; persistUi03('tb-ui03-page', pageView); }
      closeSidebarMobile();
      renderProjectNav();
      renderActiveOverview();
    };
  });
}
const sidebarFoldBtn = $('sidebar_fold_toggle');
if (sidebarFoldBtn) sidebarFoldBtn.onclick = () => {
  sidebarCollapsed = !sidebarCollapsed;
  persistUi03('tb-ui03-sidebar-collapsed', sidebarCollapsed ? '1' : '0');
  renderProjectNav();
};
// Project/slot drawer collapse (persisted on desktop; opens as overlay at 1021-1280px; auto-hides <=1020px).
let pairDrawerOverlayOpen = false;
function isPairDrawerOverlayViewport() {
  return typeof window !== 'undefined' && window.matchMedia
    && window.matchMedia('(min-width: 1021px) and (max-width: 1280px)').matches;
}
function applyPairDrawerState() {
  const rail = $('pair_rail');
  const overlayMode = isPairDrawerOverlayViewport();
  if (!overlayMode) pairDrawerOverlayOpen = false;
  if (rail && rail.classList) {
    rail.classList.toggle('is-collapsed', !overlayMode && pairDrawerCollapsed);
    rail.classList.toggle('is-overlay-open', overlayMode && pairDrawerOverlayOpen);
  }
  const scrim = $('sidebar_scrim');
  const sidebar = $('console_sidebar');
  const mobileSidebarOpen = !!(sidebar && sidebar.classList && sidebar.classList.contains('is-mobile-open'));
  if (scrim && !mobileSidebarOpen) scrim.hidden = !(overlayMode && pairDrawerOverlayOpen);
  const toggle = $('pair_rail_toggle');
  if (toggle) {
    const effectivelyCollapsed = overlayMode ? !pairDrawerOverlayOpen : pairDrawerCollapsed;
    toggle.setAttribute('aria-expanded', String(!effectivelyCollapsed));
    toggle.textContent = effectivelyCollapsed ? '«' : '»';
    toggle.title = effectivelyCollapsed
      ? (overlayMode ? 'Open project drawer' : 'Expand project drawer')
      : (overlayMode ? 'Close project drawer' : 'Collapse project drawer');
  }
}
const pairRailToggleBtn = $('pair_rail_toggle');
if (pairRailToggleBtn) pairRailToggleBtn.onclick = () => {
  if (isPairDrawerOverlayViewport()) {
    pairDrawerOverlayOpen = !pairDrawerOverlayOpen;
  } else {
    pairDrawerCollapsed = !pairDrawerCollapsed;
    persistUi03('tb-ui03-pair-drawer', pairDrawerCollapsed ? '1' : '0');
  }
  applyPairDrawerState();
};
applyPairDrawerState();
if (typeof window !== 'undefined' && window.addEventListener) {
  window.addEventListener('resize', applyPairDrawerState);
}
const mobileNavToggle = $('mobile_nav_toggle');
if (mobileNavToggle) mobileNavToggle.onclick = (event) => {
  const sidebarEl = $('console_sidebar');
  if (!sidebarEl || !sidebarEl.classList) return;
  const open = sidebarEl.classList.toggle('is-mobile-open');
  mobileNavToggle.setAttribute('aria-expanded', String(!!open));
  const hint = $('mobile_nav_hint');
  if (hint) hint.textContent = open ? 'Close menu' : 'Menu';
  const scrim = $('sidebar_scrim');
  if (scrim) scrim.hidden = !open;
  if (open && event && event.detail === 0) {
    const firstBtn = sidebarEl.querySelector ? sidebarEl.querySelector('[data-nav-view], .sidebar-nav-btn') : null;
    if (firstBtn && typeof firstBtn.focus === 'function') firstBtn.focus();
  }
};
const sidebarScrim = $('sidebar_scrim');
if (sidebarScrim) sidebarScrim.onclick = () => closeSidebarMobile();
const consoleSidebarEl = $('console_sidebar');
if (consoleSidebarEl) consoleSidebarEl.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') return;
  closeSidebarMobile();
  const toggle = $('mobile_nav_toggle');
  if (toggle && typeof toggle.focus === 'function') toggle.focus();
});
if (typeof document.querySelectorAll === 'function') {
  document.querySelectorAll('[data-page-view]').forEach((btn) => {
    btn.onclick = () => {
      pageView = btn.dataset.pageView;
      persistUi03('tb-ui03-page', pageView);
      if (btn.dataset.navView) { navView = btn.dataset.navView; persistUi03('tb-ui03-nav', navView); }
      closeSidebarMobile();
      renderProjectNav();
      renderActiveOverview();
      if (pageView === 'configuration' && typeof refreshDatabasePanel === 'function') void refreshDatabasePanel();
    };
  });
}
setInterval(updateSnapshotAge, 1000);
setInterval(tickFlowTimer, 1000);
const sidebarConfigBtn = $('sidebar_configuration');
if (sidebarConfigBtn) sidebarConfigBtn.onclick = () => {
  closeSidebarMobile();
  pageView = 'configuration'; persistUi03('tb-ui03-page', pageView);
  selectActivityTab('configuration', true);
  renderProjectNav();
  if (typeof refreshDatabasePanel === 'function') void refreshDatabasePanel();
  const panel = $('configuration_section');
  if (panel && panel.scrollIntoView) panel.scrollIntoView({ block: 'start' });
};
const titlebarHome = $('titlebar_home');
if (titlebarHome) titlebarHome.onclick = () => {
  pageView = 'overview'; persistUi03('tb-ui03-page', pageView);
  renderProjectNav(); renderActiveOverview();
  if (window.scrollTo) window.scrollTo({ top: 0 });
};
const sidebarReload = $('sidebar_reload');
if (sidebarReload) sidebarReload.onclick = () => location.reload();
const statusPillBtn = $('status-pill');
if (statusPillBtn) statusPillBtn.onclick = () => {
  pageView = 'projects'; persistUi03('tb-ui03-page', pageView);
  navView = 'all'; persistUi03('tb-ui03-nav', navView);
  renderProjectNav(); renderActiveOverview();
};
const titlebarAttention = $('titlebar_attention');
if (titlebarAttention) titlebarAttention.onclick = () => {
  pageView = 'attention'; persistUi03('tb-ui03-page', pageView);
  renderProjectNav(); renderActiveOverview();
};
const topbarSearchInput = $('topbar_search');
if (topbarSearchInput) {
  topbarSearchInput.oninput = () => { topbarSearchIndex = 0; renderTopbarSearch(); };
  topbarSearchInput.onkeydown = (event) => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      if (!topbarSearchShown.length) return;
      event.preventDefault();
      const count = topbarSearchShown.length;
      topbarSearchIndex = (topbarSearchIndex + (event.key === 'ArrowDown' ? 1 : count - 1)) % count;
      renderTopbarSearch();
    } else if (event.key === 'Enter') {
      event.preventDefault();
      activateTopbarSearchItem(topbarSearchShown[Math.max(topbarSearchIndex, 0)] || null);
    } else if (event.key === 'Escape') {
      closeTopbarSearch(true);
      topbarSearchInput.blur();
    }
  };
  topbarSearchInput.onblur = () => closeTopbarSearch(false);
}
document.addEventListener('keydown', (event) => {
  if (!event || event.key !== '/' || event.metaKey || event.ctrlKey || event.altKey) return;
  const t = event.target;
  if (t && (/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName || '') || t.isContentEditable)) return;
  const drawerOverlay = $('binding_drawer_overlay');
  if (drawerOverlay && !drawerOverlay.hidden) return;
  const addModal = $('add_project_modal');
  if (addModal && !addModal.hidden) return;
  if (!topbarSearchInput) return;
  event.preventDefault();
  topbarSearchInput.focus();
  topbarSearchInput.select();
});
document.addEventListener('mousedown', (event) => {
  const wrap = $('topbar_search_wrap');
  if (wrap && event.target && !wrap.contains(event.target)) closeTopbarSearch(false);
});
const historyRefreshBtn = $('cockpit_history_refresh');
if (historyRefreshBtn) historyRefreshBtn.onclick = () => { if (typeof refresh === 'function') void refresh(); };
const configOverviewBtn = $('configuration_open_overview');
if (configOverviewBtn) configOverviewBtn.onclick = () => {
  pageView = 'overview'; persistUi03('tb-ui03-page', pageView);
  renderProjectNav(); renderActiveOverview();
  if (window.scrollTo) window.scrollTo({ top: 0 });
};
if (typeof document.addEventListener === 'function') {
  document.addEventListener('click', (event) => {
    const menu = $('cockpit_now_receipt_menu');
    if (!menu || menu.hidden) return;
    const t = event ? event.target : null;
    if (t && t.isConnected === false) return;
    if (t && typeof t.closest === 'function'
        && (t.closest('#cockpit_now_receipt') || t.closest('#cockpit_now_receipt_menu'))) return;
    if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
  });
  document.addEventListener('keydown', (event) => {
    if (event && event.key === 'Escape' && typeof closeReceiptMenu === 'function') closeReceiptMenu();
  });
  // Documented P/S shortcuts (see How to use): P pauses/resumes and S
  // stops the selected slot via the cockpit buttons. Never fires while
  // typing in a field or while a drawer/modal is open.
  document.addEventListener('keydown', (event) => {
    if (!event || event.metaKey || event.ctrlKey || event.altKey) return;
    const t = event.target;
    if (t && (/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName || '') || t.isContentEditable)) return;
    const drawerOverlay = $('binding_drawer_overlay');
    if (drawerOverlay && !drawerOverlay.hidden) return;
    const addModal = $('add_project_modal');
    if (addModal && !addModal.hidden) return;
    const key = String(event.key || '').toLowerCase();
    if (key !== 'p' && key !== 's') return;
    const btn = $(key === 'p' ? 'cockpit_pause' : 'cockpit_stop');
    if (btn && !btn.disabled && typeof btn.click === 'function') {
      event.preventDefault();
      btn.click();
    }
  });
}
if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
  const narrowMq = window.matchMedia('(max-width: 760px)');
  const syncNarrowChrome = () => {
    if (typeof renderProjectNav === 'function') renderProjectNav();
    const search = $('topbar_search');
    if (search) search.placeholder = narrowMq.matches ? 'Search…' : 'Search projects, slots, views';
  };
  syncNarrowChrome();
  if (typeof narrowMq.addEventListener === 'function') narrowMq.addEventListener('change', syncNarrowChrome);
  else if (typeof narrowMq.addListener === 'function') narrowMq.addListener(syncNarrowChrome);
}
if ($('stop_all_projects')) {
  const stopAllBtn = $('stop_all_projects');
  let stopAllArmed = false;
  let stopAllTimer = null;
  const disarmStopAll = () => {
    stopAllArmed = false;
    if (stopAllTimer) { clearTimeout(stopAllTimer); stopAllTimer = null; }
    stopAllBtn.textContent = 'Stop all';
    if (stopAllBtn.dataset) delete stopAllBtn.dataset.armed;
    updateStopAllButton();
  };
  stopAllBtn.onblur = disarmStopAll;
  stopAllBtn.onclick = async () => {
    const ids = (previewProjects || [])
      .filter((project) => Object.values(projectPairEngines(project)).some((eng) =>
        ['running', 'paused', 'starting'].includes(eng.status) || isPairPaused(eng)))
      .map((project) => project.id);
    const activePairCount = (previewProjects || []).reduce((sum, project) =>
      sum + Object.values(projectPairEngines(project)).filter((eng) =>
        ['running', 'paused', 'starting'].includes(eng.status) || isPairPaused(eng)).length, 0);
    if (!activePairCount || stopAllBusy || projectDraft) return;
    if (!stopAllArmed) {
      // First click only arms: a destructive fleet-wide stop needs a
      // deliberate second click (auto-disarms after 3 s or on blur).
      stopAllArmed = true;
      if (stopAllBtn.dataset) stopAllBtn.dataset.armed = 'true';
      stopAllBtn.textContent = `Confirm stop ${activePairCount}`;
      stopAllBtn.title = `Click again to stop ${activePairCount} active pair(s)`;
      stopAllTimer = setTimeout(disarmStopAll, 3000);
      return;
    }
    disarmStopAll();
    stopAllBusy = true;
    updateStopAllButton();
    const slot = {};
    const result = await post('/api/stop_all', {}, null, true, slot);
    stopAllBusy = false;
    if (result) {
      for (const id of ids) {
        if (!(result.failed || []).some((entry) => entry.project_id === id)) projectNotes[id] = 'Stopped.';
      }
    }
    updateStopAllButton();
    renderActiveOverview();
  };
}
if ($('add_project_close')) $('add_project_close').onclick = () => closeAddProjectModal();
if ($('add_project_modal')) $('add_project_modal').addEventListener('click', (event) => {
  if (event.target && event.target.id === 'add_project_modal') closeAddProjectModal();
});
if ($('add_project_modal')) $('add_project_modal').addEventListener('keydown', (event) => {
  if (event.key !== 'Tab') return;
  const modalCard = $('add_project_modal').querySelector('.modal-card') || $('add_project_modal');
  const focusable = [...modalCard.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])')]
    .filter((node) => node.offsetParent !== null || node === document.activeElement);
  if (!focusable.length) { event.preventDefault(); return; }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && projectDraft) closeAddProjectModal();
});
if ($('project_search')) $('project_search').addEventListener('input', (event) => { searchText = event.target.value; renderActiveOverview(); });
if ($('project_sort')) $('project_sort').addEventListener('change', (event) => { sortMode = event.target.value; persistUi03('tb-ui03-sort', sortMode); renderActiveOverview(); });
document.querySelectorAll('[data-display-mode]').forEach((btn) => {
  btn.onclick = () => {
    displayMode = btn.dataset.displayMode;
    persistUi03('tb-ui03-mode', displayMode);
    renderProjectNav();
    renderActiveOverview();
  };
});
const bulkFoldProjects = (expanded) => {
  for (const proj of visibleProjectsForNav(previewProjects, projectEngineMap(), navView)) {
    cardExpandedPrefs[proj.id] = expanded;
  }
  persistUi03('tb-ui03-expanded-v2', cardExpandedPrefs);
  renderActiveOverview();
};
if ($('expand_all_projects')) $('expand_all_projects').onclick = () => bulkFoldProjects(true);
if ($('fold_all_projects')) $('fold_all_projects').onclick = () => bulkFoldProjects(false);
(async () => {
  try { csrf = (await (await fetch('/api/csrf', { cache: 'no-store' })).json()).csrf; }
  catch (error) { $('errors').textContent = String(error); }
  loadDevProjects().then(() => renderProjects());
  let failures = 0;
  let delay = 2000;
  const poll = async () => {
    // Skip the fetch while hidden (as before); the visibility handler
    // refreshes immediately on return.
    if (!document.hidden) {
      await refresh();
      const healthy = $('health_state').textContent !== 'Error';
      failures = healthy ? 0 : failures + 1;
      // Back off while the server is unreachable instead of hammering it
      // every 2 s; the error banner already shows the retry delay.
      delay = healthy ? 2000 : Math.min(30000, 2000 * Math.pow(2, Math.min(failures, 4)));
      if (!healthy) $('errors').textContent += ` · Retrying in ${Math.round(delay / 1000)}s.`;
    }
    setTimeout(poll, delay);
  };
  await poll();
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
})();
(function () {
  var seg = document.getElementById('theme_seg');
  if (!seg) return;
  var apply = function (mode) {
    try { window.localStorage.setItem('tb-theme', mode); } catch (e) {}
    document.documentElement.dataset.theme = mode;
    seg.querySelectorAll('button').forEach(function (button) {
      button.setAttribute('aria-pressed', String(button.dataset.theme === mode));
    });
  };
  seg.addEventListener('click', function (event) {
    var button = event.target.closest('button');
    if (!button) return;
    event.preventDefault();
    apply(button.dataset.theme);
  });
  apply(document.documentElement.dataset.theme || 'auto');
})();
(function () {
  /* Mirror the hero's computed display phase in the status pill. */
  var pill = document.getElementById('status-pill');
  var pillText = document.getElementById('status-pill-text');
  var pillPhase = document.getElementById('status-pill-phase');
  if (!pill || !pillText || !pillPhase || typeof render !== 'function') return;
  var strip = document.getElementById('errors_strip');
  var originalRender = render;
  window.render = function (data) {
    originalRender(data);
    // Drive the pill from server state, not rendered operator text, so a
    // mid-update render failure cannot leave pill and body disagreeing.
    var engineMap = (data && data.engines) || {};
    var pairMap = (data && data.pair_engines && Object.keys(data.pair_engines).length) ? data.pair_engines : null;
    var runningCount = 0, pausedCount = 0, attentionCount = 0;
    Object.values(pairMap || engineMap).forEach(function (eng) {
      if (eng && eng.status === 'running') runningCount += 1;
      else if (eng && (eng.status === 'paused' || eng.phase === 'paused' || (eng.counters && eng.counters.paused))) pausedCount += 1;
      if (eng && (eng.error || eng.unresolved || (eng.recovery_open || 0) > 0)) attentionCount += 1;
    });
    var modeText = attentionCount ? 'Attention required'
      : runningCount ? 'Running'
      : pausedCount ? 'Paused'
      : 'Stopped';
    pill.classList.toggle('running', modeText === 'Running');
    pill.classList.toggle('starting', modeText === 'Starting…');
    pill.classList.toggle('paused', modeText === 'Paused');
    pill.classList.toggle('idle', modeText === 'Stopped');
    // Attention outranks the runtime tone: an amber pill is the warning.
    pill.classList.toggle('attention', attentionCount > 0);
    // Fleet summary is the visible pill text; the exact primary-pair phase
    // stays in the phase span and the hover title.
    var fleet = [];
    if (runningCount) fleet.push(runningCount + ' running');
    if (pausedCount) fleet.push(pausedCount + ' paused');
    if (attentionCount) fleet.push(attentionCount + ' attention');
    var fleetText = fleet.length ? fleet.join(' · ') : 'Idle';
    pillText.textContent = fleetText;
    pillText.title = fleetText;
    var pillAbbr = document.getElementById('status-pill-abbr');
    if (pillAbbr) {
      var abbrParts = [];
      if (runningCount) abbrParts.push(runningCount + ' run');
      if (pausedCount) abbrParts.push(pausedCount + ' paused');
      if (attentionCount) abbrParts.push(attentionCount + ' attn');
      var abbrText = abbrParts.length ? abbrParts.join(' · ') : 'Idle';
      pillAbbr.textContent = abbrText;
      pillAbbr.title = fleetText;
    }
    // Phone titlebar compresses the fleet summary to lettered counts:
    // R (accent) running, A (warn) attention. Full summary stays in the
    // accessible name and the desktop text.
    var runChip = document.getElementById('pill_running_chip');
    var runCount = document.getElementById('pill_running_count');
    var attChip = document.getElementById('pill_attention_chip');
    var attCount = document.getElementById('pill_attention_count');
    if (runChip && runCount) { runChip.hidden = !runningCount; runCount.textContent = runningCount; }
    if (attChip && attCount) { attChip.hidden = !attentionCount; attCount.textContent = attentionCount; }
    pill.setAttribute('aria-label', fleetText + ' — open Projects view');
    var primaryProject = null;
    var primaryEngine = null;
    var primaryLabel = '';
    var projectsById = {};
    ((data && data.projects) || []).forEach(function (project) { projectsById[project.id] = project; });
    var ranked = Object.keys(engineMap).map(function (id) { return { id: id, eng: engineMap[id] }; })
      .filter(function (entry) { return entry.eng; })
      .sort(function (a, b) {
        var rank = function (entry) {
          if (entry.id === (data && data.selected_project_id) && entry.eng.status === 'running') return 0;
          if (entry.eng.status === 'running') return 1;
          if (entry.eng.status === 'starting') return 2;
          if (entry.eng.status === 'paused') return 3;
          if (entry.eng.error || entry.eng.unresolved || (entry.eng.recovery_open || 0) > 0) return 4;
          return 5;
        };
        return rank(a) - rank(b);
      });
    if (ranked.length && ((data && data.selected_project_id && ranked[0].eng.status === 'running')
        || ranked[0].eng.status === 'running' || ranked[0].eng.status === 'starting'
        || ranked[0].eng.status === 'paused' || ranked[0].eng.error || ranked[0].eng.unresolved
        || (ranked[0].eng.recovery_open || 0) > 0)) {
      primaryEngine = ranked[0].eng;
      primaryProject = projectsById[ranked[0].id] || null;
    }
    if (primaryEngine) {
      var rawPair = primaryProject ? ((primaryProject.pairs || []).find(function (pair) {
        return pair.id === primaryProject.active_pair_id;
      }) || (primaryProject.pairs || [])[0] || {}) : {};
      var rawLabel = (rawPair && (rawPair.name || rawPair.title)) || '';
      primaryLabel = primaryProject
        ? (rawLabel ? `${primaryProject.name || 'Project'} · ${rawLabel}` : (primaryProject.name || 'Project'))
        : '';
      pillPhase.textContent = typeof phaseLabel === 'function'
        ? phaseLabel(primaryEngine.phase || primaryEngine.status || '')
        : (primaryEngine.phase || primaryEngine.status || '');
      pillPhase.title = `${primaryLabel} · ${runningCount} running · ${pausedCount} paused`;
    } else {
      pillPhase.textContent = (runningCount || pausedCount)
        ? `${runningCount} running · ${pausedCount} paused` : 'Idle';
      pillPhase.title = 'Aggregate across all projects';
    }
    if (strip) strip.dataset.clear = (!data || !data.error || data.error === 'None reported') ? 'true' : 'false';
  };
})();
