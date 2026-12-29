"""Flask 审核后台：看板、改稿、一键生成、通过、成品预览、复制。

用法：
    py -3 app.py
    浏览器打开 http://localhost:5000
"""

from __future__ import annotations

import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    jsonify,
    render_template,
    request,
    Response,
    send_file,
    session,
)

import config
from core import analytics
from core import publish_plan as publish_plan_mod
from core import profile as profile_mod
from core import content_calendar
from core import cover as cover_mod
from core import sticker_copy as sticker_copy_mod
from core import topic_research
from core import series as series_mod
from publishers import wechat
from publishers import publish as publish_mod
from core import notify as notifier
from publishers import toutiao_publish
from publishers import baijia_publish
from core.pipeline import (
    load_queue,
    save_queue,
    run as run_pipeline,
    optimize_article,
    regenerate_titles,
    apply_title,
    ai_tone_check,
    classify_column,
)

app = Flask(__name__)
app.secret_key = config.SECRET_KEY

# 生成任务加锁，避免网页端重复点击导致队列写冲突
generate_lock = threading.Lock()

# 异步生成状态：网页点「生成」立即返回，后台线程慢慢写，前端轮询这个字典。
# 之所以要异步：一次生成多篇 AI 稿要几分钟，nginx 默认 60s 代理超时会掐断请求，
# 浏览器收到 504 就以为失败，但服务端其实还在写——用户重复点又会撞锁。
# 用进程内字典存状态足够（单进程 Flask + 单实例部署），服务重启后状态归零无副作用。
generate_state: dict[str, Any] = {
    "running": False,
    "done": 0,
    "total": 0,
    "created": 0,
    "demo": False,
    "error": "",
    "stage": "",       # 当前阶段（抓取选题 / 正在写第 N 篇 / 收尾），让用户看到活着
    "started_at": "",  # ISO 时间，前端算已用时
    "column": "all",   # 本次生成的目标栏目，前端可显示
}

# AI 重写（单篇）的独立进度状态：和批量生成/话题投稿分开，互不覆盖。
# /optimize 也改成异步秒回 + 轮询：同步调 AI 会被 nginx 60s 超时掐成 504，
# 浏览器以为失败但服务端其实还在写，用户重复点又撞锁。
optimize_state: dict[str, Any] = {
    "running": False,
    "article_id": "",
    "title": "",
    "error": "",
    "stage": "",
    "started_at": "",
}

# 话题投稿的独立进度状态：和批量生成的 generate_state 分开，
# 两边互不覆盖（用户可能同时点了批量生成和话题投稿）。锁仍共用 generate_lock，
# 因为两者最终都写同一个队列，必须串行，避免丢稿。
topic_state: dict[str, Any] = {
    "running": False,
    "topic": "",
    "column": "ai_news",
    "materials": 0,
    "article_id": "",
    "title": "",
    "error": "",
    "stage": "",
    "started_at": "",
}


def _password_ok() -> bool:
    """检查请求是否通过了密码验证。

    支持 Basic Auth / query / JSON 三种入口。验证成功后写入 session（签名 cookie），
    之后同一浏览器内的所有操作（复制/预览/保存/删除/生成）自动免密，
    不再每次弹密码框。
    """
    password = config.APP_PASSWORD
    if not password:
        return True  # 没设密码则不限制（本地开发用）

    # 0. 本会话已经验证过（关键：后续 ajax 请求不再重复索要密码）
    if session.get("authed"):
        return True

    ok = False
    # 1. query 参数（微信推送链接里带 ?pwd=xxx，点开即进）
    if request.args.get("pwd") == password:
        ok = True
    # 2. HTTP Basic Auth（浏览器弹窗输入）
    if not ok:
        import base64

        auth = request.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:]).decode("utf-8")
                if decoded.split(":", 1)[-1] == password:
                    ok = True
            except (ValueError, UnicodeDecodeError):
                pass
    # 3. JSON body（网页内的 ajax 请求兜底）
    if not ok:
        data = request.get_json(silent=True) or {}
        if data.get("pwd") == password:
            ok = True

    # 任一入口通过 → 记住本次会话，后续不再要密码
    if ok:
        session["authed"] = True
    return ok


@app.before_request
def require_password() -> Response | None:
    """公网部署时的密码保护；没设密码则不限制。"""
    if _password_ok():
        return None
    return Response(
        "请输入访问密码",
        status=401,
        # realm 必须是 ASCII：Werkzeug 用 latin-1 编码 header，中文会抛
        # UnicodeEncodeError 导致请求挂起（生产环境设密码后实测踩到）。
        headers={"WWW-Authenticate": 'Basic realm="AutoContent Review"'},
    )


@app.template_filter("hot_fmt")
def hot_fmt(value: int) -> str:
    """把热度数字格式化成易读形式，如 1185万。"""
    if not value:
        return ""
    if value >= 10000:
        return f"{value / 10000:.0f}万"
    return str(value)


def find_article(queue: list[dict[str, Any]], article_id: str) -> int:
    """按 id 找稿件下标，找不到返回 -1。"""
    for index, item in enumerate(queue):
        if item["id"] == article_id:
            return index
    return -1


def compute_stats(queue: list[dict[str, Any]]) -> dict[str, int]:
    """计算看板统计数据。"""
    counts = Counter(item["status"] for item in queue)
    today = datetime.now().date().isoformat()
    today_count = sum(
        1 for item in queue if item["created_at"][:10] == today
    )
    total = len(queue)
    approved = counts.get("approved", 0)
    return {
        "pending": counts.get("pending", 0),
        "approved": approved,
        "rejected": counts.get("rejected", 0),
        "all": total,
        "today": today_count,
        "rate": round(approved / total * 100) if total else 0,
    }


