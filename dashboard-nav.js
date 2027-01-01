// Project navigation, search, page visibility and sidebar.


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
      const text = [name, slot, pair.name, pair.slot, pair.title, pair.conversation_title, pair.worker_title, pair.planner_url, pair.worker_session]
        .filter(Boolean).join(' ');
      if (!matches(text)) continue;
      items.push({ key: `pair:${project.id}:${pair.id}`, label: `${name} · ${slot}`,
        sub: pair.title || pair.conversation_title || 'Slot',
        projectId: project.id, pairId: pair.id, dest: 'overview' });
    }
  }
  return items.slice(0, 12);
}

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
  for (const [id, page] of [['page_attention', 'attention'], ['page_loopguard', 'loopguard']]) {
    const el = $(id);
    if (el) el.hidden = pageView !== page;
  }
}

const monitoringRateSamples = {};

// Cycles-per-minute from total_cycle_count samples over a trailing
// 5-minute window. Returns null until a >=30s window exists.
function monitoringCycleRate(pairId, total, nowSeconds) {
  if (!pairId || !Number.isFinite(Number(total)) || !nowSeconds) return null;
  const now = Number(nowSeconds);
  const totalNum = Number(total);
  const samples = (monitoringRateSamples[pairId] || []).filter((s) => now - s.at <= 300);
  const last = samples[samples.length - 1];
  if (!last || last.total !== totalNum || now - last.at >= 2) {
    samples.push({ at: now, total: totalNum });
  }
  monitoringRateSamples[pairId] = samples.slice(-60);
  const first = samples[0];
  if (!first) return null;
  const elapsedMin = (now - first.at) / 60;
  if (elapsedMin < 0.5) return null;
  const delta = totalNum - first.total;
  if (delta < 0) return null;
  return Math.round((delta / elapsedMin) * 10) / 10;
}

// Relay Monitoring stage-2 signals: conservative classifications from
// existing pair status fields only. A busy/generating Planner is never
// flagged as stalled — only explicit timeout/cooldown/degraded states,
// long non-generating phases, and idle-while-awaited conditions signal.
function monitoringSlotSignals(eng, nowSeconds) {
  const signals = [];
  if (!eng) return signals;
  const push = (level, label) => signals.push({ level, label });
  const det = eng.loop_detector || null;
  if (eng.unresolved) push('ATTENTION', 'unresolved delivery');
  if (eng.error) push('ATTENTION', String(eng.error).slice(0, 80));
  if (eng.recovery_open) push('ATTENTION', 'recovery open');
  const phase = String(eng.phase || '');
  if (/timeout/i.test(phase)) push('ATTENTION', 'timeout phase');
  if (det && Number(det.streak || 0) >= 2) push('WATCH', `loop streak ${det.streak}`);
  const cooldown = eng.planner_cooldown || {};
  if (cooldown.active) push('WATCH', `planner cooldown${cooldown.reason ? `: ${cooldown.reason}` : ''}`);
  const wo = eng.worker_observation || {};
  if (wo.observation_error) push('WATCH', 'worker read degraded');
  const elapsed = Number(eng.phase_elapsed_seconds || 0);
  const running = eng.status === 'running';
  if (running && elapsed > 1800 && phase !== 'waiting_for_planner_completion') {
    push('WATCH', `phase long ${Math.round(elapsed / 60)}m (${phase})`);
  }
  if (running && phase === 'waiting_for_worker' && wo.state === 'idle' && elapsed > 300) {
    push('WATCH', 'worker idle while awaiting report');
  }
  if (running && eng.pending && elapsed > 600) push('WATCH', 'pending delivery long');
  const op = eng.current_browser_op || null;
  if (op && op.started_at && nowSeconds) {
    const age = Number(nowSeconds) - Number(op.started_at);
    if (age > 120) push('WATCH', `browser op ${op.name} running ${Math.round(age)}s`);
  }
  return signals;
}

// Frozen-episode note for persisted backend watcher episodes. The watcher
// only ticks inside the runner loop, so episodes recorded before a slot
// stopped (or before the watcher was turned off) persist unchanged and are
// exposed by status long after the underlying condition cleared. The active
// snapshot carries first_seen/count but NOT last_seen, so no last-update
// time is claimed here — only that the episode persists while the slot is
// not running and/or the watcher is off. Returns '' for live episodes
// (running + watcher enabled) and when there are no active episodes.
function frozenWatcherNote(eng) {
  const mon = eng && eng.monitoring;
  if (!mon || !Array.isArray(mon.active) || !mon.active.length) return '';
  const enabled = !(mon.config && mon.config.enabled === false);
  const status = (eng && eng.status) || 'unknown';
  if (enabled && status === 'running') return '';
  const bits = [`slot ${status}`];
  if (!enabled) bits.push('watcher off');
  return `Recorded watcher episode persists (${bits.join('; ')}) — not a live signal; episode last update time not available`;
}

// Whether Retry now can do anything for an Attention error item: the
// backend refuses while a delivery is fenced (unresolved), and a retry
// cannot resolve a maximum-length conversation. Usable only while running/
// starting, while paused, or with a resumable saved turn.
function attentionRetryUsable(eng) {
  if (!eng || eng.unresolved) return false;
  if (/maximum length/i.test(String(eng.error || ''))) return false;
  return eng.status === 'running' || eng.status === 'starting'
    || eng.phase === 'paused' || !!(eng.resume && eng.resume.available);
}

// Fleet-wide rollup for the digest strip: pure function of per-slot
// {severity, signalLabels} entries.
function monitoringFleetDigest(entries) {
  const digest = { attention: 0, watch: 0, running: 0, paused: 0, stopped: 0, starting: 0, signalCounts: {} };
  for (const entry of entries || []) {
    if (!entry) continue;
    if (entry.severity === 'ATTENTION') digest.attention += 1;
    else if (entry.severity === 'WATCH') digest.watch += 1;
    else if (entry.severity === 'PAUSED') digest.paused += 1;
    else if (entry.severity === 'STARTING') digest.starting += 1;
    else if (entry.severity === 'OK') digest.running += 1;
    else digest.stopped += 1;
    for (const label of entry.signalLabels || []) {
      digest.signalCounts[label] = (digest.signalCounts[label] || 0) + 1;
    }
  }
  digest.topSignals = Object.entries(digest.signalCounts)
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .slice(0, 5);
  return digest;
}

let monitoringHealthFilter = 'all';
let monitoringFormDirty = false;
let loopFormDirty = false;

function monitoringSeverityRank(severity) {
  const base = String(severity || '').split(' ')[0];
  return { ATTENTION: 0, WATCH: 1, PAUSED: 2, STARTING: 3, OK: 4, STOPPED: 5 }[base] ?? 6;
}

function monitoringPlainSentence(eng, signals) {
  if (!eng) return 'No engine state for this slot yet.';
  const labels = (signals || []).map((s) => String(s.label || '').toLowerCase());
  const has = (needle) => labels.some((l) => l.includes(needle));
  if (has('unresolved')) return 'Needs attention: a message delivery could not be confirmed. Open the slot and check before resending anything.';
  if (has('recovery open')) return 'Needs attention: the relay is recovering from a stuck step — open the slot to see what it is doing.';
  if (has('timeout')) return 'Needs attention: a Planner or Worker wait ran out of time.';
  if (has('error')) return 'Needs attention: this slot reported an error.';
  if (has('loop streak')) return 'Watch: Planner and Worker keep exchanging tiny empty messages instead of real work.';
  if (has('cooldown')) return 'Planner is rate-limited right now; the relay backs off on its own. No action needed unless it persists.';
  if (has('phase long')) return 'Watch: one step is taking unusually long (a generating Planner reply is normal and not flagged).';
  if (has('worker idle')) return 'Watch: the relay waits for a Worker report but the Worker looks idle.';
  if (has('pending')) return 'Watch: a delivery has been pending a long time.';
  if (has('browser op')) return 'Watch: a browser step is running unusually long.';
  if (has('degraded')) return 'Watch: reading the Worker session recovered via a fallback — evidence is kept.';
  if (eng.status === 'stopped') return 'This slot is stopped. Nothing is running right now.';
  if (eng.status === 'paused') return 'This slot is paused at a safe point and can resume.';
  if (eng.status === 'running') return 'This slot looks healthy — Planner and Worker are cycling normally.';
  return 'No problems detected for this slot.';
}

