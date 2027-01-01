/** Locate ChatGPT's editable composer inside the exact conversation form. */
export function plannerComposerFormSelector(conversationId) {
  if (!/^[A-Za-z0-9_-]+$/.test(conversationId || '')) {
    throw new Error('Planner conversation identity is invalid');
  }
  return `form[data-chatgpt-composer]:has([data-above-composer-conversation-id="chatgpt:${conversationId}"])`;
}

export function plannerComposerSelector(conversationId) {
  return `${plannerComposerFormSelector(conversationId)} [contenteditable="true"][role="textbox"]`;
}

/** Compare the complete payload while ignoring whitespace-only DOM layout differences. */
export function normalizePlannerText(value) {
  return String(value || '').normalize('NFC').replace(/\u00a0/g, ' ')
    .replace(/\r\n?/g, '\n').replace(/\s+/g, ' ').trim();
}

/** Match a complete payload across harmless long-form DOM whitespace layout. */
export function plannerTextMatches(left, right) {
  const expected = normalizePlannerText(left);
  const observed = normalizePlannerText(right);
  if (expected === observed) return true;
  if (Math.min(expected.length, observed.length) < 512) return false;
  return expected.replace(/\s/g, '') === observed.replace(/\s/g, '');
}

/**
 * Single source of truth for Planner transcript detection.
 *
 * ChatGPT ships two message structures and has drifted between them:
 *   legacy  : [data-message-author-role="user|assistant"]
 *   current : turn container [data-chatgpt-search-message-ids="<id>"] >
 *             [data-conversation-role="user|assistant"] >
 *             [data-user-message-bubble] (user side)
 *
 * Search UNIT keys (data-chatgpt-search-unit-key /
 * data-content-search-unit-key) are layout keys and are deliberately NOT
 * treated as message identity: they are not a permanent message id.
 */
export const PLANNER_DOM = Object.freeze({
  userSelectors: Object.freeze([
    '[data-user-message-bubble]', '[data-message-author-role="user"]']),
  assistantSelectors: Object.freeze([
    '[data-conversation-role="assistant"]', '[data-message-author-role="assistant"]']),
  composerSelectors: Object.freeze([
    '#prompt-textarea', 'form [contenteditable="true"][role="textbox"]',
    '[contenteditable="true"][role="textbox"]', 'textarea[tabindex="0"]']),
  // Ordered most-specific first. Message-id attributes only; unit keys are
  // intentionally absent.
  nodeIdAttributes: Object.freeze([
    'data-dil-message-id', 'data-message-id', 'data-user-message-id',
    'data-chatgpt-selection-message-id']),
  descendantIdAttributes: Object.freeze([
    'data-dil-message-id', 'data-message-id', 'data-user-message-id',
    'data-chatgpt-selection-message-id']),
  containerIdAttributes: Object.freeze([
    'data-chatgpt-search-message-ids', 'data-chatgpt-selection-message-id']),
  stripSelectors: Object.freeze([
    'button', '[role="toolbar"]', 'svg', '[hidden]', '[aria-hidden="true"]']),
  loginSelectors: Object.freeze([
    'a[href*="auth/login"]', 'button[data-testid*="login"]', 'input[type="email"]']),
  rateLimitPattern: 'temporary limit|rate limit|too many requests|out of usage',
});

/**
 * In-page collector for Planner user bubbles (self-contained: Playwright
 * serializes it). Nested matches are one message, not two. Identity facts are
 * returned raw; resolveUserMessageId applies the shared priority in Node so
 * the immediate and delayed receipt paths cannot diverge.
 */
export function collectPlannerUserFacts(config) {
  let matches = [];
  try {
    // One combined query keeps document order (transcript order).
    matches = [...document.querySelectorAll(config.userSelectors.join(', '))];
  } catch {
    for (const selector of config.userSelectors) {
      try { matches.push(...document.querySelectorAll(selector)); } catch { /* invalid selector */ }
    }
  }
  const unique = [...new Set(matches)];
  // Keep the innermost match: a legacy wrapper and its current bubble are one
  // message, never two.
  const nodes = unique.filter((node) => !unique.some(
    (other) => other !== node && node.contains(other)));
  const attr = (element, name) => {
    try { return element.getAttribute(name) || null; } catch { return null; }
  };
  return nodes.map((node) => {
    const clone = node.cloneNode(true);
    for (const selector of config.stripSelectors) {
      try { clone.querySelectorAll(selector).forEach((item) => item.remove()); } catch { /* ignore */ }
    }
    const nodeIds = {};
    for (const name of config.nodeIdAttributes) nodeIds[name] = attr(node, name);
    const descendantIds = [];
    for (const name of config.descendantIdAttributes) {
      const found = node.querySelector(`[${name}]`);
      if (found) descendantIds.push({ attribute: name, value: attr(found, name) });
    }
    const containerIds = [];
    for (const name of config.containerIdAttributes) {
      let holder;
      try { holder = node.closest(`[${name}]`); } catch { holder = null; }
      if (holder) containerIds.push({ attribute: name, value: attr(holder, name) });
    }
    return {
      text: (clone.innerText || clone.textContent || '').replace(/\u00a0/g, ' ').trim(),
      visibility: document.visibilityState,
      nodeIds, descendantIds, containerIds,
    };
  });
}

/**
 * Resolve one collected fact to a message id.
 *
 * Every candidate id is gathered first. One distinct id is identity; several
 * conflicting ids (node vs descendant vs container, or a container holding a
 * list) are ambiguous and resolve to NO identity. Never pick by position.
 */
