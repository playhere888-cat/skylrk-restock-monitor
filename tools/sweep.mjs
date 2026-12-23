// SKYLRK 補貨監測網頁全站偵錯掃描（2026-12-21 建立，保留重跑用）
// 檢查：console/page 錯誤、失敗請求、吃字/橫向溢出/觸控目標過小、圖片破圖、
//       按鍵逐一點擊（搜尋中文別名、即將發售、發售日曆、重新整理、結帳設定對話框、
//       變體 chip、排序）、結帳連結數量規則（耳機 ×5、其他 ×1，只驗 href 不下單）、
//       USD 價格、包裹保護提醒、OG 分享預覽、state 過期/抓不到時的表現。
//   node tools/sweep.mjs              # 線上站 https://playhere888-cat.github.io/skylrk-restock-monitor/
//   node tools/sweep.mjs --local      # 本機 docs/（推送前；資料仍抓線上 state.json）
//   選項：--widths=390,1280  --shots=目錄（存截圖）
// 需要 playwright-core（或 playwright）與 Chromium：PLAYWRIGHT=/path/to/playwright-core
//   CHROME=/path/to/chrome-headless-shell（未給時自動找 ~/.cache/ms-playwright）
// 有失敗項目時結束碼為 1；最後一行輸出 JSON 彙總（pass/fail 數字與各項指標）。
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const arg = k => { const a = process.argv.find(x => x === '--' + k || x.startsWith('--' + k + '=')); return a ? (a.split('=')[1] ?? true) : null; };
const LOCAL = !!arg('local');
const WIDTHS = String(arg('widths') || '390,1280').split(',').map(Number);
const SHOTS = arg('shots');
const LIVE = 'https://playhere888-cat.github.io/skylrk-restock-monitor/';
const root = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'docs');

function findChrome() {
  if (process.env.CHROME) return process.env.CHROME;
  const base = path.join(os.homedir(), '.cache/ms-playwright');
  try {
    for (const d of fs.readdirSync(base).sort().reverse()) {
      for (const rel of ['chrome-headless-shell-linux64/chrome-headless-shell', 'chrome-linux/chrome', 'chrome-linux64/chrome']) {
        const p = path.join(base, d, rel);
        if (fs.existsSync(p)) return p;
      }
    }
  } catch {}
  return undefined;
}
let chromium;
try { ({ chromium } = createRequire(import.meta.url)(process.env.PLAYWRIGHT || 'playwright-core')); }
catch { ({ chromium } = createRequire(import.meta.url)('playwright')); }

let server = null, base = LIVE;
if (LOCAL) {
  const types = { html: 'text/html', js: 'text/javascript', css: 'text/css', png: 'image/png', svg: 'image/svg+xml', json: 'application/json', webmanifest: 'application/manifest+json' };
  server = http.createServer((q, r) => {
    let p = path.join(root, decodeURIComponent(new URL(q.url, 'http://x').pathname).replace(/\/$/, '/index.html'));
    if (!p.startsWith(root + path.sep) || !fs.existsSync(p) || fs.statSync(p).isDirectory()) { r.writeHead(404); return r.end('nf'); }
    r.writeHead(200, { 'content-type': types[p.split('.').pop()] || 'application/octet-stream' });
    fs.createReadStream(p).pipe(r);
  }).listen(0);
  await new Promise(r => server.once('listening', r));
  base = `http://127.0.0.1:${server.address().port}/`;
}

const R = { pass: 0, fail: 0, failures: [], warnings: [], metrics: {} };
const ok = (cond, name, detail = '') => {
  if (cond) R.pass++; else { R.fail++; R.failures.push(name + (detail ? ' — ' + detail : '')); }
  return cond;
};
const warn = (cond, name, detail = '') => { if (!cond) R.warnings.push(name + (detail ? ' — ' + detail : '')); };

// 外部請求由下方 route 以 Node fetch 代抓，瀏覽器本身不需代理
const browser = await chromium.launch({ executablePath: findChrome() });

