from __future__ import annotations

import importlib
from typing import Any, Dict, List, Tuple

_MODULE_EXPORTS: Dict[str, Tuple[str, ...]] = {
    ".adb_discovery": (
        "AdbError",
        "DeviceTransport",
        "discover_dnssd_services",
        "find_adb_binary",
        "parse_adb_devices",
        "parse_dnssd_addresses",
        "parse_dnssd_browse",
        "parse_dnssd_lookup",
        "parse_mdns_services",
        "resolve_serial",
    ),
    ".adb": (
        "ADB_IME",
        "KNOWN_LAUNCH_ACTIVITIES",
        "SOGOU_IME",
        "AdbClient",
        "DeviceStateSnapshot",
        "ImeVisibilityState",
        "parse_ime_visibility",
        "parse_keyguard_locked",
        "parse_wakefulness",
        "parse_window_focus",
        "query_device_state",
    ),
    ".agent_client": (
        "AgentError",
        "DroidAgentClient",
    ),
    ".apps": (
        "COMMON_TOOL_BUSY_PILLS",
        "DEEPSEEK_PROFILE",
        "DOUBAO_PROFILE",
        "GENERIC_PROFILE",
        "KIMI_PROFILE",
        "PROFILES_BY_NAME",
        "PROFILES_BY_PACKAGE",
        "QWEN_PROFILE",
        "AppProfile",
        "resolve_profile",
    ),
    ".chat": (
        "ActionResult",
        "ChatResult",
        "SendResult",
        "auto_chat",
        "dismiss_promo_overlay",
        "handle_location_permission_dialog",
        "perform_agent_action",
        "send_prompt",
        "summarize_chat_readiness",
    ),
    ".completion": (
        "ADAPTIVE_INITIAL_SLEEP",
        "ADAPTIVE_MARKER_CONFIRM_SLEEP",
        "ADAPTIVE_POLL_SCHEDULE",
        "CompletionConfig",
        "CompletionResult",
        "count_done_markers",
        "extract_conversation_texts",
        "has_active_busy_control",
        "wait_for_completion",
    ),
    ".media_completion": (
        "MEDIA_BUSY_SUBSTRINGS",
        "MEDIA_FAILURE_SUBSTRINGS",
        "MEDIA_READY_LABELS",
        "detect_media_failure",
        "find_media_image_nodes",
        "wait_for_media_completion",
    ),
    ".media": (
        "ATTACHMENT_PREVIEW_LABELS",
        "LIGHTBOX_ACTION_LABELS",
        "LONG_PROMPT_CHAR_THRESHOLD",
        "WATERMARK_NOTICE_CONFIRM_LABELS",
        "WATERMARK_SWITCH_KEYWORDS",
        "AttachmentInfo",
        "MediaCaptureResult",
        "attach_image_session",
        "capture_image_result",
        "enable_save_sheet_watermark_switches",
        "frame_long_prompt_sent_bubble",
        "is_image_lightbox_open",
        "scroll_composer_to_top",
    ),
    ".screenrecord": (
        "DEFAULT_RECORD_BIT_RATE",
        "RECORD_SHOWCASE_SWIPE",
        "REPLY_BOTTOM_TOOLBAR_LABELS",
        "VALID_RECORD_BACKENDS",
        "AutoRecorder",
        "ScreenRecordError",
        "ScreenRecorder",
        "ScrcpyRecorder",
        "create_recorder",
        "find_scrcpy_binary",
        "has_reply_bottom_toolbar",
        "record_screen",
        "scroll_recording_to_bottom",
        "verify_mp4",
    ),
    ".screenshot": (
        "CROP_BOTTOM_IME_BAR",
        "CROP_BOTTOM_NORMAL",
        "CROP_TOP_DEFAULT",
        "PNG_COMPRESS_LEVEL",
        "SCROLL_DOWN_DURATION_MS",
        "SCROLL_DOWN_SWIPE",
        "SCROLL_TOP_DURATION_MS",
        "SCROLL_TOP_SWIPE",
        "STANDARD_HEIGHT",
        "STANDARD_WIDTH",
        "CropReport",
        "PrivacyBlockedError",
        "ScreenshotArtifact",
        "capture_clean",
        "crop_clean_file",
        "crop_clean_image",
        "detect_adb_keyboard_bar",
    ),
    ".scroll_capture": (
        "FLOATING_DOWN_ARROW_LABELS",
        "HEADER_NUDGE_SWIPE",
        "PAGE_SCROLL_SWIPE",
        "REPLY_END_TOOLBAR_LABELS",
        "TABLE_PAN_LEFT_SWIPE",
        "TABLE_PAN_RIGHT_SWIPE",
        "capture_reply_clean_pages",
        "capture_wide_table_right",
        "dismiss_floating_down_arrow",
        "find_floating_down_arrow",
        "find_wide_table_containers",
        "has_reply_end_toolbar",
        "is_prompt_clipped_by_header",
        "nudge_prompt_below_header",
    ),
    ".xml_ui": (
        "LOCATION_ALLOW_WHILE_USING_LABELS",
        "LOCATION_PERMISSION_KEYWORDS",
        "NON_CHAT_SYSTEM_PACKAGES",
        "NON_LOCATION_SENSITIVE_PERMISSIONS",
        "PROMO_OVERLAY_CTA_LABELS",
        "PROMO_OVERLAY_DISMISS_LABELS",
        "PROMO_OVERLAY_KEYWORDS",
        "QUOTA_MEMBERSHIP_TRIGGERS",
        "BlockerInfo",
        "UiNode",
        "build_ui_digest",
        "detect_safety_or_blocker",
        "find_input_target",
        "find_location_permission_allow_button",
        "find_promo_overlay_dismiss_button",
        "find_send_button",
        "inspect_input_emptiness",
        "parse_ui_nodes",
    ),
}

_LAZY_EXPORTS: Dict[str, Tuple[str, str]] = {
    name: (mod_name, name)
    for mod_name, names in _MODULE_EXPORTS.items()
    for name in names
}
_LAZY_EXPORTS["screenrecord_session"] = (".screenrecord", "screenrecord")

__all__ = sorted(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    value = getattr(importlib.import_module(mod_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> List[str]:
    return sorted(set(globals()) | set(__all__))
