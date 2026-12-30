// Overview cockpit, flow visualization and live status.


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
  const lastDir = eng && eng.last_confirmed_delivery ? eng.last_confirmed_delivery.direction
    : (eng && eng.last_message_detail ? eng.last_message_detail.direction : null);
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
  const pausedNow = typeof isPairPaused === 'function' && isPairPaused(eng);
  const mapPaused = (entry) => pausedNow && entry.state === 'Idle' ? { ...entry, state: 'Paused' } : entry;
  return [
    mapPaused({ label: 'Planner', state: plannerOut }),
    mapPaused({ label: 'Worker', state: worker }),
    mapPaused({ label: 'Planner verdict', state: plannerBack,
      tone: expected === 'planner' && !isStopped ? plannerView.tone : undefined }),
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
    if (state === 'Paused' || state === 'Question pending' || String(state).startsWith('Queued') || String(state).startsWith('Busy')) return 'held';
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

if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('click', (event) => {
    const menu = typeof $ === 'function' ? $('cockpit_start_menu') : null;
    const btn = typeof $ === 'function' ? $('cockpit_start_menu_btn') : null;
    if (!menu || menu.hidden) return;
    const target = event && event.target;
    if (target && ((typeof menu.contains === 'function' && menu.contains(target))
        || (btn && typeof btn.contains === 'function' && btn.contains(target)))) return;
    menu.hidden = true;
    if (btn && typeof btn.setAttribute === 'function') btn.setAttribute('aria-expanded', 'false');
  });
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
  // Waiting on the Planner (e.g. it declined for authorization and the
  // owner has since talked to it directly): offer an immediate retry so
  // the freshly produced prompt is extracted now, not after backoff.
  if (seat === 'planner' && project) {
    const eng = typeof pairEngFor === 'function' ? pairEngFor(project, pair) : null;
    if (eng && eng.status === 'running' && eng.expected_speaker === 'planner' && !eng.unresolved) {
      items.push(makeItem('Retry · Get Planner message now', null, () => {
        closeFlowNodeMenu(false);
        if (!selectedProjectId || typeof post !== 'function') return;
        const payload = typeof pairPayload === 'function'
          ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
          : { project_id: selectedProjectId };
        const slot = {};
        void (async () => {
          const result = await post('/api/retry_now', payload, null, true, slot);
          projectNotes[selectedProjectId] = result && result.ok
            ? 'Retry requested — checking the Planner for a new message now.'
            : `Retry now failed: ${(result && (result.error || result.status)) || slot.error || lastPostError || 'unknown error'}`;
          if (typeof renderActiveOverview === 'function') renderActiveOverview();
        })();
      }, false, '', 'Clear Planner waits/backoffs and check for a new Planner message immediately'));
    }
  }
  // Waiting on the Worker (e.g. it could not finish or report because of
  // a token/model issue and the owner has since fixed it or talked to
  // the Worker directly): offer an immediate retry so the loop rechecks
  // the Worker now and extracts any finished report, not after backoff.
  if (seat !== 'planner' && project) {
    const eng = typeof pairEngFor === 'function' ? pairEngFor(project, pair) : null;
    const pendingQ = eng && eng.worker_observation && eng.worker_observation.pending_question;
    if (eng && eng.status === 'running' && eng.expected_speaker === 'worker'
        && !eng.unresolved && !pendingQ) {
      items.push(makeItem('Retry · Get Worker report now', null, () => {
        closeFlowNodeMenu(false);
        if (!selectedProjectId || typeof post !== 'function') return;
        const payload = typeof pairPayload === 'function'
          ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
          : { project_id: selectedProjectId };
        const slot = {};
        void (async () => {
          const result = await post('/api/retry_now', payload, null, true, slot);
          projectNotes[selectedProjectId] = result && result.ok
            ? 'Retry requested — checking the Worker for a report now.'
            : `Retry now failed: ${(result && (result.error || result.status)) || slot.error || lastPostError || 'unknown error'}`;
          if (typeof renderActiveOverview === 'function') renderActiveOverview();
        })();
      }, false, '', 'Clear Worker waits/backoffs and check for a completed Worker report immediately'));
    }
  }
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
    items.push(makeItem('Edit kickstart prompt…', null, () => {
      closeFlowNodeMenu(false);
      if (typeof openKickstartDrawer === 'function') openKickstartDrawer(false);
    }, false, '', 'Edit the kickstart prompt and new-session message for this slot'));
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
            renderModelList(data.models.filter((m) => typeof m === 'string' && /^[^\s/]+\/(?:[^\s/]+\/)*[^\s/]+$/.test(m)));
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
      items.push(makeItem('Retry · Start fresh', null, () => {
        closeFlowNodeMenu(false);
        if (selectedProjectId && typeof startProject === 'function') {
          startProject(selectedProjectId, cockpitPairIdForSelected());
        }
      }));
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
  // Anchor beside the clicked node in viewport coordinates. The flow
  // section is tall (timer, live strip, start panel), so the old
  // section-relative top:54% stranded the menu far below the click.
  if (trigger && typeof trigger.getBoundingClientRect === 'function'
      && typeof window !== 'undefined' && window.innerWidth && menu.style) {
    const rect = trigger.getBoundingClientRect();
    const w = menu.offsetWidth || 220;
    const h = menu.offsetHeight || 200;
    let x = index === 1 ? rect.left + rect.width / 2 - w / 2 : index === 2 ? rect.right - w : rect.left;
    x = Math.max(8, Math.min(x, Math.max(8, window.innerWidth - w - 8)));
    let y = rect.bottom + 8;
    if (y + h > window.innerHeight - 8) y = Math.max(8, rect.top - h - 8);
    menu.style.cssText = `position:fixed;left:${x}px;top:${y}px;right:auto;transform:none;z-index:60;`;
  }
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
  const timerParts = [`${el.dataset.baseLabel || 'Turn'} ${formatDurationHMS(elapsed)}`];
  if (el.dataset.countersText) timerParts.push(el.dataset.countersText);
  if (el.dataset.phaseText) timerParts.push(el.dataset.phaseText);
  el.textContent = timerParts.join(' · ');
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
  {
    const counters = eng.counters || {};
    const exchanges = pair.activity && pair.activity.exchanges;
    const counterParts = [
      counters.cycle_count != null ? `Cycle ${counters.cycle_count}` : null,
      counters.total_cycle_count != null ? `Total ${counters.total_cycle_count}` : null,
      exchanges ? `${exchanges} exh` : null,
    ].filter(Boolean);
    if (countersEl) {
      countersEl.textContent = [
        counters.cycle_count ? `Cycle ${counters.cycle_count}` : null,
        counters.total_cycle_count != null ? `Total ${counters.total_cycle_count}` : null,
        counters.turn_elapsed_seconds != null ? `Turn ${formatDurationHMS(counters.turn_elapsed_seconds)}` : null,
        counters.run_elapsed_seconds != null ? `Elapsed ${formatDurationHMS(counters.run_elapsed_seconds)}` : null,
        exchanges ? `${exchanges} exchanges` : null,
        exchanges >= 150 ? 'Planner rotation due (~150 exchanges)' : null,
      ].filter(Boolean).join(' · ');
    }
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
        flowTimerEl.dataset.countersText = counterParts.join(' · ');
        flowTimerEl.hidden = false;
        flowTimerEl.textContent = [`${baseLabel} ${formatDurationHMS(baseSeconds)}`,
          ...(counterParts.length ? [counterParts.join(' · ')] : []),
          flowTimerEl.dataset.phaseText].filter(Boolean).join(' · ');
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
    if (startBtn.classList && typeof startBtn.classList.toggle === 'function') {
      const pausedNow = isPairPaused(eng);
      startBtn.classList.toggle('primary', !pausedNow);
      startBtn.classList.toggle('ghost', pausedNow);
    }
    startBtn.title = eng.status === 'running' || eng.status === 'starting'
      ? 'Already running — Stop or Pause to change state'
      : eng.status === 'paused'
        ? 'Start fresh — discard the paused turn position and begin a new session with a fresh Planner kickoff (evidence kept, never re-sent). Use Resume turn flow to continue the paused turn instead.'
        : 'Start fresh — new session with a fresh Planner kickoff; Cycle resets, unconfirmed deliveries kept as evidence, never re-sent';
  }
  const stopBtn = $('cockpit_stop');
  if (stopBtn) {
    stopBtn.textContent = cardBusy[project.id] && eng.status === 'running' ? 'Stopping…' : 'Stop';
    stopBtn.disabled = busyNow || !(['running', 'paused', 'starting'].includes(eng.status) || isPairPaused(eng));
    stopBtn.title = 'Stop relay transport — ends the run; afterwards use Start fresh (Resume needs a paused turn)';
  }
  updateCockpitDetails(project, eng, pair);
  updateCockpitNow(eng, pair);
  const startPanel = $('cockpit_start_panel');
  if (startPanel) {
    const steps = Array.isArray(eng.start_steps) ? eng.start_steps : [];
    // Keep the start options reachable for every configured slot even
    // before any flow was recorded this session (steps list then empty,
    // narration falls back to phase text).
    const slotConfigured = typeof pairConfigured === 'function' && pairConfigured(pair);
    startPanel.hidden = !steps.length && !slotConfigured;
    {
      const startTitle = $('cockpit_start_title');
      const startingNow = eng.status === 'starting' || eng.phase === 'starting';
      if (startTitle) startTitle.textContent = startingNow ? 'Start flow — in progress' : steps.length ? 'Last start flow' : 'Start flow';
      const stepsList = $('cockpit_start_steps_list');
      if (stepsList && typeof stepsList.replaceChildren === 'function'
          && typeof document.createElement === 'function') {
        const stepIcons = { done: '✓', active: '●', pending: '○', failed: '✗', skipped: '⊘' };
        stepsList.replaceChildren(...steps.map((s) => {
          const li = document.createElement('li');
          li.className = `start-step is-${s.state || 'pending'}`;
          li.textContent = `${stepIcons[s.state] || '○'} ${s.label || s.id}${s.detail ? ` — ${s.detail}` : ''}`;
          return li;
        }));
      }
      // Live narration (shared helper): now, and what happens next.
      const narrationEl = $('cockpit_start_narration');
      if (narrationEl && typeof flowNarrationText === 'function') {
        // Single live voice in the flow area: the ticker speaks for
        // unresolved/paused states; start narration stays for flow steps.
        const suppressNarration = Boolean(eng.unresolved
          || (typeof isPairPaused === 'function' && isPairPaused(eng)));
        narrationEl.textContent = suppressNarration ? '' : flowNarrationText(steps, eng,
          typeof transportSnapshot !== 'undefined' ? transportSnapshot : null);
        narrationEl.hidden = !narrationEl.textContent;
      }
      const kickoffTextEl = $('cockpit_kickoff_text');
      const kickoffSummary = $('cockpit_kickoff_summary');
      if (kickoffSummary) {
        kickoffSummary.textContent = eng.kickoff_override
          ? 'Kickstart prompt: custom text saved for next start'
          : 'Kickstart prompt: generated default on Start';
      }
      const editable = eng.status !== 'running' && eng.status !== 'starting';
      if (kickoffTextEl) {
        kickoffTextEl.disabled = !editable;
        if (document.activeElement !== kickoffTextEl) {
          kickoffTextEl.value = eng.kickoff_prompt || eng.kickoff_default_prompt || '';
        }
      }
      const kickoffHint = $('cockpit_kickoff_hint');
      if (kickoffHint) {
        // Derive from the recorded kickoff step so a parked/skipped or
        // long-finished kickoff never reads as still being sent.
        const kickoffStep = steps.find((s) => s && s.id === 'kickoff') || null;
        kickoffHint.textContent = eng.kickoff_override
          ? 'Custom prompt — used on next start'
          : kickoffStep && kickoffStep.state === 'done' ? 'Kickoff sent to the Planner'
          : kickoffStep && kickoffStep.state === 'skipped' ? (kickoffStep.detail || 'Kickoff skipped on this start')
          : kickoffStep && kickoffStep.state === 'failed' ? 'Kickoff failed — see Last start flow'
          : eng.kickoff_pending || (kickoffStep && kickoffStep.state === 'active') ? 'Sending…'
          : kickoffStep && kickoffStep.state === 'pending' && !editable ? 'No kickoff sent on this start — see the start flow above'
          : editable ? 'Sent to the Planner on Start' : 'Prompt being sent';
      }
      const startWithKickoffPrompt = async () => {
        if (typeof post !== 'function' || !selectedProjectId) return;
        const payload = typeof pairPayload === 'function'
          ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
          : { project_id: selectedProjectId };
        const promptText = kickoffTextEl ? String(kickoffTextEl.value || '').trim() : '';
        if (promptText) payload.kickoff_prompt = promptText;
        const slot = {};
        const result = await post('/api/start', payload, null, true, slot);
        const statusEl = $('cockpit_kickoff_status');
        if (statusEl) {
          statusEl.textContent = result && result.ok
            ? 'Starting with this prompt…'
            : `Start failed: ${slot.error || lastPostError || 'unknown error'}`;
        }
        if (typeof refresh === 'function') await refresh();
      };
      const startMenuBtn = $('cockpit_start_menu_btn');
      const startMenu = $('cockpit_start_menu');
      const startNewSession = async () => {
        if (typeof post !== 'function' || !selectedProjectId || !startMenuBtn) return;
        if (!startMenuBtn.dataset) startMenuBtn.dataset = {};
        const expectedTitle = typeof nextSessionTitlePreview === 'function'
          ? nextSessionTitlePreview(project, pair) : null;
        const armKey = `${project.id}:${pair.id || ''}`;
        const statusEl = $('cockpit_kickoff_status');
        const newSessionTextEl = $('cockpit_new_session_text');
        if (startMenuBtn.dataset.armKey !== armKey) {
          startMenuBtn.dataset.armKey = armKey;
          if (statusEl) {
            statusEl.textContent = `New session ${expectedTitle || ''}: write the message below, then Start ▾ → Start with new session again to confirm and switch.`;
          }
          if (typeof openKickstartDrawer === 'function') openKickstartDrawer(true);
          else if (newSessionTextEl && typeof newSessionTextEl.focus === 'function') newSessionTextEl.focus();
          setTimeout(() => {
            if (startMenuBtn.dataset && startMenuBtn.dataset.armKey === armKey) {
              delete startMenuBtn.dataset.armKey;
            }
          }, 30000);
          return;
        }
        delete startMenuBtn.dataset.armKey;
        const payload = typeof pairPayload === 'function'
          ? pairPayload(selectedProjectId, typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() : null)
          : { project_id: selectedProjectId };
        const promptText = newSessionTextEl ? String(newSessionTextEl.value || '').trim() : '';
        if (promptText) payload.message = promptText;
        if (expectedTitle) payload.expected_title = expectedTitle;
        const slot = {};
        const result = await post('/api/start_new_session', payload, null, true, slot);
        if (statusEl) {
          statusEl.textContent = result && result.ok
            ? `Switched to new session ${result.session_title || expectedTitle || ''}...`
            : `New session failed: ${slot.error || lastPostError || 'unknown error'}`;
        }
        if (typeof refresh === 'function') await refresh();
      };
      if (startMenuBtn && startMenu) {
        if (!startMenuBtn.dataset) startMenuBtn.dataset = {};
        startMenuBtn.disabled = !!requestBusy;
        startMenuBtn.onclick = () => {
          const opening = startMenu.hidden;
          if (opening) {
            const makeStartItem = (label, handler, disabled) => {
              const item = document.createElement('button');
              item.type = 'button';
              item.className = 'cockpit-flow-menu-item';
              item.setAttribute('role', 'menuitem');
              item.textContent = label;
              item.disabled = !!disabled;
              item.onclick = async () => {
                startMenu.hidden = true;
                startMenuBtn.setAttribute('aria-expanded', 'false');
                await handler();
              };
              return item;
            };
            const items = [];
            items.push(makeStartItem('Start fresh — existing session', async () => {
              if (selectedProjectId && typeof startProject === 'function') {
                startProject(selectedProjectId, cockpitPairIdForSelected());
              }
            }, eng.status === 'running' || eng.status === 'starting'));
            items.push(makeStartItem('Start with prompt above', startWithKickoffPrompt,
              !editable || !!requestBusy));
            items.push(makeStartItem('Edit kickstart prompt…', async () => {
              if (typeof openKickstartDrawer === 'function') openKickstartDrawer(false);
            }));
            if (typeof isPairPaused === 'function' && isPairPaused(eng)) {
              items.push(makeStartItem('Resume turn flow', async () => {
                const b = $('cockpit_pause');
                if (b && typeof b.click === 'function') b.click();
              }));
            }
            const isChatgptPlanner = pair.planner_kind !== 'opencode';
            const armed = startMenuBtn.dataset.armKey === `${project.id}:${pair.id || ''}`;
            const expectedTitle = typeof nextSessionTitlePreview === 'function'
              ? nextSessionTitlePreview(project, pair) : null;
            items.push(makeStartItem(
              armed ? `Confirm new session ${expectedTitle || ''} and switch` : 'Start with new session…',
              startNewSession, !isChatgptPlanner || !!requestBusy || !!eng.pending || !!eng.unresolved));
            if (typeof startMenu.replaceChildren === 'function' && typeof document.createElement === 'function') {
              startMenu.replaceChildren(...items);
            }
          }
          startMenu.hidden = !opening;
          startMenuBtn.setAttribute('aria-expanded', String(opening));
        };
      }
      const kickoffEditBtn = $('cockpit_kickoff_edit');
      if (kickoffEditBtn) {
        kickoffEditBtn.onclick = () => {
          if (typeof openKickstartDrawer === 'function') openKickstartDrawer(false);
        };
      }
      const kickoffDoneBtn = $('cockpit_kickoff_done');
      if (kickoffDoneBtn) {
        kickoffDoneBtn.onclick = () => {
          if (typeof closeKickstartDrawer === 'function') closeKickstartDrawer();
        };
      }
      const kickoffResetBtn = $('cockpit_kickoff_reset');
      if (kickoffResetBtn) {
        kickoffResetBtn.onclick = () => {
          if (kickoffTextEl) kickoffTextEl.value = eng.kickoff_default_prompt || '';
        };
      }
      const autoToggle = $('cockpit_autoresume_toggle');
      if (autoToggle && pair && pair.id) {
        const effective = pair.auto_resume != null ? !!pair.auto_resume
          : !!(project.auto_resume && pair.id === project.active_pair_id);
        if (document.activeElement !== autoToggle) {
          autoToggle.setAttribute('aria-checked', String(effective));
          const autoState = typeof autoToggle.querySelector === 'function'
            ? autoToggle.querySelector('.toggle-state') : null;
          if (autoState) autoState.textContent = effective ? 'On' : 'Off';
        }
        const intent = eng.operator_intent
          || (isPairPaused(eng) ? 'paused' : null)
          || (eng.status === 'running' ? 'running' : null);
        const outcomeEl = $('cockpit_autoresume_outcome');
        if (outcomeEl) {
          outcomeEl.textContent = eng.emergency_stopped
            ? 'Emergency hold — stays stopped on restart'
            : intent === 'stopped' ? 'Stopped — stays stopped on restart'
            : pair.auto_resume === false ? 'Auto-resume off — will not start on restart'
            : intent === 'paused' ? 'Paused — stays paused on restart (Resume manually)'
            : effective ? 'Auto-resume on — starts on restart if boundary clean'
            : intent === 'running' ? 'Was running — resumes on restart if boundary clean'
            : 'Not started on restart';
        }
        autoToggle.disabled = !!requestBusy;
        autoToggle.onclick = async () => {
          if (typeof post !== 'function' || !selectedProjectId) return;
          const result = await post('/api/settings',
            { auto_resume: !effective, project_id: selectedProjectId, pair_id: pair.id });
          const statusEl = $('cockpit_kickoff_status');
          if (!result && statusEl) {
            statusEl.textContent = `Auto-resume update failed: ${lastPostError || 'unknown error'}`;
          }
          if (typeof refresh === 'function') await refresh();
        };
      }
      // Folded start details: the summary bar stays visible; steps and the
      // auto-resume row fold behind Details unless a start is in progress,
      // a step failed, or the operator toggled them open for this slot.
      const summaryMeta = $('cockpit_start_summary_meta');
      if (summaryMeta) {
        const autoText = autoToggle && typeof autoToggle.getAttribute === 'function'
          ? (autoToggle.getAttribute('aria-checked') === 'true' ? 'Auto-resume On' : 'Auto-resume Off') : '';
        summaryMeta.textContent = autoText;
      }
      const detailsEl = $('cockpit_start_details');
      const detailsBtn = $('cockpit_start_details_btn');
      if (detailsEl && detailsBtn) {
        if (!startPanel.dataset) startPanel.dataset = {};
        const pairKeyNow = `${project.id}:${pair.id || ''}`;
        if (startPanel.dataset.pairKey !== pairKeyNow) {
          startPanel.dataset.pairKey = pairKeyNow;
          delete startPanel.dataset.detailsOverride;
        }
        const hasFailed = steps.some((s) => s && s.state === 'failed');
        const override = startPanel.dataset.detailsOverride;
        const showDetails = override ? override === 'open' : (startingNow || hasFailed);
        detailsEl.hidden = !showDetails;
        detailsBtn.setAttribute('aria-expanded', String(showDetails));
        detailsBtn.textContent = showDetails ? 'Hide details ▴' : 'Details ▾';
        detailsBtn.onclick = () => {
          const nowOpen = detailsEl.hidden;
          startPanel.dataset.detailsOverride = nowOpen ? 'open' : 'closed';
          detailsEl.hidden = !nowOpen;
          detailsBtn.setAttribute('aria-expanded', String(nowOpen));
          detailsBtn.textContent = nowOpen ? 'Hide details ▴' : 'Details ▾';
        };
      }
    }
  }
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
    const snapshotCurrent = (typeof previewSeeded === 'undefined' || previewSeeded) && Date.now() - lastStatusAt <= 6000;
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
      const buttons = [...document.querySelectorAll('#cockpit_now_actions .btn')];
      const exact = buttons.find((b) => (b.innerText || b.textContent || '').trim() === label);
      if (exact) return exact;
      // Already-armed floor buttons relabel to their Confirm text; match
      // those too so a second delegate attempt still finds its button.
      const armedPrefix = label.startsWith('Deliver') ? 'Confirm delivery'
        : label.startsWith('Feed') ? 'Confirm feed'
        : label.startsWith('Discard') ? 'Confirm discard' : null;
      return armedPrefix
        ? buttons.find((b) => (b.textContent || '').trim().startsWith(armedPrefix)) || null
        : null;
    };
    const delegate = (label, fallbackId) => {
      const card = cardBtn(label);
      if (card && typeof card.click === 'function') { card.click(); return true; }
      const fb = fallbackId ? $(fallbackId) : null;
      if (fb && typeof fb.click === 'function') { fb.click(); return true; }
      return false;
    };
    const delegateTwice = (label) => {
      // Arm/confirm floor buttons relabel themselves on the first click,
      // so a second label-based lookup would miss; capture the element
      // once and click that same element twice.
      const btn = cardBtn(label);
      if (btn && typeof btn.click === 'function') { btn.click(); btn.click(); return true; }
      return false;
    };
    const mirrorFloorDisabled = (item, label) => {
      const target = cardBtn(label);
      if (item && target) item.disabled = !!target.disabled;
      return item;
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
        const reviveItem = menuItem('Revive turn (pause → deliver → resume)', 'btn small-btn primary',
          'Guided revive: Pause at the fence (loop exits to a paused boundary; turn preserved), then Deliver pending payload (receipt-checked first, sent once), then Resume.',
          () => {
            const wasArmed = reviveItem.dataset && Number(reviveItem.dataset.reviveArmUntil || 0) > Date.now();
            if (typeof reviveUnresolvedTurn === 'function') void reviveUnresolvedTurn(reviveItem);
            if (wasArmed && typeof closeReceiptMenu === 'function') closeReceiptMenu();
          });
        const deliverItem = menuItem('Deliver pending payload', 'btn small-btn danger',
          'Operator override: deliver the preserved unconfirmed payload now. May duplicate if the original already arrived.',
          () => {
            if (!deliverArmed) {
              deliverArmed = true;
              deliverItem.textContent = 'Confirm delivery — may duplicate';
              return;
            }
            if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
            delegateTwice('Deliver pending payload');
          });
        mirrorFloorDisabled(deliverItem, 'Deliver pending payload');
        const verifyItem = menuItem('Verify receipt', 'btn small-btn ghost',
          'Read-only check of the destination for the pending receipt. Confirms if found — never resends.',
          closeThen(() => delegate('Verify receipt', null)));
        mirrorFloorDisabled(verifyItem, 'Verify receipt');
      } else {
        const infoItem = (label) => {
          const it = menuItem(label, 'btn small-btn ghost', 'Current delivery state', () => {});
          it.disabled = true;
          return it;
        };
        if (model.completedText) infoItem(`Completed: ${model.completedText}`);
        if (model.pendingText) infoItem(`Pending: ${model.pendingText}`);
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
            delegateTwice('Feed Worker report to Planner');
          });
        mirrorFloorDisabled(feedItem, 'Feed Worker report to Planner');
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
            delegateTwice('Discard awaiting report');
          });
        mirrorFloorDisabled(discardItem, 'Discard awaiting report');
      }
      menuItem('Start fresh', 'btn small-btn primary', 'Start a new session with a fresh Planner kickoff.',
        closeThen(() => { if (selectedProjectId && typeof startProject === 'function') startProject(selectedProjectId, cockpitPairIdForSelected()); }));
      menuItem('Review on Attention', 'btn small-btn ghost', 'Open the Attention page for this slot’s full history.',
        closeThen(() => delegate('Review on Attention', null)));
      menuItem('Open Planner', 'btn small-btn ghost', 'Open the Planner conversation to inspect the connection.',
        closeThen(() => delegate('Open Planner', 'cockpit_open')));
    } else if (model.startable) {
      if (model.feedCandidate) {
        const infoItem = (label) => {
          const it = menuItem(label, 'btn small-btn ghost', 'Current stopped-turn state', () => {});
          it.disabled = true;
          return it;
        };
        if (model.completedText) infoItem(`Completed: ${model.completedText}`);
        if (model.pendingText) infoItem(`Pending: ${model.pendingText}`);
        let feedArmedStartable = false;
        const feedItemStartable = menuItem('Feed Worker report to Planner', 'btn small-btn primary',
          'Preserve the finished Worker report and deliver it to the Planner via the resumed relay, instead of starting fresh blind to it.',
          () => {
            if (!feedArmedStartable) {
              feedArmedStartable = true;
              feedItemStartable.textContent = 'Confirm feed Worker report';
              return;
            }
            if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
            delegateTwice('Feed Worker report to Planner');
          });
        mirrorFloorDisabled(feedItemStartable, 'Feed Worker report to Planner');
      }
      menuItem('Start fresh', 'btn small-btn primary', 'Start a new session with a fresh Planner kickoff.',
        closeThen(() => { if (selectedProjectId && typeof startProject === 'function') startProject(selectedProjectId, cockpitPairIdForSelected()); }));
    } else if (model.retryable) {
      if (model.paused) {
        const infoItem = (label) => {
          const it = menuItem(label, 'btn small-btn ghost', 'Current paused-turn state', () => {});
          it.disabled = true;
          return it;
        };
        if (model.completedText) infoItem(`Completed: ${model.completedText}`);
        if (model.pendingText) infoItem(`Pending: ${model.pendingText}`);
        const resumeItem = menuItem('Resume turn flow', 'btn small-btn primary', 'Resume the remembered paused turn — no fresh kickstart.',
          closeThen(() => delegate('Resume turn flow', 'cockpit_pause')));
        mirrorFloorDisabled(resumeItem, 'Resume turn flow');
        menuItem('Start fresh — discard paused turn', 'btn small-btn ghost', 'Discard the paused turn position and begin a new session with a fresh Planner kickoff.',
          closeThen(() => { if (selectedProjectId && typeof startProject === 'function') startProject(selectedProjectId, cockpitPairIdForSelected()); }));
      }
      const retryItem = menuItem('Retry now', model.paused ? 'btn small-btn ghost' : 'btn small-btn primary', 'Break in and retry the current step immediately.',
        closeThen(() => delegate('Retry now', null)));
      mirrorFloorDisabled(retryItem, 'Retry now');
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
    menuItem('Edit kickstart prompt…', 'btn small-btn ghost', 'Edit the kickstart prompt and new-session message for this slot.',
      closeThen(() => { if (typeof openKickstartDrawer === 'function') openKickstartDrawer(false); }));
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
  // Same now/next line in the flow header, so what is happening right now
  // is visible in the cockpit without scrolling to the activity card.
  const liveNow = $('cockpit_live_now');
  if (liveNow) {
    liveNow.textContent = typeof tickerText === 'function' ? tickerText(model, eng) : '';
    liveNow.hidden = !liveNow.textContent;
  }
  if (typeof renderCockpitLiveEvents === 'function' && eng && Array.isArray(eng.recent_activity)) {
    renderCockpitLiveEvents(eng.recent_activity);
    const moreBtn = $('cockpit_live_events_more');
    if (moreBtn) {
      moreBtn.onclick = () => {
        const strip = $('cockpit_live_events');
        if (!strip) return;
        if (!strip.dataset) strip.dataset = {};
        strip.dataset.expanded = strip.dataset.expanded === 'true' ? 'false' : 'true';
        renderCockpitLiveEvents(eng.recent_activity);
      };
    }
  }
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
        ? `unresolved|${model.operationId || 'no-op'}|${startDisabled}|${openDisabled}|${requestBusy}`
        : (model.startable ? `start|${startDisabled}|${model.feedCandidate ? 'feed' : ''}`
          : (model.retryable ? `retry|${startDisabled}|${model.paused ? 'paused' : ''}` : 'hidden')));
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
          const freshOpId = (() => {
            if (typeof selectedSlotForOps === 'function') {
              const e = selectedSlotForOps().eng || {};
              const live = (e.unresolved_detail && e.unresolved_detail.operation_id)
                || (e.unresolved && typeof e.unresolved === 'object' ? e.unresolved.operation_id : null);
              if (live) return live;
            }
            return model.operationId;
          })();
          if (freshOpId) payload.id = freshOpId;
          const slot = {};
          const result = await post('/api/deliver_unresolved', payload, null, true, slot);
          if (typeof projectNotes !== 'undefined' && projectNotes && typeof projectNotes === 'object') {
            projectNotes[selectedProjectId] = result
              ? 'Manual delivery of the pending payload started — watch Current Activity.'
              : `Deliver pending payload failed: ${slot.error || (typeof lastPostError !== 'undefined' ? lastPostError : '') || 'unknown error'}`;
          }
          if (typeof renderActiveOverview === 'function') renderActiveOverview();
        };
        const deliverArmKey = `deliver:${selectedProjectId || ''}:${model.operationId || ''}`;
        let deliverArmed = typeof confirmArmActive === 'function' && confirmArmActive(deliverArmKey);
        const deliverBtn = makeActionButton(deliverArmed ? 'Confirm delivery — may duplicate' : 'Deliver pending payload', 'btn small-btn danger',
          'Operator override: deliver the preserved unconfirmed payload now. If the original already arrived without a confirmed receipt, this can duplicate the delivery. RelayX first checks read-only for a receipt and will not resend if one is proven.',
          () => {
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
            void postDeliverUnresolved();
          }, startDisabled);
        const startFreshBtn = makeActionButton('Start fresh', 'btn small-btn primary',
          'Start a new session with a fresh Planner kickoff. The unconfirmed payload is kept in the journal as evidence and is never resent.',
          () => {
            if (selectedProjectId && typeof startProject === 'function') {
              startProject(selectedProjectId, cockpitPairIdForSelected());
            }
          }, startDisabled);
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
            const freshOpId = (() => {
              if (typeof selectedSlotForOps === 'function') {
                const e = selectedSlotForOps().eng || {};
                const live = (e.unresolved_detail && e.unresolved_detail.operation_id)
                  || (e.unresolved && typeof e.unresolved === 'object' ? e.unresolved.operation_id : null);
                if (live) return live;
              }
              return model.operationId;
            })();
            if (freshOpId) payload.id = freshOpId;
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
        const feedArmKey = `feed:${selectedProjectId || ''}:${typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() || '' : ''}`;
        let feedArmed = typeof confirmArmActive === 'function' && confirmArmActive(feedArmKey);
        const feedBtn = makeActionButton(feedArmed ? 'Confirm feed Worker report' : 'Feed Worker report to Planner', 'btn small-btn primary',
          'Preserve the finished Worker report: archive the awaiting fence as evidence, resume expecting the Worker, and let the relay deliver the existing report to the Planner and capture its reply.',
          () => {
            if (!feedArmed) {
              feedArmed = true;
              feedBtn.textContent = 'Confirm feed Worker report';
              if (typeof feedBtn.setAttribute === 'function') feedBtn.setAttribute('aria-label', 'Confirm feed Worker report to Planner');
              if (typeof confirmArmStart === 'function') {
                confirmArmStart(feedArmKey, 5000, () => {
                  feedArmed = false;
                  feedBtn.textContent = 'Feed Worker report to Planner';
                  if (typeof feedBtn.setAttribute === 'function') feedBtn.setAttribute('aria-label', 'Feed Worker report to Planner');
                });
              }
              return;
            }
            if (typeof confirmArmClear === 'function') confirmArmClear(feedArmKey);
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
          }, startDisabled || (eng.worker_observation || {}).state === 'busy');
        let discardBtn = null;
        if (!model.operationId) {
          const discardArmKey = `discard:${selectedProjectId || ''}:${typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() || '' : ''}`;
          let discardArmed = typeof confirmArmActive === 'function' && confirmArmActive(discardArmKey);
          discardBtn = makeActionButton(discardArmed ? 'Confirm discard awaiting' : 'Discard awaiting report', 'btn small-btn danger',
            'Operator break-in: archive the awaiting-Worker fence as evidence and pause at the Planner boundary.',
            () => {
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
        // When the Worker finished a report beyond the consumed baseline
        // while the relay was stopped/paused, offer feeding that report
        // as the alternative to a fresh start that would discard it.
        const startBtn2 = document.createElement('button');
        startBtn2.type = 'button';
        startBtn2.className = 'btn small-btn primary';
        startBtn2.textContent = 'Start fresh';
        startBtn2.title = 'Start a new session with a fresh Planner kickoff; Cycle resets, unconfirmed deliveries kept as evidence, never re-sent automatically.';
        startBtn2.disabled = startDisabled;
        startBtn2.onclick = () => {
          if (selectedProjectId && typeof startProject === 'function') {
            startProject(selectedProjectId, cockpitPairIdForSelected());
          }
        };
        const actionButtons = [];
        if (model.feedCandidate) {
          const feedArmKey2 = `feed:${selectedProjectId || ''}:${typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() || '' : ''}`;
          let feedArmed2 = typeof confirmArmActive === 'function' && confirmArmActive(feedArmKey2);
          const feedBtn2 = document.createElement('button');
          feedBtn2.type = 'button';
          feedBtn2.className = 'btn small-btn primary';
          feedBtn2.textContent = feedArmed2 ? 'Confirm feed Worker report' : 'Feed Worker report to Planner';
          feedBtn2.title = 'Preserve the finished Worker report: resume expecting the Worker and let the relay deliver the existing report to the Planner and capture its reply, instead of starting fresh blind to it.';
          feedBtn2.disabled = startDisabled;
          feedBtn2.onclick = () => {
            if (!feedArmed2) {
              feedArmed2 = true;
              feedBtn2.textContent = 'Confirm feed Worker report';
              if (typeof feedBtn2.setAttribute === 'function') feedBtn2.setAttribute('aria-label', 'Confirm feed Worker report to Planner');
              if (typeof confirmArmStart === 'function') {
                confirmArmStart(feedArmKey2, 5000, () => {
                  feedArmed2 = false;
                  feedBtn2.textContent = 'Feed Worker report to Planner';
                  if (typeof feedBtn2.setAttribute === 'function') feedBtn2.setAttribute('aria-label', 'Feed Worker report to Planner');
                });
              }
              return;
            }
            if (typeof confirmArmClear === 'function') confirmArmClear(feedArmKey2);
            feedArmed2 = false;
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
          };
          actionButtons.push(feedBtn2);
        }
        actionButtons.push(startBtn2);
        if (typeof actionsEl.replaceChildren === 'function') actionsEl.replaceChildren(...actionButtons);
        else if (typeof actionsEl.append === 'function') actionButtons.forEach((btn) => actionsEl.append(btn));
        actionsEl.hidden = false;
      } else if (model.retryable && typeof document.createElement === 'function') {
        // Operator break-in for waits/extraction: while running this
        // clears automatic deadlines/backoffs so the current step retries
        // on the next loop iteration; while paused it resumes the
        // remembered turn (extraction continues from the same position).
        const retryBtn = document.createElement('button');
        retryBtn.type = 'button';
        retryBtn.className = model.paused ? 'btn small-btn ghost' : 'btn small-btn primary';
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
        const retryButtons = [];
        if (model.paused) {
          const resumeBtn = document.createElement('button');
          resumeBtn.type = 'button';
          resumeBtn.className = 'btn small-btn primary';
          resumeBtn.textContent = 'Resume turn flow';
          resumeBtn.title = 'Resume the remembered paused turn — no fresh kickstart.';
          resumeBtn.disabled = startDisabled;
          resumeBtn.onclick = () => { const b = $('cockpit_pause'); if (b && typeof b.click === 'function') b.click(); };
          retryButtons.push(resumeBtn);
        }
        retryButtons.push(retryBtn);
        if (typeof actionsEl.replaceChildren === 'function') actionsEl.replaceChildren(...retryButtons);
        else if (typeof actionsEl.append === 'function') retryButtons.forEach((btn) => actionsEl.append(btn));
        actionsEl.hidden = false;
      } else {
        if (typeof actionsEl.replaceChildren === 'function') actionsEl.replaceChildren();
        actionsEl.hidden = true;
      }
    }
  }
  // Contextual primary action in the actions row: feed-ready and
  // revive-ready states get their safe recovery action as the primary
  // button instead of a Start fresh that would discard the work.
  const startBtnCtx = $('cockpit_start');
  if (startBtnCtx) {
    if (!startBtnCtx.dataset) startBtnCtx.dataset = {};
    if (model.unresolved && model.operationId) {
      // A fenced payload outranks a feed candidate: the backend refuses
      // feeding while an uncertain delivery exists, so Revive is primary.
      startBtnCtx.dataset.primaryMode = 'revive';
      startBtnCtx.textContent = 'Revive turn';
      startBtnCtx.title = 'Guided revive: pause at the fence, deliver the pending payload receipt-checked, then resume.';
      startBtnCtx.disabled = !!requestBusy;
    } else if (model.feedCandidate) {
      const feedBtnEl = actionsEl && typeof actionsEl.querySelectorAll === 'function'
        ? [...actionsEl.querySelectorAll('button')]
          .find((b) => (b.textContent || '').trim().startsWith('Feed Worker report')) : null;
      startBtnCtx.dataset.primaryMode = 'feed';
      startBtnCtx.textContent = 'Feed report';
      startBtnCtx.title = 'Deliver the finished Worker report to the Planner and continue the relay (instead of discarding it with Start fresh)';
      startBtnCtx.disabled = !!(feedBtnEl && feedBtnEl.disabled) || !!requestBusy;
    } else {
      delete startBtnCtx.dataset.primaryMode;
    }
  }
  // Actions live in the card menus only; the floor button row stays
  // hidden (its buttons remain the delegate targets for menu items).
  if (actionsEl) actionsEl.hidden = true;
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
  let completedText = '';
  let pendingText = '';
  let pausedAction = '';
  let stoppedAction = '';
  const lcd = e.last_confirmed_delivery
    || (lastMsgDetail && lastMsgDetail.direction ? { direction: lastMsgDetail.direction } : null);
  const lcdLabels = { planner_to_worker: 'Planner prompt delivered to Worker',
    worker_to_planner: 'Worker report delivered to Planner',
    terminalbot_to_planner: 'Planner request delivered' };
  completedText = lcd && lcd.direction
    ? (lcdLabels[lcd.direction] || 'last handoff confirmed')
    : 'no handoff confirmed yet in this session';
  const counters = e.counters || {};
  const turnBits = [];
  if (counters.turn_count) turnBits.push(`Turn ${counters.turn_count}`);
  if (counters.cycle_count) turnBits.push(`Cycle ${counters.cycle_count}`);
  if (counters.total_cycle_count) turnBits.push(`Total ${counters.total_cycle_count}`);
  const turnBitText = turnBits.length ? ` ${turnBits.join(' · ')}.` : '';
  const awaitingFence = !!e.unresolved && e.unresolved_detail
    && typeof e.unresolved_detail.reason === 'string'
    && e.unresolved_detail.reason.includes('awaits report');
  const feedCandidate = !!(obs.state === 'idle' && obs.latest_completed_id
    && obs.latest_completed_id !== e.last_worker_id
    && obs.latest_completed_id !== e.worker_response_baseline_id
    && (awaitingFence || (lcd && lcd.direction === 'planner_to_worker')));
  if (!configured) {
    title = 'Slot not configured';
    summary = 'This slot has no Planner conversation or Worker session bound yet. Configure it to start relaying.';
    receipt = null;
    next = 'Configure slot → bind Planner conversation + Worker session';
  } else if (unresolved) {
    title = 'Delivery unresolved';
    const awaitingReport = !unresolvedOperationId && awaitingFence;
    if (awaitingReport && e.status !== 'running' && e.status !== 'starting') {
      pendingText = feedCandidate
        ? 'finished Worker report not yet delivered to Planner — ready to feed'
        : obs.state === 'busy'
          ? 'Worker turn still executing; its report becomes feedable when it finishes'
          : 'a Worker report is expected but none is extractable yet';
      summary = `Completed: ${completedText}. Pending: ${pendingText}.` + turnBitText;
      next = feedCandidate
        ? 'Feed Worker report to Planner → relay continues with the Planner reply · or Start fresh to discard it'
        : obs.state === 'busy'
          ? 'Wait for the Worker to finish → feed its report · or Start fresh now'
          : 'Feed the Worker report when it is extractable · or Start fresh';
    } else {
      summary = 'The last delivery could not be confirmed. The payload is preserved and will not be resent automatically.';
      next = (e.status === 'running' || e.status === 'starting')
        ? 'Pause at fence → Deliver pending payload → Resume → target responds'
        : 'Deliver pending payload → Resume → target responds · Start fresh → new session';
    }
    receipt = { text: 'Unresolved', tone: 'bad' };
  } else if (paused) {
    title = 'Paused at a safe boundary';
    const savedPhase = (e.resume && e.resume.saved_phase) || '';
    const savedLabel = savedPhase ? (phaseLabel(savedPhase) || savedPhase) : '';
    pendingText = pending
      ? `delivery in flight (${dir || 'handoff'}${stage ? ` · ${stage}` : ''})`
      : expected === 'worker'
        ? `Worker report not yet extracted${obs.state === 'busy' ? ' (Worker still executing)' : ''}`
        : expected === 'planner'
          ? 'waiting for the next Planner reply'
          : 'the remembered turn position';
    const where = savedLabel
      ? `Paused at ${savedLabel}`
      : `Paused while waiting for ${expected === 'worker' ? 'the Worker turn' : expected === 'planner' ? 'the Planner boundary' : 'the next step'}`;
    summary = `${where}. Completed: ${completedText}. Pending: ${pendingText}.` + turnBitText;
    pausedAction = `Resume continues the remembered turn${savedLabel ? ` at ${savedLabel}` : ''} (${pendingText}); Start fresh discards this position and begins a new session.`;
    receipt = { text: 'Paused', tone: 'paused' };
    next = expected === 'worker'
      ? 'Resume → extract the Worker report → deliver to Planner'
      : 'Resume → continue the remembered turn';
  } else if (e.status === 'starting') {
    title = 'Starting relay';
    const steps = (Array.isArray(e.flow_steps) && e.flow_steps.length ? e.flow_steps : e.start_steps) || [];
    const activeStep = steps.find((s) => s && s.state === 'active') || null;
    const pendingStep = steps.find((s) => s && s.state === 'pending') || null;
    const transport = typeof transportSnapshot !== 'undefined' ? transportSnapshot : null;
    const queued = transport && Array.isArray(transport.pending)
      ? transport.pending.find((p) => p.project_id === e.project_id) : null;
    if (queued) {
      const owner = transport.owner || null;
      const ownerName = owner && Array.isArray(previewProjects)
        ? ((previewProjects.find((p) => p.id === owner.project_id) || {}).name || '')
        : '';
      const ownerText = owner
        ? `${typeof transportLabel === 'function' && typeof TRANSPORT_OP_LABELS !== 'undefined' ? transportLabel(owner.operation, TRANSPORT_OP_LABELS) : (owner.operation || 'operation')}${ownerName ? ` (${ownerName})` : ''}`
        : 'another operation';
      summary = `Queued for the browser transport at position ${queued.position || '?'} behind ${ownerText}${queued.wait_seconds != null ? ` · waiting ${Math.round(Number(queued.wait_seconds) || 0)}s${Number(queued.wait_seconds) >= 60 ? ' — possibly stuck' : ''}` : ''}${activeStep ? `; admission step: ${activeStep.label || activeStep.id}` : ''}.`;
      next = 'Transport frees → admission continues → relay begins';
    } else if (activeStep) {
      summary = `${activeStep.label || activeStep.id}${activeStep.detail ? ` — ${activeStep.detail}` : ''} in progress.`;
      next = pendingStep ? `${pendingStep.label || pendingStep.id} → relay begins` : 'Admission completes → relay begins';
    } else {
      summary = 'Verifying the Planner and Worker connections before the relay loop begins.';
      next = 'Admission completes → relay begins';
    }
  } else if (e.status === 'stopped') {
    title = obs.state === 'busy' ? 'Relay stopped · Worker still running' : 'Relay stopped';
    pendingText = feedCandidate
      ? 'finished Worker report not yet delivered to Planner — ready to feed'
      : obs.state === 'busy'
        ? 'Worker turn still executing in its session; its report becomes feedable when it finishes'
        : expected === 'worker'
          ? 'a Worker turn was in flight when the relay stopped'
          : 'nothing in flight';
    summary = `Relay stopped${obs.state === 'busy' ? ' · Worker still running' : ''}. Completed: ${completedText}. Pending: ${pendingText}.` + turnBitText;
    stoppedAction = feedCandidate
      ? 'Feed the last Worker report to the Planner and continue with its reply, or Start fresh to discard it.'
      : obs.state === 'busy'
        ? 'Wait for the Worker turn to finish, then feed its report — or Start fresh now and discard it.'
        : 'Start fresh begins a new session.';
    next = feedCandidate
      ? 'Feed last Worker report → Planner reply continues the relay · or Start fresh'
      : obs.state === 'busy'
        ? 'Worker finishes → feed its report · or Start fresh now'
        : 'Start fresh to relay again';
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
  } else if ((e.phase === 'planner_timeout' || e.phase === 'planner_recovery_wait') && expected === 'planner') {
    title = 'Planner timed out — recovering';
    summary = 'The Planner response window expired with no completed reply. RelayX is recovering the Planner connection; the last confirmed handoff stays preserved and nothing is resent automatically.';
    next = 'Planner replies → prompt captured · or Retry now to accelerate recovery';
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
  else if (paused) action = pausedAction || 'Resume to continue this turn, or Start fresh to begin a new session.';
  else if (e.status === 'stopped') action = stoppedAction;
  else if (recovery) action = 'Review the Recovery request on the Attention page.';
  const fnText = typeof currentFunctionText === 'function' ? currentFunctionText(e) : '';
  if (fnText && (e.status === 'running' || e.status === 'starting')) {
    summary = `${summary.replace(/\.$/, '')} · ${fnText}.`;
  }
  return { title, summary, receipt, health, action, next, stuck, unresolved, operationId: unresolvedOperationId,
           paused, completedText, pendingText, feedCandidate,
           retryable: paused || !!error || e.phase === 'planner_timeout' || e.phase === 'planner_recovery_wait',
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
    parts.push(`${counters.cycle_count ? `Cycle ${counters.cycle_count} · ` : ''}Total ${counters.total_cycle_count ?? 'Unknown'}`);
    if (eng.extraction && eng.extraction !== 'Idle' && eng.extraction !== backendOp) parts.push(eng.extraction);
    const lastActivity = eng.recent_activity && eng.recent_activity[0];
    if (lastActivity && lastActivity.message) {
      const lastText = String(lastActivity.message);
      parts.push(`Last: ${lastText.length > 48 ? `${lastText.slice(0, 48)}…` : lastText}`);
    }
    if (eng.unresolved) parts.push('Unresolved delivery');
    lines.push(parts.join(' · '));
   }
  }
  if (!lines.length) lines.push(typeof previewSeeded !== 'undefined' && !previewSeeded ? 'Loading relay status…' : 'No pair is running.');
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

