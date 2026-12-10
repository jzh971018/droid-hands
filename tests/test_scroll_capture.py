from __future__ import annotations

import io
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Tuple

from PIL import Image

from droid_hands import (
    AdbClient,
    DeviceStateSnapshot,
    UiNode,
    capture_reply_clean_pages,
    capture_wide_table_right,
    dismiss_floating_down_arrow,
    find_floating_down_arrow,
    find_wide_table_containers,
    has_reply_end_toolbar,
    is_prompt_clipped_by_header,
    nudge_prompt_below_header,
)
from droid_hands.apps import QWEN_PROFILE


def _png_bytes(seed_rgb: Tuple[int, int, int]) -> bytes:
    im = Image.new("RGB", (1080, 2340), (255, 255, 255))
    # Vary a middle content stripe so distinct pages produce distinct SHA-256 hashes
    stripe = Image.new("RGB", (400, 120), seed_rgb)
    im.paste(stripe, (200, 600))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _qnode(
    cls: str = "android.widget.TextView",
    text: str = "",
    desc: str = "",
    bounds: Tuple[int, int, int, int] = (60, 400, 1000, 520),
    clickable: bool = False,
) -> UiNode:
    return UiNode(
        cls=cls,
        package="com.aliyun.tongyi",
        resource_id="",
        text=text,
        desc=desc,
        bounds=bounds,
        clickable=clickable,
        enabled=True,
    )


class _FakeScrollAgent:
    def __init__(self, trees: List[List[UiNode]], pngs: List[bytes]) -> None:
        self.is_connected = True
        self.trees = list(trees)
        self.pngs = list(pngs)
        self.calls: List[Tuple[str, Any]] = []

    def device_state(self) -> dict[str, Any]:
        return {
            "ok": True,
            "wakefulness": "Awake",
            "locked": False,
            "foreground_package": "com.aliyun.tongyi",
            "notification_shade_open": False,
            "ime_visible": False,
        }

    def tap(self, x: int, y: int) -> None:
        self.calls.append(("tap", (x, y)))

    def drag(self, x1: int, y1: int, x2: int, y2: int, **kw: Any) -> dict[str, Any]:
        self.calls.append(("drag", (x1, y1, x2, y2)))
        return {"ok": True}

    def wait_quiet(self, **kw: Any) -> Tuple[bool, List[UiNode], dict[str, Any]]:
        self.calls.append(("wait_quiet", kw))
        tree = self.trees.pop(0) if self.trees else []
        return True, tree, {"ok": True, "quiet": True}

    def dump_nodes(self, **kw: Any) -> List[UiNode]:
        self.calls.append(("dump_nodes", kw))
        return self.trees.pop(0) if self.trees else []

    def screenshot_image(self, **kw: Any) -> Tuple[Any, str, bool, dict[str, Any]]:
        self.calls.append(("screenshot_image", kw))
        raw = self.pngs.pop(0) if self.pngs else _png_bytes((240, 240, 240))
        im = Image.open(io.BytesIO(raw))
        im.load()
        return im, f"h_{len(self.calls)}", False, {"ok": True}


