import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image

from droid_hands.adb import ADB_IME, SOGOU_IME, AdbClient, DeviceStateSnapshot
from droid_hands.agent_client import AgentError, DroidAgentClient, parse_agent_nodes
from droid_hands.apps import QWEN_PROFILE
from droid_hands.chat import send_prompt
from droid_hands.screenshot import STANDARD_HEIGHT, STANDARD_WIDTH, capture_clean
from droid_hands.xml_ui import UiNode


def _make_blank_qwen_nodes(input_text="向千问提问", with_send=False, send_enabled=True):
    nodes = [
        UiNode(
            cls="android.widget.EditText",
            package="com.aliyun.tongyi",
            resource_id="com.aliyun.tongyi:id/input",
            text=input_text,
            desc="",
            bounds=(80, 2060, 880, 2180),
            clickable=True,
            enabled=True,
            focused=True,
        )
    ]
    if with_send:
        nodes.append(
            UiNode(
                cls="android.widget.ImageView",
                package="com.aliyun.tongyi",
                resource_id="com.aliyun.tongyi:id/send",
                text="",
                desc="发送消息",
                bounds=(920, 2060, 1040, 2180),
                clickable=True,
                enabled=send_enabled,
            )
        )
    return nodes


class FakeAgent:
    def __init__(self, *, set_text_enables_send=True, fail_set_text=False):
        self.is_connected = True
        self.set_text_enables_send = set_text_enables_send
        self.fail_set_text = fail_set_text
        self.calls = []
        self.nodes_seq = []
        self.screenshots = []
        self.ime_visible = False

    def device_state(self):
        self.calls.append(("device_state",))
        return {
            "ok": True,
            "wakefulness": "Awake",
            "interactive": True,
            "locked": False,
            "foreground_package": "com.aliyun.tongyi",
            "notification_shade_open": False,
            "ime_visible": self.ime_visible,
        }

    def dump_nodes(self, **kw):
        self.calls.append(("dump_nodes", kw))
        if self.nodes_seq:
            return self.nodes_seq.pop(0)
        return _make_blank_qwen_nodes()

    def set_text(self, text, bounds=None, include_tree=True):
        self.calls.append(("set_text", text, bounds))
        if self.fail_set_text:
            raise AgentError("SET_TEXT_FAIL", "boom")
        if not text:
            return True, "", _make_blank_qwen_nodes(), {"ok": True}
        nodes = _make_blank_qwen_nodes(
            input_text=text,
            with_send=self.set_text_enables_send,
            send_enabled=self.set_text_enables_send,
        )
        return True, text, nodes, {"ok": True}

    def tap(self, x, y):
        self.calls.append(("tap", x, y))

    def drag(self, x1, y1, x2, y2, **kw):
        self.calls.append(("drag", x1, y1, x2, y2, kw))
        return {"ok": True}

    def key(self, keycode):
        self.calls.append(("key", keycode))

    def screenshot_image(self, **kw):
        self.calls.append(("screenshot_image", kw))
        return self.screenshots.pop(0)

    def arm_watchdog(self, restore_ime, timeout_ms=3000):
        self.calls.append(("arm_watchdog", restore_ime, timeout_ms))
        return True

    def disarm_watchdog(self):
        self.calls.append(("disarm_watchdog",))

    def close(self):
        self.is_connected = False