export function resolveUserMessageId(facts) {
  const candidates = [];
  const nodeIds = (facts && facts.nodeIds) || {};
  for (const attribute of PLANNER_DOM.nodeIdAttributes) {
    if (nodeIds[attribute]) candidates.push({ id: nodeIds[attribute], source: `node:${attribute}` });
  }
  for (const row of (facts && facts.descendantIds) || []) {
    if (row.value) candidates.push({ id: row.value, source: `descendant:${row.attribute}` });
  }
  for (const row of (facts && facts.containerIds) || []) {
    for (const id of String(row.value || '').split(/\s+/).filter(Boolean)) {
      candidates.push({ id, source: `container:${row.attribute}` });
    }
  }
  const distinct = [...new Set(candidates.map((row) => row.id))];
  if (distinct.length === 1) return { id: distinct[0], source: candidates[0].source };
  if (distinct.length > 1) {
    return { id: null, source: null, ambiguous: true, candidate_ids: distinct.slice(0, 5) };
  }
  return { id: null, source: null };
}

/**
 * Shared row construction for both receipt paths: resolve identity, merge
 * duplicate elements of one message, keep rows without identity explicit.
 */
export function userMessageRows(facts) {
  const rows = [];
  const byId = new Map();
  for (const fact of facts || []) {
    const identity = resolveUserMessageId(fact);
    const text = String((fact && fact.text) || '');
    if (!identity.id) {
      rows.push({ id: null, role: 'user', text, identity_source: null,
        ...(identity.ambiguous
          ? { identity_ambiguous: true, candidate_ids: identity.candidate_ids } : {}) });
      continue;
    }
    const existing = byId.get(identity.id);
    if (!existing) {
      const row = { id: identity.id, role: 'user', text,
        identity_source: identity.source, duplicate_elements: 0 };
      byId.set(identity.id, row);
      rows.push(row);
    } else {
      existing.duplicate_elements += 1;
      if (text.length > (existing.text || '').length) existing.text = text;
    }
  }
  return rows;
}

/**
 * Classify tab facts without equating "legacy selectors found nothing" with
 * "unhealthy". Unknown structures are reported as unknown, never as proof of
 * a broken page.
 */
export function classifyPlannerTab(facts) {
  const value = facts || {};
  const ready = value.readyState === 'complete';
  const messages = Number(value.messages || 0);
  const hasSurface = Boolean(value.composer || messages > 0);
  let blocking = 'none';
  if (value.login) blocking = 'login';
  else if (value.rateLimited) blocking = 'rate_limited';
  else if (value.errorBanner) blocking = 'error';
  const hydration = hasSurface ? 'hydrated' : (value.appShell ? 'unhydrated' : 'unknown');
  return {
    healthy: ready && blocking === 'none' && hydration === 'hydrated',
    ready, hydration, blocking,
  };
}

/** Expand presentation-only truncation in Planner user-message bubbles. */
export async function expandCollapsedPlannerUserMessages(page) {
  const bubbles = page.locator(PLANNER_DOM.userSelectors.join(', '));
  let expanded = 0;
  const count = await bubbles.count();
  for (let index = 0; index < count; index += 1) {
    const controls = bubbles.nth(index).locator('button').filter({ hasText: /^\s*Show more\s*$/i });
    const controlCount = await controls.count();
    for (let controlIndex = 0; controlIndex < controlCount; controlIndex += 1) {
      const control = controls.nth(controlIndex);
      if (!await control.isVisible()) continue;
      // The Planner thread is a virtualized scroller: a collapsed bubble's
      // control usually sits far outside the viewport, where Playwright never
      // considers it stable. Expansion is presentation-only because innerText
      // already carries the full text, so a failed click must never abort the
      // read-only receipt snapshot that runs before the submit boundary.
      try {
        await control.scrollIntoViewIfNeeded({ timeout: 2000 });
        await control.click({ timeout: 2000 });
        expanded += 1;
      } catch {
        // Presentation-only fallback: a virtualized/off-screen control can
        // fail Playwright's stability click even though a direct DOM click
        // expands the bubble (observed on a 24KB Planner user message).
        try {
          const clicked = await control.evaluate((el) => { el.click(); return true; });
          if (clicked) expanded += 1;
        } catch {
          continue;
        }
      }
    }
  }
  return expanded;
}

export async function findPlannerComposer(page, conversationId) {
  // Empty/invalid id (a not-yet-materialized GPT page at session creation):
  // skip the id-scoped selector entirely and use the generic fallbacks.
  if (conversationId && /^[A-Za-z0-9_-]+$/.test(conversationId)) {
    const exact = page.locator(plannerComposerSelector(conversationId));
    if (await exact.count() === 1) return exact;
  }
  // Fallback for ChatGPT DOM drift in the conversation-id attribute. The
  // caller has already verified the page URL identifies this exact
  // conversation, so the page's single composer form is unambiguous.
  const generic = page.locator('form[data-chatgpt-composer] [contenteditable="true"][role="textbox"]');
  if (await generic.count() === 1) return generic;
  // Fallback for the 2026-12 DOM change: the composer form lost its
  // data-chatgpt-composer attribute and the textbox its stable aria-label
  // ("Ask ChatGPT" -> "Work with ChatGPT"). The main composer is the
  // fieldset-scoped editable textbox; the conversation's "Start writing"
  // thread editors are not inside a fieldset. The caller has already
  // verified the page URL identifies this exact conversation.
  const scoped = page.locator('fieldset [contenteditable="true"][role="textbox"]');
  const scopedCount = await scoped.count();
  if (scopedCount >= 1) {
    const last = scoped.nth(scopedCount - 1);
    if (await last.isVisible().catch(() => false)) return last;
  }
  return null;
}

/** The Send control for a composer: form-scoped when the form exists,
 * otherwise the page-level send button (URL identity already verified). */
