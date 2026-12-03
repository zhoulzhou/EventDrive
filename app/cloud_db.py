"""云数据库（PostgREST）数据访问层。

背景
----
WorkBuddy 云数据库对外只暴露 PostgREST REST 接口（`/.cloud/database/rest/**`）。
本项目原本用 SQLAlchemy + SQLite，云沙箱无持久磁盘，重启即丢库；改接云库后
需要一套能替代 ORM 的访问实现。

鉴权要点（踩过坑，勿改）
------------------------
必须用 header ``x-wb-webapp-access-key`` 携带 publishableKey。
用 ``apikey`` 或 ``Authorization: Bearer`` 都会被网关拒绝，返回
``401 invalid_client``（网关层拒绝，尚未到数据库，与权限无关）。

设计取舍
--------
1. **保持 crud 层的返回契约**：现有 crud 函数返回的是 ORM 实例，调用方按
   ``row.key`` / ``row.value`` / ``row.detail`` 取属性。这里用轻量 ``Row``
   （属性访问 + 可下标）模拟同等接口，**上层调用方一行都不用改**。
2. **失败不抛到页面**：云库抖动不应让整页500。读失败返回空集并记日志，
   写失败返回计数 0，由页面显示「数据不足」。
3. **按需启用**：仅当配置了 ``CLOUD_DB_ENABLED`` / ``CLOUD_DB_ENDPOINT`` /
   ``CLOUD_DB_KEY`` 时才切到云库；否则沿用 SQLite（本地开发零依赖）。

启用方式（环境变量）
--------------------
    CLOUD_DB_ENABLED=true
    CLOUD_DB_ENDPOINT=https://<app-domain>
    CLOUD_DB_KEY=wbpk_xxx
"""
import logging
import os
import sys
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# PostgREST 数据面前缀
REST_PREFIX = "/.cloud/database/rest"

# 认证 header 名 —— 必须是这个，apikey / Authorization 都会被拒
ACCESS_KEY_HEADER = "x-wb-webapp-access-key"

# 内部用连接池复用的客户端
_client: Optional[httpx.Client] = None

# 单次批量插入的分片大小（实测 1000 行一次请求可过，留余量）
_INSERT_CHUNK = 500


class CloudDBError(RuntimeError):
    """云数据库访问失败（网络、鉴权、权限、语法等）。"""


# 时间列名：PostgREST 返回 ISO 字符串（'2026-10-17T16:07:24.97965'），
# 而 SQLite 的 SQLAlchemy 返回 datetime 对象。页面层（_data_written_at / _local_str）
# 会直接对 updated_at 做减法和 astimezone，两种类型混用会崩。
# 这里统一在 Row 构造时把时间列还原成 **naive datetime（UTC）**，
# 与 SQLite 侧 server_default=func.now()（UTC naive）保持同一基准。
DATETIME_COLUMNS = frozenset({
    "created_at", "updated_at", "fetched_at", "crawl_time", "publish_time",
})


def _coerce_datetimes(data: Dict[str, Any]) -> Dict[str, Any]:
    """把 ISO 时间字符串转成 naive datetime（UTC）。无法解析则原样保留。"""
    from datetime import datetime as _dt

    for col in DATETIME_COLUMNS:
        val = data.get(col)
        if not isinstance(val, str) or not val:
            continue
        text = val.strip().replace(" ", "T", 1) if "T" not in val else val
        if text.endswith("Z"):
            text = text[:-1]
        try:
            parsed = _dt.fromisoformat(text)
        except ValueError:
            continue
        # 统一成 UTC naive：带时区的先转UTC 再去掉 tzinfo
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(_dt.now().astimezone().tzinfo).replace(tzinfo=None)
        data[col] = parsed
    return data


class Row:
    """轻量行对象：同时支持属性访问与下标访问，模拟 ORM 实例。

    现有 crud 层把ORM 实例传给上层（如``stock_temp.py`` 里读 ``row.value``、
    ``row.detail``、``row.updated_at``），这里保持同样的访问方式，调用方无需改动。

    时间列会被归一化成 naive datetime，避免上层拿到 ISO 字符串后做减法/时区转换时报错。
    """

    __slots__ = ("_data",)

    def __init__(self, data: Optional[Dict[str, Any]] = None):
        object.__setattr__(self, "_data", _coerce_datetimes(dict(data or {})))

    def __getattr__(self, name: str) -> Any:
        # 仅在属性确实不存在时走这里；正常命中走 __slots__ 之外的 dict 查找
        return self._data.get(name)

    def __getitem__(self, name: str) -> Any:
        return self._data[name]

    def get(self, name: str, default: Any = None) -> Any:
        return self._data.get(name, default)

    def keys(self):
        return self._data.keys()

    def items(self):
        return self._data.items()

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._data)

    def __repr__(self) -> str:
        preview = dict(list(self._data.items())[:4])
        return f"<Row {preview}>"

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, Row):
            return self._data == other._data
        return NotImplemented

    def __hash__(self) -> int:
        return hash(tuple(sorted((k, str(v)) for k, v in self._data.items())))


