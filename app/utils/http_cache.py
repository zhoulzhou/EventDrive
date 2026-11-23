"""日更 JSON 接口的协商缓存（ETag / 304）。

为什么不用 max-age
------------------
页面「刷新数据」按钮会在后台抓取完成后重新拉**同一个 URL**。若给浏览器本地
max-age，用户在窗口内会继续看到旧读数，还得解释「等一会儿再刷新」。因此用
`private, no-cache, must-revalidate`：浏览器每次都发条件请求，数据没变时服务端
直接 304，跳过整页重算（builder 的 5~10 次查询）；数据变了才返回 200 全新响应。

- `private`：登录态数据，禁止共享代理缓存。
- ETag 由 view_key + 产物格式版本 + **纯内存**的产物版本号组成，数据写入时
  `invalidate_stamp_cache()` 会 bump 版本号，抓取落库后必然变化。生成 ETag
  不再产生任何云库往返，也不会把旧页面钉死。版本号同时写进产物行的
  `source_stamp`，冷启动 `warmup()` 会恢复，所以沙箱回收前后 ETag 一致。
- `etag()` 先调 `view_cache.warmup()`（幂等，冷启动仅一次批量读），保证算
  tag 之前版本号已恢复；否则回收后首个请求会误判成「数据变了」返 200。
- 计算产物失败时返回 status=error 且不落内存/云库，`apply_for` 会对错误响应
  挂 no-store，避免 304 把失败页缓存住。

浏览器 fetch 对条件请求会透明地把 304 还原成缓存的 200 响应，所以前端
fetchWithAuth 的 `response.ok` 判断不用改。
"""
import hashlib
from typing import Any

from fastapi import Request, Response

from app.utils import view_cache

CACHE_CONTROL = "private, no-cache, must-revalidate"


def etag(view_key: str, extra: str = "") -> str:
    # 冷启动后先批量恢复产物与 ETag 版本号：不这样做 _VERSIONS 归零，
    # 浏览器带的旧 ETag 对不上，首个请求必返 200 全量（20~60 KB）。
    view_cache.warmup()
    raw = "%s|v%s|%s|%s" % (view_key, view_cache.SCHEMA_VERSION, extra,
                             view_cache.peek_stamp(view_key))
    return '"' + hashlib.md5(raw.encode("utf-8")).hexdigest()[:16] + '"'


def not_modified(request: Request, tag: str):
    """命中 If-None-Match 时返回可直接 return 的 304 响应，否则 None。"""
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers={
            "ETag": tag,
            "Cache-Control": CACHE_CONTROL,
        })
    return None


def apply(response: Response, tag: str) -> None:
    response.headers["ETag"] = tag
    response.headers["Cache-Control"] = CACHE_CONTROL


def apply_for(response: Response, tag: str, payload: Any) -> None:
    """按响应内容决定要不要挂 ETag。

    builder 失败时返回 status=error 且**不落快照**，但 ETag 只由指纹算出，
    指纹没变 tag 就不变。若照常挂 ETag，浏览器下一次条件请求会拿到 304，
    把这份 error 钉在缓存里，数据恢复后仍显示失败。错误响应一律 no-store。
    """
    if isinstance(payload, dict) and payload.get("status") == "error":
        response.headers["Cache-Control"] = "no-store"
        return
    apply(response, tag)
