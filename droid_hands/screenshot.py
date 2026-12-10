from __future__ import annotations

import io
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from PIL import Image, ImageChops, ImageStat

from .adb import (
    AdbClient,
    AdbError,
    dump_ui_nodes as _dump_nodes,
    get_active_agent as _get_active_agent,
    preflight_device_state,
)
from .agent_client import AgentError
from .xml_ui import BlockerInfo, UiNode, detect_safety_or_blocker

STANDARD_WIDTH = 1080
STANDARD_HEIGHT = 2340
CROP_TOP_DEFAULT = 86
CROP_BOTTOM_NORMAL = 2308   # 1080x2222: strips top MIUI status bar + bottom gesture bar
CROP_BOTTOM_IME_BAR = 2212  # 1080x2126: strips top status bar + bottom `ADB Keyboard {ON}` #444444 banner & shadow
PNG_COMPRESS_LEVEL = 6      # Lossless zlib level 6 (~5x faster than optimize=True, max_abs_diff == 0)
ALREADY_CLEAN_SIZES = frozenset(
    {
        (STANDARD_WIDTH, CROP_BOTTOM_NORMAL - CROP_TOP_DEFAULT),
        (STANDARD_WIDTH, CROP_BOTTOM_IME_BAR - CROP_TOP_DEFAULT),
    }
)

VALID_CROP_MODES = frozenset({"auto", "normal", "ime_bar", "custom"})

# Empirically calibrated on Xiaomi 10 (1080x2340 MIUI 13):
# `1660 -> 760` over `650ms` (~1385 px/s controlled drag) shifts the chat viewport by ~1040px
# per page without triggering OverScroller fling overshoot (which previously skipped paragraphs
# at `1780 -> 520 @ 380ms`), preserving ~580px overlap inside the unobstructed ~1620px chat viewport.
SCROLL_DOWN_SWIPE: Tuple[int, int, int, int] = (540, 1660, 540, 760)
SCROLL_DOWN_DURATION_MS: int = 650
SCROLL_TOP_SWIPE: Tuple[int, int, int, int] = (540, 520, 540, 1840)
SCROLL_TOP_DURATION_MS: int = 260


class PrivacyBlockedError(RuntimeError):
    """Raised when attempting to capture a privacy-sensitive screen without explicit override."""

    def __init__(self, blocker: BlockerInfo) -> None:
        super().__init__(blocker.message)
        self.blocker = blocker


@dataclass(frozen=True)
class CropReport:
    input_size: Tuple[int, int]
    output_size: Tuple[int, int]
    crop_box: Tuple[int, int, int, int]
    mode_used: str
    detected_ime_bar: bool
    scaled: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "input_size": list(self.input_size),
            "output_size": list(self.output_size),
            "crop_box": list(self.crop_box),
            "mode_used": self.mode_used,
            "detected_ime_bar": self.detected_ime_bar,
            "scaled": self.scaled,
        }


@dataclass(frozen=True)
class ScreenshotArtifact:
    path: str
    crop: CropReport
    page_index: int = 0
    raw_path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "path": self.path,
            "page_index": self.page_index,
            **self.crop.to_dict(),
        }
        if self.raw_path:
            d["raw_path"] = self.raw_path
        return d


def _is_adb_bar_gray(px: Tuple[int, int, int]) -> bool:
    return 64 <= px[0] <= 72 and 64 <= px[1] <= 72 and 64 <= px[2] <= 72


def detect_adb_keyboard_bar(im: Image.Image) -> bool:
    """
    Detect the `ADB Keyboard {ON}` bottom banner on a 1080x2340 MIUI screenshot.

    Verified 4-point pixel signature on Xiaomi Mi 10 (Android 13):
    1. Full-width solid `#444444` (`RGB(68,68,68)`) border rows at y=2245, 2250, 2295.
    2. Sharp horizontal edges: rows just outside banner (y=2240 and y=2300) are NOT `#444444`
       (rejects dark-mode apps or uniform `#444444` images).
    3. Left & right outer wings of text band (y=2266..2282) are solid `#444444`.
    4. Center label region (x=340..740, y=2264..2282) contains `#444444` background
       plus bright white anti-aliased glyph pixels (`RGB > 180`) for `"ADB Keyboard {ON}"`.
    """
    w, h = im.size
    if (w, h) != (STANDARD_WIDTH, STANDARD_HEIGHT):
        return False

    rgb = im if im.mode == "RGB" else im.convert("RGB")
    xs = list(range(24, w - 24, 24))

    for y in (2245, 2250, 2295):
        if sum(1 for x in xs if _is_adb_bar_gray(rgb.getpixel((x, y)))) / len(xs) < 0.95:
            return False

    for y_out in (2240, 2300):
        if sum(1 for x in xs if _is_adb_bar_gray(rgb.getpixel((x, y_out)))) / len(xs) > 0.30:
            return False

    wing_xs = list(range(24, 280, 24)) + list(range(800, w - 24, 24))
    for y in (2266, 2274, 2282):
        if sum(1 for x in wing_xs if _is_adb_bar_gray(rgb.getpixel((x, y)))) / len(wing_xs) < 0.95:
            return False

    bright = 0
    gray = 0
    total = 0
    for y in (2264, 2270, 2276, 2282):
        for x in range(340, 740, 4):
            px = rgb.getpixel((x, y))
            total += 1
            if _is_adb_bar_gray(px):
                gray += 1
            elif px[0] > 180 and px[1] > 180 and px[2] > 180:
                bright += 1

    return (gray / total >= 0.55) and (bright >= 6)


