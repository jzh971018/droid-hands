from __future__ import annotations

import time
from collections import Counter
from typing import Callable, List, Optional, Sequence, Tuple

from .adb import (
    AdbClient,
    AdbError,
    DeviceStateSnapshot,
    dump_ui_nodes as _dump_nodes,
    get_active_agent as _get_active_agent,
)
from .apps import AppProfile
from .completion import (
    CompletionResult,
    _build_reply_preview,
    _comp_fail,
    _is_busy_status_badge,
    _is_prompt_echo,
    _node_allowed_for_chat,
    _norm_text,
    _poll_dump_nodes,
    _preflight_completion_wait,
    _sleep_or_wait_quiet,
    _validate_poll_screen_and_blockers,
    count_done_markers,
    has_active_busy_control,
)
from .xml_ui import UiNode

MEDIA_BUSY_SUBSTRINGS: Tuple[str, ...] = (
    "正在生成",
    "正在绘制",
    "绘制中",
    "生成中",
    "图片生成中",
    "正在创作",
    "思考中",
)
MEDIA_FAILURE_SUBSTRINGS: Tuple[str, ...] = (
    "生成失败，请稍后重试",
    "当前内容无法生成",
    "内容无法生成",
    "图片生成失败",
    "绘制失败",
    "无法生成图片",
    "生成失败",
)
MEDIA_READY_LABELS = frozenset({
    "变高清",
    "局部改图",
    "图片改字",
    "扩图",
    "保存原图",
    "下载原图",
})


def find_media_image_nodes(
    nodes: Sequence[UiNode],
    *,
    expected_pkg: Optional[str] = None,
    min_width: int = 320,
    min_height: int = 320,
) -> List[UiNode]:
    """Locate visible generated-image containers inside the chat viewport, newest/bottom-most first."""
    scored: List[Tuple[int, int, UiNode]] = []
    for n in nodes or ():
        if not n.is_visible or not _node_allowed_for_chat(n, expected_pkg):
            continue
        w, h = n.width, n.height
        if w < min_width or h < min_height:
            continue
        if n.y1 < 200 or n.y2 > 1940:
            continue
        if w > 1030 and h > 1400:
            continue
        cls = n.cls or ""
        txt = (n.text or "").strip()
        if "ImageView" not in cls and not (n.clickable and len(txt) <= 12):
            continue
        scored.append((n.y2, w * h, n))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored]


def _find_prompt_bubble_bottom(
    nodes: Sequence[UiNode],
    prompt: Optional[str],
    expected_pkg: Optional[str] = None,
) -> Optional[int]:
    """Return the bottom y2 of the lowest visible chat node echoing `prompt`, or None."""
    norm_prompt = _norm_text(prompt or "")
    if len(norm_prompt) < 6:
        return None
    min_match_len = min(12, len(norm_prompt))
    bottom_y: Optional[int] = None
    for n in nodes or ():
        if not n.is_visible or not _node_allowed_for_chat(n, expected_pkg):
            continue
        if "EditText" in (n.cls or "") or n.y1 < 180 or n.y2 > 1960:
            continue
        raw = (n.text or "").strip()
        if not raw:
            continue
        norm_cand = _norm_text(raw)
        if len(norm_cand) < min_match_len:
            continue
        if _is_prompt_echo(norm_cand, norm_prompt):
            if bottom_y is None or n.y2 > bottom_y:
                bottom_y = n.y2
    return bottom_y


def _is_vertical_shift_of_baseline(
    cur_media: Sequence[UiNode],
    baseline_media: Sequence[UiNode],
) -> bool:
    """
    Detect when visible media containers are solely prior-turn containers shifted upward by a
    new user message bubble (same width/x-alignment/height, strictly smaller or equal y1).
    """
    if not cur_media or not baseline_media or len(cur_media) > len(baseline_media):
        return False
    for cm in cur_media:
        if not any(
            cm.short_cls == bm.short_cls
            and abs(cm.x1 - bm.x1) <= 8
            and abs(cm.x2 - bm.x2) <= 8
            and abs(cm.height - bm.height) <= 10
            and cm.y1 <= bm.y1
            for bm in baseline_media
        ):
            return False
    return True


