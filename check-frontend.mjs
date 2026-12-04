// 前端診斷 script（Playwright）
// 用法：
//   npm install playwright
//   npx playwright install chromium
//   node check-frontend.mjs
// 結果會印晒 console error / network 失敗 / 登入流程 / 問嘢結果，另存兩張截圖。

import { chromium } from 'playwright';

const KEY = process.env.AI_SERVER_KEY || '';
if (!KEY) {
  console.error('請先 export AI_SERVER_KEY="<去 http://127.0.0.1:8000/admin/ 生成嘅 key>"');
  process.exit(1);
}
const URL = 'http://127.0.0.1:8100/';

(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage();

  const consoleErrors = [];
  const consoleWarnings = [];
  const failedRequests = [];
  const allResponses = [];

  page.on('console', (m) => {
    if (m.type() === 'error') consoleErrors.push(m.text());
    else if (m.type() === 'warning') consoleWarnings.push(m.text());
  });
  page.on('pageerror', (e) => consoleErrors.push('PAGEERROR: ' + e.message));
  page.on('requestfailed', (r) => failedRequests.push(r.url() + ' :: ' + (r.failure()?.errorText || 'unknown')));
  page.on('response', (r) => allResponses.push(r.status() + ' ' + r.url()));

  const log = {};

  // 1. 載入頁面
  try {
    await page.goto(URL, { waitUntil: 'domcontentloaded', timeout: 20000 });
    await page.waitForTimeout(2500); // 等 alpine / app.js 跑完
    log.title = await page.title();
    log.loaded = true;
  } catch (e) {
    log.loaded = false;
    log.loadError = e.message;
  }

  // 2. 登入表單有冇顯示
  log.loginFormVisible = await page.isVisible('input#key').catch(() => false);
  await page.screenshot({ path: '1-before-login.png' });

  // 3. 登入
  try {
    await page.fill('input#key', KEY);
    await page.click('button.primary[type=submit]');
    await page.waitForFunction(() => {
      const el = document.querySelector('.who');
      return el && el.textContent.trim().length > 0;
    }, { timeout: 15000 });
    log.loginOk = true;
    log.staff = (await page.textContent('.who'))?.trim();
  } catch (e) {
    log.loginOk = false;
    log.loginError = e.message;
  }

  // 4. 問嘢
  if (log.loginOk) {
    await page.click('button.new');
    await page.waitForTimeout(1200);
    await page.fill('textarea', '年假幾多日');
    await page.press('textarea', 'Enter');
    const start = Date.now();
    let answered = false;
    for (let i = 0; i < 35; i++) {
      await page.waitForTimeout(1000);
      const c = await page.evaluate(() => {
        const msgs = document.querySelectorAll('.msg.assistant .body');
        const last = msgs[msgs.length - 1];
        return last ? last.textContent.trim() : '';
      });
      if (c) { answered = true; log.answer = c; log.answerSec = ((Date.now() - start) / 1000).toFixed(1); break; }
    }
    log.answered = answered;
    await page.screenshot({ path: '2-after-chat.png', fullPage: true });
  }

  // 5. 結果
  log.consoleErrors = consoleErrors;
  log.consoleWarnings = consoleWarnings.slice(0, 15);
  log.failedRequests = failedRequests;
  log.http4xx5xx = allResponses.filter((s) => /^[45]/.test(s));
  log.assetStatus = allResponses.filter((s) => /app\.js|alpine\.min\.js|styles\.css|tailwind|index\.html/.test(s));

  console.log('========== 診斷結果 ==========');
  console.log(JSON.stringify(log, null, 2));
  await browser.close();
})();
