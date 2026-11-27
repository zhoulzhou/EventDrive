import asyncio
import logging
import threading
from datetime import datetime
from typing import Optional, List, Dict
from fastapi import APIRouter, Depends

from app.scheduler import (
    _write_crawl_log,
    full_crawl,
    set_crawl_progress_callback,
    close_session,
    crawl_market_data,
    refresh_macro_indicators,
    refresh_stock_temp,
    refresh_lhb,
    refresh_a_share_index,
    refresh_hotspot,
    refresh_hotspot_llm,
    refresh_theme_capital,
)
from app.api.login import require_auth
from app.utils import view_cache

logger = logging.getLogger(__name__)

router = APIRouter()

crawl_status: Dict[str, any] = {
    "is_running": False,
    "last_run": None,
    "current_source": None,
    "current_step": None,
    "steps": [],
    "logs": []
}
crawl_task = None


def crawl_log_handler(message: str):
    import datetime
    crawl_status["logs"].append({
        "time": datetime.datetime.now().strftime("%H:%M:%S"),
        "message": message
    })
    if len(crawl_status["logs"]) > 50:
        crawl_status["logs"] = crawl_status["logs"][-50:]


@router.post("/crawl/trigger")
async def trigger_crawl():
    global crawl_task
    logger.info("📢 收到手动抓取请求")

    if crawl_status["is_running"]:
        logger.warning("抓取任务已在进行中，拒绝新请求")
        return {"status": "already_running", "message": "Crawl is already in progress"}

    crawl_status["is_running"] = True
    crawl_status["current_source"] = None
    crawl_status["current_step"] = "正在初始化..."
    crawl_status["steps"] = []
    crawl_status["logs"] = []
    crawl_log_handler("🚀 开始抓取任务...")

    set_crawl_progress_callback(crawl_log_handler)

    async def run_crawl():
        try:
            crawl_log_handler("🕐 抓取任务开始执行...")
            crawl_status["current_step"] = "正在抓取各新闻源..."
            await full_crawl()
            crawl_log_handler("✨ 抓取任务执行完毕")
            crawl_status["current_step"] = "抓取完成"
        except Exception as e:
            crawl_log_handler(f"❌ 抓取出错: {str(e)}")
            logger.error(f"❌ 抓取任务执行出错: {e}", exc_info=True)
        finally:
            crawl_status["is_running"] = False
            crawl_status["current_source"] = None
            import datetime
            crawl_status["last_run"] = datetime.datetime.now().isoformat()
            logger.info(f"📅 最后抓取时间: {crawl_status['last_run']}")

    crawl_task = asyncio.create_task(run_crawl())

    logger.info("🚀 抓取任务已启动")
    crawl_log_handler("🚀 抓取任务已启动")
    return {"status": "started", "message": "Crawl has been triggered"}


@router.get("/crawl/status")
def get_crawl_status(auth: bool = Depends(require_auth)):
    response = {
        "is_running": crawl_status["is_running"],
        "last_run": crawl_status["last_run"],
        "current_source": crawl_status.get("current_source"),
        "current_step": crawl_status.get("current_step"),
        "steps": crawl_status.get("steps", []),
        "logs": crawl_status.get("logs", [])
    }
    return response


# ======================================================================
# 外部调度入口（供平台定时任务调用）
# ======================================================================
# 定时抓取：**仅北京时间 16:00 一轮**，抓取除财务外的所有页面数据。
#
# 背景：APScheduler 内嵌在 Web 进程里，而云沙箱会缩容/回收进程 ——
# job 只在进程启动那一刻算出 next_run_time，进程被回收后定时点不会补跑，
# 导致「/health 显示 scheduler_running=true 但定时任务从不执行」。
# 因此改为由**外部定时任务**（平台 automation）主动调本接口点火。
#
# 关键约束：云沙箱反向代理硬超时 60 秒，而一轮完整抓取要数分钟
# （legulegu 串行 6s 间隔，单域就要 6~7 分钟）。所以这里必须
# **点火后台线程后立即返回**，绝不能同步等待。
#
# 财务指标**不在**自动抓取范围内：按股票代码逐只查询、耗时且低频，
# 改为在财务页面手动抓取（POST /api/finance/fetch）。

# 并发控制：**按域加锁**，而不是整轮一把大锁。
#
# 2026-10-24 改：原先是一把全局锁，一次只允许跑一轮。结果是「股市热度」这个
# 单域 6~7 分钟（被 legulegu 限流时可达 15 分钟以上）的慢域一旦超时，
# 云端想单独补跑其余域也会被 409 挡回去 —— 一个慢域拖垮整轮。
# 现在改成记录「正在跑的域集合」，只要**域不重叠**就允许并行点火：
# 慢域（stock_temp）跑它的，快域（news/market/macro）跑自己的。
#
# 注意 `running` 字段仍表示「是否有任意一轮在跑」，保持 /daily-status 的既有语义。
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

