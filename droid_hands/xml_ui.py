from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .apps import GENERIC_PROFILE, AppProfile

_BOUNDS_RE = re.compile(r"^\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]$")

NON_CHAT_SYSTEM_PACKAGES = frozenset(
    {
        "com.miui.home",
        "com.android.launcher",
        "com.android.launcher3",
        "com.google.android.apps.nexuslauncher",
        "com.android.settings",
        "com.android.systemui",
    }
)

PAYMENT_PACKAGES = frozenset(
    {
        "com.eg.android.AlipayGphone",
        "com.unionpay",
        "com.xiaomi.payment",
    }
)

_PAYMENT_BUTTON_RE = re.compile(
    r"^(立即支付|确认支付|确认付款|立即付款|开通并支付|确认协议并支付|免密支付开通|去支付)"
    r"([ :：¥￥0-9.,元/月季年()（）\-]*)$"
)
_PAYMENT_MODAL_EXACT = frozenset(
    {
        "请输入支付密码",
        "支付密码",
        "确认扣款",
    }
)
_PAYMENT_CHANNEL_LABELS = frozenset({"微信支付", "支付宝支付", "免密支付"})
_PAYMENT_PRICE_RE = re.compile(r"(¥|￥|\bRMB\b|实付|应付|合计)\s*[0-9]*")

_AUTH_MODAL_TRIGGERS: Tuple[str, ...] = (
    "请完成安全验证",
    "请完成下列验证",
    "拖动滑块",
    "拖动下方滑块",
    "滑动下方滑块",
    "滑动拼图",
    "点击依次选择",
    "本机号码一键登录",
    "请先登录",
    "登录后继续",
    "欢迎登录",
)
_AUTH_SHORT_CONTROL_LABELS = frozenset(
    {
        "滑动验证",
        "安全验证",
        "安全校验",
        "账号安全验证",
        "人机验证",
        "图形验证码",
        "短信验证码",
        "获取验证码",
        "获取短信验证码",
        "重新获取验证码",
        "输入验证码",
        "请输入验证码",
        "请输入手机号",
        "请输入手机号码",
        "请输入密码",
        "请输入账号",
        "手机号登录",
        "手机登录",
        "手机号登录/注册",
        "登录/注册",
        "注册/登录",
        "验证码登录",
        "短信验证码登录",
        "账号密码登录",
        "账号登录",
        "密码登录",
        "一键登录",
        "立即登录",
    }
)
_AUTH_PROVIDER_LOGIN_RE = re.compile(
    r"^(?:微信|抖音|支付宝|小米|华为|苹果|Apple|QQ|微博|阿里云|淘宝|手机号?|本机号码)(?:账号)?(?:一键|快捷|授权)?登录$"
)
_PROSE_LIST_PREFIX_RE = re.compile(r"^([0-9]+[.、）)]|[一二三四五六七八九十]+[、.)）]|[•·\-*])\s*")

PRIVACY_GALLERY_PACKAGES = frozenset(
    {
        "com.miui.gallery",
        "com.google.android.photopicker",
        "com.android.providers.media.module",
        "com.android.documentsui",
        "com.miui.mediaeditor",
    }
)

ALBUM_PICKER_HEADERS = frozenset(
    {
        "最近项目",
        "全部图片",
        "所有照片",
        "全部照片",
        "全部相册",
        "图片和视频",
        "相机胶卷",
        "最近添加",
    }
)
ALBUM_PICKER_CONTROLS = frozenset(
    {
        "原图",
        "预览",
        "相册",
        "管理可访问的照片",
    }
)
_ALBUM_CONFIRM_COUNT_RE = re.compile(r"^(已?完成|发送|使用|确定|选择)\s*[(（]\d+")

DOUBAO_SIDEBAR_MARKERS = frozenset(
    {
        "资料库",
        "新工作任务",
        "自动任务",
        "插件·技能",
        "和豆包工作的对话",
    }
)
DOUBAO_DRAWER_EXTRA_MARKERS = frozenset(
    {
        "我的智能体",
        "创建智能体",
        "历史对话",
        "搜索聊天记录",
    }
)

PERMISSION_PACKAGES = frozenset(
    {
        "com.lbe.security.miui",
        "com.android.permissioncontroller",
        "com.google.android.permissioncontroller",
    }
)

QUEUE_TRIGGERS: Tuple[str, ...] = (
    "和Kimi聊天的人太多了",
    "订阅会员可进入优先队列",
    "请求过于频繁",
    "访问过于频繁",
    "已达到积分使用上限",
    "订阅千问Go!会员",
    "操作太频繁",
)

