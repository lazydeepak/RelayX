// Dashboard event wiring and polling bootstrap. Runs after domain scripts.


if (bindingDrawerCloseBtn) bindingDrawerCloseBtn.onclick = () => closeBindingDrawer();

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

$('save_master').onclick = async () => {
  const result = await post('/api/settings', { master_worker_session: $('master_worker_session').value }, $('master_status'));
  if (result) {
    recoveryAgentSession = String($('master_worker_session').value || '').trim();
    recoverySessionDirty = false;
  }
};

if (startupQueueBtn) startupQueueBtn.onclick = () => openTransportQueueOverlay();

if (forceRestartChromeBtn) forceRestartChromeBtn.onclick = async () => {
  let preflight = null;
  try {
    const response = await fetch('/api/chrome_restart_preflight');
    preflight = response && typeof response.json === 'function' ? await response.json() : null;
  } catch { preflight = null; }
  const profile = (preflight && preflight.profile) || 'configured profile';
  const label = (preflight && preflight.label) || 'unresolved LaunchAgent';
  const running = preflight && preflight.running_count != null ? preflight.running_count : '?';
  const unresolved = preflight && preflight.unresolved_count != null ? preflight.unresolved_count : '?';
  const refusal = preflight && preflight.refusal_reason
    ? `\nPreflight check: ${preflight.refusal_reason} (execution re-checks inside transport ownership and will refuse without issuing commands if it still fails).`
    : '';
  const confirmed = window.confirm(
    `Force restart the profiled Chrome?\n\n`
    + `Profile: ${profile}\nLaunchAgent: ${label}\nCDP port: 9223\n`
    + `This force-restarts the shared automation browser for every slot.\n`
    + `Running slots: ${running} · Unresolved deliveries: ${unresolved} (warning-only; state is unchanged by the restart).\n`
    + `The restart queues behind current transport work and may delay queued operations.\n`
    + `Warning: unsaved composer drafts in any tab may be lost when the running service is terminated.${refusal}`);
  if (!confirmed) return;
  try {
    const response = await fetch('/api/force_restart_chrome', { method: 'POST', headers: {
      'Content-Type': 'application/json', 'X-CSRF-Token': csrf, 'Origin': location.origin,
    }, body: JSON.stringify({}) });
    const result = response && typeof response.json === 'function' ? await response.json() : {};
    const outcomeEl = $('transport_outcome_line');
    if (outcomeEl) {
      outcomeEl.textContent = `Force restart Chrome: ${result.outcome || 'unknown outcome'}`
        + `${result.detail ? ` — ${result.detail}` : ''}`;
    }
  } catch (error) {
    const outcomeEl = $('transport_outcome_line');
    if (outcomeEl) outcomeEl.textContent = `Force restart Chrome failed: ${error && error.message ? error.message : error}`;
  }
  if (typeof refresh === 'function') void refresh();
};

if (opsRefreshBtn) opsRefreshBtn.onclick = () => { if (typeof refresh === 'function') void refresh(); };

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

if (backgroundSubmissionToggle) backgroundSubmissionToggle.onclick = async () => {
  const result = await toggleBackgroundSubmission(backgroundSubmissionToggle, post);
  const status = $('background_submission_status');
  if (status && !result.ok) status.textContent = `Save failed: ${lastPostError || 'unknown error'}`;
};

if (backgroundMethodSelect) backgroundMethodSelect.onchange = () => {
  void post('/api/settings', { background_method: backgroundMethodSelect.value }, $('background_method_status'));
};

const transportCoalesceToggle = $('transport_coalesce_toggle');
if (transportCoalesceToggle) transportCoalesceToggle.onclick = () => {
  const on = transportCoalesceToggle.getAttribute('aria-checked') === 'true';
  transportCoalesceToggle.setAttribute('aria-checked', String(!on));
  const stateEl = transportCoalesceToggle.querySelector('.toggle-state');
  if (stateEl) stateEl.textContent = !on ? 'On' : 'Off';
};

if ($('save_transport_queue')) $('save_transport_queue').onclick = () => {
  const num = (id, fallback) => {
    const el = $(id);
    const raw = el && el.value;
    return raw === '' || raw == null ? fallback : Number(raw);
  };
  void post('/api/settings', {
    transport_queue_tuning: {
      max_waiters_per_project: num('transport_max_waiters', 6),
      excessive_wait_seconds: num('transport_excessive_wait', 60),
      hold_timeout_seconds: num('transport_hold_timeout', 1800),
      terminating_grace_seconds: num('transport_terminating_grace', 60),
      coalesce_duplicates: !!($('transport_coalesce_toggle')
        && $('transport_coalesce_toggle').getAttribute('aria-checked') === 'true'),
    },
  }, $('transport_queue_status'));
};

for (const toggleId of ['engine_behavior_start_heal_toggle', 'engine_behavior_start_kickoff_toggle',
  'engine_behavior_resume_reverify_toggle', 'engine_behavior_stop_clear_toggle',
  'engine_behavior_recovery_delegate_toggle', 'engine_behavior_planner_recovery_toggle',
  'engine_behavior_retry_clear_toggle', 'engine_behavior_loop_detector_toggle', 'engine_behavior_loop_detector_notify_toggle',
  'lg_use_no_progress_toggle', 'lg_use_near_toggle', 'lg_require_both_toggle',
  'lg_watch_planner_toggle', 'lg_watch_worker_toggle', 'lg_exempt_stop_hold_toggle', 'mon_enabled_toggle', 'engine_behavior_monitoring_toggle']) {
  const el = $(toggleId);
  if (el) el.onclick = () => {
    const on = el.getAttribute('aria-checked') === 'true';
    el.setAttribute('aria-checked', String(!on));
    const stateEl = typeof el.querySelector === 'function' ? el.querySelector('.toggle-state') : null;
    if (stateEl) stateEl.textContent = !on ? 'On' : 'Off';
    if (toggleId.startsWith('lg_')) loopFormDirty = true;
    if (toggleId.startsWith('mon_')) monitoringFormDirty = true;
    if (toggleId.startsWith('engine_behavior_')) engineBehaviorFormDirty = true;
  };
}

for (const dirtyInputId of ['lg_max_chars', 'lg_max_words', 'lg_jaccard', 'lg_warn_streak', 'lg_pause_streak', 'lg_exempt_phrases', 'lg_action_select']) {
  const dirtyEl = $(dirtyInputId);
  if (dirtyEl) dirtyEl.addEventListener('input', () => { loopFormDirty = true; });
}
for (const dirtyInputId of ['mon_ticks', 'mon_phase_long', 'mon_pending_long', 'mon_browser_op_long', 'mon_worker_idle', 'mon_action_select']) {
  const dirtyEl = $(dirtyInputId);
  if (dirtyEl) dirtyEl.addEventListener('input', () => { monitoringFormDirty = true; });
}
for (const dirtyInputId of ['engine_behavior_monitoring_action', 'engine_behavior_monitoring_ticks', 'engine_behavior_monitoring_phase_long', 'engine_behavior_monitoring_pending_long', 'engine_behavior_monitoring_browser_op_long', 'engine_behavior_monitoring_worker_idle', 'engine_behavior_kickoff_text', 'engine_behavior_worker_wait', 'engine_behavior_planner_stall']) {
  const dirtyEl = $(dirtyInputId);
  if (dirtyEl) dirtyEl.addEventListener('input', () => { engineBehaviorFormDirty = true; });
}

