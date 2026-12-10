"""Clean Android screen recording (scrcpy live H.264 stream or fallback screenrecord) + smooth long-answer scrolling."""
from __future__ import annotations

import json
import logging
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Type

from .adb import AdbClient, AdbError, preflight_device_state
from .apps import resolve_profile
from .xml_ui import parse_ui_nodes

DEFAULT_RECORD_BIT_RATE = 5_000_000
VALID_RECORD_BACKENDS = frozenset({"auto", "scrcpy", "screenrecord"})

# Showcase drag span inside an unobstructed ~1600px chat viewport (~1100px glide, ~500px overlap).
RECORD_SHOWCASE_SWIPE: Tuple[int, int, int, int] = (540, 1720, 540, 620)

# Genuine end-of-reply toolbar actions that only appear at the bottom of an AI response
# (excludes labels that some apps also render on a blank-chat greeting card).
REPLY_BOTTOM_TOOLBAR_LABELS = frozenset({
    "重新生成回答",
    "重新生成",
    "重新回答",
    "收藏回答",
    "点赞",
    "点踩",
    "评价回答",
    "read_aloud",
})


class ScreenRecordError(AdbError):
    """Structured failure raised during screen recording, pull, or MP4 verification."""

    def __init__(
        self,
        message: str,
        code: str = "SCREENRECORD_FAILED",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(code, message, details)


def _record_error(message: str, error_cls: Optional[Type[Exception]] = None) -> Exception:
    cls = error_cls or ScreenRecordError
    return cls(message)


def verify_mp4(
    path: Path,
    probe: bool = True,
    *,
    error_cls: Optional[Type[Exception]] = None,
) -> None:
    """Validate that an MP4 file has a valid ISO BMFF header and (optionally) a positive-duration video stream."""
    mp4_path = Path(path)
    with mp4_path.open("rb") as f:
        head = f.read(32)
    if len(head) < 12 or head[4:8] != b"ftyp":
        raise _record_error("Invalid or incomplete screen recording", error_cls)
    if probe and shutil.which("ffprobe"):
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_type:format=duration",
                "-of",
                "json",
                str(mp4_path),
            ],
            capture_output=True,
            timeout=15,
            check=False,
        )
        try:
            info = json.loads(proc.stdout)
            valid = (
                proc.returncode == 0
                and any(s.get("codec_type") == "video" for s in info["streams"])
                and float(info["format"]["duration"]) > 0
            )
        except (ValueError, TypeError, KeyError):
            valid = False
        if not valid:
            raise _record_error("ffprobe could not validate the screen recording", error_cls)


def _node_matches_pkg(node: Any, expected_pkg: str) -> bool:
    if not expected_pkg:
        return True
    pkg = getattr(node, "package", "") or ""
    return not pkg or pkg == expected_pkg


def has_reply_bottom_toolbar(
    nodes: Sequence[Any],
    profile: Any = None,
    *,
    expected_pkg: str = "",
) -> bool:
    """Return True when a genuine end-of-reply action bar is already visible inside the viewport."""
    extra = set()
    if profile is not None:
        for lbl in getattr(profile, "done_texts", ()):
            if lbl:
                extra.add(lbl)
    markers = REPLY_BOTTOM_TOOLBAR_LABELS | extra
    for node in nodes or ():
        if not getattr(node, "is_visible", True) or not _node_matches_pkg(node, expected_pkg):
            continue
        bounds = getattr(node, "bounds", None)
        if not bounds or len(bounds) != 4 or bounds[1] < 240 or bounds[3] > 1980:
            continue
        desc = (getattr(node, "desc", "") or "").strip()
        text = (getattr(node, "text", "") or "").strip()
        if desc in markers or text in markers:
            return True
    return False


