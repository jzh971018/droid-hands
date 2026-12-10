from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .adb import (
    AdbClient,
    AdbError,
    DeviceStateSnapshot,
    dump_ui_nodes as _dump_nodes,
    get_active_agent as _get_active_agent,
    preflight_device_state,
)
from .agent_client import AgentError
from .apps import AppProfile
from .xml_ui import (
    NON_CHAT_SYSTEM_PACKAGES,
    BlockerInfo,
    UiNode,
    build_ui_digest,
    detect_safety_or_blocker,
    find_location_permission_allow_button,
    is_ime_package,
)


_BUSY_BADGE_ALLOWED_COMMA_RE = re.compile(r"，\s*(请稍|预计|大约|约需)")
_MD_LINE_PREFIX_RE = re.compile(r"^(?:#{1,6}\s+|[0-9]{1,3}[.、）)]\s*|[-*+•·]\s+|>\s*)")
_MD_TABLE_SEP_LINE_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_MD_FENCE_LINE_RE = re.compile(r"^\s*(?:`{3,}|~{3,})([A-Za-z0-9_+#.-]*)\s*$")
_MD_SYNTAX_CHAR_RE = re.compile(r"[`*_~#>|•·\-]")
_ELLIPSIS_SPLIT_RE = re.compile(r"(?:\.{3,}|…+)")
_STANDALONE_LIST_MARKER_RE = re.compile(r"^(?:[0-9]{1,3}[.、）)]|[-*+•·])$")
_BUBBLE_AUX_LABELS = frozenset({"展开", "展开全文", "展开全部", "收起", "复制", "复制代码"})
_BENIGN_SYSTEM_OVERLAY_PACKAGES = frozenset(
    {
        "com.android.systemui",
        "android",
        "com.miui.rom",
        "miui.systemui.plugin",
    }
)


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _norm_md(text: str) -> str:
    kept_lines = [
        ln for ln in (text or "").splitlines() if not _MD_TABLE_SEP_LINE_RE.match(ln)
    ]
    return re.sub(r"[\s`*_~#>|•·\-]+", "", "\n".join(kept_lines))


def _is_prompt_echo(
    norm_candidate: str,
    norm_prompt: str,
    prompt_lines_norm: Optional[Set[str]] = None,
) -> bool:
    if not norm_prompt or not norm_candidate:
        return False
    if norm_candidate == norm_prompt:
        return True
    if prompt_lines_norm and norm_candidate in prompt_lines_norm:
        return True
    stripped = norm_candidate.rstrip(".…")
    if len(stripped) >= 8 and (norm_prompt.startswith(stripped) or stripped in norm_prompt):
        return True
    return False


class _PromptEchoMatcher:
    """
    Synchronized monotonic forward-consuming prompt echo matcher for single-node,
    tail/middle-ellipsis collapsed, code-block, Markdown-table, inline-styled, and
    multi-paragraph user prompt bubbles.

    Maintains character-level lockstep cursors between `prompt_norm` and `prompt_md_norm` so:
    1. All split paragraphs, table cells, inline code spans, closing braces (`}`), and
       middle-ellipsis summaries (`头部...尾部`) of the user bubble are recognized as prompt echoes.
    2. Once consumed, subsequent AI reply text repeating words/phrases from the prompt is never swallowed.
    """

    def __init__(self, prompt: Optional[str]) -> None:
        raw = prompt or ""
        norm_chars: List[str] = []
        md_chars: List[str] = []
        norm_to_md: List[int] = []
        md_to_norm: List[int] = [0]

        self.exact_lines: Set[str] = set()
        self.md_stripped_lines: Set[str] = set()
        self.md_lines: Set[str] = set()
        self.fence_langs: Set[str] = set()

        for line in raw.splitlines():
            is_table_sep = bool(_MD_TABLE_SEP_LINE_RE.match(line))
            m_fence = _MD_FENCE_LINE_RE.match(line)
            if m_fence and m_fence.group(1):
                lang_md = _norm_md(m_fence.group(1))
                if lang_md:
                    self.fence_langs.add(lang_md)
                    self.md_lines.add(lang_md)

            for ch in line:
                if ch.isspace():
                    continue
                norm_to_md.append(len(md_chars))
                norm_chars.append(ch)
                if not is_table_sep and not _MD_SYNTAX_CHAR_RE.match(ch):
                    md_chars.append(ch)
                    md_to_norm.append(len(norm_chars))

            if is_table_sep:
                continue
            ln = _norm_text(line)
            if ln:
                self.exact_lines.add(ln)
            stripped_line = _MD_LINE_PREFIX_RE.sub("", line.strip())
            ln_s = _norm_text(stripped_line)
            if ln_s:
                self.md_stripped_lines.add(ln_s)
            ln_md = _norm_md(stripped_line)
            if ln_md:
                self.md_lines.add(ln_md)
            if "|" in line:
                for cell in line.split("|"):
                    c_md = _norm_md(cell)
                    if c_md:
                        self.md_lines.add(c_md)

        norm_to_md.append(len(md_chars))
        self.prompt_norm = "".join(norm_chars)
        self.prompt_md_norm = "".join(md_chars)
        self._norm_to_md = norm_to_md
        self._md_to_norm = md_to_norm
        self.norm_pos = 0
        self.md_pos = 0
        self.started = False

    def reset(self) -> None:
        self.norm_pos = 0
        self.md_pos = 0
        self.started = False

    @property
    def remaining_norm(self) -> str:
        return self.prompt_norm[self.norm_pos :]

    @property
    def remaining_md_norm(self) -> str:
        return self.prompt_md_norm[self.md_pos :]

    def _advance_norm(self, new_norm_pos: int) -> None:
        clamped = max(self.norm_pos, min(len(self.prompt_norm), new_norm_pos))
        self.norm_pos = clamped
        self.md_pos = max(self.md_pos, self._norm_to_md[clamped])
        self.started = True

    def _advance_md(self, new_md_pos: int) -> None:
        clamped = max(self.md_pos, min(len(self.prompt_md_norm), new_md_pos))
        self.md_pos = clamped
        self.norm_pos = max(self.norm_pos, self._md_to_norm[clamped])
        self.started = True

    def _advance_to_end(self) -> None:
        self.norm_pos = len(self.prompt_norm)
        self.md_pos = len(self.prompt_md_norm)
        self.started = True

    def consume(self, raw_candidate: str) -> bool:
        if not self.prompt_norm:
            return False
        nt = _norm_text(raw_candidate)
        if not nt:
            return False

        rem_norm = self.remaining_norm
        rem_md = self.remaining_md_norm
        if not rem_norm and not rem_md:
            return False

        # 1. Immediate front-anchored prefix match (handles inline code/bold splits, table cells, and closing `}`)
        if rem_norm:
            lead_skip = 0
            while lead_skip < len(rem_norm) and _MD_SYNTAX_CHAR_RE.match(rem_norm[lead_skip]):
                lead_skip += 1
            if (len(nt) >= 2 or (self.started and len(nt) >= 1)) and rem_norm[lead_skip:].startswith(nt):
                self._advance_norm(self.norm_pos + lead_skip + len(nt))
                return True

        stripped_raw = _MD_LINE_PREFIX_RE.sub("", (raw_candidate or "").strip())
        md_cand = _norm_md(stripped_raw)
        if md_cand and rem_md:
            if (len(md_cand) >= 2 or (self.started and len(md_cand) >= 1)) and rem_md.startswith(md_cand):
                self._advance_md(self.md_pos + len(md_cand))
                return True
            for lang in self.fence_langs:
                if rem_md.startswith(lang) and (len(md_cand) >= 2) and rem_md[len(lang) :].startswith(md_cand):
                    self._advance_md(self.md_pos + len(lang) + len(md_cand))
                    return True

        # 2. Exact line / table cell / >= 8-char monotonic substring match
        stripped = nt.rstrip(".…")
        eligible_norm = (
            nt == self.prompt_norm
            or (len(nt) >= 2 and (nt in self.exact_lines or nt in self.md_stripped_lines))
            or (self.started and nt in self.exact_lines)
            or len(stripped) >= 8
        )
        if eligible_norm and rem_norm:
            idx = rem_norm.find(nt)
            if idx != -1:
                self._advance_norm(self.norm_pos + idx + len(nt))
                return True

        md_stripped = md_cand.rstrip(".…")
        eligible_md = bool(md_cand) and (
            md_cand == self.prompt_md_norm
            or (len(md_cand) >= 2 and md_cand in self.md_lines)
            or len(md_stripped) >= 8
        )
        if eligible_md and rem_md:
            idx_m = rem_md.find(md_cand)
            if idx_m != -1:
                self._advance_md(self.md_pos + idx_m + len(md_cand))
                return True

        # 3. Collapsed user bubble with trailing or middle ellipsis (`头部...` or `头部...尾部`)
        if "..." in (raw_candidate or "") or "…" in (raw_candidate or ""):
            if stripped != nt and len(stripped) >= 6 and rem_norm and stripped in rem_norm:
                self._advance_to_end()
                return True
            if md_stripped != md_cand and len(md_stripped) >= 6 and rem_md and md_stripped in rem_md:
                self._advance_to_end()
                return True

            parts = _ELLIPSIS_SPLIT_RE.split(raw_candidate or "")
            if len(parts) >= 2:
                head_n = _norm_text(parts[0])
                tail_n = _norm_text(parts[-1])
                if len(head_n) >= 5 and len(tail_n) >= 4 and rem_norm:
                    idx_h = rem_norm.find(head_n)
                    if idx_h != -1:
                        idx_t = rem_norm.find(tail_n, idx_h + len(head_n))
                        if idx_t != -1:
                            self._advance_norm(self.norm_pos + idx_t + len(tail_n))
                            return True
                head_md = _norm_md(parts[0])
                tail_md = _norm_md(parts[-1])
                if len(head_md) >= 5 and len(tail_md) >= 4 and rem_md:
                    idx_hm = rem_md.find(head_md)
                    if idx_hm != -1:
                        idx_tm = rem_md.find(tail_md, idx_hm + len(head_md))
                        if idx_tm != -1:
                            self._advance_md(self.md_pos + idx_tm + len(tail_md))
                            return True

        return False


