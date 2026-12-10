from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PackageLazyAndSplitsTests(unittest.TestCase):
    def test_top_level_import_is_lazy_and_skips_pil(self) -> None:
        script = (
            "import sys, time; "
            "t0 = time.perf_counter(); "
            "import droid_hands; "
            "dt = (time.perf_counter() - t0) * 1000.0; "
            "assert 'PIL' not in sys.modules, 'PIL eagerly imported'; "
            "assert 'droid_hands.screenshot' not in sys.modules; "
            "assert 'droid_hands.screenrecord' not in sys.modules; "
            "assert 'droid_hands.chat' not in sys.modules; "
            "assert 'droid_hands.adb' not in sys.modules; "
            "assert callable(droid_hands.resolve_serial); "
            "assert 'PIL' not in sys.modules; "
            "print(f'OK:{dt:.2f}')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        self.assertTrue(proc.stdout.strip().startswith("OK:"))

    def test_all_exported_symbols_resolve_and_split_aliases_match(self) -> None:
        import droid_hands
        from droid_hands import adb, adb_discovery, adb_transport, completion, media_completion

        self.assertGreaterEqual(len(droid_hands.__all__), 115)
        for name in droid_hands.__all__:
            self.assertTrue(hasattr(droid_hands, name), f"Missing export: {name}")
            _ = getattr(droid_hands, name)
        with self.assertRaises(AttributeError):
            _ = getattr(droid_hands, "__definitely_missing_symbol__")

        # Split re-exports preserve object identity for legacy import paths.
        self.assertIs(adb.AdbError, adb_discovery.AdbError)
        self.assertIs(adb.DeviceTransport, adb_discovery.DeviceTransport)
        self.assertIs(adb.resolve_serial, adb_discovery.resolve_serial)
        self.assertIs(adb._AdbSocketTransport, adb_transport._AdbSocketTransport)
        self.assertIs(completion.wait_for_media_completion, media_completion.wait_for_media_completion)
        self.assertIs(completion.find_media_image_nodes, media_completion.find_media_image_nodes)
        self.assertIs(completion.detect_media_failure, media_completion.detect_media_failure)
        self.assertIs(completion.MEDIA_READY_LABELS, media_completion.MEDIA_READY_LABELS)

    def test_lazy_getattr_survives_sys_path_removal_like_load_hands(self) -> None:
        script = (
            "import importlib, sys; "
            f"root = {str(ROOT)!r}; "
            "sys.path = [p for p in sys.path if p != root and p != '']; "
            "sys.path.insert(0, root); "
            "mod = importlib.import_module('droid_hands'); "
            "sys.path.remove(root); "
            "assert callable(mod.capture_clean); "
            "assert callable(mod.wait_for_media_completion); "
            "assert callable(mod.attach_image_session); "
            "print('OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd="/tmp",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), "OK")


if __name__ == "__main__":
    unittest.main()
