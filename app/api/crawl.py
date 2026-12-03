import asyncio
import logging
import threading
from datetime import datetime
from typing import Optional, List, Dict
from fastapi import APIRouter, Depends

from app.scheduler import (
    _write_crawl_log,
    close_session,
    crawl_market_data,
    refresh_macro_indicators,
    refresh_stock_temp,
    refresh_lhb,
    refresh_a_share_index,
    refresh_hotspot,
    refresh_hotspot_llm,
)
from app.api.login import require_auth
from app.utils import view_cache

logger = logging.getLogger(__name__)

router = APIRouter()

# 按域记录正在跑的任务：慢域（stock_temp）跑它的，快域（market/macro）跑自己的，
# 只要域不重叠就允许并行点火。`running` 字段仍表示「是否有任意一轮在跑」。
_daily_refresh_lock = threading.Lock()
_running_domains: set = set()
_daily_refresh_state = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "result": None,
    "error": None,
    "domains": [],          # 正在跑的域（便于排查「卡在哪个域」）
}

# 收盘轮（close_session）实际抓取的域。新闻域已于 2026-12-03 整体下线
# （东方财富抓取与 news 表全删），不再有任何 news 入口。
#
# **不含 market**（2026-10-31 用户要求）：市场行情（美股指数 / VIX / 美债）
# 只在上午那轮抓（`?domains=market`，2026-12-03 起为 10:45 —— CBOE VIX 历史 CSV
# 实测 10:21 才发布当日收盘，09:15 会漏 VIX）。晚上的 21:34 = 美东 09:34，
# 美股当天刚开盘，拿到的还是**上一交易日**收盘，与上午那轮拿到的是同一份数据。
# 行情域仍保留在 _DOMAIN_TASKS 里，`?domains=market` 可随时手动补跑。
#
# **含 a_share**（2026-11-02 新增）：A 股指数行情（上证指数 / 科创50）只在收盘轮抓 ——
# A 股 15:00 收盘，21:34 拿到的是当日最终收盘；上午那轮（10:45）当天还没开盘，抓了也是前一日。
#
# **含 hotspot**（2026-11-02 新增）：今日热点日报。它**依赖** stock_temp / a_share
# 的当日结果，所以在 close_session 里排最后一步串行执行（见 scheduler.close_session），
# 不要把它挪进并发的快域组，否则定调条会读到昨天的成交额与指数。
#
# theme_capital 已于 2026-11-27 下线（页面与抓取链路一并删除）。
CLOSE_DOMAINS = ("macro", "lhb", "a_share", "stock_temp", "hotspot")
# 可单独补跑的域集合（含 market —— 由上午那轮负责，失败时手动补；
# hotspot_llm 是收盘轮里紧跟日报的串行步骤，整轮已包含，但也可以单独补一次解读）。
# 故意**不放进 CLOSE_DOMAINS**：它不是与其它域并发的一格，而是 hotspot 内部的第二步。
ALL_DOMAINS = ("market", "hotspot_llm") + CLOSE_DOMAINS

# 单个数据域的补跑入口：key -> 协程工厂。
# 为什么需要它：close_session 里各域并发，其中 legulegu 串行 6s 间隔，
# stock_temp 单域就要 6~7 分钟，而沙箱可能在任务跑到一半时回收进程 —— 整轮
# 会被打断（实测 10-19 丢了 stock_temp）。让外部定时任务能**按域单独补跑**，
# 就不必因为某个慢域失败而重跑全部。
_DOMAIN_TASKS = {
    "market": lambda: crawl_market_data(session="close"),
    "macro": lambda: refresh_macro_indicators(session="close"),
    "lhb": lambda: refresh_lhb(session="close"),
    "a_share": lambda: refresh_a_share_index(session="close"),
    "stock_temp": lambda: refresh_stock_temp(session="close"),
    "hotspot": lambda: refresh_hotspot(session="close"),
    # 只补 AI 归因、不重抓日报：日报错了用 hotspot，解读失败/被清掉用这一格
    "hotspot_llm": lambda: refresh_hotspot_llm(session="close"),
}