export async function findPlannerSendButton(page, conversationId) {
  if (conversationId && /^[A-Za-z0-9_-]+$/.test(conversationId)) {
    const scoped = page.locator(plannerComposerFormSelector(conversationId))
      .locator('button[data-testid="send-button"], button[aria-label*="Send" i]').last();
    if (await scoped.count().catch(() => 0)) return scoped;
  }
  return page.locator('button[data-testid="send-button"], button[aria-label*="Send" i]').last();
}

export async function resolvePlannerComposer(page, conversationId) {
  const composer = await findPlannerComposer(page, conversationId);
  if (!composer) throw new Error('Expected one composer for Planner conversation; found 0 or multiple');
  await composer.waitFor({ state: 'visible', timeout: 15000 });
  if (!await composer.isEditable()) throw new Error('Planner composer is visible but not editable');
  // Brief stabilization delay for ProseMirror to settle after becoming visible.
  await page.waitForTimeout(300);
  return composer;
}

async function composerIsFocused(composer) {
  return composer.evaluate((el) => document.activeElement === el).catch(() => false);
}

/** Focus the composer without depending on Playwright's stability-gated click.
 * A hidden/occluded tab never produces animation frames, so click() can wait
 * the full default timeout for an element that is already visible+editable.
 * In-page focus needs no frames; verify it landed, then fall back to
 * bringToFront + a bounded click, then a forced click. Throwing before any
 * typing keeps the caller's submission_attempted=false retry semantics. */
export async function focusComposer(composer, page, { allowActivate = true } = {}) {
  await composer.evaluate((el) => el.focus()).catch(() => {});
  if (await composerIsFocused(composer)) return;
  if (!allowActivate) {
    // Background policy: never steal operator focus. In-page focus is the
    // only permitted route; fail before any typing.
    throw new Error('Planner composer could not be focused in-page; no text entered');
  }
  await page.bringToFront().catch(() => {});
  await composer.click({ timeout: 5000 }).catch(() => {});
  if (await composerIsFocused(composer)) return;
  await composer.click({ force: true, timeout: 5000 }).catch(() => {});
  if (await composerIsFocused(composer)) return;
  throw new Error('Planner composer could not be focused; no text entered');
}

/** Poll until Send is both visible and enabled (bounded). Visibility alone
 * is not actionable: ChatGPT enables Send a beat after it renders, and
 * clearing a correct payload merely for that lag causes paste/cancel churn.
 * Returns the last observed state instead of throwing so callers can defer
 * with a precise reason. */
export async function waitForPlannerSendReady(send, { timeoutMs = 60000, pollMs = 250 } = {}) {
  const deadline = Date.now() + timeoutMs;
  let visible, enabled;
  for (;;) {
    visible = await send.isVisible().catch(() => false);
    enabled = visible ? await send.isEnabled().catch(() => false) : false;
    if (visible && enabled) return { visible: true, enabled: true };
    if (Date.now() >= deadline) return { visible, enabled };
    await new Promise((resolve) => setTimeout(resolve, pollMs));
  }
}

/** Click Send with bounded fallbacks that never blindly repeat a click.

 * Playwright's click waits for the element to be stable; long fills can
 * keep the composer layout moving and exhaust that wait even though the
 * button is visible and enabled. Scroll it into view, bring the tab
 * forward, retry the normal click, and only then — after re-verifying
 * the composer still holds the complete payload and the button is
 * still actionable — force one click. Any failure before the forced
 * click rethrows the original error so the caller keeps its ambiguous-
 * send evidence semantics. The script-click rung additionally requires
 * caller-supplied absence proof from a bounded bubble/composer
 * observation window (see the recheck in send_chatgpt.js); without it,
 * failures stop after the forced rung. */
export async function clickPlannerSendButton(send, composer, page, text, safeguards = null) {
  const recheck = async () => {
    if (safeguards && typeof safeguards.recheck === 'function') {
      const verdict = await safeguards.recheck().catch(() => null);
      return verdict === true || Boolean(verdict && verdict.ok === true);
    }
    const current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
    return current !== null && (!text || plannerTextMatches(current, text))
      && await send.isVisible().catch(() => false)
      && await send.isEnabled().catch(() => false);
  };
  await page.bringToFront().catch(() => {});
  await send.scrollIntoViewIfNeeded({ timeout: 5000 }).catch(() => {});
  try {
    await send.click({ timeout: 15000 });
    return { forced: false };
  } catch (firstError) {
    if (!await recheck()) throw firstError;
    await page.bringToFront().catch(() => {});
    try {
      await send.click({ force: true, timeout: 15000 });
      return { forced: true };
    } catch {
      // Script-click rung only with caller-supplied absence proof.
      if (!safeguards || typeof safeguards.recheck !== 'function') throw firstError;
      if (!await recheck()) throw firstError;
      await send.evaluate((el) => el.click());
      return { forced: true, scriptClick: true };
    }
  }
}

/** Classify composer content against the intended payload (all normalized).
 * 'empty' needs no action; 'full'/'partial' is our own content (a complete
 * fill or an interrupted one); anything else is foreign and must never be
 * cleared or sent over. plannerTextMatches is safe for this test: exact
 * normalized equality first, and for texts >= 512 chars whitespace-only
 * insensitive comparison — truncation of non-whitespace content always
 * mismatches, so incomplete content can never classify as 'full'. */
export function composerOwnership(current, text) {
  const seen = normalizePlannerText(current);
  const want = normalizePlannerText(text);
  if (!seen) return 'empty';
  if (plannerTextMatches(current, text)) return 'full';
  if (want.startsWith(seen) && seen.length > 0) return 'partial';
  return 'foreign';
}

