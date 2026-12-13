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
        continue;
      }
    }
  }
  return expanded;
}

export async function resolvePlannerComposer(page, conversationId) {
  const selector = plannerComposerSelector(conversationId);
  const composer = page.locator(selector);
  const count = await composer.count();
  if (count !== 1) throw new Error(`Expected one composer for Planner conversation; found ${count}`);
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

/** Fill once and invoke an injected submit transport; useful for fake-path tests. */
export async function fillPlannerComposer({ page, conversationId, text, transport }) {
  if (typeof text !== 'string' || !text.length) throw new Error('Planner payload must be non-empty text');
  if (typeof transport !== 'function') throw new Error('Planner submit transport is required');
  const composer = await resolvePlannerComposer(page, conversationId);
  // ProseMirror contenteditable elements are unreliable with Playwright's fill().
  // Focus, clear existing content, then insert text via keyboard.
  await focusComposer(composer, page);
  await page.keyboard.press('ControlOrMeta+a');
  await page.keyboard.press('Backspace');
  await page.keyboard.insertText(text);
  // Large payloads need time for ProseMirror to parse and render the text.
  // Poll until the composer retains at least a prefix of the inserted text.
  const normalize = (v) => String(v || '').normalize('NFC').replace(/\u00a0/g, ' ').replace(/\r\n?/g, '\\n').replace(/\s+/g, ' ').trim();
  const prefix = normalize(text).slice(0, 80);
  // Large reports need proportionally longer for ProseMirror to parse and render.
  const deadline = Date.now() + Math.min(60000, 10000 + text.length * 2);
  while (Date.now() < deadline) {
    await page.waitForTimeout(250);
    const current = normalize(await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => ''));
    if (current.includes(prefix)) break;
  }
  return transport(composer);
}