function openKickstartDrawer(focusNewSession) {
  const drawer = typeof $ === 'function' ? $('cockpit_kickoff_drawer') : null;
  if (!drawer) return false;
  drawer.hidden = false;
  const editBtn = typeof $ === 'function' ? $('cockpit_kickoff_edit') : null;
  if (editBtn && typeof editBtn.setAttribute === 'function') editBtn.setAttribute('aria-expanded', 'true');
  if (typeof drawer.scrollIntoView === 'function') drawer.scrollIntoView({ block: 'center' });
  const target = typeof $ === 'function'
    ? $(focusNewSession ? 'cockpit_new_session_text' : 'cockpit_kickoff_text') : null;
  if (target && typeof target.focus === 'function') target.focus();
  return true;
}

function closeKickstartDrawer() {
  const drawer = typeof $ === 'function' ? $('cockpit_kickoff_drawer') : null;
  if (drawer) drawer.hidden = true;
  const editBtn = typeof $ === 'function' ? $('cockpit_kickoff_edit') : null;
  if (editBtn && typeof editBtn.setAttribute === 'function') editBtn.setAttribute('aria-expanded', 'false');
}

function nextSessionTitlePreview(project, pair) {
  // Client preview of the backend numbering (dash pattern, per project+slot,
  // collision-skipping over current + archived titles). The backend
  // recomputes authoritatively and refuses when the confirmed title moved.
  if (!project || !pair) return null;
  const codes = { development: 'Dev', misc: 'Misc', reviewer: 'Rev', master: 'Master' };
  let code = codes[String(pair.slot || '').toLowerCase()] || null;
  if (!code) {
    const words = String(pair.name || pair.slot || 'Slot').match(/[A-Za-z0-9]+/g) || ['Slot'];
    const token = words[0];
    code = token.charAt(0).toUpperCase() + token.slice(1);
  }
  const projectToken = (String(project.name || 'Project').match(/[A-Za-z0-9]+/g) || []).join('-') || 'Project';
  const prefix = `${projectToken}-${code}`;
  const usedTitles = [];
  for (const entry of project.pairs_raw || []) usedTitles.push(entry.title, entry.conversation_title);
  for (const entry of project.archived_pairs || []) usedTitles.push(entry.title, entry.conversation_title);
  const usedFolded = new Set(usedTitles
    .filter((t) => t && String(t).trim())
    .map((t) => String(t).trim().toLowerCase()));
  const escaped = prefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const re = new RegExp(`^${escaped}-(\\d+)$`, 'i');
  let max = 0;
  for (const used of usedTitles) {
    const match = re.exec(String(used || '').trim());
    if (match) max = Math.max(max, Number(match[1]));
  }
  // Owner numbering rule: next = currently bound session number + 1
  // (the existing next-numbered conversation in ChatGPT is reused).
  const currentMatch = re.exec(String(pair.title || pair.conversation_title || '').trim());
  let n = currentMatch ? Number(currentMatch[1]) + 1 : max + 1;
  while (usedFolded.has(`${prefix}-${n}`.toLowerCase())) n += 1;
  return `${prefix}-${n}`;
}