/** Attach a presentation-only user-bubble observer BEFORE dispatch. */
export async function beginUserMessageObservation(page, expectedWatermark = '') {
  return page.evaluate(({ config, expectedWatermark }) => {
    try {
      const globals = /** @type {any} */ (window);
      // Target only the bracketed Relay prefix: the rest of the first line is
      // payload title text whose markdown characters (e.g. backticks) do not
      // survive ChatGPT rendering.
      const rawExpected = String(expectedWatermark || '');
      const prefixMatch = rawExpected.match(/^\[Relay [0-9a-f]{24} [^\]]+\]/);
      const expected = prefixMatch ? prefixMatch[0] : rawExpected;
      const baseline = new Set();
      const seen = new Map();
      let baselineReady = false;
      const matches = () => {
        let rows = [];
        try {
          rows = [...document.querySelectorAll(config.userSelectors.join(', '))];
        } catch {
          for (const selector of config.userSelectors) {
            try { rows.push(...document.querySelectorAll(selector)); } catch { /* invalid */ }
          }
        }
        const unique = [...new Set(rows)];
        return unique.filter((node) => !unique.some(
          (other) => other !== node && node.contains(other)));
      };
      const collect = () => {
        for (const node of matches()) {
          if (!baselineReady) { baseline.add(node); continue; }
          if (baseline.has(node)) continue;
          // Refresh every mutation: a partially rendered bubble may become valid.
          seen.set(node, node.textContent || '');
        }
        baselineReady = true;
      };
      collect();
      const observer = new MutationObserver(collect);
      observer.observe(document.body, { childList: true, subtree: true, characterData: true });
      globals.__relayxReceiptObservation = { observer, seen, baseline, collect, expected, config };
      return { attached: true, baseline_size: baseline.size };
    } catch (error) {
      return { attached: false, reason: String((error && error.message) || error) };
    }
  }, { config: PLANNER_DOM, expectedWatermark });
}

/** Bounded read of the pre-attached observation; always disconnects. */
export async function readUserMessageObservation(page, windowMs = 3000) {
  const started = Date.now();
  const observation = page.evaluate(async (windowMs) => {
    const globals = /** @type {any} */ (window);
    const state = globals.__relayxReceiptObservation;
    if (!state) return { available: false, reason: 'observer not attached', rows: [] };
    try {
      state.collect();
      const deadline = Date.now() + windowMs;
      const hasCandidate = () => [...state.seen.values()].some(
        (text) => String(text || '').trimStart().startsWith(state.expected));
      while (Date.now() < deadline && !hasCandidate()) {
        await new Promise((resolve) => setTimeout(resolve, 150));
      }
      state.collect();
      // Raw identity facts only: Node applies the shared identity priority.
      return {
        available: true,
        rows: [...state.seen.entries()].map(([node, text]) => ({
          text,
          nodeIds: Object.fromEntries(state.config.nodeIdAttributes.map(
            (name) => [name, node.getAttribute(name) || null])),
          descendantIds: state.config.descendantIdAttributes.map(
            (name) => ({ attribute: name,
              value: node.querySelector(`[${name}]`)?.getAttribute(name) || null }))
            .filter((row) => row.value),
          containerIds: state.config.containerIdAttributes.map(
            (name) => ({ attribute: name,
              value: node.closest(`[${name}]`)?.getAttribute(name) || null }))
            .filter((row) => row.value),
        })),
      };
    } finally {
      try { state.observer.disconnect(); } catch { /* already gone */ }
      delete globals.__relayxReceiptObservation;
    }
  }, windowMs).catch((error) => ({
    // A dead page or closed connection is an unavailable tab, not a
    // silent timeout: the caller keeps the attempted-delivery fence.
    available: false, tab_unavailable: true, rows: [],
    reason: String((error && error.message) || error).slice(0, 200),
  }));
  let timer;
  const nodeDeadline = new Promise((resolve) => {
    timer = setTimeout(() => resolve({ available: false, reason: 'node deadline exceeded', rows: [] }),
      windowMs + 2000);
  });
  try {
    const result = await Promise.race([observation, nodeDeadline]);
    return { ...result, rows: userMessageRows(result.rows), elapsed_ms: Date.now() - started };
  } finally {
    clearTimeout(timer);
  }
}

/** Empty the composer through the editor's own selection model.
 *
 * Keyboard shortcuts are not delivered to hidden tabs, so background callers
 * use a DOM Range plus execCommand('delete'), which the editor handles as a
 * trusted input. Guards are revalidated inside the same synchronous page task:
 * the conversation identity and the exact draft hash must still match, so a
 * draft modified between attribution and deletion is preserved. The Range is
 * always scoped to the composer element. Never replaces innerHTML/textContent. */
export async function clearComposerByRange(composer, { expectedSha = null, expectedText = null, conversationId = null } = {}) {
  return composer.evaluate(async (el, guard) => {
    try {
      const normalize = (value) => String(value || '').normalize('NFC').replace(/\u00a0/g, ' ')
        .replace(/\r\n?/g, '\n').replace(/\s+/g, ' ').trim();
      const conversationFromUrl = (href) => {
        const parts = String(href || '').split(/[?#]/)[0].split('/').filter(Boolean);
        const index = parts.lastIndexOf('c');
        return index >= 0 ? parts[index + 1] : null;
      };
      if (guard.conversationId && conversationFromUrl(location.href) !== guard.conversationId) {
        return { supported: true, empty: false, reason: 'conversation identity changed before deletion' };
      }
      const current = el.innerText || el.textContent || '';
      if (guard.expectedText != null) {
        if (normalize(current) !== normalize(guard.expectedText)) {
          return { supported: true, empty: false, reason: 'draft changed before deletion; preserved' };
        }
      } else if (guard.expectedSha) {
        const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(normalize(current)));
        const sha = Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, '0')).join('');
        if (sha !== guard.expectedSha) {
          return { supported: true, empty: false, reason: 'draft changed before deletion; preserved' };
        }
      }
      const selection = window.getSelection();
      if (!selection || typeof document.createRange !== 'function') {
        return { supported: false, empty: false, reason: 'selection API unavailable' };
      }
      const range = document.createRange();
      range.selectNodeContents(el);
      selection.removeAllRanges();
      selection.addRange(range);
      const executed = document.execCommand('delete');
      const text = el.innerText || el.textContent || '';
      return { supported: true, executed, textLength: text.length, empty: !text.trim() };
    } catch (error) {
      return { supported: false, empty: false, reason: String((error && error.message) || error) };
    }
  }, { expectedSha, expectedText, conversationId });
}