def _kick_daily_refresh(session: str = "close", domains: Optional[List[str]] = None) -> bool:
    """启动一轮收盘抓取（后台线程）。

    返回 False 表示**请求的域里有正在跑的**（与已跑任务冲突），调用方应稍后重试。

    domains 为 None 时跑整轮 close_session（宏观 + 龙虎榜 + A股指数 + 股市热度，
    **不含市场行情** —— 行情只在上午 10:45 那轮抓）；
    传入列表则只跑指定数据域。指定域之间是**并发**执行的（gather），
    因此拿 `macro,lhb` 这个组合时总耗时取决于最慢的那一个，
    而不是两者相加 —— 云端等待窗口很紧，这个差别很关键。

    例外：显式传入的域恰好等于收盘轮各域时仍走 close_session，
    以保留「快域并发 → 慢域独占」的编排（慢域与快域并发会被拖垮，见 close_session 注释）。

    域之间互不重叠时允许并行点火（见 _running_domains 的注释）：
    stock_temp 在跑的同时，可以照常跑 market/macro。
    """
    targets: List[str] = list(CLOSE_DOMAINS) if domains is None else [
        d for d in domains if d in _DOMAIN_TASKS
    ]
    if not targets:
        return False

    with _daily_refresh_lock:
        conflict = [d for d in targets if d in _running_domains]
        if conflict:
            logger.warning("数据域 %s 正在执行，本次触发跳过", ", ".join(conflict))
            return False
        was_idle = not _running_domains
        _running_domains.update(targets)
        _daily_refresh_state.update({
            "running": True,
            # 空闲时开新一轮才重置时间轴；并行补跑不覆盖正在跑那轮的 started_at
            "started_at": datetime.now().isoformat() if was_idle
                          else _daily_refresh_state.get("started_at"),
            "error": None,
            "domains": sorted(_running_domains),
        })
        if was_idle:
            _daily_refresh_state["finished_at"] = None
            _daily_refresh_state["result"] = None

    def _worker():
        # close_session 是 async，内部用 asyncio.to_thread 跑同步抓取，
        # 所以要在本线程里新建一个事件循环来跑，不能直接调。
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            if domains is None or set(targets) == set(CLOSE_DOMAINS):
                loop.run_until_complete(close_session())
                _daily_refresh_state["result"] = {
                    "mode": "full", "session": session, "ok": True,
                }
            else:
                # 单域失败不应连累其它域：逐个捕获异常，最后汇总
                async def _one(name: str):
                    t0 = datetime.now()
                    try:
                        await _DOMAIN_TASKS[name]()
                        return name, None
                    except Exception as e:  # noqa: BLE001
                        logger.error("补跑数据域 %s 失败: %s", name, e, exc_info=True)
                        # **失败必须落库**（2026-10-26）：
                        # 原先只在内存 result 里记一笔，进程一重启就没了，
                        # 而 crawl_logs 只有成功才写行 —— 结果「没执行」和「执行失败」
                        # 在数据上完全同形，排查时只能靠猜（见 10-26 那次事故）。
                        _write_crawl_log(
                            task=name, session=session, source=name,
                            item_count=0, status="failed",
                            error_message=str(e)[:500],
                            duration=int((datetime.now() - t0).total_seconds()),
                        )
                        return name, str(e)[:200]

                done, failed = [], {}
                pairs = loop.run_until_complete(asyncio.gather(*[_one(n) for n in targets]))
                for name, err in pairs:
                    if err:
                        failed[name] = err
                    else:
                        done.append(name)
                _daily_refresh_state["result"] = {
                    "mode": "domains", "domains": targets,
                    "done": done, "failed": failed, "ok": not failed,
                }
        except Exception as e:
            logger.error("每日定时抓取失败: %s", e, exc_info=True)
            _daily_refresh_state["error"] = str(e)[:500]
            # 整轮级别的失败同样要留痕。task 用 "all"（models.CrawlLog 已登记的
            # 通用任务键），云函数按 NEED=[macro,lhb,stock_temp] 判缺失，
            # 不会被这一行干扰。
            _write_crawl_log(
                task="all", session=session, source="daily-refresh",
                item_count=0, status="failed",
                error_message=str(e)[:500],
                duration=int((datetime.now() - datetime.fromisoformat(
                    _daily_refresh_state["started_at"]
                )).total_seconds()) if _daily_refresh_state.get("started_at") else 0,
            )
        finally:
            try:
                loop.close()
            except Exception:
                pass
            with _daily_refresh_lock:
                _running_domains.difference_update(targets)
                _daily_refresh_state["running"] = bool(_running_domains)
                _daily_refresh_state["domains"] = sorted(_running_domains)
                _daily_refresh_state["finished_at"] = datetime.now().isoformat()
            # 本轮所有写入都已落库：把云库里残留的旧页面产物一次性清掉。
            # 内存产物在每次写业务表时已精确失效，这里只负责冷启动恢复的正确性。
            try:
                view_cache.flush()
            except Exception:  # noqa: BLE001 —— 缓存清理不影响抓取状态
                pass

    threading.Thread(target=_worker, name="daily-refresh", daemon=True).start()
    return True