function tickerText(model, eng) {
  // Short streamed header state only. The full Completed/Pending/Next
  // prose stays permanently in the Current Activity card below.
  if (!model) return '';
  let state = model.title || '';
  if (model.unresolved && model.operationId) state += ' · payload preserved (unconfirmed)';
  else if (model.feedCandidate) state += ' · worker report ready to feed';
  else if (model.unresolved) state += ' · payload preserved (unconfirmed)';
  else if (model.paused) state += ' · resume ready';
  const fnText = typeof currentFunctionText === 'function' ? currentFunctionText(eng) : '';
  const parts = [state, fnText];
  if (!fnText) {
    const t = typeof transportSnapshot !== 'undefined' ? transportSnapshot : null;
    const queued = t && Array.isArray(t.pending)
      ? t.pending.find((p) => eng && p.project_id === eng.project_id) : null;
    if (queued) {
      parts.push(`queued #${queued.position || '?'}${queued.wait_seconds != null ? ` · waiting ${Math.round(Number(queued.wait_seconds) || 0)}s` : ''}`);
    }
  }
  if (eng && eng.status === 'running' && eng.expected_speaker === 'planner'
      && eng.planner_wait_seconds_remaining != null && typeof formatDurationHMS === 'function') {
    parts.push(`${formatDurationHMS(eng.planner_wait_seconds_remaining)} left`);
  }
  if (eng && eng.status !== 'running' && eng.status !== 'starting') {
    // No turn timer while stopped/paused: pin counters in the ticker
    // itself instead of stranding them in a block below the flow.
    const counters = eng.counters || {};
    if (counters.total_cycle_count != null) {
      parts.push(`Cycle ${counters.cycle_count ?? '?'} · Total ${counters.total_cycle_count}`);
    }
  }
  return parts.filter(Boolean).join(' · ');
}