class AgentPhase1Tests(unittest.TestCase):
    def test_parse_agent_nodes_decodes_flags(self):
        raw = [
            ["android.widget.EditText", "com.aliyun.tongyi", "id/et", "你好", "输入框", [10, 20, 300, 100], 1 | 2 | 4 | 32]
        ]
        nodes = parse_agent_nodes(raw)
        self.assertEqual(len(nodes), 1)
        n = nodes[0]
        self.assertEqual(n.text, "你好")
        self.assertEqual(n.bounds, (10, 20, 300, 100))
        self.assertTrue(n.clickable and n.enabled and n.focused and n.selected)
        self.assertFalse(n.scrollable or n.password or n.checked)

    def test_adb_client_watchdog_and_agent_delegation(self):
        cmds = []

        def fake_runner(cmd, **kw):
            cmds.append(cmd)
            return SimpleNamespace(returncode=0, stdout="Input method set\n", stderr="")

        agent = FakeAgent()
        adb = AdbClient(serial="dev-1", adb_bin="adb", runner=fake_runner, use_agent=False, agent=agent)
        st = adb.get_device_state()
        self.assertEqual(st.foreground_package, "com.aliyun.tongyi")
        self.assertEqual(cmds, [])  # Served entirely by agent without subprocess!

        adb.tap(100, 200)
        adb.swipe(540, 1660, 540, 760, duration_ms=650, zero_velocity=True)
        adb.keyevent("KEYCODE_BACK")
        self.assertIn(("tap", 100, 200), agent.calls)
        self.assertIn(("key", 4), agent.calls)
        drag_calls = [c for c in agent.calls if c[0] == "drag"]
        self.assertEqual(drag_calls[0][5]["hold_ms"], 55)

        with adb.adb_ime_session():
            pass
        self.assertIn(("arm_watchdog", SOGOU_IME, 3000), agent.calls)
        self.assertIn(("disarm_watchdog",), agent.calls)

    def test_adb_client_transparent_fallback_on_agent_error(self):
        cmds = []

        def fake_runner(cmd, **kw):
            cmds.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        agent = MagicMock()
        agent.is_connected = True
        agent.tap.side_effect = AgentError("EOF", "dropped")
        adb = AdbClient(serial="dev-1", adb_bin="adb", runner=fake_runner, use_agent=False, agent=agent)
        adb.tap(10, 20)
        self.assertEqual(len(cmds), 1)
        self.assertIn("tap", cmds[0])

    def test_send_prompt_zero_ime_switch_fast_path(self):
        ime_switches = []

        def fake_runner(cmd, **kw):
            ime_switches.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        agent = FakeAgent(set_text_enables_send=True)
        adb = AdbClient(serial="dev-1", adb_bin="adb", runner=fake_runner, use_agent=False, agent=agent)
        res = send_prompt(adb, "你好千问", app="qwen", sleep_fn=lambda _: None)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.reason, "PROMPT_SENT")
        # Zero ADB subprocesses / zero IME switches!
        self.assertEqual(ime_switches, [])
        self.assertTrue(any(c[0] == "set_text" and c[1] == "你好千问" for c in agent.calls))
        self.assertTrue(any(c[0] == "tap" for c in agent.calls))

    def test_send_prompt_falls_back_to_adb_ime_when_send_not_enabled(self):
        cmds = []

        def fake_runner(cmd, **kw):
            cmds.append(cmd)
            joined = " ".join(cmd)
            if "ADB_INPUT_B64" in joined:
                return SimpleNamespace(returncode=0, stdout="Broadcast completed: result=0\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="Input method set\n", stderr="")

        agent = FakeAgent(set_text_enables_send=False)
        agent.nodes_seq = [
            _make_blank_qwen_nodes(),
            _make_blank_qwen_nodes(input_text="测试回退", with_send=True, send_enabled=True),
        ]
        adb = AdbClient(serial="dev-1", adb_bin="adb", runner=fake_runner, use_agent=False, agent=agent)
        res = send_prompt(adb, "测试回退", app="qwen", sleep_fn=lambda _: None)
        self.assertTrue(res.ok, res.message)
        # Confirmed cleared box via set_text("") then fell back to AdbIME broadcast
        self.assertIn(("set_text", "", (80, 2060, 880, 2180)), agent.calls)
        self.assertTrue(any("ADB_INPUT_B64" in " ".join(c) for c in cmds))
        self.assertTrue(any(SOGOU_IME in " ".join(c) for c in cmds))

    def test_capture_clean_uses_zero_screenshot_scroll_top_and_hash_dedup(self):
        im1 = Image.new("RGB", (STANDARD_WIDTH, STANDARD_HEIGHT), (250, 250, 250))
        agent = FakeAgent()
        # Two dump_nodes calls for scroll_to_top (reaches top immediately when identical)
        top_nodes = [
            UiNode("android.widget.TextView", "com.aliyun.tongyi", "", "第一段回复内容", "", (60, 320, 900, 420)),
        ]
        agent.nodes_seq = [top_nodes, top_nodes]
        agent.screenshots = [
            (im1, "hash_page_1", False, {"ok": True}),
            (None, "hash_page_1", True, {"ok": True, "unchanged": True}),
        ]
        adb = AdbClient(serial="dev-1", adb_bin="adb", runner=MagicMock(), use_agent=False, agent=agent)
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "shot.png"
            arts = capture_clean(
                adb,
                out,
                known_nodes=top_nodes,
                foreground_pkg="com.aliyun.tongyi",
                scroll_pages=2,
                scroll_to_top=True,
                sleep_fn=lambda _: None,
            )
            # Page 2 returned unchanged=True -> stopped at 1 page with 0 bytes transferred!
            self.assertEqual(len(arts), 1)
            self.assertTrue(Path(arts[0].path).is_file())
            self.assertEqual(arts[0].crop.output_size, (1080, 2222))
            shot_calls = [c for c in agent.calls if c[0] == "screenshot_image"]
            self.assertEqual(len(shot_calls), 2)
            self.assertEqual(shot_calls[1][1]["prev_hash"], "hash_page_1")

    def test_kimi_generating_placeholder_not_counted_as_reply(self):
        from droid_hands.apps import KIMI_PROFILE
        from droid_hands.completion import _analyze_turn_state

        prompt = "请用大约180字分3点介绍丹宁克鲁格效应在自我评估中的表现。"
        nodes = [
            UiNode("android.widget.TextView", "com.moonshot.kimichat", "", prompt, "", (198, 321, 1003, 465)),
            UiNode("android.widget.EditText", "com.moonshot.kimichat", "", "", "", (198, 2081, 783, 2213)),
            UiNode("android.widget.TextView", "com.moonshot.kimichat", "", "随时发消息…", "", (198, 2115, 783, 2179)),
            UiNode("android.widget.TextView", "com.moonshot.kimichat", "", "任意轮换占位文案…", "", (198, 2115, 783, 2179)),
        ]
        _, novel, is_busy, _, has_done, _, has_reply = _analyze_turn_state(
            nodes, profile=KIMI_PROFILE, prompt=prompt, expected_pkg=KIMI_PROFILE.package
        )
        self.assertEqual(novel, [])
        self.assertFalse(has_done)
        self.assertFalse(has_reply)


if __name__ == "__main__":
    unittest.main()