QUOTA_MEMBERSHIP_TRIGGERS: Tuple[str, ...] = (
    "今日生图次数已用完",
    "今日免费额度已用完",
    "免费生图额度已用完",
    "免费次数已用完",
    "生图次数已达上限",
    "生图额度不足",
    "剩余积分不足",
    "积分不足",
    "开通创作会员",
    "升级创作会员",
    "开通会员解锁",
    "立即开通会员",
    "购买积分",
    "充值积分",
)

NETWORK_ERROR_TRIGGERS: Tuple[str, ...] = (
    "网络连接失败",
    "网络异常，请稍后重试",
    "网络异常，请检查网络",
    "服务器繁忙，请稍后再试",
)


@dataclass(frozen=True)
class UiNode:
    cls: str
    package: str
    resource_id: str
    text: str
    desc: str
    bounds: Tuple[int, int, int, int]
    clickable: bool = False
    enabled: bool = True
    focused: bool = False
    scrollable: bool = False
    password: bool = False
    selected: bool = False
    checked: bool = False
    showing_hint: bool = False

    @property
    def short_cls(self) -> str:
        return self.cls.rsplit(".", 1)[-1] if self.cls else ""

    @property
    def short_id(self) -> str:
        return self.resource_id.rsplit("/", 1)[-1] if self.resource_id else ""

    @property
    def x1(self) -> int:
        return self.bounds[0]

    @property
    def y1(self) -> int:
        return self.bounds[1]

    @property
    def x2(self) -> int:
        return self.bounds[2]

    @property
    def y2(self) -> int:
        return self.bounds[3]

    @property
    def width(self) -> int:
        return max(0, self.x2 - self.x1)

    @property
    def height(self) -> int:
        return max(0, self.y2 - self.y1)

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def center(self) -> Tuple[int, int]:
        return ((self.x1 + self.x2) // 2, (self.y1 + self.y2) // 2)

    @property
    def is_visible(self) -> bool:
        return self.x2 > self.x1 and self.y2 > self.y1 and self.x2 > 0 and self.y2 > 0


@dataclass(frozen=True)
class BlockerInfo:
    status: str  # "blocked" (hard compliance boundary) or "needs_agent" (recoverable UI anomaly)
    reason: str
    message: str
    matched_text: str = ""
    hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": self.status,
            "reason": self.reason,
            "message": self.message,
        }
        if self.matched_text:
            out["matched_text"] = self.matched_text
        if self.hint:
            out["hint"] = self.hint
        return out


def parse_bounds(raw: str) -> Tuple[int, int, int, int]:
    m = _BOUNDS_RE.match((raw or "").strip())
    if not m:
        return (0, 0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))


def parse_ui_nodes(xml_text: str) -> List[UiNode]:
    """
    Parse uiautomator XML dump into UiNode objects.

    Propagates `clickable`, `selected`, and `checked` from tight unlabelled non-scrollable
    wrapper containers onto child nodes so Jetpack Compose / custom ViewGroup chips and tabs
    (e.g. DeepSeek `智能搜索`/`深度思考`, Kimi model options, Qwen `AI生图` model cards) expose
    their true interactive and toggle state in `ui_digest`.
    """
    if not xml_text or "<hierarchy" not in xml_text:
        raise ValueError("Invalid uiautomator XML: missing <hierarchy> root.")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Failed to parse uiautomator XML: {exc}") from exc

    nodes: List[UiNode] = []

    def _walk(
        elem: ET.Element,
        anc_click: bool = False,
        anc_sel: bool = False,
        anc_chk: bool = False,
        anc_area: int = 0,
    ) -> None:
        if elem.tag == "node":
            attrib = elem.attrib
            raw_text = (attrib.get("text") or "").strip()
            raw_desc = (attrib.get("content-desc") or "").strip()
            bounds = parse_bounds(attrib.get("bounds", ""))
            w = max(0, bounds[2] - bounds[0])
            h = max(0, bounds[3] - bounds[1])
            area = w * h
            self_click = attrib.get("clickable") == "true"
            self_sel = attrib.get("selected") == "true"
            self_chk = attrib.get("checked") == "true"
            scrollable = attrib.get("scrollable") == "true"

            inherit = area > 0 and anc_area > 0 and anc_area <= max(area * 8, 160000)
            nodes.append(
                UiNode(
                    cls=attrib.get("class", ""),
                    package=attrib.get("package", ""),
                    resource_id=attrib.get("resource-id", ""),
                    text=raw_text,
                    desc=raw_desc,
                    bounds=bounds,
                    clickable=self_click or (inherit and anc_click),
                    enabled=attrib.get("enabled", "true") != "false",
                    focused=attrib.get("focused") == "true",
                    scrollable=scrollable,
                    selected=self_sel or (inherit and anc_sel),
                    checked=self_chk or (inherit and anc_chk),
                    password=attrib.get("password") == "true",
                )
            )

            is_tight_wrapper = (
                not raw_text
                and not raw_desc
                and not scrollable
                and 0 < w <= 980
                and 0 < h <= 260
            )
            if is_tight_wrapper and (self_click or self_sel or self_chk):
                next_click = anc_click or self_click
                next_sel = anc_sel or self_sel
                next_chk = anc_chk or self_chk
                next_area = min(anc_area, area) if anc_area > 0 else area
            elif is_tight_wrapper and anc_area > 0:
                next_click, next_sel, next_chk, next_area = anc_click, anc_sel, anc_chk, anc_area
            else:
                next_click, next_sel, next_chk, next_area = False, False, False, 0
        else:
            next_click, next_sel, next_chk, next_area = False, False, False, 0

        for child in elem:
            _walk(child, next_click, next_sel, next_chk, next_area)

    _walk(root)
    return nodes


