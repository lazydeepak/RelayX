import { chromium } from 'playwright';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { browserOwnershipMatches, conversationIdFromUrl, grabSnapshot } from './chatgpt_dom.js';
import { expandCollapsedPlannerUserMessages, fillPlannerComposer, focusComposer, findPlannerComposer, findPlannerSendButton, clickPlannerSendButton, clearComposerIfOurs, waitForPlannerSendReady, normalizePlannerText, plannerComposerSelector, plannerTextMatches, verifyComposerBeforeSend, describeSendEvidence, selectPlannerTab, observePassiveHttp, createPlannerTab, submitInBackground, resolveChromeProfile, clearComposerByRange, beginUserMessageObservation, readUserMessageObservation, PLANNER_DOM, collectPlannerUserFacts, userMessageRows, closeMatchingPlannerTabs, plannerTabCloseProbe } from './chatgpt_composer.mjs';

const [operation, url, text] = process.argv.slice(2);
const foreground = process.argv.includes('--foreground');
const background = process.argv.includes('--background');
const backgroundMethodIndex = process.argv.indexOf('--background-method');
const backgroundMethod = backgroundMethodIndex >= 0 ? process.argv[backgroundMethodIndex + 1] : 'dom-click';
const out = (value, code = 0) => { console.log(JSON.stringify(value)); process.exitCode = code; };
let browser;
let submissionAttempted = false;