@router.post("/crawl/daily-refresh")
async def trigger_daily_refresh(
    domains: Optional[str] = None,
    auth: bool = Depends(require_auth),
):
    """外部定时任务入口：跑一轮收盘抓取（宏观 + 龙虎榜 + A股指数 + 股市热度）。

    **不含市场行情**：行情只在上午 10:45 那轮抓（`?domains=market`）。
    晚上的 21:34 = 美东 09:34，美股刚开盘，行情拿到的还是上一交易日收盘，
    与上午拿到的是同一份数据，重复抓没有意义。
    收盘轮传空即跑 macro / lhb / a_share / stock_temp / hotspot 五域。
    新闻域已于 2026-12-03 整体下线，不再是可选域。

    **立即返回、后台执行**：一轮完整抓取要数分钟，而云沙箱反代硬超时 60 秒，
    同步执行必然 504。落库由后台线程完成，稍后查 `/crawl/daily-status` 看进度。

    可选 `domains` 参数（逗号分隔）只跑指定数据域，用于补跑被中断的部分：
    `market,macro,lhb,a_share,stock_temp,hotspot,hotspot_llm`
    （`hotspot` 会重抓日报并顺带串行生成 AI 归因；只补归因用 `hotspot_llm`）

    注意：**不含财务指标**，财务在页面手动抓取（`POST /api/finance/fetch`）。
    """
    picked = None
    if domains:
        picked = [d.strip() for d in domains.split(",") if d.strip()]
        unknown = [d for d in picked if d not in _DOMAIN_TASKS]
        if unknown:
            return {
                "status": "error",
                "message": f"未知数据域: {', '.join(unknown)}；"
                           f"可选: {', '.join(_DOMAIN_TASKS)}",
            }

    started = _kick_daily_refresh(session="close", domains=picked)
    if not started:
        running = sorted(_running_domains)
        return {
            "status": "running",
            "message": f"请求的数据域与正在执行的任务重叠（当前在跑: {', '.join(running) or '无'}），"
                       f"本次跳过；请稍后重试或改用不重叠的 domains",
            "running_domains": running,
        }
    if picked:
        return {
            "status": "started",
            "message": f"已开始后台补跑: {', '.join(picked)}；"
                       f"稍后查询 /api/crawl/daily-status 看结果",
        }
    return {
        "status": "started",
        "message": "已开始后台抓取，约 3-5 分钟完成；稍后查询 /api/crawl/daily-status 看结果",
    }


@router.get("/crawl/daily-status")
def get_daily_refresh_status(auth: bool = Depends(require_auth)):
    """查询后台每日抓取的进度与结果。

    `close_domains` 顺带把「收盘轮整轮到底抓哪几个域」暴露出来 —— 定时任务的分工
    （行情在早上，其余在 21:34）改过几次，线上排查时直接看这个字段，
    不用去翻源码猜某天那轮里有没有 market。`all_domains` 额外列出所有可单独
    补跑的域；`hotspot_llm` 不在 close_domains 里，因为它是 hotspot 内部的
    串行第二步，不是独立并发的一格。
    """
    return {**_daily_refresh_state,
            "close_domains": list(CLOSE_DOMAINS),
            "all_domains": list(ALL_DOMAINS)}