@app.route("/")
def index() -> str:
    """审核主页，按状态过滤显示稿件。"""
    queue = load_queue()
    status = request.args.get("status", "pending")
    if status != "all":
        queue = [item for item in queue if item["status"] == status]

    # 栏目筛选：github / ai_news / ai_sidebiz。空=全部栏目。
    # 老稿件没有 column 字段，这里用 classify_column 按标题关键词兜底归类，
    # 只在渲染副本上补，不回写队列。
    column = request.args.get("column", "").strip()
    if status == "all":
        # 「全部」tab 不参与栏目筛选：即使 URL 带了 column 也忽略，
        # 配合模板隐藏筛选栏，保证这一页看到的就是全部稿件。
        column = ""
    for item in queue:
        if not item.get("column"):
            item["column"] = classify_column(item)
    if column in config.COLUMN_LABELS:
        queue = [item for item in queue if item.get("column") == column]

    counts = compute_stats(load_queue())

    # 未读红点统计：只数 GitHub精选、待审核、带 unread 标记的稿。
    # 其他栏目不冒红点；老稿无该字段视为已读。
    # 用户在待审核 tab 看到红点，点「预览成品」后由 /mark-read 清掉。
    unread_count = sum(
        1 for a in load_queue()
        if a.get("status") == "pending"
        and a.get("unread")
        and a.get("column") == "github"
    )

    # 排版校验：把「粘到公众号会不会掉格式」提前算出来，显示在卡片上。
    # 查两层——转换产物（防转换器出 bug）+ 原始正文（防外部样式被静默丢弃）。
    # 只加在渲染用的副本里，不回写队列，避免数据污染。
    articles = []
    for item in queue:
        row = dict(item)
        body = item.get("body", "")
        checks = wechat.validate_source(body) + wechat.validate_html(wechat.to_wechat_html(body))
        row["fmt"] = wechat.summarize_issues(checks)
        row["tone"] = ai_tone_check(body)
        # 贴图文案（金句/配文/话题）：只在渲染副本上带，不回写队列
        row["sticker_copy"] = sticker_copy_mod.load_copy(item.get("id", ""))
        articles.append(row)

    # 日历：按日期分组 + 未来三周节日提醒（只展示与提醒，不改自动生成主链路）
    full_queue = load_queue()
    cal_queue = full_queue  # 日历看全部稿件，不受当前状态过滤影响
    return render_template(
        "review.html",
        articles=articles,
        counts=counts,
        daily_total=config.BATCH_SIZE,
        unread_count=unread_count,
        current=status,
        column=column,
        column_labels=config.COLUMN_LABELS,
        review_url=config.REVIEW_URL,
        publish_ready=publish_mod.configured(),
        analytics=analytics.summarize(),
        analytics_records=analytics.load_records(),
        profile=profile_mod.load(),
        profile_dims=profile_mod.DIMENSIONS,
        publish_today=publish_plan_mod.today_plan(),
        publish_week=publish_plan_mod.week_plan(),
        publish_reminder=publish_plan_mod.reminder(),
        publish_writing=publish_plan_mod.writing_summary(),
        publish_enabled=getattr(config, "USE_PUBLISH_PLAN", True),
        cal_days=content_calendar.group_by_date(cal_queue),
        cal_upcoming=content_calendar.upcoming(21),
        cal_suggestion=content_calendar.suggestion(),
        platforms=wechat.platform_list(),
        platform_metas={p: wechat.platform_meta(p) for p in wechat.platform_list()},
        sticker_enabled=getattr(config, "USE_STICKER_COPY", True),
        series_enabled=getattr(config, "USE_SERIES", True),
        series=series_mod.progress(),
        series_extend_count=getattr(config, "SERIES_EXTEND_COUNT", 3),
        toutiao_enabled=getattr(config, "TOUTIAO_ENABLED", True),
        toutiao_ready=toutiao_publish.playwright_ready(),
        toutiao_logged_in=toutiao_publish.configured(),
        baijia_ready=baijia_publish.playwright_ready(),
        baijia_logged_in=baijia_publish.configured(),
    )


def _column_quotas(column: str, count: int) -> dict[str, int] | None:
    """把网页选的栏目转成流水线配额。

    - all：返回 None，走旧混合抓稿逻辑（网页手动生成的默认行为）。
    - 某个栏目：返回 {栏目: count}，只抓这一类，生成 count 篇。
    """
    if column == "all" or not column:
        return None
    return {column: count}


def _generate_worker(count: int, demo: bool, column: str = "all") -> None:
    """后台线程：跑生成流水线，把进度/结果写回 generate_state。

    持锁贯穿整个生成过程（前端再点会收到 409），结束才释放。
    异常也写回状态，前端轮询能看到具体错误，不再靠 504 猜。
    """
    # systemd 下 stdout 默认块缓冲，pipeline 的 print 会攒着不刷到 journalctl，
    # 用户盯着日志只看到轮询访问、没有任何写稿进度，误以为卡死。改成行缓冲。
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    generate_state.update({
        "running": True, "done": 0, "total": count,
        "created": 0, "demo": demo, "error": "", "column": column,
        "stage": "正在启动", "started_at": datetime.now().isoformat(timespec="seconds"),
    })

    def on_progress(done: int, total: int, stage: str) -> None:
        generate_state["done"] = done
        generate_state["total"] = total
        generate_state["stage"] = stage
        print(f"[generate] {stage}（{done}/{total}）", flush=True)

    try:
        quotas = _column_quotas(column, count)
        created = run_pipeline(count, demo, progress=on_progress, quotas=quotas)
        generate_state["created"] = len(created)
        generate_state["stage"] = "已完成"
    except Exception as exc:  # noqa: BLE001 - 后台任务不能把服务打挂
        generate_state["error"] = f"{type(exc).__name__}: {exc}"
        generate_state["stage"] = "出错了"
        print(f"[generate] 线程异常: {exc}", flush=True)
        import traceback
        traceback.print_exc()
    finally:
        generate_state["done"] = generate_state["total"]
        generate_state["running"] = False
        generate_lock.release()


@app.route("/generate", methods=["POST"])
def generate() -> Any:
    """网页端一键生成：立即返回，后台线程慢慢写，前端轮询 /generate/status。

    改成异步的原因：一次写多篇要几分钟，同步请求会被 nginx 60s 超时掐断成 504，
    浏览器报错但服务端还在写，用户重复点又撞锁。异步后请求秒回，彻底绕开网关超时。
    """
    data = request.get_json(silent=True) or {}
    count = int(data.get("count", config.BATCH_SIZE))
    count = max(1, min(count, 20))  # 限制 1-20，防止误操作刷爆

    # 栏目筛选：只接受 all 或已定义的栏目键，非法值直接拒绝而不是静默全量生成
    column = str(data.get("column", "all") or "all").strip()
    allowed_columns = {"all", *config.COLUMN_LABELS.keys()}
    if column not in allowed_columns:
        return jsonify({
            "ok": False,
            "error": f"未知栏目：{column}",
        }), 400

    # 没填 API key 就自动走 demo，保证网页端永远能跑
    demo = not bool(config.AI_API_KEY)

    if not generate_lock.acquire(blocking=False):
        return jsonify({
            "ok": False,
            "error": "正在生成中，请稍候",
            "state": dict(generate_state),
        }), 409

    threading.Thread(
        target=_generate_worker, args=(count, demo, column), daemon=True
    ).start()
    return jsonify({
        "ok": True, "started": True, "total": count,
        "demo": demo, "column": column,
    })


@app.route("/generate/status")
def generate_status() -> Any:
    """前端轮询：返回生成进度。页面刷新后也能重新读到当前状态。"""
    return jsonify(dict(generate_state))