function loopDetectorBackendReady() {
  const eb = (typeof engineBehaviorState !== 'undefined' && engineBehaviorState) || {};
  return Object.prototype.hasOwnProperty.call(eb, 'loop_detector_enabled');
}

function loopDetectorPageSettings() {
  // Short per-slot config keys read from the Loop detector page controls.
  if (!loopDetectorBackendReady()) return {};
  const toggleOn = (id) => !!($(id) && $(id).getAttribute('aria-checked') === 'true');
  const num = (id, fallback) => {
    const el = $(id);
    const raw = el && el.value;
    const n = raw === '' || raw == null ? NaN : Number(raw);
    return Number.isFinite(n) ? n : fallback;
  };
  const eb = (typeof engineBehaviorState !== 'undefined' && engineBehaviorState) || {};
  return {
    max_bare_chars: Math.round(num('lg_max_chars', eb.loop_detector_max_bare_chars || 200)),
    max_bare_words: Math.round(num('lg_max_words', eb.loop_detector_max_bare_words || 25)),
    near_duplicate_jaccard: num('lg_jaccard', eb.loop_detector_near_duplicate_jaccard || 0.8),
    warn_streak: Math.round(num('lg_warn_streak', eb.loop_detector_warn_streak || 2)),
    pause_streak: Math.round(num('lg_pause_streak', eb.loop_detector_pause_streak || 2)),
    use_no_progress: $('lg_use_no_progress_toggle') ? toggleOn('lg_use_no_progress_toggle') : true,
    use_near_duplicate: $('lg_use_near_toggle') ? toggleOn('lg_use_near_toggle') : true,
    require_both: $('lg_require_both_toggle') ? toggleOn('lg_require_both_toggle') : true,
    exempt_stop_hold: $('lg_exempt_stop_hold_toggle') ? toggleOn('lg_exempt_stop_hold_toggle') : true,
    watch_planner_messages: $('lg_watch_planner_toggle') ? toggleOn('lg_watch_planner_toggle') : true,
    watch_worker_messages: $('lg_watch_worker_toggle') ? toggleOn('lg_watch_worker_toggle') : true,
    exempt_phrases: String((($('lg_exempt_phrases') || {}).value) || ''),
    action: String((($('lg_action_select') || {}).value) || 'pause_notify'),
  };
}

const MONITORING_PRESETS = {
  strict: { enabled: true, action: 'pause_notify', persistent_ticks: 2, phase_long_seconds: 900, pending_long_seconds: 300, browser_op_long_seconds: 60, worker_idle_seconds: 180 },
  balanced: { enabled: true, action: 'log_only', persistent_ticks: 3, phase_long_seconds: 1800, pending_long_seconds: 600, browser_op_long_seconds: 120, worker_idle_seconds: 300 },
  quiet: { enabled: true, action: 'log_only', persistent_ticks: 5, phase_long_seconds: 3600, pending_long_seconds: 1200, browser_op_long_seconds: 300, worker_idle_seconds: 600 },
};

function monitoringGlobalSettings() {
  if (!loopDetectorBackendReady()) return {};
  const eb = (typeof engineBehaviorState !== 'undefined' && engineBehaviorState) || {};
  const toggleOn = (id) => !!($(id) && $(id).getAttribute('aria-checked') === 'true');
  const num = (id, fallback) => {
    const el = $(id);
    const n = el ? Number(el.value) : NaN;
    return Number.isFinite(n) ? Math.round(n) : fallback;
  };
  return {
    monitoring_enabled: $('engine_behavior_monitoring_toggle') ? toggleOn('engine_behavior_monitoring_toggle') : eb.monitoring_enabled !== false,
    monitoring_action: String((($('engine_behavior_monitoring_action') || {}).value) || eb.monitoring_action || 'log_only'),
    monitoring_persistent_ticks: num('engine_behavior_monitoring_ticks', eb.monitoring_persistent_ticks ?? 3),
    monitoring_phase_long_seconds: num('engine_behavior_monitoring_phase_long', eb.monitoring_phase_long_seconds ?? 1800),
    monitoring_pending_long_seconds: num('engine_behavior_monitoring_pending_long', eb.monitoring_pending_long_seconds ?? 600),
    monitoring_browser_op_long_seconds: num('engine_behavior_monitoring_browser_op_long', eb.monitoring_browser_op_long_seconds ?? 120),
    monitoring_worker_idle_seconds: num('engine_behavior_monitoring_worker_idle', eb.monitoring_worker_idle_seconds ?? 300),
  };
}

if ($('mon_preset_select')) $('mon_preset_select').onchange = () => {
  monitoringFormDirty = true;
  const preset = MONITORING_PRESETS[String((($('mon_preset_select') || {}).value) || 'balanced')]
    || MONITORING_PRESETS.balanced;
  const setVal = (id, value) => { const el = $(id); if (el) el.value = value; };
  setVal('mon_ticks', preset.persistent_ticks);
  setVal('mon_phase_long', preset.phase_long_seconds);
  setVal('mon_pending_long', preset.pending_long_seconds);
  setVal('mon_browser_op_long', preset.browser_op_long_seconds);
  setVal('mon_worker_idle', preset.worker_idle_seconds);
  setVal('mon_action_select', preset.action);
  const toggle = $('mon_enabled_toggle');
  if (toggle) {
    toggle.setAttribute('aria-checked', String(preset.enabled));
    const st = typeof toggle.querySelector === 'function' ? toggle.querySelector('.toggle-state') : null;
    if (st) st.textContent = preset.enabled ? 'On' : 'Off';
  }
  const statusEl = $('loopguard_status');
  if (statusEl) statusEl.textContent = 'Preset applied to form — Save monitoring settings to persist for this slot.';
};

