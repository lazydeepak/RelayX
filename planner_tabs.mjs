#!/usr/bin/env node
/**
 * Planner tab lifecycle for one pair's conversation.
 *
 * state: read-only report of the deterministic selection (identity, health,
 *        exact saved URL, visibility) without touching any tab.
 * reset: Start-only cleanup. Close every tab whose conversation id matches
 *        THIS pair's saved Planner URL, then open one fresh tab from that URL
 *        and wait (bounded) for identity + readiness. Tabs of other
 *        conversations, slots, or projects are never touched. Draft and
 *        generation checks are intentionally skipped (owner decision).
 */
import { chromium } from 'playwright';
import os from 'node:os';
import path from 'node:path';
import { browserOwnershipMatches, conversationIdFromUrl } from './chatgpt_dom.js';
import { createPlannerTab, observePassiveHttp, planPlannerTabCleanup, probePlannerTab, resolveChromeProfile, selectPlannerTab } from './chatgpt_composer.mjs';

const [operation, url] = process.argv.slice(2);
const out = (value, code = 0) => { console.log(JSON.stringify(value)); process.exitCode = code; };
let browser;

async function connect() {
  const profile = path.resolve(resolveChromeProfile(process.env, os.homedir()));
  browser = await chromium.connectOverCDP('http://127.0.0.1:9223', { noDefaults: true });
  const cdp = await browser.newBrowserCDPSession();
  const commandLine = await cdp.send('Browser.getBrowserCommandLine');
  if (!browserOwnershipMatches(commandLine.arguments, profile, 9223)) {
    throw new Error('CDP browser ownership could not be verified');
  }
  return browser.contexts()[0];
}

async function waitForOpenedTab(page, expectedId, timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    let facts = null;
    try { facts = await probePlannerTab(page); } catch { facts = null; }
    const identityOk = conversationIdFromUrl(page.url()) === expectedId;
    // probePlannerTab classifies current and legacy DOMs; legacy selectors
    // returning zero is never on its own a reason to call the tab broken.
    const ready = Boolean(identityOk && facts && facts.healthy);
    if (ready || Date.now() >= deadline) return { ready, identityOk };
    await page.waitForTimeout(1000);
  }
}

try {
  if (!['state', 'reset'].includes(operation) || !url) {
    throw new Error('Expected state|reset and a Planner conversation URL');
  }
  const expectedId = conversationIdFromUrl(url);
  if (!expectedId) throw new Error('Planner URL must identify a conversation');
  const context = await connect();
  const candidates = context.pages().filter((item) => conversationIdFromUrl(item.url()) === expectedId);
  if (operation === 'state') {
    const selection = await selectPlannerTab(candidates, url);
    out({ ok: true, conversation_id: expectedId, usable: Boolean(selection.page),
      selected_url: selection.page ? selection.page.url() : null,
      ambiguous: selection.ambiguous, reason: selection.reason, tabs: selection.probed });
  } else {
    const plan = planPlannerTabCleanup(candidates, url);
    const closed = [];
    for (const page of candidates) {
      const target = page.url();
      try { await page.close(); closed.push(target); } catch { /* already gone */ }
    }
    const created = await createPlannerTab({ browser, context, foreground: false });
    const page = created.page;
    // Observation starts before the fresh-tab navigation.
    const passiveHttp = observePassiveHttp(page, expectedId);
    try {
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 45000 });
    } catch (error) {
      // Do not leave a half-opened blank tab behind: the next Start must not
      // accumulate one per failed navigation.
      await page.close().catch(() => {});
      throw error;
    }
    const settled = await waitForOpenedTab(page, expectedId);
    if (passiveHttp.length) await page.waitForTimeout(300);
    out({ ok: true, conversation_id: expectedId, closed, opened: page.url(),
      ready: settled.ready, identity_ok: settled.identityOk,
      reason: settled.ready ? null : 'Opened Planner tab is not verified ready yet; extraction will report it',
      kept: plan.keep, passive_http: passiveHttp });
  }
} catch (error) {
  out({ ok: false, reason: String(error?.message || error) }, 1);
} finally {
  await browser?.close().catch(() => {});
}
