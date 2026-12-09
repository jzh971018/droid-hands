from __future__ import annotations

import unittest
from typing import List, Union

from droid_hands.adb import AdbError
from droid_hands.apps import DEEPSEEK_PROFILE, GENERIC_PROFILE, KIMI_PROFILE, QWEN_PROFILE
from droid_hands.completion import CompletionConfig, extract_conversation_texts, wait_for_completion
from droid_hands.xml_ui import parse_ui_nodes


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


class SequenceDumpAdb:
    def __init__(self, dumps: List[Union[str, Exception]]) -> None:
        self.dumps = list(dumps)
        self.idx = 0

    def dump_ui_xml(self) -> str:
        item = self.dumps[min(self.idx, len(self.dumps) - 1)]
        self.idx += 1
        if isinstance(item, Exception):
            raise item
        return item


def _wrap_xml(*body_lines: str) -> str:
    return "<hierarchy rotation='0'>" + "".join(body_lines) + "</hierarchy>"


class TestCompletion(unittest.TestCase):
    def test_marker_and_stable_completion(self) -> None:
        prompt = "十二点入睡几点起更精神？"
        poll1_busy = _wrap_xml(
            f'<node class="android.widget.TextView" text="{prompt}" bounds="[440,260][1040,390]" />',
            '<node class="android.widget.TextView" text="如果晚上12点入睡..." bounds="[33,560][1040,700]" />',
            '<node class="android.widget.ImageView" content-desc="取消" bounds="[914,2085][1025,2196]" />',
        )
        poll2_done = _wrap_xml(
            f'<node class="android.widget.TextView" text="{prompt}" bounds="[440,260][1040,390]" />',
            '<node class="android.widget.TextView" text="如果晚上12点入睡，最佳起床时间是7:30。" bounds="[33,560][1040,700]" />',
            '<node class="android.widget.ImageView" content-desc="重新生成回答" bounds="[300,760][380,820]" />',
        )
        clock = FakeClock()
        adb = SequenceDumpAdb([poll1_busy, poll2_done, poll2_done])
        cfg = CompletionConfig(initial_sleep=15.0, poll_interval=4.5, timeout=60.0)
        res = wait_for_completion(
            adb=adb,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt=prompt,
            config=cfg,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.completion_signal, "marker+stable")
        self.assertEqual(res.polls, 3)
        self.assertIn("最佳起床时间是7:30", res.reply_preview)
        # 15.0 initial + 4.5 after busy + 2.0 marker confirm = 21.5s simulated
        self.assertAlmostEqual(res.elapsed_sec, 21.5, places=2)

    def test_long_reply_at_top_without_bottom_markers_completes_via_text_stable(self) -> None:
        prompt = "写一份详细的睡眠周期指南"
        chunk1 = _wrap_xml(
            f'<node class="android.widget.TextView" text="{prompt}" bounds="[440,260][1040,390]" />',
            '<node class="android.widget.TextView" text="第一部分：90分钟睡眠周期原理..." bounds="[33,450][1047,1200]" />',
        )
        chunk2 = _wrap_xml(
            f'<node class="android.widget.TextView" text="{prompt}" bounds="[440,260][1040,390]" />',
            '<node class="android.widget.TextView" text="第一部分：90分钟睡眠周期原理..." bounds="[33,450][1047,1200]" />',
            '<node class="android.widget.TextView" text="第二部分：早上7:30醒来最精神（延伸到屏幕底部外）" bounds="[33,1250][1047,2206]" />',
            '<node class="android.widget.TextView" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />',
        )
        clock = FakeClock()
        # Poll 1: chunk1 -> Poll 2: chunk2 (grew! resets stability) -> Poll 3: chunk2 (stable 1) -> Poll 4: chunk2 (stable 2 -> done!)
        adb = SequenceDumpAdb([chunk1, chunk2, chunk2, chunk2])
        cfg = CompletionConfig(initial_sleep=14.0, poll_interval=4.0, timeout=60.0)
        res = wait_for_completion(
            adb=adb,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt=prompt,
            config=cfg,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.completion_signal, "text_stable")
        self.assertEqual(res.polls, 4)

    def test_transient_ui_dump_idle_busy_resets_stability_safely(self) -> None:
        reply_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="简短回复内容" bounds="[33,480][900,560]" />',
            '<node class="android.widget.ImageView" content-desc="播放朗读" bounds="[80,600][150,660]" />',
        )
        clock = FakeClock()
        adb = SequenceDumpAdb(
            [
                reply_xml,
                AdbError("UI_DUMP_IDLE_BUSY", "could not get idle state"),
                reply_xml,
                reply_xml,
            ]
        )
        cfg = CompletionConfig(initial_sleep=10.0, poll_interval=4.0, timeout=60.0)
        res = wait_for_completion(
            adb=adb,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="测试",
            config=cfg,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.polls, 4)

    def test_collapsed_long_prompt_echo_never_falsely_completes_without_reply(self) -> None:
        long_prompt = "我28岁了刚裸辞不想再回去上班手里有3万块可支配存款想用这3w做点小生意比如摆摊卖小吃可行吗"
        collapsed_bubble = long_prompt[:18] + "..."
        only_prompt_screen = _wrap_xml(
            f'<node class="android.widget.TextView" text="{collapsed_bubble}" bounds="[380,270][1040,410]" />',
            '<node class="android.widget.TextView" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />',
        )
        clock = FakeClock()
        adb = SequenceDumpAdb([only_prompt_screen])
        cfg = CompletionConfig(initial_sleep=5.0, poll_interval=4.0, timeout=20.0)
        res = wait_for_completion(
            adb=adb,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt=long_prompt,
            config=cfg,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "timeout")
        self.assertEqual(res.reason, "NO_REPLY_DETECTED")

    def test_multiturn_repeated_reply_detected_via_counter_diff(self) -> None:
        baseline = ["第一轮问题", "可行。"]
        after_second_turn = _wrap_xml(
            '<node class="android.widget.TextView" text="第一轮问题" bounds="[400,260][1040,340]" />',
            '<node class="android.widget.TextView" text="可行。" bounds="[40,380][400,450]" />',
            '<node class="android.widget.TextView" text="第二轮追问" bounds="[400,500][1040,580]" />',
            '<node class="android.widget.TextView" text="可行。" bounds="[40,620][400,690]" />',
        )
        clock = FakeClock()
        adb = SequenceDumpAdb([after_second_turn, after_second_turn, after_second_turn])
        cfg = CompletionConfig(initial_sleep=2.0, poll_interval=3.0, timeout=30.0)
        res = wait_for_completion(
            adb=adb,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="第二轮追问",
            baseline_texts=baseline,
            config=cfg,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.reply_preview, "可行。")

    def test_early_abort_on_kimi_queue_popup(self) -> None:
        queue_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.moonshot.kimichat" '
            'text="和Kimi聊天的人太多了，订阅会员可进入优先队列" bounds="[120,980][960,1120]" />'
        )
        clock = FakeClock()
        adb = SequenceDumpAdb([queue_xml])
        cfg = CompletionConfig(initial_sleep=14.0, poll_interval=4.0, timeout=90.0)
        res = wait_for_completion(
            adb=adb,  # type: ignore[arg-type]
            profile=KIMI_PROFILE,
            prompt="你好",
            config=cfg,
            foreground_pkg="com.moonshot.kimichat",
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "needs_agent")
        self.assertEqual(res.reason, "QUEUE_OR_RATE_LIMIT")
        self.assertEqual(res.polls, 1)
        self.assertLess(res.elapsed_sec, 15.0)

    def test_multiturn_stale_turn1_done_marker_never_false_completes_turn2(self) -> None:
        # Turn 1 already finished with `重新生成回答` at y=520..580; Turn 2 prompt is at y=640..720 with ZERO reply yet
        turn2_waiting_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="第一轮问题" bounds="[400,260][1040,340]" />',
            '<node class="android.widget.TextView" text="第一轮回答内容" bounds="[40,380][900,500]" />',
            '<node class="android.widget.ImageView" content-desc="重新生成回答" bounds="[320,520][400,580]" />',
            '<node class="android.widget.TextView" text="第二轮追问" bounds="[400,640][1040,720]" />',
        )
        clock = FakeClock()
        adb_no_reply = SequenceDumpAdb([turn2_waiting_xml, turn2_waiting_xml, turn2_waiting_xml])
        res_timeout = wait_for_completion(
            adb=adb_no_reply,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="第二轮追问",
            baseline_texts=["第一轮问题", "第一轮回答内容"],
            baseline_done_count=1,
            config=CompletionConfig(initial_sleep=1.0, poll_interval=2.0, timeout=8.0),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res_timeout.ok)
        self.assertEqual(res_timeout.status, "timeout")
        self.assertEqual(res_timeout.reason, "NO_REPLY_DETECTED")

        # Now simulate Turn 2 pausing 1 poll mid-stream while Turn 1's `播放朗读` is above Turn 2's prompt,
        # then emitting its final paragraph + Turn 2's own `重新生成回答` below Turn 2's reply
        turn2_partial = _wrap_xml(
            '<node class="android.widget.TextView" text="第一轮问题" bounds="[400,260][1040,340]" />',
            '<node class="android.widget.TextView" text="第一轮回答内容" bounds="[40,380][900,500]" />',
            '<node class="android.widget.ImageView" content-desc="播放朗读" bounds="[80,520][150,580]" />',
            '<node class="android.widget.TextView" text="第二轮追问" bounds="[400,640][1040,720]" />',
            '<node class="android.widget.TextView" text="第二轮前半段..." bounds="[40,760][900,840]" />',
        )
        turn2_final = _wrap_xml(
            '<node class="android.widget.TextView" text="第一轮问题" bounds="[400,260][1040,340]" />',
            '<node class="android.widget.TextView" text="第一轮回答内容" bounds="[40,380][900,500]" />',
            '<node class="android.widget.ImageView" content-desc="播放朗读" bounds="[80,520][150,580]" />',
            '<node class="android.widget.TextView" text="第二轮追问" bounds="[400,640][1040,720]" />',
            '<node class="android.widget.TextView" text="第二轮完整最终结论。" bounds="[40,760][900,900]" />',
            '<node class="android.widget.ImageView" content-desc="重新生成回答" bounds="[320,930][400,990]" />',
        )
        clock2 = FakeClock()
        # Even if `turn2_partial` repeated across 2 polls (1 interval), stale Turn 1 `播放朗读` must NOT trigger 1-poll marker shortcut!
        adb_stream = SequenceDumpAdb([turn2_partial, turn2_partial, turn2_final, turn2_final])
        res_ok = wait_for_completion(
            adb=adb_stream,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="第二轮追问",
            baseline_texts=["第一轮问题", "第一轮回答内容"],
            baseline_done_count=1,
            config=CompletionConfig(initial_sleep=2.0, poll_interval=4.0, timeout=40.0),
            sleep_fn=clock2.sleep,
            clock_fn=clock2,
        )
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.completion_signal, "marker+stable")
        self.assertEqual(res_ok.reply_preview, "第二轮完整最终结论。")

    def test_reply_and_prompt_containing_busy_words_do_not_hang_or_drop_text(self) -> None:
        prompt = "为什么一直显示生成中？"
        thinking_badge_xml = _wrap_xml(
            f'<node class="android.widget.TextView" text="{prompt}" bounds="[400,260][1040,340]" />',
            '<node class="android.widget.TextView" text="思考中…" bounds="[40,380][260,440]" />',
        )
        finished_prose_xml = _wrap_xml(
            f'<node class="android.widget.TextView" text="{prompt}" bounds="[400,260][1040,340]" />',
            '<node class="android.widget.TextView" text="当大模型正在生成长文本回答时，前端会逐字渲染以降低首字延迟。" bounds="[40,380][1020,520]" />',
            '<node class="android.widget.ImageView" content-desc="重新生成回答" bounds="[320,560][400,620]" />',
        )
        clock = FakeClock()
        adb = SequenceDumpAdb([thinking_badge_xml, thinking_badge_xml, finished_prose_xml, finished_prose_xml])
        res = wait_for_completion(
            adb=adb,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt=prompt,
            config=CompletionConfig(initial_sleep=2.0, poll_interval=3.0, timeout=30.0),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.polls, 4)
        self.assertIn("当大模型正在生成长文本回答时", res.reply_preview)

    def test_wait_aborts_immediately_when_screen_is_asleep(self) -> None:
        class AsleepAdb:
            def get_wakefulness(self) -> str:
                return "Asleep"

            def dump_ui_xml(self) -> str:
                raise AssertionError("dump_ui_xml must not run when screen is asleep")

        clock = FakeClock()
        res = wait_for_completion(
            adb=AsleepAdb(),  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            config=CompletionConfig(initial_sleep=15.0, poll_interval=4.5, timeout=90.0),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res.ok)
        self.assertEqual((res.status, res.reason), ("needs_agent", "SCREEN_ASLEEP"))
        self.assertEqual(res.polls, 0)
        self.assertEqual(res.elapsed_sec, 0.0)

    def test_mid_wait_crash_to_launcher_or_app_switch_aborts_immediately(self) -> None:
        # 1. Poll 1: Qwen is busy generating; Poll 2: Qwen crashes to MIUI Home Launcher (`com.miui.home`)
        poll1_qwen_busy = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="详细对比方案" bounds="[440,260][1040,390]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="取消" bounds="[914,2085][1025,2196]" />',
        )
        poll2_miui_home = _wrap_xml(
            '<node class="android.widget.TextView" package="com.miui.home" text="千问" bounds="[80,420][240,480]" />',
            '<node class="android.widget.TextView" package="com.miui.home" text="豆包" bounds="[320,420][480,480]" />',
            '<node class="android.widget.TextView" package="com.miui.home" text="设置" bounds="[560,420][720,480]" />',
            '<node class="android.widget.TextView" package="com.android.systemui" text="18:30" bounds="[40,20][160,70]" />',
        )
        clock = FakeClock()
        adb_crash = SequenceDumpAdb([poll1_qwen_busy, poll2_miui_home, poll2_miui_home, poll2_miui_home])
        res_crash = wait_for_completion(
            adb=adb_crash,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="详细对比方案",
            config=CompletionConfig(initial_sleep=1.0, poll_interval=2.0, timeout=30.0),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res_crash.ok)
        self.assertEqual((res_crash.status, res_crash.reason), ("needs_agent", "WRONG_FOREGROUND_APP"))
        self.assertEqual(res_crash.polls, 2)

        # 2. GENERIC_PROFILE started directly on MIUI Home -> aborts on Poll 1
        clock2 = FakeClock()
        adb_on_home = SequenceDumpAdb([poll2_miui_home, poll2_miui_home])
        res_home = wait_for_completion(
            adb=adb_on_home,  # type: ignore[arg-type]
            profile=GENERIC_PROFILE,
            config=CompletionConfig(initial_sleep=0.0, poll_interval=1.0, timeout=15.0),
            sleep_fn=clock2.sleep,
            clock_fn=clock2,
        )
        self.assertFalse(res_home.ok)
        self.assertEqual((res_home.status, res_home.reason), ("needs_agent", "WRONG_FOREGROUND_APP"))
        self.assertEqual(res_home.polls, 1)

        # 3. GENERIC_PROFILE started on custom chat app (`com.example.chat`) then drifted to `com.other.app`
        p1_custom = _wrap_xml(
            '<node class="android.widget.TextView" package="com.example.chat" text="思考中..." bounds="[40,380][260,440]" />',
        )
        p2_drifted = _wrap_xml(
            '<node class="android.widget.TextView" package="com.other.app" text="其他应用的静态文本" bounds="[40,380][800,480]" />',
        )
        clock3 = FakeClock()
        adb_drift = SequenceDumpAdb([p1_custom, p2_drifted, p2_drifted])
        res_drift = wait_for_completion(
            adb=adb_drift,  # type: ignore[arg-type]
            profile=GENERIC_PROFILE,
            config=CompletionConfig(initial_sleep=0.0, poll_interval=1.0, timeout=15.0),
            sleep_fn=clock3.sleep,
            clock_fn=clock3,
        )
        self.assertFalse(res_drift.ok)
        self.assertEqual((res_drift.status, res_drift.reason), ("needs_agent", "WRONG_FOREGROUND_APP"))
        self.assertEqual(res_drift.polls, 2)

    def test_standalone_wait_on_blank_home_screen_ignores_recommendation_cards(self) -> None:
        qwen_blank_home = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="我是千问" bounds="[66,689][306,776]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="为你答疑 办事 创作，随时找我聊天" bounds="[66,790][760,850]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="帮我写一份季度述职PPT大纲" bounds="[66,980][820,1060]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="用3万块在大学城摆摊卖什么好" bounds="[66,1100][860,1180]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />',
        )
        _, novel = extract_conversation_texts(parse_ui_nodes(qwen_blank_home), QWEN_PROFILE)
        self.assertEqual(novel, [])

        clock = FakeClock()
        adb_qwen_home = SequenceDumpAdb([qwen_blank_home, qwen_blank_home, qwen_blank_home, qwen_blank_home])
        res = wait_for_completion(
            adb=adb_qwen_home,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt=None,
            baseline_texts=None,
            config=CompletionConfig(initial_sleep=1.0, poll_interval=2.0, timeout=8.0),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res.ok)
        self.assertEqual((res.status, res.reason), ("timeout", "NO_REPLY_DETECTED"))
        self.assertEqual(res.reply_preview, "")

        # Kimi home greeting with trailing question mark `？` + recommendation cards
        kimi_blank_home = _wrap_xml(
            '<node class="android.widget.TextView" package="com.moonshot.kimichat" text="今天要和 Kimi 一起做点什么？" bounds="[120,680][960,760]" />',
            '<node class="android.widget.TextView" package="com.moonshot.kimichat" text="解析最新财报核心指标" bounds="[120,900][860,980]" />',
            '<node class="android.widget.TextView" package="com.moonshot.kimichat" text="尽管问，带图也行" bounds="[198,2115][893,2179]" />',
        )
        self.assertEqual(extract_conversation_texts(parse_ui_nodes(kimi_blank_home), KIMI_PROFILE)[1], [])

        # DeepSeek combined two-line greeting + recommendation pill
        ds_blank_home = _wrap_xml(
            '<node class="android.widget.TextView" package="com.deepseek.chat" text="嗨！我是 DeepSeek\n今天有什么可以帮到你？" bounds="[120,660][960,800]" />',
            '<node class="android.widget.TextView" package="com.deepseek.chat" text="用 Python 写一个并发爬虫示例" bounds="[120,900][880,980]" />',
        )
        self.assertEqual(extract_conversation_texts(parse_ui_nodes(ds_blank_home), DEEPSEEK_PROFILE)[1], [])

    def test_multiline_and_markdown_split_prompt_echo_never_leaks_into_novel_texts(self) -> None:
        multiline_prompt = (
            "请按以下三点帮我评估摆摊创业方案：\n"
            "1. 启动资金与固定设备投入明细\n"
            "2. 每日客流盈亏平衡点测算\n"
            "- **补充要求**：用简明表格给出结论"
        )
        # App splits the user prompt bubble into separate TextViews (including standalone list markers `1.`, `2.`, `•`)
        only_multiline_prompt_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="请按以下三点帮我评估摆摊创业方案：" bounds="[320,260][1040,320]" />',
            '<node class="android.widget.TextView" text="1." bounds="[320,330][360,380]" />',
            '<node class="android.widget.TextView" text="启动资金与固定设备投入明细" bounds="[368,330][1040,380]" />',
            '<node class="android.widget.TextView" text="2. 每日客流盈亏平衡点测算" bounds="[320,390][1040,440]" />',
            '<node class="android.widget.TextView" text="•" bounds="[320,450][350,500]" />',
            '<node class="android.widget.TextView" text="补充要求：用简明表格给出结论" bounds="[358,450][1040,500]" />',
            '<node class="android.widget.TextView" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />',
        )

        # 1. While waiting for AI reply, paragraphs 2..4 of prompt MUST NOT leak into novel_texts!
        _, novel_before = extract_conversation_texts(
            parse_ui_nodes(only_multiline_prompt_xml),
            QWEN_PROFILE,
            prompt=multiline_prompt,
        )
        self.assertEqual(novel_before, [])

        clock1 = FakeClock()
        res_no_reply = wait_for_completion(
            adb=SequenceDumpAdb([only_multiline_prompt_xml, only_multiline_prompt_xml, only_multiline_prompt_xml]),  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt=multiline_prompt,
            config=CompletionConfig(initial_sleep=1.0, poll_interval=2.0, timeout=8.0),
            sleep_fn=clock1.sleep,
            clock_fn=clock1,
        )
        self.assertFalse(res_no_reply.ok)
        self.assertEqual((res_no_reply.status, res_no_reply.reason), ("timeout", "NO_REPLY_DETECTED"))

        # 2. Once AI replies below paragraph 4 (even quoting phrases from the prompt!), ONLY the AI reply is returned
        with_ai_reply_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="请按以下三点帮我评估摆摊创业方案：" bounds="[320,260][1040,320]" />',
            '<node class="android.widget.TextView" text="1." bounds="[320,330][360,380]" />',
            '<node class="android.widget.TextView" text="启动资金与固定设备投入明细" bounds="[368,330][1040,380]" />',
            '<node class="android.widget.TextView" text="2. 每日客流盈亏平衡点测算" bounds="[320,390][1040,440]" />',
            '<node class="android.widget.TextView" text="•" bounds="[320,450][350,500]" />',
            '<node class="android.widget.TextView" text="补充要求：用简明表格给出结论" bounds="[358,450][1040,500]" />',
            '<node class="android.widget.TextView" text="以下是为您整理的评估结果：二手餐车与冰柜约需6000元，日均售出85份即可保本。" bounds="[36,560][1040,700]" />',
            '<node class="android.widget.ImageView" content-desc="重新生成回答" bounds="[320,740][400,800]" />',
        )
        clock2 = FakeClock()
        res_done = wait_for_completion(
            adb=SequenceDumpAdb([with_ai_reply_xml, with_ai_reply_xml]),  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt=multiline_prompt,
            config=CompletionConfig(initial_sleep=1.0, poll_interval=2.0, timeout=20.0),
            sleep_fn=clock2.sleep,
            clock_fn=clock2,
        )
        self.assertTrue(res_done.ok)
        self.assertEqual(
            res_done.reply_texts,
            ("以下是为您整理的评估结果：二手餐车与冰柜约需6000元，日均售出85份即可保本。",),
        )

    def test_active_chat_replies_containing_home_greeting_phrases_complete_normally(self) -> None:
        from droid_hands.apps import DOUBAO_PROFILE

        # 1. Standalone wait (no prompt, no baseline) on active Qwen chat where AI reply contains "我是千问！" heading
        active_qwen_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="你是谁？请详细介绍你的功能" bounds="[420,260][1040,340]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="我是千问！" bounds="[40,400][360,470]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="我是阿里巴巴研发的AI助手，支持长文写作、代码分析与生图。" bounds="[40,490][1040,900]" />',
        )
        clock1 = FakeClock()
        res_qwen = wait_for_completion(
            adb=SequenceDumpAdb([active_qwen_xml, active_qwen_xml, active_qwen_xml]),  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            config=CompletionConfig(initial_sleep=1.0, poll_interval=2.0, timeout=20.0),
            sleep_fn=clock1.sleep,
            clock_fn=clock1,
        )
        self.assertTrue(res_qwen.ok)
        self.assertEqual(res_qwen.completion_signal, "text_stable")
        self.assertIn("我是千问！", res_qwen.reply_preview)

        # 2. Standalone wait on active Doubao chat where AI reply contains a "### 为你推荐" Markdown heading
        active_doubao_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.larus.nova" text="周末去哪玩" bounds="[520,260][1040,340]" />',
            '<node class="android.widget.TextView" package="com.larus.nova" text="为你推荐" bounds="[40,400][300,460]" />',
            '<node class="android.widget.TextView" package="com.larus.nova" text="1. 西湖徒步路线；2. 良渚博物院半日游。" bounds="[40,480][1040,800]" />',
        )
        clock2 = FakeClock()
        res_db = wait_for_completion(
            adb=SequenceDumpAdb([active_doubao_xml, active_doubao_xml, active_doubao_xml]),  # type: ignore[arg-type]
            profile=DOUBAO_PROFILE,
            config=CompletionConfig(initial_sleep=1.0, poll_interval=2.0, timeout=20.0),
            sleep_fn=clock2.sleep,
            clock_fn=clock2,
        )
        self.assertTrue(res_db.ok)
        self.assertIn("为你推荐", res_db.reply_preview)

        # 3. Exact 4-char AI reply "我是千问。" below prompt bubble
        short_intro_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="你是谁？" bounds="[680,260][1040,340]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="我是千问。" bounds="[40,400][360,470]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[320,520][400,580]" />',
        )
        clock3 = FakeClock()
        res_short = wait_for_completion(
            adb=SequenceDumpAdb([short_intro_xml, short_intro_xml]),  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="你是谁？",
            config=CompletionConfig(initial_sleep=1.0, poll_interval=2.0, timeout=20.0),
            sleep_fn=clock3.sleep,
            clock_fn=clock3,
        )
        self.assertTrue(res_short.ok)
        self.assertEqual(res_short.reply_texts, ("我是千问。",))

    def test_code_block_markdown_table_middle_ellipsis_and_collapsed_prompt_echo(self) -> None:
        # 1. Code block ending in single-char closing brace `}` + inline code split
        code_prompt = "请解释这段代码：\n```javascript\nfunction add(a, b) {\n  return a + b;\n}\n```"
        code_only_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="请解释这段代码：" bounds="[380,260][1040,320]" />',
            '<node class="android.widget.TextView" text="javascript" bounds="[380,330][540,370]" />',
            '<node class="android.widget.TextView" text="复制代码" bounds="[900,330][1030,370]" />',
            '<node class="android.widget.TextView" text="function add(a, b) {" bounds="[380,380][1040,430]" />',
            '<node class="android.widget.TextView" text="return a + b;" bounds="[380,440][1040,490]" />',
            '<node class="android.widget.TextView" text="}" bounds="[380,500][440,550]" />',
        )
        self.assertEqual(extract_conversation_texts(parse_ui_nodes(code_only_xml), QWEN_PROFILE, prompt=code_prompt)[1], [])

        inline_prompt = "请检查 `check_ok` 函数的边界"
        inline_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="请检查" bounds="[420,260][520,310]" />',
            '<node class="android.widget.TextView" text="check_ok" bounds="[528,260][680,310]" />',
            '<node class="android.widget.TextView" text="函数的边界" bounds="[688,260][880,310]" />',
        )
        self.assertEqual(extract_conversation_texts(parse_ui_nodes(inline_xml), QWEN_PROFILE, prompt=inline_prompt)[1], [])

        # 2. Markdown table split into per-cell TextViews + subsequent AI table cell reply
        table_prompt = "请补全下表：\n| 机型 | 分辨率 |\n| :---: | :---: |\n| 小米10 | 1080x2340 |"
        table_only_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="请补全下表：" bounds="[380,260][1040,320]" />',
            '<node class="android.widget.TextView" text="机型" bounds="[400,340][560,400]" />',
            '<node class="android.widget.TextView" text="分辨率" bounds="[580,340][780,400]" />',
            '<node class="android.widget.TextView" text="小米10" bounds="[400,410][560,470]" />',
            '<node class="android.widget.TextView" text="1080x2340" bounds="[580,410][780,470]" />',
        )
        self.assertEqual(extract_conversation_texts(parse_ui_nodes(table_only_xml), QWEN_PROFILE, prompt=table_prompt)[1], [])

        # 3. Middle-ellipsis collapsed user bubble ("头部文字...尾部文字") + "展开" button
        long_prompt = "我28岁了刚裸辞不想再回去上班手里有3万块可支配存款想用这3w做点小生意比如摆摊卖小吃可行吗"
        mid_collapsed_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="我28岁了刚裸辞不想再回去上班...比如摆摊卖小吃可行吗" bounds="[320,260][1040,380]" />',
            '<node class="android.widget.TextView" text="展开" bounds="[940,390][1030,440]" />',
        )
        self.assertEqual(extract_conversation_texts(parse_ui_nodes(mid_collapsed_xml), QWEN_PROFILE, prompt=long_prompt)[1], [])

        # 4. Collapsed 5-line prompt (lines 4..5 hidden) followed by AI reply quoting hidden line 5
        five_line_prompt = (
            "请分析以下睡眠数据：\n"
            "周一：01:30 入睡\n"
            "周二：00:45 入睡\n"
            "周三：02:00 入睡\n"
            "周五：请总结规律和最佳起床时间"
        )
        collapsed_plus_reply_xml = _wrap_xml(
            '<node class="android.widget.TextView" text="请分析以下睡眠数据：" bounds="[380,260][1040,320]" />',
            '<node class="android.widget.TextView" text="周一：01:30 入睡" bounds="[380,330][1040,380]" />',
            '<node class="android.widget.TextView" text="周二：00:45 入睡" bounds="[380,390][1040,440]" />',
            '<node class="android.widget.TextView" text="展开" bounds="[940,445][1030,490]" />',
            '<node class="android.widget.TextView" text="根据你的记录，我的核心建议如下：" bounds="[40,540][960,600]" />',
            '<node class="android.widget.TextView" text="总结规律和最佳起床时间" bounds="[40,620][640,680]" />',
        )
        self.assertEqual(
            extract_conversation_texts(parse_ui_nodes(collapsed_plus_reply_xml), QWEN_PROFILE, prompt=five_line_prompt)[1],
            ["根据你的记录，我的核心建议如下：", "总结规律和最佳起床时间"],
        )

    def test_split_screen_or_miui_floating_window_aborts_with_observed_package(self) -> None:
        split_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="提问" bounds="[440,260][1040,340]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="千问回答完毕" bounds="[40,380][900,480]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[320,520][400,580]" />',
            '<node class="android.widget.TextView" package="com.tencent.mm" text="微信私密悬浮小窗消息" bounds="[120,700][960,1400]" />',
        )
        clock = FakeClock()
        res = wait_for_completion(
            adb=SequenceDumpAdb([split_xml, split_xml]),  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="提问",
            config=CompletionConfig(initial_sleep=0.0, poll_interval=1.0, timeout=10.0),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res.ok)
        self.assertEqual((res.status, res.reason, res.observed_package), ("needs_agent", "WRONG_FOREGROUND_APP", "com.tencent.mm"))

    def test_deepseek_ghost_stop_ignored_when_done_and_idle_voice_visible(self) -> None:
        from droid_hands.completion import _analyze_turn_state

        streaming_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.deepseek.chat" text="提问" bounds="[231,311][996,449]" />',
            '<node class="android.widget.TextView" package="com.deepseek.chat" text="正在输出部分正文" bounds="[63,637][1022,780]" />',
            '<node class="android.view.View" package="com.deepseek.chat" content-desc="切换至语音" bounds="[819,2145][886,2213]" />',
            '<node class="android.view.View" package="com.deepseek.chat" content-desc="停止" clickable="false" enabled="true" bounds="[949,2159][991,2201]" />',
        )
        _, _, busy_stream, *_ = _analyze_turn_state(
            parse_ui_nodes(streaming_xml), DEEPSEEK_PROFILE, prompt="提问", expected_pkg="com.deepseek.chat"
        )
        self.assertTrue(busy_stream)

        finished_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.deepseek.chat" text="提问" bounds="[231,311][996,449]" />',
            '<node class="android.widget.TextView" package="com.deepseek.chat" text="已思考（用时 1 秒）" bounds="[63,539][462,608]" />',
            '<node class="android.widget.TextView" package="com.deepseek.chat" text="完整回答正文内容。" bounds="[63,637][1022,930]" />',
            '<node class="android.view.View" package="com.deepseek.chat" content-desc="重新生成" clickable="false" bounds="[964,980][1017,1033]" />',
            '<node class="android.view.View" package="com.deepseek.chat" content-desc="切换至语音" bounds="[819,2145][886,2213]" />',
            '<node class="android.view.View" package="com.deepseek.chat" content-desc="停止" clickable="false" enabled="true" bounds="[949,2159][991,2201]" />',
        )
        _, novel, busy_done, _, has_done, done_hit, has_reply = _analyze_turn_state(
            parse_ui_nodes(finished_xml), DEEPSEEK_PROFILE, prompt="提问", expected_pkg="com.deepseek.chat"
        )
        self.assertFalse(busy_done)
        self.assertTrue(has_done)
        self.assertEqual(done_hit, "desc=重新生成")
        self.assertTrue(has_reply)
        self.assertIn("完整回答正文内容。", novel)

    def test_qwen_blank_home_with_promo_badge_still_has_no_conversation(self) -> None:
        from droid_hands.chat import summarize_chat_readiness

        home_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="嗨，我是千问，写文档、理思路、做规划，或者是找点创作灵感，交给我就没错。现在我们从哪里开始？" bounds="[33,481][1047,697]" />',
            '<node class="android.widget.FrameLayout" package="com.aliyun.tongyi" content-desc="播放朗读" clickable="true" bounds="[50,758][138,846]" />',
            '<node class="android.widget.FrameLayout" package="com.aliyun.tongyi" content-desc="分享回答" clickable="true" bounds="[149,758][237,846]" />',
            '<node class="android.widget.FrameLayout" package="com.aliyun.tongyi" content-desc="复制回答" clickable="true" bounds="[248,758][336,846]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="AI生视频" bounds="[687,1866][825,1908]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="未知活动首免" bounds="[836,1867][1063,1908]" />',
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" text="发消息..." clickable="true" bounds="[33,1970][1036,2097]" />',
        )
        readiness = summarize_chat_readiness(parse_ui_nodes(home_xml), QWEN_PROFILE)
        self.assertTrue(readiness["ready_to_send"])
        self.assertFalse(readiness["has_conversation"])

    def test_qwen_tool_busy_pills_block_premature_completion_without_heading_false_positive(self) -> None:
        from droid_hands.completion import _analyze_turn_state

        # Active Qwen Code Interpreter pills (`分析任务 >` / `执行代码 >`) with NO stop button
        # must keep `is_busy=True` and `has_reply=False` until `重新生成回答` renders.
        pill_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="帮我整理期末复习卷" bounds="[172,599][1047,900]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="执行代码 &gt;" bounds="[72,1832][240,1884]" />',
        )
        _, novel1, busy1, busy_hit1, has_done1, _, has_reply1 = _analyze_turn_state(
            parse_ui_nodes(pill_xml), QWEN_PROFILE, prompt="帮我整理期末复习卷", expected_pkg="com.aliyun.tongyi"
        )
        self.assertTrue(busy1)
        self.assertEqual(busy_hit1, "text=执行代码")
        self.assertFalse(has_done1)
        self.assertFalse(has_reply1)
        self.assertEqual(novel1, [])

        # Once the reply finishes (`重新生成回答` rendered), even a collapsed `分析任务` pill does not keep it busy.
        done_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="帮我整理期末复习卷" bounds="[172,300][1047,500]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="分析任务" bounds="[72,540][224,592]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="已生成完整复习卷清样，包含四大板块与参考答案。" bounds="[33,620][1047,900]" />',
            '<node class="android.widget.FrameLayout" package="com.aliyun.tongyi" content-desc="重新生成回答" clickable="true" bounds="[347,1811][435,1899]" />',
        )
        _, novel2, busy2, _, has_done2, _, has_reply2 = _analyze_turn_state(
            parse_ui_nodes(done_xml), QWEN_PROFILE, prompt="帮我整理期末复习卷", expected_pkg="com.aliyun.tongyi"
        )
        self.assertFalse(busy2)
        self.assertTrue(has_done2)
        self.assertTrue(has_reply2)
        self.assertTrue(any("复习卷清样" in t for t in novel2))

        # Markdown headings mentioning `分析任务` or `执行代码` must NEVER false-trigger tool busy!
        heading_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="给我开发步骤" bounds="[172,300][1047,420]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="一、分析任务" bounds="[33,500][500,560]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="1. 执行代码步骤" bounds="[33,600][500,660]" />',
        )
        _, novel3, busy3, _, _, _, has_reply3 = _analyze_turn_state(
            parse_ui_nodes(heading_xml), QWEN_PROFILE, prompt="给我开发步骤", expected_pkg="com.aliyun.tongyi"
        )
        self.assertFalse(busy3)
        self.assertTrue(has_reply3)
        self.assertIn("一、分析任务", novel3)
        self.assertIn("1. 执行代码步骤", novel3)


if __name__ == "__main__":
    unittest.main()