function loopDetectorGlobalSettings() {
  // Global Engine-behavior loop fields preserved verbatim on Runtime save.
  if (!loopDetectorBackendReady()) return {};
  const eb = (typeof engineBehaviorState !== 'undefined' && engineBehaviorState) || {};
  return {
    loop_detector_max_bare_chars: eb.loop_detector_max_bare_chars ?? 200,
    loop_detector_max_bare_words: eb.loop_detector_max_bare_words ?? 25,
    loop_detector_near_duplicate_jaccard: eb.loop_detector_near_duplicate_jaccard ?? 0.8,
    loop_detector_warn_streak: eb.loop_detector_warn_streak ?? 2,
    loop_detector_pause_streak: eb.loop_detector_pause_streak ?? 2,
    loop_detector_use_near_duplicate: eb.loop_detector_use_near_duplicate !== false,
    loop_detector_use_no_progress: eb.loop_detector_use_no_progress !== false,
    loop_detector_require_both: eb.loop_detector_require_both !== false,
    loop_detector_exempt_stop_hold: eb.loop_detector_exempt_stop_hold !== false,
    loop_detector_watch_planner_messages: eb.loop_detector_watch_planner_messages !== false,
    loop_detector_watch_worker_messages: eb.loop_detector_watch_worker_messages !== false,
    loop_detector_exempt_phrases: String(eb.loop_detector_exempt_phrases || ''),
    loop_detector_action: String(eb.loop_detector_action || 'pause_notify'),
  };
}

if ($('lg_save_btn')) $('lg_save_btn').onclick = async () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  if (!projectId || !pairId) return;
  const payload = { project_id: projectId, pair_id: pairId, config: loopDetectorPageSettings() };
  const result = await post('/api/loop_detector_config_save', payload, $('loopguard_status'));
  if (result) loopFormDirty = false;
};

if ($('save_engine_behavior')) $('save_engine_behavior').onclick = async () => {
  const toggleOn = (id) => !!($(id) && $(id).getAttribute('aria-checked') === 'true');
  const num = (id, fallback) => {
    const el = $(id);
    const raw = el && el.value;
    return raw === '' || raw == null ? fallback : Number(raw);
  };
  const result = await post('/api/settings', {
    engine_behavior: {
      start_heal_preflight: toggleOn('engine_behavior_start_heal_toggle'),
      start_kickoff_enabled: toggleOn('engine_behavior_start_kickoff_toggle'),
      kickoff_prompt_text: String(($('engine_behavior_kickoff_text') || {}).value || ''),
      resume_reverify: toggleOn('engine_behavior_resume_reverify_toggle'),
      stop_clear_paused_position: toggleOn('engine_behavior_stop_clear_toggle'),
      recovery_delegate_master: toggleOn('engine_behavior_recovery_delegate_toggle'),
      planner_local_recovery: toggleOn('engine_behavior_planner_recovery_toggle'),
      retry_clear_cooldowns: toggleOn('engine_behavior_retry_clear_toggle'),
      ...(loopDetectorBackendReady() ? {
        loop_detector_enabled: toggleOn('engine_behavior_loop_detector_toggle'),
        loop_detector_notify_ends: toggleOn('engine_behavior_loop_detector_notify_toggle'),
      } : {}),
      ...loopDetectorGlobalSettings(),
      ...monitoringGlobalSettings(),
      worker_wait_timeout_seconds: num('engine_behavior_worker_wait', 3600),
      planner_stall_timeout_seconds: num('engine_behavior_planner_stall', 1800),
    },
  }, $('engine_behavior_status'));
  if (result) engineBehaviorFormDirty = false;
};

if ($('reset_transport_queue')) $('reset_transport_queue').onclick = () => {
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Reset transport queue settings to your saved default? Live values change immediately.')) return;
  void post('/api/runtime_default_reset', { section: 'transport_queue_tuning' }, $('transport_queue_status'));
};

if ($('reset_transport_queue_factory')) $('reset_transport_queue_factory').onclick = () => {
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Reset transport queue settings to factory defaults? Live values change immediately.')) return;
  void post('/api/runtime_factory_reset', { section: 'transport_queue_tuning' }, $('transport_queue_status'));
};

if ($('set_transport_queue_default')) $('set_transport_queue_default').onclick = () => {
  void post('/api/runtime_default_save', { section: 'transport_queue_tuning' }, $('transport_queue_status'));
};

if ($('clear_transport_queue_default')) $('clear_transport_queue_default').onclick = () => {
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Clear your saved transport queue default? Resets will use factory defaults.')) return;
  void post('/api/runtime_default_clear', { section: 'transport_queue_tuning' }, $('transport_queue_status'));
};

if ($('reset_engine_behavior')) $('reset_engine_behavior').onclick = async () => {
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Reset engine behavior to your saved default? Live values change immediately.')) return;
  const result = await post('/api/runtime_default_reset', { section: 'engine_behavior' }, $('engine_behavior_status'));
  if (result) engineBehaviorFormDirty = false;
};

if ($('reset_engine_behavior_factory')) $('reset_engine_behavior_factory').onclick = async () => {
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Reset engine behavior to factory defaults? Live values change immediately.')) return;
  const result = await post('/api/runtime_factory_reset', { section: 'engine_behavior' }, $('engine_behavior_status'));
  if (result) engineBehaviorFormDirty = false;
};

if ($('set_engine_behavior_default')) $('set_engine_behavior_default').onclick = () => {
  void post('/api/runtime_default_save', { section: 'engine_behavior' }, $('engine_behavior_status'));
};

if ($('clear_engine_behavior_default')) $('clear_engine_behavior_default').onclick = () => {
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Clear your saved engine behavior default? Resets will use factory defaults.')) return;
  void post('/api/runtime_default_clear', { section: 'engine_behavior' }, $('engine_behavior_status'));
};

if ($('save_engine_behavior_backup')) $('save_engine_behavior_backup').onclick = () => {
  const name = String(($('engine_behavior_backup_name') || {}).value || '').trim();
  if (!name) {
    const statusEl = $('engine_behavior_status');
    if (statusEl) statusEl.textContent = 'Save failed: backup name is required';
    return;
  }
  void post('/api/engine_behavior_backup_save', { name }, $('engine_behavior_status'));
};

const engineBackupsListEl = $('engine_behavior_backups_list');
if (engineBackupsListEl) engineBackupsListEl.onclick = (event) => {
  const btn = event.target && typeof event.target.closest === 'function'
    ? event.target.closest('[data-backup-action]') : null;
  if (!btn || !btn.dataset || !btn.dataset.backupAction) return;
  const path = btn.dataset.backupAction === 'restore'
    ? '/api/engine_behavior_backup_restore' : '/api/engine_behavior_backup_delete';
  const backupName = btn.dataset.backupName || '';
  const confirmText = btn.dataset.backupAction === 'restore'
    ? `Restore engine behavior backup "${backupName}"? Live values are overwritten.`
    : `Delete engine behavior backup "${backupName}"? This cannot be undone.`;
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm(confirmText)) return;
  void post(path, { name: backupName }, $('engine_behavior_status'));
};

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