def _iter_compact_ui_strings(node: UiNode, max_len: int = 36) -> List[str]:
    """Return standalone single-line UI control/title strings, excluding prose paragraphs or numbered list items."""
    out: List[str] = []
    for raw in (node.text, node.desc):
        s = (raw or "").strip()
        if not s or len(s) > max_len or "\n" in s:
            continue
        if _PROSE_LIST_PREFIX_RE.match(s):
            continue
        out.append(s)
    return out


def detect_safety_or_blocker(
    nodes: Sequence[UiNode],
    foreground_pkg: Optional[str] = None,
    check_privacy: bool = True,
) -> Optional[BlockerInfo]:
    """
    Enforce compliance boundaries (no payment, no auth/captcha bypass, no privacy screen leak)
    and detect modal queue/permission/network popups that require Agent judgment, without
    false-triggering on natural-language AI reply paragraphs.
    """
    visible = [n for n in nodes if n.is_visible]
    pkgs = {n.package for n in visible if n.package}
    if foreground_pkg:
        pkgs.add(foreground_pkg)

    # 1. Hard compliance block: Payment / checkout screen
    for pkg in pkgs:
        if pkg in PAYMENT_PACKAGES:
            return BlockerInfo(
                status="blocked",
                reason="PAYMENT_BLOCKED",
                message=f"Payment package {pkg!r} is active; automation must stop immediately.",
                matched_text=pkg,
            )

    has_payment_channel_row = False
    has_checkout_price = False
    matched_channel = ""
    for n in visible:
        for s in _iter_compact_ui_strings(n, max_len=28):
            if s in _PAYMENT_MODAL_EXACT or _PAYMENT_BUTTON_RE.match(s):
                return BlockerInfo(
                    status="blocked",
                    reason="PAYMENT_BLOCKED",
                    message=f"Payment/checkout control {s!r} detected on screen; refusing automatic action.",
                    matched_text=s,
                )
            if s in _PAYMENT_CHANNEL_LABELS:
                has_payment_channel_row = True
                matched_channel = s
            if len(s) <= 20 and _PAYMENT_PRICE_RE.search(s):
                has_checkout_price = True

    if has_payment_channel_row and has_checkout_price:
        return BlockerInfo(
            status="blocked",
            reason="PAYMENT_BLOCKED",
            message=f"Checkout sheet ({matched_channel}) with price indicator detected; refusing automatic action.",
            matched_text=matched_channel,
        )

    # 2. Hard compliance block: Login / Captcha / Human verification
    for n in visible:
        if n.password:
            return BlockerInfo(
                status="blocked",
                reason="AUTH_OR_CAPTCHA_BLOCKED",
                message="Password input field detected on screen; requires user/manual handling.",
                matched_text=n.text or n.desc or "password=true",
            )
        for s in _iter_compact_ui_strings(n, max_len=24):
            if "。" in s:
                continue
            if s in _AUTH_SHORT_CONTROL_LABELS or _AUTH_PROVIDER_LOGIN_RE.match(s):
                return BlockerInfo(
                    status="blocked",
                    reason="AUTH_OR_CAPTCHA_BLOCKED",
                    message=f"Authentication or captcha control detected ({s!r}); requires user/manual handling.",
                    matched_text=s,
                )
            for trig in _AUTH_MODAL_TRIGGERS:
                if trig in s:
                    return BlockerInfo(
                        status="blocked",
                        reason="AUTH_OR_CAPTCHA_BLOCKED",
                        message=f"Authentication or captcha screen detected ({trig!r}); requires user/manual handling.",
                        matched_text=s,
                    )

    # 3. Hard compliance block: Privacy-sensitive screens (Gallery picker / in-app photo picker / NotificationShade / Doubao sidebar)
    if check_privacy:
        gallery_hits = pkgs & PRIVACY_GALLERY_PACKAGES
        if gallery_hits:
            pkg_hit = sorted(gallery_hits)[0]
            return BlockerInfo(
                status="blocked",
                reason="PRIVACY_SCREEN_BLOCKED",
                message=f"Gallery/file picker ({pkg_hit}) is on screen; refusing to export private album screenshot.",
                matched_text=pkg_hit,
                hint="Agent should finish selecting the target asset and return to the app screen before capturing.",
            )

        # Detect in-app custom album/photo pickers (e.g. inside Qwen / Doubao / Kimi / XHS)
        album_headers = [
            n.text for n in visible if n.y1 < 520 and n.text in ALBUM_PICKER_HEADERS
        ]
        if album_headers:
            album_controls = [
                (n.text or n.desc)
                for n in visible
                if n.text in ALBUM_PICKER_CONTROLS
                or n.desc in ALBUM_PICKER_CONTROLS
                or (len(n.text) <= 16 and bool(_ALBUM_CONFIRM_COUNT_RE.match(n.text)))
            ]
            if album_controls:
                return BlockerInfo(
                    status="blocked",
                    reason="PRIVACY_SCREEN_BLOCKED",
                    message="In-app photo/album picker is on screen; refusing to export private camera-roll screenshot.",
                    matched_text=f"{album_headers[0]} + {album_controls[0]}",
                    hint="Agent should finish selecting the target image and return to the chat/panel screen before capturing.",
                )

        # Detect pulled-down MIUI Notification Shade / Control Center exposing private push notifications
        sysui_mid_nodes = [
            n for n in visible if n.package == "com.android.systemui" and 140 <= n.y1 <= 2150
        ]
        sysui_texts = {n.text for n in sysui_mid_nodes if n.text} | {n.desc for n in sysui_mid_nodes if n.desc}
        if len(sysui_mid_nodes) >= 5 or bool(sysui_texts & {"清除全部", "通知管理", "全部清除", "控制中心"}):
            return BlockerInfo(
                status="blocked",
                reason="PRIVACY_SCREEN_BLOCKED",
                message="System notification shade / control center is open; refusing to capture potentially private notifications.",
                matched_text="com.android.systemui",
                hint="Collapse the notification shade (swipe up or keyevent BACK) before continuing.",
            )

        if "com.larus.nova" in pkgs:
            visible_texts = {n.text for n in visible if n.text}
            drawer_texts = {n.text for n in visible if n.text and n.x1 < 500}
            sidebar_hits = sorted(
                (visible_texts & DOUBAO_SIDEBAR_MARKERS)
                | (drawer_texts & DOUBAO_DRAWER_EXTRA_MARKERS)
            )
            if len(sidebar_hits) >= 2:
                return BlockerInfo(
                    status="blocked",
                    reason="PRIVACY_SCREEN_BLOCKED",
                    message="Doubao left sidebar is open (contains personal/company name at footer).",
                    matched_text=", ".join(sidebar_hits),
                    hint="Close Doubao sidebar (tap right side of screen or back) before chatting or capturing.",
                )

    # 4. Recoverable rate-limit / priority queue popup (Qwen 3.7 Go! quota notice is ~80 chars single-line)
    for n in visible:
        for s in _iter_compact_ui_strings(n, max_len=110):
            for trig in QUEUE_TRIGGERS:
                if trig in s:
                    hint = "Dismiss the rate-limit prompt or retry later."
                    if "Kimi" in trig or foreground_pkg == "com.moonshot.kimichat":
                        hint = "Dismiss the popup and select '快速' from Kimi's model dropdown."
                    elif "千问" in trig or "积分" in trig or foreground_pkg == "com.aliyun.tongyi":
                        hint = "Switch the Qwen top bar from '千问Go!' to '快速' before retrying."
                    return BlockerInfo(
                        status="needs_agent",
                        reason="QUEUE_OR_RATE_LIMIT",
                        message=f"Queue or rate-limit prompt detected ({trig!r}).",
                        matched_text=s[:80],
                        hint=hint,
                    )

    # 4b. Creative quota / membership upsell wall (e.g. free daily image quota exhausted)
    for n in visible:
        for s in _iter_compact_ui_strings(n, max_len=90):
            for trig in QUOTA_MEMBERSHIP_TRIGGERS:
                if trig in s:
                    return BlockerInfo(
                        status="needs_agent",
                        reason="QUOTA_OR_MEMBERSHIP_REQUIRED",
                        message=f"Quota or membership prompt detected ({trig!r}); user action/recharge required.",
                        matched_text=s[:80],
                        hint="Pause task and ask the user to top up credits/membership, then resume.",
                    )

    # 5. System runtime permission dialog -> hand off to Agent
    perm_hits = pkgs & PERMISSION_PACKAGES
    if perm_hits:
        return BlockerInfo(
            status="needs_agent",
            reason="PERMISSION_POPUP",
            message=f"System permission dialog ({sorted(perm_hits)[0]}) is blocking the app.",
            matched_text=sorted(perm_hits)[0],
            hint="Agent should inspect the permission prompt and decide whether to allow or deny.",
        )

    # 6. App update / network failure modal
    compact_texts = [s for n in visible for s in _iter_compact_ui_strings(n, max_len=32)]
    if any("发现新版本" in s for s in compact_texts) and any(
        ("立即更新" in s or "以后再说" in s or "暂不更新" in s) for s in compact_texts
    ):
        return BlockerInfo(
            status="needs_agent",
            reason="APP_UPDATE_POPUP",
            message="App version update dialog is covering the screen.",
            matched_text="发现新版本",
            hint="Agent should dismiss the update dialog before continuing.",
        )

    for s in compact_texts:
        for trig in NETWORK_ERROR_TRIGGERS:
            if s == trig or s.startswith(trig):
                return BlockerInfo(
                    status="needs_agent",
                    reason="NETWORK_OR_SERVER_ERROR",
                    message=f"Network or server error message detected ({trig!r}).",
                    matched_text=s,
                )

    return None


