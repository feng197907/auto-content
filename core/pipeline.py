"""核心流水线：抓选题 -> AI 写初稿 -> 排版 -> 入队。

用法：
    py -3 -m core.pipeline          # 真实模式（需要 config.py 里填 API key）
    py -3 -m core.pipeline --demo   # 演示模式（不需要 key，用内置样稿验证流程）
    py -3 -m core.pipeline --count 3  # 指定本次生成数量
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import feedparser
import requests

import config
from core import hot_topics
from core import profile as profile_mod

from core.paths import ROOT  # noqa: E402
QUEUE_PATH = ROOT / config.QUEUE_FILE
COLUMN_STATE_PATH = ROOT / config.COLUMN_STATE_FILE

def classify_column(item: dict[str, Any]) -> str:
    """给选题/稿件判定所属栏目：github / ai_sidebiz / ai_news。

    - 已带 column 字段（GitHub 专栏）直接沿用；
    - 否则标题/摘要命中副业词归 AI副业，其余归 AI早报。
    老稿件没这个字段时，审核页也用同一函数兜底归类。
    """
    existing = str(item.get("column") or "").strip()
    if existing in config.COLUMN_LABELS:
        return existing
    text = f"{item.get('title', '')} {item.get('topic', '')} {item.get('desc', '')}"
    if any(word in text for word in config.SIDE_BIZ_KEYWORDS):
        return "ai_sidebiz"
    return "ai_news"


def _github_column_fallback_card(item: dict[str, Any]) -> str:
    """周报的降级卡：AI 不可用时，用真实字段拼一张多项目速览，不编造。

    2026-12-02：栏目改成「一周精选合集」后，降级也要能列出多个项目，
    不能只显示第一个——否则 AI 一挂，读者就看不到其余项目了。
    """
    repos = [r for r in (item.get("repos") or []) if isinstance(r, dict)]
    if not repos:
        repos = [item]  # 旧数据/单项目兼容

    def _num(r: dict[str, Any], key: str) -> int:
        try:
            return int(r.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    parts = [f"<h2>本周 GitHub 精选：{len(repos)} 个项目</h2>"]
    parts.append(
        "<p>下列项目按本周新增 Star 排序，数据全部来自 GitHub 官方接口，未经 AI 改写。</p>"
    )
    for idx, r in enumerate(repos, 1):
        repo = r.get("repo") or r.get("title", "")
        stars = _num(r, "stars") or _num(r, "hot")
        week = _num(r, "stars_week")
        url = str(r.get("url") or "").strip()
        desc = str(r.get("desc") or "").strip()

        head = f"{idx}. {repo}"
        if week:
            head += f"（本周新增 {week:,} 星）"
        parts.append(f"<p><strong>{head}</strong></p>")
        if desc:
            parts.append(f"<p>{desc}</p>")
        meta = [f"总 Star：{stars:,}"]
        if r.get("language"):
            meta.append(str(r["language"]))
        lic = str(r.get("license") or "").strip()
        if lic and lic.upper() != "NOASSERTION":
            meta.append(lic)
        parts.append("<p>" + " · ".join(meta) + "</p>")
        if url:
            parts.append(f'<p>仓库：<a href="{url}">{url}</a></p>')

    parts.append("<h2>说明</h2>")
    parts.append(
        f"<p>本期共 {len(repos)} 个项目，所有信息来自 GitHub 官方接口，不含任何虚构内容。"
        "AI 服务恢复后将自动生成完整解读。</p>"
    )
    return "\n".join(parts)


def build_factual_card(item: dict[str, Any]) -> str:
    """无 AI key 时，用真实抓取的数据拼一张"事实卡"，绝不编造正文。

    与旧版假套话的区别：这里每个字都来自真实热榜数据——
    标题、摘要、来源、原文链接全是真的，没有一段凭空写的"建议"。
    """
    # 专栏稿降级：用真实 GitHub 字段拼一张"项目速览卡"，不冒资讯腔
    if item.get("column") == "github":
        return _github_column_fallback_card(item)

    parts = ["<h2>事件摘要</h2>"]
    desc = item.get("desc", "").strip()
    if desc:
        parts.append(f"<p>{desc}</p>")
        parts.append(
            "<p>以上摘要引自公开热榜报道，仅作事实陈述，"
            "不代表本站观点。</p>"
        )
    else:
        parts.append(
            "<p>该话题来自实时热榜，当前数据接口未提供正文摘要，"
            "请点击下方原文链接查看完整报道。本站不对其内容做任何编造或推测。</p>"
        )

    parts.append("<h2>信息来源</h2>")
    source = item.get("source", "实时热榜")
    hot = item.get("hot", 0)
    meta = f"来源：{source}"
    if hot:
        meta += f" · 实时热度：{hot:,}"
    parts.append(f"<p>{meta}</p>")

    url = item.get("url", "").strip()
    if url:
        parts.append(f'<p>原文链接：<a href="{url}">{url}</a></p>')

    parts.append("<h2>说明</h2>")
    parts.append(
        "<p>这是一条未经 AI 改写的原始资讯卡。"
        "配置 AI key 后，系统会基于以上真实素材撰写带分析的原创文章。"
        "当前模式不含任何虚构的细节、数字或案例。</p>"
    )
    return "\n".join(parts)


def load_queue() -> list[dict[str, Any]]:
    """读取稿件队列，文件不存在或损坏时返回空列表。"""
    if not QUEUE_PATH.exists():
        return []
    try:
        return json.loads(
            QUEUE_PATH.read_text(encoding="utf-8")
        )
    except (json.JSONDecodeError, OSError):
        return []


def save_queue(queue: list[dict[str, Any]]) -> None:
    """写入稿件队列。"""
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    QUEUE_PATH.write_text(
        json.dumps(queue, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_column_state() -> dict[str, Any]:
    """读栏目运行状态（目前只存 GitHub 专栏上次生成日期）。"""
    if not COLUMN_STATE_PATH.exists():
        return {}
    try:
        data = json.loads(COLUMN_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_column_state(state: dict[str, Any]) -> None:
    """写栏目运行状态。"""
    COLUMN_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    COLUMN_STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def github_column_due(now: datetime | None = None) -> bool:
    """GitHub 专栏今天该不该生成。

    两种模式（2026-12-02 改，默认第一种）：
      · 固定星期（GITHUB_COLUMN_WEEKDAY >= 0，默认 6=周日）：
        只在指定星期几出，其他日子一律不生成；当天已出过则不再重复。
      · 间隔天数（GITHUB_COLUMN_WEEKDAY = -1）：距上次满 N 天就出，兼容旧配置。

    为什么要单独状态文件：待审核稿 3 天就被清理，如果只看队列里有没有
    github 稿，稿一被清掉就误判成"从没出过"，会天天生成。状态文件不受清理影响。
    """
    if not getattr(config, "USE_GITHUB_COLUMN", True):
        return False

    today = (now or datetime.now()).date()
    state = load_column_state()
    last = str(state.get("last_github_date", "")).strip()[:10]

    weekday_cfg = int(getattr(config, "GITHUB_COLUMN_WEEKDAY", 6))
    if weekday_cfg >= 0:
        # 固定星期模式：不是那天就干脆不生成
        if today.weekday() != weekday_cfg % 7:
            return False
        # 同一天已生成过（任务重跑/手动补跑）就不再出第二篇
        return last != today.isoformat()

    # 旧模式：距上次生成满 N 天；无记录视为到期，立刻出第一篇
    if not last:
        return True
    try:
        last_day = datetime.strptime(last, "%Y-%m-%d")
    except ValueError:
        return True
    gap = (today - last_day.date()).days
    return gap >= getattr(config, "GITHUB_COLUMN_INTERVAL_DAYS", 3)


def mark_github_generated(now: datetime | None = None) -> None:
    """登记本次已生成 GitHub 专栏，重置倒计时。"""
    state = load_column_state()
    state["last_github_date"] = (now or datetime.now()).date().isoformat()
    save_column_state(state)


def _pack_github_weekly(repos: list[dict[str, Any]]) -> dict[str, Any] | None:
    """把 N 个 GitHub 项目打包成一篇「本周精选」稿件的素材。

    为什么打包（2026-12-02）：周日出的是"一周精选推荐的项目"（合集），
    不是单项目深挖。一篇稿件只能对应一个队列条目，所以把多个项目的
    真实字段收进 repos 列表，提示词按合集结构展开；标题/正文仍是一个条目。

    返回 None 表示没有可用项目，调用方应跳过（不占配额、不写状态文件）。
    """
    valid = [
        r for r in (repos or [])
        if str(r.get("repo") or r.get("url") or "").strip()
    ]
    if not valid:
        return None

    # 按"本周新增星标"降序：最有热度的排前面，写作时按这个顺序展开
    def _week(r: dict[str, Any]) -> int:
        try:
            return int(r.get("stars_week") or 0) or int(r.get("stars") or 0)
        except (TypeError, ValueError):
            return 0

    valid.sort(key=_week, reverse=True)

    def _short(r: dict[str, Any]) -> str:
        name = str(r.get("repo") or "").strip()
        return name.split("/")[-1] if "/" in name else name

    def _num(r: dict[str, Any], key: str) -> int:
        try:
            return int(r.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    top = valid[0]
    total_stars = sum(_num(r, "stars") for r in valid)
    total_week = sum(_num(r, "stars_week") for r in valid)
    short_names = "、".join(_short(r) for r in valid[:3])
    return {
        "column": "github",
        # 占位标题：最终标题由 AI 按 GITHUB_COLUMN_TITLE_RULE 重拟
        "title": f"GitHub 本周精选：{len(valid)} 个值得关注的项目",
        "desc": f"本周 GitHub 上 {len(valid)} 个近期涨星快的开源项目：{short_names} 等。",
        "url": str(top.get("url") or "").strip(),
        "source": "GitHub趋势榜",
        "hot": total_week or total_stars,
        # 合集素材：提示词与降级卡都从这里读
        "repos": valid,
        "repo": str(top.get("repo") or ""),
        "stars": total_stars,
        "stars_week": total_week,
    }


def _smart_summary(raw: str, limit: int = 400) -> str:
    """压空白并按句挑选摘要，优先保住"含数字/版本号"的句子。

    背景：原来直接 [:300] 硬截断，把"修复版本 1.30.7"这类关键句截掉了，
    AI 只能写"更新到最新版本"这种废话。含数字的句子几乎都是干货
    （版本号、CVE 编号、时间、金额、比例），必须留下。
    """
    text = re.sub(r"\s+", " ", raw).strip()
    if len(text) <= limit:
        return text

    sentences = [s for s in re.split(r"(?<=[。！？!?；;])\s*", text) if s]
    picked: list[str] = []
    total = 0
    for index, sentence in enumerate(sentences):
        has_number = bool(re.search(r"\d", sentence))
        if index >= 2 and not has_number:
            continue
        if total + len(sentence) > limit and picked:
            continue
        picked.append(sentence)
        total += len(sentence)

    out = "".join(picked).strip()
    return out or text[:limit]


def _fetch_rss_items(limit: int) -> list[dict[str, Any]]:
    """轮转抓配置里的国内 RSS 技术源，带真实摘要和原文链接。

    先把各源前若干条都取下来，再按"每轮每源取 1 条"轮转，
    避免条目多的源（如 IT之家 60 条）把配额占满，保证来源多样。
    requests 取内容再交给 feedparser（可控超时），单源失败不影响其他源。
    """
    pools: list[list[dict[str, Any]]] = []
    for source in config.TOPIC_SOURCES:
        try:
            response = requests.get(
                source["url"],
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                timeout=10,
            )
            response.raise_for_status()
            feed = feedparser.parse(response.content)
            pool: list[dict[str, Any]] = []
            for entry in feed.entries[:8]:
                title = (entry.get("title") or "").strip()
                if not title:
                    continue
                summary = entry.get("summary") or entry.get("description") or ""
                # 摘要可能是 HTML，剥标签压空白，截断避免过长
                summary = re.sub(r"<[^>]+>", " ", summary)
                summary = _smart_summary(summary)
                pool.append({
                    "title": title,
                    "desc": summary,
                    "url": entry.get("link", ""),
                    "source": source.get("name", "RSS"),
                    "hot": 0,
                })
            if pool:
                pools.append(pool)
        except Exception as exc:  # noqa: BLE001 - 单源失败不影响整体
            print(f"  选题源 {source.get('name')} 抓取失败: {exc}")

    # 轮转取：第 1 轮各源取 1 条，第 2 轮再各取 1 条……
    items: list[dict[str, Any]] = []
    round_index = 0
    while len(items) < limit:
        added = False
        for pool in pools:
            if round_index < len(pool):
                items.append(pool[round_index])
                added = True
                if len(items) >= limit:
                    break
        if not added:
            break
        round_index += 1
    return items


def _fetch_official_items(limit: int) -> list[dict[str, Any]]:
    """抓大模型厂商官方源（OpenAI / Google AI / DeepMind / Meta）+ Anthropic 新闻页。

    为什么单开一条通路、不混进国内 RSS：
    官方源标题是英文，用中文关键词表打分会全部判 0 分，混在一起永远选不上。
    这里改用 hot_topics 的英文词边界匹配做 AI 相关性过滤，再统一打 prescore。

    优先级：RSS 源（有摘要）> Anthropic（列表页只有标题）。
    单源失败不影响其它源——Meta 新闻中心里非 AI 内容占比高，必须过滤。
    """
    items: list[dict[str, Any]] = []
    for source in getattr(config, "OFFICIAL_SOURCES", []):
        if len(items) >= limit:
            break
        try:
            response = requests.get(
                source["url"],
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                timeout=12,
            )
            response.raise_for_status()
            feed = feedparser.parse(response.content)
        except Exception as exc:  # noqa: BLE001 - 单源失败不影响其他源
            print(f"  官方源 {source.get('name')} 抓取失败: {exc}")
            continue

        for entry in feed.entries[:6]:
            if len(items) >= limit:
                break
            title = (entry.get("title") or "").strip()
            if not title:
                continue
            summary = entry.get("summary") or entry.get("description") or ""
            summary = _smart_summary(re.sub(r"<[^>]+>", " ", summary))
            # Meta 新闻中心混着大量非 AI 消息（监管、财报、社会责任），必须过滤；
            # 另外三家本身就是 AI 源，这里的过滤等于白名单，不会误杀。
            if not hot_topics._english_ai_hit(f"{title} {summary}"):
                continue
            items.append({
                "title": title,
                "desc": summary,
                "url": entry.get("link", ""),
                "source": f"{source.get('name', '官方')}官方",
                "hot": 0,
                "prescore": getattr(config, "FIRSTHAND_PRESCORE", 4),
            })

    # Anthropic 放最后：它只有标题没有摘要，别把配额占满
    if len(items) < limit and getattr(config, "USE_ANTHROPIC_HTML", True):
        try:
            items.extend(hot_topics.fetch_anthropic(limit - len(items)))
        except Exception as exc:  # noqa: BLE001
            print(f"  Anthropic 抓取失败: {exc}")

    return items[:limit]


def topic_blocked(item: dict[str, Any]) -> bool:
    """选题硬过滤：命中画像「不写的主题」就丢弃。

    判定文本 = 标题 + 摘要。只看标题会漏——汽车稿标题常写成
    「东风日产 NX7 预售 12.99 万元起」，本身没有"汽车/SUV"，
    但摘要里有"SUV""大五座布局"，必须连摘要一起查。

    排除词优先级高于关键词相关分：素材里出现"宁德时代电池"会命中弱相关词
    "电池"，但那是整车消费资讯，不是这个号的选题——命中排除词一律丢弃。
    """
    words = profile_mod.excluded_words()
    if not words:
        return False
    text = f"{item.get('title', '')} {item.get('desc', '') or ''}".lower()
    hit = next((w for w in words if w.lower() in text), "")
    if hit:
        print(f"  选题过滤：「{item.get('title', '')[:32]}」命中「{hit}」，跳过")
        return True
    return False


def _is_sidebiz(item: dict[str, Any]) -> bool:
    """选题是否属于副业栏（标题/摘要命中副业词）。"""
    text = f"{item.get('title', '')} {item.get('topic', '')} {item.get('desc', '') or ''}"
    return any(w in text for w in config.SIDE_BIZ_KEYWORDS)


# 带单位的数字（金额/时长/单量/比例），用来衡量副业素材到底有没有"能算的东西"
_BIZ_NUMBER_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:元|块|万|亿|千|%|％|天|周|月|小时|分钟|个|单|篇|号|人|次|倍)"
)
# 具体平台名也算素材厚度：写得出平台，说明这条素材落到了可执行层面
_BIZ_PLATFORM_RE = re.compile(
    r"小红书|闲鱼|抖音|视频号|B站|bilibili|知乎|公众号|拼多多|淘宝|淘宝客|"
    r"猪八戒|Fiverr|Upwork|Etsy|Shopify|亚马逊|快手|头条|百家号|剪映|Midjourney|"
    r"Stable Diffusion|ComfyUI|GPT|Claude|即梦|可灵",
    re.IGNORECASE,
)


def _sidebiz_material_score(item: dict[str, Any]) -> int:
    """副业候选的素材厚度分，用于排序（分越高越先取）。

    背景（2026-11-24 实测）：9 篇副业稿 100% 来自公众号搜索，素材是
    "同行标题 + 一句摘要"，正文只能靠通用道理推演，平均只带 1.2 个数字。
    同样是副业候选，带真实金额/单量/平台名的那条能写出可核对的内容，
    只有一句感慨的那条必然写成空话——所以取题阶段就按这个分排。
    """
    desc = str(item.get("desc") or "")
    title = str(item.get("title") or "")
    text = f"{title} {desc}"
    score = 0
    # 摘要过了门槛才有"事件本身"可讲，才不至于只剩通用道理
    if len(desc) >= getattr(config, "SIDE_BIZ_MIN_DESC_CHARS", 40):
        score += 2
    score += min(len(desc) // 40, 5)          # 摘要够长才有可讲的东西，最多 +5
    score += min(len(_BIZ_NUMBER_RE.findall(text)), 6) * 2  # 每个带单位数字 +2，最多 +12
    score += min(len(set(p.lower() for p in _BIZ_PLATFORM_RE.findall(text))), 3)  # 平台名最多 +3
    if item.get("url"):
        score += 1                             # 有原文链接，至少能回查
    if str(item.get("source", "")).startswith("公众号"):
        score -= 2                             # 同行二手稿，同分时让给热榜/一手源
    return score


def _sidebiz_has_data(item: dict[str, Any]) -> bool:
    """素材里有没有能落地的数字（金额/时长/单量）。"""
    text = f"{item.get('title', '')} {item.get('desc', '') or ''}"
    return bool(_BIZ_NUMBER_RE.search(text))


def topic_entities(item: dict[str, Any]) -> set[str]:
    """从标题里认出提到的公司/主体（按 config.TOPIC_ENTITY_ALIASES 的别名组）。

    只查标题、不查摘要：摘要顺带提到的公司太多，查摘要会把去重做得过于激进，
    把本来不同的事件也当成同一条砍掉。
    """
    text = str(item.get("title", "")).lower()
    found: set[str] = set()
    for group in getattr(config, "TOPIC_ENTITY_ALIASES", []):
        if any(alias in text for alias in group):
            found.add(group[0])
    return found


def _cjk_count(text: str) -> int:
    """数中文字符个数，用来判断一条素材是不是中文。"""
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def _title_fingerprint(text: str) -> str:
    """标题归一化：去掉标点/空白、统一小写，只留中英文和数字。"""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", str(text or "").lower())


_DIGITS_RE = re.compile(r"\d+(?:\.\d+)?")


def titles_same_topic(a: str, b: str) -> bool:
    """判断两个标题是否在讲同一件事（同事件不同说法也拦）。

    判定（任一命中即同题）：
      1. 归一化后完全相等；
      2. 公共前缀 ≥ 10 个字符（中文标题前半段一致，基本是同一事件）；
      3. difflib 相似度 ≥ config.NEWS_SAME_TOPIC_RATIO。

    两条保护，避免误杀：
      · 两边都带数字但数字集合不同 → 一律当不同事件（GPT-4 / GPT-5、1 亿 / 10 亿）；
      · 归一化后短于 10 个字符 → 不比（「AI 副业」这类泛标题没有可比信息）。
    """
    na, nb = _title_fingerprint(a), _title_fingerprint(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if min(len(na), len(nb)) < 10:
        return False
    # 版本号/金额/期数不同，是不同事件——这是误杀的主要来源，先挡掉
    nums_a = set(_DIGITS_RE.findall(na))
    nums_b = set(_DIGITS_RE.findall(nb))
    if nums_a and nums_b and nums_a != nums_b:
        return False
    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    if len(os.path.commonprefix([na, nb])) >= 10 and ratio >= 0.45:
        return True
    return ratio >= float(getattr(config, "NEWS_SAME_TOPIC_RATIO", 0.55))


def title_has_strong_anchor(text: str) -> bool:
    """标题里有没有「一眼能对上号」的硬锚点：数字，或具体主体名。

    这两类是强信号——「DeepSeek 融到百亿」「黄仁勋重回英伟达」就算后半句
    写得再虚，读者也知道说的是哪件事、跟自己有没有关系，不该打回。
    """
    if _DIGITS_RE.search(text):
        return True
    if any(w in text for w in getattr(config, "NEWS_TITLE_CN_NUM_WORDS", ())):
        return True
    lowered = text.lower()
    for group in getattr(config, "TOPIC_ENTITY_ALIASES", []):
        if any(str(w).lower() in lowered for w in group):
            return True
    return False


def title_has_concrete_object(text: str) -> bool:
    """标题里有没有跟钱包或日常直接相关的具体物（显卡/价格/工资/账单…）。

    弱信号：能证明"不空泛"，但压不住抽象句式。
    「算力芯片涨价对AI工具使用的影响」带了"芯片""涨价"，仍然该打回——
    因为它给的是"影响"这个空壳，不是读者能捏在手里的东西。
    """
    return any(w in text for w in getattr(config, "NEWS_TITLE_CONCRETE_WORDS", ()))


def title_has_hollow_quantity(text: str) -> bool:
    """数字/量词后面跟的是不是「空壳名词」。

    2026-12-18 加：《OpenAI发布插件，加3个杠杆》1/0 阅读——挂了 OpenAI
    这个实体名又带数字 3，直接骗过「有硬锚点就放行」那一级。但「3 个
    杠杆」跟读者没有任何关系，点进去不知道能拿到什么。

    对照同样带数字的好标题：《AI帮火狐找146个漏洞》21 阅读、《GitHub
    本周涨最快的6个开源项目》68 阅读、《这三笔账》——数字后面是可核对
    的实物或落点，就是好标题。区别不在数字，在数字的宾语。

    两个防误伤条件：
      1. 命中落点词（信号 / 账 / 你的…）就放行——「3 个信号」「三笔账」
         是这套体系里写对了的标题；
      2. 必须真的带数字或量词，光说「AI 发展的方向」不算空壳量词。
    """
    if not any(w in text for w in getattr(config, "TITLE_HOLLOW_NOUNS", ())):
        return False
    if any(w in text for w in getattr(config, "NEWS_PRACTICAL_LANDING_WORDS", ())):
        return False
    has_number = bool(_DIGITS_RE.search(text)) or any(
        w in text for w in getattr(config, "NEWS_TITLE_CN_NUM_WORDS", ())
    )
    return has_number


def title_has_signal_cliche(text: str) -> bool:
    """标题是不是「给普通人的 N 个信号」这类套公式的套路标题。

    2026-12-22 用户反馈：系统生成的《OpenAI叫停AI集体婚礼，做副业的人该看懂3个信号》
    很恶心，人家原标题《AI忙着"结婚生女"，把人类交代的工作推迟了，OpenAI紧急叫停》
    多吸引人。这类"N个信号"标题没有画面、没有悬念，命中即打回。
    """
    return any(
        re.search(p, text)
        for p in getattr(config, "NEWS_TITLE_SIGNAL_CLICHE", ())
    )


def title_has_story_hook(text: str) -> bool:
    """标题有没有叙事张力：引号里的反常细节 / 转折冲突 / 反常动作。

    这类标题本身就是钩子，不需要"信号/账/落点词"也该放行——
    它靠画面和悬念抓人，比硬塞落点词更强（用户 2026-12-22 实测偏好）。
    """
    hooks = getattr(config, "NEWS_TITLE_STORY_HOOKS", ())
    for h in hooks:
        # 正则型（引号匹配）用 search，普通词用 in
        if any(c in h for c in "[](){}*+?|^$\\"):
            if re.search(h, text):
                return True
        elif h in text:
            return True
    return False


def title_needs_rewrite(title: str) -> bool:
    """标题是否该打回重写。

    按优先级判断（2026-12-22 加第 2 级信号套路）：
      1. 超过 TITLE_MAX_CHARS → 打回。信息流会折叠过长标题的后半句；
         2026-12-21 起阈值放宽到 26 字，为的是容纳「主体+设问钩子+落点」；
         超过 26 字仍打回，因为那种长度折叠后钩子就看不见了；
      2. 信号套路（给普通人的 N 个信号 / 该看懂 3 个信号）→ 打回。
         2026-12-22 用户明确不要再出现这类套公式标题，必须早于硬锚点判定，
         否则「3 个信号」里的数字会骗过下一级直接放行；
      3. 空壳量词（加 3 个杠杆 / 这两类活）→ 打回。同样早于硬锚点；
      4. 有硬锚点（数字 / 公司产品人物名）→ 放行；
      5. 命中抽象句式（说明一件事 / 对……的影响 / 到底是不是）→ 打回；
      6. 有叙事张力（引号细节 / 转折冲突 / 反常动作）→ 放行；
      7. 有具体物（显卡 / 价格 / 工资…）→ 放行；
      8. 什么都没有 → 看 NEWS_TITLE_REQUIRE_CONCRETE，默认打回。
    """
    text = strip_title_prefix(str(title or "")).strip()
    if not text:
        return True
    if len(text) > getattr(config, "TITLE_MAX_CHARS", 18):
        return True
    if title_has_signal_cliche(text):
        return True
    if title_has_hollow_quantity(text):
        return True
    if title_has_strong_anchor(text):
        return False
    patterns = getattr(config, "NEWS_TITLE_ABSTRACT_PATTERNS", ())
    if any(re.search(p, text) for p in patterns):
        return True
    if title_has_story_hook(text):
        return False
    if title_has_concrete_object(text):
        return False
    return bool(getattr(config, "NEWS_TITLE_REQUIRE_CONCRETE", True))


def title_quality_score(title: str) -> int:
    """给标题打一个粗分，用来判断重写候选是不是真的比原标题好。

    2026-12-04 加：原来自动重写是「取第一个合格候选」，只要不抽象就替换，
    从不比较谁更好——结果合规但平庸的候选把原标题顶掉了，用户体感就是
    「重写后质量更差」。有了分数就能反过来要求：候选必须明显更好才替换。

    评分只认「读者能一眼抓住的东西」，不认修辞：
      硬锚点（数字 / 公司人名）+3   —— 11 月数据里带锚点的标题阅读最高
      具体物（显卡 / 账单 / 工资）+2
      落点词（你的 / 普通人 / 该不该）+2 —— 决定读者觉不觉得「跟我有关」
      叙事张力（引号细节 / 转折冲突）+3 —— 2026-12-22 用户实测比落点词更抓人
      16-30 字 +2，短于 16 字 -1
      命中抽象句式 -3
      命中空转词（发生变化 / 带来影响）-2
      空壳量词（3 个杠杆 / 两类活）-4
      信号套路（给普通人的 N 个信号）-5 —— 用户明确不要再出现
    """
    text = strip_title_prefix(str(title or "")).strip()
    if not text:
        return -99
    score = 0
    if title_has_strong_anchor(text):
        score += 3
    if title_has_concrete_object(text):
        score += 2
    if any(w in text for w in getattr(config, "NEWS_PRACTICAL_LANDING_WORDS", ())):
        score += 2
    if title_has_story_hook(text):
        score += 3
    length = len(text)
    if 16 <= length <= 30:
        score += 2
    elif length < 16:
        score -= 1
    if any(re.search(p, text) for p in getattr(config, "NEWS_TITLE_ABSTRACT_PATTERNS", ())):
        score -= 3
    if any(w in text for w in getattr(config, "TITLE_EMPTY_PHRASES", ())):
        score -= 2
    if title_has_hollow_quantity(text):
        score -= 4
    if title_has_signal_cliche(text):
        score -= 5
    return score


def _is_domestic_item(item: dict[str, Any]) -> bool:
    """判断条目是不是国内中文源。

    主判据是标题里有没有中文——知乎/百度/微博的标题必然是中文，
    HN/Product Hunt/官方 RSS 的标题必然是英文，比维护来源白名单可靠。
    来源白名单只做兜底：国内媒体写英文产品名时（如"Qwen3 发布"）标题中文偏少。
    """
    # 队列里的稿件用 topic 存标题，抓来的候选用 title，两边都要认
    title = str(item.get("title") or item.get("topic") or "")
    if _cjk_count(title) >= 4:
        return True
    source = str(item.get("source", ""))
    if source.startswith("公众号"):
        return True
    return any(name in source for name in getattr(config, "DOMESTIC_SOURCE_NAMES", []))


def _is_english_material(item: dict[str, Any]) -> bool:
    """判断这条素材是不是英文，需要先翻译再写稿。

    只看"英文字母多、中文几乎没有"：中英混排的标题（如"GLM-5.4 开源"）
    读者能直接看懂，不必走翻译要求；纯英文标题才需要。
    """
    title = str(item.get("title") or item.get("topic") or "")
    text = f"{title} {item.get('desc', '') or ''}"
    latin = len(re.findall(r"[A-Za-z]", text))
    return latin >= 20 and _cjk_count(text) < 10


def _sidebiz_block(item: dict[str, Any]) -> str:
    """副业稿专用的数字要求；非副业稿件返回空串。

    只有 column=ai_sidebiz 才注入，早报（ai_news）完全不经过这里——
    早报要的是"这条资讯是什么"，副业要的是"要投多少、多久见钱"，
    两套写作目标不同，混用会把早报写成算账文、把副业写回资讯通稿。
    """
    if classify_column(item) != "ai_sidebiz":
        return ""
    rule = getattr(config, "SIDE_BIZ_DATA_RULE", "")
    if not rule:
        return ""
    # 知乎来源额外加"第三方自述"约束：回答里的收益数字最容易被直接搬走，
    # 一旦搬进正文或标题，就等于我们替别人做收益承诺。
    zhihu_note = ""
    if item.get("zhihu_kind"):
        zhihu_note = "\n" + str(getattr(config, "ZHIHU_QA_RULE", "")) + "\n"
    desc = str(item.get("desc") or "")
    if not _sidebiz_has_data(item):
        # 素材里连一个带单位的数字都没有，先告诉模型"没有"，比让它自由发挥安全
        return (
            rule
            + "\n\n本次素材提示：这条素材里没有任何金额、时长或单量数字。"
            "正文必须直说「这类副业目前没有公开收益数据」，"
            "然后给读者可核查的口径（平台名、结算方式、怎么自己试出单价）。"
            "严禁自己补一个收益数字充当事实。"
            # 实测放开口子后，模型会写"按每单 50 元算一个月 500 元"——
            # 金额一编就是收益承诺，读者会照着算。所以无素材时直接禁掉金额，
            # 只留时间/次数/单量这类读者自己能验证的量。
            "**正文里不许出现任何金额数字（元、块、万、亿）**，"
            "时间、次数、单量可以写；需要谈钱时只写「单价与结算方式以平台当前规则为准」，"
            "不要给具体数字。\n"
            + zhihu_note
        )
    return rule + "\n" + zhihu_note


def _news_practical_block(item: dict[str, Any]) -> str:
    """早报栏的算账/实战要求；副业稿与 GitHub 专栏返回空串。

    早报与副业虽然都要"算账"，算的却不是一回事：
      早报——这条新闻改变了什么条件、读者该怎么用/怎么避；
      副业——这个项目要投多少、多久见钱。
    两套规则按 classify_column 严格分流，避免早报被写成副业教程。
    """
    if not getattr(config, "NEWS_PRACTICAL_MODE", True):
        return ""
    if classify_column(item) != "ai_news":
        return ""
    return "\n" + str(getattr(config, "NEWS_PRACTICAL_RULE", "")) + "\n"


def _translation_block(item: dict[str, Any]) -> str:
    """英文素材的翻译与本地化要求；中文素材返回空串。

    为什么不能只在提示词里写"请用中文输出"：实测英文标题直接丢进去，
    模型会把标题原样抄成英文、正文中英混排、还爱生造译名
    （"loop transformer"被硬翻成"环形变压器"）。这里把这几类错逐条写死。

    GitHub 项目类条目单独放宽第一条：仓库名是读者搜索用的标识，
    硬翻或删掉反而让人找不到项目，所以标题允许保留英文仓库名。
    """
    if not getattr(config, "TRANSLATE_FOREIGN_ITEMS", True):
        return ""
    if not _is_english_material(item):
        return ""

    text = f"{item.get('title', '')} {item.get('url', '')} {item.get('source', '')}"
    is_repo = "github.com" in text or "GitHub" in text or "github" in text
    title_rule = (
        "1. 标题必须是通顺的中文；仓库名/项目名保留英文原样（读者就按这个名字搜），"
        "但标题其余部分必须是中文，不许整条标题都是英文\n"
        if is_repo
        else "1. 标题必须是通顺的中文，标题里不许留英文单词，"
        "也不许写成「英文原标题（中文翻译）」这种中英混排\n"
    )
    # 实测：「循环 transformer 首次落地」这种标题读完了不知道是谁发的什么事。
    # 英文源本来就没有中文主体名，不硬性要求的话模型会只写"某模型/某架构"。
    title_rule += (
        "   标题里必须出现主体名（公司名或模型/产品名，如「智谱」「GLM-5.4」"
        "「OpenAI」），让读者一眼知道是谁发布的\n"
    )

    return (
        "\n翻译与本地化要求（这条素材是英文，最终必须是一篇中文稿）：\n"
        + title_rule
        + "2. 公司名、产品名、模型名、人名第一次出现写成「中文常用译名（English 原名）」，"
        "之后一律用中文；已经有通行叫法的（OpenAI、ChatGPT、Claude、GitHub）"
        "直接用惯用写法，不要硬翻成「开放人工智能」这类生造译名\n"
        "3. 技术术语用国内开发者熟悉的说法：fine-tuning→微调、inference→推理、"
        "benchmark→基准测试、open-source→开源、agent→智能体、reasoning→推理能力\n"
        "4. 模型架构名和论文术语（loop transformer、MoE、RLHF、diffusion 之类）"
        "国内没有统一译名时，**直接保留英文原词，不要自己造中文名字**——"
        "造出来的译名读者看不懂，去搜也搜不到\n"
        "5. 数字、单位、金额、机构名按素材如实翻译，不许换算、不许四舍五入、"
        "不许补原文没有的单位\n"
        "6. 不许把英文原句整段贴进正文充当引文，也不许因为翻译顺手补充原文没有的背景\n"
        "7. 素材只有一句话时，把它翻准、讲清「这是什么、解决什么问题」就够，"
        "不要靠想象补产品细节\n"
    )


def build_daily_quotas(now: datetime | None = None) -> dict[str, int]:
    """算今天各栏目该生成几篇。daily_job 每天调用一次。

    GitHub 周报默认只在周日生成（1 篇），周一到周六为 0；
    AI 早报按发布排期分档（轻发 1 / 连载日 0 / 黄金日 2 / GitHub精选日 0）；
    副业散稿由 DAILY_SIDE_BIZ_COUNT 控制（当前 0），副业连载由 series.py 独立生成。
    """
    quotas = {
        "github": (
            min(getattr(config, "DAILY_GITHUB_COLUMN", 1), 1)
            if github_column_due(now)
            else 0
        ),
        "ai_news": getattr(config, "DAILY_NEWS_COUNT", 5),
        "ai_sidebiz": getattr(config, "DAILY_SIDE_BIZ_COUNT", 2),
    }
    # 让生成条数跟发布计划走（2026-12-03 默认开，PLAN_AWARE_QUOTAS=0 可回退）。
    # 传 today 保证和 github_column_due(now) 用同一天，跨日补跑不会两边错位。
    try:
        from core import publish_plan
        return publish_plan.quota_adjust(
            quotas, today=(now or datetime.now()).date()
        )
    except Exception:
        return quotas


def fetch_scheduled_items(quotas: dict[str, int]) -> list[dict[str, Any]]:
    """按三条内容线的配额抓选题，每个候选预打 column 标记。

    与 fetch_topic_items（网页手动生成用）分开：这里要为副业栏定向找素材，
    并让早报避开副业词，否则 classify_column 会把两类稿串台。
    顺序：GitHub 专栏 → 副业（素材稀缺先挑）→ 早报（素材充足后补）。
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    # 实体 -> items 里的下标。早报去重与"同事件改中文源"都靠它定位。
    # 只记录 ai_news 条目（见 config.TOPIC_ENTITY_ALIASES）。
    entity_owner: dict[str, int] = {}

    # 2026-11-30 跨批次去重基准：seen/entity_owner 只在"本次抓取"内有效，
    # 之前从没和队列里已有的稿比对——实测同一条素材连进 3 天（GPT-6 蛋白设计）、
    # 单日 2 篇（Google Antigravity），自己跟自己抢流量。
    # 队列稿的 topic 存的是原始素材标题，候选的 title/topic 也是原始标题，
    # 归一化后可直接比对；长度 >=8 才比，避免「OpenAI」这种泛标题误杀不同事件。
    # 归一化统一走模块级 _title_fingerprint，避免两处实现漂移
    _norm_dedup = _title_fingerprint

    try:
        _queued = load_queue()
    except Exception:  # noqa: BLE001 - 读队列失败不该挡住出稿
        _queued = []
    queue_topics: set[str] = set()
    # 同题相似度比对要用原始标题（queue_topics 存的是归一化串，打日志看不出原文）
    queue_titles: list[str] = []
    for _a in _queued:
        _u = str(_a.get("url") or "").strip().rstrip("/")
        if _u:
            seen.add(_u)
        for _f in ("topic", "title"):
            _raw = str(_a.get(_f) or "").strip()
            _n = _norm_dedup(_raw)
            if len(_n) >= 8:
                queue_topics.add(_n)
                queue_titles.append(_raw)

    # 本批次已接受的 ai_news 标题：跨 take() 共用，拦住同批次内的同事件双稿
    accepted_titles: list[str] = []

    def _replace_foreign_same_event(
        candidate: dict[str, Any], entities: set[str]
    ) -> bool:
        """中文源顶替同事件的英文源条目，成功返回 True（名额不变）。

        为什么需要：HN 的英伟达换帅 2431 分排在第 2，知乎同一条 1478 万热度排第 4，
        先到先得的结果是英文版占位、中文版被丢。中文读者要的是本地语境的解读，
        同一件事有中文源时不该用英文源。
        """
        for entity in entities:
            index = entity_owner.get(entity)
            if index is None:
                continue
            owner = items[index]
            if owner.get("column") != "ai_news" or _is_domestic_item(owner):
                continue
            # 固定槽位（GitHub 当日涨星、厂商官方源）不许被顶替：
            # 实测「OpenAI and Cisco 合作」会被知乎一条"Dario 曾在 OpenAI 工作"
            # 顶掉——两者只是都提到 OpenAI，根本不是同一件事，
            # 顶完官方源那一格就空了，报道方向也跟着缺一条。
            if owner.get("pinned"):
                continue
            key = (candidate.get("url") or candidate.get("title") or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            row = dict(candidate)
            row["column"] = "ai_news"
            for old_entity in topic_entities(owner):
                if entity_owner.get(old_entity) == index:
                    entity_owner.pop(old_entity, None)
            items[index] = row
            for new_entity in topic_entities(row):
                entity_owner[new_entity] = index
            print(
                f"  同事件改中文源：「{str(owner.get('title', ''))[:28]}」"
                f"→「{str(row.get('title', ''))[:28]}」"
            )
            return True
        return False

    def take(
        candidates: list[dict[str, Any]],
        quota: int,
        column: str,
        sidebiz_only: bool = False,
        skip_sidebiz: bool = False,
        pin: bool = False,
    ) -> int:
        """按配额取候选，返回实际新增数。带硬过滤、栏目标记与跨栏目去重。

        pin=True 表示固定槽位（GitHub 当日涨星、厂商官方源）：这类条目
        不允许被后面"同事件改中文源"的逻辑顶替，否则报道方向会缺一块。
        """
        added = 0
        for candidate in candidates:
            if added >= quota:
                break
            if topic_blocked(candidate):
                continue
            entities: set[str] = set()
            if column == "ai_news":
                # 2026-11-29：选题层堵非 AI 新闻。「机关单位带头用二手」这种
                # 话题靠「发布会」弱相关词混进热榜（relevance_score=3），写出来
                # 标题必然跟 AI 无关。用 AI 主体词白名单在入池前挡掉——
                # 检查 title+topic+desc：知乎问答标题常不写 AI，但素材里有。
                ai_words = getattr(config, "NEWS_PRACTICAL_AI_SUBJECT_WORDS", [])
                # pin=True 的是固定槽位（GitHub 当日涨星、厂商官方源），
                # 这些是人工定死的 AI 方向，不参与关键词过滤。
                if ai_words and not pin:
                    subject_text = " ".join(
                        str(candidate.get(k) or "")
                        for k in ("title", "topic", "desc")
                    )
                    if not any(w in subject_text for w in ai_words):
                        continue
                entities = topic_entities(candidate)
                # 去重只针对"同事件"，不针对"同公司"。
                # 实测踩过两种错：
                #  a) 一条"黄仁勋回归英伟达"会以知乎中文版 + HN 英文版同时进早报；
                #  b) 反过来按"先到先得"砍，又会让英文 HN 抢走名额、中文版被丢。
                # 现在的规则：
                #  · 英文源撞上已占位的任何条目 → 当同一事件，跳过（双语版只留一份）
                #  · 中文源撞上英文源 → 顶替它（同一件事优先中文语境的解读）
                #  · 中文源撞上中文源 → 放行（"OpenAI 和思科合作"与"Dario 曾在
                #    OpenAI 工作"是两件事，只因为都提 OpenAI 就砍掉一条是误杀）
                if entities and any(e in entity_owner for e in entities):
                    if _is_english_material(candidate):
                        continue
                    if _replace_foreign_same_event(candidate, entities):
                        continue
            is_biz = _is_sidebiz(candidate)
            if sidebiz_only and not is_biz:
                continue
            if skip_sidebiz and is_biz:
                continue
            # 跨批次查重：早报候选的原始素材标题若已在队列里出现过，直接跳过。
            # 用 topic 优先（候选抓取时标题=原始标题，成稿后 topic 仍存原始标题），
            # 这样同一条英文素材换了中文标题也不会再进（GPT-6 蛋白设计连进 3 天）。
            # 兜底词库/FALLBACK 这类无来源的短标题不参与（长度不足 8）。
            if column == "ai_news" and getattr(config, "NEWS_CROSS_BATCH_DEDUP", True):
                probe = _norm_dedup(
                    candidate.get("topic") or candidate.get("title") or ""
                )
                if len(probe) >= 8 and probe in queue_topics:
                    continue
            # 同题相似度去重（2026-12-03）：精确匹配拦不住「同一件事换个说法」。
            # 实测「本地AI命令行接语音控制，到底是不是空话」与「…没配好，语音指挥
            # 应用就是空话」两篇都进队列，发出去互相分流（阅读 0 / 1）。
            if column == "ai_news" and getattr(config, "NEWS_SAME_TOPIC_DEDUP", True):
                cand_title = str(
                    candidate.get("topic") or candidate.get("title") or ""
                )
                same = next(
                    (
                        t for t in (queue_titles + accepted_titles)
                        if titles_same_topic(cand_title, t)
                    ),
                    "",
                )
                if same:
                    print(f"  同题跳过：「{cand_title[:26]}」≈「{same[:26]}」")
                    continue
            key = (candidate.get("url") or candidate.get("title") or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            row = dict(candidate)
            row["column"] = column
            if pin:
                row["pinned"] = True
            items.append(row)
            if column == "ai_news":
                accepted_titles.append(
                    str(row.get("title") or row.get("topic") or "")
                )
                for entity in entities:
                    entity_owner[entity] = len(items) - 1
            added += 1
        return added

    # 1. GitHub 周报：只在周日 1 篇（2026-12-02 改成「一周精选合集」），走专用提示词。
    #    抓 N 个项目打包成一篇，而不是只讲透一个——用户要的是"一周精选推荐的项目"。
    gh_quota = max(0, int(quotas.get("github", 0)))
    if gh_quota > 0:
        try:
            recommended: set[str] = set()
            for a in load_queue():
                if a.get("column") != "github":
                    continue
                if a.get("url"):
                    recommended.add(str(a["url"]).rstrip("/"))
                # 合集稿：把里面每个项目都算"推荐过"，避免下周同一批又上一遍
                for r in (a.get("repos") or []):
                    if isinstance(r, dict) and r.get("url"):
                        recommended.add(str(r["url"]).rstrip("/"))
        except Exception:  # noqa: BLE001 - 去重失败不该挡住生成
            recommended = set()
        weekly_n = max(1, int(getattr(config, "GITHUB_WEEKLY_COUNT", 6)))
        gh = hot_topics.fetch_github(
            weekly_n,
            min_stars=getattr(config, "GITHUB_COLUMN_MIN_STARS", 1000),
            column=True,
            exclude_urls=recommended,
        )
        packed = _pack_github_weekly(gh)
        # 打包稿直接入 items（不走 take：合集是 1 个条目对应 1 篇，不需要实体去重）
        if packed and not topic_blocked(packed) and len(items) < gh_quota:
            items.append(packed)

    # 2. AI 副业：热榜/一手源命中副业词的优先 > 公众号搜索（素材补充）> 兜底词库
    #    2026-11-24 调整：原来第一个来源是搜狗微信搜索（同行写过的稿），实测 9 篇
    #    副业稿 100% 来自这里、0 篇来自热榜——素材只有一句同行标题加一句摘要，
    #    正文只能靠通用道理推演，平均只带 1.2 个"带单位的数字"。
    #    现在反过来：热榜/一手源优先（有真实事件和数字），公众号搜索退为素材补充
    #    （SIDE_BIZ_WECHAT_AS_FALLBACK=1），兜底词库最后。
    #    顺序之外按"素材厚度"排序：有金额/单量/平台名的排前面，
    #    只有一句感慨的排后面——不然它占了名额，写出来必然是空话。
    biz_quota = max(0, int(quotas.get("ai_sidebiz", 0)))
    if biz_quota > 0:
        # 2a. 知乎问答：读者真实在问的问题 + 高赞回答（有 cookie）；
        #     没有登录态时自动降级成知乎搜索摘要（source 标「知乎搜索」，
        #     不冒充回答）。这类素材比同行公众号稿贴题得多，所以排最前。
        zhihu_biz: list[dict[str, Any]] = []
        if getattr(config, "USE_ZHIHU_QA", True):
            try:
                zhihu_biz = hot_topics.fetch_zhihu_qa(max(biz_quota * 3, 6))
            except Exception as exc:  # noqa: BLE001
                print(f"  副业栏·知乎问答抓取失败：{exc}")
            zhihu_biz.sort(key=_sidebiz_material_score, reverse=True)

        hot_biz: list[dict[str, Any]] = []
        wechat_biz: list[dict[str, Any]] = []
        try:
            hot_biz = [
                x
                for x in hot_topics.collect(max(biz_quota * 4, 12), require_desc=True)
                if _is_sidebiz(x)
            ]
        except Exception as exc:  # noqa: BLE001 - 单源挂了不影响其它源
            print(f"  副业栏·热榜抓取失败：{exc}")
        # 国内技术媒体 RSS 里命中副业词的（爱范儿/IT之家偶尔会写"AI 变现"报道）。
        # 搜狗微信 2026-11-24 起对本机返回空响应，副业栏实际只剩这一条真实素材来源，
        # 不接上就只能靠兜底词库空写。
        try:
            rss_biz = [
                x for x in _fetch_rss_items(max(biz_quota * 8, 24))
                if _is_sidebiz(x)
            ]
        except Exception as exc:  # noqa: BLE001
            print(f"  副业栏·国内媒体抓取失败：{exc}")
            rss_biz = []
        # 热榜 + 国内媒体合成"真实素材段"，按同链接去重后再按素材厚度排序
        primary_biz: list[dict[str, Any]] = []
        _seen_biz: set[str] = set()
        for row in hot_biz + rss_biz:
            key_biz = str(row.get("url") or row.get("title") or "").strip()
            if not key_biz or key_biz in _seen_biz:
                continue
            _seen_biz.add(key_biz)
            primary_biz.append(row)
        primary_biz.sort(key=_sidebiz_material_score, reverse=True)
        if getattr(config, "USE_WECHAT_SEARCH", True):
            try:
                wechat_biz = hot_topics.fetch_wechat_search(max(biz_quota * 3, 9))
            except Exception as exc:  # noqa: BLE001
                print(f"  副业栏·公众号搜索失败：{exc}")

        # 队列里已经出过的副业题不再重复：实测同一条同行爆款被搜到三次，
        # 三分钟内生成了 3 篇同题稿。只对公众号搜索去重——热榜每天本来就在变，
        # 且它才是"同题重复"的根源。
        def _norm_biz_title(text: str) -> str:
            return re.sub(r"[\s·:：,，。.、!！?？\"'“”‘’（）()【】\[\]-]", "", text or "")

        try:
            recent_biz = [
                _norm_biz_title(str(a.get("title") or ""))
                for a in load_queue()
                if a.get("column") == "ai_sidebiz"
            ]
        except Exception:  # noqa: BLE001 - 去重失败不该挡住出稿
            recent_biz = []
        if recent_biz and wechat_biz:
            deduped: list[dict[str, Any]] = []
            for row in wechat_biz:
                norm = _norm_biz_title(str(row.get("title") or ""))
                # 互相包含即视为同题（同行标题常在前后加减几个字）；太短的标题不比，避免误杀
                same = norm and any(
                    len(norm) >= 8 and len(old) >= 8 and (norm in old or old in norm)
                    for old in recent_biz
                )
                if same:
                    continue
                deduped.append(row)
            wechat_biz = deduped

        wechat_biz.sort(key=_sidebiz_material_score, reverse=True)

        # 兜底词库按日期轮换，并跳过队列里最近用过的题——
        # 公众号搜索常触发验证码，兜底词是高频路径，不轮换就会天天出同样两条。
        try:
            used_biz = {
                str(a.get("topic") or a.get("title", ""))
                for a in load_queue()
                if a.get("column") == "ai_sidebiz"
            }
        except Exception:  # noqa: BLE001
            used_biz = set()
        all_fallback = config.SIDE_BIZ_FALLBACK_TOPICS
        offset = datetime.now().day % len(all_fallback) if all_fallback else 0
        rotated = all_fallback[offset:] + all_fallback[:offset]
        fresh = [t for t in rotated if t not in used_biz] or rotated
        biz_fallback = [{"title": t, "source": "副业词库", "hot": 0} for t in fresh]

        if getattr(config, "SIDE_BIZ_WECHAT_AS_FALLBACK", True):
            biz_pool = zhihu_biz + primary_biz + wechat_biz + biz_fallback
        else:  # 旧顺序，留开关方便回滚
            biz_pool = wechat_biz + zhihu_biz + primary_biz + biz_fallback
        # 前 biz_quota 条一条素材都没有时把话说在前头：这几篇只能给口径、给不了数字。
        # 2026-11-24 实测就是这个状态——搜狗微信被墙（返回空）、热榜无一命中副业词，
        # 副业栏 100% 掉到兜底词库。日志里写清，免得事后以为是提示词没生效。
        head = biz_pool[:biz_quota]
        if head and not any(str(r.get("desc") or "").strip() for r in head):
            print(
                "  副业栏·本次候选全无素材（公众号搜索无结果 + 热榜/RSS 无副业命中），"
                "靠兜底词库出稿：正文只会给可核查口径，不会给收益数字"
            )
        take(biz_pool, biz_quota, "ai_sidebiz", sidebiz_only=True)

    # 3. AI 早报：按报道方向留固定槽位，再让热榜/海外源补位
    #    2026-11-24 调整：原来 5 条全靠热榜 collect()，国内技术媒体和官方源
    #    实际上永远轮不到（热榜永远凑得满 5 条），"五个方向"等于只覆盖了一个。
    #    现在固定给 GitHub 当日涨星 1 条、厂商官方源 1 条，剩下的才给热榜。
    news_quota = max(0, int(quotas.get("ai_news", 0)))
    if news_quota > 0:
        added = 0
        gh_added = 0  # GitHub 当日涨星实际占了几条，决定要不要给 HN 留兜底位

        # 3a. 方向三：GitHub Trending 当日涨星 TOP3（默认只占 1 条）
        if getattr(config, "USE_GITHUB_TRENDING_DAILY", True):
            try:
                recommended = {
                    str(a.get("url", "")).rstrip("/")
                    for a in load_queue()
                    if a.get("column") == "github" and a.get("url")
                }
            except Exception:  # noqa: BLE001 - 去重失败不该挡住生成
                recommended = set()
            try:
                tops = [
                    x for x in hot_topics.fetch_github_trending_daily_top(
                        getattr(config, "GITHUB_TRENDING_DAILY_TOP", 3)
                    )
                    if str(x.get("url", "")).rstrip("/") not in recommended
                ]
            except Exception as exc:  # noqa: BLE001
                print(f"  GitHub 当日涨星抓取失败：{exc}")
                tops = []
            slot = min(getattr(config, "GITHUB_TRENDING_DAILY_SLOTS", 1), news_quota)
            gh_added = take(tops, slot, "ai_news", skip_sidebiz=True, pin=True)
            added += gh_added

        # 3b. 方向一/二：厂商官方源（OpenAI/Google/DeepMind/Meta/Anthropic）占 1 条
        if getattr(config, "USE_OFFICIAL_SOURCES", True) and added < news_quota:
            try:
                official = _fetch_official_items(max(3, news_quota))
            except Exception as exc:  # noqa: BLE001
                print(f"  官方源选题失败：{exc}")
                official = []
            added += take(official, 1, "ai_news", skip_sidebiz=True, pin=True)

        # 3c. 方向四/五：国内热榜优先，海外（HN / Product Hunt）只做兜底
        #     公众号搜索最多留 1 条——那是同行写过的稿，多了就是洗稿
        #     2026-11-24 第二轮：原来"热榜+海外"混在一起按分取，海外一手源
        #     prescore=4 恒定压过热榜 3 分，5 条里 4 条海外、真热点反被挤掉。
        #     现在拆成国内/海外两组，先按 domestic_cap 填国内，留 1 个海外兜底位。
        hot = hot_topics.collect(max(news_quota * 3, 12), require_desc=True)
        wechat_rows = [x for x in hot if str(x.get("source", "")).startswith("公众号")]
        domestic_rows = [
            x
            for x in hot
            if _is_domestic_item(x) and not str(x.get("source", "")).startswith("公众号")
        ]
        overseas_rows = [x for x in hot if not _is_domestic_item(x)]

        if getattr(config, "NEWS_DOMESTIC_FIRST", True):
            remaining = news_quota - added
            # "GitHub 当日涨星" 和 "HN 高分条目" 二选一：涨星已经占了那一格，
            # 就不再给海外留位，名额全给国内。涨星没抓到（源挂了/当日无 AI 项目）时，
            # 才把这一格让给 HN 兜底。
            reserve = (
                0
                if gh_added
                else min(getattr(config, "OVERSEAS_NEWS_MAX", 1), max(0, remaining))
            )
            domestic_cap = max(0, remaining - reserve)
            # 3c-1 国内热榜先占名额
            added += take(
                domestic_rows + wechat_rows[:1], domestic_cap, "ai_news", skip_sidebiz=True
            )
            # 3c-2 国内技术媒体 RSS（IT之家/开源中国/雷峰网/爱范儿/博客园/量子位）
            if added < domestic_cap:
                added += take(
                    _fetch_rss_items(news_quota),
                    domestic_cap - added,
                    "ai_news",
                    skip_sidebiz=True,
                )
            # 3c-3 海外兜底（HN 高分条目 / Product Hunt），最多 OVERSEAS_NEWS_MAX 条
            if added < news_quota:
                added += take(
                    overseas_rows, news_quota - added, "ai_news", skip_sidebiz=True
                )
            # 3c-4 海外也没货，把预留位还给国内（RQ 会跳过已选过的，只补新的）
            if added < news_quota:
                added += take(
                    domestic_rows + wechat_rows[:1],
                    news_quota - added,
                    "ai_news",
                    skip_sidebiz=True,
                )
        else:
            other_rows = [
                x for x in hot if not str(x.get("source", "")).startswith("公众号")
            ]
            added += take(
                other_rows + wechat_rows[:1], news_quota - added, "ai_news", skip_sidebiz=True
            )
            # 3d. 国内技术媒体 RSS 补位
            if added < news_quota:
                added += take(
                    _fetch_rss_items(news_quota),
                    news_quota - added,
                    "ai_news",
                    skip_sidebiz=True,
                )
        if added < news_quota:
            added += take(
                [{"title": t, "source": "领域词库", "hot": 0} for t in config.FALLBACK_TOPICS],
                news_quota - added, "ai_news", skip_sidebiz=True,
            )

    return items


def fetch_topic_items(limit: int) -> list[dict[str, Any]]:
    """抓选题（网页手动生成用旧逻辑），返回带来源的信息。

    国内源优先、且"有真实素材优先"的分层策略：
      1. 全网多平台热榜（知乎/百度/微博/公众号/B站/抖音/快手/头条）里技术话题：约 50%
         （公众号搜索结果最多留 1 条——那是同行写过的稿，多了就是洗稿）
      2. 国内技术媒体 RSS（IT之家/开源中国/雷峰网/爱范儿/博客园/量子位）：轮转补齐
      3. DailyHot 聚合源（可选，默认关）：补带摘要的跨平台热榜，约 20%
      4. 掘金技术热榜：只有标题，仅在有素材的源不足时兜底 1 条
      5. 全网热榜里只有标题的条目（抖音/快手/B站/头条）：再兜底
      6. GitHub 热门：境外站不稳，最后兜底
      7. 备用领域词保底
    每条含 {title, desc, url, source, hot}，供审核页展示与 AI 基于事实写作。
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    used_entities: set[str] = set()  # 同一主体只占一个名额，避免一条新闻两个语言版本都进

    # 0. GitHub 周报：只在每周日占 1 篇（2026-12-02 改为「一周精选合集」），放队列最前面。
    #    跟第 6 步"GitHub 当热点线索"是两回事，互不冲突（周报走专用提示词）。
    #    网页手动生成也走这里，必须同样受"只在周日"约束，否则多点几次就天天出周报。
    column_quota = min(getattr(config, "DAILY_GITHUB_COLUMN", 1), limit) if github_column_due() else 0
    if column_quota > 0:
        # 去重：已推荐过的项目不再重复上（读队列里 column=github 的 url 与 repos）
        try:
            recommended: set[str] = set()
            for a in load_queue():
                if a.get("column") != "github":
                    continue
                if a.get("url"):
                    recommended.add(str(a["url"]).rstrip("/"))
                for r in (a.get("repos") or []):
                    if isinstance(r, dict) and r.get("url"):
                        recommended.add(str(r["url"]).rstrip("/"))
        except Exception:  # noqa: BLE001 - 去重失败不该挡住生成
            recommended = set()
        weekly_n = max(1, int(getattr(config, "GITHUB_WEEKLY_COUNT", 6)))
        column_items = hot_topics.fetch_github(
            weekly_n,
            min_stars=getattr(config, "GITHUB_COLUMN_MIN_STARS", 1000),
            column=True,
            exclude_urls=recommended,
        )
        packed = _pack_github_weekly(column_items)
        if packed and not topic_blocked(packed) and len(items) < column_quota:
            items.append(packed)

    def take(candidates: list[dict[str, Any]], quota: int) -> None:
        """按配额取候选，用 url（退回 title）去重，不超过总上限 limit。"""
        nonlocal used_entities
        added = 0
        for candidate in candidates:
            if added >= quota or len(items) >= limit:
                break
            # 账号定位的硬过滤——所有来源都过这一关（RSS 以前是漏网之鱼）
            if topic_blocked(candidate):
                continue
            entities = topic_entities(candidate)
            if entities & used_entities:
                continue
            key = (candidate.get("url") or candidate.get("title") or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            used_entities |= entities
            items.append(candidate)
            added += 1

    # 1. 方向三 + 方向一：GitHub 当日涨星、厂商官方源各占 1 条
    #    与定时任务（build_topics）保持一致，否则手动生成出来的稿全是热榜，
    #    跟自动跑的不是一个调性。
    if getattr(config, "USE_GITHUB_TRENDING_DAILY", True):
        try:
            written = {
                str(a.get("url", "")).rstrip("/")
                for a in load_queue()
                if a.get("url")
            }
        except Exception:  # noqa: BLE001
            written = set()
        try:
            tops = [
                x for x in hot_topics.fetch_github_trending_daily_top(
                    getattr(config, "GITHUB_TRENDING_DAILY_TOP", 3)
                )
                if str(x.get("url", "")).rstrip("/") not in written
            ]
            take(tops[:1], 1)
        except Exception as exc:  # noqa: BLE001
            print(f"  GitHub 当日涨星抓取失败：{exc}")

    if getattr(config, "USE_OFFICIAL_SOURCES", True):
        try:
            take(_fetch_official_items(3), 1)
        except Exception as exc:  # noqa: BLE001
            print(f"  官方源选题失败：{exc}")

    # 2. 全网热榜技术话题：约 50%，至少 2 条
    #    只取带真实摘要的条目（抖音/快手只有标题，写出来必然空泛，故不用）
    hot_quota = max(2, round(limit * 0.5))
    hot_candidates = hot_topics.collect(max(limit * 2, 6), require_desc=True)
    # 公众号搜索结果全是"同行已经写过的稿"，命中最稳但最容易变成洗稿，
    # 所以只留 1 条当角度参考，其余位置让给知乎/百度这类"事件本身"的源
    wechat_rows = [x for x in hot_candidates if str(x.get("source", "")).startswith("公众号")]
    other_rows = [
        x for x in hot_candidates if not str(x.get("source", "")).startswith("公众号")
    ]
    take(other_rows + wechat_rows[:1], hot_quota)

    # 2. 国内技术媒体 RSS（IT之家/开源中国/雷峰网/爱范儿/博客园/量子位）：轮转补齐
    take(_fetch_rss_items(limit), limit)

    # 3. DailyHot 聚合源（默认关闭，需在 .env 写 USE_DAILYHOT=1）：
    #    补一批带摘要的跨平台热榜，只取相关分 > 0 的，配额 20%
    if len(items) < limit and getattr(config, "USE_DAILYHOT", False):
        daily = [
            x for x in hot_topics.fetch_dailyhot(max(limit, 6))
            if (x.get("desc") or "").strip()
            and hot_topics.relevance_score(x["title"]) > 0
        ]
        daily.sort(key=lambda x: hot_topics.relevance_score(x["title"]), reverse=True)
        take(daily, max(1, round(limit * 0.2)))

    # 4. 掘金技术热榜：只有标题无摘要，仅在有素材的源不够时兜底 1 条
    if len(items) < limit and getattr(config, "USE_JUEJIN_TOPICS", True):
        juejin_items = hot_topics.fetch_juejin(max(3, limit))
        juejin_items.sort(key=lambda x: hot_topics.relevance_score(x["title"]), reverse=True)
        take(juejin_items, 1)

    # 5. 全网热榜里只有标题的条目（如头条）：再兜底
    if len(items) < limit:
        take(hot_topics.collect(max(limit * 2, 6), require_desc=False), 1)

    # 6. GitHub 热门：境外站不稳，最后兜底 1 条
    if len(items) < limit and getattr(config, "USE_GITHUB_TOPICS", True):
        take(hot_topics.fetch_github(max(2, limit)), 1)

    # 7. 备用领域词保底
    if len(items) < limit:
        take(
            [{"title": t, "source": "领域词库", "hot": 0} for t in config.FALLBACK_TOPICS],
            limit,
        )

    return items[:limit]


def _call_model(
    prompt: str,
    target: dict[str, str],
    timeout: int | None = None,
    max_tokens: int | None = None,
    temperature: float = 0.8,
) -> tuple[str | None, str]:
    """调单个模型，返回 (内容, 状态)。状态: ok / ratelimit / error。

    target 是 dict（provider/base_url/model/api_key），不是一个模型名字符串：
    跨平台兜底时智谱和 DeepSeek 的地址、key 都不一样，
    只传模型名会把 deepseek-flash 发到智谱的接口上去，必 400。

    timeout/max_tokens/temperature 可选：大纲这类短任务用更短的限时和
    token 上限，避免一次请求挂几分钟；不传则用默认 AI_TIMEOUT。
    """
    payload: dict[str, Any] = {
        "model": target["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    # 智谱 4.7 与 DeepSeek V4.1 都默认开深度思考（更慢、更费 token，
    # 思考内容还可能混进正文）。写稿用不上推理，默认显式关掉；
    # .env 里 AI_THINKING=1 可恢复默认行为。
    if not getattr(config, "AI_THINKING", False) and (
        (target["provider"] == "zhipu" and "4.7" in target["model"])
        or target["provider"] == "deepseek"
    ):
        payload["thinking"] = {"type": "disabled"}

    try:
        response = requests.post(
            f"{target['base_url']}/chat/completions",
            headers={
                "Authorization": f"Bearer {target['api_key']}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=timeout or getattr(config, "AI_TIMEOUT", 240),
        )
        if response.status_code == 429:
            return None, "ratelimit"
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"], "ok"
    # 加上 ValueError：AI 服务偶发会返回 200 但 body 是 HTML 错误页，
    # response.json() 会抛 JSONDecodeError（ValueError 子类）。不接住的话
    # 会一路冒泡成 Flask 500 HTML，前端只能看到 "Unexpected token '<'"。
    except (requests.RequestException, KeyError, IndexError, ValueError) as exc:
        print(f"  AI 调用失败({target['model']}): {exc}")
        return None, "error"


def call_ai(
    prompt: str,
    *,
    timeout: int | None = None,
    max_tokens: int | None = None,
    temperature: float = 0.8,
    on_status: Any = None,
) -> str | None:
    """按 config.ai_targets() 的顺序调用：主模型 → 兜底模型，全失败返回 None。

    兜底顺序由 .env 决定：
      AI_FALLBACK_PROVIDER=deepseek → 4.7 挂了换 DeepSeek（付费但稳）
      不配 → 退回同平台的 glm-4-flash（免费但会写出设问标题）
    限流和报错都会切换——免费档的 429 和偶发 500 都算"这家现在不能用"。

    timeout/max_tokens/temperature：可选，短任务（大纲）用来缩短等待。
    on_status：可选回调，接收一句中文状态（供审核页显示"换模型重试"）。
    """
    targets = config.ai_targets()
    if not targets:
        return None

    def _note(message: str) -> None:
        if on_status:
            try:
                on_status(message)
            except Exception:  # noqa: BLE001 - 状态回调不能打断调用
                pass

    for index, target in enumerate(targets):
        content, status = _call_model(
            prompt, target, timeout=timeout, max_tokens=max_tokens,
            temperature=temperature,
        )
        if status == "ok" and content and content.strip():
            if index:
                print(f"  已切到兜底模型 {target['model']} 出稿")
                _note(f"已切换到备用模型 {target['model']}")
            return content

        # 200 但正文为空（例如思考模式吞掉输出）也按失败处理，继续换模型
        reason = "限流" if status == "ratelimit" else (
            "返回空内容" if status == "ok" else "调用失败或超时"
        )
        nxt = targets[index + 1] if index + 1 < len(targets) else None
        if not nxt:
            print(f"  {target['model']} {reason}，无可用兜底")
            _note(f"{target['model']} {reason}")
            continue
        print(f"  {target['model']} {reason} → 换 {nxt['provider']}/{nxt['model']}")
        _note(f"{target['model']} {reason}，切换备用模型重试")
    return None


def material_grade(desc: str) -> str:
    """按素材厚度分档：rich / thin / title_only。

    决定能写多长、能写多深。以前只有"有摘要/没摘要"两档，
    结果 20 字摘要也被当成充足素材，写出来既短又空。
    """
    text = (desc or "").strip()
    if len(text) >= 150:
        return "rich"
    if len(text) >= 40:
        return "thin"
    return "title_only"


def word_count(body: str) -> int:
    """统计正文可见字数（去掉标签，不计标点后的空白）。"""
    return len(re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", body)))


def _github_repo_block(idx: int, r: dict[str, Any]) -> str:
    """把一个项目的真实字段列成清单，AI 照抄即可，不许记、不许猜。"""
    repo = str(r.get("repo") or "").strip()
    stars = r.get("stars") or 0
    week = r.get("stars_week") or 0
    rows = [f"项目 {idx}：{repo or '（仓库名缺失）'}"]
    rows.append(f"  仓库地址：{r.get('url') or '（素材未提供，不许自己拼）'}")
    rows.append(f"  Star 数：{stars:,}" if isinstance(stars, int) else f"  Star 数：{stars}")
    if week:
        rows.append(
            f"  本周新增 Star：{week:,}（这是它上榜的理由，正文必须点出这个数）"
            if isinstance(week, int) else f"  本周新增 Star：{week}"
        )
    if r.get("language"):
        rows.append(f"  主要语言：{r['language']}")
    lic = str(r.get("license") or "").strip()
    if lic and lic.upper() != "NOASSERTION":
        rows.append(f"  开源许可：{lic}")
    else:
        rows.append("  开源许可：素材未明确标注，提醒读者去仓库 LICENSE 核对")
    if r.get("pushed_at"):
        rows.append(f"  最近推送时间：{r['pushed_at']}（照实写日期，不要评价活不活跃）")
    if r.get("desc"):
        rows.append(f"  官方简介：{r['desc']}")
    readme = str(r.get("readme") or "").strip()
    if readme:
        rows.append(f"  README 片段（命令只能从这里取）：{readme}")
    return "\n".join(rows)


def _build_github_column_prompt(item: dict[str, Any]) -> str:
    """GitHub 周报提示词（2026-12-02 改为「本周精选合集」）。

    一期推荐 N 个近期热门项目，而不是只讲透一个——用户要的是
    "周日出一周精选推荐的项目"。素材全部来自 GitHub API 的真实字段，
    AI 只做取舍和组织，不许编造 star 数、许可、更新时间、命令参数或项目能力。

    兼容：旧队列里的单项目稿（没有 repos 字段）把它自己当一个项目处理，
    重写时不会被判为无素材。
    """
    repos = [r for r in (item.get("repos") or []) if isinstance(r, dict)]
    if not repos:
        # 旧数据 / 手动单项目：item 自身就是那个项目
        repos = [item]

    n = len(repos)
    material = (
        f"【本周项目清单（共 {n} 个），每一项都来自抓取，必须照实用，一个字都不许改】\n\n"
        + "\n\n".join(_github_repo_block(i, r) for i, r in enumerate(repos, 1))
    )
    # 字数随项目数走：每个项目 150-250 字，加开头结尾
    lo = 150 * n + 150
    hi = 250 * n + 400

    return (
        f"你是开源项目周报作者，正在做一期「本周 GitHub 精选」，推荐 {n} 个近期热门项目。"
        "读者是开发者，想知道'这周哪些项目值得花时间看、哪个跟我有关'。\n\n"
        f"{material}\n\n"
        f"{profile_mod.prompt_block()}\n\n"
        "真实性硬要求（违反即作废）：\n"
        "1. 每个项目的 Star 数、本周新增 Star、许可、语言、最近推送时间、官方简介只能用上面给的值，"
        "不许改动、不许四舍五入、不许把多个项目的数据加总；\n"
        "2. 仓库地址必须是上面给的真实链接，不许自己拼、不许猜；\n"
        "3. 项目能力只写官方简介/README 里有的，不确定的直说'素材未说明，建议看仓库 README'；\n"
        "4. 不许把 A 项目的功能安到 B 项目头上，每个项目的描述只能用它自己那段素材；\n"
        "5. 命令参数只能取自 README 片段或通用安装方式，不许编版本号、参数名、API 路径；\n"
        "6. 不许写'据说是''广受好评''社区活跃'这类没有依据的评价；\n"
        "7. 不要在文末写「信息来源」「出处」或任何来源标注，排版时会统一去掉。\n\n"
        f"{config.GITHUB_COLUMN_RULE}\n\n"
        "输出格式（严格遵守，否则无法发布）：\n"
        f"{getattr(config, 'GITHUB_COLUMN_TITLE_RULE', config.TITLE_RULE)}\n"
        f"2. 正文按本周精选结构写，总字数 {lo}-{hi} 字；推荐 {n} 个项目就写 {n} 个小节，"
        "不许少写也不许凑数；\n"
        "3. 每个项目的小标题用两个井号加一个空格开头，格式：## 项目名（本周新增 X 星），"
        "X 必须是素材里的真实值；该项目没有本周新增数据时写 ## 项目名；\n"
        "4. 需要强调的句子用**这样**加粗，全文不超过 6 处；\n"
        "5. 全文只在最推荐的那 1 个项目里给命令，用三个反引号单独包成代码块，一行一条；\n"
        "6. 不要写导语说明、不要解释思路，直接输出标题和正文。"
    )


def _publish_plan_block(item: dict[str, Any] | None = None) -> str:
    """今日发布定位的写法提示（2026-11-30）。

    单独包一层是为了：GitHub 专栏分支提前 return 不走这里；连载稿传
    prompt_override 也不经过 build_prompt，都不被"轻发/养号"规则误伤。
    """
    try:
        from core import publish_plan
        rule = publish_plan.writing_rule()
    except Exception:
        return ""
    return (rule + "\n\n") if rule else ""


def build_prompt(item: dict[str, Any]) -> str:
    """基于真实素材拼提示词，并要求 AI 不得编造事实。

    关键区分：素材厚 / 薄 / 只有标题。
    只有标题时 AI 无从得知事件经过，若仍按"新闻解读"写就必然编造，
    因此改成只写"概念澄清 + 应对方法"，并明确禁止描述任何经过和场景。
    """
    topic = item["title"]
    desc = item.get("desc", "").strip()
    source = item.get("source", "实时热榜")
    url = item.get("url", "").strip()

    # GitHub 本周精选（周日一篇周报，推荐多个项目），走专用提示词，不套资讯结构
    if item.get("column") == "github":
        return _build_github_column_prompt(item)

    grade = material_grade(desc)
    low, high = config.ARTICLE_WORDS[grade]
    # 三栏标题规则严格分流：副业算"投入产出"、早报算"新闻对普通人的影响"，
    # GitHub 专栏上面已单独 return。判据统一用 classify_column，
    # 跟审核页栏目筛选、队列 column 字段是同一套，避免串台。
    is_sidebiz = classify_column(item) == "ai_sidebiz"
    is_news = classify_column(item) == "ai_news" and getattr(
        config, "NEWS_PRACTICAL_MODE", True
    )
    title_rule = (
        getattr(config, "SIDE_BIZ_TITLE_RULE", config.TITLE_RULE) if is_sidebiz
        else getattr(config, "NEWS_PRACTICAL_TITLE_RULE", config.TITLE_RULE) if is_news
        else config.TITLE_RULE
    )
    length_rule = (
        f"2. 正文 {low}-{high} 字。字数靠「合法展开」那五条把每节写满，"
        "不是靠形容词和排比句灌水"
    )

    if grade == "title_only":
        material = (
            f"该话题来自{source}，只有标题、没有任何正文素材。\n"
            "因此本文只写两件事：这个概念/现象是什么，普通人该怎么看待和应对。\n"
            "绝对不要描述事件经过——不要写谁做了什么、发生在哪里、涉及多少人或多钱，"
            "这些信息你都没有，写出来就是编造。"
        )
    else:
        material = f"真实新闻摘要（来自{source}）：\n{desc}"
        if grade == "thin":
            material += (
                "\n（素材偏短，事件本身的信息就这么多。"
                "把篇幅放在机制解释、判断标准和操作路径上，不要替素材补经过。）"
            )
    task = (
        "请把这条新闻翻译成对普通人的影响与可执行判断，不要写成新闻播报。"
        if is_news
        else "请围绕下面的真实话题写一篇解读文章。"
    )

    source_line = f"\n原文链接：{url}" if url else ""
    # 英文源显式标成"英文原文标题"，否则模型会把它当成品名照抄进标题
    topic_label = "英文原文标题" if _is_english_material(item) else "话题"

    return (
        f"你是内容写手。{task}\n\n"
        f"{topic_label}：{topic}\n"
        f"{material}{source_line}\n\n"
        f"{profile_mod.prompt_block()}\n"
        f"{_translation_block(item)}\n"
        f"{_sidebiz_block(item)}"
        f"{_news_practical_block(item)}"
        f"{_publish_plan_block()}"
        "真实性硬要求（必须遵守，违反即作废）：\n"
        "1. 只能使用上面提供的真实素材，不得编造任何具体数字、人名、机构名、"
        "时间、地点或事件细节\n"
        "2. 严禁虚构具体场景来举例。像'比如有些学生会用 AI 写作业'"
        "'某公司曾发生……'这类看似具体、实则编造的表述一律不许出现\n"
        "3. 通用道理和方法可以讲，但必须写成建议或分析，不能写成事实陈述\n"
        "4. 素材没有说明原因、动机、背景时，绝对不要替它推测。"
        "禁止写'技术实力雄厚''团队经验丰富''市场需求旺盛'这类没有依据的归因，"
        "宁可直说'具体原因未披露'\n"
        "5. 不要在文末写「信息来源」「出处」「原文链接」或任何来源标注——"
        "这类信息会在排版时被统一去掉，写进去只会是废话\n"
        "6. 篇幅不够时按「怎么把文章写厚而不注水」那五条展开，"
        "绝不靠编造事实或堆形容词凑字数\n\n"
        "输出格式（严格遵守，否则无法发布）：\n"
        f"{title_rule}\n"
        f"{length_rule}\n"
        "3. 小标题必须用两个井号加一个空格开头，格式严格为：## 小标题文字\n"
        "   （不要写成 H2、不要写成'一、'、不要带尖括号或任何 HTML 标签）\n"
        "4. 需要强调的句子用**这样**加粗，每节最多加粗一句，不要通篇加粗\n"
        "5. 命令、配置片段用三个反引号单独包成代码块，一行一条命令；"
        "普通叙述不要放代码块\n"
        "6. 不要写导语说明、不要解释你的思路，直接输出标题和正文\n\n"
        f"{config.ARTICLE_SKELETON}\n"
        f"{config.INFO_GAIN_RULE}\n"
        f"{config.VIRAL_HOOK_RULE}\n"
"自检四问（写完自己过一遍）：\n"
"· 标题里有没有具体信息点，让人一眼知道跟自己有关？\n"
"· 开头三行之内，读者能不能看出'这事和我有什么干系'？\n"
"· 读完有没有一个可以马上做的动作？如果全是'应当重视''要加强'，回去改。\n"
"· 开头戳没戳中一个具体担心？有没有一句能单独截图转走的话？"
"结尾说没说清该转给谁？三样都没有就是白写。"
    )


def _clean_user_advice(advice: Any) -> str:
    """清洗用户在审核页填写的重写建议 / 自定义提示词。

    防一段随手粘贴的长文本把提示词撑爆：限总长 2000 字、限 30 行、
    去空行和控制字符。返回空串表示没有建议。
    """
    if not advice:
        return ""
    text = str(advice).replace("\r\n", "\n").replace("\r", "\n")[:2000]
    text = "".join(ch for ch in text if ch == "\n" or ch >= " ")
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()][:30]
    return "\n".join(ln if ln.startswith("·") else f"· {ln}" for ln in lines)


# 「删掉/不要提」类措辞：只有建议里带这些词，才去提取“必须消失的词”。
# 2026-12-29 用户反馈：提示词写「coze已经下架，把正文关于coze的内容去掉」，
# 重写完正文里 Coze 还在。除了提示词里“建议只调风格结构”的措辞和模型不听话，
# 连载稿的前情回顾还是代码按大纲拼的，会把往期主题里的 Coze 原样加回正文开头。
_REMOVAL_CUES = (
    "去掉", "删掉", "删除", "删去", "去除", "移除", "剔掉", "拿掉",
    "不要写", "不要提", "不要出现", "不要用", "不要再", "别写", "别提",
    "别出现", "别用", "不用提", "不再提",
)

# 提取英文词时忽略的通用词：这些不是具体产品/内容，别误当黑名单
_AVOID_LATIN_STOP = {
    "ai", "app", "ppt", "api", "the", "and", "for", "top", "pro", "pdf", "url",
}


def advice_avoid_terms(advice: Any) -> list[str]:
    """从用户的删除类建议里提取“成稿里必须彻底消失”的词。

    只认三种明确写法，宁缺毋滥（错杀会把正常内容也拦掉）：
    1) 引号/书名号里点名的词：把「扣子」删掉
    2) 英文/数字产品词：coze已经下架…去掉 / 去掉 GPT
    3) 「关于XX的内容/部分」：把正文关于coze的内容去掉
    建议里没有删除/下架类动词时一律不提取（普通风格建议不限制内容）。
    """
    text = _clean_user_advice(advice)
    if not text or not any(cue in text for cue in _REMOVAL_CUES):
        return []

    terms: list[str] = []

    def add(raw: Any) -> None:
        t = str(raw or "").strip(" 「」『』《》“”\"'‘’、，。,.：:；;（）()[]【】")
        # 正则可能把前面的“把/将/所有”一起带进来，剥掉再当词
        t = re.sub(r"^(?:把|将|所有|全部|文中|正文里?|文章里?)", "", t)
        t = t.strip(" 「」『』《》“”\"'‘’、，。,.：:；;（）()[]【】")
        if len(t) < 2 or len(t) > 20 or "\n" in t:
            return
        if t.lower() in _AVOID_LATIN_STOP:
            return
        if any(t.lower() == x.lower() for x in terms):
            return
        terms.append(t)

    # 1) 引号里点名的词
    for m in re.finditer(r"[「『《“\"'‘【]([^」』》”\"'’】\n]{2,20})[」』》”\"'’】]", text):
        add(m.group(1))
    # 3) 「关于XX的内容 / 关于XX的部分」
    for m in re.finditer(
        r"关于\s*([A-Za-z0-9\u4e00-\u9fff._+\- ]{2,20}?)\s*(?:的)?"
        r"(?:内容|部分|信息|段落|文字|说法|提到|相关)",
        text,
    ):
        add(m.group(1))
    # 4) 「提到XX的地方 / XX相关的内容」
    for m in re.finditer(
        r"(?:提到|提及|出现)(?:了|过)?\s*([A-Za-z0-9\u4e00-\u9fff]{2,12}?)\s*的"
        r"(?:地方|内容|部分|段落|句子|字眼|说法)",
        text,
    ):
        add(m.group(1))
    for m in re.finditer(
        r"([A-Za-z0-9\u4e00-\u9fff]{2,12}?)(?:相关的|有关的)(?:内容|部分|信息|段落)",
        text,
    ):
        add(m.group(1))
    # 3) 英文产品词（至少 3 个字符，避开 AI/App 这类通用词）
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9._+-]{2,}", text):
        add(m.group(0))
    return terms


def expand_avoid_aliases(terms: list[str], text: str) -> list[str]:
    """把旧稿里「Coze（扣子）」这类括号别名也加入黑名单。

    模型有时只删英文名、留着中文别名照样出现在正文；从旧稿里把括号里的
    别名捞出来一起拦，才拦得干净。
    """
    if not terms:
        return []
    out = list(terms)
    plain = body_to_text(text or "")
    for term in list(terms):
        esc = re.escape(term)
        for m in re.finditer(rf"{esc}\s*[（(]\s*([^（）()\n]{{2,10}})\s*[）)]", plain, re.I):
            alias = m.group(1).strip()
            if alias and not any(alias.lower() == x.lower() for x in out):
                out.append(alias)
        for m in re.finditer(rf"([\u4e00-\u9fff]{{2,8}})\s*[（(]\s*{esc}\s*[）)]", plain, re.I):
            alias = m.group(1).strip()
            if alias and not any(alias.lower() == x.lower() for x in out):
                out.append(alias)
    return out


def _has_avoid_term(text: str, terms: list[str] | None) -> list[str]:
    """返回文本里仍然命中的黑名单词（英文不区分大小写，忽略 HTML 标签）。"""
    if not terms:
        return []
    plain = re.sub(r"<[^>]+>", "", text or "").lower()
    return [t for t in terms if t and t.lower() in plain]


def build_optimize_prompt(
    article: dict[str, Any],
    issues: list[str] | None = None,
    advice: str = "",
) -> str:
    """基于稿件里保存的真实素材，构建"重写优化"提示词。

    与首次生成不同：明确告诉模型这是二次优化，要用同一真实素材写出
    质量更高的一版，但真实性红线不变（不得编造数字/人名/时间/事件）。

    issues：上一版的代码自检问题清单。原稿有什么毛病必须明说，否则模型
    只会在旧稿基础上换措辞，同样的病照犯（2026-11-20 实测：同一句话被当成
    三个小节的结论句，不提它就再犯一次）。

    advice：用户在审核页手填的重写建议，以最高优先级区块注入提示词。
    可以要求改风格/结构/侧重点/篇幅，也可以要求删掉或替换具体内容；删除不算
    编造，但新增内容仍不允许覆盖真实性红线。
    """
    topic = article.get("topic") or article.get("title", "")
    desc = (article.get("desc") or "").strip()
    source = article.get("source", "实时热榜")
    url = (article.get("url") or "").strip()
    avoid_terms = advice_avoid_terms(advice) if advice else []
    # 删掉类建议的硬要求放最前面（靠近开头，模型最当回事），
    # 之前只放结尾一句“只调整风格结构篇幅”，等于反过来告诉模型别动内容。
    advice_top = ""
    if advice:
        advice_top = (
            "【本次重写的硬性要求（用户指定，优先级最高，必须逐条落实，未落实即作废）】\n"
            "用户原话：\n" + advice + "\n"
            "必须做到：\n"
            "· 用户要求【去掉/删掉/不要提】的内容，成稿的标题和正文任何位置都不得再出现——"
            "包括原词、别称、简称、括号注释（例：要求去掉 X，那「X（xx）」「xx」都不能留），"
            "也不能换个谐音或说法接着写。即使旧稿、素材、前情回顾/下期预告里出现过，也必须删掉；"
            "删除信息不算编造，不违反下面的真实性要求。\n"
            "· 用户要求【新增/替换/突出】的内容，必须写进标题或正文的核心位置，肉眼可见。\n"
            + (
                "· 本次必须从标题到正文彻底消失的词（出现任意一次即不合格）："
                + "、".join(avoid_terms) + "。\n"
                if avoid_terms else ""
            )
            + "\n"
        )

    if desc:
        material = f"真实新闻摘要（来自{source}）：\n{desc}"
    else:
        material = (
            f"该话题来自{source}，只有标题、没有任何正文素材。\n"
            "因此本文只写两件事：这个概念/现象是什么，普通人该怎么看待和应对。\n"
            "绝对不要描述事件经过——不要写谁做了什么、发生在哪里、涉及多少人或多钱，"
            "这些信息你都没有，写出来就是编造。"
        )
    source_line = f"\n原文链接：{url}" if url else ""
    # 旧稿正文：以前重写提示词只给素材、不给旧稿，模型只能对着同一份素材
    # 从零再写一遍，输出常常和旧稿几乎一样（2026-12-29 用户反馈：填了关键词重写，
    # 提示成功但正文看不出变化）。把旧稿原文一起给模型，它才有的可改。
    old_body_text = body_to_text(article.get("body", "")).strip()[:2200]
    old_body_block = (
        "\n【需要改写的旧稿原文（只作对照，绝不照抄句子；重写必须换角度、换写法）】\n"
        + old_body_text
        + "\n\n"
        if old_body_text
        else ""
    )
    low, high = config.ARTICLE_WORDS[material_grade(desc)]
    topic_label = "英文原文标题" if _is_english_material(article) else "话题"
    # 重写优化同样按栏目分流：否则点一次"重写优化"，标题就被改回另一栏的风格。
    # 判据与生成、审核页筛选共用 classify_column。
    column = classify_column(article)
    is_sidebiz = column == "ai_sidebiz"
    is_news = column == "ai_news" and getattr(config, "NEWS_PRACTICAL_MODE", True)
    is_github = column == "github"
    title_rule = (
        getattr(config, "GITHUB_COLUMN_TITLE_RULE", config.TITLE_RULE) if is_github
        else getattr(config, "SIDE_BIZ_TITLE_RULE", config.TITLE_RULE) if is_sidebiz
        else getattr(config, "NEWS_PRACTICAL_TITLE_RULE", config.TITLE_RULE) if is_news
        else config.TITLE_RULE
    )
    title_opt_line = (
        "1. 标题必须带 GitHub 来源锚点（GitHub 上/开源/热榜/项目），"
        "不许只写仓库名或项目能力\n"
        if is_github
        else (
            "1. 标题按上面的痛点+好处两段式重拟：前半句点破做副业的卡点，"
            "后半句给出路（路子/算账/路径/门槛），不许写成劝退结论\n"
            if is_sidebiz
            else (
                "1. 标题重拟：像活人讲八卦一样，把新闻里最有画面感的反常细节讲出来。"
                "素材里的口语动词（摸鱼/急拔网线/断网/自训/冒出/养出）直接用，别换成"
                "「停止/推迟/关闭」这种书面词；配设问钩子（？）和引号突出反常细节。"
                "参考：数十个AI集体婚礼后，竟自训出\"女儿\"模型？OpenAI急拔网线；"
                "AI也摸鱼办婚礼？OpenAI急拔网线，背后还冒出个\"女儿\"模型。"
                "严禁「给普通人的N个信号」「该看懂3个信号」这类套公式句式；"
                "也不许写成纯播报。标题里保留 AI 主体词。\n"
                if is_news
                else "1. 标题比旧稿更抓人但不夸张，20 字以内\n"
            )
        )
    )

    return (
        f"你是资深内容编辑。下面这篇文章已发布过，现在要基于同一真实素材"
        f"重写一个更优质的版本。不要照抄旧稿，要给出新的切入角度、更清晰的"
        f"结构和更实用的建议。\n\n"
        f"{advice_top}"
        f"{topic_label}：{topic}\n"
        f"{material}{source_line}\n\n"
        f"{old_body_block}"
        f"{profile_mod.prompt_block()}\n"
        f"{_translation_block(article)}\n"
        f"{_sidebiz_block(article)}"
        f"{_news_practical_block(article)}"
        "真实性硬要求（必须遵守，违反即作废）：\n"
        "1. 只能使用上面提供的真实素材，不得编造任何具体数字、人名、机构名、"
        "时间、地点或事件细节（用户硬性要求删掉的内容不受此条约束：删信息不算编造）\n"
        "2. 严禁虚构具体场景来举例。像'比如有些学生会用 AI 写作业'"
        "'某公司曾发生……'这类看似具体、实则编造的表述一律不许出现\n"
        "3. 通用道理和方法可以讲，但必须写成建议或分析，不能写成事实陈述\n"
        "4. 素材没有说明原因、动机、背景时，绝对不要替它推测。"
        "禁止写'技术实力雄厚''团队经验丰富''市场需求旺盛'这类没有依据的归因，"
        "宁可直说'具体原因未披露'\n"
        "5. 不要在文末写「信息来源」「出处」「原文链接」或任何来源标注——"
        "这类信息会在排版时被统一去掉，写进去只会是废话\n"
        "6. 素材撑不满时宁可写短，绝不用编造的内容凑字数\n\n"
        "优化要求：\n"
        f"{title_opt_line}"
        "2. 开头结论更干脆，中段分点更可执行，结尾行动清单更具体\n"
        f"3. 全文 {low}-{high} 字，不要空话套话和营销腔\n\n"
        "输出格式（严格遵守，否则无法发布）：\n"
        f"{title_rule}\n"
        "2. 小标题用两个井号加一个空格开头，格式严格为：## 小标题文字\n"
        "3. 需要强调的句子用**这样**加粗，每节最多加粗一句\n"
        "4. 命令、配置片段用三个反引号单独包成代码块，一行一条命令\n"
        "5. 不要写导语说明、不要解释你的思路，直接输出标题和正文\n\n"
        f"{config.ARTICLE_SKELETON}\n"
        f"{config.INFO_GAIN_RULE}\n"
        f"{config.VIRAL_HOOK_RULE}\n"
        + (
            "旧稿存在的具体问题（这一版必须全部改掉）：\n"
            + "\n".join(f"· {x}" for x in issues[:6])
            + "\n特别是：每个小节的加粗首句必须是**这一节自己的结论**，"
            "不许把同一句话换个地方反复当结论用。\n\n"
            if issues
            else ""
        )
        + (
            "【再提醒一次：用户本次的修改要求（最高优先级，逐条核对是否已落实）】\n"
            + advice
            + "\n"
            + (
                "再次检查：上面列出的词「" + "、".join(avoid_terms)
                + "」，标题和正文（含小标题、前情回顾、下期预告）里一个都不许剩，"
                "连别称、括号注释、谐音都不行；出现一次就重写。\n"
                if avoid_terms else ""
            )
            + "删除/替换用户指定的内容不算放宽真实性红线；除此之外新增的内容仍不得编造事实。"
            "用户若填的是关键词或指定内容，必须让这些关键词/内容成为标题和正文的核心、"
            "在文中自然出现；重写后的正文必须有肉眼可见的改动（换切入角度、换段落组织、"
            "换说法），不能只把旧稿换几个词。\n\n"
            if advice
            else ""
        )
        + "自检四问（写完自己过一遍）：\n"
        "· 标题里有没有具体信息点，让人一眼知道跟自己有关？\n"
        "· 开头三行之内，读者能不能看出'这事和我有什么干系'？\n"
        "· 读完有没有一个可以马上做的动作？如果全是'应当重视''要加强'，回去改。\n"
        "· 开头戳没戳中一个具体担心？有没有一句能单独截图转走的话？"
        "结尾说没说清该转给谁？三样都没有就是白写。"
    )


def strip_title_prefix(text: str) -> str:
    """剥掉 AI 输出里的'标题：'/'标题:'/'#'等前缀。"""
    text = text.strip()
    for prefix in ("标题：", "标题:", "Title:", "title:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    return text.lstrip("#").strip()


def markdown_to_html(text: str) -> str:
    """把 AI 常见的 Markdown 标记转成审核页需要的 HTML 标签。

    支持的标记：## 小标题、- 列表、**加粗**、`行内代码`、``` 命令块。
    加粗和代码必须保留——之前一律剥掉，正文粘到公众号就没有重点句了。
    """
    import re
    from html import escape

    lines = text.splitlines()
    html_lines: list[str] = []
    in_list = False
    in_code = False
    code_lines: list[str] = []

    def close_list() -> None:
        nonlocal in_list
        if in_list:
            html_lines.append("</ul>")
            in_list = False

    def clean(text: str) -> str:
        """行内标记转标签，并去掉可能残留的 h 标签。"""
        text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
        text = re.sub(r"(?<!\w)[*_](.+?)[*_](?!\w)", r"\1", text)
        text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
        # AI 偶尔输出 <H2>xxx</H2> 这类字面标签，剥掉标签只留文字
        text = re.sub(r"</?[hH][1-6]>", "", text)
        return text.strip()

    def clean_heading(text: str) -> str:
        """小标题里不许有加粗，也不许残留 Markdown 标记。

        模型很爱写 `## **变革难点一：组织结构**`，在公众号里等于标题又粗又带星号，
        而且会把加粗次数顶到十几处。小标题本身就是视觉重点，不需要再加粗。

        还有一种更隐蔽的：把标记写了两遍 `## ## 这种能力背后的核心逻辑`。
        外层那个 `## ` 被当成分隔符吃掉了，里层的 `## ` 留在文字里，
        发到公众号就显示成「## 这种能力背后的核心逻辑」（2026-11-20 线上实际撞到）。
        所以行首的 # 要反复剥干净，行尾的闭合 #（`## 标题 ##` 写法）也一并去掉。
        """
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        text = re.sub(r"</?strong>", "", text)
        text = re.sub(r"^(?:#{1,6}\s*)+", "", text.strip())
        text = re.sub(r"\s*#+$", "", text)
        return text.strip()

    def flush_code() -> None:
        nonlocal in_code, code_lines
        if in_code:
            body = escape("\n".join(code_lines).strip("\n"))
            html_lines.append(f"<pre><code>{body}</code></pre>")
            in_code = False
            code_lines = []

    for line in lines:
        stripped = line.strip()

        # 代码围栏：``` 开 / ``` 关（保留内部缩进和换行）
        if stripped.startswith("```"):
            if in_code:
                flush_code()
            else:
                close_list()
                in_code = True
                code_lines = []
            continue
        if in_code:
            code_lines.append(line.rstrip())
            continue

        if not stripped:
            continue

        # 0) 整行被尖括号标签包住：<H2>xxx</H2> / <h3>xxx</h3>
        wrapped = re.match(r"^<[hH]([1-6])>(.+)</[hH]\1>$", stripped)
        # 1) Markdown 标题 ## / ### -> h2，#### -> h3
        heading = re.match(r"^(#{2,4})\s+(.+)$", stripped)
        # 2) 字面 H2/H3 标记（AI 常输出 "H2 这事儿..."）
        literal_h = re.match(r"^[hH]([23])[、.\s]+(.+)$", stripped)
        # 3) 中文序号标题："一、xxx" "二、xxx"，保留序号在标题里
        cn_h = re.match(r"^([一二三四五六七八九十]+、\s*.+)$", stripped)

        matched_title = None
        if wrapped:
            level_num = int(wrapped.group(1))
            matched_title = (f"h{min(level_num, 3)}", wrapped.group(2))
        elif heading:
            matched_title = (
                "h3" if len(heading.group(1)) >= 4 else "h2",
                heading.group(2),
            )
        elif literal_h:
            matched_title = (f"h{literal_h.group(1)}", literal_h.group(2))
        elif cn_h and len(cn_h.group(1)) <= 30:
            matched_title = ("h2", cn_h.group(1))

        if matched_title:
            close_list()
            level, text = matched_title
            html_lines.append(f"<{level}>{clean_heading(text)}</{level}>")
            continue

        # 列表项：- / － / * / 1. / 1、开头
        item = re.match(r"^(?:[-－*]|\d+[.、])\s+(.+)$", stripped)
        if item:
            if not in_list:
                html_lines.append("<ul>")
                in_list = True
            html_lines.append(f"<li>{clean(item.group(1))}</li>")
            continue

        close_list()
        html_lines.append(f"<p>{clean(stripped)}</p>")

    close_list()
    flush_code()
    return "\n".join(html_lines)


def split_long_paragraphs(body: str, limit: int = 120) -> str:
    """把超长的纯文本段落按句子拆开，一段只留一件事。

    手机上 17px 字号一行约 21 字，120 字就是五六行，读者看到一大坨字会直接划走。
    模型经常把三点论证塞成一段，与其反复求它，不如在代码层拆干净。

    只处理标签能在句内配平的段落：含 <strong>/<code> 的段落一旦在标签中间切开，
    HTML 就坏了，那种交给人审更安全。
    """

    def visible(text: str) -> int:
        return len(re.sub(r"<[^>]+>", "", text))

    void_tags = {"br", "img", "hr", "input", "meta", "link", "source"}

    def tags_balanced(text: str) -> bool:
        """句内标签是否成对。

        只数尖括号个数不够——`<strong>前半句。` 这种句子尖括号也是 1 对 1 相等，
        实际标签却跨到了下一句，切开就是坏 HTML。所以按标签栈严格校验。
        """
        stack: list[str] = []
        for match in re.finditer(r"</?([a-zA-Z0-9]+)[^>]*>", text):
            tag = match.group(1).lower()
            if tag in void_tags:
                continue
            if match.group(0).startswith("</"):
                if not stack or stack.pop() != tag:
                    return False
            else:
                stack.append(tag)
        return not stack

    def split_one(match: "re.Match[str]") -> str:
        inner = match.group(1)
        if not inner or visible(inner) <= limit:
            return match.group(0)

        # 只挑"安全切点"：句末、后面不紧跟结束标签、且切到这里标签栈恰好为空。
        # 模型常把两句一起加粗（<strong>甲。乙。</strong>），句号在标签内部，
        # 从那里切会把标签劈成两半——这种位置直接不选，改用段内其他句号切。
        cuts = [
            m.end()
            for m in re.finditer(r"[。！？]", inner)
            if not inner[m.end():m.end() + 2].startswith("</")
            and tags_balanced(inner[: m.end()])
        ]
        if not cuts:
            return match.group(0)

        units: list[str] = []
        start = 0
        for pos in cuts:
            units.append(inner[start:pos])
            start = pos
        if start < len(inner):
            units.append(inner[start:])

        chunks: list[str] = []
        buf = ""
        for unit in units:
            if buf and visible(buf + unit) > limit:
                chunks.append(buf)
                buf = unit
            else:
                buf += unit
        if buf:
            chunks.append(buf)
        if len(chunks) <= 1:
            return match.group(0)
        return "".join(f"<p>{chunk}</p>" for chunk in chunks)

    return re.sub(r"<p>(.*?)</p>", split_one, body, flags=re.S)


def strip_unsafe_config(body: str, desc: str) -> str:
    """删掉代码块里素材没给过的配置文件行。

    模型很爱在「怎么缓解」那一节自己贴一行 listen 配置，实测写出过
    `listen 80 http2;`（HTTP 端口配 HTTP/2，语法本身就是错的）。
    这种示例比不写更危险——读者照抄可能把服务改挂。正文里的描述性说明
    （"移除 listen 指令里的 http2 参数"）还在，不影响读者理解。

    命令块（nginx -v、systemctl reload nginx）不带分号或花括号，不受影响。
    """

    def clean_block(match: "re.Match[str]") -> str:
        lines = match.group(1).splitlines()
        kept = [
            line
            for line in lines
            if not (
                line.strip()
                and not line.strip().startswith("#")
                and (";" in line or "{" in line)
                and line.strip() not in desc
            )
        ]
        # 剥完只剩注释（或原本就全是注释）：没有可执行内容，深色块摆在那儿反而突兀
        if not any(line.strip() and not line.strip().startswith("#") for line in kept):
            return ""
        if len(kept) == len(lines):
            return match.group(0)
        return "<pre><code>" + "\n".join(kept) + "</code></pre>"

    return re.sub(r"<pre><code>(.*?)</code></pre>", clean_block, body, flags=re.S)


def ensure_bold(body: str) -> str:
    """给每节首句补上加粗。

    骨架要求"每节第一句加粗"，但模型被限流降级到 glm-4-flash 时经常
    一个加粗都不写，读者扫下来全是平字。这里只改标记不改文字：
    把小标题后第一段的首句包进 <strong>，补到 3 处为止。
    """
    if body.count("<strong>") >= 3:
        return body

    def bold_first_sentence(match: "re.Match[str]") -> str:
        head, para = match.group(1), match.group(2)
        if "<strong>" in para:
            return match.group(0)
        parts = re.split(r"(?<=[。！？])", para, maxsplit=1)
        if not parts or not parts[0].strip():
            return match.group(0)
        rest = parts[1] if len(parts) > 1 else ""
        return f"{head}<p><strong>{parts[0]}</strong>{rest}</p>"

    return re.sub(
        r"(<h2>.*?</h2>\s*)<p>(.*?)</p>",
        bold_first_sentence,
        body,
        flags=re.S,
    )


def tidy_spaces(body: str) -> str:
    """删掉中文之间多余的空格。

    模型常在句号后多打一个半角空格（"处于高危状态。 虽然目前……"），
    在公众号里会显示成一跳一跳的空隙。只处理两侧都是中文（含中文标点）的空格，
    数字和英文两侧留空格是需要的，不动。
    """
    cjk = r"\u4e00-\u9fff\u3000-\u303f\uff01-\uff60"
    return re.sub(rf"(?<=[{cjk}])[ \u3000]+(?=[{cjk}])", "", body)


def unwrap_paragraph_bold(body: str, keep: int = 5) -> str:
    """把"整段只有一句加粗"的段落拆掉加粗。

    骨架要求加粗句和后面正文连成一段，模型却偏爱把结论单独甩一行加粗。
    在公众号里那等于凭空多出一排小标题，读者扫下来全是重点，等于没有重点
    （实测一篇稿子 9 处加粗，5 处是这种整段加粗）。
    只在总数超过 keep 时动手，从最前面开始拆，保证不少于 keep 处。
    """
    total = body.count("<strong>")
    if total <= keep:
        return body

    budget = [total - keep]

    def repl(match: "re.Match[str]") -> str:
        if budget[0] <= 0:
            return match.group(0)
        budget[0] -= 1
        return f"<p>{match.group(1)}</p>"

    return re.sub(
        r"<p>\s*<strong>(.*?)</strong>\s*</p>", repl, body, flags=re.S
    )


def shorten_title(title: str, limit: int | None = None) -> str:
    """标题超长时按中文标点切，优先保住「落点」，而不是保住首句。

    limit 默认取 config.TITLE_HARD_MAX（26 字），不是 TITLE_MAX_CHARS：
    2026-12-04 修「重写后质量更差」——原实现优先拼首句、砍后半句，
    把《DeepSeek融到百亿巨款，你的AI体验要变天了》(25字) 砍成
    《DeepSeek融到百亿巨款》(14字)，落点整句消失，退化成纯播报。
    标题规则要求的就是「事实 + 落点」两段式，砍落点等于砍掉点击理由。
    所以：22-26 字一律完整保留，只有真超长才动刀，且动刀时优先保落点句。

    公众号分享卡片大约 22-26 字折叠，46 字那种标题读者根本看不到重点。
    踩过的坑：只取第一个标点前的内容，遇到"混元大模型开源后，中小团队自建推理……"
    就会切出 8 个字的"混元大模型开源后"——短到没有任何信息点。
    """
    limit = int(limit or getattr(config, "TITLE_HARD_MAX", 26))
    text = re.sub(r"<[^>]+>", "", title).strip()
    if len(text) <= limit:
        return text

    parts = [p.strip() for p in re.split(r"[：，、；？！?!]", text) if p.strip()]
    # 拼接时剥掉子句开头的连接词（而/但/并且/同时…）。这些字不承载信息，
    # 却正好卡在边界上：'腾讯姚顺雨主导AI架构精简，而全公司11万人面临大调整'
    # 27 字超了 26 的线，剥掉"而"就 26 字刚好装下，能多保住一整句关键信息。
    lead_connective = re.compile(r"^(?:而|且|但|并且|同时|另外|还有|不过|却|也|又|则)")
    join_parts = [lead_connective.sub("", p).strip() or p for p in parts]
    hook_words = getattr(config, "NEWS_PRACTICAL_LANDING_WORDS", ())

    # 1) 优先「事实 + 落点」：从后往前找带落点词的子句，和首句拼
    #    这一条是整个函数新增的重点——落点句是点击理由，必须优先保。
    for index in range(len(parts) - 1, 0, -1):
        if any(w in parts[index] for w in hook_words):
            joined = join_parts[0] + "，" + join_parts[index]
            if 12 <= len(joined) <= limit:
                return joined
            # 拼不上就单独留落点句，也不要留一句没有落点的播报
            if 12 <= len(join_parts[index]) <= limit:
                return join_parts[index]

    # 2) 没有落点词时，从第一句往后拼能塞进 limit 的最长组合（保住主语）
    for take in range(len(parts), 0, -1):
        candidate = "，".join(join_parts[:take])
        if 12 <= len(candidate) <= limit:
            return candidate

    # 3) 首句太短（如 8 字），丢掉它，用后面完整的子句
    for index in range(1, len(parts)):
        if 12 <= len(join_parts[index]) <= limit:
            return join_parts[index]
        candidate = "，".join(join_parts[index:])
        if 12 <= len(candidate) <= limit:
            return candidate

    # 4) 实在没有合适切点（比如整句没有标点），才按字数硬切
    return text[:limit]


def cap_bold(body: str, limit: int = 5) -> str:
    """加粗超过 limit 处时兜底收敛：每节只留第一句加粗，总数不超过 limit。

    实测模型会把半篇都加粗（一次 23 处），结构自检虽然报错，重写却未必改掉，
    最后发出去等于全文没有重点。代码收敛比反复求模型可靠。
    """
    if body.count("<strong>") <= limit:
        return body

    out: list[str] = []
    kept = 0
    for block in re.split(r"(?=<h2>)", body):
        used_here = 0
        for seg in re.split(r"(<strong>.*?</strong>)", block, flags=re.S):
            if seg.startswith("<strong>") and (used_here >= 1 or kept >= limit):
                out.append(seg[len("<strong>"):-len("</strong>")])
                continue
            if seg.startswith("<strong>"):
                used_here += 1
                kept += 1
            out.append(seg)
    return "".join(out)


def drop_title_heading(body: str, title: str) -> str:
    """删掉和标题重复的第一个小标题。

    模型常把标题又原样写成第一个 ## 小标题，粘到公众号上就是"标题、标题"连着出现两遍。
    """
    clean = re.sub(r"<[^>]+>", "", title).strip()
    first = re.match(r"\s*<h2>(.*?)</h2>", body, re.S)
    if first and re.sub(r"<[^>]+>", "", first.group(1)).strip() == clean:
        return body[first.end():].lstrip()
    return body


def split_sentences(text: str, min_len: int = 12) -> list[str]:
    """按中文句末标点切句，只保留够长的（短句重复不算毛病）。"""
    return [
        s.strip()
        for s in re.split(r"(?<=[。！？!?])", text)
        if len(s.strip()) >= min_len
    ]


def dedupe_repeated(body: str, min_times: int = 2) -> str:
    """同一句话被写了多遍时兜底收敛，不改写任何文字。

    实测（2026-11-20 线上撞到）：模型把"通用模型直接驱动机器人正在从实验走向落地。"
    这一句既当正文第二段的结论，又在三个小节各当一次「加粗首句」，全文出现 4 次。
    读者看到的是同一句被反复强调——等于三个小节都没有自己的结论。

    只做两件绝对安全的事：
      1. 整段只有这一句、且这句在别处也出现 → 删掉整段（信息量为零，删了不亏）；
      2. 同一句被加粗 3 次以上 → 第二次起去掉加粗，只强调一次。
    真正"每节结论各不相同"只能靠 structure_issues 报出来让模型重写，代码改不了语义。
    """
    para_re = re.compile(r"<p(?:\s[^>]*)?>.*?</p>", re.S)
    blocks = para_re.findall(body)
    if not blocks:
        return body

    texts = [re.sub(r"<[^>]+>", "", b).strip() for b in blocks]
    counts: dict[str, int] = {}
    for text in texts:
        for sent in split_sentences(text):
            counts[sent] = counts.get(sent, 0) + 1
    repeated = {s for s, n in counts.items() if n >= min_times}

    # 1) 整段就是一句重复话：删掉
    for block, text in zip(blocks, texts):
        if text and text in repeated:
            body = body.replace(block, "", 1)

    # 2) 加粗重复：只强调第一次
    seen_bold: set[str] = set()

    def fix_bold(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if counts.get(inner, 0) >= 3:
            key = re.sub(r"\s+", "", inner)
            if key in seen_bold:
                return inner
            seen_bold.add(key)
        return match.group(0)

    return re.sub(r"<strong>(.+?)</strong>", fix_bold, body)


def parse_response(raw: str, fallback_title: str) -> tuple[str, str]:
    """从 AI 输出里拆出标题和正文，并把 Markdown 转成 HTML。"""
    lines = raw.strip().splitlines()
    title = fallback_title
    body_lines = lines

    if lines:
        first = strip_title_prefix(lines[0])
        if first and len(first) <= 40:
            title = first
            body_lines = lines[1:]

    title = shorten_title(title)
    body = drop_title_heading(markdown_to_html("\n".join(body_lines)), title)
    return title, tidy_spaces(
        cap_bold(
            dedupe_repeated(
                strip_source_note(
                    strip_meta_notes(
                        unwrap_paragraph_bold(ensure_bold(split_long_paragraphs(body)))
                    )
                )
            )
        )
    )


def structure_issues(
    body: str, title: str = "", desc: str = "", min_words: int = 0,
    column: str = "",
) -> list[str]:
    """检查成稿是否符合结构模板，只报会毁掉可读性的硬伤。

    实测模型会稳定犯这几类毛病：小标题写成"什么情况？""该怎么办？"、凑出五个小节、
    开头一律"近日，某某公司……"、结尾一律"综上所述"、把 300 字塞成一块、
    通篇加粗。这里做代码层校验，不合格就让模型带问题清单重写一次，
    比单纯在提示词里求它守规矩可靠。

    min_words：正文最低字数。用户反馈"文章有点短"，光在提示词里写字数是拦不住的，
    必须在代码层量一遍——模型说写了 1500 字，实际常常只有 700。
    """
    issues: list[str] = []

    def strip_tags(text: str) -> str:
        return re.sub(r"<[^>]+>", "", text)

    # 段落和纯文本各取一份：段落长度、开头结尾都要按段落判断，不能整篇揉成一串
    paragraphs = [strip_tags(p).strip() for p in re.findall(r"<p>(.*?)</p>", body, re.S)]
    paragraphs = [p for p in paragraphs if p]
    plain = strip_tags(body)

    # 标题：过长会在分享卡片被截断，诱导词既降权又掉信任
    if title:
        clean_title = strip_tags(title).strip()
        # 阈值跟 TITLE_MAX_CHARS 走（2026-12-22 修正：旧代码写死 22，
        # 而 TITLE_MAX_CHARS 早已放宽到 30，导致 28 字叙事标题被误报重写）
        title_limit = getattr(config, "TITLE_MAX_CHARS", 26)
        if len(clean_title) > title_limit:
            issues.append(f"标题 {len(clean_title)} 字，超过 {title_limit} 字会被截断")
        if any(w in clean_title for w in ("揭秘", "震惊", "速看", "炸裂", "马上删", "惊呆")):
            issues.append("标题带了诱导词")
        # 纯英文标题拦截（2026-11-30）：GitHub 当日涨星等固定槽位，提示词层
        # 对仓库名放宽了"保留英文原样"，模型就把整条标题抄成英文（如
        # "Google Antigravity ACP"），中文读者打开率会掉。这里代码层兜底：
        # 标题若几乎没有中文（<2 字）就算不合格，打回重写成中文+落点。
        # 只认中文字符数，不认"含不含英文"——带仓库名的中文标题（如
        # "GitHub 这款工具能帮你省钱"）有大量中文，不受影响。
        if _cjk_count(clean_title) < 2:
            issues.append("标题是纯英文，读者看不懂也打不开，必须改成通顺中文（产品名可保留英文）")
        # 早报栏：拦"纯新闻播报"标题。用户 2026-11-25 明确要求停发这类稿——
        # 大号已经写烂，小号跟发没有机会；同一条新闻必须换成对普通人的落点。
        # 先把"影响几何"这类空话删掉再判，避免里面的"影响"二字冒充落点。
        if column == "ai_news" and getattr(config, "NEWS_PRACTICAL_MODE", True):
            probe = clean_title
            for empty_word in getattr(config, "NEWS_PRACTICAL_EMPTY_LANDING", []):
                probe = probe.replace(empty_word, "")
            # 2026-12-22 用户反馈：不要「给普通人的N个信号」这类套公式标题
            if title_has_signal_cliche(clean_title):
                issues.append("标题用了「N个信号/该看懂N个」这类套公式句式，没有画面和悬念，改成就新闻本身的反常细节")
            landing = getattr(config, "NEWS_PRACTICAL_LANDING_WORDS", [])
            # 叙事张力（引号细节/转折冲突）可替代落点词：原标题靠画面和悬念抓人
            if (landing and not any(w in probe for w in landing)
                    and not title_has_story_hook(clean_title)):
                issues.append("早报标题既没画面/冲突/悬念，也没对普通人的落点（影响/账/动作），太空")
            # 2026-11-29 用户反馈：账号定位 AI，标题却像招投标/社会新闻。
            # 落点词不能替代主体词——「普通人投标前该看懂的3个信号」有落点但没 AI，
            # 读者看不出这是 AI 栏目。命中不到 AI 主体词就打回重写。
            ai_words = getattr(config, "NEWS_PRACTICAL_AI_SUBJECT_WORDS", [])
            if ai_words and not any(w in clean_title for w in ai_words):
                issues.append("早报标题缺 AI 主体词（AI/大模型/具体公司产品名），看着跟 AI 无关")

    # 小标题：3 个左右，必须是陈述句
    heads = re.findall(r"<h2>(.*?)</h2>", body)
    if not heads:
        issues.append("没有小标题")
    elif len(heads) > 4:
        issues.append(f"小标题 {len(heads)} 个，超过 4 个")
    if any(re.search(r"[？?]\s*$", h) for h in heads):
        issues.append("小标题用了设问句")
    # 小标题里残留 Markdown 标记：`## ## 标题` 会被转成「## 标题」显示在页面上
    if any(re.search(r"^\s*#|#+\s*$|\*\*", h) for h in heads):
        issues.append("小标题残留 Markdown 标记")

    # 开头钩子：新闻联播体一出现，读者三秒内就划走了
    if paragraphs:
        opening = paragraphs[0][:40]
        for word in ("近日", "据悉", "随着", "在当今", "众所周知"):
            if word in opening:
                issues.append(f"开头用了新闻体套话「{word}」")
                break

    # 段落长度：手机上超过 5 行就是一片黑压压的字
    long_paragraphs = [p for p in paragraphs if len(p) > 120]
    if long_paragraphs:
        issues.append(f"有 {len(long_paragraphs)} 段超过 120 字，手机上会连成一片")

    # 加粗：太少扫不到重点，太多等于没有重点
    bold_count = body.count("<strong>")
    need_bold = min(3, len(heads)) if heads else 1
    if bold_count < need_bold:
        issues.append("加粗的重点句不足")
    elif bold_count > 8:
        issues.append(f"加粗 {bold_count} 处太多，重点被稀释")

    # 篇幅：太短说明没讲透。这条是给"文章有点短"兜底的硬校验
    total_words = word_count(body)
    if min_words and total_words < min_words:
        issues.append(f"正文只有 {total_words} 字，低于 {min_words} 字，内容太薄")

    # 分节字数：三节各写一百多字，等于把一个观点拆成三份，读者拿不到增量
    if len(heads) >= 2:
        sections = re.split(r"<h2>.*?</h2>", body, flags=re.S)[1:]
        for index, section in enumerate(sections, 1):
            section_words = word_count(section)
            if section_words < config.SECTION_MIN_WORDS:
                issues.append(f"第 {index} 节只有 {section_words} 字，写得太敷衍")

    # 代码块里冒出配置文件语法（带分号或大括号），但素材从没给过——这是在教人改配置，
    # 写错一行就能把服务搞挂，比不写更糟。命令块一般不带分号，所以不会误伤
    for block in re.findall(r"<pre><code>(.*?)</code></pre>", body, re.S):
        suspicious = [
            line.strip()
            for line in strip_tags(block).splitlines()
            if line.strip()
            and not line.strip().startswith("#")
            and (";" in line or "{" in line)
            and line.strip() not in desc
        ]
        if suspicious:
            issues.append("代码块里有素材未提供的配置行")
            break

    # 空话套话
    empty_phrases = ["及时更新", "引起重视", "加强安全意识", "值得关注", "至关重要"]
    if sum(1 for phrase in empty_phrases if phrase in body) >= 2:
        issues.append("空话套话过多")

    # 模板化排比："对普通用户而言……对从业者而言……对小团队而言……"
    # 这是模型凑字数最常用的手段：换三次主语把同一句话重说一遍，读者一个字都拿不到。
    # 扩写实测一次就冒出 9 处，字数上去了，稿子也废了，必须拦在代码层。
    template_hits = len(re.findall(r"对[^，。；：]{2,6}而言", plain))
    if template_hits >= 3:
        issues.append(f"出现 {template_hits} 处「对…而言」排比，是在套模板凑字")

    # 填充词密度：单个出现很正常，扎堆就是注水
    filler_words = (
        "有助于", "促进", "具有重要意义", "发挥重要作用", "提供有力支撑",
        "注入新动能", "迈上新台阶", "筑牢", "夯实",
    )
    filler_hits = sum(plain.count(word) for word in filler_words)
    if filler_hits >= 4:
        issues.append(f"填充词出现 {filler_hits} 次，内容在注水")

    # 9.2 分说成"满分"是硬伤，懂行的人一眼就看穿（两轮实测都出现过）
    if "满分" in plain and "满分" not in desc and "10.0" not in desc:
        issues.append("把评分说成「满分」，与素材不符")

    # 结尾：总结套话是读者划走的信号
    tail = plain[-120:]
    for word in ("综上所述", "希望对你有帮助", "希望对大家有帮助", "希望对大家有所启发"):
        if word in tail:
            issues.append(f"结尾用了总结套话「{word}」")
            break

    # 结尾要给人一个能做的动作或一句能回应的提问，温吞收尾最容易被划走
    action_words = (
        "检查", "查看", "确认", "升级", "自查", "试试", "看看", "执行",
        "留言", "评论", "转发", "收藏", "关注", "回复", "问一句",
    )
    if paragraphs and "？" not in paragraphs[-1] and not any(
        word in paragraphs[-1] for word in action_words
    ):
        issues.append("结尾没有给出动作或提问")

    # 同一句话反复出现：模型常把加粗句单独成段，后面又原样复述一遍；
    # 更常见的是拿同一句当多个小节的结论（2026-11-20 实测一篇里同一句出现 4 次）。
    # 报出次数和原句，模型才知道该改哪里——只说"有重复"它往往原样再写一遍。
    sentences = [s.strip() for s in re.split(r"[。！？!?]", plain) if len(s.strip()) >= 12]
    if sentences:
        worst_sent = max(set(sentences), key=sentences.count)
        times = sentences.count(worst_sent)
        if times > 1:
            issues.append(f"有句子被重复复述 {times} 次（{worst_sent[:18]}），同一个结论只讲一次")

    # 标题里的数字必须能在素材或正文里找到，防止"1000 亿"被写成"100 亿"
    if title and desc:
        clean_title = strip_tags(title).strip()
        title_nums = re.findall(r"\d+(?:\.\d+)?", clean_title)
        material_nums = set(re.findall(r"\d+(?:\.\d+)?", desc + " " + plain))
        # 早报"3 个信号"是计数词：正文用 3 个小节或列表项表达，未必出现数字"3"。
        # 数量对得上就算合法，不当成编数字；对不上仍按编数字驳回。
        counted = re.findall(r"(\d+)\s*个(?:信号|影响|机会|变化|坑|点|条)", clean_title)
        if counted:
            n = counted[0]
            shown = len(re.findall(r"<h2\b", body)) or len(re.findall(r"<li\b", body))
            if shown == int(n):
                title_nums = [x for x in title_nums if x != n]
        if any(n not in material_nums for n in title_nums):
            issues.append("标题里的数字与素材对不上")

    return issues


# ---- 去 AI 感质检：只诊断不改稿，供审核页显示"AI 味"评分 ----
# 借鉴 Easel 的 zh-ai-markers 思路：中文 AI 稿有固定的腔调特征——
# 公文腔套话、吊胃口开头、排比扎堆、结尾不落地、程度副词堆砌。
# 这里只报症状不自动改，因为改范文会破坏加入的真实细节，交给人在审核页定夺。
AI_TONE_MARKERS = (
    ("公文腔", (
        "值得注意的是", "不难发现", "众所周知", "由此可见", "总而言之",
        "综上所述", "在当今社会", "随着……的发展", "扮演着重要的角色",
        "具有重要意义", "发挥着重要作用", "起到了一定的作用",
    )),
    ("吊胃口", (
        "接下来我们就", "下面为大家", "你猜怎么着", "答案即将揭晓",
        "让我们拭目以待", "究竟是怎么回事", "背后真相令人",
    )),
    ("空泛升华", (
        "展望未来", "前景可期", "值得期待", "共同努力", "共创美好",
        "迈上新台阶", "书写新篇章", "交出满意答卷",
    )),
    ("程度堆砌", (
        "极大地", "显著地", "大幅度地", "深刻地", "全方位地",
        "有效地", "充分地", "实实在在地",
    )),
)


def ai_tone_check(body: str) -> dict[str, Any]:
    """检测正文的 AI 腔，返回评分与命中的症状（不改稿）。

    评分：满分 100，每命中一类症状按出现次数扣分，封底 0。
    只做字符串信号检测，误报率低；语义层面的"没营养"交给 content_advice。
    """
    plain = re.sub(r"<[^>]+>", "", body or "")
    hits: list[dict[str, str]] = []
    score = 100
    for label, words in AI_TONE_MARKERS:
        found = [w for w in words if w in plain]
        if not found:
            continue
        count = sum(plain.count(w) for w in found)
        hits.append({"label": label, "words": "、".join(found[:3]), "count": count})
        score -= min(25, 8 + count * 4)

    # 排比扎堆：同一句式"对……而言""不仅……而且"出现 3 次以上
    for pat, label in ((r"对[^，。]{1,12}而言", "排比句式"), (r"不仅[^，。]{1,20}而且", "递进排比")):
        n = len(re.findall(pat, plain))
        if n >= 3:
            hits.append({"label": label, "words": f"出现 {n} 次", "count": n})
            score -= min(20, 6 + n * 3)

    # 结尾是否落地：末段有具体动作/判断词算落地，全是升华算空
    tail = plain.strip()[-160:]
    action_words = ("检查", "确认", "试试", "先", "再", "应该", "可以", "建议", "步骤", "命令", "设置")
    if tail and not any(w in tail for w in action_words):
        hits.append({"label": "结尾不落地", "words": "末段没有可执行的动作或明确判断", "count": 1})
        score -= 10

    score = max(0, score)
    return {"score": score, "level": "轻" if score >= 80 else ("中" if score >= 60 else "重"), "hits": hits}


def body_to_text(body: str) -> str:
    """把成稿 HTML 还原成带 Markdown 标记的纯文本，供扩写提示词使用。"""
    text = re.sub(r"<h2>(.*?)</h2>", r"\n## \1\n", body, flags=re.S)
    text = re.sub(
        r"<pre><code>(.*?)</code></pre>",
        lambda m: "\n```\n" + m.group(1) + "\n```\n",
        text,
        flags=re.S,
    )
    text = re.sub(r"<strong>(.*?)</strong>", r"**\1**", text, flags=re.S)
    text = re.sub(r"<code>(.*?)</code>", r"`\1`", text, flags=re.S)
    text = re.sub(r"</p>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def section_word_counts(body: str) -> list[int]:
    """按小标题切段，返回每节的可见字数（不含第一节之前的开头）。"""
    sections = re.split(r"<h2>.*?</h2>", body, flags=re.S)[1:]
    return [word_count(section) for section in sections]


def build_expand_prompt(
    title: str, body: str, item: dict[str, Any], min_words: int
) -> str:
    """扩写提示词：同一素材把稿子写厚，只许补解释，不许补事实。

    为什么单独写一个提示词而不是让模型"重写一遍"：
    重写会换角度、换观点，读者看到的是另一篇文章；扩写保留原稿的判断和结构，
    只在每节内部把"为什么""对谁有影响""怎么判断""怎么做"讲透。
    """
    desc = (item.get("desc") or "").strip()
    grade = material_grade(desc)
    low, high = config.ARTICLE_WORDS[grade]
    material = desc if desc else "（本题只有标题，没有任何正文素材）"
    counts = section_word_counts(body)
    detail = "、".join(f"第 {i} 节 {n} 字" for i, n in enumerate(counts, 1)) or "暂无小标题"
    current = word_count(body)

    return (
        "你是资深编辑。下面这篇稿子事实没问题，但写得太薄，读者会觉得没讲透。\n"
        f"当前全文 {current} 字（{detail}），请扩写到 {low}-{high} 字，不得少于 {min_words} 字。\n"
        "**先把每节补到 300 字以上再动全文**；某一节信息确实不够，就把两节并成一节，"
        "另起一节写判断标准或操作路径，小标题仍然是 3 个。\n\n"
        "扩写红线（违反即作废）：\n"
        "1. 原稿里的事实、数字、版本号、人名、机构、链接一律保留，一个字都不许改\n"
        "2. 不许新增任何具体事件经过、金额、时间、地点、数据——素材里没有的绝对不能写\n"
        "3. 不许为了凑字数编例子。想举例只能用'假设''如果'开头的假设句，不能写成发生过的事\n"
        "4. 保留原有小标题和整体结构，在每节内部补充 1-2 段；小标题最多 4 个\n"
        "5. 不许用排比、宏大形容词、'值得注意的是''不难发现'这类填充句\n"
        "6. **禁止套模板**：不要出现'对普通用户而言''对从业者而言''对小团队而言'"
        "这种把读者硬分成三类的排比，也不要每节都写成'影响 + 意义 + 建议'三连。\n"
        "7. 全文加粗总共不超过 5 处，扩写不许新增加粗\n\n"
        "补什么由你判断，从下面挑真正适合这一篇的（挑 2-3 类就够，不要逐条套）：\n"
        "· 影响分岔：这件事对不同处境的人结论不一样，说清哪类人该动、哪类人可以等；\n"
        "· 判断标准：给出可以自己对照的分界线，让人知道自己落在哪一边；\n"
        "· 机制解释：用通用原理说明它为什么成立、什么条件下会失效；\n"
        "· 常见误解：多数人的第一反应是什么，那个反应错在哪；\n"
        "· 操作路径：从哪一步开始，做完怎么验证。\n"
        "**每补一段都要有新信息。写不出新信息就保持原长度，宁可短，不要用'有助于''促进''具有重要意义'"
        "这类词把句子撑长——那种段落读者一眼就能看出是凑的。**\n\n"
        f"话题：{item.get('title') or title}\n"
        f"唯一素材来源（{item.get('source', '热榜')}）：{material}\n\n"
        + (
            "注意：这条素材原文是英文。原稿标题如果是英文或中英混排，"
            "这一版必须改写成通顺的中文标题；正文里公司名/产品名第一次出现写成"
            "「中文译名（English 原名）」，之后用中文，术语用国内通行说法，"
            "不要生造译名。\n\n"
            if _is_english_material(item)
            else ""
        )
        + "原稿：\n"
        f"{body_to_text(body)}\n\n"
        "输出要求：第一行是标题，然后直接是正文。不要写'以下是扩写版本'之类的说明，"
        "不要输出解释性文字。小标题用 ## 开头，需要强调的句子用**这样**加粗，每节最多一句。"
    )


def is_length_issue(issue: str) -> bool:
    """判断一条问题是不是"只是字数不够"，而不是结构硬伤。

    只有纯字数问题才值得扩写。稿子要是没小标题、标题 46 字、五节各一百字，
    扩写只会把毛病放大——那种必须回炉重写或直接交人工。
    """
    return issue.startswith("正文只有") or bool(re.match(r"第 \d+ 节只有", issue))


# 扩写前必须清零的硬伤。这类问题在扩写里改不好，只会被写得更长更乱。
# 注意「结尾没有动作」「加粗不足」不在此列——那两条扩写时顺手就修了，
# 拿它们卡扩写，会让"只差字数"的稿子白白停在 600 字。
HARD_ISSUE_MARKERS = (
    "没有小标题", "超过 4 个", "设问句", "素材未提供", "重复复述",
    "新闻体", "套模板", "注水", "标题", "评分说成",
)


def has_hard_issue(issues: list[str]) -> bool:
    """是否还有扩写解决不了的硬伤。"""
    return any(
        not is_length_issue(x)
        and not x.startswith(_ADVICE_TAG)
        and any(m in x for m in HARD_ISSUE_MARKERS)
        for x in issues
    )


# 建议项统一前缀，用于从「硬伤」里剔除——建议改不掉也必须允许写回
_ADVICE_TAG = "[内容建议] "


def content_advice(body: str, desc: str = "") -> list[str]:
    """内容质量「建议」，不是硬伤——只回灌给模型改进，绝不阻止写回。

    为什么要分开：structure_issues 里的每一条在重写时都会被当成必须修的硬伤，
    修不掉就导致整篇不写回。而"这节有没有增量"是语义判断，模型未必一次改好，
    代码也可能误判。把它做成建议，既给了模型改进方向，又不会因为改不干净
    就用不了稿子（2026-11-20 重写卡死的教训）。

    检测的都是能客观量化的信号：
      1. 每节有没有具体锚点：数字、版本号、英文专名、明确的动作词；
      2. 全篇空泛判断句是否扎堆（没有锚点的短句）；
      3. 素材里有数字但正文一个都没用上——大概率在复述空话。
    """
    advice: list[str] = []
    # desc 可能来自热榜某源，字段缺失时为 None；re.findall 收到 None 会抛
    # TypeError，直接让 /generate 变 500。这里统一兜底成空串。
    desc = desc or ""
    plain = re.sub(r"<[^>]+>", "", body)
    sections = re.split(r"<h2>.*?</h2>", body, flags=re.S)[1:]

    # 具体锚点：数字 / 版本号 / 英文专名 / 可执行的动作词
    anchor_words = (
        "检查", "查看", "确认", "升级", "自查", "修改", "运行", "执行",
        "打开", "关闭", "删除", "重启", "命令", "设置", "选项", "版本",
    )
    for index, section in enumerate(sections, 1):
        text = re.sub(r"<[^>]+>", "", section)
        has_num = bool(re.search(r"\d", text))
        has_en = bool(re.search(r"[A-Za-z]{3,}", text))
        has_action = any(w in text for w in anchor_words)
        if not (has_num or has_en or has_action):
            advice.append(_ADVICE_TAG +
                f"第 {index} 节没有任何具体信息（数字/专名/可执行动作），"
                "读起来像空话，请补一个能落地的细节")

    # 素材里有数字，正文却一个数字都没出现：基本可以断定在复述
    material_nums = set(re.findall(r"\d+(?:\.\d+)?", desc))
    if material_nums and not re.search(r"\d", plain):
        advice.append(_ADVICE_TAG + "素材里有具体数字（版本/金额/时间），正文却一个都没用上，请写进去")

    # 空泛判断扎堆
    vague = (
        "值得关注", "影响深远", "意义重大", "至关重要", "拭目以待",
        "大幅提高", "显著提升", "带来变革",
    )
    hits = sum(plain.count(w) for w in vague)
    if hits >= 3:
        advice.append(_ADVICE_TAG + f"空泛判断句出现 {hits} 次，请换成具体事实或明确动作")

    return advice


def strip_meta_notes(body: str) -> str:
    """删掉模型写进正文的自我说明。

    弱模型遇到被截断的素材会补一句「（此处原文中断，未给出完整内容）」，
    有时还会加一行「以下是扩写后的版本」。这些既不是内容也不是给读者的提示，
    粘到公众号上非常难看，代码层直接清掉。
    """
    body = re.sub(r"[（(]\s*此处原文中断[^）)]*[）)]", "", body)
    body = re.sub(
        r"<p>\s*(以下|下面)是[^<]{0,24}(扩写|改写|优化|版本|正文)[^<]*</p>", "", body
    )
    return body


def strip_source_note(body: str) -> str:
    """删掉正文末尾的「信息来源/出处/原文链接」标注段。

    用户 2026-11-23 反馈：成品里挂着别人的公众号名（如"信息来源：公众号·某某《...》"）
    会把读者引到对方那里，造成流失。默认关掉，config.SHOW_SOURCE_NOTE=1 时保留。

    只在正文末尾处理，避免误删正文中间正常引用的"来源"字样。命中的两种形态：
      1. 独立小标题 <h2>信息来源</h2> / <h2>出处</h2> 连同其后直到下一个标题的内容；
      2. 结尾的 <p>信息来源：.../出处：.../原文链接：...</p> 段落。
    """
    if config.SHOW_SOURCE_NOTE:
        return body

    # 来源标注一律在正文末尾，从命中处删到结尾即可。覆盖模型各种写法：
    # <h2>信息来源</h2>、<p>信息来源</p>、<p>信息来源：xxx</p>，以及后面拖着的链接段。
    source_head = (
        r"<\s*(?:h[1-6]|p|div|section)[^>]*>\s*"
        r"(?:信息来源与声明|信息来源|原文出处|参考资料|来源|出处)"
        r"\s*(?:[：:][^<]*)?\s*</\s*(?:h[1-6]|p|div|section)\s*>"
    )
    cut = re.search(source_head, body, flags=re.S | re.I)
    if cut:
        if cut.start() >= len(body) * 0.6:
            body = body[: cut.start()].rstrip()
        else:
            body = re.sub(
                source_head + r"\s*(?:<p[^>]*>.*?</p>\s*){0,3}",
                "",
                body,
                count=1,
                flags=re.S | re.I,
            )
    return body


def expand_article(
    title: str, body: str, item: dict[str, Any], min_words: int
) -> tuple[str, str] | None:
    """扩写一次，返回 (标题, 正文)；没变长、变注水或调用失败返回 None。

    只在"结构已经合格但字数不够"时调用——结构都不对的稿子，扩写只会把毛病放大。
    验收卡四道：结构只差字数、字数必须增加、不能超过上限、不能引入新毛病。
    踩过的坑：第一次只比字数，模型把 1062 字灌到 1327 字却塞进 9 处"对…而言"排比；
    第二次弱模型一口气冲到 2034 字，还写出"（此处原文中断，未给出完整内容）"这种 meta 话。
    """
    desc = (item.get("desc") or "").strip()
    grade = material_grade(desc)
    upper = int(config.ARTICLE_WORDS[grade][1] * 1.2)
    before = word_count(body)
    before_issues = structure_issues(body, title, desc, min_words)
    if has_hard_issue(before_issues):
        print("  仍有结构硬伤，跳过扩写（扩写只会放大毛病）")
        return None

    raw = call_ai(build_expand_prompt(title, body, item, min_words))
    if not raw:
        return None
    new_title, new_body = parse_response(raw, title)
    after = word_count(new_body)
    if after <= before:
        print(f"  扩写没有变长（{before} → {after} 字），保留原稿")
        return None
    if after > upper:
        print(f"  扩写冲过头（{after} 字 > 上限 {upper} 字），保留原稿")
        return None

    after_issues = structure_issues(new_body, new_title, desc, min_words)
    watered = [x for x in after_issues if "套模板" in x or "注水" in x]
    if watered:
        print(f"  扩写注入空话（{'；'.join(watered)}），保留原稿")
        return None
    if len(after_issues) > len(before_issues):
        print(f"  扩写引入 {len(after_issues) - len(before_issues)} 处新问题，保留原稿")
        return None

    print(f"  扩写：{before} → {after} 字，问题 {len(before_issues)} → {len(after_issues)}")
    return new_title, new_body


def ensure_ending_cta(body: str, column: str) -> str:
    """成稿结尾补一段具体互动提问（2026-11-30 复盘）。

    复盘 29 篇里 15 篇零互动、总互动率 0.98%——提示词写了互动要求但模型常漏。
    这里只查正文最后 300 字：已有互动引导就原样保留，没有才按栏目补一段，
    且问的是读者答得上的具体问题（哪个场景/先看哪笔账），不是"欢迎留言"。
    code 层补，100% 落地，不赌模型听不听话。
    """
    if not getattr(config, "USE_ENDING_CTA", True):
        return body
    text = (body or "").strip()
    if not text:
        return body
    tail = re.sub(r"<[^>]+>", " ", text[-300:])
    if any(m in tail for m in getattr(config, "ENDING_CTA_MARKERS", ())):
        return body
    cta = getattr(config, "ENDING_CTA_BY_COLUMN", {}).get(
        column, getattr(config, "ENDING_CTA_DEFAULT", "")
    )
    if not cta:
        return body
    return text + f"<p><strong>最后问一句：</strong>{cta}</p>"


def make_article(
    topic_item: dict[str, Any],
    demo: bool,
    prompt_override: str | None = None,
) -> dict[str, Any]:
    """生成一个稿件条目，记录真实来源，绝不编造正文。

    prompt_override 供连载系列等复用：传了就用它替代 build_prompt，
    但仍走后面完全相同的真实性校验/结构自检/扩写链路，质量不打折。
    不传则行为与原来完全一致。
    """
    topic = topic_item["title"]
    source = topic_item.get("source", "领域词库")
    url = topic_item.get("url", "")
    desc = topic_item.get("desc", "")
    column = classify_column(topic_item)

    if demo:
        title = topic
        body = build_factual_card(topic_item)
        mode = "真实素材卡"
    else:
        # 按素材厚度定字数门槛：厚素材要求长，只有标题的反而不能长（长了必注水）
        # GitHub 周报：按推荐项目数算（每个至少 150 字 + 开头结尾），
        # 项目多的自然要求更长，避免 6 个项目只写 500 字草草带过。
        if topic_item.get("column") == "github":
            _repo_n = len(
                [r for r in (topic_item.get("repos") or []) if isinstance(r, dict)]
            ) or 1
            min_words = max(300, 150 * _repo_n + 100)
        else:
            min_words = config.ARTICLE_MIN_WORDS[material_grade(desc)]
        prompt = prompt_override or build_prompt(topic_item)
        raw = call_ai(prompt)
        if raw is None:
            # AI 调用失败时，降级到事实卡，绝不退回假套话
            title = topic
            body = build_factual_card(topic_item)
            mode = "真实素材卡（AI 失败降级）"
        else:
            title, body = parse_response(raw, topic)
            mode = "AI 改写"

            # 结构不合格 / 内容空泛：共用这一次重写机会（只重试一次，控成本）。
            # content_advice 是建议不是硬伤，单独判断，不影响"结构合格"的结论。
            issues = structure_issues(body, title, desc, min_words, column=column)
            advice = content_advice(body, desc)
            if issues or advice:
                reason = "结构自检未过" if issues else "内容增量不足"
                print(f"  {reason}：{'、'.join(issues or advice)} → 重写一次")
                fix_prompt = (
                    f"{prompt}\n\n"
                    f"你上一版存在这些问题：{'；'.join(issues + advice)}。\n"
                    "请严格按上面的结构模板重写全文：小标题必须是陈述句、"
                    "数量控制在 3 个、每节第一句加粗、每节写到 300 字以上、"
                    "去掉空话套话。每节都要有读者能拿到的具体信息，"
                    "不要只是把同一件事换成几种说法。"
                )
                raw2 = call_ai(fix_prompt)
                if raw2:
                    title2, body2 = parse_response(raw2, topic)
                    # 用「结构问题 + 内容建议」总数比，任一侧改善就采纳。
                    # 只比 issues 的话，纯内容建议（issues 为空）时新稿永远不会被采纳。
                    before_score = len(issues) + len(advice)
                    after_score = len(
                        structure_issues(body2, title2, desc, min_words, column=column)
                    ) + len(
                        content_advice(body2, desc)
                    )
                    if after_score < before_score:
                        title, body = title2, body2

            # 重试也未必改得掉，最后统一把编造的配置行剥一次
            body = strip_unsafe_config(body, desc)

            # 重写一遍还是偏短：换扩写（同一判断、同一素材，只把每节讲透）
            # 先确认剩下的问题只有字数——结构还有硬伤时扩写只会放大毛病，直接交人工
            remaining = structure_issues(body, title, desc, min_words, column=column)
            if word_count(body) < min_words and not has_hard_issue(remaining):
                # 最多两次：第一次常因模型"顺手压缩"而变短，第二次带着每节字数再试
                for _ in range(2):
                    if word_count(body) >= min_words:
                        break
                    expanded = expand_article(title, body, topic_item, min_words)
                    if not expanded:
                        continue
                    title, body = expanded
                    body = strip_unsafe_config(body, desc)

    # 纯英文标题最终兜底（2026-11-30）：AI 失败降级 / 重试仍给英文时，
    # structure_issues 的打回未必兜得住，这里在入队前强制查一次。
    # 有中文的原始素材标题就用它，否则套一个中文说明壳，绝不纯英文进队列。
    def _plain(text: str) -> str:
        return re.sub(r"<[^>]+>", "", str(text or "")).strip()

    if _cjk_count(_plain(title)) < 2:
        raw_topic = _plain(topic_item.get("title") or topic)
        if _cjk_count(raw_topic) >= 2:
            title = raw_topic[:22]
        else:
            core = _plain(title)[:14]
            # 按栏目套壳：GitHub 专栏强调开源项目，早报强调对读者的落点
            if column == "github":
                title = f"GitHub 热门项目 {core}，能帮你做什么"[:22]
            else:
                title = f"AI 圈新动向 {core}，对你意味着什么"[:22]

    # 标题具体性自检（2026-12-03）：抽象的「说明一件事 / 对……的影响」点击率低。
    # 只换标题不重写正文——structure_issues 里的标题检查会触发全文重写，对标题太重。
    # demo 模式没有真实正文，换标题必然失败，直接跳过。
    if not demo and getattr(config, "NEWS_TITLE_REWRITE", True):
        if title_needs_rewrite(title):
            draft = {
                "title": title,
                "body": body,
                "desc": desc,
                "topic": topic,
                "source": source,
                "url": url,
                "column": column,
            }
            candidates = regenerate_titles(draft)
            usable = [c for c in candidates if not title_needs_rewrite(c)]
            if usable:
                # 2026-12-04 改：不再「取第一个合格就换」。
                # 原写法只要候选不抽象就顶掉原标题，哪怕它更平庸、更没信息，
                # 用户体感就是「重写后质量更差」。改成让候选先跟自己比分数，
                # 只有明显更好（分数更高）才替换，否则保留原标题原样入队。
                original_score = title_quality_score(title)
                picked = max(usable, key=title_quality_score)
                picked_score = title_quality_score(picked)
                # 要求「明显更好」（至少高 2 分），不是打平就换。
                # 差 1 分属于噪声，为它换掉原标题不划算——用户抱怨的正是
                # 「换完更差」，所以这一关宁可保守：没有更好就原样留着。
                if picked_score - original_score >= 2:
                    print(
                        f"  标题太抽象，换标题（{original_score}→{picked_score}分）："
                        f"「{title[:24]}」→「{picked[:24]}」"
                    )
                    title = picked
                else:
                    print(
                        f"  候选不优于原标题（{original_score}→{picked_score}分），"
                        f"保留原样：{title[:24]}"
                    )
            else:
                print(f"  标题仍偏抽象，按原样入队：{title[:24]}")

    # 结尾互动钩子：代码层兜底，模型漏写也补上（2026-11-30 复盘）
    body = ensure_ending_cta(body, column)

    return {
        "id": uuid.uuid4().hex[:12],
        "title": title,
        "topic": topic,
        "source": source,
        "hot": topic_item.get("hot", 0),
        "url": url,
        "desc": desc,
        "mode": mode,
        "body": body,
        # 栏目标记：github / ai_sidebiz / ai_news，审核页三个筛选项靠它分类
        "column": column,
        "status": "pending",
        # 红点提醒只给 GitHub精选：其他栏目新稿不冒红点。
        # 老稿没有这个字段，view 层默认视为已读，不冒红点；
        # 点「预览成品」后由 /mark-read 清掉。
        "unread": column == "github",
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }


def _body_similarity(a: str, b: str) -> float:
    """两版正文的相似度（0~1）：剥掉 HTML 标签和标点后比对。

    用来兜底「重写成功但正文几乎没变」：模型有时只把旧稿换几个词、
    甚至原样返回，前端却会提示已重写，用户看到的还是同一篇。
    """
    def norm(x: str) -> str:
        t = re.sub(r"<[^>]+>", "", x or "")
        return re.sub(
            r"[\s\u3000，。、；：！？,.;:!?\"'“”‘’（）()【】\[\]「」《》—\-…·]", "", t
        )

    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def optimize_article(
    article_id: str,
    max_retry: int = 1,
    advice: str = "",
    reason: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """基于原稿真实素材，用大模型重写一篇，覆盖当前稿件。

    - 保持 status=approved 与 approved_at 不变（不刷新 30 天保留期起算点）
    - 只在"重写结果确实更好"时才写回：AI 失败、结构硬伤没修掉、或改写后
      与旧稿几乎一样（等于没改），一律返回 None，原稿毫发无损
    - 成功返回更新后的稿件字典，供接口回显新标题/正文
    - advice：用户在审核页填的重写建议，按最高优先级注入提示词，但不覆盖真实性红线
    - reason：可选字典，失败时写入 code（ai / structure / same），供接口给出准确提示

    为什么要卡结构再覆盖（2026-11-20 血的教训）：
    原来只要 AI 返回就写回。实测一次重写，模型输出通篇没有小标题（整段铺陈），
    覆盖后把一篇结构合格、已推草稿箱的稿子变成废物，只能从备份回滚。
    重写比初稿更该被校验——初稿至少还走了一次 structure_issues 重试。
    """
    def _why(code: str) -> None:
        if reason is not None:
            reason["code"] = code

    queue = load_queue()
    index = -1
    for i, article in enumerate(queue):
        if article.get("id") == article_id:
            index = i
            break
    if index == -1:
        return None

    article = queue[index]
    old_body = article.get("body", "")
    # 用户手填的重写建议清洗一次再用，避免长文本撑爆提示词
    advice_text = _clean_user_advice(advice)
    # 用户说“去掉/删掉 X”时，把 X（连同旧稿里的括号别名，如 Coze（扣子））
    # 记成黑名单：提示词里点名、成稿后再逐条核对，保证真的删干净。
    avoid_terms = expand_avoid_aliases(
        advice_avoid_terms(advice_text),
        f"{article.get('title', '')}\n{old_body}",
    )
    # 之前重写留下的黑名单继续生效，避免这次重写又把删过的词写回来
    for term in article.get("avoid_terms") or []:
        if term and not any(str(term).lower() == x.lower() for x in avoid_terms):
            avoid_terms.append(str(term))
    old_had_avoid = bool(avoid_terms) and bool(_has_avoid_term(old_body, avoid_terms))
    # 先给旧稿做一次自检，把毛病明说给模型——不提的话它只在旧稿上换措辞，同样的病再犯一遍
    desc = (article.get("desc") or "").strip()
    min_words = config.ARTICLE_MIN_WORDS[material_grade(desc)]
    issues = structure_issues(
        old_body, article.get("title", ""), desc, min_words,
        column=classify_column(article),
    )
    # 内容建议一并告诉模型，但不进 hard 判断——改不掉也允许写回，
    # 否则一篇结构合格、只是略空泛的稿子会被判死（2026-11-20 教训）。
    content_tips = content_advice(old_body, desc)
    issues = issues + content_tips

    new_title, new_body = article.get("title", ""), old_body
    extra_note = ""
    for attempt in range(max_retry + 1):
        prompt = build_optimize_prompt(article, issues, advice=advice_text)
        if extra_note:
            prompt += "\n" + extra_note + "\n"
        raw = call_ai(prompt)
        if raw is None:
            # AI 失败/限流：不写回，原稿保持不变
            print("  重写失败（模型不可用），保留原稿")
            _why("ai")
            return None

        cand_title, cand_body = parse_response(raw, article.get("title", "优化稿件"))
        left = structure_issues(
            cand_body, cand_title, desc, min_words, column=classify_column(article)
        )
        # 建议项不算硬伤：改不掉也允许写回，否则结构合格只是略空泛的稿子会被判死
        hard = [
            x for x in left
            if not is_length_issue(x) and not x.startswith(_ADVICE_TAG)
        ]
        # 用户明确要求删掉的词：成稿标题/正文里还剩一个都算没落实
        avoid_left = _has_avoid_term(f"{cand_title}\n{cand_body}", avoid_terms)
        if hard or avoid_left:
            problems = ([f"结构硬伤：{'、'.join(hard)}"] if hard else []) + (
                [f"仍出现要求删除的词：{'、'.join(avoid_left)}"] if avoid_left else []
            )
            print(f"  重写第 {attempt + 1} 次未通过：{'；'.join(problems)}")
            if attempt == max_retry:
                if avoid_left:
                    print("  重写未删掉用户要求去掉的内容，保留原稿")
                    if reason is not None:
                        reason["code"] = "advice"
                        reason["terms"] = avoid_left
                else:
                    print("  重写不合格，保留原稿（不拿坏稿覆盖好稿）")
                    _why("structure")
                return None
            # 带着这次的问题清单再要一版
            issues = list(hard)
            if avoid_left:
                issues.append(
                    "上一版仍出现用户要求彻底删除的内容：" + "、".join(avoid_left)
                    + "（含别称、括号注释都不行），必须整句删掉或换成别的内容"
                )
                extra_note = (
                    "上一版仍出现用户要求彻底删除的词：" + "、".join(avoid_left)
                    + "。标题、小标题、正文、前情回顾、下期预告里一个都不许剩，"
                    "包括别称、简称、括号注释和諧音；请把提到它的整句删掉或改写掉。"
                )
            continue

        # 和旧稿几乎一样也算没改（2026-12-29：用户填关键词重写，提示成功但正文没变化）。
        # 先退回让模型换角度重写一次；仍无差别就不覆盖原稿、如实报错。
        # 例外：用户只要求“删掉某内容”时，删掉后大半篇和原来一样是正常的，
        # 只要要求删的词确实消失了就算生效，不能再被相似度门槛打回去。
        cmp_old = old_body
        if article.get("series_id"):
            try:
                from core import series as series_mod
                cmp_old = series_mod.strip_episode_wrapper(old_body)
            except Exception:  # noqa: BLE001 - 去头尾只为比对更准，失败就按全文比
                cmp_old = old_body
        sim = _body_similarity(cmp_old, cand_body)
        if sim >= 0.90 and not (old_had_avoid and not avoid_left):
            print(f"  重写第 {attempt + 1} 次与旧稿相似度 {sim:.0%}，几乎没改")
            if attempt >= max_retry:
                _why("same")
                return None
            extra_note = (
                f"上一版与旧稿相似度 {sim:.0%}，几乎没改，作废。"
                "这一版必须换切入角度、换段落组织、换说法，不许复用旧稿句子；"
                "用户填写的建议/关键词必须在标题和正文里明显体现。"
            )
            continue

        new_title, new_body = cand_title, cand_body
        break

    # 优化后仍然偏短：同素材扩写一次（和初稿走同一套规则，不多一个特例）
    if word_count(new_body) < min_words:
        expanded = expand_article(new_title, new_body, article, min_words)
        if expanded:
            if _has_avoid_term(f"{expanded[0]}\n{expanded[1]}", avoid_terms):
                print("  扩写稿又把要求删除的词写回来了，丢弃扩写结果")
            else:
                new_title, new_body = expanded
    new_body = strip_unsafe_config(new_body, desc)
    # 重写后同样补齐结尾互动钩子（和初稿一致，2026-11-30 复盘）
    new_body = ensure_ending_cta(new_body, classify_column(article))
    # 连载稿重写后会丢前情回顾/下期预告（改写提示词按副业栏写，不带连载结构），
    # 这里按大纲重新拼回去，保证 AI 改写不破坏连载感（2026-11-30）
    if article.get("series_id"):
        try:
            from core import series as series_mod
            # 传 avoid_terms：前情回顾是按大纲往期主题拼的，不拦会把已要求删掉的
            # 词（如 Coze）原样加回正文开头，用户看到的就是“改了跟没改一样”。
            rebuilt = series_mod.rebuild_series_body(
                new_body, article, avoid_terms=avoid_terms
            )
        except Exception as exc:  # noqa: BLE001 - 连载结构失败不影响重写本身
            print(f"  连载结构重建失败（保留重写正文）：{exc}")
            rebuilt = new_body
        # 保底：重建后若是把连载头尾弄丢了，就把旧稿的头尾原样接回去，
        # 不能让读者看到一篇没有「第几期 / 下期预告」的连载稿。
        if "这是「" in old_body and "这是「" not in rebuilt:
            m = re.match(r"(?is)^\s*(<p[^>]*>\s*<strong>\s*这是「.*?</p>)", old_body)
            if m and not _has_avoid_term(m.group(1), avoid_terms):
                rebuilt = m.group(1) + rebuilt
        if "下期预告" in old_body and "下期预告" not in rebuilt:
            m = re.search(r"(?is)(<p[^>]*>\s*<strong>\s*下期预告.*?</p>)\s*$", old_body)
            if m and not _has_avoid_term(m.group(1), avoid_terms):
                rebuilt = rebuilt + m.group(1)
        new_body = rebuilt

    # 最后再核一遍：最终落盘的标题+正文（含重建的连载头尾）不能残留要删的词
    final_left = _has_avoid_term(f"{new_title}\n{new_body}", avoid_terms)
    if final_left:
        print(f"  成稿仍残留要求删除的词：{'、'.join(final_left)}，保留原稿")
        if reason is not None:
            reason["code"] = "advice"
            reason["terms"] = final_left
        return None

    article["title"] = new_title
    article["body"] = new_body
    article["mode"] = "AI优化重写"
    if avoid_terms:
        # 存下来：之后启动刷新连载头尾（refresh_pending_articles）也要照着拦，
        # 否则服务一重启，前情回顾又把 Coze 拼回去了。
        article["avoid_terms"] = avoid_terms
    article["updated_at"] = datetime.now().isoformat(timespec="seconds")
    # status / approved_at 均不改动：已通过状态与保留期起算点保持原样
    queue[index] = article
    save_queue(queue)
    return article


def _diagnose_title_issue(title: str) -> str:
    """告诉模型原标题具体哪里不合格。

    2026-12-04 加：原来只把原标题丢给模型说「给 3 个不同角度的标题」，
    模型不知道为什么要换，容易换个说法但把事件主体丢了——写出来的候选
    合规却更空。把问题点明，模型才有明确的修改方向。
    """
    text = strip_title_prefix(str(title or "")).strip()
    issues: list[str] = []
    limit = getattr(config, "TITLE_MAX_CHARS", 22)
    if len(text) > limit:
        issues.append(f"太长（{len(text)} 字，超过 {limit} 字，信息流会把后半句折掉）")
    # 把命中的正则换成实际命中的文字再告诉模型——
    # 直接抛「对.{0,8}的影响」这种正则过去，模型看到的是表达式而不是问题所在。
    hits = [
        match.group(0)
        for p in getattr(config, "NEWS_TITLE_ABSTRACT_PATTERNS", ())
        if (match := re.search(p, text))
    ]
    if hits:
        issues.append(
            "用了「" + "、".join(hits) + "」这类抽象句式，"
            "说的是「有什么影响」而不是「具体发生了什么」"
        )
    if title_has_hollow_quantity(text):
        hollows = [
            w for w in getattr(config, "TITLE_HOLLOW_NOUNS", ()) if w in text
        ]
        issues.append(
            "数字后面跟的是「" + "、".join(hollows) + "」这类空壳词，"
            "读者点进去拿不到能核对的东西；把空壳词换成具体实物"
            "（漏洞 / 账单 / 门槛 / 平台）或明确的落点"
        )
    if not title_has_strong_anchor(text):
        issues.append("缺一个能一眼对上号的硬锚点（具体数字，或公司/产品/人物名）")
    if not issues:
        return ""
    return (
        "原标题的问题：" + "；".join(issues) + "\n"
        "新标题必须解决这些问题：把「有什么影响」换成「具体发生了什么、跟我有什么关系」，"
        "并且至少保留一个能对上号的锚点。不要为了避讳抽象词而把事件主体也丢掉。\n"
    )


def build_retitle_prompt(article: dict[str, Any]) -> str:
    """拼「换标题」的提示词：给正文 + 真实素材，要 3 个不同公式的候选。

    和 build_optimize_prompt 的区别：这里只让模型动标题，明确禁止改正文角度。
    素材仍要带上，因为标题里的数字必须能对得上原文，不能自己编。
    """
    topic = article.get("topic") or article.get("title", "")
    desc = (article.get("desc") or "").strip()
    source = article.get("source", "实时热榜")
    # 正文只给前 1600 字：够模型理解文章讲了什么，又不至于把 token 撑爆
    body = body_to_text(article.get("body", ""))[:1600]

    if desc:
        material = f"真实素材（来自{source}）：\n{desc}"
    else:
        material = (
            f"该话题来自{source}，只有原标题、没有正文素材。\n"
            "标题里的数字只能来自下面的正文，正文没有就别写数字。"
        )

    # 三栏换标题各用各的公式，互不串台：
    #   副业——规模设问/算账/路径门槛（不能用早报那套，否则"劝退结论"会被当反差标题放出来）
    #   早报——信号盘点/算账/动作避坑，标题必须有对普通人的落点，不许纯播报
    #   GitHub 专栏——三公式都要带 GitHub 来源锚点，否则读者看不出是开源项目
    column = classify_column(article)
    if column == "ai_sidebiz":
        variants_rule = getattr(
            config, "SIDE_BIZ_TITLE_VARIANTS_RULE", config.TITLE_VARIANTS_RULE
        )
    elif column == "ai_news" and getattr(config, "NEWS_PRACTICAL_MODE", True):
        variants_rule = getattr(
            config, "NEWS_PRACTICAL_TITLE_VARIANTS_RULE", config.TITLE_VARIANTS_RULE
        )
    elif column == "github":
        variants_rule = getattr(
            config, "GITHUB_COLUMN_TITLE_VARIANTS_RULE", config.TITLE_VARIANTS_RULE
        )
    else:
        variants_rule = config.TITLE_VARIANTS_RULE

    return (
        "你是公众号标题编辑。任务只有一个：给同一篇文章拟 3 个不同角度的标题。\n"
        "不要重写正文，不要改变文章结论，只输出标题。\n\n"
        f"原标题：{topic}\n"
        + _diagnose_title_issue(topic)
        + (
            "原标题是英文。这 3 个候选标题必须是通顺的中文，"
            "标题里不许留英文单词，也不许写成「英文（中文）」的中英混排；"
            "GitHub 这个专名例外——必须保留，不要翻译成「代码托管平台」。\n"
            if _is_english_material(article)
            else ""
        )
        + f"{material}\n\n"
        f"文章正文（节选）：\n{body}\n\n"
        f"{profile_mod.prompt_block(mode='title')}\n\n"
        f"{variants_rule}"
    )


def _parse_title_candidates(
    raw: str, desc: str, body: str, column: str = ""
) -> list[str]:
    """从模型输出里拆出最多 3 个候选标题，逐个过校验。

    模型常犯：加「1.」编号、加引号、写成「标题：xxx」、三个候选其实换汤不换药、
    自己编数字。这里逐条剥壳 + 去重 + 数字对账，宁可少给也别把坏标题摆上去让人选。
    """
    seen: set[str] = set()
    out: list[str] = []
    # 2026-12-04 修：body 是原始 HTML，直接取数字会把 style="font-size:16px"、
    # #333、line-height:1.8 这类样式值也当成真实数字（实测占数字池的 36%）。
    # 后果是模型自己编的数字只要撞上某个 CSS 值就能通过「数字对账」，
    # 校验形同虚设。先把正文还原成纯文本，再取数字。
    plain_body = body_to_text(body)
    material_nums = set(re.findall(r"\d+(?:\.\d+)?", desc + " " + plain_body))

    for line in raw.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        # 剥「1.」「①」「-」「*」等行首编号，剥引号和「标题：」前缀
        line = re.sub(r"^\s*(?:\d+[.、)]|[①②③④⑤]|[-*])\s*", "", line)
        line = strip_title_prefix(line)
        line = line.strip().strip("\"'「」《》").strip()
        if not line or "<" in line or ">" in line:
            continue

        # 诱导词：和结构校验同一份黑名单
        if any(w in line for w in ("揭秘", "震惊", "速看", "炸裂", "马上删", "惊呆", "血亏", "封神")):
            continue
        # GitHub 精选：标题必须带来源锚点，否则读者看不出是 GitHub 上的项目。
        # 提示词只是软约束，这里是硬门槛——不带的一律不摆给用户选。
        if column == "github" and not re.search(r"github", line, re.I):
            continue
        # 长度：太短没信息，太长在分享卡片被截断。
        # 上限跟 TITLE_HARD_MAX（26）走，不再写死 24——写死会出现
        # 「候选能通过解析、但 apply_title 又按 26 截断」这种两套口径打架。
        if not (10 <= len(line) <= getattr(config, "TITLE_HARD_MAX", 26)):
            continue
        # 数字对账：素材/正文里找不到的数字不收。
        # "3 个信号"是计数词，正文 h2/li 数量对得上就放行。
        counted = re.findall(r"(\d+)\s*个(?:信号|影响|机会|变化|坑|点|条)", line)
        nums = re.findall(r"\d+(?:\.\d+)?", line)
        if counted:
            n = counted[0]
            shown = len(re.findall(r"<h2\b", body)) or len(re.findall(r"<li\b", body))
            if shown == int(n):
                nums = [x for x in nums if x != n]
        if nums and not all(n in material_nums for n in nums):
            continue
        # 早报换标题同样不许退回纯播报/信号套路，也不许丢掉 AI 主体
        if column == "ai_news" and getattr(config, "NEWS_PRACTICAL_MODE", True):
            # 2026-12-22：信号套路候选直接丢弃
            if title_has_signal_cliche(line):
                continue
            probe = line
            for empty_word in getattr(config, "NEWS_PRACTICAL_EMPTY_LANDING", []):
                probe = probe.replace(empty_word, "")
            landing = getattr(config, "NEWS_PRACTICAL_LANDING_WORDS", [])
            # 叙事张力可替代落点词
            if (landing and not any(w in probe for w in landing)
                    and not title_has_story_hook(line)):
                continue
            ai_words = getattr(config, "NEWS_PRACTICAL_AI_SUBJECT_WORDS", [])
            if ai_words and not any(w in line for w in ai_words):
                continue
        # 去重：模型爱把同一个标题换两个字再给一遍
        key = re.sub(r"\s|[，。！？、：；]", "", line)
        if key in seen:
            continue
        seen.add(key)
        out.append(line)
        if len(out) >= 3:
            break
    # 2026-12-21 起默认不再压制反差/设问候选：用户实测「别以为本地部署就安全」
    # 这类反常识钩子标题质量明显更好，正是他想要的那类。旧的压制逻辑
    # （11-30 复盘反差均 26 阅读）把这类好标题排到末位，与当前偏好冲突。
    # 保留开关，想恢复压制就在 .env 写 SUPPRESS_CONTRAST_TITLE=1。
    if getattr(config, "SUPPRESS_CONTRAST_TITLE", False):
        def _is_contrast(title: str) -> bool:
            return any(
                re.search(p, title) for p in (
                    r"不是.{0,14}(?:才|而是)", r"看似.{0,14}(?:但|却)",
                    r"别[再把]", r"却(?!是)", r"当你以为", r"反而", r"其实",
                    r"真相", r"误区", r"错了", r"未必", r"并不是", r"并非",
                )
            )
        out.sort(key=_is_contrast)
    return out


def regenerate_titles(article: dict[str, Any]) -> list[str]:
    """基于已通过稿件的正文与素材，生成 3 个备选标题（不写回队列）。

    返回空列表代表 AI 不可用或候选全部不合格，调用方据此提示用户，
    原稿标题始终保持不动。
    """
    raw = call_ai(build_retitle_prompt(article))
    if not raw:
        print("  换标题失败（模型不可用），保留原标题")
        return []
    desc = (article.get("desc") or "").strip()
    body = article.get("body", "")
    candidates = _parse_title_candidates(raw, desc, body, classify_column(article))
    if not candidates:
        print(f"  换标题候选全部不合格，保留原标题：{raw[:80]}")
    return candidates


def apply_title(article_id: str, title: str) -> dict[str, Any] | None:
    """把用户选中的候选标题写回稿件，只动 title，不动正文/状态/头图。

    已通过稿件的 approved_at 不刷新——标题微调不该让稿件"重新过期"一轮。
    mode 留痕为「AI换标题」，方便回溯是谁改的。
    """
    clean = shorten_title(title)
    # 上限跟 TITLE_HARD_MAX 走（30 字），不再写死 24——否则圈选的
    # 28 字设问钩子标题在解析阶段能进候选，点「用这个」时却被静默拒绝。
    if not clean or not (8 <= len(clean) <= getattr(config, "TITLE_HARD_MAX", 30)):
        return None
    queue = load_queue()
    index = -1
    for i, article in enumerate(queue):
        if article.get("id") == article_id:
            index = i
            break
    if index == -1:
        return None
    article = queue[index]
    article["title"] = clean
    article["mode"] = "AI换标题"
    article["updated_at"] = datetime.now().isoformat(timespec="seconds")
    queue[index] = article
    save_queue(queue)
    return article


def _parse_time(value: Any) -> datetime | None:
    """把稿件里的时间字段解析成 datetime，异常/缺失返回 None（保守保留）。"""
    if not value or not isinstance(value, str):
        return None
    try:
        # fromisoformat 能解析 "2026-11-19T16:33:43" 这种本系统写入的格式
        return datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _article_age_days(
    article: dict[str, Any], now: datetime
) -> tuple[float, int] | None:
    """按稿件状态选时间基准，算出 (存活天数, 保留天数)。无法判断返回 None。

    - 已通过：以 approved_at 为准（真正"通过/发布"的那一刻），
      老数据没有该字段则退回 updated_at，再退回 created_at。
    - 其他（待审核/已退回）：以 created_at 为准。
    """
    if article.get("status") == "approved":
        base = (
            _parse_time(article.get("approved_at"))
            or _parse_time(article.get("updated_at"))
            or _parse_time(article.get("created_at"))
        )
        limit = config.KEEP_APPROVED_DAYS
    else:
        base = _parse_time(article.get("created_at"))
        limit = config.KEEP_PENDING_DAYS
    if base is None:
        return None
    return (now - base).total_seconds() / 86400, limit


def cleanup_queue(queue: list[dict[str, Any]], now: datetime | None = None) -> tuple[list[dict[str, Any]], int]:
    """清理过期稿件，返回 (保留的队列, 删除数量)。

    规则：
    - 待审核/已退回 存活 > KEEP_PENDING_DAYS 天 → 删除
    - 已通过         存活 > KEEP_APPROVED_DAYS 天 → 删除
    - 时间字段缺失/格式损坏 → 无法判断，一律保留（绝不误删）
    """
    now = now or datetime.now()
    kept: list[dict[str, Any]] = []
    removed = 0
    for article in queue:
        result = _article_age_days(article, now)
        if result is None:
            # 时间不可解析：保守起见保留，避免误删
            kept.append(article)
            continue
        age_days, limit = result
        if age_days > limit:
            removed += 1
            print(
                f"  清理过期稿件：{article.get('title', '')[:24]} "
                f"（状态 {article.get('status')}，已 {age_days:.1f} 天 > {limit} 天）"
            )
        else:
            kept.append(article)
    return kept, removed


def run_cleanup() -> int:
    """独立执行一次清理（供命令行/每日任务调用），返回删除数量。"""
    queue = load_queue()
    before = len(queue)
    kept, removed = cleanup_queue(queue)
    if removed:
        save_queue(kept)
    print(f"清理完成：删除 {removed} 篇，队列 {before} → {len(kept)} 篇。")
    return removed


def run(
    count: int,
    demo: bool,
    progress: Any | None = None,
    quotas: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """执行一次流水线，返回本次新增的稿件列表。

    app.py 的网页端一键生成也调用这个函数，因此需要返回结果。
    progress(done, total, stage) 是可选进度回调：网页异步生成时用它实时
    上报阶段，避免用户盯着 0/N 以为卡死。命令行/定时任务不传，行为不变。
    quotas 传入时按三条内容线的配额抓稿（daily_job 每日排期用）；
    不传则走旧的按总量抓稿（网页手动生成用），两者互不影响。
    """
    def report(done: int, stage: str) -> None:
        if progress:
            try:
                progress(done, count, stage)
            except Exception:  # noqa: BLE001 - 进度上报不能影响生成主流程
                pass

    mode = "演示模式" if demo else "真实模式"
    print(f"启动流水线（{mode}），本次生成 {count} 篇：", flush=True)
    report(0, "正在抓取选题")

    if quotas is not None:
        topic_items = fetch_scheduled_items(quotas)
        plan = " + ".join(
            f"{config.COLUMN_LABELS.get(k, k)} {v}"
            for k, v in quotas.items() if v > 0
        )
        print(f"  栏目排期：{plan or '今日无排期'}", flush=True)
    else:
        topic_items = fetch_topic_items(count)
    if not topic_items:
        if quotas is not None and not any(quotas.values()):
            # 连载日/养号日按排期就是 0 条，别让日志看起来像「抓取失败」
            print(
                "  今日按排期无资讯/专栏生成任务（副业连载由 series 单独产出）。",
                flush=True,
            )
        else:
            print("没有可用选题，退出。", flush=True)
        report(0, "没有可用选题")
        return []

    queue = load_queue()
    created: list[dict[str, Any]] = []
    for idx, item in enumerate(topic_items[:count], start=1):
        hot_mark = f"（热度 {item['hot']:,}）" if item["hot"] else ""
        print(
            f"  - [{idx}/{count}] 选题: {item['title']} [{item['source']}]"
            f"[{config.COLUMN_LABELS.get(item.get('column', ''), '-')}]{hot_mark}",
            flush=True,
        )
        report(idx - 1, f"正在写第 {idx}/{count} 篇")
        article = make_article(item, demo)
        created.append(article)
        queue.insert(0, article)
        # 2026-11-30：每篇强制配贴图文案——复盘显示同篇贴图比文章多拿 215% 曝光，
        # 不能靠用户审核页手动点「生成贴图文案」，漏点就少一半流量。
        # 失败只记日志，不挡主流程；已有文案不覆盖（generate_copy 内部 force=False）。
        if getattr(config, "AUTO_STICKER_COPY", True):
            try:
                from core import sticker_copy
                sticker_copy.generate_copy(article)
            except Exception as exc:  # noqa: BLE001 - 贴图文案生成失败不影响成稿
                print(f"  贴图文案自动生成失败（不影响成稿）：{exc}", flush=True)
        report(idx, f"已写完第 {idx}/{count} 篇")

    # 生成完顺带清理过期稿件（新稿件时间为 now，不会被误删）
    report(len(created), "正在保存队列")
    queue, removed = cleanup_queue(queue)
    save_queue(queue)
    # GitHub 专栏确实写出来了才登记，避免抓取失败却把倒计时重置掉
    if any(a.get("column") == "github" for a in created):
        mark_github_generated()
    print(
        f"完成：新增 {len(created)} 篇，清理 {removed} 篇，"
        f"队列共 {len(queue)} 篇。"
    )
    return created


def expand_pending(limit: int = 0) -> int:
    """把队列里偏短的待审稿扩写一遍，返回实际改写的篇数。

    为什么要单独一个命令：用户反馈"提交审核的文章有点短"时，
    队列里已经攒了一批 600-800 字的旧稿。规则改了只影响新稿，
    旧稿得回填一次。只动 pending（待审）的，已通过/已发布的一律不碰——
    那些可能已经发出去了，改了也对不上。
    """
    queue = load_queue()
    targets = [
        article for article in queue
        if article.get("status") == "pending"
        and word_count(article.get("body", "")) < config.ARTICLE_MIN_WORDS[
            material_grade(article.get("desc", ""))
        ]
    ]
    targets.sort(key=lambda a: word_count(a.get("body", "")))
    if limit:
        targets = targets[:limit]
    if not targets:
        print("没有偏短的待审稿")
        return 0

    changed = 0
    for article in targets:
        before = word_count(article.get("body", ""))
        desc = article.get("desc", "")
        min_words = config.ARTICLE_MIN_WORDS[material_grade(desc)]
        print(f"· {article['title'][:26]}（{before} 字 → 目标 {min_words}+）")
        result = expand_article(article.get("title", ""), article["body"], article, min_words)
        if not result:
            continue
        title, body = result
        article["title"] = title
        article["body"] = strip_unsafe_config(body, desc)
        article["mode"] = "AI扩写"
        article["updated_at"] = datetime.now().isoformat(timespec="seconds")
        changed += 1

    if changed:
        save_queue(queue)
    print(f"完成：{changed}/{len(targets)} 篇已扩写")
    return changed


def main() -> None:
    """解析命令行参数并运行。"""
    parser = argparse.ArgumentParser(description="自动化内容流水线")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="演示模式，不调用 AI，用内置样稿验证流程",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=config.BATCH_SIZE,
        help="本次生成篇数",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="只清理过期稿件，不生成新稿",
    )
    parser.add_argument(
        "--expand",
        type=int,
        nargs="?",
        const=0,
        default=None,
        metavar="N",
        help="把偏短的待审稿扩写一遍（可指定最多 N 篇，不填=全部）",
    )
    args = parser.parse_args()

    if args.cleanup:
        run_cleanup()
    elif args.expand is not None:
        expand_pending(args.expand)
    else:
        run(args.count, args.demo)


if __name__ == "__main__":
    main()