async function downloadDatabaseFile(url, fallbackName) {
  const resp = await fetch(url, { headers: { 'X-CSRF-Token': typeof csrf === 'string' ? csrf : '' } });
  if (!resp.ok) throw new Error(`Download failed (${resp.status})`);
  const blob = await resp.blob();
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = objectUrl;
  link.download = fallbackName;
  if (typeof link.click === 'function') link.click();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

if ($('database_download_link')) $('database_download_link').onclick = async () => {
  try { await downloadDatabaseFile('/api/database/download', 'relayx-backup.db'); }
  catch (e) {
    const line = $('database_result');
    if (line) line.textContent = `Download failed: ${e.message || e}`;
  }
};

if ($('database_export_link')) $('database_export_link').onclick = async () => {
  try { await downloadDatabaseFile('/api/database/export', 'relayx-export.json'); }
  catch (e) {
    const line = $('database_result');
    if (line) line.textContent = `Export failed: ${e.message || e}`;
  }
};

if ($('database_refresh_btn')) $('database_refresh_btn').onclick = () => {
  if (typeof refreshDatabasePanel === 'function') void refreshDatabasePanel();
};

if ($('database_import_btn')) $('database_import_btn').onclick = () => {
  const input = $('database_import_file');
  void stageDatabaseImportFile(input && input.files ? input.files[0] : null);
};

$('save_compliance').onclick = () => post('/api/settings', { history_retention_days: $('history_retention_days').value }, $('compliance_status'));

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

$('save_timing').onclick = () => post('/api/settings', { runtime_tuning: readTimingFields() }, $('timing_status'));

$('reset_timing').onclick = () => {
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Reset timing values to defaults?')) return;
  void post('/api/settings', { runtime_tuning: {} }, $('timing_status'));
};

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


$('template_cancel').onclick = () => closeTemplateEditor(false);

if ($('cfg-template-editor')) {
  $('cfg-template-editor').onclick = (event) => {
    if (event.target === $('cfg-template-editor')) closeTemplateEditor(false);
  };
}
const templateEditorEl = $('cfg-template-editor');
if (templateEditorEl && typeof templateEditorEl.addEventListener === 'function') {
  templateEditorEl.addEventListener('close', () => {
    if (typeof closeTemplateEditor === 'function') closeTemplateEditor(true);
  });
}

if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('keydown', (event) => {
    const editor = $('cfg-template-editor');
    if (event.key === 'Escape' && editor && (typeof isDialogOpen === 'function' ? isDialogOpen(editor) : !editor.hidden)) {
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
  const nameInput = $('template_editor_name');
  const desiredSlug = nameInput ? templateSlug(nameInput.value) : '';
  const earlyStatus = $('template_editor_status');
  if (!isCreate && nameInput && !desiredSlug) {
    templateArmed = false;
    if (earlyStatus) earlyStatus.textContent = 'Template name is required — enter a valid name before saving.';
    return;
  }
  const slot = {};
  let result = null;
  let renameNote = '';
  const currentSlug = templateSlug(templateFile.path || '');
  if (!isCreate && desiredSlug && desiredSlug !== currentSlug) {
    // Rename via the existing endpoints only: create the new file with the
    // edited text, then delete the old one. The old template stays intact
    // if creation fails; if the delete fails both files remain and the
    // status below says so.
    const seat = templateFile.seat || (String(templateFile.path).startsWith('worker/') ? 'worker' : 'planner');
    const newPath = `${seat === 'worker' ? 'worker/' : ''}${desiredSlug}.txt`;
    const oldPath = templateFile.path;
    const created = await post('/api/prompts/create', { seat, name: desiredSlug, text: textarea.value }, null, true, slot);
    if (!created || !created.ok) {
      templateArmed = false;
      if (earlyStatus) earlyStatus.textContent = `Rename failed — old template unchanged: ${slot.error || lastPostError || 'unknown error'}`;
      return;
    }
    const deleted = await post('/api/prompts/delete', { path: oldPath }, null, true, slot);
    templateFile = { ...templateFile, path: newPath, name: desiredSlug };
    if (deleted && deleted.ok) {
      result = deleted;
      renameNote = `Renamed from prompts/${oldPath}. `;
    } else {
      result = created;
      renameNote = `Copy saved at prompts/${newPath}, but deleting prompts/${oldPath} failed (${slot.error || lastPostError || 'unknown error'}) — both templates now exist. `;
    }
  } else {
    const payload = isCreate
      ? { seat: templateFile.seat || 'planner', name: desiredSlug || templateFile.name || templateFile.path, text: textarea.value }
      : { path: templateFile.path, text: textarea.value };
    result = isCreate
      ? await post('/api/prompts/create', payload, null, true, slot)
      : await post('/api/prompts/save', payload, null, true, slot);
  }
  const status = $('template_editor_status');
  templateArmed = false;
  if (result && result.ok) {
    if (status) status.textContent = `${renameNote}Saved prompts/${templateFile.path}.`;
    const prefixElAfter = $('template_editor_prefix');
    if (prefixElAfter) prefixElAfter.textContent = `prompts/${templateFile.seat === 'worker' || String(templateFile.path).startsWith('worker/') ? 'worker/' : ''}`;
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

if (sidebarSearchInput) sidebarSearchInput.oninput = () => {
  sidebarQuery = sidebarSearchInput.value || '';
  renderProjectNav();
};

if (sidebarHiddenBtn) sidebarHiddenBtn.onclick = () => {
  sidebarQuery = '';
  if (sidebarSearchInput) sidebarSearchInput.value = '';
  if (selectedProjectId) delete sidebarCollapsedGroups[selectedProjectId];
  renderProjectNav();
};

if (mobilePairSelect) mobilePairSelect.onchange = () => {
  const [projectId, pairId] = String(mobilePairSelect.value || '').split(':');
  if (projectId) void selectSidebarPair(projectId, pairId || '');
};

if (cockpitStartBtn) cockpitStartBtn.onclick = () => {
  if (!selectedProjectId) return;
  // Contextual primary mode (set by updateCockpitNow): the actions-row
  // primary button performs the safe recovery action in feed/revive
  // states. Programmatic Start fresh delegates bypass this by calling
  // startProject directly, never by clicking this button.
  const mode = cockpitStartBtn.dataset && cockpitStartBtn.dataset.primaryMode;
  if (mode === 'feed') {
    if (typeof feedAwaitingWithArm === 'function') void feedAwaitingWithArm(cockpitStartBtn, 'Feed report');
    return;
  }
  if (mode === 'revive') {
    if (typeof reviveUnresolvedTurn === 'function') void reviveUnresolvedTurn(cockpitStartBtn);
    return;
  }
  startProject(selectedProjectId, cockpitPairIdForSelected());
};

if (cockpitStopBtn) cockpitStopBtn.onclick = () => {
  if (selectedProjectId) stopProject(selectedProjectId, cockpitPairIdForSelected());
};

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

if (cockpitConfigureBtn) cockpitConfigureBtn.onclick = () => {
  const project = (previewProjects || []).find((entry) => entry.id === selectedProjectId);
  if (project) void openBindingDrawer(project.id, cockpitPairIdForSelected() || project.active_pair_id || '', cockpitConfigureBtn);
};

if (cockpitRefreshBtn) cockpitRefreshBtn.onclick = () => {
  if (selectedProjectId) connectionAction('refresh_planner', selectedProjectId, 'Planner tab refreshed', cockpitPairIdForSelected());
};

if (cockpitOpenBtn) cockpitOpenBtn.onclick = () => {
  if (selectedProjectId) connectionAction('open_planner', selectedProjectId, 'Planner tab opened', cockpitPairIdForSelected());
};

if (cockpitQueueBtn) cockpitQueueBtn.onclick = () => openTransportQueueOverlay();

if (transportQueueCloseBtn) transportQueueCloseBtn.onclick = () => closeTransportQueueOverlay();

if (transportQueueModalEl) transportQueueModalEl.onclick = (event) => {
  if (event.target && event.target.id === 'transport_queue_modal') closeTransportQueueOverlay();
}

if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    const modal = $('transport_queue_modal');
    if (modal && (typeof isDialogOpen === 'function' ? isDialogOpen(modal) : !modal.hidden)) closeTransportQueueOverlay();
  });
}

if (cockpitVerifyBtn) cockpitVerifyBtn.onclick = () => {
  if (selectedProjectId) connectionAction('verify', selectedProjectId, 'Verified', cockpitPairIdForSelected());
};

if (cockpitCopyUrlBtn) cockpitCopyUrlBtn.onclick = () => {
  const url = selectedPlannerUrl();
  if (url && typeof copyBindingText === 'function') void copyBindingText(url, cockpitCopyUrlBtn);
};

if (cockpitViewLastBtn) cockpitViewLastBtn.onclick = () => { openLastMessageViewer(); };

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
      closeSidebarMobile('main');
      renderProjectNav();
      renderActiveOverview();
    };
  });
}