def _node_allowed_for_chat(node: UiNode, expected_pkg: Optional[str]) -> bool:
    """
    Restrict conversation/marker extraction to the target chat app package while
    remaining compatible with synthetic unit-test XML nodes where `package=""`.
    """
    if not node.package:
        return True
    if node.package in NON_CHAT_SYSTEM_PACKAGES or is_ime_package(node.package):
        return False
    if expected_pkg and node.package != expected_pkg:
        return False
    return True


def _is_home_greeting(raw_text: str, greeting_norm_stripped: Set[str]) -> bool:
    s = (raw_text or "").strip()
    if not s or not greeting_norm_stripped:
        return False
    nt_s = _norm_text(s).rstrip("？?！!。.~～")
    if nt_s in greeting_norm_stripped:
        return True
    if len(s) <= 80 and nt_s.replace("，", "").startswith("嗨我是千问写文档"):
        return True
    if len(s) <= 48 and nt_s.startswith(("嗨", "你好", "您好")):
        if any(len(g) >= 7 and nt_s.endswith(g) for g in greeting_norm_stripped):
            return True
    if len(s) <= 64:
        rem = nt_s
        for g in sorted(greeting_norm_stripped, key=len, reverse=True):
            if g and g in rem:
                rem = rem.replace(g, "")
        rem = rem.strip("？?！!。.~～，,、")
        if not rem:
            return True
    return False


def _is_busy_status_badge(text: str, profile: AppProfile) -> Optional[str]:
    """
    Return the matched busy substring ONLY if `text` looks like a genuine short UI
    status badge (e.g. `思考中...`, `正在绘制中，请稍候`, `执行脚本中 >`), never a natural-language
    sentence or paragraph that merely mentions words like `正在生成` or `正在思考`.
    """
    s = (text or "").strip()
    if not s or len(s) > 24 or "\n" in s:
        return None
    if any(p in s for p in ("。", "？", "?", "！", "!")):
        return None
    if "，" in s and not _BUSY_BADGE_ALLOWED_COMMA_RE.search(s):
        return None
    pill = s.rstrip(" >›»·.…")
    if pill and pill in getattr(profile, "tool_busy_pills", ()):
        return pill
    for sub in profile.busy_text_substrings:
        if sub in s:
            return sub
    return None


