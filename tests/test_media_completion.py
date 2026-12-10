from __future__ import annotations

import unittest

from droid_hands.__main__ import build_parser
from droid_hands.adb import DeviceStateSnapshot
from droid_hands.apps import QWEN_PROFILE
from droid_hands.completion import find_media_image_nodes, wait_for_media_completion
from droid_hands.xml_ui import UiNode


def _qnode(
    cls="android.widget.TextView",
    text="",
    desc="",
    bounds=(80, 400, 900, 500),
    clickable=False,
    enabled=True,
):
    return UiNode(
        cls=cls,
        package="com.aliyun.tongyi",
        resource_id="",
        text=text,
        desc=desc,
        bounds=bounds,
        clickable=clickable,
        enabled=enabled,
    )


class FakeMediaAdb:
    def __init__(self, xml_sequence):
        self.serial = "192.0.2.20:5555"
        self.active_agent = None
        self.nodes_seq = list(xml_sequence)
        self.state = DeviceStateSnapshot(
            wakefulness="Awake",
            locked=False,
            notification_shade_open=False,
            foreground_package="com.aliyun.tongyi",
            foreground_activity=".MainActivity",
            current_ime="com.sohu.inputmethod.sogou.xiaomi/.SogouIME",
        )

    def ensure_agent(self):
        return None

    def get_device_state(self, include_ime: bool = False):
        return self.state

    def dump_ui_nodes(self):
        if len(self.nodes_seq) > 1:
            return self.nodes_seq.pop(0)
        return self.nodes_seq[0]


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.now += max(0.0, float(sec))


