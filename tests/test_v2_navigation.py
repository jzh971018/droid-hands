import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from droid_hands import (
    ActionResult, AdbError, DeviceStateSnapshot, QWEN_PROFILE, SOGOU_IME, build_ui_digest,
    parse_ui_nodes, perform_agent_action,
)
from droid_hands.__main__ import main


# Deliberately unordered. The two controls at (100, 700) differ only in area.
MENU = """<hierarchy>
 <node text="快速模式" content-desc="模式" bounds="[100,700][200,740]" />
 <node text="顶部模式" content-desc="模式" bounds="[20,200][200,250]" />
 <node text="快速模式" content-desc="模式" bounds="[100,700][280,760]" />
 <node text="快速模式" content-desc="模式" bounds="[20,700][50,740]" />
 <node text="快速模式" content-desc="模式" enabled="false" bounds="[0,700][50,740]" />
 <node text="快速模式" content-desc="模式" bounds="[0,700][0,700]" />
</hierarchy>"""
COMPOSER = """<hierarchy>
 <node class="android.widget.TextView" text="快速" selected="true" checked="true" clickable="true"
       bounds="[240,109][340,200]" />
 <node class="android.widget.EditText" text="发消息..." bounds="[200,2010][800,2150]" />
</hierarchy>"""
EMPTY = "<hierarchy/>"


class ActionPhone:
    serial = "offline-fixture"

    def __init__(self, *dumps):
        self.state = DeviceStateSnapshot("Awake", False, False, QWEN_PROFILE.package, ".Chat")
        self.dumps = iter(dumps)
        self.events = []

    def get_device_state(self, include_ime=False):
        self.events.append(("state", include_ime))
        return replace(self.state, current_ime=SOGOU_IME if include_ime else None)

    def launch_app(self, package):
        self.events.append(("launch", package))
        self.state = replace(self.state, foreground_package=package, foreground_activity=".Launched")

    def dump_ui_xml(self):
        self.events.append("dump")
        xml = next(self.dumps)
        if isinstance(xml, Exception):
            raise xml
        return xml

    def tap(self, x, y):
        self.events.append(("tap", x, y))

    def keyevent(self, key):
        self.events.append(("key", key))

    def swipe(self, *coords, duration_ms):
        self.events.append(("swipe", coords, duration_ms))

    def dismiss_soft_keyboard_if_shown(self, sleep_fn):
        self.events.append("dismiss")

    def wake_and_dismiss_lockscreen(self, sleep_fn):
        self.events.append("wake")
        self.state = replace(self.state, wakefulness="Awake")


def act(phone, **options):
    return perform_agent_action(phone, sleep_fn=lambda delay: phone.events.append(("sleep", delay)), **options)


def cli(phone, args):
    output = io.StringIO()
    with patch("droid_hands.__main__.AdbClient.connect", return_value=phone), contextlib.redirect_stdout(output):
        rc = main(args + ["--adb-bin", "/bin/ls"])
    return rc, json.loads(output.getvalue())