async function newPage(width, opts = {}) {
  const ctx = await browser.newContext({ viewport: { width, height: width < 600 ? 844 : 900 }, locale: 'zh-TW', timezoneId: 'Asia/Taipei' });
  await ctx.grantPermissions(['clipboard-read', 'clipboard-write']).catch(() => {});
  const page = await ctx.newPage();
  page.setDefaultTimeout(10000);
  const log = { console: [], pageerror: [], badreq: [], bytes: 0 };
  page.on('console', m => { if (m.type() === 'error') log.console.push(m.text().slice(0, 200)); });
  page.on('pageerror', e => log.pageerror.push(String(e).slice(0, 200)));
  page.on('response', async r => {
    if (r.status() >= 400) log.badreq.push(r.status() + ' ' + r.url().slice(0, 140));
    try { log.bytes += (await r.body()).length; } catch {}
  });
  // 外部請求改由 Node fetch 代抓再 fulfill（部分環境瀏覽器直連被代理擋；內容相同）
  await page.route(/^https?:\/\/(?!127\.0\.0\.1|localhost)/, async r => {
    try {
      const req = r.request();
      const res = await fetch(req.url(), { method: req.method(), redirect: 'follow',
        headers: { 'user-agent': 'Mozilla/5.0 (sweep)' } });
      const body = Buffer.from(await res.arrayBuffer());
      await r.fulfill({ status: res.status, contentType: res.headers.get('content-type') || 'application/octet-stream', body });
    } catch { await r.abort().catch(() => {}); }
  });
  // 絕不真的進結帳/下載：攔截購物車與 release 資產導航
  await page.route(/skylrk\.com\/cart\/|releases\/download\//, r => r.abort());
  if (opts.route) await opts.route(page);
  return { ctx, page, log };
}

const layoutProbe = () => {
  const vw = document.documentElement.clientWidth;
  const out = { vw, docScrollW: document.documentElement.scrollWidth, overflow: [], clipped: [], small: [], imgs: [], controls: 0 };
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  for (const el of document.querySelectorAll('body *')) {
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    // 橫向溢出（排除刻意橫捲的 sortbar/sites 內部元素）
    if ((r.right > vw + 1 || r.left < -1) && !el.closest('.sortbar,.sites')) {
      const cs = getComputedStyle(el);
      if (cs.overflowX !== 'auto' && cs.overflowX !== 'scroll')
        out.overflow.push(`${el.tagName}.${el.className} "${(el.textContent || '').trim().slice(0, 30)}" right=${Math.round(r.right)} vw=${vw}`);
    }
    // 吃字：內容被裁且沒有省略號設計（text-overflow:ellipsis / line-clamp 視為刻意）
    if (el.children.length === 0 && (el.textContent || '').trim() && el.scrollWidth > el.clientWidth + 1) {
      const cs = getComputedStyle(el);
      if (cs.textOverflow !== 'ellipsis' && cs.webkitLineClamp === 'none' && cs.overflowX === 'hidden')
        out.clipped.push(`${el.tagName}.${el.className} "${el.textContent.trim().slice(0, 40)}" sw=${el.scrollWidth} cw=${el.clientWidth}`);
    }
  }
  for (const el of document.querySelectorAll('button,a,input,select,[role=button]')) {
    if (!vis(el)) continue;
    out.controls++;
    const r = el.getBoundingClientRect();
    if (r.height < 32 || r.width < 24)
      out.small.push(`${el.tagName}.${el.className} "${(el.textContent || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 24)}" ${Math.round(r.width)}x${Math.round(r.height)}`);
  }
  for (const img of document.querySelectorAll('img')) {
    const r = img.getBoundingClientRect();
    out.imgs.push({ src: (img.currentSrc || img.src).slice(0, 110), nw: img.naturalWidth, complete: img.complete,
      w: Math.round(r.width), h: Math.round(r.height), loading: img.loading, alt: (img.alt || '').slice(0, 30) });
  }
  out.overflow = [...new Set(out.overflow)].slice(0, 12);
  out.clipped = [...new Set(out.clipped)].slice(0, 12);
  out.small = [...new Set(out.small)].slice(0, 12);
  return out;
};

async function shot(page, name) {
  if (!SHOTS) return;
  fs.mkdirSync(SHOTS, { recursive: true });
  await page.screenshot({ path: path.join(SHOTS, name + '.png'), fullPage: false }).catch(() => {});
}

for (const width of WIDTHS) {
  const tag = width < 600 ? `手機${width}` : `桌機${width}`;
  // ---------- 監測頁 ----------
  {
    const { ctx, page, log } = await newPage(width);
    const t0 = Date.now();
    await page.goto(base, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => document.querySelectorAll('#list .card').length > 0 || document.querySelector('#list .err'), null, { timeout: 20000 }).catch(() => {});
    await page.waitForTimeout(2500); // 等圖片
    const loadMs = Date.now() - t0;
    await shot(page, `index-${width}-top`);
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await page.waitForTimeout(1200);
    await shot(page, `index-${width}-bottom`);
    await page.evaluate(() => window.scrollTo(0, 0));

    const d = await page.evaluate(() => {
      const cards = [...document.querySelectorAll('#list .card')];
      const info = cards.map(c => ({
        title: c.querySelector('h2')?.textContent.trim().slice(0, 60),
        meta: c.querySelector('.meta')?.textContent.trim().slice(0, 80),
        buy: c.querySelector('a.btn.buy')?.href || null,
        buyText: c.querySelector('.btn.buy')?.textContent.trim(),
        variants: c.querySelectorAll('.variants .v').length,
        inVariants: c.querySelectorAll('.variants button.v.in').length,
        product: c.querySelector('.actions a.btn:not(.buy)')?.href || null,
      }));
      return {
        title: document.title,
        updated: document.getElementById('updated')?.textContent,
        age: document.getElementById('age')?.textContent,
        dotStale: document.getElementById('dot')?.classList.contains('stale'),
        heartbeat: document.getElementById('heartbeat')?.textContent,
        cards: info,
        bodyHas298: document.body.textContent.includes('2.98'),
        bodyHasBape: /bape/i.test(document.body.textContent),
        prices: [...document.querySelectorAll('.meta')].map(m => m.textContent).join(' | ').slice(0, 600),
        og: Object.fromEntries([...document.querySelectorAll('meta[property^="og:"]')].map(m => [m.getAttribute('property'), m.content])),
      };
    });
    const lay = await page.evaluate(layoutProbe);
    if (width === WIDTHS[0]) {
      R.metrics.index = { loadMs, transferKB: Math.round(log.bytes / 1024), cards: d.cards.length,
        variants: d.cards.reduce((s, c) => s + c.variants, 0), inStockCards: d.cards.filter(c => c.inVariants > 0).length,
        inStockVariants: d.cards.reduce((s, c) => s + c.inVariants, 0), updated: d.updated, age: d.age, heartbeat: d.heartbeat,
        imgs: lay.imgs.length, controls: lay.controls };
      R.metrics.ogIndex = d.og;
    }
    ok(d.cards.length > 0, `${tag} 監測頁有商品卡`, `cards=${d.cards.length}`);
    ok(!/NT\$|TWD|台幣/.test(d.prices), `${tag} 價格只顯示 USD（無 NT$/TWD）`, d.prices.slice(0, 120));
    ok(d.bodyHas298, `${tag} 包裹保護 $2.98 提醒存在`);
    ok(!d.bodyHasBape, `${tag} 無 BAPE 區塊`);
    ok(lay.docScrollW <= lay.vw + 1, `${tag} 無橫向捲動`, `scrollW=${lay.docScrollW} vw=${lay.vw}`);
    ok(lay.overflow.length === 0, `${tag} 無元素橫向溢出`, lay.overflow.join(' ;; '));
    ok(lay.clipped.length === 0, `${tag} 無吃字裁切`, lay.clipped.join(' ;; '));
    warn(lay.small.length === 0, `${tag} 觸控目標 <32px`, lay.small.join(' ;; '));
    const broken = lay.imgs.filter(i => i.complete && i.nw === 0);
    ok(broken.length === 0, `${tag} 商品圖無破圖（${lay.imgs.length} 張）`, broken.map(i => i.src).join(' ;; '));
    warn(lay.imgs.every(i => i.loading === 'lazy' || i.w === 0), `${tag} 圖片 lazy loading`, lay.imgs.filter(i => i.loading !== 'lazy').length + ' 張非 lazy');

    // 結帳連結規則：耳機 ×5、其他 ×1，格式正確
    let cartChecked = 0;
    for (const c of d.cards) {
      if (!c.buy) continue;
      cartChecked++;
      const m = c.buy.match(/^https:\/\/skylrk\.com\/cart\/([\d:,]+)\?checkout/);
      ok(!!m, `${tag} 結帳連結格式 ${c.title}`, c.buy);
      if (m) {
        const qtys = m[1].split(',').map(x => Number(x.split(':')[1]));
        const earbud = /earbuds/i.test(c.title);
        ok(qtys.every(q => q === (earbud ? 5 : 1)), `${tag} 結帳數量 ${c.title} 應 ×${earbud ? 5 : 1}`, c.buy);
      }
      ok(/^https:\/\/skylrk\.com\/products\//.test(c.product || ''), `${tag} 商品頁連結 ${c.title}`, c.product || '無');
    }
    if (width === WIDTHS[0]) R.metrics.cartLinksChecked = cartChecked;
    // 有貨優先：第一張有貨卡之前不應有售完卡（快選除外，fresh context 無快選）
    const firstOut = d.cards.findIndex(c => c.inVariants === 0);
    const lastIn = d.cards.map((c, i) => c.inVariants > 0 ? i : -1).reduce((a, b) => Math.max(a, b), -1);
    ok(firstOut === -1 || lastIn < firstOut, `${tag} 有貨優先排序`, `firstOut=${firstOut} lastIn=${lastIn}`);

    // ---------- 按鍵逐一測 ----------
    const click = async (sel, name) => {
      const before = log.pageerror.length;
      try { await page.click(sel, { timeout: 5000 }); await page.waitForTimeout(700); }
      catch (e) { ok(false, `${tag} 點擊 ${name}`, String(e).slice(0, 120)); return false; }
      ok(log.pageerror.length === before, `${tag} 點擊 ${name} 無例外`, log.pageerror.slice(before).join(' ;; '));
      return true;
    };
    // 搜尋：中文別名「耳機」
    await page.fill('#q', '耳機'); await page.waitForTimeout(600);
    let n = await page.evaluate(() => document.querySelectorAll('#list .card').length);
    let titles = await page.evaluate(() => [...document.querySelectorAll('#list .card h2')].map(h => h.textContent));
    ok(n > 0 && titles.every(t => /earbuds/i.test(t)), `${tag} 搜尋「耳機」中文別名`, `${n} 張: ${titles.join(',').slice(0, 120)}`);
    // 空結果
    await page.fill('#q', 'zzzz不存在的商品zzzz'); await page.waitForTimeout(600);
    let emptyText = await page.evaluate(() => document.getElementById('list').textContent.trim());
    ok(/沒有符合/.test(emptyText), `${tag} 搜尋無結果提示`, emptyText.slice(0, 60));
    await page.fill('#q', ''); await page.waitForTimeout(600);
    n = await page.evaluate(() => document.querySelectorAll('#list .card').length);
    ok(n === d.cards.length, `${tag} 清空搜尋回復全部`, `${n} vs ${d.cards.length}`);
    // 變體 chip 切換（第一張有貨卡）
    const chip = page.locator('#list button.v.in').first();
    if (await chip.count()) {
      const before = await chip.getAttribute('aria-pressed');
      await chip.click(); await page.waitForTimeout(400);
      const after = await page.locator('#list button.v.in').first().getAttribute('aria-pressed');
      ok(before !== after, `${tag} 變體 chip 切換`, `${before} -> ${after}`);
      await page.locator('#list button.v.in').first().click(); await page.waitForTimeout(400);
    }
    // 即將發售 / 發售日曆 / 返回
    if (await click('#soonBtn', '即將發售')) {
      const pressed = await page.getAttribute('#soonBtn', 'aria-pressed');
      const txt = await page.evaluate(() => document.getElementById('list').textContent.slice(0, 80));
      ok(pressed === 'true' && txt.length > 0, `${tag} 即將發售頁內容`, txt);
      await shot(page, `index-${width}-soon`);
      await click('#soonBtn', '即將發售(返回)');
    }
    if (await click('#calBtn', '發售日曆')) {
      const txt = await page.evaluate(() => document.getElementById('list').textContent.slice(0, 120));
      ok(txt.length > 0, `${tag} 發售日曆頁內容`, txt);
      const calLay = await page.evaluate(layoutProbe);
      ok(calLay.overflow.length === 0 && calLay.clipped.length === 0, `${tag} 發售日曆版面`, [...calLay.overflow, ...calLay.clipped].join(' ;; '));
      const dtW = await page.evaluate(() => [...document.querySelectorAll('.cal-form input[type=datetime-local]')].map(i => Math.round(i.getBoundingClientRect().width)));
      ok(dtW.every(w => w >= 200), `${tag} 日曆日期欄寬度不吃字`, `widths=${dtW.join(',')}`);
      await shot(page, `index-${width}-cal`);
      await click('#calBtn', '發售日曆(返回)');
    }
    // 結帳設定對話框：開、儲存、複製書籤、清除、關
    if (await click('#openSet', '結帳設定')) {
      ok(await page.evaluate(() => document.getElementById('setDlg').open), `${tag} 設定對話框開啟`);
      const dlgLay = await page.evaluate(layoutProbe);
      ok(dlgLay.overflow.length === 0, `${tag} 設定對話框無溢出`, dlgLay.overflow.join(' ;; '));
      await shot(page, `index-${width}-settings`);
      page.once('dialog', d => d.accept()); // 清除資料的 confirm
      await click('#bmCopy', '複製書籤');
      await click('#liveBtn', '即時查庫存測試');
      await page.waitForTimeout(1500);
      const setMsg = await page.evaluate(() => document.getElementById('setMsg').textContent.trim());
      ok(setMsg.length > 0, `${tag} 即時查庫存測試有回覆`, setMsg.slice(0, 80));
      await click('#clearBtn', '清除資料');
      await click('#saveBtn', '儲存設定（會關閉對話框）');
      ok(await page.evaluate(() => !document.getElementById('setDlg').open), `${tag} 儲存後對話框關閉`);
      await click('#openSet', '結帳設定(重開)');
      await page.keyboard.press('Escape'); await page.waitForTimeout(400);
      ok(await page.evaluate(() => !document.getElementById('setDlg').open), `${tag} 設定對話框 Esc 關閉`);
    }
    // 推播篩選對話框：開、預設值（補貨/上新開、前兆關）、預覽、Esc 關
    if (await click('#openNotify', '推播篩選')) {
      await page.waitForTimeout(600);
      ok(await page.evaluate(() => document.getElementById('notifyDlg').open), `${tag} 推播篩選對話框開啟`);
      const nf = await page.evaluate(() => ({
        restock: document.getElementById('nfRestock').checked,
        newp: document.getElementById('nfNew').checked,
        precursor: document.getElementById('nfPrecursor').checked,
        preview: document.getElementById('nfPreview').textContent.trim(),
      }));
      ok(nf.restock && nf.newp && !nf.precursor, `${tag} 推播篩選預設補貨/上新開、前兆關`, JSON.stringify(nf));
      ok(nf.preview.includes('符合這組條件'), `${tag} 推播篩選預覽`, nf.preview);
      const nfLay = await page.evaluate(layoutProbe);
      ok(nfLay.overflow.length === 0, `${tag} 推播篩選對話框無溢出`, nfLay.overflow.join(' ;; '));
      await shot(page, `index-${width}-notify-filter`);
      await page.keyboard.press('Escape'); await page.waitForTimeout(400);
      ok(await page.evaluate(() => !document.getElementById('notifyDlg').open), `${tag} 推播篩選 Esc 關閉`);
    }
    // 重新整理
    await click('#refresh', '重新整理');
    await page.waitForFunction(() => document.querySelectorAll('#list .card').length > 0, null, { timeout: 15000 }).catch(() => {});
    n = await page.evaluate(() => document.querySelectorAll('#list .card').length);
    ok(n > 0, `${tag} 重新整理後仍有商品`, `cards=${n}`);

    ok(log.pageerror.length === 0, `${tag} 監測頁無未捕捉例外`, log.pageerror.join(' ;; '));
    ok(log.console.length === 0, `${tag} 監測頁無 console error`, log.console.join(' ;; '));
    const bad = log.badreq.filter(u => !/favicon/.test(u));
    ok(bad.length === 0, `${tag} 監測頁無失敗請求`, bad.join(' ;; '));
    await ctx.close();
  }

  // ---------- 分享頁 ----------
  {
    const { ctx, page, log } = await newPage(width);
    const t0 = Date.now();
    await page.goto(base + 'share.html', { waitUntil: 'domcontentloaded' });
    await page.waitForTimeout(1800);
    await shot(page, `share-${width}-top`);
    const d = await page.evaluate(() => ({
      title: document.title,
      og: Object.fromEntries([...document.querySelectorAll('meta[property^="og:"]')].map(m => [m.getAttribute('property'), m.content])),
      desc: document.querySelector('meta[name=description]')?.content || '',
      downloads: [...document.querySelectorAll('a.btn')].map(a => ({ href: a.href, text: a.textContent.trim().slice(0, 60) })),
      links: [...document.querySelectorAll('a[href]')].map(a => a.href),
      has298: document.body.textContent.includes('2.98'),
      buildStatus: document.getElementById('buildStatus')?.textContent || '',
      buildHidden: document.getElementById('buildStatus')?.hidden,
    }));
    const lay = await page.evaluate(layoutProbe);
    if (width === WIDTHS[0]) { R.metrics.share = { loadMs: Date.now() - t0, downloads: d.downloads, buildStatus: d.buildStatus, buildHidden: d.buildHidden, controls: lay.controls }; R.metrics.ogShare = d.og; }
    ok(d.downloads.length === 3, `${tag} 分享頁 3 個下載按鈕`, JSON.stringify(d.downloads.map(x => x.href)));
    for (const dl of d.downloads)
      ok(/github\.com\/playhere888-cat\/skylrk-restock-monitor\/releases\/download\/desktop-v1\/ShopifyMonitor-.+\.zip$/.test(dl.href),
        `${tag} 下載連結指向 release 資產`, dl.href);
    ok(d.has298, `${tag} 分享頁包裹保護提醒存在`);
    ok(!!d.og['og:title'] && !!d.og['og:description'] && !!d.og['og:image'], `${tag} 分享頁 OG 標題/描述/附圖`, JSON.stringify(d.og));
    ok(lay.docScrollW <= lay.vw + 1 && lay.overflow.length === 0, `${tag} 分享頁無橫向溢出`, lay.overflow.join(' ;; '));
    ok(lay.clipped.length === 0, `${tag} 分享頁無吃字`, lay.clipped.join(' ;; '));
    warn(lay.small.length === 0, `${tag} 分享頁觸控目標 <32px`, lay.small.join(' ;; '));
    ok(log.pageerror.length === 0 && log.console.length === 0, `${tag} 分享頁無錯誤`, [...log.pageerror, ...log.console].join(' ;; '));
    const bad = log.badreq.filter(u => !/favicon/.test(u));
    ok(bad.length === 0, `${tag} 分享頁無失敗請求`, bad.join(' ;; '));
    await ctx.close();
  }
}

// ---------- OG 附圖與下載資產可載入（HEAD） ----------
for (const [name, url] of [
  ['OG 附圖', 'https://playhere888-cat.github.io/skylrk-restock-monitor/og-image.png'],
  ['icon.svg', LIVE + 'icon.svg'], ['manifest', LIVE + 'manifest.webmanifest'],
  ['Windows 下載資產', 'https://github.com/playhere888-cat/skylrk-restock-monitor/releases/download/desktop-v1/ShopifyMonitor-Windows.zip'],
  ['macOS 下載資產', 'https://github.com/playhere888-cat/skylrk-restock-monitor/releases/download/desktop-v1/ShopifyMonitor-macOS.zip'],
  ['macOS Intel 下載資產', 'https://github.com/playhere888-cat/skylrk-restock-monitor/releases/download/desktop-v1/ShopifyMonitor-macOS-Intel.zip'],
]) {
  try {
    const r = await fetch(url, { method: 'HEAD', redirect: 'follow' });
    ok(r.ok, `${name} 可載入`, `${r.status} ${url} len=${r.headers.get('content-length')}`);
    if (name === 'OG 附圖') R.metrics.ogImage = { status: r.status, type: r.headers.get('content-type'), bytes: r.headers.get('content-length') };
  } catch (e) { ok(false, `${name} 可載入`, String(e).slice(0, 120)); }
}

// ---------- 邊界：state 過期 / 抓不到 ----------
{
  // 過期：把 state.json 所有 checked_at 改成 5 小時前，過期警告應觸發
  const { ctx, page } = await newPage(390, { route: async p => {
    await p.route(/raw\.githubusercontent\.com\/.*\/state\.json/, async r => {
      const res = await fetch(r.request().url()); const j = await res.json();
      const old = new Date(Date.now() - 5 * 3600e3).toISOString();
      const walk = o => { if (o && typeof o === 'object') for (const k in o) { if (k === 'checked_at') o[k] = old; else walk(o[k]); } };
      walk(j);
      await r.fulfill({ contentType: 'application/json', body: JSON.stringify(j) });
    });
  }});
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => document.querySelectorAll('#list .card').length > 0, null, { timeout: 20000 }).catch(() => {});
  const d = await page.evaluate(() => ({ age: document.getElementById('age').textContent, stale: document.getElementById('dot').classList.contains('stale') }));
  ok(d.stale && /未更新/.test(d.age), '邊界 state 過期 5 小時警告觸發', JSON.stringify(d));
  await ctx.close();
}
{
  // 抓不到：state.json 全失敗，應顯示載入失敗而非白屏/例外
  const { ctx, page, log } = await newPage(390, { route: async p => {
    await p.route(/raw\.githubusercontent\.com\/.*\/(state|config)\.json/, r => r.abort());
  }});
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(2500);
  const txt = await page.evaluate(() => document.getElementById('list').textContent.trim().slice(0, 80));
  ok(/載入失敗/.test(txt), '邊界 state 抓不到顯示錯誤訊息', txt);
  ok(log.pageerror.length === 0, '邊界 state 抓不到無未捕捉例外', log.pageerror.join(' ;; '));
  await ctx.close();
}

await browser.close();
if (server) server.close();
console.log(`\n=== SWEEP ${LOCAL ? '(local docs)' : '(live)'} widths=${WIDTHS.join(',')} ===`);
console.log(`PASS ${R.pass}  FAIL ${R.fail}  WARN ${R.warnings.length}`);
for (const f of R.failures) console.log('  ✗ ' + f);
for (const w of R.warnings) console.log('  ⚠ ' + w);
console.log(JSON.stringify(R.metrics, null, 1));
process.exit(R.fail ? 1 : 0);
