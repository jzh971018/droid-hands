"""
Persistent on-device UI & media bridge client for `droid-ui-agent.dex`.

Provides 50x-200x faster UI hierarchy inspection (UiAutomation in-memory tree),
real-time AccessibilityEvent idle/quiet detection, zero-IME-switch ACTION_SET_TEXT,
zero-velocity InputManager touch drags, lossless deflate1 screenshot frames with
on-device CRC32 dedup, and a 3-second on-device SogouIME self-healing watchdog.

Always degrades transparently back to standard ADB commands if the device cannot
launch `app_process` or the connection drops.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import subprocess
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

from .xml_ui import UiNode

DEFAULT_DEX_PATH = Path(__file__).resolve().parent / "assets" / "droid-ui-agent.dex"
REMOTE_DEX_PATH = "/data/local/tmp/droid-ui-agent.dex"
REMOTE_SHA_PATH = "/data/local/tmp/droid-ui-agent.sha256"

KEYCODE_MAP: Dict[str, int] = {
    "KEYCODE_HOME": 3,
    "KEYCODE_BACK": 4,
    "KEYCODE_ENTER": 66,
    "KEYCODE_DEL": 67,
    "KEYCODE_MENU": 82,
    "KEYCODE_APP_SWITCH": 187,
    "KEYCODE_WAKEUP": 224,
    "KEYCODE_SLEEP": 223,
    "KEYCODE_PASTE": 279,
    "3": 3,
    "4": 4,
    "66": 66,
    "67": 67,
    "187": 187,
    "224": 224,
    "279": 279,
}


class AgentError(RuntimeError):
    """Raised when the on-device agent transport fails or rejects an RPC."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details = details or {}


def parse_agent_nodes(raw_nodes: Any) -> List[UiNode]:
    """Decode compact array-of-tuples node payloads from DroidUiAgent into UiNode instances."""
    if not isinstance(raw_nodes, list):
        return []
    out: List[UiNode] = []
    for item in raw_nodes:
        if not isinstance(item, (list, tuple)) or len(item) < 7:
            continue
        bounds_raw = item[5]
        if not isinstance(bounds_raw, (list, tuple)) or len(bounds_raw) != 4:
            continue
        flags = int(item[6])
        out.append(
            UiNode(
                cls=str(item[0] or ""),
                package=str(item[1] or ""),
                resource_id=str(item[2] or ""),
                text=str(item[3] or ""),
                desc=str(item[4] or ""),
                bounds=(int(bounds_raw[0]), int(bounds_raw[1]), int(bounds_raw[2]), int(bounds_raw[3])),
                clickable=bool(flags & 1),
                enabled=bool(flags & 2),
                focused=bool(flags & 4),
                scrollable=bool(flags & 8),
                password=bool(flags & 16),
                selected=bool(flags & 32),
                checked=bool(flags & 64),
                showing_hint=bool(flags & 256),
            )
        )
    return out


def resolve_dex_path(explicit: Optional[Path] = None) -> Optional[Path]:
    if explicit is not None:
        p = Path(explicit).expanduser().resolve()
        return p if p.is_file() else None
    env = os.environ.get("DROID_HANDS_AGENT_DEX", "").strip()
    if env:
        p = Path(env).expanduser().resolve()
        return p if p.is_file() else None
    return DEFAULT_DEX_PATH if DEFAULT_DEX_PATH.is_file() else None


