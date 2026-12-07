import unittest
from unittest.mock import Mock

from droid_hands import (
    ADB_IME, SOGOU_IME, AdbClient, CompletionConfig, DEEPSEEK_PROFILE, DOUBAO_PROFILE, KIMI_PROFILE,
    QWEN_PROFILE, detect_safety_or_blocker, extract_conversation_texts, find_input_target, parse_ui_nodes,
    send_prompt, summarize_chat_readiness, wait_for_completion,
)
from tests.test_chat_orchestration import ScriptedPhoneRunner
from tests.test_completion import FakeClock, SequenceDumpAdb


def xml(*nodes):
    return "<hierarchy>" + "".join(nodes) + "</hierarchy>"


def node(text="", desc="", bounds="[20,481][940,697]", cls="TextView", focused=False):
    return (f'<node class="android.widget.{cls}" text="{text}" content-desc="{desc}" bounds="{bounds}" '
            f'focused="{str(focused).lower()}" />')


VOICE = xml(node(desc="文本输入", bounds="[803,2108][925,2206]", cls="ImageView"))
PLACEHOLDER = "/ 选技能 @ 加资料"
BOTTOM = "[155,2065][803,2200]"
ELEVATED = "[155,1200][803,1335]"
PROMPT = "你好豆包"
TYPED = xml(node(PROMPT, cls="EditText", bounds=BOTTOM, focused=True),
            node(desc="发送", cls="ImageView", bounds="[898,2055][1047,2206]"))


class TestDoubaoInput(unittest.TestCase):
    def send(self, dumps):
        phone = ScriptedPhoneRunner(dumps, foreground="com.larus.nova/.Chat")
        tap_imes = []

        def run(cmd, **kwargs):
            if cmd[3:6] == ["shell", "input", "tap"]:
                tap_imes.append(phone.current_ime)
            return phone(cmd, **kwargs)

        sleep = Mock()
        res = send_prompt(AdbClient("192.0.2.10:40001", adb_bin="adb", runner=run), PROMPT,
                          app="doubao", sleep_fn=sleep)
        self.assertEqual(phone.ime_history, [ADB_IME, SOGOU_IME])
        self.assertEqual(tap_imes, [ADB_IME] * len(phone.taps))
        return phone, res, sleep

    def test_switch_enters_single_ime_session_before_toggle(self):
        phone, res, _ = self.send([VOICE, xml(node(PLACEHOLDER, cls="EditText", bounds=BOTTOM)), TYPED])
        self.assertTrue(res.ok)
        self.assertEqual(phone.taps, [(864, 2157), (479, 2132), (972, 2130)])
        self.assertEqual(len(phone.broadcasts), 1)
        summary = summarize_chat_readiness(parse_ui_nodes(VOICE), DOUBAO_PROFILE)
        self.assertEqual(summary, {"ready_to_send": True, "input_kind": "switch_to_text", "input_empty": None,
                                   "busy": False, "has_conversation": False})

    def test_switch_dump_failure_restores_sogou_and_does_not_type(self):
        phone, res, _ = self.send([VOICE, "bad XML"])
        self.assertEqual(res.reason, "UI_DUMP_UNAVAILABLE")
        self.assertEqual(phone.taps, [(864, 2157)])
        self.assertFalse(phone.broadcasts)

    def test_already_focused_elevated_edit_broadcasts_without_stale_tap(self):
        pre = xml(node(PLACEHOLDER, cls="EditText", bounds=ELEVATED, focused=True))
        phone, res, sleep = self.send([pre, TYPED])
        self.assertTrue(res.ok)
        self.assertEqual(phone.taps, [(972, 2130)])
        self.assertEqual(len(phone.broadcasts), 1)
        self.assertEqual(sleep.call_args_list[0].args, (0.35,))

    def test_lost_focus_retries_only_at_fresh_bottom_bounds(self):
        phone, res, _ = self.send([xml(node(PLACEHOLDER, cls="EditText", bounds=ELEVATED, focused=True)),
                                   xml(node(PLACEHOLDER, cls="EditText", bounds=BOTTOM)), TYPED])
        self.assertTrue(res.ok)
        self.assertEqual(phone.taps, [(479, 2132), (972, 2130)])
        self.assertEqual(len(phone.broadcasts), 2)

    def test_unfocused_or_lower_edit_and_fresh_post_switch_target_still_tapped(self):
        for switch, bounds, focused, xy in ((False, ELEVATED, False, (479, 1267)),
                                            (False, "[155,1800][803,1910]", True, (479, 1855)),
                                            (True, ELEVATED, True, (479, 1267))):
            with self.subTest(switch=switch, bounds=bounds, focused=focused):
                dumps = [VOICE] if switch else []
                dumps += [xml(node(PLACEHOLDER, cls="EditText", bounds=bounds, focused=focused)), TYPED]
                phone, res, _ = self.send(dumps)
                self.assertTrue(res.ok)
                self.assertEqual(phone.taps, ([(864, 2157)] if switch else []) + [xy, (972, 2130)])


