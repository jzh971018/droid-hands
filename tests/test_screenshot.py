from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from droid_hands.adb import AdbClient, AdbError, SOGOU_IME
from droid_hands.screenshot import (
    PrivacyBlockedError,
    capture_clean,
    crop_clean_file,
    crop_clean_image,
    detect_adb_keyboard_bar,
)


def make_synthetic_phone_image(with_adb_bar: bool = False, bg=(250, 250, 252)) -> Image.Image:
    im = Image.new("RGB", (1080, 2340), bg)
    dr = ImageDraw.Draw(im)
    # Top status bar (y=0..85) in distinct magenta so we can verify it is 100% stripped
    dr.rectangle((0, 0, 1079, 85), fill=(255, 0, 255))
    # Main chat content marker at y=500
    dr.rectangle((60, 480, 980, 620), fill=(220, 235, 255))
    # Bottom MIUI gesture bar (y=2308..2339) in distinct cyan
    dr.rectangle((0, 2308, 1079, 2339), fill=(0, 255, 255))

    if with_adb_bar:
        # Soft drop shadow y=2212..2243
        dr.rectangle((0, 2212, 1079, 2243), fill=(242, 242, 242))
        # Solid #444444 (68,68,68) ADB Keyboard {ON} banner y=2244..2295
        dr.rectangle((0, 2244, 1079, 2295), fill=(68, 68, 68))
        # Centered white glyph strokes simulating "ADB Keyboard {ON}"
        for x in range(410, 670, 16):
            dr.rectangle((x, 2260, x + 7, 2285), fill=(245, 245, 245))
        # White nav spacer y=2296..2307
        dr.rectangle((0, 2296, 1079, 2307), fill=(255, 255, 255))

    return im


def to_png_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class FakeShotAdb:
    def __init__(
        self,
        frames,
        xml_text="<hierarchy rotation='0'></hierarchy>",
        fg_pkg="com.aliyun.tongyi",
        wakefulness="Awake",
        locked=False,
    ):
        self.frames = list(frames)
        self.frame_idx = 0
        self.xml_text = xml_text
        self.fg_pkg = fg_pkg
        self.wakefulness = wakefulness
        self.locked = locked
        self.swipes = 0

    def get_wakefulness(self):
        return self.wakefulness

    def is_keyguard_locked(self):
        return self.locked

    def wake_and_dismiss_lockscreen(self, **kwargs):
        self.wakefulness = "Awake"

    def get_foreground_package(self):
        return self.fg_pkg, ".MainActivity"

    def dump_ui_xml(self):
        if isinstance(self.xml_text, Exception):
            raise self.xml_text
        return self.xml_text

    def swipe(self, *args, **kwargs):
        self.swipes += 1

    def screencap_png(self):
        im = self.frames[min(self.frame_idx, len(self.frames) - 1)]
        self.frame_idx += 1
        return to_png_bytes(im)