# ================================================================ 配置与开关

def _is_cloud_sandbox() -> bool:
    """是否运行在云沙箱里（判定依据与 run_server.py 一致：平台注入 PORT）。

    为什么不用「.env 里有没有 CLOUD_DB_ENABLED」来判断：
    **发布工具按目录整体打包，.gitignore 拦不住 .env** —— 本地为了走 SQLite
    写的 `.env`（CLOUD_DB_ENABLED=false）会一起进沙箱，把云库配置覆盖掉，
    线上就静默退回本地 SQLite（数据重启即丢，且很难察觉）。
    所以云沙箱一律以 publicConfig 缺省值连云库，.env 只在本地开发时起作用。
    """
    return bool(os.getenv("PORT"))


def cloud_db_configured() -> bool:
    """是否启用云数据库。

    规则：
    - 云沙箱（有 PORT 注入）：只要 publicConfig 的endpoint / key 齐备就启用，
      **完全不看 CLOUD_DB_ENABLED** —— 该开关可能被一起打包进来的 .env 覆盖
      （发布工具按目录整体打包，.gitignore 拦不住 .env）。
    - 本地：需显式 CLOUD_DB_ENABLED=true 才启用，否则继续用 SQLite
      （本地开发零依赖、离线可调试）。
    """
    if not (settings.CLOUD_DB_ENDPOINT and settings.CLOUD_DB_KEY):
        return False
    if _is_cloud_sandbox():
        return True
    # 本地：读 settings（load_dotenv(override=True) 已把 .env 合并进来），
    # 不直接读 os.getenv —— 否则 .env 里的 false 会漏掉。
    return bool(settings.CLOUD_DB_ENABLED)


def _endpoint() -> str:
    return settings.CLOUD_DB_ENDPOINT.rstrip("/")


