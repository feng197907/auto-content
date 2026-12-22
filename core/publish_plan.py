"""发布节奏计划：把「周几发什么、什么时段发」从凭感觉固化成可执行的提醒。

为什么需要：2026-11-30 复盘发现，用户一周七天都在发、经常一天 3-6 条，
但阅读篇均被稀释——周五 57.2、周六 79.9 是黄金日，周一 13.8、周日 24.2 是低谷。
计划把好内容挪到黄金日，低谷日轻发或养号，避免自己跟自己抢流量。

设计取舍：
  - 「发布」由人拍板：发不发、发哪篇仍在审核页人工决定，机器不替人停发/改栏目。
  - 「生成量」跟着计划走（2026-12-03 改）：quota_adjust() 按当天 level 收紧
    AI 早报条数，避免连载日/低谷日照堆 5 条资讯、稿子发不出去还白烧成本。
    关掉 config.PLAN_AWARE_QUOTAS 可回到「每天固定条数」的旧逻辑。
  - 连载、GitHub 周报各有独立节奏（series.py / github_column_due），
    不归 quota_adjust 管，避免两处配置打架。
  - 计划表放 config.PUBLISH_WEEK_PLAN，改配置就能调，不用动代码；
    连载日直接读 config.SERIES_PUBLISH_WEEKDAYS，避免两处配置打架。
  - 时段是行业通例建议，不是数据结论（复盘暂缺时段字段）——
    等 analytics 攒够时段样本，再回来校准这里的时间点。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import config

_WEEK_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 默认计划：weekday -> {level, time, content}
# level 只用于展示分色（黄金/连载/轻发/养号），不参与生成逻辑
DEFAULT_WEEK_PLAN: dict[int, dict[str, str]] = {
    0: {"level": "轻发", "time": "12:10", "content": "AI 资讯算账型头条 · 只发 1 条"},
    1: {"level": "连载日", "time": "20:30", "content": "副业连载新一期 · 留钩子接下期"},
    2: {"level": "轻发", "time": "12:10", "content": "AI 资讯头条 · 控量不追爆款"},
    3: {"level": "连载日", "time": "20:30", "content": "副业连载新一期 · 兑现上期钩子"},
    4: {"level": "黄金日", "time": "20:30", "content": "本周最强 AI 热点 · 算账型头条"},
    5: {"level": "黄金日", "time": "10:00", "content": "深度复盘长文 / 最强 AI 热点"},
    # 2026-12-02 改：GitHub 精选固定周日，且只有这一天生成；内容是「一周精选合集」
    6: {"level": "GitHub精选日", "time": "10:00", "content": "GitHub 本周精选 · 一次推荐多个近期热门项目"},
}

_LEVEL_NOTE = {
    "黄金日": "篇均最高，把最好的稿放这天",
    "连载日": "追更内容，晚间读更完整",
    "轻发": "低谷日，只发 1 条，别堆量",
    "养号": "篇均最低，留白养号",
    "GitHub精选日": "全周唯一出 GitHub 周报的日子，其他六天不生成",
}


def series_weekdays() -> set[int]:
    """连载发布日，直接读系列模块的配置，避免和这里各写一份。"""
    raw = str(getattr(config, "SERIES_PUBLISH_WEEKDAYS", "1,3") or "1,3")
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit() and 0 <= int(part) <= 6:
            out.add(int(part))
    return out


def week_plan() -> list[dict[str, Any]]:
    """整周计划，周一在前。连载日/内容按当前系列配置动态校正。"""
    custom = getattr(config, "PUBLISH_WEEK_PLAN", None) or {}
    series_days = series_weekdays() if getattr(config, "USE_SERIES", True) else set()
    out = []
    for wd in range(7):
        base = dict(DEFAULT_WEEK_PLAN[wd])
        override = custom.get(wd) or custom.get(_WEEK_CN[wd]) or {}
        if isinstance(override, dict):
            base.update({k: str(v) for k, v in override.items() if k in ("level", "time", "content")})
        # 系列配置是连载日的唯一真相源：改了 SERIES_PUBLISH_WEEKDAYS，这里跟着变
        if wd in series_days:
            base["level"] = "连载日"
            if "副业连载" not in base["content"]:
                base["content"] = "副业连载新一期 · 留钩子接下期"
        elif base["level"] == "连载日":
            base["level"] = "轻发"
            base["content"] = "AI 资讯头条 · 控量不追爆款"
            base["time"] = base.get("time") or "12:10"
        out.append({
            "weekday": wd,
            "label": _WEEK_CN[wd],
            "level": base.get("level", "轻发"),
            "time": base.get("time", ""),
            "content": base.get("content", ""),
            "note": _LEVEL_NOTE.get(base.get("level", ""), ""),
        })
    return out


def today_plan(today: date | None = None) -> dict[str, Any]:
    """今天该发什么；返回带 is_today 标记的当天计划。"""
    today = today or date.today()
    return week_plan()[today.weekday()]


def reminder(today: date | None = None) -> str:
    """一句话提醒，给审核页和微信推送用。"""
    if not getattr(config, "USE_PUBLISH_PLAN", True):
        return ""
    p = today_plan(today)
    when = f" {p['time']}" if p["time"] else ""
    return f"今天{_WEEK_CN[p['weekday']]}（{p['level']}）{when}：{p['content']}。"


def push_note(today: date | None = None) -> str:
    """微信推送里的发布建议块（Markdown），为空则不显示。"""
    if not getattr(config, "USE_PUBLISH_PLAN", True):
        return ""
    lines = ["### 今日发布建议", reminder(today)]
    p = today_plan(today)
    if p["note"]:
        lines.append(f"理由：{p['note']}")
    # 生成量跟排期走后，把「今天生成几条」写实，别再说泛泛的 3-6 条
    n = quota_adjust(
        {"ai_news": int(getattr(config, "DAILY_NEWS_COUNT", 5))}, today=today
    )["ai_news"]
    lines.append(
        f"今日按排期生成 AI 早报 {n} 篇（副业连载 / GitHub 周报按各自节奏单独出）；"
        "发布仍是 1 条头条 + 1 条贴图次条，别堆量互相分流。"
    )
    return "\n".join(lines)


def writing_summary(today: date | None = None) -> str:
    """今日写法一句话，给审核页展示。"""
    if not getattr(config, "USE_PLAN_AWARE_WRITING", True):
        return ""
    p = today_plan(today)
    spec = (getattr(config, "PUBLISH_LEVEL_WRITING", {}) or {}).get(p["level"], {})
    return spec.get("summary", "")


def writing_rule(today: date | None = None) -> str:
    """按今日发布定位生成"写法提示"块，注入 build_prompt。

    只调写法不调事实：真实性硬要求、字数范围、结构模板都不动，
    这里是告诉模型"同样一条素材，今天该写深还是写浅、落在哪个点"。
    """
    if not getattr(config, "USE_PLAN_AWARE_WRITING", True):
        return ""
    p = today_plan(today)
    spec = (getattr(config, "PUBLISH_LEVEL_WRITING", {}) or {}).get(p["level"])
    if not spec:
        return ""
    return (
        f"【今日发布定位：{p['label']} · {p['level']}】{p['content']}\n"
        f"写作按这个定位来（事实仍只能取自上面的真实素材，不许编造）：\n"
        f"· 深度：{spec.get('depth', '')}\n"
        f"· 篇幅：{spec.get('length', '')}\n"
        f"· 落点：{spec.get('focus', '')}\n"
        f"· 结尾：{spec.get('cta', '')}"
    )


def quota_adjust(
    quotas: dict[str, int], today: date | None = None
) -> dict[str, int]:
    """按今日发布定位收紧「AI 早报」生成条数（2026-12-03 起默认开）。

    返回新 dict，不改入参。只动 ai_news：
      - ai_sidebiz 由 config.DAILY_SIDE_BIZ_COUNT 全局控制（副业散稿）；
      - github 由 pipeline.github_column_due() 判定（固定周日），这里不再强制，
        避免和「只在周日」的判定打架；
      - 副业连载由 series.generate_next() 独立生成，不占任何配额。
    未知 level 或开关关闭时原样返回，保证自定义周计划 / 回退旧逻辑都安全。
    """
    if not getattr(config, "PLAN_AWARE_QUOTAS", True):
        return dict(quotas)
    p = today_plan(today)
    table = getattr(config, "PUBLISH_LEVEL_NEWS_QUOTAS", {}) or {}
    if p["level"] not in table:
        return dict(quotas)
    out = dict(quotas)
    out["ai_news"] = max(0, int(table[p["level"]]))
    return out