class TestScreenshot(unittest.TestCase):
    def test_auto_crop_normal_vs_adb_keyboard_bar(self) -> None:
        normal_im = make_synthetic_phone_image(with_adb_bar=False)
        self.assertFalse(detect_adb_keyboard_bar(normal_im))
        c_norm, rep_norm = crop_clean_image(normal_im, mode="auto")
        self.assertEqual(c_norm.size, (1080, 2222))
        self.assertEqual(rep_norm.crop_box, (0, 86, 1080, 2308))
        self.assertFalse(rep_norm.detected_ime_bar)
        # Verify magenta top bar and cyan bottom bar are completely stripped
        self.assertNotEqual(c_norm.getpixel((10, 0)), (255, 0, 255))
        self.assertNotEqual(c_norm.getpixel((10, c_norm.height - 1)), (0, 255, 255))

        bar_im = make_synthetic_phone_image(with_adb_bar=True)
        self.assertTrue(detect_adb_keyboard_bar(bar_im))
        c_bar, rep_bar = crop_clean_image(bar_im, mode="auto")
        self.assertEqual(c_bar.size, (1080, 2126))
        self.assertEqual(rep_bar.crop_box, (0, 86, 1080, 2212))
        self.assertTrue(rep_bar.detected_ime_bar)
        self.assertNotEqual(c_bar.getpixel((10, c_bar.height - 1)), (68, 68, 68))

    def test_adversarial_dark_mode_does_not_false_trigger_ime_bar(self) -> None:
        self.assertFalse(detect_adb_keyboard_bar(Image.new("RGB", (1080, 2340), (68, 68, 68))))
        self.assertFalse(detect_adb_keyboard_bar(Image.new("RGB", (1080, 2340), (18, 18, 18))))

        blank_gray_strip = Image.new("RGB", (1080, 2340), (255, 255, 255))
        ImageDraw.Draw(blank_gray_strip).rectangle((0, 2244, 1079, 2295), fill=(68, 68, 68))
        self.assertFalse(detect_adb_keyboard_bar(blank_gray_strip))

    def test_offline_crop_file_and_invalid_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_p = Path(tmp) / "raw.png"
            out_p = Path(tmp) / "clean.png"
            make_synthetic_phone_image(with_adb_bar=True).save(raw_p)
            rep = crop_clean_file(raw_p, out_p, mode="auto")
            self.assertEqual(rep.output_size, (1080, 2126))
            with Image.open(out_p) as out_im:
                self.assertEqual(out_im.size, (1080, 2126))

        with self.assertRaises(ValueError):
            crop_clean_image(Image.new("RGB", (1080, 2340)), mode="invalid_mode")
        with self.assertRaises(ValueError):
            crop_clean_image(Image.new("RGB", (1080, 2340)), mode="custom", top=2200, bottom=500)

    def test_multipage_scroll_stops_early_on_identical_bottom_frame(self) -> None:
        p1 = make_synthetic_phone_image(with_adb_bar=False, bg=(250, 250, 252))
        p2 = make_synthetic_phone_image(with_adb_bar=False, bg=(235, 245, 240))
        # Page 3 is identical to Page 2 (hit bottom)
        fake_adb = FakeShotAdb([p1, p2, p2])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ans.png"
            shots = capture_clean(
                adb=fake_adb,  # type: ignore[arg-type]
                out_path=out,
                scroll_pages=3,
                scroll_wait=0.0,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(len(shots), 2)
            self.assertTrue((Path(tmp) / "ans.png").is_file())
            self.assertTrue((Path(tmp) / "ans_p2.png").is_file())
            self.assertFalse((Path(tmp) / "ans_p3.png").exists())

    def test_privacy_fail_closed_on_doubao_sidebar_and_unverifiable_dump(self) -> None:
        sidebar_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.larus.nova" text="资料库" bounds="[60,500][400,560]" />
          <node class="android.widget.TextView" package="com.larus.nova" text="新工作任务" bounds="[60,600][400,660]" />
        </hierarchy>"""
        adb_sidebar = FakeShotAdb([make_synthetic_phone_image()], xml_text=sidebar_xml, fg_pkg="com.larus.nova")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "leak.png"
            with self.assertRaises(PrivacyBlockedError):
                capture_clean(adb_sidebar, out_path=out, sleep_fn=lambda _: None)  # type: ignore[arg-type]
            self.assertFalse(out.exists())

            # Fail-closed when Doubao is active and XML dump fails completely
            adb_blind = FakeShotAdb(
                [make_synthetic_phone_image()],
                xml_text=AdbError("UI_DUMP_FAILED", "dump broken"),
                fg_pkg="com.larus.nova",
            )
            with self.assertRaises(AdbError) as ctx:
                capture_clean(adb_blind, out_path=out, sleep_fn=lambda _: None)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.code, "PRIVACY_CHECK_UNVERIFIABLE")
            self.assertFalse(out.exists())

    def test_asleep_or_locked_screen_rejected_on_capture(self) -> None:
        adb_asleep = FakeShotAdb([make_synthetic_phone_image()], wakefulness="Asleep")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "black.png"
            with self.assertRaises(AdbError) as ctx:
                capture_clean(adb_asleep, out_path=out, wake=False, sleep_fn=lambda _: None)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.code, "SCREEN_ASLEEP")
            self.assertFalse(out.exists())

            # With wake=True, wakes screen and captures cleanly
            shots = capture_clean(adb_asleep, out_path=out, wake=True, sleep_fn=lambda _: None)  # type: ignore[arg-type]
            self.assertEqual(len(shots), 1)
            self.assertTrue(out.is_file())

    def test_real_device_captures_if_fixture_env_set(self) -> None:
        import os

        fixture_dir = os.environ.get("DROID_HANDS_FIXTURE_DIR", "").strip()
        if not fixture_dir:
            self.skipTest("Optional local screenshot fixture dir (DROID_HANDS_FIXTURE_DIR) not set.")
        batch2 = Path(fixture_dir)
        p_bar = batch2 / "ime_bar.png"
        p_norm = batch2 / "normal.png"
        if not (p_bar.is_file() and p_norm.is_file()):
            self.skipTest("Optional local screenshot fixtures (ime_bar.png / normal.png) not present.")
        with Image.open(p_bar) as im_bar:
            _, r1 = crop_clean_image(im_bar, mode="auto")
            self.assertTrue(r1.detected_ime_bar)
            self.assertEqual(r1.output_size, (1080, 2126))
        with Image.open(p_norm) as im_norm:
            _, r2 = crop_clean_image(im_norm, mode="auto")
            self.assertFalse(r2.detected_ime_bar)
            self.assertEqual(r2.output_size, (1080, 2222))

    def test_sparse_bottom_scroll_preserved_while_sticky_chrome_stops_early(self) -> None:
        # 1. Sparse 1~2 line text scroll near bottom (full-frame global mean diff < 1.0) MUST be saved!
        p1 = make_synthetic_phone_image(with_adb_bar=False)
        p2 = make_synthetic_phone_image(with_adb_bar=False)
        ImageDraw.Draw(p1).rectangle((80, 1580, 380, 1592), fill=(30, 30, 30))
        ImageDraw.Draw(p2).rectangle((80, 1380, 380, 1392), fill=(30, 30, 30))
        ImageDraw.Draw(p2).rectangle((80, 1780, 260, 1792), fill=(30, 30, 30))

        # 2. Frame 3 hits scroll bottom: chat viewport did NOT move, even though top header & bottom bar changed
        p3 = p2.copy()
        ImageDraw.Draw(p3).rectangle((760, 110, 1020, 180), fill=(255, 80, 80))
        ImageDraw.Draw(p3).rectangle((100, 2050, 980, 2180), fill=(40, 40, 40))

        fake_adb = FakeShotAdb([p1, p2, p3])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "sparse.png"
            shots = capture_clean(
                adb=fake_adb,  # type: ignore[arg-type]
                out_path=out,
                scroll_pages=3,
                scroll_wait=0.0,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(len(shots), 2)
            self.assertTrue((Path(tmp) / "sparse.png").is_file())
            self.assertTrue((Path(tmp) / "sparse_p2.png").is_file())
            self.assertFalse((Path(tmp) / "sparse_p3.png").exists())

    def test_double_crop_idempotency_and_notification_shade_privacy_block(self) -> None:
        clean_norm, _ = crop_clean_image(make_synthetic_phone_image(with_adb_bar=False), mode="auto")
        self.assertEqual(clean_norm.size, (1080, 2222))
        recropped, rep = crop_clean_image(clean_norm, mode="auto")
        self.assertEqual(recropped.size, (1080, 2222))
        self.assertEqual(rep.mode_used, "already_clean")
        self.assertEqual(rep.crop_box, (0, 0, 1080, 2222))

        clean_bar, _ = crop_clean_image(make_synthetic_phone_image(with_adb_bar=True), mode="auto")
        self.assertEqual(clean_bar.size, (1080, 2126))
        recropped_bar, rep_bar = crop_clean_image(clean_bar, mode="auto")
        self.assertEqual(recropped_bar.size, (1080, 2126))
        self.assertEqual(rep_bar.mode_used, "already_clean")

        # Open NotificationShade on awake unlocked phone MUST raise PrivacyBlockedError
        shade_adb = FakeShotAdb([make_synthetic_phone_image()])
        shade_adb.is_notification_shade_open = lambda: True  # type: ignore[attr-defined]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "shade_leak.png"
            with self.assertRaises(PrivacyBlockedError):
                capture_clean(shade_adb, out_path=out, sleep_fn=lambda _: None)  # type: ignore[arg-type]
            self.assertFalse(out.exists())

    def test_capture_clean_dismisses_visible_sogou_keyboard_and_blocks_stuck_keyboard(self) -> None:
        import subprocess

        png_bytes = to_png_bytes(make_synthetic_phone_image(with_adb_bar=False))
        state = {
            "ime_shown": False,
            "stuck": False,
            "back_presses": 0,
            "xml": "<hierarchy rotation='0'><node class='android.widget.TextView' package='com.aliyun.tongyi' text='回答' bounds='[40,300][800,400]'/></hierarchy>",
            "focus": "com.aliyun.tongyi/com.ucpro.MainActivity",
        }

        def runner(cmd, **kwargs):
            rest = cmd[3:]
            if rest == ["exec-out", "screencap", "-p"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=png_bytes, stderr=b"")
            if rest[:3] == ["shell", "input", "keyevent"] and rest[3] == "KEYCODE_BACK":
                state["back_presses"] += 1
                if not state["stuck"]:
                    state["ime_shown"] = False
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if len(rest) == 2 and rest[0] == "shell":
                sh = rest[1]
                if "dumpsys power" in sh:
                    return subprocess.CompletedProcess(cmd, 0, stdout="  mWakefulness=Awake\n", stderr="")
                if "dumpsys window policy" in sh:
                    return subprocess.CompletedProcess(cmd, 0, stdout="  showingAndNotOccluded=false\n", stderr="")
                if "dumpsys window" in sh:
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"  mCurrentFocus=Window{{1 u0 {state['focus']}}}\n", stderr="")
                if "dumpsys input_method" in sh:
                    flag = "true" if state["ime_shown"] else "false"
                    out = (
                        f"  mCurMethodId={SOGOU_IME}\n  mInputShown={flag}\n"
                        f"Input method service state:\n  mWindowVisible={flag} mIsInputViewShown={flag}\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
                if "uiautomator dump" in sh:
                    return subprocess.CompletedProcess(cmd, 0, stdout=state["xml"], stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        adb = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner)

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Keyboard already hidden -> 0 BACK presses
            p1 = Path(tmp) / "hidden.png"
            shots1 = capture_clean(adb, out_path=p1, sleep_fn=lambda _: None)
            self.assertEqual(len(shots1), 1)
            self.assertEqual(state["back_presses"], 0)
            self.assertTrue(p1.is_file())

            # 2. Sogou keyboard visible -> dismissed with 1 BACK press -> clean capture succeeds
            state["ime_shown"] = True
            state["stuck"] = False
            p2 = Path(tmp) / "dismissed.png"
            shots2 = capture_clean(adb, out_path=p2, sleep_fn=lambda _: None)
            self.assertEqual(len(shots2), 1)
            self.assertEqual(state["back_presses"], 1)
            self.assertFalse(state["ime_shown"])
            self.assertTrue(p2.is_file())

            # 3. Sogou keyboard stuck open -> raises IME_KEYBOARD_OCCLUDING without 2nd BACK or saving occluded image!
            state["ime_shown"] = True
            state["stuck"] = True
            state["back_presses"] = 0
            p3 = Path(tmp) / "occluded.png"
            with self.assertRaises(AdbError) as ctx:
                capture_clean(adb, out_path=p3, sleep_fn=lambda _: None)
            self.assertEqual(ctx.exception.code, "IME_KEYBOARD_OCCLUDING")
            self.assertEqual(state["back_presses"], 1)
            self.assertFalse(p3.exists())

            # 4. Privacy screen (Doubao sidebar) with visible keyboard -> PrivacyBlockedError BEFORE pressing BACK!
            state["back_presses"] = 0
            state["focus"] = "com.larus.nova/com.larus.home.impl.MainActivity"
            state["xml"] = (
                "<hierarchy rotation='0'>"
                "<node class='android.widget.TextView' package='com.larus.nova' text='资料库' bounds='[60,500][400,560]'/>"
                "<node class='android.widget.TextView' package='com.larus.nova' text='新工作任务' bounds='[60,600][400,660]'/>"
                "</hierarchy>"
            )
            p4 = Path(tmp) / "priv.png"
            with self.assertRaises(PrivacyBlockedError):
                capture_clean(adb, out_path=p4, sleep_fn=lambda _: None)
            self.assertEqual(state["back_presses"], 0)
            self.assertFalse(p4.exists())

    def test_normal_mode_skips_ime_pixel_scan_and_reuses_device_state(self) -> None:
        from unittest.mock import patch
        from droid_hands import DeviceStateSnapshot

        im = Image.new("RGB", (1080, 2340), (255, 255, 255))
        with patch("droid_hands.screenshot.detect_adb_keyboard_bar", side_effect=AssertionError("must not scan")):
            cropped, rep = crop_clean_image(im, mode="normal")
        self.assertEqual(cropped.size, (1080, 2222))
        self.assertEqual(rep.mode_used, "normal")

        # When device_state is supplied (awake & unlocked), capture_clean skips preflight_device_state
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        png_bytes = buf.getvalue()

        class MinimalCapAdb:
            active_agent = None
            in_adb_ime_session = False

            def screencap_png(self):
                return png_bytes

        awake = DeviceStateSnapshot(
            wakefulness="Awake", locked=False, notification_shade_open=False,
            foreground_package="com.aliyun.tongyi", foreground_activity=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "fast.png"
            with patch("droid_hands.screenshot.preflight_device_state", side_effect=AssertionError("should reuse device_state")):
                arts = capture_clean(
                    MinimalCapAdb(),  # type: ignore[arg-type]
                    out_path=out,
                    mode="normal",
                    check_privacy=False,
                    dismiss_keyboard=False,
                    device_state=awake,
                )
            self.assertEqual(len(arts), 1)
            self.assertTrue(out.is_file())


if __name__ == "__main__":
    unittest.main()
