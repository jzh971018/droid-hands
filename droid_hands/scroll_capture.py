"""Event-driven (`wait_quiet`) anti-waste reply capture: down-arrow dismissal, wide-table pan, and header framing."""
from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Set, Tuple

from .adb import AdbClient, DeviceStateSnapshot, dump_ui_nodes, get_active_agent
from .agent_client import AgentError
from .apps import AppProfile
from .completion import _node_allowed_for_chat, _norm_text
from .screenshot import ScreenshotArtifact, capture_clean
from .xml_ui import UiNode

FLOATING_DOWN_ARROW_LABELS = frozenset({"回到底部", "到底部", "跳到底部", "滚动到底部"})
REPLY_END_TOOLBAR_LABELS = frozenset({
    "重新生成回答",
    "重新回答",
    "复制",
    "赞",
    "点赞",
    "点踩",
    "朗读",
    "播放朗读",
    "分享",
})

PAGE_SCROLL_SWIPE: Tuple[int, int, int, int] = (540, 1720, 540, 760)
HEADER_NUDGE_SWIPE: Tuple[int, int, int, int] = (540, 760, 540, 1220)
TABLE_PAN_RIGHT_SWIPE: Tuple[int, int, int, int] = (940, 0, 100, 0)
TABLE_PAN_LEFT_SWIPE: Tuple[int, int, int, int] = (120, 0, 940, 0)


# --- Pure UI analysis core (0 I/O) ---


def find_floating_down_arrow(
    nodes: Sequence[UiNode],
    *,
    expected_pkg: Optional[str] = None,
) -> Optional[UiNode]:
    """Locate a floating jump-to-bottom ('↓') button above the chat composer/pill bar."""
    for n in nodes or ():
        if not n.is_visible or not n.clickable or not _node_allowed_for_chat(n, expected_pkg):
            continue
        txt = (n.text or "").strip()
        desc = (n.desc or "").strip()
        if (txt in FLOATING_DOWN_ARROW_LABELS or desc in FLOATING_DOWN_ARROW_LABELS) and 1500 <= n.y1 <= 2040:
            return n
        if 420 <= n.x1 <= 500 and 580 <= n.x2 <= 660 and 1700 <= n.y1 <= 1960:
            if 80 <= n.width <= 190 and 80 <= n.height <= 190 and not txt:
                return n
    return None


def find_wide_table_containers(
    nodes: Sequence[UiNode],
    *,
    expected_pkg: Optional[str] = None,
    min_visible_height: int = 180,
) -> List[UiNode]:
    """Find visible `HorizontalScrollView` wide-table containers in the chat viewport, tallest first."""
    found: List[UiNode] = []
    for n in nodes or ():
        if not n.is_visible or not _node_allowed_for_chat(n, expected_pkg):
            continue
        if "HorizontalScrollView" not in (n.cls or "") or n.width < 650 or n.height < 220:
            continue
        vis_y1 = max(290, n.y1)
        vis_y2 = min(1760, n.y2)
        if vis_y2 - vis_y1 >= min_visible_height:
            found.append(n)
    found.sort(key=lambda item: (item.height, -item.y1), reverse=True)
    return found


def is_prompt_clipped_by_header(
    nodes: Sequence[UiNode],
    prompt: Optional[str],
    *,
    header_bottom_y: int = 240,
    expected_pkg: Optional[str] = None,
) -> bool:
    """Return True if the sent prompt bubble is missing or tucked behind the top App bar (`y1 < header_bottom_y`)."""
    norm_prompt = _norm_text(prompt or "")
    if len(norm_prompt) < 4:
        return False
    probe = norm_prompt[: min(12, len(norm_prompt))]
    matched: List[UiNode] = []
    for n in nodes or ():
        if not n.is_visible or "EditText" in (n.cls or "") or not _node_allowed_for_chat(n, expected_pkg):
            continue
        cand = _norm_text(n.text or "")
        if cand and probe in cand:
            matched.append(n)
    if not matched:
        return True
    return any(n.y1 < header_bottom_y for n in matched)