function currentFunctionText(eng) {
  // Exact function-level detail: the browser operation the selected slot
  // is calling right now, with its elapsed time so a stuck call is obvious.
  if (!eng) return '';
  const fmtElapsed = (startedAt) => {
    if (!startedAt) return '';
    const elapsed = Math.max(0, Math.round(Date.now() / 1000 - Number(startedAt)));
    return ` · ${elapsed}s${elapsed >= 60 ? ' — possibly stuck' : ''}`;
  };
  const cur = eng.current_browser_op;
  if (cur && cur.name) return `calling ${cur.name}${fmtElapsed(cur.started_at)}`;
  const t = typeof transportSnapshot !== 'undefined' ? transportSnapshot : null;
  if (t && t.owner && t.owner.project_id === eng.project_id) {
    const op = typeof transportLabel === 'function' && typeof TRANSPORT_OP_LABELS !== 'undefined'
      ? transportLabel(t.owner.operation, TRANSPORT_OP_LABELS) : (t.owner.operation || 'operation');
    const stage = t.owner.stage && typeof transportLabel === 'function' && typeof TRANSPORT_STAGE_LABELS !== 'undefined'
      ? transportLabel(t.owner.stage, TRANSPORT_STAGE_LABELS) : t.owner.stage;
    return `calling ${op}${stage ? ` (${stage})` : ''}${fmtElapsed(t.owner.started_at)}`;
  }
  return '';
}

