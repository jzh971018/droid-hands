from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import List
from unittest import mock

from droid_hands.adb import ADB_IME, SOGOU_IME, AdbClient
from droid_hands.chat import auto_chat, send_prompt
from droid_hands.__main__ import main as cli_main
from tests.test_completion import FakeClock
from tests.test_screenshot import make_synthetic_phone_image, to_png_bytes


class ScriptedPhoneRunner:
    """Deterministic fake `subprocess.run` simulating an Android 13 MIUI device over ADB."""

    def __init__(
        self,
        xml_sequence: List[str],
        foreground: str = "com.aliyun.tongyi/com.ucpro.MainActivity",
        wakefulness: str = "Awake",
        locked: bool = False,
        with_adb_bar_on_shot: bool = False,
    ) -> None:
        self.xml_sequence = list(xml_sequence)
        self.xml_idx = 0
        self.foreground = foreground
        self.wakefulness = wakefulness
        self.locked = locked
        self.current_ime = SOGOU_IME
        self.ime_history: List[str] = []
        self.taps: List[tuple] = []
        self.broadcasts: List[str] = []
        self.ime_at_first_poll: str = ""
        self.dumps_after_send = 0
        self.sent_tapped = False
        self.png_bytes = to_png_bytes(make_synthetic_phone_image(with_adb_bar=with_adb_bar_on_shot))

    def __call__(self, cmd: List[str], **kwargs) -> subprocess.CompletedProcess:
        if cmd[1:] == ["devices", "-l"]:
            out = "List of devices attached\n192.0.2.10:40001 device product:umi model:Mi_10 device:umi transport_id:2\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        assert cmd[1] == "-s" and cmd[2] == "192.0.2.10:40001", f"Missing -s serial: {cmd}"
        rest = cmd[3:]

        if rest == ["exec-out", "screencap", "-p"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=self.png_bytes, stderr=b"")

        if rest[:3] == ["shell", "ime", "set"]:
            self.current_ime = rest[3]
            self.ime_history.append(self.current_ime)
            return subprocess.CompletedProcess(cmd, 0, stdout=f"Input method {self.current_ime} selected\n", stderr="")

        if rest[:3] == ["shell", "input", "tap"]:
            xy = (int(rest[3]), int(rest[4]))
            self.taps.append(xy)
            if len(self.broadcasts) > 0 and xy[0] > 880:
                self.sent_tapped = True
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if rest[:3] == ["shell", "input", "swipe"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if "ADB_INPUT_B64" in rest:
            self.broadcasts.append(rest[-1])
            return subprocess.CompletedProcess(cmd, 0, stdout="Broadcast completed: result=0\n", stderr="")

        if len(rest) == 2 and rest[0] == "shell":
            sh = rest[1]
            if "dumpsys power" in sh:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"  mWakefulness={self.wakefulness}\n", stderr="")
            if "dumpsys window policy" in sh:
                flag = "true" if self.locked else "false"
                return subprocess.CompletedProcess(cmd, 0, stdout=f"  mKeyguardShowing={flag}\n", stderr="")
            if "dumpsys window" in sh:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"  mCurrentFocus=Window{{1 u0 {self.foreground}}}\n", stderr="")
            if "default_input_method" in sh:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{self.current_ime}\n", stderr="")
            if "uiautomator dump" in sh:
                if self.sent_tapped:
                    self.dumps_after_send += 1
                    if self.dumps_after_send == 1:
                        self.ime_at_first_poll = self.current_ime
                xml = self.xml_sequence[min(self.xml_idx, len(self.xml_sequence) - 1)]
                self.xml_idx += 1
                return subprocess.CompletedProcess(cmd, 0, stdout=xml, stderr="")

        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


