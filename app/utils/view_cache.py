"""页面级产物层（bundle）：整页 JSON 常驻内存，稳态请求零云库往返。

2026-11-22 重构前
------------------
每个页面请求都要走：算数据指纹（对 ``updated_at`` / ``date`` 等**无索引**列发
``order by col desc limit 1``，库内是全表扫 + 排序）→ 点查 view_snapshots →
比对 ``source_stamp`` / ``schema_version`` / ``max_age`` → 命中才返回。为压住
这些点查又叠了双层 60s TTL 与按表精确失效回调。线上 crawl_logs 显示
**14 天 246 次 instance_boot（≈17.6 次/天）**，内存缓存刚预热就被回收，
冷路径反复做指纹点查 —— 降本机制自己变成了成本源。

重构后
------
把「什么时候算」从「每次请求判断」改成「数据变化时失效一次」：

1. 内存 ``_BUNDLES`` 存整页 payload，命中直接返回，**0 次云库往返**；
2. 任何业务表写入经 ``cloud_db.clear_cache(table)`` 回调到这里，按依赖表
   判定是否影响页面数据；影响则清内存 + bump per-key 版本号 + **一次**
   ``DELETE`` 清空 view_snapshots（同轮 5s 内合并，避免抓取期反复删）；
   写 ``crawl_logs`` 等无关表完全不触发，零额外开销；
3. 冷启动内存为空时，**1 次主键点查**读回产物行即可复用，不再算指纹；
4. ETag 由纯内存版本号生成，**0 次云库往返**。

于是指纹、双层 TTL、max_age 兜底、source_stamp 比对整体消失。云库里
view_snapshots 永远只存「数据未变时」的产物，冷启动读到的必然有效。

2026-11-22 二次重构（删页后收敛）
--------------------------------
下线「热度趋势 / 宏观趋势 / 指数预警」三页，view_key 7 -> 5：两个 series
批量扫历史表的接口整体删除（它们曾是云库扫行大户），剩余 5 页都只读各自
最新快照表。SCHEMA_VERSION 3 -> 4 让线上旧产物行一次性失效；历史表仍由
刷新 Worker 逐日写入供分位窗口使用，但不再进入任何页面读路径。

一致性
------
- 写业务表 → 内存清空 + 云库产物行清空 → 下次请求必然重建，不会读到旧值；
- 失败响应（status=error）不写产物，避免把错误页钉住；
- 任何异常降级回 builder()，页面绝不 500；
- 本地 SQLite 模式不依赖 view_snapshots，直接走 builder；
- SCHEMA_VERSION 仍作产物格式版本：改口径 +1 即可让旧行自动失效。
"""
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, FrozenSet, Optional, Set

from app import cloud_db as _cdb

logger = logging.getLogger(__name__)

T_VIEW = "view_snapshots"
SCHEMA_VERSION = 4  # 2026-11-22 二次重构：删掉两个趋势页产物，线上 v3 行一律失效
MAX_AGE_HOURS = 30  # 兼容旧签名保留；新实现靠「写后失效」保证新鲜度，不再用到

# 页面 -> 依赖的业务表。只用于判断「这次写要不要让产物失效」，
# **不再**对它们发任何指纹点查。
# 2026-11-22 二次重构：下线「热度趋势 / 宏观趋势 / 指数预警」三页后，
# 产物从 7 个 view_key 收敛到 5 个；两个 series 的批量历史表读取路径整体消失，
# 剩余页面都只读各自的最新快照表，依赖表也随之精简。
_STAMP_SOURCES: Dict[str, tuple] = {
    "stock_temp": (("stock_temp_indicators", "updated_at"),),
    "macro": (("macro_indicators", "updated_at"),),
    "a_share": (("market_prices", "date"),),
    "hotspot_trend": (("daily_hotspots", "updated_at"),),
    "theme_capital": (("theme_capital_snapshots", "updated_at"),),
}

_ALL_DEP_TABLES: FrozenSet[str] = frozenset(
    t for sources in _STAMP_SOURCES.values() for t, _ in sources
)
# 「删全表但带条件」用的哨兵：满足 cloud_db.delete() 必须带过滤条件的安全约束
_ALL_ROWS_FILTER = {"view_key": "neq.__bundle_never_matches__"}
# 抓取一轮会连写多张业务表，5 秒内合并成一次 DELETE
_FLUSH_WINDOW = 5.0

_lock = threading.RLock()
_BUNDLES: Dict[str, Any] = {}
_VERSIONS: Dict[str, int] = {}
_known_keys: Set[str] = set(_STAMP_SOURCES)
# 已失效但云库行还没被合并 DELETE 的 key。带此标记的 key 一律跳过云库恢复，
# 直接重算，避免「写后 5s 内首个请求」读到还没删掉的旧产物。
_invalidated: Set[str] = set()
_last_cloud_flush = 0.0
_cloud_dirty = False


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _base(view_key: str) -> str:
    return view_key.split(":", 1)[0]


def _deps(view_key: str) -> FrozenSet[str]:
    return frozenset(t for t, _ in _STAMP_SOURCES.get(_base(view_key), ()))


