import { chromium } from 'playwright';
import os from 'node:os';
import path from 'node:path';
import { browserOwnershipMatches, conversationIdFromUrl, grabSnapshot } from './chatgpt_dom.js';
import { expandCollapsedPlannerUserMessages, fillPlannerComposer, focusComposer, findPlannerComposer, clickPlannerSendButton, normalizePlannerText, plannerComposerFormSelector, plannerComposerSelector, plannerTextMatches, verifyComposerBeforeSend, describeSendEvidence } from './chatgpt_composer.mjs';

const [operation, url, text] = process.argv.slice(2);
const out = (value, code = 0) => { console.log(JSON.stringify(value)); process.exitCode = code; };
let browser;
let submissionAttempted = false;

try {
  if (!['verify', 'verify-refresh', 'verify-reopen', 'readiness', 'submit', 'open', 'title'].includes(operation) || !url) {
    throw new Error('Expected verify|verify-refresh|verify-reopen|readiness|submit|open|title and a Planner conversation URL');
  }
  if (operation === 'submit' && (!text || !text.length)) throw new Error('Planner payload must be non-empty');
  const expectedId = conversationIdFromUrl(url);
  if (!expectedId) throw new Error('Planner URL must identify a conversation');
  const profile = path.resolve(process.env.BOT_CHROME_PROFILE || path.join(os.homedir(), '.terminalbot/chrome-profile'));
  // TerminalBot uses its own dedicated automation browser on CDP port 9223.
  const cdpPort = 9223;
  browser = await chromium.connectOverCDP(`http://127.0.0.1:${cdpPort}`, { noDefaults: true });
  const cdp = await browser.newBrowserCDPSession();
  const commandLine = await cdp.send('Browser.getBrowserCommandLine');
  if (!browserOwnershipMatches(commandLine.arguments, profile, cdpPort)) throw new Error('CDP browser ownership could not be verified');
  const context = browser.contexts()[0];
  const pageCandidates = context.pages().filter((item) => conversationIdFromUrl(item.url()) === expectedId);
  let page = pageCandidates[0] || null;
  if (pageCandidates.length > 1) {
    // Duplicate tabs for one conversation accumulate after verify/open
    // cycles; prefer a visible one over whichever stale tab came first.
    for (const candidate of pageCandidates) {
      try {
        if (await candidate.evaluate(() => document.visibilityState === 'visible')) { page = candidate; break; }
      } catch {}
    }
  }
  let openedTab = false;
  if (!page) {
    page = await context.newPage();
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    openedTab = true;
  }
  if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity mismatch');

  if (operation === 'verify' || operation === 'verify-refresh' || operation === 'verify-reopen') {
    if (operation === 'verify-refresh') {
      await page.reload({ waitUntil: 'domcontentloaded', timeout: 30000 });
      if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity changed during refresh');
    } else if (operation === 'verify-reopen') {
      await page.close();
      page = await context.newPage();
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
      if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity changed during reopen');
    }
    // ChatGPT truncates long user bubbles behind a presentation-only "Show
    // more" control. Expand those bubbles before extracting receipt evidence;
    // never accept a prefix as proof of full-payload delivery.
    await expandCollapsedPlannerUserMessages(page);
    const messages = await readUserMessages(page);
    out({ ok: true, conversation_id: expectedId, messages });
  } else if (operation === 'open') {
    // Operator shortcut: make sure the owned tab exists, is the front-most tab
    // of the dedicated automation browser, and points at the Planner URL.
    await page.bringToFront();
    out({ ok: true, conversation_id: expectedId, opened: openedTab, url: page.url() });
  } else if (operation === 'title') {
    // Read-only: report the bound conversation's tab title (the real
    // project name). A freshly opened tab may not have settled its title
    // yet, so allow one short retry for an empty title; generic titles are
    // returned as-is and left to the caller to reject.
    let title = await page.title().catch(() => '');
    if (!title) {
      try {
        await page.waitForFunction(() => document.title && document.title.length > 0,
          null, { polling: 500, timeout: 10000 });
      } catch {}
      title = await page.title().catch(() => '');
    }
    out({ ok: true, conversation_id: expectedId, opened: openedTab, title });
  } else if (operation === 'readiness') {
    out({ ok: true, conversation_id: expectedId,
      ...await plannerReadiness(page, expectedId, { allowDraft: Boolean(text), expectedText: text }) });
  } else {
    // Focus the target tab before doing anything else: refresh, composer
    // focus checks and send-button visibility all evaluate the front tab, so
    // an unfocused target would make healthy states look broken. The shared
    // transport lock (held by the caller) guarantees no other project is
    // mid-transaction while this runs.
    try {
      await page.bringToFront();
    } catch {
      throw new Error('Planner tab could not be brought to front; no send attempted');
    }
    if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation changed before refresh');
    // Refresh before feeding: the owner may have talked to Planner from
    // another device, invisible to this tab until reload. Reload first so
    // the readiness guard sees the newest state (including any owner turn
    // now generating) instead of feeding a stale page.
    await page.reload({ waitUntil: 'domcontentloaded', timeout: 30000 });
    if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity changed during refresh');
    await page.locator(plannerComposerSelector(expectedId)).first()
      .waitFor({ state: 'attached', timeout: 15000 }).catch(() => {});
    const readiness = await plannerReadiness(page, expectedId, { allowDraft: true, expectedText: text });
    if (!readiness.ready) {
      out({ ok: false, not_ready: true, submitted: false, submission_attempted: false,
        reason: readiness.reason, ...readiness }, 1);
    } else {
      const receipt = await fillPlannerComposer({ page, conversationId: expectedId, text, transport: async (composer) => {
      if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation changed before submit');
      const send = page.locator(plannerComposerFormSelector(expectedId))
        .locator('button[data-testid="send-button"], button[aria-label*="Send" i]').last();
      try {
        // Large reports can take longer to hydrate the exact form's send
        // control. Keep waiting before any click; do not fall back to Enter.
        await send.waitFor({ state: 'visible', timeout: 60000 });
      } catch {
        await clearComposerIfUnchanged(composer, text);
        return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
          reason: 'Planner send control is not ready; no send was attempted' };
      }
      const afterFill = await plannerReadiness(page, expectedId, { allowDraft: true, expectedText: text });
      if (!afterFill.ready || !await send.isEnabled()) {
        await clearComposerIfUnchanged(composer, text);
        return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
          reason: afterFill.reason || 'Planner became busy before send; no send was attempted' };
      }
      // Re-verify the complete composer content immediately before arming
      // the click: the fill → click window admits concurrent modification
      // (owner typing, render churn). Never send on mismatch.
      const verified = await verifyComposerBeforeSend(composer, page, text);
      if (!verified.ok) {
        return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
          reason: verified.reason };
      }
      // From this point on a click may have reached the page even if Playwright
      // reports an error, so the caller must treat the outcome as uncertain.
      submissionAttempted = true;
      try {
        await clickPlannerSendButton(send, composer, page, text);
      } catch (clickError) {
        // A failed click is the ambiguous case: distinguish a clean
        // pre-submission failure from an uncertain one with observed
        // evidence (target identity, composer state, button state, thread
        // snapshot). Never silently retry: the caller treats this as
        // uncertain, never as proof of non-delivery.
        let clickEvidence = null;
        try {
          const composerText = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
          const bubbles = await readUserMessages(page).catch(() => null);
          const described = describeSendEvidence({
            conversationId: expectedId,
            composerText, expectedText: text,
            buttonVisible: await send.isVisible().catch(() => null),
            buttonEnabled: await send.isEnabled().catch(() => null),
            userMessages: bubbles, error: clickError,
          });
          clickEvidence = described.evidence;
          const failure = new Error(described.summary);
          failure.cause = clickError;
          failure.evidence = described.evidence;
          throw failure;
        } catch (evidenceError) {
          throw (evidenceError && evidenceError.cause === clickError) ? evidenceError : clickError;
        }
      }
      return { ok: true, submitted: true, submission_attempted: true, conversation_id: expectedId };
      }});
      if (receipt.not_ready) out(receipt, 1);
      else out(receipt);
    }
  }
} catch (error) {
  out({ ok: false, submitted: submissionAttempted, submission_attempted: submissionAttempted,
    reason: String(error?.message || error),
    // Forward observed send evidence when the click path supplied it, so a
    // timeout is never mistaken downstream for a clean pre-submit failure.
    ...(error && typeof error === 'object' && error.evidence ? { evidence: error.evidence } : {}) }, 1);
} finally {
  await browser?.close().catch(() => {});
}

