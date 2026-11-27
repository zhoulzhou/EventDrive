/**
 * CloudBase 云函数：主题资金快照（北京时间 22:10，周一至周五）
 *
 * 为什么要独立成函数（2026-11-22）：
 * 主题资金原先排在 eventdrive-refresh 收盘轮的最后一步，它要逐只抓成分股
 * 历史资金流（当时 50 只串行、40+ 次 HTTP，单跑约 40~50 秒；2026-11-24 起
 * 改为只抓 20 只代表股的当日行情，不再抓历史，几秒完成）。
 * 收盘轮里前面的 stock_temp / hotspot 已把进程时间吃掉一大截，主题资金经常
 * 跑到一半就被沙箱回收——连 failed 日志都来不及写，日志里表现为「从未执行」。
 * 11-18~20 连续三天因此缺数。拆出来单独点火、独立进程、独立时间窗，
 * 不再跟收盘轮挤在一起，也不受那个函数 800 秒 deadline 的收尾调度影响。
 *
 * 运行时长：函数 Timeout 300 秒（精简后单跑约十几秒，留足余量）。
 * cron 七段（首位秒）：0 10 22 * * 1-5 * = 周一至周五 22:10:00。
 *
 * 环境变量与 eventdrive-refresh 完全相同（同账号同环境）：
 *   EVENTDRIVE_SESSION_TOKEN / EVENTDRIVE_CLOUD_DB_KEY
 * sharecode 只对 /api/ 路径追加（云库 REST 路径带参数会被 PostgREST 当 filter）。
 */

const https = require('https');

const BASE = 'https://eventdrive-finance.app.workbuddy.host';
const TOKEN = process.env.EVENTDRIVE_SESSION_TOKEN || '';
const KEY = process.env.EVENTDRIVE_CLOUD_DB_KEY || '';
const SHARECODE = process.env.EVENTDRIVE_SHARECODE || 'X6GXVFI6UH';

const DOMAIN = 'theme_capital';
const POLL_MS = 15 * 1000;
const DEADLINE_MS = 260 * 1000; // Timeout 300s，留 40s 收尾
const START = Date.now();

function urlFor(path) {
  if (path.indexOf('/api/') !== 0) return BASE + path;
  return BASE + path + (path.indexOf('?') >= 0 ? '&' : '?') + 'sharecode=' + SHARECODE;
}