def has_reply_end_toolbar(
    nodes: Sequence[UiNode],
    *,
    profile: Optional[AppProfile] = None,
    expected_pkg: Optional[str] = None,
) -> bool:
    """Check if the reply's bottom action bar (`重新生成回答`/`复制`/etc.) is visible in viewport."""
    labels = set(REPLY_END_TOOLBAR_LABELS)
    if profile is not None:
        labels.update(profile.done_descs)
        labels.update(profile.done_texts)
    hits = 0
    for n in nodes or ():
        if not n.is_visible or n.y1 < 300 or n.y2 > 2050 or not _node_allowed_for_chat(n, expected_pkg):
            continue
        if (n.text or "").strip() in labels or (n.desc or "").strip() in labels:
            hits += 1
            if hits >= 2 or (profile is not None and ((n.desc or "").strip() in profile.done_descs)):
                return True
    return False


def _viewport_text_signature(
    nodes: Sequence[UiNode],
    *,
    expected_pkg: Optional[str] = None,
) -> Tuple[str, ...]:
    items: List[str] = []
    for n in nodes or ():
        if not n.is_visible or n.y1 < 250 or n.y2 > 1920 or not _node_allowed_for_chat(n, expected_pkg):
            continue
        txt = (n.text or "").strip()
        if len(txt) >= 2:
            items.append(txt[:48])
    return tuple(items[:24])


# --- Event-driven (`wait_quiet`) imperative shell ---


