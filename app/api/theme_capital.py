"""主题资金接口：算力 / 人形机器人产业链的每日快照。

页面只发一个 GET 拿整份快照（双链明细 + 趋势），走 view_cache + ETag。
刷新抓当日行情/涨停池（2026-11-24 起不再抓个股历史，20 只分 2 批，几秒完成），
仍走后台线程点火后立即返回 —— 与 /api/crawl/daily-refresh 同一套路。

趋势曲线在本层从已落库快照累积（payload.history），抓取侧只产当日数据。
"""

import logging
import threading
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, Request, Response

from app import crud
from app.api.login import require_auth
from app.utils import http_cache
from app.utils import theme_capital as tc_mod
from app.utils import view_cache

logger = logging.getLogger(__name__)

router = APIRouter()

# 刷新是非阻塞点火 + 独占：并发点两次会重复打东财（触发限流）和重复烧 token。
_refresh_lock = threading.Lock()
_refresh_state = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "last_result": None,
    "error": None,
}


# 趋势曲线的唯一数据源：抓取侧只产当日数据，这里从已落库快照累积。
_TREND_CHAINS = ("compute", "robot")
_TREND_LIMIT = 60  # 与页面「近 60 交易日」口径一致


def _history_from_snapshots(recent: List[dict]) -> dict:
    """把「新→旧」的快照列表转成 {chain_key: [{date, net_inflow_yi}, ...]}（旧→新）。

    取每份快照里已算好的链级全链主力净额，不再逐只抓个股历史；篮子固定，
    所以跨日可比。某日快照缺该链净额时跳过该点，不补零、不造假。
    """
    out: dict = {k: [] for k in _TREND_CHAINS}
    for snap in reversed(recent):
        chains = (snap.get("payload") or {}).get("chains") or {}
        for key in _TREND_CHAINS:
            net = (chains.get(key) or {}).get("net_inflow_yi")
            if net is None:
                continue
            out[key].append({"date": snap.get("market_date"), "net_inflow_yi": net})
    for key in _TREND_CHAINS:
        out[key] = out[key][-_TREND_LIMIT:]
    return out


@router.get("/theme-capital/snapshot")
def get_snapshot(request: Request, response: Response,
                 date: Optional[str] = Query(None, description="交易日 YYYY-MM-DD，空取最新"),
                 auth: bool = Depends(require_auth)):
    """取主题资金快照（双链明细 + 趋势）。整份响应走 view_cache + ETag。

    date 纳入 view_key，指定历史日与最新日不共用快照。
    """
    key = f"theme_capital:{date or 'latest'}"
    tag = http_cache.etag(key)
    early = http_cache.not_modified(request, tag)
    if early is not None:
        return early

    def build():
        from app.database import SessionLocal
        db = SessionLocal()
        try:
            record = crud.get_theme_capital_snapshot(db, date)
            # 一次读最近快照：既供日期下拉，也供趋势曲线（不再逐只抓个股历史）。
            recent = crud.list_theme_capital_recent(db, limit=_TREND_LIMIT)
            dates = [r["market_date"] for r in recent[:40]]
        finally:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
        if not record:
            return {
                "status": "empty",
                "message": "还没有生成主题资金快照。收盘轮（21:34）跑完会自动生成，"
                           "也可以在页面上点「刷新数据」。",
                "dates": dates,
            }
        payload = dict(record["payload"])
        # 趋势由历史快照累积；抓取侧 payload["history"] 恒为空，这里统一注入。
        payload["history"] = _history_from_snapshots(recent)
        return {
            "status": "ok",
            "date": record["market_date"],
            "generated_at": payload.get("generated_at"),
            "dates": dates,
            "payload": payload,
        }

    result = view_cache.get_or_build(key, build)
    http_cache.apply_for(response, tag, result)
    return result


def _refresh_worker(date: Optional[str]) -> None:
    """后台线程：抓快照落库。独占锁由调用方持有到结束。"""
    from datetime import datetime
    from app.database import SessionLocal
    from app.scheduler import _write_crawl_log
    t0 = datetime.now()
    db = SessionLocal()
    try:
        summary = tc_mod.refresh_theme_capital(db, date)
        _refresh_state["last_result"] = summary
        status = "ok" if summary.get("status") == "ok" else "empty"
        _write_crawl_log(task="theme_capital", session="manual",
                         source="eastmoney:theme_capital",
                         item_count=int(summary.get("item_count") or 0),
                         status=status,
                         duration=int((datetime.now() - t0).total_seconds()))
    except Exception as exc:  # noqa: BLE001
        logger.error("主题资金刷新异常: %s", exc, exc_info=True)
        _refresh_state["error"] = str(exc)[:500]
        try:
            from app.scheduler import _write_crawl_log
            _write_crawl_log(task="theme_capital", session="manual",
                             source="theme_capital", item_count=0, status="failed",
                             error_message=str(exc)[:500],
                             duration=int((datetime.now() - t0).total_seconds()))
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass
        _refresh_state["finished_at"] = datetime.now().isoformat()
        _refresh_state["running"] = False
        try:
            view_cache.flush()
        except Exception:  # noqa: BLE001
            pass
        _refresh_lock.release()


@router.post("/theme-capital/refresh")
def refresh_snapshot(date: Optional[str] = Query(None, description="交易日，空取今天"),
                     auth: bool = Depends(require_auth)):
    """后台点火：抓一条新快照。立即返回，前端轮询 status。"""
    if not _refresh_lock.acquire(blocking=False):
        return {"status": "running",
                "message": "正在刷新中，请稍候",
                **{k: _refresh_state[k] for k in ("started_at", "finished_at")}}
    from datetime import datetime
    _refresh_state.update({
        "running": True,
        "started_at": datetime.now().isoformat(),
        "finished_at": None,
        "last_result": None,
        "error": None,
    })
    threading.Thread(target=_refresh_worker, args=(date,), daemon=True,
                     name="theme-capital-refresh").start()
    return {"status": "started", "message": "已在后台刷新当日数据，通常几秒完成",
            "started_at": _refresh_state["started_at"]}


@router.get("/theme-capital/refresh-status")
def refresh_status(auth: bool = Depends(require_auth)):
    """刷新进度：前端每 3s 轮询，running 由 true 变 false 即结束。"""
    return {**_refresh_state}