function request(path, headers, method) {
  return new Promise((resolve, reject) => {
    const req = https.request(
      urlFor(path),
      { method: method || 'GET', headers, timeout: 40000 },
      (res) => {
        let data = '';
        res.on('data', (c) => (data += c));
        res.on('end', () => resolve({ status: res.statusCode, body: data }));
      }
    );
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
    req.end();
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const elapsed = () => Math.round((Date.now() - START) / 1000);

function cookieHeaders() {
  return { Cookie: 'session_token=' + TOKEN };
}

/** 北京时间 HH:MM:SS（crawl_time 存 UTC naive，补 Z 后加 8h）。 */
function bjtClock(ms) {
  return new Date((ms || Date.now()) + 8 * 3600 * 1000).toISOString().slice(11, 19);
}

/**
 * 点火：非 200/409 按 15 秒间隔重试共 3 次（沙箱冷启动首请求常超 40 秒超时）。
 * 409 表示该域正在跑，视为正常。
 */
async function fire() {
  const path = '/api/crawl/daily-refresh?domains=' + DOMAIN;
  let lastErr = null;
  for (let i = 1; i <= 3; i++) {
    try {
      const r = await request(path, cookieHeaders(), 'POST');
      if (r.status === 200 || r.status === 409) {
        console.log(`[fire] 第 ${i} 次 HTTP ${r.status}: ${String(r.body).slice(0, 200)}`);
        return r;
      }
      lastErr = new Error('HTTP ' + r.status + ' ' + String(r.body).slice(0, 120));
    } catch (e) {
      lastErr = e;
    }
    console.log(`[fire] 第 ${i}/3 次失败: ${lastErr.message}`);
    if (i < 3) await sleep(15 * 1000);
  }
  throw lastErr || new Error('点火失败');
}

/** 读 crawl_logs，判断「本次点火之后」主题资金是否已落库。
 *
 * 2026-11-27：加 firedAt 时间门槛 + 只认 session=close。
 * 原先只按「北京时间今天」判定，结果把**当日早上手动补数留下的 ok 日志**
 * 当成本轮成功：11-26 22:10 点火后 19s 就读到 09:58 的 manual ok，误报
 * landed=true 提前退出；真正的 close failed 日志 22:10:28 才写入，晚 1s，
 * 云函数永远看不到 → 抓取连续失败却天天报成功。
 * 现在只认 firedAt（点火时刻，UTC 毫秒）之后、session=close 的行，
 * 手动补数不再干扰，且能读到本轮刚写的 failed。
 *
 * 2026-11-23：改成服务端按 task 精确点查。原先取「最近 60 行」再在 JS 里
 * 找 theme_capital，一旦当天 instance_boot 日志密集（沙箱频繁回收），刚写入的
 * 落库行会被挤出窗口，云函数一路轮询到 260s deadline 误报「未落库」。
 * 本域一天最多跑/补几次，取最近 10 行足够覆盖，也少扫行、少传行。
 */
async function loggedSince(firedAtMs) {
  const r = await request(
    '/.cloud/database/rest/crawl_logs?select=crawl_time,task,session,item_count,status' +
      '&task=eq.' + DOMAIN + '&order=crawl_time.desc&limit=10',
    { 'x-wb-webapp-access-key': KEY }
  );
  if (r.status !== 200) throw new Error('crawl_logs HTTP ' + r.status);
  const rows = JSON.parse(r.body);
  for (const row of rows) {
    if (row.task !== DOMAIN) continue;
    if (row.session !== 'close') continue; // 手动补数/其它会话不算本轮结果
    const t = new Date(String(row.crawl_time).replace(' ', 'T') + 'Z');
    if (t.getTime() < firedAtMs - 2000) continue; // 点火前的旧日志一律不看（2s 容差）
    if (row.status === 'ok' || row.status === 'empty') {
      return {
        landed: true,
        at: new Date(t.getTime() + 8 * 3600 * 1000).toISOString().slice(11, 19),
        status: row.status,
        items: row.item_count,
      };
    }
    // 本轮已有 failed 行：终局，不必再等
    if (row.status === 'failed') {
      return {
        landed: false,
        failed: true,
        at: new Date(t.getTime() + 8 * 3600 * 1000).toISOString().slice(11, 19),
      };
    }
  }
  return { landed: false };
}

exports.main = async () => {
  if (!TOKEN || !KEY) {
    return { ok: false, msg: '缺少环境变量 EVENTDRIVE_SESSION_TOKEN / EVENTDRIVE_CLOUD_DB_KEY' };
  }
  const out = { ok: false, step: 'start' };

  // 1) 点火单域
  let igniteAt = bjtClock();
  let firedAtMs = Date.now(); // 点火时刻（UTC 毫秒）——本轮日志的时间门槛
  try {
    const r = await fire();
    igniteAt = bjtClock();
    firedAtMs = Date.now();
    out.ignite = r.body;
    out.step = 'ignited';
  } catch (e) {
    console.log('[1] 点火失败:', e.message);
    return { ok: false, step: 'ignite_failed', error: String(e.message).slice(0, 300) };
  }

  // 2) 轮询等落库（15s 一次，直到 deadline）
  let state = { landed: false };
  const until = Date.now() + (DEADLINE_MS - (Date.now() - START));
  while (Date.now() < until) {
    await sleep(POLL_MS);
    try {
      state = await loggedSince(firedAtMs);
    } catch (e) {
      console.log(`[poll ${elapsed()}s] 查日志失败: ${e.message}`);
      continue;
    }
    console.log(`[poll ${elapsed()}s] ${state.landed ? '已落库' : state.failed ? '失败' : '等待中'}`);
    if (state.landed || state.failed) break;
  }

  out.elapsed_s = elapsed();
  out.theme_capital = state;
  out.step = 'done';
  out.ok = Boolean(state.landed);
  if (!state.landed) {
    out.hint = state.failed
      ? '主题资金本轮已写 failed 日志，请查看 crawl_logs 的 error_message'
      : '轮询到 deadline 仍未落库，可能是空数据(empty)或进程被回收；手动补跑: '
        + 'POST /api/crawl/daily-refresh?domains=theme_capital';
  }
  console.log(`[4] 完成 @${out.elapsed_s}s ok=${out.ok}`, state);
  return out;
};