/** Clear the composer only when its content is attributable to our own
 * fill (complete or an interrupted prefix). Returns true when the composer
 * is empty afterwards without touching foreign content; false when foreign
 * content was left intact or the DOM could not be read. */
export async function clearComposerIfOurs(composer, page, text, { allowActivate = true } = {}) {
  const current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
  if (current === null) return false;
  const ownership = composerOwnership(current, text);
  if (ownership === 'empty') return true;
  if (ownership === 'foreign') return false;
  if (!allowActivate) {
    // Background policy: editor-compatible Range deletion, never keyboard
    // shortcuts, and no activation. Fail safely if it does not empty.
    const outcome = await clearComposerByRange(composer, { expectedText: current }).catch(() => null);
    if (!outcome || !outcome.empty) return false;
    await page.waitForTimeout(150);
    const after = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
    return after !== null && !String(after).trim();
  }
  await focusComposer(composer, page, { allowActivate });
  await page.keyboard.press('ControlOrMeta+a').catch(() => {});
  await page.keyboard.press('Backspace').catch(() => {});
  return true;
}

/** Re-verify complete composer content immediately before arming Send.
 * Guards the fill → click window against concurrent modification (owner
 * typing, render churn). Never sends on mismatch; clears only our own
 * content and leaves foreign drafts untouched. */
export async function verifyComposerBeforeSend(composer, page, text, { allowActivate = true } = {}) {
  const current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
  if (current !== null && plannerTextMatches(current, text)) return { ok: true };
  const cleared = current === null ? false
    : await clearComposerIfOurs(composer, page, text, { allowActivate }).catch(() => false);
  return {
    ok: false,
    cleared,
    reason: current === null
      ? 'Planner composer content unreadable before send; send withheld'
      : 'Planner composer content changed after fill; send withheld',
  };
}

/** Build a compact, log-safe account of a failed Send click. Pure (no DOM
 * beyond the provided values) so it is unit-testable; the caller gathers
 * the inputs defensively. Never includes full payload text — a 120-char
 * preview plus lengths and a boolean verdict suffice for triage. */
export function describeSendEvidence({ conversationId, composerText, expectedText, buttonVisible, buttonEnabled, userMessages, error }) {
  const current = String(composerText || '');
  const expected = String(expectedText || '');
  const complete = plannerTextMatches(current, expected);
  const bubbles = Array.isArray(userMessages) ? userMessages : null;
  const last = bubbles && bubbles.length ? bubbles[bubbles.length - 1] : null;
  const evidence = {
    conversation_id: conversationId || null,
    composer_chars: current.length,
    expected_chars: expected.length,
    composer_complete: complete,
    composer_preview: current.slice(0, 120),
    send_visible: buttonVisible === true,
    send_enabled: buttonEnabled === true,
    observed_user_messages: bubbles === null ? null : bubbles.length,
    last_user_message_id: (last && (last.id || null)) || null,
    error: String((error && error.message) || error || 'unknown send failure'),
  };
  return {
    evidence,
    summary: `Send click ${complete ? 'failed after a complete fill' : 'withheld: composer INCOMPLETE'} ` +
      `(composer ${current.length}/${expected.length} chars, ` +
      `send button visible=${evidence.send_visible} enabled=${evidence.send_enabled}, ` +
      `user bubbles observed=${evidence.observed_user_messages === null ? 'unknown' : evidence.observed_user_messages}): ` +
      evidence.error,
  };
}

/** Fill once and invoke a transport callback; throws before any send when
 * the composer cannot be verified to hold the complete payload. */
export async function fillPlannerComposer({ page, conversationId, text, transport, allowActivate = true }) {
  if (typeof text !== 'string' || !text.length) throw new Error('Planner payload must be non-empty text');
  if (typeof transport !== 'function') throw new Error('Planner submit transport is required');
  const composer = await resolvePlannerComposer(page, conversationId);
  // Classify any existing draft before touching it: an exact fill of this
  // payload continues straight to the transport re-verification; a foreign
  // draft is preserved untouched; empty/own-partial proceeds to fill below.
  const existing = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
  if (existing !== null) {
    const ownership = composerOwnership(existing, text);
    if (ownership === 'full') return transport(composer);
    if (ownership === 'foreign') {
      throw new Error('Planner composer contains a foreign draft; preserved, no send attempted');
    }
    if (!allowActivate) {
      // Our own interrupted fill: clear it with Range deletion before refilling.
      const outcome = await clearComposerByRange(composer, { expectedText: existing }).catch(() => null);
      if (!outcome || !outcome.empty) {
        throw new Error('Owned partial draft could not be cleared in background; no send attempted');
      }
    }
  }
  // ProseMirror contenteditable elements are unreliable with Playwright's fill().
  // Focus, clear existing content, then insert text via keyboard.
  await focusComposer(composer, page, { allowActivate });
  await page.keyboard.press('ControlOrMeta+a');
  await page.keyboard.press('Backspace');
  await page.keyboard.insertText(text);
  // Wait until the composer holds the complete payload, not just a prefix:
  // a truncated send would still act on the Planner. Bounded like before.
  const deadline = Date.now() + Math.min(60000, 10000 + text.length * 2);
  let current;
  for (;;) {
    await page.waitForTimeout(250);
    current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => '');
    if (plannerTextMatches(current, text)) break;
    if (Date.now() >= deadline) break;
  }
  if (!plannerTextMatches(current, text)) {
    // Our own incomplete fill must not linger: clear it when attributable
    // (foreign drafts are left intact), then fail without sending so the
    // engine retries from a clean composer instead of wedging on a
    // draft-mismatch.
    await clearComposerIfOurs(composer, page, text).catch(() => {});
    throw new Error('Planner composer content incomplete after fill; no send attempted');
  }
  return transport(composer);
}