_KNOWN_IME_PACKAGES = frozenset(
    {
        "com.android.adbkeyboard",
        "com.sohu.inputmethod.sogou.xiaomi",
        "com.sohu.inputmethod.sogou",
        "com.baidu.input_mi",
        "com.baidu.input",
        "com.iflytek.inputmethod.miui",
        "com.iflytek.inputmethod",
        "com.miui.securityinputmethod",
        "com.google.android.inputmethod.latin",
        "com.tencent.wetype",
        "org.cloud.sonic.android",
    }
)


def is_ime_package(pkg: str) -> bool:
    """Return True if `pkg` belongs to an Android input method service overlay."""
    if not pkg:
        return False
    low = pkg.lower()
    if low in _KNOWN_IME_PACKAGES:
        return True
    return ".inputmethod" in low or low.endswith((".keyboard", ".ime"))


def _package_allowed(node: UiNode, profile: AppProfile) -> bool:
    """Reject SystemUI, IME overlays, or foreign floating-window packages when locating target app controls."""
    if not node.package:
        return True
    if node.package in NON_CHAT_SYSTEM_PACKAGES or is_ime_package(node.package):
        return False
    if profile.package and node.package != profile.package:
        return False
    return True


def _normalize_placeholder(text: str) -> str:
    s = (text or "").strip().replace("…", "...").replace("。", ".")
    return re.sub(r"\s+", "", s)


