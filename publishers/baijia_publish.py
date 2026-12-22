"""百家号自动存草稿（不发布）：Playwright UI 自动化填稿 + 点「存草稿」。

能做什么、不能做什么（2026-11 核实）：
  能：持久化 profile 记住登录态；打开百家号编辑页、关弹窗、填标题、贴正文、
      选封面、点「存草稿」。全程模拟真人操作，不调用任何未公开 HTTP 接口。
  不能：无人值守点「发布」——百家号对个人无官方发布 API，且自动化触碰发布
        会稳定触发滑块人机验证。滑块不该也不必绕过，最后发表留给人。

为什么走 UI 而不是像头条那样调内部接口（2026-11 调研）：
  头条发布接口靠页面 SDK 签名，借签名可全自动；百家号风控更严，发布接口逆向
  维护成本高且发布必触发滑块。存草稿阶段用 UI 模拟填表最稳——多个公开 Skill
  （dvcrn/baijiahao-publish、acedatacloud/baijiahao）都是这条路。

正文渲染：复用 toutiao_render 的裸 HTML（P/H3/STRONG/UL/LI/BLOCKQUOTE/PRE，
零内联样式）——两个平台的富文本编辑器都认这套结构，且都不吃公众号那套内联样式。
外链图无凭据会被渲染器丢弃，避免热链失败；封面走本地文件选择。

前置条件（缺哪个报哪个）：
  1. 服务器装好 Playwright + Chromium（同头条，装一次两个平台共用）。
  2. 首次扫码登录：点「百家号登录」，用百度 App 扫码，登录态写进独立 profile。
  3. 稿件已审核通过、有标题和正文；头图可选。

用法：
    from publishers.baijia_publish import BaijiaPublisher
    pub = BaijiaPublisher()
    pub.start_login()        # 扫码登录（后台线程）
    pub.save_draft(article)  # 存草稿，返回 {ok, draft_url, message}
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import config
from publishers import toutiao_render

from core.paths import ROOT  # noqa: E402

# ---- 百家号常量：前端改版时只改这里 ----
BJ_BASE = "https://baijiahao.baidu.com"
EDIT_URL = f"{BJ_BASE}/builder/rc/edit?type=news&is_from_cms=1"
HOME_URL = f"{BJ_BASE}/builder/rc/home"
# 实测：未登录访问编辑页会落到这个登录页。短信登录直接打它，避免 EDIT_URL 的 load 超时。
LOGIN_URL = f"{BJ_BASE}/builder/theme/bjh/login"
PROFILE_DIR = ROOT / "data" / "baijia_profile"
STATE_FILE = ROOT / "data" / "baijia_state.json"
QR_FILE = ROOT / "data" / "baijia_qr.png"
# 本地登录导出的明文登录态（storage_state），跨平台注入，绕开 Windows DPAPI 加密
COOKIES_FILE = ROOT / "data" / "baijia_cookies.json"
# 命中任一即认为「携带登录凭据」；真正有效性以 verify=True 的浏览器实测为准
LOGIN_COOKIE_NAMES = {"BDUSS", "STOKEN", "PTOKEN", "bjhStoken"}

# 登录任务状态（进程内）
login_state: dict[str, Any] = {"status": "idle", "message": "", "qr": False, "at": 0}

# 短信验证码登录：前端提交的手机号/验证码（worker 线程轮询捡取）
sms_state: dict[str, str] = {"phone": "", "code": ""}

# 标题输入框候选（百家号前端改版时按实测补在这里）
TITLE_SELECTORS = [
    "input[placeholder*='标题']",
    "textarea[placeholder*='标题']",
    ".title-input input",
    "#title",
    "input[name='title']",
]
# 正文编辑器候选（contenteditable 富文本区）
BODY_SELECTORS = [
    ".ql-editor[contenteditable='true']",   # quill
    "[contenteditable='true'].editor",
    ".editor-content [contenteditable='true']",
    "div[contenteditable='true']",
]
# 常见弹窗关闭按钮（登录后首访的引导/广告弹窗）
POPUP_CLOSE_SELECTORS = [
    "button:has-text('知道了')",
    "button:has-text('关闭')",
    ".modal-close",
    "[class*='close']:has-text('×')",
]


class BaijiaError(RuntimeError):
    """百家号操作失败，消息已经翻成人话。"""


# 登录态实测缓存：state.json 的 logged_in 会撒谎（profile 里没登录 cookie
# 却仍写 true），存草稿时才发现失效。改为实测 + 5 分钟缓存。
_verify_cache: dict[str, Any] = {"at": 0, "result": False}
_verify_lock = threading.Lock()
_VERIFY_TTL = 300


def _has_login_cookie() -> bool:
    """轻量检查：cookie 文件里有没有登录凭据。只读文件，绝不开浏览器。"""
    if COOKIES_FILE.exists():
        try:
            data = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
            names = {str(c.get("name", "")) for c in data.get("cookies", [])}
            if LOGIN_COOKIE_NAMES & names:
                return True
        except Exception:
            pass
    ck = PROFILE_DIR / "Default" / "Network" / "Cookies"
    if ck.exists():
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{ck}?mode=ro", uri=True)
            names = {r[0] for r in con.execute("select name from cookies").fetchall()}
            con.close()
            if LOGIN_COOKIE_NAMES & names:
                return True
        except Exception:
            pass
    return False


def configured(verify: bool = False) -> bool:
    """登录态检查。verify=False（默认）毫秒级，verify=True 才开浏览器实测。

    页面渲染 / 状态轮询只能走默认分支，否则服务重启后首次访问会同步开浏览器，
    把 CPU 打满并触发 nginx 504。真正核验放到存草稿后台线程（verify=True）。
    """
    if not playwright_ready():
        return False
    if not verify:
        return _has_login_cookie()
    now = int(time.time())
    if now - _verify_cache["at"] < _VERIFY_TTL:
        return _verify_cache["result"]
    with _verify_lock:
        now = int(time.time())
        if now - _verify_cache["at"] < _VERIFY_TTL:
            return _verify_cache["result"]
        logged = False
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                pub = BaijiaPublisher()
                ctx = pub._launch(pw)
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(EDIT_URL, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1500)
                    url = page.url
                    logged = ("passport" not in url and "/login" not in url
                              and "theme/bjh" not in url)
                finally:
                    ctx.close()
        except Exception:  # noqa: BLE001
            logged = False
        _verify_cache.update({"at": now, "result": logged})
        _save_state({"logged_in": logged})
        return logged


def clear_verify_cache() -> None:
    """登录态变更后手动清缓存。"""
    _verify_cache.update({"at": 0, "result": False})


def _inject_cookies(ctx: Any, cookies_file: Path) -> None:
    """把本地导出的 storage_state cookie 注入浏览器上下文（跨平台迁移登录态）。"""
    if not cookies_file.exists():
        return
    try:
        import json as _json

        data = _json.loads(cookies_file.read_text(encoding="utf-8"))
        cookies = data.get("cookies", []) if isinstance(data, dict) else []
        if not cookies:
            return
        plain = []
        for c in cookies:
            domain = str(c.get("domain", "")).lstrip(".")
            path = c.get("path", "/") or "/"
            if not domain or not c.get("name"):
                continue
            # add_cookies 要求 url/domain 二选一，不能同时给（同时给会静默失败）
            item = {
                "name": c.get("name", ""),
                "value": c.get("value", ""),
                "domain": domain,
                "path": path,
            }
            if c.get("expires") is not None and c.get("expires", -1) > 0:
                item["expires"] = c["expires"]
            if c.get("httpOnly") is not None:
                item["httpOnly"] = bool(c["httpOnly"])
            if c.get("secure") is not None:
                item["secure"] = bool(c["secure"])
            if c.get("sameSite"):
                ss = str(c["sameSite"]).lower()
                if ss in ("lax", "strict", "none"):
                    item["sameSite"] = ss.capitalize() if ss != "none" else "None"
            plain.append(item)
        if plain:
            ctx.add_cookies(plain)
    except Exception:  # noqa: BLE001
        pass


def playwright_ready() -> bool:
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


def _load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(patch: dict[str, Any]) -> dict[str, Any]:
    state = _load_state()
    state.update(patch)
    state["checked_at"] = int(time.time())
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return state


class BaijiaPublisher:
    """持有浏览器会话的百家号发布器。按需开关浏览器，profile 复用登录态。"""

    def __init__(self, headless: bool | None = None) -> None:
        self.headless = config.TOUTIAO_HEADLESS if headless is None else headless

    def _launch(self, pw: Any) -> Any:
        """有完整 storage_state 就用 new_context（cookie + localStorage 一起还原）。

        2026-11-24 实测：百家号的 edit-token / BMAP_SECKEY 等风控 token 在
        localStorage，只注入 cookie 仍跳 theme/bjh/login；完整 storage_state
        能正常进编辑页。launch_persistent_context 不支持 storage_state。
        """
        launch_kwargs: dict[str, Any] = {
            "headless": self.headless,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if getattr(config, "BROWSER_EXECUTABLE_PATH", ""):
            launch_kwargs["executable_path"] = config.BROWSER_EXECUTABLE_PATH

        if COOKIES_FILE.exists():
            browser = pw.chromium.launch(**launch_kwargs)
            return browser.new_context(
                storage_state=str(COOKIES_FILE),
                viewport={"width": 1440, "height": 960},
            )

        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        return pw.chromium.launch_persistent_context(
            **launch_kwargs,
            user_data_dir=str(PROFILE_DIR),
            viewport={"width": 1440, "height": 960},
        )

    def check_login(self) -> bool:
        if not playwright_ready():
            return False
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                ctx = self._launch(pw)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(EDIT_URL, timeout=30000)
                page.wait_for_timeout(2500)
                url = page.url
                # 被踢到百度登录页说明未登录
                logged = "passport" not in url and "/login" not in url
                ctx.close()
            _save_state({"logged_in": logged})
            return logged
        except Exception as exc:  # noqa: BLE001
            raise BaijiaError(f"检查登录态失败：{exc}") from exc

    def start_login(self) -> None:
        """后台生成登录二维码，用户用百度 App 扫，轮询写登录态。"""
        if not playwright_ready():
            raise BaijiaError(
                "服务器还没装 Playwright。执行 pip install playwright 和 playwright install chromium"
            )
        if configured(verify=True):
            return
        global login_state
        login_state = {"status": "waiting", "message": "正在打开登录页…", "qr": False, "at": int(time.time())}
        import threading

        threading.Thread(target=self._login_worker, daemon=True).start()

    # 登录二维码候选节点（百家号前端改版时按实测补这里）
    _QR_SELECTORS = (
        "iframe[src*='passport'], img[src*='qrcode'], "
        ".login-qrcode img, canvas[class*='qr'], [class*='qrcode'] img"
    )
    # 未登录时百家号编辑页会落到「百度内容创作经营平台」落地页，要先点登录按钮
    _LOGIN_ENTRY_SELECTORS = (
        "button:has-text('登录')", "a:has-text('登录')",
        "text=登录", ".login-btn", "[class*='login']:has-text('登录')",
    )
    _QR_REFRESH_SEC = 20

    # ---- 短信验证码登录选择器（百家号未拿到实测 input，按文字/占位符多候选兜底）----
    # 实测登录页：/builder/theme/bjh/login，按钮含「登录/注册百家号」「发送验证码」
    SMS_LOGIN_ENTRY_SELECTORS = (
        'button:has-text("登录/注册百家号")',
        'button:has-text("立即登录")',
        'text=登录/注册百家号',
        'button:has-text("登录")',
        '[class*="login"]:has-text("登录")',
    )
    SMS_PHONE_SELECTORS = (
        'input[placeholder*="手机号"]',
        'input[placeholder*="手机"]',
        'input[type="tel"]:visible',
        'input[autocomplete="tel"]',
        # 百度 passport 常见类名 / 无名输入框，点入口后展开的表单
        'input[name="phone"]', 'input[name="mobile"]', 'input[name="phoneNumber"]',
        'input[class*="phone"]', 'input[class*="mobile"]',
    )
    SMS_CODE_SELECTORS = (
        'input[placeholder*="验证码"]',
        'input[maxlength="6"]:visible',
    )
    SMS_SEND_BTN_SELECTORS = (
        # 头条踩过的坑：这类按钮可能是 div[role=button] 而非 <button>，加不限标签的兜底
        'text=发送验证码',
        'text=获取验证码',
        'button:has-text("发送验证码")',
        'button:has-text("获取验证码")',
    )
    SMS_SUBMIT_BTN_SELECTORS = (
        'button:has-text("登录/注册百家号"):not([disabled])',
        'button:has-text("登录")',
    )

    def _capture_qr(self, page: Any) -> None:
        global login_state
        qr = page.locator(self._QR_SELECTORS)
        try:
            qr.first.wait_for(state="visible", timeout=8000)
            qr.first.screenshot(path=str(QR_FILE))
        except Exception:
            page.screenshot(path=str(QR_FILE))
        login_state["qr_at"] = int(time.time())

    def _enter_login(self, page: Any) -> None:
        """从落地页进入登录页：先点「登录」按钮，等二维码出现。"""
        page.goto(EDIT_URL, timeout=30000)
        page.wait_for_timeout(2500)
        # 落地页或登录浮层里找登录入口；已经出了二维码就跳过
        if page.locator(self._QR_SELECTORS).count() == 0:
            for sel in self._LOGIN_ENTRY_SELECTORS:
                try:
                    btn = page.locator(sel).first
                    btn.wait_for(state="visible", timeout=2000)
                    btn.click(timeout=3000)
                    page.wait_for_timeout(2500)
                    break
                except Exception:
                    continue
        page.wait_for_timeout(1500)

    def _login_worker(self) -> None:
        global login_state
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                ctx = self._launch(pw)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                self._enter_login(page)
                login_state = {
                    "status": "waiting", "message": "请用百度 App 扫码登录（二维码会自动刷新）",
                    "qr": True, "at": int(time.time()),
                }
                self._capture_qr(page)
                deadline = time.time() + 480
                logged = False
                last_qr = time.time()
                while time.time() < deadline:
                    page.wait_for_timeout(2000)
                    url = page.url
                    # 登录成功后回到编辑页、URL 不再含 passport/login
                    if "passport" not in url and "/login" not in url:
                        if page.locator("div[contenteditable='true']").count() > 0:
                            logged = True
                            break
                    if login_state.get("status") == "cancelled":
                        break
                    if time.time() - last_qr >= self._QR_REFRESH_SEC:
                        try:
                            self._capture_qr(page)
                            last_qr = time.time()
                        except Exception:
                            pass
                ctx.close()

            if logged:
                _save_state({"logged_in": True})
                login_state = {
                    "status": "success", "message": "登录成功，登录态已保存",
                    "qr": False, "at": int(time.time()),
                }
            else:
                login_state = {
                    "status": "timeout", "message": "扫码超时，请重新发起登录",
                    "qr": False, "at": int(time.time()),
                }
        except Exception as exc:  # noqa: BLE001
            login_state = {
                "status": "error", "message": f"登录失败：{exc}",
                "qr": False, "at": int(time.time()),
            }

    # ---- 短信验证码登录（两步式）----
    @staticmethod
    def _sms_send_feedback(page: Any) -> str:
        """点「发送验证码」后读页面反馈；返回人话错误，'' 表示看起来真发了。

        遍历所有 frame（百家号表单常在 iframe 里），只看 toast/错误提示类元素
        和 body 可见文本，避免把「验证码登录」等正常文案误判为失败。
        """
        page.wait_for_timeout(2500)
        texts: list[str] = []
        for frame in BaijiaPublisher._all_frames(page):
            for sel in ('[class*="toast"]', '[class*="Toast"]', '[role="alert"]',
                        '.error-tip', '[class*="error-msg"]', '[class*="ant-message"]'):
                try:
                    for loc in frame.locator(sel).all()[:6]:
                        if not loc.is_visible():
                            continue
                        t = (loc.inner_text() or "").strip()
                        if t and len(t) <= 100:
                            texts.append(t)
                except Exception:
                    continue
        try:
            body = page.locator("body").inner_text(timeout=2000) or ""
            texts.append(body[:600])
        except Exception:
            pass
        joined = " | ".join(texts)
        for word in ("未注册", "尚未注册", "手机号不存在", "号码不存在", "发送失败",
                     "获取验证码失败", "操作过于频繁", "操作太频繁", "号码有误",
                     "手机号有误", "请完成安全验证", "请完成滑块", "账号不存在"):
            if word in joined:
                return "平台没真发出短信：页面提示「%s」。请确认是百度注册手机号或稍后再试" % word
        return ""

    def send_code(self, phone: str) -> None:
        """第一步：打开登录页 → 填手机号 → 点「发送验证码」，后台会话等待提交。"""
        global login_state, sms_state
        if not playwright_ready():
            raise BaijiaError("服务器还没装 Playwright，无法自动登录")
        phone = (phone or "").strip()
        if not (phone.isdigit() and len(phone) == 11):
            raise BaijiaError("请输入 11 位手机号")
        if login_state.get("status") in ("sending", "code_sent", "verifying"):
            raise BaijiaError("登录正在进行中，请稍候或刷新页面查看进度")
        if configured(verify=True):
            raise BaijiaError("百家号已登录，无需重新发码")
        sms_state = {"phone": phone, "code": ""}
        login_state = {
            "status": "sending", "message": "正在打开登录页…",
            "qr": False, "at": int(time.time()),
        }
        import threading

        threading.Thread(target=self._sms_login_worker, daemon=True).start()

    def submit_code(self, code: str) -> None:
        """第二步：把短信验证码交给后台 worker。"""
        global login_state
        if login_state.get("status") != "code_sent":
            raise BaijiaError("当前不是等待验证码状态，请先点「发送验证码」")
        code = (code or "").strip()
        if not (code.isdigit() and 4 <= len(code) <= 8):
            raise BaijiaError("验证码应为 4-8 位数字")
        sms_state["code"] = code
        login_state = {
            "status": "verifying", "message": "正在提交验证码…",
            "qr": False, "at": int(time.time()),
        }

    def _sms_login_worker(self) -> None:
        """后台线程：一个浏览器会话内完成 填手机号→发码→等待→填验证码→登录。"""
        global login_state
        pw_ctx: Any = None
        browser_ctx: Any = None
        try:
            from playwright.sync_api import sync_playwright

            login_state = {"status": "sending", "message": "正在启动浏览器…", "qr": False, "at": int(time.time())}
            pw_ctx = sync_playwright().start()
            browser_ctx = self._launch(pw_ctx)
            page = browser_ctx.pages[0] if browser_ctx.pages else browser_ctx.new_page()
            login_state = {"status": "sending", "message": "正在打开百家号登录页…", "qr": False, "at": int(time.time())}
            # 直接打登录页；domcontentloaded 避免 EDIT_URL 的 load 事件超时
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
            # 不靠固定 sleep：轮询等手机号框出现，元素一出来立刻操作。
            phone_input = self._wait_first(page, self.SMS_PHONE_SELECTORS, 12000)

            if not phone_input:
                # 没出表单：要么已登录，要么落地页要先点登录入口
                if "login" not in page.url and "passport" not in page.url and "theme/bjh" not in page.url:
                    _save_state({"logged_in": True})
                    login_state = {
                        "status": "success", "message": "百家号已登录（无需验证码）",
                        "qr": False, "at": int(time.time()),
                    }
                    return
                # 点「登录/注册百家号」展开表单；入口可能在 iframe，用 _wait_first 找
                entry = self._wait_first(page, self.SMS_LOGIN_ENTRY_SELECTORS, 3000)
                if entry:
                    try:
                        entry.click(timeout=4000)
                    except Exception:
                        pass
                phone_input = self._wait_first(page, self.SMS_PHONE_SELECTORS, 10000)

            if not phone_input:
                raise BaijiaError(
                    "没找到手机号输入框（页面未渲染完或改版）." + self._page_diag(page)
                )
            login_state = {"status": "sending", "message": "正在填手机号、点发送验证码…", "qr": False, "at": int(time.time())}
            phone_input.fill(sms_state["phone"])
            page.wait_for_timeout(300)

            send_btn = self._wait_first(page, self.SMS_SEND_BTN_SELECTORS, 8000)
            if not send_btn:
                raise BaijiaError(
                    "没找到「发送验证码」按钮（页面未渲染完或改版）." + self._page_diag(page)
                )
            send_btn.click(timeout=8000)
            # 点完不立刻报成功：先读页面真实反馈，未注册/风控拦截会在这里被抓住
            feedback = self._sms_send_feedback(page)
            if feedback:
                raise BaijiaError(feedback)
            login_state = {
                "status": "code_sent", "message": "已点发送验证码，请查收短信并填入",
                "qr": False, "at": int(time.time()),
            }

            deadline = time.time() + 300
            while time.time() < deadline:
                page.wait_for_timeout(1000)
                if sms_state.get("code"):
                    break
                if login_state.get("status") == "cancelled":
                    break
            if not sms_state.get("code"):
                login_state = {
                    "status": "timeout", "message": "等验证码超时，请重新发送",
                    "qr": False, "at": int(time.time()),
                }
                return

            code_input = self._wait_first(page, self.SMS_CODE_SELECTORS, 8000)
            if not code_input:
                raise BaijiaError("没找到验证码输入框（页面可能改版）." + self._page_diag(page))
            code_input.fill(sms_state["code"])
            page.wait_for_timeout(300)

            submit_btn = self._wait_first(page, self.SMS_SUBMIT_BTN_SELECTORS, 8000)
            if not submit_btn:
                raise BaijiaError("没找到登录按钮（页面可能改版）." + self._page_diag(page))
            submit_btn.click(timeout=8000)

            # 登录成功后离开登录页（进 builder 后台）
            deadline2 = time.time() + 60
            logged = False
            while time.time() < deadline2:
                page.wait_for_timeout(2000)
                if "passport" not in page.url and "/login" not in page.url and "theme/bjh" not in page.url:
                    logged = True
                    break
            if logged:
                _save_state({"logged_in": True})
                login_state = {
                    "status": "success", "message": "登录成功，登录态已保存",
                    "qr": False, "at": int(time.time()),
                }
            else:
                login_state = {
                    "status": "error", "message": "验证码提交后未跳转，可能验证码错误，请重试",
                    "qr": False, "at": int(time.time()),
                }
        except Exception as exc:  # noqa: BLE001
            login_state = {
                "status": "error", "message": f"登录失败：{exc}",
                "qr": False, "at": int(time.time()),
            }
        finally:
            try:
                if browser_ctx is not None:
                    browser_ctx.close()
            except Exception:
                pass
            try:
                if pw_ctx is not None:
                    pw_ctx.stop()
            except Exception:
                pass

    @staticmethod
    def _find_first(page: Any, selectors: list[str]) -> Any:
        """按候选顺序找第一个可见元素，找不到返回 None。"""
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    return loc
            except Exception:
                continue
        return None

    @staticmethod
    def _all_frames(page: Any) -> list:
        """主 frame + 所有 iframe：百家号登录表单常在跨域 iframe 里。"""
        try:
            return list(page.frames)
        except Exception:
            return [page]

    @classmethod
    def _wait_first(cls, page: Any, selectors, timeout_ms: int = 12000) -> Any:
        """轮询等待第一个可见元素，遍历所有 iframe（登录表单常藏在 iframe 里）。"""
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            for frame in cls._all_frames(page):
                for sel in selectors:
                    try:
                        loc = frame.locator(sel).first
                        if loc.count() and loc.is_visible():
                            return loc
                    except Exception:
                        continue
            page.wait_for_timeout(300)
        return None

    @classmethod
    def _page_diag(cls, page: Any) -> str:
        """失败时抓所有 frame 的输入框/按钮详情写进报错，省得再跑诊断脚本。"""
        try:
            frames = []
            for fi, frame in enumerate(cls._all_frames(page)[:6]):
                ins = []
                for i in frame.locator("input").all()[:12]:
                    try:
                        ins.append({
                            "t": i.get_attribute("type"), "ph": i.get_attribute("placeholder"),
                            "n": i.get_attribute("name"), "id": i.get_attribute("id"),
                            "cl": (i.get_attribute("class") or "")[:40],
                        })
                    except Exception:
                        pass
                btns = [(b.inner_text() or "").strip()[:12]
                        for b in frame.locator("button, [role=button]").all()[:10]]
                frames.append("f%d[%s] in=%s btn=%s" % (fi, frame.url[:50], ins, btns))
            return " url=%s | %s" % (page.url, " || ".join(frames))
        except Exception:
            return " url=%s" % getattr(page, "url", "?")

    def _close_popups(self, page: Any) -> None:
        """关掉登录后首访常见的引导/广告弹窗（最多点 3 个，防误点正文按钮）。"""
        for sel in POPUP_CLOSE_SELECTORS:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=2000)
                    page.wait_for_timeout(300)
            except Exception:
                continue

    def save_draft(self, article: dict[str, Any]) -> dict[str, Any]:
        """把稿件存成百家号草稿（点「存草稿」，绝不点「发布」）。"""
        if not playwright_ready():
            raise BaijiaError("服务器还没装 Playwright，无法自动存草稿")
        title = (article.get("title") or "").strip()
        if not title:
            raise BaijiaError("稿件标题为空")

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            ctx = self._launch(pw)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            # 用 domcontentloaded 避免第三方资源拖住 load 事件直到超时
            page.goto(EDIT_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)
            # 就地判断登录态：被踢到登录页就直接报错，不再死等标题框
            if "/login" in page.url or "theme/bjh" in page.url:
                ctx.close()
                raise BaijiaError(
                    "百家号登录态已失效。请在本地跑 local_login.py baijia 重新登录，"
                    "把 data/baijia_cookies.json 传上服务器后重启服务"
                )
            self._close_popups(page)

            # 1) 标题
            title_input = self._find_first(page, TITLE_SELECTORS)
            if not title_input:
                ctx.close()
                raise BaijiaError(
                    "没找到标题输入框（百家号前端可能改版）。"
                    "把新的选择器发给 AI 更新 baijia_publish.py 的 TITLE_SELECTORS"
                )
            title_input.click()
            title_input.fill(title)

            # 2) 正文：复用头条裸 HTML，用 ClipboardEvent 贴进编辑器
            body_html = toutiao_render.to_toutiao_html(article.get("body", ""))
            if len(body_html) < 30:
                ctx.close()
                raise BaijiaError("正文转出来太短，先检查稿件正文")
            editor = self._find_first(page, BODY_SELECTORS)
            if not editor:
                ctx.close()
                raise BaijiaError(
                    "没找到正文编辑器（百家号前端可能改版）。"
                    "把新的选择器发给 AI 更新 baijia_publish.py 的 BODY_SELECTORS"
                )
            editor.click()
            try:
                page.evaluate(
                    """([sel, html]) => {
                      const el = document.querySelector(sel);
                      const dt = new DataTransfer();
                      dt.setData('text/html', html);
                      el.dispatchEvent(new ClipboardEvent('paste', {
                        clipboardData: dt, bubbles: true, cancelable: true}));
                    }""",
                    [self._selector_used(page, BODY_SELECTORS), body_html],
                )
            except Exception:
                # 粘贴事件不生效时退回纯文本填入，至少不空稿
                editor.fill(toutiao_render._wrap_plain_text(article.get("body", ""))[:5000])
            page.wait_for_timeout(1500)

            # 3) 封面（可选）：本地文件直接喂给 file input
            cover_rel = article.get("cover", "")
            cover_path = self._local_cover(cover_rel)
            if cover_path:
                try:
                    file_input = page.locator("input[type='file']").first
                    if file_input.count():
                        file_input.set_input_files(str(cover_path))
                        page.wait_for_timeout(2000)
                except Exception:
                    pass  # 封面失败不阻断存草稿

            # 4) 点「存草稿」——绝不点「发布」（发布会触发滑块）
            saved = False
            for label in ("存草稿", "保存草稿"):
                try:
                    btn = page.get_by_text(label, exact=True).first
                    if btn.count() and btn.is_visible():
                        btn.click(timeout=5000)
                        saved = True
                        break
                except Exception:
                    continue
            if not saved:
                ctx.close()
                raise BaijiaError(
                    "没找到「存草稿」按钮（前端改版或弹窗遮挡）。"
                    "没有点任何发布按钮，稿件未发出，可手动检查页面"
                )
            page.wait_for_timeout(3000)
            # 存草稿成功通常会跳到草稿列表或出成功提示；URL 变化/含草稿字样都算触发成功
            final_url = page.url
            ctx.close()

        return {
            "ok": True,
            "draft_url": HOME_URL,
            "final_url": final_url,
            "title": title,
            "message": "已点「存草稿」，请进百家号后台草稿箱检查，发表仍需你手动点",
        }

    def _selector_used(self, page: Any, selectors: list[str]) -> str:
        """返回实际命中的选择器字符串，供 page.evaluate 定位编辑器。"""
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    return sel
            except Exception:
                continue
        return selectors[-1]

    @staticmethod
    def _local_cover(cover_rel: str) -> Path | None:
        if not cover_rel:
            return None
        p = ROOT / cover_rel
        return p if p.exists() else None