/** Conversation id from a Planner URL, without importing the DOM module. */
function plannerConversationId(value) {
  try {
    const parts = new URL(String(value || '')).pathname.split('/').filter(Boolean);
    const index = parts.lastIndexOf('c');
    return index >= 0 ? (parts[index + 1] || '') : '';
  } catch {
    return '';
  }
}

/** Normalize a Planner tab URL for exact-binding comparison. */
export function normalizePlannerTabUrl(value) {
  try {
    const parsed = new URL(String(value || ''));
    return `${parsed.origin.toLowerCase()}${parsed.pathname.replace(/\/+$/, '')}`;
  } catch {
    return '';
  }
}

/**
 * Read the DOM facts that decide whether a Planner tab is safe to extract:
 * hydrated page, no blocking error banner, and a usable conversation surface.
 * @param {any} page Playwright page
 */
export async function probePlannerTab(page) {
  const facts = await page.evaluate((config) => {
    const count = (selectors) => {
      const seen = new Set();
      for (const selector of selectors) {
        try { document.querySelectorAll(selector).forEach((node) => seen.add(node)); } catch { /* invalid */ }
      }
      return seen.size;
    };
    const banners = [];
    try {
      for (const element of document.querySelectorAll(
        '[role="alert"], [data-testid*="error"], .text-token-text-error')) {
        const text = (element.textContent || '').trim();
        if (text) banners.push(text);
      }
    } catch { /* page mid-navigation */ }
    return {
      visibilityState: document.visibilityState,
      readyState: document.readyState,
      errorBanner: banners.some((text) => /couldn.t open this chat|something went wrong/i.test(text)),
      composer: Boolean(document.querySelector(config.composerSelectors.join(', '))),
      userMessages: count(config.userSelectors),
      assistantMessages: count(config.assistantSelectors),
      // Kept separately for the before/after audit: current markers are the
      // ones that exist in the observed DOM; legacy ones are often zero now.
      currentMessages: document.querySelectorAll('[data-conversation-role]').length,
      legacyMessages: document.querySelectorAll(
        '[data-message-author-role], [data-testid^="conversation-turn"]').length,
      login: config.loginSelectors.some((selector) => {
        try { return Boolean(document.querySelector(selector)); } catch { return false; }
      }),
      // Banners only: conversation text may legitimately mention rate limits.
      rateLimited: banners.some(
        (text) => new RegExp(config.rateLimitPattern, 'i').test(text)),
      appShell: Boolean(document.querySelector('main, #__next, [role="main"]')),
    };
  }, PLANNER_DOM);
  const messages = Math.max(
    Number(facts.currentMessages || 0), Number(facts.legacyMessages || 0),
    Number(facts.userMessages || 0) + Number(facts.assistantMessages || 0));
  return { ...facts, messages, ...classifyPlannerTab({ ...facts, messages }) };
}

/**
 * Deterministically choose one Planner tab for a conversation.
 *
 * Conversation identity is checked first, then page health: a broken tab is
 * never eligible, even when its URL matches exactly. Among healthy tabs the
 * exact target URL wins, then visibility. Equally eligible tabs are reported
 * as ambiguous instead of picking an arbitrary one (a stale duplicate tab
 * silently kept the relay reading an already-consumed turn).
 *
 * @param {any[]} candidates Playwright pages already scoped to one conversation
 * @param {string} targetUrl The saved Planner binding URL
 * @returns {Promise<{page: any, reason: string|null, ambiguous: boolean, probed: object[]}>}
 */