def _topic_worker(
    topic: str, column: str, demo: bool, body: str = ""
) -> None:
    """话题投稿后台线程：素材 → 复用写稿链路成稿 → 入队。

    body 非空时=user 粘贴的原文，直接用它当素材（不联网搜），保证写的就是原文；
    body 为空时=老逻辑，拿 topic 当关键词联网搜素材。

    全程持 generate_lock（与批量生成/优化共用），因为最终都要写同一个队列，
    并发会丢稿。异常写回 topic_state，前端轮询能看到具体错误。
    """
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    topic_state.update({
        "running": True, "topic": topic, "column": column, "materials": 0,
        "article_id": "", "title": "", "error": "", "stage": "正在联网搜索素材",
        "started_at": datetime.now().isoformat(timespec="seconds"),
    })
    try:
        if not getattr(config, "USE_TOPIC_RESEARCH", True):
            raise RuntimeError("话题投稿功能已在配置里关闭（USE_TOPIC_RESEARCH=0）")

        # 1. 素材来源：有粘贴原文就直接用，否则联网搜
        if body:
            researched = topic_research.research_from_text(topic, body)
            topic_state["stage"] = "正在按你粘贴的原文写稿"
        else:
            researched = topic_research.research(topic)
        if not researched["ok"]:
            topic_state["stage"] = "没搜到素材"
            topic_state["error"] = researched["reason"]
            return
        topic_state["materials"] = len(researched["materials"])
        topic_state["stage"] = (
            f"搜到 {len(researched['materials'])} 条素材，正在写稿"
        )
        print(f"[topic] 话题「{topic}」搜到 {len(researched['materials'])} 条素材", flush=True)

        # 2. 复用 pipeline 的写稿链路（同一套真实性校验、结构自检、扩写）
        item = topic_research.build_topic_item(researched, column)
        from core.pipeline import make_article, cleanup_queue, save_queue

        article = make_article(item, demo)
        queue = load_queue()
        queue.insert(0, article)
        queue, _ = cleanup_queue(queue)
        save_queue(queue)

        # 每篇强制配贴图文案（与 pipeline.run / series 一致，2026-11-30 复盘）
        if getattr(config, "AUTO_STICKER_COPY", True):
            try:
                sticker_copy_mod.generate_copy(article)
            except Exception as exc:  # noqa: BLE001 - 贴图失败不影响成稿
                print(f"[topic] 贴图文案生成失败（不影响成稿）：{exc}", flush=True)

        topic_state["article_id"] = article["id"]
        topic_state["title"] = article["title"]
        topic_state["stage"] = "已完成，稿件已进待审核"
        print(f"[topic] 成稿「{article['title']}」（{article['id']}）", flush=True)
    except Exception as exc:  # noqa: BLE001 - 后台线程不能把服务打挂
        topic_state["error"] = f"{type(exc).__name__}: {exc}"
        topic_state["stage"] = "出错了"
        print(f"[topic] 线程异常: {exc}", flush=True)
        import traceback
        traceback.print_exc()
    finally:
        topic_state["running"] = False
        generate_lock.release()


@app.route("/topic/generate", methods=["POST"])
def topic_generate() -> Any:
    """话题投稿：用户给新闻话题，联网搜素材后写成热文入审核队列。

    和 /generate 一样异步：搜素材 + 写稿要几十秒到几分钟，
    同步请求会被 nginx 60s 超时掐断。这里秒回，前端轮询 /topic/status。
    """
    data = request.get_json(silent=True) or {}
    topic = str(data.get("topic", "") or "").strip()
    body = str(data.get("body", "") or "").strip()
    if not topic and not body:
        return jsonify({"ok": False, "error": "请填话题或粘贴正文"}), 400
    if len(topic) > 200:
        return jsonify({"ok": False, "error": "标题太长了（最多 200 字）"}), 400
    # 填了链接却没贴正文：服务器抓不到多数站点正文（反爬），
    # 硬搜只会写出跟原文无关的文章，这里直接拦下并说明怎么做。
    looks_like_url = bool(re.match(r"^(https?://|www\.)", topic, re.I))
    if looks_like_url and not body:
        return jsonify({
            "ok": False,
            "error": "话题投稿不能直接填链接——服务器抓不到这类网页正文，会写出不相干的文章。请把文章标题填在「话题」、正文粘贴到下面的「原文正文」框再提交。",
        }), 400

    column = str(data.get("column", "ai_news") or "ai_news").strip()
    # github 专栏是结构化深度稿，话题投稿的素材是新闻搜索，不匹配，这里不接受
    if column not in ("ai_news", "ai_sidebiz"):
        column = "ai_news"

    demo = not bool(config.AI_API_KEY)
    if not generate_lock.acquire(blocking=False):
        return jsonify({
            "ok": False, "error": "正在生成中，请稍候", "state": dict(topic_state),
        }), 409

    threading.Thread(
        target=_topic_worker, args=(topic, column, demo, body), daemon=True
    ).start()
    return jsonify({
        "ok": True, "started": True, "topic": topic,
        "column": column, "demo": demo,
        "from_body": bool(body),
    })


@app.route("/topic/status")
def topic_status() -> Any:
    """话题投稿进度轮询。"""
    return jsonify(dict(topic_state))


# ---- 副业连载系列（2026-11-28）----
# 系列规划/成稿都要调 AI，走异步线程 + 复用 generate_lock 保护队列，
# 状态独立字典，和批量生成/话题投稿互不覆盖。
series_state: dict[str, Any] = {
    "running": False, "action": "", "error": "", "stage": "", "episode_no": 0,
    "started_at": 0.0, "heartbeat": 0.0,
}


def _series_set_stage(message: str) -> None:
    """更新系列任务阶段文案和心跳时间（前端据此显示已耗时）。"""
    series_state["stage"] = message
    series_state["heartbeat"] = time.time()


def _series_plan_worker(theme: str, total: int) -> None:
    """后台线程：AI 规划系列大纲。"""
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    now = time.time()
    series_state.update({
        "running": True, "action": "plan", "error": "", "stage": "正在规划大纲",
        "episode_no": 0, "started_at": now, "heartbeat": now,
    })
    try:
        r = series_mod.plan_series(theme, total, notify=_series_set_stage)
        if r["ok"]:
            _series_set_stage(f"已规划 {len(r['series']['episodes'])} 期，可开始生成")
        else:
            series_state["error"] = r["error"]
            _series_set_stage("规划失败")
    except Exception as exc:  # noqa: BLE001
        series_state["error"] = f"{type(exc).__name__}: {exc}"
        _series_set_stage("出错了")
        print(f"[series] 规划异常: {exc}", flush=True)
    finally:
        series_state["running"] = False
        generate_lock.release()