def _evaluate_media_turn_readiness(
    nodes: Sequence[UiNode],
    *,
    profile: AppProfile,
    expected_pkg: Optional[str] = None,
    prompt: Optional[str] = None,
    baseline_media_nodes: Sequence[UiNode] = (),
    all_media: Optional[Sequence[UiNode]] = None,
) -> Tuple[List[UiNode], bool, bool, bool, bool, Optional[int]]:
    """
    Evaluate geometric readiness of the newest generated image in the current viewport.

    Returns:
      `(fresh_media_nodes, has_ready_on_newest, has_done_below_newest,
        has_done_below_prompt, only_shifted_baseline, prompt_anchor_y)`
    """
    media_list = list(all_media) if all_media is not None else find_media_image_nodes(nodes, expected_pkg=expected_pkg)
    prompt_anchor_y = _find_prompt_bubble_bottom(nodes, prompt, expected_pkg=expected_pkg)
    if prompt_anchor_y is not None:
        fresh_media = [m for m in media_list if m.y2 > prompt_anchor_y + 20]
    else:
        fresh_media = media_list

    only_shifted_baseline = (
        bool(baseline_media_nodes)
        and (
            (prompt_anchor_y is not None and not fresh_media)
            or (prompt_anchor_y is None and _is_vertical_shift_of_baseline(fresh_media, baseline_media_nodes))
        )
    )

    newest = fresh_media[0] if fresh_media else None
    min_y_for_prompt = (prompt_anchor_y - 20) if prompt_anchor_y is not None else 200
    done_descs = set(profile.done_descs)
    done_texts = set(profile.done_texts)

    has_ready_on_newest = False
    has_done_below_newest = False
    has_done_below_prompt = False

    for n in nodes or ():
        if not n.is_visible or not _node_allowed_for_chat(n, expected_pkg):
            continue
        if n.y1 < 200 or n.y2 > 2020:
            continue
        t = (n.text or "").strip()
        d = (n.desc or "").strip()

        if newest is not None and (t in MEDIA_READY_LABELS or d in MEDIA_READY_LABELS):
            if n.y1 >= max(min_y_for_prompt, newest.y1 - 40) and n.y1 <= newest.y2 + 140:
                has_ready_on_newest = True

        if (d in done_descs) or (t in done_texts):
            if prompt_anchor_y is not None and n.y1 >= min_y_for_prompt:
                has_done_below_prompt = True
            if newest is not None and n.y1 >= max(min_y_for_prompt, newest.y2 - 120):
                has_done_below_newest = True

    return (
        fresh_media,
        has_ready_on_newest,
        has_done_below_newest,
        has_done_below_prompt,
        only_shifted_baseline,
        prompt_anchor_y,
    )


def _media_snapshot(
    nodes: Sequence[UiNode],
    expected_pkg: Optional[str] = None,
    *,
    media_nodes: Optional[Sequence[UiNode]] = None,
) -> Tuple[Tuple[Tuple[str, Tuple[int, int, int, int]], ...], bool, Tuple[str, ...]]:
    """Compact signature of visible media containers, action chips, and tail text."""
    found = list(media_nodes) if media_nodes is not None else find_media_image_nodes(nodes, expected_pkg=expected_pkg)
    media_sig = tuple((n.short_id or n.short_cls, n.bounds) for n in found[:6])
    has_ready_label = False
    tail_texts: List[str] = []
    for n in nodes or ():
        if not n.is_visible or not _node_allowed_for_chat(n, expected_pkg):
            continue
        t = (n.text or "").strip()
        if not has_ready_label and 200 <= n.y1 <= 1980:
            if t in MEDIA_READY_LABELS or (n.desc or "").strip() in MEDIA_READY_LABELS:
                has_ready_label = True
        if len(t) >= 2 and n.y1 >= 220 and n.y2 <= 1950 and "EditText" not in (n.cls or ""):
            tail_texts.append(t[:40])
    return media_sig, has_ready_label, tuple(tail_texts[-6:])


def _media_busy_reason(
    nodes: Sequence[UiNode],
    profile: AppProfile,
    expected_pkg: Optional[str] = None,
    *,
    check_busy_ctrl: bool = True,
) -> Optional[str]:
    if check_busy_ctrl:
        ctrl = has_active_busy_control(nodes, profile, expected_pkg=expected_pkg)
        if ctrl:
            return ctrl
    for n in nodes or ():
        if not n.is_visible or not _node_allowed_for_chat(n, expected_pkg):
            continue
        if n.y1 < 220 or n.y2 > 1980 or "EditText" in (n.cls or ""):
            continue
        badge = _is_busy_status_badge(n.text, profile)
        if badge:
            return badge
        t = (n.text or "").strip()
        if t and len(t) <= 36 and "\n" not in t:
            for sub in MEDIA_BUSY_SUBSTRINGS:
                if sub in t:
                    return sub
    return None


