// Shared Planner transport presentation and queue controls.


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

function backgroundSubmissionView(data) {
  const on = !!(data && data.background_submission);
  return { on, state: on ? 'On' : 'Off',
    effective: `Effective mode: ${on ? 'background' : 'foreground'}` };
}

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

function backgroundMethodView(data) {
  const method = data && data.background_method === 'enter' ? 'enter' : 'dom-click';
  return { method,
    label: method === 'dom-click' ? 'Send button click (recommended)' : 'Enter',
    effective: `Effective method: ${method === 'dom-click' ? 'send button click' : 'Enter'}` };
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
  const overrideBtn = (label, armedLabel, titleText, entry, action, extra, forceDisabled) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn small-btn danger';
    btn.textContent = label;
    btn.title = titleText;
    const pair = entry ? findEntryPair(entry)
      : (typeof selectedProjectId !== 'undefined' && selectedProjectId
        ? { projectId: selectedProjectId, pairId: typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null }
        : null);
    btn.disabled = !pair || !!forceDisabled || typeof post !== 'function';
    if (!pair) btn.title = 'Pair for this queue entry not found';
    else if (forceDisabled) btn.title = 'Already at that end of the queue';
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
      line.append(
        overrideBtn('Move up', 'Confirm move up',
          'Move this queued operation one position earlier (shared queue: other slots behind it may be delayed)',
          entry, '/api/reorder_transport_waiter',
          { request_id: entry.request_id || '', direction: -1 }, entry.position <= 1),
        overrideBtn('Move down', 'Confirm move down',
          'Move this queued operation one position later (shared queue: other slots behind it may start sooner)',
          entry, '/api/reorder_transport_waiter',
          { request_id: entry.request_id || '', direction: 1 },
          entry.position >= rows.pending.length),
        overrideBtn('Cancel wait', 'Confirm cancel',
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

function openTransportQueueOverlay() {
  const modal = $('transport_queue_modal');
  const body = $('transport_queue_overlay_body');
  const panel = $('transport_panel');
  if (!modal || !body || !panel) return;
  if (!transportPanelHome) {
    transportPanelHome = { parent: panel.parentNode, next: panel.nextSibling };
  }
  body.appendChild(panel);
  if (modal.dataset && modal.dataset.closeWired !== 'true' && typeof modal.addEventListener === 'function') {
    modal.dataset.closeWired = 'true';
    modal.addEventListener('close', () => closeTransportQueueOverlay());
  }
  if (typeof openDialogElement === 'function') openDialogElement(modal);
  else modal.hidden = false;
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
  if (modal) {
    if (typeof closeDialogElement === 'function') closeDialogElement(modal);
    else modal.hidden = true;
  }
}
