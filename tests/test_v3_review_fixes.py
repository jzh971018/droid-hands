from __future__ import annotations

from dataclasses import replace
import subprocess
import unittest
from unittest.mock import Mock, call, patch

from droid_hands import (
    ADB_IME,
    DEEPSEEK_PROFILE,
    DOUBAO_PROFILE,
    GENERIC_PROFILE,
    KIMI_PROFILE,
    QWEN_PROFILE,
    SCROLL_DOWN_DURATION_MS,
    SCROLL_DOWN_SWIPE,
    SOGOU_IME,
    AdbClient,
    AdbError,
    BlockerInfo,
    CompletionConfig,
    DeviceStateSnapshot,
    build_ui_digest,
    extract_conversation_texts,
    parse_dnssd_addresses,
    parse_dnssd_browse,
    parse_dnssd_lookup,
    parse_mdns_services,
    parse_ui_nodes,
    perform_agent_action,
    resolve_serial,
    send_prompt,
    summarize_chat_readiness,
    wait_for_completion,
)
from tests.test_chat_orchestration import ScriptedPhoneRunner
from tests.test_completion import FakeClock, SequenceDumpAdb
from tests.test_v2_navigation import ActionPhone, cli


def _resp(stdout: str = "", stderr: str = "", code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, stderr)


