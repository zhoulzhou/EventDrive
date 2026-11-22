"""宏观盯盘清单接口（三个维度 / 10 项指标）。

- GET  /api/macro           读取当前指标与组合解读（**只读库，不再自行抓取**）
- POST /api/macro/refresh   强制重新抓取全部指标（页面「刷新数据」按钮走这里）
- GET  /api/macro/history   查询各指标的历史读数（只增不改的历史表）
- GET  /api/macro/series    读取各指标的历史序列（热度趋势页用）
- POST /api/macro/backfill  回溯补齐历史（**页面已无入口**，仅备必要时手动调用）

三个维度（3 / 4 / 3 项），全部自动获取、无手工录入：
- ① 资金面      akshare：DR001 偏离、R001−DR001；中国货币网：1Y AAA 同业存单收益率
- ② 实体热度    akshare：PMI、PPI、M1−M2；央行：社融存量同比
- ③ 信用/部门   央行《金融统计数据报告》：企业中长贷同比多增、住户中长贷同比多增、财政存款当月环比

A股估值/情绪类读数不在本页，见「股票指标」页（/stock-temp）。

落库为「最新快照 + 历史」两张表：
- macro_indicators        ：每个指标一行，保存当前读数（覆盖式，页面读取用）
- macro_indicator_history ：每次抓到的读数发生变化就追加一行（只增不改，用于回溯）

**本页数据全部由定时任务抓取**：CloudBase 云函数在**北京时间 21:34（工作日）**调用
`POST /api/crawl/daily-refresh` 触发（实现见 app/utils/macro_refresh.py，与本文件的
POST /refresh 共用同一份）。其中**日频资金面每轮都抓，月频月度数据只在各自发布日
之后才抓**（PMI 次月 1 号、PPI 次月 10 号、社融与信贷结构次月 16 号；见 macro_refresh.monthly_plan）。
GET 接口只读库、不触发任何外部请求，所以打开页面是瞬时的；要立刻更新就点页面的
「刷新数据」按钮（POST /refresh，它走全量抓取，不受发布日历限制）。

**「宏观趋势」页的长历史序列不由定时任务生成**：定时任务只抓当前读数（顺带把读数
发生变化的行追加进历史表），历史回溯完全靠页面「补齐历史数据」按钮按需触发
（POST /api/macro/backfill）。

抓取失败的指标保留上一次成功读数并在响应 errors 中提示，不会清空已有数据，
也不影响其他指标。
"""
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app import crud
from app.api.login import require_auth
from app.utils import http_cache
from app.utils import macro_backfill as mbf
from app.utils import macro_indicators as mi
from app.utils import macro_refresh as mrf
from app.utils import view_cache

logger = logging.getLogger(__name__)

router = APIRouter()

# 宏观指标后台刷新状态（云沙箱反代 60s 超时，抓取需放后台，见 refresh_macro）
_macro_refresh_status: Dict[str, Any] = {"running": False, "last_result": None}

# 页面「更新于」的展示时区（库中时间戳是 UTC，见 _utcnow）
CN_TZ = ZoneInfo("Asia/Shanghai")

# 超过这个时长没有落库就提示检查调度器。日频资金面每个交易日收盘轮（北京 21:34）都会写，
# 正常间隔不超过 24 小时；阈值取 26 小时（留 2 小时缓冲）：既避免周末误报，
# 又能在「某天没跑成」的次日晚上及时提示。
DATA_STALE_HOURS = 26


