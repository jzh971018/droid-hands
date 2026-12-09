from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from droid_hands.__main__ import build_parser
from droid_hands.adb import AdbError
from droid_hands.apps import QWEN_PROFILE
from droid_hands.media import (
    LONG_PROMPT_CHAR_THRESHOLD,
    attach_image_session,
    capture_image_result,
    frame_long_prompt_sent_bubble,
    is_image_lightbox_open,
    scroll_composer_to_top,
)
from droid_hands.screenshot import STANDARD_HEIGHT, STANDARD_WIDTH
from droid_hands.xml_ui import UiNode, detect_safety_or_blocker


def _node(
    cls="android.widget.TextView",
    text="",
    desc="",
    bounds=(80, 400, 900, 500),
    clickable=False,
    enabled=True,
    pkg="com.aliyun.tongyi",
):
    return UiNode(
        cls=cls,
        package=pkg,
        resource_id="",
        text=text,
        desc=desc,
        bounds=bounds,
        clickable=clickable,
        enabled=enabled,
    )


def _valid_png_bytes(w=STANDARD_WIDTH, h=STANDARD_HEIGHT) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (240, 240, 240)).save(buf, format="PNG")
    return buf.getvalue()


class MediaModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_attach_image_session_confirms_and_cleans_up_on_exception(self) -> None:
        base_img = self.root / "base.png"
        base_img.write_bytes(_valid_png_bytes(200, 200))

        shell_cmds = []
        run_cmds = []

        class FakeAttachAdb:
            serial = "192.0.2.50:5555"
            active_agent = None

            def ensure_agent(self):
                return None

            def run(self, *args, **kwargs):
                run_cmds.append(args)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def shell(self, cmd, **kwargs):
                shell_cmds.append(cmd)
                if cmd.startswith("content query "):
                    return SimpleNamespace(returncode=0, stdout="Row: 0 _id=987654\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="Status: ok\n", stderr="")

            def dump_ui_nodes(self):
                return [_node(desc="移除附件", bounds=(157, 1684, 234, 1761), clickable=True)]

            def dismiss_soft_keyboard_if_shown(self, **kwargs):
                return SimpleNamespace(full_soft_keyboard_shown=False)

        adb = FakeAttachAdb()
        with self.assertRaisesRegex(RuntimeError, "downstream boom"):
            with attach_image_session(adb, base_img, app="qwen", sleep_fn=lambda _: None) as info:  # type: ignore[arg-type]
                self.assertEqual(info.uri, "content://media/external/images/media/987654")
                self.assertEqual(info.package, "com.aliyun.tongyi")
                raise RuntimeError("downstream boom")

        self.assertEqual(run_cmds[0][0], "push")
        self.assertTrue(any(c.startswith("content delete --uri content://media/external/images/media/987654") for c in shell_cmds))
        self.assertTrue(any(c.startswith("rm -f /data/local/tmp/droid-hands-img-") for c in shell_cmds))

    def test_is_image_lightbox_open_with_bottom_edittext(self) -> None:
        chat_nodes = [
            _node(desc="新建对话", bounds=(132, 109, 242, 219), clickable=True),
            _node(cls="android.widget.EditText", text="发消息或按住说话...", bounds=(80, 2060, 880, 2180)),
        ]
        self.assertFalse(is_image_lightbox_open(chat_nodes, profile=QWEN_PROFILE))
        self.assertFalse(is_image_lightbox_open([], profile=QWEN_PROFILE))

        # Qwen lightbox has its own bottom follow-up EditText + toolbar labels (`保存`, `局部改图`).
        lightbox_nodes = [
            _node(text="局部改图", bounds=(940, 620, 1040, 700), clickable=True),
            _node(text="保存", bounds=(880, 2120, 1040, 2240), clickable=True),
            _node(cls="android.widget.EditText", text="输入编辑要求", bounds=(160, 2120, 820, 2240)),
        ]
        self.assertTrue(is_image_lightbox_open(lightbox_nodes, profile=QWEN_PROFILE))

    def test_capture_image_result_preview_and_original_pull(self) -> None:
        raw_screen = _valid_png_bytes()
        orig_bytes = _valid_png_bytes(600, 800)

        class FakeLightboxAdb:
            serial = "192.0.2.50:5555"
            active_agent = None

            def __init__(self) -> None:
                self.taps = []
                self.keys = []
                self.shells = []
                self.in_lightbox = False
                self.save_sheet = False
                self.saved_remote = False

            def ensure_agent(self):
                return None

            def tap(self, x, y):
                self.taps.append((x, y))
                if not self.in_lightbox:
                    self.in_lightbox = True
                elif y >= 2140 and not self.save_sheet:
                    self.save_sheet = True
                elif y >= 2050 and self.save_sheet:
                    self.saved_remote = True

            def keyevent(self, code):
                self.keys.append(code)
                if code == "KEYCODE_BACK":
                    self.in_lightbox = False
                    self.save_sheet = False

            def dump_ui_nodes(self):
                if self.save_sheet:
                    return [
                        _node(text="保存图片", bounds=(165, 1580, 915, 1632)),
                        _node(text="保存到相册", bounds=(55, 2064, 1025, 2202), clickable=True),
                    ]
                if self.in_lightbox:
                    return [
                        _node(text="局部改图", bounds=(940, 620, 1040, 700), clickable=True),
                        _node(text="保存", bounds=(772, 2142, 1047, 2263), clickable=True),
                    ]
                return [
                    _node(desc="新建对话", bounds=(132, 109, 242, 219), clickable=True),
                    _node(cls="android.widget.ImageView", bounds=(72, 500, 820, 1450), clickable=True),
                ]

            def screencap_png(self):
                return raw_screen

            def shell(self, cmd, **kwargs):
                self.shells.append(cmd)
                if cmd.startswith("find /sdcard/"):
                    out = "/sdcard/Pictures/Qwen/orig_clean.png\n" if self.saved_remote else ""
                    return SimpleNamespace(returncode=0, stdout=out, stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def run(self, *args, **kwargs):
                if args[0] == "pull":
                    Path(args[2]).write_bytes(orig_bytes)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        adb = FakeLightboxAdb()
        prev_out = self.root / "prev.png"
        orig_out = self.root / "orig.png"
        res = capture_image_result(
            adb,  # type: ignore[arg-type]
            out_preview=prev_out,
            out_original=orig_out,
            profile=QWEN_PROFILE,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(res.ok and res.lightbox_opened)
        self.assertTrue(prev_out.is_file())
        self.assertTrue(orig_out.is_file())
        self.assertIn("KEYCODE_BACK", adb.keys)
        self.assertTrue(any("rm -f /sdcard/Pictures/Qwen/orig_clean.png" in c for c in adb.shells))

    def test_capture_image_result_aborts_on_quota_upsell_when_saving(self) -> None:
        class FakeUpsellAdb:
            serial = "192.0.2.50:5555"
            active_agent = None

            def __init__(self) -> None:
                self.in_lightbox = False
                self.upsell = False

            def ensure_agent(self):
                return None

            def tap(self, x, y):
                if not self.in_lightbox:
                    self.in_lightbox = True
                elif y >= 1650:
                    self.upsell = True

            def keyevent(self, code):
                if code == "KEYCODE_BACK":
                    self.in_lightbox = False

            def dump_ui_nodes(self):
                if self.upsell:
                    return [_node(text="开通创作会员", bounds=(200, 1200, 880, 1320), clickable=True)]
                if self.in_lightbox:
                    return [_node(text="保存原图", bounds=(820, 2120, 1040, 2240), clickable=True)]
                return [_node(cls="android.widget.ImageView", bounds=(72, 500, 820, 1450), clickable=True)]

            def shell(self, cmd, **kwargs):
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        adb = FakeUpsellAdb()
        with self.assertRaises(AdbError) as ctx:
            capture_image_result(
                adb,  # type: ignore[arg-type]
                out_original=self.root / "orig.png",
                profile=QWEN_PROFILE,
                save_timeout=2.0,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(ctx.exception.code, "QUOTA_OR_MEMBERSHIP_REQUIRED")
        self.assertFalse(adb.in_lightbox)  # Back navigation cleaned up even on error!

    def test_quota_blocker_vs_queue_and_non_blocking_chips(self) -> None:
        b1 = detect_safety_or_blocker([_node(text="今日生图次数已用完", bounds=(120, 900, 880, 980))])
        self.assertIsNotNone(b1)
        assert b1 is not None
        self.assertEqual((b1.status, b1.reason), ("needs_agent", "QUOTA_OR_MEMBERSHIP_REQUIRED"))

        # Preserve existing QUEUE_OR_RATE_LIMIT behavior for Qwen Go!
        b2 = detect_safety_or_blocker([_node(text="订阅千问Go!会员", bounds=(120, 900, 880, 980))])
        self.assertIsNotNone(b2)
        assert b2 is not None
        self.assertEqual((b2.status, b2.reason), ("needs_agent", "QUEUE_OR_RATE_LIMIT"))

        # Small lightbox badge `会员去水印` must NOT false-trigger!
        b3 = detect_safety_or_blocker([_node(text="会员去水印", bounds=(880, 2060, 1040, 2110))])
        self.assertIsNone(b3)

    def test_cli_media_capture_parser(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            ["media-capture", "--preview-out", "/tmp/p.png", "--original-out", "/tmp/o.png", "--app", "qwen", "--keep-remote"]
        )
        self.assertEqual(args.command, "media-capture")
        self.assertEqual(args.preview_out, "/tmp/p.png")
        self.assertEqual(args.original_out, "/tmp/o.png")
        self.assertTrue(args.keep_remote)

    def test_scroll_composer_to_top_skips_short_and_drags_tall(self) -> None:
        self.assertEqual(LONG_PROMPT_CHAR_THRESHOLD, 120)
        short_nodes = [_node(cls="android.widget.EditText", text="短提示", bounds=(40, 2000, 900, 2110))]
        fake_short = SimpleNamespace(active_agent=None, swipe=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no swipe")))
        scrolled, out_nodes = scroll_composer_to_top(fake_short, short_nodes, profile=QWEN_PROFILE, sleep_fn=lambda _: None)  # type: ignore[arg-type]
        self.assertFalse(scrolled)
        self.assertEqual(len(out_nodes), 1)

        # Tall EditText uses fast zero-hold adb.swipe (no long-press text selection), stops early, and refreshes post-dismiss nodes
        dump_seq = [
            [],  # disappears after first swipe -> stops early
            [_node(desc="发送消息", bounds=(914, 2110, 1025, 2221), clickable=True)],  # post-dismiss refreshed tree
        ]

        class FakeSwipeAdb:
            def __init__(self):
                self.swipes = []
                self.dismiss_calls = 0

            def swipe(self, *a, **kw):
                self.swipes.append((a, kw))

            def dump_ui_nodes(self):
                return dump_seq.pop(0) if dump_seq else []

            def dismiss_soft_keyboard_if_shown(self, **kw):
                self.dismiss_calls += 1
                return SimpleNamespace(full_soft_keyboard_shown=False)

        tall_nodes = [_node(cls="android.widget.EditText", text="tail", bounds=(40, 1400, 900, 2000))]
        adb = FakeSwipeAdb()
        scrolled, post_dismiss_nodes = scroll_composer_to_top(adb, tall_nodes, profile=QWEN_PROFILE, max_swipes=3, sleep_fn=lambda _: None)  # type: ignore[arg-type]
        self.assertTrue(scrolled)
        self.assertEqual(len(adb.swipes), 1)
        self.assertEqual(adb.dismiss_calls, 1)
        self.assertEqual(post_dismiss_nodes[0].desc, "发送消息")
        self.assertEqual(post_dismiss_nodes[0].y1, 2110)
        args_sw, kw_sw = adb.swipes[0]
        self.assertEqual(args_sw[0], 470)  # (40+900)//2
        self.assertEqual(args_sw[2], 470)
        self.assertGreater(args_sw[3], args_sw[1])  # downward swipe scrolls text up
        self.assertEqual(kw_sw.get("duration_ms"), 140)

        # Normal multi-swipe until max_swipes
        adb.swipes.clear()
        dump_seq.extend([
            [_node(cls="android.widget.EditText", text="mid", bounds=(40, 1400, 900, 2000))],
            [_node(cls="android.widget.EditText", text="top", bounds=(40, 1400, 900, 2000))],
        ])
        scrolled2, _ = scroll_composer_to_top(adb, tall_nodes, profile=QWEN_PROFILE, max_swipes=2, sleep_fn=lambda _: None)  # type: ignore[arg-type]
        self.assertTrue(scrolled2)
        self.assertEqual(len(adb.swipes), 2)

    def test_frame_long_prompt_sent_bubble_checks_opening_and_swipes(self) -> None:
        prompt = "将画面严格平均分为上下 1:1 两部分，整体画面比例为 3:4。\n" + ("细节" * 80)
        # Already framed (even though tall bubble extends past bottom y2=2200) -> no swipe
        already_nodes = [
            _node(cls="android.widget.TextView", text="将画面严格平均分为上下 1:1 两部分...", bounds=(180, 280, 1000, 2200)),
        ]
        fake_no_swipe = SimpleNamespace(active_agent=None, swipe=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no swipe")))
        scrolled, _ = frame_long_prompt_sent_bubble(
            fake_no_swipe, prompt, nodes=already_nodes, profile=QWEN_PROFILE, sleep_fn=lambda _: None  # type: ignore[arg-type]
        )
        self.assertFalse(scrolled)

        # Opening off-screen (y1=-400) + EditText false match -> swipes once until y1 in [180, 1550]
        initial = [
            _node(cls="android.widget.EditText", text="将画面严格平均分为上下 1:1 两部分", bounds=(40, 2000, 900, 2120)),
            _node(cls="android.widget.TextView", text="将画面严格平均分为上下 1:1 两部分", bounds=(180, -400, 1000, 1600)),
        ]
        after_swipe = [
            _node(cls="android.widget.TextView", text="将画面严格平均分为上下 1:1 两部分", bounds=(180, 360, 1000, 2200)),
        ]

        class FakeFrameAdb:
            active_agent = None

            def __init__(self):
                self.swipes = []

            def swipe(self, *a, **kw):
                self.swipes.append(a)

            def dump_ui_nodes(self):
                return after_swipe

        adb = FakeFrameAdb()
        scrolled2, framed_nodes = frame_long_prompt_sent_bubble(
            adb, prompt, nodes=initial, profile=QWEN_PROFILE, max_swipes=2, sleep_fn=lambda _: None  # type: ignore[arg-type]
        )
        self.assertTrue(scrolled2)
        self.assertEqual(len(adb.swipes), 1)
        self.assertEqual(adb.swipes[0], (540, 620, 540, 1480))
        self.assertEqual(framed_nodes[0].y1, 360)

    def test_capture_image_result_handles_watermark_switches_and_notice_modal(self) -> None:
        buf = io.BytesIO()
        Image.new("RGB", (600, 800), (240, 220, 210)).save(buf, format="JPEG")
        jpg_bytes = buf.getvalue()

        class FakeWatermarkSheetAdb:
            serial = "192.0.2.55:5555"
            active_agent = None

            def __init__(self) -> None:
                self.stage = "chat"
                self.sw_ai = False
                self.sw_brand = False
                self.notice_open = False
                self.saved_remote = False
                self.taps = []

            def ensure_agent(self):
                return None

            def tap(self, x, y):
                self.taps.append((x, y))
                if self.stage == "chat":
                    self.stage = "lightbox"
                elif self.stage == "lightbox" and y >= 2100:
                    self.stage = "save_sheet"
                elif self.notice_open and 1500 <= y <= 1700:
                    self.notice_open = False
                    self.sw_ai = True
                elif self.stage == "save_sheet":
                    if 1730 <= y <= 1810:
                        self.notice_open = True
                    elif 1900 <= y <= 1990:
                        self.sw_brand = True
                    elif y >= 2050:
                        self.saved_remote = True
                        self.stage = "lightbox"

            def keyevent(self, code):
                if code == "KEYCODE_BACK":
                    self.stage = "chat"

            def dump_ui_nodes(self):
                if self.notice_open:
                    return [
                        _node(text="AI生成水印设置", bounds=(220, 623, 860, 675)),
                        _node(text="确认", bounds=(110, 1535, 970, 1673), clickable=True),
                    ]
                if self.stage == "save_sheet":
                    return [
                        _node(text="保存图片", bounds=(165, 1580, 915, 1632)),
                        UiNode(
                            cls="android.widget.Switch",
                            package="com.aliyun.tongyi",
                            resource_id="",
                            text="",
                            desc="去除AI生成水印",
                            bounds=(887, 1745, 981, 1800),
                            clickable=True,
                            checked=self.sw_ai,
                        ),
                        UiNode(
                            cls="android.widget.Switch",
                            package="com.aliyun.tongyi",
                            resource_id="",
                            text="",
                            desc="去除千问品牌水印，会员可开启品牌去水印",
                            bounds=(887, 1921, 981, 1976),
                            clickable=True,
                            checked=self.sw_brand,
                        ),
                        _node(text="保存到相册", bounds=(55, 2064, 1025, 2202), clickable=True),
                    ]
                if self.stage == "lightbox":
                    return [
                        _node(text="局部改图", bounds=(940, 620, 1040, 700), clickable=True),
                        _node(text="保存", bounds=(772, 2142, 1047, 2263), clickable=True),
                    ]
                return [_node(cls="android.widget.ImageView", bounds=(72, 500, 820, 1450), clickable=True)]

            def shell(self, cmd, **kwargs):
                if cmd.startswith("find /sdcard/"):
                    out = "/sdcard/DCIM/QuarkAI/clean.jpg\n" if self.saved_remote else ""
                    return SimpleNamespace(returncode=0, stdout=out, stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def run(self, *args, **kwargs):
                if args[0] == "pull":
                    Path(args[2]).write_bytes(jpg_bytes)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        adb = FakeWatermarkSheetAdb()
        out_png = self.root / "clean_orig.png"
        res = capture_image_result(
            adb,  # type: ignore[arg-type]
            out_original=out_png,
            profile=QWEN_PROFILE,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(res.ok)
        self.assertTrue(adb.sw_ai and adb.sw_brand)
        self.assertTrue(out_png.is_file())
        with Image.open(out_png) as im:
            self.assertEqual(im.format, "PNG")
            self.assertEqual(im.size, (600, 800))

    def test_watermark_switch_upsell_backs_out_gracefully_and_already_checked_skips(self) -> None:
        from droid_hands.media import enable_save_sheet_watermark_switches

        # Case 1: Both switches already checked -> 0 taps
        checked_nodes = [
            UiNode(cls="android.widget.Switch", package="com.aliyun.tongyi", resource_id="", text="", desc="去除AI生成水印", bounds=(887, 1745, 981, 1800), clickable=True, checked=True),
            UiNode(cls="android.widget.Switch", package="com.aliyun.tongyi", resource_id="", text="", desc="去除千问品牌水印", bounds=(887, 1921, 981, 1976), clickable=True, checked=True),
        ]

        class FakeCheckedAdb:
            active_agent = None
            taps = []
            keys = []

            def tap(self, x, y):
                self.taps.append((x, y))

            def keyevent(self, code):
                self.keys.append(code)

            def dump_ui_nodes(self):
                return checked_nodes

        adb_chk = FakeCheckedAdb()
        _, toggled = enable_save_sheet_watermark_switches(adb_chk, checked_nodes, expected_pkg="com.aliyun.tongyi", sleep_fn=lambda _: None)  # type: ignore[arg-type]
        self.assertEqual(toggled, [])
        self.assertEqual(adb_chk.taps, [])

        # Case 2: Non-member tapping brand switch triggers upsell -> backs out via KEYCODE_BACK
        class FakeNonMemberAdb:
            active_agent = None

            def __init__(self) -> None:
                self.upsell = False
                self.keys = []

            def tap(self, x, y):
                if 1900 <= y <= 1990:
                    self.upsell = True

            def keyevent(self, code):
                self.keys.append(code)
                if code == "KEYCODE_BACK":
                    self.upsell = False

            def dump_ui_nodes(self):
                if self.upsell:
                    return [_node(text="开通创作会员", bounds=(200, 1200, 880, 1320), clickable=True)]
                return [
                    UiNode(cls="android.widget.Switch", package="com.aliyun.tongyi", resource_id="", text="", desc="去除AI生成水印", bounds=(887, 1745, 981, 1800), clickable=True, checked=True),
                    UiNode(cls="android.widget.Switch", package="com.aliyun.tongyi", resource_id="", text="", desc="去除千问品牌水印", bounds=(887, 1921, 981, 1976), clickable=True, checked=False),
                    _node(text="保存到相册", bounds=(55, 2064, 1025, 2202), clickable=True),
                ]

        adb_nm = FakeNonMemberAdb()
        after_nodes, toggled2 = enable_save_sheet_watermark_switches(adb_nm, adb_nm.dump_ui_nodes(), expected_pkg="com.aliyun.tongyi", sleep_fn=lambda _: None)  # type: ignore[arg-type]
        self.assertEqual(toggled2, ["去除千问品牌水印"])
        self.assertEqual(adb_nm.keys, ["KEYCODE_BACK"])
        self.assertTrue(any(n.text == "保存到相册" for n in after_nodes))

    def test_capture_image_result_aborts_on_failure_placeholder_card(self) -> None:
        class FakeFailCardAdb:
            active_agent = None

            def dump_ui_nodes(self):
                return [
                    _node(cls="android.widget.ImageView", bounds=(72, 500, 820, 1450), clickable=True),
                    _node(text="生成失败，请稍后重试", bounds=(200, 950, 700, 1020)),
                ]

        with self.assertRaises(AdbError) as ctx:
            capture_image_result(
                FakeFailCardAdb(),  # type: ignore[arg-type]
                out_original=self.root / "fail.png",
                profile=QWEN_PROFILE,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(ctx.exception.code, "MEDIA_GENERATION_FAILED")


if __name__ == "__main__":
    unittest.main()
