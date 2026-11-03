import { chromium } from 'playwright';
import os from 'node:os';
import path from 'node:path';
import { browserOwnershipMatches, conversationIdFromUrl } from './chatgpt_dom.js';
import { fillPlannerComposer } from './chatgpt_composer.mjs';

const [operation, url, text] = process.argv.slice(2);
const out = (value, code = 0) => { console.log(JSON.stringify(value)); process.exitCode = code; };
let browser;

try {
  if (!['verify', 'verify-refresh', 'submit'].includes(operation) || !url) {
    throw new Error('Expected verify|verify-refresh|submit and a Planner conversation URL');
  }
  if (operation === 'submit' && (!text || !text.length)) throw new Error('Planner payload must be non-empty');
  const expectedId = conversationIdFromUrl(url);
  if (!expectedId) throw new Error('Planner URL must identify a conversation');
  const profile = path.resolve(process.env.BOT_CHROME_PROFILE || path.join(os.homedir(), '.agent-relay/chrome-profile'));
  browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
  const cdp = await browser.newBrowserCDPSession();
  const commandLine = await cdp.send('Browser.getBrowserCommandLine');
  if (!browserOwnershipMatches(commandLine.arguments, profile, 9222)) throw new Error('CDP browser ownership could not be verified');
  const context = browser.contexts()[0];
  let page = context.pages().find((item) => conversationIdFromUrl(item.url()) === expectedId);
  if (!page) {
    page = await context.newPage();
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
  }
  if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity mismatch');

  if (operation === 'verify' || operation === 'verify-refresh') {
    if (operation === 'verify-refresh') {
      await page.reload({ waitUntil: 'domcontentloaded', timeout: 30000 });
      if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation identity changed during refresh');
    }
    const messages = await readUserMessages(page);
    out({ ok: true, conversation_id: expectedId, messages });
  } else {
    const receipt = await fillPlannerComposer({ page, conversationId: expectedId, text, transport: async () => {
      if (conversationIdFromUrl(page.url()) !== expectedId) throw new Error('Planner conversation changed before submit');
      const send = page.locator('button[data-testid="send-button"], button[aria-label*="Send" i]').last();
      await send.waitFor({ state: 'visible', timeout: 10000 });
      await send.click();
      return { submitted: true, conversation_id: expectedId };
    }});
    out(receipt);
  }
} catch (error) {
  out({ ok: false, submitted: operation === 'submit', reason: String(error?.message || error) }, 1);
} finally {
  await browser?.close().catch(() => {});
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
