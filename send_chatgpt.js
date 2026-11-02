import { chromium } from 'playwright';
import os from 'node:os';
import path from 'node:path';
import { browserOwnershipMatches, conversationIdFromUrl } from './chatgpt_dom.js';
import { fillPlannerComposer } from './chatgpt_composer.mjs';

const [url, text] = process.argv.slice(2);
const out = (value, code = 0) => { console.log(JSON.stringify(value)); process.exitCode = code; };
let browser;
try {
  if (!url || !text) throw new Error('URL and message text are required');
  const profile = path.resolve(process.env.BOT_CHROME_PROFILE || path.join(os.homedir(), '.agent-relay/chrome-profile'));
  browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
  const cdp = await browser.newBrowserCDPSession();
  const commandLine = await cdp.send('Browser.getBrowserCommandLine');
  if (!browserOwnershipMatches(commandLine.arguments, profile, 9222)) throw new Error('CDP browser ownership could not be verified');
  const expectedId = conversationIdFromUrl(url);
  if (!expectedId) throw new Error('Planner URL must identify a conversation');
  const context = browser.contexts()[0];
  let page = context.pages().find((item) => conversationIdFromUrl(item.url()) === expectedId);
  if (!page) { page = await context.newPage(); await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 }); }
  if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity mismatch');
  const before = await page.locator('[data-user-message-bubble], [data-message-author-role="user"]').evaluateAll(nodes => nodes.map(n => ({
    id: n.closest('[data-chatgpt-search-message-ids]')?.getAttribute('data-chatgpt-search-message-ids')?.split(/\s+/)[0] || n.getAttribute('data-dil-message-id') || n.getAttribute('data-message-id') || n.getAttribute('data-user-message-id'),
    text: (n.innerText || n.textContent || '').trim()
  })));
  if (before.some(x => !x.id)) throw new Error('Existing Planner user-message identities are incomplete; refusing submission');
  const receipt = await fillPlannerComposer({ page, conversationId: expectedId, text, transport: async () => {
    if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation changed before submit');
    const send = page.locator('button[data-testid="send-button"], button[aria-label*="Send" i]').last();
    await send.waitFor({ state: 'visible', timeout: 10000 });
    await send.click();
    const deadline = Date.now() + 90000;
    let matches = [];
    while (Date.now() < deadline) {
      matches = await page.locator('[data-user-message-bubble], [data-message-author-role="user"]').evaluateAll(nodes => nodes.map(n => ({
        id: n.closest('[data-chatgpt-search-message-ids]')?.getAttribute('data-chatgpt-search-message-ids')?.split(/\s+/)[0] || n.getAttribute('data-dil-message-id') || n.getAttribute('data-message-id') || n.getAttribute('data-user-message-id'),
        text: (n.innerText || n.textContent || '').trim()
      })));
      matches = matches.filter(x => x.id && !before.some(b => b.id === x.id) && x.text === text);
      if (matches.length === 1) break;
      if (matches.length > 1) throw new Error('Planner accepted payload more than once; delivery is ambiguous');
      await page.waitForTimeout(500);
    }
    if (matches.length !== 1) throw new Error('Planner submission was not confirmed by a unique post-submit message');
    return { confirmed: true, conversation_id: expectedId, destination_message_id: matches[0].id,
      provenance: 'chatgpt_dom.user_message_bubble' };
  }});
  out(receipt);
} catch (error) { out({ confirmed: false, reason: String(error?.message || error) }, 1); }
finally { await browser?.close().catch(() => {}); }
