"""Media attachment (MediaStore ACTION_SEND) and generated-image lightbox/original capture primitives."""
from __future__ import annotations

import logging
import os
import re
import shlex
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from PIL import Image

from .adb import AdbClient, AdbError, dump_ui_nodes, get_active_agent
from .agent_client import AgentError
from .apps import GENERIC_PROFILE, AppProfile, resolve_profile
from .media_completion import MEDIA_READY_LABELS, detect_media_failure, find_media_image_nodes
from .screenshot import capture_clean
from .xml_ui import UiNode, detect_safety_or_blocker, find_input_target

LONG_PROMPT_CHAR_THRESHOLD = 120

VALID_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

ATTACHMENT_PREVIEW_LABELS = frozenset({"移除附件", "移除图片", "删除图片", "图片预览", "附件预览"})
LIGHTBOX_ACTION_LABELS = frozenset({
    "保存",
    "保存原图",
    "下载原图",
    "无水印下载",
    "去水印下载",
    "局部改图",
    "图片改字",
    "扩图",
    "变视频",
})
LIGHTBOX_SAVE_LABELS = ("保存原图", "无水印下载", "去水印下载", "下载原图", "保存", "下载")
LIGHTBOX_ALLOW_CONFIRM_LABELS = frozenset({
    "保存到相册", "保存至相册", "允许", "仅在使用中允许", "始终允许", "无水印保存", "保存原图", "下载原图",
})
WATERMARK_SWITCH_KEYWORDS: Tuple[str, ...] = ("去除AI生成水印", "去除千问品牌水印")
WATERMARK_NOTICE_CONFIRM_LABELS = frozenset({"确认", "我知道了", "同意并确认"})
WATERMARK_NOTICE_TITLE_KEYWORDS: Tuple[str, ...] = ("水印设置", "AI生成水印", "去水印")
CHAT_HEADER_NEW_CHAT_DESCS = frozenset({"新建对话", "开启新对话", "创建新对话", "新对话", "New chat"})


@dataclass(frozen=True)
class AttachmentInfo:
    uri: str
    package: str
    filename: str
    nodes: Tuple[UiNode, ...] = ()


@dataclass(frozen=True)
class MediaCaptureResult:
    ok: bool
    lightbox_opened: bool
    preview_path: Optional[str] = None
    original_path: Optional[str] = None
    image_bounds: Optional[Tuple[int, int, int, int]] = None
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        if self.image_bounds is not None:
            out["image_bounds"] = list(self.image_bounds)
        else:
            del out["image_bounds"]
        if not self.preview_path:
            out.pop("preview_path", None)
        if not self.original_path:
            out.pop("original_path", None)
        if not self.message:
            out.pop("message", None)
        return out