try {
  if (!['verify', 'verify-refresh', 'verify-reopen', 'readiness', 'submit', 'open', 'title', 'draft', 'clear-draft', 'create', 'rename', 'titles', 'close-tabs'].includes(operation) || !url) {
    throw new Error('Expected verify|verify-refresh|verify-reopen|readiness|submit|open|title|draft|clear-draft|create|rename|titles|close-tabs and a Planner URL');
  }
  if (operation === 'submit' && (!text || !text.length)) throw new Error('Planner payload must be non-empty');
  const expectedId = conversationIdFromUrl(url);
  // Create is project-aware session generation: url is the GPT base derived
  // from a bound conversation, so no conversation id exists yet.
  if (!expectedId && operation !== 'create' && operation !== 'titles') throw new Error('Planner URL must identify a conversation');
  const profile = path.resolve(resolveChromeProfile(process.env, os.homedir()));
  // RelayX uses its own dedicated automation browser on CDP port 9223.
  const cdpPort = 9223;
  browser = await chromium.connectOverCDP(`http://127.0.0.1:${cdpPort}`, { noDefaults: true });
  const cdp = await browser.newBrowserCDPSession();
  const commandLine = await cdp.send('Browser.getBrowserCommandLine');
  if (!browserOwnershipMatches(commandLine.arguments, profile, cdpPort)) throw new Error('CDP browser ownership could not be verified');
  const context = browser.contexts()[0];
  let page = null;
  let openedTab = false;
  let passiveHttp = [];
  if (operation === 'close-tabs') {
    // Close every tab for this conversation without tab selection: the
    // helper enumerates context pages itself, preflights each candidate
    // (identity, draft, streaming), then closes each matching tab once.
    const probeTab = async (candidate, conversationId) => {
      try {
        const readiness = await plannerReadiness(candidate, conversationId, { allowDraft: false });
        // Unknown unless identity, unique visible composer, draft state,
        // and streaming state are all explicitly available and valid;
        // missing snapshot fields never coerce to a safe verdict.
        return plannerTabCloseProbe(readiness);
      } catch { return { unknown: true }; }
    };
    const result = await closeMatchingPlannerTabs({
      listPages: async () => context.pages(), conversationId: expectedId, probeTab,
    });
    out({ ok: result.ok, conversation_id: expectedId, ...result }, result.ok ? 0 : 1);
  } else {
  const pageCandidates = (operation === 'create' || operation === 'titles') ? []
    : context.pages().filter((item) => conversationIdFromUrl(item.url()) === expectedId);
  const selection = (operation === 'create' || operation === 'titles') ? { page: null, probed: [] }
    : await selectPlannerTab(pageCandidates, url);
  page = selection.page;
  if (!page && pageCandidates.length) {
    // Never fall back to an arbitrary duplicate: a broken exact-URL tab or
    // two equally eligible tabs must be reported, not silently read.
    const selectionError = new Error(selection.reason);
    selectionError.evidence = { tab_selection: selection.probed, ambiguous: selection.ambiguous };
    throw selectionError;
  }
  if (!page) {
    const created = await createPlannerTab({ browser, context, foreground });
    page = created.page;
    // Observation starts before the navigation this open performs.
    passiveHttp = observePassiveHttp(page, expectedId);
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    openedTab = true;
  }
  if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity mismatch');
  }

  if (operation === 'close-tabs') {
    // Reported above; no tab was selected or created for this operation.
  } else if (operation === 'create') {
    // Session generation: the tab above opened the GPT base page. The
    // optional text is the first message; ChatGPT assigns the conversation
    // id only once it is sent, so without text this reports
    // materialized:false instead of inventing an identity.
    let conversationId = conversationIdFromUrl(page.url());
    if (text) {
      // The GPT landing page hydrates its composer after domcontentloaded;
      // wait for a textbox to exist before resolving it by fallback rules.
      await page.locator('[contenteditable="true"][role="textbox"], #prompt-textarea').first()
        .waitFor({ state: 'visible', timeout: 30000 });
      await fillPlannerComposer({ page, conversationId: '', text, transport: async (composer) => {
        const send = await findPlannerSendButton(page, '');
        const ready = await waitForPlannerSendReady(send);
        if (!ready.visible || !ready.enabled) {
          throw new Error('Planner send control not ready in created session; no send attempted');
        }
        await clickPlannerSendButton(send, composer, page, text);
        return true;
      } });
      // The first id ChatGPT assigns is a provisional local-chatgpt id; the
      // server uuid replaces it once the thread syncs. Only the stable
      // uuid URL is safe to bind/rename later, so wait for that shape.
      const serverId = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
      const deadline = Date.now() + 90000;
      while (!(conversationId && serverId.test(conversationId)) && Date.now() < deadline) {
        await page.waitForTimeout(500);
        conversationId = conversationIdFromUrl(page.url());
      }
      if (!conversationId || !serverId.test(conversationId)) {
        throw new Error('Created conversation did not materialize a stable server conversation id after the first message');
      }
      // A background-created tab stays unhydrated (no sidebar/composer
      // probes) until activated; hydrate it now so later rename/title
      // operations on this conversation can select it healthily.
      await page.bringToFront().catch(() => {});
      await page.waitForTimeout(2000);
    }
    out({ ok: true, materialized: Boolean(conversationId), conversation_id: conversationId,
      url: page.url(), opened: openedTab });
  } else if (operation === 'titles') {
    // Read-only sidebar enumeration inside one GPT, for numbering scans.
    // Best effort by design: whatever conversation links the sidebar has
    // rendered (deduped by id) is returned; callers fall back to stored
    // titles when this fails or returns nothing.
    await page.locator('a[href*="/c/"]').first()
      .waitFor({ state: 'attached', timeout: 15000 }).catch(() => {});
    const rows = await page.evaluate(() => {
      const seen = new Map();
      for (const anchor of document.querySelectorAll('a[href*="/c/"]')) {
        const href = anchor.getAttribute('href') || '';
        const match = href.match(/\/c\/([^/?#]+)/);
        if (!match || seen.has(match[1])) continue;
        seen.set(match[1], {
          conversation_id: match[1],
          url: new URL(href, location.origin).href,
          title: (anchor.innerText || anchor.textContent || '').trim().replace(/\s+/g, ' '),
        });
      }
      return [...seen.values()];
    });
    out({ ok: true, titles: rows });
  } else if (operation === 'verify' || operation === 'verify-refresh' || operation === 'verify-reopen') {
    if (operation === 'verify-refresh') {
      passiveHttp = observePassiveHttp(page, expectedId);
      await page.reload({ waitUntil: 'domcontentloaded', timeout: 30000 });
      if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity changed during refresh');
    } else if (operation === 'verify-reopen') {
      await page.close();
      const created = await createPlannerTab({ browser, context, foreground: false });
      page = created.page;
      passiveHttp = observePassiveHttp(page, expectedId);
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
      if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity changed during reopen');
    }
    // ChatGPT truncates long user bubbles behind a presentation-only "Show
    // more" control. Expand those bubbles before extracting receipt evidence;
    // never accept a prefix as proof of full-payload delivery.
    await expandCollapsedPlannerUserMessages(page);
    const messages = await readUserMessages(page);
    // Let passively collected response-header lookups settle (no request).
    if (passiveHttp.length) await page.waitForTimeout(300);
    out({ ok: true, conversation_id: expectedId, messages, passive_http: passiveHttp });
  } else if (operation === 'open') {
    // Operator shortcut: explicit Open Planner is the only path that takes
    // foreground focus; automated callers keep the tab in the background.
    if (foreground) await page.bringToFront();
    if (passiveHttp.length) await page.waitForTimeout(300);
    out({ ok: true, conversation_id: expectedId, opened: openedTab, url: page.url(), passive_http: passiveHttp });
  } else if (operation === 'rename') {
    // Rename via the sidebar Chat actions menu for this exact conversation,
    // then verify the resulting tab title exactly. Any mismatch fails
    // closed and cancels the rename input.
    const target = (text || '').trim();
    if (!target) throw new Error('Rename target title is required');
    await page.bringToFront().catch(() => {});
    await page.locator(`a[href*="/c/${expectedId}"]`).first()
      .waitFor({ state: 'attached', timeout: 15000 }).catch(() => {});
    const opened = await page.evaluate((convId) => {
      const link = document.querySelector(`a[href*="/c/${convId}"]`);
      if (!link) return false;
      let scope = link.parentElement;
      while (scope && !scope.querySelector('button[aria-label="Chat actions"]')) scope = scope.parentElement;
      if (!scope) return false;
      scope.querySelector('button[aria-label="Chat actions"]').click();
      return true;
    }, expectedId);
    if (!opened) throw new Error('Chat actions control not found for this conversation');
    await page.waitForTimeout(800);
    const renameClicked = await page.evaluate(() => {
      const items = [...document.querySelectorAll('[role="menu"] button, [role="menuitem"], [data-radix-popper-content-wrapper] button')];
      const item = items.find((el) => /^Rename(\s|$)/.test((el.innerText || '').trim()));
      if (!item) return false;
      item.click();
      return true;
    });
    if (!renameClicked) throw new Error('Rename menu item not found for this conversation');
    const input = page.locator('input[aria-label="Chat title"]');
    await input.waitFor({ state: 'visible', timeout: 10000 });
    const previousTitle = await input.inputValue().catch(() => '');
    await input.click();
    await page.keyboard.press('ControlOrMeta+a');
    await page.keyboard.insertText(target);
    await page.keyboard.press('Enter');
    const normalizeTitle = (value) => String(value || '').replace(/\s+/g, ' ').trim()
      .replace(/\s*-\s*ChatGPT$/i, '').trim();
    let actual = '';
    const deadline = Date.now() + 15000;
    for (;;) {
      actual = normalizeTitle(await page.title().catch(() => ''));
      if (actual === target || Date.now() >= deadline) break;
      await page.waitForTimeout(500);
    }
    const renamed = actual === target;
    if (!renamed) await page.keyboard.press('Escape').catch(() => {});
    out({ ok: renamed, renamed, conversation_id: expectedId, title: actual,
      previous_title: previousTitle }, renamed ? 0 : 1);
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
      } catch { /* title may stay empty; re-read below and return as-is */ }
      title = await page.title().catch(() => '');
    }
    out({ ok: true, conversation_id: expectedId, opened: openedTab, title });
  } else if (operation === 'draft') {
    // Read-only composer draft snapshot for attributed stale-draft checks.
    const composer = await findPlannerComposer(page, expectedId);
    let draftText = null;
    if (composer && await composer.count() === 1) {
      draftText = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
    }
    out({ ok: true, conversation_id: expectedId, text: draftText });
  } else if (operation === 'clear-draft') {
    // Clear only when the draft's normalized hash matches the caller's
    // expected hash (attributed RelayX-owned stale draft); any
    // mismatch preserves the draft untouched.
    const composer = await findPlannerComposer(page, expectedId);
    if (!composer || await composer.count() !== 1) {
      out({ ok: false, cleared: false, conversation_id: expectedId, reason: 'Planner composer not found uniquely; preserved' }, 1);
    } else {
      const current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
      const actualSha = current === null ? null
        : createHash('sha256').update(normalizePlannerText(current), 'utf8').digest('hex');
      if (actualSha === null || actualSha !== text) {
        out({ ok: false, cleared: false, conversation_id: expectedId, reason: 'Draft hash mismatch; preserved' }, 1);
      } else if (background) {
        // Keyboard shortcuts are not delivered to hidden tabs: use the
        // editor-compatible Range deletion, then verify the composer stays
        // empty and the Send control reflects that state.
        const outcome = await clearComposerByRange(composer, { expectedSha: text, conversationId: expectedId });
        await page.waitForTimeout(200);
        const after = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
        const cleared = Boolean(outcome && outcome.empty && after !== null && !normalizePlannerText(after));
        const send = await findPlannerSendButton(page, expectedId).catch(() => null);
        const sendEnabled = send ? await send.isEnabled().catch(() => null) : null;
        out({ ok: cleared, cleared, conversation_id: expectedId, send_enabled: sendEnabled,
          ...(cleared ? {} : { reason: (outcome && outcome.reason) || 'Range deletion did not empty the composer' }) });
      } else {
        await page.bringToFront().catch(() => {});
        await focusComposer(composer, page).catch(() => {});
        await page.keyboard.press('ControlOrMeta+a').catch(() => {});
        await page.keyboard.press('Backspace').catch(() => {});
        const after = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
        const cleared = after !== null && !normalizePlannerText(after);
        out({ ok: cleared, cleared, conversation_id: expectedId });
      }
    }
  } else if (operation === 'readiness') {
    out({ ok: true, conversation_id: expectedId,
      ...await plannerReadiness(page, expectedId, { allowDraft: Boolean(text), expectedText: text }) });
  } else {
    // Foreground path (default until background submission is live-verified):
    // focus the target tab first. Background mode never activates the tab;
    // it relies on in-page composer focus with activeElement verification.
    if (!background) {
      try {
        await page.bringToFront();
      } catch {
        throw new Error('Planner tab could not be brought to front; no send attempted');
      }
    }
    if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity changed before submit');
    await page.locator(plannerComposerSelector(expectedId)).first()
      .waitFor({ state: 'attached', timeout: 15000 }).catch(() => {});
    const readiness = await plannerReadiness(page, expectedId, { allowDraft: true, expectedText: text });
    if (!readiness.ready && !readinessIdleUnanswered(readiness)) {
      out({ ok: false, not_ready: true, submitted: false, submission_attempted: false,
        reason: readiness.reason, ...readiness }, 1);
    } else {
      const receipt = await fillPlannerComposer({ page, conversationId: expectedId, text, allowActivate: !background, transport: async (composer) => {
      if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation changed before submit');
      // Form-scoped when the composer form carries its attribute; the
      // 2026-12 DOM dropped it, so fall back to the page-level Send
      // control (this page's conversation identity is already verified).
      const send = await findPlannerSendButton(page, expectedId);
      // Wait for the button to become actionable (visible AND enabled)
      // within one bounded window before deciding to defer: visibility
      // alone is insufficient, and a momentarily disabled Send must not
      // cause a correct payload to be cleared and repasted.
      const sendReady = await waitForPlannerSendReady(send);
      if (!sendReady.visible || !sendReady.enabled) {
        await clearComposerIfOurs(composer, page, text, { allowActivate: !background }).catch(() => {});
        return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
          reason: sendReady.visible
            ? 'Planner send button still disabled after complete fill; submission deferred'
            : 'Planner send control not visible after complete fill; submission deferred' };
      }
      const afterFill = await plannerReadiness(page, expectedId, { allowDraft: true, expectedText: text });
      if (!afterFill.ready && !readinessIdleUnanswered(afterFill)) {
        await clearComposerIfOurs(composer, page, text, { allowActivate: !background }).catch(() => {});
        return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
          reason: afterFill.reason || 'Planner became busy before send; no send was attempted' };
      }
      // Re-verify the complete composer content immediately before arming
      // the click: the fill → click window admits concurrent modification
      // (owner typing, render churn). Never send on mismatch.
      const verified = await verifyComposerBeforeSend(composer, page, text, { allowActivate: !background });
      if (!verified.ok) {
        return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
          reason: verified.reason };
      }
      if (background) {
        // Background policy: exactly ONE submission attempt by the selected
        // method. No second method is ever attempted, even with apparent
        // absence evidence; a missing receipt enters the existing
        // verification/reconciliation (uncertain-delivery) path.
        if (!['enter', 'dom-click'].includes(backgroundMethod)) {
          return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
            reason: `Unsupported background submission method: ${backgroundMethod}` };
        }
        const focused = await composer.evaluate((el) => document.activeElement === el).catch(() => false);
        if (backgroundMethod === 'enter' && !focused) {
          return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
            reason: 'Planner composer is not focused; no send attempted' };
        }
        // Final revalidation immediately before the one attempt: identity and
        // an actionable Send control must still hold after fill/verify.
        if (conversationIdFromUrl(page.url()) !== expectedId) {
          return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
            reason: 'Planner conversation identity changed immediately before submission; no send attempted' };
        }
        if (!await send.isEnabled().catch(() => false)) {
          return { ok: false, not_ready: true, submitted: false, submission_attempted: false,
            reason: 'Planner send control disabled immediately before submission; no send attempted' };
        }
        // Observer attached BEFORE the single dispatch, on this same page
        // and CLI invocation. Best-effort: an attach failure never blocks
        // the authorized submission, and it is reported as observer_error.
        const expectedWatermark = String(text || '').split('\n')[0].trim();
        const attachment = await beginUserMessageObservation(page, expectedWatermark).catch(
          (error) => ({ attached: false, reason: String((error && error.message) || error) }));
        submissionAttempted = true;
        const outcome = await submitInBackground({ page, send, method: backgroundMethod });
        const immediate = attachment && attachment.attached
          ? await readUserMessageObservation(page, 3000)
          : { available: false, reason: (attachment && attachment.reason) || 'observer not attached', rows: [] };
        return { ok: true, submitted: true, submission_attempted: true,
          filled_verified: true, method: outcome.method, conversation_id: expectedId,
          immediate_observation: { ...immediate,
            baseline_size: (attachment && attachment.baseline_size) || 0 } };
      }
      // From this point on a click may have reached the page even if Playwright
      // reports an error, so the caller must treat the outcome as uncertain.
      submissionAttempted = true;
      try {
        await clickPlannerSendButton(send, composer, page, text, {
          // Absence proof for any fallback rung: exact identity, complete
          // payload still in composer, button actionable, and no user
          // bubble carrying this payload (a prior click that landed).
          recheck: async () => {
            if (conversationIdFromUrl(page.url()) !== expectedId) return { ok: false, reason: 'identity' };
            // Bounded observation window: an accepted submission may lag
            // bubble render / composer clear by moments, so a single
            // instant's bubble absence does not prove non-dispatch.
            // Only a full window with the payload intact in the composer
            // and no matching user bubble establishes absence; anything
            // else keeps the caller's uncertain-delivery handling.
            const deadline = Date.now() + 5000;
            for (;;) {
              const current = await composer.evaluate((el) => el.innerText || el.textContent || '').catch(() => null);
              if (current === null || !plannerTextMatches(current, text)) return { ok: false, reason: 'incomplete' };
              const bubbles = await readUserMessages(page).catch(() => null);
              if (bubbles && bubbles.some((b) => plannerTextMatches(b.text || '', text))) {
                return { ok: false, reason: 'already-submitted' };
              }
              if (Date.now() >= deadline) break;
              await page.waitForTimeout(500);
            }
            if (conversationIdFromUrl(page.url()) !== expectedId) return { ok: false, reason: 'identity' };
            if (!await send.isVisible().catch(() => false)
                || !await send.isEnabled().catch(() => false)) return { ok: false, reason: 'not-actionable' };
            return { ok: true };
          },
        });
      } catch (clickError) {
        // A failed click is the ambiguous case: distinguish a clean
        // pre-submission failure from an uncertain one with observed
        // evidence (target identity, composer state, button state, thread
        // snapshot). Never silently retry: the caller treats this as
        // uncertain, never as proof of non-delivery.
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
          const failure = new Error(described.summary);
          failure.cause = clickError;
          failure.evidence = described.evidence;
          throw failure;
        } catch (evidenceError) {
          throw (evidenceError && evidenceError.cause === clickError) ? evidenceError : clickError;
        }
      }
      return { ok: true, submitted: true, submission_attempted: true, filled_verified: true, conversation_id: expectedId };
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