def crop_clean_image(
    im: Image.Image,
    mode: str = "auto",
    top: Optional[int] = None,
    bottom: Optional[int] = None,
) -> Tuple[Image.Image, CropReport]:
    """
    Pure-crop an Android screenshot to strip top status bar and bottom nav / ADBKeyboard bar.

    - Standard `1080x2340`:
      - `normal`: `top=86, bottom=2308` -> `1080x2222`
      - `ime_bar`: `top=86, bottom=2212` -> `1080x2126`
      - `auto`: detects `ADB Keyboard {ON}` banner and selects `2212` vs `2308`.
    - Non-standard resolutions: scales default top/bottom ratios proportionally if `top`/`bottom`
      are not explicitly provided.
    """
    if mode not in VALID_CROP_MODES:
        raise ValueError(f"Invalid crop mode {mode!r}; expected one of {sorted(VALID_CROP_MODES)}.")

    w, h = im.size
    if w <= 0 or h <= 0:
        raise ValueError(f"Invalid image dimensions: {im.size}")

    # Only scan pixels for the ADBKeyboard bar when mode/bottom actually depends on it.
    needs_ime_scan = (
        (mode == "auto" and top is None and bottom is None and (w, h) == (STANDARD_WIDTH, STANDARD_HEIGHT))
        or ((top is not None or mode == "custom") and bottom is None)
    )
    has_ime_bar = detect_adb_keyboard_bar(im) if needs_ime_scan else False
    scaled = False

    if top is not None or bottom is not None or mode == "custom":
        c_top = CROP_TOP_DEFAULT if top is None else int(top)
        c_bottom = (CROP_BOTTOM_IME_BAR if has_ime_bar else CROP_BOTTOM_NORMAL) if bottom is None else int(bottom)
        resolved_mode = "custom"
    elif (w, h) in ALREADY_CLEAN_SIZES:
        # Idempotent guard: never chop another 82px off an already pure-cropped 1080x2222 / 1080x2126 PNG
        c_top = 0
        c_bottom = h
        resolved_mode = "already_clean"
    elif (w, h) == (STANDARD_WIDTH, STANDARD_HEIGHT):
        c_top = CROP_TOP_DEFAULT
        if mode == "ime_bar" or (mode == "auto" and has_ime_bar):
            c_bottom = CROP_BOTTOM_IME_BAR
            resolved_mode = "ime_bar"
        else:
            c_bottom = CROP_BOTTOM_NORMAL
            resolved_mode = "normal"
    else:
        scaled = True
        c_top = int(round(h * (CROP_TOP_DEFAULT / STANDARD_HEIGHT)))
        target_ref = CROP_BOTTOM_IME_BAR if mode == "ime_bar" else CROP_BOTTOM_NORMAL
        c_bottom = int(round(h * (target_ref / STANDARD_HEIGHT)))
        resolved_mode = "ime_bar" if mode == "ime_bar" else "normal"

    c_bottom = min(c_bottom, h)
    if c_top < 0 or c_top >= c_bottom:
        raise ValueError(
            f"Invalid crop bounds top={c_top}, bottom={c_bottom} for image size {w}x{h}."
        )

    box = (0, c_top, w, c_bottom)
    cropped = im.crop(box)
    if cropped.mode != "RGB":
        cropped = cropped.convert("RGB")
    report = CropReport(
        input_size=(w, h),
        output_size=cropped.size,
        crop_box=box,
        mode_used=resolved_mode,
        detected_ime_bar=has_ime_bar,
        scaled=scaled,
    )
    return cropped, report