if (sidebarFoldBtn) sidebarFoldBtn.onclick = () => {
  sidebarCollapsed = !sidebarCollapsed;
  persistUi03('tb-ui03-sidebar-collapsed', sidebarCollapsed ? '1' : '0');
  renderProjectNav();
};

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

if (mobileNavToggle) mobileNavToggle.addEventListener('keydown', (event) => {
  closeSidebarMobileOnEscape(event);
});

if (sidebarScrim) sidebarScrim.onclick = () => closeSidebarMobile('toggle');

if (sidebarScrim) sidebarScrim.addEventListener('keydown', (event) => {
  closeSidebarMobileOnEscape(event);
});

if (consoleSidebarEl) consoleSidebarEl.addEventListener('keydown', (event) => {
  closeSidebarMobileOnEscape(event);
});

if (typeof document.querySelectorAll === 'function') {
  document.querySelectorAll('[data-page-view]').forEach((btn) => {
    btn.onclick = () => {
      pageView = btn.dataset.pageView;
      persistUi03('tb-ui03-page', pageView);
      if (btn.dataset.navView) { navView = btn.dataset.navView; persistUi03('tb-ui03-nav', navView); }
      closeSidebarMobile('main');
      renderProjectNav();
      renderActiveOverview();
      if (pageView === 'configuration' && typeof refreshDatabasePanel === 'function') void refreshDatabasePanel();
      if (pageView === 'loopguard' && typeof renderLoopguardPage === 'function') renderLoopguardPage();
    };
  });
}

if ($('loopguard_notify_btn')) $('loopguard_notify_btn').onclick = async () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  if (!projectId) return;
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Send a loop-detector hold message to both ends for the selected slot? This dispatches messages, it is not a ping: the Planner message is queued and submitted at the next Planner boundary (even after a later Start if the slot is stopped), and the Worker message is delivered once the Worker is idle. Each end is asked to stop new work and reply with status only. Per-end results will be shown afterwards.')) return;
  const payload = { project_id: projectId };
  if (pairId) payload.pair_id = pairId;
  const result = await post('/api/loop_detector_notify', payload, $('loopguard_status'));
  const statusEl = $('loopguard_status');
  if (statusEl) {
    statusEl.textContent = result
      ? notifyResultText(result)
      : `Notify failed: ${lastPostError || 'unknown error'}`;
  }
};

if ($('mon_save_btn')) $('mon_save_btn').onclick = async () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  if (!projectId || !pairId) return;
  const ticksEl = $('mon_ticks');
  const numVal = (id, fallback) => {
    const el = $(id);
    const n = el ? Number(el.value) : NaN;
    return Number.isFinite(n) ? Math.round(n) : fallback;
  };
  const payload = { project_id: projectId, pair_id: pairId,
    config: { enabled: !!($('mon_enabled_toggle') && $('mon_enabled_toggle').getAttribute('aria-checked') === 'true'),
      persistent_ticks: Math.round(Number(ticksEl && ticksEl.value) || 3),
      phase_long_seconds: numVal('mon_phase_long', 1800),
      pending_long_seconds: numVal('mon_pending_long', 600),
      browser_op_long_seconds: numVal('mon_browser_op_long', 120),
      worker_idle_seconds: numVal('mon_worker_idle', 300),
      action: String((($('mon_action_select') || {}).value) || 'log_only') } };
  const result = await post('/api/monitoring_config_save', payload, $('loopguard_status'));
  if (result) monitoringFormDirty = false;
};

if ($('mon_copy_all_btn')) $('mon_copy_all_btn').onclick = async () => {
  const statusEl = $('loopguard_status');
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Copy the selected slot\'s loop-detector and monitoring settings to ALL slots? Each slot keeps its own detector state/history; only settings are copied.')) return;
  const targets = [];
  for (const project of (previewProjects || [])) {
    for (const pair of (project.pairs_raw || [])) {
      if (pair && pair.id) targets.push({ project_id: project.id, pair_id: pair.id });
    }
  }
  if (!targets.length) return;
  const numVal = (id, fallback) => {
    const el = $(id);
    const n = el ? Number(el.value) : NaN;
    return Number.isFinite(n) ? Math.round(n) : fallback;
  };
  const monConfig = { enabled: !!($('mon_enabled_toggle') && $('mon_enabled_toggle').getAttribute('aria-checked') === 'true'),
    persistent_ticks: Math.round(Number(($('mon_ticks') || {}).value) || 3),
    phase_long_seconds: numVal('mon_phase_long', 1800),
    pending_long_seconds: numVal('mon_pending_long', 600),
    browser_op_long_seconds: numVal('mon_browser_op_long', 120),
    worker_idle_seconds: numVal('mon_worker_idle', 300),
    action: String((($('mon_action_select') || {}).value) || 'log_only') };
  const loopConfig = loopDetectorPageSettings();
  const copyBtn = $('mon_copy_all_btn');
  if (copyBtn) copyBtn.disabled = true;
  let okCount = 0;
  let failCount = 0;
  try {
    const slot = {};
    const result = await post('/api/slot_modules_bulk_save',
      { targets, loop_config: loopConfig, monitoring_config: monConfig }, null, true, slot);
    if (result && Array.isArray(result.results)) {
      for (const entry of result.results) {
        if (entry && entry.ok) okCount += 1; else failCount += 1;
      }
      failCount += Math.max(0, targets.length - result.results.length);
    } else {
      failCount = targets.length;
    }
  } finally {
    if (copyBtn) copyBtn.disabled = false;
  }
  if (statusEl) statusEl.textContent = `Copied settings to ${okCount} slot(s)${failCount ? `, failed ${failCount} (unconfigured slots have no engine)` : ''}.`;
};