class ScrollCaptureTests(unittest.TestCase):
    def test_pure_detectors_down_arrow_wide_table_and_header_clipping(self) -> None:
        arrow = _qnode("android.widget.FrameLayout", bounds=(465, 1787, 614, 1936), clickable=True)
        table = _qnode("android.widget.HorizontalScrollView", bounds=(72, 900, 1008, 1700))
        clipped_prompt = _qnode(text="团队收到领导发的红包和项目表扬，请写8句自然回复", bounds=(160, 110, 1020, 310))
        framed_prompt = _qnode(text="团队收到领导发的红包和项目表扬，请写8句自然回复", bounds=(160, 275, 1020, 460))

        self.assertEqual(find_floating_down_arrow([table, arrow]), arrow)
        self.assertIsNone(find_floating_down_arrow([table]))
        self.assertEqual(find_wide_table_containers([arrow, table]), [table])

        prompt = "团队收到领导发的红包和项目表扬，请写8句自然回复"
        self.assertTrue(is_prompt_clipped_by_header([clipped_prompt], prompt))
        self.assertTrue(is_prompt_clipped_by_header([table], prompt))
        self.assertFalse(is_prompt_clipped_by_header([framed_prompt], prompt))

        done_nodes = [
            _qnode("android.widget.ImageView", desc="复制", bounds=(100, 1800, 160, 1860), clickable=True),
            _qnode("android.widget.ImageView", desc="重新生成回答", bounds=(220, 1800, 280, 1860), clickable=True),
        ]
        self.assertTrue(has_reply_end_toolbar(done_nodes, profile=QWEN_PROFILE))

    def test_dismiss_down_arrow_and_header_nudge_use_agent_wait_quiet(self) -> None:
        arrow = _qnode("android.widget.FrameLayout", bounds=(465, 1787, 614, 1936), clickable=True)
        clean_bottom = [_qnode(text="结尾总结段落", bounds=(60, 800, 1000, 1200))]
        clipped = [_qnode(text="请生成冬日冷都风短甲九宫格配色参考", bounds=(150, 120, 1000, 300))]
        unclipped = [_qnode(text="请生成冬日冷都风短甲九宫格配色参考", bounds=(150, 280, 1000, 460))]

        agent = _FakeScrollAgent(trees=[clean_bottom, unclipped], pngs=[])
        adb = AdbClient(
            serial="dev-1",
            adb_bin="adb",
            runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
            use_agent=False,
            agent=agent,
        )

        acted_arrow, after_arrow = dismiss_floating_down_arrow(adb, [arrow], sleep_fn=time.sleep)
        self.assertTrue(acted_arrow)
        self.assertIsNone(find_floating_down_arrow(after_arrow))

        acted_nudge, after_nudge = nudge_prompt_below_header(
            adb, "请生成冬日冷都风短甲九宫格配色参考", clipped, sleep_fn=time.sleep
        )
        self.assertTrue(acted_nudge)
        self.assertFalse(is_prompt_clipped_by_header(after_nudge, "请生成冬日冷都风短甲九宫格配色参考"))
        wait_calls = [c for c in agent.calls if c[0] == "wait_quiet"]
        self.assertEqual(len(wait_calls), 2)

    def test_capture_reply_clean_pages_pans_wide_table_and_eliminates_tail_down_arrow(self) -> None:
        prompt = "买羽绒服时如何看懂吊牌三列对照表"
        arrow = _qnode("android.widget.FrameLayout", bounds=(465, 1787, 614, 1936), clickable=True)
        table = _qnode("android.widget.HorizontalScrollView", bounds=(72, 950, 1008, 1720))

        page1_nodes = [
            _qnode(text=prompt, bounds=(160, 280, 1020, 430)),
            _qnode(text="第一页：吊牌三列对照表左半部分", bounds=(60, 500, 1000, 720)),
            table,
            arrow,
        ]
        table_right_nodes = [
            _qnode(text="第一页：你现场能做的核对动作（最右列）", bounds=(60, 500, 1000, 720)),
            table,
            arrow,
        ]
        # Page 2 reaches bottom toolbar while ↓ still briefly lingers -> dismiss_floating_down_arrow taps it away!
        page2_before_tap = [
            _qnode(text="第二页：避坑总结收尾", bounds=(60, 500, 1000, 900)),
            _qnode("android.widget.ImageView", desc="复制", bounds=(100, 1740, 160, 1800), clickable=True),
            _qnode("android.widget.ImageView", desc="重新生成回答", bounds=(220, 1740, 280, 1800), clickable=True),
            arrow,
        ]
        page2_clean_end = [
            _qnode(text="第二页：避坑总结收尾", bounds=(60, 500, 1000, 900)),
            _qnode("android.widget.ImageView", desc="复制", bounds=(100, 1740, 160, 1800), clickable=True),
            _qnode("android.widget.ImageView", desc="重新生成回答", bounds=(220, 1740, 280, 1800), clickable=True),
        ]

        # Sequence of wait_quiet trees:
        # 1-2: table pan right x2; 3-4: table restore left x2; 5: scroll page 2; 6: tap ↓ arrow to dismiss
        trees = [
            table_right_nodes,
            table_right_nodes,
            page1_nodes,
            page1_nodes,
            page2_before_tap,
            page2_clean_end,
        ]
        pngs = [
            _png_bytes((20, 80, 180)),   # page 1
            _png_bytes((180, 80, 20)),   # page 1 table_right
            _png_bytes((30, 160, 60)),   # page 2 clean end
        ]
        agent = _FakeScrollAgent(trees=trees, pngs=pngs)
        adb = AdbClient(
            serial="dev-1",
            adb_bin="adb",
            runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
            use_agent=False,
            agent=agent,
        )
        state = DeviceStateSnapshot("Awake", False, False, "com.aliyun.tongyi", None, None)

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "PX-054.png"
            shots = capture_reply_clean_pages(
                adb,
                out,
                prompt=prompt,
                profile=QWEN_PROFILE,
                known_nodes=page1_nodes,
                foreground_pkg="com.aliyun.tongyi",
                device_state=state,
                sleep_fn=time.sleep,
            )
            names = [Path(s.path).name for s in shots]
            self.assertEqual(names, ["PX-054_01.png", "PX-054_02_table_right.png", "PX-054_03.png"])
            # Verify floating ↓ center (539, 1861) was tapped to eliminate the arrow on tail frame
            tap_calls = [c for c in agent.calls if c[0] == "tap"]
            self.assertEqual(tap_calls, [("tap", arrow.center)])

    def test_capture_wide_table_right_returns_none_when_no_table(self) -> None:
        agent = _FakeScrollAgent(trees=[], pngs=[])
        adb = AdbClient(
            serial="dev-1",
            adb_bin="adb",
            runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
            use_agent=False,
            agent=agent,
        )
        with tempfile.TemporaryDirectory() as td:
            res = capture_wide_table_right(
                adb,
                Path(td) / "no_tbl.png",
                [_qnode(text="纯文本段落，没有表格")],
                foreground_pkg="com.aliyun.tongyi",
            )
            self.assertIsNone(res)


if __name__ == "__main__":
    unittest.main()