def _series_extend_worker(count: int) -> None:
    """后台线程：为当前系列续写后续几期大纲。"""
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    now = time.time()
    series_state.update({
        "running": True, "action": "extend", "error": "",
        "stage": f"正在规划后续 {count} 期大纲", "episode_no": 0,
        "started_at": now, "heartbeat": now,
    })
    try:
        r = series_mod.extend_series(count, notify=_series_set_stage)
        if r["ok"]:
            _series_set_stage(f"已新增 {r['appended']} 期大纲，可继续写稿")
        else:
            series_state["error"] = r["error"]
            _series_set_stage("续写失败")
    except Exception as exc:  # noqa: BLE001
        series_state["error"] = f"{type(exc).__name__}: {exc}"
        _series_set_stage("出错了")
        print(f"[series] 续写大纲异常: {exc}", flush=True)
    finally:
        series_state["running"] = False
        generate_lock.release()


def _series_next_worker(episode_no: int | None = None) -> None:
    """后台线程：生成系列下一期，或手动提前写指定期号。"""
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    label = f"第 {episode_no} 期" if episode_no else "下一期"
    now = time.time()
    series_state.update({
        "running": True, "action": "next", "error": "",
        "stage": f"正在搜素材写{label}", "episode_no": 0,
        "started_at": now, "heartbeat": now,
    })
    try:
        # 手动点「写下一期 / 写这期」不受周二/周四自动发布日限制
        r = series_mod.generate_episode(
            episode_no=episode_no, demo=not bool(config.AI_API_KEY), force=True,
            notify=_series_set_stage,
        )
        if r["ok"]:
            series_state["episode_no"] = r["episode_no"]
            _series_set_stage(f"第 {r['episode_no']} 期已成稿，已进待审核")
        else:
            series_state["error"] = r["error"]
            _series_set_stage("生成失败")
    except Exception as exc:  # noqa: BLE001
        series_state["error"] = f"{type(exc).__name__}: {exc}"
        _series_set_stage("出错了")
        print(f"[series] 成稿异常: {exc}", flush=True)
    finally:
        series_state["running"] = False
        generate_lock.release()


@app.route("/series/plan", methods=["POST"])
def series_plan() -> Any:
    """创建系列：AI 一次规划大纲。异步，前端轮询 /series/status。"""
    if not getattr(config, "USE_SERIES", True):
        return jsonify({"ok": False, "error": "系列功能已关闭"}), 400
    data = request.get_json(silent=True) or {}
    theme = str(data.get("theme", "") or "").strip()[:80]
    total = data.get("total", config.SERIES_TOTAL)
    try:
        total = int(total)
    except (TypeError, ValueError):
        total = config.SERIES_TOTAL
    if not generate_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "正在生成中，请稍候"}), 409
    threading.Thread(
        target=_series_plan_worker, args=(theme, total), daemon=True
    ).start()
    return jsonify({"ok": True, "started": True, "theme": theme, "total": total})


@app.route("/series/next", methods=["POST"])
def series_next() -> Any:
    """生成系列下一期：搜素材+成稿+入队。异步。
    可选 body {"no": N}：手动提前写系列内第 N 期（不受顺序与发布日限制）。
    """
    if not getattr(config, "USE_SERIES", True):
        return jsonify({"ok": False, "error": "系列功能已关闭"}), 400
    data = request.get_json(silent=True) or {}
    episode_no = data.get("no")
    if episode_no is not None:
        try:
            episode_no = int(episode_no)
            if episode_no < 1:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "期号不对"}), 400
    if not generate_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "正在生成中，请稍候"}), 409
    threading.Thread(
        target=_series_next_worker, args=(episode_no,), daemon=True
    ).start()
    return jsonify({"ok": True, "started": True, "no": episode_no})


@app.route("/series/extend", methods=["POST"])
def series_extend() -> Any:
    """手动为当前系列续写后续几期大纲。异步，前端轮询 /series/status。"""
    if not getattr(config, "USE_SERIES", True):
        return jsonify({"ok": False, "error": "系列功能已关闭"}), 400
    data = request.get_json(silent=True) or {}
    try:
        count = int(data.get("count", getattr(config, "SERIES_EXTEND_COUNT", 3)))
    except (TypeError, ValueError):
        count = getattr(config, "SERIES_EXTEND_COUNT", 3)
    count = max(1, min(10, count))
    if not generate_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "正在生成中，请稍候"}), 409
    threading.Thread(
        target=_series_extend_worker, args=(count,), daemon=True
    ).start()
    return jsonify({"ok": True, "started": True, "count": count})


@app.route("/series/status")
def series_status() -> Any:
    """系列操作进度 + 当前系列进度。"""
    task = dict(series_state)
    if task.get("running") and task.get("started_at"):
        task["elapsed"] = round(max(0.0, time.time() - task["started_at"]), 1)
    return jsonify({
        "task": task,
        "progress": series_mod.progress(),
    })


@app.route("/series/episode/edit", methods=["POST"])
def series_episode_edit() -> Any:
    """编辑某一期的主题/角度/钩子（改大纲，不影响已完成稿）。"""
    data = request.get_json(silent=True) or {}
    no = data.get("no")
    try:
        no = int(no)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "期数不对"}), 400
    plan = series_mod.load_plan()
    series = plan.get("current")
    if not series:
        return jsonify({"ok": False, "error": "没有系列"}), 400
    ep = next((e for e in series.get("episodes", []) if int(e.get("no", 0)) == no), None)
    if not ep:
        return jsonify({"ok": False, "error": "找不到这一期"}), 400
    if ep.get("status") == "done":
        return jsonify({"ok": False, "error": "已完成期不能改（稿已生成）"}), 400
    for field in ("topic", "angle", "hook"):
        if field in data and str(data[field]).strip():
            ep[field] = str(data[field]).strip()[:120]
    series_mod.save_plan(plan)
    return jsonify({"ok": True})


@app.route("/series/archive", methods=["POST"])
def series_archive() -> Any:
    """归档当前系列（写完后清空，可开新系列）。"""
    plan = series_mod.load_plan()
    if not plan.get("current"):
        return jsonify({"ok": False, "error": "没有系列"}), 400
    plan["history"].append(plan["current"])
    plan["history"] = plan["history"][-5:]
    plan["current"] = None
    series_mod.save_plan(plan)
    return jsonify({"ok": True})