def _is_search_box(node: UiNode, placeholder_norm_set: frozenset[str]) -> bool:
    if _normalize_placeholder(node.text) in placeholder_norm_set:
        return False
    if "search" in node.short_id.lower():
        return True
    if node.y1 < 600 and (
        node.text.startswith(("搜索", "Search")) or node.desc.startswith(("搜索", "Search"))
    ):
        return True
    return False


def find_input_target(
    nodes: Sequence[UiNode],
    profile: AppProfile,
    allow_draft_textview: bool = True,
) -> Tuple[str, Optional[UiNode]]:
    """
    Locate the chat input target using verified XML attributes.

    Returns `(kind, node)` where `kind` is one of:
    - `"input"`: ready-to-tap EditText or collapsed input bar placeholder TextView
    - `"switch_to_text"`: voice-mode toggle button (e.g. Doubao exact `content-desc="文本输入"`)
    - `"not_found"`: input box not present on current screen (hand off to Agent)
    """
    visible = [n for n in nodes if n.is_visible and n.enabled and _package_allowed(n, profile)]
    placeholder_norm_set = frozenset(_normalize_placeholder(p) for p in profile.input_placeholders if p)

    # 1. Prefer an actual visible EditText (never matching password inputs, forbidden voice/action icons, or top search bars)
    edit_candidates = [
        n
        for n in visible
        if "EditText" in n.cls
        and not n.password
        and n.desc not in profile.forbidden_input_descs
        and n.y1 >= 220
        and not _is_search_box(n, placeholder_norm_set)
    ]
    if edit_candidates:
        # Prefer focused EditText, else bottom-most largest input field
        edit_candidates.sort(key=lambda n: (1 if n.focused else 0, n.y1, n.area), reverse=True)
        return "input", edit_candidates[0]

    # 2. If app has a voice-mode -> text-mode toggle (Doubao `content-desc="文本输入"`),
    #    use EXACT equality on content-desc so `content-desc="语音输入"` is NEVER matched!
    if profile.pre_input_switch_desc:
        switch_nodes = [
            n
            for n in visible
            if n.desc == profile.pre_input_switch_desc and n.y1 >= 1500
        ]
        if switch_nodes:
            switch_nodes.sort(key=lambda n: n.y1, reverse=True)
            return "switch_to_text", switch_nodes[0]

    # 3. Collapsed placeholder TextView (e.g. Qwen `发消息或按住说话...` before EditText expands)
    placeholder_nodes = [
        n
        for n in visible
        if (
            getattr(n, "showing_hint", False)
            or _normalize_placeholder(n.text) in placeholder_norm_set
            or (len(n.text) <= 26 and bool(_SAFE_PLACEHOLDER_RE.match(n.text.strip())))
        )
        and n.desc not in profile.forbidden_input_descs
        and n.y1 >= 900
    ]
    if placeholder_nodes:
        placeholder_nodes.sort(key=lambda n: (n.y1, n.area), reverse=True)
        return "input", placeholder_nodes[0]

    # 4. Collapsed bottom input bar holding leftover draft text (pre-tap emptiness check only)
    if allow_draft_textview:
        chrome_set = set(profile.chrome_texts) | set(profile.home_greeting_markers)
        draft_bar_candidates = [
            n
            for n in visible
            if n.short_cls == "TextView"
            and 2010 <= n.y1 <= 2230
            and 70 <= n.x1 <= 260
            and n.x2 >= 650
            and bool(n.text)
            and n.text != "按住说话"
            and n.text not in chrome_set
            and n.desc not in profile.forbidden_input_descs
        ]
        if draft_bar_candidates:
            draft_bar_candidates.sort(key=lambda n: (n.y1, n.width), reverse=True)
            return "input", draft_bar_candidates[0]

    return "not_found", None