export async function selectPlannerTab(candidates, targetUrl) {
  const targetConversationId = plannerConversationId(targetUrl);
  const exactUrl = normalizePlannerTabUrl(targetUrl);
  const rows = [];
  for (const page of candidates || []) {
    let url;
    try { url = page.url(); } catch { continue; }
    if (targetConversationId && plannerConversationId(url) !== targetConversationId) continue;
    let facts;
    try { facts = await probePlannerTab(page); } catch { facts = null; }
    rows.push({
      page, url,
      exact: Boolean(exactUrl) && normalizePlannerTabUrl(url) === exactUrl,
      visible: Boolean(facts && facts.visibilityState === 'visible'),
      healthy: Boolean(facts && facts.healthy),
      hydration: facts ? facts.hydration : 'unknown',
      blocking: facts ? facts.blocking : 'unknown',
      errorBanner: facts ? facts.errorBanner : null,
      composer: facts ? facts.composer : null,
      messages: facts ? facts.messages : null,
    });
  }
  const probed = rows.map(({ page: _page, ...rest }) => rest);
  const healthyRows = rows.filter((row) => row.healthy);
  if (!healthyRows.length) {
    // Distinguish genuinely broken pages from unrecognized DOM structures:
    // legacy selectors returning zero is never, on its own, "unhealthy".
    const reasons = [...new Set(rows.map(
      (row) => (row.blocking !== 'none' ? row.blocking : row.hydration)))].sort();
    let reason = 'No Planner tab for this conversation';
    if (rows.length) {
      reason = reasons.length === 1 && reasons[0] === 'unknown'
        ? 'Planner tab DOM structure not recognized (not necessarily unhealthy)'
        : `No healthy Planner tab for this conversation (${reasons.join(', ')})`;
    }
    return { page: null, ambiguous: false, reason, probed };
  }
  const exactRows = healthyRows.filter((row) => row.exact);
  const pool = exactRows.length ? exactRows : healthyRows;
  const visiblePool = pool.filter((row) => row.visible);
  const finalists = visiblePool.length ? visiblePool : pool;
  if (finalists.length > 1) {
    return { page: null, ambiguous: true,
      reason: `Ambiguous Planner tabs for this conversation (${finalists.length} equally eligible); close duplicates before extracting`,
      probed };
  }
  return { page: finalists[0].page, ambiguous: false, reason: null, probed };
}

/**
 * Plan the Start-only tab cleanup for one pair's conversation.
 *
 * Only tabs whose conversation id matches the saved Planner URL are closed;
 * every other tab (other slots, other projects, unrelated pages) is kept.
 * Draft/generation checks are intentionally not part of this decision
 * (owner decision): Start owns the fresh tab.
 *
 * @param {any[]} candidates Playwright pages
 * @param {string} targetUrl The saved Planner binding URL
 */
export function planPlannerTabCleanup(candidates, targetUrl) {
  const conversationId = plannerConversationId(targetUrl);
  const close = [];
  const keep = [];
  for (const page of candidates || []) {
    let url;
    try { url = page.url(); } catch { continue; }
    if (conversationId && plannerConversationId(url) === conversationId) close.push(url);
    else keep.push(url);
  }
  return { conversationId, close, keep, open: targetUrl };
}

/**
 * Map a plannerReadiness result to a close-tabs probe verdict. Unknown
 * unless identity, unique visible composer, draft state, and streaming
 * state are all explicitly available and valid; missing snapshot fields
 * never coerce to a safe verdict.
 */
export function plannerTabCloseProbe(readiness) {
  if (!readiness || typeof readiness !== 'object') return { unknown: true };
  if (readiness.reason === 'Planner conversation identity mismatch') {
    return { identityMismatch: true, unknown: false, streaming: false, hasDraft: false };
  }
  // Raw snapshot fields are required: plannerReadiness coerces
  // streaming/latest_message_is_assistant with Boolean(...) for normal
  // readiness, so the close probe must validate the uncoerced values.
  const valid = typeof readiness.streaming_raw === 'boolean'
    && typeof readiness.latest_message_is_assistant_raw === 'boolean'
    && typeof readiness.composer_has_draft === 'boolean'
    && readiness.composer_count === 1
    && readiness.composer_visible === true;
  if (!valid) return { unknown: true, streaming: false, hasDraft: false };
  return { unknown: false, streaming: readiness.streaming_raw, hasDraft: readiness.composer_has_draft };
}

/**
 * Close every browser tab showing one conversation (SVG close-tabs op).
 *
 * Enumeration is independent of selectPlannerTab, so ambiguous duplicate
 * tabs are handled. Every candidate is preflighted before the first close:
 * identity, composer draft, and streaming generation must all be known
 * safe, otherwise nothing is closed. Identity is rechecked immediately
 * before each close. Multiple closes are NOT atomic: a later failure is
 * reported with closed/failed/remaining counts from a final
 * re-enumeration, with no retry. A page whose URL identity cannot be
 * read is unknown: it refuses the whole action before the first close,
 * and final reporting never claims zero remaining while any page
 * identity is unverifiable. Non-matching tabs are never closed.
 *
 * @param {{listPages: Function, conversationId: string, probeTab: Function}} args
 *   listPages: async () => current Playwright pages
 *   probeTab: async (page, conversationId) =>
 *     {streaming, hasDraft, unknown, identityMismatch}
 */
export async function closeMatchingPlannerTabs({ listPages, conversationId, probeTab }) {
  // undefined = identity unverifiable (url() threw or returned a
  // non-string); any string/null result is a known identity.
  const readId = (page) => {
    try {
      const url = page.url();
      return typeof url === 'string' ? plannerConversationId(url) : undefined;
    } catch { return undefined; }
  };
  const scan = async () => {
    const matchingPages = [];
    let unidentified = 0;
    for (const page of await listPages()) {
      const id = readId(page);
      if (id === undefined) unidentified++;
      else if (conversationId && id === conversationId) matchingPages.push(page);
    }
    return { matchingPages, unidentified };
  };
  const first = await scan();
  if (first.unidentified > 0) {
    return { ok: false, refused: true, candidates: first.matchingPages.length, closed: 0, failed: 0, skipped: 0, remaining: first.matchingPages.length, unidentified: first.unidentified, refusals: ['identity_unknown'] };
  }
  const candidates = first.matchingPages;
  if (!candidates.length) {
    return { ok: true, refused: false, candidates: 0, closed: 0, failed: 0, skipped: 0, remaining: 0, unidentified: 0, refusals: [] };
  }
  const refusals = [];
  for (const page of candidates) {
    if (readId(page) !== conversationId) { refusals.push('identity_changed'); continue; }
    let verdict;
    try { verdict = await probeTab(page, conversationId); }
    catch { refusals.push('probe_unknown'); continue; }
    if (!verdict || verdict.identityMismatch) refusals.push('identity_mismatch');
    else if (verdict.unknown) refusals.push('state_unknown');
    else if (verdict.hasDraft) refusals.push('draft_present');
    else if (verdict.streaming) refusals.push('generation_active');
  }
  if (refusals.length) {
    return { ok: false, refused: true, candidates: candidates.length, closed: 0, failed: 0, skipped: 0, remaining: candidates.length, unidentified: 0, refusals };
  }
  let closed = 0, failed = 0, skipped = 0;
  for (const page of candidates) {
    if (readId(page) !== conversationId) { skipped++; continue; }
    try { await page.close(); closed++; }
    catch { failed++; }
  }
  const finalScan = await scan();
  const remaining = finalScan.matchingPages.length;
  return {
    ok: failed === 0 && remaining === 0 && finalScan.unidentified === 0, refused: false,
    candidates: candidates.length, closed, failed, skipped, remaining,
    unidentified: finalScan.unidentified, refusals: [],
  };
}

