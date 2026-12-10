from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .adb import (
    AdbClient,
    AdbError,
    DeviceStateSnapshot,
    dump_ui_nodes as _dump_nodes,
    get_active_agent as _get_active_agent,
    preflight_device_state,
    query_device_state,
    validate_package_name,
)
from .agent_client import AgentError
from .apps import DOUBAO_PROFILE, PROFILES_BY_NAME, AppProfile, resolve_profile
from .completion import (
    CompletionConfig,
    CompletionResult,
    _analyze_turn_state,
    _inspect_nodes_package_drift,
    _norm_text,
    count_done_markers,
    extract_conversation_texts,
    has_active_busy_control,
    wait_for_completion,
)
from .screenrecord import DEFAULT_RECORD_BIT_RATE, create_recorder, scroll_recording_to_bottom
from .screenshot import PrivacyBlockedError, ScreenshotArtifact, capture_clean
from .xml_ui import (
    NON_CHAT_SYSTEM_PACKAGES,
    BlockerInfo,
    UiNode,
    build_ui_digest,
    detect_safety_or_blocker,
    find_input_target,
    find_location_permission_allow_button,
    find_promo_overlay_dismiss_button,
    find_send_button,
    inspect_input_emptiness,
    is_ime_package,
)


@dataclass(frozen=True)
class SendResult:
    ok: bool
    status: str  # "sent" | "typed_only" | "needs_agent" | "blocked"
    reason: str
    serial: str
    app: str
    package: Optional[str]
    ime_restored: bool
    message: str = ""
    input_center: Optional[Tuple[int, int]] = None
    send_center: Optional[Tuple[int, int]] = None
    baseline_texts: Tuple[str, ...] = field(default=(), repr=False)
    baseline_done_count: int = field(default=0, repr=False)
    blocker: Optional[BlockerInfo] = None
    ui_digest: List[Dict[str, Any]] = field(default_factory=list)
    last_nodes: Tuple[UiNode, ...] = field(default=(), repr=False)
    device_state: Optional[DeviceStateSnapshot] = field(default=None, repr=False)
    keyboard_hidden: Optional[bool] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": self.ok,
            "status": self.status,
            "reason": self.reason,
            "serial": self.serial,
            "app": self.app,
            "package": self.package,
            "ime_restored": self.ime_restored,
        }
        if self.message:
            out["message"] = self.message
        if self.input_center:
            out["input_center"] = list(self.input_center)
        if self.send_center:
            out["send_center"] = list(self.send_center)
        if self.blocker:
            out["blocker"] = self.blocker.to_dict()
        if not self.ok and self.ui_digest:
            out["ui_digest"] = self.ui_digest
        return out


@dataclass(frozen=True)
class ChatResult:
    ok: bool
    status: str  # "completed" | "needs_agent" | "blocked" | "timeout"
    reason: str
    serial: str
    app: str
    package: Optional[str]
    ime_restored: bool
    elapsed_sec: float = 0.0
    polls: int = 0
    completion_signal: Optional[str] = None
    reply_preview: str = ""
    message: str = ""
    screenshots: Tuple[ScreenshotArtifact, ...] = ()
    video_path: Optional[str] = None
    diagnostic_screenshot: Optional[str] = None
    blocker: Optional[BlockerInfo] = None
    ui_digest: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": self.ok,
            "status": self.status,
            "reason": self.reason,
            "serial": self.serial,
            "app": self.app,
            "package": self.package,
            "ime_restored": self.ime_restored,
            "elapsed_sec": round(self.elapsed_sec, 2),
            "polls": self.polls,
        }
        if self.completion_signal:
            out["completion_signal"] = self.completion_signal
        if self.message:
            out["message"] = self.message
        if self.reply_preview:
            out["reply_preview"] = self.reply_preview
        if self.screenshots:
            out["screenshots"] = [s.to_dict() for s in self.screenshots]
        if self.video_path:
            out["video_path"] = self.video_path
        if self.diagnostic_screenshot:
            out["diagnostic_screenshot"] = self.diagnostic_screenshot
        if self.blocker:
            out["blocker"] = self.blocker.to_dict()
        if not self.ok and self.ui_digest:
            out["ui_digest"] = self.ui_digest
        return out


def summarize_chat_readiness(
    nodes: Sequence[UiNode],
    profile: AppProfile,
    *,
    blocker: Optional[BlockerInfo] = None,
    state: Optional[DeviceStateSnapshot] = None,
) -> Dict[str, Any]:
    kind, target = find_input_target(nodes, profile)
    empty, draft = inspect_input_emptiness(target, profile) if kind == "input" and target else (None, "")
    busy_ctrl = has_active_busy_control(nodes, profile)
    texts, _, turn_busy, *_ = _analyze_turn_state(nodes, profile=profile)
    is_busy = bool(busy_ctrl) or turn_busy
    state_blocked = bool(
        state is not None
        and (
            state.wakefulness in ("Asleep", "Dozing")
            or state.locked
            or state.notification_shade_open
            or state.foreground_package in NON_CHAT_SYSTEM_PACKAGES
        )
    )
    summary: Dict[str, Any] = {
        "ready_to_send": (
            kind in ("input", "switch_to_text")
            and empty is not False
            and not is_busy
            and blocker is None
            and not state_blocked
        ),
        "input_kind": kind,
        "input_empty": empty,
        "busy": is_busy,
        "has_conversation": bool(texts),
    }
    if empty is False:
        summary["draft_preview"] = draft[:40]
    return summary


def inspection_fields(
    state: DeviceStateSnapshot,
    nodes: Optional[Sequence[UiNode]],
    max_items: int,
    blocker: Optional[BlockerInfo] = None,
) -> Dict[str, Any]:
    """Shared state and composer fields for the inspect and act responses."""
    profile = resolve_profile("auto", foreground_package=state.foreground_package)
    if profile.package is None and state.foreground_package:
        profile = replace(profile, package=state.foreground_package)
    fields = {**asdict(state), "detected_app": profile.name}
    if nodes is not None:
        fields["ui_digest"] = build_ui_digest(nodes, max_items=max(1, max_items))
        fields["readiness"] = summarize_chat_readiness(nodes, profile, blocker=blocker, state=state)
    return fields


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    status: str
    reason: str
    serial: str
    wakefulness: str
    locked: bool
    notification_shade_open: bool
    foreground_package: Optional[str]
    foreground_activity: Optional[str]
    detected_app: str
    current_ime: Optional[str] = None
    ui_digest: Optional[List[Dict[str, Any]]] = None
    readiness: Optional[Dict[str, Any]] = None
    blocker: Optional[BlockerInfo] = None
    dump_warning: Optional[str] = None
    ui_phase: Optional[str] = None
    tapped_xy: Optional[Tuple[int, int]] = None
    last_nodes: Tuple[UiNode, ...] = field(default=(), repr=False)
    device_state: Optional[DeviceStateSnapshot] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data.pop("last_nodes", None)
        data.pop("device_state", None)
        for key in ("readiness", "ui_digest", "blocker", "dump_warning", "ui_phase", "tapped_xy"):
            if data[key] is None:
                del data[key]
        if self.tapped_xy is not None:
            data["tapped_xy"] = list(self.tapped_xy)
        if self.blocker:
            data["blocker"] = self.blocker.to_dict()
        return data


