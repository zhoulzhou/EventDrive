"""页面级物化快照：整页 JSON 存进云库，跨沙箱回收复用（2026-11-25 恢复重构前策略）。

为什么恢复
----------
2026-11-24 曾把宏观/股市热度两页改成「每次直读数据库」以修「必须点按钮才更新」，
结果每次开页都跑 builder 的 5~10 次云库查询，7 天烧掉约 20% 云资源。改直读库是
方向错了 —— 真正的病根在 11-22 重构后的 ETag：它用**进程内版本号**做 tag，而
云函数在独立进程写库、沙箱约 6 分钟回收，进程间版本号无法同步 → 浏览器带旧 ETag
来、服务端版本号没变 → 304 钉死旧数据。

本模块恢复 11-22 重构前的三层缓存策略，它天然躲开这个坑：
  1. ETag 的指纹来自**云库里的来源表数据 + 产物行 built_at**，不存进程内存，
     跨进程/跨实例一致；云函数写库改了 updated_at，指纹随数据库一起变；
  2. 产物行常驻云库（写后**不删**，靠指纹比对失效），冷启动一次点查即可复用，
     不必 builder 现算那 5~10 次重查询；
  3. 双层 60s TTL + cloud_db 进程内 3600s 读缓存，稳态开页近乎 0 次云库往返。

读路径
------
  GET 接口先算 ETag：`peek_stamp()` = 数据指纹（每来源表取最新值，通常 1 行）
  + 产物行 built_at。`If-None-Match` 命中直接 304，零 builder、零 payload 传输。
  未命中时 `get_or_build()` 比对指纹：一致就反序列化产物返回；不一致才 builder()
  现算并回填产物行（写入新指纹 + built_at）。

资源账
------
  - 稳态（进程存活）：指纹点查与产物点查都命中 cloud_db 进程内缓存 → 0 次云库往返；
  - 冷启动（约 6 分钟一次）：几次**轻量点查**（来源表都很小，2~949 行）→ 命中产物，
    不跑 builder；数据真变了才重建一次。
  相比直读库「每次开页 5~10 次查询」，查询次数降一个数量级。

一致性
------
- 写操作经 `cloud_db.clear_cache(table)` 回调 `invalidate_stamp_cache(table)`，
  按依赖表精确清两层指纹缓存；下次请求必然读到新的来源表指纹。
- schema_version 用于口径变更强制重建（改口径 +1）。
- max_age_hours 兜底：指纹长期不变也定期重建。
- 任何异常都降级回 builder()，页面绝不 500；本地 SQLite 模式直接走 builder。

为什么不做「写后删快照」
------------------------
cloud_db 每次写都会调 clear_cache()，若在清缓存时再发 DELETE，会经 _request 再次
触发 clear_cache() 形成递归；抓取期还会产生大量删除。指纹比对是纯读、无副作用、
不怕后台线程被回收腰斩，也不需要改云函数与 scheduler。
"""
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from app import cloud_db as _cdb

logger = logging.getLogger(__name__)

T_VIEW = "view_snapshots"
# 11-25 恢复指纹产物层：口径与 v4 内存产物不同，bump 让线上残留行一次性失效。
SCHEMA_VERSION = 6  # 2026-12-03: /market 的 updated_at 改为「各指标全部发布完成时刻」，产物口径变了
MAX_AGE_HOURS = 30

# ETag 指纹的进程内短缓存（秒）。一次开页会连发多个接口请求、各算一次 ETag，
# 60s 内复用同一次点查结果，省掉重复的 Python 层调用与缓存查找。
# 写操作由 cloud_db.clear_cache() 按依赖表精确失效，不会出现「刷新后 ETag 仍旧」。
STAMP_TTL_SECONDS = 60