class TestChatOrchestration(unittest.TestCase):
    def test_qwen_end_to_end_restores_sogou_before_completion_polling(self) -> None:
        xml_home = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="我是千问" bounds="[66,689][306,776]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />
        </hierarchy>"""
        xml_typed = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="十二点入睡几点起更精神？" bounds="[33,2090][900,2190]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,2085][1025,2196]" />
        </hierarchy>"""
        xml_reply = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="十二点入睡几点起更精神？" bounds="[441,261][1047,391]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="建议早上7:30起床（5个完整睡眠周期）。" bounds="[33,562][1047,706]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[320,760][400,820]" />
        </hierarchy>"""

        phone = ScriptedPhoneRunner([xml_home, xml_typed, xml_reply, xml_reply])
        adb = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone)
        clock = FakeClock()

        with tempfile.TemporaryDirectory() as tmp:
            out_png = Path(tmp) / "qwen_clean.png"
            res = auto_chat(
                adb=adb,
                prompt="十二点入睡几点起更精神？",
                out_path=out_png,
                app="auto",
                sleep_fn=clock.sleep,
                clock_fn=clock,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.app, "qwen")
            self.assertTrue(res.ime_restored)
            # CRITICAL: SogouIME was already restored BEFORE the first completion poll!
            self.assertEqual(phone.ime_at_first_poll, SOGOU_IME)
            self.assertEqual(phone.current_ime, SOGOU_IME)
            self.assertEqual(phone.ime_history, [ADB_IME, SOGOU_IME])
            self.assertEqual(phone.taps, [(447, 2163), (969, 2140)])
            self.assertTrue(out_png.is_file())
            self.assertEqual(res.screenshots[0].crop.output_size, (1080, 2222))

    def test_expand_then_focus_single_retry_and_input_not_accepted_guard(self) -> None:
        xml_collapsed = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />
        </hierarchy>"""
        # First tap only expanded EditText without accepting broadcast yet (still shows placeholder `发消息...`)
        xml_expanded_still_empty = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="发消息..." bounds="[33,2090][900,2190]" />
        </hierarchy>"""
        xml_retry_accepted = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="测试输入重试" bounds="[33,2090][900,2190]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,2085][1025,2196]" />
        </hierarchy>"""

        phone_ok = ScriptedPhoneRunner([xml_collapsed, xml_expanded_still_empty, xml_retry_accepted])
        adb_ok = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_ok)
        s_ok = send_prompt(adb_ok, "测试输入重试", app="qwen", sleep_fn=lambda _: None)
        self.assertTrue(s_ok.ok)
        self.assertEqual(phone_ok.current_ime, SOGOU_IME)

        # If EditText remains empty even after retry -> fail safely with INPUT_NOT_ACCEPTED (never tap Send!)
        phone_fail = ScriptedPhoneRunner([xml_collapsed, xml_expanded_still_empty, xml_expanded_still_empty])
        adb_fail = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_fail)
        s_fail = send_prompt(adb_fail, "测试失败拦截", app="qwen", sleep_fn=lambda _: None)
        self.assertFalse(s_fail.ok)
        self.assertEqual(s_fail.status, "needs_agent")
        self.assertEqual(s_fail.reason, "INPUT_NOT_ACCEPTED")
        self.assertEqual(phone_fail.current_ime, SOGOU_IME)

    def test_doubao_voice_switch_and_handoff_failures_never_blind_tap(self) -> None:
        # 1. Doubao voice -> text -> send
        db_voice = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.larus.nova" text="按住说话" bounds="[155,2065][803,2200]" />
          <node class="android.widget.ImageView" package="com.larus.nova" content-desc="文本输入" bounds="[803,2108][925,2206]" />
        </hierarchy>"""
        db_text = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.larus.nova" text="发消息..." bounds="[155,2065][803,2200]" />
          <node class="android.widget.ImageView" package="com.larus.nova" content-desc="语音输入" bounds="[803,2108][925,2206]" />
        </hierarchy>"""
        db_typed = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.larus.nova" text="你好豆包" bounds="[155,2065][803,2200]" />
          <node class="android.widget.ImageView" package="com.larus.nova" content-desc="发送" bounds="[898,2055][1047,2206]" />
        </hierarchy>"""
        phone_db = ScriptedPhoneRunner(
            [db_voice, db_text, db_typed],
            foreground="com.larus.nova/com.larus.home.impl.MainActivity",
        )
        adb_db = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_db)
        res_db = send_prompt(adb_db, "你好豆包", app="auto", sleep_fn=lambda _: None)
        self.assertTrue(res_db.ok)
        self.assertEqual(res_db.app, "doubao")
        # Tapped (864, 2157) once to switch to text, then (479, 2132) EditText, then (972, 2130) Send!
        self.assertEqual(phone_db.taps, [(864, 2157), (479, 2132), (972, 2130)])
        self.assertEqual(phone_db.current_ime, SOGOU_IME)

        # 2. Missing Send button -> NO blind coordinate tap, immediate SogouIME restore
        no_send_typed = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.larus.nova" text="你好豆包" bounds="[155,2065][803,2200]" />
        </hierarchy>"""
        phone_nosend = ScriptedPhoneRunner(
            [db_text, no_send_typed],
            foreground="com.larus.nova/com.larus.home.impl.MainActivity",
        )
        adb_nosend = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_nosend)
        res_nosend = send_prompt(adb_nosend, "你好豆包", app="doubao", sleep_fn=lambda _: None)
        self.assertFalse(res_nosend.ok)
        self.assertEqual(res_nosend.reason, "SEND_BUTTON_NOT_FOUND")
        self.assertEqual(len(phone_nosend.taps), 1)  # Only tapped EditText; never blind-tapped bottom-right!
        self.assertEqual(phone_nosend.current_ime, SOGOU_IME)

        # 3. Wrong foreground app (`app="qwen"` when Doubao is open)
        res_wrong = send_prompt(adb_nosend, "你好", app="qwen", sleep_fn=lambda _: None)
        self.assertFalse(res_wrong.ok)
        self.assertEqual(res_wrong.reason, "WRONG_FOREGROUND_APP")

        # 4. Screen asleep without --wake
        phone_asleep = ScriptedPhoneRunner([db_text], wakefulness="Asleep")
        adb_asleep = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_asleep)
        res_asleep = send_prompt(adb_asleep, "你好", sleep_fn=lambda _: None)
        self.assertEqual(res_asleep.reason, "SCREEN_ASLEEP")

        # 5. Privacy screen suppresses diagnostic screenshot too
        sidebar_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.larus.nova" text="资料库" bounds="[60,500][400,560]" />
          <node class="android.widget.TextView" package="com.larus.nova" text="新工作任务" bounds="[60,600][400,660]" />
        </hierarchy>"""
        phone_priv = ScriptedPhoneRunner([sidebar_xml], foreground="com.larus.nova/com.larus.home.impl.MainActivity")
        adb_priv = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_priv)
        with tempfile.TemporaryDirectory() as tmp:
            diag = Path(tmp) / "diag.png"
            out = Path(tmp) / "out.png"
            c_priv = auto_chat(adb_priv, "你好", out_path=out, diag_out_path=diag, sleep_fn=lambda _: None)
            self.assertEqual((c_priv.status, c_priv.reason), ("blocked", "PRIVACY_SCREEN_BLOCKED"))
            self.assertIsNone(c_priv.diagnostic_screenshot)
            self.assertFalse(diag.exists())

    def test_cli_offline_shot_and_invalid_prompt_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_p = Path(tmp) / "raw.png"
            clean_p = Path(tmp) / "clean.png"
            make_synthetic_phone_image(with_adb_bar=True).save(raw_p)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["shot", "--crop-file", str(raw_p), "--out", str(clean_p), "--mode", "auto"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["detected_ime_bar"])
            self.assertEqual(payload["output_size"], [1080, 2126])

            # Empty prompt file -> exit code 1 with structured JSON error
            empty_prompt = Path(tmp) / "empty.txt"
            empty_prompt.write_text("   \n", encoding="utf-8")
            buf_err = io.StringIO()
            with contextlib.redirect_stdout(buf_err):
                rc_err = cli_main(["send", "--prompt-file", str(empty_prompt), "--adb-bin", "/bin/ls"])
            self.assertEqual(rc_err, 1)
            err_payload = json.loads(buf_err.getvalue())
            self.assertFalse(err_payload["ok"])
            self.assertEqual(err_payload["reason"], "INVALID_ARGUMENT")

    def test_collapsed_placeholder_textview_not_expanding_never_sends_empty_or_fakes_typed_only(self) -> None:
        # Kimi collapsed TextView placeholder + persistent `发送讯息` button when tap fails to expand EditText
        kimi_unexpanded = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.moonshot.kimichat" text="尽管问，带图也行" bounds="[198,2115][893,2179]" />
          <node class="android.widget.ImageView" package="com.moonshot.kimichat" content-desc="发送讯息" bounds="[937,2089][1025,2177]" />
        </hierarchy>"""
        phone_kimi = ScriptedPhoneRunner(
            [kimi_unexpanded, kimi_unexpanded, kimi_unexpanded],
            foreground="com.moonshot.kimichat/com.moonshot.kimichat.MainActivity",
        )
        adb_kimi = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_kimi)

        # 1. click_send=True: MUST NOT tap `发送讯息` (981, 2133) on empty input!
        res_send = send_prompt(adb_kimi, "测试未展开输入框", app="kimi", click_send=True, sleep_fn=lambda _: None)
        self.assertFalse(res_send.ok)
        self.assertEqual(res_send.reason, "INPUT_NOT_ACCEPTED")
        self.assertNotIn((981, 2133), phone_kimi.taps)
        self.assertEqual(phone_kimi.current_ime, SOGOU_IME)

        # 2. click_send=False (--no-click-send): MUST NOT falsely claim `ok=True, status="typed_only"`!
        phone_nosend = ScriptedPhoneRunner(
            [kimi_unexpanded, kimi_unexpanded, kimi_unexpanded],
            foreground="com.moonshot.kimichat/com.moonshot.kimichat.MainActivity",
        )
        adb_nosend = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_nosend)
        res_typed = send_prompt(adb_nosend, "测试未展开输入框", app="kimi", click_send=False, sleep_fn=lambda _: None)
        self.assertFalse(res_typed.ok)
        self.assertEqual(res_typed.reason, "INPUT_NOT_ACCEPTED")
        self.assertEqual(phone_nosend.current_ime, SOGOU_IME)

        # 3. allow_append=True when broadcast fails to change existing text -> INPUT_NOT_ACCEPTED
        unchanged_draft = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="已有前缀：" bounds="[33,2090][900,2190]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,2085][1025,2196]" />
        </hierarchy>"""
        phone_append = ScriptedPhoneRunner([unchanged_draft, unchanged_draft, unchanged_draft])
        adb_append = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_append)
        res_append = send_prompt(adb_append, "补充后半句", app="qwen", allow_append=True, sleep_fn=lambda _: None)
        self.assertFalse(res_append.ok)
        self.assertEqual(res_append.reason, "INPUT_NOT_ACCEPTED")
        self.assertNotIn((969, 2140), phone_append.taps)

    def test_busy_app_and_launcher_foreground_rejected_before_typing(self) -> None:
        # 1. Previous turn still generating (`content-desc="取消"` active) -> APP_BUSY_GENERATING without typing draft!
        busy_xml = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="发消息..." bounds="[33,2090][900,2190]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="取消" bounds="[914,2085][1025,2196]" />
        </hierarchy>"""
        phone_busy = ScriptedPhoneRunner([busy_xml])
        adb_busy = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_busy)
        res_busy = send_prompt(adb_busy, "下一轮问题", app="qwen", sleep_fn=lambda _: None)
        self.assertFalse(res_busy.ok)
        self.assertEqual(res_busy.reason, "APP_BUSY_GENERATING")
        self.assertEqual(len(phone_busy.broadcasts), 0)
        self.assertEqual(len(phone_busy.taps), 0)

        # 2. MIUI home launcher in `app="auto"` mode -> WRONG_FOREGROUND_APP immediately
        phone_home = ScriptedPhoneRunner([busy_xml], foreground="com.miui.home/com.miui.home.launcher.Launcher")
        adb_home = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_home)
        res_home = send_prompt(adb_home, "你好", app="auto", sleep_fn=lambda _: None)
        self.assertFalse(res_home.ok)
        self.assertEqual(res_home.reason, "WRONG_FOREGROUND_APP")
        self.assertEqual(phone_home.xml_idx, 0)

    def test_cli_help_for_root_and_all_subcommands(self) -> None:
        for argv in (
            ["--help"],
            ["devices", "--help"],
            ["inspect", "--help"],
            ["shot", "--help"],
            ["send", "--help"],
            ["wait", "--help"],
            ["chat", "--help"],
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(SystemExit) as ctx:
                    cli_main(argv)
            self.assertEqual(ctx.exception.code, 0, f"--help failed for {argv}")
            self.assertIn("usage:", buf.getvalue())
            if argv[0] == "inspect":
                self.assertIn("~90%", buf.getvalue())

    def test_send_prompt_post_tap_login_modal_blocks_immediately_without_retry_or_typed_only_leak(self) -> None:
        xml_before = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />
        </hierarchy>"""
        # Tapping input pops up an in-app login modal with an empty `请输入手机号` EditText!
        xml_login_popup = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="手机号登录" bounds="[360,620][720,700]" />
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="请输入手机号" bounds="[120,780][960,900]" />
          <node class="android.widget.Button" package="com.aliyun.tongyi" text="获取验证码" bounds="[120,960][960,1080]" />
        </hierarchy>"""

        for click_send in (True, False):
            phone = ScriptedPhoneRunner([xml_before, xml_login_popup, xml_login_popup])
            adb = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone)
            res = send_prompt(adb, "机密提示词不能输进手机号框", app="qwen", click_send=click_send, sleep_fn=lambda _: None)
            self.assertFalse(res.ok)
            self.assertEqual(res.status, "blocked")
            self.assertEqual(res.reason, "AUTH_OR_CAPTCHA_BLOCKED")
            # Must NOT retry-tap the `请输入手机号` EditText (540, 840) or send a 2nd broadcast!
            self.assertEqual(len(phone.taps), 1)
            self.assertNotIn((540, 840), phone.taps)
            self.assertEqual(len(phone.broadcasts), 1)
            self.assertEqual(phone.current_ime, SOGOU_IME)

    def test_send_prompt_input_disappears_not_found_after_typing_or_retry(self) -> None:
        xml_before = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="描述你想要的画面" bounds="[180,2110][820,2180]" />
        </hierarchy>"""
        # Input box vanished on post-type dump even though a `生成` button is visible
        xml_vanished_with_btn = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="创作广场" bounds="[420,120][660,190]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="生成" bounds="[887,2106][1003,2172]" />
        </hierarchy>"""

        # 1. click_send=False (--no-click-send): must NOT falsely report ok=True, status="typed_only"
        p_nosend = ScriptedPhoneRunner([xml_before, xml_vanished_with_btn])
        adb_nosend = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=p_nosend)
        r_nosend = send_prompt(adb_nosend, "测试消失", app="qwen", click_send=False, sleep_fn=lambda _: None)
        self.assertFalse(r_nosend.ok)
        self.assertEqual((r_nosend.status, r_nosend.reason), ("needs_agent", "INPUT_NOT_ACCEPTED"))
        self.assertEqual(p_nosend.current_ime, SOGOU_IME)

        # 2. click_send=True: must NOT tap `生成` (945, 2139) when input box disappeared!
        p_send = ScriptedPhoneRunner([xml_before, xml_vanished_with_btn])
        adb_send = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=p_send)
        r_send = send_prompt(adb_send, "测试消失", app="qwen", click_send=True, sleep_fn=lambda _: None)
        self.assertFalse(r_send.ok)
        self.assertEqual((r_send.status, r_send.reason), ("needs_agent", "INPUT_NOT_ACCEPTED"))
        self.assertNotIn((945, 2139), p_send.taps)
        self.assertEqual(p_send.current_ime, SOGOU_IME)

        # 3. Input empty on 1st dump (triggers retry), then disappears (`retry_kind == "not_found"`) on 2nd dump
        xml_empty_edit = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="发消息..." bounds="[33,2090][900,2190]" />
        </hierarchy>"""
        for click_send in (False, True):
            p_retry = ScriptedPhoneRunner([xml_before, xml_empty_edit, xml_vanished_with_btn])
            adb_retry = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=p_retry)
            r_retry = send_prompt(adb_retry, "重试后消失", app="qwen", click_send=click_send, sleep_fn=lambda _: None)
            self.assertFalse(r_retry.ok)
            self.assertEqual((r_retry.status, r_retry.reason), ("needs_agent", "INPUT_NOT_ACCEPTED"))
            self.assertNotIn((945, 2139), p_retry.taps)
            self.assertEqual(p_retry.current_ime, SOGOU_IME)

    def test_cli_wait_wakes_before_foreground_resolution_and_rejects_system_or_wrong_app(self) -> None:
        xml_done = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="提问内容" bounds="[441,261][1047,391]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="已完成的回答正文。" bounds="[33,562][1047,706]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[320,760][400,820]" />
        </hierarchy>"""

        state = {
            "wake": "Asleep",
            "locked": True,
            "focus": "com.android.systemui/com.android.systemui.statusbar.phone.StatusBar",
        }

        def asleep_then_qwen_runner(cmd, **kwargs):
            if cmd[1:] == ["devices", "-l"]:
                out = "List of devices attached\n192.0.2.10:40001 device product:umi model:Mi_10 device:umi transport_id:2\n"
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            rest = cmd[3:]
            if rest[:3] == ["shell", "input", "swipe"]:
                state["locked"] = False
                state["focus"] = "com.aliyun.tongyi/com.ucpro.MainActivity"
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if len(rest) == 2 and rest[0] == "shell":
                sh = rest[1]
                if "KEYCODE_WAKEUP" in sh:
                    state["wake"] = "Awake"
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "dumpsys power" in sh:
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"  mWakefulness={state['wake']}\n", stderr="")
                if "dumpsys window policy" in sh:
                    flag = "true" if state["locked"] else "false"
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"  showingAndNotOccluded={flag}\n", stderr="")
                if "dumpsys window" in sh:
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"  mCurrentFocus=Window{{1 u0 {state['focus']}}}\n", stderr="")
                if "uiautomator dump" in sh:
                    return subprocess.CompletedProcess(cmd, 0, stdout=xml_done, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch("droid_hands.adb.subprocess.run", side_effect=asleep_then_qwen_runner), mock.patch(
            "droid_hands.adb.time.sleep", lambda _: None
        ), mock.patch("droid_hands.completion.time.sleep", lambda _: None):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "wait",
                        "--wake",
                        "--prompt",
                        "提问内容",
                        "--initial-sleep",
                        "0",
                        "--poll-interval",
                        "0.01",
                        "--timeout",
                        "5",
                        "--adb-bin",
                        "/bin/ls",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["app"], "qwen")
            self.assertEqual(payload["package"], "com.aliyun.tongyi")

            # Now test `wait` on MIUI Home launcher -> exit code 2, WRONG_FOREGROUND_APP, polls == 0
            state["focus"] = "com.miui.home/com.miui.home.launcher.Launcher"
            buf_home = io.StringIO()
            with contextlib.redirect_stdout(buf_home):
                rc_home = cli_main(["wait", "--initial-sleep", "0", "--adb-bin", "/bin/ls"])
            self.assertEqual(rc_home, 2)
            p_home = json.loads(buf_home.getvalue())
            self.assertFalse(p_home["ok"])
            self.assertEqual((p_home["status"], p_home["reason"], p_home["polls"]), ("needs_agent", "WRONG_FOREGROUND_APP", 0))

            # Now test `wait --app qwen` while Doubao is foreground -> exit code 2, WRONG_FOREGROUND_APP
            state["focus"] = "com.larus.nova/com.larus.home.impl.MainActivity"
            buf_mismatch = io.StringIO()
            with contextlib.redirect_stdout(buf_mismatch):
                rc_mm = cli_main(["wait", "--app", "qwen", "--initial-sleep", "0", "--adb-bin", "/bin/ls"])
            self.assertEqual(rc_mm, 2)
            p_mm = json.loads(buf_mismatch.getvalue())
            self.assertEqual((p_mm["status"], p_mm["reason"], p_mm["polls"]), ("needs_agent", "WRONG_FOREGROUND_APP", 0))

            # NotificationShade open -> exit code 2, NOTIFICATION_SHADE_OPEN
            state["focus"] = "NotificationShade"
            buf_shade = io.StringIO()
            with contextlib.redirect_stdout(buf_shade):
                rc_sh = cli_main(["wait", "--initial-sleep", "0", "--adb-bin", "/bin/ls"])
            self.assertEqual(rc_sh, 2)
            p_sh = json.loads(buf_shade.getvalue())
            self.assertEqual((p_sh["status"], p_sh["reason"], p_sh["polls"]), ("needs_agent", "NOTIFICATION_SHADE_OPEN", 0))

    def test_auto_chat_dismisses_sogou_keyboard_or_returns_needs_agent_if_stuck(self) -> None:
        xml_home = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="我是千问" bounds="[66,689][306,776]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />
        </hierarchy>"""
        xml_typed = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="你好千问" bounds="[33,2090][900,2190]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,2085][1025,2196]" />
        </hierarchy>"""
        xml_reply = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="你好千问" bounds="[441,261][1047,391]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="你好！有什么我可以帮你的？" bounds="[33,562][1047,706]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[320,760][400,820]" />
        </hierarchy>"""

        for stuck in (False, True):
            base_phone = ScriptedPhoneRunner([xml_home, xml_typed, xml_reply, xml_reply])
            kb_state = {"shown": False, "back_count": 0}

            def runner_with_ime(cmd, **kwargs):
                rest = cmd[3:]
                if rest[:3] == ["shell", "ime", "set"] and rest[3] == SOGOU_IME and base_phone.sent_tapped:
                    # Simulate EditText keeping focus when SogouIME is restored -> Sogou keyboard pops up!
                    kb_state["shown"] = True
                if rest[:3] == ["shell", "input", "keyevent"] and rest[3] == "KEYCODE_BACK":
                    kb_state["back_count"] += 1
                    if not stuck:
                        kb_state["shown"] = False
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if len(rest) == 2 and rest[0] == "shell" and "dumpsys input_method" in rest[1]:
                    flag = "true" if kb_state["shown"] else "false"
                    out = (
                        f"  mCurMethodId={base_phone.current_ime}\n"
                        f"  mInputShown={flag}\n"
                        f"Input method service state:\n  mWindowVisible={flag} mIsInputViewShown={flag}\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
                return base_phone(cmd, **kwargs)

            adb = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=runner_with_ime)
            clock = FakeClock()
            with tempfile.TemporaryDirectory() as tmp:
                out_png = Path(tmp) / "out.png"
                res = auto_chat(adb, "你好千问", out_path=out_png, sleep_fn=clock.sleep, clock_fn=clock)
                if not stuck:
                    self.assertTrue(res.ok)
                    self.assertFalse(kb_state["shown"])
                    self.assertEqual(kb_state["back_count"], 1)
                    self.assertTrue(out_png.is_file())
                else:
                    self.assertFalse(res.ok)
                    self.assertEqual((res.status, res.reason), ("needs_agent", "IME_KEYBOARD_OCCLUDING"))
                    self.assertFalse(out_png.exists())

    def test_send_prompt_rejects_vanished_input_bottom_textview_and_prefilled_unrelated_edit(self) -> None:
        xml_before = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="描述你想要的画面" bounds="[180,2110][820,2180]" />
        </hierarchy>"""
        # Input vanished after tap, leaving a static bottom disclaimer TextView in y=2010..2230 + "生成" button
        xml_vanished_bottom_tv = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="内容由千问大模型生成，仅供参考" bounds="[180,2030][900,2075]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="生成" bounds="[887,2106][1003,2172]" />
        </hierarchy>"""
        for click_send in (False, True):
            phone = ScriptedPhoneRunner([xml_before, xml_vanished_bottom_tv])
            adb = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone)
            res = send_prompt(adb, "画一只橘猫", app="qwen", click_send=click_send, sleep_fn=lambda _: None)
            self.assertFalse(res.ok)
            self.assertEqual((res.status, res.reason), ("needs_agent", "INPUT_NOT_ACCEPTED"))
            self.assertNotIn((945, 2139), phone.taps)
            self.assertEqual(phone.current_ime, SOGOU_IME)

        # Unrecognized modal pops up with a pre-filled unrelated EditText -> must NOT fake typed_only or retry-append!
        xml_prefilled_modal = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="绑定联系方式" bounds="[360,620][720,700]" />
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="13800138000" bounds="[120,780][960,900]" />
        </hierarchy>"""
        phone_modal = ScriptedPhoneRunner([xml_before, xml_prefilled_modal, xml_prefilled_modal])
        adb_modal = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone_modal)
        res_modal = send_prompt(adb_modal, "画一只橘猫", app="qwen", click_send=False, sleep_fn=lambda _: None)
        self.assertFalse(res_modal.ok)
        self.assertEqual((res_modal.status, res_modal.reason), ("needs_agent", "INPUT_NOT_ACCEPTED"))
        self.assertEqual(len(phone_modal.taps), 1)
        self.assertNotIn((540, 840), phone_modal.taps)
        self.assertEqual(len(phone_modal.broadcasts), 1)
        self.assertEqual(phone_modal.current_ime, SOGOU_IME)

    def test_generic_profile_foreign_floating_window_blocked_and_missing_prompt_file_json(self) -> None:
        # 1. 3rd-party chat app (resolved via app="auto" -> GENERIC_PROFILE) with a WeChat floating mini-window EditText
        yuanbao_with_wechat_float = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.tencent.hunyuan.app.chat" text="发消息..." bounds="[150,2110][820,2180]" />
          <node class="android.widget.EditText" package="com.tencent.mm" text="" focused="true" bounds="[120,600][960,700]" />
        </hierarchy>"""
        phone = ScriptedPhoneRunner(
            [yuanbao_with_wechat_float],
            foreground="com.tencent.hunyuan.app.chat/.MainActivity",
        )
        adb = AdbClient(serial="192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=phone)
        res = send_prompt(adb, "不该发进微信的提示词", app="auto", click_send=False, sleep_fn=lambda _: None)
        self.assertFalse(res.ok)
        self.assertEqual((res.status, res.reason, res.package), ("needs_agent", "WRONG_FOREGROUND_APP", "com.tencent.mm"))
        self.assertEqual(phone.taps, [])
        self.assertEqual(phone.broadcasts, [])

        # 2. Missing --prompt-file returns structured JSON (exit code 1) instead of uncaught FileNotFoundError
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["send", "--prompt-file", "/nonexistent/droid_hands_missing_prompt.txt", "--adb-bin", "/bin/ls"])
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