_SAFE_PLACEHOLDER_RE = re.compile(
    r"^(发消息([.…。]|给|或|$)|请输入(?!(手机号|验证码|密码|支付密码|账号))|尽管问|说点什么|"
    r"向.{1,12}提问[.…。]*$|给.{1,15}发送消息[.…。]*$|"
    r"描述你想要.{1,16}$|支持一句话.{0,18}(生图|改图|创作)[.…。]*$|"
    r"输入.{0,12}(消息|主题|要求|内容|问题|文字生图)[.…。]*$|"
    r"Ask\s+anything|Message\b|Type\s+a\s+message)",
    re.IGNORECASE,
)


def inspect_input_emptiness(node: UiNode, profile: AppProfile) -> Tuple[bool, str]:
    """
    Verify whether an input node is empty/placeholder before `ADB_INPUT_B64` broadcast.
    Remember: `ADB_INPUT_B64` appends to existing text rather than overwriting!
    """
    txt = (node.text or "").strip()
    if not txt:
        return True, ""
    if getattr(node, "showing_hint", False):
        return True, ""
    norm_txt = _normalize_placeholder(txt)
    placeholder_norm_set = {_normalize_placeholder(p) for p in profile.input_placeholders if p}
    if norm_txt in placeholder_norm_set:
        return True, ""
    if len(txt) <= 26 and "\n" not in txt and _SAFE_PLACEHOLDER_RE.match(txt):
        return True, ""
    return False, txt


def find_send_button(nodes: Sequence[UiNode], profile: AppProfile) -> Optional[UiNode]:
    """
    Locate the active Send button from XML without blind coordinate guessing.
    Matches exact `content-desc` first, then exact compact button `text`,
    constrained to the lower-right input action zone so chat content cells are never tapped.
    """
    visible = [
        n
        for n in nodes
        if n.is_visible
        and n.enabled
        and _package_allowed(n, profile)
        and n.y1 >= 900
        and n.x2 >= 720
        and n.center[0] >= 650
    ]

    # Priority 1: exact content-desc match (e.g. `发送消息`, `发送`, `发送讯息`)
    desc_rank = {d: idx for idx, d in enumerate(profile.send_descs)}
    desc_hits = [
        n
        for n in visible
        if n.desc in desc_rank and n.width <= 360 and n.height <= 260
    ]
    if desc_hits:
        desc_hits.sort(key=lambda n: (-desc_rank[n.desc], n.y1, n.x1), reverse=True)
        return desc_hits[0]

    # Priority 2: exact short button text match (e.g. `发送`, `生成` on DeepSeek / Qwen AI生图)
    text_rank = {t: idx for idx, t in enumerate(profile.send_texts)}
    text_hits = [
        n
        for n in visible
        if n.text in text_rank and n.width <= 320 and n.height <= 220
    ]
    if text_hits:
        text_hits.sort(key=lambda n: (-text_rank[n.text], n.y1, n.x1), reverse=True)
        return text_hits[0]

    return None


