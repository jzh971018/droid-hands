from __future__ import annotations

import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import List, Tuple
from unittest.mock import Mock

from PIL import Image, ImageChops

from droid_hands import (
    ADB_IME,
    ADAPTIVE_INITIAL_SLEEP,
    KNOWN_LAUNCH_ACTIVITIES,
    PNG_COMPRESS_LEVEL,
    QWEN_PROFILE,
    SOGOU_IME,
    AdbClient,
    AdbError,
    CompletionConfig,
    DeviceStateSnapshot,
    auto_chat,
    capture_clean,
    crop_clean_file,
    parse_ui_nodes,
    perform_agent_action,
    send_prompt,
    wait_for_completion,
)
from droid_hands.adb import PNG_IEND_TRAILER, PNG_SIGNATURE
from tests.test_chat_orchestration import ScriptedPhoneRunner
from tests.test_completion import FakeClock, SequenceDumpAdb, _wrap_xml
from tests.test_screenshot import FakeShotAdb, make_synthetic_phone_image, to_png_bytes


class FakeAdbServer:
    """Minimal pure-stdlib TCP mock of ADB Server (host:transport + shell,v2,raw + shell + exec)."""

    def __init__(self, *, support_v2: bool = True, reject_transport: bool = False, delay_sec: float = 0.0) -> None:
        self.support_v2 = support_v2
        self.reject_transport = reject_transport
        self.delay_sec = delay_sec
        self.connections = 0
        self.services: List[str] = []
        self.persistent_cmds: List[str] = []
        self.png_payload = to_png_bytes(Image.new("RGB", (64, 64), (10, 20, 30)))
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(16)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    @staticmethod
    def _recv_exact(conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError()
            buf.extend(chunk)
        return bytes(buf)

    @classmethod
    def _read_req(cls, conn: socket.socket) -> str:
        ln = int(cls._recv_exact(conn, 4).decode("ascii"), 16)
        return cls._recv_exact(conn, ln).decode("utf-8")

    @staticmethod
    def _fail(conn: socket.socket, msg: str) -> None:
        b = msg.encode("utf-8")
        conn.sendall(b"FAIL" + f"{len(b):04x}".encode("ascii") + b)

    @staticmethod
    def _v2_pkt(pid: int, payload: bytes) -> bytes:
        return struct.pack("<BI", pid, len(payload)) + payload

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _eval_fake_cmd(self, cmd: str) -> Tuple[bytes, bytes, int]:
        if self.delay_sec > 0:
            self._stop.wait(self.delay_sec)
        if "echo_both" in cmd:
            return b"stdout-line\n", b"stderr-line\n", 7
        if "echo_no_nl" in cmd:
            return b"raw-no-newline", b"", 0
        if "bg_cmd" in cmd:
            return b"12345\n", b"", 0
        return f"ran:{cmd}\n".encode("utf-8"), b"", 0

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            req1 = self._read_req(conn)
            self.services.append(req1)
            if self.reject_transport or not req1.startswith("host:transport:"):
                self._fail(conn, "device not found")
                return
            conn.sendall(b"OKAY")

            req2 = self._read_req(conn)
            self.services.append(req2)

            if req2 == "shell,v2,raw:":
                if not self.support_v2:
                    self._fail(conn, "unknown service")
                    return
                conn.sendall(b"OKAY")
                while not self._stop.is_set():
                    try:
                        hdr = self._recv_exact(conn, 5)
                    except (EOFError, socket.timeout, OSError):
                        break
                    pid, plen = struct.unpack("<BI", hdr)
                    body = self._recv_exact(conn, plen) if plen else b""
                    if pid != 0:
                        continue
                    text = body.decode("utf-8", errors="replace")
                    lines = text.splitlines()
                    if not lines:
                        continue
                    cmd = lines[0]
                    self.persistent_cmds.append(cmd)
                    # Extract unique token from printf marker line
                    tok = ""
                    for part in text.split("__DH_END_"):
                        if "__:" in part:
                            tok = "__DH_END_" + part.split("__:", 1)[0] + "__"
                            break
                    out_b, err_b, rc = self._eval_fake_cmd(cmd)
                    # Intentionally send stdout sentinel BEFORE stderr payload to verify race immunity!
                    conn.sendall(self._v2_pkt(1, out_b + f"\n{tok}:{rc}\n".encode("ascii")))
                    conn.sendall(self._v2_pkt(2, err_b + f"{tok}\n".encode("ascii")))
                return

            if req2.startswith("shell,v2,raw:"):
                if not self.support_v2:
                    self._fail(conn, "unknown service")
                    return
                conn.sendall(b"OKAY")
                out_b, err_b, rc = self._eval_fake_cmd(req2[len("shell,v2,raw:") :])
                if out_b:
                    conn.sendall(self._v2_pkt(1, out_b))
                if err_b:
                    conn.sendall(self._v2_pkt(2, err_b))
                conn.sendall(self._v2_pkt(3, bytes([rc & 0xFF])))
                return

            if req2.startswith("shell:"):
                conn.sendall(b"OKAY")
                out_b, _, _ = self._eval_fake_cmd(req2[len("shell:") :])
                conn.sendall(out_b.replace(b"\n", b"\r\n"))
                return

            if req2 == "exec:screencap -p":
                conn.sendall(b"OKAY")
                conn.sendall(self.png_payload)
                return

            self._fail(conn, f"unsupported {req2}")
        except (EOFError, OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


class TestPhase0AdbSocket(unittest.TestCase):
    def test_persistent_v2_shell_reuses_single_socket_and_separates_streams(self) -> None:
        server = FakeAdbServer(support_v2=True)
        self.addCleanup(server.close)
        adb = AdbClient("192.0.2.10:5555", adb_bin="/bin/ls", adb_host="127.0.0.1", adb_port=server.port, use_socket=True)
        self.addCleanup(adb.close)

        p1 = adb.shell("echo_both", check=False)
        self.assertEqual((p1.returncode, p1.stdout, p1.stderr), (7, "stdout-line\n", "stderr-line\n"))

        p2 = adb.shell("echo_no_nl", check=False)
        self.assertEqual((p2.returncode, p2.stdout, p2.stderr), (0, "raw-no-newline", ""))

        p3 = adb.shell("echo hello && echo world", check=False)
        self.assertEqual(p3.returncode, 0)
        self.assertIn("ran:echo hello && echo world", p3.stdout)

        # All 3 commands reused a single persistent TCP connection!
        self.assertEqual(server.connections, 1)
        self.assertEqual(len(server.persistent_cmds), 3)

        # Background '&' bypasses persistent shell -> uses one-shot v2 socket
        p_bg = adb.shell("bg_cmd >/dev/null 2>&1 & echo $!", check=False)
        self.assertEqual((p_bg.returncode, p_bg.stdout.strip()), (0, "12345"))
        self.assertEqual(server.connections, 2)

        # Raw binary exec-out screencap -p over socket
        raw = adb.screencap_png()
        self.assertTrue(raw.startswith(PNG_SIGNATURE))
        self.assertIn(PNG_IEND_TRAILER, raw[-64:])
        self.assertEqual(raw, server.png_payload)

    def test_v2_rejected_falls_back_to_runner_preserving_exit_code(self) -> None:
        server = FakeAdbServer(support_v2=False)
        self.addCleanup(server.close)
        fallback_calls = []

        def fake_runner(cmd, **kw):
            fallback_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, f"ran:{cmd[-1]}\n", "")

        adb = AdbClient(
            "192.0.2.10:5555",
            adb_bin="adb",
            runner=fake_runner,
            adb_host="127.0.0.1",
            adb_port=server.port,
            use_socket=True,
        )
        self.addCleanup(adb.close)

        p1 = adb.shell("legacy_test", check=False)
        self.assertEqual((p1.returncode, p1.stdout), (0, "ran:legacy_test\n"))
        p2 = adb.shell("legacy_test_2", check=False)
        self.assertEqual((p2.returncode, p2.stdout), (0, "ran:legacy_test_2\n"))
        # Second call goes directly to subprocess runner without retrying rejected shell,v2,raw:
        self.assertEqual(server.services.count("shell,v2,raw:"), 1)
        self.assertEqual(len(fallback_calls), 2)

    def test_unreachable_port_falls_back_to_runner_and_timeout_raises_command_timeout(self) -> None:
        # Allocate and close a port so connections get ConnectionRefusedError
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]
        s.close()

        fallback = Mock(return_value=subprocess.CompletedProcess([], 0, "fallback-ok\n", ""))
        adb = AdbClient(
            "192.0.2.10:5555",
            adb_bin="adb",
            runner=fallback,
            adb_host="127.0.0.1",
            adb_port=unused_port,
            use_socket=True,
        )
        self.addCleanup(adb.close)
        p = adb.shell("echo hi")
        self.assertEqual(p.stdout, "fallback-ok\n")
        fallback.assert_called_once()

        # Genuine timeout over socket raises COMMAND_TIMEOUT (does NOT silently re-run via runner)
        slow_srv = FakeAdbServer(delay_sec=0.8)
        self.addCleanup(slow_srv.close)
        no_fallback = Mock(side_effect=AssertionError("runner must not run after genuine timeout"))
        adb_slow = AdbClient(
            "192.0.2.10:5555",
            adb_bin="adb",
            runner=no_fallback,
            adb_host="127.0.0.1",
            adb_port=slow_srv.port,
            use_socket=True,
        )
        self.addCleanup(adb_slow.close)
        with self.assertRaises(AdbError) as ctx:
            adb_slow.shell("echo slow", timeout=0.15)
        self.assertEqual(ctx.exception.code, "COMMAND_TIMEOUT")
        no_fallback.assert_not_called()

    def test_persistent_shell_safety_guards_and_no_double_replay_after_dispatch(self) -> None:
        from droid_hands.adb import _AdbSocketTransport

        self.assertFalse(_AdbSocketTransport._can_use_persistent("sleep 1&"))
        self.assertFalse(_AdbSocketTransport._can_use_persistent("echo hello \\"))
        self.assertTrue(_AdbSocketTransport._can_use_persistent("echo ok 2>&1 && echo done"))

        # Server that drops the persistent socket AFTER receiving a command (simulating mid-command Wi-Fi drop)
        received: List[str] = []
        stop = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(4)
        srv.settimeout(0.1)

        def _serve_drop() -> None:
            while not stop.is_set():
                try:
                    c, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    c.settimeout(2.0)
                    FakeAdbServer._read_req(c)
                    c.sendall(b"OKAY")
                    svc = FakeAdbServer._read_req(c)
                    c.sendall(b"OKAY")
                    if svc == "shell,v2,raw:":
                        hdr = FakeAdbServer._recv_exact(c, 5)
                        _, plen = struct.unpack("<BI", hdr)
                        body = FakeAdbServer._recv_exact(c, plen).decode("utf-8", errors="replace")
                        received.append(body.splitlines()[0])
                except Exception:
                    pass
                finally:
                    c.close()

        t = threading.Thread(target=_serve_drop, daemon=True)
        t.start()
        try:
            no_replay = Mock(side_effect=AssertionError("Must never replay dispatched command via subprocess!"))
            adb = AdbClient("192.0.2.10:5555", adb_bin="adb", runner=no_replay, adb_host="127.0.0.1", adb_port=port, use_socket=True)
            self.addCleanup(adb.close)
            with self.assertRaises(AdbError) as ctx:
                adb.tap(969, 2140)
            self.assertEqual(ctx.exception.code, "COMMAND_FAILED")
            self.assertEqual(received, ["input tap 969 2140"])
            no_replay.assert_not_called()
        finally:
            stop.set()
            srv.close()
            t.join(timeout=2.0)

    def test_stale_idle_persistent_socket_reconnects_cleanly_before_sending(self) -> None:
        server = FakeAdbServer(support_v2=True)
        self.addCleanup(server.close)
        adb = AdbClient("192.0.2.10:5555", adb_bin="/bin/ls", adb_host="127.0.0.1", adb_port=server.port, use_socket=True)
        self.addCleanup(adb.close)

        p1 = adb.shell("echo first", check=False)
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(server.connections, 1)

        # Simulate remote EOF on the idle persistent shell before the next command is sent
        sock = adb._socket_transport._shell_sock
        self.assertIsNotNone(sock)
        # Replace with a closed-peer socketpair so select() sees immediate EOF
        c_end, s_end = socket.socketpair()
        s_end.close()
        adb._socket_transport._shell_sock.close()
        adb._socket_transport._shell_sock = c_end

        p2 = adb.shell("echo second", check=False)
        self.assertEqual(p2.returncode, 0)
        self.assertIn("ran:echo second", p2.stdout)
        self.assertEqual(server.connections, 2)