def _optimize_worker(article_id: str, advice: str) -> None:
    """后台线程：跑 AI 重写，把结果/错误写回 optimize_state，结束释放锁。

    持锁贯穿全程（前端再点会收到 409），异常也写回状态，前端轮询能看到具体错误，
    不再靠 nginx 504 猜。这和 _generate_worker 是同一套模式。
    """
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    optimize_state.update({
        "running": True, "article_id": article_id, "title": "",
        "error": "", "stage": "正在读取原稿",
        "started_at": datetime.now().isoformat(timespec="seconds"),
    })
    try:
        optimize_state["stage"] = "AI 正在重写，通常几十秒"
        reason: dict[str, Any] = {}
        updated = optimize_article(article_id, advice=advice, reason=reason)
        if updated is None:
            # 区分原因：以前一律说「AI 不可用或结构校验没过」，重写跟旧稿几乎
            # 一样时也混在这句里，用户以为成功了但正文没变（2026-12-29）。
            code = reason.get("code", "")
            if code == "same":
                optimize_state["error"] = (
                    "重写结果和原稿几乎一样，等于没改，原稿未改动；"
                    "请把建议写具体些（比如换什么切入角度、必须突出哪些关键词）再试"
                )
            elif code == "advice":
                terms = "、".join(reason.get("terms") or [])
                optimize_state["error"] = (
                    f"重写后仍出现「{terms}」，没按建议删掉，原稿未改动；"
                    "请再试一次，或把要删的内容写得更明确（如：Coze、扣子 都不能出现）"
                )
            elif code == "structure":
                optimize_state["error"] = "重写稿没通过结构校验，原稿未改动，请稍后重试"
            else:
                optimize_state["error"] = "AI 暂时不可用，原稿未改动，请稍后重试"
        else:
            optimize_state["title"] = updated.get("title", "")
            optimize_state["stage"] = "重写完成"
    except Exception as exc:  # noqa: BLE001 - 后台线程不能把服务打挂
        optimize_state["error"] = f"{type(exc).__name__}: {exc}"
        optimize_state["stage"] = "出错了"
        print(f"[optimize] 线程异常: {exc}", flush=True)
        import traceback
        traceback.print_exc()
    finally:
        optimize_state["running"] = False
        generate_lock.release()


@app.route("/optimize", methods=["POST"])
def optimize() -> Any:
    """AI优化：提交秒回，后台线程重写，前端轮询 /optimize/status。

    改成异步的原因：同步调 AI 会被 nginx 60s 代理超时掐成 504（2026-12-22 实测），
    浏览器以为失败但服务端其实还在写。异步后请求秒回，彻底绕开网关超时。
    """
    data = request.get_json(silent=True) or {}
    article_id = data.get("id", "")
    if not article_id:
        return jsonify({"ok": False, "error": "缺少稿件 id"}), 400
    # 用户在审核页手填的重写建议（可留空）；只影响风格/结构/侧重点，不覆盖真实性红线
    advice = data.get("advice", "")

    if not generate_lock.acquire(blocking=False):
        return jsonify({
            "ok": False,
            "error": "正在生成或优化中，请稍候",
            "state": dict(optimize_state),
        }), 409

    threading.Thread(
        target=_optimize_worker, args=(article_id, advice), daemon=True
    ).start()
    return jsonify({"ok": True, "started": True, "id": article_id})


@app.route("/optimize/status")
def optimize_status() -> Any:
    """前端轮询：返回单篇重写进度。页面刷新后也能重新读到当前状态。"""
    return jsonify(dict(optimize_state))


@app.route("/retitle", methods=["POST"])
def retitle() -> Any:
    """换标题：只生成 3 个候选返回，不写回队列，由用户挑一个再调 /title/apply。

    和 /optimize 分开两步，是因为标题是打开率的关键，不能让 AI 悄悄定。
    """
    data = request.get_json(silent=True) or {}
    article_id = data.get("id", "")
    if not article_id:
        return jsonify({"ok": False, "error": "缺少稿件 id"}), 400

    queue = load_queue()
    article = next((a for a in queue if a.get("id") == article_id), None)
    if article is None:
        return jsonify({"ok": False, "error": "稿件不存在"}), 404

    # 兜底：任何异常都必须返回 JSON，否则 Flask 会吐 500 HTML 错误页，
    # 前端 res.json() 解析失败只会报 "Unexpected token '<'"，用户看不出原因。
    try:
        candidates = regenerate_titles(article)
    except Exception as exc:
        print(f"  /retitle 异常：{exc}")
        return jsonify({
            "ok": False,
            "error": "换标题时服务内部出错，原标题未改动，请稍后重试",
        })
    if not candidates:
        return jsonify({
            "ok": False,
            "error": "换标题失败：AI 暂时不可用或候选不合格，原标题未改动",
        })
    return jsonify({"ok": True, "id": article_id, "candidates": candidates})


@app.route("/title/apply", methods=["POST"])
def title_apply() -> Any:
    """应用用户选中的标题。只动 title 一个字段，正文/状态/头图都不碰。"""
    data = request.get_json(silent=True) or {}
    article_id = data.get("id", "")
    title = (data.get("title") or "").strip()
    if not article_id or not title:
        return jsonify({"ok": False, "error": "缺少稿件 id 或标题"}), 400

    if not generate_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "正在生成或优化中，请稍候"}), 409
    try:
        updated = apply_title(article_id, title)
    finally:
        generate_lock.release()

    if updated is None:
        return jsonify({"ok": False, "error": "应用失败：稿件不存在或标题不合法"})
    return jsonify({"ok": True, "id": updated["id"], "title": updated["title"]})


@app.route("/analytics/record", methods=["POST"])
def analytics_record() -> Any:
    """录入/更新一篇稿的发布后数据。按 article_id 去重，重复录入会覆盖。"""
    data = request.get_json(silent=True) or {}
    article_id = data.get("id", "")
    if not article_id:
        return jsonify({"ok": False, "error": "缺少稿件 id"}), 400

    queue = load_queue()
    article = next((a for a in queue if a.get("id") == article_id), None)
    if article is None:
        return jsonify({"ok": False, "error": "稿件不存在（可能已被清理）"}), 404

    try:
        record = analytics.upsert(
            article,
            data,
            formula=data.get("formula", ""),
            channel=data.get("channel", ""),
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "record": record})


@app.route("/analytics/delete", methods=["POST"])
def analytics_delete() -> Any:
    """删除一条复盘记录。"""
    data = request.get_json(silent=True) or {}
    article_id = data.get("id", "")
    if not article_id or not analytics.remove(article_id):
        return jsonify({"ok": False, "error": "记录不存在"}), 404
    return jsonify({"ok": True})


@app.route("/profile/save", methods=["POST"])
def profile_save() -> Any:
    """保存账号画像六维。改动下次生成/改写/换标题时生效，不动已有稿件。"""
    data = request.get_json(silent=True) or {}
    profile_mod.save(data)
    return jsonify({"ok": True, "profile": profile_mod.load()})


@app.route("/profile/sync", methods=["POST"])
def profile_sync() -> Any:
    """把复盘结论写回画像的标题/来源偏好，形成闭环。"""
    before = profile_mod.load()
    updated = profile_mod.sync_from_analytics()
    # 只有真的写回了新经验才算同步成功——画像里本来就有手填偏好时不误报
    synced = (
        updated.get("title_preference", "") != before.get("title_preference", "")
        or updated.get("source_preference", "") != before.get("source_preference", "")
    )
    return jsonify({
        "ok": True,
        "synced": synced,
        "title_preference": updated.get("title_preference", ""),
        "source_preference": updated.get("source_preference", ""),
        "synced_at": updated.get("synced_at", ""),
    })