class MediaCompletionTests(unittest.TestCase):
    def test_turn2_busy_to_idle_completes_without_done_count_increase(self) -> None:
        # Turn 1's toolbar scrolled out, so Turn 2 has done_now == 1 <= baseline_done_count (3).
        clock = FakeClock()
        baseline_nodes = [
            _qnode(cls="android.widget.ImageView", bounds=(72, 230, 770, 1160), clickable=True),
            _qnode(text="变高清", bounds=(210, 1080, 320, 1130)),
            _qnode(desc="重新生成回答", bounds=(320, 1220, 400, 1300)),
        ]
        busy_nodes = [
            _qnode(text="正在绘制中，请稍候", bounds=(80, 600, 420, 660)),
            _qnode(desc="停止生成", bounds=(920, 2060, 1020, 2180), clickable=True),
        ]
        turn2_ready_nodes = [
            _qnode(text="没问题，已换成纯白背景：", bounds=(80, 400, 780, 470)),
            _qnode(cls="android.widget.ImageView", bounds=(72, 820, 1008, 1780), clickable=True),
            _qnode(text="变高清", bounds=(210, 1700, 320, 1760)),
            _qnode(desc="重新生成回答", bounds=(320, 1820, 400, 1900)),
        ]
        adb = FakeMediaAdb([busy_nodes, turn2_ready_nodes, turn2_ready_nodes])
        res = wait_for_media_completion(
            adb,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt="把背景换成纯白",
            baseline_nodes=baseline_nodes,
            baseline_done_count=3,
            timeout=120.0,
            initial_sleep=4.0,
            poll_interval=2.5,
            render_settle_sec=2.0,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.completion_signal, "busy_to_idle+media")
        self.assertLess(res.elapsed_sec, 15.0)
        media_hits = find_media_image_nodes(res.last_nodes, expected_pkg=QWEN_PROFILE.package)
        self.assertEqual(media_hits[0].bounds, (72, 820, 1008, 1780))

    def test_fast_turn2_completes_via_media_appeared(self) -> None:
        clock = FakeClock()
        baseline_nodes = [
            _qnode(cls="android.widget.ImageView", bounds=(72, 230, 770, 1160), clickable=True),
        ]
        ready_nodes = [
            _qnode(text="已完成方案 B 配色替换：", bounds=(80, 380, 720, 450)),
            _qnode(cls="android.widget.ImageView", bounds=(72, 540, 820, 1480), clickable=True),
            _qnode(text="变高清", bounds=(210, 1400, 320, 1460)),
            _qnode(desc="重新生成回答", bounds=(320, 1540, 400, 1620)),
        ]
        adb = FakeMediaAdb([ready_nodes, ready_nodes, ready_nodes])
        res = wait_for_media_completion(
            adb,  # type: ignore[arg-type]
            QWEN_PROFILE,
            baseline_nodes=baseline_nodes,
            baseline_done_count=4,
            timeout=60.0,
            initial_sleep=3.0,
            poll_interval=2.0,
            render_settle_sec=1.0,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.completion_signal, "media_appeared")

    def test_never_completes_while_generating(self) -> None:
        clock = FakeClock()
        busy_forever = [
            _qnode(text="图片生成中", bounds=(80, 500, 320, 560)),
            _qnode(cls="android.widget.ImageView", bounds=(72, 600, 800, 1400), clickable=True),
            _qnode(desc="停止", bounds=(920, 2060, 1020, 2180), clickable=True),
        ]
        adb = FakeMediaAdb([busy_forever])
        res = wait_for_media_completion(
            adb,  # type: ignore[arg-type]
            QWEN_PROFILE,
            timeout=10.0,
            initial_sleep=2.0,
            poll_interval=2.5,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "timeout")
        self.assertEqual(res.reason, "STILL_GENERATING")

    def test_finished_image_with_intro_phrase_ma_shang_cheng_xian_completes(self) -> None:
        clock = FakeClock()
        baseline_nodes = [
            _qnode(cls="android.widget.EditText", text="", bounds=(33, 2000, 1036, 2120)),
        ]
        finished_qwen_nodes = [
            _qnode(text="好嘞！这就为您制作一张纯天空蓝色背景的3D黏土柴犬书签卡片，马上呈现！", bounds=(33, 272, 1047, 416)),
            _qnode(cls="android.widget.ImageView", bounds=(72, 471, 774, 1407), clickable=True),
            _qnode(text="变高清", bounds=(261, 1332, 360, 1371)),
            _qnode(desc="重新生成回答", bounds=(347, 1811, 435, 1899), clickable=True),
        ]
        adb = FakeMediaAdb([finished_qwen_nodes, finished_qwen_nodes, finished_qwen_nodes])
        res = wait_for_media_completion(
            adb,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt="帮我画一只可爱的3D黏土盲盒柴犬书签卡片",
            baseline_nodes=baseline_nodes,
            baseline_done_count=0,
            timeout=30.0,
            initial_sleep=2.0,
            poll_interval=2.0,
            render_settle_sec=0.5,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.completion_signal, "done_marker+media")

    def test_wait_cli_media_flag(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["wait", "--app", "qwen", "--media", "--timeout", "90"])
        self.assertEqual(args.command, "wait")
        self.assertTrue(args.media)
        self.assertEqual(args.timeout, 90.0)

    def test_media_failure_card_and_safety_refusal_abort_immediately(self) -> None:
        clock = FakeClock()
        baseline_nodes = [
            _qnode(text="生成失败，请稍后重试", bounds=(180, 320, 620, 380)),
            _qnode(cls="android.widget.EditText", text="", bounds=(33, 2000, 1036, 2120)),
        ]
        # Turn 2 has a NEW failure card in addition to baseline's stale one -> instant MEDIA_GENERATION_FAILED
        fail_nodes = [
            _qnode(text="生成失败，请稍后重试", bounds=(180, 320, 620, 380)),
            _qnode(text="当前内容无法生成，请修改后重试", bounds=(80, 900, 820, 960)),
            _qnode(desc="重新生成回答", bounds=(347, 1811, 435, 1899), clickable=True),
        ]
        adb = FakeMediaAdb([fail_nodes])
        res = wait_for_media_completion(
            adb,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt="帮我生成一张美甲图",
            baseline_nodes=baseline_nodes,
            baseline_done_count=0,
            timeout=90.0,
            initial_sleep=1.0,
            poll_interval=2.0,
            render_settle_sec=0.0,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.reason, "MEDIA_GENERATION_FAILED")
        self.assertIn("当前内容无法生成", res.reply_preview)
        self.assertEqual(res.polls, 1)

    def test_stale_baseline_failure_card_does_not_abort_new_turn(self) -> None:
        clock = FakeClock()
        baseline_nodes = [
            _qnode(text="生成失败，请稍后重试", bounds=(180, 320, 620, 380)),
        ]
        turn2_ready = [
            _qnode(text="生成失败，请稍后重试", bounds=(180, 320, 620, 380)),
            _qnode(cls="android.widget.ImageView", bounds=(72, 650, 774, 1550), clickable=True),
            _qnode(text="变高清", bounds=(261, 1480, 360, 1520)),
            _qnode(desc="重新生成回答", bounds=(347, 1811, 435, 1899), clickable=True),
        ]
        adb = FakeMediaAdb([turn2_ready, turn2_ready])
        res = wait_for_media_completion(
            adb,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt="重新画一张",
            baseline_nodes=baseline_nodes,
            baseline_done_count=0,
            timeout=30.0,
            initial_sleep=1.0,
            poll_interval=2.0,
            render_settle_sec=0.0,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.completion_signal, "done_marker+media")

    def test_below_the_fold_scroll_probe_discovers_finished_image_and_failure(self) -> None:
        class FakeScrollableMediaAdb(FakeMediaAdb):
            def __init__(self, initial_nodes, scrolled_nodes):
                super().__init__([initial_nodes] * 20)
                self.scrolled = False
                self.swipes = []
                self.scrolled_nodes = scrolled_nodes

            def swipe(self, *args, **kwargs):
                self.swipes.append(args)
                self.scrolled = True

            def dump_ui_nodes(self):
                if self.scrolled:
                    return list(self.scrolled_nodes)
                return super().dump_ui_nodes()

        long_prompt_only = [
            _qnode(text="很长的冬日穿搭平拍提示词占据了整个首屏", bounds=(172, 260, 1047, 1620)),
            _qnode(text="没问题，这就为您打造一组冬日穿搭大片！", bounds=(33, 1660, 1047, 1820)),
        ]
        revealed_image = [
            _qnode(cls="android.widget.ImageView", bounds=(72, 471, 774, 1407), clickable=True),
            _qnode(text="变高清", bounds=(261, 1332, 360, 1371)),
            _qnode(desc="重新生成回答", bounds=(347, 1811, 435, 1899), clickable=True),
        ]
        clock1 = FakeClock()
        adb1 = FakeScrollableMediaAdb(long_prompt_only, revealed_image)
        res1 = wait_for_media_completion(
            adb1,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt="很长的冬日穿搭平拍提示词占据了整个首屏",
            baseline_nodes=[],
            baseline_done_count=0,
            timeout=20.0,
            initial_sleep=2.0,
            poll_interval=4.0,
            render_settle_sec=0.0,
            sleep_fn=clock1.sleep,
            clock_fn=clock1,
        )
        self.assertTrue(res1.ok, res1.message)
        self.assertEqual(res1.completion_signal, "scroll_probe+media")
        self.assertGreaterEqual(len(adb1.swipes), 1)

        # Also verify scroll probe uncovering a hidden below-the-fold failure card
        revealed_fail = [
            _qnode(text="生成失败，请稍后重试", bounds=(200, 1100, 700, 1160)),
            _qnode(desc="重新生成回答", bounds=(347, 1811, 435, 1899), clickable=True),
        ]
        clock2 = FakeClock()
        adb2 = FakeScrollableMediaAdb(long_prompt_only, revealed_fail)
        res2 = wait_for_media_completion(
            adb2,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt="很长的冬日穿搭平拍提示词占据了整个首屏",
            baseline_nodes=[],
            baseline_done_count=0,
            timeout=12.0,
            initial_sleep=2.0,
            poll_interval=4.0,
            render_settle_sec=0.0,
            sleep_fn=clock2.sleep,
            clock_fn=clock2,
        )
        self.assertFalse(res2.ok)
        self.assertEqual(res2.reason, "MEDIA_GENERATION_FAILED")
        self.assertGreaterEqual(len(adb2.swipes), 1)

    def test_turn2_shifted_old_image_and_loading_placeholder_never_false_completes(self) -> None:
        """
        Regression for multi-turn Turn 2 (#13 / #15): when Turn 1's finished image + `变高清`
        shift upward above Turn 2's prompt bubble and Turn 2 shows an unready loading skeleton
        below, wait_for_media_completion MUST NOT exit early via `media_appeared` until Turn 2's
        own finished image + ready/done badge appear.
        """
        prompt2 = "再生成一张9:16竖屏适配手机锁屏的2027新年冬日壁纸变体"
        baseline_nodes = [
            _qnode(cls="android.widget.ImageView", bounds=(72, 600, 767, 1500), clickable=True),
            _qnode(text="变高清", bounds=(210, 1420, 320, 1470)),
            _qnode(desc="重新生成回答", bounds=(347, 1560, 435, 1648), clickable=True),
        ]
        # Polls 1-3: Turn 1 shifted up + Turn 2 prompt bubble + Turn 2 unready loading placeholder
        loading_turn2 = [
            _qnode(cls="android.widget.ImageView", bounds=(72, 220, 767, 1120), clickable=True),
            _qnode(text="变高清", bounds=(210, 1040, 320, 1090)),
            _qnode(desc="重新生成回答", bounds=(347, 1140, 435, 1210), clickable=True),
            _qnode(text=prompt2, bounds=(220, 1240, 1047, 1360)),
            _qnode(cls="android.widget.FrameLayout", bounds=(72, 1390, 598, 1920), clickable=True),
        ]
        # Poll 4-5: Turn 2 actually finishes and renders its own image + 变高清 + 重新生成回答
        finished_turn2 = [
            _qnode(text="没问题，这就继续为您创作一张竖屏锁屏壁纸！", bounds=(33, 272, 1047, 416)),
            _qnode(cls="android.widget.FrameLayout", bounds=(72, 471, 598, 1407), clickable=True),
            _qnode(text="变高清", bounds=(261, 1332, 360, 1371)),
            _qnode(desc="重新生成回答", bounds=(347, 1811, 435, 1899), clickable=True),
        ]

        clock = FakeClock()
        adb = FakeMediaAdb([loading_turn2, loading_turn2, loading_turn2, finished_turn2, finished_turn2, finished_turn2])
        res = wait_for_media_completion(
            adb,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt=prompt2,
            baseline_nodes=baseline_nodes,
            baseline_done_count=1,
            timeout=90.0,
            initial_sleep=4.0,
            poll_interval=2.5,
            render_settle_sec=0.0,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok, res.message)
        self.assertGreaterEqual(res.polls, 5)
        media_hits = find_media_image_nodes(res.last_nodes, expected_pkg=QWEN_PROFILE.package)
        self.assertEqual(media_hits[0].bounds, (72, 471, 598, 1407))

        # Pure vertical shift of Turn 1 with prompt=None must also NOT false-complete
        shifted_only = [
            _qnode(cls="android.widget.ImageView", bounds=(72, 240, 767, 1140), clickable=True),
            _qnode(text="变高清", bounds=(210, 1060, 320, 1110)),
            _qnode(desc="重新生成回答", bounds=(347, 1180, 435, 1260), clickable=True),
        ]
        clock2 = FakeClock()
        adb2 = FakeMediaAdb([shifted_only, shifted_only, shifted_only, finished_turn2, finished_turn2])
        res2 = wait_for_media_completion(
            adb2,  # type: ignore[arg-type]
            QWEN_PROFILE,
            prompt=None,
            baseline_nodes=baseline_nodes,
            baseline_done_count=1,
            timeout=90.0,
            initial_sleep=4.0,
            poll_interval=2.5,
            render_settle_sec=0.0,
            scroll_probe_on_idle=False,
            sleep_fn=clock2.sleep,
            clock_fn=clock2,
        )
        self.assertTrue(res2.ok, res2.message)
        self.assertGreaterEqual(res2.polls, 5)
        self.assertEqual(find_media_image_nodes(res2.last_nodes, expected_pkg=QWEN_PROFILE.package)[0].bounds, (72, 471, 598, 1407))


if __name__ == "__main__":
    unittest.main()
