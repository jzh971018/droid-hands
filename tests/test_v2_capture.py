import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from droid_hands import (
    AdbError, ChatResult, CompletionResult, PrivacyBlockedError, SCROLL_DOWN_DURATION_MS,
    SCROLL_DOWN_SWIPE, SCROLL_TOP_DURATION_MS, SCROLL_TOP_SWIPE, SendResult, auto_chat, capture_clean,
)
from tests.test_screenshot import FakeShotAdb, to_png_bytes
from tests.test_v2_navigation import cli


def frame(gray, status_pixel=0):
    im = Image.new("RGB", (108, 234), (gray, gray, gray))
    im.putpixel((0, 0), (status_pixel, 1, 2))
    return im


class FramePhone(FakeShotAdb):
    serial = "offline"

    def __init__(self, frames, **kwargs):
        super().__init__(frames, **kwargs)
        self.events = []

    def dump_ui_xml(self):
        self.events.append("privacy")
        return super().dump_ui_xml()

    def ensure_soft_keyboard_hidden(self, sleep_fn):
        self.events.append("hide_keyboard")

    def swipe(self, *coords, duration_ms):
        self.events.append((coords, duration_ms))

    def screencap_png(self):
        self.events.append("capture")
        return super().screencap_png()


UP = (SCROLL_TOP_SWIPE, SCROLL_TOP_DURATION_MS)
DOWN = (SCROLL_DOWN_SWIPE, SCROLL_DOWN_DURATION_MS)


class TestTopCapture(unittest.TestCase):
    def test_stabilize_then_reuse_exact_raw_and_cropped_frame_for_page_one(self):
        frames = [frame(100), frame(20, 1), frame(20, 2), frame(100), frame(200)]
        phone = FramePhone(frames)
        sleeps = []
        with tempfile.TemporaryDirectory() as tmp:
            shots = capture_clean(phone, Path(tmp, "clean.png"), raw_out_path=Path(tmp, "raw.png"),
                                  scroll_to_top=True, scroll_pages=3, scroll_wait=0.75, sleep_fn=sleeps.append)
            self.assertEqual(phone.events, ["privacy", "hide_keyboard", "capture", UP, "capture", UP, "capture",
                                            DOWN, "capture", DOWN, "capture"])
            self.assertEqual(sleeps, [0.55, 0.55, 0.75, 0.75])
            self.assertEqual([shot.page_index for shot in shots], [0, 1, 2])
            for shot, expected in zip(shots, frames[2:]):
                self.assertEqual(Path(shot.raw_path).read_bytes(), to_png_bytes(expected))
                with Image.open(shot.path) as saved:
                    self.assertEqual(saved.tobytes(), expected.crop(shot.crop.crop_box).tobytes())

    def test_cap_zero_one_and_default_off(self):
        for enabled, cap, expected in ((True, 0, 0), (True, 1, 1), (False, 6, 0)):
            with self.subTest(enabled=enabled, cap=cap), tempfile.TemporaryDirectory() as tmp:
                phone = FramePhone([frame(100), frame(10)])
                delays = []
                shots = capture_clean(phone, Path(tmp, "shot.png"), scroll_to_top=enabled, max_top_swipes=cap,
                                      scroll_wait=0.1, sleep_fn=delays.append)
                self.assertEqual(phone.frame_idx, expected + 1)
                self.assertEqual(phone.events.count(UP), expected)
                self.assertEqual(delays, [0.1] * expected)
                with Image.open(shots[0].path) as page:
                    self.assertEqual(page.getpixel((1, 1))[0], 10 if expected else 100)

    def test_no_scroll_or_capture_before_preflight_and_privacy_guards(self):
        for opts, error in (({"locked": True}, AdbError), ({"wakefulness": "Asleep"}, AdbError),
                            ({"fg_pkg": "com.miui.gallery"}, PrivacyBlockedError)):
            with self.subTest(opts=opts), tempfile.TemporaryDirectory() as tmp:
                phone = FramePhone([], **opts)
                with self.assertRaises(error):
                    capture_clean(phone, Path(tmp, "shot.png"), scroll_to_top=True)
                self.assertNotIn(UP, phone.events)
                self.assertNotIn("capture", phone.events)
                self.assertFalse(list(Path(tmp).iterdir()))
        with self.assertRaises(ValueError):
            capture_clean(FramePhone([]), Path("unused"), scroll_to_top=True, max_top_swipes=-1)
        with patch("droid_hands.chat.send_prompt") as send:
            with self.assertRaises(ValueError):
                auto_chat(FramePhone([]), "测试", Path("unused"), scroll_to_top=True, max_top_swipes=-1)
            send.assert_not_called()

    def test_auto_chat_passes_swipe_limit_to_capture(self):
        phone = FramePhone([frame(100), frame(20), frame(200)])
        sent = SendResult(ok=True, status="sent", reason="PROMPT_SENT", serial=phone.serial, app="qwen",
                          package=phone.fg_pkg, ime_restored=True)
        done = CompletionResult(ok=True, status="completed", reason="COMPLETED", elapsed_sec=1, polls=2)
        with tempfile.TemporaryDirectory() as tmp, patch("droid_hands.chat.send_prompt", return_value=sent), \
                patch("droid_hands.chat.wait_for_completion", return_value=done):
            result = auto_chat(phone, "测试", Path(tmp, "chat.png"), scroll_pages=2,
                               scroll_to_top=True, max_top_swipes=1, sleep_fn=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(len(result.screenshots), 2)
            self.assertEqual((phone.events.count(UP), phone.events.count(DOWN), phone.frame_idx), (1, 1, 3))

    def test_shot_and_chat_cli_forward_scroll_to_top(self):
        phone = FramePhone([])
        with patch("droid_hands.__main__.capture_clean", return_value=[]) as capture:
            rc, _ = cli(phone, ["shot", "--out", "shot.png", "--scroll-to-top", "--scroll-pages", "3"])
            self.assertEqual(rc, 0)
            self.assertIs(capture.call_args.kwargs["scroll_to_top"], True)
            self.assertEqual(capture.call_args.kwargs["scroll_pages"], 3)
        result = ChatResult(ok=True, status="completed", reason="COMPLETED", serial=phone.serial, app="qwen",
                            package=phone.fg_pkg, ime_restored=True, elapsed_sec=1)
        with patch("droid_hands.__main__.auto_chat", return_value=result) as chat:
            rc, _ = cli(phone, ["chat", "--prompt", "测试", "--out", "chat.png", "--scroll-to-top"])
            self.assertEqual(rc, 0)
            self.assertIs(chat.call_args.kwargs["scroll_to_top"], True)