class TestV3ReviewFixes(unittest.TestCase):
    def test_dnssd_parsers_and_mdns_conflict_suffixes(self) -> None:
        browse_out = (
            "Browsing for _adb-tls-connect._tcp.local.\n"
            "22:48:08.191  Add        2  15 local.               _adb-tls-connect._tcp. adb-1a2b3c4d-MockID\n"
            "22:48:08.192  Add        2  15 local.               _adb-tls-connect._tcp. adb-1a2b3c4d-MockID (2)\n"
            "22:48:08.195  Rmv        0  15 local.               _adb-tls-connect._tcp. adb-1a2b3c4d-MockID\n"
        )
        self.assertEqual(parse_dnssd_browse(browse_out), ["adb-1a2b3c4d-MockID (2)"])

        lookup_out = (
            "Lookup adb-1a2b3c4d-MockID._adb-tls-connect._tcp.local.\n"
            "22:48:25.208  adb-1a2b3c4d-MockID._adb-tls-connect._tcp.local. can be reached at Android-3.local.:40001 (interface 15)\n"
        )
        self.assertEqual(parse_dnssd_lookup(lookup_out), [("Android-3.local.", 40001)])

        addr_out = (
            "Timestamp     A/R  Flags         IF  Hostname                               Address                                      TTL\n"
            "23:02:11.874  Add  40000002      15  Android-3.local.                       192.0.2.10                               120\n"
        )
        self.assertEqual(parse_dnssd_addresses(addr_out), ["192.0.2.10"])

        mdns_conflict = (
            "adb-1a2b3c4d-MockID (2)\t_adb-tls-connect._tcp.\t192.0.2.10:40001\n"
            "adb-1a2b3c4d-MockID-2\t_adb-tls-connect._tcp\t192.0.2.10:43111\n"
        )
        self.assertEqual(
            parse_mdns_services(mdns_conflict),
            [
                ("adb-1a2b3c4d-MockID (2)", "192.0.2.10:40001", "1a2b3c4d"),
                ("adb-1a2b3c4d-MockID-2", "192.0.2.10:43111", "1a2b3c4d"),
            ],
        )

    def test_dnssd_fallback_when_adb_mdns_cache_empty_and_stale_port_retry(self) -> None:
        # 1. `adb mdns services` returns empty list (real macOS idle cache behavior),
        #    falls back to `dnssd_discover`, tries stale port 39111 first (still offline),
        #    then succeeds on rotated port 40001!
        runner = Mock(
            side_effect=[
                _resp("List of devices attached\n192.0.2.10:39111 offline\n"),
                _resp("List of discovered mdns services\n\n"),
                _resp("failed to connect to 192.0.2.10:39111", code=1),
                _resp("List of devices attached\n192.0.2.10:39111 offline\n"),
                _resp("connected to 192.0.2.10:40001"),
                _resp("List of devices attached\n192.0.2.10:40001 device model:Mi_10\n"),
            ]
        )
        dnssd_fn = Mock(
            return_value=[
                ("adb-1a2b3c4d-MockID", "192.0.2.10:39111", "1a2b3c4d"),
                ("adb-1a2b3c4d-MockID (2)", "192.0.2.10:40001", "1a2b3c4d"),
            ]
        )
        serial, transports = resolve_serial(adb_bin="adb", runner=runner, dnssd_discover=dnssd_fn)
        self.assertEqual(serial, "192.0.2.10:40001")
        self.assertEqual(transports[0].model, "Mi_10")
        dnssd_fn.assert_called_once()
        opts = dict(capture_output=True, text=True, check=False)
        self.assertEqual(
            runner.call_args_list[1:],
            [
                call(["adb", "mdns", "services"], timeout=5.0, **opts),
                call(["adb", "connect", "192.0.2.10:39111"], timeout=8.0, **opts),
                call(["adb", "devices", "-l"], timeout=10.0, **opts),
                call(["adb", "connect", "192.0.2.10:40001"], timeout=8.0, **opts),
                call(["adb", "devices", "-l"], timeout=10.0, **opts),
            ],
        )

        # 2. Ambiguous multi-device via dns-sd fallback still fails closed before connecting
        runner_ambig = Mock(side_effect=[_resp(""), _resp("List of discovered mdns services\n")])
        dnssd_ambig = Mock(
            return_value=[
                ("adb-1a2b3c4d-MockID", "192.0.2.10:40001", "1a2b3c4d"),
                ("adb-deadbeef-xx1122", "192.168.123.25:38888", "deadbeef"),
            ]
        )
        with self.assertRaises(AdbError) as ctx:
            resolve_serial(adb_bin="adb", runner=runner_ambig, dnssd_discover=dnssd_ambig)
        self.assertEqual(ctx.exception.code, "AMBIGUOUS_DEVICE")

    def test_qwen_ai_image_subpanel_placeholder_and_two_step_sheet_focus(self) -> None:
        # 1. Expanded AI生图 drawer EditText `支持一句话改图，或输入文字生图` is empty & ready_to_send
        expanded_xml = (
            "<hierarchy>"
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" '
            'text="支持一句话改图，或输入文字生图" bounds="[66,1068][1014,1176]" focused="true" clickable="true" />'
            "</hierarchy>"
        )
        readiness = summarize_chat_readiness(parse_ui_nodes(expanded_xml), QWEN_PROFILE)
        self.assertTrue(readiness["input_empty"])
        self.assertTrue(readiness["ready_to_send"])
        self.assertNotIn("draft_preview", readiness)

        # 2. Starting from collapsed `描述你想要的画面`: 1st tap expands sheet to unfocused EditText
        #    `支持一句话改图，或输入文字生图` at (66,2034..1014,2142), retry tap focuses & types, then `生成` sends!
        collapsed = (
            "<hierarchy>"
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" '
            'text="描述你想要的画面" bounds="[72,2159][942,2206]" clickable="true" />'
            "</hierarchy>"
        )
        unfocused_sheet = (
            "<hierarchy>"
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" '
            'text="支持一句话改图，或输入文字生图" bounds="[66,2034][1014,2142]" clickable="true" focused="false" />'
            "</hierarchy>"
        )
        typed_sheet = (
            "<hierarchy>"
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" '
            'text="极简黑白线条小猫" bounds="[66,1068][1014,1176]" clickable="true" focused="true" />'
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" '
            'text="生成" bounds="[887,1221][1003,1287]" clickable="true" />'
            "</hierarchy>"
        )
        phone = ScriptedPhoneRunner([collapsed, unfocused_sheet, typed_sheet], foreground="com.aliyun.tongyi/.Main")
        adb = AdbClient("192.0.2.10:40001", adb_bin="adb", runner=phone)
        res = send_prompt(adb, "极简黑白线条小猫", app="qwen", click_send=False, sleep_fn=lambda _: None)
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "typed_only")
        self.assertEqual(phone.taps, [(507, 2182), (540, 2088)])
        self.assertEqual(phone.ime_history, [ADB_IME, SOGOU_IME])

    def test_qwen_ppt_inline_tool_composer_does_not_false_complete_or_mark_conversation(self) -> None:
        ppt_blank_xml = (
            "<hierarchy>"
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" '
            'text="嗨，我是千问，写文档、理思路、做规划，或者是找点创作灵感，交给我准没错。" bounds="[33,481][1047,697]" />'
            '<node class="android.widget.FrameLayout" package="com.aliyun.tongyi" '
            'content-desc="播放朗读" bounds="[50,758][138,846]" clickable="true" />'
            '<node class="android.widget.FrameLayout" package="com.aliyun.tongyi" '
            'content-desc="分享回答" bounds="[149,758][237,846]" clickable="true" />'
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" '
            'text="更多模板" bounds="[796,615][970,686]" clickable="true" />'
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" '
            'content-desc="关闭工具" bounds="[992,629][1036,673]" clickable="true" />'
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" '
            'text="智能推荐" bounds="[55,893][289,937]" />'
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" '
            'text="数据分析师职业成长规划" bounds="[322,893][556,937]" />'
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" '
            'text="输入PPT主题或要求..." bounds="[33,1113][1036,1240]" focused="true" clickable="true" />'
            "</hierarchy>"
        )
        nodes = parse_ui_nodes(ppt_blank_xml)
        self.assertEqual(extract_conversation_texts(nodes, QWEN_PROFILE), ([], []))
        readiness = summarize_chat_readiness(nodes, QWEN_PROFILE)
        self.assertTrue(readiness["ready_to_send"])
        self.assertFalse(readiness["has_conversation"])

        clock = FakeClock()
        wait_res = wait_for_completion(
            SequenceDumpAdb([ppt_blank_xml]),
            QWEN_PROFILE,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            config=CompletionConfig(initial_sleep=0, poll_interval=1, timeout=4),
        )
        self.assertFalse(wait_res.ok)
        self.assertEqual((wait_res.status, wait_res.reason), ("timeout", "NO_REPLY_DETECTED"))

    def test_tight_wrapper_state_inheritance_and_digest_priority_without_length_cliff(self) -> None:
        # Compose / ViewGroup wrapper carries clickable/checked/selected while inner TextView is unflagged
        xml = (
            "<hierarchy>"
            # Tall waterfall feed card (>260px high) + pure numeric counters should NOT drown out model cards
            '<node class="android.widget.FrameLayout" clickable="true" bounds="[33,300][520,1150]">'
            '  <node class="android.widget.TextView" text="背景瀑布流长标题不应该继承按钮点击态" bounds="[44,920][500,970]" />'
            '  <node class="android.widget.TextView" text="2236" bounds="[447,980][518,1020]" />'
            "</node>"
            # Tight Compose toggle wrapper (`智能搜索` checked=true, clickable=true)
            '<node class="android.view.View" clickable="true" checked="true" bounds="[410,2140][595,2215]">'
            '  <node class="android.widget.TextView" text="智能搜索" bounds="[431,2153][575,2205]" />'
            "</node>"
            '<node class="android.view.View" clickable="true" checked="false" bounds="[130,2140][310,2215]">'
            '  <node class="android.widget.TextView" text="深度思考" bounds="[149,2153][293,2205]" />'
            "</node>"
            "</hierarchy>"
        )
        nodes = parse_ui_nodes(xml)
        by_text = {n.text: n for n in nodes if n.text}
        self.assertTrue(by_text["智能搜索"].clickable)
        self.assertTrue(by_text["智能搜索"].checked)
        self.assertTrue(by_text["深度思考"].clickable)
        self.assertFalse(by_text["深度思考"].checked)
        self.assertFalse(by_text["背景瀑布流长标题不应该继承按钮点击态"].clickable)

        # Verify max_items=2 keeps `智能搜索` (checked=True, tier 1) & `深度思考` (clickable=True, tier 2) over feed text & "2236"
        digest = build_ui_digest(nodes, max_items=2)
        self.assertEqual([d["text"] for d in digest], ["深度思考", "智能搜索"])
        self.assertTrue(digest[1]["checked"])

        # Smooth UTF-8 truncation: 30-char and 50-char Chinese strings truncate to the exact same byte prefix
        s30 = "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥一二三四五六七八"
        s50 = s30 + "九十百千万亿兆京垓秭穰沟涧正载极恒河沙阿僧祇"
        d_pair = build_ui_digest(
            parse_ui_nodes(
                f'<hierarchy><node text="{s30}" bounds="[10,200][900,260]"/>'
                f'<node text="{s50}" bounds="[10,300][900,360]"/></hierarchy>'
            )
        )
        self.assertEqual(d_pair[0]["text"], d_pair[1]["text"])
        self.assertTrue(d_pair[0]["text"].endswith("..."))

    def test_act_tap_label_doubao_sidebar_guard_shade_guard_and_readiness_blockers(self) -> None:
        # 1. `--tap-label` matches Qwen's `content-desc="快速"` AND Kimi's `text="快速"`, reporting `tapped_xy`
        qwen_top = (
            "<hierarchy>"
            '<node class="android.widget.TextView" package="com.android.systemui" text="快速" bounds="[40,10][140,70]" />'
            '<node class="android.widget.FrameLayout" package="com.aliyun.tongyi" content-desc="快速" '
            'selected="true" clickable="true" bounds="[336,90][539,239]" />'
            "</hierarchy>"
        )
        phone = ActionPhone(qwen_top)
        res = perform_agent_action(phone, tap_label="快速", y_max=240, inspect_after=False, sleep_fn=lambda _: None)
        self.assertTrue(res.ok)
        self.assertEqual(res.tapped_xy, (437, 164))
        self.assertEqual(res.to_dict()["tapped_xy"], [437, 164])

        # 2. Doubao main-chat top-left `(83, 173)` `content-desc="返回"` is blocked before opening personal sidebar
        doubao_main = (
            "<hierarchy>"
            '<node class="android.widget.ImageView" package="com.larus.nova" content-desc="返回" '
            'clickable="true" bounds="[22,112][144,234]" />'
            '<node class="android.widget.EditText" package="com.larus.nova" text="发消息或按住说话..." '
            'clickable="true" bounds="[155,2118][803,2206]" />'
            "</hierarchy>"
        )
        db_phone = ActionPhone(doubao_main)
        db_phone.state = replace(db_phone.state, foreground_package="com.larus.nova")
        blocked_res = perform_agent_action(db_phone, tap_desc="返回", sleep_fn=lambda _: None)
        self.assertFalse(blocked_res.ok)
        self.assertEqual((blocked_res.status, blocked_res.reason), ("blocked", "PRIVACY_SCREEN_BLOCKED"))
        self.assertNotIn(("tap", 83, 173), db_phone.events)
        self.assertFalse(blocked_res.readiness["ready_to_send"])

        # 3. Open NotificationShade blocks blind `--tap X Y` from tapping push notifications
        shade_phone = ActionPhone()
        shade_phone.state = replace(shade_phone.state, notification_shade_open=True)
        shade_res = perform_agent_action(shade_phone, tap_xy=(187, 164), sleep_fn=lambda _: None)
        self.assertFalse(shade_res.ok)
        self.assertEqual(shade_res.reason, "NOTIFICATION_SHADE_OPEN")
        self.assertNotIn(("tap", 187, 164), shade_phone.events)

        # 4. Busy status badge (`理解用户需求`) & active blocker set `ready_to_send=False`
        busy_badge_xml = (
            "<hierarchy>"
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="理解用户需求" bounds="[40,700][300,760]" />'
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" text="发消息..." bounds="[172,2134][722,2193]" />'
            "</hierarchy>"
        )
        r_busy = summarize_chat_readiness(parse_ui_nodes(busy_badge_xml), QWEN_PROFILE)
        self.assertTrue(r_busy["busy"])
        self.assertFalse(r_busy["ready_to_send"])

        r_blocked = summarize_chat_readiness(
            parse_ui_nodes(
                '<hierarchy><node class="android.widget.EditText" package="com.aliyun.tongyi" '
                'text="发消息..." bounds="[172,2134][722,2193]" /></hierarchy>'
            ),
            QWEN_PROFILE,
            blocker=BlockerInfo(status="needs_agent", reason="QUEUE_OR_RATE_LIMIT", message="rate limit"),
        )
        self.assertFalse(r_blocked["ready_to_send"])

        # 5. Real 79-char Qwen 3.7 Go! quota wall message triggers QUEUE_OR_RATE_LIMIT (was missed by max_len=56!)
        real_qwen_quota_msg = (
            "你在7天内的累计用量已达到积分使用上限，我们将在 12月14日 15:28 为你恢复当前任务。"
            "也可以订阅千问Go!会员，获取更多额度后，继续执行当前任务。"
        )
        quota_xml = f'<hierarchy><node class="android.widget.TextView" package="com.aliyun.tongyi" text="{real_qwen_quota_msg}" bounds="[33,900][1047,1120]" /></hierarchy>'
        clock = FakeClock()
        quota_wait = wait_for_completion(
            SequenceDumpAdb([quota_xml]),
            QWEN_PROFILE,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            config=CompletionConfig(initial_sleep=0, poll_interval=1, timeout=4),
        )
        self.assertEqual((quota_wait.status, quota_wait.reason), ("needs_agent", "QUEUE_OR_RATE_LIMIT"))
        self.assertIn("快速", quota_wait.blocker.hint)

    def test_calibrated_scroll_parameters_and_cli_max_top_swipes_and_generic_done_descs(self) -> None:
        # Controlled drag velocity (< 1500 px/s) avoids MIUI OverScroller fling skip
        y_delta = abs(SCROLL_DOWN_SWIPE[3] - SCROLL_DOWN_SWIPE[1])
        px_per_sec = y_delta / (SCROLL_DOWN_DURATION_MS / 1000.0)
        self.assertLess(px_per_sec, 1500.0)
        self.assertIn("read_aloud", GENERIC_PROFILE.done_descs)
        self.assertIn("评价回答", GENERIC_PROFILE.done_descs)
        self.assertIn("思考已完成", KIMI_PROFILE.chrome_texts)

        phone = ActionPhone()
        with patch("droid_hands.__main__.capture_clean", return_value=[]) as cap_mock:
            rc, _ = cli(phone, ["shot", "--out", "s.png", "--scroll-to-top", "--max-top-swipes", "10"])
            self.assertEqual(rc, 0)
            self.assertEqual(cap_mock.call_args.kwargs["max_top_swipes"], 10)


if __name__ == "__main__":
    unittest.main()