def _settle_and_dump(
    adb: AdbClient,
    *,
    wait_sec: float = 0.5,
    quiet_ms: int = 220,
    min_wait_ms: int = 110,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[UiNode]:
    """Wait for UI motion to settle via on-device `wait_quiet` (1 RPC with tree), falling back to sleep + dump."""
    agent = get_active_agent(adb) if sleep_fn is time.sleep else None
    if agent is not None:
        try:
            timeout_ms = max(quiet_ms, int(wait_sec * 1000))
            _, tree, _ = agent.wait_quiet(
                quiet_ms=quiet_ms,
                timeout_ms=timeout_ms,
                min_wait_ms=min(min_wait_ms, timeout_ms),
                include_tree=True,
            )
            if tree:
                return tree
        except (AgentError, OSError):
            logging.debug("agent.wait_quiet unavailable during scroll settle; falling back to dump", exc_info=True)
    sleep_fn(wait_sec)
    return dump_ui_nodes(adb)


def dismiss_floating_down_arrow(
    adb: AdbClient,
    nodes: Optional[Sequence[UiNode]] = None,
    *,
    expected_pkg: Optional[str] = None,
    max_taps: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, List[UiNode]]:
    """Tap the floating '↓' jump-to-bottom button until it disappears. Returns `(acted, latest_nodes)`."""
    cur = list(nodes) if nodes is not None else dump_ui_nodes(adb)
    acted = False
    for _ in range(max(1, max_taps)):
        btn = find_floating_down_arrow(cur, expected_pkg=expected_pkg)
        if btn is None:
            return acted, cur
        adb.tap(*btn.center)
        acted = True
        cur = _settle_and_dump(adb, wait_sec=0.6, quiet_ms=220, min_wait_ms=140, sleep_fn=sleep_fn)
    if find_floating_down_arrow(cur, expected_pkg=expected_pkg) is not None:
        adb.swipe(*PAGE_SCROLL_SWIPE, duration_ms=360, zero_velocity=True)
        acted = True
        cur = _settle_and_dump(adb, wait_sec=0.45, quiet_ms=200, min_wait_ms=110, sleep_fn=sleep_fn)
    return acted, cur


def nudge_prompt_below_header(
    adb: AdbClient,
    prompt: Optional[str],
    nodes: Optional[Sequence[UiNode]] = None,
    *,
    header_bottom_y: int = 240,
    expected_pkg: Optional[str] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, List[UiNode]]:
    """Gently pull down the conversation when the first line of the prompt bubble is tucked under the top bar."""
    cur = list(nodes) if nodes is not None else dump_ui_nodes(adb)
    if not is_prompt_clipped_by_header(cur, prompt, header_bottom_y=header_bottom_y, expected_pkg=expected_pkg):
        return False, cur
    adb.swipe(*HEADER_NUDGE_SWIPE, duration_ms=350, zero_velocity=True)
    cur = _settle_and_dump(adb, wait_sec=0.42, quiet_ms=200, min_wait_ms=100, sleep_fn=sleep_fn)
    return True, cur


def capture_wide_table_right(
    adb: AdbClient,
    out_path: Path,
    nodes: Optional[Sequence[UiNode]] = None,
    *,
    mode: str = "normal",
    check_privacy: bool = True,
    foreground_pkg: Optional[str] = None,
    device_state: Optional[DeviceStateSnapshot] = None,
    restore_left: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Optional[ScreenshotArtifact]:
    """If a wide `HorizontalScrollView` table is visible, pan to its rightmost column, capture, and pan back."""
    cur = list(nodes) if nodes is not None else dump_ui_nodes(adb)
    tables = find_wide_table_containers(cur, expected_pkg=foreground_pkg)
    if not tables:
        return None
    tbl = tables[0]
    cy = (max(290, tbl.y1) + min(1760, tbl.y2)) // 2
    x1_r, _, x2_r, _ = TABLE_PAN_RIGHT_SWIPE
    adb.swipe(x1_r, cy, x2_r, cy, duration_ms=320)
    _settle_and_dump(adb, wait_sec=0.3, quiet_ms=160, min_wait_ms=80, sleep_fn=sleep_fn)
    adb.swipe(x1_r, cy, x2_r, cy, duration_ms=240)
    right_nodes = _settle_and_dump(adb, wait_sec=0.32, quiet_ms=180, min_wait_ms=90, sleep_fn=sleep_fn)

    shots = capture_clean(
        adb,
        Path(out_path),
        mode=mode,
        check_privacy=check_privacy,
        known_nodes=right_nodes,
        foreground_pkg=foreground_pkg,
        dismiss_keyboard=False,
        sleep_fn=sleep_fn,
        device_state=device_state,
    )
    if restore_left:
        x1_l, _, x2_l, _ = TABLE_PAN_LEFT_SWIPE
        adb.swipe(x1_l, cy, x2_l, cy, duration_ms=300)
        _settle_and_dump(adb, wait_sec=0.26, quiet_ms=150, min_wait_ms=70, sleep_fn=sleep_fn)
        adb.swipe(x1_l, cy, x2_l, cy, duration_ms=240)
        _settle_and_dump(adb, wait_sec=0.26, quiet_ms=150, min_wait_ms=70, sleep_fn=sleep_fn)
    return shots[0] if shots else None


def capture_reply_clean_pages(
    adb: AdbClient,
    out_path: Path,
    *,
    prompt: Optional[str] = None,
    profile: Optional[AppProfile] = None,
    mode: str = "normal",
    max_scroll_steps: int = 5,
    pan_wide_tables: bool = True,
    dismiss_down_arrow: bool = True,
    frame_prompt_header: bool = True,
    check_privacy: bool = True,
    known_nodes: Optional[Sequence[UiNode]] = None,
    foreground_pkg: Optional[str] = None,
    device_state: Optional[DeviceStateSnapshot] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[ScreenshotArtifact]:
    """
    Capture 1..N clean reply pages with `wait_quiet` settle, automatic wide-table rightmost-column
    pan (`*_table_right.png`), prompt-bubble header framing, and zero-'↓'-arrow bottom landing.
    """
    if max_scroll_steps < 0:
        raise ValueError("max_scroll_steps must be >= 0.")
    base = Path(out_path)
    stem = base.stem
    suffix = base.suffix or ".png"
    parent = base.parent
    parent.mkdir(parents=True, exist_ok=True)

    nodes = list(known_nodes) if known_nodes else dump_ui_nodes(adb)
    artifacts: List[ScreenshotArtifact] = []
    seen_hashes: Set[str] = set()
    page_num = 0
    table_panned = False

    def _save_page(tag: str, cur_nodes: Sequence[UiNode]) -> None:
        nonlocal page_num
        idx = page_num + 1
        target = base if (idx == 1 and not tag and max_scroll_steps == 0) else parent / f"{stem}_{idx:02d}{tag}{suffix}"
        shots = capture_clean(
            adb,
            target,
            mode=mode,
            check_privacy=check_privacy,
            known_nodes=cur_nodes,
            foreground_pkg=foreground_pkg,
            dismiss_keyboard=False,
            sleep_fn=sleep_fn,
            device_state=device_state,
        )
        if not shots:
            return
        digest = hashlib.sha256(Path(shots[0].path).read_bytes()).hexdigest()
        if digest in seen_hashes:
            Path(shots[0].path).unlink(missing_ok=True)
            return
        seen_hashes.add(digest)
        page_num = idx
        artifacts.append(shots[0])

    def _maybe_pan(cur_nodes: Sequence[UiNode]) -> None:
        nonlocal page_num, table_panned
        if not pan_wide_tables or table_panned:
            return
        if not find_wide_table_containers(cur_nodes, expected_pkg=foreground_pkg):
            return
        idx = page_num + 1
        tbl_target = parent / f"{stem}_{idx:02d}_table_right{suffix}"
        art = capture_wide_table_right(
            adb,
            tbl_target,
            cur_nodes,
            mode=mode,
            check_privacy=check_privacy,
            foreground_pkg=foreground_pkg,
            device_state=device_state,
            restore_left=True,
            sleep_fn=sleep_fn,
        )
        if art is not None:
            digest = hashlib.sha256(Path(art.path).read_bytes()).hexdigest()
            if digest not in seen_hashes:
                seen_hashes.add(digest)
                page_num = idx
                artifacts.append(art)
                table_panned = True
            else:
                Path(art.path).unlink(missing_ok=True)

    down_btn = find_floating_down_arrow(nodes, expected_pkg=foreground_pkg)
    if down_btn is None:
        if frame_prompt_header and prompt:
            _, nudged = nudge_prompt_below_header(
                adb, prompt, nodes, expected_pkg=foreground_pkg, sleep_fn=sleep_fn
            )
            if find_floating_down_arrow(nudged, expected_pkg=foreground_pkg) is None:
                nodes = nudged
        _save_page("", nodes)
        _maybe_pan(nodes)
        return artifacts

    _save_page("", nodes)
    _maybe_pan(nodes)
    prev_sig = _viewport_text_signature(nodes, expected_pkg=foreground_pkg)

    for _ in range(max_scroll_steps):
        adb.swipe(*PAGE_SCROLL_SWIPE, duration_ms=460, zero_velocity=True)
        nodes = _settle_and_dump(adb, wait_sec=0.45, quiet_ms=220, min_wait_ms=120, sleep_fn=sleep_fn)
        sig = _viewport_text_signature(nodes, expected_pkg=foreground_pkg)
        down_now = find_floating_down_arrow(nodes, expected_pkg=foreground_pkg)
        at_end = (
            down_now is None
            or has_reply_end_toolbar(nodes, profile=profile, expected_pkg=foreground_pkg)
            or sig == prev_sig
        )
        if at_end and dismiss_down_arrow and down_now is not None:
            _, nodes = dismiss_floating_down_arrow(
                adb, nodes, expected_pkg=foreground_pkg, sleep_fn=sleep_fn
            )
        _save_page("", nodes)
        _maybe_pan(nodes)
        if at_end:
            return artifacts
        prev_sig = sig

    if dismiss_down_arrow and find_floating_down_arrow(nodes, expected_pkg=foreground_pkg) is not None:
        _, nodes = dismiss_floating_down_arrow(
            adb, nodes, expected_pkg=foreground_pkg, sleep_fn=sleep_fn
        )
        _save_page("", nodes)
        _maybe_pan(nodes)
    return artifacts