# 每个页面的「数据指纹」来源：一组 (表, 列)，各取最新一行后拼接。
# 单源时返回值与旧版完全一致（已有快照的 source_stamp 不用重建）。
_STAMP_SOURCES: Dict[str, tuple] = {
    "stock_temp": (("stock_temp_indicators", "updated_at"),),
    "macro": (("macro_indicators", "updated_at"),),
    "a_share": (("market_prices", "date"),),
    # 热点趋势：数据只在定时抓取时变，命中率极高
    "hotspot_trend": (("daily_hotspots", "updated_at"),),
    # 全球行情：页面原本每次开页都把 market_prices 全表分页读两遍（4~8 次往返），
    # 改为物化快照。两个来源表都要覆盖：行情落库改 date，峰值重建改策略状态
    # updated_at，任一变化都要让页面自动拿到新数据。
    "market": (("market_prices", "date"),
               ("market_strategy_state", "updated_at")),
    # 财务股票下拉：原先每次开页都把 financial_reports 的两列全量分页拉回
    # （max_rows=20000），实际这个列表只在抓取财务数据时才变。
    "finance_stocks": (("financial_reports", "updated_at"),),
}


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.strip().replace(" ", "T", 1)).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _stamp_key(view_key: str) -> str:
    return view_key.split(":", 1)[0]


def _stamp_sources(view_key: str) -> tuple:
    return _STAMP_SOURCES.get(_stamp_key(view_key), ())


def _stamp_value(table: str, col: str) -> str:
    """取一张来源表的最新一列；60s 内跨 view_key 共享。

    一次开页会连发主页面与 series/趋势请求，view_key 不同但常常读同一张来源表，
    按 (表, 列) 缓存才能真正做到「一次开页只回源一次」。
    """
    now = time.time()
    ck = (table, col)
    with _stamp_ttl_lock:
        item = _stamp_value_cache.get(ck)
        if item and item[0] > now:
            return item[1]
    rows = _cdb.select(table, columns=col, order=f"{col}.desc",
                       limit=1, context="view_cache:stamp")
    value = str(rows[0].get(col) or "") if rows else ""
    with _stamp_ttl_lock:
        _stamp_value_cache[ck] = (now + STAMP_TTL_SECONDS, value)
    return value


def _stamp(view_key: str) -> str:
    """拼出页面指纹，供 get_or_build 判断要不要重建快照。"""
    return "|".join(_stamp_value(t, c) for t, c in _stamp_sources(view_key))


# ---------------- ETag 指纹短缓存 ----------------
# view_key -> (expire_at, stamp, 依赖表名 frozenset)
# (table, col) -> (expire_at, value) —— 表级共享，跨 view_key 复用点查结果
_stamp_ttl_lock = threading.Lock()
_stamp_ttl_cache: Dict[str, tuple] = {}
_stamp_value_cache: Dict[tuple, tuple] = {}


def _stamp_tables(view_key: str) -> frozenset:
    return frozenset(t for t, _ in _stamp_sources(view_key))


def _drop_stamp_ttl(view_key: str) -> None:
    with _stamp_ttl_lock:
        _stamp_ttl_cache.pop(view_key, None)


def invalidate_stamp_cache(table: Optional[str] = None) -> int:
    """写操作后失效指纹短缓存；由 cloud_db.clear_cache(table=...) 调用。

    按依赖表精确清：抓 crawl_logs 不会把页面指纹打回源，写 stock_temp_indicators
    则只清 stock_temp。table 为空表示全清（手动强刷 / 口径变更）。
    """
    with _stamp_ttl_lock:
        if not table:
            n = len(_stamp_ttl_cache)
            _stamp_ttl_cache.clear()
            _stamp_value_cache.clear()
            return n
        victims = [k for k, item in _stamp_ttl_cache.items()
                   if table in item[2]]
        for k in victims:
            _stamp_ttl_cache.pop(k, None)
        for ck in [k for k in _stamp_value_cache if k[0] == table]:
            _stamp_value_cache.pop(ck, None)
        return len(victims)


def _read(view_key: str) -> Optional[Dict[str, Any]]:
    rows = _cdb.select(
        T_VIEW, columns="payload,source_stamp,built_at,schema_version",
        filters={"view_key": f"eq.{view_key}"}, limit=1,
        context="view_cache:read",
    )
    return rows[0].to_dict() if rows else None


def _write(view_key: str, payload: Any, stamp: str) -> None:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    # built_at 要显式写：upsert 的 resolution=merge-duplicates 只更新提供的列，
    # 依赖数据库 DEFAULT 的话重建后时间戳不会刷新，max_age 兜底会误判。
    _cdb.upsert(T_VIEW, [{
        "view_key": view_key,
        "payload": text,
        "source_stamp": stamp,
        "built_at": _utcnow_naive().isoformat(sep=" ", timespec="seconds"),
        "schema_version": SCHEMA_VERSION,
    }], on_conflict="view_key", context="view_cache:write")