if ($('monitoring_open_slot_btn')) $('monitoring_open_slot_btn').onclick = () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  if (projectId && typeof selectSidebarPair === 'function') void selectSidebarPair(projectId, pairId || null, 'overview');
};

for (const presetBtnId of ['mon_preset_quick_quiet', 'mon_preset_quick_balanced', 'mon_preset_quick_strict']) {
  const presetBtn = $(presetBtnId);
  if (!presetBtn) continue;
  presetBtn.onclick = () => {
    const btn = $('loopguard_reset_btn');
    const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
    const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
    if (!projectId || !pairId) return;
    const preset = String(presetBtn.dataset.monitoringPreset || 'balanced');
    for (const pid of ['quiet', 'balanced', 'strict']) {
      const pel = $(`mon_preset_quick_${pid}`);
      if (pel && typeof pel.setAttribute === 'function') pel.setAttribute('aria-pressed', String(pid === preset));
    }
    void post('/api/monitoring_config_save',
      { project_id: projectId, pair_id: pairId, config: { preset } }, $('loopguard_status'));
  };
}

if ($('monitoring_master_toggle_btn')) $('monitoring_master_toggle_btn').onclick = async () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  if (!projectId || !pairId) return;
  const currentlyOn = $('monitoring_master_toggle_btn').dataset.moduleOn === 'true';
  const next = !currentlyOn;
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm(next
        ? 'Turn the loop detector and monitoring watcher ON for this slot?'
        : 'Turn the loop detector and monitoring watcher OFF for this slot? Detector/watcher state resets cleanly on the next ON.')) return;
  const statusEl = $('loopguard_status');
  const r1 = await post('/api/loop_detector_config_save',
    { project_id: projectId, pair_id: pairId, config: { enabled: next, notify_ends: next } }, null, true, {});
  const r2 = r1 ? await post('/api/monitoring_config_save',
    { project_id: projectId, pair_id: pairId, config: { enabled: next } }, null, true, {}) : null;
  if (statusEl) {
    statusEl.textContent = (r1 && r2)
      ? `Module ${next ? 'ON' : 'OFF'} for this slot.`
      : 'Module toggle failed — see dashboard messages.';
  }
};

if ($('lg_reset_btn')) $('lg_reset_btn').onclick = async () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  if (!projectId || !pairId) return;
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Reset this slot loop-detector settings to the global defaults? Detector state/history is kept; only settings fall back.')) return;
  const result = await post('/api/loop_detector_config_save',
    { project_id: projectId, pair_id: pairId, config: {} }, $('loopguard_status'));
  if (result) loopFormDirty = false;
};

if ($('mon_reset_btn')) $('mon_reset_btn').onclick = async () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  if (!projectId || !pairId) return;
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Reset this slot monitoring settings to the global defaults? Episode history is kept; only settings fall back.')) return;
  const result = await post('/api/monitoring_config_save',
    { project_id: projectId, pair_id: pairId, config: {} }, $('loopguard_status'));
  if (result) monitoringFormDirty = false;
};

if ($('monitoring_copy_json_btn')) $('monitoring_copy_json_btn').onclick = async () => {
  const btn = $('loopguard_reset_btn');
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  const eng = pairId && typeof pairEngineState !== 'undefined' ? pairEngineState[pairId] : null;
  const payload = {
    slot: btn && btn.dataset ? btn.dataset.pairId : '',
    loop_detector: eng && eng.loop_detector ? eng.loop_detector.config || null : null,
    monitoring: eng && eng.monitoring ? eng.monitoring.config || null : null,
  };
  const text = JSON.stringify(payload, null, 2);
  const statusEl = $('loopguard_status');
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      throw new Error('clipboard unavailable');
    }
    if (statusEl) statusEl.textContent = 'Slot monitoring settings JSON copied to clipboard.';
  } catch (_) {
    if (statusEl) statusEl.textContent = text;
  }
};

if ($('monitoring_slot_select')) $('monitoring_slot_select').onchange = (event) => {
  const value = String((event.target || {}).value || '');
  const [projectId, pairId] = value.split('|');
  if (projectId && typeof selectSidebarPair === 'function') {
    void selectSidebarPair(projectId, pairId || null, 'loopguard');
  }
};

if ($('mon_preset_all_btn')) $('mon_preset_all_btn').onclick = async () => {
  const statusEl = $('loopguard_status');
  const preset = String((($('mon_preset_select') || {}).value) || 'balanced');
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm(`Apply the "${preset}" monitoring preset to ALL slots? Loop-detector settings are unchanged.`)) return;
  const presetBtn = $('mon_preset_all_btn');
  if (presetBtn) presetBtn.disabled = true;
  let okCount = 0;
  let failCount = 0;
  try {
    const presetTargets = [];
    for (const project of (previewProjects || [])) {
      for (const pair of (project.pairs_raw || [])) {
        if (pair && pair.id) presetTargets.push({ project_id: project.id, pair_id: pair.id });
      }
    }
    if (presetTargets.length) {
      const slot = {};
      const result = await post('/api/slot_modules_bulk_save',
        { targets: presetTargets, monitoring_config: { preset } }, null, true, slot);
      if (result && Array.isArray(result.results)) {
        for (const entry of result.results) {
          if (entry && entry.ok) okCount += 1; else failCount += 1;
        }
        failCount += Math.max(0, presetTargets.length - result.results.length);
      } else {
        failCount = presetTargets.length;
      }
    }
  } finally {
    if (presetBtn) presetBtn.disabled = false;
  }
  if (statusEl) statusEl.textContent = `Preset "${preset}" applied to ${okCount} slot(s)${failCount ? `, failed ${failCount}` : ''}.`;
};

if ($('loopguard_open_slot_btn')) $('loopguard_open_slot_btn').onclick = () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn && btn.dataset ? btn.dataset.projectId : '';
  const pairId = btn && btn.dataset ? btn.dataset.pairId : '';
  if (projectId && typeof selectSidebarPair === 'function') void selectSidebarPair(projectId, pairId || null, 'overview');
};

if ($('loopguard_reset_btn')) $('loopguard_reset_btn').onclick = () => {
  const btn = $('loopguard_reset_btn');
  const projectId = btn.dataset.projectId || '';
  const pairId = btn.dataset.pairId || '';
  if (!projectId || !pairId) return;
  if (typeof window !== 'undefined' && typeof window.confirm === 'function'
      && !window.confirm('Reset the loop detector for the selected slot? This clears detector streak/evidence only; the relay itself is untouched.')) return;
  void post('/api/loop_detector_reset', { project_id: projectId, pair_id: pairId }, $('loopguard_status'));
};