class TestPhase0LaunchAndImeSession(unittest.TestCase):
    def test_launch_app_prefers_am_start_caches_resolved_and_falls_back_to_monkey(self) -> None:
        calls: List[List[str]] = []

        def ok_am_runner(cmd, **kw):
            calls.append(list(cmd))
            if "am" in cmd and "start" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "Starting: Intent { cmp=... }\nWarning: Activity not started, intent has been delivered to currently running top-most instance.", "")
            if "resolve-activity" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, "priority=0\ncom.custom.chat/.MainActivity\n", "")
            return subprocess.CompletedProcess(cmd, 0, "Events injected: 1", "")

        adb = AdbClient("192.0.2.10:5555", adb_bin="adb", runner=ok_am_runner)
        # 1. Known package uses KNOWN_LAUNCH_ACTIVITIES directly in 1 call (no monkey!)
        adb.launch_app("com.aliyun.tongyi")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][3:], ["shell", "am", "start", "-n", KNOWN_LAUNCH_ACTIVITIES["com.aliyun.tongyi"]])

        # 2. Unknown package with resolve_activity=True resolves once, caches, and 2nd launch skips resolve!
        calls.clear()
        adb.launch_app("com.custom.chat", resolve_activity=True)
        self.assertEqual(len(calls), 2)
        self.assertIn("resolve-activity", calls[0][4])
        self.assertEqual(calls[1][3:], ["shell", "am", "start", "-n", "com.custom.chat/.MainActivity"])
        calls.clear()
        adb.launch_app("com.custom.chat", resolve_activity=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][3:], ["shell", "am", "start", "-n", "com.custom.chat/.MainActivity"])

        # 3. Failed am start falls back cleanly to monkey
        fb_calls: List[List[str]] = []

        def fail_am_runner(cmd, **kw):
            fb_calls.append(list(cmd))
            if "am" in cmd and "start" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "Error: Activity class does not exist.", "")
            return subprocess.CompletedProcess(cmd, 0, "Events injected: 1", "")

        adb_fb = AdbClient("192.0.2.10:5555", adb_bin="adb", runner=fail_am_runner)
        adb_fb.launch_app("com.aliyun.tongyi")
        self.assertEqual(len(fb_calls), 2)
        self.assertEqual(fb_calls[0][3:6], ["shell", "am", "start"])
        self.assertEqual(fb_calls[1][3:6], ["shell", "monkey", "-p"])

        # 4. Failing refreshed activity MUST NOT be cached for future launches
        def fail_resolved_runner(cmd, **kw):
            if "resolve-activity" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, "priority=0\ncom.broken.app/.BadAct\n", "")
            if "am" in cmd and "start" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "Error: Activity class does not exist.", "")
            return subprocess.CompletedProcess(cmd, 0, "Events injected: 1", "")

        adb_bad = AdbClient("192.0.2.10:5555", adb_bin="adb", runner=fail_resolved_runner)
        adb_bad.launch_app("com.broken.app", resolve_activity=True)
        self.assertNotIn("com.broken.app", adb_bad._launch_activity_cache)

    def test_reentrant_batch_ime_session_switches_once_and_restores_on_error(self) -> None:
        ime_ops: List[str] = []

        def ime_runner(cmd, **kw):
            rest = cmd[3:]
            if rest[:3] == ["shell", "ime", "set"]:
                ime_ops.append(rest[3])
            return subprocess.CompletedProcess(cmd, 0, "Input method selected", "")

        adb = AdbClient("192.0.2.10:5555", adb_bin="adb", runner=ime_runner)
        self.assertFalse(adb.in_adb_ime_session)
        with adb.adb_ime_session():
            self.assertTrue(adb.in_adb_ime_session)
            with adb.adb_ime_session():
                self.assertTrue(adb.in_adb_ime_session)
            self.assertTrue(adb.in_adb_ime_session)
            self.assertEqual(ime_ops, [ADB_IME])
        self.assertFalse(adb.in_adb_ime_session)
        self.assertEqual(ime_ops, [ADB_IME, SOGOU_IME])

        # Exception inside nested session still restores SogouIME on outermost exit
        ime_ops.clear()
        with self.assertRaises(RuntimeError):
            with adb.adb_ime_session():
                with adb.adb_ime_session():
                    raise RuntimeError("boom")
        self.assertFalse(adb.in_adb_ime_session)
        self.assertEqual(ime_ops, [ADB_IME, SOGOU_IME])