def _is_deepseek_ghost_stop(
    nodes: Sequence[UiNode],
    target_pkg: Optional[str],
) -> bool:
    """
    DeepSeek's Jetpack Compose Crossfade occasionally retains a stale 0-alpha `View(desc="停止",
    clickable=False)` beside the restored idle `切换至语音` voice icon right after finishing a turn.
    Treat it as a ghost only when NO clickable stop button exists and idle `切换至语音` is visible.
    """
    if target_pkg != "com.deepseek.chat":
        return False
    saw_ghost_stop = False
    saw_idle_voice = False
    for n in nodes:
        if not n.is_visible:
            continue
        if n.y1 >= 1800 and n.desc in ("切换至语音", "切换至语音输入"):
            saw_idle_voice = True
        if n.y1 >= 230 and n.width <= 360 and n.height <= 260 and n.desc in ("取消", "停止", "停止生成", "停止回答", "暂停生成"):
            if n.clickable or n.desc != "停止":
                return False
            saw_ghost_stop = True
    return saw_ghost_stop and saw_idle_voice


def has_active_busy_control(
    nodes: Sequence[UiNode],
    profile: AppProfile,
    expected_pkg: Optional[str] = None,
) -> Optional[str]:
    """Check whether an explicit stop/cancel generation button (`取消`/`停止生成`/etc.) is active."""
    busy_desc_set = set(profile.busy_descs)
    target_pkg = expected_pkg or profile.package
    for n in nodes:
        if not n.is_visible or not n.enabled or not _node_allowed_for_chat(n, target_pkg):
            continue
        if n.y1 >= 230 and n.width <= 360 and n.height <= 260 and n.desc in busy_desc_set:
            return n.desc
    return None


def count_done_markers(
    nodes: Sequence[UiNode],
    profile: AppProfile,
    expected_pkg: Optional[str] = None,
) -> int:
    """Count visible completion action markers on screen (used as pre-send baseline in multi-turn chats)."""
    done_desc_set = set(profile.done_descs)
    done_text_set = set(profile.done_texts)
    target_pkg = expected_pkg or profile.package
    count = 0
    for n in nodes:
        if not n.is_visible or n.y1 < 240 or not _node_allowed_for_chat(n, target_pkg):
            continue
        if n.desc in done_desc_set or n.text in done_text_set:
            count += 1
    return count


ADAPTIVE_INITIAL_SLEEP: float = 3.0
ADAPTIVE_POLL_SCHEDULE: Tuple[float, ...] = (1.5, 2.0, 2.5, 3.0, 3.5, 4.0)
ADAPTIVE_MARKER_CONFIRM_SLEEP: float = 1.5


@dataclass(frozen=True)
class CompletionConfig:
    """
    Streaming completion polling configuration running completely inside Python (zero LLM tokens).
    Defaults via `for_profile()` use adaptive early probing (`3.0s` initial sleep + progressive
    backoff) for fast short-answer detection while keeping conservative multi-poll stability
    intervals for long replies / thinking pauses. Explicit `initial_sleep` / `poll_interval`
    overrides remain fully supported.
    """

    initial_sleep: float = 15.0
    poll_interval: float = 4.5
    timeout: float = 90.0
    marker_confirm_sleep: float = 2.0
    stable_polls_with_marker: int = 1
    stable_polls_text_only: int = 2
    max_consecutive_dump_errors: int = 4
    adaptive_poll_schedule: Tuple[float, ...] = ()
    auto_allow_location: bool = True

    def next_active_poll_sleep(self, step: int) -> float:
        if not self.adaptive_poll_schedule:
            return self.poll_interval
        idx = max(0, min(int(step), len(self.adaptive_poll_schedule) - 1))
        return min(self.poll_interval, self.adaptive_poll_schedule[idx])

    @classmethod
    def for_profile(
        cls,
        profile: AppProfile,
        initial_sleep: Optional[float] = None,
        poll_interval: Optional[float] = None,
        timeout: Optional[float] = None,
        *,
        adaptive: Optional[bool] = None,
        auto_allow_location: bool = True,
    ) -> "CompletionConfig":
        use_adaptive = (
            initial_sleep is None and poll_interval is None
            if adaptive is None
            else bool(adaptive)
        )
        if use_adaptive:
            init_s = ADAPTIVE_INITIAL_SLEEP if initial_sleep is None else float(initial_sleep)
            poll_s = profile.poll_interval if poll_interval is None else float(poll_interval)
            schedule = tuple(min(step, poll_s) for step in ADAPTIVE_POLL_SCHEDULE)
            confirm_s = min(ADAPTIVE_MARKER_CONFIRM_SLEEP, poll_s)
        else:
            init_s = profile.initial_sleep if initial_sleep is None else float(initial_sleep)
            poll_s = profile.poll_interval if poll_interval is None else float(poll_interval)
            schedule = ()
            confirm_s = 2.0
        tout_s = profile.timeout if timeout is None else float(timeout)
        if init_s < 0:
            raise ValueError("initial_sleep must be >= 0.")
        if poll_s <= 0:
            raise ValueError("poll_interval must be > 0.")
        if tout_s <= 0:
            raise ValueError("timeout must be > 0.")
        return cls(
            initial_sleep=init_s,
            poll_interval=poll_s,
            timeout=tout_s,
            marker_confirm_sleep=confirm_s,
            adaptive_poll_schedule=schedule,
            auto_allow_location=bool(auto_allow_location),
        )


@dataclass(frozen=True)
class CompletionResult:
    ok: bool
    status: str  # "completed" | "timeout" | "needs_agent" | "blocked"
    reason: str
    elapsed_sec: float
    polls: int
    completion_signal: Optional[str] = None
    reply_preview: str = ""
    reply_texts: Tuple[str, ...] = ()
    message: str = ""
    blocker: Optional[BlockerInfo] = None
    ui_digest: List[Dict[str, Any]] = field(default_factory=list)
    last_nodes: Tuple[UiNode, ...] = field(default=(), repr=False)
    observed_package: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": self.ok,
            "status": self.status,
            "reason": self.reason,
            "elapsed_sec": round(self.elapsed_sec, 2),
            "polls": self.polls,
        }
        if self.completion_signal:
            out["completion_signal"] = self.completion_signal
        if self.message:
            out["message"] = self.message
        if self.reply_preview:
            out["reply_preview"] = self.reply_preview
        if self.blocker:
            out["blocker"] = self.blocker.to_dict()
        if not self.ok and self.ui_digest:
            out["ui_digest"] = self.ui_digest
        return out


