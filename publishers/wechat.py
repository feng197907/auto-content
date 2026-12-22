"""把稿件 HTML 转成公众号能保留样式的富文本。

关键背景：公众号编辑器**只保留内联 style**，会丢掉 <style> 标签、class 和
外部 CSS。所以「复制成品」如果只给纯文本，粘过去就只剩光秃秃的段落——
小标题的竖线、加粗、列表圆点全都没了。

这里把 h2/p/li 统一翻译成带 style 的 <p>/<section>，产出可以直接塞进
剪贴板 text/html 的片段，粘贴到公众号后台即所见即所得。

用法：
    from publishers.wechat import to_wechat_html, to_plain_text
    html = to_wechat_html(article["body"])
"""

from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser
from typing import Any

import config


def _strip_source_note(body: str) -> str:
    """输出前兜底删掉正文末尾的「信息来源/出处/原文链接」标注。

    放在排版层是为了覆盖老稿：队列里已通过的稿子正文里还留着来源行，
    不会重新走生成链。预览/复制/推草稿箱都过这里，一处改动三个出口生效。
    config.SHOW_SOURCE_NOTE=1 时保留（有合规需要时再开）。
    """
    if not body or getattr(config, "SHOW_SOURCE_NOTE", False):
        return body
    # 文末「信息来源 / 出处」整段删除。
    # 来源标注一律在正文末尾，所以从标题标签一路删到结尾即可——这样能覆盖
    # 模型各种写法：<h2>信息来源</h2>、<p>信息来源</p>、<p>信息来源：xxx</p>，
    # 以及后面拖着的「来源：... 原文链接：<a>...」_wrapper 嵌套段落。
    source_head = (
        r"<\s*(?:h[1-6]|p|div|section)[^>]*>\s*"
        r"(?:信息来源与声明|信息来源|原文出处|参考资料|来源|出处)"
        r"\s*(?:[：:][^<]*)?\s*</\s*(?:h[1-6]|p|div|section)\s*>"
    )
    cut = re.search(source_head, body, flags=re.S | re.I)
    if cut:
        # 只在命中位置靠后（全文 60% 之后）才当成文末来源，避免误删正文中间的引用
        if cut.start() >= len(body) * 0.6:
            body = body[: cut.start()].rstrip()
        else:
            # 靠前但确实是纯来源行：只删这一行 + 紧跟的链接段，不动正文
            body = re.sub(source_head + r"\s*(?:<p[^>]*>.*?</p>\s*){0,3}", "", body, count=1, flags=re.S | re.I)
    return body

# 正文 17px / 行高 1.95 / 字距 .4px —— 手机上升一档更好读，段落间距给足
H_STYLE = (
    "font-size:19px;font-weight:700;color:#111827;line-height:1.6;"
    "margin:30px 0 14px;padding-left:10px;border-left:3px solid #1d4ed8;"
)
# 小标题前的 01/02 序号：比标题小两号、只占颜色不占重量，起节奏作用
H_NUM_STYLE = (
    "color:#1d4ed8;font-size:14px;font-weight:700;"
    "letter-spacing:1px;margin-right:9px;"
)
P_STYLE = (
    "font-size:17px;line-height:1.95;color:#1f2937;letter-spacing:.4px;"
    "margin:0 0 20px;"
)
# 首段当导读：浅底卡片 + 深一点的字色，读者一眼知道这是全文提要
LEAD_STYLE = (
    "font-size:17px;line-height:1.9;color:#111827;letter-spacing:.4px;"
    "margin:0 0 26px;padding:16px 18px;background:#f6f8fb;border-radius:8px;"
)
# 悬挂缩进：换行后文字对齐到标记右侧，不会顶到圆点下面
LI_STYLE = (
    "font-size:17px;line-height:1.95;color:#1f2937;letter-spacing:.4px;"
    "margin:0 0 12px;padding-left:24px;text-indent:-24px;"
)
LI_MARK_STYLE = "color:#1d4ed8;font-weight:700;margin-right:8px;"
A_STYLE = "color:#1d4ed8;text-decoration:none;border-bottom:1px solid #bfdbfe;"
STRONG_STYLE = "color:#0f172a;font-weight:700;"
EM_STYLE = "font-style:italic;color:#334155;"
CODE_STYLE = (
    "background:#f3f4f6;border-radius:4px;padding:1px 5px;"
    "font-size:14px;color:#b91c1c;"
)
QUOTE_STYLE = (
    "margin:0 0 22px;padding:16px 18px;background:#f3f6fd;border-radius:8px;"
    "border-left:3px solid #1d4ed8;color:#334155;font-size:16px;line-height:1.9;"
)
# 引用块内部的段落：跟着引用块走，别再叠一层 17px 和 20px 的段距
QUOTE_P_STYLE = "font-size:16px;line-height:1.9;color:#334155;margin:0 0 8px;"
# 分隔线：公众号认 section 的 border，但通栏实线太硬，统一改成两端渐隐的渐变线。
# 先写一层纯色背景兜底——万一某个客户端不支持 linear-gradient，
# 退回一条浅灰细线，不会变成空白。

