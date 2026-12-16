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

/** Expand presentation-only truncation in Planner user-message bubbles. */
export async function expandCollapsedPlannerUserMessages(page) {
  const bubbles = page.locator('[data-user-message-bubble], [data-message-author-role="user"]');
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
  const exact = page.locator(plannerComposerSelector(conversationId));
  if (await exact.count() === 1) return exact;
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
  const scoped = page.locator(plannerComposerFormSelector(conversationId))
    .locator('button[data-testid="send-button"], button[aria-label*="Send" i]').last();
  if (await scoped.count().catch(() => 0)) return scoped;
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
export async function focusComposer(composer, page) {
  await composer.evaluate((el) => el.focus()).catch(() => {});
  if (await composerIsFocused(composer)) return;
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

/** Clear the composer only when its content is attributable to our own
 * fill (complete or an interrupted prefix). Returns true when the composer
 * is empty afterwards without touching foreign content; false when foreign
 * content was left intact or the DOM could not be read. */
export async function clearComposerIfOurs(composer, page, text) {
  const current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
  if (current === null) return false;
  const ownership = composerOwnership(current, text);
  if (ownership === 'empty') return true;
  if (ownership === 'foreign') return false;
  await focusComposer(composer, page);
  await page.keyboard.press('ControlOrMeta+a').catch(() => {});
  await page.keyboard.press('Backspace').catch(() => {});
  return true;
}

/** Re-verify complete composer content immediately before arming Send.
 * Guards the fill → click window against concurrent modification (owner
 * typing, render churn). Never sends on mismatch; clears only our own
 * content and leaves foreign drafts untouched. */
export async function verifyComposerBeforeSend(composer, page, text) {
  const current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
  if (current !== null && plannerTextMatches(current, text)) return { ok: true };
  const cleared = current === null ? false : await clearComposerIfOurs(composer, page, text).catch(() => false);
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
export async function fillPlannerComposer({ page, conversationId, text, transport }) {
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
  }
  // ProseMirror contenteditable elements are unreliable with Playwright's fill().
  // Focus, clear existing content, then insert text via keyboard.
  await focusComposer(composer, page);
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