async function plannerReadiness(page, conversationId, { allowDraft = false, expectedText = '' } = {}) {
  if (conversationIdFromUrl(page.url()) !== conversationId) {
    return { ready: false, busy: false, reason: 'Planner conversation identity mismatch' };
  }
  const snapshot = await page.evaluate(grabSnapshot);
  const composer = await findPlannerComposer(page, conversationId);
  const count = composer ? await composer.count() : 0;
  let visible = false, editable = false, composerText = '';
  if (count === 1) {
    visible = await composer.isVisible();
    editable = visible && await composer.isEditable();
    if (visible) composerText = await composer.evaluate((el) => el.innerText || el.textContent || '');
  }
  const hasDraft = Boolean(normalizePlannerText(composerText));
  const composerMatchesExpected = allowDraft && plannerTextMatches(composerText, expectedText);
  const draftMatches = !hasDraft || composerMatchesExpected;
  const busy = Boolean(snapshot.streaming || !snapshot.latest_message_is_assistant);
  const ready = !busy && count === 1 && visible && editable && draftMatches;
  let reason = '';
  if (snapshot.streaming) reason = 'Planner is generating a response';
  else if (!snapshot.latest_message_is_assistant) reason = 'Planner has a user query awaiting a response';
  else if (count !== 1 || !visible || !editable) reason = 'Planner composer is not visible and editable';
  else if (!draftMatches) reason = 'Planner composer contains a different unsent draft';
  return { ready, busy, streaming: Boolean(snapshot.streaming), latest_message_is_assistant: Boolean(snapshot.latest_message_is_assistant),
    composer_count: count, composer_visible: visible, composer_editable: editable,
    composer_has_draft: hasDraft, composer_matches_expected: composerMatchesExpected, reason };
}