function flowNarrationText(steps, eng, transport) {
  // Live reporting shared by every flow surface: what is happening now,
  // and what happens next. Steps win when a flow recorded them; otherwise
  // the engine phase drives an equivalent now/next line.
  const list = Array.isArray(steps) ? steps : [];
  const labelOf = (s) => (s && (s.label || s.id)) || '';
  const failed = list.find((s) => s && s.state === 'failed') || null;
  if (failed) {
    const nextById = {
      planner_tab: 'open the Planner conversation tab in the browser, then retry (Stop + Start if the relay is already running)',
    };
    const verb = eng && eng.status === 'running' ? 'Parked at' : 'Stopped at';
    return `${verb} ${labelOf(failed)}${failed.detail ? ` — ${failed.detail}` : ''}. Next: ${nextById[failed.id] || 'fix the failed step, then retry the operation'}.`;
  }
  const active = list.find((s) => s && s.state === 'active') || null;
  const nextPending = list.find((s) => s && s.state === 'pending') || null;
  if (active) {
    const cur = eng && eng.current_browser_op;
    const curText = cur && cur.name ? ` · calling ${cur.name}` : '';
    return `Now: ${labelOf(active)}${active.detail ? ` — ${active.detail}` : ''}${curText}… Next: ${nextPending ? labelOf(nextPending) : 'finish the current step'}.`;
  }
  if (list.length && list.every((s) => s.state === 'done' || s.state === 'skipped')) {
    const kind = (eng && eng.flow_kind) || '';
    if (kind === 'start') return eng.status === 'running' ? 'Start complete — relay running.' : 'Start flow complete.';
    const doneByKind = {
      resume: 'Resume complete — relay running.',
      stop: 'Stop complete — relay stopped.',
      retry: 'Retry complete — loop woken for the next attempt.',
      recovery_worker: 'Recovery handoff complete — decision recorded.',
      recovery_planner: 'Planner recovery attempt complete.',
    };
    return doneByKind[kind] || 'Flow complete.';
  }
  if (nextPending) return `Next: ${labelOf(nextPending)}.`;
  const phase = (eng && eng.phase) || '';
  const status = (eng && eng.status) || '';
  const phaseText = {
    starting: 'Now: starting the relay… Next: verify destinations, capture baselines, start the loop.',
    paused: 'Now: paused at a safe boundary. Next: Resume to continue the remembered turn, or Start fresh.',
    waiting_for_worker: 'Now: waiting for the Worker to finish its turn. Next: forward the Worker report to the Planner.',
    waiting_for_planner: 'Now: waiting for the Planner reply. Next: extract the prompt and deliver it to the Worker.',
    waiting_for_planner_completion: 'Now: Planner reply still generating. Next: extract the completed prompt and deliver it to the Worker.',
    planner_timeout: 'Now: Planner response window expired. Next: recovery runs, or use Retry now.',
    planner_recovery_wait: 'Now: Planner recovery in progress. Next: Planner replies, or use Retry now.',
    master_worker_resolving: 'Now: Recovery Agent is inspecting. Next: apply the decision when it arrives.',
    stopped: 'Now: relay stopped. Next: Start fresh to relay again.',
  };
  if (status === 'starting' || phase === 'starting') {
    const queued = transport && Array.isArray(transport.pending)
      ? transport.pending.find((p) => eng && p.project_id === eng.project_id) : null;
    if (queued) {
      const ownerOp = transport.owner && transport.owner.operation ? String(transport.owner.operation) : 'another operation';
      return `Now: starting — queued for the browser transport at position ${queued.position || '?'} behind ${ownerOp}. Next: transport frees, then admission continues.`;
    }
  }
  if (phaseText[phase]) return phaseText[phase];
  if (status === 'starting') return phaseText.starting;
  if (status === 'stopped') return phaseText.stopped;
  if (status === 'running') {
    const label = typeof phaseLabel === 'function' ? phaseLabel(phase) : '';
    return `Now: ${label || 'relay running'}. Next: continue the turn cycle.`;
  }
  return '';
}