def _client_instance() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(
            base_url=_endpoint(),
            headers={
                ACCESS_KEY_HEADER: settings.CLOUD_DB_KEY,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(30.0, connect=10.0),
            # 重试仅覆盖连接类错误，不重试 4xx（重复写风险）
            transport=httpx.HTTPTransport(retries=2),
        )
    return _client


def close_client() -> None:
    """关闭底层连接池（进程退出 / 测试收尾用）。"""
    global _client
    if _client is not None:
        try:
            _client.close()
        except Exception:
            pass
        _client = None


# ================================================================ 读缓存
#
# 为什么要这一层
# --------------
# 云库单次往返 0.25~0.9 秒（网关 + 库侧开销；TCP 建连只占 50ms，慢在服务端）。
# 而本应用的数据是「每天批量更新一次」：10:45 抓市场行情、21:34 收盘轮刷新指标。
# 于是同一份数据被反复读上千次，每次都付一次完整往返 —— 实测新闻列表一个请求
# 要分 6 页拉完 5907 行（2.8s），宏观页一个请求把 macro_indicators 查了 5 遍。
#
# 这一层做两件事：
#   1. **请求内去重**：同一请求里多次查同一张表/同一条件，第二次起零往返；
#   2. **跨请求缓存**：数据日更，重复打开页面不必反复取。
#
# 一致性（2026-11-15 阶段 B）
# --------------------------
# **写操作成功后按表失效**（只清该表的条目）。抓取时频繁写 crawl_logs 不再把
# news / macro_indicators 等无关页一起打回源；写哪张表，下次读哪张表才回源。
# TTL 自然过期后走 SWR：先返旧值、后台单线程刷新；这段窗口内没有任何写操作，
# 数据不可能变，所以不会读到脏值。并发回源由 single-flight 合并成一次。
#
# 为什么不缓存到内存里的 Row 对象：Row 会被调用方原地修改（如补字段），
# 缓存字节流、每次重新解析成新 Row，能避免调用方互相污染。

_CACHE_MAX_ENTRIES = 512
_CACHE_MAX_ITEM_BYTES = 2 * 1024 * 1024      # 单条上限：大响应不值得占内存
_CACHE_MAX_BYTES = 32 * 1024 * 1024          # 总量上限（沙箱内存有限，留足余量）
_cache: "OrderedDict[str, Tuple[float, int, bytes, Dict[str, str]]]" = OrderedDict()
_cache_bytes = 0
_cache_stat = {"hit": 0, "miss": 0, "invalidate": 0,
               "stale": 0, "merged": 0, "refresh": 0}
_cache_lock = threading.Lock()

# single-flight：同一个缓存 key 只允许一个线程真正回源，其余等待结果。
# 沙箱回收后冷启动会有多个页面同时打进来，没有这层就是 N 次重复查询。
_inflight: Dict[str, threading.Event] = {}
_inflight_lock = threading.Lock()


def _cache_ttl() -> float:
    """读缓存有效期（秒）。0 表示关闭。每次读配置，便于测试时临时改。"""
    try:
        return float(getattr(settings, "CLOUD_DB_CACHE_TTL", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _cache_key(path: str, params: Optional[Dict[str, Any]]) -> str:
    if not params:
        return path
    items = sorted((str(k), str(v)) for k, v in params.items())
    return path + "?" + "&".join(f"{k}={v}" for k, v in items)


def _path_table(path: str) -> str:
    """从 REST 路径里取表名：'/news|count=exact' → 'news'。"""
    return path.lstrip("/").split("?", 1)[0].split("|", 1)[0].split("/", 1)[0]


def _entry_table(key: str) -> str:
    return _path_table(key.split("?", 1)[0])


def clear_cache(table: Optional[str] = None) -> None:
    """写操作后失效缓存。

    传 table 时**只清该表**的条目：抓取时频繁写 crawl_logs 不再把 news /
    macro_indicators 等无关页的缓存一起打回源。不带参数仍是整体失效（手动强刷用）。
    """
    global _cache_bytes
    with _cache_lock:
        if table:
            victims = [k for k in _cache if _entry_table(k) == table]
            for k in victims:
                item = _cache.pop(k, None)
                if item is not None:
                    _cache_bytes -= len(item[2])
        else:
            _cache.clear()
            _cache_bytes = 0
        _cache_stat["invalidate"] += 1

    # 同步失效 view_cache 的 ETag 指纹短缓存（按依赖表精确清）。
    # 只处理已加载的模块，避免 import 环：view_cache 顶部 import 了 cloud_db；
    # 模块没加载说明还没有任何指纹缓存，无需处理。
    _vc = sys.modules.get("app.utils.view_cache")
    if _vc is not None:
        try:
            _vc.invalidate_stamp_cache(table)
        except Exception as exc:  # noqa: BLE001 —— 缓存失效不能让写操作失败
            logger.debug("[cache] 指纹短缓存失效失败: %s", exc)


def cache_stats() -> Dict[str, Any]:
    """缓存命中情况，用于排查「页面为什么还慢」。"""
    with _cache_lock, _inflight_lock:
        return {
            "ttl": _cache_ttl(),
            "entries": len(_cache),
            "bytes": _cache_bytes,
            "inflight": len(_inflight),
            **_cache_stat,
        }


def _cache_get(key: str) -> Tuple[Optional[Tuple[int, bytes, Dict[str, str]]], bool]:
    """返回 (缓存项, 是否为过期旧值)。

    过期后不立刻删：在 SWR 窗口（再一个 TTL）内先把旧值给用户，后台异步刷新。
    数据真变了会有写操作触发 clear_cache(table=...) 直接删条目，不会走 SWR，
    所以「先返旧值」只发生在没有任何写操作、数据不可能变的场景。
    """
    global _cache_bytes
    ttl = _cache_ttl()
    if ttl <= 0:
        return None, False
    now = time.time()
    with _cache_lock:
        item = _cache.get(key)
        if item is None:
            _cache_stat["miss"] += 1
            return None, False
        expire_at, status, body, headers = item
        cached = (status, body, headers)
        if expire_at > now:
            _cache.move_to_end(key)          # LRU：命中的挪到队尾
            _cache_stat["hit"] += 1
            return cached, False
        if now - expire_at <= ttl:
            _cache_stat["stale"] += 1
            return cached, True
        _cache.pop(key, None)
        _cache_bytes -= len(body)
        _cache_stat["miss"] += 1
        return None, False


def _cache_put(key: str, status: int, body: bytes, headers: Dict[str, str]) -> None:
    global _cache_bytes
    ttl = _cache_ttl()
    if ttl <= 0 or status != 200 or not body:
        return
    if len(body) > _CACHE_MAX_ITEM_BYTES:
        return
    expire_at = time.time() + ttl
    with _cache_lock:
        old = _cache.pop(key, None)
        if old is not None:
            _cache_bytes -= len(old[2])
        _cache[key] = (expire_at, status, body, headers)
        _cache_bytes += len(body)
        # 淘汰：条目数超限或总量超限，从最旧的开始丢
        while _cache and (len(_cache) > _CACHE_MAX_ENTRIES
                          or _cache_bytes > _CACHE_MAX_BYTES):
            _, (_, _, dropped, _) = _cache.popitem(last=False)
            _cache_bytes -= len(dropped)


# ================================================================ 请求封装

def _keep_headers(resp: httpx.Response) -> Dict[str, str]:
    """只留调用方用得上的头（content-type 决定 .json() 的解析方式）。"""
    return {k: v for k, v in resp.headers.items()
            if k.lower() in ("content-type", "content-range")}


def _from_cache(item: Tuple[int, bytes, Dict[str, str]]) -> httpx.Response:
    status, body, headers = item
    return httpx.Response(status_code=status, content=body, headers=headers)


def _send(method: str, path: str, *, params=None, json_body=None,
          prefer: Optional[str] = None) -> httpx.Response:
    """真正发一次请求（不含缓存逻辑），供 _request 与 SWR 后台线程共用。"""
    headers = {"Prefer": prefer} if prefer else None
    try:
        resp = _client_instance().request(
            method, f"{REST_PREFIX}{path}", params=params,
            json=json_body, headers=headers,
        )
    except httpx.HTTPError as e:
        raise CloudDBError(f"云数据库请求失败: {method} {path}: {e}") from e
    if resp.status_code >= 400:
        raise CloudDBError(
            f"云数据库返回 {resp.status_code}: {method} {path}: {resp.text[:300]}"
        )
    return resp


def _spawn_refresh(key: str, path: str, params, prefer) -> None:
    """SWR：同 key 只起一个后台刷新线程，用户不等回源。"""
    with _inflight_lock:
        if key in _inflight:
            return
        event = threading.Event()
        _inflight[key] = event

    def worker():
        try:
            resp = _send("GET", path, params=params, prefer=prefer)
            if resp.status_code == 200:
                _cache_put(key, 200, resp.content, _keep_headers(resp))
            _cache_stat["refresh"] += 1
        except Exception as exc:  # noqa: BLE001 —— 后台刷新失败不影响用户
            logger.debug("[cloud_db] SWR 刷新失败 %s: %s", key, exc)
        finally:
            with _inflight_lock:
                _inflight.pop(key, None)
            event.set()

    threading.Thread(target=worker, daemon=True, name="cdb-swr").start()


def _single_flight(key: str, fetch) -> httpx.Response:
    """未命中时合并并发回源：第一个线程执行，其余等结果后读缓存。"""
    with _inflight_lock:
        event = _inflight.get(key)
        leader = event is None
        if leader:
            event = threading.Event()
            _inflight[key] = event
    if not leader:
        _cache_stat["merged"] += 1
        event.wait(timeout=10)
        cached, _ = _cache_get(key)
        if cached is not None:
            return _from_cache(cached)
        return fetch()
    try:
        return fetch()
    finally:
        with _inflight_lock:
            _inflight.pop(key, None)
        event.set()


def _request(method: str, path: str, *, params: Optional[Dict[str, Any]] = None,
             json_body: Any = None, prefer: Optional[str] = None
             ) -> httpx.Response:
    """发一次请求（GET 走读缓存）；非 2xx 抛 CloudDBError（带状态码与响应片段便于定位）。"""
    # 写成功 → 只清这张表的缓存：宁可多回源，也不能让页面看到写之前的旧值
    if method.upper() != "GET":
        resp = _send(method, path, params=params, json_body=json_body, prefer=prefer)
        clear_cache(table=_path_table(path))
        return resp

    # Prefer 会改变响应语义（如 count=exact 返回总数而非数据行），
    # 必须参与缓存 key，否则计数请求会命中同参数普通查询的缓存。
    key = _cache_key(f"{path}|{prefer}" if prefer else path, params)

    cached, stale = _cache_get(key)
    if cached is not None:
        if stale:
            _spawn_refresh(key, path, params, prefer)
        return _from_cache(cached)

    def fetch():
        resp = _send("GET", path, params=params, prefer=prefer)
        if resp.status_code == 200:
            _cache_put(key, 200, resp.content, _keep_headers(resp))
        return resp

    return _single_flight(key, fetch)


def _safe(method: str, path: str, *, default: Any = None,
          params: Optional[Dict[str, Any]] = None,
          json_body: Any = None, prefer: Optional[str] = None,
          context: str = "") -> Any:
    """包一层容错：失败时记录日志并返回默认值，避免整页500。"""
    try:
        return _request(method, path, params=params, json_body=json_body, prefer=prefer)
    except CloudDBError as e:
        logger.warning("[cloud_db] %s%s 失败: %s", context or path, "", e)
        return default


# ================================================================ 查询

def _dt_filter(dt) -> str:
    """把 datetime 转成 PostgREST 的 gte./lt.过滤表达式。

    库里时间列是 ``TIMESTAMP WITHOUT TIME ZONE``，写入的是 **naive UTC**，
    所以这里也输出不带时区的 ISO 串（``2026-10-18T09:00:00``）。
    """
    from datetime import date as _date

    if isinstance(dt, _date) and not hasattr(dt, "hour"):
        return dt.isoformat()
    return dt.isoformat(sep="T", timespec="seconds")


def select(table: str, *, columns: str = "*", filters: Optional[Dict[str, Any]] = None,
           order: Optional[str] = None, desc_order: bool = False,
           limit: Optional[int] = None, offset: Optional[int] = None,
           context: str = "") -> List[Row]:
    """查多行。

    filters 用 PostgREST 语法：``{"key": "eq.dr007"}``；值为 None 表示
    ``key=is.null``。order 形如 ``"as_of.desc,id.desc"``。
    """
    params: Dict[str, Any] = {"select": columns}
    for k, v in (filters or {}).items():
        params[k] = "is.null" if v is None else v
    if order:
        params["order"] = order
    if limit is not None:
        params["limit"] = limit
    if offset is not None:
        params["offset"] = offset

    resp = _safe("GET", f"/{table}", default=None, params=params, context=context)
    if resp is None:
        return []
    try:
        data = resp.json()
    except ValueError:
        logger.warning("[cloud_db] %s 响应非 JSON", table)
        return []
    if not isinstance(data, list):
        return []
    return [Row(item) for item in data]


def select_one(table: str, *, columns: str = "*", filters: Optional[Dict[str, Any]] = None,
               order: Optional[str] = None, context: str = "") -> Optional[Row]:
    """查单行（取第一条）。查不到返回 None。"""
    rows = select(table, columns=columns, filters=filters, order=order,
                  limit=1, context=context)
    return rows[0] if rows else None


# 网关硬限制：单次响应最多 1000 行（实测 limit=5000/10000 也只返回 1000），
# 且 Content-Range 恒为 */* 拿不到真实总数。所有「要全量」的读操作必须分页取。
MAX_PAGE_ROWS = 1000


def select_all(table: str, *, columns: str = "*",
               filters: Optional[Dict[str, Any]] = None, order: Optional[str] = None,
               max_rows: int = 50000, context: str = "") -> List[Row]:
    """分页取全量行（绕过网关单次 1000 行的硬限制）。

    max_rows 是安全阀，避免误调用把整张大表拉进内存。
    """
    out: List[Row] = []
    offset = 0
    while offset < max_rows:
        batch = select(table, columns=columns, filters=filters, order=order,
                       limit=MAX_PAGE_ROWS, offset=offset,
                       context=f"{context}:paging" if context else "select_all")
        if not batch:
            break
        out.extend(batch)
        if len(batch) < MAX_PAGE_ROWS:
            break
        offset += MAX_PAGE_ROWS
    return out


def count(table: str, *, filters: Optional[Dict[str, Any]] = None,
          context: str = "") -> int:
    """统计行数：单次请求从 ``Content-Range`` 读总数，不再分页拉全表。

    旧实现是 ``select_all(columns="id", max_rows=200000)``——把整表 id 分页
    拉回内存再 ``len()``。刷新时判断「历史期数够不够」会反复调用，等于每次
    都把表全扫一遍并付 N 次往返，是云数据库 CPU 用量的主要来源之一。

    2026-11-15 实测本应用网关已支持 PostgREST 计数：
      ``GET ?select=id&limit=0`` + ``Prefer: count=exact`` → 206
      ``Content-Range: */2967``；带过滤 → ``0-0/163``。
    旧注释「Content-Range 恒为 */* 不可靠」已过时，但保留降级路径：
    万一平台变更拿不到总数，退回分页计数，绝不返回误导性的 0。
    """
    params: Dict[str, Any] = {"select": "id", "limit": 0}
    for k, v in (filters or {}).items():
        params[k] = "is.null" if v is None else v
    resp = _safe("GET", f"/{table}", default=None, params=params,
                 prefer="count=exact", context=context or f"count:{table}")
    if resp is not None:
        content_range = resp.headers.get("content-range", "") or ""
        total = content_range.rsplit("/", 1)[-1].strip() if "/" in content_range else ""
        if total.isdigit():
            return int(total)
        logger.warning("[cloud_db] %s 未返回可靠 Content-Range(%r)，降级分页计数",
                       table, content_range)
    rows = select_all(table, columns="id", filters=filters, max_rows=200000,
                      context=context or f"count:{table}")
    return len(rows)


# ================================================================ 写入

def insert(table: str, rows: Sequence[Dict[str, Any]], *, context: str = "") -> int:
    """插入若干行，返回成功条数（失败返回 0，不抛）。

    大表迁移时单次可能上千行，按 ``_INSERT_CHUNK`` 分片提交，
    避免单个请求体过大被网关拒绝（实测 1000 行一次可过，留足余量）。
    """
    payload = _uniform_keys([dict(r) for r in rows if r])
    if not payload:
        return 0
    total = 0
    for i in range(0, len(payload), _INSERT_CHUNK):
        chunk = payload[i:i + _INSERT_CHUNK]
        resp = _safe("POST", f"/{table}", default=None, json_body=chunk,
                     prefer="return=minimal", context=context)
        if resp is None:
            break
        total += len(chunk)
    return total


def select_or(table: str, *, or_filter: str, columns: str = "*",
              order: Optional[str] = None, desc_order: bool = False,
              limit: Optional[int] = None, offset: Optional[int] = None,
              context: str = "") -> List[Row]:
    """带 OR 组合条件的查询（PostgREST 的 ``or=(...)`` 语法）。

    新闻页的关键词搜索是「标题含关键词 **或** 正文含关键词」，
    对应 ``or=(title.like.*kw*,content.like.*kw*)``。
    """
    params: Dict[str, Any] = {"select": columns, "or": or_filter}
    if order:
        params["order"] = order
    if limit is not None:
        params["limit"] = limit
    if offset is not None:
        params["offset"] = offset
    resp = _safe("GET", f"/{table}", default=None, params=params, context=context)
    if resp is None:
        return []
    try:
        data = resp.json()
    except ValueError:
        return []
    return [Row(item) for item in data if isinstance(item, dict)]


def _uniform_keys(payload: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把一批行的 key 集合补齐成一致（PostgREST 硬要求）。

    批量 upsert/insert 时，若各行字段不全相同（如按日期聚合后某天只有 1 个指标列），
    PostgREST 会报 ``PGRST102 All object keys must match``。
    这里取所有行的 key 并集，缺失的补None —— 语义上等价：
    「没提供这个列」与「显式置空」对 upsert 是一样的。
    """
    if len(payload) < 2:
        return payload
    keys: List[str] = []
    seen = set()
    for row in payload:
        for k in row:
            if k not in seen:
                seen.add(k)
                keys.append(k)
    return [{k: row.get(k) for k in keys} for row in payload]


def upsert(table: str, rows: Sequence[Dict[str, Any]], *, on_conflict: str,
           context: str = "") -> List[Row]:
    """按唯一键 upsert：命中冲突则更新为新值，返回落库后的行。

    on_conflict 是逗号分隔的冲突列，如 ``"key"`` 或 ``"stock_code,report_date"``。
    依赖唯一约束（UNIQUE / CONSTRAINT ... UNIQUE）存在。
    """
    payload = _uniform_keys([dict(r) for r in rows if r])
    if not payload:
        return []
    resp = _safe(
        "POST", f"/{table}", params={"on_conflict": on_conflict},
        default=None, json_body=payload,
        prefer="resolution=merge-duplicates,return=representation",
        context=context,
    )
    if resp is None:
        return []
    try:
        data = resp.json()
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [Row(item) for item in data if isinstance(item, dict)]


def delete(table: str, *, filters: Optional[Dict[str, Any]] = None,
           context: str = "", representation: bool = True) -> int:
    """按条件删除，返回受影响行数。**filters 为空会拒绝执行**，防误删全表。

    ``representation=False`` 用 ``return=minimal``：批量删除时不再把整批行
    的 JSON 回传（龙虎榜单日席位可达数千行，回传本身要耗数据库 CPU 与流量），
    此时返回值恒为 0；需要精确计数请先调用 ``count()``（单次 count=exact）。
    """
    if not filters:
        logger.error("[cloud_db] 拒绝无条件的 DELETE: %s", table)
        return 0
    params = {k: ("is.null" if v is None else v) for k, v in filters.items()}
    prefer = "return=representation" if representation else "return=minimal"
    resp = _safe("DELETE", f"/{table}", default=None, params=params,
                 prefer=prefer, context=context)
    if resp is None or not representation:
        return 0
    try:
        data = resp.json()
    except ValueError:
        return 0
    return len(data) if isinstance(data, list) else 0


# ================================================================ 业务封装

def fetch_snapshot(table: str) -> List[Row]:
    """取「最新快照」表的全部行（按 key 索引由调用方做）。"""
    return select(table, order="key.asc", context="fetch_snapshot:" + table)


def fetch_history_series(table: str, keys: Iterable[str], per_key_limit: int = 3000,
                         fetch_all: bool = False) -> Dict[str, List[Row]]:
    """按 key 取历史序列，返回「时间正序」的结果（与原 ORM 实现口径一致）。

    注意：按 as_of（数据日期）排序而非 id —— 回溯补齐前行 id 可能很小，
    按id 排会让折线图乱序。

    fetch_all=True 时不截断（供 upsert_history 做全量判重使用）。
    """
    keys = [k for k in keys if k]
    result: Dict[str, List[Row]] = {k: [] for k in keys}
    if not keys:
        return result

    # 一次查全部（PostgREST 支持 in 过滤），避免每 key 一次往返
    filters = {"key": "in.(" + ",".join(keys) + ")"}
    order = "key.asc,as_of.desc,id.desc"
    if fetch_all:
        # 判重必须拿到完整序列：单次 GET 会被网关截断到 1000 行，而
        # macro_indicator_history 已超过这个数，漏判会让同 (key, as_of)
        # 被重复插入（多一次写远比多一次读贵）。页面读曲线仍走单次 select。
        rows = select_all(table, filters=filters, order=order,
                          max_rows=50000,
                          context="fetch_history_series:" + table)
    else:
        rows = select(table, filters=filters, order=order,
                      context="fetch_history_series:" + table)
    buckets: Dict[str, List[Row]] = {k: [] for k in keys}
    for row in rows:
        k = row["key"]
        if k in buckets:
            buckets[k].append(row)

    for k in keys:
        seq = buckets[k] if fetch_all else buckets[k][:per_key_limit]
        seq.reverse()  # 转成时间正序
        result[k] = seq
    return result


def upsert_history(table: str, records: Sequence[Dict[str, Any]], *,
                   context: str = "") -> Dict[str, int]:
    """历史表按 (key, as_of) 写入，返回 {"added", "updated"}。

    语义与原 `_bulk_upsert_history` 严格一致：
    - 该 (key, as_of) 不存在 → 新增
    - 已存在且数值相同 → 跳过（不计入 updated）
    - 已存在但数值不同 → 就地修正

    2026-11-22 重构：旧实现为了判重调 ``fetch_history_series(fetch_all=True)``
    —— ``select_all(max_rows=50000)`` 按 key 把整张历史表分页拉回，只为在
    Python 里比对几十行；修正再走 ``_update_by_id`` 逐行 PATCH。这是每日
    刷新最大的一笔扫描开销（macro_indicator_history 已 1064 行、需翻页）。
    现在改成：
      1) 一次**精确**查询，只取本次涉及的 (key, as_of)（有 (key,as_of) 索引，
         通常几十行、1 次往返）；
      2) 一次批量 ``on_conflict=key,as_of`` upsert（需线上建好唯一约束）；
      3) 若线上尚未建唯一约束，PostgREST 会拒绝 on_conflict，`upsert()` 返回
         空列表，自动降级回「insert + 按 id PATCH」，行为与旧版完全一致。
    因此本改动在 DDL 执行前后都安全，只是执行后少掉逐行 PATCH。
    """
    records = [r for r in records if r]
    if not records:
        return {"added": 0, "updated": 0}

    # 同批次内重复的 (key, as_of)：后写的覆盖先写的（与 SQLite 侧一致）。
    # 必须 dict(rec) 拷贝，否则 uniq 里存的是 seen 的别名，update 会连带改动。
    seen: Dict[Tuple[str, Optional[str]], Dict[str, Any]] = {}
    order: List[Tuple[str, Optional[str]]] = []
    for rec in records:
        pair = (rec["key"], rec.get("as_of"))
        if pair not in seen:
            order.append(pair)
            seen[pair] = dict(rec)
        else:
            seen[pair].update({k: v for k, v in rec.items() if k != "fetched_at"})
    uniq = [seen[p] for p in order]

    keys = sorted({str(r["key"]) for r in uniq})
    asofs = sorted({str(r.get("as_of")) for r in uniq if r.get("as_of")})
    filters: Dict[str, Any] = {"key": "in.(" + ",".join(keys) + ")"}
    if asofs:
        filters["as_of"] = "in.(" + ",".join(asofs) + ")"
    try:
        existing_rows = select(
            table, filters=filters, order="key.asc,as_of.desc,id.desc",
            limit=1000, context="upsert_history:probe",
        )
    except Exception as exc:  # noqa: BLE001 —— 探测失败按「无已有行」处理，交给 upsert 兜底
        logger.warning("[cloud_db] %s 精确判重失败，降级 upsert: %s", table, exc)
        existing_rows = []
    existing: Dict[Tuple[str, Optional[str]], Row] = {}
    for row in existing_rows:
        # 脏数据里可能有重复 pair（实测 macro 表 11 组），保留 id 最大的那条
        existing.setdefault((row["key"], row["as_of"]), row)

    payload: List[Dict[str, Any]] = []
    added = updated = 0
    for rec in uniq:
        row = existing.get((rec["key"], rec.get("as_of")))
        # fetched_at / created_at / updated_at 显式给了就原样保留（存量迁移依赖）
        extra = {
            k: rec[k] for k in ("fetched_at", "created_at", "updated_at")
            if rec.get(k) is not None
        }
        # 读数等价则跳过，不写、不计数
        if row is not None and _same_value(row["value"], rec.get("value")):
            continue
        payload.append({
            "key": rec["key"],
            "value": rec.get("value"),
            "as_of": rec.get("as_of"),
            "source": rec.get("source", "akshare"),
            "detail": rec.get("detail", "{}"),
            **extra,
        })
        if row is None:
            added += 1
        else:
            updated += 1
    if not payload:
        return {"added": 0, "updated": 0}

    ctx = context or f"upsert_history:{table}"
    # 快路径：唯一约束存在时，一次 POST 完成新增 + 修正
    if upsert(table, payload, on_conflict="key,as_of", context=ctx):
        return {"added": added, "updated": updated}

    # 降级：线上还没建 (key,as_of) 唯一约束（PostgREST 拒绝 on_conflict）。
    # 用探测到的 id 做逐行 PATCH，新增部分一次批量 insert。
    to_insert = [p for p in payload
                 if (p["key"], p.get("as_of")) not in existing]
    to_update = [
        {"id": existing[(p["key"], p.get("as_of"))]["id"],
         **{k: v for k, v in p.items() if k not in ("key", "as_of")}}
        for p in payload if (p["key"], p.get("as_of")) in existing
    ]
    if to_insert:
        added = insert(table, to_insert, context=ctx)
    if to_update:
        _update_by_id(table, to_update, context=ctx)
    return {"added": added, "updated": updated}


def _update_by_id(table: str, rows: Sequence[Dict[str, Any]], *, context: str = "") -> int:
    """按 id 逐行更新（PostgREST 不支持多行不同值的批量 PATCH）。"""
    n = 0
    for row in rows:
        row_id = row.get("id")
        if row_id is None:
            continue
        payload = {k: v for k, v in row.items() if k != "id"}
        resp = _safe("PATCH", f"/{table}", default=None, params={"id": f"eq.{row_id}"},
                     json_body=payload, prefer="return=minimal", context=context)
        if resp is not None:
            n += 1
    return n


def _same_value(old: Any, new: Any) -> bool:
    """两个读数是否等价（与原 `_same_reading` 同口径）。"""
    if old is None and new is None:
        return True
    if old is None or new is None:
        return False
    try:
        return abs(float(old) - float(new)) < 1e-9
    except (TypeError, ValueError):
        return False


def utc_now_iso() -> str:
    """当前 UTC 时间的字符串形式（用于显式写 updated_at / crawl_time）。

    ⚠ 必须是 UTC：SQLite 侧这些列的 server_default 是 ``func.now()``，
    在 SQLite 里等价于 CURRENT_TIMESTAMP，即 **UTC**。若这里写本地时间，
    页面用 ``_utcnow() - updated_at`` 算数据年龄会得到负数，
    「数据已N 小时未落库」的判断也会失真。
    """
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(
        sep=" ", timespec="microseconds"
    )


def max_updated_at(table: str, *, source: Optional[str] = None) -> Optional[Any]:
    """取 updated_at 的最大值（用于「最近更新时间」判定）。

    返回 **naive datetime（UTC）**，与 SQLite 侧 ``max(updated_at)`` 的类型一致，
    调用方（get_macro_last_updated 等）无需区分后端。
    """
    rows = select(
        table, columns="updated_at",
        filters={"source": f"eq.{source}"} if source else None,
        order="updated_at.desc", limit=1,
        context="max_updated_at:" + table,
    )
    return rows[0]["updated_at"] if rows else None