@contextmanager
def attach_image_session(
    adb: AdbClient,
    image_path: Path,
    *,
    app: str = "qwen",
    package: Optional[str] = None,
    wait_timeout: float = 8.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Iterator[AttachmentInfo]:
    """
    Stage a single compliant image via MediaStore `ACTION_SEND` into the target app without
    ever opening the device gallery picker, confirm attachment thumbnail presence, and guarantee
    cleanup of the MediaStore row & `/data/local/tmp` file on exit.
    """
    src = Path(image_path).expanduser().resolve()
    ext = src.suffix.lower()
    if ext not in VALID_IMAGE_EXTENSIONS or not src.is_file():
        raise ValueError(f"Unsupported or missing image file: {image_path}")
    target_pkg = (package or "").strip() or (resolve_profile(app).package or "")
    if not target_pkg:
        raise ValueError(f"Could not resolve target Android package for app={app!r}")

    mime = _MIME_BY_EXT[ext]
    token = uuid.uuid4().hex[:10]
    name = f"droid-hands-img-{token}{ext}"
    staged = f"/data/local/tmp/{name}"
    media = "content://media/external/images/media"
    where = f"\"_display_name='{name}'\""
    uri: Optional[str] = None
    inserted = False

    try:
        adb.run("push", str(src), staged, timeout=60)
        adb.shell(f"content insert --uri {media} --bind _display_name:s:{name} --bind mime_type:s:{mime}")
        inserted = True
        reply = adb.shell(f"content query --uri {media} --projection _id --where {where}")
        ids = re.findall(r"\b_id=(\d+)\b", getattr(reply, "stdout", "") or "")
        if not ids:
            raise AdbError("ATTACHMENT_NOT_CONFIRMED", f"Could not query inserted MediaStore row for {name}.")
        uri = f"{media}/{ids[-1]}"
        adb.shell(f"content write --uri {uri} < {staged}", timeout=60)

        res = adb.shell(
            f"am start -W -a android.intent.action.SEND -t {mime} "
            f"--eu android.intent.extra.STREAM {uri} -f 1 -p {target_pkg}"
        )
        res_out = getattr(res, "stdout", "") or ""
        if "Error" in res_out or getattr(res, "returncode", 0) != 0:
            raise AdbError("ATTACHMENT_NOT_CONFIRMED", f"Target app failed to receive image: {res_out.strip()}")

        confirmed_nodes: Sequence[UiNode] = ()
        deadline = clock_fn() + max(0.5, float(wait_timeout))
        confirmed = False
        while True:
            sleep_fn(0.4)
            confirmed_nodes = dump_ui_nodes(adb)
            for n in confirmed_nodes:
                if not getattr(n, "is_visible", True):
                    continue
                d = (getattr(n, "desc", "") or "").strip()
                t = (getattr(n, "text", "") or "").strip()
                if d in ATTACHMENT_PREVIEW_LABELS or t in ATTACHMENT_PREVIEW_LABELS or name in d or name in t:
                    confirmed = True
                    break
            if confirmed or clock_fn() >= deadline:
                break

        if not confirmed:
            raise AdbError(
                "ATTACHMENT_NOT_CONFIRMED",
                f"Attachment preview thumbnail ({sorted(ATTACHMENT_PREVIEW_LABELS)[0]}) did not appear in {target_pkg}.",
            )

        dismiss_fn = getattr(adb, "dismiss_soft_keyboard_if_shown", None)
        if callable(dismiss_fn):
            dismiss_fn(sleep_fn=sleep_fn)

        yield AttachmentInfo(uri=uri, package=target_pkg, filename=name, nodes=tuple(confirmed_nodes))
    finally:
        try:
            if uri:
                adb.shell(f"content delete --uri {uri}", check=False)
            elif inserted:
                adb.shell(f"content delete --uri {media} --where {where}", check=False)
        except (AdbError, OSError):
            logging.debug("Failed to delete temporary MediaStore row during cleanup", exc_info=True)
        try:
            adb.shell(f"rm -f {staged}", check=False)
        except (AdbError, OSError):
            logging.debug("Failed to remove temporary staged file during cleanup", exc_info=True)


def is_image_lightbox_open(
    nodes: Sequence[UiNode],
    *,
    profile: Optional[AppProfile] = None,
) -> bool:
    """Detect whether a full-screen image preview/lightbox is open (tolerates bottom edit EditText)."""
    visible = [n for n in (nodes or ()) if getattr(n, "is_visible", True)]
    if not visible:
        return False
    for n in visible:
        t = (getattr(n, "text", "") or "").strip()
        d = (getattr(n, "desc", "") or "").strip()
        if t in LIGHTBOX_ACTION_LABELS or d in LIGHTBOX_ACTION_LABELS:
            return True
    has_new_chat = any((getattr(n, "desc", "") or "").strip() in CHAT_HEADER_NEW_CHAT_DESCS for n in visible)
    placeholders = {"发消息或按住说话..."}
    if profile is not None:
        placeholders.update(p for p in getattr(profile, "input_placeholders", ()) if p)
    has_main_placeholder = any((getattr(n, "text", "") or "").strip() in placeholders for n in visible)
    return (not has_new_chat) and (not has_main_placeholder)


def _list_recent_device_images(adb: AdbClient) -> Set[str]:
    proc = adb.shell(
        "find /sdcard/Pictures /sdcard/DCIM /sdcard/Download -not -path '*/.*' -type f "
        "\\( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' -o -iname '*.webp' \\) -mmin -5 2>/dev/null",
        check=False,
    )
    out = getattr(proc, "stdout", "") or ""
    return {line.strip() for line in out.splitlines() if line.strip()}


def _find_lightbox_save_button(nodes: Sequence[UiNode]) -> Optional[UiNode]:
    rank = {label: i for i, label in enumerate(LIGHTBOX_SAVE_LABELS)}
    candidates = []
    for n in nodes or ():
        if not getattr(n, "is_visible", True) or not getattr(n, "enabled", True):
            continue
        t = (getattr(n, "text", "") or "").strip()
        d = (getattr(n, "desc", "") or "").strip()
        hit = t if t in rank else (d if d in rank else None)
        if hit is None:
            continue
        if n.y2 < 300:
            continue
        score = (len(LIGHTBOX_SAVE_LABELS) - rank[hit]) * 100
        if n.y1 >= 1650:
            score += 500
        if n.x2 >= 650:
            score += 200
        candidates.append((score, n))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def enable_save_sheet_watermark_switches(
    adb: AdbClient,
    nodes: Sequence[UiNode],
    *,
    expected_pkg: Optional[str] = None,
    switch_keywords: Sequence[str] = WATERMARK_SWITCH_KEYWORDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[List[UiNode], List[str]]:
    """
    Enable unchecked watermark-removal `Switch` controls inside an app's save sheet
    (e.g. Qwen's `去除AI生成水印` and `去除千问品牌水印`) one at a time, automatically
    confirming one-time legal-notice modals (e.g. `AI生成水印设置` -> `确认`) and backing
    out gracefully if a member-only toggle opens a membership upsell sheet.
    """
    latest_nodes = list(nodes)
    toggled: List[str] = []

    for kw in switch_keywords:
        cur_nodes = latest_nodes
        sw = next(
            (
                n
                for n in cur_nodes
                if getattr(n, "is_visible", True)
                and "Switch" in (getattr(n, "cls", "") or "")
                and kw in ((getattr(n, "desc", "") or "") + (getattr(n, "text", "") or ""))
            ),
            None,
        )
        if sw is None or getattr(sw, "checked", False):
            latest_nodes = cur_nodes
            continue

        adb.tap(*sw.center)
        sleep_fn(0.7)
        after_nodes = dump_ui_nodes(adb)

        has_notice_title = any(
            getattr(n, "is_visible", True)
            and any(tk in ((getattr(n, "text", "") or "") + (getattr(n, "desc", "") or "")) for tk in WATERMARK_NOTICE_TITLE_KEYWORDS)
            and "Switch" not in (getattr(n, "cls", "") or "")
            for n in after_nodes
        )
        if has_notice_title:
            confirm_btn = next(
                (
                    n
                    for n in after_nodes
                    if getattr(n, "is_visible", True)
                    and getattr(n, "clickable", False)
                    and ((getattr(n, "text", "") or getattr(n, "desc", "") or "").strip() in WATERMARK_NOTICE_CONFIRM_LABELS)
                ),
                None,
            )
            if confirm_btn is not None:
                adb.tap(*confirm_btn.center)
                sleep_fn(0.7)
                after_nodes = dump_ui_nodes(adb)

        blocker = detect_safety_or_blocker(after_nodes, foreground_pkg=expected_pkg, check_privacy=False)
        if blocker is not None and blocker.reason in ("PAYMENT_BLOCKED", "QUOTA_OR_MEMBERSHIP_REQUIRED"):
            adb.keyevent("KEYCODE_BACK")
            sleep_fn(0.7)
            after_nodes = dump_ui_nodes(adb)

        latest_nodes = after_nodes
        toggled.append(kw)

    return latest_nodes, toggled


def capture_image_result(
    adb: AdbClient,
    *,
    out_preview: Optional[Path] = None,
    out_original: Optional[Path] = None,
    nodes: Optional[Sequence[UiNode]] = None,
    profile: Optional[AppProfile] = None,
    expected_pkg: Optional[str] = None,
    remove_remote_saved: bool = True,
    enable_watermark_removal: bool = True,
    save_timeout: float = 10.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> MediaCaptureResult:
    """
    Tap the latest generated image in chat to open its full-screen preview, capture a clean
    preview PNG (`out_preview`) and/or save & pull the watermark-free original image (`out_original`),
    then exit cleanly back to the conversation view.
    """
    if out_preview is None and out_original is None:
        raise ValueError("Provide at least one of out_preview or out_original.")

    pkg = expected_pkg or (profile.package if profile is not None else None)
    cur_nodes = list(nodes) if nodes else dump_ui_nodes(adb)
    has_ready_chip = any(
        getattr(n, "is_visible", True)
        and (
            (getattr(n, "text", "") or "").strip() in MEDIA_READY_LABELS
            or (getattr(n, "desc", "") or "").strip() in MEDIA_READY_LABELS
        )
        for n in cur_nodes
    )
    fail_text = detect_media_failure(cur_nodes, expected_pkg=pkg)
    if fail_text and not has_ready_chip:
        raise AdbError(
            "MEDIA_GENERATION_FAILED",
            f"Generated image failed in app UI: {fail_text}",
            {"matched_text": fail_text},
        )

    media_nodes = find_media_image_nodes(cur_nodes, expected_pkg=pkg)
    if not media_nodes:
        raise AdbError("MEDIA_IMAGE_NOT_FOUND", "No generated image container found in current viewport.")

    agent = get_active_agent(adb) if sleep_fn is time.sleep else None

    def _wait_and_dump(wait_sec: float, quiet_ms: int = 260, min_ms: int = 260) -> List[UiNode]:
        nonlocal agent
        if agent is not None:
            try:
                t_ms = max(quiet_ms, int(wait_sec * 1000))
                _, tree, _ = agent.wait_quiet(
                    quiet_ms=quiet_ms,
                    timeout_ms=t_ms,
                    min_wait_ms=min(min_ms, t_ms),
                    include_tree=True,
                )
                if tree is not None:
                    return tree
            except AgentError:
                agent = None
        sleep_fn(wait_sec)
        return dump_ui_nodes(adb)

    target = media_nodes[0]
    adb.tap(*target.center)
    lb_nodes = _wait_and_dump(1.5, quiet_ms=280, min_ms=320)
    if not is_image_lightbox_open(lb_nodes, profile=profile):
        adb.tap(*target.center)
        lb_nodes = _wait_and_dump(1.4, quiet_ms=280, min_ms=320)
    if not is_image_lightbox_open(lb_nodes, profile=profile):
        raise AdbError("LIGHTBOX_NOT_OPENED", f"Tapping image at {target.center} did not open full-screen preview.")

    preview_saved: Optional[str] = None
    original_saved: Optional[str] = None
    try:
        if out_preview is not None:
            p_prev = Path(out_preview)
            capture_clean(
                adb,
                out_path=p_prev,
                mode="normal",
                check_privacy=False,
                dismiss_keyboard=False,
                sleep_fn=sleep_fn,
            )
            preview_saved = str(p_prev)

        if out_original is not None:
            save_btn = _find_lightbox_save_button(lb_nodes)
            if save_btn is None:
                raise AdbError("SAVE_BUTTON_NOT_FOUND", "Could not locate save/download button in image lightbox.")

            before_files = _list_recent_device_images(adb)
            adb.tap(*save_btn.center)

            deadline = clock_fn() + max(1.0, float(save_timeout))
            new_remote: Optional[str] = None
            tapped_confirm = False
            switches_handled = False
            while True:
                sleep_fn(0.8)
                after_files = _list_recent_device_images(adb)
                diff = sorted(after_files - before_files)
                if diff:
                    new_remote = diff[-1]
                    break
                post_nodes = dump_ui_nodes(adb)
                blocker = detect_safety_or_blocker(post_nodes, foreground_pkg=pkg, check_privacy=False)
                if blocker is not None and blocker.reason in ("PAYMENT_BLOCKED", "QUOTA_OR_MEMBERSHIP_REQUIRED"):
                    raise AdbError(blocker.reason, blocker.message, {"matched_text": blocker.matched_text})
                if enable_watermark_removal and not switches_handled:
                    has_wm_switch = any(
                        getattr(n, "is_visible", True)
                        and "Switch" in (getattr(n, "cls", "") or "")
                        and any(kw in ((getattr(n, "desc", "") or "") + (getattr(n, "text", "") or "")) for kw in WATERMARK_SWITCH_KEYWORDS)
                        for n in post_nodes
                    )
                    if has_wm_switch:
                        post_nodes, _ = enable_save_sheet_watermark_switches(
                            adb,
                            post_nodes,
                            expected_pkg=pkg,
                            sleep_fn=sleep_fn,
                        )
                        switches_handled = True
                if not tapped_confirm:
                    for n in post_nodes:
                        if not getattr(n, "is_visible", True):
                            continue
                        label = (getattr(n, "text", "") or getattr(n, "desc", "") or "").strip()
                        if label in LIGHTBOX_ALLOW_CONFIRM_LABELS:
                            adb.tap(*n.center)
                            tapped_confirm = True
                            break
                if clock_fn() >= deadline:
                    break

            if not new_remote:
                raise AdbError(
                    "ORIGINAL_IMAGE_SAVE_TIMEOUT",
                    "Timed out waiting for saved image file on device after tapping save.",
                )

            out_orig = Path(out_original)
            out_orig.parent.mkdir(parents=True, exist_ok=True)
            part = out_orig.with_name(f".{uuid.uuid4().hex[:8]}_{out_orig.name}")
            try:
                adb.run("pull", new_remote, str(part), timeout=60)
                with Image.open(part) as im:
                    src_fmt = (im.format or "").upper()
                    if out_orig.suffix.lower() == ".png" and src_fmt != "PNG":
                        im.load()
                        im.convert("RGB").save(out_orig, format="PNG", compress_level=6)
                    else:
                        im.verify()
                        os.replace(part, out_orig)
            finally:
                part.unlink(missing_ok=True)
                if remove_remote_saved:
                    adb.shell(f"rm -f {shlex.quote(new_remote)}", check=False)
            original_saved = str(out_orig)
    finally:
        for _ in range(3):
            adb.keyevent("KEYCODE_BACK")
            try:
                back_nodes = _wait_and_dump(0.8, quiet_ms=220, min_ms=180)
                if not is_image_lightbox_open(back_nodes, profile=profile):
                    break
            except (AdbError, AgentError, OSError, ValueError):
                break

    return MediaCaptureResult(
        ok=True,
        lightbox_opened=True,
        preview_path=preview_saved,
        original_path=original_saved,
        image_bounds=target.bounds,
    )


def _drag_vertical(
    adb: AdbClient,
    x: int,
    y1: int,
    y2: int,
    *,
    move_ms: int = 360,
    hold_ms: int = 40,
    steps: int = 18,
) -> None:
    agent = getattr(adb, "active_agent", None)
    if agent is not None and getattr(agent, "is_connected", None) is True:
        agent.drag(x, y1, x, y2, move_ms=move_ms, hold_ms=hold_ms, steps=steps)
    else:
        adb.swipe(x, y1, x, y2, duration_ms=move_ms)


def scroll_composer_to_top(
    adb: AdbClient,
    nodes: Optional[Sequence[UiNode]] = None,
    *,
    profile: Optional[AppProfile] = None,
    max_swipes: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, List[UiNode]]:
    """
    For tall multi-line composers (> 120 chars), gently scroll the inner EditText toward Line 1
    before pre-send screenshot capture so the opening instruction is visible instead of tail text.
    """
    cur_nodes = list(nodes) if nodes else dump_ui_nodes(adb)
    prof = profile or GENERIC_PROFILE
    _, edit = find_input_target(cur_nodes, prof, allow_draft_textview=False)
    if edit is None or edit.height < 150:
        return False, cur_nodes

    x1, y1, x2, y2 = edit.bounds
    cx = (x1 + x2) // 2
    pad = max(24, min(48, edit.height // 6))
    y_start = y1 + pad
    y_end = y2 - max(12, min(24, edit.height // 10))
    if y_end - y_start < 60:
        return False, cur_nodes

    scrolled = False
    for _ in range(max(1, int(max_swipes))):
        # Fast zero-hold swipe avoids Android EditText long-press text selection menus.
        adb.swipe(cx, y_start, cx, y_end, duration_ms=140)
        sleep_fn(0.25)
        cur_nodes = dump_ui_nodes(adb)
        scrolled = True
        _, next_edit = find_input_target(cur_nodes, prof, allow_draft_textview=False)
        if next_edit is None:
            break
    dismiss_fn = getattr(adb, "dismiss_soft_keyboard_if_shown", None)
    if scrolled and callable(dismiss_fn):
        dismiss_fn(sleep_fn=sleep_fn)
        refreshed = dump_ui_nodes(adb)
        if refreshed:
            cur_nodes = list(refreshed)
    return scrolled, cur_nodes


def _prompt_opening_anchor(prompt: str) -> str:
    for line in (prompt or "").splitlines():
        normalized = " ".join(line.split()).strip()
        if normalized:
            anchor = normalized[:12].strip()
            return anchor if len(anchor) >= 4 else ""
    return ""


def _is_prompt_opening_visible(
    nodes: Sequence[UiNode],
    anchor: str,
    expected_pkg: Optional[str] = None,
) -> bool:
    for n in nodes or ():
        if not getattr(n, "is_visible", True):
            continue
        if "EditText" in (getattr(n, "cls", "") or ""):
            continue
        if not (180 <= n.y1 <= 1550):
            continue
        node_pkg = getattr(n, "package", "") or ""
        if expected_pkg and node_pkg and node_pkg != expected_pkg:
            continue
        text = " ".join((getattr(n, "text", "") or "").split())
        if anchor in text:
            return True
    return False


def frame_long_prompt_sent_bubble(
    adb: AdbClient,
    prompt: str,
    *,
    nodes: Optional[Sequence[UiNode]] = None,
    profile: Optional[AppProfile] = None,
    expected_pkg: Optional[str] = None,
    max_swipes: int = 2,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, List[UiNode]]:
    """
    Right after submitting a long prompt (> 120 chars), pull the chat canvas gently downward
    if needed so the opening lines of the sent user bubble (+ uploaded image) stay framed in view.
    """
    cur_nodes = list(nodes) if nodes else dump_ui_nodes(adb)
    pkg = expected_pkg or (profile.package if profile is not None else None)
    anchor = _prompt_opening_anchor(prompt)
    if not anchor or _is_prompt_opening_visible(cur_nodes, anchor, pkg):
        return False, cur_nodes

    scrolled = False
    for _ in range(max(1, int(max_swipes))):
        _drag_vertical(adb, 540, 620, 1480, move_ms=420, hold_ms=40, steps=22)
        sleep_fn(0.35)
        cur_nodes = dump_ui_nodes(adb)
        scrolled = True
        if _is_prompt_opening_visible(cur_nodes, anchor, pkg):
            break
    return scrolled, cur_nodes
