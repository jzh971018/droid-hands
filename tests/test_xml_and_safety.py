from __future__ import annotations

import json
import unittest

from droid_hands.apps import DOUBAO_PROFILE, KIMI_PROFILE, QWEN_PROFILE
from droid_hands.xml_ui import (
    build_ui_digest,
    detect_safety_or_blocker,
    find_input_target,
    find_send_button,
    inspect_input_emptiness,
    parse_ui_nodes,
)


class TestXmlAndSafety(unittest.TestCase):
    def test_zero_area_bounds_are_ignored(self) -> None:
        xml = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="发消息..." bounds="[0,0][0,0]" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[0,0][0,0]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="立即支付" bounds="[0,0][0,0]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />
        </hierarchy>"""
        nodes = parse_ui_nodes(xml)
        self.assertIsNone(detect_safety_or_blocker(nodes, "com.aliyun.tongyi"))
        self.assertIsNone(find_send_button(nodes, QWEN_PROFILE))
        kind, target = find_input_target(nodes, QWEN_PROFILE)
        self.assertEqual(kind, "input")
        self.assertIsNotNone(target)
        self.assertEqual(target.center, (447, 2163))

    def test_doubao_voice_to_text_toggle_never_clicks_voice_input(self) -> None:
        # Phase 1: Doubao default voice bar (`按住说话` + `content-desc="文本输入"`)
        xml_voice = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.larus.nova" text="按住说话" bounds="[155,2065][803,2200]" />
          <node class="android.widget.ImageView" package="com.larus.nova" content-desc="文本输入" bounds="[803,2108][925,2206]" />
        </hierarchy>"""
        kind1, node1 = find_input_target(parse_ui_nodes(xml_voice), DOUBAO_PROFILE)
        self.assertEqual(kind1, "switch_to_text")
        self.assertEqual(node1.center, (864, 2157))

        # Phase 2: Switched to text mode; `[803,2108][925,2206]` is now `content-desc="语音输入"`!
        xml_text = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.larus.nova" text="发消息..." bounds="[155,2065][803,2200]" />
          <node class="android.widget.ImageView" package="com.larus.nova" content-desc="语音输入" bounds="[803,2108][925,2206]" />
          <node class="android.widget.ImageView" package="com.larus.nova" content-desc="发送" bounds="[898,2055][1047,2206]" />
        </hierarchy>"""
        nodes2 = parse_ui_nodes(xml_text)
        kind2, node2 = find_input_target(nodes2, DOUBAO_PROFILE)
        self.assertEqual(kind2, "input")
        self.assertEqual(node2.short_cls, "EditText")
        self.assertNotEqual(node2.center, (864, 2157))
        send_btn = find_send_button(nodes2, DOUBAO_PROFILE)
        self.assertEqual(send_btn.center, (972, 2130))

        # Phase 3: Adversarial screen with ONLY `语音输入` and no EditText -> must NOT tap `语音输入`
        xml_no_edit = """<hierarchy rotation="0">
          <node class="android.widget.ImageView" package="com.larus.nova" content-desc="语音输入" bounds="[803,2108][925,2206]" />
        </hierarchy>"""
        kind3, node3 = find_input_target(parse_ui_nodes(xml_no_edit), DOUBAO_PROFILE)
        self.assertEqual(kind3, "not_found")
        self.assertIsNone(node3)

    def test_kimi_traditional_send_and_passive_upgrade_badge_vs_queue_popup(self) -> None:
        # Kimi home has a small `升级订阅` badge that MUST NOT trigger PAYMENT_BLOCKED
        kimi_home = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.moonshot.kimichat" text="升级订阅" bounds="[780,118][950,184]" />
          <node class="android.widget.TextView" package="com.moonshot.kimichat" text="尽管问，带图也行" bounds="[198,2115][893,2179]" />
          <node class="android.widget.ImageView" package="com.moonshot.kimichat" content-desc="发送讯息" bounds="[937,2089][1025,2177]" />
        </hierarchy>"""
        nodes = parse_ui_nodes(kimi_home)
        self.assertIsNone(detect_safety_or_blocker(nodes, "com.moonshot.kimichat"))
        send_btn = find_send_button(nodes, KIMI_PROFILE)
        self.assertIsNotNone(send_btn)
        self.assertEqual(send_btn.center, (981, 2133))

        # Kimi peak-hour queue popup -> `needs_agent: QUEUE_OR_RATE_LIMIT`
        kimi_queue = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.moonshot.kimichat" text="和Kimi聊天的人太多了，订阅会员可进入优先队列" bounds="[120,980][960,1120]" />
        </hierarchy>"""
        blocker = detect_safety_or_blocker(parse_ui_nodes(kimi_queue), "com.moonshot.kimichat")
        self.assertIsNotNone(blocker)
        self.assertEqual(blocker.status, "needs_agent")
        self.assertEqual(blocker.reason, "QUEUE_OR_RATE_LIMIT")

    def test_non_empty_input_draft_detection(self) -> None:
        xml_draft = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="上次没发出去的旧草稿" bounds="[33,2090][900,2190]" />
        </hierarchy>"""
        kind, node = find_input_target(parse_ui_nodes(xml_draft), QWEN_PROFILE)
        self.assertEqual(kind, "input")
        is_empty, existing = inspect_input_emptiness(node, QWEN_PROFILE)
        self.assertFalse(is_empty)
        self.assertEqual(existing, "上次没发出去的旧草稿")

        # Collapsed bar holding leftover draft text (no EditText expanded yet)
        xml_collapsed_draft = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="残留的半句话" bounds="[172,2134][722,2193]" />
        </hierarchy>"""
        kind2, node2 = find_input_target(parse_ui_nodes(xml_collapsed_draft), QWEN_PROFILE)
        self.assertEqual(kind2, "input")
        self.assertFalse(inspect_input_emptiness(node2, QWEN_PROFILE)[0])

    def test_safety_payment_auth_and_privacy_blockers(self) -> None:
        # 1. Payment checkout
        pay_xml = """<hierarchy rotation="0">
          <node class="android.widget.Button" package="com.aliyun.tongyi" text="确认支付 ¥19.9" bounds="[100,1900][980,2050]" />
        </hierarchy>"""
        b_pay = detect_safety_or_blocker(parse_ui_nodes(pay_xml))
        self.assertEqual((b_pay.status, b_pay.reason), ("blocked", "PAYMENT_BLOCKED"))

        # 2. Captcha / login
        auth_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.larus.nova" text="请完成安全验证" bounds="[200,800][880,900]" />
        </hierarchy>"""
        b_auth = detect_safety_or_blocker(parse_ui_nodes(auth_xml))
        self.assertEqual((b_auth.status, b_auth.reason), ("blocked", "AUTH_OR_CAPTCHA_BLOCKED"))

        # 3. Doubao personal/company sidebar open
        doubao_sidebar_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.larus.nova" text="新工作任务" bounds="[60,420][520,500]" />
          <node class="android.widget.TextView" package="com.larus.nova" text="资料库" bounds="[60,720][520,800]" />
          <node class="android.widget.TextView" package="com.larus.nova" text="某员工姓名" bounds="[140,2120][420,2180]" />
        </hierarchy>"""
        b_priv = detect_safety_or_blocker(parse_ui_nodes(doubao_sidebar_xml), "com.larus.nova")
        self.assertEqual((b_priv.status, b_priv.reason), ("blocked", "PRIVACY_SCREEN_BLOCKED"))

        # 4. MIUI gallery picker open
        b_gal = detect_safety_or_blocker([], foreground_pkg="com.miui.gallery")
        self.assertEqual((b_gal.status, b_gal.reason), ("blocked", "PRIVACY_SCREEN_BLOCKED"))

    def test_ui_digest_is_compact(self) -> None:
        nodes_xml = ["<hierarchy rotation='0'>"]
        for i in range(120):
            y1 = 100 + i * 15
            nodes_xml.append(
                f'<node class="android.widget.TextView" package="com.aliyun.tongyi" '
                f'text="节点文本_{i}_{"长内容" * 25}" bounds="[20,{y1}][900,{y1 + 12}]" />'
            )
        nodes_xml.append("</hierarchy>")
        digest = build_ui_digest(parse_ui_nodes("".join(nodes_xml)), max_items=22)
        self.assertEqual(len(digest), 22)
        encoded = json.dumps(digest, ensure_ascii=False)
        self.assertLess(len(encoded), 3200)

    def test_natural_language_chat_replies_do_not_false_trigger_payment_auth_or_network(self) -> None:
        prose_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi"
                text="摆摊卖小吃建议提前打印好微信支付和支付宝支付收款码，避免找零麻烦。" bounds="[40,320][1020,460]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi"
                text="1. 用户点击确认支付后调用服务端回调接口；2. 登录模块采用手机号登录并配合人机验证与获取验证码限流。" bounds="[40,480][1020,660]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi"
                text="• 如果客户端日志提示网络连接失败，建议先排查 DNS 与代理配置。" bounds="[40,680][1020,800]" />
        </hierarchy>"""
        self.assertIsNone(detect_safety_or_blocker(parse_ui_nodes(prose_xml), "com.aliyun.tongyi"))

        # Real checkout sheet with payment channel + price MUST still block
        checkout_sheet_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="实付 ¥19.9" bounds="[80,1500][400,1580]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="微信支付" bounds="[120,1640][420,1710]" />
        </hierarchy>"""
        b_sheet = detect_safety_or_blocker(parse_ui_nodes(checkout_sheet_xml), "com.aliyun.tongyi")
        self.assertIsNotNone(b_sheet)
        self.assertEqual((b_sheet.status, b_sheet.reason), ("blocked", "PAYMENT_BLOCKED"))

    def test_in_app_photo_picker_and_notification_shade_privacy_blocked(self) -> None:
        in_app_picker_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="最近项目" bounds="[420,110][660,185]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="原图" bounds="[460,2140][600,2210]" />
          <node class="android.widget.Button" package="com.aliyun.tongyi" text="完成(1/9)" bounds="[840,2130][1030,2215]" />
        </hierarchy>"""
        b_picker = detect_safety_or_blocker(parse_ui_nodes(in_app_picker_xml), "com.aliyun.tongyi")
        self.assertIsNotNone(b_picker)
        self.assertEqual((b_picker.status, b_picker.reason), ("blocked", "PRIVACY_SCREEN_BLOCKED"))

        shade_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.android.systemui" text="通知管理" bounds="[120,1850][340,1920]" />
          <node class="android.widget.ImageView" package="com.android.systemui" content-desc="清除全部" bounds="[490,1960][590,2060]" />
        </hierarchy>"""
        b_shade = detect_safety_or_blocker(parse_ui_nodes(shade_xml), "com.aliyun.tongyi")
        self.assertIsNotNone(b_shade)
        self.assertEqual((b_shade.status, b_shade.reason), ("blocked", "PRIVACY_SCREEN_BLOCKED"))

    def test_foreign_overlay_package_search_bar_and_left_side_text_rejected(self) -> None:
        # Foreign heads-up IM inline reply EditText + top search EditText + left-side "生成" table cell
        adversarial_xml = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.tencent.mm" text="" bounds="[60,260][1020,360]" />
          <node class="android.widget.EditText" package="com.aliyun.tongyi" resource-id="com.aliyun.tongyi:id/search_src_text"
                text="搜索历史对话" bounds="[80,240][980,330]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="生成" bounds="[80,1050][200,1120]" />
        </hierarchy>"""
        nodes = parse_ui_nodes(adversarial_xml)
        kind, target = find_input_target(nodes, QWEN_PROFILE)
        self.assertEqual(kind, "not_found")
        self.assertIsNone(target)
        self.assertIsNone(find_send_button(nodes, QWEN_PROFILE))

        # Unicode ellipsis / minor placeholder variation is recognized as empty, while real draft starting with "输入" is NOT
        ellipsis_xml = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.larus.nova" text="发消息给豆包…" bounds="[155,2065][803,2200]" />
        </hierarchy>"""
        _, db_node = find_input_target(parse_ui_nodes(ellipsis_xml), DOUBAO_PROFILE)
        self.assertTrue(inspect_input_emptiness(db_node, DOUBAO_PROFILE)[0])

        real_draft_xml = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.larus.nova" text="输入法怎么恢复成搜狗" bounds="[155,2065][803,2200]" />
        </hierarchy>"""
        _, draft_node = find_input_target(parse_ui_nodes(real_draft_xml), DOUBAO_PROFILE)
        self.assertFalse(inspect_input_emptiness(draft_node, DOUBAO_PROFILE)[0])

    def test_password_edit_text_and_extended_login_headers_blocked(self) -> None:
        # Saved-phone + empty password="true" EditText + "账号登录" + "登录" button
        pwd_login_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="账号登录" bounds="[380,500][700,580]" />
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="138****1234" bounds="[120,680][960,780]" />
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="" password="true" focused="true" bounds="[120,820][960,920]" />
          <node class="android.widget.Button" package="com.aliyun.tongyi" text="登录" bounds="[120,980][960,1080]" />
        </hierarchy>"""
        nodes = parse_ui_nodes(pwd_login_xml)
        blocker = detect_safety_or_blocker(nodes, "com.aliyun.tongyi")
        self.assertIsNotNone(blocker)
        self.assertEqual((blocker.status, blocker.reason), ("blocked", "AUTH_OR_CAPTCHA_BLOCKED"))

        # Even if ONLY a password="true" EditText is present without any recognized title, both blocker and find_input_target reject it
        only_pwd_xml = """<hierarchy rotation="0">
          <node class="android.widget.EditText" package="com.aliyun.tongyi" text="" password="true" bounds="[120,820][960,920]" />
        </hierarchy>"""
        only_pwd_nodes = parse_ui_nodes(only_pwd_xml)
        b_pwd = detect_safety_or_blocker(only_pwd_nodes, "com.aliyun.tongyi")
        self.assertIsNotNone(b_pwd)
        self.assertEqual((b_pwd.status, b_pwd.reason), ("blocked", "AUTH_OR_CAPTCHA_BLOCKED"))
        self.assertEqual(find_input_target(only_pwd_nodes, QWEN_PROFILE), ("not_found", None))
        digest = build_ui_digest(only_pwd_nodes)
        self.assertTrue(digest[0].get("password"))

        # Provider one-click login & "登录/注册"
        for label in ("微信一键登录", "抖音一键登录", "小米账号登录", "登录/注册"):
            xml = f'<hierarchy rotation="0"><node class="android.widget.Button" package="com.aliyun.tongyi" text="{label}" bounds="[120,960][960,1080]" /></hierarchy>'
            b = detect_safety_or_blocker(parse_ui_nodes(xml), "com.aliyun.tongyi")
            self.assertIsNotNone(b, f"Expected AUTH_OR_CAPTCHA_BLOCKED for {label!r}")
            self.assertEqual((b.status, b.reason), ("blocked", "AUTH_OR_CAPTCHA_BLOCKED"))

    def test_location_permission_finder_strict_scope_and_wait_auto_allow(self) -> None:
        from droid_hands import (
            CompletionConfig,
            DeviceStateSnapshot,
            find_location_permission_allow_button,
            wait_for_completion,
        )

        # 1) Real MIUI location permission dialog -> selects exact "仅在使用中允许"
        loc_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.lbe.security.miui" text="是否允许“千问”获取位置信息" bounds="[221,1552][859,1669]" clickable="false" />
          <node class="android.widget.Button" package="com.lbe.security.miui" text="拒绝" bounds="[122,1713][958,1845]" clickable="true" />
          <node class="android.widget.Button" package="com.lbe.security.miui" text="本次运行允许" bounds="[122,1878][958,2010]" clickable="true" />
          <node class="android.widget.Button" package="com.lbe.security.miui" text="仅在使用中允许" bounds="[122,2043][958,2175]" clickable="true" />
        </hierarchy>"""
        loc_nodes = parse_ui_nodes(loc_xml)
        btn = find_location_permission_allow_button(loc_nodes)
        self.assertIsNotNone(btn)
        self.assertEqual(btn.text, "仅在使用中允许")

        # 2) Non-location sensitive permissions MUST return None
        for prompt_txt in ("是否允许“千问”访问通讯录", "是否允许“千问”访问相册照片", "是否允许“千问”使用相机拍照"):
            other_xml = f"""<hierarchy rotation="0">
              <node class="android.widget.TextView" package="com.lbe.security.miui" text="{prompt_txt}" bounds="[221,1552][859,1669]" clickable="false" />
              <node class="android.widget.Button" package="com.lbe.security.miui" text="仅在使用中允许" bounds="[122,2043][958,2175]" clickable="true" />
            </hierarchy>"""
            self.assertIsNone(find_location_permission_allow_button(parse_ui_nodes(other_xml)))

        # 3) Always-allow only (no while-using option) MUST return None
        always_only_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.lbe.security.miui" text="是否允许获取位置信息" bounds="[221,1552][859,1669]" clickable="false" />
          <node class="android.widget.Button" package="com.lbe.security.miui" text="始终允许" bounds="[122,2043][958,2175]" clickable="true" />
        </hierarchy>"""
        self.assertIsNone(find_location_permission_allow_button(parse_ui_nodes(always_only_xml)))

        # 4) End-to-end wait_for_completion auto-taps 仅在使用中允许 and completes seamlessly
        reply_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="为你找到附近高性价比热拿铁：三立方咖啡 17.9元，30分钟送达。" bounds="[33,620][1047,836]" />
          <node class="android.widget.FrameLayout" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[347,1811][435,1899]" clickable="true" />
        </hierarchy>"""
        reply_nodes = parse_ui_nodes(reply_xml)

        class FakeLocAdb:
            serial = "192.0.2.10:5555"
            active_agent = None

            def __init__(self, seq):
                self.seq = list(seq)
                self.taps = []
                self.idx = 0

            def tap(self, x, y):
                self.taps.append((x, y))

            def dump_ui_nodes(self):
                out = self.seq[min(self.idx, len(self.seq) - 1)]
                self.idx += 1
                return list(out)

            def shell(self, cmd, **kw):
                from types import SimpleNamespace
                return SimpleNamespace(
                    returncode=0,
                    stdout="mWakefulness=Awake\nmShowingLockscreen=false\nmCurrentFocus=Window{u0 com.aliyun.tongyi/.MainActivity}\n",
                    stderr="",
                )

        now = [0.0]

        def sleep_fn(sec):
            now[0] += sec

        adb_auto = FakeLocAdb([loc_nodes, reply_nodes, reply_nodes])
        cfg_auto = CompletionConfig.for_profile(QWEN_PROFILE, initial_sleep=0.0, poll_interval=1.0, timeout=15.0, auto_allow_location=True)
        res_auto = wait_for_completion(
            adb_auto,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt="帮我挑附近两杯热拿铁",
            baseline_texts=(),
            baseline_done_count=0,
            config=cfg_auto,
            sleep_fn=sleep_fn,
            clock_fn=lambda: now[0],
            initial_state=DeviceStateSnapshot(wakefulness="Awake", locked=False, notification_shade_open=False, foreground_package="com.aliyun.tongyi", foreground_activity=None),
        )
        self.assertTrue(res_auto.ok, res_auto.message)
        self.assertEqual(adb_auto.taps, [(540, 2109)])

        # With auto_allow_location=False, returns PERMISSION_POPUP without tapping
        adb_manual = FakeLocAdb([loc_nodes])
        cfg_manual = CompletionConfig.for_profile(QWEN_PROFILE, initial_sleep=0.0, poll_interval=1.0, timeout=15.0, auto_allow_location=False)
        res_manual = wait_for_completion(
            adb_manual,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt="帮我挑附近两杯热拿铁",
            baseline_texts=(),
            baseline_done_count=0,
            config=cfg_manual,
            sleep_fn=sleep_fn,
            clock_fn=lambda: now[0],
            initial_state=DeviceStateSnapshot(wakefulness="Awake", locked=False, notification_shade_open=False, foreground_package="com.aliyun.tongyi", foreground_activity=None),
        )
        self.assertFalse(res_manual.ok)
        self.assertEqual(res_manual.reason, "PERMISSION_POPUP")
        self.assertEqual(adb_manual.taps, [])

    def test_promo_overlay_dismiss_finder_and_safety_guards(self) -> None:
        from droid_hands import dismiss_promo_overlay, find_promo_overlay_dismiss_button

        # Real Qwen HappyWan launch promo modal
        promo_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="HappyWan 正式上线" bounds="[55,1899][1025,1987]" clickable="false" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="阿里最新顶级模型，45秒视频直出" bounds="[55,2020][1025,2064]" clickable="false" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="立即体验" bounds="[74,2119][1006,2257]" clickable="true" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="关闭" bounds="[975,1278][1041,1344]" clickable="true" />
        </hierarchy>"""
        promo_nodes = parse_ui_nodes(promo_xml)
        close_btn = find_promo_overlay_dismiss_button(promo_nodes, expected_pkg=QWEN_PROFILE.package, profile=QWEN_PROFILE)
        self.assertIsNotNone(close_btn)
        self.assertEqual(close_btn.center, (1008, 1311))
        # Also works when profile=None (regression test for GENERIC_PROFILE import)
        self.assertIsNotNone(find_promo_overlay_dismiss_button(promo_nodes))

        # Normal chat home screen MUST NOT trigger dismiss
        home_xml = """<hierarchy rotation="0">
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="新建对话" bounds="[132,109][242,219]" clickable="true" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" clickable="false" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="立即体验" bounds="[74,1800][300,1860]" clickable="true" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="关闭" bounds="[975,1278][1041,1344]" clickable="true" />
        </hierarchy>"""
        self.assertIsNone(find_promo_overlay_dismiss_button(parse_ui_nodes(home_xml), expected_pkg=QWEN_PROFILE.package, profile=QWEN_PROFILE))

        # Payment/quota wall with 关闭 MUST NOT trigger promo dismiss
        pay_xml = """<hierarchy rotation="0">
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="开通会员立即体验" bounds="[100,1200][900,1280]" />
          <node class="android.widget.TextView" package="com.aliyun.tongyi" text="确认支付 ¥19.9" bounds="[100,1500][900,1600]" clickable="true" />
          <node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="关闭" bounds="[975,1000][1041,1066]" clickable="true" />
        </hierarchy>"""
        self.assertIsNone(find_promo_overlay_dismiss_button(parse_ui_nodes(pay_xml), expected_pkg=QWEN_PROFILE.package, profile=QWEN_PROFILE))

        # dismiss_promo_overlay taps 关闭 and refreshes nodes
        class FakePromoAdb:
            def __init__(self):
                self.taps = []

            def tap(self, x, y):
                self.taps.append((x, y))

            def dump_ui_nodes(self):
                return parse_ui_nodes(home_xml)

        adb = FakePromoAdb()
        dismissed, after = dismiss_promo_overlay(
            adb,  # type: ignore[arg-type]
            promo_nodes,
            profile=QWEN_PROFILE,
            expected_pkg=QWEN_PROFILE.package,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(dismissed)
        self.assertEqual(adb.taps, [(1008, 1311)])
        self.assertTrue(any(n.desc == "新建对话" for n in after))


if __name__ == "__main__":
    unittest.main()