def _flush_cloud(force: bool = False) -> None:
    """清掉云库里的产物行；同轮多次业务写合并成一次 DELETE。"""
    global _last_cloud_flush, _cloud_dirty
    now = time.time()
    with _lock:
        if not _cloud_dirty:
            return
        if not force and now - _last_cloud_flush < _FLUSH_WINDOW:
            return
        _cloud_dirty = False
        _last_cloud_flush = now
    if not _cdb.cloud_db_configured():
        return
    try:
        # representation=False：不回传整批行，省数据库 CPU 与流量
        _cdb.delete(T_VIEW, filters=dict(_ALL_ROWS_FILTER),
                    representation=False, context="bundle:flush")
    except Exception as exc:  # noqa: BLE001 —— 缓存清理失败不能影响写操作
        logger.debug("[bundle] 清理云库产物失败: %s", exc)


def invalidate_stamp_cache(table: Optional[str] = None) -> int:
    """写操作后失效产物；由 ``cloud_db.clear_cache(table=...)`` 回调。

    - ``table`` 不在任何页面依赖表里（如 crawl_logs、view_snapshots）→ 直接返回，
      不产生任何额外请求，也不会递归；
    - ``table=None``（手动强刷）→ 全失效；
    - 清内存 + bump ETag 版本 + 标记云库待清（同轮合并成一次 DELETE）。
    """
    if table == T_VIEW:
        return 0
    if table is not None and table not in _ALL_DEP_TABLES:
        return 0
    with _lock:
        # 按依赖表精确清：写 market_prices 只失效 a_share，不会把 macro /
        # stock_temp 这些没变的页面一起打回源（早间行情轮写这张表很频繁）。
        victims = (list(_known_keys) if table is None
                   else [k for k in _known_keys if table in _deps(k)])
        for k in victims:
            _BUNDLES.pop(k, None)
            _VERSIONS[k] = _VERSIONS.get(k, 0) + 1
            _invalidated.add(k)
        global _cloud_dirty
        _cloud_dirty = True
    _flush_cloud()
    return len(victims)


def _read(view_key: str) -> Optional[Dict[str, Any]]:
    rows = _cdb.select(
        T_VIEW, columns="payload,schema_version",
        filters={"view_key": f"eq.{view_key}"}, limit=1,
        context="bundle:read",
    )
    return rows[0].to_dict() if rows else None


def _write(view_key: str, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    _cdb.upsert(T_VIEW, [{
        "view_key": view_key,
        "payload": text,
        "source_stamp": "",
        "built_at": _utcnow_naive().isoformat(sep=" ", timespec="seconds"),
        "schema_version": SCHEMA_VERSION,
    }], on_conflict="view_key", context="bundle:write")


def get_or_build(view_key: str, builder: Callable[[], Any],
                 *, max_age_hours: float = MAX_AGE_HOURS) -> Any:
    """命中内存产物则直接返回，否则先点查云库、再降级 builder() 现算。"""
    with _lock:
        _known_keys.add(view_key)
        if view_key in _BUNDLES:
            return _BUNDLES[view_key]
        # 数据刚变过：云库里的产物行可能还在等合并删除，绝不能拿它恢复
        invalidated = view_key in _invalidated

    if not _cdb.cloud_db_configured():
        return builder()

    if not invalidated:
        try:
            _flush_cloud()
            row = _read(view_key)
            if row and row.get("schema_version") == SCHEMA_VERSION and row.get("payload"):
                payload = json.loads(row["payload"])
                with _lock:
                    _BUNDLES[view_key] = payload
                return payload
        except Exception as exc:  # noqa: BLE001 —— 产物层不能让整页 500
            logger.warning("[bundle] %s 产物不可用，降级实时计算: %s", view_key, exc)

    payload = builder()
    # 失败响应不落产物，免得把错误页钉在内存/云库里；失效标记保留，下次继续重算
    if isinstance(payload, dict) and payload.get("status") == "error":
        return payload
    try:
        _write(view_key, payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[bundle] %s 产物落库失败（内存仍可用）: %s", view_key, exc)
    with _lock:
        _BUNDLES[view_key] = payload
        _invalidated.discard(view_key)
    return payload


def peek_stamp(view_key: str) -> str:
    """给 ETag 用的纯内存版本号：0 次云库往返、0 次点查。

    写业务表时 ``invalidate_stamp_cache`` 会 bump 版本，抓取后 ETag 必然变化，
    不会把旧页面钉在 304 里。
    """
    with _lock:
        return "%s.%s" % (SCHEMA_VERSION, _VERSIONS.get(view_key, 0))


def invalidate(view_key: Optional[str] = None) -> int:
    """手动失效（可选）。view_key 为空则清空全部产物，用于口径变更后强制重建。"""
    with _lock:
        victims = ([view_key] if view_key else list(_known_keys))
        for k in victims:
            _BUNDLES.pop(k, None)
            _VERSIONS[k] = _VERSIONS.get(k, 0) + 1
            _invalidated.add(k)
        global _cloud_dirty
        _cloud_dirty = True
    _flush_cloud(force=True)
    return len(victims)


def flush() -> None:
    """刷新任务结束时调用：**无条件**清空云库产物行。

    刷新轮的语义就是「本轮所有页面数据都失效」；无条件清能保证下一次冷启动
    绝不会读到刷新前的旧快照。内存产物在写业务表时已精确失效，页面不受影响。
    """
    global _cloud_dirty
    with _lock:
        _cloud_dirty = True
    _flush_cloud(force=True)


def stats() -> Dict[str, Any]:
    """诊断用：内存产物数量与版本。"""
    with _lock:
        return {
            "schema_version": SCHEMA_VERSION,
            "bundles": len(_BUNDLES),
            "keys": sorted(_BUNDLES),
            "versions": dict(_VERSIONS),
            "invalidated": sorted(_invalidated),
            "cloud_dirty": _cloud_dirty,
        }