def _viewport_text_signature(nodes: Sequence[Any], *, expected_pkg: str = "") -> Tuple[Tuple[str, int], ...]:
    """Compact signature of visible mid-screen answer text lines for bottom-reached detection."""
    sig: List[Tuple[str, int]] = []
    for node in nodes or ():
        if not getattr(node, "is_visible", True) or not _node_matches_pkg(node, expected_pkg):
            continue
        cls = getattr(node, "cls", "") or ""
        if "EditText" in cls:
            continue
        bounds = getattr(node, "bounds", None)
        if not bounds or len(bounds) != 4 or bounds[1] < 240 or bounds[3] > 1950:
            continue
        txt = (getattr(node, "text", "") or "").strip()
        if len(txt) < 2:
            continue
        sig.append((txt[:48], bounds[1] // 16))
        if len(sig) >= 12:
            break
    return tuple(sig)


def _dump_nodes_safe(adb: Any, parse_nodes_fn: Optional[Callable[[str], Sequence[Any]]] = parse_ui_nodes) -> List[Any]:
    dump_nodes_fn = getattr(adb, "dump_ui_nodes", None)
    if callable(dump_nodes_fn):
        try:
            res = dump_nodes_fn()
            if isinstance(res, (list, tuple)):
                return list(res)
        except (AdbError, OSError, ValueError, RuntimeError):
            pass
    xml_fn = getattr(adb, "dump_ui_xml", None)
    if callable(xml_fn) and callable(parse_nodes_fn):
        try:
            xml = xml_fn()
            if isinstance(xml, str) and "<hierarchy" in xml:
                return list(parse_nodes_fn(xml))
        except (AdbError, OSError, ValueError, RuntimeError):
            pass
    return []


def scroll_recording_to_bottom(
    adb: Any,
    profile: Any = None,
    *,
    initial_nodes: Sequence[Any] = (),
    foreground_pkg: str = "",
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    max_pages: int = 12,
    max_seconds: float = 45.0,
    pause_sec: float = 0.55,
    move_ms: int = 800,
    hold_ms: int = 60,
    steps: int = 45,
    parse_nodes_fn: Optional[Callable[[str], Sequence[Any]]] = parse_ui_nodes,
) -> Tuple[int, List[Any]]:
    """
    Smoothly showcase-scroll a long AI reply to the bottom while screen recording is active.

    - Short <= 1-screen answers whose bottom action toolbar is already visible: 0 swipes (no overscroll bounce).
    - Long multi-screen answers: glides smoothly (~60fps zero-velocity InputManager drag when the
      on-device agent is connected, falling back to `adb.swipe`) with brief viewer reading pauses
      until the reply bottom toolbar enters the viewport or viewport content stops advancing.
    Returns `(pages_scrolled, latest_nodes)`.
    """
    nodes = list(initial_nodes or ())
    if not nodes:
        nodes = _dump_nodes_safe(adb, parse_nodes_fn=parse_nodes_fn)
    if not nodes:
        return 0, []
    if has_reply_bottom_toolbar(nodes, profile, expected_pkg=foreground_pkg):
        return 0, nodes
    if max_pages <= 0 or max_seconds <= 1.0:
        return 0, nodes

    agent = getattr(adb, "active_agent", None)
    use_agent_drag = (
        agent is not None
        and getattr(agent, "is_connected", None) is True
        and callable(getattr(agent, "drag", None))
    )
    deadline = clock_fn() + max_seconds
    scrolled = 0
    prev_sig = _viewport_text_signature(nodes, expected_pkg=foreground_pkg)

    # Brief pause on Page 1 before beginning smooth downward glide so viewers see the opening clearly.
    if pause_sec > 0:
        sleep_fn(min(pause_sec, 0.45))

    for _ in range(max_pages):
        if clock_fn() >= deadline:
            break
        if use_agent_drag and agent is not None:
            try:
                agent.drag(*RECORD_SHOWCASE_SWIPE, move_ms=move_ms, hold_ms=hold_ms, steps=steps)
            except (AdbError, OSError, RuntimeError, ValueError):
                logging.debug("Agent drag failed during recording scroll; falling back to adb.swipe", exc_info=True)
                use_agent_drag = False
                adb.swipe(*RECORD_SHOWCASE_SWIPE, duration_ms=move_ms)
        else:
            adb.swipe(*RECORD_SHOWCASE_SWIPE, duration_ms=move_ms)
        scrolled += 1

        if pause_sec > 0:
            sleep_fn(pause_sec)

        cur_nodes = _dump_nodes_safe(adb, parse_nodes_fn=parse_nodes_fn)
        if cur_nodes:
            nodes = cur_nodes
            if has_reply_bottom_toolbar(nodes, profile, expected_pkg=foreground_pkg):
                break
            cur_sig = _viewport_text_signature(nodes, expected_pkg=foreground_pkg)
            if prev_sig and cur_sig and cur_sig == prev_sig:
                break
            if cur_sig:
                prev_sig = cur_sig
        else:
            break

    return scrolled, nodes


def find_scrcpy_binary(explicit: str = "") -> str:
    """Locate a host `scrcpy` binary across explicit path, PATH, and standard local install directories."""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        found = shutil.which(explicit)
        if found:
            return found
        return ""
    found = shutil.which("scrcpy")
    if found:
        return found
    for cand in (
        Path.home() / ".local/bin/scrcpy",
        Path("/opt/homebrew/bin/scrcpy"),
        Path("/usr/local/bin/scrcpy"),
    ):
        if cand.is_file():
            return str(cand)
    return ""


class ScrcpyRecorder:
    """Host-side live hardware H.264 recorder via scrcpy (zero /sdcard write, zero adb pull)."""

    error_cls: Type[Exception] = ScreenRecordError

    def __init__(
        self,
        adb: Any,
        output: Path,
        *,
        seconds: int,
        bit_rate: int = DEFAULT_RECORD_BIT_RATE,
        probe: bool = True,
        sleep: Callable[[float], None] = time.sleep,
        scrcpy_bin: str = "",
    ) -> None:
        if type(seconds) is bool or not isinstance(seconds, int) or not 1 <= seconds <= 600:
            raise _record_error("scrcpy recording limit must be 1..600 seconds", self.error_cls)
        if type(bit_rate) is bool or not isinstance(bit_rate, int) or not 100_000 <= bit_rate <= 50_000_000:
            raise _record_error("screenrecord bit_rate must be an integer between 100000 and 50000000", self.error_cls)
        resolved = find_scrcpy_binary(scrcpy_bin)
        if not resolved:
            raise _record_error("scrcpy binary not found", self.error_cls)
        self.adb = adb
        self.output = Path(output)
        self.seconds = int(seconds)
        self.bit_rate = int(bit_rate)
        self.probe = probe
        self.sleep = sleep
        self.scrcpy_bin = resolved
        token = uuid.uuid4().hex
        self.partial = self.output.with_name("." + token + ".mp4")
        self._proc: Optional[subprocess.Popen] = None
        self._master_fd: Optional[int] = None
        self._drainer: Optional[threading.Thread] = None
        self._output_tail = bytearray()
        self.started = False
        self.stopped = False

    def _drain_pty(self, fd: int) -> None:
        while True:
            try:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                if len(self._output_tail) > 16384:
                    del self._output_tail[:8192]
                self._output_tail.extend(chunk)
            except OSError:
                break

    def start(self) -> None:
        if self.started:
            return
        self.output.parent.mkdir(parents=True, exist_ok=True)
        master_fd, slave_fd = pty.openpty()
        env = os.environ.copy()
        adb_bin = getattr(self.adb, "adb_bin", None)
        if adb_bin:
            env["ADB"] = str(adb_bin)
        cmd = [
            self.scrcpy_bin,
            "-s",
            str(self.adb.serial),
            "--no-window",
            "--no-audio",
            "--no-control",
            f"--video-bit-rate={self.bit_rate}",
            f"--time-limit={self.seconds}",
            f"--record={self.partial}",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                close_fds=True,
            )
        except Exception as exc:
            os.close(master_fd)
            os.close(slave_fd)
            raise _record_error(f"Failed to launch scrcpy: {exc}", self.error_cls) from exc
        os.close(slave_fd)
        self._proc = proc
        self._master_fd = master_fd

        deadline = time.monotonic() + 8.0
        buf = bytearray()
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            r, _, _ = select.select([master_fd], [], [], 0.15)
            if r:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if b"Recording started" in buf:
                    ready = True
                    break

        if not ready:
            self._output_tail.extend(buf)
            self.cleanup(suppress_errors=True)
            snippet = buf.decode("utf-8", errors="ignore")[-240:].strip()
            raise _record_error(
                f"scrcpy did not start recording: {snippet or 'startup timeout'}",
                self.error_cls,
            )

        self._drainer = threading.Thread(target=self._drain_pty, args=(master_fd,), daemon=True)
        self._drainer.start()
        self.started = True

    def stop(self, *, verify_running: bool = True) -> None:
        if self._proc is None or self.stopped:
            return
        if verify_running and self._proc.poll() is not None:
            self.stopped = True
            raise _record_error("Screen recording ended before capture completed", self.error_cls)
        try:
            if self._proc.poll() is None:
                self._proc.send_signal(signal.SIGINT)
                self._proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3.0)
            except (subprocess.SubprocessError, OSError):
                self._proc.kill()
            self.stopped = True
            raise _record_error("scrcpy recording did not finalize cleanly", self.error_cls)
        finally:
            self.stopped = True
            self._close_pty()

    def pull_and_verify(self) -> None:
        if not self.started:
            raise _record_error("Screen recording was not started", self.error_cls)
        try:
            if not self.partial.is_file():
                raise _record_error("scrcpy produced no output MP4", self.error_cls)
            verify_mp4(self.partial, self.probe, error_cls=self.error_cls)
            self.output.parent.mkdir(parents=True, exist_ok=True)
            os.replace(self.partial, self.output)
        finally:
            self.partial.unlink(missing_ok=True)

    def _close_pty(self) -> None:
        if self._master_fd is not None:
            fd = self._master_fd
            self._master_fd = None
            try:
                os.close(fd)
            except OSError:
                pass

    def cleanup(self, *, suppress_errors: bool = False) -> None:
        try:
            if self._proc is not None and not self.stopped:
                if self._proc.poll() is None:
                    try:
                        self._proc.send_signal(signal.SIGINT)
                        self._proc.wait(timeout=4.0)
                    except (subprocess.SubprocessError, OSError):
                        try:
                            self._proc.kill()
                            self._proc.wait(timeout=2.0)
                        except (subprocess.SubprocessError, OSError):
                            pass
                self.stopped = True
        except Exception:
            if not suppress_errors:
                raise
            logging.exception("scrcpy cleanup failed")
        finally:
            self._close_pty()
            self.partial.unlink(missing_ok=True)


class ScreenRecorder:
    """Lifecycle controller for a single on-device Android `/system/bin/screenrecord` process."""

    error_cls: Type[Exception] = ScreenRecordError
    remote_prefix: str = "droid-hands"

    def __init__(
        self,
        adb: Any,
        output: Path,
        *,
        seconds: int,
        bit_rate: int = DEFAULT_RECORD_BIT_RATE,
        probe: bool = True,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if type(seconds) is bool or not isinstance(seconds, int) or not 1 <= seconds <= 180:
            raise _record_error("Android screenrecord limit is 1..180 seconds", self.error_cls)
        if type(bit_rate) is bool or not isinstance(bit_rate, int) or not 100_000 <= bit_rate <= 50_000_000:
            raise _record_error(
                "Android screenrecord bit_rate must be an integer between 100000 and 50000000",
                self.error_cls,
            )
        self.adb = adb
        self.output = Path(output)
        self.seconds = int(seconds)
        self.bit_rate = int(bit_rate)
        self.probe = probe
        self.sleep = sleep
        token = uuid.uuid4().hex
        self.remote = f"/sdcard/{self.remote_prefix}-{token}.mp4"
        self.partial = self.output.with_name("." + token + ".mp4")
        self.pid: Optional[str] = None
        self.owned: Optional[str] = None
        self.started = False
        self.stopped = False
        self.removed = False

    def start(self) -> None:
        if self.started:
            return
        started = self.adb.shell(
            f"/system/bin/screenrecord --bit-rate {self.bit_rate} --time-limit {self.seconds} {self.remote} "
            "</dev/null >/dev/null 2>&1 & echo $!"
        )
        value = started.stdout.strip()
        if not re.fullmatch(r"[1-9]\d*", value):
            raise _record_error("Could not obtain screenrecord PID", self.error_cls)
        self.pid = value
        self.owned = f"tr '\\000' '\\n' < /proc/{self.pid}/cmdline 2>/dev/null | grep -Fxq {self.remote}"
        if self.adb.shell(f"kill -0 {self.pid}", check=False).returncode:
            raise _record_error("Android screenrecord did not start", self.error_cls)
        self.started = True

    def stop(self, *, verify_running: bool = True) -> None:
        if self.pid is None or self.stopped:
            return
        if verify_running and self.adb.shell(self.owned, check=False).returncode:
            self.stopped = True
            raise _record_error("Screen recording ended before capture completed", self.error_cls)
        self.adb.shell(f"if {self.owned}; then kill -2 {self.pid}; fi", check=False)
        for _ in range(40):
            if self.adb.shell(self.owned, timeout=3, check=False).returncode:
                self.stopped = True
                return
            self.sleep(0.2)
        self.adb.shell(f"if {self.owned}; then kill -15 {self.pid}; fi", check=False)
        self.stopped = True
        raise _record_error("Android screenrecord did not finalize", self.error_cls)

    def pull_and_verify(self) -> None:
        if not self.started:
            raise _record_error("Screen recording was not started", self.error_cls)
        succeeded = False
        try:
            self.output.parent.mkdir(parents=True, exist_ok=True)
            self.adb.run("pull", self.remote, str(self.partial), timeout=90)
            verify_mp4(self.partial, self.probe, error_cls=self.error_cls)
            os.replace(self.partial, self.output)
            succeeded = True
        finally:
            self.partial.unlink(missing_ok=True)
            self._remove_remote(suppress_errors=not succeeded)

    def _remove_remote(self, *, suppress_errors: bool = True) -> None:
        if self.removed:
            return
        self.removed = True
        try:
            self.adb.shell(f"rm -f {self.remote}", check=False)
        except Exception:
            if not suppress_errors:
                raise
            logging.exception("Could not remove remote recording")

    def cleanup(self, *, suppress_errors: bool = False) -> None:
        try:
            if self.pid is not None and not self.stopped:
                self.stop(verify_running=False)
        except Exception:
            if not suppress_errors:
                raise
            logging.exception("Screenrecord cleanup failed")
        finally:
            self.partial.unlink(missing_ok=True)
            self._remove_remote(suppress_errors=suppress_errors)


class AutoRecorder:
    """Tries ScrcpyRecorder when available on real devices, transparently falling back to ScreenRecorder."""

    error_cls: Type[Exception] = ScreenRecordError
    scrcpy_cls: Type[ScrcpyRecorder] = ScrcpyRecorder
    screenrecord_cls: Type[ScreenRecorder] = ScreenRecorder

    def __init__(
        self,
        adb: Any,
        output: Path,
        *,
        seconds: int,
        bit_rate: int = DEFAULT_RECORD_BIT_RATE,
        probe: bool = True,
        sleep: Callable[[float], None] = time.sleep,
        backend: str = "auto",
        scrcpy_bin: str = "",
    ) -> None:
        if backend not in VALID_RECORD_BACKENDS:
            raise _record_error(
                f"Invalid record_backend {backend!r}; expected one of {sorted(VALID_RECORD_BACKENDS)}",
                self.error_cls,
            )
        max_sec = 180 if backend == "screenrecord" else 600
        if type(seconds) is bool or not isinstance(seconds, int) or not 1 <= seconds <= max_sec:
            raise _record_error(f"Recording limit must be 1..{max_sec} seconds for backend={backend!r}", self.error_cls)
        if type(bit_rate) is bool or not isinstance(bit_rate, int) or not 100_000 <= bit_rate <= 50_000_000:
            raise _record_error("screenrecord bit_rate must be an integer between 100000 and 50000000", self.error_cls)
        self.adb = adb
        self.output = Path(output)
        self.seconds = int(seconds)
        self.bit_rate = int(bit_rate)
        self.probe = probe
        self.sleep = sleep
        self.backend = backend
        self.scrcpy_bin = scrcpy_bin
        self._delegate: Optional[Any] = None
        self.backend_used = ""

    def _can_try_scrcpy(self) -> bool:
        if self.backend == "screenrecord":
            return False
        if not find_scrcpy_binary(self.scrcpy_bin):
            if self.backend == "scrcpy":
                raise _record_error("record_backend='scrcpy' requested but scrcpy binary was not found", self.error_cls)
            return False
        if self.backend == "scrcpy":
            return True
        # Auto mode: only launch real host scrcpy when adb is backed by a real subprocess transport.
        return bool(getattr(self.adb, "_is_real_subprocess", False))

    def start(self) -> None:
        if self._delegate is not None:
            return
        if self._can_try_scrcpy():
            scrcpy_rec = self.scrcpy_cls(
                self.adb,
                self.output,
                seconds=self.seconds,
                bit_rate=self.bit_rate,
                probe=self.probe,
                sleep=self.sleep,
                scrcpy_bin=self.scrcpy_bin,
            )
            try:
                scrcpy_rec.start()
                self._delegate = scrcpy_rec
                self.backend_used = "scrcpy"
                return
            except (self.error_cls, ScreenRecordError):
                if self.backend == "scrcpy":
                    raise
                logging.warning("scrcpy recorder failed to start; falling back to on-device screenrecord", exc_info=True)
        fb_rec = self.screenrecord_cls(
            self.adb,
            self.output,
            seconds=self.seconds,
            bit_rate=self.bit_rate,
            probe=self.probe,
            sleep=self.sleep,
        )
        fb_rec.start()
        self._delegate = fb_rec
        self.backend_used = "screenrecord"

    def stop(self, *, verify_running: bool = True) -> None:
        if self._delegate is not None:
            self._delegate.stop(verify_running=verify_running)

    def pull_and_verify(self) -> None:
        if self._delegate is None:
            raise _record_error("Screen recording was not started", self.error_cls)
        self._delegate.pull_and_verify()

    def cleanup(self, *, suppress_errors: bool = False) -> None:
        if self._delegate is not None:
            self._delegate.cleanup(suppress_errors=suppress_errors)


def create_recorder(
    adb: Any,
    output: Path,
    *,
    seconds: int,
    bit_rate: int = DEFAULT_RECORD_BIT_RATE,
    probe: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    backend: str = "auto",
    scrcpy_bin: str = "",
) -> Any:
    if backend == "screenrecord":
        return ScreenRecorder(adb, output, seconds=seconds, bit_rate=bit_rate, probe=probe, sleep=sleep)
    return AutoRecorder(
        adb,
        output,
        seconds=seconds,
        bit_rate=bit_rate,
        probe=probe,
        sleep=sleep,
        backend=backend,
        scrcpy_bin=scrcpy_bin,
    )


@contextmanager
def screenrecord(
    adb: Any,
    output: Path,
    *,
    seconds: int,
    bit_rate: int = DEFAULT_RECORD_BIT_RATE,
    probe: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    backend: str = "auto",
    scrcpy_bin: str = "",
) -> Iterator[Any]:
    """Context manager that starts recording on entry and cleanly stops + validates on exit."""
    recorder = create_recorder(
        adb,
        output,
        seconds=seconds,
        bit_rate=bit_rate,
        probe=probe,
        sleep=sleep,
        backend=backend,
        scrcpy_bin=scrcpy_bin,
    )
    succeeded = False
    try:
        recorder.start()
        yield recorder
        recorder.stop(verify_running=True)
        succeeded = True
    finally:
        if succeeded:
            recorder.pull_and_verify()
        else:
            recorder.cleanup(suppress_errors=True)


def record_screen(
    adb: AdbClient,
    out_path: Path,
    *,
    seconds: int = 15,
    bit_rate: int = DEFAULT_RECORD_BIT_RATE,
    backend: str = "auto",
    scrcpy_bin: str = "",
    verify_video: bool = True,
    scroll_to_bottom: bool = False,
    app: str = "auto",
    wake: bool = False,
    tail_seconds: float = 0.8,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Capture a standalone MP4 screen recording (fixed duration or smooth-scroll-to-bottom)."""
    if tail_seconds < 0:
        raise ValueError("tail_seconds must be >= 0.")
    fg_pkg = ""
    if wake or scroll_to_bottom:
        state = preflight_device_state(adb, wake, sleep_fn)
        if state.wakefulness in ("Asleep", "Dozing"):
            raise AdbError("SCREEN_ASLEEP", "Device screen is asleep; pass --wake or wake the device before recording.")
        if state.locked:
            raise AdbError("DEVICE_LOCKED", "Lockscreen/keyguard is active; unlock device before recording.")
        fg_pkg = state.foreground_package or ""

    out = Path(out_path)
    max_cap = 180 if (backend == "screenrecord" or (backend == "auto" and seconds <= 180)) else 600
    recorder_limit = seconds if scroll_to_bottom else min(max_cap, seconds + 5)
    recorder = create_recorder(
        adb,
        out,
        seconds=recorder_limit,
        bit_rate=bit_rate,
        probe=verify_video,
        sleep=sleep_fn,
        backend=backend,
        scrcpy_bin=scrcpy_bin,
    )
    pages_scrolled = 0
    started_at = clock_fn()
    succeeded = False
    try:
        recorder.start()
        started_at = clock_fn()
        if scroll_to_bottom:
            profile = resolve_profile(app, foreground_package=fg_pkg or None)
            budget = max(0.0, float(seconds) - max(tail_seconds, 0.5) - 2.0)
            pages_scrolled, _ = scroll_recording_to_bottom(
                adb,
                profile,
                foreground_pkg=fg_pkg or (profile.package or ""),
                sleep_fn=sleep_fn,
                clock_fn=clock_fn,
                max_seconds=budget,
            )
            if tail_seconds > 0:
                sleep_fn(tail_seconds)
            recorder.stop(verify_running=True)
        else:
            sleep_fn(float(seconds))
            recorder.stop(verify_running=(seconds < recorder_limit))
        recorder.pull_and_verify()
        succeeded = True
    finally:
        if not succeeded:
            out.unlink(missing_ok=True)
            recorder.cleanup(suppress_errors=True)

    backend_used = getattr(recorder, "backend_used", "") or (
        "scrcpy" if isinstance(recorder, ScrcpyRecorder) else "screenrecord"
    )
    return {
        "ok": True,
        "status": "recorded",
        "serial": adb.serial,
        "video_path": str(out),
        "backend": backend_used,
        "elapsed_sec": round(max(0.0, clock_fn() - started_at), 2),
        "pages_scrolled": pages_scrolled,
    }