def _analyze_turn_state(
    nodes: Sequence[UiNode],
    profile: AppProfile,
    prompt: Optional[str] = None,
    baseline_texts: Optional[Sequence[str]] = None,
    baseline_done_count: int = 0,
    expected_pkg: Optional[str] = None,
    *,
    precomputed_chrome_norm: Optional[Set[str]] = None,
    precomputed_greeting_norm: Optional[Tuple[Set[str], Set[str]]] = None,
    precomputed_echo_matcher: Optional[_PromptEchoMatcher] = None,
) -> Tuple[List[str], List[str], bool, Optional[str], bool, Optional[str], bool]:
    """
    Analyze visible UI nodes for a single polling tick.

    Returns:
      `(content_texts, novel_texts, is_busy, busy_hit, has_current_done_marker, done_hit, has_reply)`
    """
    target_pkg = expected_pkg or profile.package
    app_nodes = [n for n in nodes if _node_allowed_for_chat(n, target_pkg)]

    if precomputed_chrome_norm is not None:
        chrome_norm = precomputed_chrome_norm
    else:
        chrome_norm = {
            _norm_text(t)
            for t in (
                profile.chrome_texts
                + profile.input_placeholders
                + profile.send_texts
            )
            if t
        }
    if precomputed_greeting_norm is not None:
        greeting_norm, greeting_norm_stripped = precomputed_greeting_norm
    else:
        greeting_norm = {_norm_text(t) for t in profile.home_greeting_markers if t}
        greeting_norm_stripped = {g.rstrip("？?！!。.~～") for g in greeting_norm if g}
    if precomputed_echo_matcher is not None:
        echo_matcher = precomputed_echo_matcher
        echo_matcher.reset()
    else:
        echo_matcher = _PromptEchoMatcher(prompt)

    # Exclude inline tool composer cards (e.g. Qwen `PPT创作` / `AI写作` tool sheet with `content-desc="关闭工具"`),
    # whose template chips and option controls sit inside the bottom composer panel (`y1 >= close_btn.y1 - 24`)
    # rather than in the conversation message stream.
    tool_close_ys = [
        n.y1 for n in app_nodes if n.is_visible and n.desc == "关闭工具" and n.y1 >= 400
    ]
    tool_composer_top_y: Optional[int] = (min(tool_close_ys) - 24) if tool_close_ys else None

    edit_boxes = [
        n.bounds for n in app_nodes if n.is_visible and "EditText" in n.cls and n.y1 >= 1400
    ]
    bottom_chrome_ys = [
        n.y1
        for n in app_nodes
        if n.is_visible and n.text and "EditText" not in n.cls and n.y1 >= 1700 and _norm_text(n.text) in chrome_norm
    ]

    content_nodes: List[UiNode] = []
    for n in app_nodes:
        if not n.is_visible or not n.text:
            continue
        if "EditText" in n.cls:
            continue
        # Exclude top Android status bar + app navigation bar (y <= 225)
        if n.y2 <= 225:
            continue
        if tool_composer_top_y is not None and n.y1 >= tool_composer_top_y:
            continue
        if edit_boxes:
            cx, cy = n.center
            if any(ex1 <= cx <= ex2 and ey1 <= cy <= ey2 for ex1, ey1, ex2, ey2 in edit_boxes):
                continue
        nt = _norm_text(n.text)
        if not nt or nt in chrome_norm:
            continue
        if (
            bottom_chrome_ys
            and n.y1 >= 1700
            and len(n.text.strip()) <= 14
            and n.height <= 80
            and any(abs(n.y1 - cy) <= 28 for cy in bottom_chrome_ys)
        ):
            continue
        content_nodes.append(n)

    content_texts = [n.text for n in content_nodes]

    greeting_nodes = [
        n for n in content_nodes if _is_home_greeting(n.text, greeting_norm_stripped)
    ]

    baseline_counts: Counter = Counter(_norm_text(t) for t in (baseline_texts or ()) if _norm_text(t))
    novel_nodes: List[UiNode] = []
    prompt_echo_nodes: List[UiNode] = []
    busy_badge_candidates: List[Tuple[UiNode, str]] = []
    echo_closed = False

    for n in content_nodes:
        nt = _norm_text(n.text)
        if baseline_counts[nt] > 0:
            baseline_counts[nt] -= 1
            continue
        stripped_txt = n.text.strip()
        if prompt_echo_nodes and not echo_closed and stripped_txt in _BUBBLE_AUX_LABELS:
            max_pe_y2 = max(pe.y2 for pe in prompt_echo_nodes)
            if n.y1 <= max_pe_y2 + 64:
                prompt_echo_nodes.append(n)
                continue
        if not echo_closed and echo_matcher.consume(n.text):
            prompt_echo_nodes.append(n)
            continue
        badge_sub = _is_busy_status_badge(n.text, profile)
        if badge_sub is not None:
            busy_badge_candidates.append((n, badge_sub))
            if prompt_echo_nodes:
                echo_closed = True
            continue
        if prompt_echo_nodes and not _STANDALONE_LIST_MARKER_RE.match(stripped_txt):
            max_pe_y2 = max(pe.y2 for pe in prompt_echo_nodes)
            if n.y1 >= max_pe_y2 - 8:
                echo_closed = True
        novel_nodes.append(n)

    # Absorb standalone list bullet/number glyph nodes (`1.`, `•`) adjacent to a matched prompt echo row
    if prompt_echo_nodes and novel_nodes:
        filtered_novel: List[UiNode] = []
        for n in novel_nodes:
            if _STANDALONE_LIST_MARKER_RE.match(n.text.strip()) and any(
                abs(n.y1 - pe.y1) <= 24 and n.x2 <= pe.x1 + 36 for pe in prompt_echo_nodes
            ):
                prompt_echo_nodes.append(n)
            else:
                filtered_novel.append(n)
        novel_nodes = filtered_novel

    # Also check compact content-desc busy badges on non-text views (excluding prompt/chrome)
    for n in app_nodes:
        if not n.is_visible or n.text or not n.desc or n.y2 <= 225:
            continue
        badge_sub = _is_busy_status_badge(n.desc, profile)
        if badge_sub is not None:
            busy_badge_candidates.append((n, badge_sub))

    prompt_anchor_y: Optional[int] = (
        max(n.y1 for n in prompt_echo_nodes) if prompt_echo_nodes else None
    )

    # Locate completion markers belonging specifically to the CURRENT turn (never Turn 1's old buttons above Turn 2!)
    done_desc_set = set(profile.done_descs)
    done_text_set = set(profile.done_texts)
    all_done_nodes: List[Tuple[UiNode, str]] = []
    for n in app_nodes:
        if not n.is_visible or n.y1 < 240:
            continue
        if n.desc in done_desc_set:
            all_done_nodes.append((n, f"desc={n.desc}"))
        elif n.text in done_text_set:
            all_done_nodes.append((n, f"text={n.text}"))

    current_done_hits: List[Tuple[UiNode, str]] = []
    if prompt_anchor_y is not None:
        current_done_hits = [(n, tag) for n, tag in all_done_nodes if n.y1 >= prompt_anchor_y]
    elif novel_nodes:
        min_novel_y = min(n.y1 for n in novel_nodes)
        current_done_hits = [(n, tag) for n, tag in all_done_nodes if n.y2 >= min_novel_y]
    elif baseline_texts:
        if len(all_done_nodes) > baseline_done_count:
            current_done_hits = all_done_nodes[baseline_done_count:]
    else:
        current_done_hits = all_done_nodes

    has_done_marker = bool(current_done_hits)
    done_hit = current_done_hits[-1][1] if current_done_hits else None

    busy_ctrl = has_active_busy_control(app_nodes, profile, expected_pkg=target_pkg)

    # Guard against blank new-chat home screen WITHOUT swallowing active AI replies that
    # contain phrases like "我是千问" or "为你推荐":
    # On a genuine blank home page, the hero greeting sits in the upper-middle hero zone
    # (`y1 >= 360`) with zero conversation bubbles above it, no prompt echo, no baseline,
    # no active generation, and at most a toolbar attached to the greeting itself.
    greeting_set = set(greeting_nodes)
    non_greeting_content = [c for c in content_nodes if c not in greeting_set]
    has_large_media = any(
        n.is_visible and n.y1 >= 240 and n.y2 <= 2050 and n.area >= 90000
        and ("Image" in n.short_cls or "WebView" in n.short_cls)
        for n in app_nodes
    )
    first_greeting = min(greeting_nodes, key=lambda g: g.y1) if greeting_nodes else None
    has_content_above_greeting = bool(
        first_greeting is not None
        and any(c.y2 <= first_greeting.y1 for c in non_greeting_content)
    )
    is_blank_home_screen = bool(
        first_greeting is not None
        and first_greeting.y1 >= 360
        and not has_content_above_greeting
        and not baseline_texts
        and baseline_done_count == 0
        and not prompt_echo_nodes
        and (not has_done_marker or (not non_greeting_content and not has_large_media))
        and busy_ctrl is None
        and not busy_badge_candidates
    )
    if is_blank_home_screen:
        return [], [], False, None, False, None, False

    novel_texts = [n.text for n in novel_nodes]

    # Busy check:
    # 1. Explicit stop/cancel button (`取消` / `停止生成` / etc.) always means busy,
    #    except DeepSeek's stale non-clickable Compose Crossfade ghost `停止` beside idle `切换至语音`.
    # 2. Short status badge (`思考中...` / `正在绘制...` / `执行脚本中 >`) at/below prompt means busy
    #    ONLY while no current-turn completion bar has appeared below the reply.
    if busy_ctrl is not None and has_done_marker and bool(novel_texts) and _is_deepseek_ghost_stop(app_nodes, target_pkg):
        busy_ctrl = None
    if busy_ctrl is not None:
        return content_texts, novel_texts, True, f"desc={busy_ctrl}", False, None, bool(novel_texts)

    if not has_done_marker:
        min_busy_y = prompt_anchor_y if prompt_anchor_y is not None else 230
        for bn, bsub in busy_badge_candidates:
            if bn.y1 >= min_busy_y:
                return content_texts, novel_texts, True, f"text={bsub}", False, None, bool(novel_texts)

    # Reply presence check:
    # - True if novel reply text appeared beyond baseline & prompt echo.
    # - Or if a pure-media/card reply produced a genuinely NEW/post-prompt completion marker
    #   (never triggered by Turn 1's stale markers sitting above Turn 2's prompt!).
    if novel_texts:
        has_reply = True
    elif has_done_marker:
        if prompt_anchor_y is not None:
            has_reply = True
        elif baseline_texts or baseline_done_count > 0:
            has_reply = len(all_done_nodes) > baseline_done_count
        elif not prompt and not is_blank_home_screen:
            has_reply = bool(non_greeting_content) or has_large_media
        else:
            has_reply = False
    else:
        has_reply = False

    return content_texts, novel_texts, False, None, has_done_marker, done_hit, has_reply