def _utcnow() -> datetime:
    """与库表 server_default=func.now()（SQLite 的 CURRENT_TIMESTAMP，UTC）保持同一基准。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _data_written_at(db: Session) -> Optional[datetime]:
    """本页展示的指标最近一次落库时间（UTC，可能为 None）。

    只统计页面真正展示的自动指标键（mi.AUTO_KEYS）：库里可能残留已删功能的孤儿行
    （如早先的 astock_* 读数），不带键过滤会把它们的时间算进来。
    """
    keys = set(mi.AUTO_KEYS)
    stamps = [
        row.updated_at
        for key, row in crud.get_macro_indicators(db).items()
        if key in keys and row.updated_at is not None
    ]
    return max(stamps) if stamps else None


def _local_str(ts: Optional[datetime]) -> str:
    """UTC 时间戳转北京时间字符串（库中时间戳为 UTC naive）。"""
    if ts is None:
        return "—"
    return ts.replace(tzinfo=timezone.utc).astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _source_note(detail: dict) -> str:
    """从 detail 里挑一句能说明数据出处的说明（如报告期 / 公告号）。"""
    for field in ("报告期", "报告", "公告", "来源"):
        val = detail.get(field)
        if val:
            return str(val)
    return ""


def _load_raw(db: Session) -> Dict[str, dict]:
    """从库中读取各指标读数，供判定使用。

    与 app/utils/macro_refresh.py 的 load_raw 是同一份实现（那边是本体，这里转调），
    保证「页面展示的温度计」与「落库打卡的温度计」读数完全一致。
    """
    return mrf.load_raw(db)


def _load_params(db: Session) -> Dict[str, dict]:
    """读取隔夜逆回购利率锚（2026-11-02 起的主要政策利率，自动抓取自央行公告，只读展示）。"""
    meta = mi.PARAM_META[mi.PARAM_REVERSE_REPO]
    row = crud.get_macro_indicator(db, mi.PARAM_REVERSE_REPO)
    value = row.value if row is not None and row.value is not None else meta["default"]
    source = row.source if row is not None else "fallback"
    detail = mi.load_detail(row.detail) if row is not None else {}
    return {
        mi.PARAM_REVERSE_REPO: {
            "key": mi.PARAM_REVERSE_REPO,
            "name": meta["name"],
            "unit": meta["unit"],
            "digits": meta["digits"],
            "hint": meta["hint"],
            "value": value,
            "as_of": (row.as_of if row is not None else None) or "—",
            "source": source,
            "source_label": mi.SOURCE_LABELS.get(source, source),
            "source_detail": _source_note(detail),
        }
    }


def _payload(db: Session, refreshed: int, errors: Dict[str, str], history_added: int = 0) -> dict:
    raw = _load_raw(db)
    for key, msg in errors.items():
        if key in raw:
            raw[key]["error"] = msg
    payload = mi.build_response(raw, _load_params(db))
    payload["refreshed"] = refreshed
    payload["errors"] = errors
    payload["history_added"] = history_added
    payload["history_total"] = crud.count_macro_history(db)

    # updated_at 用「快照最近一次落库时间」而不是本次响应时间：本页的读数由定时任务
    # 抓取写入，页面只是读库，报响应时间会让人误以为数据刚刚刷新过。
    written = _data_written_at(db)
    payload["updated_at"] = _local_str(written)
    if written is None:
        payload["data_age_hours"] = None
        payload["stale"] = False
    else:
        age = (_utcnow() - written).total_seconds() / 3600
        payload["data_age_hours"] = round(age, 1)
        payload["stale"] = age >= DATA_STALE_HOURS

    # 月频抓取状态（每项只在各自发布日之后才抓；页面用它解释
    # 「为什么月频卡片还停在上上月的报告期」）。纯读库判断，不触发任何外部请求。
    try:
        plan = mrf.monthly_plan(db)
        payload["monthly"] = {
            "due": plan["due"],
            "reason": plan["reason"],
            "expected": plan["expected"],
            "keys": list(mi.MONTHLY_KEYS),
            "next_release": plan["next_release"].isoformat() if plan["next_release"] else None,
            "pending": [k for k, _ in plan["pending"]],
            "waiting": [k for k, _ in plan["waiting"]],
            "release_days": dict(mi.MONTHLY_RELEASE_DAYS),
        }
    except Exception as e:  # noqa: BLE001 - 展示用信息，判断失败不该拖垮整页
        logger.warning("月频状态判定失败: %s", e)
        payload["monthly"] = {"due": None, "reason": "判定失败：%s" % e}
    return payload


@router.get("/macro")
def get_macro(request: Request, response: Response,
              db: Session = Depends(get_db), auth: bool = Depends(require_auth)):
    """读取库中已有的指标与组合解读（**只读**，不触发抓取）。

    数据由 CloudBase 云函数在**工作日北京 21:34** 点火抓取写入（日频每轮都抓、
    月频等各自发布日之后才抓）；需要立刻更新时走 POST /api/macro/refresh（页面「刷新数据」按钮）。

    响应里的 `thermometer.model_limits` 是**模型缺陷与风控规则**（存单失真 / 季末脉冲 /
    春节错月 / 定位边界四条，定义见 macro_thermometer.MODEL_LIMITS），页面原样渲染；
    指标卡片的 `season_tag` 是上述 ②③ 两条的落地标记（不参与打分，仅提示别把季节性当趋势）。
    """
    tag = http_cache.etag("macro")
    early = http_cache.not_modified(request, tag)
    if early is not None:
        return early

    def build():
        try:
            crud.seed_macro_fallbacks(db, mi.FALLBACK_DEFAULTS)
            crud.seed_macro_history_from_snapshot(db)
            return _payload(db, 0, {})
        except Exception as e:
            logger.error("获取市场指标失败: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    result = view_cache.get_or_build("macro", build)
    http_cache.apply_for(response, tag, result)
    return result


@router.post("/macro/refresh")
async def refresh_macro(auth: bool = Depends(require_auth)):
    """强制重新抓取全部指标。

    与股市热度同理：宏观页也依赖 legulegu（ERP / 破净率…），
    限流节流后一轮要 60s+，超过云沙箱反代的 60 秒硬超时，
    故改为点火后台线程后立即返回。
    """
    started = _kick_macro_refresh()
    if not started:
        return {
            "status": "running",
            "message": "已有一个刷新任务在执行中，请稍候（上一轮通常需 1 分钟左右）",
        }
    return {
        "status": "started",
        "message": "已开始后台抓取，约 1 分钟后完成；页面会自动显示新读数",
    }


@router.get("/macro/refresh-status")
def macro_refresh_status(auth: bool = Depends(require_auth)):
    """查询后台刷新进度。"""
    return dict(_macro_refresh_status)


def _kick_macro_refresh() -> bool:
    """启动宏观指标后台刷新线程。已有任务在跑时返回 False。"""
    if _macro_refresh_status.get("running"):
        return False
    _macro_refresh_status["running"] = True
    _macro_refresh_status["started_at"] = datetime.now().isoformat()
    _macro_refresh_status.pop("error", None)

    def _worker():
        from app.database import SessionLocal

        db = SessionLocal()
        try:
            crud.seed_macro_fallbacks(db, mi.FALLBACK_DEFAULTS)
            crud.seed_macro_history_from_snapshot(db)
            refreshed, errors, history_added = mrf.refresh_snapshot(db)
            payload = _payload(db, refreshed, errors, history_added)
            _macro_refresh_status["last_result"] = {
                "refreshed": refreshed,
                "errors": errors or {},
                "history_added": history_added,
                "score": (payload.get("thermometer") or {}).get("score"),
            }
            logger.info("宏观指标后台刷新完成: %d 项, 失败 %d 项",
                        refreshed, len(errors or {}))
        except Exception as e:
            logger.error("后台刷新市场指标失败: %s", e, exc_info=True)
            _macro_refresh_status["error"] = str(e)
        finally:
            try:
                db.close()
            except Exception:
                pass
            _macro_refresh_status["running"] = False
            _macro_refresh_status["finished_at"] = datetime.now().isoformat()
            try:
                view_cache.flush()
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_worker, name="macro-refresh", daemon=True).start()
    return True


@router.get("/macro/history")
def get_macro_history(
    key: Optional[str] = None,
    limit: int = 200,
    order: str = "desc",
    db: Session = Depends(get_db),
    auth: bool = Depends(require_auth),
):
    """查询市场指标历史读数（只增不改的历史表）。

    - key   ：指标键；不传则返回全部指标的历史（如 dr001_spread / ncd_1y_aaa /
              r001_dr001 / pmi / tsf_yoy / m1_m2 / ppi_yoy / corp_ml_loan_yoy /
              household_ml_loan_yoy / fiscal_deposit_mom / reverse_repo_rate）
    - limit ：返回条数，1~2000，默认 200
    - order ：desc（默认，最新在前）/ asc
    """
    try:
        limit = max(1, min(int(limit or 200), 2000))
        if key and key not in mi.HISTORY_KEYS:
            raise HTTPException(status_code=400, detail="未知指标: %s" % key)
        rows = crud.get_macro_history(db, key=key, limit=limit, order=order)

        name_of = mi.NAME_OF_KEY

        records = []
        for row in rows:
            records.append({
                "key": row.key,
                "name": name_of.get(row.key, row.key),
                "value": row.value,
                "as_of": row.as_of,
                "source": row.source,
                "source_label": mi.SOURCE_LABELS.get(row.source, row.source),
                "fetched_at": row.fetched_at.strftime("%Y-%m-%d %H:%M:%S") if row.fetched_at else None,
                "detail": mi.load_detail(row.detail),
            })
        return {
            "status": "ok",
            "key": key,
            "order": order,
            "count": len(records),
            "total": crud.count_macro_history(db, key=key),
            "records": records,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("查询市场指标历史失败: %s", e, exc_info=True)
        return {"status": "error", "message": str(e)}


@router.get("/macro/series")
def get_macro_series(
    request: Request,
    response: Response,
    per_key: int = 3000,
    db: Session = Depends(get_db),
    auth: bool = Depends(require_auth),
):
    """返回「三组一定位」图表面板所需的全部历史序列。

    - daily  ：日频序列（DR001 偏离、R001 − DR001、1Y AAA 同业存单收益率）
    - monthly：月度序列（PMI、PPI、社融存量同比、M1/M2 同比、M1−M2 剪刀差），
               用于阈值带图、双线剪刀差图、归一化叠加与四象限轨迹
    - thermometer：宏观温度计序列（总分 + 三个子温度计 + 价差）。温度计是**合成值**，
               不在指标表里，由历史表 key="macro_thermometer" 的打卡记录还原
    - anchor_steps / overnight_steps：政策利率档位。2026-11-02 换锚前用 7 天期档位
               减去 overnight_offset_bp 折算成隔夜等价，之后直接用隔夜期档位

    序列一律按时间正序返回，元素为 {as_of, value, source}。

    与 /stock-temp/series 同理：按 key 批量读历史表是云库扫行大户，但数据只在
    定时抓取时变，故整份响应走 view_cache 物化快照 + ETag，命中即一次点查返回。
    """
    per_key = max(10, min(int(per_key or 3000), 5000))
    key = f"macro_series:{per_key}"
    tag = http_cache.etag(key)
    early = http_cache.not_modified(request, tag)
    if early is not None:
        return early

    def build():
        try:
            chart_keys = list(mi.CHART_KEYS) + [mi.THERMOMETER_KEY]
            grouped = crud.get_macro_history_series(db, chart_keys, per_key_limit=per_key)

            def _pack(k: str):
                return [
                    {"as_of": r.as_of, "value": r.value, "source": r.source}
                    for r in grouped.get(k) or []
                    if r.value is not None
                ]

            daily = {k: _pack(k) for k in mi.CHART_DAILY_KEYS}
            monthly = {k: _pack(k) for k in mi.CHART_MONTHLY_KEYS}

            # 温度计：value = 总分，detail 里存三个子温度计的分数与价差
            thermometer = []
            for r in grouped.get(mi.THERMOMETER_KEY) or []:
                if r.value is None:
                    continue
                detail = mi.load_detail(r.detail) or {}
                row = {"as_of": r.as_of, "total": r.value}
                for sub in ("liquidity", "heat", "structure"):
                    v = detail.get(sub)
                    row[sub] = v if isinstance(v, (int, float)) else None
                spread = detail.get("spread")
                row["spread"] = spread if isinstance(spread, (int, float)) else None
                row["reading"] = detail.get("reading")
                thermometer.append(row)

            counts = {k: len(v) for k, v in list(daily.items()) + list(monthly.items())}
            counts[mi.THERMOMETER_KEY] = len(thermometer)
            return {
                "status": "ok",
                "daily": daily,
                "monthly": monthly,
                "thermometer": thermometer,
                "anchor_steps": [{"from": d, "rate": r} for d, r in mbf.POLICY_RATE_STEPS],
                "overnight_steps": [{"from": d, "rate": r} for d, r in mbf.OVERNIGHT_POLICY_STEPS],
                "overnight_offset_bp": mbf.OVERNIGHT_EQUIV_OFFSET_BP,
                "counts": counts,
                "total": sum(counts.values()),
            }
        except Exception as e:  # noqa: BLE001
            logger.error("获取市场指标序列失败: %s", e, exc_info=True)
            return {"status": "error", "message": str(e)}

    result = view_cache.get_or_build(key, build)
    http_cache.apply_for(response, tag, result)
    return result


@router.post("/macro/backfill")
def backfill_macro(
    months_daily: int = 24,
    months_monthly: int = 60,
    tsf_limit: int = 13,
    db: Session = Depends(get_db),
    auth: bool = Depends(require_auth),
):
    """回溯补齐历史数据（日度均值/月度序列），写入历史表。

    ⚠️ **「宏观趋势」页已改为「只展示从现在开始积累的曲线」，页面不再提供该入口**
    （原「补齐历史数据」按钮已删除）。保留本接口仅为必要时手动补数据用；正常情况下
    历史数据由定时任务每天收盘抓取时逐日写入，不需要回溯。

    可重复执行：按（指标, 数据日期）覆盖写入，不会堆重复行。首次执行约需 1~2 分钟。
    """
    try:
        months_daily = max(1, min(int(months_daily or 24), 60))
        months_monthly = max(6, min(int(months_monthly or 60), 240))
        tsf_limit = max(1, min(int(tsf_limit or 13), 40))

        # 手动触发即按请求窗口执行，不做「历史偏少则升级全量」的自动判断
        # （调用方已明确给出窗口，尊重其意图）
        result = mrf.backfill_history(
            db, months_daily, months_monthly, tsf_limit, escalate_if_sparse=False
        )

        return {
            "status": "ok",
            "generated": result["generated"],
            "added": result["added"],
            "updated": result["updated"],
            "counts": result["counts"],
            "errors": result["errors"],
            "history_total": result["history_total"],
            "months_daily": months_daily,
            "months_monthly": months_monthly,
        }
    except Exception as e:
        logger.error("市场指标回溯失败: %s", e, exc_info=True)
        return {"status": "error", "message": str(e)}