function readinessIdleUnanswered(readiness) {
  // Planner idle with an unanswered user query: not streaming, single
  // visible editable composer, no foreign draft, not max-length. No
  // generation is running to finish, so submitting is safe; baseline
  // and receipt verification in the caller still guard delivery.
  return Boolean(readiness && !readiness.ready && readiness.busy
    && readiness.streaming === false
    && readiness.composer_visible && readiness.composer_editable
    && readiness.composer_count === 1
    && (!readiness.composer_has_draft || readiness.composer_matches_expected)
    && !readiness.max_length);
}

async function plannerReadiness(page, conversationId, { allowDraft = false, expectedText = '' } = {}) {  if (conversationIdFromUrl(page.url()) !== conversationId) {
    return { ready: false, busy: false, reason: 'Planner conversation identity mismatch' };
  }
  const snapshot = await page.evaluate(grabSnapshot);
  // Per-conversation maximum length: ChatGPT keeps the composer visible but
  // refuses new messages, so this must never read as merely "not ready".
  const maxLength = await page.evaluate(
    () => /reached the maximum length/i.test(document.body.innerText || '')).catch(() => false);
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
  const ready = !busy && !maxLength && count === 1 && visible && editable && draftMatches;
  let reason = '';
  if (maxLength) reason = 'Planner conversation reached its maximum length; rotate the Planner binding';
  else if (snapshot.streaming) reason = 'Planner is generating a response';
  else if (!snapshot.latest_message_is_assistant) reason = 'Planner has a user query awaiting a response';
  else if (count !== 1 || !visible || !editable) reason = 'Planner composer is not visible and editable';
  else if (!draftMatches) reason = 'Planner composer contains a different unsent draft';
  return { ready, busy, max_length: Boolean(maxLength),
    streaming: Boolean(snapshot.streaming), latest_message_is_assistant: Boolean(snapshot.latest_message_is_assistant),
    streaming_raw: snapshot?.streaming, latest_message_is_assistant_raw: snapshot?.latest_message_is_assistant,
    composer_count: count, composer_visible: visible, composer_editable: editable,
    composer_has_draft: hasDraft, composer_matches_expected: composerMatchesExpected, reason };
}

async function readUserMessages(page) {
  // Same collector and identity priority as the immediate observer: one
  // message is one row even when legacy and current DOM wrappers nest.
  return userMessageRows(await page.evaluate(collectPlannerUserFacts, PLANNER_DOM));
}