function renderLoopguardPage() {
  const wrap = $('page_loopguard');
  if (!wrap || typeof document.createElement !== 'function') return;
  // Visible (non-hover) disclosure for every Notify control on this page:
  // rows are rendered below and the manual button sits in the settings
  // section, so both get their own always-visible note (inserted once).
  if (!document.getElementById('loopguard_notify_explainer')) {
    const explainer = document.createElement('div');
    explainer.id = 'loopguard_notify_explainer';
    explainer.className = 'sub';
    explainer.textContent = 'Notify Planner + Worker on a slot row dispatches hold messages to that slot: Planner queued to its next boundary, Worker delivered when idle.';
    const healthEl0 = $('monitoring_health');
    if (healthEl0 && healthEl0.parentNode) healthEl0.parentNode.insertBefore(explainer, healthEl0);
    else wrap.prepend(explainer);
  }
  if (!document.getElementById('loopguard_notify_btn_note')) {
    const notifyBtn0 = $('loopguard_notify_btn');
    if (notifyBtn0 && notifyBtn0.parentNode && notifyBtn0.parentNode.parentNode) {
      const btnNote = document.createElement('div');
      btnNote.id = 'loopguard_notify_btn_note';
      btnNote.className = 'sub';
      btnNote.textContent = 'This button dispatches hold messages (not a ping): Planner queued to the next boundary — even after a later Start if stopped — and Worker delivered when idle.';
      notifyBtn0.parentNode.parentNode.insertBefore(btnNote, notifyBtn0.parentNode.nextSibling);
    }
  }
  const enabled = !(engineBehaviorState && engineBehaviorState.loop_detector_enabled === false);
  const notifyEnabled = !(engineBehaviorState && engineBehaviorState.loop_detector_notify_ends === false);
  const summaryEl = $('loopguard_summary_state');
  if (summaryEl) summaryEl.textContent = enabled ? 'Enabled' : 'Off';
  const selected = (previewProjects || []).find((p) => p.id === selectedProjectId) || null;
  const pairs = selected ? (selected.pairs_raw || []) : [];
  const pair = pairs.find((x) => x.id === cockpitPairId)
    || pairs.find((x) => x.id === selected.active_pair_id)
    || pairs.find((x) => x.slot === 'development') || pairs[0] || null;
  const eng = pair ? (pairEngineState || {})[pair.id] : null;
  const det = eng && eng.loop_detector ? eng.loop_detector : null;
  const kvRow = (label, value) => {
    const div = document.createElement('div');
    div.className = 'loopguard-kv';
    const l = document.createElement('span');
    l.className = 'lg-label';
    l.textContent = label;
    const v = document.createElement('span');
    v.className = 'lg-value';
    v.textContent = value;
    div.append(l, v);
    return div;
  };
  const setText = (id, text) => { const el = $(id); if (el) el.textContent = text; };
  const slotCfgEarly = det && det.config ? det.config : null;
  const effEnabled = slotCfgEarly ? slotCfgEarly.enabled !== false : enabled;
  const effNotify = slotCfgEarly ? slotCfgEarly.notify_ends !== false : notifyEnabled;
  setText('loopguard_setting_enabled', effEnabled ? 'On' : 'Off');
  setText('loopguard_setting_notify', effNotify ? 'On' : 'Off');
  if (summaryEl) summaryEl.textContent = effEnabled ? 'Enabled' : 'Off';
  const ebNow = engineBehaviorState || {};
  const eff = (shortKey, globalKey) => (slotCfgEarly && slotCfgEarly[shortKey] != null ? slotCfgEarly[shortKey] : ebNow[globalKey]);
  const setVal = (id, value) => { const el = $(id); if (el && document.activeElement !== el && value != null) el.value = value; };
  if (!loopFormDirty) {
    setVal('lg_max_chars', eff('max_bare_chars', 'loop_detector_max_bare_chars'));
    setVal('lg_max_words', eff('max_bare_words', 'loop_detector_max_bare_words'));
    setVal('lg_jaccard', eff('near_duplicate_jaccard', 'loop_detector_near_duplicate_jaccard'));
    setVal('lg_warn_streak', eff('warn_streak', 'loop_detector_warn_streak'));
    setVal('lg_pause_streak', eff('pause_streak', 'loop_detector_pause_streak'));
    setVal('lg_exempt_phrases', eff('exempt_phrases', 'loop_detector_exempt_phrases'));
    setVal('lg_action_select', eff('action', 'loop_detector_action') || 'pause_notify');
  }
  const setLgToggle = (id, on) => {
    const el = $(id);
    if (!el || document.activeElement === el) return;
    el.setAttribute('aria-checked', String(on !== false));
    const st = typeof el.querySelector === 'function' ? el.querySelector('.toggle-state') : null;
    if (st) st.textContent = on !== false ? 'On' : 'Off';
  };
  if (!loopFormDirty) {
    setLgToggle('lg_use_no_progress_toggle', eff('use_no_progress', 'loop_detector_use_no_progress'));
    setLgToggle('lg_use_near_toggle', eff('use_near_duplicate', 'loop_detector_use_near_duplicate'));
    setLgToggle('lg_require_both_toggle', eff('require_both', 'loop_detector_require_both'));
    setLgToggle('lg_watch_planner_toggle', eff('watch_planner_messages', 'loop_detector_watch_planner_messages'));
    setLgToggle('lg_watch_worker_toggle', eff('watch_worker_messages', 'loop_detector_watch_worker_messages'));
    setLgToggle('lg_exempt_stop_hold_toggle', eff('exempt_stop_hold', 'loop_detector_exempt_stop_hold'));
  }
  const monCfg = eng && eng.monitoring && eng.monitoring.config ? eng.monitoring.config : null;
  if (monCfg && !monitoringFormDirty) {
    setVal('mon_ticks', monCfg.persistent_ticks);
    setVal('mon_phase_long', monCfg.phase_long_seconds);
    setVal('mon_pending_long', monCfg.pending_long_seconds);
    setVal('mon_browser_op_long', monCfg.browser_op_long_seconds);
    setVal('mon_worker_idle', monCfg.worker_idle_seconds);
    setVal('mon_action_select', monCfg.action);
    setLgToggle('mon_enabled_toggle', monCfg.enabled);
  }
  for (const [inputId, hintId] of [['mon_phase_long', 'mon_phase_long_hint'], ['mon_pending_long', 'mon_pending_long_hint'], ['mon_browser_op_long', 'mon_browser_op_long_hint'], ['mon_worker_idle', 'mon_worker_idle_hint']]) {
    const inputEl = $(inputId);
    const hintEl = $(hintId);
    if (!inputEl || !hintEl || document.activeElement === inputEl) continue;
    const secs = Number(inputEl.value);
    hintEl.textContent = Number.isFinite(secs)
      ? `= ${typeof formatDurationHMS === 'function' ? formatDurationHMS(secs) : `${secs}s`}`
      : '';
  }
  setText('loopguard_setting_slot', selected && pair ? formatSlotIdentity(selected, pair) : '—');
  const cur = $('loopguard_current');
  if (cur && typeof cur.replaceChildren === 'function') {
    if (!selected || !pair) {
      cur.replaceChildren(kvRow('Slot', 'select a project slot'));
    } else if (!det) {
      cur.replaceChildren(
        kvRow('Slot', formatSlotIdentity(selected, pair)),
        kvRow('Detector state', 'nothing yet — activates after dashboard restart'));
    } else {
      const ln = det.last_notification || null;
      const rows = [
        kvRow('Slot', formatSlotIdentity(selected, pair)),
        kvRow('Streak', String(det.streak || 0)),
        kvRow('Last action', det.last_action || 'none'),
        kvRow('Reason', det.last_reason || '—'),
        kvRow('Observations', String(det.observations || 0)),
        kvRow('Last cycle', det.last_cycle_count == null ? '—' : String(det.last_cycle_count)),
      ];
      if (ln) {
        rows.push(kvRow('Last notify', ln.at ? new Date(ln.at * 1000).toLocaleString() : '—'));
        rows.push(kvRow('Planner notify', String(ln.planner || '—')));
        rows.push(kvRow('Worker notify', String(ln.worker || '—')));
      }
      if (det.pending_worker_notification) rows.push(kvRow('Worker notification', 'pending — waiting for idle Worker'));
      cur.replaceChildren(...rows);
    }
  }
  const slotSelect = $('monitoring_slot_select');
  if (slotSelect && typeof slotSelect.replaceChildren === 'function' && typeof document.createElement === 'function') {
    const optionDefs = [];
    for (const project of (previewProjects || [])) {
      for (const p of (project.pairs_raw || [])) {
        if (!p || !p.id) continue;
        optionDefs.push([`${project.id}|${p.id}`, formatSlotIdentity(project, p)]);
      }
    }
    const currentValue = selected && pair ? `${selected.id}|${pair.id}` : '';
    const focused = document.activeElement === slotSelect;
    const optionsKey = optionDefs.map(([value]) => value).join('|');
    if (!slotSelect.dataset || slotSelect.dataset.optionsKey !== optionsKey) {
      if (slotSelect.dataset) slotSelect.dataset.optionsKey = optionsKey;
      const options = optionDefs.map(([value, label]) => {
        const opt = document.createElement('option');
        opt.value = value;
        opt.textContent = label;
        return opt;
      });
      slotSelect.replaceChildren(...options);
    }
    if (!focused && currentValue) slotSelect.value = currentValue;
  }
  const slotBarState = $('monitoring_slot_bar_state');
  if (slotBarState) {
    if (!selected || !pair) {
      slotBarState.textContent = 'select a slot';
    } else {
      const selSignals = monitoringSlotSignals(eng, Date.now() / 1000);
      const sev = selSignals.some((s) => s.level === 'ATTENTION') ? 'ATTENTION'
        : selSignals.length ? `WATCH · ${selSignals[0].label}`
        : (eng ? eng.status || '—' : 'no engine state');
      const stoppedNote = eng && eng.status === 'stopped' && selSignals.length ? ' (signals from its last run)' : '';
      const sevBase = String(sev).split(' ')[0];
      const dot = document.createElement('span');
      dot.className = `sev-dot sev-${sevBase}`;
      dot.setAttribute('aria-hidden', 'true');
      if (typeof slotBarState.replaceChildren === 'function') {
        slotBarState.replaceChildren(dot, document.createTextNode(
          `Selected slot: ${formatSlotIdentity(selected, pair)} · ${sev}${eng ? ` · ${eng.phase || eng.status || ''}` : ''}${stoppedNote}`));
      } else {
        slotBarState.textContent = `Selected slot: ${formatSlotIdentity(selected, pair)} · ${sev}${eng ? ` · ${eng.phase || eng.status || ''}` : ''}${stoppedNote}`;
      }
    }
  }
  const masterBtn = $('monitoring_master_toggle_btn');
  if (masterBtn) {
    const monCfgEarly = eng && eng.monitoring && eng.monitoring.config ? eng.monitoring.config : null;
    const readyEarly = !!(engineBehaviorState && Object.prototype.hasOwnProperty.call(engineBehaviorState, 'loop_detector_enabled'));
    const loopOn = slotCfgEarly ? slotCfgEarly.enabled !== false : (readyEarly && enabled);
    const monOn = monCfgEarly ? monCfgEarly.enabled !== false
      : readyEarly && !((engineBehaviorState || {}).monitoring_enabled === false);
    masterBtn.textContent = (loopOn || monOn)
      ? 'Turn module OFF for this slot' : 'Turn module ON for this slot';
    masterBtn.dataset.moduleOn = String(loopOn || monOn);
  }
  if (summaryEl && typeof summaryEl.replaceChildren === 'function') {
    let attentionCount = 0;
    let watchCount = 0;
    for (const eng of Object.values(pairEngineState || {})) {
      const sigs = monitoringSlotSignals(eng, Date.now() / 1000);
      if (sigs.some((s) => s.level === 'ATTENTION')) attentionCount += 1;
      else if (sigs.length) watchCount += 1;
    }
    const bits = [];
    if (attentionCount) bits.push(`${attentionCount} attention`);
    if (watchCount) bits.push(`${watchCount} watch`);
    if (!bits.length) bits.push('no slot needs attention');
    summaryEl.replaceChildren(document.createTextNode(bits.join(' · ') + ' '));
    if (attentionCount > 0) {
      const attBtn = document.createElement('button');
      attBtn.type = 'button';
      attBtn.className = 'btn small-btn ghost';
      attBtn.textContent = 'View in Attention';
      attBtn.onclick = () => {
        pageView = 'attention';
        if (typeof persistUi03 === 'function') persistUi03('tb-ui03-page', pageView);
        if (typeof renderProjectNav === 'function') renderProjectNav();
        if (typeof renderActiveOverview === 'function') renderActiveOverview();
      };
      summaryEl.append(attBtn);
    }
  }
  const plainEl = $('monitoring_slot_plain');
  if (plainEl) {
    plainEl.textContent = !selected || !pair ? 'Select a slot to see its status in plain words.'
      : monitoringPlainSentence(eng, monitoringSlotSignals(eng, Date.now() / 1000));
  }
  const backendReady = !!(engineBehaviorState && Object.prototype.hasOwnProperty.call(engineBehaviorState, 'loop_detector_enabled'));
  const backendNote = $('loopguard_backend_note');
  if (backendNote) backendNote.hidden = backendReady;
  for (const inputId of ['engine_behavior_monitoring_toggle', 'engine_behavior_monitoring_action', 'engine_behavior_monitoring_ticks', 'engine_behavior_monitoring_phase_long', 'engine_behavior_monitoring_pending_long', 'engine_behavior_monitoring_browser_op_long', 'engine_behavior_monitoring_worker_idle', 'engine_behavior_loop_detector_toggle', 'engine_behavior_loop_detector_notify_toggle']) {
    const inputEl = $(inputId);
    if (!inputEl) continue;
    inputEl.disabled = !backendReady;
    inputEl.title = backendReady ? '' : 'Dashboard restart (owner action) required to activate monitoring settings';
  }
  for (const btnId of ['loopguard_toggle_btn', 'loopguard_notify_btn', 'loopguard_reset_btn', 'lg_save_btn', 'lg_reset_btn', 'mon_save_btn', 'mon_reset_btn', 'monitoring_copy_json_btn', 'mon_copy_all_btn', 'mon_preset_all_btn', 'mon_preset_quick_quiet', 'mon_preset_quick_balanced', 'mon_preset_quick_strict', 'monitoring_master_toggle_btn']) {
    const btn = $(btnId);
    if (!btn) continue;
    btn.disabled = !backendReady;
    btn.title = backendReady
      ? (btnId === 'loopguard_notify_btn'
        ? 'Send a hold message to both ends: queues a Planner message (submitted at the next Planner boundary, even after a later Start) and delivers to the Worker when idle. This dispatches messages; it is not a ping.'
        : '')
      : 'Dashboard restart (owner action) required to activate loop detector backend';
  }
  const toggleBtn = $('loopguard_toggle_btn');
  if (toggleBtn) toggleBtn.textContent = effEnabled ? 'Turn off loop detector (this slot)' : 'Turn on loop detector (this slot)';
  const resetBtn = $('loopguard_reset_btn');
  if (resetBtn) {
    resetBtn.disabled = !(selected && pair) || !backendReady;
    resetBtn.dataset.projectId = selected ? selected.id : '';
    resetBtn.dataset.pairId = pair ? pair.id : '';
  }
  const healthEl = $('monitoring_health');
  if (healthEl && typeof healthEl.replaceChildren === 'function') {
    const rows = [];
    const digestEntries = [];
    for (const project of (previewProjects || [])) {
      const projectPairs = (project.pairs_raw || []).length ? (project.pairs_raw || []) : [null];
      for (const p of projectPairs) {
        const peng = p ? (pairEngineState || {})[p.id] : null;
        const pdet = peng && peng.loop_detector ? peng.loop_detector : null;
        const counters = peng && peng.counters ? peng.counters : {};
        const backendActive = peng && peng.monitoring && Array.isArray(peng.monitoring.active)
          ? peng.monitoring.active : [];
        const frozenNote = frozenWatcherNote(peng);
        const signals = backendActive.length
          ? backendActive.map((a) => ({ level: a.level, label: `${frozenNote ? 'recorded' : 'watcher'}: ${a.label}` }))
          : monitoringSlotSignals(peng, Date.now() / 1000).map((s) => ({ level: s.level, label: `live: ${s.label}` }));
        let severity = 'STOPPED';
        if (signals.some((s) => s.level === 'ATTENTION')) severity = 'ATTENTION';
        else if (signals.length) severity = `WATCH · ${signals[0].label}`;
        else if (peng && peng.status === 'paused') severity = 'PAUSED';
        else if (peng && peng.status === 'running') severity = 'OK';
        else if (peng && peng.status === 'starting') severity = 'STARTING';
        digestEntries.push({
          severity: severity.startsWith('WATCH') ? 'WATCH' : severity,
          signalLabels: signals.map((s) => s.label),
        });
        const sevBase = severity.startsWith('WATCH') ? 'WATCH' : severity;
        const signalLines = signals.slice(1).map((s) => s.label);
        if (frozenNote) {
          signalLines.push(frozenNote);
        } else if (peng && peng.monitoring && peng.monitoring.config && peng.monitoring.config.enabled === false) {
          signalLines.push('watcher off');
        }
        if (pdet) signalLines.push(`loop streak ${pdet.streak || 0} (${pdet.last_action || 'none'})`);
        else if (peng && (peng.status === 'running' || peng.status === 'paused')) signalLines.push('loop detector: no data yet');
        const metrics = [];
        if (peng) {
          const statusWord = String(peng.status || '—');
          if (statusWord.toUpperCase() !== sevBase) {
            metrics.push(peng.phase && peng.phase !== peng.status
              ? `${statusWord}/${peng.phase}` : statusWord);
          } else if (peng.phase && peng.phase !== peng.status) {
            metrics.push(peng.phase);
          }
          metrics.push(`cycle ${counters.cycle_count ?? '—'} · total ${counters.total_cycle_count ?? '—'}`);
          const rate = p ? monitoringCycleRate(p.id, counters.total_cycle_count, Date.now() / 1000) : null;
          if (rate != null) metrics.push(`rate ${rate}/min`);
          if (peng.pending) metrics.push(`pending ${peng.pending}`);
          if (peng.planner_wait_seconds_remaining != null) metrics.push(`planner wait ${Math.max(0, Math.round(peng.planner_wait_seconds_remaining))}s`);
          const wo = peng.worker_observation || {};
          if (wo.state) metrics.push(`worker ${wo.state}`);
        }
        const div = document.createElement('div');
        div.className = `monitoring-card sev-${sevBase}`;
        const head = document.createElement('div');
        head.className = 'monitoring-card-head';
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn small-btn ghost monitoring-slot-name';
        btn.textContent = formatSlotIdentity(project, p);
        btn.dataset.projectId = project.id;
        btn.dataset.pairId = p ? p.id : '';
        btn.onclick = () => { if (typeof selectSidebarPair === 'function') void selectSidebarPair(btn.dataset.projectId, btn.dataset.pairId || null, 'overview'); };
        const pill = document.createElement('span');
        pill.className = `monitoring-pill msev-${sevBase}`;
        pill.textContent = severity;
        const icon = document.createElement('span');
        icon.className = `monitoring-icon sev-${sevBase}`;
        icon.setAttribute('aria-hidden', 'true');
        icon.textContent = { ATTENTION: '⚠', WATCH: '◉', OK: '●', PAUSED: '❚❚', STARTING: '◌', STOPPED: '○' }[sevBase] || '○';
        head.append(icon, btn, pill);
        div.append(head);
        if (metrics.length) {
          const metricsRow = document.createElement('div');
          metricsRow.className = 'monitoring-metrics';
          for (const metric of metrics) {
            const chip = document.createElement('span');
            chip.className = 'monitoring-chip';
            chip.textContent = metric;
            metricsRow.append(chip);
          }
          div.append(metricsRow);
        }
        if (signalLines.length) {
          const sigLine = document.createElement('div');
          sigLine.className = 'monitoring-signals';
          sigLine.textContent = signalLines.join(' · ');
          div.append(sigLine);
        } else if (!peng) {
          const sigLine = document.createElement('div');
          sigLine.className = 'monitoring-signals';
          sigLine.textContent = 'no engine state';
          div.append(sigLine);
        }
        if (p && p.id) {
          const quickPost = (path, label) => async (event) => {
            event.stopPropagation();
            const payload = { project_id: project.id, pair_id: p.id };
            const slot = {};
            const result = await post(path, payload, null, true, slot);
            if (path === '/api/loop_detector_notify') {
              projectNotes[project.id] = result
                ? `${formatSlotIdentity(project, p)}: ${notifyResultText(result)}`
                : `${label} failed: ${slot.error || lastPostError || 'unknown error'}`;
            } else {
              projectNotes[project.id] = result
                ? `${label} for ${formatSlotIdentity(project, p)} accepted.`
                : `${label} failed: ${slot.error || lastPostError || 'unknown error'}`;
            }
            renderActiveOverview();
          };
          const isPaused = typeof isPairPaused === 'function' ? isPairPaused(peng) : (peng && peng.status === 'paused');
          if (peng && (peng.status === 'running' || peng.status === 'starting')) {
            const pauseBtn = document.createElement('button');
            pauseBtn.type = 'button';
            pauseBtn.className = 'btn small-btn ghost';
            pauseBtn.textContent = 'Pause';
            pauseBtn.onclick = quickPost('/api/pause', 'Pause');
            head.append(pauseBtn);
          } else if (isPaused) {
            const resumeBtn = document.createElement('button');
            resumeBtn.type = 'button';
            resumeBtn.className = 'btn small-btn ghost';
            resumeBtn.textContent = 'Resume';
            resumeBtn.onclick = quickPost('/api/resume', 'Resume');
            head.append(resumeBtn);
          }
          const notifyBtn = document.createElement('button');
          notifyBtn.type = 'button';
          notifyBtn.className = 'btn small-btn ghost';
          notifyBtn.textContent = 'Notify Planner + Worker';
          notifyBtn.disabled = !backendReady;
          notifyBtn.title = backendReady
            ? 'Send a hold message to both ends: queues a Planner message (submitted at the next Planner boundary, even after a later Start) and delivers to the Worker when idle. This dispatches messages; it is not a ping.'
            : 'Dashboard restart (owner action) required';
          notifyBtn.onclick = quickPost('/api/loop_detector_notify', 'Notify both ends');
          head.append(notifyBtn);
        }
        rows.push({ rank: monitoringSeverityRank(severity), severity,
          div });
      }
    }
    rows.sort((a, b) => a.rank - b.rank);
    const visibleRows = rows.filter((row) => {
      if (monitoringHealthFilter === 'attention') return String(row.severity).startsWith('ATTENTION');
      if (monitoringHealthFilter === 'watch') return String(row.severity).startsWith('WATCH');
      return true;
    });
    const activeRows = visibleRows.filter((row) => !String(row.severity).startsWith('STOPPED'));
    const stoppedRows = visibleRows.filter((row) => String(row.severity).startsWith('STOPPED'));
    const healthChildren = [];
    if (activeRows.length) {
      const grid = document.createElement('div');
      grid.className = 'monitoring-grid';
      grid.append(...activeRows.map((row) => row.div));
      healthChildren.push(grid);
    }
    if (stoppedRows.length) {
      const stoppedDetails = document.createElement('details');
      stoppedDetails.className = 'monitoring-stopped';
      const stoppedSummary = document.createElement('summary');
      stoppedSummary.textContent = `Stopped slots (${stoppedRows.length}) — show`;
      const stoppedGrid = document.createElement('div');
      stoppedGrid.className = 'monitoring-grid';
      stoppedGrid.append(...stoppedRows.map((row) => row.div));
      stoppedDetails.append(stoppedSummary, stoppedGrid);
      healthChildren.push(stoppedDetails);
    }
    healthEl.replaceChildren(...(healthChildren.length
      ? healthChildren
      : [kvRow('Slots', monitoringHealthFilter === 'all' ? 'no project slots' : `no slots match the ${monitoringHealthFilter} filter`)]));
    const digestEl = $('monitoring_digest');
    if (digestEl && typeof digestEl.replaceChildren === 'function') {
      const digest = monitoringFleetDigest(digestEntries);
      const topText = digest.topSignals.length
        ? digest.topSignals.map(([label, n]) => `${label} ×${n}`).join(' · ')
        : 'none';
      const chips = document.createElement('div');
      chips.className = 'loopguard-kv';
      const chipsLabel = document.createElement('span');
      chipsLabel.className = 'lg-label';
      chipsLabel.textContent = 'Fleet';
      const chipsWrap = document.createElement('span');
      chipsWrap.className = 'lg-value wide';
      const mkChip = (label, value) => {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'btn small-btn ghost';
        chip.textContent = label;
        chip.setAttribute('aria-pressed', String(monitoringHealthFilter === value));
        chip.onclick = () => {
          monitoringHealthFilter = monitoringHealthFilter === value && value !== 'all' ? 'all' : value;
          const healthDetails = document.querySelector('details[aria-labelledby="monitoring-health-title"]');
          if (healthDetails) healthDetails.open = true;
          renderLoopguardPage();
        };
        return chip;
      };
      chipsWrap.append(
        mkChip(`All`, 'all'),
        mkChip(`Attention ${digest.attention}`, 'attention'),
        mkChip(`Watch ${digest.watch}`, 'watch'),
        mkChip(`OK ${digest.running}`, 'all'),
        mkChip(`Paused ${digest.paused}`, 'all'),
        mkChip(`Stopped ${digest.stopped}`, 'all'));
      chips.append(chipsLabel, chipsWrap);
      const bar = document.createElement('div');
      bar.className = 'monitoring-digest-bar';
      bar.setAttribute('aria-hidden', 'true');
      const fleetTotal = digest.attention + digest.watch + digest.running + digest.paused + digest.starting + digest.stopped;
      if (fleetTotal > 0) {
        for (const [count, cls] of [[digest.attention, 'mdb-attention'], [digest.watch, 'mdb-watch'],
                                    [digest.running, 'mdb-ok'], [digest.paused, 'mdb-paused'],
                                    [digest.starting, 'mdb-starting'], [digest.stopped, 'mdb-stopped']]) {
          if (!count) continue;
          const seg = document.createElement('span');
          seg.className = cls;
          seg.style.width = `${(count / fleetTotal) * 100}%`;
          bar.append(seg);
        }
      }
      digestEl.replaceChildren(bar, chips, kvRow('Top signals', topText));
      const summaryBits = [];
      if (digest.attention) summaryBits.push(`${digest.attention} attention`);
      if (digest.watch) summaryBits.push(`${digest.watch} watch`);
      if (!summaryBits.length) summaryBits.push(digest.running ? 'running normally' : 'no slot needs attention');
      if (summaryEl && typeof summaryEl.replaceChildren === 'function') {
        summaryEl.replaceChildren(document.createTextNode(summaryBits.join(' · ') + ' '));
        if (digest.attention > 0) {
          const attBtn = document.createElement('button');
          attBtn.type = 'button';
          attBtn.className = 'btn small-btn ghost';
          attBtn.textContent = 'View in Attention';
          attBtn.onclick = () => {
            pageView = 'attention';
            if (typeof persistUi03 === 'function') persistUi03('tb-ui03-page', pageView);
            if (typeof renderProjectNav === 'function') renderProjectNav();
            if (typeof renderActiveOverview === 'function') renderActiveOverview();
          };
          summaryEl.append(attBtn);
        }
      } else if (summaryEl) {
        summaryEl.textContent = summaryBits.join(' · ');
      }
    }
  }
  const historyEl = $('monitoring_history');
  if (historyEl && typeof historyEl.replaceChildren === 'function') {
    const hist = eng && eng.monitoring && Array.isArray(eng.monitoring.history)
      ? [...eng.monitoring.history].reverse() : [];
    if (!hist.length) {
      historyEl.replaceChildren(kvRow('Incidents', 'none recorded yet'));
    } else {
      historyEl.replaceChildren(...hist.map((row) => kvRow(
        row.label || row.key || 'signal',
        `${row.level || 'WATCH'} · ${row.first_seen ? new Date(row.first_seen * 1000).toLocaleString() : '—'} → ${row.last_seen ? new Date(row.last_seen * 1000).toLocaleString() : '—'} · ${row.ticks || 0} ticks${row.acted ? ' · action fired' : ''}`)));
    }
  }
  const actionsLogEl = $('monitoring_actions_log');
  if (actionsLogEl && typeof actionsLogEl.replaceChildren === 'function') {
    const acts = eng && Array.isArray(eng.recent_activity)
      ? eng.recent_activity.filter((row) => row && row.kind === 'monitoring').slice(0, 10)
      : [];
    if (!acts.length) {
      actionsLogEl.replaceChildren(kvRow('Actions', 'none recorded yet'));
    } else {
      actionsLogEl.replaceChildren(...acts.map((row) => kvRow(
        row.time || '—', row.message || 'monitoring event')));
    }
  }
  const fleet = $('loopguard_fleet');
  if (fleet && typeof fleet.replaceChildren === 'function') {
    const rows = [];
    for (const project of (previewProjects || [])) {
      for (const p of ((project.pairs_raw || [])).length ? (project.pairs_raw || []) : [null]) {
        const peng = p ? (pairEngineState || {})[p.id] : null;
        const pdet = peng && peng.loop_detector ? peng.loop_detector : null;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn small-btn ghost';
        btn.textContent = pdet
          ? `${formatSlotIdentity(project, p)} — streak ${pdet.streak || 0}, ${pdet.last_action || 'none'}`
          : `${formatSlotIdentity(project, p)} — no data`;
        btn.dataset.projectId = project.id;
        btn.dataset.pairId = p ? p.id : '';
        rows.push(btn);
      }
    }
    fleet.replaceChildren(...(rows.length ? rows : [Object.assign(document.createElement('span'), { className: 'sub', textContent: 'No project slots.' })]));
    fleet.querySelectorAll ? fleet.querySelectorAll('button').forEach((b) => {
      b.onclick = () => { if (typeof selectSidebarPair === 'function') void selectSidebarPair(b.dataset.projectId, b.dataset.pairId || null, 'overview'); };
    }) : null;
  }
  const recent = $('loopguard_recent');
  if (recent && typeof recent.replaceChildren === 'function') {
    const list = det && Array.isArray(det.recent) ? [...det.recent].reverse() : [];
    if (!list.length) {
      recent.replaceChildren(Object.assign(document.createElement('span'),
        { className: 'sub', textContent: 'No relayed messages observed for the selected slot yet.' }));
    } else {
      recent.replaceChildren(...list.map((row) => {
        const div = document.createElement('div');
        div.className = 'project-row';
        const span = document.createElement('span');
        span.className = 'sub';
        const dir = row.direction === 'planner_to_worker' ? 'Planner → Worker'
          : row.direction === 'worker_to_planner' ? 'Worker → Planner' : (row.direction || '?');
        span.textContent = `${row.at ? new Date(row.at * 1000).toLocaleString() : '—'} · ${dir} · #${row.digest || '—'} · ${row.chars || 0} chars / ${row.words || 0} words · bare-short: ${row.bare_short ? 'yes' : 'no'} · near-duplicate: ${row.near_duplicate ? 'yes' : 'no'} · no-progress: ${row.no_progress ? 'yes' : 'no'} · action: ${row.action || 'none'}${row.exempt_stop_hold ? ' · stop/hold exempt' : ''}`;
        div.append(span);
        return div;
      }));
    }
  }
  const logicEl = $('loopguard_logic');
  if (logicEl && typeof logicEl.replaceChildren === 'function') {
    const list = det && Array.isArray(det.recent) ? det.recent : [];
    const last = list.length ? list[list.length - 1] : null;
    const thNow = det && det.thresholds ? det.thresholds : {};
    const steps = [
      ['1 · Relayed message confirmed', last ? 'observed' : 'no relayed message observed yet'],
      ['2 · Watermark stripped', last ? 'Relay envelope removed, whitespace normalized' : '—'],
      [`3 · Bare-short check (≤ ${thNow.max_bare_chars || 200} chars / ≤ ${thNow.max_bare_words || 25} words)`,
        !last ? '—' : last.bare_short ? 'bare-short — streak grows' : 'substantive — streak reset to 0'],
      ['4 · Stop/hold exemption', !last ? '—' : last.exempt_stop_hold ? 'exempt — intentional halt, not loop evidence' : 'not exempt'],
      ['5 · Corroboration', !last ? '—' : `near-duplicate: ${last.near_duplicate ? 'yes' : 'no'} · no cycle progress in streak: ${last.no_progress ? 'yes' : 'no'}`],
      ['6 · Decision', !last ? `current streak ${det ? det.streak || 0 : 0}`
        : `${last.action || 'none'} — streak ${det ? det.streak || 0 : 0}${det && det.last_reason ? ` (${det.last_reason})` : ''}`],
    ];
    logicEl.replaceChildren(...steps.map(([label, state]) => kvRow(label, state)));
  }
  const thEl = $('loopguard_thresholds');
  if (thEl && typeof thEl.replaceChildren === 'function') {
    const th = det && det.thresholds ? det.thresholds : {};
    const ebT = engineBehaviorState || {};
    const slotCfgT = det && det.config ? det.config : null;
    const pick = (key, fallback) => {
      const shortKey = key.replace('loop_detector_', '');
      if (slotCfgT && slotCfgT[shortKey] != null) return slotCfgT[shortKey];
      return ebT[key] != null ? ebT[key] : (th[shortKey] != null ? th[shortKey] : fallback);
    };
    const onOff = (v) => (v === false ? 'Off' : 'On');
    thEl.replaceChildren(
      kvRow('Bare-short max chars', String(pick('loop_detector_max_bare_chars', (th && th.max_bare_chars) || 200))),
      kvRow('Bare-short max words', String(pick('loop_detector_max_bare_words', (th && th.max_bare_words) || 25))),
      kvRow('Sentence limit', '1'),
      kvRow('Structure', 'none (no code/list/table)'),
      kvRow('Near-duplicate Jaccard ≥', String(pick('loop_detector_near_duplicate_jaccard', (th && th.near_duplicate_jaccard) || 0.8))),
      kvRow('Warn at streak', String(pick('loop_detector_warn_streak', (th && th.warn_streak) || 2))),
      kvRow('Pause at streak', String(pick('loop_detector_pause_streak', (th && th.pause_streak) || 2))),
      kvRow('Priority: no-progress', onOff(pick('loop_detector_use_no_progress', true))),
      kvRow('Priority: near-duplicate', onOff(pick('loop_detector_use_near_duplicate', true))),
      kvRow('Require both signals', onOff(pick('loop_detector_require_both', true))),
      kvRow('Watch Planner→Worker', onOff(pick('loop_detector_watch_planner_messages', true))),
      kvRow('Watch Worker→Planner', onOff(pick('loop_detector_watch_worker_messages', true))),
      kvRow('Ignore short stop/hold', onOff(pick('loop_detector_exempt_stop_hold', true))),
      kvRow('After detection', String(pick('loop_detector_action', 'pause_notify'))),
      kvRow('Scope', slotCfgT ? 'this slot' : 'global default'));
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
      const ud = eng.unresolved_detail || {};
      const fenceOperationId = ud.operation_id
        || (eng.unresolved && typeof eng.unresolved === 'object' ? eng.unresolved.operation_id : undefined);
      const fenceReasonAttn = (ud && ud.reason) || (eng.unresolved && typeof eng.unresolved === 'object' ? eng.unresolved.reason : '') || '';
      const fenceKindAttn = fenceOperationId ? 'payload'
        : (typeof fenceReasonAttn === 'string' && fenceReasonAttn.includes('awaits report')) ? 'awaiting' : 'other';
      if (eng.unresolved) {
        const dirText = ud.direction === 'worker_to_planner' ? 'Worker report to Planner'
          : ud.direction === 'planner_to_worker' ? 'Planner prompt to Worker' : '';
        const baseDetail = ud.reason || eng.extraction || 'Reconciliation required.';
        const detailParts = [baseDetail];
        if (dirText) detailParts.push(dirText);
        if (ud.stage) detailParts.push(`stage ${ud.stage}`);
        detailParts.push(fenceKindAttn === 'payload'
          ? 'Payload preserved — Start fresh begins a new session; it is never resent.'
          : fenceKindAttn === 'awaiting'
            ? 'Start fresh begins a new session.'
            : `Unclassified fence (${fenceReasonAttn || 'reason not reported'}) — reconciliation required; no Deliver/Feed/Discard action is offered for this fence type.`);
        const obsAttn = eng.worker_observation || {};
        const feedOkAttn = !fenceOperationId && eng.status !== 'running' && eng.status !== 'starting'
          && obsAttn.state === 'idle' && !!obsAttn.latest_completed_id
          && !obsAttn.pending_question
          && obsAttn.latest_completed_id !== eng.last_worker_id
          && obsAttn.latest_completed_id !== eng.worker_response_baseline_id;
        items.push({ projectId: project.id, pairId: pairId || undefined, tone: 'error', unresolved: true, fenceKind: fenceKindAttn,
          feedCandidate: feedOkAttn,
          feedReason: feedOkAttn ? '' : ((eng.status === 'running' || eng.status === 'starting')
            ? 'Relay is running — the loop will extract the report itself'
            : obsAttn.pending_question
              ? 'Worker blocked on a pending question — answer it first'
              : obsAttn.state === 'busy'
                ? 'Worker still executing — report not feedable yet'
                : 'No completed Worker report available to feed yet'),
          operationId: fenceOperationId,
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
        const maxLenAttn = /maximum length/i.test(String(eng.error || ''));
        const authAttn = /not authenticated|not rendered/i.test(String(eng.error || ''));
        const retryUsableAttn = attentionRetryUsable(eng);
        items.push({ projectId: project.id, pairId: pairId || undefined, tone: 'error', retryable: retryUsableAttn && !maxLenAttn,
          title: `${titlePrefix} — ${eng.error}`,
          detail: maxLenAttn
            ? 'Planner conversation reached its maximum length. Rotate the binding (Configure slot), then Start fresh in the new conversation — Retry now cannot resolve this.'
            : eng.unresolved
              ? (fenceKindAttn === 'payload'
                ? 'Runtime error on this slot. Delivery is fenced — use Deliver pending payload or Verify receipt (see the unresolved item above).'
                : fenceKindAttn === 'awaiting'
                  ? 'Runtime error on this slot. Awaiting Worker report is fenced — Feed it when ready, or Discard awaiting report (see the unresolved item above).'
                  : `Runtime error on this slot. Unresolved fence: ${fenceReasonAttn || 'reason not reported'} — reconciliation required (see the unresolved item above).`)
              : authAttn
              ? 'Runtime error on this slot. Open Planner to fix sign-in/rendering, Refresh only if a reload is needed, then Verify connection before Start.'
              : retryUsableAttn
                ? 'Runtime error on this slot.'
                : 'Runtime error on this slot. Retry is not available while stopped without a paused turn — use Open project for the Cockpit guidance.' });
      }
      const monActive = eng.monitoring && Array.isArray(eng.monitoring.active) ? eng.monitoring.active : [];
      const monAttention = monActive.filter((sig) => sig.level === 'ATTENTION');
      if (monAttention.length) {
        const frozenNoteAttn = frozenWatcherNote(eng);
        items.push({ projectId: project.id, pairId: pairId || undefined, tone: 'error', monitoringAttention: true, slotStatus: eng.status || 'unknown',
          title: `${titlePrefix} — Monitoring: ${monAttention.map((s) => `${frozenNoteAttn ? 'recorded' : 'watcher'}: ${s.label}`).join(' · ')}`,
          detail: frozenNoteAttn
            ? 'Recorded watcher episode persists from a previous run. It is not live, and its last update time is unavailable. Open Relay Monitoring to review.'
            : 'Backend watcher signal active on this slot. Open Relay Monitoring for evidence, notify both ends, or pause the slot.' });
      }
      const ldet = eng.loop_detector || null;
      if (ldet && Number(ldet.streak || 0) >= 2) {
        items.push({ projectId: project.id, pairId: pairId || undefined, tone: 'warning', loopguard: true,
          title: `${titlePrefix} — Possible relay loop (bare-short streak ${ldet.streak})`,
          detail: `${ldet.last_reason || 'consecutive bare-short relayed messages'} · last action: ${ldet.last_action || 'none'}. Open the Loop detector page for evidence; reset clears detector state only.` });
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
  const recoveryItems = items.filter((item) => item.recoveryId);
  const attentionChildren = [];
  if (recoveryItems.length) {
    const bar = document.createElement('div');
    bar.className = 'attention-item-actions';
    const markAllBtn = document.createElement('button');
    markAllBtn.type = 'button';
    markAllBtn.className = 'btn small-btn';
    markAllBtn.textContent = `Mark all handled (${recoveryItems.length})`;
    markAllBtn.title = 'Mark every open recovery request handled. Deliveries are not changed.';
    markAllBtn.onclick = async (event) => {
      event.stopPropagation();
      if (typeof window !== 'undefined' && typeof window.confirm === 'function'
          && !window.confirm(`Mark all ${recoveryItems.length} open recovery request(s) handled?`)) return;
      markAllBtn.disabled = true;
      let okCount = 0;
      let failCount = 0;
      const touchedProjects = new Set();
      for (const item of recoveryItems) {
        const slot = {};
        const dismissPayload = { id: item.recoveryId, project_id: item.projectId };
        if (item.pairId) dismissPayload.pair_id = item.pairId;
        const result = await post('/api/recovery_dismiss', dismissPayload, null, true, slot);
        touchedProjects.add(item.projectId);
        if (result) okCount += 1; else failCount += 1;
      }
      const markAllSummary = `Marked ${okCount} recovery item(s) handled${failCount ? `, ${failCount} failed` : ''}.`;
      for (const pid of touchedProjects) {
        projectNotes[pid] = markAllSummary;
      }
      showAttentionResult(markAllSummary);
      renderActiveOverview();
      if (typeof updateAttentionPage === 'function') updateAttentionPage();
    };
    bar.append(markAllBtn);
    attentionChildren.push(bar);
  }
  wrap.replaceChildren(...attentionChildren, ...items.map((item) => {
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
      const deliverArmKey = `deliver:${item.projectId || ''}:${item.pairId || ''}:${item.operationId || ''}`;
      let deliverArmed = typeof confirmArmActive === 'function' && confirmArmActive(deliverArmKey);
      const deliverBtn = item.operationId ? document.createElement('button') : null;
      if (deliverBtn) {
      deliverBtn.type = 'button';
      deliverBtn.className = 'btn small-btn danger';
      deliverBtn.textContent = deliverArmed ? 'Confirm delivery — may duplicate' : 'Deliver pending payload';
      deliverBtn.title = 'Operator override: deliver the preserved unconfirmed payload now. If the original already arrived without a confirmed receipt, this can duplicate the delivery. RelayX first checks read-only for a receipt and will not resend if one is proven.';
      deliverBtn.onclick = async (event) => {
        event.stopPropagation();
        if (!deliverArmed) {
          deliverArmed = true;
          deliverBtn.textContent = 'Confirm delivery — may duplicate';
          if (typeof deliverBtn.setAttribute === 'function') deliverBtn.setAttribute('aria-label', 'Confirm delivery of pending payload — may duplicate if the original already arrived');
          if (typeof confirmArmStart === 'function') {
            confirmArmStart(deliverArmKey, 5000, () => {
              deliverArmed = false;
              deliverBtn.textContent = 'Deliver pending payload';
              if (typeof deliverBtn.setAttribute === 'function') deliverBtn.setAttribute('aria-label', 'Deliver pending payload');
            });
          }
          return;
        }
        if (typeof confirmArmClear === 'function') confirmArmClear(deliverArmKey);
        deliverArmed = false;
        if (typeof deliverUnresolvedAction === 'function') {
          await deliverUnresolvedAction(item.projectId, item.pairId || null, item.operationId);
          showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
        }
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
        if (typeof verifyReceiptAction === 'function') {
          await verifyReceiptAction(item.projectId, item.pairId || null, item.operationId);
          showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
        }
        if (typeof updateAttentionPage === 'function') updateAttentionPage();
      };
      actions.append(verifyBtn);
      }
      if (!deliverBtn && item.fenceKind === 'awaiting') {
        // Awaiting-worker fence (no payload operation): feed the finished
        // report when one is extractable, or discard the awaiting record.
        // Other unclassified fences get neither action (see item detail).
        const feedArmKeyAttn = `feed:${item.projectId || ''}:${item.pairId || ''}`;
        let feedArmedAttn = typeof confirmArmActive === 'function' && confirmArmActive(feedArmKeyAttn);
        const feedBtn = document.createElement('button');
        feedBtn.type = 'button';
        feedBtn.className = 'btn small-btn primary';
        feedBtn.textContent = feedArmedAttn ? 'Confirm feed Worker report' : 'Feed Worker report to Planner';
        feedBtn.disabled = !item.feedCandidate;
        feedBtn.title = item.feedCandidate
          ? 'Preserve the finished Worker report and deliver it to the Planner via the resumed relay.'
          : (item.feedReason || 'No completed Worker report available to feed yet');
        feedBtn.onclick = async (event) => {
          event.stopPropagation();
          if (!feedArmedAttn) {
            feedArmedAttn = true;
            feedBtn.textContent = 'Confirm feed Worker report';
            if (typeof confirmArmStart === 'function') {
              confirmArmStart(feedArmKeyAttn, 5000, () => {
                feedArmedAttn = false;
                feedBtn.textContent = 'Feed Worker report to Planner';
              });
            }
            return;
          }
          if (typeof confirmArmClear === 'function') confirmArmClear(feedArmKeyAttn);
          feedArmedAttn = false;
          if (typeof feedAwaitingReportAction === 'function') {
            await feedAwaitingReportAction(item.projectId, item.pairId || null);
            showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
          }
          if (typeof updateAttentionPage === 'function') updateAttentionPage();
        };
        actions.append(feedBtn);
        const discardArmKey = `discard:${item.projectId || ''}:${item.pairId || ''}`;
        let discardArmed = typeof confirmArmActive === 'function' && confirmArmActive(discardArmKey);
        const discardBtn = document.createElement('button');
        discardBtn.type = 'button';
        discardBtn.className = 'btn small-btn danger';
        discardBtn.textContent = discardArmed ? 'Confirm discard awaiting' : 'Discard awaiting report';
        discardBtn.title = 'Operator break-in: archive the awaiting-Worker fence as evidence and pause at the Planner boundary.';
        discardBtn.onclick = async (event) => {
          event.stopPropagation();
          if (!discardArmed) {
            discardArmed = true;
            discardBtn.textContent = 'Confirm discard awaiting';
            if (typeof discardBtn.setAttribute === 'function') discardBtn.setAttribute('aria-label', 'Confirm discard awaiting Worker report');
            if (typeof confirmArmStart === 'function') {
              confirmArmStart(discardArmKey, 5000, () => {
                discardArmed = false;
                discardBtn.textContent = 'Discard awaiting report';
                if (typeof discardBtn.setAttribute === 'function') discardBtn.setAttribute('aria-label', 'Discard awaiting report');
              });
            }
            return;
          }
          if (typeof confirmArmClear === 'function') confirmArmClear(discardArmKey);
          discardArmed = false;
          if (typeof discardAwaitingAction === 'function') {
            await discardAwaitingAction(item.projectId, item.pairId || null);
            showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
          }
          if (typeof updateAttentionPage === 'function') updateAttentionPage();
        };
        actions.append(discardBtn);
      }
      const startBtn = document.createElement('button');
      startBtn.type = 'button';
      startBtn.className = 'btn small-btn primary';
      startBtn.textContent = 'Start fresh';
      startBtn.title = item.fenceKind === 'payload'
        ? 'Start a new session with a fresh Planner kickoff. The unconfirmed payload is archived as evidence and never resent; detector state resets before verification.'
        : item.fenceKind === 'awaiting'
          ? 'Start a new session with a fresh Planner kickoff. The awaiting Worker record is archived as evidence and its report will not be re-delivered by the new run; detector state resets before verification.'
          : 'Start a new session with a fresh Planner kickoff. Fresh-start preparation can archive prior unresolved evidence and reset detector state before verification; this fence is neither a confirmed payload operation nor an awaiting Worker report, and admission may still fail.';
      startBtn.onclick = async (event) => {
        event.stopPropagation();
        if (typeof startProject === 'function') {
          const outcome = await startProject(item.projectId, item.pairId || null);
          const noteText = outcome && outcome.ok
            ? (outcome.already ? 'Already running.' : 'Started.')
            : `Start failed: ${(outcome && outcome.error) || 'unknown error'}`;
          showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${noteText}`);
        }
      };
      actions.append(startBtn);
      const plannerBtn = document.createElement('button');
      plannerBtn.type = 'button';
      plannerBtn.className = 'btn ghost small-btn';
      plannerBtn.textContent = 'Open Planner';
      plannerBtn.title = 'Open the Planner conversation to inspect the connection before deciding.';
      plannerBtn.onclick = async (event) => {
        event.stopPropagation();
        if (typeof connectionAction === 'function') {
          await connectionAction('open_planner', item.projectId, 'Planner tab opened', item.pairId || null);
          showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
        }
      };
      actions.append(plannerBtn);
    }
    if (item.monitoringAttention) {
      const viewBtn = document.createElement('button');
      viewBtn.type = 'button';
      viewBtn.className = 'btn small-btn';
      viewBtn.textContent = 'View monitoring';
      viewBtn.onclick = (event) => {
        event.stopPropagation();
        pageView = 'loopguard';
        if (typeof persistUi03 === 'function') persistUi03('tb-ui03-page', pageView);
        if (typeof selectSidebarPair === 'function') void selectSidebarPair(item.projectId, item.pairId || '', 'loopguard').catch(() => {});
        if (typeof renderLoopguardPage === 'function') renderLoopguardPage();
      };
      actions.append(viewBtn);
      const notifyNote = document.createElement('span');
      notifyNote.className = 'sub';
      notifyNote.textContent = 'Dispatches hold messages: Planner queued to next boundary, Worker delivered when idle.';
      actions.append(notifyNote);
      const notifyBtn = document.createElement('button');
      notifyBtn.type = 'button';
      notifyBtn.className = 'btn ghost small-btn';
      notifyBtn.textContent = 'Notify both ends';
      notifyBtn.title = 'Send a hold message to both ends: queues a Planner message (submitted at the next Planner boundary, even after a later Start) and delivers to the Worker when idle. This dispatches messages; it is not a ping.';
      notifyBtn.onclick = async (event) => {
        event.stopPropagation();
        const payload = { project_id: item.projectId };
        if (item.pairId) payload.pair_id = item.pairId;
        const slot = {};
        const result = await post('/api/loop_detector_notify', payload, null, true, slot);
        projectNotes[item.projectId] = result
          ? notifyResultText(result)
          : `Notify both ends failed: ${slot.error || lastPostError || 'unknown error'}`;
        showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
        renderActiveOverview();
        if (typeof updateAttentionPage === 'function') updateAttentionPage();
      };
      actions.append(notifyBtn);
      const pauseBtn = document.createElement('button');
      pauseBtn.type = 'button';
      pauseBtn.className = 'btn ghost small-btn';
      pauseBtn.textContent = 'Pause slot';
      const pauseApplicable = item.slotStatus === 'running' || item.slotStatus === 'starting';
      pauseBtn.disabled = !pauseApplicable;
      pauseBtn.title = pauseApplicable
        ? 'Pause this slot at the next safe boundary.'
        : `Slot is ${item.slotStatus || 'unknown'} — pause is not applicable (nothing is running to pause)`;
      pauseBtn.onclick = async (event) => {
        event.stopPropagation();
        const payload = { project_id: item.projectId };
        if (item.pairId) payload.pair_id = item.pairId;
        const slot = {};
        const result = await post('/api/pause', payload, null, true, slot);
        projectNotes[item.projectId] = result
          ? 'Pause requested for this slot — it stops at the next safe boundary.'
          : `Pause failed: ${slot.error || lastPostError || 'unknown error'}`;
        showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
        renderActiveOverview();
        if (typeof updateAttentionPage === 'function') updateAttentionPage();
      };
      actions.append(pauseBtn);
    }
    if (item.loopguard) {
      const viewBtn = document.createElement('button');
      viewBtn.type = 'button';
      viewBtn.className = 'btn small-btn';
      viewBtn.textContent = 'View detector';
      viewBtn.onclick = (event) => {
        event.stopPropagation();
        pageView = 'loopguard';
        if (typeof persistUi03 === 'function') persistUi03('tb-ui03-page', pageView);
        if (typeof selectSidebarPair === 'function') void selectSidebarPair(item.projectId, item.pairId || '', 'loopguard').catch(() => {});
        if (typeof renderLoopguardPage === 'function') renderLoopguardPage();
      };
      actions.append(viewBtn);
      const resetBtn = document.createElement('button');
      resetBtn.type = 'button';
      resetBtn.className = 'btn ghost small-btn';
      resetBtn.textContent = 'Reset detector';
      resetBtn.title = 'Clear loop-detector streak/evidence for this slot only; the relay itself is untouched.';
      resetBtn.onclick = async (event) => {
        event.stopPropagation();
        if (typeof window !== 'undefined' && typeof window.confirm === 'function'
            && !window.confirm('Reset the loop detector for this slot? Detector state only; the relay is untouched.')) return;
        const payload = { project_id: item.projectId };
        if (item.pairId) payload.pair_id = item.pairId;
        const slot = {};
        const result = await post('/api/loop_detector_reset', payload, null, true, slot);
        projectNotes[item.projectId] = result
          ? 'Loop detector reset for this slot — detector state cleared.'
          : `Loop detector reset failed: ${slot.error || lastPostError || 'unknown error'}`;
        showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
        renderActiveOverview();
        if (typeof updateAttentionPage === 'function') updateAttentionPage();
      };
      actions.append(resetBtn);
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
        showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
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
        showAttentionResult(`${(item.title || '').split(' — ')[0]}: ${projectNotes[item.projectId] || ''}`);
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

function closeSidebarMobile(focusTarget) {
  const sidebar = $('console_sidebar');
  const wasOpen = !!(sidebar && sidebar.classList
    && typeof sidebar.classList.contains === 'function'
    && sidebar.classList.contains('is-mobile-open'));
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
  // Focus is only moved when the sheet was actually open, so desktop
  // sidebar clicks (no sheet state) keep their existing focus behavior.
  // Callers pass 'main' after destination selection and 'toggle' after
  // Escape/scrim dismissal.
  if (wasOpen && focusTarget) {
    const target = focusTarget === 'toggle' ? toggle : $('main_content');
    if (target && typeof target.focus === 'function') {
      try { target.focus({ preventScroll: true }); } catch (e) { target.focus(); }
    }
  }
}

function closeSidebarMobileForBreakpointExit() {
  const sidebar = $('console_sidebar');
  if (!sidebar || !sidebar.classList || typeof sidebar.classList.contains !== 'function'
      || !sidebar.classList.contains('is-mobile-open')) return;
  const active = (typeof document !== 'undefined') ? document.activeElement : null;
  const toggle = $('mobile_nav_toggle');
  const scrim = $('sidebar_scrim');
  const focusOnHiddenControl = !!active && (active === toggle || active === scrim);
  closeSidebarMobile();
  if (focusOnHiddenControl) {
    const main = $('main_content');
    if (main && typeof main.focus === 'function') {
      try { main.focus({ preventScroll: true }); } catch (e) { main.focus(); }
    }
  }
}

function closeSidebarMobileOnEscape(event) {
  if (!event || event.key !== 'Escape') return;
  const sidebar = $('console_sidebar');
  const wasOpen = !!(sidebar && sidebar.classList
    && typeof sidebar.classList.contains === 'function'
    && sidebar.classList.contains('is-mobile-open'));
  closeSidebarMobile(wasOpen ? 'toggle' : undefined);
}

async function selectSidebarPair(projectId, pairId, dest = 'overview') {
  closeSidebarMobile();
  // Switching slots drops loop/monitoring form-dirty state so the new
  // slot's server values render instead of the previous slot's edits.
  if (selectedProjectId !== projectId || (pairId && pairId !== cockpitPairId)) {
    monitoringFormDirty = false;
    loopFormDirty = false;
  }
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
  const snapshotCurrent = (typeof previewSeeded === 'undefined' || previewSeeded) && Date.now() - lastStatusAt <= 6000;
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
    placeholder.textContent = (typeof previewSeeded !== 'undefined' && !previewSeeded) ? 'Loading slots…' : 'Choose a slot…';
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
      btn.setAttribute('role', 'radio');
      btn.setAttribute('aria-checked', String(isCurrent));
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
      const stateLabel = document.createElement('span');
      stateLabel.className = 'mobile-tab-state';
      stateLabel.textContent = toneLabel;
      text.append(projLabel, slotLabel, stateLabel);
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
      btn.setAttribute('aria-checked', String(btn.dataset.displayMode === displayMode));
    });
  }
  const healthFlags = Object.values(pairEngineState || {}).filter((eng) =>
    !!eng && monitoringSlotSignals(eng, Date.now() / 1000).length > 0);
  const loopBadge = $('sidebar_loopguard_badge');
  if (loopBadge) {
    loopBadge.textContent = healthFlags.length || '';
    loopBadge.hidden = !healthFlags.length;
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
    crumb.textContent = { attention: 'Attention', configuration: 'Configuration', loopguard: 'Relay Monitoring' }[pageView] || 'Overview';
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
      ? ({ overview: mobileIdentity, attention: 'Attention', configuration: 'Configuration', loopguard: 'Relay Monitoring' }[pageView] || 'Overview')
      : (selectedProject && navView === 'all' ? `${crumbViewLabel('all') || 'Projects'} · ${mobileIdentity}`
        : ({ all: 'Overview', running: crumbViewLabel('running') || 'Running', inactive: 'Inactive', attention: 'Attention' }[navView] || 'Overview'));
  }
  const wrap = $('sidebar_projects');
  const snapshotCurrent = (typeof previewSeeded === 'undefined' || previewSeeded) && Date.now() - lastStatusAt <= 6000;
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
  if (pageView === 'attention') updateAttentionPage();
  if (navScrollEl) navScrollEl.scrollTop = navScrollTop;
  const sortSel = $('project_sort');
  if (sortSel) sortSel.value = sortMode;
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
