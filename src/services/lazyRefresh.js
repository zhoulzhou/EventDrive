"use strict";
/** 访问触发式按需刷新。
 *
 *  背景：FunctionWeb 实例不常驻，node-cron 只在进程存活时有效，
 *  定时窗口内实例多半已被回收，导致定时任务从不触发；且数据存 /tmp，
 *  冷启动即空库。因此在每次页面/数据请求时补一次“按需刷新”：
 *    - 记录数为 0（空库/冷启动）→ 立即后台抓取
 *    - 最后落库时间超过阈值      → 后台刷新
 *  触发为异步 fire-and-forget，不阻塞当前请求；失败只记日志，不写兜底值。
 *  每个源带 cooldown，避免高频访问反复抓取数据源。
 */
const scheduler = require("../scheduler");
const { getDb } = require("../db");

/** 每个源：调度任务 id、表名、超过该小时数视为过期需刷新。*/
const SOURCES = [
  { id: "news",       table: "news",                  staleAfterHours: 2 },
  { id: "market",     table: "market_prices",         staleAfterHours: 6 },
  { id: "macro",      table: "macro_indicators",      staleAfterHours: 6 },
  { id: "stock-temp", table: "stock_temp_indicators", staleAfterHours: 6 },
];

/** 同一源两次自动触发的最小间隔（毫秒），防止高频访问打爆数据源。*/
const COOLDOWN_MS = 30 * 60 * 1000;
const lastAttempt = Object.create(null);

let checking = false;

function ageHours(utcStr) {
  if (!utcStr) return null;
  const ts = Date.parse(String(utcStr).replace(" ", "T") + "Z");
  if (!ts || Number.isNaN(ts)) return null;
  return (Date.now() - ts) / 3600000;
}

/** 该源是否需要刷新：空库返回 true；否则看最后落库时间是否超过阈值。
 *  DB 异常时返回 false（不触发，避免错误放大）。*/
function needsRefresh(src) {
  let last = null;
  let count = 0;
  try {
    const row = getDb().prepare(
      `SELECT MAX(updated_at) AS t, COUNT(*) AS c FROM ${src.table}`
    ).get();
    last = row && row.t;
    count = (row && row.c) || 0;
  } catch (_) {
    return false;
  }
  if (!count) return true; // 冷启动空库 → 立即抓
  const age = ageHours(last);
  return age != null && age > src.staleAfterHours;
}

/** 检查所有源并按需触发。由请求中间件调用，本身不抛错、不阻塞。*/
function checkAndTrigger() {
  if (checking) return; // 串行，避免并发请求下重复读库
  checking = true;
  try {
    if (!scheduler.isRunning()) return;
    const now = Date.now();
    for (const src of SOURCES) {
      if (lastAttempt[src.id] && now - lastAttempt[src.id] < COOLDOWN_MS) continue;
      if (!needsRefresh(src)) continue;
      try {
        scheduler.trigger(src.id); // 异步，不 await
        lastAttempt[src.id] = now;
        console.log(`[lazyRefresh] 按需触发 ${src.id}`);
      } catch (e) {
        console.log(`[lazyRefresh] 触发 ${src.id} 失败: ${(e && e.message) || e}`);
      }
    }
  } finally {
    checking = false;
  }
}

module.exports = { checkAndTrigger, SOURCES };