def _truncate_digest_label(value: str, max_chars: int = 36, max_utf8_bytes: int = 51) -> str:
    raw_bytes = value.encode("utf-8")
    if len(value) <= max_chars and len(raw_bytes) <= max_utf8_bytes:
        return value
    clipped = value[:max_chars].encode("utf-8")[:max_utf8_bytes].decode("utf-8", errors="ignore").rstrip()
    return clipped + "..."


def _digest_priority_tier(n: UiNode) -> int:
    if "EditText" in n.cls:
        return 0
    if (n.desc and len(n.desc) <= 45) or n.selected or n.checked:
        return 1
    if not n.desc and n.text.isdigit():
        return 4
    if n.clickable:
        return 2
    return 3


def build_ui_digest(nodes: Sequence[UiNode], max_items: int = 28) -> List[Dict[str, Any]]:
    """
    Compress a 40KB~60KB uiautomator XML tree into a ~25-item token-saving JSON digest
    of visible interactive/labelled controls for Agent inspection & failure recovery.
    """
    items: List[Dict[str, Any]] = []
    seen = set()

    # Prioritize actionable controls (EditText, buttons with desc / selected / checked state,
    # clickable controls, then general labels, demoting pure numeric like-counters).
    visible = [n for n in nodes if n.is_visible and n.y2 > 86]
    visible.sort(key=lambda n: (_digest_priority_tier(n), n.y1, n.x1))

    for n in visible:
        if not n.text and not n.desc and "EditText" not in n.cls:
            continue
        # Keep short labels intact for exact taps while bounding UTF-8 byte size smoothly without length cliffs.
        text_preview = _truncate_digest_label(n.text) if n.text else ""
        desc_preview = ""
        is_mirrored_long_desc = bool(
            n.desc
            and n.desc == n.text
            and (len(n.desc) > 36 or len(n.desc.encode("utf-8")) > 51)
        )
        if n.desc and not is_mirrored_long_desc:
            desc_preview = _truncate_digest_label(n.desc)
        sig = (n.short_cls, text_preview, desc_preview, n.bounds)
        if sig in seen:
            continue
        seen.add(sig)
        entry: Dict[str, Any] = {
            "cls": n.short_cls,
            "center": list(n.center),
            "bounds": list(n.bounds),
        }
        if text_preview:
            entry["text"] = text_preview
        if desc_preview:
            entry["desc"] = desc_preview
        if n.focused:
            entry["focused"] = True
        if n.password:
            entry["password"] = True
        if n.selected:
            entry["selected"] = True
        if n.checked:
            entry["checked"] = True
        if n.clickable:
            entry["clickable"] = True
        items.append(entry)
        if len(items) >= max_items:
            break

    # Sort final digest top-to-bottom for natural reading by an Agent
    items.sort(key=lambda d: (d["bounds"][1], d["bounds"][0]))
    return items


LOCATION_PERMISSION_KEYWORDS: Tuple[str, ...] = (
    "位置信息",
    "位置权限",
    "获取位置",
    "定位权限",
    "地理定位",
    "location",
)

NON_LOCATION_SENSITIVE_PERMISSIONS: Tuple[str, ...] = (
    "通讯录",
    "联系人",
    "相册",
    "照片",
    "相机",
    "摄像头",
    "麦克风",
    "录音",
    "短信",
    "通话",
    "电话",
    "存储",
    "文件",
    "日历",
    "通知",
    "contacts",
    "camera",
    "microphone",
    "photos",
    "sms",
    "phone",
    "storage",
)

LOCATION_ALLOW_WHILE_USING_LABELS: Tuple[str, ...] = (
    "仅在使用中允许",
    "使用应用时允许",
    "仅使用期间允许",
    "在使用应用期间允许",
    "仅在运行期间允许",
    "While using the app",
)

PROMO_OVERLAY_CTA_LABELS: Tuple[str, ...] = (
    "立即体验",
    "马上体验",
    "去体验",
    "立即开启",
    "去看看",
    "立即试用",
)