class TestAgentNavigation(unittest.TestCase):
    def test_invalid_combinations_are_rejected_before_touching_device(self):
        for options in ({}, {"tap_text": "x", "tap_desc": "y"}, {"tap_xy": (1, 2), "key_back": True},
                        {"swipe_coords": (0, 0, 2, 2), "tap_desc": "x"},
                        {"launch": "auto"}, {"launch": "GENERIC"}, {"launch": "com.x;whoami"},
                        {"tap_xy": (-1, 100)}, {"tap_xy": (1081, 0)}, {"tap_xy": (1080, 2341)},
                        {"tap_text": ""}):
            phone = ActionPhone()
            with self.subTest(options=options), self.assertRaises(ValueError):
                act(phone, **options)
            self.assertEqual(phone.events, [])

    def test_preflight_stops_for_asleep_or_locked_including_after_wake(self):
        for awake, locked, wake, reason in (("Asleep", False, False, "SCREEN_ASLEEP"),
                                             ("Awake", True, False, "DEVICE_LOCKED"),
                                             ("Dozing", True, True, "DEVICE_LOCKED")):
            phone = ActionPhone()
            phone.state = replace(phone.state, wakefulness=awake, locked=locked)
            res = act(phone, launch="kimi", tap_xy=(1, 1), wake=wake)
            self.assertEqual((res.ok, res.status, res.reason), (False, "needs_agent", reason))
            self.assertEqual(phone.events, [("state", False), "wake", ("state", False)] if wake else [("state", False)])

    def test_wake_only_refreshes_state_and_inspects(self):
        phone = ActionPhone(COMPOSER)
        phone.state = replace(phone.state, wakefulness="Asleep")
        res = act(phone, wake=True)
        self.assertTrue(res.ok)
        self.assertEqual(res.wakefulness, "Awake")
        self.assertEqual(phone.events, [("state", False), "wake", ("state", False), ("state", True), "dump"])

    def test_launch_by_alias_or_package_and_skip_if_already_active(self):
        for name, expected, launched in (("QwEn", QWEN_PROFILE.package, False),
                                         ("KiMi", "com.moonshot.kimichat", True),
                                         ("com.example.chat", "com.example.chat", True)):
            phone = ActionPhone(EMPTY)
            res = act(phone, launch=name)
            self.assertIsInstance(res, ActionResult)
            self.assertEqual((res.ok, res.status, res.reason), (True, "acted", "ACTION_COMPLETED"))
            self.assertEqual(res.foreground_package, expected)
            self.assertEqual(("launch", expected) in phone.events, launched)
            self.assertEqual(("sleep", 2.2) in phone.events, launched)
            self.assertEqual(res.current_ime, SOGOU_IME)

    def test_tap_desc_filter_order_and_post_action_inspection(self):
        phone = ActionPhone(MENU, COMPOSER)
        res = act(phone, tap_desc="模式", y_min=720, y_max=730, match_index=1,
                  dismiss_keyboard=True, max_items=2, settle_sec=0.1)
        self.assertEqual(phone.events, [("state", False), "dismiss", "dump", ("tap", 190, 730),
                                       ("sleep", 0.1), ("state", True), "dump"])
        self.assertEqual(res.readiness, {"ready_to_send": True, "input_kind": "input", "input_empty": True,
                                         "busy": False, "has_conversation": False})
        self.assertEqual(res.foreground_activity, ".Chat")
        self.assertFalse(res.notification_shade_open)
        tab, composer = res.ui_digest
        self.assertTrue(all(tab[k] is True for k in ("selected", "clickable", "checked")))
        self.assertTrue(all(k not in composer for k in ("selected", "clickable", "checked")))
        self.assertEqual(res.detected_app, "qwen")
        self.assertEqual(res.to_dict()["ui_digest"], res.ui_digest)

    def test_text_desc_matching_is_exact_unless_text_contains(self):
        for options, center in (({"tap_text": "顶部模式"}, (110, 225)),
                                ({"tap_text": "顶部"}, None),
                                ({"tap_text": "顶部", "text_contains": True}, (110, 225)),
                                ({"tap_desc": "模", "text_contains": True}, None),
                                ({"tap_text": "快速模式", "match_index": -1}, None),
                                ({"tap_text": "快速模式", "match_index": 3}, None)):
            with self.subTest(options=options):
                phone = ActionPhone(MENU)
                res = act(phone, inspect_after=False, **options)
                if center is None:
                    self.assertEqual((res.ok, res.status, res.reason), (False, "needs_agent", "TARGET_NOT_FOUND"))
                    self.assertTrue(res.ui_digest)
                    self.assertFalse(res.readiness["ready_to_send"])
                    self.assertEqual(phone.events, [("state", False), "dump"])
                else:
                    self.assertTrue(res.ok)
                    self.assertIn(("tap", *center), phone.events)
                    self.assertEqual(phone.events.count("dump"), 1)
                    self.assertEqual(res.ui_phase, "before_action")
                    self.assertIsNotNone(res.readiness)

    def test_payment_and_auth_block_both_selector_and_coordinate_taps(self):
        # The queue hint and a matching target must not mask the credential prompt.
        for label, reason in (("立即支付", "PAYMENT_BLOCKED"), ("请输入验证码", "AUTH_OR_CAPTCHA_BLOCKED")):
            xml = MENU.replace("</hierarchy>", f'<node text="操作太频繁" bounds="[100,400][800,450]" />'
                                              f'<node text="{label}" bounds="[100,500][800,580]" /></hierarchy>')
            for options in ({"tap_xy": (1080, 2340)}, {"tap_desc": "模式"}, {"tap_text": "顶部模式"}):
                with self.subTest(label=label, options=options):
                    phone = ActionPhone(xml)
                    res = act(phone, **options)
                    self.assertEqual((res.ok, res.status, res.reason), (False, "blocked", reason))
                    self.assertEqual(res.to_dict()["blocker"]["reason"], reason)
                    self.assertTrue(res.ui_digest)
                    self.assertIn("readiness", res.to_dict())
                    self.assertEqual(phone.events, [("state", False), "dump"])

    def test_back_swipe_and_dismiss_only(self):
        for options, event in (({"key_back": True}, ("key", "KEYCODE_BACK")),
                               ({"swipe_coords": (10, 20, 30, 40), "swipe_duration_ms": 176},
                                ("swipe", (10, 20, 30, 40), 176)),
                               ({"dismiss_keyboard": True}, "dismiss")):
            phone = ActionPhone()
            res = act(phone, inspect_after=False, **options)
            self.assertTrue(res.ok)
            self.assertIn(event, phone.events)
            self.assertNotIn("dump", phone.events)

    def test_explicit_coordinate_fallback_and_unavailable_xml(self):
        error = AdbError("UI_DUMP_IDLE_BUSY", "Animation")
        phone = ActionPhone(error)
        res = act(phone, tap_text="快速", inspect_after=False)
        self.assertEqual(res.reason, "UI_DUMP_UNAVAILABLE")
        self.assertEqual(phone.events, [("state", False), "dump"])
        phone = ActionPhone(error, error)
        res = act(phone, tap_xy=(1080, 2340))
        self.assertEqual(phone.events.count(("tap", 1080, 2340)), 1)
        self.assertTrue(res.ok)
        self.assertEqual(res.dump_warning, "Animation")
        self.assertIsNone(res.readiness)
        phone = ActionPhone(error)
        phone.state = replace(phone.state, foreground_package="com.unionpay")
        self.assertEqual(act(phone, tap_xy=(2, 2)).reason, "PAYMENT_BLOCKED")
        self.assertNotIn(("tap", 2, 2), phone.events)

    def test_cli_launch_tap_and_post_action_blocker(self):
        xml = '<hierarchy><node text="请先登录" bounds="[20,400][200,450]" /></hierarchy>'
        phone = ActionPhone(MENU, xml)
        rc, data = cli(phone, ["act", "--launch", "kimi", "--launch-wait", "0", "--dismiss-keyboard",
                               "--tap-text", "模式", "--contains", "--index", "1", "--y-min", "720",
                               "--y-max", "730", "--settle", "0", "--max-items", "1"])
        self.assertEqual(rc, 0)
        self.assertEqual(data["detected_app"], "kimi")
        self.assertEqual(data["status"], "acted")
        self.assertEqual(data["blocker"]["reason"], "AUTH_OR_CAPTCHA_BLOCKED")
        self.assertEqual(len(data["ui_digest"]), 1)
        self.assertEqual(data["foreground_activity"], ".Launched")
        self.assertIn(("tap", 190, 730), phone.events)
        self.assertLess(phone.events.index("dismiss"), phone.events.index("dump"))

    def test_cli_status_codes_and_remaining_primary_options(self):
        for args, dumps, rc, event in (
            (["--tap-desc", "unknown"], [MENU], 2, None),
            (["--tap", "0", "0"], [MENU], 0, ("tap", 0, 0)),
            (["--swipe", "1", "2", "3", "4", "--duration-ms", "100"], [], 0, ("swipe", (1, 2, 3, 4), 100)),
            (["--back"], [], 0, ("key", "KEYCODE_BACK")),
            (["--wake"], [], 0, None),
            (["--launch", "generic"], [], 1, None),
            (["--tap-desc", "继续"], ['<hierarchy><node text="立即支付" bounds="[1,200][200,250]"/></hierarchy>'],
             3, None),
        ):
            with self.subTest(args=args):
                phone = ActionPhone(*dumps)
                code, payload = cli(phone, ["act", "--no-inspect", "--settle", "0", *args])
                self.assertEqual(code, rc)
                self.assertEqual(payload["ok"], rc == 0)
                if event:
                    self.assertIn(event, phone.events)

    def test_inspect_reports_draft_busy_and_empty_dump_but_no_readiness_on_dump_failure(self):
        draft = "待处理草稿" * 10
        xml = COMPOSER.replace("发消息...", draft).replace("</hierarchy>", '''
          <node content-desc="停止生成" bounds="[901,2050][1010,2170]" />
          <node text="回答内容" bounds="[40,501][860,700]" /></hierarchy>''')
        phone = ActionPhone(xml)
        code, payload = cli(phone, ["inspect"])
        self.assertEqual(code, 0)
        self.assertEqual(phone.events, [("state", True), "dump"])
        self.assertEqual(payload["readiness"], {"ready_to_send": False, "input_kind": "input", "input_empty": False,
                                               "busy": True, "has_conversation": True, "draft_preview": draft[:40]})
        _, payload = cli(ActionPhone(EMPTY), ["inspect"])
        self.assertEqual(payload["readiness"]["input_kind"], "not_found")
        self.assertIsNone(payload["readiness"]["input_empty"])
        _, payload = cli(ActionPhone("invalid"), ["inspect"])
        self.assertIn("dump_warning", payload)
        self.assertNotIn("readiness", payload)

    def test_chinese_digest_with_state_flags_fits_compact_byte_budget(self):
        rows = []
        for i in range(120):
            state = 'selected="true" clickable="true" checked="true"' if i == 2 else ""
            rows.append(f'<node class="android.widget.TextView" text="节点文本_{i}_{"长内容" * 25}" '
                        f'bounds="[20,{100 + i * 15}][900,{112 + i * 15}]" {state}/>')
        digest = build_ui_digest(parse_ui_nodes("<hierarchy>" + "".join(rows) + "</hierarchy>"), max_items=22)
        self.assertEqual(len(digest), 22)
        self.assertLess(len(json.dumps(digest, ensure_ascii=False).encode("utf-8")), 3200)
        self.assertTrue(next(row for row in digest if row.get("selected"))["checked"])

    def test_wait_cli_shares_its_preflight_snapshot_with_completion(self):
        phone = ActionPhone('<hierarchy><node text="操作太频繁" bounds="[40,420][900,520]" /></hierarchy>')
        rc, payload = cli(phone, ["wait", "--initial-sleep", "0"])
        self.assertEqual((rc, payload["reason"], payload["polls"]), (2, "QUEUE_OR_RATE_LIMIT", 1))
        self.assertEqual(phone.events, [("state", False), "dump", ("state", False)])

    def test_doubao_mirrored_and_long_content_desc_truncated_in_digest(self):
        long_reply = "艾宾浩斯遗忘曲线规律详解：" * 40
        long_distinct_desc = "无障碍长描述文本：" * 30
        xml = (
            f'<hierarchy>'
            f'<node class="android.widget.TextView" text="{long_reply}" content-desc="{long_reply}" bounds="[33,400][1047,1200]" />'
            f'<node class="android.view.View" text="" content-desc="{long_distinct_desc}" bounds="[33,1250][1047,1400]" />'
            f'</hierarchy>'
        )
        digest = build_ui_digest(parse_ui_nodes(xml))
        self.assertEqual(len(digest), 2)
        self.assertNotIn("desc", digest[0])
        self.assertTrue(digest[0]["text"].endswith("..."))
        self.assertTrue(digest[1]["desc"].endswith("..."))
        self.assertLess(len(digest[1]["desc"]), 55)