def get_or_build(view_key: str, builder: Callable[[], Any],
                 *, max_age_hours: float = MAX_AGE_HOURS) -> Any:
    """命中快照则直接返回，否则调 builder() 现算并回填；异常一律降级。"""
    try:
        stamp = _stamp(view_key)
        row = _read(view_key)
        if row:
            built = _parse_dt(row.get("built_at"))
            fresh = (built is None
                     or built >= _utcnow_naive() - timedelta(hours=max_age_hours))
            if (fresh and row.get("schema_version") == SCHEMA_VERSION
                    and row.get("source_stamp") == stamp
                    and row.get("payload")):
                return json.loads(row["payload"])
        payload = builder()
        # 失败的响应不落快照，免得把错误页缓存 30 小时
        if isinstance(payload, dict) and payload.get("status") != "error":
            _write(view_key, payload, stamp)
            # 刚写入的 built_at 变了，别让 60s 内的 ETag 还停在旧指纹上
            _drop_stamp_ttl(view_key)
        return payload
    except Exception as exc:  # noqa: BLE001 —— 缓存层不能让整页 500
        logger.warning("[view_cache] %s 快照不可用，降级实时计算: %s", view_key, exc)
        return builder()


def peek_stamp(view_key: str) -> str:
    """给 ETag 用的轻量指纹：数据指纹 + 快照构建时间。

    只走 _stamp / _read 两次点查（多数会被 cloud_db 的进程内缓存命中），
    不跑 builder。结果在进程内留 60s，一次开页的多个接口/多个标签页共用；
    写操作会由 clear_cache 精确失效。异常返回空串，让 ETag 退化为「每次 200」。
    """
    now = time.time()
    with _stamp_ttl_lock:
        item = _stamp_ttl_cache.get(view_key)
        if item and item[0] > now:
            return item[1]
    try:
        row = _read(view_key)
        built = row.get("built_at") if row else None
        value = "%s|%s" % (_stamp(view_key), _parse_dt(built) or built or "")
    except Exception:  # noqa: BLE001
        return ""
    with _stamp_ttl_lock:
        _stamp_ttl_cache[view_key] = (
            now + STAMP_TTL_SECONDS, value, _stamp_tables(view_key))
    return value


def invalidate(view_key: Optional[str] = None) -> int:
    """手动失效（可选）。view_key 为空则清空全部快照，用于口径变更后强制重建。"""
    if not _cdb.cloud_db_configured():
        return 0
    filters = ({"view_key": f"eq.{view_key}"} if view_key
               else {"built_at": "gte.1970-01-01T00:00:00"})
    invalidate_stamp_cache()
    return _cdb.delete(T_VIEW, filters=filters, context="view_cache:invalidate")


def invalidate_prefix(prefix: str) -> int:
    """按前缀失效整组产物（如 ``a_share`` 会删掉 ``a_share`` 与 ``a_share:<since>``）。

    为什么要前缀版：/api/a-share 的 view_key 带 since 后缀（``a_share:``、
    ``a_share:2026-06-01``），``invalidate("a_share")`` 用的是 ``eq.`` 精确匹配，
    删不到带后缀的行。而这类页面的指纹只取来源表**最大日期**，补历史缺口或
    覆盖当日值都不改变最大日期 —— 不主动失效就会一直命中旧快照
    （2026-12-06 修复宽基 ETF 净流入后页面仍显示旧值即此因）。
    """
    if not _cdb.cloud_db_configured() or not prefix:
        return 0
    invalidate_stamp_cache()
    return _cdb.delete(T_VIEW, filters={"view_key": f"like.{prefix}*"},
                       context="view_cache:invalidate_prefix")


def flush() -> None:
    """刷新任务结束时兼容调用：只清指纹短缓存，不删云库产物行。

    重构后版本在这里全删产物行，导致冷启动无产物可恢复、被迫 builder 现算。
    恢复指纹策略后，写业务表时 clear_cache(table) 已按表精确清过指纹缓存，
    这里再全清一次只是兜底；产物行常驻，下次请求靠指纹比对自然失效重建。
    """
    invalidate_stamp_cache()