function liveEventRow(entry) {
  const wrap = document.createElement('div');
  wrap.className = 'cockpit-activity-row';
  const time = document.createElement('span');
  time.className = 'cockpit-activity-time';
  time.textContent = (entry && entry.time) || '';
  const kind = document.createElement('span');
  kind.className = 'cockpit-activity-kind';
  kind.textContent = (entry && entry.kind) || 'Event';
  const msg = document.createElement('span');
  msg.className = 'cockpit-activity-msg';
  msg.textContent = (entry && entry.message) || '';
  wrap.append(time, kind, msg);
  return wrap;
}

let liveEventSeenKeys = [];

function liveEventKey(entry) {
  return `${(entry && entry.pair_id) || ''}|${(entry && entry.time) || ''}|${(entry && entry.kind) || ''}|${(entry && entry.message) || ''}`;
}

function renderCockpitLiveEvents(entries) {
  const el = typeof $ === 'function' ? $('cockpit_live_events') : null;
  if (!el || typeof el.replaceChildren !== 'function' || typeof document.createElement !== 'function') return;
  const expanded = Boolean(el.dataset && el.dataset.expanded === 'true');
  const all = Array.isArray(entries) ? entries : [];
  liveEventSeenKeys = all.map(liveEventKey);
  const rows = all.slice(0, expanded ? 12 : 3);
  el.replaceChildren(...rows.map(liveEventRow));
  el.hidden = !rows.length;
  const moreBtn = typeof $ === 'function' ? $('cockpit_live_events_more') : null;
  if (moreBtn) {
    moreBtn.hidden = all.length <= 3;
    moreBtn.textContent = expanded ? 'Show less' : 'Show full history';
  }
}