setInterval(updateSnapshotAge, 1000);

setInterval(tickFlowTimer, 1000);

if (sidebarConfigBtn) sidebarConfigBtn.onclick = () => {
  closeSidebarMobile();
  pageView = 'configuration'; persistUi03('tb-ui03-page', pageView);
  selectActivityTab('configuration', true);
  renderProjectNav();
  if (typeof refreshDatabasePanel === 'function') void refreshDatabasePanel();
  const panel = $('configuration_section');
  if (panel && panel.scrollIntoView) panel.scrollIntoView({ block: 'start' });
};

if (titlebarHome) titlebarHome.onclick = () => {
  pageView = 'overview'; persistUi03('tb-ui03-page', pageView);
  renderProjectNav(); renderActiveOverview();
  if (window.scrollTo) window.scrollTo({ top: 0 });
};

if (sidebarReload) sidebarReload.onclick = () => location.reload();

if (statusPillBtn) statusPillBtn.onclick = () => {
  pageView = 'projects'; persistUi03('tb-ui03-page', pageView);
  navView = 'all'; persistUi03('tb-ui03-nav', navView);
  renderProjectNav(); renderActiveOverview();
};

if (titlebarAttention) titlebarAttention.onclick = () => {
  pageView = 'attention'; persistUi03('tb-ui03-page', pageView);
  renderProjectNav(); renderActiveOverview();
};

if ($('titlebar_help')) $('titlebar_help').onclick = () => {
  pageView = 'configuration';
  persistUi03('tb-ui03-page', pageView);
  renderProjectNav(); renderActiveOverview();
  const help = typeof document.querySelector === 'function' ? document.querySelector('.help-details') : null;
  if (help) {
    help.open = true;
    if (typeof help.scrollIntoView === 'function') help.scrollIntoView({ block: 'start' });
  }
};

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
  if (addModal && (typeof isDialogOpen === 'function' ? isDialogOpen(addModal) : !addModal.hidden)) return;
  if (!topbarSearchInput) return;
  event.preventDefault();
  topbarSearchInput.focus();
  topbarSearchInput.select();
});

document.addEventListener('mousedown', (event) => {
  const wrap = $('topbar_search_wrap');
  if (wrap && event.target && !wrap.contains(event.target)) closeTopbarSearch(false);
});

if (historyRefreshBtn) historyRefreshBtn.onclick = () => { if (typeof refresh === 'function') void refresh(); };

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
  document.addEventListener('keydown', (event) => {
    if (!event || event.key !== 'Escape') return;
    const startMenu = $('cockpit_start_menu');
    if (startMenu && !startMenu.hidden) {
      startMenu.hidden = true;
      const sb = $('cockpit_start_menu_btn');
      if (sb && typeof sb.setAttribute === 'function') {
        sb.setAttribute('aria-expanded', 'false');
        if (typeof sb.focus === 'function') sb.focus();
      }
    }
  });
  const closeOpenMenusOnScroll = (event) => {
    const target = event ? event.target : null;
    const insideMenu = (el) => !!(el && target && typeof target.closest === 'function'
      && typeof el.contains === 'function' && el.contains(target));
    const receiptMenu = $('cockpit_now_receipt_menu');
    const cardMenu = $('cockpit_now_card_menu');
    if ((receiptMenu && !receiptMenu.hidden && !insideMenu(receiptMenu))
      || (cardMenu && !cardMenu.hidden && !insideMenu(cardMenu))) {
      if (typeof closeReceiptMenu === 'function') closeReceiptMenu();
    }
    const flowMenu = $('cockpit_flow_menu');
    if (flowMenu && !flowMenu.hidden && !insideMenu(flowMenu) && typeof closeFlowNodeMenu === 'function') {
      closeFlowNodeMenu(false);
    }
    const startMenu = $('cockpit_start_menu');
    if (startMenu && !startMenu.hidden && !insideMenu(startMenu)) {
      startMenu.hidden = true;
      const sb = $('cockpit_start_menu_btn');
      if (sb && typeof sb.setAttribute === 'function') sb.setAttribute('aria-expanded', 'false');
    }
  };
  document.addEventListener('scroll', closeOpenMenusOnScroll, true);
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('resize', closeOpenMenusOnScroll);
  }
  // Documented P/S shortcuts (see How to use): P pauses/resumes; S needs
  // two presses within 3s (first arms, cockpit Stop shows Confirm stop).
  // Never fires while typing, while any dialog/modal is open, or while a
  // cockpit menu is open.
  document.addEventListener('keydown', (event) => {
    if (!event || event.metaKey || event.ctrlKey || event.altKey) return;
    const t = event.target;
    if (t && (/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName || '') || t.isContentEditable)) return;
    const dialogIsOpen = (id) => {
      const el = $(id);
      return !!(el && (typeof isDialogOpen === 'function' ? isDialogOpen(el) : !el.hidden));
    };
    if (dialogIsOpen('binding_drawer_overlay') || dialogIsOpen('add_project_modal')
      || dialogIsOpen('transport_queue_modal') || dialogIsOpen('cfg-template-editor')) return;
    const flowMenuEl = $('cockpit_flow_menu');
    const receiptMenuEl = $('cockpit_now_receipt_menu');
    const startMenuEl = $('cockpit_start_menu');
    if ((flowMenuEl && !flowMenuEl.hidden) || (receiptMenuEl && !receiptMenuEl.hidden)
      || (startMenuEl && !startMenuEl.hidden)) return;
    const key = String(event.key || '').toLowerCase();
    if (key !== 'p' && key !== 's') return;
    const btn = $(key === 'p' ? 'cockpit_pause' : 'cockpit_stop');
    if (!btn || btn.disabled || typeof btn.click !== 'function') return;
    if (key === 's' && typeof confirmArmActive === 'function' && typeof confirmArmStart === 'function') {
      const stopKey = `stop:${selectedProjectId || ''}:${typeof cockpitPairIdForSelected === 'function' ? cockpitPairIdForSelected() || '' : ''}`;
      if (!confirmArmActive(stopKey)) {
        confirmArmStart(stopKey, 3000, () => {
          if (typeof renderActiveOverview === 'function') renderActiveOverview();
        });
        if (typeof renderActiveOverview === 'function') renderActiveOverview();
        event.preventDefault();
        return;
      }
      if (typeof confirmArmClear === 'function') confirmArmClear(stopKey);
    }
    event.preventDefault();
    btn.click();
  });
}