@app.route("/notify", methods=["POST"])
def push_notify() -> Any:
    """把当前待审稿推送到微信。没配 key 时返回明确提示。"""
    data = request.get_json(silent=True) or {}
    demo = bool(data.get("demo", False))
    ok = notifier.notify(review_url=config.REVIEW_URL, demo=demo)
    if demo:
        return jsonify({"ok": True, "demo": True})
    if not ok:
        return jsonify({
            "ok": False,
            "error": "推送失败：检查 .env 的 SERVERCHAN_KEY 是否已配置",
        })
    return jsonify({"ok": True})


@app.route("/update", methods=["POST"])
def update() -> Any:
    """更新稿件标题、正文或状态。"""
    data = request.get_json(silent=True) or {}
    article_id = data.get("id", "")
    queue = load_queue()
    index = find_article(queue, article_id)

    if index == -1:
        return jsonify({"ok": False, "error": "稿件不存在"}), 404

    old_status = queue[index].get("status")
    for field in ("title", "body", "status"):
        if field in data:
            queue[index][field] = data[field]
    queue[index]["updated_at"] = datetime.now().isoformat(timespec="seconds")

    # 真正切换到"已通过"时记录 approved_at 作为 30 天保留期起算点。
    # 已是 approved 的稿件再次编辑不刷新，避免频繁小改让它永远不过期。
    new_status = queue[index].get("status")
    if new_status == "approved" and old_status != "approved":
        queue[index]["approved_at"] = datetime.now().isoformat(timespec="seconds")
        # 首次通过 → 后台自动生成公众号头图（不阻塞页面，失败也不影响通过）
        if not queue[index].get("cover"):
            queue[index]["cover_state"] = "generating"
            save_queue(queue)
            threading.Thread(
                target=_cover_worker,
                args=(article_id,),
                daemon=True,
            ).start()
            return jsonify({"ok": True, "cover": "generating"})

    save_queue(queue)
    return jsonify({"ok": True})


def _cover_worker(article_id: str) -> None:
    """后台线程：生成头图后写回队列。失败只记状态，不动稿件。"""
    try:
        queue = load_queue()
        index = find_article(queue, article_id)
        if index == -1:
            return
        path = cover_mod.generate_cover(queue[index], force=True)
        queue = load_queue()
        index = find_article(queue, article_id)
        if index == -1:
            return
        if path:
            queue[index]["cover"] = path
            queue[index]["cover_at"] = datetime.now().isoformat(timespec="seconds")
            queue[index]["cover_state"] = "done"
        else:
            queue[index]["cover_state"] = "failed"
        save_queue(queue)
    except Exception as exc:  # noqa: BLE001 - 后台任务不能把服务打挂
        print(f"[cover] 线程异常 {article_id}: {exc}")


@app.route("/cover/<article_id>")
def cover_file(article_id: str) -> Any:
    """返回该稿件的头图文件。"""
    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"error": "稿件不存在"}), 404

    rel = queue[index].get("cover")
    if not rel:
        return jsonify({"error": "还没有头图"}), 404

    path = Path(__file__).resolve().parent / rel
    if not path.exists():
        return jsonify({"error": "头图文件丢失"}), 404

    # 换一张会覆盖同名文件：必须禁用缓存，否则浏览器一直显示旧图
    resp = send_file(path, mimetype="image/jpeg", max_age=0)
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.route("/cover/<article_id>/regenerate", methods=["POST"])
def cover_regenerate(article_id: str) -> Any:
    """手动换一张头图（覆盖旧的）。"""
    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"ok": False, "error": "稿件不存在"}), 404

    if queue[index].get("cover_state") == "generating":
        return jsonify({"ok": False, "error": "正在生成中，请稍候"}), 409

    queue[index]["cover_state"] = "generating"
    save_queue(queue)
    threading.Thread(target=_cover_worker, args=(article_id,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/sticker/<article_id>/copy", methods=["POST"])
def sticker_copy_generate(article_id: str) -> Any:
    """从稿件提炼贴图文案（金句 + 配文 + 话题），返回可直接复制的纯文本。"""
    if not getattr(config, "USE_STICKER_COPY", True):
        return jsonify({"ok": False, "error": "贴图文案功能已关闭"}), 403
    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"ok": False, "error": "稿件不存在"}), 404
    meta = sticker_copy_mod.generate_copy(queue[index], force=True)
    if not meta:
        return jsonify({"ok": False, "error": "文案生成失败"}), 500
    return jsonify({"ok": True, **meta})


@app.route("/publish/<article_id>", methods=["POST"])
def publish_draft(article_id: str) -> Any:
    """把稿件推进公众号草稿箱（不直接群发，人还要进后台点发表）。

    前置：.env 配了 WECHAT_APPID/WECHAT_SECRET，后台 IP 白名单加了服务器，
    这篇已经生成头图。缺哪项就报哪项，不吞错误。
    """
    if not publish_mod.configured():
        return jsonify({
            "ok": False,
            "error": "还没配公众号凭据。在 .env 里加 WECHAT_APPID 和 WECHAT_SECRET，"
                     "并把服务器 IP 加到后台 IP 白名单，然后重启服务",
        }), 400

    data = request.get_json(silent=True) or {}
    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"ok": False, "error": "稿件不存在"}), 404

    if queue[index].get("status") != "approved":
        return jsonify({"ok": False, "error": "先审核通过再推草稿箱"}), 400

    # 兼容「改完标题直接推草稿」：请求体带最新 title/body 时先落盘，
    # 保证公众号草稿和队列里的标题一致，刷新页面也不会退回旧标题。
    changed = False
    for field in ("title", "body"):
        if field in data and isinstance(data[field], str):
            queue[index][field] = data[field]
            changed = True
    if changed:
        queue[index]["updated_at"] = datetime.now().isoformat(timespec="seconds")
        save_queue(queue)

    try:
        result = publish_mod.publish_article(queue[index])
    except publish_mod.PublishError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001 - 网络等意外不能把页面搞挂
        return jsonify({"ok": False, "error": f"推送失败：{exc}"}), 500

    # 回写草稿 id，重复点也不会重复创建（前端据此提示"再点会新建一条"）
    queue = load_queue()
    index = find_article(queue, article_id)
    if index != -1:
        queue[index]["draft_id"] = result["media_id"]
        queue[index]["draft_at"] = datetime.now().isoformat(timespec="seconds")
        save_queue(queue)

    return jsonify({"ok": True, "media_id": result["media_id"], "title": result["title"]})