# 收盘轮（close_session）实际抓取的域。**不含 news**：新闻只在上午 09:15
# 由 eventdrive-morning-news 云函数抓一轮（2026-10-24 用户要求），
# 收盘轮不再重复抓，省掉一次完整的东财新闻翻页。
#
# **不含 market**（2026-10-31 用户要求）：市场行情（美股指数 / VIX / 美债）
# 也挪到上午 09:15 那轮抓（`?domains=news,market`）。原因是晚上的 21:34
# = 美东 09:34，美股当天刚开盘，拿到的还是**上一交易日**收盘，与早上 9:15
# （美东前一天 21:15，早已收盘）拿到的是同一份数据 —— 晚上再抓一遍纯粹重复。
# 行情域仍保留在 _DOMAIN_TASKS 里，`?domains=market` 可随时手动补跑。
#
# **含 a_share**（2026-11-02 新增）：A 股指数行情（上证指数 / 科创50）只在收盘轮抓 ——
# A 股 15:00 收盘，21:34 拿到的是当日最终收盘；早上 9:15 那轮当天还没开盘，抓了也是前一日。
#
# **含 hotspot**（2026-11-02 新增）：今日热点日报。它**依赖** stock_temp / a_share /
# news 的当日结果，所以在 close_session 里排最后一步串行执行（见 scheduler.close_session），
# 不要把它挪进并发的快域组，否则定调条会读到昨天的成交额与指数。
#
# **含 theme_capital**（2026-11-27 并回收盘轮）：主题资金曾于 11-22 拆成独立云函数
# 在 22:10 单跑（当时逐只抓历史要 40~50s，排在收盘轮最后会被沙箱回收）。11-24 起
# 已改为只抓 20 只当日行情 + 涨停池、几秒完成；但 22:10 这个时段云端出口到东财
# push2 连续三晚（11-24/25/26）被断连（同晚 21:34 的其它东财域全部成功），
# 所以并回 21:34 收盘轮复用稳定窗口。它在 close_session 里归入快域并发组
# （不读其它域结果，无依赖），失败记 failed 不影响其它域。
CLOSE_DOMAINS = ("macro", "lhb", "a_share", "stock_temp", "hotspot", "theme_capital")
# 可单独补跑的域集合（含 news / market —— 这两域由上午那轮负责，失败时手动补；
# hotspot_llm 是收盘轮里紧跟日报的串行步骤，整轮已包含，但也可以单独补一次解读）。
# 故意**不放进 CLOSE_DOMAINS**：它不是与其它域并发的一格，而是 hotspot 内部的第二步。
# 放进去会让「显式传全量 domains」的判断和云函数 NEED 的语义都变复杂，且无收益。
ALL_DOMAINS = ("news", "market", "hotspot_llm") + CLOSE_DOMAINS

# 单个数据域的补跑入口：key -> 协程工厂。
# 为什么需要它：close_session 里各域并发，其中 legulegu 串行 6s 间隔，
# stock_temp 单域就要 6~7 分钟，而沙箱可能在任务跑到一半时回收进程 —— 整轮
# 会被打断（实测 10-19 丢了 stock_temp）。让外部定时任务能**按域单独补跑**，
# 就不必因为某个慢域失败而重跑全部。
_DOMAIN_TASKS = {
    "news": lambda: full_crawl(session="morning"),
    "market": lambda: crawl_market_data(session="close"),
    "macro": lambda: refresh_macro_indicators(session="close"),
    "lhb": lambda: refresh_lhb(session="close"),
    "a_share": lambda: refresh_a_share_index(session="close"),
    "stock_temp": lambda: refresh_stock_temp(session="close"),
    "hotspot": lambda: refresh_hotspot(session="close"),
    # 主题资金：算力 / 人形机器人产业链快照（2026-11-27 起并入收盘轮，也可单独补跑）
    "theme_capital": lambda: refresh_theme_capital(session="close"),
    # 只补 AI 归因、不重抓日报：日报错了用 hotspot，解读失败/被清掉用这一格
    "hotspot_llm": lambda: refresh_hotspot_llm(session="close"),
}


def _kick_daily_refresh(session: str = "close", domains: Optional[List[str]] = None) -> bool:
    """启动一轮收盘抓取（后台线程）。

    返回 False 表示**请求的域里有正在跑的**（与已跑任务冲突），调用方应稍后重试。

    domains 为 None 时跑整轮 close_session（宏观 + 龙虎榜 + A股指数 + 股市热度，
    **不含新闻、不含市场行情** —— 这两个域在上午 09:15 那轮抓）；
    传入列表则只跑指定数据域。指定域之间是**并发**执行的（gather），
    因此拿 `macro,lhb` 这个组合时总耗时取决于最慢的那一个，
    而不是两者相加 —— 云端等待窗口很紧，这个差别很关键。

    例外：显式传入的域恰好等于收盘轮各域时仍走 close_session，
    以保留「快域并发 → 慢域独占」的编排（慢域与快域并发会被拖垮，见 close_session 注释）。

    域之间互不重叠时允许并行点火（见 _running_domains 的注释）：
    stock_temp 在跑的同时，可以照常跑 news/market/macro。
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

    **不含新闻，也不含市场行情**：这两个域都在上午 09:15 那轮抓
    （`?domains=news,market`）。晚上的 21:34 = 美东 09:34，美股刚开盘，
    行情拿到的还是上一交易日收盘，与早上拿到的是同一份数据，重复抓没有意义。
    收盘轮传空即跑 macro / lhb / stock_temp 三域。

    **立即返回、后台执行**：一轮完整抓取要数分钟，而云沙箱反代硬超时 60 秒，
    同步执行必然 504。落库由后台线程完成，稍后查 `/crawl/daily-status` 看进度。

    可选 `domains` 参数（逗号分隔）只跑指定数据域，用于补跑被中断的部分：
    `news,market,macro,lhb,a_share,stock_temp,hotspot,hotspot_llm`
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
    （新闻/行情在早上，其余在 21:34）改过几次，线上排查时直接看这个字段，
    不用去翻源码猜某天那轮里有没有 market。`all_domains` 额外列出所有可单独
    补跑的域；`hotspot_llm` 不在 close_domains 里，因为它是 hotspot 内部的
    串行第二步，不是独立并发的一格。
    """
    return {**_daily_refresh_state,
            "close_domains": list(CLOSE_DOMAINS),
            "all_domains": list(ALL_DOMAINS)}