def _collect_media_failure_hits(
    nodes: Sequence[UiNode],
    *,
    expected_pkg: Optional[str] = None,
    prompt_norm: str = "",
) -> List[str]:
    hits: List[str] = []
    for n in nodes or ():
        if not n.is_visible or not _node_allowed_for_chat(n, expected_pkg):
            continue
        if n.y1 < 200 or n.y2 > 1980 or "EditText" in (n.cls or ""):
            continue
        raw = (n.text or "").strip()
        if not raw or len(raw) > 64 or "\n" in raw:
            continue
        if prompt_norm and _norm_text(raw) in prompt_norm:
            continue
        for sub in MEDIA_FAILURE_SUBSTRINGS:
            if sub in raw:
                hits.append(raw)
                break
    return hits


def detect_media_failure(
    nodes: Sequence[UiNode],
    *,
    expected_pkg: Optional[str] = None,
    prompt: Optional[str] = None,
    baseline_nodes: Sequence[UiNode] = (),
    baseline_failure_counts: Optional[Counter] = None,
) -> Optional[str]:
    """
    Detect an in-chat image generation failure placeholder or safety refusal
    (e.g. `生成失败，请稍后重试`, `当前内容无法生成，请修改后重试`), subtracting any
    stale failure cards already present in `baseline_nodes`.
    """
    prompt_norm = _norm_text(prompt or "")
    cur_hits = _collect_media_failure_hits(nodes, expected_pkg=expected_pkg, prompt_norm=prompt_norm)
    if not cur_hits:
        return None
    if baseline_failure_counts is not None:
        base_counts = Counter(baseline_failure_counts)
    elif baseline_nodes:
        base_counts = Counter(
            _collect_media_failure_hits(baseline_nodes, expected_pkg=expected_pkg, prompt_norm=prompt_norm)
        )
    else:
        base_counts = None
    if base_counts:
        novel_hits: List[str] = []
        for h in cur_hits:
            if base_counts[h] > 0:
                base_counts[h] -= 1
            else:
                novel_hits.append(h)
        cur_hits = novel_hits
    return cur_hits[-1] if cur_hits else None


def _probe_media_below_fold(
    adb: AdbClient,
    *,
    expected_pkg: Optional[str],
    profile: AppProfile,
    prompt: Optional[str],
    baseline_nodes: Sequence[UiNode],
    baseline_media_sig: Tuple[Tuple[str, Tuple[int, int, int, int]], ...],
    baseline_tail_texts: Tuple[str, ...],
    baseline_done_count: int,
    sleep_fn: Callable[[float], None],
    baseline_failure_counts: Optional[Counter] = None,
) -> Tuple[str, Optional[str], List[UiNode]]:
    """
    Scroll down once to uncover a generated image or action toolbar pushed below the fold
    by a long prompt bubble. Returns `(status, detail, scrolled_nodes)` where `status` is
    one of `"ready"`, `"failed"`, `"busy"`, or `"none"`.
    """
    swipe_fn = getattr(adb, "swipe", None)
    if not callable(swipe_fn):
        return "none", None, []
    try:
        swipe_fn(540, 1700, 540, 620, duration_ms=420)
        sleep_fn(0.5)
        scrolled_nodes = _dump_nodes(adb)
    except (AdbError, ValueError):
        return "none", None, []
    if not scrolled_nodes:
        return "none", None, []

    busy_ctrl = has_active_busy_control(scrolled_nodes, profile, expected_pkg=expected_pkg)
    media_nodes = find_media_image_nodes(scrolled_nodes, expected_pkg=expected_pkg)
    cur_media_sig, has_ready_label, cur_tail_texts = _media_snapshot(
        scrolled_nodes, expected_pkg=expected_pkg, media_nodes=media_nodes
    )
    done_now = count_done_markers(scrolled_nodes, profile=profile, expected_pkg=expected_pkg)
    media_changed = bool(media_nodes) and (
        not baseline_media_sig
        or cur_media_sig != baseline_media_sig
        or (bool(cur_tail_texts) and cur_tail_texts != baseline_tail_texts)
    )
    already_finished = (
        has_ready_label
        and bool(media_nodes)
        and done_now >= 1
        and (done_now > baseline_done_count or media_changed)
    )
    if busy_ctrl is not None or (
        _media_busy_reason(scrolled_nodes, profile, expected_pkg=expected_pkg, check_busy_ctrl=False)
        and not already_finished
    ):
        return "busy", None, scrolled_nodes

    fail_text = detect_media_failure(
        scrolled_nodes,
        expected_pkg=expected_pkg,
        prompt=prompt,
        baseline_nodes=baseline_nodes,
        baseline_failure_counts=baseline_failure_counts,
    )
    if fail_text and not (has_ready_label and bool(media_nodes)):
        return "failed", fail_text, scrolled_nodes

    has_media_evidence = bool(media_nodes) or has_ready_label
    if has_media_evidence and (
        has_ready_label
        or done_now > baseline_done_count
        or (done_now >= 1 and media_changed)
    ):
        return "ready", "scroll_probe+media", scrolled_nodes
    return "none", None, scrolled_nodes