# ---- 头条号自动存草稿（只存草稿，不发布）----
toutiao_draft_state: dict[str, Any] = {"running": False, "article_id": "", "message": "", "result": None}


@app.route("/toutiao/status", methods=["GET", "POST"])
def toutiao_status() -> Any:
    """头条能力状态：Playwright 装没装、登录没登录、登录二维码进度。"""
    return jsonify({
        "enabled": getattr(config, "TOUTIAO_ENABLED", True),
        "playwright_ready": toutiao_publish.playwright_ready(),
        "logged_in": toutiao_publish.configured(),
        "login": dict(toutiao_publish.login_state),
        "draft": dict(toutiao_draft_state),
    })


@app.route("/toutiao/send-code", methods=["POST"])
def toutiao_send_code() -> Any:
    """短信登录第一步：发验证码（后台会话保留，等前端提交 code）。"""
    if not getattr(config, "TOUTIAO_ENABLED", True):
        return jsonify({"ok": False, "error": "头条入口已关闭"}), 400
    if not toutiao_publish.playwright_ready():
        return jsonify({"ok": False, "error": "服务器还没装 Playwright"}), 400
    data = request.get_json(silent=True) or {}
    try:
        toutiao_publish.ToutiaoPublisher().send_code(str(data.get("phone", "")))
    except toutiao_publish.ToutiaoError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "started": True})


@app.route("/toutiao/submit-code", methods=["POST"])
def toutiao_submit_code() -> Any:
    """短信登录第二步：提交验证码，后台 worker 完成登录。"""
    data = request.get_json(silent=True) or {}
    try:
        toutiao_publish.ToutiaoPublisher().submit_code(str(data.get("code", "")))
    except toutiao_publish.ToutiaoError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@app.route("/toutiao/qr")
def toutiao_qr() -> Any:
    """返回登录二维码图片（扫码登录期间生成）。"""
    path = toutiao_publish.QR_FILE
    if not path.exists():
        return jsonify({"error": "还没有二维码"}), 404
    resp = send_file(path, mimetype="image/png", max_age=0)
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.route("/toutiao/login", methods=["POST"])
def toutiao_login() -> Any:
    """发起头条扫码登录：后台开浏览器截二维码，前端轮询 /toutiao/status。"""
    if not getattr(config, "TOUTIAO_ENABLED", True):
        return jsonify({"ok": False, "error": "头条入口已关闭（TOUTIAO_ENABLED=0）"}), 400
    if not toutiao_publish.playwright_ready():
        return jsonify({
            "ok": False,
            "error": "服务器还没装 Playwright。先 pip install playwright；"
                     "Alibaba Cloud Linux 用 playwright install chromium 后按 DEPLOYED.md 第49节补系统库",
        }), 400
    if toutiao_publish.configured():
        return jsonify({"ok": True, "already": True, "message": "头条已登录"})
    try:
        toutiao_publish.ToutiaoPublisher().start_login()
    except toutiao_publish.ToutiaoError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "started": True})


def _toutiao_draft_worker(article: dict[str, Any]) -> None:
    """后台线程：存草稿（浏览器操作慢，不能卡 HTTP 请求）。"""
    global toutiao_draft_state
    try:
        result = toutiao_publish.ToutiaoPublisher().save_draft(article)
        # 回写草稿标记到队列，重复点会提示"再存一条"
        queue = load_queue()
        index = find_article(queue, article.get("id", ""))
        if index != -1:
            queue[index]["toutiao_draft_id"] = result.get("pgc_id", "")
            queue[index]["toutiao_draft_url"] = result.get("draft_url", "")
            queue[index]["toutiao_draft_at"] = datetime.now().isoformat(timespec="seconds")
            save_queue(queue)
        toutiao_draft_state = {
            "running": False, "article_id": article.get("id", ""),
            "message": "已存到头条草稿箱，请进头条后台点发表", "result": result,
        }
    except Exception as exc:  # noqa: BLE001
        toutiao_draft_state = {
            "running": False, "article_id": article.get("id", ""),
            "message": f"存草稿失败：{exc}", "result": None,
        }


@app.route("/toutiao/draft/<article_id>", methods=["POST"])
def toutiao_draft(article_id: str) -> Any:
    """把审核通过的稿件存成头条草稿（异步，前端轮询）。"""
    global toutiao_draft_state
    if not getattr(config, "TOUTIAO_ENABLED", True):
        return jsonify({"ok": False, "error": "头条入口已关闭"}), 400
    if toutiao_draft_state.get("running"):
        return jsonify({"ok": False, "error": "正在存草稿，请稍候"}), 409

    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"ok": False, "error": "稿件不存在"}), 404
    if queue[index].get("status") != "approved":
        return jsonify({"ok": False, "error": "先审核通过再存草稿"}), 400
    if not toutiao_publish.playwright_ready():
        return jsonify({"ok": False, "error": "服务器还没装 Playwright"}), 400
    if not toutiao_publish.configured():
        return jsonify({"ok": False, "error": "头条登录态已失效，请在本地跑 local_login.py toutiao 重新登录并把 profile 搬上服务器"}), 400

    toutiao_draft_state = {"running": True, "article_id": article_id, "message": "正在存草稿…", "result": None}
    threading.Thread(
        target=_toutiao_draft_worker, args=(dict(queue[index]),), daemon=True
    ).start()
    return jsonify({"ok": True, "started": True})


# ---- 百家号自动存草稿（只存草稿，不发布；发布会触发滑块）----
baijia_draft_state: dict[str, Any] = {"running": False, "article_id": "", "message": "", "result": None}


@app.route("/baijia/status", methods=["GET", "POST"])
def baijia_status() -> Any:
    """百家号能力状态：Playwright、登录态、二维码进度、存草稿进度。"""
    return jsonify({
        "enabled": getattr(config, "TOUTIAO_ENABLED", True),
        "playwright_ready": baijia_publish.playwright_ready(),
        "logged_in": baijia_publish.configured(),
        "login": dict(baijia_publish.login_state),
        "draft": dict(baijia_draft_state),
    })


@app.route("/baijia/send-code", methods=["POST"])
def baijia_send_code() -> Any:
    """短信登录第一步：发验证码。"""
    if not getattr(config, "TOUTIAO_ENABLED", True):
        return jsonify({"ok": False, "error": "百家号入口已关闭"}), 400
    if not baijia_publish.playwright_ready():
        return jsonify({"ok": False, "error": "服务器还没装 Playwright"}), 400
    data = request.get_json(silent=True) or {}
    try:
        baijia_publish.BaijiaPublisher().send_code(str(data.get("phone", "")))
    except baijia_publish.BaijiaError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "started": True})