class DroidAgentClient:
    """Manages one `droid-ui-agent.dex` process and forwarded TCP control channel."""

    def __init__(
        self,
        adb_bin: str,
        serial: str,
        *,
        dex_path: Optional[Path] = None,
        socket_name: Optional[str] = None,
        connect_timeout: float = 8.0,
        rpc_timeout: float = 20.0,
        keep_alive: Optional[bool] = None,
        idle_timeout_ms: int = 1_800_000,
    ) -> None:
        self.adb_bin = adb_bin
        self.serial = serial
        self.dex_path = resolve_dex_path(dex_path)
        digest = hashlib.sha1(serial.encode("utf-8", errors="ignore")).hexdigest()[:8]
        self.socket_name = socket_name or f"droid_ui_agent_{digest}"
        self.connect_timeout = connect_timeout
        self.rpc_timeout = rpc_timeout
        if keep_alive is None:
            env_ka = os.environ.get("DROID_HANDS_AGENT_KEEPALIVE", "1").strip().lower()
            self.keep_alive = env_ka not in ("0", "false", "no", "off")
        else:
            self.keep_alive = bool(keep_alive)
        self.idle_timeout_ms = max(0, int(idle_timeout_ms))

        self._rpc_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._forward_port: Optional[int] = None
        self._sock: Optional[socket.socket] = None
        self._reader: Any = None
        self._closed = False
        self._connected = False
        self._attached_persistent = False
        self._dex_sha = ""
        self.sdk_int: int = 0

    @property
    def is_connected(self) -> bool:
        return self._connected and not self._closed and self._sock is not None

    def _adb(self, *args: str, timeout: float = 15.0, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.adb_bin, "-s", self.serial, *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)

    def _local_dex_sha(self) -> str:
        if self._dex_sha:
            return self._dex_sha
        if self.dex_path is None or not self.dex_path.is_file():
            raise AgentError("DEX_MISSING", "Prebuilt droid-ui-agent.dex not found.")
        self._dex_sha = hashlib.sha256(self.dex_path.read_bytes()).hexdigest()
        return self._dex_sha

    def _find_existing_forward_port(self) -> Optional[int]:
        fwd_list = self._adb("forward", "--list", timeout=5.0, check=False)
        if fwd_list.returncode != 0:
            return None
        target_remote = f"localabstract:{self.socket_name}"
        for line in (fwd_list.stdout or "").splitlines():
            parts = line.strip().split()
            if len(parts) >= 3 and parts[0] == self.serial and parts[2] == target_remote:
                m = re.fullmatch(r"tcp:(\d+)", parts[1])
                if m:
                    return int(m.group(1))
        return None

    def _remove_forward_port(self, port: int) -> None:
        try:
            self._adb("forward", "--remove", f"tcp:{port}", timeout=5.0, check=False)
        except (AgentError, OSError, subprocess.SubprocessError):
            pass

    def _try_attach_existing_locked(self, local_sha: str, *, port: Optional[int] = None, keep_forward_on_fail: bool = False) -> bool:
        if port is None:
            port = self._find_existing_forward_port()
        if port is None:
            fwd = self._adb("forward", "tcp:0", f"localabstract:{self.socket_name}", timeout=5.0, check=False)
            if fwd.returncode != 0 or not (fwd.stdout or "").strip().isdigit():
                return False
            port = int(fwd.stdout.strip())
        self._forward_port = port
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=1.5)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(2.0)
            self._sock = sock
            self._reader = sock.makefile("rb")
            ping = self._rpc_locked({"cmd": "ping"}, timeout=2.0)[0]
            remote_sha = str(ping.get("dex_sha") or "")
            if ping.get("ok") and (not local_sha or remote_sha == local_sha):
                self.sdk_int = int(ping.get("sdk") or 0)
                self._connected = True
                self._attached_persistent = True
                self._sock.settimeout(self.rpc_timeout)
                return True
            if ping.get("ok"):
                try:
                    self._rpc_locked({"cmd": "shutdown"}, timeout=1.5)
                except (AgentError, OSError, ValueError):
                    pass
        except (AgentError, OSError, ValueError):
            pass
        self._close_socket_locked()
        self._connected = False
        self._attached_persistent = False
        if not keep_forward_on_fail:
            self._remove_forward_port(port)
            self._forward_port = None
        return False

    def _ensure_dex_pushed(self, local_sha: Optional[str] = None) -> None:
        sha = local_sha or self._local_dex_sha()
        chk = self._adb(
            "shell",
            f"test -f {REMOTE_DEX_PATH} && cat {REMOTE_SHA_PATH} 2>/dev/null || true",
            timeout=10.0,
            check=False,
        )
        if chk.stdout.strip() == sha:
            return
        push = self._adb("push", str(self.dex_path), REMOTE_DEX_PATH, timeout=20.0, check=False)
        if push.returncode != 0:
            raise AgentError("DEX_PUSH_FAILED", f"Could not push agent dex: {(push.stderr or push.stdout).strip()}")
        self._adb(
            "shell",
            f"chmod 644 {REMOTE_DEX_PATH} && printf '%s' {sha} > {REMOTE_SHA_PATH}",
            timeout=10.0,
            check=False,
        )

    def start(self) -> None:
        with self._rpc_lock:
            if self._connected and self._sock is not None:
                return
            self._closed = False
            local_sha = self._local_dex_sha()
            if self.keep_alive and self._try_attach_existing_locked(local_sha):
                return

            self._ensure_dex_pushed(local_sha)

            # Clean up any orphaned agent holding the same abstract socket.
            self._adb("shell", f"pkill -f 'DroidUiAgent {self.socket_name}' || true", timeout=8.0, check=False)

            if self.keep_alive:
                remote_log = f"/data/local/tmp/{self.socket_name}.log"
                launch_shell = (
                    f"nohup sh -c 'CLASSPATH={REMOTE_DEX_PATH} app_process / "
                    f"com.droidhands.agent.DroidUiAgent {self.socket_name} {int(self.idle_timeout_ms)} {local_sha} "
                    f">{remote_log} 2>&1 </dev/null &' >/dev/null 2>&1 </dev/null"
                )
                try:
                    self._adb("shell", launch_shell, timeout=5.0, check=False)
                except subprocess.TimeoutExpired:
                    pass
                deadline = time.monotonic() + self.connect_timeout
                # Reuse one adb forward port across cold-start retries (avoids 3 adb spawns per 150ms poll).
                shared_port = self._find_existing_forward_port()
                if shared_port is None:
                    fwd = self._adb("forward", "tcp:0", f"localabstract:{self.socket_name}", timeout=5.0, check=False)
                    if fwd.returncode == 0 and (fwd.stdout or "").strip().isdigit():
                        shared_port = int(fwd.stdout.strip())
                try:
                    while time.monotonic() < deadline:
                        if self._try_attach_existing_locked(
                            local_sha, port=shared_port, keep_forward_on_fail=(shared_port is not None)
                        ):
                            return
                        time.sleep(0.15)
                finally:
                    if not self._connected and shared_port is not None:
                        self._remove_forward_port(shared_port)
                        self._forward_port = None
                raise AgentError(
                    "AGENT_START_FAILED",
                    f"Persistent agent did not respond to ping within {self.connect_timeout}s",
                )

            launch_cmd = [
                self.adb_bin,
                "-s",
                self.serial,
                "shell",
                f"CLASSPATH={REMOTE_DEX_PATH} app_process / com.droidhands.agent.DroidUiAgent {self.socket_name} 0 {local_sha}",
            ]
            proc = subprocess.Popen(
                launch_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            self._proc = proc

            ready_event = threading.Event()
            ready_info: Dict[str, str] = {}

            def _drain_stdout() -> None:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not ready_event.is_set() and line:
                        if "DROID_UI_AGENT_READY" in line:
                            ready_info["ready"] = line
                            ready_event.set()
                        elif "DROID_UI_AGENT_FATAL" in line:
                            ready_info["fatal"] = line
                            ready_event.set()
                if not ready_event.is_set():
                    ready_event.set()

            drainer = threading.Thread(target=_drain_stdout, name="droid-agent-stdout", daemon=True)
            drainer.start()

            if not ready_event.wait(timeout=self.connect_timeout) or "ready" not in ready_info:
                err_msg = ready_info.get("fatal") or f"Agent did not signal READY within {self.connect_timeout}s"
                self._teardown_locked(send_shutdown=False)
                raise AgentError("AGENT_START_FAILED", err_msg)

            fwd = self._adb("forward", "tcp:0", f"localabstract:{self.socket_name}", timeout=10.0, check=False)
            if fwd.returncode != 0 or not fwd.stdout.strip().isdigit():
                self._teardown_locked(send_shutdown=False)
                raise AgentError("AGENT_FORWARD_FAILED", f"adb forward failed: {(fwd.stderr or fwd.stdout).strip()}")
            self._forward_port = int(fwd.stdout.strip())

            self._connect_socket_locked()
            ping = self._rpc_locked({"cmd": "ping"}, timeout=5.0)[0]
            if not ping.get("ok"):
                self._teardown_locked(send_shutdown=False)
                raise AgentError("AGENT_PING_FAILED", f"Agent ping failed: {ping}")
            self.sdk_int = int(ping.get("sdk") or 0)
            self._connected = True
            self._attached_persistent = False

    def _connect_socket_locked(self) -> None:
        self._close_socket_locked()
        if self._forward_port is None:
            raise AgentError("AGENT_NO_PORT", "No forwarded port available.")
        sock = socket.create_connection(("127.0.0.1", self._forward_port), timeout=self.connect_timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(self.rpc_timeout)
        self._sock = sock
        self._reader = sock.makefile("rb")

    def _close_socket_locked(self) -> None:
        if self._reader is not None:
            try:
                self._reader.close()
            except (OSError, ValueError):
                pass
            self._reader = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _rpc_locked(self, payload: Dict[str, Any], *, timeout: Optional[float] = None) -> Tuple[Dict[str, Any], bytes]:
        if self._sock is None or self._reader is None:
            raise AgentError("AGENT_DISCONNECTED", "Agent socket is not connected.")
        old_timeout = self._sock.gettimeout()
        if timeout is not None:
            self._sock.settimeout(timeout)
        try:
            raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self._sock.sendall(raw)
            line = self._reader.readline()
            if not line:
                raise AgentError("AGENT_EOF", "Agent closed control socket unexpectedly.")
            hdr = json.loads(line.decode("utf-8"))
            nbytes = int(hdr.get("bytes") or 0)
            blob = b""
            if nbytes > 0:
                buf = bytearray()
                while len(buf) < nbytes:
                    chunk = self._reader.read(nbytes - len(buf))
                    if not chunk:
                        raise AgentError("AGENT_TRUNCATED", f"Expected {nbytes} bytes, got {len(buf)}.")
                    buf.extend(chunk)
                blob = bytes(buf)
            return hdr, blob
        except AgentError:
            raise
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            self._close_socket_locked()
            self._connected = False
            raise AgentError("AGENT_RPC_FAILED", str(exc)) from exc
        finally:
            if self._sock is not None and timeout is not None:
                try:
                    self._sock.settimeout(old_timeout)
                except OSError:
                    pass

    def rpc(
        self,
        payload: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
        retry_reconnect: bool = False,
    ) -> Tuple[Dict[str, Any], bytes]:
        with self._rpc_lock:
            if self._closed:
                raise AgentError("AGENT_CLOSED", "Agent client is closed.")
            try:
                return self._rpc_locked(payload, timeout=timeout)
            except AgentError:
                if (
                    not retry_reconnect
                    or self._forward_port is None
                    or (self._proc is not None and self._proc.poll() is not None)
                ):
                    raise
                self._connect_socket_locked()
                self._connected = True
                return self._rpc_locked(payload, timeout=timeout)

    def device_state(self) -> Dict[str, Any]:
        hdr, _ = self.rpc({"cmd": "device_state"}, timeout=8.0, retry_reconnect=True)
        if not hdr.get("ok"):
            raise AgentError("DEVICE_STATE_FAILED", str(hdr))
        return hdr

    def dump_nodes(self, *, all_windows: bool = False, timeout: float = 10.0) -> List[UiNode]:
        hdr, _ = self.rpc({"cmd": "dump_tree", "all_windows": all_windows}, timeout=timeout, retry_reconnect=True)
        if not hdr.get("ok"):
            raise AgentError("DUMP_TREE_FAILED", str(hdr))
        return parse_agent_nodes(hdr.get("nodes"))

    def wait_quiet(
        self,
        *,
        quiet_ms: int = 650,
        timeout_ms: int = 10000,
        min_wait_ms: int = 0,
        include_tree: bool = True,
    ) -> Tuple[bool, List[UiNode], Dict[str, Any]]:
        rpc_timeout = max(10.0, (timeout_ms + min_wait_ms) / 1000.0 + 5.0)
        hdr, _ = self.rpc(
            {
                "cmd": "wait_quiet",
                "quiet_ms": int(quiet_ms),
                "timeout_ms": int(timeout_ms),
                "min_wait_ms": int(min_wait_ms),
                "include_tree": bool(include_tree),
            },
            timeout=rpc_timeout,
            retry_reconnect=False,
        )
        if not hdr.get("ok"):
            raise AgentError("WAIT_QUIET_FAILED", str(hdr))
        nodes = parse_agent_nodes(hdr.get("nodes")) if include_tree else []
        return bool(hdr.get("quiet")), nodes, hdr

    def set_text(
        self,
        text: str,
        *,
        bounds: Optional[Tuple[int, int, int, int]] = None,
        include_tree: bool = True,
    ) -> Tuple[bool, str, List[UiNode], Dict[str, Any]]:
        req: Dict[str, Any] = {"cmd": "set_text", "text": text, "include_tree": include_tree}
        if bounds is not None:
            req["bounds"] = [int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])]
        hdr, _ = self.rpc(req, timeout=10.0, retry_reconnect=False)
        nodes = parse_agent_nodes(hdr.get("nodes")) if include_tree else []
        return bool(hdr.get("ok")), str(hdr.get("landed_text") or ""), nodes, hdr

    def tap(self, x: int, y: int) -> None:
        hdr, _ = self.rpc({"cmd": "tap", "x": int(x), "y": int(y)}, timeout=8.0, retry_reconnect=False)
        if not hdr.get("ok"):
            raise AgentError("TAP_FAILED", str(hdr))

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        move_ms: int = 180,
        hold_ms: int = 55,
        steps: int = 18,
    ) -> Dict[str, Any]:
        hdr, _ = self.rpc(
            {
                "cmd": "drag",
                "x1": int(x1),
                "y1": int(y1),
                "x2": int(x2),
                "y2": int(y2),
                "move_ms": int(move_ms),
                "hold_ms": int(hold_ms),
                "steps": int(steps),
            },
            timeout=max(8.0, (move_ms + hold_ms) / 1000.0 + 5.0),
            retry_reconnect=False,
        )
        if not hdr.get("ok"):
            raise AgentError("DRAG_FAILED", str(hdr))
        return hdr

    def key(self, keycode: int) -> None:
        hdr, _ = self.rpc({"cmd": "key", "keycode": int(keycode)}, timeout=8.0, retry_reconnect=False)
        if not hdr.get("ok"):
            raise AgentError("KEY_FAILED", str(hdr))

    def screenshot_image(
        self,
        *,
        crop_top: int = 0,
        crop_bottom: int = 0,
        hash_top: int = 86,
        hash_bottom: int = 32,
        fmt: str = "deflate1",
        prev_hash: str = "",
        timeout: float = 15.0,
    ) -> Tuple[Optional[Image.Image], str, bool, Dict[str, Any]]:
        hdr, blob = self.rpc(
            {
                "cmd": "screenshot",
                "crop_top": int(crop_top),
                "crop_bottom": int(crop_bottom),
                "hash_top": int(hash_top),
                "hash_bottom": int(hash_bottom),
                "format": fmt,
                "prev_hash": prev_hash,
            },
            timeout=timeout,
            retry_reconnect=True,
        )
        if not hdr.get("ok"):
            raise AgentError("SCREENSHOT_FAILED", str(hdr))
        h_val = str(hdr.get("hash") or "")
        if hdr.get("unchanged"):
            return None, h_val, True, hdr
        used_fmt = str(hdr.get("format") or fmt)
        w, h = int(hdr["width"]), int(hdr["height"])
        if used_fmt == "deflate1":
            rgba = zlib.decompress(blob)
            im = Image.frombytes("RGBA", (w, h), rgba).convert("RGB")
        else:
            im = Image.open(io.BytesIO(blob))
            im.load()
            im = im.convert("RGB")
        return im, h_val, False, hdr

    def arm_watchdog(self, restore_ime: str, *, timeout_ms: int = 3000) -> bool:
        try:
            hdr, _ = self.rpc(
                {"cmd": "arm_watchdog", "restore_ime": restore_ime, "timeout_ms": int(timeout_ms)},
                timeout=5.0,
                retry_reconnect=True,
            )
            return bool(hdr.get("ok") and hdr.get("armed"))
        except AgentError:
            return False

    def disarm_watchdog(self) -> None:
        try:
            self.rpc({"cmd": "disarm_watchdog"}, timeout=5.0, retry_reconnect=False)
        except AgentError:
            pass

    def _teardown_locked(self, *, send_shutdown: bool = True) -> None:
        if send_shutdown and self._sock is not None:
            try:
                self._rpc_locked({"cmd": "shutdown"}, timeout=3.0)
            except (AgentError, OSError, ValueError):
                pass
        self._close_socket_locked()
        self._connected = False
        if self._forward_port is not None:
            port = self._forward_port
            self._forward_port = None
            try:
                self._adb("forward", "--remove", f"tcp:{port}", timeout=5.0, check=False)
            except (AgentError, OSError, subprocess.SubprocessError):
                pass
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                proc.wait(timeout=2.0)
            except (subprocess.SubprocessError, OSError):
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except (subprocess.SubprocessError, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass

    def close(self, *, shutdown_agent: Optional[bool] = None) -> None:
        with self._rpc_lock:
            self._closed = True
            if shutdown_agent is None:
                shutdown_agent = not (self.keep_alive and self._attached_persistent)
            if shutdown_agent:
                self._teardown_locked(send_shutdown=True)
            else:
                self._close_socket_locked()
                self._connected = False
