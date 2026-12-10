from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .adb import AdbClient, AdbError, dump_ui_nodes, find_adb_binary, preflight_device_state, resolve_serial
from .apps import PROFILES_BY_NAME, resolve_profile
from .chat import auto_chat, inspection_fields, perform_agent_action, send_prompt
from .completion import CompletionConfig, wait_for_completion
from .media_completion import wait_for_media_completion
from .media import capture_image_result
from .screenrecord import DEFAULT_RECORD_BIT_RATE, VALID_RECORD_BACKENDS, record_screen
from .screenshot import VALID_CROP_MODES, PrivacyBlockedError, capture_clean, crop_clean_file
from .xml_ui import detect_safety_or_blocker


def _emit_json(payload: Dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()
    return exit_code


def _exit_code_for_status(ok: bool, status: str) -> int:
    if ok:
        return 0
    if status == "blocked":
        return 3
    if status in ("needs_agent", "timeout"):
        return 2
    return 1


def _read_prompt(args: argparse.Namespace) -> str:
    if getattr(args, "prompt_file", None):
        try:
            text = Path(args.prompt_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Could not read --prompt-file {args.prompt_file!r}: {exc}") from exc
    else:
        text = getattr(args, "prompt", "") or ""
    if not text or not text.strip():
        raise ValueError("Prompt must not be empty (pass --prompt or --prompt-file).")
    return text


def _add_common_device_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--serial", default=None, help="Explicit ADB device serial (-s <SERIAL>). Auto-deduplicates Wireless ADB transports if omitted.")
    p.add_argument("--adb-bin", default=None, help="Path to adb executable.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="droid-hands",
        description="Token-saving Android chat + completion detection + pure screenshot + clean screen recording toolkit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. devices
    p_dev = sub.add_parser("devices", help="Resolve active device serial and list deduplicated transports.")
    _add_common_device_args(p_dev)

    # 2. inspect
    p_ins = sub.add_parser(
        "inspect",
        help="Dump compact ~25-node UI JSON digest (~90%% fewer tokens than raw XML).",
        description="Dump compact ~25-node UI JSON digest (~90%% fewer tokens than raw XML).",
    )
    _add_common_device_args(p_ins)
    p_ins.add_argument("--max-items", type=int, default=28, help="Max nodes in ui_digest (default: 28).")
    p_ins.add_argument("--wake", action="store_true", help="Wake asleep screen and swipe up before inspecting.")

    p_act = sub.add_parser("act", help="Perform agent-selected navigation and inspect the resulting screen.")
    _add_common_device_args(p_act)
    p_act.add_argument("--launch", help="App profile or Android package to open.")
    primary = p_act.add_mutually_exclusive_group()
    primary.add_argument("--tap-desc", help="Tap the exact XML content description.")
    primary.add_argument("--tap-text", help="Tap the exact XML text (substring with --contains).")
    primary.add_argument("--tap-label", help="Tap matching XML text OR content-desc (substring with --contains).")
    primary.add_argument("--tap", type=int, nargs=2, metavar=("X", "Y"))
    primary.add_argument("--swipe", type=int, nargs=4, metavar=("X1", "Y1", "X2", "Y2"))
    primary.add_argument("--back", action="store_true")
    p_act.add_argument("--contains", action="store_true")
    p_act.add_argument("--duration-ms", type=int, default=320, help="Swipe duration.")
    p_act.add_argument("--dismiss-keyboard", action="store_true")
    p_act.add_argument("--y-min", type=int, default=0)
    p_act.add_argument("--y-max", type=int, default=2340)
    p_act.add_argument("--index", type=int, default=0, help="Zero-based index among matching nodes.")
    p_act.add_argument("--settle", type=float, default=0.8, help="Seconds to wait after a primary interaction.")
    p_act.add_argument("--launch-wait", type=float, default=2.2)
    p_act.add_argument("--no-inspect", action="store_true", help="Skip post-action inspection.")
    p_act.add_argument("--max-items", type=int, default=28)
    p_act.add_argument("--wake", action="store_true")

    # 3. shot
    p_shot = sub.add_parser("shot", help="Capture lossless clean screenshot (or pure-crop an existing PNG).")
    _add_common_device_args(p_shot)
    p_shot.add_argument("--out", required=True, help="Output clean PNG path.")
    p_shot.add_argument("--crop-file", default=None, help="Offline mode: crop an existing local PNG instead of calling ADB.")
    p_shot.add_argument("--mode", default="auto", choices=sorted(VALID_CROP_MODES), help="Crop mode: auto (detects ADBKeyboard bar), normal (86..2308), ime_bar (86..2212), custom.")
    p_shot.add_argument("--top", type=int, default=None, help="Custom crop top Y.")
    p_shot.add_argument("--bottom", type=int, default=None, help="Custom crop bottom Y.")
    p_shot.add_argument("--raw-out", default=None, help="Optional path to also save uncropped raw 1080x2340 PNG.")
    p_shot.add_argument("--scroll-to-top", action="store_true", help="Scroll toward the top before saving page one.")
    p_shot.add_argument("--max-top-swipes", type=int, default=6, help="Max upward swipes when --scroll-to-top is set (default: 6).")
    p_shot.add_argument("--scroll-pages", type=int, default=1, help="Number of sequential downward pages to capture (stops early at bottom).")
    p_shot.add_argument("--wake", action="store_true", help="Wake asleep screen and swipe up before capturing.")
    p_shot.add_argument("--allow-private", action="store_true", help="Disable privacy screen blocker (gallery/Doubao sidebar).")

    # 4. send
    p_send = sub.add_parser("send", help="Type UTF-8 prompt via ADBKeyboard (+ optional Send tap) and restore SogouIME.")
    _add_common_device_args(p_send)
    g_send = p_send.add_mutually_exclusive_group(required=True)
    g_send.add_argument("--prompt", help="UTF-8 prompt text.")
    g_send.add_argument("--prompt-file", help="Path to UTF-8 text file containing prompt.")
    p_send.add_argument("--app", default="auto", choices=["auto", *PROFILES_BY_NAME.keys()], help="Target app profile.")
    p_send.add_argument("--no-click-send", action="store_true", help="Only fill input box and restore SogouIME without tapping Send.")
    p_send.add_argument("--allow-append", action="store_true", help="Allow appending into a non-empty EditText.")
    p_send.add_argument("--wake", action="store_true", help="Wake asleep screen and swipe up before typing.")

    # 5. wait
    p_wait = sub.add_parser("wait", help="Run token-zero streaming completion polling on an in-progress generation.")
    _add_common_device_args(p_wait)
    p_wait.add_argument("--app", default="auto", choices=["auto", *PROFILES_BY_NAME.keys()], help="Target app profile.")
    p_wait.add_argument("--prompt", default=None, help="Optional prompt string to exclude from novel reply detection.")
    p_wait.add_argument("--initial-sleep", type=float, default=None, help="Initial quiet sleep seconds before first XML poll.")
    p_wait.add_argument("--poll-interval", type=float, default=None, help="Seconds between XML dumps.")
    p_wait.add_argument("--timeout", type=float, default=None, help="Max total wait seconds.")
    p_wait.add_argument("--media", action="store_true", help="Wait for AI image/media generation instead of streaming text.")
    p_wait.add_argument("--wake", action="store_true", help="Wake asleep screen and swipe up before polling.")

    # 6. chat
    p_chat = sub.add_parser("chat", help="Full pipeline: XML-verified input & Send -> SogouIME restore -> completion wait -> pure screenshot (+ optional MP4 screen recording).")
    _add_common_device_args(p_chat)
    g_chat = p_chat.add_mutually_exclusive_group(required=True)
    g_chat.add_argument("--prompt", help="UTF-8 prompt text.")
    g_chat.add_argument("--prompt-file", help="Path to UTF-8 text file containing prompt.")
    p_chat.add_argument("--out", required=True, help="Output clean PNG path.")
    p_chat.add_argument("--app", default="auto", choices=["auto", *PROFILES_BY_NAME.keys()], help="Target app profile.")
    p_chat.add_argument("--allow-append", action="store_true", help="Allow appending into a non-empty EditText.")
    p_chat.add_argument("--wake", action="store_true", help="Wake asleep screen and swipe up before chatting.")
    p_chat.add_argument("--initial-sleep", type=float, default=None, help="Initial quiet sleep seconds before polling.")
    p_chat.add_argument("--poll-interval", type=float, default=None, help="Seconds between XML polls.")
    p_chat.add_argument("--timeout", type=float, default=None, help="Max total wait seconds.")
    p_chat.add_argument("--crop-mode", default="auto", choices=sorted(VALID_CROP_MODES), help="Screenshot crop mode (default: auto).")
    p_chat.add_argument("--scroll-to-top", action="store_true", help="Scroll toward the top before saving page one.")
    p_chat.add_argument("--max-top-swipes", type=int, default=6, help="Max upward swipes when --scroll-to-top is set (default: 6).")
    p_chat.add_argument("--scroll-pages", type=int, default=1, help="Number of downward pages to capture after completion.")
    p_chat.add_argument("--raw-out", default=None, help="Optional raw 1080x2340 PNG output path.")
    p_chat.add_argument("--diag-out", default=None, help="Optional diagnostic clean screenshot path on failure/timeout.")
    p_chat.add_argument("--record-out", default=None, help="Optional clean MP4 screen recording path (starts after IME restore, before tapping Send).")
    p_chat.add_argument("--record-seconds", type=int, default=120, help="Max recording duration in seconds (default: 120).")
    p_chat.add_argument("--record-bit-rate", type=int, default=DEFAULT_RECORD_BIT_RATE, help="Video bit rate in bps (default: 5000000).")
    p_chat.add_argument("--record-tail-seconds", type=float, default=1.5, help="Trailing hold seconds before stopping recording (default: 1.5).")
    p_chat.add_argument("--no-record-scroll", action="store_true", help="Disable automatic smooth showcase scroll to the bottom of long answers while recording.")
    p_chat.add_argument("--record-backend", default="auto", choices=sorted(VALID_RECORD_BACKENDS), help="Recording backend: auto (scrcpy with screenrecord fallback), scrcpy, or screenrecord.")
    p_chat.add_argument("--scrcpy-bin", default="", help="Optional explicit path to host scrcpy binary.")
    p_chat.add_argument("--no-verify-video", action="store_true", help="Skip ffprobe duration/stream verification (still checks MP4 ftyp header).")

    # 7. record
    p_rec = sub.add_parser("record", help="Capture a standalone clean MP4 screen recording (fixed duration or smooth scroll-to-bottom).")
    _add_common_device_args(p_rec)
    p_rec.add_argument("--out", required=True, help="Output MP4 path.")
    p_rec.add_argument("--seconds", type=int, default=15, help="Recording duration in seconds (or max duration when --scroll-to-bottom is set; default: 15).")
    p_rec.add_argument("--bit-rate", type=int, default=DEFAULT_RECORD_BIT_RATE, help="Video bit rate in bps (default: 5000000).")
    p_rec.add_argument("--backend", default="auto", choices=sorted(VALID_RECORD_BACKENDS), help="Recording backend: auto (scrcpy with screenrecord fallback), scrcpy, or screenrecord.")
    p_rec.add_argument("--scrcpy-bin", default="", help="Optional explicit path to host scrcpy binary.")
    p_rec.add_argument("--no-verify-video", action="store_true", help="Skip ffprobe verification (still checks MP4 ftyp header).")
    p_rec.add_argument("--scroll-to-bottom", action="store_true", help="Smoothly scroll a long answer to its bottom toolbar during recording, then stop.")
    p_rec.add_argument("--tail-seconds", type=float, default=0.8, help="Trailing hold seconds after scrolling finishes (default: 0.8).")
    p_rec.add_argument("--app", default="auto", choices=["auto", *PROFILES_BY_NAME.keys()], help="Target app profile for --scroll-to-bottom bottom-toolbar detection.")
    p_rec.add_argument("--wake", action="store_true", help="Wake asleep screen and swipe up before recording.")

    # 8. media-capture
    p_media = sub.add_parser("media-capture", help="Open generated image lightbox to capture clean preview PNG and/or pull saved original.")
    _add_common_device_args(p_media)
    p_media.add_argument("--preview-out", default=None, help="Output path for clean full-screen preview PNG.")
    p_media.add_argument("--original-out", default=None, help="Output path to tap Save and pull watermark-free original image.")
    p_media.add_argument("--app", default="auto", choices=["auto", *PROFILES_BY_NAME.keys()], help="Target app profile.")
    p_media.add_argument("--keep-remote", action="store_true", help="Keep the saved image copy on Android /sdcard after pulling.")
    p_media.add_argument("--keep-watermark", action="store_true", help="Do not toggle watermark-removal switches in the app save sheet.")
    p_media.add_argument("--wake", action="store_true", help="Wake asleep screen before capturing.")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "shot" and args.crop_file:
            report = crop_clean_file(
                src_path=Path(args.crop_file),
                dst_path=Path(args.out),
                mode=args.mode,
                top=args.top,
                bottom=args.bottom,
            )
            return _emit_json(
                {
                    "ok": True,
                    "status": "cropped_offline",
                    "path": str(Path(args.out)),
                    **report.to_dict(),
                },
                exit_code=0,
            )

        prevalidated_prompt: Optional[str] = None
        if args.command in ("send", "chat"):
            prevalidated_prompt = _read_prompt(args)

        adb_bin = find_adb_binary(args.adb_bin)

        if args.command == "devices":
            selected, transports = resolve_serial(serial=args.serial, adb_bin=adb_bin)
            return _emit_json(
                {
                    "ok": True,
                    "selected_serial": selected,
                    "adb_bin": adb_bin,
                    "transports": [
                        {
                            "serial": t.serial,
                            "state": t.state,
                            "model": t.model,
                            "hw_serial": t.hw_serial,
                            "transport_id": t.transport_id,
                        }
                        for t in transports
                    ],
                },
                exit_code=0,
            )

        adb = AdbClient.connect(serial=args.serial, adb_bin=adb_bin)
        try:
            if args.command == "inspect":
                state = preflight_device_state(adb, args.wake, include_ime=True)
                nodes = None
                dump_error = None
                if state.wakefulness == "Awake" and not state.locked:
                    try:
                        nodes = dump_ui_nodes(adb)
                    except (AdbError, ValueError) as exc:
                        dump_error = str(exc)
                blocker = detect_safety_or_blocker(nodes or [], foreground_pkg=state.foreground_package, check_privacy=True)
                payload = {
                    "ok": True,
                    "serial": adb.serial,
                    "ui_digest": [],
                    **inspection_fields(state, nodes, args.max_items, blocker=blocker),
                }
                if blocker:
                    payload["blocker"] = blocker.to_dict()
                if dump_error:
                    payload["dump_warning"] = dump_error
                return _emit_json(payload, exit_code=0)

            if args.command == "act":
                res = perform_agent_action(
                    adb, launch=args.launch, tap_desc=args.tap_desc, tap_text=args.tap_text,
                    tap_label=args.tap_label, text_contains=args.contains, tap_xy=args.tap,
                    swipe_coords=args.swipe, swipe_duration_ms=args.duration_ms, key_back=args.back,
                    dismiss_keyboard=args.dismiss_keyboard, y_min=args.y_min, y_max=args.y_max,
                    match_index=args.index, settle_sec=args.settle, launch_wait_sec=args.launch_wait,
                    inspect_after=not args.no_inspect, max_items=args.max_items, wake=args.wake,
                )
                return _emit_json(res.to_dict(), exit_code=_exit_code_for_status(res.ok, res.status))

            if args.command == "shot":
                try:
                    shots = capture_clean(
                        adb=adb,
                        out_path=Path(args.out),
                        mode=args.mode,
                        top=args.top,
                        bottom=args.bottom,
                        check_privacy=not args.allow_private,
                        raw_out_path=Path(args.raw_out) if args.raw_out else None,
                        scroll_pages=args.scroll_pages,
                        scroll_to_top=args.scroll_to_top,
                        max_top_swipes=args.max_top_swipes,
                        wake=args.wake,
                    )
                except PrivacyBlockedError as exc:
                    return _emit_json(
                        {
                            "ok": False,
                            "status": "blocked",
                            "reason": exc.blocker.reason,
                            "serial": adb.serial,
                            "blocker": exc.blocker.to_dict(),
                        },
                        exit_code=3,
                    )
                return _emit_json(
                    {
                        "ok": True,
                        "status": "captured",
                        "serial": adb.serial,
                        "screenshots": [s.to_dict() for s in shots],
                    },
                    exit_code=0,
                )

            if args.command == "send":
                assert prevalidated_prompt is not None
                send_res = send_prompt(
                    adb=adb,
                    prompt=prevalidated_prompt,
                    app=args.app,
                    allow_append=args.allow_append,
                    click_send=not args.no_click_send,
                    wake=args.wake,
                )
                return _emit_json(send_res.to_dict(), exit_code=_exit_code_for_status(send_res.ok, send_res.status))

            if args.command == "wait":
                if args.initial_sleep is not None and args.initial_sleep < 0:
                    raise ValueError("initial_sleep must be >= 0.")
                if args.poll_interval is not None and args.poll_interval <= 0:
                    raise ValueError("poll_interval must be > 0.")
                if args.timeout is not None and args.timeout <= 0:
                    raise ValueError("timeout must be > 0.")

                state = preflight_device_state(adb, args.wake)
                fg_pkg = state.foreground_package
                profile = resolve_profile(args.app, foreground_package=fg_pkg)
                if args.media:
                    wait_res = wait_for_media_completion(
                        adb=adb,
                        profile=profile,
                        prompt=args.prompt,
                        timeout=args.timeout if args.timeout is not None else 120.0,
                        initial_sleep=args.initial_sleep if args.initial_sleep is not None else 4.0,
                        poll_interval=args.poll_interval if args.poll_interval is not None else 2.5,
                        foreground_pkg=fg_pkg,
                        wake=args.wake,
                        initial_state=state,
                    )
                else:
                    cfg = CompletionConfig.for_profile(
                        profile,
                        initial_sleep=args.initial_sleep,
                        poll_interval=args.poll_interval,
                        timeout=args.timeout,
                    )
                    wait_res = wait_for_completion(
                        adb=adb,
                        profile=profile,
                        prompt=args.prompt,
                        config=cfg,
                        foreground_pkg=fg_pkg,
                        wake=args.wake,
                        initial_state=state,
                    )
                final_fg = wait_res.observed_package or fg_pkg
                result_app = profile.name
                if wait_res.polls == 0:
                    if wait_res.reason in ("SCREEN_ASLEEP", "DEVICE_LOCKED"):
                        final_fg = None
                    elif wait_res.reason == "NOTIFICATION_SHADE_OPEN":
                        final_fg = "com.android.systemui"
                    if wait_res.reason in ("SCREEN_ASLEEP", "DEVICE_LOCKED", "NOTIFICATION_SHADE_OPEN"):
                        result_app = args.app
                payload = {
                    "serial": adb.serial,
                    "app": result_app,
                    "package": final_fg,
                    **wait_res.to_dict(),
                }
                return _emit_json(payload, exit_code=_exit_code_for_status(wait_res.ok, wait_res.status))

            if args.command == "chat":
                assert prevalidated_prompt is not None
                chat_res = auto_chat(
                    adb=adb,
                    prompt=prevalidated_prompt,
                    out_path=Path(args.out),
                    app=args.app,
                    allow_append=args.allow_append,
                    wake=args.wake,
                    initial_sleep=args.initial_sleep,
                    poll_interval=args.poll_interval,
                    timeout=args.timeout,
                    crop_mode=args.crop_mode,
                    scroll_pages=args.scroll_pages,
                    scroll_to_top=args.scroll_to_top,
                    max_top_swipes=args.max_top_swipes,
                    raw_out_path=Path(args.raw_out) if args.raw_out else None,
                    diag_out_path=Path(args.diag_out) if args.diag_out else None,
                    record_out_path=Path(args.record_out) if args.record_out else None,
                    record_seconds=args.record_seconds,
                    record_bit_rate=args.record_bit_rate,
                    record_tail_seconds=args.record_tail_seconds,
                    record_scroll_to_bottom=not args.no_record_scroll,
                    record_backend=args.record_backend,
                    scrcpy_bin=args.scrcpy_bin,
                    verify_video=not args.no_verify_video,
                )
                return _emit_json(chat_res.to_dict(), exit_code=_exit_code_for_status(chat_res.ok, chat_res.status))

            if args.command == "record":
                payload = record_screen(
                    adb=adb,
                    out_path=Path(args.out),
                    seconds=args.seconds,
                    bit_rate=args.bit_rate,
                    backend=args.backend,
                    scrcpy_bin=args.scrcpy_bin,
                    verify_video=not args.no_verify_video,
                    scroll_to_bottom=args.scroll_to_bottom,
                    app=args.app,
                    wake=args.wake,
                    tail_seconds=args.tail_seconds,
                )
                return _emit_json(payload, exit_code=0)

            if args.command == "media-capture":
                if not args.preview_out and not args.original_out:
                    raise ValueError("Provide at least one of --preview-out or --original-out.")
                state = preflight_device_state(adb, args.wake)
                if state.wakefulness in ("Asleep", "Dozing"):
                    raise AdbError("SCREEN_ASLEEP", "Device screen is asleep; pass --wake or wake screen first.")
                if state.locked:
                    raise AdbError("DEVICE_LOCKED", "Device lockscreen is active; unlock before capturing.")
                profile = resolve_profile(args.app, foreground_package=state.foreground_package)
                media_res = capture_image_result(
                    adb=adb,
                    out_preview=Path(args.preview_out) if args.preview_out else None,
                    out_original=Path(args.original_out) if args.original_out else None,
                    profile=profile,
                    expected_pkg=profile.package or state.foreground_package,
                    remove_remote_saved=not args.keep_remote,
                    enable_watermark_removal=not args.keep_watermark,
                )
                return _emit_json({"serial": adb.serial, "app": profile.name, **media_res.to_dict()}, exit_code=0)

            return _emit_json({"ok": False, "status": "error", "reason": "UNKNOWN_COMMAND"}, exit_code=1)
        finally:
            close_fn = getattr(adb, "close", None)
            if callable(close_fn):
                close_fn()

    except AdbError as exc:
        if exc.code == "PAYMENT_BLOCKED":
            status = "blocked"
        elif exc.code in (
            "NO_DEVICE",
            "AMBIGUOUS_DEVICE",
            "DEVICE_OFFLINE",
            "PRIVACY_CHECK_UNVERIFIABLE",
            "SCREEN_ASLEEP",
            "DEVICE_LOCKED",
            "IME_KEYBOARD_OCCLUDING",
            "QUOTA_OR_MEMBERSHIP_REQUIRED",
            "ATTACHMENT_NOT_CONFIRMED",
            "MEDIA_IMAGE_NOT_FOUND",
            "LIGHTBOX_NOT_OPENED",
            "SAVE_BUTTON_NOT_FOUND",
            "ORIGINAL_IMAGE_SAVE_TIMEOUT",
        ):
            status = "needs_agent"
        else:
            status = "error"
        return _emit_json(
            {
                "ok": False,
                "status": status,
                "reason": exc.code,
                "message": exc.message,
                "details": exc.details,
            },
            exit_code=_exit_code_for_status(False, status),
        )
    except ValueError as exc:
        return _emit_json(
            {
                "ok": False,
                "status": "error",
                "reason": "INVALID_ARGUMENT",
                "message": str(exc),
            },
            exit_code=1,
        )


if __name__ == "__main__":
    sys.exit(main())