def extract_conversation_texts(
    nodes: Sequence[UiNode],
    profile: AppProfile,
    prompt: Optional[str] = None,
    baseline_texts: Optional[Sequence[str]] = None,
    expected_pkg: Optional[str] = None,
) -> Tuple[List[str], List[str]]:
    """
    Extract `(all_content_texts, novel_reply_texts)` from visible UI nodes,
    filtering top navigation chrome, input boxes, and static bottom capsule bars.
    Uses multiset (`Counter`) subtraction against `baseline_texts` so repeated
    phrases in multi-turn conversations are still recognized when newly emitted.
    """
    content_texts, novel_texts, *_ = _analyze_turn_state(
        nodes=nodes,
        profile=profile,
        prompt=prompt,
        baseline_texts=baseline_texts,
        expected_pkg=expected_pkg,
    )
    return content_texts, novel_texts


def _build_reply_preview(texts: Sequence[str], max_chars: int = 180) -> str:
    joined = " ".join(t.strip() for t in texts if t and t.strip())
    if len(joined) <= max_chars:
        return joined
    return joined[:max_chars] + "..."


def _screen_error(state: DeviceStateSnapshot) -> Optional[Tuple[str, str]]:
    if state.wakefulness in ("Asleep", "Dozing"):
        return ("SCREEN_ASLEEP", "Device screen is asleep; pass --wake or wake screen before waiting for completion.")
    if state.locked:
        return ("DEVICE_LOCKED", "Device lockscreen/keyguard is active; unlock device before waiting for completion.")
    return None