def _fade_line(color: str, solid: str) -> str:
    """生成一条「两端透明、中段浅灰」的渐变线样式。"""
    hex_ = color.lstrip("#")
    r, g, b = (int(hex_[i : i + 2], 16) for i in (0, 2, 4))
    clear = f"rgba({r},{g},{b},0)"
    return (
        f"background:{solid};"
        f"background:-webkit-linear-gradient(left,{clear} 0%,{color} 20%,"
        f"{color} 80%,{clear} 100%);"
        f"background:linear-gradient(to right,{clear} 0%,{color} 20%,"
        f"{color} 80%,{clear} 100%);"
    )


# 手动 <hr>：比自动线稍深一点点，作者特意写的地方应该看得出来
HR_STYLE = "margin:28px 0;height:1px;font-size:0;line-height:0;" + _fade_line("#dde3ec", "#eef1f6")
# 自动插在两节之间的那条：更淡，只做节奏，读者不该注意到它
DIV_STYLE = "margin:30px 0 0;height:1px;font-size:0;line-height:0;" + _fade_line("#e2e7f0", "#eef1f6")
IMG_STYLE = (
    "max-width:100%;height:auto;display:block;margin:6px auto 18px;"
    "border-radius:6px;"
)
# 命令块：公众号不支持 <pre> 的滚动/等宽继承，改成深色 section + 等宽字体 + <br> 换行
PRE_STYLE = (
    "margin:0 0 18px;padding:14px 16px;background:#0f172a;color:#e2e8f0;"
    "border-radius:8px;font-family:Consolas,Menlo,Monaco,monospace;"
    "font-size:13px;line-height:1.95;letter-spacing:0;word-break:break-all;"
)

_CLOSE_TAG = {
    "h1": "p",
    "h2": "p",
    "h3": "p",
    "h4": "p",
    "p": "p",
    "ul": "section",
    "ol": "section",
    "li": "p",
    "strong": "strong",
    "b": "strong",
    "em": "em",
    "i": "em",
    "a": "a",
    "code": "span",
    "pre": "section",
    "blockquote": "section",
}