def handle_location_permission_dialog(
    adb: AdbClient,
    nodes: Optional[Sequence[UiNode]] = None,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, List[UiNode]]:
    """
    If an Android system location-permission dialog is covering the screen, tap the
    'While using the app' (`仅在使用中允许`) button and return `(True, refreshed_nodes)`.
    Never clicks 'Always allow' or non-location permissions.
    """
    cur_nodes = list(nodes) if nodes is not None else _dump_nodes(adb)
    btn = find_location_permission_allow_button(cur_nodes)
    if btn is None:
        return False, cur_nodes
    adb.tap(*btn.center)
    sleep_fn(0.8)
    try:
        refreshed = _dump_nodes(adb)
    except (AdbError, ValueError):
        refreshed = cur_nodes
    return True, refreshed


def dismiss_promo_overlay(
    adb: AdbClient,
    nodes: Optional[Sequence[UiNode]] = None,
    *,
    profile: Optional[AppProfile] = None,
    expected_pkg: Optional[str] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, List[UiNode]]:
    """
    If an in-app launch promotional splash/modal (e.g., Qwen's `HappyWan 正式上线` sheet) is
    covering the screen without any safety/payment/login blocker, tap its dismiss control
    (`关闭` / `跳过` / etc.) and return `(True, refreshed_nodes)`.
    """
    cur_nodes = list(nodes) if nodes is not None else _dump_nodes(adb)
    btn = find_promo_overlay_dismiss_button(cur_nodes, expected_pkg=expected_pkg, profile=profile)
    if btn is None:
        return False, cur_nodes
    adb.tap(*btn.center)
    sleep_fn(0.7)
    try:
        refreshed = _dump_nodes(adb)
    except (AdbError, ValueError):
        refreshed = cur_nodes
    return True, refreshed


