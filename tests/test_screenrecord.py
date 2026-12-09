from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from droid_hands.__main__ import build_parser
from droid_hands.apps import QWEN_PROFILE
from droid_hands.chat import ChatResult, SendResult, auto_chat
from droid_hands.completion import CompletionResult
from droid_hands.screenrecord import (
    AutoRecorder,
    DEFAULT_RECORD_BIT_RATE,
    RECORD_SHOWCASE_SWIPE,
    ScreenRecordError,
    ScreenRecorder,
    create_recorder,
    has_reply_bottom_toolbar,
    record_screen,
    screenrecord,
    scroll_recording_to_bottom,
    verify_mp4,
)
from droid_hands.screenshot import CropReport, ScreenshotArtifact
from droid_hands.xml_ui import UiNode


def _node(
    cls="android.widget.TextView",
    text="",
    desc="",
    bounds=(80, 500, 900, 600),
    pkg="com.aliyun.tongyi",
):
    return UiNode(
        cls=cls,
        package=pkg,
        resource_id="",
        text=text,
        desc=desc,
        bounds=bounds,
        clickable=False,
        enabled=True,
    )


class FakeRecordingAdb:
    def __init__(self, serial="192.0.2.10:5555") -> None:
        self.serial = serial
        self._is_real_subprocess = False
        self.commands = []
        self.active = True
        self.pulled = False

    def shell(self, command, **kwargs):
        self.commands.append(command)
        if command.startswith("/system/bin/screenrecord"):
            return SimpleNamespace(stdout="24680\n", returncode=0)
        if "then kill -2 24680;" in command:
            self.active = False
        is_probe = command.startswith(("kill -0", "tr "))
        return SimpleNamespace(stdout="", returncode=int(is_probe and not self.active))

    def run(self, *args, **kwargs):
        self.commands.append(args)
        if args[0] == "pull":
            Path(args[2]).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 30)
            self.pulled = True


class ScreenRecordUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_verify_mp4_header_and_ffprobe(self) -> None:
        mp4 = self.root / "clip.mp4"
        mp4.write_bytes(b"not-an-mp4-header-at-all")
        with self.assertRaises(ScreenRecordError):
            verify_mp4(mp4, probe=False)

        mp4.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"0" * 24)
        with patch("shutil.which", return_value="/fake/ffprobe"), patch("subprocess.run") as mock_run:
            mock_run.return_value = SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"streams": [{"codec_type": "video"}], "format": {"duration": "4.2"}}),
            )
            verify_mp4(mp4, probe=True)

            mock_run.return_value = SimpleNamespace(returncode=0, stdout="corrupt-json")
            with self.assertRaises(ScreenRecordError):
                verify_mp4(mp4, probe=True)

    def test_screenrecorder_lifecycle_remote_prefix_and_cleanup(self) -> None:
        adb = FakeRecordingAdb()
        out = self.root / "clean.mp4"
        with screenrecord(adb, out, seconds=30, probe=False, backend="screenrecord", sleep=lambda _: None):
            self.assertFalse(out.exists())
        self.assertTrue(out.is_file())
        self.assertTrue(adb.pulled)
        self.assertTrue(
            any(
                isinstance(cmd, str)
                and f"--bit-rate {DEFAULT_RECORD_BIT_RATE}" in cmd
                and "/sdcard/droid-hands-" in cmd
                for cmd in adb.commands
            )
        )
        self.assertTrue(adb.commands[-1].startswith("rm -f /sdcard/droid-hands-"))

    def test_screenrecorder_bit_rate_validation_and_pull_error_preservation(self) -> None:
        adb = FakeRecordingAdb()
        out = self.root / "bad.mp4"
        with self.assertRaises(ScreenRecordError):
            ScreenRecorder(adb, out, seconds=10, bit_rate=True)  # type: ignore[arg-type]
        with self.assertRaises(ScreenRecordError):
            ScreenRecorder(adb, out, seconds=181)

        rec = ScreenRecorder(adb, out, seconds=10, probe=False, sleep=lambda _: None)
        rec.start()

        def failing_run(*args, **kwargs):
            raise RuntimeError("adb pull interrupted")

        def failing_rm(cmd, **kwargs):
            if cmd.startswith("rm -f "):
                raise RuntimeError("rm failed after pull error")
            return SimpleNamespace(stdout="", returncode=0)

        adb.run = failing_run  # type: ignore[method-assign]
        adb.shell = failing_rm  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "adb pull interrupted"):
            rec.pull_and_verify()

    def test_auto_recorder_falls_back_to_screenrecord(self) -> None:
        adb = FakeRecordingAdb()
        out = self.root / "auto.mp4"
        rec = AutoRecorder(adb, out, seconds=20, probe=False, backend="auto", sleep=lambda _: None)
        rec.start()
        self.assertEqual(rec.backend_used, "screenrecord")
        self.assertIsInstance(rec._delegate, ScreenRecorder)
        rec.stop(verify_running=True)
        rec.pull_and_verify()
        self.assertTrue(out.is_file())

    def test_auto_recorder_rejects_invalid_backend(self) -> None:
        adb = FakeRecordingAdb()
        with self.assertRaises(ScreenRecordError):
            create_recorder(adb, self.root / "x.mp4", seconds=10, backend="unknown")

    def test_has_reply_bottom_toolbar_excludes_qwen_welcome_card(self) -> None:
        welcome_nodes = [
            _node(text="嗨，我是千问", bounds=(80, 420, 700, 500)),
            _node(desc="播放朗读", bounds=(80, 620, 150, 700)),
            _node(desc="复制回答", bounds=(160, 620, 230, 700)),
            _node(desc="分享回答", bounds=(240, 620, 310, 700)),
        ]
        self.assertFalse(has_reply_bottom_toolbar(welcome_nodes, QWEN_PROFILE, expected_pkg=QWEN_PROFILE.package or ""))

        done_nodes = welcome_nodes + [_node(desc="重新生成回答", bounds=(320, 1500, 400, 1580))]
        self.assertTrue(has_reply_bottom_toolbar(done_nodes, QWEN_PROFILE, expected_pkg=QWEN_PROFILE.package or ""))

    def test_scroll_recording_to_bottom_skips_short_and_glides_long(self) -> None:
        adb = MagicMock()
        adb.active_agent = None
        short_nodes = [
            _node(text="简短回答", bounds=(80, 500, 800, 620)),
            _node(desc="重新生成回答", bounds=(320, 760, 400, 840)),
        ]
        pages, latest = scroll_recording_to_bottom(
            adb,
            QWEN_PROFILE,
            initial_nodes=short_nodes,
            foreground_pkg=QWEN_PROFILE.package or "",
            sleep_fn=lambda _: None,
        )
        self.assertEqual(pages, 0)
        self.assertEqual(latest, short_nodes)
        adb.swipe.assert_not_called()

        # Long answer: uses active agent zero-velocity drag until bottom toolbar appears on page 2.
        agent = MagicMock()
        agent.is_connected = True
        adb.active_agent = agent
        page1 = [_node(text="规则一：第一段内容", bounds=(80, 400, 960, 700))]
        page2 = [_node(text="规则三：中间段内容", bounds=(80, 400, 960, 700))]
        page3 = [
            _node(text="规则五：末尾总结", bounds=(80, 400, 960, 700)),
            _node(desc="点赞", bounds=(180, 1450, 250, 1520)),
        ]
        adb.dump_ui_nodes.side_effect = [page2, page3]
        pages, latest = scroll_recording_to_bottom(
            adb,
            QWEN_PROFILE,
            initial_nodes=page1,
            foreground_pkg=QWEN_PROFILE.package or "",
            sleep_fn=lambda _: None,
        )
        self.assertEqual(pages, 2)
        self.assertEqual(latest, page3)
        self.assertEqual(agent.drag.call_count, 2)
        self.assertEqual(agent.drag.call_args_list[0].args, RECORD_SHOWCASE_SWIPE)

    def test_scroll_recording_to_bottom_stops_at_physical_bottom(self) -> None:
        adb = MagicMock()
        adb.active_agent = None
        page1 = [_node(text="第一页长内容", bounds=(80, 400, 960, 700))]
        page2 = [_node(text="最后一页无底栏内容", bounds=(80, 400, 960, 700))]
        adb.dump_ui_nodes.side_effect = [page2, page2]
        pages, _ = scroll_recording_to_bottom(
            adb,
            QWEN_PROFILE,
            initial_nodes=page1,
            foreground_pkg=QWEN_PROFILE.package or "",
            sleep_fn=lambda _: None,
        )
        self.assertEqual(pages, 2)
        self.assertEqual(adb.swipe.call_count, 2)

    def test_record_screen_fixed_duration_and_scroll_mode(self) -> None:
        adb = FakeRecordingAdb()
        out = self.root / "standalone.mp4"
        sleeps = []
        res = record_screen(
            adb,  # type: ignore[arg-type]
            out,
            seconds=6,
            backend="screenrecord",
            verify_video=False,
            sleep_fn=sleeps.append,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["video_path"], str(out))
        self.assertEqual(res["backend"], "screenrecord")
        self.assertIn(6.0, sleeps)
        self.assertTrue(out.is_file())

    def test_auto_chat_with_record_out_path_preserves_clean_order(self) -> None:
        events = []
        adb = FakeRecordingAdb()
        png_out = self.root / "reply.png"
        mp4_out = self.root / "reply.mp4"

        class FakeRecorder:
            def start(self):
                events.append("rec_start")

            def stop(self, *, verify_running=True):
                events.append(("rec_stop", verify_running))

            def pull_and_verify(self):
                events.append("rec_pull")
                mp4_out.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 24)

            def cleanup(self, *, suppress_errors=False):
                events.append("rec_cleanup")

        def fake_send_prompt(**kwargs):
            events.append(("send_prompt", kwargs.get("restore_ime_before_send")))
            kwargs["before_send"]()
            return SendResult(
                ok=True,
                status="sent",
                reason="PROMPT_SENT",
                serial=adb.serial,
                app="qwen",
                package=QWEN_PROFILE.package,
                ime_restored=True,
                keyboard_hidden=True,
            )

        def fake_wait(**kwargs):
            events.append("wait")
            return CompletionResult(
                ok=True,
                status="completed",
                reason="COMPLETED",
                completion_signal="done_marker",
                polls=2,
                elapsed_sec=3.0,
                reply_preview="完整回复内容",
                last_nodes=(_node(text="规则一：内容"),),
            )

        def fake_scroll(adb_arg, profile_arg, **kwargs):
            events.append("scroll")
            return 1, [_node(text="规则五：末尾"), _node(desc="重新生成回答", bounds=(320, 1500, 400, 1580))]

        def fake_capture(**kwargs):
            events.append("capture")
            png_out.write_bytes(b"\x89PNG\r\n\x1a\n")
            return [
                ScreenshotArtifact(
                    path=str(png_out),
                    crop=CropReport(
                        input_size=(1080, 2340),
                        output_size=(1080, 2222),
                        crop_box=(0, 86, 1080, 2308),
                        mode_used="normal",
                        detected_ime_bar=False,
                    ),
                    page_index=0,
                )
            ]

        with (
            patch("droid_hands.chat.create_recorder", return_value=FakeRecorder()),
            patch("droid_hands.chat.send_prompt", side_effect=fake_send_prompt),
            patch("droid_hands.chat.wait_for_completion", side_effect=fake_wait),
            patch("droid_hands.chat.scroll_recording_to_bottom", side_effect=fake_scroll),
            patch("droid_hands.chat.capture_clean", side_effect=fake_capture),
        ):
            res: ChatResult = auto_chat(
                adb=adb,  # type: ignore[arg-type]
                prompt="总结这五条规则",
                out_path=png_out,
                app="qwen",
                sleep_fn=lambda _: None,
                record_out_path=mp4_out,
                record_seconds=60,
                record_tail_seconds=1.0,
                record_scroll_to_bottom=True,
                verify_video=False,
            )

        self.assertTrue(res.ok)
        self.assertEqual(res.video_path, str(mp4_out))
        self.assertEqual(res.to_dict()["video_path"], str(mp4_out))
        self.assertTrue(mp4_out.is_file())
        self.assertEqual(events[0], ("send_prompt", True))
        self.assertEqual(events[1], "rec_start")
        self.assertEqual(events[2], "wait")
        self.assertEqual(events[3], "scroll")
        self.assertEqual(events[4], ("rec_stop", True))
        self.assertIn("capture", events[5:])
        self.assertIn("rec_pull", events[5:])
        self.assertNotIn("rec_cleanup", events)

    def test_cli_parser_supports_record_and_chat_record_out(self) -> None:
        parser = build_parser()
        rec_args = parser.parse_args(
            ["record", "--out", "/tmp/demo.mp4", "--seconds", "25", "--scroll-to-bottom", "--app", "qwen"]
        )
        self.assertEqual(rec_args.command, "record")
        self.assertEqual(rec_args.seconds, 25)
        self.assertTrue(rec_args.scroll_to_bottom)
        self.assertEqual(rec_args.app, "qwen")

        chat_args = parser.parse_args(
            [
                "chat",
                "--prompt",
                "hello",
                "--out",
                "/tmp/a.png",
                "--record-out",
                "/tmp/a.mp4",
                "--record-backend",
                "scrcpy",
                "--no-record-scroll",
            ]
        )
        self.assertEqual(chat_args.command, "chat")
        self.assertEqual(chat_args.record_out, "/tmp/a.mp4")
        self.assertEqual(chat_args.record_backend, "scrcpy")
        self.assertTrue(chat_args.no_record_scroll)


if __name__ == "__main__":
    unittest.main()