async function clearComposerIfUnchanged(composer, text) {
  const current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
  if (current !== null && plannerTextMatches(current, text)) {
    await focusComposer(composer, composer.page()).catch(() => {});
    await composer.page().keyboard.press('ControlOrMeta+a').catch(() => {});
    await composer.page().keyboard.press('Backspace').catch(() => {});
  }
}

async function readUserMessages(page) {
  return page.locator('[data-user-message-bubble], [data-message-author-role="user"]').evaluateAll((nodes) => nodes.map((node) => {
    const textNode = node.cloneNode(true);
    textNode.querySelectorAll('button,[role="toolbar"],svg,[hidden],[aria-hidden="true"]').forEach((item) => item.remove());
    return {
      id: node.closest('[data-chatgpt-search-message-ids]')?.getAttribute('data-chatgpt-search-message-ids')?.split(/\s+/)[0]
        || node.getAttribute('data-dil-message-id') || node.getAttribute('data-message-id') || node.getAttribute('data-user-message-id')
        || node.querySelector('[data-dil-message-id],[data-message-id],[data-user-message-id]')?.getAttribute('data-dil-message-id')
        || node.querySelector('[data-dil-message-id],[data-message-id],[data-user-message-id]')?.getAttribute('data-message-id')
        || node.querySelector('[data-dil-message-id],[data-message-id],[data-user-message-id]')?.getAttribute('data-user-message-id') || null,
      text: (textNode.innerText || textNode.textContent || '').replace(/\u00a0/g, ' ').trim(),
    };
  }));
}