def perform_agent_action(
    adb: AdbClient, *, launch: Optional[str] = None, tap_desc: Optional[str] = None,
    tap_text: Optional[str] = None, tap_label: Optional[str] = None, text_contains: bool = False,
    tap_xy: Optional[Tuple[int, int]] = None, swipe_coords: Optional[Tuple[int, int, int, int]] = None,
    swipe_duration_ms: int = 320, key_back: bool = False, dismiss_keyboard: bool = False,
    y_min: int = 0, y_max: int = 2340, match_index: int = 0, settle_sec: float = 0.8,
    launch_wait_sec: float = 2.2, inspect_after: bool = True, max_items: int = 28,
    wake: bool = False, auto_dismiss_promo: bool = True, auto_allow_location: bool = True,
    include_ime: bool = True, known_nodes: Optional[Sequence[UiNode]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> ActionResult:
    """Execute the agent's requested navigation and inspect the resulting screen."""
    primary_count = sum(
        item is not None for item in (tap_desc, tap_text, tap_label, tap_xy, swipe_coords)
    ) + key_back
    if primary_count > 1 or not (primary_count or launch or dismiss_keyboard or wake):
        raise ValueError("Request at least one action and at most one primary interaction.")
    if tap_desc == "" or tap_text == "" or tap_label == "":
        raise ValueError("Tap selectors must be non-empty.")
    if tap_xy is not None and (len(tap_xy) != 2 or not (0 <= tap_xy[0] <= 1080 and 0 <= tap_xy[1] <= 2340)):
        raise ValueError("Tap coordinates must be within 0..1080 by 0..2340.")
    if settle_sec < 0 or launch_wait_sec < 0:
        raise ValueError("Action delays must be non-negative.")
    target_pkg = None
    if launch is not None:
        if launch.lower() in ("auto", "generic"):
            raise ValueError("Choose a specific app profile or Android package to launch.")
        profile = PROFILES_BY_NAME.get(launch.lower())
        target_pkg = profile.package if profile else launch
        validate_package_name(target_pkg)

    state = preflight_device_state(adb, wake, sleep_fn)
    executed_tap: Optional[Tuple[int, int]] = None

    def result(status: str, reason: str, nodes: Optional[List[UiNode]] = None,
               blocker: Optional[BlockerInfo] = None, warning: Optional[str] = None,
               ui_phase: Optional[str] = None) -> ActionResult:
        fresh_post = status == "acted" and ui_phase != "before_action"
        return ActionResult(
            ok=status == "acted", status=status, reason=reason, serial=adb.serial,
            blocker=blocker, dump_warning=warning, ui_phase=ui_phase, tapped_xy=executed_tap,
            last_nodes=tuple(nodes) if (fresh_post and nodes is not None) else (),
            device_state=state if fresh_post else None,
            **inspection_fields(state, nodes, max_items, blocker=blocker),
        )

    if state.wakefulness in ("Asleep", "Dozing"):
        return result("needs_agent", "SCREEN_ASLEEP")
    if state.locked:
        return result("needs_agent", "DEVICE_LOCKED")

    selector = tap_desc is not None or tap_text is not None or tap_label is not None
    wants_tap = selector or tap_xy is not None
    launched_app = False
    if target_pkg and state.foreground_package != target_pkg:
        launched_app = True
        adb.launch_app(target_pkg)
        agent_fast = _get_active_agent(adb) if sleep_fn is time.sleep else None
        if agent_fast is not None and launch_wait_sec > 0.35:
            deadline = time.monotonic() + launch_wait_sec
            landed = False
            while time.monotonic() < deadline:
                sleep_fn(0.12)
                try:
                    st_now = agent_fast.device_state()
                    if st_now.get("foreground_package") == target_pkg:
                        landed = True
                        break
                except AgentError:
                    break
            if landed:
                sleep_fn(0.28)
            else:
                rem = deadline - time.monotonic()
                if rem > 0:
                    sleep_fn(rem)
        else:
            sleep_fn(launch_wait_sec)
        if wants_tap or not inspect_after:
            state = query_device_state(adb)
    if dismiss_keyboard:
        adb.dismiss_soft_keyboard_if_shown(sleep_fn=sleep_fn)

    nodes = None
    if wants_tap:
        if state.notification_shade_open:
            return result("needs_agent", "NOTIFICATION_SHADE_OPEN")
        if known_nodes and not launched_app and not dismiss_keyboard:
            nodes = list(known_nodes)
        else:
            try:
                nodes = _dump_nodes(adb)
            except (AdbError, ValueError) as exc:
                if selector:
                    return result("needs_agent", "UI_DUMP_UNAVAILABLE", warning=str(exc))
                nodes = None
        blocker = detect_safety_or_blocker(nodes or [], foreground_pkg=state.foreground_package, check_privacy=False)
        if auto_allow_location and blocker and blocker.reason == "PERMISSION_POPUP" and nodes is not None:
            handled_loc, nodes = handle_location_permission_dialog(adb, nodes, sleep_fn=sleep_fn)
            if handled_loc:
                state = query_device_state(adb)
                blocker = detect_safety_or_blocker(nodes, foreground_pkg=state.foreground_package, check_privacy=False)
        if auto_dismiss_promo and blocker is None and nodes is not None:
            prof_hint = resolve_profile("auto", foreground_package=target_pkg or state.foreground_package)
            dismissed, nodes = dismiss_promo_overlay(
                adb, nodes, profile=prof_hint, expected_pkg=target_pkg or state.foreground_package, sleep_fn=sleep_fn
            )
            if dismissed:
                blocker = detect_safety_or_blocker(nodes, foreground_pkg=state.foreground_package, check_privacy=False)
        if blocker and blocker.status == "blocked":
            return result("blocked", blocker.reason, nodes, blocker)
        if selector:
            assert nodes is not None
            matches = []
            for node in nodes:
                if not node.is_visible or not node.enabled or not y_min <= node.center[1] <= y_max:
                    continue
                if node.package and (node.package in NON_CHAT_SYSTEM_PACKAGES or is_ime_package(node.package)):
                    continue
                if tap_desc is not None:
                    matched = node.desc == tap_desc
                elif tap_text is not None:
                    matched = tap_text in node.text if text_contains else node.text == tap_text
                else:
                    assert tap_label is not None
                    if text_contains:
                        matched = (tap_label in node.text) or (tap_label in node.desc)
                    else:
                        matched = (node.text == tap_label) or (node.desc == tap_label)
                if matched:
                    matches.append(node)
            matches.sort(key=lambda n: (n.y1, n.x1, -n.area))
            if not 0 <= match_index < len(matches):
                return result("needs_agent", "TARGET_NOT_FOUND", nodes, blocker)
            tap_xy = matches[match_index].center

        assert tap_xy is not None
        # Guard against Doubao's main-chat top-left `=` personal sidebar button (`(83, 173)`),
        # which Doubao mislabels `content-desc="返回"` and which exposes personal/company profile info.
        if (
            state.foreground_package == DOUBAO_PROFILE.package
            and 0 <= tap_xy[0] <= 155
            and 86 <= tap_xy[1] <= 245
            and nodes is not None
            and find_input_target(nodes, DOUBAO_PROFILE)[0] in ("input", "switch_to_text")
        ):
            sidebar_blocker = BlockerInfo(
                status="blocked",
                reason="PRIVACY_SCREEN_BLOCKED",
                message=(
                    "Refusing to tap Doubao's top-left personal sidebar button (mislabeled content-desc='返回'), "
                    "which exposes personal/company name at the drawer footer."
                ),
                matched_text="返回",
                hint="Use `act --back` to navigate back instead of tapping Doubao's top-left drawer icon.",
            )
            return result("blocked", sidebar_blocker.reason, nodes, sidebar_blocker)

        executed_tap = (int(tap_xy[0]), int(tap_xy[1]))
        adb.tap(*executed_tap)
    elif swipe_coords is not None:
        adb.swipe(*swipe_coords, duration_ms=swipe_duration_ms)
    elif key_back:
        adb.keyevent("KEYCODE_BACK")
    prefetched_after_nodes: Optional[List[UiNode]] = None
    if primary_count:
        agent_settle = _get_active_agent(adb) if sleep_fn is time.sleep else None
        if agent_settle is not None and settle_sec > 0:
            try:
                t_ms = max(220, int(settle_sec * 1000))
                min_ms = min(150, t_ms)
                _, tree = agent_settle.wait_quiet(
                    quiet_ms=220,
                    timeout_ms=t_ms,
                    min_wait_ms=min_ms,
                    include_tree=bool(inspect_after),
                )
                if inspect_after and tree is not None:
                    prefetched_after_nodes = tree
            except AgentError:
                sleep_fn(settle_sec)
        else:
            sleep_fn(settle_sec)

    if inspect_after:
        if primary_count or launched_app or dismiss_keyboard or include_ime:
            state = query_device_state(adb, include_ime=include_ime)
        if prefetched_after_nodes is not None:
            nodes = prefetched_after_nodes
        else:
            try:
                nodes = _dump_nodes(adb)
            except (AdbError, ValueError) as exc:
                return result("acted", "ACTION_COMPLETED", warning=str(exc))
        blocker = detect_safety_or_blocker(nodes, foreground_pkg=state.foreground_package, check_privacy=True)
        if auto_allow_location and blocker and blocker.reason == "PERMISSION_POPUP":
            handled_loc, nodes = handle_location_permission_dialog(adb, nodes, sleep_fn=sleep_fn)
            if handled_loc:
                state = query_device_state(adb, include_ime=include_ime)
                blocker = detect_safety_or_blocker(nodes, foreground_pkg=state.foreground_package, check_privacy=True)
        if auto_dismiss_promo and blocker is None and (target_pkg is not None or not primary_count):
            prof_hint = resolve_profile("auto", foreground_package=target_pkg or state.foreground_package)
            dismissed, nodes = dismiss_promo_overlay(
                adb, nodes, profile=prof_hint, expected_pkg=target_pkg or state.foreground_package, sleep_fn=sleep_fn
            )
            if dismissed:
                state = query_device_state(adb, include_ime=include_ime)
                blocker = detect_safety_or_blocker(nodes, foreground_pkg=state.foreground_package, check_privacy=True)
        return result("acted", "ACTION_COMPLETED", nodes, blocker)
    return result("acted", "ACTION_COMPLETED", nodes, ui_phase="before_action" if nodes is not None else None)


def send_prompt(
    adb: AdbClient,
    prompt: str,
    app: str = "auto",
    allow_append: bool = False,
    click_send: bool = True,
    wake: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    *,
    initial_state: Optional[DeviceStateSnapshot] = None,
    initial_nodes: Optional[Sequence[UiNode]] = None,
    before_send: Optional[Callable[[], None]] = None,
    restore_ime_before_send: bool = False,
    auto_dismiss_promo: bool = True,
    auto_allow_location: bool = True,
) -> SendResult:
    """
    Send a UTF-8 prompt into an already-open chat screen while enforcing the Code-vs-Agent boundary:
    - Never launches apps, clicks splash popups, or guesses blind coordinates when controls are missing.
    - Handles Doubao's exact `content-desc="文本输入"` voice->keyboard switch safely.
    - Blocks `ADB_INPUT_B64` append corruption if leftover non-placeholder draft text is in the input box.
    - Guarantees immediate restoration of `SogouIME` in `finally` right after tapping Send (or upon exiting
      an outer batch `adb_ime_session()`).
    """
    if not prompt or not prompt.strip():
        raise ValueError("prompt must be a non-empty string.")

    # 1. Screen wake & lockscreen check (reuse verified preflight state if provided)
    if initial_state is not None and not (wake and initial_state.wakefulness in ("Asleep", "Dozing")):
        state = initial_state
    else:
        state = preflight_device_state(adb, wake, sleep_fn)
    if state.wakefulness in ("Asleep", "Dozing"):
        return SendResult(
            ok=False,
            status="needs_agent",
            reason="SCREEN_ASLEEP",
            serial=adb.serial,
            app=app,
            package=None,
            ime_restored=True,
            message="Device screen is asleep; pass --wake or wake/unlock device before chatting.",
        )

    if state.locked:
        return SendResult(
            ok=False,
            status="needs_agent",
            reason="DEVICE_LOCKED",
            serial=adb.serial,
            app=app,
            package=None,
            ime_restored=True,
            message="Lockscreen/keyguard is active; manual or Agent unlock required.",
        )

    if state.notification_shade_open:
        return SendResult(
            ok=False,
            status="needs_agent",
            reason="NOTIFICATION_SHADE_OPEN",
            serial=adb.serial,
            app=app,
            package="com.android.systemui",
            ime_restored=True,
            message="System notification shade / control center is covering the screen; collapse it before chatting.",
        )

    # 2. Foreground app verification
    fg_pkg = state.foreground_package
    if fg_pkg in NON_CHAT_SYSTEM_PACKAGES:
        return SendResult(
            ok=False,
            status="needs_agent",
            reason="WRONG_FOREGROUND_APP",
            serial=adb.serial,
            app=app,
            package=fg_pkg,
            ime_restored=True,
            message=(
                f"Device is currently on system/launcher package {fg_pkg!r}, not an open chat app. "
                "Agent should open/switch to the target chat app first."
            ),
        )

    profile: AppProfile = resolve_profile(app, foreground_package=fg_pkg)
    if (
        app.strip().lower() not in ("auto", "generic")
        and profile.package
        and fg_pkg
        and fg_pkg != profile.package
    ):
        return SendResult(
            ok=False,
            status="needs_agent",
            reason="WRONG_FOREGROUND_APP",
            serial=adb.serial,
            app=profile.name,
            package=fg_pkg,
            ime_restored=True,
            message=(
                f"Expected foreground package {profile.package!r} ({profile.display_name}), "
                f"but found {fg_pkg!r}. Agent should open/switch to the target app first."
            ),
        )

    effective_profile: AppProfile = (
        replace(profile, package=fg_pkg) if (profile.package is None and fg_pkg) else profile
    )
    expected_pkg: Optional[str] = effective_profile.package or fg_pkg

    # 3. Inspect current UI XML & check safety/privacy/modal blockers (reuse prefetched nodes when available)
    if initial_nodes:
        nodes = list(initial_nodes)
    else:
        try:
            nodes = _dump_nodes(adb)
        except (AdbError, ValueError) as exc:
            return SendResult(
                ok=False,
                status="needs_agent",
                reason="UI_DUMP_UNAVAILABLE",
                serial=adb.serial,
                app=profile.name,
                package=fg_pkg,
                ime_restored=True,
                message=f"Could not inspect current UI tree before typing: {exc}",
            )

    blocker = detect_safety_or_blocker(nodes, foreground_pkg=fg_pkg, check_privacy=True)
    if auto_allow_location and blocker is not None and blocker.reason == "PERMISSION_POPUP":
        handled_loc, nodes = handle_location_permission_dialog(adb, nodes, sleep_fn=sleep_fn)
        if handled_loc:
            state = query_device_state(adb)
            fg_pkg = state.foreground_package or fg_pkg
            blocker = detect_safety_or_blocker(nodes, foreground_pkg=fg_pkg, check_privacy=True)
    if blocker is not None:
        return SendResult(
            ok=False,
            status=blocker.status,
            reason=blocker.reason,
            serial=adb.serial,
            app=profile.name,
            package=fg_pkg,
            ime_restored=True,
            message=blocker.message,
            blocker=blocker,
            ui_digest=build_ui_digest(nodes),
            last_nodes=tuple(nodes),
        )

    drifted_pre, expected_pkg = _inspect_nodes_package_drift(nodes, expected_pkg)
    if drifted_pre is not None:
        return SendResult(
            ok=False,
            status="needs_agent",
            reason="WRONG_FOREGROUND_APP",
            serial=adb.serial,
            app=profile.name,
            package=drifted_pre,
            ime_restored=True,
            message=(
                f"Visible UI contains foreign/non-target package {drifted_pre!r} alongside or instead of "
                f"{expected_pkg or profile.display_name!r}; refusing to type while another window is covering the app."
            ),
            ui_digest=build_ui_digest(nodes),
            last_nodes=tuple(nodes),
        )

    if effective_profile.package is None and expected_pkg:
        effective_profile = replace(effective_profile, package=expected_pkg)

    busy_ctrl = has_active_busy_control(nodes, effective_profile)
    if busy_ctrl is not None:
        return SendResult(
            ok=False,
            status="needs_agent",
            reason="APP_BUSY_GENERATING",
            serial=adb.serial,
            app=profile.name,
            package=fg_pkg,
            ime_restored=True,
            message=(
                f"App is currently generating a reply ({busy_ctrl!r} active); "
                "run `wait` or cancel generation before sending a new prompt."
            ),
            ui_digest=build_ui_digest(nodes),
            last_nodes=tuple(nodes),
        )

    # 4. Locate input target (including Doubao voice->text mode switch & promo overlay recovery)
    kind, target = find_input_target(nodes, effective_profile)
    if kind == "not_found" and auto_dismiss_promo:
        dismissed, nodes = dismiss_promo_overlay(
            adb, nodes, profile=effective_profile, expected_pkg=expected_pkg, sleep_fn=sleep_fn
        )
        if dismissed:
            blocker = detect_safety_or_blocker(nodes, foreground_pkg=fg_pkg, check_privacy=True)
            if blocker is not None:
                return SendResult(
                    ok=False,
                    status=blocker.status,
                    reason=blocker.reason,
                    serial=adb.serial,
                    app=profile.name,
                    package=fg_pkg,
                    ime_restored=True,
                    message=blocker.message,
                    blocker=blocker,
                    ui_digest=build_ui_digest(nodes),
                    last_nodes=tuple(nodes),
                )
            kind, target = find_input_target(nodes, effective_profile)
    switched = kind == "switch_to_text"
    in_outer_ime_session = bool(getattr(adb, "in_adb_ime_session", False))
    if restore_ime_before_send and in_outer_ime_session:
        raise ValueError(
            "restore_ime_before_send=True cannot be used inside an active outer adb_ime_session(); "
            "exit the batch IME session before calling send_prompt()."
        )
    latest_state: DeviceStateSnapshot = state
    dismissed_before_send = False
    keyboard_hidden: Optional[bool] = None
    with ExitStack() as session:
        if switched and target is not None:
            session.enter_context(adb.adb_ime_session())
            adb.tap(*target.center)
            sleep_fn(0.6)
            try:
                nodes = _dump_nodes(adb)
            except (AdbError, ValueError) as exc:
                return SendResult(
                    ok=False,
                    status="needs_agent",
                    reason="UI_DUMP_UNAVAILABLE",
                    serial=adb.serial,
                    app=profile.name,
                    package=fg_pkg,
                    ime_restored=True,
                    message=f"UI dump failed after tapping '文本输入': {exc}",
                )
            blocker = detect_safety_or_blocker(nodes, foreground_pkg=fg_pkg, check_privacy=True)
            if blocker is not None:
                return SendResult(
                    ok=False,
                    status=blocker.status,
                    reason=blocker.reason,
                    serial=adb.serial,
                    app=profile.name,
                    package=fg_pkg,
                    ime_restored=True,
                    message=blocker.message,
                    blocker=blocker,
                    ui_digest=build_ui_digest(nodes),
                    last_nodes=tuple(nodes),
                )
            kind, target = find_input_target(nodes, effective_profile)

        if kind != "input" or target is None:
            return SendResult(
                ok=False,
                status="needs_agent",
                reason="INPUT_NOT_FOUND",
                serial=adb.serial,
                app=profile.name,
                package=fg_pkg,
                ime_restored=True,
                message="No chat input box found on current screen; Agent should navigate to a ready chat page first.",
                ui_digest=build_ui_digest(nodes),
                last_nodes=tuple(nodes),
            )

        # 5. Guard against ADB_INPUT_B64 append-to-draft pitfall
        is_empty, existing_text = inspect_input_emptiness(target, effective_profile)
        if not is_empty and not allow_append:
            return SendResult(
                ok=False,
                status="needs_agent",
                reason="NON_EMPTY_INPUT",
                serial=adb.serial,
                app=profile.name,
                package=fg_pkg,
                ime_restored=True,
                message=(
                    f"Input box already contains text ({existing_text[:50]!r}); "
                    "ADB_INPUT_B64 appends rather than overwrites. Agent should open a new chat, "
                    "clear the draft, or pass --allow-append intentionally."
                ),
                input_center=target.center,
                ui_digest=build_ui_digest(nodes),
                last_nodes=tuple(nodes),
            )

        baseline_texts, _ = extract_conversation_texts(nodes, profile=effective_profile)
        baseline_done_count = count_done_markers(nodes, profile=effective_profile)
        input_xy = target.center
        prompt_norm = _norm_text(prompt)

        def _prompt_matches_edit_text(cur_txt: str) -> bool:
            if not prompt_norm:
                return False
            cur_norm = _norm_text(cur_txt)
            if not cur_norm:
                return False
            head_probe = prompt_norm[:12]
            tail_probe = prompt_norm[-12:]
            return (head_probe in cur_norm) or (tail_probe in cur_norm)

        def _input_failed_to_land(candidate: UiNode) -> bool:
            if "EditText" not in candidate.cls or candidate.password:
                return True
            empty_now, cur_txt = inspect_input_emptiness(candidate, effective_profile)
            if empty_now:
                return True
            if allow_append and not is_empty and cur_txt == existing_text:
                return True
            if not _prompt_matches_edit_text(cur_txt):
                return True
            return False

        def _check_post_type_drift(cur_nodes: List[UiNode], stage: str) -> Optional[SendResult]:
            nonlocal latest_state
            current_state = query_device_state(adb)
            latest_state = current_state
            if current_state.notification_shade_open:
                return SendResult(
                    ok=False,
                    status="needs_agent",
                    reason="NOTIFICATION_SHADE_OPEN",
                    serial=adb.serial,
                    app=profile.name,
                    package="com.android.systemui",
                    ime_restored=True,
                    message=f"System notification shade opened {stage}.",
                    input_center=input_xy,
                    ui_digest=build_ui_digest(cur_nodes),
                    last_nodes=tuple(cur_nodes),
                )
            cur_fg = current_state.foreground_package
            if cur_fg in NON_CHAT_SYSTEM_PACKAGES or (expected_pkg and cur_fg and cur_fg != expected_pkg):
                return SendResult(
                    ok=False,
                    status="needs_agent",
                    reason="WRONG_FOREGROUND_APP",
                    serial=adb.serial,
                    app=profile.name,
                    package=cur_fg,
                    ime_restored=True,
                    message=f"Foreground app drifted from {expected_pkg or fg_pkg!r} to {cur_fg!r} {stage}.",
                    input_center=input_xy,
                    ui_digest=build_ui_digest(cur_nodes),
                    last_nodes=tuple(cur_nodes),
                )
            drifted, _ = _inspect_nodes_package_drift(cur_nodes, expected_pkg)
            if drifted is not None:
                return SendResult(
                    ok=False,
                    status="needs_agent",
                    reason="WRONG_FOREGROUND_APP",
                    serial=adb.serial,
                    app=profile.name,
                    package=drifted,
                    ime_restored=True,
                    message=f"Foreground app drifted away from {expected_pkg or fg_pkg!r} to {drifted!r} {stage}.",
                    input_center=input_xy,
                    ui_digest=build_ui_digest(cur_nodes),
                    last_nodes=tuple(cur_nodes),
                )
            return None

        # 6. Fast path: zero-IME-switch ACTION_SET_TEXT via on-device DroidUiAgent when available.
        # Self-verifying: requires exact prompt landing + enabled Send button + zero drift/blockers;
        # transparently clears and falls back to AdbIME on apps that ignore ACTION_SET_TEXT (e.g. Kimi).
        typed_nodes: Optional[List[UiNode]] = None
        used_agent_set_text = False
        agent = _get_active_agent(adb)
        if agent is not None and not allow_append and not switched:
            try:
                edit_target = target
                if "EditText" not in edit_target.cls:
                    adb.tap(*edit_target.center)
                    sleep_fn(0.35)
                    revealed_nodes = _dump_nodes(adb)
                    rev_kind, rev_edit = find_input_target(
                        revealed_nodes, effective_profile, allow_draft_textview=False
                    )
                    if rev_kind == "input" and rev_edit is not None:
                        edit_target = rev_edit
                        input_xy = rev_edit.center
                if "EditText" in edit_target.cls:
                    ok_set, _, set_nodes, _ = agent.set_text(
                        prompt, bounds=edit_target.bounds, include_tree=True
                    )
                    if ok_set and set_nodes:
                        blk_fast = detect_safety_or_blocker(
                            set_nodes, foreground_pkg=fg_pkg, check_privacy=True
                        )
                        if blk_fast is not None:
                            return SendResult(
                                ok=False,
                                status=blk_fast.status,
                                reason=blk_fast.reason,
                                serial=adb.serial,
                                app=profile.name,
                                package=fg_pkg,
                                ime_restored=True,
                                message=blk_fast.message,
                                input_center=input_xy,
                                blocker=blk_fast,
                                ui_digest=build_ui_digest(set_nodes),
                                last_nodes=tuple(set_nodes),
                            )
                        drift_fast = _check_post_type_drift(set_nodes, "after agent set_text")
                        if drift_fast is not None:
                            return drift_fast
                        pk_fast, pe_fast = find_input_target(
                            set_nodes, effective_profile, allow_draft_textview=False
                        )
                        landed_ok = (
                            pk_fast == "input"
                            and pe_fast is not None
                            and not _input_failed_to_land(pe_fast)
                        )
                        send_fast = find_send_button(set_nodes, effective_profile) if click_send else None
                        send_ok = (not click_send) or (send_fast is not None and send_fast.enabled)
                        if landed_ok and send_ok:
                            typed_nodes = set_nodes
                            used_agent_set_text = True
                        else:
                            # App did not enable Send on ACTION_SET_TEXT; clear before AdbIME fallback.
                            try:
                                agent.set_text("", bounds=edit_target.bounds, include_tree=False)
                            except AgentError:
                                pass
            except (AgentError, AdbError, ValueError):
                typed_nodes = None
                used_agent_set_text = False

        if not used_agent_set_text:
            # Standard short, signal-safe AdbIME session: switch -> focus -> Base64 broadcast -> verify -> tap Send -> restore SogouIME
            elevated_focused_edit = not switched and "EditText" in target.cls and target.focused and target.y1 < 1800
            if not switched:
                session.enter_context(adb.adb_ime_session())
            if elevated_focused_edit:
                # Collapsing Sogou moves this still-focused field. Verify the broadcast before re-locating it.
                sleep_fn(0.35)
            else:
                adb.tap(*input_xy)
                sleep_fn(0.5)
            adb.input_b64_text(prompt, sleep_fn=sleep_fn)
            sleep_fn(0.6)

            try:
                typed_nodes = _dump_nodes(adb)
            except (AdbError, ValueError) as exc:
                return SendResult(
                    ok=False,
                    status="needs_agent",
                    reason="UI_DUMP_UNAVAILABLE",
                    serial=adb.serial,
                    app=profile.name,
                    package=fg_pkg,
                    ime_restored=True,
                    message=f"Could not dump UI XML to verify prompt input after typing: {exc}",
                    input_center=input_xy,
                )

            blocker = detect_safety_or_blocker(typed_nodes, foreground_pkg=fg_pkg, check_privacy=True)
            if blocker is not None:
                return SendResult(
                    ok=False,
                    status=blocker.status,
                    reason=blocker.reason,
                    serial=adb.serial,
                    app=profile.name,
                    package=fg_pkg,
                    ime_restored=True,
                    message=blocker.message,
                    input_center=input_xy,
                    blocker=blocker,
                    ui_digest=build_ui_digest(typed_nodes),
                    last_nodes=tuple(typed_nodes),
                )

            drift_res = _check_post_type_drift(typed_nodes, "after tapping input")
            if drift_res is not None:
                return drift_res

            # Verify text actually landed in an EditText (using `allow_draft_textview=False` so static
            # bottom disclaimer/reply TextViews are never mistaken for typed input if the box vanished).
            post_kind, post_edit = find_input_target(typed_nodes, effective_profile, allow_draft_textview=False)
            if post_kind != "input" or post_edit is None:
                msg = (
                    "Input bar reverted to voice mode instead of accepting text focus."
                    if post_kind == "switch_to_text"
                    else "Input box disappeared or could not be verified in XML after typing; refusing unverified action."
                )
                return SendResult(
                    ok=False,
                    status="needs_agent",
                    reason="INPUT_NOT_ACCEPTED",
                    serial=adb.serial,
                    app=profile.name,
                    package=fg_pkg,
                    ime_restored=True,
                    message=msg,
                    input_center=input_xy,
                    ui_digest=build_ui_digest(typed_nodes),
                    last_nodes=tuple(typed_nodes),
                )

            if _input_failed_to_land(post_edit):
                # Only retry-tap if the post-tap target is still empty/placeholder (or unchanged existing_text
                # when `--allow-append` was explicitly requested). Never retry-append into a newly appeared
                # unrelated pre-filled EditText (e.g. a modal form field holding a phone number)!
                post_empty, post_txt = inspect_input_emptiness(post_edit, effective_profile)
                safe_to_retry = post_empty or (allow_append and not is_empty and post_txt == existing_text)
                if not safe_to_retry:
                    return SendResult(
                        ok=False,
                        status="needs_agent",
                        reason="INPUT_NOT_ACCEPTED",
                        serial=adb.serial,
                        app=profile.name,
                        package=fg_pkg,
                        ime_restored=True,
                        message=(
                            f"Focused EditText contains unexpected pre-filled text ({post_txt[:40]!r}) "
                            "unrelated to prompt; refusing to append or send."
                        ),
                        input_center=input_xy,
                        ui_digest=build_ui_digest(typed_nodes),
                        last_nodes=tuple(typed_nodes),
                    )

                input_xy = post_edit.center
                adb.tap(*input_xy)
                sleep_fn(0.45)
                adb.input_b64_text(prompt, sleep_fn=sleep_fn)
                sleep_fn(0.6)
                try:
                    typed_nodes = _dump_nodes(adb)
                except (AdbError, ValueError) as exc:
                    return SendResult(
                        ok=False,
                        status="needs_agent",
                        reason="UI_DUMP_UNAVAILABLE",
                        serial=adb.serial,
                        app=profile.name,
                        package=fg_pkg,
                        ime_restored=True,
                        message=f"Could not dump UI XML after retry typing: {exc}",
                        input_center=input_xy,
                    )

                blocker = detect_safety_or_blocker(typed_nodes, foreground_pkg=fg_pkg, check_privacy=True)
                if blocker is not None:
                    return SendResult(
                        ok=False,
                        status=blocker.status,
                        reason=blocker.reason,
                        serial=adb.serial,
                        app=profile.name,
                        package=fg_pkg,
                        ime_restored=True,
                        message=blocker.message,
                        input_center=input_xy,
                        blocker=blocker,
                        ui_digest=build_ui_digest(typed_nodes),
                        last_nodes=tuple(typed_nodes),
                    )

                retry_drift = _check_post_type_drift(typed_nodes, "after retry typing")
                if retry_drift is not None:
                    return retry_drift

                retry_kind, retry_edit = find_input_target(typed_nodes, effective_profile, allow_draft_textview=False)
                if retry_kind != "input" or retry_edit is None or _input_failed_to_land(retry_edit):
                    return SendResult(
                        ok=False,
                        status="needs_agent",
                        reason="INPUT_NOT_ACCEPTED",
                        serial=adb.serial,
                        app=profile.name,
                        package=fg_pkg,
                        ime_restored=True,
                        message=(
                            "Input box did not accept ADB_INPUT_B64 broadcast after retry; "
                            "check that ADBKeyboard is enabled (`ime enable com.android.adbkeyboard/.AdbIME`) "
                            "and no overlay is stealing focus."
                        ),
                        input_center=input_xy,
                        ui_digest=build_ui_digest(typed_nodes),
                        last_nodes=tuple(typed_nodes),
                    )

        assert typed_nodes is not None

        if not click_send:
            return SendResult(
                ok=True,
                status="typed_only",
                reason="TYPED_WITHOUT_SEND",
                serial=adb.serial,
                app=profile.name,
                package=fg_pkg,
                ime_restored=True,
                input_center=input_xy,
                baseline_texts=tuple(baseline_texts),
                baseline_done_count=baseline_done_count,
                last_nodes=tuple(typed_nodes),
            )

        send_btn = find_send_button(typed_nodes, effective_profile)
        if send_btn is None:
            return SendResult(
                ok=False,
                status="needs_agent",
                reason="SEND_BUTTON_NOT_FOUND",
                serial=adb.serial,
                app=profile.name,
                package=fg_pkg,
                ime_restored=True,
                message=(
                    "Send button did not appear in XML after Base64 input (focus may have been lost "
                    "or app uses a custom submit button); refusing blind coordinate tap."
                ),
                input_center=input_xy,
                ui_digest=build_ui_digest(typed_nodes),
                last_nodes=tuple(typed_nodes),
            )

        send_xy = send_btn.center
        if restore_ime_before_send:
            # Restore SogouIME and collapse any popped soft keyboard BEFORE `before_send()`
            # (e.g. starting screenrecord) so the `ADB Keyboard {ON}` banner never enters video.
            session.close()
            if not used_agent_set_text:
                dismiss_fn = getattr(adb, "dismiss_soft_keyboard_if_shown", None)
                if callable(dismiss_fn):
                    sleep_fn(0.2)
                    kb_state = dismiss_fn(sleep_fn=sleep_fn)
                    if hasattr(kb_state, "full_soft_keyboard_shown"):
                        keyboard_hidden = not bool(kb_state.full_soft_keyboard_shown)
                for dump_attempt in range(2):
                    try:
                        clean_nodes = _dump_nodes(adb)
                        clean_send = find_send_button(clean_nodes, effective_profile)
                        if clean_send is not None:
                            send_xy = clean_send.center
                            typed_nodes = clean_nodes
                        break
                    except AdbError as exc:
                        if exc.code == "UI_DUMP_IDLE_BUSY" and dump_attempt == 0:
                            sleep_fn(0.35)
                            continue
                        break
                    except ValueError:
                        break
            else:
                keyboard_hidden = True
            dismissed_before_send = True
        if before_send is not None:
            before_send()
        adb.tap(*send_xy)
        if not used_agent_set_text:
            sleep_fn(0.3)

    # Upon exiting `with adb.adb_ime_session():`, SogouIME is ALREADY restored (unless owned by an outer
    # batch `adb_ime_session()`). If the chat app kept EditText focus after Send and SogouIME popped up
    # its full virtual keyboard, collapse it once via `dumpsys input_method` verification.
    if in_outer_ime_session or getattr(adb, "in_adb_ime_session", False):
        keyboard_hidden = True
    elif used_agent_set_text:
        # Agent ACTION_SET_TEXT never switches IME or focuses the soft keyboard on Qwen/DeepSeek.
        dismiss_fn = getattr(adb, "dismiss_soft_keyboard_if_shown", None)
        if callable(dismiss_fn):
            kb_state = dismiss_fn(sleep_fn=sleep_fn)
            if hasattr(kb_state, "full_soft_keyboard_shown"):
                keyboard_hidden = not bool(kb_state.full_soft_keyboard_shown)
        else:
            keyboard_hidden = True
    elif not dismissed_before_send:
        dismiss_fn = getattr(adb, "dismiss_soft_keyboard_if_shown", None)
        if callable(dismiss_fn):
            sleep_fn(0.2)
            kb_state = dismiss_fn(sleep_fn=sleep_fn)
            if hasattr(kb_state, "full_soft_keyboard_shown"):
                keyboard_hidden = not bool(kb_state.full_soft_keyboard_shown)
    return SendResult(
        ok=True,
        status="sent",
        reason="PROMPT_SENT",
        serial=adb.serial,
        app=profile.name,
        package=fg_pkg,
        ime_restored=True,
        input_center=input_xy,
        send_center=send_xy,
        baseline_texts=tuple(baseline_texts),
        baseline_done_count=baseline_done_count,
        last_nodes=tuple(typed_nodes),
        device_state=latest_state,
        keyboard_hidden=keyboard_hidden,
    )


def _try_diagnostic_capture(
    adb: AdbClient,
    diag_out_path: Optional[Path],
    blocker: Optional[BlockerInfo],
    known_nodes: Tuple[UiNode, ...],
    foreground_pkg: Optional[str],
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Optional[str]:
    if not diag_out_path:
        return None
    if blocker and blocker.reason == "PRIVACY_SCREEN_BLOCKED":
        return None
    try:
        shots = capture_clean(
            adb,
            out_path=Path(diag_out_path),
            mode="auto",
            check_privacy=True,
            known_nodes=known_nodes if known_nodes else None,
            foreground_pkg=foreground_pkg,
            scroll_pages=1,
            sleep_fn=sleep_fn,
        )
        return shots[0].path if shots else None
    except Exception:
        return None


def auto_chat(
    adb: AdbClient,
    prompt: str,
    out_path: Path,
    app: str = "auto",
    allow_append: bool = False,
    wake: bool = False,
    initial_sleep: Optional[float] = None,
    poll_interval: Optional[float] = None,
    timeout: Optional[float] = None,
    crop_mode: str = "auto",
    scroll_pages: int = 1,
    raw_out_path: Optional[Path] = None,
    diag_out_path: Optional[Path] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    scroll_to_top: bool = False,
    max_top_swipes: int = 6,
    *,
    initial_state: Optional[DeviceStateSnapshot] = None,
    initial_nodes: Optional[Sequence[UiNode]] = None,
    record_out_path: Optional[Path] = None,
    record_seconds: int = 120,
    record_bit_rate: int = DEFAULT_RECORD_BIT_RATE,
    record_tail_seconds: float = 1.5,
    record_scroll_to_bottom: bool = True,
    record_backend: str = "auto",
    scrcpy_bin: str = "",
    verify_video: bool = True,
) -> ChatResult:
    """
    End-to-end token-saving pipeline:
      1. `send_prompt` (XML-verified input + Base64 broadcast + XML-verified Send + immediate SogouIME restore)
      2. Optional clean screen recording (`scrcpy` live H.264 or fallback `screenrecord`) started right after
         IME restoration and before tapping Send, with smooth zero-velocity long-answer showcase scrolling
      3. `wait_for_completion` (adaptive early-probe XML stability/marker polling in Python)
      4. `capture_clean` (lossless `exec-out screencap -p` + privacy check + auto 2308/2212 pure crop)
    """
    if scroll_pages < 1 or max_top_swipes < 0:
        raise ValueError("scroll_pages must be >= 1 and max_top_swipes must be >= 0.")
    if record_out_path is not None and record_tail_seconds < 0:
        raise ValueError("record_tail_seconds must be >= 0.")
    overall_start = clock_fn()
    ime_restored = False
    video_out: Optional[Path] = Path(record_out_path) if record_out_path is not None else None
    recorder = None
    rec_started = False
    rec_started_at = 0.0
    rec_succeeded = False
    pull_future = None

    if video_out is not None:
        recorder = create_recorder(
            adb,
            video_out,
            seconds=record_seconds,
            bit_rate=record_bit_rate,
            probe=verify_video,
            sleep=sleep_fn,
            backend=record_backend,
            scrcpy_bin=scrcpy_bin,
        )

    def _start_recording() -> None:
        nonlocal rec_started, rec_started_at
        if recorder is not None and not rec_started:
            recorder.start()
            rec_started = True
            rec_started_at = clock_fn()

    try:
        send_kwargs: Dict[str, Any] = {}
        if initial_state is not None:
            send_kwargs["initial_state"] = initial_state
        if initial_nodes:
            send_kwargs["initial_nodes"] = initial_nodes
        if recorder is not None:
            send_kwargs["before_send"] = _start_recording
            send_kwargs["restore_ime_before_send"] = True
        send_res = send_prompt(
            adb=adb,
            prompt=prompt,
            app=app,
            allow_append=allow_append,
            click_send=True,
            wake=wake,
            sleep_fn=sleep_fn,
            **send_kwargs,
        )
        ime_restored = send_res.ime_restored
        if not send_res.ok:
            diag_saved = _try_diagnostic_capture(
                adb,
                diag_out_path=diag_out_path,
                blocker=send_res.blocker,
                known_nodes=send_res.last_nodes,
                foreground_pkg=send_res.package,
                sleep_fn=sleep_fn,
            )
            return ChatResult(
                ok=False,
                status=send_res.status,
                reason=send_res.reason,
                serial=adb.serial,
                app=send_res.app,
                package=send_res.package,
                ime_restored=ime_restored,
                elapsed_sec=clock_fn() - overall_start,
                polls=0,
                message=send_res.message,
                diagnostic_screenshot=diag_saved,
                blocker=send_res.blocker,
                ui_digest=send_res.ui_digest,
            )

        if recorder is not None and not rec_started:
            _start_recording()

        profile = resolve_profile(send_res.app, foreground_package=send_res.package)
        comp_cfg = CompletionConfig.for_profile(
            profile,
            initial_sleep=initial_sleep,
            poll_interval=poll_interval,
            timeout=timeout,
        )
        wait_kwargs: Dict[str, Any] = {}
        if getattr(send_res, "device_state", None) is not None:
            wait_kwargs["initial_state"] = send_res.device_state
        comp_res: CompletionResult = wait_for_completion(
            adb=adb,
            profile=profile,
            prompt=prompt,
            baseline_texts=send_res.baseline_texts,
            baseline_done_count=send_res.baseline_done_count,
            config=comp_cfg,
            foreground_pkg=send_res.package,
            wake=wake,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
            **wait_kwargs,
        )

        if not comp_res.ok:
            fail_pkg = comp_res.observed_package or send_res.package
            diag_fg = None if comp_res.reason == "WRONG_FOREGROUND_APP" else fail_pkg
            diag_saved = _try_diagnostic_capture(
                adb,
                diag_out_path=diag_out_path,
                blocker=comp_res.blocker,
                known_nodes=comp_res.last_nodes,
                foreground_pkg=diag_fg,
                sleep_fn=sleep_fn,
            )
            return ChatResult(
                ok=False,
                status=comp_res.status,
                reason=comp_res.reason,
                serial=adb.serial,
                app=profile.name,
                package=fail_pkg,
                ime_restored=ime_restored,
                elapsed_sec=clock_fn() - overall_start,
                polls=comp_res.polls,
                reply_preview=comp_res.reply_preview,
                message=(
                    comp_res.blocker.message
                    if comp_res.blocker
                    else (comp_res.message or f"Completion failed: {comp_res.reason}")
                ),
                diagnostic_screenshot=diag_saved,
                blocker=comp_res.blocker,
                ui_digest=comp_res.ui_digest,
            )

        known_nodes = comp_res.last_nodes
        if recorder is not None:
            if record_scroll_to_bottom:
                remaining_budget = (
                    record_seconds
                    - max(0.0, clock_fn() - rec_started_at)
                    - max(record_tail_seconds, 1.0)
                    - 3.0
                )
                _, scrolled_nodes = scroll_recording_to_bottom(
                    adb,
                    profile,
                    initial_nodes=comp_res.last_nodes,
                    foreground_pkg=send_res.package or profile.package or "",
                    sleep_fn=sleep_fn,
                    clock_fn=clock_fn,
                    max_seconds=max(0.0, remaining_budget),
                )
                if scrolled_nodes:
                    known_nodes = tuple(scrolled_nodes)
            if record_tail_seconds > 0:
                sleep_fn(record_tail_seconds)
            recorder.stop(verify_running=True)

        try:
            if recorder is not None:
                with ThreadPoolExecutor(max_workers=1) as pull_pool:
                    pull_future = pull_pool.submit(recorder.pull_and_verify)
                    shots = capture_clean(
                        adb=adb,
                        out_path=Path(out_path),
                        mode=crop_mode,
                        check_privacy=True,
                        known_nodes=known_nodes if known_nodes else None,
                        foreground_pkg=send_res.package,
                        raw_out_path=Path(raw_out_path) if raw_out_path else None,
                        scroll_pages=scroll_pages,
                        scroll_to_top=scroll_to_top,
                        max_top_swipes=max_top_swipes,
                        wake=wake,
                        dismiss_keyboard=(getattr(send_res, "keyboard_hidden", None) is not True),
                        sleep_fn=sleep_fn,
                        device_state=send_res.device_state,
                    )
                    pull_future.result()
                rec_succeeded = True
            else:
                shots = capture_clean(
                    adb=adb,
                    out_path=Path(out_path),
                    mode=crop_mode,
                    check_privacy=True,
                    known_nodes=known_nodes if known_nodes else None,
                    foreground_pkg=send_res.package,
                    raw_out_path=Path(raw_out_path) if raw_out_path else None,
                    scroll_pages=scroll_pages,
                    scroll_to_top=scroll_to_top,
                    max_top_swipes=max_top_swipes,
                    wake=wake,
                    dismiss_keyboard=(getattr(send_res, "keyboard_hidden", None) is not True),
                    sleep_fn=sleep_fn,
                    device_state=send_res.device_state,
                )
        except PrivacyBlockedError as exc:
            return ChatResult(
                ok=False,
                status="blocked",
                reason=exc.blocker.reason,
                serial=adb.serial,
                app=profile.name,
                package=send_res.package,
                ime_restored=ime_restored,
                elapsed_sec=clock_fn() - overall_start,
                polls=comp_res.polls,
                message=exc.blocker.message,
                blocker=exc.blocker,
                ui_digest=build_ui_digest(known_nodes),
            )
        except AdbError as exc:
            if exc.code in (
                "SCREEN_ASLEEP",
                "DEVICE_LOCKED",
                "PRIVACY_CHECK_UNVERIFIABLE",
                "IME_KEYBOARD_OCCLUDING",
            ):
                return ChatResult(
                    ok=False,
                    status="needs_agent",
                    reason=exc.code,
                    serial=adb.serial,
                    app=profile.name,
                    package=send_res.package,
                    ime_restored=ime_restored,
                    elapsed_sec=clock_fn() - overall_start,
                    polls=comp_res.polls,
                    reply_preview=comp_res.reply_preview,
                    message=exc.message,
                    ui_digest=build_ui_digest(known_nodes),
                )
            raise

        return ChatResult(
            ok=True,
            status="completed",
            reason="COMPLETED",
            serial=adb.serial,
            app=profile.name,
            package=send_res.package,
            ime_restored=ime_restored,
            elapsed_sec=clock_fn() - overall_start,
            polls=comp_res.polls,
            completion_signal=comp_res.completion_signal,
            reply_preview=comp_res.reply_preview,
            screenshots=tuple(shots),
            video_path=str(video_out) if video_out is not None else None,
        )
    finally:
        if recorder is not None and not rec_succeeded:
            if pull_future is not None:
                try:
                    pull_future.result()
                except Exception:
                    logging.exception("Background screenrecord pull failed during cleanup")
            if video_out is not None:
                video_out.unlink(missing_ok=True)
            recorder.cleanup(suppress_errors=True)
        if not ime_restored and not getattr(adb, "in_adb_ime_session", False):
            adb.restore_default_ime()