class _Converter(HTMLParser):
    """把一段 HTML 重写成全内联样式版本。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.stack: list[str] = []
        self.in_pre = False
        self.quote_depth = 0
        self.seen_lead = False
        # ul/ol 各自计数，ol 要出真实序号，不能统一成圆点
        self.lists: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag in ("h1", "h2", "h3", "h4"):
            self.parts.append(f'<p style="{H_STYLE}">')
            self.stack.append("p")
        elif tag == "p":
            self.parts.append(f'<p style="{self._p_style()}">')
            self.stack.append("p")
        elif tag in ("ul", "ol"):
            self.parts.append('<section style="margin:0 0 20px;">')
            self.stack.append("section")
            self.lists.append({"kind": tag, "n": 0})
        elif tag == "li":
            # 不用 <ul><li>：公众号对列表标签的清洗规则不稳定，圆点会丢
            mark = self._next_mark()
            self.parts.append(
                f'<p style="{LI_STYLE}">'
                f'<span style="{LI_MARK_STYLE}">{mark}</span>'
            )
            self.stack.append("p")
        elif tag in ("strong", "b"):
            self.parts.append(f'<strong style="{STRONG_STYLE}">')
            self.stack.append("strong")
        elif tag in ("em", "i"):
            self.parts.append(f'<em style="{EM_STYLE}">')
            self.stack.append("em")
        elif tag == "a":
            href = (attr.get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                self.parts.append(f'<a href="{escape(href)}" style="{A_STYLE}">')
                self.stack.append("a")
            else:
                self.parts.append("<span>")
                self.stack.append("span")
        elif tag == "code":
            if self.in_pre:
                return  # pre 里已有等宽样式，code 只当容器
            self.parts.append(f'<span style="{CODE_STYLE}">')
            self.stack.append("span")
        elif tag == "pre":
            self.parts.append(f'<section style="{PRE_STYLE}">')
            self.stack.append("section")
            self.in_pre = True
        elif tag == "blockquote":
            self.parts.append(f'<section style="{QUOTE_STYLE}">')
            self.stack.append("section")
            self.quote_depth += 1
        elif tag == "hr":
            self.parts.append(f'<section style="{HR_STYLE}"></section>')
        elif tag == "img":
            # 以前这里直接把 img 当"外壳"丢掉，正文里的配图会整张消失
            src = (attr.get("src") or "").strip()
            if src:
                self.parts.append(f'<img src="{escape(src)}" style="{IMG_STYLE}">')
        elif tag == "br":
            self.parts.append("<br>")
        # 其余标签（div/section/span/font…）丢掉外壳，只保留里面的文字

    def _p_style(self) -> str:
        """段落样式分三种：引用块内、全文首段导读、普通段落。"""
        if self.quote_depth:
            return QUOTE_P_STYLE
        if not self.stack and not self.seen_lead:
            self.seen_lead = True
            return LEAD_STYLE
        return P_STYLE

    def _next_mark(self) -> str:
        """列表标记：有序列表出 1. 2. 3.，无序出圆点。"""
        if not self.lists:
            return "•"
        cur = self.lists[-1]
        if cur["kind"] == "ol":
            cur["n"] += 1
            return f'{cur["n"]}.'
        return "•"

    def handle_endtag(self, tag: str) -> None:
        if tag == "code" and self.in_pre:
            return  # pre 内的 code 没有单独开标签
        if tag == "pre":
            self.in_pre = False
        if tag == "blockquote" and self.quote_depth:
            self.quote_depth -= 1
        if tag in ("ul", "ol") and self.lists:
            self.lists.pop()
        close = _CLOSE_TAG.get(tag)
        if not close:
            return
        if self.stack and self.stack[-1] == close:
            self.parts.append(f"</{close}>")
            self.stack.pop()
            return
        # 标签嵌套不规范时，关到最近的同名块为止，避免产出错位 HTML
        if close in self.stack:
            while self.stack and self.stack[-1] != close:
                self.parts.append(f"</{self.stack.pop()}>")
            if self.stack:
                self.parts.append(f"</{close}>")
                self.stack.pop()

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self.in_pre:
            # 代码块靠 <br> 换行：公众号里 <pre> 的换行会被吃掉
            self.parts.append(escape(data, quote=False).replace("\n", "<br>"))
            return
        self.parts.append(escape(data, quote=False))

    def result(self) -> str:
        while self.stack:
            self.parts.append(f"</{self.stack.pop()}>")
        return "".join(self.parts)


def _wrap_plain_text(text: str) -> str:
    """老稿/纯文本：按空行切段，每段包一层 <p>。"""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    out = []
    for i, block in enumerate(blocks):
        lines = "<br>".join(escape(line, quote=False) for line in block.splitlines())
        style = LEAD_STYLE if i == 0 else P_STYLE
        out.append(f'<p style="{style}">{lines}</p>')
    return "".join(out)


# 小标题已自带序号的几种写法：1. / 一、 / 第一点 / （1）
_HEAD_OPEN = f'<p style="{H_STYLE}">'
_NUM_PREFIX_RE = re.compile(
    r"^\s*(?:[0-9]{1,2}\s*[.、:：)）]|[0-9]{1,2}\s+"
    r"|[（(]\s*[0-9一二三四五六七八九十]{1,3}\s*[)）]"
    r"|[一二三四五六七八九十]{1,3}\s*[、.．]|第[一二三四五六七八九十]{1,3}[点节步])"
)


def _add_section_dividers(html: str) -> str:
    """相邻两节之间插一条极淡的分隔线，长文读起来才有换气的地方。

    只在「第 2 节及以后」的小标题前插：第 1 节前面紧跟导读卡片，
    再加一根线会把开头切碎。`.env` 里 WECHAT_SECTION_DIVIDER=0 可关掉。
    """
    if _HEAD_OPEN not in html:
        return html
    segments = html.split(_HEAD_OPEN)
    if len(segments) <= 2:
        return html
    out = [segments[0]]
    for i, seg in enumerate(segments[1:], start=1):
        if i > 1:
            out.append(f'<section style="{DIV_STYLE}"></section>')
        out.append(_HEAD_OPEN + seg)
    return "".join(out)


def _add_heading_numbers(html: str) -> str:
    """给小标题加 01/02 序号。

    标题自己已经写了「1.」「一、」这类序号的就不再叠一层，否则会出现
    「01 1. 培训与陪伴」。只改样式不改文字，撤销时删掉这个函数即可。
    """
    if _HEAD_OPEN not in html:
        return html
    segments = html.split(_HEAD_OPEN)
    out = [segments[0]]
    n = 0
    for seg in segments[1:]:
        head = re.sub(r"<[^>]+>", "", seg[:40])
        if _NUM_PREFIX_RE.match(head):
            out.append(_HEAD_OPEN + seg)
            continue
        n += 1
        out.append(f'{_HEAD_OPEN}<span style="{H_NUM_STYLE}">{n:02d}</span>{seg}')
    return "".join(out)


def to_wechat_html(body: str) -> str:
    """稿件正文 → 公众号可直接粘贴的富文本片段。"""
    if not body or not body.strip():
        return ""

    body = _strip_source_note(body)
    raw = body.strip()
    if "<" not in raw:
        return _wrap_plain_text(raw)

    parser = _Converter()
    parser.feed(raw)
    parser.close()
    html = parser.result()

    # 清掉空段落（AI 有时会留下空 <p>，粘过去会出现大段空隙）
    html = re.sub(
        r'<p style="[^"]*">(?:\s|&nbsp;|<br>)*</p>',
        "",
        html,
    )
    html = html.strip()

    import config

    # 相邻两节之间插一条极淡的分隔线（WECHAT_SECTION_DIVIDER=0 可关）
    if getattr(config, "WECHAT_SECTION_DIVIDER", True):
        html = _add_section_dividers(html)

    # 小标题加 01/02 序号（已有序号的不重复加）
    html = _add_heading_numbers(html)

    # 可选增强：裸文本包 <span leaf="">（config.WECHAT_LEAF_WRAP 打开才生效）
    if getattr(config, "WECHAT_LEAF_WRAP", False):
        html = wrap_leaf(html)
    return html


# ---------------------------------------------------------------------------
# 多平台适配：「一份母版 → 各平台不同档位」的轻量版。
#
# 为什么不做 AI 按平台改写正文：那会改变已经人工审过的内容，且每次复制都调 AI，
# 慢又贵；真正需要区分的其实只有两件事——正文样式的兼容档位、标题的字数区间。
# 所以这里做的是「格式适配 + 标题建议」，正文内容一个字不改，换标题仍走原来的
# AI 流程（用户已验证过）。以后若要按平台 AI 改写标题，再在 /retitle 注入字数即可。
#
# 档位说明：
#   full   公众号——导读卡片、渐隐线、01/02 序号全保留（已实测可粘贴）。
#   simple 头条号/百家号——这两个平台对渐变和卡片底色清洗不稳定，去掉装饰，
#          只留小标题竖线、加粗、分段这些稳的结构，粘贴不易乱。
# ---------------------------------------------------------------------------
PLATFORM_PROFILES: dict[str, dict[str, Any]] = {
    "公众号": {
        "desc": "完整样式（导读卡片、渐隐分隔线、小标题序号）",
        "title_words": (12, 20),
        "level": "full",
    },
    "头条号": {
        "desc": "简洁档（去装饰，兼容性优先）",
        "title_words": (18, 30),
        "level": "simple",
    },
    "百家号": {
        "desc": "简洁档（去装饰，兼容性优先）",
        "title_words": (16, 28),
        "level": "simple",
    },
}
DEFAULT_PLATFORM = "公众号"


def platform_list() -> list[str]:
    """前端下拉框用的平台列表。"""
    return list(PLATFORM_PROFILES)


def normalize_platform(name: str | None) -> str:
    """未知/空平台一律回落到公众号，保证老流程不变。"""
    return name if name in PLATFORM_PROFILES else DEFAULT_PLATFORM


def platform_meta(platform: str | None) -> dict[str, Any]:
    p = normalize_platform(platform)
    lo, hi = PLATFORM_PROFILES[p]["title_words"]
    return {
        "name": p,
        "desc": PLATFORM_PROFILES[p]["desc"],
        "title_min": lo,
        "title_max": hi,
        "title_hint": f"建议 {lo}-{hi} 字",
    }


def _simplify_html(html: str) -> str:
    """把公众号完整档降级成头条/百家号稳妥档：只去装饰，不动文字。"""
    # 1. 渐隐分隔线（HR_STYLE / DIV_STYLE 都是带 linear-gradient 的空 section）
    html = re.sub(r'<section style="[^"]*linear-gradient[^"]*"></section>', "", html)
    # 2. 导读卡片底色 → 普通段落，去掉"卡片感"
    html = html.replace(LEAD_STYLE, P_STYLE)
    # 3. 小标题前的 01/02 序号（换平台后序号意义不大，且可能被清洗成乱码）
    html = re.sub(
        r'<span style="' + re.escape(H_NUM_STYLE) + r'">\d{2}</span>', "", html
    )
    # 4. 引用块底色 → 保留左边框和文字，去掉背景（部分客户端会把浅底渲染成色块）
    html = html.replace(QUOTE_STYLE, QUOTE_STYLE.replace("background:#f3f6fd;", ""))
    return html


def to_platform_html(body: str, platform: str | None) -> str:
    """按平台输出正文富文本。公众号=原样，头条/百家=简洁档。"""
    html = to_wechat_html(body)
    p = normalize_platform(platform)
    if PLATFORM_PROFILES[p]["level"] == "simple":
        html = _simplify_html(html)
    return html


def title_advice(title: str, platform: str | None) -> dict[str, Any]:
    """当前标题在目标平台的字数是否合适（只提示，不改标题）。"""
    meta = platform_meta(platform)
    n = len(re.sub(r"\s", "", title or ""))
    lo, hi = meta["title_min"], meta["title_max"]
    if n < lo:
        verdict = "偏短"
    elif n > hi:
        verdict = "偏长"
    else:
        verdict = "合适"
    return {"chars": n, "verdict": verdict, "hint": meta["title_hint"]}


# ---------------------------------------------------------------------------
# 排版校验：公众号会过滤哪些东西，这里逐条查一遍
#
# 参考 isjiamu/gzh-design-skill 的做法：公众号编辑器会丢弃 <style>、class、
# grid/position/flex 这类 CSS，只保留写在标签上的内联 style。以前是"粘完用
# 肉眼检查"，现在把检查前置到页面里，不合格直接标出来。
# ---------------------------------------------------------------------------

# 出现即判 error：粘过去这些内容一定消失，甚至带坏整段排版
BLOCKED_TAGS = {
    "style": "公众号整段丢弃 <style>，样式必须写在标签的 style=\"\" 里",
    "script": "脚本会被过滤",
    "iframe": "iframe 会被过滤，视频要用公众号自带的视频组件",
    "link": "外链 CSS 会被丢弃",
    "meta": "meta 会被丢弃",
    "form": "表单元素会被过滤",
    "input": "表单元素会被过滤",
    "button": "按钮会被过滤，改成普通段落",
    "video": "video 标签会被过滤，视频要用公众号视频组件",
    "audio": "audio 标签会被过滤",
}

# 能用但不稳：判 warn，粘过去大概率还行，但可能被清洗
RISKY_TAGS = {
    "div": "公众号对 <div> 的清洗不稳定，建议改用 <section>",
    "table": "表格粘过去容易变形，建议改成列表或截图",
}

# 这些 CSS 属性公众号会过滤掉，写了等于没写
BLOCKED_CSS = (
    "position:fixed",
    "position: fixed",
    "position:absolute",
    "position: absolute",
    "display:grid",
    "display: grid",
    "display:flex",
    "display: flex",
    "float:",
    "z-index",
)

_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)([^>]*?)(/?)>")
_VOID_TAGS = {"br", "img", "hr", "input", "meta", "link", "source", "area", "col"}


def _attrs_of(raw: str) -> dict[str, str]:
    """把标签里的属性粗解析成 dict，只用于检查，不追求完备。"""
    found: dict[str, str] = {}
    for m in re.finditer(r'([a-zA-Z_:][-\w:.]*)\s*=\s*"([^"]*)"', raw):
        found[m.group(1).lower()] = m.group(2)
    return found


def validate_html(html: str) -> list[dict[str, str]]:
    """检查富文本片段能不能安全粘进公众号。

    返回问题清单，每条 {level, code, message, sample}。
    level=error 表示粘过去一定掉格式，warn 表示可能被清洗。
    """
    issues: list[dict[str, str]] = []

    def add(level: str, code: str, message: str, sample: str = "") -> None:
        issues.append({
            "level": level,
            "code": code,
            "message": message,
            "sample": sample[:60],
        })

    if not html or not html.strip():
        add("error", "empty", "内容为空，没有可粘贴的正文")
        return issues

    if "<" not in html:
        add("warn", "no-html", "内容是纯文本，粘贴后没有任何排版")
        return issues

    # 1) 标签黑名单 / 风险标签
    stack: list[str] = []
    unbalanced: list[str] = []
    for m in _TAG_RE.finditer(html):
        closing, tag, raw_attrs, self_close = m.group(1), m.group(2).lower(), m.group(3), m.group(4)
        if tag in BLOCKED_TAGS and not closing:
            add("error", f"blocked-tag-{tag}", BLOCKED_TAGS[tag], m.group(0))
        if tag in RISKY_TAGS and not closing:
            add("warn", f"risky-tag-{tag}", RISKY_TAGS[tag], m.group(0))

        if tag in _VOID_TAGS or self_close:
            continue
        if closing:
            if stack and stack[-1] == tag:
                stack.pop()
            elif tag in stack:
                # 关到最近的同名标签，中间那些就漏关了
                while stack and stack[-1] != tag:
                    unbalanced.append(stack.pop())
                if stack:
                    stack.pop()
            else:
                unbalanced.append(f"</{tag}>")
        else:
            stack.append(tag)
    unbalanced.extend(stack)
    if unbalanced:
        add(
            "error",
            "unbalanced",
            f"标签不配平，粘过去可能整段错位：{', '.join(sorted(set(unbalanced))[:4])}",
        )

    # 2) 内联样式：p 没有 style 就是白排版
    for m in re.finditer(r"<p(\s[^>]*)?>", html):
        attrs = _attrs_of(m.group(1) or "")
        if not attrs.get("style"):
            add("error", "p-no-style", "有段落没写内联 style，粘过去会变成无样式纯文本", m.group(0))
            break

    # 3) class / id 依赖外部样式，公众号直接丢
    if ' class="' in html:
        add("error", "class-attr", "存在 class 属性，公众号会丢弃，样式必须写在 style 里")
    if ' id="' in html:
        add("warn", "id-attr", "存在 id 属性，公众号会丢弃（不影响排版）")

    # 4) 会被过滤的 CSS
    style_text = " ".join(re.findall(r'style="([^"]*)"', html)).replace(" ", "").lower()
    hits = [css for css in BLOCKED_CSS if css.replace(" ", "") in style_text]
    if hits:
        add("warn", "blocked-css", f"使用了公众号会过滤的 CSS：{', '.join(hits[:3])}")

    # 5) 图片必须是 https，http 图片在公众号里可能不显示
    for m in re.finditer(r'<img[^>]*src="([^"]*)"', html):
        if not m.group(1).startswith("https://"):
            add("warn", "img-not-https", "图片不是 https 地址，公众号里可能加载不出来", m.group(1))
            break

    # 6) 空段落（粘过去会出现大段空白）
    if re.search(r"<p[^>]*>(?:\s|&nbsp;|<br>)*</p>", html):
        add("warn", "empty-p", "存在空段落，粘过去会出现多余空隙")

    return issues


def validate_source(body: str) -> list[dict[str, str]]:
    """检查原始正文里有没有「转换时会被丢掉」的东西。

    validate_html 查的是转换产物（一定是干净的），查不出源头的样式丢失。
    常见情况：从别的公众号/网页复制一段富文本粘进 textarea，带着 <style>
    和 class，转换器会把它们整段丢掉并统一改写——内容是保住了，但原作者
    的配色、字号、卡片样式全没了。这种该提前告诉人。
    """
    issues: list[dict[str, str]] = []
    if not body:
        return issues

    if re.search(r"<style[\s>]", body, re.I):
        issues.append({
            "level": "warn",
            "code": "src-style-tag",
            "message": "正文里带 <style> 标签，转换时会被丢弃，样式将统一改写成本站样式",
            "sample": "<style>",
        })
    if re.search(r'class\s*=', body, re.I):
        issues.append({
            "level": "warn",
            "code": "src-class",
            "message": "正文里带 class 属性，公众号不认，转换后这些类对应的样式会丢失",
            "sample": "class=",
        })
    if re.search(r"<div[\s>]", body, re.I):
        issues.append({
            "level": "warn",
            "code": "src-div",
            "message": "正文用了 <div> 布局，会被改写成 <section>，复杂卡片布局可能变形",
            "sample": "<div>",
        })
    return issues


def summarize_issues(issues: list[dict[str, str]]) -> dict[str, Any]:
    """把问题清单压成前端好用的计数。"""
    errors = sum(1 for i in issues if i["level"] == "error")
    warns = sum(1 for i in issues if i["level"] == "warn")
    return {"errors": errors, "warns": warns, "issues": issues}


class _LeafWrapper(HTMLParser):
    """把裸文本包进 <span leaf="">，公众号对裸文本的样式继承不稳定。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.in_pre = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = "".join(
            f' {k}="{escape(v or "", quote=True)}"' for k, v in attrs
        )
        self.parts.append(f"<{tag}{attr}>")
        if tag == "pre":
            self.in_pre = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = "".join(
            f' {k}="{escape(v or "", quote=True)}"' for k, v in attrs
        )
        self.parts.append(f"<{tag}{attr}>")

    def handle_endtag(self, tag: str) -> None:
        self.parts.append(f"</{tag}>")
        if tag == "pre":
            self.in_pre = False

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self.in_pre or not data.strip():
            # 代码块里的空白有语义，不包；纯空白也不包
            self.parts.append(escape(data, quote=False))
            return
        self.parts.append(f'<span leaf="">{escape(data, quote=False)}</span>')


def wrap_leaf(html: str) -> str:
    """给裸文本加 <span leaf=""> 包裹（可选增强，默认不开）。"""
    if not html:
        return ""
    parser = _LeafWrapper()
    parser.feed(html)
    parser.close()
    return "".join(parser.parts)


def to_plain_text(body: str) -> str:
    """正文 → 纯文本（复制到不认格式的平台时用）。"""
    if not body:
        return ""
    body = _strip_source_note(body)
    text = re.sub(r"<br\s*/?>", "\n", body)
    text = re.sub(r"</(p|h1|h2|h3|h4|li|blockquote|div|section)>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)