@app.route("/baijia/submit-code", methods=["POST"])
def baijia_submit_code() -> Any:
    """短信登录第二步：提交验证码。"""
    data = request.get_json(silent=True) or {}
    try:
        baijia_publish.BaijiaPublisher().submit_code(str(data.get("code", "")))
    except baijia_publish.BaijiaError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@app.route("/baijia/qr")
def baijia_qr() -> Any:
    path = baijia_publish.QR_FILE
    if not path.exists():
        return jsonify({"error": "还没有二维码"}), 404
    resp = send_file(path, mimetype="image/png", max_age=0)
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.route("/baijia/login", methods=["POST"])
def baijia_login() -> Any:
    if not getattr(config, "TOUTIAO_ENABLED", True):
        return jsonify({"ok": False, "error": "百家号入口已关闭（TOUTIAO_ENABLED=0）"}), 400
    if not baijia_publish.playwright_ready():
        return jsonify({
            "ok": False,
            "error": "服务器还没装 Playwright。先 pip install playwright；"
                     "Alibaba Cloud Linux 用 playwright install chromium 后按 DEPLOYED.md 第49节补系统库",
        }), 400
    if baijia_publish.configured():
        return jsonify({"ok": True, "already": True, "message": "百家号已登录"})
    try:
        baijia_publish.BaijiaPublisher().start_login()
    except baijia_publish.BaijiaError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "started": True})


def _baijia_draft_worker(article: dict[str, Any]) -> None:
    global baijia_draft_state
    try:
        result = baijia_publish.BaijiaPublisher().save_draft(article)
        queue = load_queue()
        index = find_article(queue, article.get("id", ""))
        if index != -1:
            queue[index]["baijia_draft_id"] = "1"
            queue[index]["baijia_draft_url"] = result.get("draft_url", "")
            queue[index]["baijia_draft_at"] = datetime.now().isoformat(timespec="seconds")
            save_queue(queue)
        baijia_draft_state = {
            "running": False, "article_id": article.get("id", ""),
            "message": result.get("message", "已存草稿"), "result": result,
        }
    except Exception as exc:  # noqa: BLE001
        baijia_draft_state = {
            "running": False, "article_id": article.get("id", ""),
            "message": f"存草稿失败：{exc}", "result": None,
        }


@app.route("/baijia/draft/<article_id>", methods=["POST"])
def baijia_draft(article_id: str) -> Any:
    """把审核通过的稿件存成百家号草稿（异步，前端轮询）。"""
    global baijia_draft_state
    if not getattr(config, "TOUTIAO_ENABLED", True):
        return jsonify({"ok": False, "error": "百家号入口已关闭"}), 400
    if baijia_draft_state.get("running"):
        return jsonify({"ok": False, "error": "正在存草稿，请稍候"}), 409

    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"ok": False, "error": "稿件不存在"}), 404
    if queue[index].get("status") != "approved":
        return jsonify({"ok": False, "error": "先审核通过再存草稿"}), 400
    if not baijia_publish.playwright_ready():
        return jsonify({"ok": False, "error": "服务器还没装 Playwright"}), 400
    if not baijia_publish.configured():
        return jsonify({"ok": False, "error": "百家号登录态已失效，请在本地跑 local_login.py baijia 重新登录并把 profile 搬上服务器"}), 400

    baijia_draft_state = {"running": True, "article_id": article_id, "message": "正在存草稿…", "result": None}
    threading.Thread(
        target=_baijia_draft_worker, args=(dict(queue[index]),), daemon=True
    ).start()
    return jsonify({"ok": True, "started": True})


@app.route("/delete", methods=["POST"])
def delete() -> Any:
    """删除一篇稿件。"""
    data = request.get_json(silent=True) or {}
    queue = load_queue()
    index = find_article(queue, data.get("id", ""))

    if index == -1:
        return jsonify({"ok": False, "error": "稿件不存在"}), 404

    queue.pop(index)
    save_queue(queue)
    return jsonify({"ok": True})


@app.route("/plain/<article_id>")
def plain(article_id: str) -> Any:
    """返回可复制的成品。按 platform 选排版档位（公众号完整 / 头条百家简洁）。"""
    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"error": "稿件不存在"}), 404

    article = queue[index]
    platform = request.args.get("platform", "")
    # html：带内联样式的富文本，按平台切换档位；content：纯文本兜底
    # 标题单独返回：各平台都是标题、正文分开录入，正文里不必重复标题
    # title_advice：当前标题在该平台的字数是否合适（只提示不改）
    html = wechat.to_platform_html(article["body"], platform)
    return jsonify({
        "title": article["title"],
        "content": wechat.to_plain_text(article["body"]),
        "html": html,
        "platform": wechat.normalize_platform(platform),
        "title_advice": wechat.title_advice(article["title"], platform),
        "check": wechat.summarize_issues(wechat.validate_html(html)),
    })


@app.route("/preview/<article_id>")
def preview(article_id: str) -> Any:
    """返回成品预览 HTML，模拟目标平台发布后的排版效果。"""
    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"error": "稿件不存在"}), 404

    article = queue[index]
    platform = request.args.get("platform", "")
    return render_template(
        "preview.html",
        title=article["title"],
        # 用和"复制成品"完全相同的富文本，保证预览所见 = 粘贴所得
        body=wechat.to_platform_html(article["body"], platform),
        platform=wechat.normalize_platform(platform),
        platforms=wechat.platform_list(),
        author=config.SITE_AUTHOR,
        title_advice=wechat.title_advice(article["title"], platform),
    )


@app.route("/mark-read/<article_id>", methods=["POST"])
def mark_read(article_id: str) -> Any:
    """点「预览成品」后清除该稿的红点（unread 标记），返回剩余待审核未读数。"""
    queue = load_queue()
    index = find_article(queue, article_id)
    if index == -1:
        return jsonify({"error": "稿件不存在"}), 404
    if queue[index].get("unread"):
        queue[index]["unread"] = False
        save_queue(queue)
    remaining = sum(
        1 for a in queue
        if a.get("status") == "pending"
        and a.get("unread")
        and a.get("column") == "github"
    )
    return jsonify({"ok": True, "unread_count": remaining})


if __name__ == "__main__":
    # 启动时顺手校正队列里连载稿的头尾（续写大纲后总期数/系列名会变，
    # 已排队的稿子开头可能还是旧总数）；失败不影响启动。
    try:
        _fixed = series_mod.refresh_pending_articles()
        if _fixed:
            print(f"[series] 启动已刷新 {_fixed} 篇连载稿的系列名/期数", flush=True)
    except Exception as _exc:  # noqa: BLE001
        print(f"[series] 启动刷新连载稿失败（不影响启动）：{_exc}", flush=True)
    print(f"审核后台启动：http://localhost:{config.APP_PORT}")
    app.run(
        host=config.APP_HOST,
        port=config.APP_PORT,
        debug=False,
        threaded=True,
    )