class TestPhase0PrefetchDedupAndRecordingHook(unittest.TestCase):
    def test_prefetch_skips_initial_dump_and_eliminates_duplicate_ime_dumpsys(self) -> None:
        xml_home = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="我是千问" bounds="[66,689][306,776]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />',
        )
        xml_typed = _wrap_xml(
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" text="你好千问" bounds="[33,2090][900,2190]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,2085][1025,2196]" />',
        )
        xml_done = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="你好千问" bounds="[441,261][1047,391]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="你好！很高兴为你服务。" bounds="[33,562][1047,706]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[320,760][400,820]" />',
        )

        # Only 3 dumps needed: typed verification + poll1 + poll2 (initial dump skipped via initial_nodes!)
        base_phone = ScriptedPhoneRunner([xml_typed, xml_done, xml_done])
        counts = {"dump": 0, "ime_dumpsys": 0}

        def counting_runner(cmd, **kw):
            rest = cmd[3:]
            if len(rest) == 2 and rest[0] == "shell":
                if "uiautomator dump" in rest[1]:
                    counts["dump"] += 1
                if "dumpsys input_method" in rest[1]:
                    counts["ime_dumpsys"] += 1
                    return subprocess.CompletedProcess(cmd, 0, f"mCurMethodId={SOGOU_IME}\nmInputShown=false\n", "")
            return base_phone(cmd, **kw)

        adb = AdbClient("192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=counting_runner)
        prefetched_state = DeviceStateSnapshot("Awake", False, False, QWEN_PROFILE.package, ".MainActivity", SOGOU_IME)
        prefetched_nodes = parse_ui_nodes(xml_home)
        clock = FakeClock()

        with tempfile.TemporaryDirectory() as tmp:
            res = auto_chat(
                adb,
                "你好千问",
                out_path=Path(tmp) / "out.png",
                app="qwen",
                initial_state=prefetched_state,
                initial_nodes=prefetched_nodes,
                sleep_fn=clock.sleep,
                clock_fn=clock,
            )
            self.assertTrue(res.ok)
            self.assertEqual(counts["dump"], 3)
            # Only 1 dumpsys input_method (at end of send_prompt); capture_clean did NOT repeat it!
            self.assertEqual(counts["ime_dumpsys"], 1)

            # Now inside a batch adb_ime_session -> 0 dumpsys input_method calls!
            base_phone2 = ScriptedPhoneRunner([xml_typed, xml_done, xml_done])
            counts2 = {"ime_dumpsys": 0, "ime_set": 0}

            def batch_runner(cmd, **kw):
                rest = cmd[3:]
                if rest[:3] == ["shell", "ime", "set"]:
                    counts2["ime_set"] += 1
                if len(rest) == 2 and rest[0] == "shell" and "dumpsys input_method" in rest[1]:
                    counts2["ime_dumpsys"] += 1
                return base_phone2(cmd, **kw)

            adb2 = AdbClient("192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=batch_runner)
            with adb2.adb_ime_session():
                res2 = auto_chat(
                    adb2,
                    "你好千问",
                    out_path=Path(tmp) / "out2.png",
                    app="qwen",
                    initial_state=prefetched_state,
                    initial_nodes=prefetched_nodes,
                    sleep_fn=clock.sleep,
                    clock_fn=clock,
                )
            self.assertTrue(res2.ok)
            self.assertEqual(counts2["ime_dumpsys"], 0)
            self.assertEqual(counts2["ime_set"], 2)  # 1 enter AdbIME + 1 exit SogouIME

    def test_restore_ime_before_send_runs_before_callback_and_send_tap(self) -> None:
        xml_home = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />',
        )
        xml_typed = _wrap_xml(
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" text="录屏测试" bounds="[33,2000][900,2100]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,1995][1025,2106]" />',
        )
        xml_clean_after_restore = _wrap_xml(
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" text="录屏测试" bounds="[33,2090][900,2190]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,2085][1025,2196]" />',
        )
        base = ScriptedPhoneRunner([xml_home, xml_typed, xml_clean_after_restore])
        timeline: List[str] = []

        def trace_runner(cmd, **kw):
            rest = cmd[3:]
            if rest[:3] == ["shell", "ime", "set"]:
                timeline.append(f"ime:{rest[3]}")
            elif rest[:3] == ["shell", "input", "tap"]:
                timeline.append(f"tap:{rest[3]},{rest[4]}")
            elif rest[:3] == ["shell", "am", "broadcast"]:
                timeline.append("b64")
            return base(cmd, **kw)

        adb = AdbClient("192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=trace_runner)
        res = send_prompt(
            adb,
            "录屏测试",
            app="qwen",
            sleep_fn=lambda _: None,
            restore_ime_before_send=True,
            before_send=lambda: timeline.append("start_record"),
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.send_center, (969, 2140))  # refreshed lower bounds after ADB bar removed!
        self.assertLess(timeline.index(f"ime:{SOGOU_IME}"), timeline.index("start_record"))
        self.assertLess(timeline.index("start_record"), timeline.index("tap:969,2140"))

    def test_restore_ime_before_send_rejects_outer_session_and_retries_idle_busy_dump(self) -> None:
        xml_home = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="发消息或按住说话..." bounds="[172,2134][722,2193]" />',
        )
        xml_typed = _wrap_xml(
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" text="录屏" bounds="[33,2000][900,2100]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,1995][1025,2106]" />',
        )
        xml_clean = _wrap_xml(
            '<node class="android.widget.EditText" package="com.aliyun.tongyi" text="录屏" bounds="[33,2090][900,2190]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="发送消息" bounds="[914,2085][1025,2196]" />',
        )
        # 1. Calling restore_ime_before_send=True inside an outer adb_ime_session must raise ValueError
        adb_outer = AdbClient("192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=ScriptedPhoneRunner([xml_home]))
        with adb_outer.adb_ime_session():
            with self.assertRaises(ValueError):
                send_prompt(adb_outer, "录屏", app="qwen", sleep_fn=lambda _: None, restore_ime_before_send=True)

        # 2. Single transient UI_DUMP_IDLE_BUSY during post-restore keyboard animation retries and refreshes send_xy
        dump_count = 0
        base = ScriptedPhoneRunner([xml_home, xml_typed, xml_clean])

        def busy_once(cmd, **kw):
            nonlocal dump_count
            if len(cmd) >= 5 and cmd[3] == "shell" and "uiautomator dump" in cmd[4]:
                dump_count += 1
                if dump_count == 3:
                    return subprocess.CompletedProcess(cmd, 1, "", "ERROR: could not get idle state.")
            return base(cmd, **kw)

        adb_retry = AdbClient("192.0.2.10:40001", adb_bin="/usr/bin/adb", runner=busy_once)
        res = send_prompt(adb_retry, "录屏", app="qwen", sleep_fn=lambda _: None, restore_ime_before_send=True)
        self.assertTrue(res.ok)
        self.assertEqual(res.send_center, (969, 2140))


class TestPhase0CompletionAndLosslessPng(unittest.TestCase):
    def test_action_result_carries_last_nodes_and_device_state_without_polluting_to_dict(self) -> None:
        from tests.test_v2_navigation import COMPOSER, ActionPhone

        phone = ActionPhone(COMPOSER)
        res = perform_agent_action(phone, launch="qwen", sleep_fn=lambda _: None)
        self.assertTrue(res.ok)
        self.assertGreater(len(res.last_nodes), 0)
        self.assertIsNotNone(res.device_state)
        d = res.to_dict()
        self.assertNotIn("last_nodes", d)
        self.assertNotIn("device_state", d)

    def test_completion_skips_redundant_preflight_on_poll_2_plus_and_checks_on_drift(self) -> None:
        busy = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="问题" bounds="[440,260][1040,340]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="取消" bounds="[914,2085][1025,2196]" />',
        )
        done = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="问题" bounds="[440,260][1040,340]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="答案内容" bounds="[33,560][900,660]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[300,760][380,820]" />',
        )

        class CountingStateAdb(SequenceDumpAdb):
            def __init__(self, dumps, state_seq=None):
                super().__init__(dumps)
                self.state_calls = 0
                self._state_seq = list(state_seq) if state_seq else None

            def get_device_state(self, include_ime: bool = False) -> DeviceStateSnapshot:
                self.state_calls += 1
                if self._state_seq:
                    return self._state_seq[min(self.state_calls - 1, len(self._state_seq) - 1)]
                return DeviceStateSnapshot("Awake", False, False, QWEN_PROFILE.package, ".Main")

        clock = FakeClock()
        adb = CountingStateAdb([busy, busy, done, done])
        initial = DeviceStateSnapshot("Awake", False, False, QWEN_PROFILE.package, ".Main")
        res = wait_for_completion(
            adb=adb,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="问题",
            config=CompletionConfig.for_profile(QWEN_PROFILE),
            initial_state=initial,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.polls, 4)
        # Only Poll 1 ran get_device_state (not Polls 2, 3, 4)!
        self.assertEqual(adb.state_calls, 1)

        # Poll 2 with NotificationShade covering screen body (y2 > 225) DOES re-check preflight!
        shade_xml = _wrap_xml(
            '<node class="android.widget.TextView" package="com.android.systemui" text="通知中心" bounds="[40,300][900,600]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="问题" bounds="[440,260][1040,340]" />',
        )
        clock_shade = FakeClock()
        adb_shade = CountingStateAdb(
            [busy, shade_xml],
            state_seq=[
                DeviceStateSnapshot("Awake", False, False, QWEN_PROFILE.package, ".Main"),
                DeviceStateSnapshot("Awake", False, True, QWEN_PROFILE.package, ".Main"),
            ],
        )
        res_shade = wait_for_completion(
            adb=adb_shade,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="问题",
            config=CompletionConfig.for_profile(QWEN_PROFILE),
            initial_state=initial,
            sleep_fn=clock_shade.sleep,
            clock_fn=clock_shade,
        )
        self.assertFalse(res_shade.ok)
        self.assertEqual(res_shade.reason, "NOTIFICATION_SHADE_OPEN")
        self.assertEqual(adb_shade.state_calls, 2)

        # Explicit initial_sleep / poll_interval overrides remain 100% compatible!
        explicit_cfg = CompletionConfig.for_profile(QWEN_PROFILE, initial_sleep=12.0, poll_interval=4.0)
        self.assertEqual((explicit_cfg.initial_sleep, explicit_cfg.poll_interval, explicit_cfg.adaptive_poll_schedule), (12.0, 4.0, ()))

        # wake=True with an Asleep initial_state MUST still trigger wake_and_dismiss_lockscreen!
        class WakeAdb(SequenceDumpAdb):
            def __init__(self, dumps):
                super().__init__(dumps)
                self.woke = False

            def get_device_state(self, include_ime: bool = False) -> DeviceStateSnapshot:
                return DeviceStateSnapshot("Awake" if self.woke else "Asleep", False, False, QWEN_PROFILE.package, ".Main")

            def wake_and_dismiss_lockscreen(self, settle_sec: float = 0.5, sleep_fn=None) -> None:
                self.woke = True

        w_adb = WakeAdb([done, done])
        res_wake = wait_for_completion(
            adb=w_adb,  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="问题",
            config=CompletionConfig.for_profile(QWEN_PROFILE),
            wake=True,
            initial_state=DeviceStateSnapshot("Asleep", False, False, QWEN_PROFILE.package, ".Main"),
            sleep_fn=FakeClock().sleep,
            clock_fn=FakeClock(),
        )
        self.assertTrue(w_adb.woke)
        self.assertTrue(res_wake.ok)

    def test_adaptive_early_probe_fast_short_answer_and_zero_truncation_on_pause(self) -> None:
        done_short = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="hi" bounds="[440,260][1040,340]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="你好！" bounds="[33,560][500,640]" />',
            '<node class="android.widget.ImageView" package="com.aliyun.tongyi" content-desc="重新生成回答" bounds="[300,700][380,760]" />',
        )
        clock = FakeClock()
        cfg = CompletionConfig.for_profile(QWEN_PROFILE)
        self.assertEqual(cfg.initial_sleep, ADAPTIVE_INITIAL_SLEEP)
        res = wait_for_completion(
            adb=SequenceDumpAdb([done_short, done_short]),  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="hi",
            config=cfg,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.polls, 2)
        # 3.0s initial + 1.5s marker confirm = 4.5s (was 17.0s!)
        self.assertAlmostEqual(res.elapsed_sec, 4.5, places=2)

        # Long reply without bottom marker pausing for 1 full poll interval must NOT truncate!
        partial = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="写长文" bounds="[440,260][1040,340]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="第一段内容..." bounds="[33,450][1040,1200]" />',
        )
        final = _wrap_xml(
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="写长文" bounds="[440,260][1040,340]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="第一段内容..." bounds="[33,450][1040,1200]" />',
            '<node class="android.widget.TextView" package="com.aliyun.tongyi" text="第二段最终结论。" bounds="[33,1250][1040,1900]" />',
        )
        clock2 = FakeClock()
        # Partial repeats once (4.5s pause), then emits final -> must wait for final + 2 full 4.5s intervals!
        res_long = wait_for_completion(
            adb=SequenceDumpAdb([partial, partial, final, final, final]),  # type: ignore[arg-type]
            profile=QWEN_PROFILE,
            prompt="写长文",
            config=CompletionConfig.for_profile(QWEN_PROFILE),
            sleep_fn=clock2.sleep,
            clock_fn=clock2,
        )
        self.assertTrue(res_long.ok)
        self.assertEqual(res_long.completion_signal, "text_stable")
        self.assertIn("第二段最终结论。", res_long.reply_preview)

    def test_lossless_png_compress_level_6_max_abs_diff_zero_and_async_multipage(self) -> None:
        self.assertEqual(PNG_COMPRESS_LEVEL, 6)
        # Build a realistic 1080x2340 RGB image with gradients + sharp edges + ADB bar
        im = make_synthetic_phone_image(with_adb_bar=True)
        px = im.load()
        for y in range(100, 2100, 17):
            for x in range(20, 1060, 3):
                px[x, y] = ((x * 3) % 256, (y * 5) % 256, ((x + y) * 7) % 256)

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "raw.png"
            dst_fast = Path(tmp) / "fast.png"
            dst_opt = Path(tmp) / "opt.png"
            im.save(src, format="PNG", compress_level=1)

            report = crop_clean_file(src, dst_fast, mode="auto")
            self.assertEqual(report.output_size, (1080, 2126))
            self.assertTrue(report.detected_ime_bar)
            im.convert("RGB").crop(report.crop_box).save(dst_opt, format="PNG", optimize=True)

            with Image.open(dst_fast) as im_fast, Image.open(dst_opt) as im_opt:
                self.assertEqual(im_fast.size, im_opt.size)
                diff = ImageChops.difference(im_fast.convert("RGB"), im_opt.convert("RGB"))
                max_abs_diff = max(hi for _, hi in diff.getextrema())
                self.assertEqual(max_abs_diff, 0)

            # Multi-page background ThreadPoolExecutor writes must all be complete and readable on return
            pages = [Image.new("RGB", (108, 234), (c, (c * 2) % 255, (c * 3) % 255)) for c in (40, 90, 150, 210)]
            phone = FakeShotAdb(pages)
            shots = capture_clean(
                phone,
                Path(tmp) / "multi.png",
                raw_out_path=Path(tmp) / "multi_raw.png",
                scroll_pages=4,
                scroll_wait=0.0,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(len(shots), 4)
            for idx, shot in enumerate(shots):
                self.assertTrue(Path(shot.path).is_file())
                self.assertTrue(Path(shot.raw_path).is_file())
                with Image.open(shot.path) as saved:
                    saved.load()
                    self.assertEqual(saved.tobytes(), pages[idx].crop(shot.crop.crop_box).tobytes())


if __name__ == "__main__":
    unittest.main()
