from __future__ import annotations

import os
import re
import select
import socket
import struct
import threading
import time
import uuid
from typing import List, Optional, Tuple

DEFAULT_ADB_HOST = "127.0.0.1"
DEFAULT_ADB_PORT = 5037
_ADB_V2_MAX_STDIN_CHUNK = 32768
_ADB_V2_ID_STDIN = 0
_ADB_V2_ID_STDOUT = 1
_ADB_V2_ID_STDERR = 2
_ADB_V2_ID_EXIT = 3


class _AdbSocketUnavailable(OSError):
    """ADB server on local TCP port is unreachable or rejected the transport before command dispatch."""


class _AdbServiceRejected(RuntimeError):
    """ADB server returned FAIL for a specific service (e.g. shell,v2,raw)."""


class _AdbTransportInterrupted(OSError):
    """ADB socket failed after a command was already dispatched to the device (never replay blindly)."""


def _resolve_adb_server_addr(
    adb_host: Optional[str] = None,
    adb_port: Optional[int] = None,
) -> Tuple[str, int]:
    host = adb_host or os.environ.get("ANDROID_ADB_SERVER_ADDRESS") or DEFAULT_ADB_HOST
    if adb_port is not None:
        port = int(adb_port)
    else:
        raw_port = os.environ.get("ANDROID_ADB_SERVER_PORT")
        try:
            port = int(raw_port) if raw_port else DEFAULT_ADB_PORT
        except ValueError:
            port = DEFAULT_ADB_PORT
    return host, port