def wait_for_media_completion(
    adb: AdbClient,
    profile: AppProfile,
    prompt: Optional[str] = None,
    baseline_nodes: Sequence[UiNode] = (),
    baseline_done_count: int = 0,
    *,
    timeout: float = 120.0,
    initial_sleep: float = 4.0,
    poll_interval: float = 2.5,
    render_settle_sec: float = 2.5,
    scroll_probe_on_idle: bool = True,
    auto_allow_location: bool = True,
    foreground_pkg: Optional[str] = None,
    wake: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    initial_state: Optional[DeviceStateSnapshot] = None,
) -> CompletionResult:
    """
    Media/image-generation completion detector eliminating multi-turn & long-prompt false timeouts.

    Instead of relying on visible `done_count > baseline_done_count` (which breaks on Turn 2+ once
    Turn 1's toolbar scrolls off-screen), tracks a three-signal state machine:
      1. `busy_to_idle+media`: observed busy generation state (`停止`/`正在绘制`/etc.) transition to idle
         with a visible media container / action chip / new done marker.
      2. `done_marker+media`: idle with `done_now > baseline_done_count` and visible media or action chip.
      3. `media_appeared`: idle with a changed media/text snapshot beyond `baseline_nodes` across 2 consecutive
         idle polls (handles fast generations finishing before the first busy poll).
    """
    if initial_sleep < 0 or poll_interval <= 0 or timeout <= 0 or render_settle_sec < 0:
        raise ValueError("wait_for_media_completion timing parameters must be positive (initial/settle >= 0).")

    start_ts = clock_fn()
    state_res, expected_pkg, early_err = _preflight_completion_wait(
        adb, profile, foreground_pkg, wake, sleep_fn, clock_fn, start_ts, initial_state
    )
    if early_err is not None:
        return early_err
    assert state_res is not None
    state = state_res

    baseline_media_nodes = find_media_image_nodes(baseline_nodes, expected_pkg=expected_pkg)
    baseline_media_sig, _, baseline_tail_texts = _media_snapshot(
        baseline_nodes, expected_pkg=expected_pkg, media_nodes=baseline_media_nodes
    )
    baseline_fail_counts = (
        Counter(_collect_media_failure_hits(baseline_nodes, expected_pkg=expected_pkg, prompt_norm=_norm_text(prompt or "")))
        if baseline_nodes
        else Counter()
    )
    agent = _get_active_agent(adb) if sleep_fn is time.sleep else None
    prefetched_nodes: Optional[List[UiNode]] = None

    if initial_sleep > 0:
        effective_init = min(initial_sleep, timeout)
        if agent is not None:
            init_timeout_ms = max(700, int(effective_init * 1000))
            init_min_ms = min(1500, init_timeout_ms) if effective_init <= 5.0 else init_timeout_ms
            agent, prefetched_nodes = _sleep_or_wait_quiet(
                agent, init_timeout_ms / 1000.0, sleep_fn, quiet_ms=700, min_wait_ms=init_min_ms
            )
        else:
            sleep_fn(effective_init)

    polls = 0
    consecutive_dump_errors = 0
    saw_busy = False
    last_was_busy = False
    idle_confirm_polls = 0
    appeared_confirm_polls = 0
    no_media_idle_polls = 0
    scroll_probes_used = 0
    last_probe_ts = start_ts - 999.0
    prev_appeared_sig = None
    last_nodes: List[UiNode] = []

    def _media_fail(detail: Optional[str], ui_nodes: Sequence[UiNode]) -> CompletionResult:
        return _comp_fail(
            "MEDIA_GENERATION_FAILED",
            status="failed",
            elapsed_sec=clock_fn() - start_ts,
            polls=polls,
            message=f"Media generation failed in app UI: {detail}",
            reply_preview=detail or "",
            ui_nodes=ui_nodes,
        )

    def _run_scroll_probe() -> Tuple[str, Optional[str], List[UiNode]]:
        nonlocal last_nodes
        p_status, p_detail, s_nodes = _probe_media_below_fold(
            adb,
            expected_pkg=expected_pkg,
            profile=profile,
            prompt=prompt,
            baseline_nodes=baseline_nodes,
            baseline_media_sig=baseline_media_sig,
            baseline_tail_texts=baseline_tail_texts,
            baseline_done_count=baseline_done_count,
            sleep_fn=sleep_fn,
            baseline_failure_counts=baseline_fail_counts,
        )
        if s_nodes:
            last_nodes = s_nodes
        return p_status, p_detail, s_nodes

    while True:
        elapsed = clock_fn() - start_ts
        if elapsed > timeout and polls > 0:
            break

        polls += 1
        nodes, prefetched_nodes, consecutive_dump_errors, is_idle_busy, state, dump_err = _poll_dump_nodes(
            adb,
            prefetched_nodes,
            state=state,
            last_nodes=last_nodes,
            consecutive_dump_errors=consecutive_dump_errors,
            max_errors=4,
            wake=wake,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
            start_ts=start_ts,
            polls=polls,
        )
        if dump_err is not None:
            return dump_err
        if nodes is None:
            last_was_busy = is_idle_busy
            if is_idle_busy:
                saw_busy = True
            rem = timeout - (clock_fn() - start_ts)
            if rem <= 0:
                break
            sleep_fn(min(poll_interval, rem))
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
            auto_allow_location=auto_allow_location,
        )
        if blocker_err is not None:
            return blocker_err
        last_nodes = nodes

        busy_ctrl = has_active_busy_control(nodes, profile, expected_pkg=expected_pkg)
        all_media = find_media_image_nodes(nodes, expected_pkg=expected_pkg)
        cur_media_sig, has_ready_label, cur_tail_texts = _media_snapshot(
            nodes, expected_pkg=expected_pkg, media_nodes=all_media
        )
        done_now = count_done_markers(nodes, profile=profile, expected_pkg=expected_pkg)
        (
            fresh_media_nodes,
            has_ready_on_newest,
            has_done_below_newest,
            has_done_below_prompt,
            only_shifted_baseline,
            prompt_anchor_y,
        ) = _evaluate_media_turn_readiness(
            nodes,
            profile=profile,
            expected_pkg=expected_pkg,
            prompt=prompt,
            baseline_media_nodes=baseline_media_nodes,
            all_media=all_media,
        )
        newest_media_ready = has_ready_on_newest or has_done_below_newest
        is_multi_turn_media = bool(baseline_media_sig) or baseline_done_count > 0
        media_changed = (
            bool(fresh_media_nodes)
            and not only_shifted_baseline
            and (
                not baseline_media_sig
                or cur_media_sig != baseline_media_sig
                or (bool(cur_tail_texts) and cur_tail_texts != baseline_tail_texts)
            )
        )
        already_finished = (
            bool(fresh_media_nodes)
            and not only_shifted_baseline
            and has_ready_on_newest
            and done_now >= 1
            and (done_now > baseline_done_count or media_changed)
        )
        if busy_ctrl is not None:
            is_busy = True
        else:
            text_busy = _media_busy_reason(nodes, profile, expected_pkg=expected_pkg, check_busy_ctrl=False)
            is_busy = bool(text_busy) and not already_finished
        last_was_busy = is_busy

        if is_busy:
            saw_busy = True
            idle_confirm_polls = 0
            appeared_confirm_polls = 0
            no_media_idle_polls = 0
            prev_appeared_sig = None
        else:
            fail_text = detect_media_failure(
                nodes,
                expected_pkg=expected_pkg,
                prompt=prompt,
                baseline_failure_counts=baseline_fail_counts,
            )
            if fail_text and not (has_ready_on_newest and bool(fresh_media_nodes)):
                return _media_fail(fail_text, nodes)

            has_media_evidence = bool(fresh_media_nodes) or (
                has_ready_label and prompt_anchor_y is None and not only_shifted_baseline
            )
            signal: Optional[str] = None

            done_increased_for_turn = done_now > baseline_done_count and (
                prompt_anchor_y is None or has_done_below_prompt or has_ready_on_newest
            )
            if done_increased_for_turn and has_media_evidence and (not is_multi_turn_media or newest_media_ready):
                signal = "done_marker+media"
            elif saw_busy and (
                (has_media_evidence and not only_shifted_baseline)
                or (done_now >= 1 and (prompt_anchor_y is None or has_done_below_prompt))
            ):
                idle_confirm_polls += 1
                if idle_confirm_polls >= 1 or (media_changed and (has_ready_on_newest or done_now >= 1)):
                    signal = "busy_to_idle+media"
            elif media_changed and (
                newest_media_ready if is_multi_turn_media else (has_ready_label or done_now >= 1)
            ):
                cur_state_sig = (cur_media_sig, cur_tail_texts, done_now)
                if prev_appeared_sig == cur_state_sig:
                    appeared_confirm_polls += 1
                else:
                    appeared_confirm_polls = 0
                    prev_appeared_sig = cur_state_sig
                if appeared_confirm_polls >= 1:
                    signal = "media_appeared"

            if signal is None and (
                (not has_media_evidence and done_now <= baseline_done_count)
                or only_shifted_baseline
            ):
                no_media_idle_polls += 1
                now_ts = clock_fn()
                elapsed_now = now_ts - start_ts
                should_probe = (
                    scroll_probe_on_idle
                    and scroll_probes_used < 2
                    and (
                        (saw_busy and no_media_idle_polls >= 2)
                        or (elapsed_now >= min(timeout * 0.45, 55.0) and (now_ts - last_probe_ts) >= 20.0)
                    )
                )
                if should_probe:
                    scroll_probes_used += 1
                    last_probe_ts = now_ts
                    probe_status, probe_detail, scrolled_nodes = _run_scroll_probe()
                    if probe_status == "failed":
                        return _media_fail(probe_detail, scrolled_nodes)
                    if probe_status == "busy":
                        saw_busy = True
                        last_was_busy = True
                        no_media_idle_polls = 0
                    elif probe_status == "ready":
                        nodes = scrolled_nodes
                        _, _, cur_tail_texts = _media_snapshot(scrolled_nodes, expected_pkg=expected_pkg)
                        signal = probe_detail or "scroll_probe+media"
            else:
                no_media_idle_polls = 0

            if signal is not None:
                final_nodes = list(nodes)
                if render_settle_sec > 0:
                    if agent is not None:
                        settle_ms = max(350, int(render_settle_sec * 1000))
                        agent, settled_nodes = _sleep_or_wait_quiet(
                            agent,
                            settle_ms / 1000.0,
                            sleep_fn,
                            quiet_ms=350,
                            min_wait_ms=min(550, settle_ms),
                        )
                        if settled_nodes:
                            final_nodes = settled_nodes
                    else:
                        sleep_fn(render_settle_sec)
                        try:
                            refreshed = _dump_nodes(adb)
                            if refreshed:
                                final_nodes = refreshed
                        except (AdbError, ValueError):
                            pass
                return CompletionResult(
                    ok=True,
                    status="completed",
                    reason="COMPLETED",
                    completion_signal=signal,
                    elapsed_sec=clock_fn() - start_ts,
                    polls=polls,
                    reply_preview=_build_reply_preview(cur_tail_texts),
                    reply_texts=tuple(cur_tail_texts),
                    last_nodes=tuple(final_nodes),
                )

        rem = timeout - (clock_fn() - start_ts)
        if rem <= 0:
            break
        wait_sec = min(poll_interval, rem)
        agent, prefetched_nodes = _sleep_or_wait_quiet(agent, wait_sec, sleep_fn, quiet_ms=650)

    if scroll_probe_on_idle and not last_was_busy:
        probe_status, probe_detail, scrolled_nodes = _run_scroll_probe()
        if probe_status == "ready":
            _, _, cur_tail_texts = _media_snapshot(scrolled_nodes, expected_pkg=expected_pkg)
            return CompletionResult(
                ok=True,
                status="completed",
                reason="COMPLETED",
                completion_signal=probe_detail or "scroll_probe+media",
                elapsed_sec=clock_fn() - start_ts,
                polls=polls,
                reply_preview=_build_reply_preview(cur_tail_texts),
                reply_texts=tuple(cur_tail_texts),
                last_nodes=tuple(scrolled_nodes),
            )
        if probe_status == "failed":
            return _media_fail(probe_detail, scrolled_nodes)
        if probe_status == "busy":
            last_was_busy = True

    return _comp_fail(
        "STILL_GENERATING" if last_was_busy else "MEDIA_NOT_READY",
        status="timeout",
        elapsed_sec=clock_fn() - start_ts,
        polls=polls,
        ui_nodes=last_nodes,
    )