// Passive HTTP observation for the bound conversation during a navigation the
// caller already performs. Generates no request and never replays history: a
// 429 that happened before attach is invisible. Retry-After is attached when
// the browser exposes it.
export function observePassiveHttp(page, conversationId) {
  const rows = [];
  const record = (source, status, url) => {
    const row = { source, status, retry_after: null, url: String(url || '').slice(0, 300) };
    rows.push(row);
    return row;
  };
  try {
    page.on('response', (response) => {
      try {
        const target = response.url() || '';
        if (!target.includes(conversationId)) return;
        const row = record('response', response.status(), target);
        Promise.resolve(response.headers()).then((headers) => {
          if (headers && headers['retry-after']) row.retry_after = headers['retry-after'];
        }).catch(() => { /* headers unavailable: keep the observed status */ });
      } catch { /* page closing: nothing to observe */ }
    });
    page.on('console', (message) => {
      try {
        const location = (message.location && message.location().url) || '';
        const text = message.text() || '';
        if (location.includes(conversationId) && /\b429\b|too many requests/i.test(text)) {
          record('console', 429, location);
        }
      } catch { /* ignore console message shape changes */ }
    });
  } catch { /* page already gone: observation is best-effort */ }
  return rows;
}

// Canonical environment wins over the legacy alias; the default keeps the
// existing authenticated profile path (no migration in this milestone).
export function resolveChromeProfile(env = {}, home = '') {
  if (env.RELAYX_CHROME_PROFILE) return env.RELAYX_CHROME_PROFILE;
  if (env.BOT_CHROME_PROFILE) return env.BOT_CHROME_PROFILE;
  return `${home}/.terminalbot/chrome-profile`;
}

/**
 * Submit the (already verified) background composer by exactly ONE method.
 *
 * Methods are independent and never combined: `enter` presses Enter on the
 * focused composer; `dom-click` invokes the Send element's own click handler.
 * No fallback in either direction - the caller treats an ambiguous outcome as
 * an uncertain delivery and reconciles by receipt only.
 */
export async function submitInBackground({ page, send, method = 'enter' }) {
  if (method === 'dom-click') {
    await send.evaluate((el) => el.click());
    return { method: 'dom-click' };
  }
  if (method === 'enter') {
    await page.keyboard.press('Enter');
    return { method: 'enter' };
  }
  throw new Error(`Unsupported background submission method: ${method}`);
}

/**
 * Create a Planner tab without stealing operator focus when possible.
 *
 * Foreground (explicit operator Open Planner) uses a normal new tab and lets
 * the caller bring it to front. Automated paths create the target through CDP
 * with `background: true` and bind it to a unique marker URL, so discovery
 * proves the Playwright page belongs to the exact returned targetId - never
 * about:blank, page order, or a newly observed page count. On any failure only
 * that created target is closed and a recoverable error is thrown: automated
 * paths never fall back to stealing focus.
 *
 * The caller navigates and attaches passive observation AFTER this returns, so
 * observation always starts before navigation.
 */
export async function createPlannerTab({ browser, context, foreground = false, timeoutMs = 30000 }) {
  if (foreground) {
    const page = await context.newPage();
    return { page, foreground: true, targetId: null };
  }
  const marker = `about:blank#relayx-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  let targetId = null;
  const session = await browser.newBrowserCDPSession();
  try {
    const created = await session.send('Target.createTarget', { url: marker, background: true });
    targetId = created && created.targetId;
    if (!targetId) throw new Error('Background Planner tab creation returned no target identity');
    const targets = await session.send('Target.getTargets');
    const infos = (targets && targets.targetInfos) || [];
    const exact = infos.find((info) => info.targetId === targetId);
    if (!exact || exact.url !== marker) {
      throw new Error('Background Planner tab identity could not be verified');
    }
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const found = context.pages().find((item) => {
        try { return item.url() === marker; } catch { return false; }
      });
      if (found) {
        // Marker URL proves discovery; the page-scoped CDP session proves the
        // discovered page IS the target this operation created.
        const pageSession = await context.newCDPSession(found);
        try {
          const info = await pageSession.send('Target.getTargetInfo');
          const actualId = info && info.targetInfo && info.targetInfo.targetId;
          if (actualId !== targetId) {
            throw new Error(
              `Discovered Planner tab target ${actualId || 'unknown'} does not match created target ${targetId}`);
          }
        } finally {
          await pageSession.detach().catch(() => {});
        }
        return { page: found, foreground: false, targetId };
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    throw new Error('Background Planner tab was created but not discovered in this browser');
  } catch (error) {
    if (targetId) await session.send('Target.closeTarget', { targetId }).catch(() => {});
    throw error;
  } finally {
    await session.detach().catch(() => {});
  }
}