PROMO_OVERLAY_KEYWORDS: Tuple[str, ...] = (
    "正式上线",
    "全新上线",
    "重磅上线",
    "限时体验",
    "新功能上线",
)

PROMO_OVERLAY_DISMISS_LABELS: Tuple[str, ...] = (
    "关闭",
    "跳过",
    "暂不体验",
    "稍后再说",
    "以后再说",
    "暂不",
    "不再提示",
    "知道了",
    "我知道了",
)

_CHAT_CHROME_GUARD_LABELS = frozenset(
    {
        "新建对话",
        "开启新对话",
        "开启新会话",
        "创建新对话",
        "发消息或按住说话...",
        "发消息或按住说话",
        "发送消息",
    }
)


def find_location_permission_allow_button(nodes: Sequence[UiNode]) -> Optional[UiNode]:
    """
    Locate the exact 'While using the app' (`仅在使用中允许`) button on an Android system
    location-permission dialog.

    Returns `None` for any non-location permission prompt (camera, photos, contacts, SMS,
    storage, microphone, etc.) and never selects 'Always allow' (`始终允许`).
    """
    perm_nodes = [
        n
        for n in (nodes or ())
        if n.is_visible and n.package in PERMISSION_PACKAGES
    ]
    if not perm_nodes:
        return None

    combined_texts = [
        (n.text or "").strip()
        for n in perm_nodes
        if (n.text or "").strip()
    ] + [
        (n.desc or "").strip()
        for n in perm_nodes
        if (n.desc or "").strip()
    ]
    joined_lower = " ".join(combined_texts).lower()
    if not any(kw.lower() in joined_lower for kw in LOCATION_PERMISSION_KEYWORDS):
        return None
    if any(bad.lower() in joined_lower for bad in NON_LOCATION_SENSITIVE_PERMISSIONS):
        return None

    allow_map = {lbl.lower(): idx for idx, lbl in enumerate(LOCATION_ALLOW_WHILE_USING_LABELS)}
    candidates: List[Tuple[int, int, UiNode]] = []
    for n in perm_nodes:
        if not n.clickable:
            continue
        for raw in (n.text, n.desc):
            lbl = (raw or "").strip().lower()
            if lbl in allow_map:
                candidates.append((allow_map[lbl], n.y1, n))
                break
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def find_promo_overlay_dismiss_button(
    nodes: Sequence[UiNode],
    *,
    expected_pkg: Optional[str] = None,
    profile: Optional[AppProfile] = None,
) -> Optional[UiNode]:
    """
    Detect an in-app launch promotional splash/sheet overlay (e.g., Qwen's `HappyWan 正式上线`
    modal with `立即体验` + clickable `关闭`) and return its clickable dismiss control.

    Strictly refuses to fire when any safety/payment/login/quota/permission blocker is present
    or when normal chat input / new-chat chrome is already visible.
    """
    visible = [n for n in (nodes or ()) if n.is_visible]
    if not visible:
        return None

    prof = profile or GENERIC_PROFILE
    pkg = expected_pkg or prof.package
    if detect_safety_or_blocker(visible, foreground_pkg=pkg, check_privacy=False) is not None:
        return None

    app_nodes = [n for n in visible if (not pkg or n.package == pkg)]
    if not app_nodes:
        return None

    # Never dismiss when normal chat composer (EditText) or new-chat top chrome is already visible.
    input_kind, _ = find_input_target(app_nodes, prof, allow_draft_textview=False)
    if input_kind != "not_found":
        return None
    for n in app_nodes:
        if (n.text or "").strip() in _CHAT_CHROME_GUARD_LABELS or (n.desc or "").strip() in _CHAT_CHROME_GUARD_LABELS:
            return None

    compact_strings: List[str] = []
    for n in app_nodes:
        for raw in (n.text, n.desc):
            s = (raw or "").strip()
            if s and len(s) <= 80:
                compact_strings.append(s)

    has_promo_cue = any(
        s in PROMO_OVERLAY_CTA_LABELS or any(kw in s for kw in PROMO_OVERLAY_KEYWORDS)
        for s in compact_strings
    )
    if not has_promo_cue:
        return None

    dismiss_rank = {lbl: idx for idx, lbl in enumerate(PROMO_OVERLAY_DISMISS_LABELS)}
    candidates: List[Tuple[int, int, UiNode]] = []
    for n in app_nodes:
        if not n.clickable:
            continue
        for raw in (n.desc, n.text):
            lbl = (raw or "").strip()
            if lbl in dismiss_rank:
                candidates.append((dismiss_rank[lbl], n.y1, n))
                break
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]