def load_png_bytes(data: bytes) -> Image.Image:
    """Decode and fully load PNG bytes so truncated/corrupt streams fail immediately."""
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        return im
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        raise AdbError("SCREENCAP_INVALID", f"Failed to decode PNG screenshot: {exc}") from exc


def crop_clean_file(
    src_path: Path,
    dst_path: Path,
    mode: str = "auto",
    top: Optional[int] = None,
    bottom: Optional[int] = None,
) -> CropReport:
    """Offline pure-crop helper for an existing raw screenshot file."""
    src = Path(src_path)
    dst = Path(dst_path)
    with Image.open(src) as im:
        im.load()
        cropped, report = crop_clean_image(im, mode=mode, top=top, bottom=bottom)
    dst.parent.mkdir(parents=True, exist_ok=True)
    cropped.save(dst, format="PNG", compress_level=PNG_COMPRESS_LEVEL)
    return report


def _mean_frame_diff(a: Image.Image, b: Image.Image) -> float:
    if a.size != b.size:
        return 255.0
    diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
    stat = ImageStat.Stat(diff)
    return sum(stat.mean) / len(stat.mean)


def _is_duplicate_scroll_frame(prev_im: Image.Image, curr_im: Image.Image, num_bands: int = 16) -> bool:
    """
    Compare only the central scrollable chat viewport (excluding static top app header
    and static bottom input/capsule chrome) across horizontal bands.

    - Preserves genuine scrolls even when only 1~2 lines of sparse text or white-background
      line-art shifted near the bottom (where full-frame global mean diff can be < 1.0).
    - Still stops early at scroll bottom even if a sticky badge/cursor blinks in top/bottom
      chrome or in a single localized band while the rest of the viewport did not move.
    """
    if prev_im.size != curr_im.size:
        return False
    w, h = curr_im.size
    vp_top = int(round(h * 0.12))
    vp_bottom = int(round(h * 0.84))
    if vp_bottom - vp_top < 64:
        return _mean_frame_diff(prev_im, curr_im) < 1.0

    a_vp = prev_im.convert("RGB").crop((0, vp_top, w, vp_bottom))
    b_vp = curr_im.convert("RGB").crop((0, vp_top, w, vp_bottom))
    diff_vp = ImageChops.difference(a_vp, b_vp)

    vp_stat = ImageStat.Stat(diff_vp)
    vp_mean = sum(vp_stat.mean) / len(vp_stat.mean)
    if vp_mean < 0.35:
        return True

    vp_h = vp_bottom - vp_top
    bands = max(4, min(num_bands, vp_h // 24))
    band_means: List[float] = []
    for idx in range(bands):
        y1 = (idx * vp_h) // bands
        y2 = ((idx + 1) * vp_h) // bands
        if y2 <= y1:
            continue
        b_stat = ImageStat.Stat(diff_vp.crop((0, y1, w, y2)))
        band_means.append(sum(b_stat.mean) / len(b_stat.mean))

    changed_bands = sum(1 for m in band_means if m >= 1.2)
    max_band = max(band_means) if band_means else 0.0
    # Real vertical scrolling shifts content out of old bands and into new bands (>= 2 bands, or strong band shift)
    if changed_bands >= 2 or max_band >= 3.2:
        return False
    return True


def _page_output_path(base_path: Path, page_idx: int, total_pages: int) -> Path:
    if total_pages <= 1 or page_idx == 0:
        return base_path
    stem = base_path.stem
    suffix = base_path.suffix or ".png"
    return base_path.with_name(f"{stem}_p{page_idx + 1}{suffix}")


def _write_capture_files(
    cropped: Image.Image,
    target_out: Path,
    raw_payload: Union[bytes, Image.Image, None],
    target_raw: Optional[Path],
) -> None:
    cropped.save(target_out, format="PNG", compress_level=PNG_COMPRESS_LEVEL)
    if target_raw is not None and raw_payload is not None:
        if isinstance(raw_payload, Image.Image):
            raw_payload.save(target_raw, format="PNG", compress_level=PNG_COMPRESS_LEVEL)
        else:
            target_raw.write_bytes(raw_payload)


def _top_content_signature(nodes: Sequence[UiNode]) -> Tuple[Tuple[str, int], ...]:
    """Extract a compact top-viewport text signature to verify scroll-to-top without screenshots."""
    sig: List[Tuple[str, int]] = []
    for n in nodes:
        if not n.is_visible or n.y1 < 240 or n.y1 > 1650:
            continue
        txt = (n.text or "").strip()
        if not txt or len(txt) < 2:
            continue
        sig.append((txt[:48], n.y1 // 12))
        if len(sig) >= 8:
            break
    return tuple(sig)


def capture_clean(
    adb: AdbClient,
    out_path: Path,
    mode: str = "auto",
    top: Optional[int] = None,
    bottom: Optional[int] = None,
    check_privacy: bool = True,
    known_nodes: Optional[Sequence[UiNode]] = None,
    foreground_pkg: Optional[str] = None,
    raw_out_path: Optional[Path] = None,
    scroll_pages: int = 1,
    scroll_wait: float = 1.0,
    wake: bool = False,
    dismiss_keyboard: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
    scroll_to_top: bool = False,
    max_top_swipes: int = 6,
    device_state: Optional[Any] = None,
) -> List[ScreenshotArtifact]:
    """
    Capture 1..N lossless screenshots directly via `exec-out screencap -p`,
    verify display is awake/unlocked (preventing silent black captures on asleep screens),
    enforce privacy guardrails, dismiss any visible non-AdbIME full soft keyboard via
    `dumpsys input_method` verification (never blind-pressing `BACK`), apply standard
    pure cropping, and stop scrolling early if consecutive pages are identical.
    """
    if scroll_pages < 1:
        raise ValueError("scroll_pages must be >= 1.")

    if max_top_swipes < 0:
        raise ValueError("max_top_swipes must be >= 0.")

    state = (
        device_state
        if (device_state is not None and not (wake and getattr(device_state, "wakefulness", None) in ("Asleep", "Dozing")))
        else preflight_device_state(adb, wake, sleep_fn)
    )
    if state.wakefulness in ("Asleep", "Dozing"):
        raise AdbError(
            "SCREEN_ASLEEP",
            "Device screen is asleep; refusing to save a black/asleep screenshot. Pass --wake or wake screen first.",
            {"wakefulness": state.wakefulness},
        )

    if state.locked:
        raise AdbError(
            "DEVICE_LOCKED",
            "Device lockscreen/keyguard is active; unlock screen before capturing clean screenshot.",
        )

    if check_privacy:
        if state.notification_shade_open:
            raise PrivacyBlockedError(
                BlockerInfo(
                    status="blocked",
                    reason="PRIVACY_SCREEN_BLOCKED",
                    message="System notification shade / control center is open; refusing to capture potentially private notifications.",
                    matched_text="NotificationShade",
                    hint="Collapse the notification shade (swipe up or keyevent BACK) before capturing.",
                )
            )
        nodes = list(known_nodes) if known_nodes is not None else None
        fg = state.foreground_package or foreground_pkg
        if foreground_pkg and fg != foreground_pkg:
            nodes = None
        if nodes is None:
            dump_err: Optional[Exception] = None
            for attempt in range(2):
                try:
                    nodes = _dump_nodes(adb)
                    dump_err = None
                    break
                except (AdbError, ValueError) as exc:
                    dump_err = exc
                    if attempt == 0:
                        sleep_fn(0.5)
            if nodes is None:
                if fg == "com.larus.nova":
                    raise AdbError(
                        "PRIVACY_CHECK_UNVERIFIABLE",
                        "Could not dump UI XML while Doubao is active; refusing blind capture because sidebar privacy cannot be verified.",
                        {"cause": str(dump_err)},
                    )
                nodes = []
        blocker = detect_safety_or_blocker(nodes, foreground_pkg=fg, check_privacy=True)
        if blocker and blocker.reason == "PRIVACY_SCREEN_BLOCKED":
            raise PrivacyBlockedError(blocker)

    if dismiss_keyboard and not getattr(adb, "in_adb_ime_session", False):
        ensure_hidden = getattr(adb, "ensure_soft_keyboard_hidden", None)
        if callable(ensure_hidden):
            ensure_hidden(sleep_fn=sleep_fn)

    out_base = Path(out_path)
    out_base.parent.mkdir(parents=True, exist_ok=True)
    raw_base = Path(raw_out_path) if raw_out_path else None
    if raw_base:
        raw_base.parent.mkdir(parents=True, exist_ok=True)

    artifacts: List[ScreenshotArtifact] = []
    prev_cropped: Optional[Image.Image] = None
    prev_frame_hash: str = ""
    pending_writes: List[Future] = []
    agent = _get_active_agent(adb)

    def capture_frame(
        check_hash: str = "",
    ) -> Tuple[Union[bytes, Image.Image, None], Optional[Image.Image], Optional[CropReport], str, bool]:
        nonlocal agent
        if agent is not None:
            try:
                im_full, frame_hash, unchanged, _ = agent.screenshot_image(
                    crop_top=0,
                    crop_bottom=0,
                    hash_top=CROP_TOP_DEFAULT,
                    hash_bottom=STANDARD_HEIGHT - CROP_BOTTOM_NORMAL,
                    fmt="deflate1",
                    prev_hash=check_hash,
                )
                if unchanged:
                    return None, None, None, frame_hash, True
                assert im_full is not None
                image, crop_report = crop_clean_image(im_full, mode=mode, top=top, bottom=bottom)
                raw_obj: Union[Image.Image, None] = im_full if raw_base is not None else None
                return raw_obj, image, crop_report, frame_hash, False
            except AgentError:
                agent = None
        data = adb.screencap_png()
        image, crop_report = crop_clean_image(load_png_bytes(data), mode=mode, top=top, bottom=bottom)
        return data, image, crop_report, "", False

    pool: Optional[ThreadPoolExecutor] = (
        ThreadPoolExecutor(max_workers=min(4, scroll_pages)) if scroll_pages > 1 else None
    )
    try:
        if scroll_to_top and max_top_swipes > 0 and agent is not None:
            # Zero-screenshot scroll-to-top using in-memory UiAutomation tree (~30ms/check).
            try:
                sig_prev = _top_content_signature(known_nodes if known_nodes else agent.dump_nodes())
                if sig_prev:
                    for _ in range(max_top_swipes):
                        agent.drag(*SCROLL_TOP_SWIPE, move_ms=160, hold_ms=45, steps=14)
                        sleep_fn(min(0.18, scroll_wait))
                        sig_cur = _top_content_signature(agent.dump_nodes())
                        if sig_cur and sig_cur == sig_prev:
                            break
                        sig_prev = sig_cur
                    scroll_to_top = False
            except AgentError:
                agent = None

        for page_idx in range(scroll_pages):
            if page_idx > 0:
                if agent is not None:
                    try:
                        agent.drag(*SCROLL_DOWN_SWIPE, move_ms=180, hold_ms=55, steps=18)
                        sleep_fn(min(scroll_wait, 0.22))
                    except AgentError:
                        agent = None
                        adb.swipe(*SCROLL_DOWN_SWIPE, duration_ms=SCROLL_DOWN_DURATION_MS)
                        sleep_fn(scroll_wait)
                else:
                    adb.swipe(*SCROLL_DOWN_SWIPE, duration_ms=SCROLL_DOWN_DURATION_MS)
                    sleep_fn(scroll_wait)

            raw_payload, cropped, report, frame_hash, unchanged = capture_frame(
                check_hash=prev_frame_hash if page_idx > 0 else ""
            )
            if unchanged and page_idx > 0:
                # On-device CRC32 matched previous content viewport; hit bottom with 0 bytes transferred.
                break
            assert cropped is not None and report is not None

            if page_idx == 0 and scroll_to_top:
                for _ in range(max_top_swipes):
                    previous = cropped
                    adb.swipe(*SCROLL_TOP_SWIPE, duration_ms=SCROLL_TOP_DURATION_MS)
                    sleep_fn(min(0.55, scroll_wait))
                    raw_payload, cropped, report, frame_hash, _ = capture_frame()
                    assert cropped is not None and report is not None
                    if _is_duplicate_scroll_frame(previous, cropped):
                        break

            if prev_cropped is not None and _is_duplicate_scroll_frame(prev_cropped, cropped):
                # Scroll hit the bottom of the conversation; avoid saving duplicate frames
                break

            target_out = _page_output_path(out_base, page_idx, scroll_pages)
            target_raw: Optional[Path] = None
            saved_raw: Optional[str] = None
            if raw_base is not None:
                target_raw = _page_output_path(raw_base, page_idx, scroll_pages)
                saved_raw = str(target_raw)

            if pool is not None:
                pending_writes.append(pool.submit(_write_capture_files, cropped.copy(), target_out, raw_payload, target_raw))
            else:
                _write_capture_files(cropped, target_out, raw_payload, target_raw)

            artifacts.append(
                ScreenshotArtifact(
                    path=str(target_out),
                    crop=report,
                    page_index=page_idx,
                    raw_path=saved_raw,
                )
            )
            prev_cropped = cropped
            prev_frame_hash = frame_hash
    finally:
        if pool is not None:
            pool.shutdown(wait=True)

    for fut in pending_writes:
        fut.result()

    return artifacts