class TestLiveSelectors(unittest.TestCase):
    def wait(self, profile, screen):
        clock = FakeClock()
        return wait_for_completion(SequenceDumpAdb([screen]), profile, sleep_fn=clock.sleep, clock_fn=clock,
                                   config=CompletionConfig(initial_sleep=0, poll_interval=1, timeout=5))

    def test_blank_qwen_welcome_toolbar_does_not_complete(self):
        greeting = node("嗨，我是千问，写文档、理思路、做规划，都可以找我聊聊。")
        toolbar = node(desc="播放朗读", cls="ImageView", bounds="[50,758][138,846]") + node(
            desc="分享回答", cls="ImageView", bounds="[150,758][238,846]")
        chrome = node("千问") + node("内容由 AI 生成，请注意核实", bounds="[300,2180][700,2250]")
        screen = xml(greeting, toolbar, chrome)
        self.assertEqual(self.wait(QWEN_PROFILE, screen).status, "timeout")
        self.assertEqual(extract_conversation_texts(parse_ui_nodes(screen), QWEN_PROFILE), ([], []))
        for content in (node("这是实际的回复。", bounds="[20,700][900,750]"),
                        node(cls="ImageView", bounds="[30,700][740,1250]"),
                        node(cls="WebView", bounds="[30,700][740,1250]")):
            res = self.wait(QWEN_PROFILE, xml(greeting, content, toolbar))
            self.assertEqual(res.completion_signal, "marker+stable")

    def test_deepseek_and_user_prefixed_kimi_home_are_not_answers(self):
        for profile, greeting in ((DEEPSEEK_PROFILE, "嗨！今天想聊些什么？"),
                                  (KIMI_PROFILE, "嗨  用户4635，今天要和 Kimi 一起做点什么"),
                                  (KIMI_PROFILE, "您好 用户1234，今天要和 Kimi 一起做点什么？")):
            screen = xml(node(greeting), node("推荐问题", bounds="[30,850][930,950]"))
            with self.subTest(greeting=greeting):
                self.assertEqual(self.wait(profile, screen).status, "timeout")
                self.assertFalse(summarize_chat_readiness(parse_ui_nodes(screen), profile)["has_conversation"])

    def test_greeting_length_and_suffix_guards_preserve_real_replies(self):
        for profile, reply in ((QWEN_PROFILE, "嗨，我是千问，写文档" + "的步骤如下。" * 18),
                               (KIMI_PROFILE, "你好用户，今天要和 Kimi 一起做点什么，是问候语的例子。"),
                               (KIMI_PROFILE, "你好" + "这里是答复。" * 12 + "今天要和 Kimi 一起做点什么")):
            res = self.wait(profile, xml(node(reply)))
            self.assertTrue(res.ok)
            self.assertIn(reply, res.reply_preview)

    def test_kimi_and_shared_toolbar_markers_report_fast_completion(self):
        for profile, labels in ((KIMI_PROFILE, ("read_aloud", "评价回答")),
                                (QWEN_PROFILE, ("复制回答", "暂停朗读", "停止朗读"))):
            for label in labels:
                with self.subTest(desc=label):
                    res = self.wait(profile, xml(node("这是本次的回复。"), node(desc=label, bounds="[10,800][110,900]")))
                    self.assertTrue(res.ok)
                    self.assertEqual((res.completion_signal, res.polls), ("marker+stable", 2))

    def test_quota_prompts_have_app_specific_hints(self):
        for label in ("已达到积分使用上限", "订阅千问Go!会员", "操作太频繁"):
            res = self.wait(QWEN_PROFILE, xml(node(label)))
            self.assertEqual((res.status, res.reason, res.polls), ("needs_agent", "QUEUE_OR_RATE_LIMIT", 1))
            self.assertIn("千问Go!", res.blocker.hint)
            self.assertIn("快速", res.blocker.hint)
        for text, pkg, hint in (("订阅千问Go!会员", None, "千问Go!"), ("已达到积分使用上限", None, "千问Go!"),
                                ("和Kimi聊天的人太多了", None, "Kimi"),
                                ("请求过于频繁", KIMI_PROFILE.package, "Kimi")):
            blocker = detect_safety_or_blocker(parse_ui_nodes(xml(node(text))), foreground_pkg=pkg)
            self.assertIn(hint, blocker.hint)

    def test_busy_badge_and_doubao_chrome_do_not_form_replies(self):
        screen = xml(node("理解用户需求"))
        self.assertEqual(self.wait(QWEN_PROFILE, screen).status, "timeout")
        chrome = ("豆包工作", "工作任务", "选择项目", "技能", "插件", "深度思考", "AI 生成可能有误 注意核实",
                  "AI 生成可能有误", "注意核实", "内容由 AI 生成，请仔细甄别")
        self.assertEqual(extract_conversation_texts(parse_ui_nodes(xml(*(node(t) for t in chrome))),
                                                   DOUBAO_PROFILE), ([], []))
        for placeholder in (PLACEHOLDER, "/ 选技能", "发消息或输入 / 选技能"):
            nodes = parse_ui_nodes(xml(node(placeholder, cls="EditText", bounds=BOTTOM, focused=True)))
            self.assertTrue(summarize_chat_readiness(nodes, DOUBAO_PROFILE)["input_empty"])

    def test_voice_and_action_icons_excluded_from_input_selection(self):
        for desc in ("切换至语音", "切换至语音输入", "更多输入方式", "更多面板", "相机", "上传文件", "开启新对话",
                     "开启新会话", "自动朗读", "开启语音播报", "朗读已打开", "导航按钮"):
            nodes = parse_ui_nodes(xml(node("请输入消息", desc=desc, cls="EditText", bounds=BOTTOM)))
            self.assertEqual(find_input_target(nodes, QWEN_PROFILE), ("not_found", None))