def _inspect_nodes_package_drift(
    nodes: Sequence[UiNode],
    expected_pkg: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    """
    Verify from dumped XML nodes that the target chat app has not crashed to launcher,
    switched away, or been occluded by a foreign floating/split-screen app window,
    while keeping synthetic `package=""` test nodes valid.

    Returns `(bad_observed_package, updated_expected_pkg)`.
    """
    non_empty_pkgs = {n.package for n in nodes if n.is_visible and n.package}
    if not non_empty_pkgs:
        return None, expected_pkg

    launcher_or_settings = sorted(
        p for p in non_empty_pkgs if p in NON_CHAT_SYSTEM_PACKAGES and p != "com.android.systemui"
    )
    if launcher_or_settings:
        return launcher_or_settings[0], expected_pkg

    app_pkgs = sorted(
        p
        for p in non_empty_pkgs
        if p not in NON_CHAT_SYSTEM_PACKAGES
        and p not in _BENIGN_SYSTEM_OVERLAY_PACKAGES
        and not is_ime_package(p)
    )

    if expected_pkg:
        foreign_apps = [p for p in app_pkgs if p != expected_pkg]
        if foreign_apps:
            return foreign_apps[0], expected_pkg
        if expected_pkg not in non_empty_pkgs:
            non_ime = sorted(
                p
                for p in non_empty_pkgs
                if p not in _BENIGN_SYSTEM_OVERLAY_PACKAGES and not is_ime_package(p)
            )
            observed = non_ime[0] if non_ime else sorted(non_empty_pkgs)[0]
            return observed, expected_pkg
        return None, expected_pkg

    if not app_pkgs:
        non_ime = sorted(p for p in non_empty_pkgs if not is_ime_package(p))
        return (non_ime[0] if non_ime else sorted(non_empty_pkgs)[0]), None
    if len(app_pkgs) > 1:
        return app_pkgs[1], app_pkgs[0]
    return None, app_pkgs[0]


def _comp_fail(
    reason: str,
    *,
    status: str = "needs_agent",
    elapsed_sec: float = 0.0,
    polls: int = 0,
    message: str = "",
    reply_preview: str = "",
    reply_texts: Tuple[str, ...] = (),
    blocker: Optional[BlockerInfo] = None,
    ui_nodes: Optional[Sequence[UiNode]] = None,
    observed_package: Optional[str] = None,
) -> CompletionResult:
    return CompletionResult(
        ok=False,
        status=status,
        reason=reason,
        elapsed_sec=elapsed_sec,
        polls=polls,
        reply_preview=reply_preview,
        reply_texts=reply_texts,
        message=message,
        blocker=blocker,
        ui_digest=build_ui_digest(ui_nodes) if ui_nodes is not None else [],
        last_nodes=tuple(ui_nodes) if ui_nodes is not None else (),
        observed_package=observed_package,
    )


def _poll_dump_nodes(
    adb: AdbClient,
    prefetched_nodes: Optional[List[UiNode]],
    *,
    state: DeviceStateSnapshot,
    last_nodes: Sequence[UiNode],
    consecutive_dump_errors: int,
    max_errors: int,
    wake: bool,
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
    start_ts: float,
    polls: int,
) -> Tuple[
    Optional[List[UiNode]],
    Optional[List[UiNode]],
    int,
    bool,
    DeviceStateSnapshot,
    Optional[CompletionResult],
]:
    """Fetch UI nodes (reusing any prefetched agent snapshot) and handle dump errors/screen checks."""
    try:
        if prefetched_nodes is not None:
            return prefetched_nodes, None, 0, False, state, None
        return _dump_nodes(adb), None, 0, False, state, None
    except (AdbError, ValueError) as exc:
        consecutive_dump_errors += 1
        is_idle_busy = isinstance(exc, AdbError) and exc.code == "UI_DUMP_IDLE_BUSY"
        if not is_idle_busy:
            state = preflight_device_state(adb, wake, sleep_fn)
            screen_err = _screen_error(state)
            if screen_err is not None:
                return (
                    None,
                    None,
                    consecutive_dump_errors,
                    False,
                    state,
                    _comp_fail(
                        screen_err[0],
                        elapsed_sec=clock_fn() - start_ts,
                        polls=polls,
                        message=screen_err[1],
                        ui_nodes=last_nodes,
                    ),
                )
        if consecutive_dump_errors >= max_errors:
            return (
                None,
                None,
                consecutive_dump_errors,
                is_idle_busy,
                state,
                _comp_fail(
                    "UI_DUMP_UNAVAILABLE",
                    elapsed_sec=clock_fn() - start_ts,
                    polls=polls,
                    message=f"Repeated uiautomator dump failures ({consecutive_dump_errors}x).",
                    ui_nodes=last_nodes,
                ),
            )
        return None, None, consecutive_dump_errors, is_idle_busy, state, None


def _preflight_completion_wait(
    adb: AdbClient,
    profile: AppProfile,
    foreground_pkg: Optional[str],
    wake: bool,
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
    start_ts: float,
    initial_state: Optional[DeviceStateSnapshot],
) -> Tuple[Optional[DeviceStateSnapshot], Optional[str], Optional[CompletionResult]]:
    if initial_state is not None and not (wake and initial_state.wakefulness in ("Asleep", "Dozing")):
        state = initial_state
    else:
        state = preflight_device_state(adb, wake, sleep_fn)
    screen_err = _screen_error(state)
    if screen_err is not None:
        return None, None, _comp_fail(screen_err[0], elapsed_sec=clock_fn() - start_ts, message=screen_err[1])

    if state.notification_shade_open:
        return None, None, _comp_fail(
            "NOTIFICATION_SHADE_OPEN",
            elapsed_sec=clock_fn() - start_ts,
            message="System notification shade / control center is covering the screen; collapse it before waiting.",
        )

    eff_fg = state.foreground_package or foreground_pkg
    if eff_fg in NON_CHAT_SYSTEM_PACKAGES:
        return None, None, _comp_fail(
            "WRONG_FOREGROUND_APP",
            elapsed_sec=clock_fn() - start_ts,
            message=(
                f"Device is currently on system/launcher package {eff_fg!r}, not an open chat app. "
                "Agent should open/switch to the target chat app first."
            ),
            observed_package=eff_fg,
        )
    if profile.package and eff_fg and eff_fg != profile.package:
        return None, None, _comp_fail(
            "WRONG_FOREGROUND_APP",
            elapsed_sec=clock_fn() - start_ts,
            message=(
                f"Expected foreground package {profile.package!r} ({profile.display_name}), "
                f"but found {eff_fg!r}."
            ),
            observed_package=eff_fg,
        )
    return state, (profile.package or eff_fg), None


def _validate_poll_screen_and_blockers(
    adb: AdbClient,
    nodes: Sequence[UiNode],
    polls: int,
    state: DeviceStateSnapshot,
    expected_pkg: Optional[str],
    profile: AppProfile,
    wake: bool,
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
    start_ts: float,
    *,
    auto_allow_location: bool = True,
) -> Tuple[DeviceStateSnapshot, Optional[str], Optional[CompletionResult], List[UiNode]]:
    cur_nodes = list(nodes)

    def _poll_err(
        reason: str,
        message: str,
        *,
        status: str = "needs_agent",
        blocker: Optional[BlockerInfo] = None,
        observed_package: Optional[str] = None,
    ) -> Tuple[DeviceStateSnapshot, Optional[str], CompletionResult, List[UiNode]]:
        return (
            state,
            expected_pkg,
            _comp_fail(
                reason,
                status=status,
                elapsed_sec=clock_fn() - start_ts,
                polls=polls,
                message=message,
                blocker=blocker,
                ui_nodes=cur_nodes,
                observed_package=observed_package,
            ),
            cur_nodes,
        )

    drifted_pkg, next_expected_pkg = _inspect_nodes_package_drift(cur_nodes, expected_pkg)
    has_systemui_body = any(
        n.is_visible and n.package == "com.android.systemui" and n.y2 > 225 for n in cur_nodes
    )
    if polls == 1 or not cur_nodes or drifted_pkg is not None or has_systemui_body:
        state = preflight_device_state(adb, wake, sleep_fn)
        screen_err = _screen_error(state)
        if screen_err is not None:
            return _poll_err(screen_err[0], screen_err[1])
        poll_fg = state.foreground_package
    else:
        poll_fg = next_expected_pkg or expected_pkg or state.foreground_package

    blocker = detect_safety_or_blocker(
        cur_nodes,
        foreground_pkg=poll_fg or expected_pkg,
        check_privacy=True,
    )
    if (
        blocker is not None
        and blocker.reason == "PERMISSION_POPUP"
        and auto_allow_location
        and callable(getattr(adb, "tap", None))
    ):
        allow_btn = find_location_permission_allow_button(cur_nodes)
        if allow_btn is not None:
            adb.tap(*allow_btn.center)
            sleep_fn(0.8)
            state = preflight_device_state(adb, wake, sleep_fn)
            screen_err = _screen_error(state)
            if screen_err is not None:
                return _poll_err(screen_err[0], screen_err[1])
            try:
                cur_nodes = _dump_nodes(adb)
            except (AdbError, ValueError):
                pass
            drifted_pkg, next_expected_pkg = _inspect_nodes_package_drift(cur_nodes, expected_pkg)
            poll_fg = state.foreground_package or next_expected_pkg or expected_pkg
            blocker = detect_safety_or_blocker(
                cur_nodes,
                foreground_pkg=poll_fg or expected_pkg,
                check_privacy=True,
            )

    if blocker is not None:
        return _poll_err(blocker.reason, blocker.message, status=blocker.status, blocker=blocker)

    if state.notification_shade_open:
        return _poll_err(
            "NOTIFICATION_SHADE_OPEN",
            "System notification shade / control center opened during completion wait.",
        )

    if poll_fg in NON_CHAT_SYSTEM_PACKAGES or (
        expected_pkg and poll_fg and poll_fg != expected_pkg
    ):
        return _poll_err(
            "WRONG_FOREGROUND_APP",
            (
                f"Foreground app drifted from {expected_pkg or profile.display_name!r} "
                f"to {poll_fg!r} during completion wait."
            ),
            observed_package=poll_fg,
        )

    expected_pkg = next_expected_pkg
    if drifted_pkg is not None:
        return _poll_err(
            "WRONG_FOREGROUND_APP",
            (
                f"Visible UI belongs to {drifted_pkg!r} instead of target chat app "
                f"{expected_pkg or profile.display_name!r} (app may have crashed to launcher, switched, or been covered by a floating window)."
            ),
            observed_package=drifted_pkg,
        )
    return state, expected_pkg, None, cur_nodes


def _sleep_or_wait_quiet(
    agent: Any,
    wait_sec: float,
    sleep_fn: Callable[[float], None],
    *,
    quiet_ms: int = 550,
    min_wait_ms: Optional[int] = None,
) -> Tuple[Any, Optional[List[UiNode]]]:
    if agent is not None:
        try:
            eff_min = (350 if wait_sec >= 0.4 else max(50, int(wait_sec * 1000))) if min_wait_ms is None else min_wait_ms
            t_ms = max(quiet_ms, int(wait_sec * 1000))
            _, q_nodes, _ = agent.wait_quiet(
                quiet_ms=quiet_ms,
                timeout_ms=t_ms,
                min_wait_ms=min(eff_min, t_ms),
                include_tree=True,
            )
            return agent, q_nodes if q_nodes else None
        except AgentError:
            sleep_fn(wait_sec)
            return None, None
    sleep_fn(wait_sec)
    return agent, None


def wait_for_completion(
    adb: AdbClient,
    profile: AppProfile,
    prompt: Optional[str] = None,
    baseline_texts: Optional[Sequence[str]] = None,
    baseline_done_count: int = 0,
    config: Optional[CompletionConfig] = None,
    foreground_pkg: Optional[str] = None,
    wake: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    *,
    initial_state: Optional[DeviceStateSnapshot] = None,
) -> CompletionResult:
    """
    Token-zero streaming completion detector.

    Runs initial quiet wait + low-frequency XML dumps completely inside Python:
    1. Rejects early/false completion while busy markers (`取消`/`停止`/compact `思考中`/`正在绘制` badges)
       or 60fps UI idle-dump timeouts are present.
    2. Requires genuine current-turn reply content beyond pre-send baseline, Turn 1 markers, & prompt echo.
    3. Completes via either:
       - `marker+stable`: current-turn bottom action bar (`重新生成回答`/`播放朗读`/etc.) visible + confirmed stable
       - `text_stable`: long answer stopped at top (bottom buttons off-screen) with 0 text growth
         across `stable_polls_text_only` consecutive intervals.
    4. Aborts early on asleep/locked screens, notification shade, foreground drift / crash-to-launcher,
       rate-limit queues, network errors, auth/captcha, or payment walls.
    """
    cfg = config or CompletionConfig.for_profile(profile)
    start_ts = clock_fn()
    polls = 0
    consecutive_dump_errors = 0
    stable_intervals = 0
    last_signature: Optional[Tuple[str, ...]] = None
    last_nodes: List[UiNode] = []
    last_novel: List[str] = []
    last_was_busy = False
    saw_any_reply = False

    state_res, expected_pkg, early_err = _preflight_completion_wait(
        adb, profile, foreground_pkg, wake, sleep_fn, clock_fn, start_ts, initial_state
    )
    if early_err is not None:
        return early_err
    assert state_res is not None
    state = state_res

    active_poll_step = 0
    agent = _get_active_agent(adb) if sleep_fn is time.sleep else None
    prefetched_nodes: Optional[List[UiNode]] = None

    if cfg.initial_sleep > 0:
        if agent is not None:
            init_timeout_ms = min(4000, max(700, int(cfg.timeout * 1000)))
            init_min_ms = min(750, max(0, int(cfg.initial_sleep * 1000)))
            agent, prefetched_nodes = _sleep_or_wait_quiet(
                agent, init_timeout_ms / 1000.0, sleep_fn, quiet_ms=650, min_wait_ms=init_min_ms
            )
        else:
            sleep_fn(min(cfg.initial_sleep, cfg.timeout))

    pre_chrome_norm = {
        _norm_text(t)
        for t in (profile.chrome_texts + profile.input_placeholders + profile.send_texts)
        if t
    }
    pre_greeting_norm = {_norm_text(t) for t in profile.home_greeting_markers if t}
    pre_greeting_pair = (pre_greeting_norm, {g.rstrip("？?！!。.~～") for g in pre_greeting_norm if g})
    pre_echo_matcher = _PromptEchoMatcher(prompt)

    while True:
        elapsed = clock_fn() - start_ts
        if elapsed > cfg.timeout and polls > 0:
            break

        polls += 1
        nodes, prefetched_nodes, consecutive_dump_errors, is_idle_busy, state, dump_err = _poll_dump_nodes(
            adb,
            prefetched_nodes,
            state=state,
            last_nodes=last_nodes,
            consecutive_dump_errors=consecutive_dump_errors,
            max_errors=cfg.max_consecutive_dump_errors,
            wake=wake,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
            start_ts=start_ts,
            polls=polls,
        )
        if dump_err is not None:
            return dump_err
        if nodes is None:
            stable_intervals = 0
            last_signature = None
            last_was_busy = is_idle_busy
            rem = cfg.timeout - (clock_fn() - start_ts)
            if rem <= 0:
                break
            err_sleep = cfg.next_active_poll_sleep(active_poll_step)
            active_poll_step += 1
            sleep_fn(min(err_sleep, rem))
            continue
        last_nodes = nodes

        state, expected_pkg, blocker_err, nodes = _validate_poll_screen_and_blockers(
            adb,
            nodes,
            polls,
            state,
            expected_pkg,
            profile,
            wake,
            sleep_fn,
            clock_fn,
            start_ts,
            auto_allow_location=cfg.auto_allow_location,
        )
        if blocker_err is not None:
            return blocker_err
        last_nodes = nodes

        (
            content_texts,
            novel_texts,
            is_busy,
            _,
            has_done_marker,
            _,
            has_reply,
        ) = _analyze_turn_state(
            nodes,
            profile=profile,
            prompt=prompt,
            baseline_texts=baseline_texts,
            baseline_done_count=baseline_done_count,
            expected_pkg=expected_pkg,
            precomputed_chrome_norm=pre_chrome_norm,
            precomputed_greeting_norm=pre_greeting_pair,
            precomputed_echo_matcher=pre_echo_matcher,
        )
        last_novel = novel_texts
        last_was_busy = is_busy

        if has_reply:
            saw_any_reply = True

        signature = tuple(content_texts)

        if is_busy or not has_reply:
            stable_intervals = 0
            last_signature = signature if has_reply else None
            next_sleep = cfg.next_active_poll_sleep(active_poll_step)
            active_poll_step += 1
        else:
            if last_signature is not None and signature == last_signature:
                stable_intervals += 1
            else:
                stable_intervals = 0
                last_signature = signature

            if has_done_marker and stable_intervals >= cfg.stable_polls_with_marker:
                preview_src = novel_texts if (baseline_texts or prompt) else (novel_texts or content_texts)
                return CompletionResult(
                    ok=True,
                    status="completed",
                    reason="COMPLETED",
                    completion_signal="marker+stable",
                    elapsed_sec=clock_fn() - start_ts,
                    polls=polls,
                    reply_preview=_build_reply_preview(preview_src),
                    reply_texts=tuple(preview_src),
                    last_nodes=tuple(nodes),
                )

            if not has_done_marker and stable_intervals >= cfg.stable_polls_text_only:
                return CompletionResult(
                    ok=True,
                    status="completed",
                    reason="COMPLETED",
                    completion_signal="text_stable",
                    elapsed_sec=clock_fn() - start_ts,
                    polls=polls,
                    reply_preview=_build_reply_preview(novel_texts),
                    reply_texts=tuple(novel_texts),
                    last_nodes=tuple(nodes),
                )

            next_sleep = (
                min(cfg.poll_interval, cfg.marker_confirm_sleep)
                if has_done_marker
                else cfg.poll_interval
            )

        rem = cfg.timeout - (clock_fn() - start_ts)
        if rem <= 0:
            break
        wait_sec = min(next_sleep, rem)
        if agent is not None:
            if not is_busy and has_reply and not has_done_marker:
                # Without an explicit reply action toolbar (done_marker), require the full
                # poll_interval dwell so silent thinking/spinner pauses never trigger text_stable early.
                sleep_fn(wait_sec)
            else:
                q_ms = 450 if (not is_busy and has_reply and has_done_marker) else 650
                agent, prefetched_nodes = _sleep_or_wait_quiet(agent, wait_sec, sleep_fn, quiet_ms=q_ms)
        else:
            sleep_fn(wait_sec)

    timeout_reason = (
        "STILL_GENERATING"
        if last_was_busy
        else ("NO_REPLY_DETECTED" if not saw_any_reply else "TEXT_NOT_STABILIZED")
    )
    return _comp_fail(
        timeout_reason,
        status="timeout",
        elapsed_sec=clock_fn() - start_ts,
        polls=polls,
        reply_preview=_build_reply_preview(last_novel),
        reply_texts=tuple(last_novel),
        ui_nodes=last_nodes,
    )


_MEDIA_REEXPORTS = frozenset({
    "MEDIA_BUSY_SUBSTRINGS",
    "MEDIA_FAILURE_SUBSTRINGS",
    "MEDIA_READY_LABELS",
    "_collect_media_failure_hits",
    "_evaluate_media_turn_readiness",
    "_find_prompt_bubble_bottom",
    "_is_vertical_shift_of_baseline",
    "_media_busy_reason",
    "_media_snapshot",
    "_probe_media_below_fold",
    "detect_media_failure",
    "find_media_image_nodes",
    "wait_for_media_completion",
})


def __getattr__(name: str) -> Any:
    if name in _MEDIA_REEXPORTS:
        from . import media_completion

        val = getattr(media_completion, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
