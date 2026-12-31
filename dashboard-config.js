// Project bindings, model controls, settings and prompt templates.


async function activatePair(projectId, pairId, slotLabel) {
  const slot = {};
  const result = await post('/api/projects/pair/activate', { project_id: projectId, pair_id: pairId }, null, true, slot);
  projectNotes[projectId] = result
    ? `${slotLabel || 'Slot'} is now the current slot. Other running slots keep running.`
    : `Make current failed: ${slot.error || lastPostError || 'unknown error'}`;
  if (result) { editingPairId = null; delete draftEdits[projectId]; }
  renderActiveOverview();
}

function renderStartupControls(data, locked) {
  const list = $('startup_auto_resume_list');
  if (list && typeof list.replaceChildren === 'function') {
    // Slotwise opt-in: each configured pair carries its own auto_resume
    // flag (the project flag is only the legacy active-pair fallback).
    const slotRows = [];
    for (const project of previewProjects || []) {
      for (const pair of project.pairs_raw || []) {
        if (!pair || !pair.id) continue;
        if (!((pair.planner_url || pair.planner_session) && pair.worker_session)
            && !(typeof pairConfigured === 'function' && pairConfigured(pair))) continue;
        const effective = pair.auto_resume != null ? !!pair.auto_resume
          : !!(project.auto_resume && pair.id === project.active_pair_id);
        const eng = typeof pairEngFor === 'function' ? pairEngFor(project, pair) : null;
        const intent = (eng && eng.operator_intent)
          || (eng && typeof isPairPaused === 'function' && isPairPaused(eng) ? 'paused' : null)
          || (eng && eng.status === 'running' ? 'running' : null);
        const emergency = !!(eng && eng.emergency_stopped);
        let outcome;
        if (emergency) outcome = 'Emergency hold — stays stopped on restart';
        else if (intent === 'stopped') outcome = 'Stopped — stays stopped on restart';
        else if (pair.auto_resume === false) outcome = 'Auto-resume off — will not start on restart';
        else if (intent === 'paused') outcome = 'Paused — stays paused on restart (Resume manually)';
        else if (effective) outcome = 'Auto-resume on — starts on restart if boundary clean';
        else if (intent === 'running') outcome = 'Was running — resumes on restart if boundary clean';
        else outcome = 'Not started on restart';
        slotRows.push({ project, pair, effective, eng, outcome });
      }
    }
    // Rebuild only when the slot set / toggles / outcomes change, so the
    // 2s poll does not steal focus from a toggle being operated.
    const signature = slotRows
      .map(({ project, pair, effective, eng, outcome }) => `${project.id}:${pair.id}:${effective ? 1 : 0}:${(eng && eng.status) || ''}:${(eng && eng.operator_intent) || ''}:${outcome}`)
      .join('|') + `|busy:${requestBusy ? 1 : 0}`;
    if (!list.dataset) list.dataset = {};
    if (list.dataset.signature !== signature) {
      list.dataset.signature = signature;
      list.replaceChildren(...slotRows.map(({ project, pair, effective, eng, outcome }) => {
        const row = document.createElement('div');
        row.className = 'project-row startup-auto-row';
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'toggle';
        btn.setAttribute('role', 'switch');
        btn.setAttribute('aria-checked', String(effective));
        // Per-slot lock only: toggling this slot's restart opt-in is a
        // settings save (allowed while other slots run); a running slot
        // itself stays toggleable for the next restart.
        btn.disabled = !!requestBusy;
        const slotName = typeof formatSlotName === 'function' ? formatSlotName(pair) : (pair.name || pair.slot || 'Slot');
        btn.title = `Auto-resume ${project.name || 'project'} · ${slotName} on dashboard restart`;
        btn.setAttribute('aria-label', btn.title);
        const knob = document.createElement('span');
        knob.className = 'toggle-knob';
        const state = document.createElement('span');
        state.className = 'toggle-state';
        state.textContent = effective ? 'On' : 'Off';
        btn.append(knob, state);
        btn.onclick = async () => {
          btn.disabled = true;
          const result = await post('/api/settings', { auto_resume: !effective, project_id: project.id, pair_id: pair.id });
          if (!result) projectNotes[project.id] = `Auto-resume update failed: ${lastPostError || 'unknown error'}`;
          await refresh();
        };
        const label = document.createElement('span');
        label.className = 'sub';
        label.textContent = `${project.name || '(unnamed project)'} · ${slotName} — auto-resume`;
        const outcomeEl = document.createElement('span');
        outcomeEl.className = 'sub startup-outcome';
        outcomeEl.textContent = outcome;
        row.append(btn, label, outcomeEl);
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

let reviveBusy = false;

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
  const capturedProjectId = selectedProjectId;
  const capturedPairId = typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null;
  const noteRevive = (msg) => {
    if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
      projectNotes[capturedProjectId] = msg;
    }
    if (typeof showCockpitActionResult === 'function') showCockpitActionResult(msg, capturedProjectId, capturedPairId);
    if (typeof renderActiveOverview === 'function') renderActiveOverview();
  };
  const capturedEng = () => {
    const project = (previewProjects || []).find((entry) => entry.id === capturedProjectId) || null;
    const pair = project ? ((project.pairs_raw || []).find((entry) => entry.id === capturedPairId) || null) : null;
    if (project && pair && typeof pairEngFor === 'function') return pairEngFor(project, pair) || {};
    return {};
  };
  const capturedOpId = (() => {
    const eng = capturedEng();
    return (eng.unresolved_detail && eng.unresolved_detail.operation_id)
      || (eng.unresolved && typeof eng.unresolved === 'object' ? eng.unresolved.operation_id : null);
  })();
  if (reviveBusy) {
    noteRevive('Revive already in progress — wait for it to finish.');
    return;
  }
  reviveBusy = true;
  const revivePayload = (withId) => {
    const p = typeof pairPayload === 'function'
      ? pairPayload(capturedProjectId, capturedPairId)
      : { project_id: capturedProjectId };
    if (withId && capturedOpId) p.id = capturedOpId;
    return p;
  };
  const waitForEng = async (predicate, timeoutMs, stepMs) => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (typeof refresh === 'function') await refresh();
      const nowEng = capturedEng();
      if (predicate(nowEng)) return nowEng;
      await new Promise((resolve) => setTimeout(resolve, stepMs));
    }
    return null;
  };
  try {
    let slotNow = capturedEng();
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
  } finally {
    reviveBusy = false;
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
    const emergencySlotLabel = project && pair
      ? `${displayName(project, previewProjects)} · ${formatSlotName(pair)}` : 'selected slot';
    emergencyBtn.textContent = armed ? 'Confirm emergency stop' : `Emergency stop ${emergencySlotLabel}`;
    emergencyBtn.title = 'Interrupt the selected slot now and set a journal emergency hold (released explicitly below)';
  }
  if (releaseBtn) {
    releaseBtn.disabled = !project || !emergency || requestBusy;
    releaseBtn.title = emergency
      ? 'Re-verify destinations, clear the emergency hold, and stay stopped (Start remains explicit)'
      : 'No emergency hold on the selected slot';
  }
}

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

function renderAgentCatalog() {
  const grid = $('agent_catalog_grid');
  if (!grid || typeof grid.replaceChildren !== 'function') return;
  const browserSettings = $('cfg-browser');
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
    if (agent.id === 'chatgpt' && browserSettings) {
      card.append(browserSettings);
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

function renderRecoverySessionOptions() {
  const select = $('master_worker_session');
  if (!select || typeof select.replaceChildren !== 'function') return;
  const selected = recoverySessionDirty ? String(select.value || '').trim() : String(recoveryAgentSession || '').trim();
  const status = $('recovery_session_list_status');
  if (status) {
    status.textContent = recoveryAgentSessionsBusy
      ? 'Loading sessions from the RelayX project…'
      : recoveryAgentSessionsError
        ? `Could not load RelayX project sessions: ${recoveryAgentSessionsError}`
        : recoveryAgentSessionsLoaded
          ? `${recoveryAgentSessions.length} recent session(s) from the RelayX project.`
          : 'Session list loads when Agents and bindings is opened.';
  }
  const options = [
    Object.assign(document.createElement('option'), {
      value: '',
      textContent: recoveryAgentSessionsLoaded
        ? 'Select Recovery Agent session…'
        : recoveryAgentSessionsBusy ? 'Loading RelayX project sessions…' : 'RelayX project sessions not loaded',
    }),
  ];
  const seen = new Set();
  for (const session of recoveryAgentSessions) {
    const id = String(session.session_id || '').trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const title = String(session.title || '').trim();
    const state = session.busy ? ' · running' : '';
    options.push(Object.assign(document.createElement('option'), {
      value: id,
      textContent: `${title ? `${title} · ` : ''}${id}${state}`,
    }));
  }
  if (selected && !seen.has(selected)) {
    options.push(Object.assign(document.createElement('option'), {
      value: selected,
      textContent: `${selected} · current (not in RelayX project list)`,
    }));
  }
  select.replaceChildren(...options);
  select.value = selected;
  if (!select.onchange) {
    select.onchange = () => {
      recoveryAgentSession = String(select.value || '').trim();
      recoverySessionDirty = true;
    };
  }
}

async function loadRecoveryAgentSessions(force = false) {
  if (recoveryAgentSessionsBusy || (recoveryAgentSessionsLoaded && !force)) return;
  recoveryAgentSessionsBusy = true;
  recoveryAgentSessionsError = '';
  renderRecoverySessionOptions();
  try {
    const resp = await fetch('/api/worker_sessions?scope=relayx', { cache: 'no-store' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) throw new Error(data.error || `HTTP ${resp.status}`);
    recoveryAgentSessions = Array.isArray(data.sessions) ? data.sessions.slice() : [];
    recoveryAgentSessions.sort((a, b) => (b.updated || 0) - (a.updated || 0));
    recoveryAgentSessionsLoaded = true;
  } catch (err) {
    recoveryAgentSessionsError = err.message || String(err);
  } finally {
    recoveryAgentSessionsBusy = false;
    renderRecoverySessionOptions();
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
    renderRecoverySessionOptions();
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

function syncedModelSearchResults(models, query, limit = Number.POSITIVE_INFINITY) {
  const needle = String(query || '').trim().toLowerCase();
  if (!needle) return [];
  const matches = [];
  const seen = new Set();
  for (const item of (models || [])) {
    const modelId = String(item || '').trim();
    const key = modelId.toLowerCase();
    if (!modelId || seen.has(key) || !key.includes(needle)) continue;
    seen.add(key);
    matches.push(modelId);
    if (matches.length >= limit) break;
  }
  return matches;
}

function toggleSyncedModel(modelId, locked) {
  const existing = modelRanking.some((entry) => splitModelRef(entry).base === modelId);
  if (!existing) {
    modelRanking = modelRanking.concat(modelId);
    modelRankingDirty = true;
  } else {
    modelRanking = modelRanking.filter((entry) => splitModelRef(entry).base !== modelId);
    modelRankingDirty = true;
  }
  renderModelRanking(locked);
  const line = $('agent_status_line');
  if (line) line.textContent = `${existing ? 'Disabled' : 'Enabled'} ${modelId}. Save ranking to apply this approved model list.`;
}

function toggleModelRowActions(row, control) {
  const list = $('model_ranking_list');
  const opening = !row.classList.contains('is-expanded');
  if (opening && list) {
    for (const other of list.querySelectorAll('.model-rank-row.is-expanded')) {
      if (other === row) continue;
      other.classList.remove('is-expanded');
      const otherControl = other.querySelector('.model-row-expander');
      if (otherControl) otherControl.setAttribute('aria-expanded', 'false');
    }
  }
  row.classList.toggle('is-expanded', opening);
  row.querySelectorAll('.model-row-expander, .model-actions-menu-toggle').forEach((toggle) => {
    toggle.setAttribute('aria-expanded', opening ? 'true' : 'false');
  });
}

function renderModelSearchResults(locked) {
  renderModelRanking(locked);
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
    const slot = {};
    const data = await post('/api/test_worker_model', { model: modelRef, session_id: sessionId }, null, true, slot);
    if (data && data.ok) {
      modelTestResults[modelRef] = { status: 'ok', latency_ms: data.latency_ms || 0, detail: data.detail || 'OK' };
      const secs = ((data.latency_ms || 0) / 1000).toFixed(1);
      if (line) line.textContent = `${modelRef} works (${secs}s).`;
    } else {
      const msg = slot.error || lastPostError || 'Probe failed';
      modelTestResults[modelRef] = { status: 'fail', latency_ms: 0, detail: msg };
      if (line) line.textContent = `${modelRef} failed: ${msg}`;
    }
  } catch (err) {
    const msg = err.message || String(err);
    modelTestResults[modelRef] = { status: 'fail', latency_ms: 0, detail: msg };
    if (line) line.textContent = `${modelRef} failed: ${msg}`;
  }
  renderModelRanking(locked);
}

async function persistModelTestSessionSelection(sessionId, input, control = null) {
  if (!input) return false;
  const session = String(sessionId || '').trim();
  input.value = session;
  const inputWasDisabled = !!input.disabled;
  const controlWasDisabled = !!(control && control.disabled);
  input.disabled = true;
  if (control) control.disabled = true;
  modelTestSessionDirty = true;
  try {
    const result = await post('/api/settings', { model_test_session: session }, null, true);
    const saved = !!result && input.value.trim() === session;
    if (saved) modelTestSessionDirty = false;
    return saved;
  } catch (error) {
    return false;
  } finally {
    input.disabled = inputWasDisabled || !!requestBusy;
    if (control) control.disabled = controlWasDisabled || !!requestBusy || !!modelTestSessionsBusy;
  }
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
        modelFallbackDirty = true;
        renderModelRanking(locked);
      };
    }
  }
  const fbStatus = $('model_fallback_status');
  if (fbStatus) {
    fbStatus.textContent = modelFallbackEnabled
      ? (modelRanking.length
          ? `Fallback preference saved as On (${modelRanking.length} ranked). Automation switches down this rank order on quota, rate-limit, or token-limit errors.`
          : 'Fallback is On, but no models are ranked yet. Search or sync models below.')
      : 'Fallback is off — RelayX will not impose a model order from here yet.';
  }
  const list = $('model_ranking_list');
  if (list && typeof list.replaceChildren === 'function') {
    const query = String(($('model_ranking_search') || {}).value || '').trim().toLowerCase();
    const enabledBases = new Set(modelRanking.map((entry) => splitModelRef(entry).base));
    const enabledRows = modelRanking.map((modelId, idx) => ({ modelId, enabled: true, idx }));
    const disabledRows = availableOpencodeModels
      .filter((modelId) => !enabledBases.has(modelId))
      .map((modelId) => ({ modelId, enabled: false, idx: -1 }));
    const displayRows = enabledRows.concat(disabledRows)
      .filter((entry) => !query || splitModelRef(entry.modelId).base.toLowerCase().includes(query));
    const testSig = modelRanking.map((m) => {
      const r = modelTestResults[m];
      return r ? `${r.status}:${r.latency_ms}` : '';
    }).join(',');
    const sig = `${modelRanking.join('\n')}|catalog:${availableOpencodeModels.join('\n')}|q:${query}|busy:${requestBusy || modelSyncBusy ? 1 : 0}|t:${testSig}`;
    if (!list.dataset) list.dataset = {};
    if (list.dataset.signature !== sig) {
      list.dataset.signature = sig;
      const enabledCount = enabledRows.length;
      const summary = Object.assign(document.createElement('div'), {
        className: 'model-list-summary',
        textContent: query
          ? `${displayRows.length} matching · ${displayRows.filter((entry) => entry.enabled).length} enabled`
          : `${availableOpencodeModels.length} synced · ${enabledCount} enabled`,
      });
      if (!displayRows.length) {
        list.replaceChildren(Object.assign(document.createElement('div'), {
          className: 'sub', textContent: query
            ? 'No synced models match this filter.'
            : 'No models synced yet. Click "Sync from OpenCode" to load the catalog.',
        }));
      } else {
        const rows = displayRows.map(({ modelId, enabled, idx }) => {
          const { base, variant } = splitModelRef(modelId);
          const row = document.createElement('div');
          row.className = enabled ? 'model-rank-row' : 'model-rank-row model-catalog-disabled';
          row.dataset.modelId = modelId;
          row.dataset.modelBase = base;
          if (!enabled) {
            const name = document.createElement('span');
            name.className = 'model-rank-name';
            name.textContent = base;
            name.title = modelId;
            const state = document.createElement('span');
            state.className = 'model-search-result-action';
            state.textContent = 'Disabled';
            const enableBtn = document.createElement('button');
            enableBtn.type = 'button';
            enableBtn.className = 'btn small-btn ghost model-catalog-toggle';
            enableBtn.textContent = 'Enable';
            enableBtn.setAttribute('aria-label', `Enable ${modelId}`);
            enableBtn.disabled = !!requestBusy || !!modelSyncBusy;
            enableBtn.onclick = () => toggleSyncedModel(base, locked);
            row.append(name, state, enableBtn);
            return row;
          }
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
          const name = document.createElement('button');
          name.type = 'button';
          name.className = 'model-rank-name model-row-expander';
          name.textContent = base;
          name.title = modelId;
          name.setAttribute('aria-expanded', 'false');
          name.onclick = () => toggleModelRowActions(row, name);
          const menuBtn = document.createElement('button');
          menuBtn.type = 'button';
          menuBtn.className = 'btn small-btn ghost model-actions-menu-toggle';
          menuBtn.textContent = '⋯';
          menuBtn.title = `Actions for ${modelId}`;
          menuBtn.setAttribute('aria-label', `Open actions for ${modelId}`);
          menuBtn.setAttribute('aria-haspopup', 'menu');
          menuBtn.setAttribute('aria-expanded', 'false');
          menuBtn.onclick = () => toggleModelRowActions(row, menuBtn);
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
          actions.setAttribute('role', 'menu');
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
          rmBtn.textContent = 'Disable';
          rmBtn.classList.add('model-catalog-toggle');
          rmBtn.title = 'Disable this model for fallback rotation';
          rmBtn.setAttribute('aria-label', `Disable ${modelId}`);
          rmBtn.disabled = !!requestBusy || !!modelSyncBusy;
          rmBtn.onclick = () => {
            toggleSyncedModel(base, locked);
          };
          actions.append(testBtn, upBtn, downBtn, rmBtn);
          row.append(rankInput, name, variantInput, menuBtn, actions);
          return row;
        });
        list.replaceChildren(summary, ...rows);
      }
    }
  }
  const searchInput = $('model_ranking_search');
  if (searchInput && !searchInput.oninput) {
    searchInput.oninput = () => renderModelSearchResults(locked);
    searchInput.onkeydown = (event) => {
      if (event.key === 'Escape') {
        searchInput.value = '';
        renderModelSearchResults(locked);
      } else if (event.key === 'Enter') {
        const query = String(searchInput.value || '').trim().toLowerCase();
        const exact = syncedModelSearchResults(availableOpencodeModels, query)
          .find((modelId) => modelId.toLowerCase() === query);
        if (exact) {
          const list = $('model_ranking_list');
          const row = list && [...list.querySelectorAll('.model-rank-row')]
            .find((item) => item.dataset.modelBase === exact);
          const toggle = row && row.querySelector('.model-catalog-toggle');
          if (toggle && !toggle.disabled) {
            event.preventDefault();
            toggle.click();
          }
        }
      }
    };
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
          if (line) line.textContent = fetched.length
            ? `Synced ${fetched.length} OpenCode models into the list. Enabled ranking is unchanged.`
            : 'OpenCode returned no models; the synced catalog is empty and the approved ranking is unchanged.';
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
        let addedFree = 0;
        for (const m of pool) {
          if (!isFreeModelId(m) || seenBases.has(m)) continue;
          seenBases.add(m);
          combined.push(m);
          addedFree += 1;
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
        if (line) line.textContent = addedFree
          ? `Enabled ${addedFree} synced free model(s); existing enabled models remain below them. Save ranking to persist.`
          : `No new synced free models were added; enabled free models are above enabled paid models. Save ranking to persist.`;
        renderModelRanking(locked);
      };
    }
  }
  const disableRangeBtn = $('disable_model_rank_range');
  const disableRangeInput = $('model_disable_rank_range');
  if (disableRangeBtn) {
    disableRangeBtn.disabled = !!requestBusy || !!modelSyncBusy || !modelRanking.length;
    if (!disableRangeBtn.onclick) {
      disableRangeBtn.onclick = () => {
        const line = $('agent_status_line');
        const raw = String(disableRangeInput && disableRangeInput.value || '').trim();
        const match = raw.match(/^(\d+)\s*-\s*(\d+)$/);
        if (!match) {
          if (line) line.textContent = 'Enter an inclusive rank range such as 10-25.';
          if (disableRangeInput && typeof disableRangeInput.focus === 'function') disableRangeInput.focus();
          return;
        }
        const first = Number(match[1]);
        const last = Number(match[2]);
        if (first < 1 || last < first || last > modelRanking.length) {
          if (line) line.textContent = `Range must be within ranks 1-${modelRanking.length}, with the first rank no greater than the last.`;
          if (disableRangeInput && typeof disableRangeInput.focus === 'function') disableRangeInput.focus();
          return;
        }
        const count = last - first + 1;
        modelRanking = modelRanking.slice(0, first - 1).concat(modelRanking.slice(last));
        modelRankingDirty = true;
        if (disableRangeInput) disableRangeInput.value = '';
        renderModelRanking(locked);
        if (line) line.textContent = `Disabled ${count} ranked model(s), ranks ${first}-${last}. Save ranking to persist.`;
      };
    }
  }
  const testSessSel = $('model_test_session_select');
  if (testSessSel) {
    testSessSel.disabled = !!requestBusy || !!modelTestSessionsBusy;
    if (!testSessSel.onchange) {
      testSessSel.onchange = async () => {
        const sid = testSessSel.value.trim();
        const input = $('model_test_session');
        if (!input) return;
        const saved = await persistModelTestSessionSelection(sid, input, testSessSel);
        const line = $('agent_status_line');
        if (line) line.textContent = saved
          ? 'Model test session saved and will stay selected until changed.'
          : 'Could not save the model test session; use Save ranking to retry.';
      };
    }
  }
  const testSessionInput = $('model_test_session');
  if (testSessionInput && !testSessionInput.oninput) {
    testSessionInput.oninput = () => { modelTestSessionDirty = true; };
  }
  if (testSessionInput && !testSessionInput.onchange) {
    testSessionInput.onchange = async () => {
      const saved = await persistModelTestSessionSelection(testSessionInput.value, testSessionInput);
      const line = $('agent_status_line');
      if (line) line.textContent = saved
        ? 'Model test session saved and will stay selected until changed.'
        : 'Could not save the model test session; use Save ranking to retry.';
    };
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
          modelFallbackDirty = false;
          modelTestSessionDirty = false;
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
  // --- Slot/session/model binding chooser ---
  const bindingEditor = $('agent_binding_editor');
  if (bindingEditor && typeof bindingEditor.replaceChildren === 'function') {
    const signature = project
      ? `${project.id}|${(project.pairs_raw || []).map((p) => `${p.id}:${p.worker_session || ''}`).join('|')}|${pair ? pair.id : ''}|models:${(modelRanking || []).join(',')}|catalog:${(availableOpencodeModels || []).join(',')}|locked:${locked ? 1 : 0}`
      : 'none';
    if (!bindingEditor.dataset) bindingEditor.dataset = {};
    if (bindingEditor.dataset.signature !== signature) {
      bindingEditor.dataset.signature = signature;
      bindingEditor.replaceChildren();
      if (!project) {
        bindingEditor.append(Object.assign(document.createElement('div'), { className: 'sub', textContent: 'Select a project first.' }));
      } else {
        const slotLabel = document.createElement('label');
        slotLabel.className = 'agent-binding-field';
        slotLabel.textContent = 'Slot';
        const slotSelect = document.createElement('select');
        slotSelect.className = 'agent-binding-slot-select';
        slotSelect.setAttribute('aria-label', 'Slot to bind');
        for (const candidate of (project.pairs_raw || [])) {
          const option = document.createElement('option');
          option.value = candidate.id || '';
          option.textContent = formatSlotName(candidate);
          option.disabled = !candidate.id;
          slotSelect.append(option);
        }
        slotSelect.value = pair && pair.id ? pair.id : '';
        slotSelect.onchange = () => {
          const next = (project.pairs_raw || []).find((candidate) => candidate.id === slotSelect.value);
          if (!next) return;
          if (typeof cockpitPairId !== 'undefined') cockpitPairId = next.id;
          if (typeof cockpitPairPrefs !== 'undefined') {
            cockpitPairPrefs[project.id] = next.id;
            if (typeof persistUi03 === 'function') persistUi03('tb-ui03-cockpit-pairs', cockpitPairPrefs);
          }
          renderAgentControls(locked);
        };
        slotLabel.append(slotSelect);

        const sessionLabel = document.createElement('label');
        sessionLabel.className = 'agent-binding-field';
        sessionLabel.textContent = 'Worker session';
        const sessionSelect = document.createElement('select');
        sessionSelect.className = 'agent-binding-session-select';
        sessionSelect.setAttribute('aria-label', 'Worker session to bind');
        const sessions = typeof modelTestSessions !== 'undefined' && Array.isArray(modelTestSessions) ? modelTestSessions : [];
        const currentSession = pair && pair.worker_session ? pair.worker_session : '';
        const sessionOptions = [Object.assign(document.createElement('option'), { value: '', textContent: sessions.length ? 'Select OpenCode session…' : 'Load sessions below…' })];
        for (const session of sessions) {
          const id = String(session.session_id || '').trim();
          if (!id) continue;
          const option = document.createElement('option');
          option.value = id;
          option.textContent = session.title ? `${session.title} · ${id.slice(0, 16)}…` : id;
          sessionOptions.push(option);
        }
        sessionSelect.replaceChildren(...sessionOptions);
        sessionSelect.value = currentSession;
        sessionSelect.onchange = () => {
          applySessionBtn.disabled = !!locked || !!requestBusy || !pair || !sessionSelect.value;
        };
        sessionLabel.append(sessionSelect);
        const loadBtn = document.createElement('button');
        loadBtn.type = 'button';
        loadBtn.className = 'btn small-btn ghost';
        loadBtn.textContent = 'Load sessions';
        loadBtn.disabled = !!requestBusy;
        loadBtn.onclick = async () => {
          try {
            const resp = await fetch('/api/worker_sessions', { cache: 'no-store' });
            const data = await resp.json();
            modelTestSessions = Array.isArray(data.sessions) ? data.sessions : [];
            modelTestSessionsLoaded = true;
            bindingEditor.dataset.signature = '';
            renderAgentControls(locked);
          } catch (error) {
            const line = $('agent_status_line');
            if (line) line.textContent = `Could not load sessions: ${error.message || error}`;
          }
        };
        const applySessionBtn = document.createElement('button');
        applySessionBtn.type = 'button';
        applySessionBtn.className = 'btn small-btn';
        applySessionBtn.textContent = 'Bind session';
        applySessionBtn.disabled = !!locked || !!requestBusy || !pair || !currentSession;
        applySessionBtn.onclick = async () => {
          if (!pair || !sessionSelect.value) return;
          const slot = {};
          applySessionBtn.disabled = true;
          const payload = { id: project.id, pair_id: pair.id, worker_kind: 'opencode', worker_session: sessionSelect.value,
            planner_kind: pair.planner_kind || 'chatgpt', planner_url: pair.planner_url || '', planner_session: pair.planner_session || '',
            worker: { kind: 'opencode', session: sessionSelect.value }, planner: pair.planner_kind === 'opencode'
              ? { kind: 'opencode', session: pair.planner_session || '' } : { kind: 'chatgpt', url: pair.planner_url || '' },
            name: project.name || '', auto_resume: !!project.auto_resume };
          const result = await post('/api/projects/save', payload, null, true, slot);
          const line = $('agent_status_line');
          if (line) line.textContent = result ? `Worker session bound to ${formatSlotName(pair)}.` : `Worker session change failed: ${slot.error || lastPostError || 'unknown error'}`;
          if (result && typeof refresh === 'function') await refresh();
          applySessionBtn.disabled = !!locked || !!requestBusy || !sessionSelect.value;
        };

        const modelLabel = document.createElement('label');
        modelLabel.className = 'agent-binding-field';
        modelLabel.textContent = 'Worker model';
        const modelSelect = document.createElement('select');
        modelSelect.className = 'agent-binding-model-select';
        modelSelect.setAttribute('aria-label', 'Worker model to bind');
        const currentModel = (eng && eng.worker_model) || '';
        const modelOptions = [];
        const seenModels = new Set();
        const addModelOption = (value, text) => {
          if (seenModels.has(value)) return;
          seenModels.add(value);
          const option = document.createElement('option');
          option.value = value;
          option.textContent = text;
          modelOptions.push(option);
        };
        if (currentModel) addModelOption(currentModel, `${currentModel} (current)`);
        addModelOption('', 'Session default (clear override)');
        for (const model of (Array.isArray(modelRanking) ? modelRanking : [])) {
          const value = String(model || '').trim();
          if (value) addModelOption(value, value);
        }
        modelSelect.replaceChildren(...modelOptions);
        modelSelect.value = currentModel;
        const applyModelBtn = document.createElement('button');
        applyModelBtn.type = 'button';
        applyModelBtn.className = 'btn small-btn';
        applyModelBtn.textContent = 'Bind model';
        applyModelBtn.disabled = !!locked || !!requestBusy || !pair;
        applyModelBtn.onclick = async () => {
          if (!pair) return;
          const slot = {};
          applyModelBtn.disabled = true;
          const result = await post('/api/change_worker_model', {
            project_id: project.id, pair_id: pair.id, model: modelSelect.value || '',
          }, null, true, slot);
          const line = $('agent_status_line');
          if (line) line.textContent = result && result.ok
            ? `Worker model bound to ${formatSlotName(pair)}: ${result.model || 'session default'}.`
            : `Model binding failed: ${slot.error || lastPostError || 'unknown error'}`;
          if (typeof refresh === 'function') await refresh();
          applyModelBtn.disabled = !!locked || !!requestBusy;
        };
        modelLabel.append(modelSelect);
        bindingEditor.append(slotLabel, sessionLabel, loadBtn, applySessionBtn, modelLabel, applyModelBtn);
      }
    }
  }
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
                fillModels(data.models.filter((m) => typeof m === 'string' && /^[^\s/]+\/(?:[^\s/]+\/)*[^\s/]+$/.test(m)));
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

// Key identifying the exact binding values a successful Verify covered.
// The drawer Save gate compares the current Planner URL + Worker session +
// project folder against the key recorded at Verify time; any edit changes
// the key and Save stays disabled until Verify succeeds again. Pure string
// formatting only — the backend save validation itself is unchanged.
function bindingVerifyKeyFor(plannerUrl, workerSession, projectName) {
  return `${String(plannerUrl || '').trim()}\n${String(workerSession || '').trim()}\n${String(projectName || '').trim()}`;
}

// Mirror of the backend prompt_create slug rules (basename, strip .txt,
// non [A-Za-z0-9._-] runs to '-', strip leading/trailing -._, lowercase),
// used only to preview the target path and detect a rename in the editor.
function templateSlug(name) {
  const base = String(name || '').replace(/\\/g, '/').split('/').pop() || '';
  const stem = base.endsWith('.txt') ? base.slice(0, -4) : base;
  return stem.replace(/[^a-zA-Z0-9._-]+/g, '-').replace(/^[-._]+|[-._]+$/g, '').toLowerCase();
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
  if (result && mine === selectSeq) { projectDraft = false; projectEditing = false; dirty = false; editingPairId = null; cockpitPairId = cockpitPairPrefs[id] || null; selectedProjectId = id; lastEditedProjectId = null; monitoringFormDirty = false; loopFormDirty = false; delete funnelCollapsed[id]; await refresh(); }
}

async function startOneProject(id, pairId) {
  // One Start with the target captured up front (project + optional
  // slot). Already-running counts as done; anything else reports
  // per-project without touching other cards or other slots.
  if (!id || projectDraft) return { ok: false, error: 'No project' };
  const eng = engineForPairByIds(id, pairId);
  if (eng && eng.status === 'running') { projectNotes[id] = 'Already running.'; return { ok: true, already: true }; }
  if (cardBusy[id]) { projectNotes[id] = 'Start failed: Start already in progress'; return { ok: false, error: 'Start already in progress' }; }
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
  if (!id || projectDraft || requestBusy) {
    const err = !id ? 'No project' : projectDraft ? 'Project draft in progress' : 'Another dashboard operation is in progress';
    const noteText = `Start failed: ${err}`;
    if (id && typeof projectNotes !== 'undefined' && projectNotes) projectNotes[id] = noteText;
    if (id && typeof showCockpitActionResult === 'function') showCockpitActionResult(noteText, id, pairId || null);
    return { ok: false, error: err };
  }
  const result = await startOneProject(id, pairId);
  const noteText = result && result.ok
    ? (result.already ? 'Already running.' : 'Started.')
    : `Start failed: ${(result && result.error) || 'unknown error'}`;
  if (typeof projectNotes !== 'undefined' && projectNotes) projectNotes[id] = noteText;
  if (typeof showCockpitActionResult === 'function') showCockpitActionResult(noteText, id, pairId || null);
  if (result && result.ok !== undefined) renderProjects();
  return result;
}

async function controlProject(action, id, label, pairId) {
  if (!id || projectDraft || requestBusy || cardBusy[id]) return null;
  cardBusy[id] = true; renderProjects();
  try {
    const result = await post(`/api/${action}`, pairPayload(id, pairId), null, true);
    const noteText = result ? `${label}.` : `${label} failed: ${lastPostError || 'unknown error'}`;
    projectNotes[id] = noteText;
    if (typeof showCockpitActionResult === 'function') showCockpitActionResult(noteText, id, pairId || null);
    renderProjects();
    return result;
  } finally { delete cardBusy[id]; }
}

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

async function openBindingDrawer(projectId, pairId, triggerEl) {
  if (!projectId) return;
  bindingDrawerReturnFocusEl = triggerEl
    || (typeof document !== 'undefined' && document.activeElement && document.activeElement !== document.body ? document.activeElement : null);
  closeSidebarMobile();
  if (selectedProjectId !== projectId) {
    await selectProject(projectId);
    if (selectedProjectId !== projectId) {
      // Selection did not land (busy or failed): opening the drawer now
      // would edit the wrong project and fail the save revalidation.
      if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
        projectNotes[projectId] = 'Could not select this project — binding drawer not opened. Try again.';
      }
      if (typeof renderActiveOverview === 'function') renderActiveOverview();
      return;
    }
  }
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
  // Verify-before-Save gate (Batch 5, UI-only): Save stays disabled until
  // Verify destinations has succeeded for the exact current Planner URL +
  // Worker session + folder. Backend validation is unchanged (the API still
  // accepts unverified saves); this only clarifies the drawer sequence.
  let verifiedBindingKey = '';
  const currentBindingVerifyKey = () => {
    const editNowGate = (typeof draftEdits !== 'undefined' && draftEdits[key]) ? draftEdits[key] : edit;
    const urlNow = (typeof plannerInput !== 'undefined' && plannerInput)
      ? plannerInput.value : (editNowGate.planner_url || '');
    return bindingVerifyKeyFor(urlNow, editNowGate.worker_session || '', editNowGate.name || edit.name || '');
  };
  const refreshSaveGate = () => {
    if (!saveBtn) return;
    const verifiedNow = verifiedBindingKey !== '' && verifiedBindingKey === currentBindingVerifyKey();
    saveBtn.disabled = !previewSeeded || !!requestBusy || !!cardBusy[projectId] || !verifiedNow;
    saveBtn.title = verifiedNow
      ? ''
      : 'Verify destinations first — the entered Planner URL and Worker session must verify before saving';
  };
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
    refreshSaveGate();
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
      refreshSaveGate();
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
  const sequenceNote = document.createElement('div');
  sequenceNote.className = 'sub binding-sequence-note';
  sequenceNote.textContent = 'Sequence: enter the Planner URL and pick a Worker session, then Verify destinations, then Save. Save stays disabled until Verify succeeds for the exact entered values.';
  newSec.append(sequenceNote);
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
    refreshSaveGate();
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
  let slotAutoResume = pair.auto_resume != null ? !!pair.auto_resume
    : !!(project.auto_resume && resolvedPairId === project.active_pair_id);
  autoBtn.setAttribute('aria-checked', String(slotAutoResume));
  autoBtn.disabled = !previewSeeded || requestBusy || !resolvedPairId;
  const knob = document.createElement('span');
  knob.className = 'toggle-knob';
  const autoState = document.createElement('span');
  autoState.className = 'toggle-state';
  autoState.textContent = slotAutoResume ? 'On' : 'Off';
  autoBtn.append(knob, autoState);
  autoBtn.onclick = async () => {
    if (!resolvedPairId) return;
    const next = !slotAutoResume;
    const result = await post('/api/settings', { auto_resume: next, project_id: projectId, pair_id: resolvedPairId });
    if (result) {
      slotAutoResume = next;
      autoBtn.setAttribute('aria-checked', String(!!next));
      autoState.textContent = next ? 'On' : 'Off';
    } else {
      projectNotes[projectId] = `Auto-resume update failed: ${lastPostError || 'unknown error'}`;
    }
  };
  const autoLabel = document.createElement('span');
  autoLabel.className = 'sub';
  autoLabel.textContent = 'Auto-resume this slot after restart';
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
      verifiedBindingKey = bindingVerifyKeyFor(url, sess, editNow.name || edit.name || '');
      refreshSaveGate();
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
    if (verifiedBindingKey === '' || verifiedBindingKey !== currentBindingVerifyKey()) {
      if (statusEl) statusEl.textContent = 'Verify destinations first — the entered Planner URL and Worker session must verify before saving.';
      refreshSaveGate();
      return;
    }
    if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = 'Saving…'; }
    await commitProject(projectId, false);
    if (!draftEdits[projectId]) { closeBindingDrawer(); return; }
    if (saveBtn) saveBtn.textContent = primaryLabel;
    refreshSaveGate();
  };
  if (saveBtn) {
    refreshSaveGate();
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

async function connectionAction(action, id, label, pairId) {
  if (!id || projectDraft || requestBusy || cardBusy[id]) return;
  cardBusy[id] = true; renderProjects();
  const slot = {};
  const payload = { project_id: id };
  if (pairId) payload.pair_id = pairId;
  try {
    const result = await post(`/api/${action}`, payload, null, true, slot);
    const noteText = result ? `${label}.` : `${label} failed: ${slot.error || lastPostError || 'unknown error'}`;
    projectNotes[id] = noteText;
    if (typeof showCockpitActionResult === 'function') showCockpitActionResult(noteText, id, pairId || null);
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

function closeAddProjectModal() {
  const returnFocus = addProjectReturnFocus;
  addProjectReturnFocus = null;
  projectDraft = false; projectEditing = false; dirty = false;
  delete draftEdits['__draft__'];
  delete configMounts['__draft__'];
  delete configMountStamps['__draft__'];
  const modal = $('add_project_modal');
  if (modal) {
    if (typeof closeDialogElement === 'function') closeDialogElement(modal);
    else modal.hidden = true;
  }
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
  setBtn('database_download_link', (el) => { el.disabled = !state.canDownload; });
  setBtn('database_export_link', (el) => { el.disabled = !state.canDownload; });
  setBtn('database_refresh_btn', (el) => { el.disabled = !state.initialized; });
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
      const download = document.createElement('button');
      download.type = 'button';
      download.className = 'btn small-btn ghost';
      download.textContent = 'Download';
      download.onclick = async () => {
        try {
          const resp = await fetch(`/api/database/download?name=${encodeURIComponent(backup.name)}`,
            { headers: { 'X-CSRF-Token': typeof csrf === 'string' ? csrf : '' } });
          if (!resp.ok) throw new Error(`Download failed (${resp.status})`);
          const blob = await resp.blob();
          const url = URL.createObjectURL(blob);
          const link = document.createElement('a');
          link.href = url;
          link.download = backup.name;
          if (typeof link.click === 'function') link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (e) { /* download failure leaves panel state unchanged */ }
      };
      row.appendChild(download);
      row.appendChild(document.createTextNode(' · '));
      const del = document.createElement('button');
      del.type = 'button';
      del.className = 'btn small-btn danger';
      del.textContent = 'Delete';
      del.onclick = () => {
        if (typeof window !== 'undefined' && typeof window.confirm === 'function'
            && !window.confirm(`Delete database backup "${backup.name}"? This cannot be undone.`)) return;
        void databaseAction('/api/database/backup_delete', { name: backup.name }, 'Backup deleted.');
      };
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

function selectConfigTab(key, persist = false) {
  const tab = CONFIG_TABS.includes(key) ? key : 'runtime';
  if (tab === 'templates' && typeof loadTemplates === 'function') loadTemplates();
  if (tab === 'agents') {
    if (typeof renderAgentCatalog === 'function') renderAgentCatalog();
    if (typeof loadRecoveryAgentSessions === 'function') void loadRecoveryAgentSessions(false);
  }
  if (tab === 'models') {
    if (typeof renderModelRanking === 'function') renderModelRanking(typeof currentUiLocked === 'function' ? currentUiLocked() : false);
    if (typeof loadModelTestSessions === 'function') void loadModelTestSessions(false);
  }
  if (tab === 'data' && typeof refreshDatabasePanel === 'function') void refreshDatabasePanel();
  document.querySelectorAll('[data-config-tab]').forEach((button) => {
    const on = button.dataset.configTab === tab;
    button.setAttribute('aria-selected', String(on));
    button.tabIndex = on ? 0 : -1;
    button.classList.toggle('active', on);
  });
  CONFIG_TABS.forEach((name) => { const panel = $(`cfg-group-${name}`); if (panel) panel.hidden = name !== tab; });  if (persist) persistUi03('tb-ui03-cfgtab', tab);
}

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
  if (editor) {
    if (typeof closeDialogElement === 'function') closeDialogElement(editor);
    else editor.hidden = true;
  }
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
  const prefixEl = $('template_editor_prefix');
  if (prefixEl) prefixEl.textContent = `prompts/${worker ? 'worker/' : ''}`;
  const nameInput = $('template_editor_name');
  if (nameInput) {
    const stem = relPath.split('/').pop().replace(/\.txt$/, '');
    nameInput.value = templateMode === 'create' ? (templateFile.name || stem) : stem;
    nameInput.oninput = () => {
      templateDirty = true;
    };
  }
  const textarea = $('template_editor_text');
  if (textarea) { textarea.value = file.text || ''; }
  templateDirty = false;
  templateArmed = false;
  const editor = $('cfg-template-editor');
  if (editor) {
    if (typeof openDialogElement === 'function') openDialogElement(editor);
    else editor.hidden = false;
  }
  const status = $('template_editor_status');
  if (status) status.textContent = '';
  if (textarea && typeof textarea.focus === 'function') textarea.focus();
}

function toggleTemplateRowActions(row, control) {
  const list = row && row.parentElement;
  const opening = !row.classList.contains('is-expanded');
  if (opening && list) {
    for (const other of list.querySelectorAll('.template-row.is-expanded')) {
      if (other === row) continue;
      other.classList.remove('is-expanded');
      const otherControl = other.querySelector('.template-actions-menu-toggle');
      if (otherControl) otherControl.setAttribute('aria-expanded', 'false');
    }
  }
  row.classList.toggle('is-expanded', opening);
  control.setAttribute('aria-expanded', opening ? 'true' : 'false');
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
    // Title is a plain label, not an action: opening the editor lives on
    // the Edit button (and the row menu toggle), so the name box itself is
    // not a clickable target.
    const titleLabel = document.createElement('span');
    titleLabel.className = 'template-file' + (templateFile && templateFile.path === relPath ? ' is-active' : '');
    if (titleLabel.dataset) titleLabel.dataset.templatePath = relPath;
    titleLabel.textContent = file.label || file.id;
    titleLabel.title = `prompts/${relPath}`;

    const menuBtn = document.createElement('button');
    menuBtn.type = 'button';
    menuBtn.className = 'btn small-btn ghost template-actions-menu-toggle';
    menuBtn.textContent = '⋯';
    menuBtn.title = `Actions for ${file.label || file.id}`;
    menuBtn.setAttribute('aria-label', `Open actions for ${file.label || file.id}`);
    menuBtn.setAttribute('aria-haspopup', 'menu');
    menuBtn.setAttribute('aria-expanded', 'false');
    menuBtn.onclick = () => toggleTemplateRowActions(row, menuBtn);

    const actions = document.createElement('span');
    actions.className = 'template-row-actions';
    actions.setAttribute('role', 'menu');

    const copyBtn = document.createElement('button');
    copyBtn.setAttribute('role', 'menuitem');
    copyBtn.type = 'button';
    copyBtn.className = 'btn small-btn ghost';
    copyBtn.textContent = 'Copy';
    copyBtn.title = `Copy prompts/${relPath}`;
    copyBtn.onclick = () => { void copyTemplateText(file.text, file.label || file.id, $('templates_status')); };

    const editBtn = document.createElement('button');
    editBtn.setAttribute('role', 'menuitem');
    editBtn.type = 'button';
    editBtn.className = 'btn small-btn ghost';
    editBtn.textContent = 'Edit';
    editBtn.title = `View / edit prompts/${relPath}`;
    editBtn.onclick = () => openTemplateEditor(file, listEl, worker, 'edit');

    const delBtn = document.createElement('button');
    delBtn.setAttribute('role', 'menuitem');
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
    row.append(titleLabel, menuBtn, actions);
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