function appendCockpitLiveEvent(entry) {
  const el = typeof $ === 'function' ? $('cockpit_live_events') : null;
  if (!el || typeof document.createElement !== 'function') return false;
  const key = liveEventKey(entry);
  if (liveEventSeenKeys.includes(key)) return false;
  liveEventSeenKeys.push(key);
  if (liveEventSeenKeys.length > 200) liveEventSeenKeys.splice(0, liveEventSeenKeys.length - 200);
  const row = liveEventRow(entry);
  if (typeof el.prepend === 'function') el.prepend(row);
  else if (typeof el.appendChild === 'function') el.appendChild(row);
  else return false;
  const cap = el.dataset && el.dataset.expanded === 'true' ? 12 : 3;
  while (el.children && el.children.length > cap && typeof el.removeChild === 'function') {
    el.removeChild(el.lastChild);
  }
  el.hidden = false;
  return true;
}

function selectedCockpitPairId() {
  const project = (previewProjects || []).find((p) => p.id === selectedProjectId) || null;
  if (!project) return null;
  if (typeof cockpitPairIdForSelected === 'function') {
    const id = cockpitPairIdForSelected();
    if (id) return id;
  }
  return project.active_pair_id || null;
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
    const slotNeedle = String(searchText || '').trim().toLowerCase();
    for (const pair of slotPairs) {
      if (slotNeedle) {
        const pairText = [pair.name, pair.slot, pair.title, pair.conversation_title,
          pair.planner_url, pair.worker_title, pair.worker_session]
          .filter(Boolean).join(' ').toLowerCase();
        const projectText = `${project.name || ''} ${project.pair_name || ''}`.toLowerCase();
        if (!pairText.includes(slotNeedle) && !projectText.includes(slotNeedle)) continue;
      }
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
        // Hide lifecycle buttons that cannot apply in this state instead
        // of showing a row of disabled grey buttons per slot.
        const startSlotBtn = mkSlot('Start', () => startProject(project.id, pair.id), busy || peng.status === 'running' || peng.status === 'starting');
        if (!(peng.status === 'running' || peng.status === 'starting')) slotActions.append(startSlotBtn);
        const pauseSlotBtn = mkSlot('Pause', () => pauseProject(project.id, pair.id), busy || peng.status !== 'running');
        if (peng.status === 'running') slotActions.append(pauseSlotBtn);
        const resumeSlotBtn = mkSlot('Resume', () => resumeProject(project.id, pair.id), busy || !pPaused);
        if (pPaused) slotActions.append(resumeSlotBtn);
        const stopSlotBtn = mkSlot('Stop', () => stopProject(project.id, pair.id), busy || !(pRunning || pPaused));
        if (pRunning || pPaused) slotActions.append(stopSlotBtn);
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
      const metaTitle = pair.title && pair.title.length > 120
        ? `${String(pair.title).slice(0, 120).trimEnd()}…` : pair.title;
      const metaWorkerTitle = pair.worker_title && pair.worker_title.length > 60
        ? `${String(pair.worker_title).slice(0, 60).trimEnd()}…` : pair.worker_title;
      slotMeta.textContent = slotConfigured
        ? `${metaTitle ? `“${metaTitle}”` : 'Planner configured'} · Worker ${metaWorkerTitle ? `“${metaWorkerTitle}”` : pair.worker_session ? 'linked' : 'missing'}`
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
    // While searching, the header lifecycle/connection rows act on the
    // active pair only; hide them (and its Overview link) when that pair
    // is filtered out so the matched slot rows stay the focus.
    const activePairForHeader = (project.pairs_raw || []).find((entry) => entry.id === activePairId) || slotPairs[0] || {};
    const activePairText = [activePairForHeader.name, activePairForHeader.slot, activePairForHeader.title,
      activePairForHeader.conversation_title, activePairForHeader.planner_url,
      activePairForHeader.worker_title, activePairForHeader.worker_session]
      .filter(Boolean).join(' ').toLowerCase();
    const headerProjectText = `${project.name || ''} ${project.pair_name || ''}`.toLowerCase();
    const headerRelevant = !slotNeedle || activePairText.includes(slotNeedle)
      || headerProjectText.includes(slotNeedle);
    const bodyKids = headerRelevant
      ? [flow, readout, lifecycle, connection, slotsWrap, links]
      : [flow, readout, slotsWrap];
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

function cockpitPairIdForSelected() {
  const project = (previewProjects || []).find((entry) => entry.id === selectedProjectId) || null;
  if (!project) return null;
  const pair = ((project.pairs_raw || []).find((entry) => entry.id === cockpitPairId)
    || (project.pairs_raw || []).find((entry) => entry.id === project.active_pair_id));
  return pair && pair.id ? pair.id : null;
}