if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
  const narrowMq = window.matchMedia('(max-width: 760px)');
  const syncNarrowChrome = () => {
    if (!narrowMq.matches && typeof closeSidebarMobileForBreakpointExit === 'function') closeSidebarMobileForBreakpointExit();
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
  const stopAllLabelEl = stopAllBtn.querySelector ? stopAllBtn.querySelector('.stop-all-label') : null;
  const stopAllSignEl = stopAllBtn.querySelector ? stopAllBtn.querySelector('.stop-all-sign') : null;
  const setStopAllLabel = (text, sign) => {
    if (stopAllLabelEl) stopAllLabelEl.textContent = text;
    else stopAllBtn.textContent = text;
    if (stopAllSignEl && sign) stopAllSignEl.textContent = sign;
  };
  let stopAllArmed = false;
  let stopAllTimer = null;
  const disarmStopAll = () => {
    stopAllArmed = false;
    if (stopAllTimer) { clearTimeout(stopAllTimer); stopAllTimer = null; }
    setStopAllLabel('Stop all running pairs', '🛑');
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
      setStopAllLabel(`Confirm stop ${activePairCount}`, '⚠️');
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

if ($('add_project_modal') && typeof $('add_project_modal').addEventListener === 'function') {
  $('add_project_modal').addEventListener('close', () => {
    if (projectDraft && typeof closeAddProjectModal === 'function') closeAddProjectModal();
  });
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
  // Instant live events for the selected cockpit session: the SSE stream
  // pushes engine activity as it happens; the 2s poll remains the fallback
  // and keeps seeding the strip when the stream is unavailable.
  if (typeof EventSource === 'function') {
    try {
      const liveSource = new EventSource('/api/events');
      let lastLiveRefresh = 0;
      liveSource.addEventListener('activity', (event) => {
        try {
          const data = JSON.parse(event.data);
          const selectedId = typeof selectedCockpitPairId === 'function' ? selectedCockpitPairId() : null;
          if (selectedId && data.pair_id === selectedId && typeof appendCockpitLiveEvent === 'function') {
            appendCockpitLiveEvent(data);
          }
          const now = Date.now();
          if (now - lastLiveRefresh > 1000 && typeof refresh === 'function') {
            lastLiveRefresh = now;
            void refresh();
          }
        } catch (e) {}
      });
    } catch (e) {}
  }
})();

(function () {
  var seg = document.getElementById('theme_seg');
  if (!seg) return;
  var apply = function (mode) {
    try { window.localStorage.setItem('tb-theme', mode); } catch (e) {}
    document.documentElement.dataset.theme = mode;
    seg.querySelectorAll('button').forEach(function (button) {
      button.setAttribute('aria-checked', String(button.dataset.theme === mode));
      button.tabIndex = button.dataset.theme === mode ? 0 : -1;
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

// Job queue panel (Overview): incomplete register jobs in effective
// priority/documented order, movable with up/down controls. Saving
// persists explicit priority values (1..n, user-set) via the backend
// targeted YAML edit; Planner selection follows the same order.
let jobQueueItems = [];
let jobQueueDirty = false;
function renderJobQueue() {
  const list = $('job_queue_list');
  const saveBtn = $('job_queue_save');
  const resetBtn = $('job_queue_reset');
  const statusEl = $('job_queue_status');
  if (!list) return;
  const rows = jobQueueItems.map((job, index) => {
    const row = document.createElement('div');
    row.className = 'job-queue-row';
    const rank = document.createElement('span');
    rank.className = 'job-queue-rank';
    rank.textContent = String(index + 1);
    const title = document.createElement('span');
    title.className = 'job-queue-title';
    title.textContent = job.title || job.id;
    title.title = job.id || '';
    const status = document.createElement('span');
    status.className = 'job-queue-status';
    status.textContent = job.status || '';
    const upBtn = document.createElement('button');
    upBtn.type = 'button';
    upBtn.className = 'btn small-btn ghost job-queue-move';
    upBtn.textContent = '↑';
    upBtn.setAttribute('aria-label', `Move ${job.title || job.id} up`);
    upBtn.disabled = index === 0;
    upBtn.onclick = () => moveJobQueueItem(index, -1);
    const downBtn = document.createElement('button');
    downBtn.type = 'button';
    downBtn.className = 'btn small-btn ghost job-queue-move';
    downBtn.textContent = '↓';
    downBtn.setAttribute('aria-label', `Move ${job.title || job.id} down`);
    downBtn.disabled = index === jobQueueItems.length - 1;
    downBtn.onclick = () => moveJobQueueItem(index, 1);
    row.append(rank, title, status, upBtn, downBtn);
    return row;
  });
  if (typeof list.replaceChildren === 'function') list.replaceChildren(...rows);
  else { list.innerHTML = ''; rows.forEach((r) => list.append(r)); }
  if (saveBtn) saveBtn.disabled = !jobQueueDirty;
  if (resetBtn) resetBtn.disabled = !jobQueueDirty;
  if (statusEl && !jobQueueDirty) {
    statusEl.textContent = `${jobQueueItems.length} incomplete job(s) in queue order.`;
  }
}
function moveJobQueueItem(index, dir) {
  const target = index + dir;
  if (target < 0 || target >= jobQueueItems.length) return;
  const [moved] = jobQueueItems.splice(index, 1);
  jobQueueItems.splice(target, 0, moved);
  jobQueueDirty = true;
  const statusEl = $('job_queue_status');
  if (statusEl) statusEl.textContent = 'Unsaved order — Save to persist, Reset to reload.';
  renderJobQueue();
}
async function loadJobQueue() {
  const statusEl = $('job_queue_status');
  try {
    const res = await fetch('/api/job_queue', { cache: 'no-store' });
    const data = await res.json().catch(() => null);
    if (!res.ok || !data || !Array.isArray(data.jobs)) throw new Error((data && data.error) || ('HTTP ' + res.status));
    jobQueueItems = data.jobs;
    jobQueueDirty = false;
    renderJobQueue();
  } catch (e) {
    if (statusEl) statusEl.textContent = `Queue load failed: ${e.message || e}`;
  }
}
async function saveJobQueue() {
  const statusEl = $('job_queue_status');
  const saveBtn = $('job_queue_save');
  if (saveBtn) saveBtn.disabled = true;
  const slot = {};
  let result = null;
  try {
    result = await post('/api/job_queue/reorder',
      { order: jobQueueItems.map((j) => j.id) }, null, true, slot);
  } catch (e) {
    result = null;
    if (statusEl) statusEl.textContent = `Save failed: ${e.message || e}`;
    return;
  }
  if (result && result.ok && Array.isArray(result.jobs)) {
    jobQueueItems = result.jobs;
    jobQueueDirty = false;
    renderJobQueue();
    if (statusEl) statusEl.textContent = 'Saved — order applies to Planner job selection.';
  } else {
    if (saveBtn) saveBtn.disabled = false;
    if (statusEl) statusEl.textContent = `Save failed: ${slot.error || lastPostError || 'unknown error'}`;
  }
}
if ($('job_queue_save')) $('job_queue_save').onclick = () => { void saveJobQueue(); };
if ($('job_queue_reset')) $('job_queue_reset').onclick = () => { void loadJobQueue(); };
if ($('job_queue_list')) void loadJobQueue();
