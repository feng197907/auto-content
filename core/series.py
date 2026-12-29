"""AI副业「工具测评」连载系列：一次规划 N 期，逐期更新，留钩子追更。

背景（2026-11-28 用户提出）：
    副业栏每天搜索的散稿互不连贯，读者看完一篇没理由关注、没理由追更。
    改为系列连载——每期揭一个 AI 副业工具/路子，开头前情回顾、结尾下期预告，
    让读者追着看。系列形态=工具测评，大纲由 AI 一次规划，副业散稿停发。

真实口径（重要）：
    系统没法真去注册、使用每个工具，所以写「资料拆解式测评」——联网扒公开
    定价/规则/用户反馈/案例，绝不冒充亲历（"我测了""亲测有效"一律禁止）。
    素材来自 topic_research（360 搜索为主，过相关性过滤），喂给现有
    pipeline.make_article 的 prompt_override 通道，复用全部校验/扩写链路。

数据文件（data/series.json，不随 git 同步）：
    {
      "version": 1,
      "current": {                      # 当前连载中的系列
        "id": "s_xxx",
        "title": "普通人也能用的10个AI副业工具",
        "theme": "普通人能上手的AI副业工具",
        "created_at": "...",
        "episodes": [
          {"no":1, "topic":"工具名", "angle":"本期角度", "hook":"下期钩子",
           "status":"done|pending", "article_id":"...", "title":"成稿标题",
           "generated_at":"..."}
        ]
      },
      "history": [ ...已归档系列... ]
    }
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import config
from core import topic_research

from core.paths import ROOT  # noqa: E402
SERIES_PATH = ROOT / config.SERIES_FILE

_WEEK_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def publish_weekdays() -> list[int]:
    """读取发布日配置，返回 Python weekday 列表（默认周二、周四）。"""
    raw = str(getattr(config, "SERIES_PUBLISH_WEEKDAYS", "1,3") or "1,3")
    days: list[int] = []
    for part in raw.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            day = int(part)
        except ValueError:
            continue
        if 0 <= day <= 6 and day not in days:
            days.append(day)
    return sorted(days or [1, 3])


def schedule_text() -> str:
    """给审核页展示的发布节奏，如「每周二、周四更新」。"""
    days = publish_weekdays()
    return "每" + "、".join(_WEEK_CN[d] for d in days) + "更新"


def next_publish_info(now: datetime | None = None) -> dict[str, str]:
    """下一次发布日：返回中文星期、日期和展示文案。今天就是发布日时返回今天。"""
    now = now or datetime.now()
    today = now.date()
    days = publish_weekdays()
    for delta in range(8):
        candidate = today + timedelta(days=delta)
        if candidate.weekday() in days:
            week = _WEEK_CN[candidate.weekday()]
            prefix = "今天" if delta == 0 else ("明天" if delta == 1 else week)
            return {
                "weekday": week,
                "date": candidate.isoformat(),
                "label": f"{prefix}{week}（{candidate.month}月{candidate.day}日）",
                # 文章末尾预告用短文案，避免「下次 明天周四（12月3日）更新」这种累赘
                "short_label": f"{candidate.month}月{candidate.day}日（{week}）",
            }
    return {"weekday": "", "date": "", "label": "下次发布", "short_label": "下次发布"}


def is_publish_day(now: datetime | None = None) -> bool:
    """今天是不是自动发布日。"""
    return (now or datetime.now()).weekday() in publish_weekdays()


def _empty_plan() -> dict[str, Any]:
    return {"version": 1, "current": None, "history": []}


def load_plan() -> dict[str, Any]:
    """读系列计划；文件不存在/损坏时返回空计划，绝不抛异常打断页面。"""
    if not SERIES_PATH.exists():
        return _empty_plan()
    try:
        data = json.loads(SERIES_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "current" not in data:
            return _empty_plan()
        data.setdefault("history", [])
        return data
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[series] 计划文件损坏，按空计划处理: {exc}")
        return _empty_plan()


def save_plan(plan: dict[str, Any]) -> None:
    SERIES_PATH.parent.mkdir(parents=True, exist_ok=True)
    SERIES_PATH.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _parse_outline(raw: str, total: int) -> list[dict[str, str]]:
    """解析 AI 大纲：每行「工具名 | 角度 | 钩子」。

    模型经常不守格式：用中文全角「｜」当分隔符、带编号、带表头、
    包一层 markdown 代码块，甚至把两列用冒号挤在一起。这里统一归一化后再拆，
    尽量把有效期数捞出来，不要因为一个分隔符就判定"格式不对"。
    """
    episodes: list[dict[str, str]] = []
    text = (raw or "").replace("｜", "|").replace("∣", "|")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("```"):
            continue
        line = line.strip("`*_ ")
        # 去掉 markdown 表格分隔线 / 表头
        if re.fullmatch(r"[\s|:\-]+", line):
            continue
        if ("工具名" in line or "本期角度" in line or "下期钩子" in line) and "|" in line:
            continue
        # 去掉行首的 "|" 表格边框、"1." "1、" "第1期：" "- " 等编号/列表符
        line = line.strip("|").strip().lstrip("•-* ").strip()
        no_prefix = r"^(?:第\s*)?\d+\s*(?:[期.、)）]\s*[:：]?|[:：]|\s)\s*"
        line = re.sub(no_prefix, "", line).strip()
        parts = [p.strip(" \t\"“”'‘’|") for p in line.split("|")]
        parts = [p for p in parts if p]
        if len(parts) < 2:
            continue
        topic = re.sub(no_prefix, "", parts[0]).strip()
        topic = re.sub(r"^(?:主题|工具名?|路子)\s*[:：]\s*", "", topic).strip()
        angle = re.sub(r"^(?:角度|本期角度)\s*[:：]\s*", "", parts[1]).strip()
        hook = parts[2] if len(parts) > 2 else "下期接着扒另一个路子"
        if not topic:
            continue
        episodes.append({"topic": topic, "angle": angle, "hook": hook})
        if len(episodes) >= total:
            break
    return episodes


def plan_series(
    theme: str, total: int | None = None, notify: Any = None
) -> dict[str, Any]:
    """调 AI 一次规划整个系列的大纲，写入计划文件。

    notify：可选进度回调（接收中文阶段说明），供审核页显示"在干嘛"。
    返回 {"ok": bool, "series": dict|None, "error": str}
    """
    from core.pipeline import call_ai

    def _say(message: str) -> None:
        if notify:
            try:
                notify(message)
            except Exception:  # noqa: BLE001 - 进度反馈不能打断规划
                pass

    theme = (theme or "").strip() or "普通人能上手的AI副业工具"
    total = max(2, min(30, int(total or config.SERIES_TOTAL)))
    prompt = config.SERIES_PLAN_PROMPT.format(total=total, theme=theme)
    # 大纲输出很短：用较短的单次超时（默认 60s）+ 有限重试，
    # 避免主模型卡住时把页面挂住十几分钟（2026-12-29 用户反馈"规划中一直不出"）。
    attempts = max(1, int(getattr(config, "SERIES_OUTLINE_ATTEMPTS", 2)))
    timeout = int(getattr(config, "OUTLINE_AI_TIMEOUT", 60))
    episodes: list[dict[str, str]] = []
    last_err = "AI 调用超时或失败"
    for attempt in range(attempts):
        _say(f"AI 正在规划 {total} 期大纲（第 {attempt + 1}/{attempts} 次）")
        raw = call_ai(
            prompt, timeout=timeout, max_tokens=1200, temperature=0.5,
            on_status=_say,
        )
        if raw:
            episodes = _parse_outline(raw, total)
            if len(episodes) >= 2:
                break
            last_err = "AI 返回的大纲格式不对"
        if attempt < attempts - 1:
            _say(f"{last_err}，马上重试")
            import time
            time.sleep(1)
    if len(episodes) < 2:
        return {
            "ok": False, "series": None,
            "error": f"AI 规划大纲失败（{last_err}），请稍后重试",
        }

    series = {
        "id": "s_" + uuid.uuid4().hex[:8],
        "title": SERIES_DEFAULT_TITLE,
        "theme": theme,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "episodes": [
            {
                "no": idx,
                "topic": ep["topic"],
                "angle": ep["angle"],
                "hook": ep["hook"],
                "status": "pending",
                "article_id": "",
                "title": "",
                "generated_at": "",
            }
            for idx, ep in enumerate(episodes, start=1)
        ],
    }
    plan = load_plan()
    # 上一个系列若还有未完成的，先归档，不直接丢弃
    if plan.get("current") and plan["current"].get("episodes"):
        plan["history"].append(plan["current"])
        plan["history"] = plan["history"][-5:]  # 最多留 5 个归档
    plan["current"] = series
    save_plan(plan)
    return {"ok": True, "series": series, "error": ""}


def _norm_topic(text: str) -> str:
    """主题归一化，用于续写大纲时判重：去空格/标点、转小写。"""
    return re.sub(r"[\s，,。.、：:（）()「」『』\[\]\"'“”‘’!！?？]", "", str(text or "")).lower()


SERIES_DEFAULT_TITLE = "AI副业工具测评"


def series_display_title(series: dict[str, Any]) -> str:
    """系列展示名：固定名字，不带期数，续写多少期都不会过期。

    2026-12-29：最早自动起的标题是「我扒了10个AI副业工具」，续写到 16 期后
    变成「我扒了10个AI副业工具 第 10/16 期」，数字打架；就算改成按总期数
    动态更新，每续一次标题又变一次，已发过的文章却还是旧数字。干脆统一用
    不带数字的固定系列名「AI副业工具测评」；用户自己改过的自定义标题原样保留。
    """
    title = str(series.get("title") or "").strip()
    if not title or re.match(r"^我扒了\s*\d+\s*个", title):
        return SERIES_DEFAULT_TITLE
    return title


def extend_series(count: int | None = None, notify: Any = None) -> dict[str, Any]:
    """手动为当前系列续写后续几期大纲（2026-12-29 用户需求）。

    原「规划系列」一次性定死全部期数，写完就没了。这里顺着已有大纲和
    上一期钩子，让 AI 再补 N 期追加到末尾；已完成稿和已有期号都不动。
    notify：可选进度回调（接收中文阶段说明），供审核页显示"在干嘛"。
    返回 {"ok": bool, "appended": int, "series": dict|None, "error": str}
    """
    from core.pipeline import call_ai

    def _say(message: str) -> None:
        if notify:
            try:
                notify(message)
            except Exception:  # noqa: BLE001 - 进度反馈不能打断续写
                pass

    plan = load_plan()
    series = plan.get("current")
    if not series or not series.get("episodes"):
        return {"ok": False, "appended": 0, "series": None,
                "error": "还没有系列，请先规划系列"}

    episodes: list[dict[str, Any]] = series["episodes"]
    try:
        count = int(count if count is not None else getattr(config, "SERIES_EXTEND_COUNT", 3))
    except (TypeError, ValueError):
        count = getattr(config, "SERIES_EXTEND_COUNT", 3)
    count = max(1, min(10, count))

    existing_count = len(episodes)
    max_no = max(int(e.get("no", 0)) for e in episodes)
    # 已有大纲也用 ASCII 竖线列表，避免模型照抄成全角「｜」导致解析失败
    existing_lines = "\n".join(
        f"{e.get('no')}. {e.get('topic', '')} | {e.get('angle', '')}" for e in episodes
    )
    last_ep = max(episodes, key=lambda e: int(e.get("no", 0)))
    last_hook = str(last_ep.get("hook", "") or "").strip() or "（无）"
    prompt = config.SERIES_EXTEND_PROMPT.format(
        theme=series.get("theme") or series.get("title", ""),
        existing_count=existing_count,
        existing_lines=existing_lines,
        count=count,
        start_no=max_no + 1,
        last_hook=last_hook,
    )

    # 短超时 + 有限重试：大纲只有几行，单次最多等 OUTLINE_AI_TIMEOUT 秒；
    # 主模型超时就切兜底模型/重试一轮，整体控制在 2~4 分钟内必有结果，
    # 不会再像以前那样 240s × 3 轮卡在"规划中"十几分钟。
    attempts = max(1, int(getattr(config, "SERIES_OUTLINE_ATTEMPTS", 2)))
    timeout = int(getattr(config, "OUTLINE_AI_TIMEOUT", 60))
    seen = {_norm_topic(e.get("topic", "")) for e in episodes}
    parsed: list[dict[str, str]] = []
    last_err = "AI 调用超时或失败"
    for attempt in range(attempts):
        _say(f"AI 正在规划后续 {count} 期大纲（第 {attempt + 1}/{attempts} 次）")
        raw = call_ai(
            prompt, timeout=timeout, max_tokens=800, temperature=0.5,
            on_status=_say,
        )
        if raw:
            got = _parse_outline(raw, count)
            fresh = [p for p in got if _norm_topic(p.get("topic", "")) not in seen]
            if fresh:
                parsed = fresh
                break
            last_err = "AI 返回的大纲格式不对或和已有期重复" if got else "AI 返回的大纲格式不对"
        if attempt < attempts - 1:
            _say(f"{last_err}，马上重试")
            import time
            time.sleep(1)
    if not parsed:
        return {"ok": False, "appended": 0, "series": series,
                "error": f"AI 规划后续大纲失败（{last_err}），请稍后重试"}

    appended = 0
    for ep in parsed:
        key = _norm_topic(ep.get("topic", ""))
        if not key or key in seen:
            continue
        seen.add(key)
        episodes.append({
            "no": max_no + 1 + appended,
            "topic": ep["topic"],
            "angle": ep["angle"],
            "hook": ep["hook"],
            "status": "pending",
            "article_id": "",
            "title": "",
            "generated_at": "",
        })
        appended += 1
    if not appended:
        return {"ok": False, "appended": 0, "series": series,
                "error": "AI 返回的后续大纲格式不对或和已有期重复，请重试"}

    # 原最后一期若写着「本系列完结」，续写后改成指向新增的第一期，避免预告打架
    if "完结" in str(last_ep.get("hook", "")):
        first_new = episodes[existing_count]
        last_ep["hook"] = f"下期扒{first_new.get('topic', '')}，先把最容易踩的坑摊开"

    series["episodes"] = episodes
    # 续写后总期数变了：把旧标题里「我扒了N个…」迁成固定系列名，
    # 并刷新队列里还未发布的连载稿开头/结尾（"第X/旧总数期"会过期）。
    series["title"] = series_display_title(series)
    plan["current"] = series
    save_plan(plan)
    try:
        refresh_pending_articles()
    except Exception as exc:  # noqa: BLE001 - 刷新失败不影响续写结果
        print(f"[series] 刷新待审核连载稿头尾失败（不影响续写）：{exc}", flush=True)
    return {"ok": True, "appended": appended, "series": series, "error": ""}


def _episode_prompt(series: dict[str, Any], ep: dict[str, Any]) -> str:
    """组装单期成稿提示词：连载结构 + 副业规则 + 素材 + 输出格式。

    刻意复用副业栏的标题规则与数字规则，保证风格一致；
    只在前面叠加连载三段式（前情回顾 / 本期 / 下期预告）。
    """
    from core import profile as profile_mod

    episodes = series.get("episodes", [])
    no = int(ep.get("no", 1))
    total = len(episodes)
    prev = [e for e in episodes if int(e.get("no", 0)) < no and e.get("status") == "done"]
    prev_topics = "、".join(e.get("topic", "") for e in prev[-3:]) or "（无，这是开篇）"
    next_ep = next((e for e in episodes if int(e.get("no", 0)) == no + 1), None)
    next_topic = next_ep.get("topic", "") if next_ep else "（本系列最后一期）"
    next_hook = ep.get("hook") or (
        f"下期扒「{next_topic}」" if next_ep else "本系列完结，想看哪个方向留言告诉我们"
    )
    next_publish = next_publish_info()["label"]

    # 素材（来自 topic_research 的汇总，措辞原样保留，喂给模型当真素材）
    desc = str(ep.get("_material", "") or "")
    topic_item = {
        "title": ep.get("topic", ""),
        "desc": desc,
        "url": ep.get("_url", ""),
        "source": "联网检索（资料拆解）",
        "column": "ai_sidebiz",
    }
    # 复用现有 build_prompt 的副业规则主体（真实性硬要求/数字要求/画像/骨架/标题规则），
    # 但把开头的任务描述换成连载结构——这是最省事又最一致的写法。
    base = _compose_series_base(topic_item)
    structure = config.SERIES_EPISODE_STRUCTURE.format(
        series_title=series_display_title(series),
        episode_no=no,
        total=total,
        episode_topic=ep.get("topic", ""),
        episode_angle=ep.get("angle", ""),
        prev_topics=prev_topics,
        next_topic=next_topic,
        next_hook=next_hook,
        next_publish=next_publish,
    )
    return structure + "\n" + base + "\n" + profile_mod.prompt_block()


def _compose_series_base(item: dict[str, Any]) -> str:
    """拼连载稿的写作主体：素材 + 副业标题/数字规则 + 骨架 + 真实性。"""
    topic = item["title"]
    desc = item.get("desc", "")
    material = (
        f"【本期素材（联网检索到的公开资料，措辞原样保留，不得改写事实）】\n{desc}\n"
        if desc else
        "【本期素材】没搜到可用素材——只写这类工具是什么、怎么自己判断和上手，"
        "绝不编造任何具体价格、收益、用户评价或事件经过。"
    )
    return (
        f"你是公众号「AI副业工具测评」连载栏目的写手。本期测评对象：{topic}\n\n"
        f"{material}\n"
        "真实性硬要求（违反即作废）：\n"
        "1. 只能用上面素材里的信息，不得编造价格、收益、人名、平台政策或用户评价；\n"
        "2. 严禁第一人称亲历（我测了/我亲测/我做了X个月/亲测有效）——"
        "写「据公开资料」「扒了下规则」「有用户反馈」，不冒充使用者；\n"
        "3. 不许收益承诺（月入过万/躺赚/稳赚），平台政策拿不准写「以平台当前规则为准」；\n"
        "4. 通用方法可讲，但写成建议或分析，不写成事实；\n"
        "5. 文末不要写「信息来源」「原文链接」这类标注。\n\n"
        "输出格式（严格遵守）：\n"
        f"1. 第一行只写标题，12-18 字，痛点+好处两段式，不要加标记：\n"
        f"{getattr(config, 'SERIES_TITLE_RULE', config.SIDE_BIZ_TITLE_RULE)}\n"
        f"2. {config.SIDE_BIZ_DATA_RULE}\n"
        "3. 小标题用两个井号加空格开头：## 小标题文字（3 个左右，陈述句）\n"
        "4. 需要强调的句子用**加粗**，每节最多一句\n"
        "5. 不要写导语说明、不要解释思路，直接输出标题和正文\n\n"
        f"{config.ARTICLE_SKELETON}\n"
        f"{config.INFO_GAIN_RULE}\n"
        f"{config.VIRAL_HOOK_RULE}"
    )


def _teaser_hook(hook: str, topic: str) -> str:
    """去掉钩子里和「下期主题」重复的前缀，避免同一句里扒两遍同一个工具。"""
    import re

    text = re.sub(r"^下期(?:我们)?(?:就)?(?:扒|讲|聊|说|拆解)?[「\"']?", "", hook)
    text = text.strip("」\"' ")
    if topic and text:
        n = 0
        while n < min(len(topic), len(text)) and topic[n] == text[n]:
            n += 1
        if n >= 2:  # 有实词重合才算重复，单个「A」不算
            text = text[n:].lstrip("，,、：: ")
    return text.strip()


def _wrap_episode_body(
    body: str, series: dict[str, Any], ep: dict[str, Any],
    avoid_terms: list[str] | None = None,
) -> str:
    """成稿后由代码强制加「前情回顾」和「下期预告」，不依赖模型听不听话。

    实测（2026-11-28）：提示词里要求模型写这两段，但 ARTICLE_SKELETON 的
    "小标题开头"结构会把它们挤掉——成稿既没有前情回顾也没有下期预告。
    连载的灵魂就是这两段，所以改成代码拼接，100% 保留。

    avoid_terms：用户重写时明确要求删掉的词（如已下架的 Coze）。
    前情回顾是拿往期大纲主题拼的，往期主题里要是有这个词，不拦的话
    每次重写完代码又把 Coze 拼回正文开头，用户看到的就是“改了跟没改一样”。
    """
    eps = series.get("episodes", [])
    no = int(ep.get("no", 1))
    total = len(eps)
    series_title = series_display_title(series)

    def _blocked(text: Any) -> bool:
        plain = str(text or "").lower()
        return any(t and t.lower() in plain for t in (avoid_terms or []))

    prev_all = [e for e in eps if int(e.get("no", 0)) < no and e.get("status") == "done"]
    prev = prev_all
    if avoid_terms:
        prev = [e for e in prev_all if not _blocked(e.get("topic", ""))]
    if prev:
        prev_topics = "、".join(e.get("topic", "") for e in prev[-3:])
        intro = (
            f"<p><strong>这是「{series_title}」第 {no}/{total} 期。</strong>"
            f"前面几期我们扒了 {prev_topics}，这期继续。</p>"
        )
    elif prev_all:
        # 往期主题全被“要删的词”过滤掉了，别误写成第 1 期
        intro = (
            f"<p><strong>这是「{series_title}」第 {no}/{total} 期。</strong>"
            "前面几期我们拆了别的 AI 副业工具，这期继续。</p>"
        )
    else:
        intro = (
            f"<p><strong>这是「{series_title}」第 1/{total} 期，我们从头扒起。</strong>"
            "想做 AI 副业又不知从哪下手？这个系列每期拆一个真实工具，"
            "讲清它能干什么、门槛和坑，帮你少走弯路。</p>"
        )

    next_ep = next((e for e in eps if int(e.get("no", 0)) == no + 1), None)
    publish = next_publish_info()["short_label"]
    hook = str(ep.get("hook", "") or "").strip()
    if next_ep and not _blocked(f"{next_ep.get('topic', '')}{next_ep.get('angle', '')}"):
        # 必须点名下一期主题 + 悬念钩子 + 下次发布时间，读者才知道追什么、什么时候追
        topic = str(next_ep.get("topic", "") or "").strip()
        angle = str(next_ep.get("angle", "") or "").strip()
        lead = f"下期我们就扒「{topic}」" + (f"，重点看{angle}" if angle else "") + "。"
        hook = _teaser_hook(hook, topic)
        if _blocked(hook):
            hook = ""
        tail = f"{lead}{hook + ' ' if hook else ''}下次 {publish} 更新，关注我，连载不迷路。"
    elif next_ep:
        # 下一期主题本身撞了要删的词：不点名，保留追更钩子
        if _blocked(hook):
            hook = ""
        tail = f"下期我们继续拆一个能上手的 AI 副业工具，{hook + ' ' if hook else ''}下次 {publish} 更新，关注我，连载不迷路。"
    else:
        if _blocked(hook):
            hook = ""
        tail = f"{hook or '本系列到这里就完结了，想看哪个方向留言告诉我们'} 关注我，后面继续。"
    outro = (
        f"<p><strong>下期预告：</strong>{tail}</p>"
    )

    import re

    body = (body or "").strip()
    # 模型可能在正文末尾自己写一段「下期预告」，剥掉后用上面的统一版本，
    # 否则读者会看到两段预告、两个发布时间。
    body = re.sub(
        r"(?is)<p[^>]*>\s*(?:<strong>)?\s*下期预告\s*(?:：|:)?\s*(?:</strong>)?.*?</p>\s*$",
        "", body,
    ).strip()
    return intro + body + outro


def generate_episode(
    episode_no: int | None = None,
    demo: bool = False,
    force: bool = False,
    notify: Any = None,
) -> dict[str, Any]:
    """生成系列内某一期（或下一期），入审核队列并标记完成。

    episode_no=None：取第一个 pending 期（原「写下一期」逻辑）；
    episode_no=具体期号：手动提前写系列内任意一期，不受先后顺序限制。
    两者都按大纲的 topic/angle/hook 写，前情回顾/下期预告由代码按该期号拼接。

    force=False（每日自动任务）：只在发布日产出，其他日跳过；
    force=True（审核页手动）：随时可写，不受发布日限制。
    notify：可选进度回调，接收一句中文阶段说明，供审核页显示"正在干嘛"。

    返回 {"ok": bool, "article": dict|None, "error": str, "episode_no": int,
          "skipped": bool}
    """
    if not force and not is_publish_day():
        return {
            "ok": False, "article": None,
            "error": f"今天不是发布日（{schedule_text()}），已跳过",
            "episode_no": 0, "skipped": True,
        }

    from core.pipeline import (
        call_ai, make_article, load_queue, save_queue, cleanup_queue,
        parse_response,
    )

    plan = load_plan()
    series = plan.get("current")
    if not series or not series.get("episodes"):
        return {"ok": False, "article": None, "error": "还没有系列，请先创建", "episode_no": 0}

    if episode_no is None:
        ep = next((e for e in series["episodes"] if e.get("status") == "pending"), None)
        if not ep:
            return {
                "ok": False, "article": None,
                "error": "系列已全部写完，可以归档后创建新系列",
                "episode_no": len(series["episodes"]),
            }
    else:
        ep = next(
            (e for e in series["episodes"] if int(e.get("no", 0)) == int(episode_no)),
            None,
        )
        if not ep:
            return {
                "ok": False, "article": None,
                "error": f"找不到第 {episode_no} 期",
                "episode_no": int(episode_no),
            }
        if ep.get("status") == "done":
            return {
                "ok": False, "article": None,
                "error": f"第 {episode_no} 期已成稿；要改稿请在审核页点该篇的「AI优化·重写本篇」",
                "episode_no": int(episode_no),
            }

    no = int(ep.get("no", 1))

    def _say(message: str) -> None:
        """更新审核页进度文案（回调可选，失败不影响生成）。"""
        if notify:
            try:
                notify(message)
            except Exception:  # noqa: BLE001 - 进度反馈不能打断写稿
                pass

    # 1. 联网搜本期素材（工具名 + 角度），复用话题搜索的相关性过滤
    _say(f"正在联网搜第 {no} 期素材")
    query = f"{ep.get('topic', '')} {ep.get('angle', '')}"
    researched = topic_research.research(query)
    if researched["ok"]:
        ep["_material"] = researched["desc"]
        ep["_url"] = researched["url"]
        material_count = len(researched["materials"])
    else:
        # 搜不到也继续写，但提示词里明确"没素材"，模型不会编造具体价格/收益
        ep["_material"] = ""
        ep["_url"] = ""
        material_count = 0
    print(f"[series] 第 {no} 期「{ep['topic']}」搜到 {material_count} 条素材", flush=True)

    # 2. 组装连载提示词 → 复用 make_article 覆盖通道
    _say(f"素材 {material_count} 条，AI 正在写第 {no} 期正文（约 1-3 分钟）")
    prompt = _episode_prompt(series, ep)
    try:
        article = make_article(
            {
                "title": ep.get("topic", ""),
                "topic": ep.get("topic", ""),
                "desc": ep.get("_material", ""),
                "url": ep.get("_url", ""),
                "source": "AI副业工具测评·资料拆解",
                "column": "ai_sidebiz",
                "origin": "series",
            },
            demo,
            prompt_override=prompt,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False, "article": None,
            "error": f"成稿失败: {type(exc).__name__}: {exc}",
            "episode_no": no,
        }

    _say(f"第 {no} 期初稿完成，正在整理排版并入队")
    # 3. 代码强制加前情回顾 / 下期预告（模型那版不可靠，见函数注释）
    article["body"] = _wrap_episode_body(article.get("body", ""), series, ep)

    # 4. 打连载标记，让审核页能显示"第N期"
    article["series_id"] = series["id"]
    article["series_title"] = series_display_title(series)
    article["series_no"] = no
    article["series_total"] = len(series["episodes"])

    # 5. 入队
    queue = load_queue()
    queue.insert(0, article)
    queue, _ = cleanup_queue(queue)
    save_queue(queue)

    # 6. 先标记本期完成并落盘（清理临时素材字段，别写进 JSON）。
    # 2026-12-29：原来先等贴图文案（还要调一次模型，可能几十秒）才标完成，
    # 稿子其实早已入队，面板却一直显示"正在写"，用户以为卡死。改成先标完成。
    ep.pop("_material", None)
    ep.pop("_url", None)
    ep["status"] = "done"
    ep["article_id"] = article["id"]
    ep["title"] = article.get("title", "")
    ep["generated_at"] = datetime.now().isoformat(timespec="seconds")
    save_plan(plan)

    # 6.5 每篇强制配贴图文案（和 pipeline.run 保持一致，见 2026-11-30 复盘）。
    # 属于锦上添花，失败或超时都不影响成稿已入队、本期已标完成。
    if getattr(config, "AUTO_STICKER_COPY", True):
        _say(f"第 {no} 期已入待审核，正在补贴图文案")
        try:
            from core import sticker_copy
            sticker_copy.generate_copy(article)
        except Exception as exc:  # noqa: BLE001 - 贴图失败不影响成稿
            print(f"[series] 贴图文案生成失败（不影响成稿）：{exc}", flush=True)

    print(f"[series] 第 {no} 期成稿「{article.get('title','')}」({article['id']})", flush=True)
    return {"ok": True, "article": article, "error": "", "episode_no": no}


def generate_next(demo: bool = False, force: bool = False) -> dict[str, Any]:
    """兼容入口：按大纲顺序写下一个 pending 期（每日任务/旧「写下一期」按钮用）。"""
    return generate_episode(episode_no=None, demo=demo, force=force)


def _strip_episode_wrapper(body: str) -> str:
    """剥掉正文里可能自带的「前情回顾 / 下期预告」，避免重写后出现两段。"""
    import re

    body = (body or "").strip()
    body = re.sub(
        r"(?is)^<p[^>]*>\s*<strong>\s*这是「.*?</p>\s*", "", body
    ).strip()
    body = re.sub(
        r"(?is)<p[^>]*>\s*<strong>\s*下期预告\s*(?:：|:)?\s*(?:</strong>)?.*?</p>\s*$",
        "", body,
    ).strip()
    return body


# 公开别名：重写前后比对正文时也要剥掉连载头尾（core/pipeline.py 用）
strip_episode_wrapper = _strip_episode_wrapper


def rebuild_series_body(
    body: str, article: dict[str, Any], avoid_terms: list[str] | None = None
) -> str:
    """连载稿被 AI 改写后，重新用代码拼上「前情回顾 + 下期预告」。

    为什么需要（2026-11-30）：连载稿的这两段是代码拼的，改写提示词按副业栏
    重写正文，模型不写连载结构，覆盖后读者就看不到"第几期/下期聊什么"了。
    这里剥掉模型可能自带的旧段，再按大纲重建，保证改写不破坏连载感。
    plan 找不到对应系列（已归档等）时降级用 article 里存的字段，绝不抛异常。

    avoid_terms：重写时用户要求删掉的词，重建前情回顾/下期预告时一并避开；
    不传则读稿件上存的黑名单（optimize_article 写回时存的 avoid_terms），
    保证服务重启后 refresh_pending_articles 不会把删过的词又拼回来。
    """
    if avoid_terms is None:
        avoid_terms = article.get("avoid_terms") or None
    series_id = article.get("series_id", "")
    no = int(article.get("series_no", 0) or 0)
    plan = load_plan()
    series = None
    if series_id and plan.get("current", {}).get("id") == series_id:
        series = plan.get("current")
    if series is None and series_id:
        series = next(
            (s for s in plan.get("history", []) if s.get("id") == series_id), None
        )

    if series is None or not series.get("episodes"):
        # 降级：没有大纲数据，至少把旧的前情/预告剥掉，不硬拼错误期数
        return _strip_episode_wrapper(body)

    ep = next(
        (e for e in series["episodes"] if int(e.get("no", 0)) == no), None
    )
    if ep is None:
        return _strip_episode_wrapper(body)

    clean = _strip_episode_wrapper(body)
    return _wrap_episode_body(clean, series, ep, avoid_terms=avoid_terms)


def refresh_pending_articles() -> int:
    """重拼当前系列待审核/已通过稿件的头尾，让期数、系列名、下期预告跟最新大纲一致。

    续写大纲后总期数会变，队列里早先写好的稿子开头仍写着旧总数
    （如「我扒了10个…第10/16期」）。只重拼头尾两段，正文不动；
    返回实际更新的篇数。
    """
    from core.pipeline import load_queue, save_queue

    plan = load_plan()
    series = plan.get("current")
    if not series or not series.get("episodes"):
        return 0
    # 顺手把旧计划里「我扒了N个AI副业工具」这种带数字的标题迁成固定系列名
    shown_title = series_display_title(series)
    if series.get("title") != shown_title:
        series["title"] = shown_title
        plan["current"] = series
        save_plan(plan)
    series_id = series.get("id")
    queue = load_queue()
    changed = 0
    for article in queue:
        if article.get("series_id") != series_id:
            continue
        if article.get("status") not in ("pending", "approved"):
            continue
        old_body = article.get("body", "")
        new_body = rebuild_series_body(old_body, article)
        if new_body and new_body != old_body:
            article["body"] = new_body
            article["series_title"] = series_display_title(series)
            changed += 1
    if changed:
        save_queue(queue)
    return changed


def progress() -> dict[str, Any]:
    """给审核页展示的进度摘要。"""
    plan = load_plan()
    series = plan.get("current")
    if not series:
        return {"exists": False, "title": "", "done": 0, "total": 0,
                "next": None, "episodes": [], "id": "",
                "schedule_text": schedule_text(),
                "next_publish": next_publish_info()["label"]}
    eps = series.get("episodes", [])
    done = sum(1 for e in eps if e.get("status") == "done")
    nxt = next((e for e in eps if e.get("status") == "pending"), None)
    return {
        "exists": True,
        "id": series.get("id", ""),
        "title": series_display_title(series),
        "theme": series.get("theme", ""),
        "done": done,
        "total": len(eps),
        "schedule_text": schedule_text(),
        "next_publish": next_publish_info()["label"],
        "next": {
            "no": nxt.get("no"),
            "topic": nxt.get("topic", ""),
            "angle": nxt.get("angle", ""),
            "hook": nxt.get("hook", ""),
            "publish": next_publish_info()["label"],
        } if nxt else None,
        "episodes": [
            {
                "no": e.get("no"),
                "topic": e.get("topic", ""),
                "angle": e.get("angle", ""),
                "hook": e.get("hook", ""),
                "status": e.get("status", "pending"),
                "title": e.get("title", ""),
                "article_id": e.get("article_id", ""),
            }
            for e in eps
        ],
    }


if __name__ == "__main__":
    import sys

    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action == "plan":
        theme = sys.argv[2] if len(sys.argv) > 2 else "普通人能上手的AI副业工具"
        r = plan_series(theme)
        print("规划结果:", "成功" if r["ok"] else r["error"])
        if r["ok"]:
            for e in r["series"]["episodes"]:
                print(f"  第{e['no']}期 {e['topic']}｜{e['angle']}")
    elif action == "next":
        # 可带期号：python -m core.series next 5 提前写第 5 期
        target = None
        for arg in sys.argv[2:]:
            if arg.isdigit():
                target = int(arg)
                break
        r = generate_episode(
            episode_no=target, demo="--demo" in sys.argv, force=target is not None
        )
        print("生成结果:", "成功" if r["ok"] else r["error"])
        if r["ok"]:
            print("  标题:", r["article"].get("title"))
    else:
        import json
        print(json.dumps(progress(), ensure_ascii=False, indent=2))
