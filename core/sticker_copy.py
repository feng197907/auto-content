"""公众号贴图文案：从稿件提炼「金句 + 配文 + 话题标签」，纯文本产出。

不生成图片——图片由用户自己配，这里只负责产出能直接复制粘贴的文字。
与发展历程：原方案用 Pillow 画金句卡片，用户 2026-11-26 明确改为只要内容。

流程：
    1) 文本模型从标题/摘要/正文提炼金句、配文、标签（约 1-3 秒）；
    2) 模型不可用时，从正文加粗句降级，绝不空手返回；
    3) 文案存 data/sticker_copies/{id}.json，刷新页面直接展示，不再重复调用模型；
    4) 点「换一条」才重新生成（force=True）。

命令行：
    .venv/bin/python -m core.sticker_copy --article <稿件id>
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import config

from core.paths import ROOT  # noqa: E402
COPY_DIR = ROOT / "data" / "sticker_copies"

_TAG_RE = re.compile(r"<[^>]+>")
_MARK_RE = re.compile(r"[#*`>]+")


def _plain(text: Any, limit: int) -> str:
    """把 HTML 标签和 Markdown 记号清掉，压成一行再截断。"""
    value = _TAG_RE.sub(" ", str(text or ""))
    value = _MARK_RE.sub(" ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit]


def _max_title_chars() -> int:
    """贴图标题（第一行金句）的字数上限，含标点。"""
    return int(getattr(config, "STICKER_QUOTE_MAX_CHARS", 20))


def _clean_quote(text: str) -> str:
    """清洗金句：去前缀/引号，超过上限就截到最后一个逗号（硬上限兜底）。"""
    # 注意：末尾的问号要保留——新规则允许设问式钩子（"…谁最先慌？"），
    # strip 掉就把悬念磨平了。只清引号和句号类标点，不清 ?/？。
    limit = _max_title_chars()
    quote = _plain(text, 200).strip("\"'“”‘’「」『』《》.!！")
    quote = re.sub(r"^(金句|配文|标题|一句话)\s*[:：]?\s*", "", quote)
    if len(quote) > limit:
        clipped = quote[:limit]
        for separator in ("，", "；", "、", "。"):
            position = clipped.rfind(separator)
            if position >= 8:
                clipped = clipped[:position]
                break
        quote = clipped.strip("，。；、： ")
    return quote.strip()


# 主题锚点校验用的虚词表：这些 2 字词重合不算"沾边"。
# 用户 2026-11-26 反馈：金句为了留悬念把主体也藏了，"光看标题不知道是干啥的"。
_ANCHOR_STOPWORDS = {
    "一个", "一种", "这个", "那个", "这些", "那些", "什么", "怎么", "我们", "你们",
    "他们", "自己", "可以", "可能", "已经", "就是", "不是", "真的", "其实", "这样",
    "那样", "很多", "没有", "还是", "但是", "因为", "所以", "如果", "虽然", "然后",
    "开始", "知道", "看到", "觉得", "认为", "现在", "以后", "这次", "一次", "一直",
    "一定", "所有", "每个", "第一", "最后", "这样", "那样", "为了", "作为",
}


def _has_topic_anchor(quote: str, article: dict[str, Any]) -> bool:
    """金句是否与原文主题有实词重合；无重合就是悬空标题，看不出在说啥。

    只拿标题+摘要做参照（正文太长，随便一个虚词都能撞上，校验就失效了）。
    抽 2 字中文滑窗做词元，滤掉虚词；标题全英文时无法校验，放行不误伤。
    """
    source = _plain(article.get("title"), 100) + _plain(article.get("desc"), 150)
    words = set()
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", source):
        for i in range(len(chunk) - 1):
            word = chunk[i : i + 2]
            if word not in _ANCHOR_STOPWORDS:
                words.add(word)
    if not words:
        return True
    return any(word in quote for word in words)


def _quote_line_plain(raw: str) -> str:
    """从模型三行输出里取金句原文（只去前缀/引号，不截断，供字数校验）。"""
    for line in (raw or "").strip().splitlines():
        line = line.strip()
        if line.startswith("金句"):
            value = line.split("：", 1)[-1] if "：" in line else line
            value = value.strip("\"'“”‘’「」『』《》.!！")
            return re.sub(r"^(金句|配文|标题|一句话)\s*[:：]?\s*", "", value).strip()
    return ""


def _compose_ai(article: dict[str, Any]) -> dict[str, str] | None:
    """让文本模型提炼金句/配文/标签；任一步不可用返回 None 走降级。"""
    try:
        from core.pipeline import call_ai, classify_column
    except Exception as exc:  # noqa: BLE001 - 降级路径必须兜得住
        print(f"[sticker_copy] 无法调用文本模型，改用加粗句：{exc}")
        return None

    # 配文第 4 步「关我什么事」按栏目分流：副业落到能不能上手/投多少/多久见钱，
    # 早报与 github 工具稿落到对普通人工作生活的影响。判据跟取题、审核页共用
    # classify_column，不另起一套，避免"页面归副业、文案写早报口吻"串台。
    is_sidebiz = classify_column(article) == "ai_sidebiz"
    column_hint = (
        config.STICKER_COLUMN_HINT_SIDEBIZ
        if is_sidebiz
        else config.STICKER_COLUMN_HINT_NEWS
    )
    prompt = config.STICKER_QUOTE_PROMPT.format(
        title=_plain(article.get("title"), 80),
        desc=_plain(article.get("desc"), 150) or "（无）",
        body=_plain(article.get("body"), 900) or "（无）",
        column_hint=column_hint,
    )
    raw = call_ai(prompt)
    if not raw:
        return None

    meta = _parse_three_lines(raw)
    # 主题锚点 + 字数兜底：提示词写了硬约束，但模型偶尔藏主体或写超长。
    # 任一项不合格就追加指令重写一次；仍不行返回 None 走降级——
    # 降级金句取正文加粗句/标题并按硬上限压短，保证贴图标题永远 ≤20 字。
    limit = _max_title_chars()
    raw_quote = _quote_line_plain(raw)
    reason = ""
    if len(raw_quote) > limit:
        reason = f"金句 {len(raw_quote)} 字，超过贴图标题 {limit} 字上限"
    elif meta and not _has_topic_anchor(meta["quote"], article):
        reason = "金句脱离原文主题"
    if reason:
        print(f"[sticker_copy] {reason}，重写一次：{raw_quote}")
        fix_prompt = (
            prompt
            + f"\n\n【重写】{reason}。请把金句压到 {limit} 字以内（含标点），"
            + "同时写进原文的具体名词，保留悬念但不要藏主体，其余按原格式三行输出。"
        )
        raw2 = call_ai(fix_prompt)
        meta2 = _parse_three_lines(raw2) if raw2 else None
        bad2 = ""
        if len(_quote_line_plain(raw2 or "")) > limit:
            bad2 = f"仍超过 {limit} 字"
        elif meta2 and not _has_topic_anchor(meta2["quote"], article):
            bad2 = "仍无主题锚点"
        if meta2 and not bad2:
            meta = meta2
        else:
            print(f"[sticker_copy] 重写后{bad2 or '格式不对'}，改用正文加粗句降级")
            return None
    if not meta:
        return None
    return meta


def _parse_three_lines(raw: str) -> dict[str, str] | None:
    """解析模型输出的三行（金句/配文/标签），不合规则返回 None。"""
    quote = caption = tags = ""
    for line in raw.strip().splitlines():
        line = line.strip()
        if line.startswith("金句"):
            raw_quote = line.split("：", 1)[-1] if "：" in line else line
            # 先按原文字数判：超上限直接判不合格，让模型重写，不靠静默截断
            rough = raw_quote.strip("\"'“”‘’「」『』《》.!！")
            rough = re.sub(r"^(金句|配文|标题|一句话)\s*[:：]?\s*", "", rough)
            if len(rough) > _max_title_chars():
                return None
            quote = _clean_quote(raw_quote)
        elif line.startswith("配文"):
            caption = line.split("：", 1)[-1].strip()
        elif line.startswith("标签"):
            tags = line.split("：", 1)[-1].strip()
    # 贴图标题硬上限：按原文判，超长直接判不合格，交给 _compose_ai 重写一次再降级，
    # 不能靠静默截断把句子横砍成半截。
    limit = _max_title_chars()
    if not quote or len(quote) < 10 or len(_quote_line_plain(raw)) > limit:
        return None
    # 配文新规则要求 150-260 字（类比+事件+判断标准+关我什么事+互动提问），
    # 旧的 120 字上限会把互动收尾那句切掉，放宽到 300 留余量。
    return {"quote": quote, "caption": caption[:300], "tags": tags[:80]}


def _compose_fallback(article: dict[str, Any]) -> dict[str, str]:
    """无模型时用正文第一个加粗句当金句；没有加粗句就用标题。"""
    body = str(article.get("body") or "")
    # 队列里的正文是 HTML（<strong>），不是 Markdown（**），两种都要认
    bold_sentences = re.findall(r"<strong[^>]*>(.*?)</strong>", body, re.S)
    if not bold_sentences:
        bold_sentences = re.findall(r"<b[^>]*>(.*?)</b>", body, re.S)
    if not bold_sentences:
        bold_sentences = re.findall(r"\*\*(.+?)\*\*", body)
    title = _plain(article.get("title"), _max_title_chars())
    quote = _clean_quote(bold_sentences[0]) if bold_sentences else ""
    if len(quote) < 8:
        quote = title or "把复杂的事说清楚，本身就是一种能力。"
    quote = _clean_quote(quote)[:_max_title_chars()]
    caption = _plain(article.get("desc"), 100)
    tags = (
        "#AI副业 #副业避坑"
        if article.get("column") == "ai_sidebiz"
        else "#AI工具 #效率提升"
    )
    return {"quote": quote, "caption": caption, "tags": tags}


def format_copy(meta: dict[str, str]) -> str:
    """拼成可直接粘贴到公众号贴图配文区的纯文本。"""
    parts = [meta.get("quote", "").strip(), meta.get("caption", "").strip()]
    tags = meta.get("tags", "").strip()
    if tags:
        parts.append(tags)
    return "\n\n".join(p for p in parts if p)


def load_copy(article_id: str) -> dict[str, str] | None:
    """读已生成的文案；没有或损坏返回 None。

    旧文案的标题可能超过现在 20 字的上限：读取时顺手压短并落盘，
    不用等用户逐篇点「换一条」，历史贴图标题也立即合规。
    """
    path = COPY_DIR / f"{str(article_id).strip()}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not data.get("quote"):
            return None
        limit = _max_title_chars()
        if len(str(data["quote"])) > limit:
            data["quote"] = _clean_quote(str(data["quote"]))
            data["text"] = format_copy(data)
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data
    except Exception:  # noqa: BLE001 - 坏文件当没生成过
        return None


def generate_copy(article: dict[str, Any], force: bool = False) -> dict[str, str] | None:
    """给单篇稿件产出贴图文案，成功返回含 text 的字典。"""
    if not getattr(config, "USE_STICKER_COPY", True):
        return None
    article_id = str(article.get("id", "")).strip()
    if not article_id:
        return None

    if not force:
        existing = load_copy(article_id)
        if existing:
            return existing

    meta = _compose_ai(article) or _compose_fallback(article)
    # 最后一道兜底：任何路径产出的贴图标题都必须 ≤20 字（含标点）
    meta["quote"] = _clean_quote(meta.get("quote", ""))[:_max_title_chars()]
    meta["text"] = format_copy(meta)
    COPY_DIR.mkdir(parents=True, exist_ok=True)
    (COPY_DIR / f"{article_id}.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8"
    )
    print(f"[sticker_copy] {article_id} 金句：{meta['quote']}")
    return meta


if __name__ == "__main__":
    arguments = sys.argv[1:]
    if "--article" in arguments:
        index = arguments.index("--article")
        if index + 1 >= len(arguments):
            print("用法：python -m core.sticker_copy --article <稿件id>")
            raise SystemExit(1)
        from core.pipeline import find_article, load_queue

        article_id = arguments[index + 1]
        queue = load_queue()
        position = find_article(queue, article_id)
        if position == -1:
            print(f"没找到稿件 {article_id}")
            raise SystemExit(1)
        result = generate_copy(queue[position], force=True)
        print(result["text"] if result else "生成失败")
    else:
        print("用法：python -m core.sticker_copy --article <稿件id>")
