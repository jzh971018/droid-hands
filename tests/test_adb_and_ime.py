from __future__ import annotations

import base64
import subprocess
import unittest

from droid_hands.adb import (
    ADB_IME,
    SOGOU_IME,
    AdbClient,
    AdbError,
    PNG_IEND_TRAILER,
    PNG_SIGNATURE,
    parse_adb_devices,
    parse_ime_visibility,
    resolve_serial,
)


DUAL_TRANSPORT_DEVICES_OUTPUT = """List of devices attached
* daemon not running; starting now at tcp:5037
* daemon started successfully
192.0.2.10:40001   device product:umi model:Mi_10 device:umi transport_id:2
adb-1a2b3c4d-MockID._adb-tls-connect._tcp device product:umi model:Mi_10 device:umi transport_id:1
"""


class TestAdbAndIme(unittest.TestCase):
    def test_parse_and_deduplicate_dual_wireless_transports(self) -> None:
        parsed = parse_adb_devices(DUAL_TRANSPORT_DEVICES_OUTPUT)
        self.assertEqual(len(parsed), 2)
        self.assertTrue(parsed[0].is_ip_port)
        self.assertTrue(parsed[1].is_mdns_tls)

        def runner(cmd, **kwargs):
            if cmd[1:] == ["devices", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=DUAL_TRANSPORT_DEVICES_OUTPUT, stderr="")
            if "ro.serialno" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="1a2b3c4d\n", stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        selected, transports = resolve_serial(serial=None, adb_bin="/usr/bin/adb", runner=runner)
        self.assertEqual(selected, "192.0.2.10:40001")
        self.assertEqual({t.hw_serial for t in transports}, {"1a2b3c4d"})

    def test_fallback_to_mdns_when_ip_port_unreachable(self) -> None:
        def runner(cmd, **kwargs):
            if cmd[1:] == ["devices", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=DUAL_TRANSPORT_DEVICES_OUTPUT, stderr="")
            if cmd[2] == "192.0.2.10:40001":
                raise subprocess.TimeoutExpired(cmd, timeout=4.0)
            return subprocess.CompletedProcess(cmd, 0, stdout="1a2b3c4d\n", stderr="")

        selected, _ = resolve_serial(serial=None, adb_bin="/usr/bin/adb", runner=runner)
        self.assertEqual(selected, "adb-1a2b3c4d-MockID._adb-tls-connect._tcp")

    def test_ambiguous_distinct_physical_devices_rejected(self) -> None:
        two_phones = """List of devices attached
192.0.2.10:40001 device product:umi model:Mi_10 device:umi transport_id:1
192.168.123.88:39999 device product:shennong model:Mi_14 device:shennong transport_id:2
"""

        def runner(cmd, **kwargs):
            if cmd[1:] == ["devices", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=two_phones, stderr="")
            hw = "1a2b3c4d\n" if "0.2.10" in cmd[2] else "deadbeef\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=hw, stderr="")

        with self.assertRaises(AdbError) as ctx:
            resolve_serial(serial=None, adb_bin="/usr/bin/adb", runner=runner)
        self.assertEqual(ctx.exception.code, "AMBIGUOUS_DEVICE")

    def test_offline_or_missing_serial_errors(self) -> None:
        offline_out = "List of devices attached\n192.0.2.10:40001 offline transport_id:2\n"

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=offline_out, stderr="")

        with self.assertRaises(AdbError) as ctx1:
            resolve_serial(serial=None, adb_bin="/usr/bin/adb", runner=runner)
        self.assertEqual(ctx1.exception.code, "NO_DEVICE")

        with self.assertRaises(AdbError) as ctx2:
            resolve_serial(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner)
        self.assertEqual(ctx2.exception.code, "DEVICE_OFFLINE")

    def test_adb_client_enforces_explicit_serial_and_restores_ime_on_crash(self) -> None:
        with self.assertRaises(ValueError):
            AdbClient(serial="   ", adb_bin="/usr/bin/adb")

        calls = []
        restore_attempts = {"n": 0}

        def runner(cmd, **kwargs):
            calls.append(cmd)
            self.assertEqual(cmd[:3], ["/usr/bin/adb", "-s", "192.0.2.10:40001"])
            if cmd[3:6] == ["shell", "ime", "set"] and cmd[6] == SOGOU_IME:
                restore_attempts["n"] += 1
                if restore_attempts["n"] == 1:
                    # Simulate transient Wi-Fi hiccup on first restore attempt
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="transient error")
            return subprocess.CompletedProcess(cmd, 0, stdout="Input method selected\n", stderr="")

        client = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner)

        with self.assertRaises(KeyboardInterrupt):
            with client.adb_ime_session():
                raise KeyboardInterrupt("simulated agent abort")

        ime_cmds = [c[6] for c in calls if c[3:6] == ["shell", "ime", "set"]]
        self.assertEqual(ime_cmds[0], ADB_IME)
        self.assertEqual(ime_cmds[-1], SOGOU_IME)
        self.assertEqual(restore_attempts["n"], 2)

    def test_input_b64_text_utf8_chunking_and_empty_validation(self) -> None:
        broadcasts = []

        def runner(cmd, **kwargs):
            if "ADB_INPUT_B64" in cmd:
                broadcasts.append(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0, stdout="Broadcasting: Intent\nBroadcast completed: result=0\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        client = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner)

        with self.assertRaises(ValueError):
            client.input_b64_text("")
        with self.assertRaises(ValueError):
            client.input_b64_text("   \n\t ")
        self.assertEqual(len(broadcasts), 0)

        original = ("你好！测试 emoji 🎨✨ `code` \"$3w\" 换行\n第二行。" * 90)
        client.input_b64_text(original, chunk_chars=800, chunk_delay=0.0, sleep_fn=lambda _: None)
        self.assertGreater(len(broadcasts), 2)
        reconstructed = "".join(base64.b64decode(b).decode("utf-8") for b in broadcasts)
        self.assertEqual(reconstructed, original)

    def test_dump_ui_xml_miui_noise_and_idle_busy(self) -> None:
        miui_noise = (
            "java.io.FileNotFoundException: /data/system/theme_config/theme_compatibility.xml\n"
            "\tat java.io.FileInputStream.open0(Native Method)\n"
        )

        def runner_ok(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="UI hierchary dumped to: /sdcard/droid_hands_ui.xml\n<?xml version='1.0'?><hierarchy rotation=\"0\"><node text=\"ok\" bounds=\"[0,0][100,100]\"/></hierarchy>",
                stderr=miui_noise,
            )

        client = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner_ok)
        xml = client.dump_ui_xml()
        self.assertTrue(xml.startswith("<hierarchy"))
        self.assertTrue(xml.endswith("</hierarchy>"))

        def runner_busy(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd,
                137,
                stdout="",
                stderr=miui_noise + "ERROR: could not get idle state.\n",
            )

        client_busy = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner_busy)
        with self.assertRaises(AdbError) as ctx:
            client_busy.dump_ui_xml()
        self.assertEqual(ctx.exception.code, "UI_DUMP_IDLE_BUSY")

    def test_screencap_png_rejects_truncated_stream(self) -> None:
        truncated = PNG_SIGNATURE + b"\x00" * 120  # Missing IEND trailer

        def runner_trunc(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=truncated, stderr=b"")

        client = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner_trunc)
        with self.assertRaises(AdbError) as ctx:
            client.screencap_png()
        self.assertEqual(ctx.exception.code, "SCREENCAP_INVALID")

        valid_stub = PNG_SIGNATURE + (b"\x00" * 80) + PNG_IEND_TRAILER
        client_ok = AdbClient(
            serial="192.0.2.10:40001",
            adb_bin="/usr/bin/adb",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=valid_stub, stderr=b""),
        )
        self.assertEqual(client_ok.screencap_png(), valid_stub)

    def test_miui13_real_keyguard_policy_parsing_and_notification_shade(self) -> None:
        real_miui_locked_policy = """WINDOW MANAGER POLICY STATE (dumpsys window policy)
    mKeyguardOccluded=false mKeyguardOccludedChanged=false mPendingKeyguardOccluded=false
    KeyguardServiceDelegate
      showing=true
      showingAndNotOccluded=true
      occluded=false
      KeyguardStateMonitor
        mIsShowing=true
"""
        real_miui_unlocked_policy = real_miui_locked_policy.replace(
            "showing=true\n      showingAndNotOccluded=true",
            "showing=false\n      showingAndNotOccluded=false",
        ).replace("mIsShowing=true", "mIsShowing=false")

        shade_focus = (
            "  mCurrentFocus=Window{2515d8b u0 NotificationShade}\n"
            "  mFocusedApp=ActivityRecord{777a3a8 u0 com.larus.nova/com.larus.home.impl.MainActivity} t1453}\n"
        )
        app_focus = (
            "  mCurrentFocus=Window{9988776 u0 com.aliyun.tongyi/com.ucpro.MainActivity}\n"
            "  mFocusedApp=ActivityRecord{1122334 u0 com.aliyun.tongyi/com.ucpro.MainActivity} t1454}\n"
        )

        state = {"policy": real_miui_locked_policy, "focus": shade_focus}

        def runner(cmd, **kwargs):
            sh = cmd[-1]
            if "dumpsys window policy" in sh:
                return subprocess.CompletedProcess(cmd, 0, stdout=state["policy"], stderr="")
            if "dumpsys window" in sh:
                return subprocess.CompletedProcess(cmd, 0, stdout=state["focus"], stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        client = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner)
        self.assertTrue(client.is_keyguard_locked())
        self.assertTrue(client.is_notification_shade_open())

        state["policy"] = real_miui_unlocked_policy
        state["focus"] = app_focus
        self.assertFalse(client.is_keyguard_locked())
        self.assertFalse(client.is_notification_shade_open())
        self.assertEqual(client.get_foreground_package(), ("com.aliyun.tongyi", "com.ucpro.MainActivity"))

    def test_miui_stderr_noise_strips_more_frames_and_distinct_unresponsive_model_ambiguous(self) -> None:
        from droid_hands.adb import strip_miui_stderr_noise

        noisy = (
            "java.io.FileNotFoundException: /data/system/theme_config/theme_compatibility.xml\n"
            "\tat libcore.io.IoBridge.open(IoBridge.java:574)\n"
            "Caused by: android.system.ErrnoException: ENOENT\n"
            "    at libcore.io.Linux.open(Native Method)\n"
            "\t... 14 more\n"
            "Real Warning Line\n"
        )
        self.assertEqual(strip_miui_stderr_noise(noisy), "Real Warning Line")

        two_phones_one_hung = """List of devices attached
192.0.2.10:40001 device product:umi model:Mi_10 device:umi transport_id:1
192.168.123.88:39999 device product:shennong model:Mi_14 device:shennong transport_id:2
"""

        def runner(cmd, **kwargs):
            if cmd[1:] == ["devices", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=two_phones_one_hung, stderr="")
            if "123.88" in cmd[2]:
                raise subprocess.TimeoutExpired(cmd, timeout=4.0)
            return subprocess.CompletedProcess(cmd, 0, stdout="1a2b3c4d\n", stderr="")

        with self.assertRaises(AdbError) as ctx:
            resolve_serial(serial=None, adb_bin="/usr/bin/adb", runner=runner)
        self.assertEqual(ctx.exception.code, "AMBIGUOUS_DEVICE")

    def test_parse_ime_visibility_miui13_and_safe_keyboard_dismissal(self) -> None:
        miui_sogou_hidden = """  mCurMethodId=com.sohu.inputmethod.sogou.xiaomi/.SogouIME
  mShowRequested=false mShowExplicitlyRequested=false mShowForced=false mInputShown=false
Input method service state for com.sohu.inputmethod.sogou.xiaomi.SogouIME@20be393:
  mDecorViewVisible=false mDecorViewWasVisible=false mWindowVisible=false mInShowWindow=false
  mIsInputViewShown=false mStatusIcon=0
"""
        s_hidden = parse_ime_visibility(miui_sogou_hidden)
        self.assertEqual(s_hidden.current_ime, SOGOU_IME)
        self.assertFalse(s_hidden.ime_shown)
        self.assertFalse(s_hidden.full_soft_keyboard_shown)

        miui_sogou_shown = """  mCurMethodId=com.sohu.inputmethod.sogou.xiaomi/.SogouIME
  mShowRequested=true mShowExplicitlyRequested=true mShowForced=false mInputShown=true
Input method service state for com.sohu.inputmethod.sogou.xiaomi.SogouIME@20be393:
  mDecorViewVisible=true mDecorViewWasVisible=true mWindowVisible=true mInShowWindow=false
  mIsInputViewShown=true mStatusIcon=0
"""
        s_shown = parse_ime_visibility(miui_sogou_shown)
        self.assertEqual(s_shown.current_ime, SOGOU_IME)
        self.assertTrue(s_shown.ime_shown)
        self.assertTrue(s_shown.full_soft_keyboard_shown)

        # Stale manager flag while service window is actually closed -> must NOT report visible!
        miui_stale = """  mCurMethodId=com.sohu.inputmethod.sogou.xiaomi/.SogouIME
  mShowRequested=true mInputShown=true
Input method service state for com.sohu.inputmethod.sogou.xiaomi.SogouIME@20be393:
  mDecorViewVisible=false mWindowVisible=false
  mIsInputViewShown=false mStatusIcon=0
"""
        self.assertFalse(parse_ime_visibility(miui_stale).full_soft_keyboard_shown)

        # AdbIME narrow bar is handled by pure cropping, NOT a full soft keyboard
        adb_ime_shown = """  mCurMethodId=com.android.adbkeyboard/.AdbIME
  mInputShown=true
Input method service state for com.android.adbkeyboard.AdbIME@1122:
  mWindowVisible=true mIsInputViewShown=true
"""
        s_adb = parse_ime_visibility(adb_ime_shown)
        self.assertTrue(s_adb.ime_shown)
        self.assertTrue(s_adb.is_adb_ime)
        self.assertFalse(s_adb.full_soft_keyboard_shown)

        # Legacy mImeWindowVis bitmask (0x2 = IME_VISIBLE)
        self.assertTrue(parse_ime_visibility(f"mCurMethodId={SOGOU_IME}\nmImeWindowVis=0x3").full_soft_keyboard_shown)
        self.assertFalse(parse_ime_visibility(f"mCurMethodId={SOGOU_IME}\nmImeWindowVis=0x1").full_soft_keyboard_shown)

        # Verify AdbClient.ensure_soft_keyboard_hidden never blind-presses BACK, dismisses once, and fails closed if stuck
        keyevents = []
        dumps = [miui_sogou_hidden]

        def runner(cmd, **kwargs):
            rest = cmd[3:]
            if rest[:3] == ["shell", "input", "keyevent"]:
                keyevents.append(rest[3])
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if len(rest) == 2 and "dumpsys input_method" in rest[1]:
                out = dumps.pop(0) if len(dumps) > 1 else dumps[0]
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        client = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner)
        # 1. Hidden -> 0 BACK presses
        self.assertFalse(client.ensure_soft_keyboard_hidden(sleep_fn=lambda _: None))
        self.assertEqual(keyevents, [])

        # 2. Shown -> 1 BACK press -> hidden
        dumps[:] = [miui_sogou_shown, miui_sogou_hidden]
        self.assertTrue(client.ensure_soft_keyboard_hidden(sleep_fn=lambda _: None))
        self.assertEqual(keyevents, ["KEYCODE_BACK"])

        # 3. Shown -> 1 BACK press -> STILL shown -> raises IME_KEYBOARD_OCCLUDING without 2nd BACK!
        keyevents.clear()
        dumps[:] = [miui_sogou_shown, miui_sogou_shown]
        with self.assertRaises(AdbError) as ctx2:
            client.ensure_soft_keyboard_hidden(sleep_fn=lambda _: None)
        self.assertEqual(ctx2.exception.code, "IME_KEYBOARD_OCCLUDING")
        self.assertEqual(keyevents, ["KEYCODE_BACK"])

    def test_parse_ime_visibility_vis_mask_precedence_canonical_adb_and_disabled_ime_error(self) -> None:
        # Stale mInputShown=true while mImeWindowVis=0x1 (IME_ACTIVE only, IME_VISIBLE bit 0x2 is 0) -> NOT visible!
        self.assertFalse(
            parse_ime_visibility(f"mCurMethodId={SOGOU_IME}\nmInputShown=true\nmImeWindowVis=0x1").full_soft_keyboard_shown
        )
        self.assertTrue(
            parse_ime_visibility(f"mCurMethodId={SOGOU_IME}\nmInputShown=true\nmImeWindowVis=0x3").full_soft_keyboard_shown
        )

        # Unabbreviated canonical ComponentName for AdbIME must still be classified as is_adb_ime=True
        canonical_adb = (
            "mCurMethodId=com.android.adbkeyboard/com.android.adbkeyboard.AdbIME\n"
            "mInputShown=true\n"
            "Input method service state:\n  mWindowVisible=true mIsInputViewShown=true\n"
        )
        s_adb = parse_ime_visibility(canonical_adb)
        self.assertTrue(s_adb.is_adb_ime)
        self.assertFalse(s_adb.full_soft_keyboard_shown)

        # Disabled IME returning exit 0 with "cannot be selected" must raise IME_SWITCH_FAILED
        disabled_client = AdbClient(
            serial="192.0.2.10:40001",
            adb_bin="/usr/bin/adb",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, stdout=f"Input method {ADB_IME} cannot be selected for user 0\n", stderr=""
            ),
        )
        with self.assertRaises(AdbError) as ctx:
            disabled_client.set_ime(ADB_IME)
        self.assertEqual(ctx.exception.code, "IME_SWITCH_FAILED")
        self.assertFalse(disabled_client.restore_default_ime())


if __name__ == "__main__":
    unittest.main()