class _AdbSocketTransport:
    """
    Pure-stdlib local ADB server TCP transport (`127.0.0.1:5037`) supporting:
    - Persistent `shell,v2,raw:` interactive shell reuse for low-latency commands
    - One-shot `shell,v2,raw:<cmd>` commands with exact exit codes
    - Raw binary `exec:<cmd>` streams (e.g. `exec:screencap -p`)
    """

    def __init__(self, serial: str, host: str = DEFAULT_ADB_HOST, port: int = DEFAULT_ADB_PORT) -> None:
        self.serial = serial
        self.host = host
        self.port = port
        self._lock = threading.Lock()
        self._shell_sock: Optional[socket.socket] = None
        self._v2_supported = True

    @staticmethod
    def _recv_exact(sock: socket.socket, count: int) -> bytes:
        buf = bytearray()
        while len(buf) < count:
            chunk = sock.recv(count - len(buf))
            if not chunk:
                raise EOFError("Unexpected EOF on ADB socket")
            buf.extend(chunk)
        return bytes(buf)

    @classmethod
    def _send_adb_request(cls, sock: socket.socket, payload: str) -> None:
        encoded = payload.encode("utf-8")
        header = f"{len(encoded):04x}".encode("ascii")
        sock.sendall(header + encoded)
        status = cls._recv_exact(sock, 4)
        if status == b"OKAY":
            return
        if status == b"FAIL":
            len_hex = cls._recv_exact(sock, 4).decode("ascii", errors="replace")
            try:
                msg_len = int(len_hex, 16)
            except ValueError:
                msg_len = 0
            reason = cls._recv_exact(sock, msg_len).decode("utf-8", errors="replace") if msg_len > 0 else ""
            raise _AdbServiceRejected(reason or "ADB server returned FAIL")
        raise _AdbSocketUnavailable(f"Unexpected ADB status prefix: {status!r}")

    def _connect_service(self, service: str, timeout: float) -> socket.socket:
        connect_timeout = max(0.5, min(float(timeout), 3.0))
        try:
            sock = socket.create_connection((self.host, self.port), timeout=connect_timeout)
        except OSError as exc:
            raise _AdbSocketUnavailable(f"Cannot connect to ADB server {self.host}:{self.port}: {exc}") from exc
        try:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            sock.settimeout(max(0.5, float(timeout)))
            try:
                self._send_adb_request(sock, f"host:transport:{self.serial}")
            except _AdbServiceRejected as exc:
                raise _AdbSocketUnavailable(f"ADB transport unavailable: {exc}") from exc
            self._send_adb_request(sock, service)
            return sock
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise

    @classmethod
    def _read_v2_packet(cls, sock: socket.socket) -> Optional[Tuple[int, bytes]]:
        hdr = bytearray()
        while len(hdr) < 5:
            chunk = sock.recv(5 - len(hdr))
            if not chunk:
                if not hdr:
                    return None
                raise EOFError("Truncated ADB v2 packet header")
            hdr.extend(chunk)
        pkt_id, plen = struct.unpack("<BI", bytes(hdr))
        body = cls._recv_exact(sock, plen) if plen else b""
        return pkt_id, body

    @staticmethod
    def _can_use_persistent(cmd: str) -> bool:
        if not cmd or "\n" in cmd or "\r" in cmd or "screenrecord" in cmd:
            return False
        if cmd.rstrip().endswith("\\"):
            return False
        if re.search(r"(?<![&>])&(?!&|>)", cmd):
            return False
        if re.search(r"(?:^|[;&|]\s*)(?:exit|exec)\b", cmd):
            return False
        return True

    def _close_shell_locked(self) -> None:
        sock = self._shell_sock
        self._shell_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _is_socket_stale(self, sock: socket.socket) -> bool:
        """Non-blocking probe: an idle persistent shell should never be readable before we write."""
        try:
            readable, _, errored = select.select([sock], [], [sock], 0.0)
            return bool(readable or errored)
        except (OSError, ValueError):
            return True

    def close(self) -> None:
        with self._lock:
            self._close_shell_locked()

    def _run_persistent_shell(self, cmd: str, timeout: float) -> Tuple[str, str, int]:
        deadline = time.monotonic() + float(timeout)
        with self._lock:
            if self._shell_sock is not None and self._is_socket_stale(self._shell_sock):
                self._close_shell_locked()
            if self._shell_sock is None:
                self._shell_sock = self._connect_service("shell,v2,raw:", timeout)
            sock = self._shell_sock
            token = f"__DH_END_{uuid.uuid4().hex}__"
            out_marker = f"{token}:".encode("ascii")
            err_marker = f"{token}\n".encode("ascii")
            wire = (
                f"{cmd}\n__dh_rc=$?; "
                f"printf '\\n{token}:%d\\n' \"$__dh_rc\"; "
                f"printf '{token}\\n' >&2\n"
            ).encode("utf-8")
            out = bytearray()
            err = bytearray()
            out_done = False
            err_done = False
            parsed_rc = 0
            raw_out = b""
            raw_err = b""
            try:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise socket.timeout("ADB shell timed out")
                sock.settimeout(rem)
                for off in range(0, len(wire), _ADB_V2_MAX_STDIN_CHUNK):
                    chunk = wire[off : off + _ADB_V2_MAX_STDIN_CHUNK]
                    sock.sendall(struct.pack("<BI", _ADB_V2_ID_STDIN, len(chunk)) + chunk)

                while not (out_done and err_done):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise socket.timeout("ADB shell timed out")
                    sock.settimeout(rem)
                    pkt = self._read_v2_packet(sock)
                    if pkt is None:
                        raise EOFError("Persistent ADB shell closed")
                    pkt_id, body = pkt
                    if pkt_id == _ADB_V2_ID_STDOUT:
                        out.extend(body)
                        if not out_done:
                            idx = out.find(out_marker)
                            if idx != -1:
                                nl = out.find(b"\n", idx)
                                if nl != -1:
                                    rc_bytes = bytes(out[idx + len(out_marker) : nl]).strip()
                                    parsed_rc = int(rc_bytes.decode("ascii"))
                                    raw_out = bytes(out[:idx])
                                    if raw_out.endswith(b"\n"):
                                        raw_out = raw_out[:-1]
                                    out_done = True
                    elif pkt_id == _ADB_V2_ID_STDERR:
                        err.extend(body)
                        if not err_done:
                            eidx = err.find(err_marker)
                            if eidx != -1:
                                raw_err = bytes(err[:eidx])
                                err_done = True
                    elif pkt_id == _ADB_V2_ID_EXIT:
                        raise EOFError("Persistent ADB shell exited")
                return (
                    raw_out.decode("utf-8", errors="replace"),
                    raw_err.decode("utf-8", errors="replace"),
                    parsed_rc,
                )
            except socket.timeout:
                self._close_shell_locked()
                raise
            except (EOFError, OSError, ValueError) as exc:
                self._close_shell_locked()
                raise _AdbTransportInterrupted(f"Persistent ADB shell disconnected mid-command: {exc}") from exc

    def _run_oneshot_shell(self, cmd: str, timeout: float) -> Tuple[str, str, int]:
        deadline = time.monotonic() + float(timeout)
        if self._v2_supported:
            try:
                sock = self._connect_service(f"shell,v2,raw:{cmd}", timeout)
            except _AdbServiceRejected:
                self._v2_supported = False
            else:
                out = bytearray()
                err = bytearray()
                rc = 0
                try:
                    while True:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise socket.timeout("ADB shell timed out")
                        sock.settimeout(rem)
                        pkt = self._read_v2_packet(sock)
                        if pkt is None:
                            break
                        pkt_id, body = pkt
                        if pkt_id == _ADB_V2_ID_STDOUT:
                            out.extend(body)
                        elif pkt_id == _ADB_V2_ID_STDERR:
                            err.extend(body)
                        elif pkt_id == _ADB_V2_ID_EXIT and body:
                            rc = body[0]
                    return (
                        bytes(out).decode("utf-8", errors="replace"),
                        bytes(err).decode("utf-8", errors="replace"),
                        rc,
                    )
                except socket.timeout:
                    raise
                except (EOFError, OSError) as exc:
                    raise _AdbTransportInterrupted(f"ADB shell disconnected mid-command: {exc}") from exc
                finally:
                    try:
                        sock.close()
                    except OSError:
                        pass

        # Legacy ADB v1 `shell:<cmd>` silently masks exit codes as 0; reject so AdbClient falls back cleanly to adb subprocess.
        raise _AdbServiceRejected("ADB shell,v2,raw service unavailable on transport")

    def run_shell(self, cmd: str, timeout: float) -> Tuple[str, str, int]:
        if self._v2_supported and self._can_use_persistent(cmd):
            try:
                return self._run_persistent_shell(cmd, timeout)
            except _AdbServiceRejected:
                self._v2_supported = False
        return self._run_oneshot_shell(cmd, timeout)

    def run_exec_out(self, cmd: str, timeout: float) -> bytes:
        deadline = time.monotonic() + float(timeout)
        sock = self._connect_service(f"exec:{cmd}", timeout)
        chunks: List[bytes] = []
        try:
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise socket.timeout("ADB exec-out timed out")
                sock.settimeout(rem)
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
        finally:
            try:
                sock.close()
            except OSError:
                pass
        return b"".join(chunks)
