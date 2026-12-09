from __future__ import annotations

import base64
import ipaddress
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from .agent_client import KEYCODE_MAP, AgentError, DroidAgentClient, resolve_dex_path
from .xml_ui import UiNode, parse_ui_nodes

_REAL_SUBPROCESS_RUN = subprocess.run

DEFAULT_ADB_HOST = "127.0.0.1"
DEFAULT_ADB_PORT = 5037
_ADB_V2_MAX_STDIN_CHUNK = 32768
_ADB_V2_ID_STDIN = 0
_ADB_V2_ID_STDOUT = 1
_ADB_V2_ID_STDERR = 2
_ADB_V2_ID_EXIT = 3

KNOWN_LAUNCH_ACTIVITIES: Dict[str, str] = {
    "com.aliyun.tongyi": "com.aliyun.tongyi/com.ucpro.MainActivity",
    "com.larus.nova": "com.larus.nova/com.larus.home.impl.alias.AliasActivity1",
    "com.deepseek.chat": "com.deepseek.chat/.MainActivity",
    "com.moonshot.kimichat": "com.moonshot.kimichat/.MainActivity",
}

ADB_IME = "com.android.adbkeyboard/.AdbIME"
SOGOU_IME = "com.sohu.inputmethod.sogou.xiaomi/.SogouIME"

DEFAULT_ADB_CANDIDATES: Tuple[str, ...] = (
    str(Path.home() / ".local/bin/adb"),
    str(Path.home() / ".local/opt/platform-tools/adb"),
    "/opt/homebrew/bin/adb",
    "/usr/local/bin/adb",
)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_IEND_TRAILER = b"IEND\xaeB`\x82"
REMOTE_UI_DUMP_PATH = "/sdcard/droid_hands_ui.xml"
MIUI_THEME_NOISE = "theme_compatibility.xml"

RunnerFn = Callable[..., subprocess.CompletedProcess]


class AdbError(RuntimeError):
    """Structured ADB execution or device-resolution failure."""

    def __init__(self, code: str, message: str, details: Optional[dict] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class DeviceTransport:
    serial: str
    state: str
    product: Optional[str] = None
    model: Optional[str] = None
    device: Optional[str] = None
    transport_id: Optional[str] = None
    hw_serial: Optional[str] = None

    @property
    def is_ip_port(self) -> bool:
        return bool(re.match(r"^\d{1,3}(?:\.\d{1,3}){3}:\d+$", self.serial))

    @property
    def is_mdns_tls(self) -> bool:
        return "._adb-tls-connect._tcp" in self.serial


def find_adb_binary(adb_path: Optional[str] = None) -> str:
    """Locate a working adb executable even in minimal non-login PATHs."""
    candidates: List[str] = []
    if adb_path:
        candidates.append(adb_path)
    env_adb = os.environ.get("ADB_PATH")
    if env_adb:
        candidates.append(env_adb)
    which_adb = shutil.which("adb")
    if which_adb:
        candidates.append(which_adb)
    candidates.extend(DEFAULT_ADB_CANDIDATES)

    seen = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        p = Path(cand)
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)

    raise AdbError(
        "ADB_NOT_FOUND",
        "Could not find executable 'adb' in PATH or ~/.local/bin/adb.",
        {"checked": list(seen)},
    )


def parse_adb_devices(output: str) -> List[DeviceTransport]:
    """Parse `adb devices -l` stdout into DeviceTransport entries."""
    transports: List[DeviceTransport] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("* daemon"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        kv = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                kv[k] = v
        transports.append(
            DeviceTransport(
                serial=serial,
                state=state,
                product=kv.get("product"),
                model=kv.get("model"),
                device=kv.get("device"),
                transport_id=kv.get("transport_id"),
            )
        )
    return transports


_MDNS_HW_HINT_RE = re.compile(r"^adb-([A-Za-z0-9]+)-[A-Za-z0-9]+(?:[- (].*)?$")


def _extract_mdns_hw_hint(instance_name: str) -> Optional[str]:
    m = _MDNS_HW_HINT_RE.match((instance_name or "").strip())
    return m.group(1) if m else None


def parse_mdns_services(output: str) -> List[Tuple[str, str, Optional[str]]]:
    """Read connect (not pairing) service instances advertised by adb mdns services."""
    services: List[Tuple[str, str, Optional[str]]] = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        svc_idx = next(
            (idx for idx in range(1, len(fields) - 1) if fields[idx].rstrip(".") == "_adb-tls-connect._tcp"),
            None,
        )
        if svc_idx is None:
            continue
        instance = " ".join(fields[:svc_idx]).strip()
        tail = fields[svc_idx + 1 :]
        if len(tail) == 2:
            host, port = tail
        elif len(tail) == 1:
            host, _, port = tail[0].rpartition(":")
        else:
            continue
        try:
            ip = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            continue
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) <= 65535:
            continue
        endpoint = f"[{ip}]:{port}" if ip.version == 6 else f"{ip}:{port}"
        services.append((instance, endpoint, _extract_mdns_hw_hint(instance)))
    return services


def parse_dnssd_browse(output: str) -> List[str]:
    """Parse `dns-sd -B _adb-tls-connect._tcp local.` stdout into unique active instance names."""
    active: List[str] = []
    for raw_line in output.splitlines():
        m = re.search(r"\b(Add|Rmv)\b.*?\b_adb-tls-connect\._tcp\.?\s+(.+?)\s*$", raw_line)
        if not m:
            continue
        action, instance = m.group(1), m.group(2).strip()
        if not instance:
            continue
        if action == "Add":
            if instance not in active:
                active.append(instance)
        elif instance in active:
            active.remove(instance)
    return active


def parse_dnssd_lookup(output: str) -> List[Tuple[str, int]]:
    """Parse `dns-sd -L <instance> _adb-tls-connect._tcp local.` stdout into `(host, port)` pairs."""
    targets: List[Tuple[str, int]] = []
    for raw_line in output.splitlines():
        m = re.search(r"can be reached at\s+([^\s:]+):(\d{1,5})\b", raw_line)
        if not m:
            continue
        host = m.group(1).strip()
        port = int(m.group(2))
        if host and 0 < port <= 65535 and (host, port) not in targets:
            targets.append((host, port))
    return targets


def parse_dnssd_addresses(output: str) -> List[str]:
    """Parse `dns-sd -G v4 <host>` stdout into unique usable IPv4 addresses."""
    addrs: List[str] = []
    for raw_line in output.splitlines():
        parts = raw_line.split()
        if len(parts) < 6 or parts[1] != "Add":
            continue
        try:
            ip = ipaddress.ip_address(parts[5])
        except ValueError:
            continue
        if ip.is_unspecified or ip.is_loopback:
            continue
        ip_s = str(ip)
        if ip_s not in addrs:
            addrs.append(ip_s)
    return addrs


def _run_dnssd_capture(
    args: Sequence[str],
    stop_pred: Callable[[str], bool],
    max_wait: float = 1.2,
    settle_after_match: float = 0.06,
) -> str:
    """Run macOS `dns-sd` briefly and terminate as soon as target Bonjour records arrive."""
    try:
        proc = subprocess.Popen(
            list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        return ""

    chunks: List[bytes] = []
    deadline = time.monotonic() + max_wait
    match_deadline: Optional[float] = None
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            now = time.monotonic()
            limit = deadline if match_deadline is None else min(deadline, match_deadline)
            rem = limit - now
            if rem <= 0:
                break
            ready, _, _ = select.select([fd], [], [], min(rem, 0.15))
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            data = os.read(fd, 4096)
            if not data:
                break
            chunks.append(data)
            text_so_far = b"".join(chunks).decode("utf-8", errors="replace")
            if match_deadline is None and stop_pred(text_so_far):
                if settle_after_match <= 0:
                    break
                match_deadline = time.monotonic() + settle_after_match
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            rem_out, _ = proc.communicate(timeout=0.3)
            if rem_out:
                chunks.append(rem_out)
        except Exception:
            pass
    return b"".join(chunks).decode("utf-8", errors="replace")


def discover_dnssd_services(
    dnssd_bin: Optional[str] = None,
    timeout: float = 1.2,
) -> List[Tuple[str, str, Optional[str]]]:
    """
    Native macOS Bonjour (`dns-sd`) fallback when `adb mdns services` passive cache is empty.
    Discovers `_adb-tls-connect._tcp` instances, resolves target host:port, and maps host to IPv4.
    """
    bin_path = dnssd_bin or shutil.which("dns-sd")
    if not bin_path:
        return []

    browse_out = _run_dnssd_capture(
        [bin_path, "-B", "_adb-tls-connect._tcp", "local."],
        stop_pred=lambda s: bool(parse_dnssd_browse(s)),
        max_wait=timeout,
        settle_after_match=0.08,
    )
    instances = parse_dnssd_browse(browse_out)
    if not instances:
        return []

    services: List[Tuple[str, str, Optional[str]]] = []
    host_ip_cache: dict[str, List[str]] = {}
    for inst in instances:
        lookup_out = _run_dnssd_capture(
            [bin_path, "-L", inst, "_adb-tls-connect._tcp", "local."],
            stop_pred=lambda s: bool(parse_dnssd_lookup(s)),
            max_wait=min(timeout, 1.0),
            settle_after_match=0.02,
        )
        for host, port in parse_dnssd_lookup(lookup_out):
            ips: List[str] = []
            try:
                lit_ip = ipaddress.ip_address(host.rstrip(".").strip("[]"))
                ips = [f"[{lit_ip}]" if lit_ip.version == 6 else str(lit_ip)]
            except ValueError:
                if host not in host_ip_cache:
                    addr_out = _run_dnssd_capture(
                        [bin_path, "-G", "v4", host],
                        stop_pred=lambda s: bool(parse_dnssd_addresses(s)),
                        max_wait=min(timeout, 1.0),
                        settle_after_match=0.02,
                    )
                    resolved_ips = parse_dnssd_addresses(addr_out)
                    if not resolved_ips:
                        try:
                            fallback_ip = socket.gethostbyname(host.rstrip("."))
                            if fallback_ip and not fallback_ip.startswith("127."):
                                resolved_ips = [fallback_ip]
                        except OSError:
                            resolved_ips = []
                    host_ip_cache[host] = resolved_ips
                ips = host_ip_cache[host]

            hint = _extract_mdns_hw_hint(inst)
            for ip_s in ips:
                entry = (inst, f"{ip_s}:{port}", hint)
                if entry not in services:
                    services.append(entry)
    return services


def _reconnect_mdns(
    adb_bin: str,
    runner: RunnerFn,
    dnssd_discover: Optional[Callable[[], List[Tuple[str, str, Optional[str]]]]] = None,
) -> Optional[List[DeviceTransport]]:
    options = {"capture_output": True, "text": True, "check": False}
    try:
        discovery = runner([adb_bin, "mdns", "services"], timeout=5.0, **options)
        services = parse_mdns_services(discovery.stdout or "") if discovery.returncode == 0 else []
        if not services:
            if dnssd_discover is not None:
                services = dnssd_discover()
            elif runner is subprocess.run:
                services = discover_dnssd_services()
        if not services:
            return None
        hosts = {endpoint.rsplit(":", 1)[0] for _, endpoint, _ in services}
        identified_hosts = {endpoint.rsplit(":", 1)[0] for _, endpoint, hint in services if hint}
        hints = {hint for _, _, hint in services if hint}
        if len(hints) > 1 or (len(hosts) > 1 and hosts != identified_hosts):
            raise AdbError(
                "AMBIGUOUS_DEVICE", "Multiple wireless devices advertised. Specify a transport explicitly.",
                {"endpoints": [endpoint for _, endpoint, _ in services]},
            )
        unique_endpoints = list(dict.fromkeys(endpoint for _, endpoint, _ in services))
        last_parsed: Optional[List[DeviceTransport]] = None
        for endpoint in unique_endpoints:
            runner([adb_bin, "connect", endpoint], timeout=8.0, **options)
            listing = runner([adb_bin, "devices", "-l"], timeout=10.0, **options)
            if listing.returncode == 0:
                parsed = parse_adb_devices(listing.stdout or "")
                last_parsed = parsed
                if any(t.state == "device" for t in parsed):
                    return parsed
        return last_parsed
    except (subprocess.TimeoutExpired, OSError):
        pass
    return None


def _probe_hw_serial(
    adb_bin: str,
    transport_serial: str,
    runner: RunnerFn,
    timeout: float = 4.0,
) -> Optional[str]:
    """Query physical hardware serial via `getprop ro.serialno` (works across Wireless ADB transports)."""
    for prop in ("ro.serialno", "ro.boot.serialno"):
        try:
            proc = runner(
                [adb_bin, "-s", transport_serial, "shell", "getprop", prop],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if proc.returncode == 0:
            val = (proc.stdout or "").strip()
            if val and val.lower() != "unknown":
                return val
    return None


def resolve_serial(
    serial: Optional[str] = None,
    adb_bin: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    dnssd_discover: Optional[Callable[[], List[Tuple[str, str, Optional[str]]]]] = None,
) -> Tuple[str, List[DeviceTransport]]:
    """
    Resolve an explicit `-s <SERIAL>` transport safely.

    Handles the Wireless ADB dual-transport pitfall where `IP:port` and
    `adb-<hw>-xxx._adb-tls-connect._tcp` point to the same physical device,
    while refusing to guess if two genuinely different physical phones are attached.
    """
    run_fn: RunnerFn = subprocess.run if runner is None else runner
    resolved_adb = adb_bin or find_adb_binary()
    try:
        proc = run_fn(
            [resolved_adb, "devices", "-l"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdbError("COMMAND_TIMEOUT", "Timed out running `adb devices -l`.") from exc
    except subprocess.CalledProcessError as exc:
        raise AdbError(
            "COMMAND_FAILED",
            f"`adb devices -l` failed with exit code {exc.returncode}.",
            {"stderr": (exc.stderr or "").strip()},
        ) from exc

    transports = parse_adb_devices(proc.stdout or "")

    if serial:
        exact = [t for t in transports if t.serial == serial]
        if not exact:
            raise AdbError(
                "NO_DEVICE",
                f"Requested serial {serial!r} not found in `adb devices -l`.",
                {"available": [t.serial for t in transports]},
            )
        if exact[0].state != "device":
            raise AdbError(
                "DEVICE_OFFLINE",
                f"Requested serial {serial!r} is in state {exact[0].state!r} (expected 'device').",
                {"serial": serial, "state": exact[0].state},
            )
        return serial, transports

    online = [t for t in transports if t.state == "device"]
    if serial is None and not online:
        refreshed = _reconnect_mdns(resolved_adb, run_fn, dnssd_discover=dnssd_discover)
        if refreshed is not None:
            transports = refreshed
            online = [t for t in transports if t.state == "device"]
    if not online:
        raise AdbError(
            "NO_DEVICE",
            "No online Android device found (`adb devices -l` has no 'device' entry).",
            {"transports": [{"serial": t.serial, "state": t.state} for t in transports]},
        )

    if len(online) == 1:
        return online[0].serial, transports

    # Multiple online transports: probe physical `ro.serialno` to deduplicate Wireless ADB aliases.
    mdns_hw_re = re.compile(r"^adb-([A-Za-z0-9]+)-[A-Za-z0-9]+\._adb-tls-connect\._tcp")
    enriched: List[DeviceTransport] = []
    responsive: List[DeviceTransport] = []
    unresponsive: List[DeviceTransport] = []
    for t in online:
        hw = _probe_hw_serial(resolved_adb, t.serial, runner=run_fn)
        if hw is None:
            m_hint = mdns_hw_re.match(t.serial)
            hinted = DeviceTransport(
                serial=t.serial,
                state=t.state,
                product=t.product,
                model=t.model,
                device=t.device,
                transport_id=t.transport_id,
                hw_serial=m_hint.group(1) if m_hint else None,
            )
            enriched.append(hinted)
            unresponsive.append(hinted)
            continue
        item = DeviceTransport(
            serial=t.serial,
            state=t.state,
            product=t.product,
            model=t.model,
            device=t.device,
            transport_id=t.transport_id,
            hw_serial=hw,
        )
        enriched.append(item)
        responsive.append(item)

    if not responsive:
        raise AdbError(
            "DEVICE_OFFLINE",
            "Multiple ADB transports were listed, but none responded to `getprop ro.serialno`.",
            {"candidates": [t.serial for t in online]},
        )

    distinct_hw = sorted({t.hw_serial for t in enriched if t.hw_serial})
    if len(distinct_hw) > 1:
        raise AdbError(
            "AMBIGUOUS_DEVICE",
            f"Multiple distinct physical devices detected ({distinct_hw}); pass --serial explicitly.",
            {
                "physical_serials": distinct_hw,
                "transports": [
                    {"serial": t.serial, "hw_serial": t.hw_serial, "model": t.model}
                    for t in enriched
                ],
            },
        )

    # Guard against a second distinct phone whose `getprop` timed out (no hw_serial, different model/device)
    resp_models = {(t.product, t.model, t.device) for t in responsive if (t.product or t.model or t.device)}
    for u in unresponsive:
        u_sig = (u.product, u.model, u.device)
        if u.hw_serial is None and any(u_sig) and resp_models and u_sig not in resp_models:
            raise AdbError(
                "AMBIGUOUS_DEVICE",
                "Multiple distinct physical devices detected (one transport unresponsive with different model); pass --serial explicitly.",
                {
                    "transports": [
                        {"serial": t.serial, "hw_serial": t.hw_serial, "model": t.model}
                        for t in enriched
                    ],
                },
            )

    # Same physical phone exposed over multiple transports (e.g. IP:port + mDNS TLS):
    # Prefer direct IP:port transport first, then non-mDNS, then mDNS TLS.
    responsive.sort(key=lambda t: (0 if t.is_ip_port else (2 if t.is_mdns_tls else 1), t.serial))
    full_list = [
        next((e for e in enriched if e.serial == t.serial), t)
        for t in transports
    ]
    return responsive[0].serial, full_list


def strip_miui_stderr_noise(stderr: str) -> str:
    """Filter benign MIUI `theme_compatibility.xml` FileNotFoundException lines from stderr."""
    if not stderr:
        return ""
    kept = []
    skip_stack = False
    for line in stderr.splitlines():
        if MIUI_THEME_NOISE in line:
            skip_stack = True
            continue
        stripped = line.lstrip()
        if skip_stack and stripped.startswith(("at ", "Caused by:", "... ")):
            continue
        skip_stack = False
        kept.append(line)
    return "\n".join(kept).strip()


def _normalize_ime_component(ime_id: Optional[str]) -> str:
    """Normalize shorthand `pkg/.Service` and canonical `pkg/pkg.Service` Android component IDs."""
    s = (ime_id or "").strip()
    if "/" not in s:
        return s
    pkg, cls = s.split("/", 1)
    if cls.startswith("."):
        return f"{pkg}/{pkg}{cls}"
    return f"{pkg}/{cls}"


def _ime_set_output_failed(output: str) -> bool:
    low = (output or "").lower()
    return any(tok in low for tok in ("error:", "unknown id", "cannot be selected", "not enabled"))


@dataclass(frozen=True)
class ImeVisibilityState:
    current_ime: Optional[str]
    ime_shown: bool
    is_adb_ime: bool
    full_soft_keyboard_shown: bool


def parse_ime_visibility(dumpsys_output: str, adb_ime: str = ADB_IME) -> ImeVisibilityState:
    """
    Parse `dumpsys input_method` output (Android 13 MIUI + AOSP) to determine whether
    a full-size non-AdbIME virtual keyboard (e.g. SogouIME) is currently visible on screen.

    Never relies on EditText focus alone, ensuring `KEYCODE_BACK` is never sent when the
    soft keyboard window is actually hidden.
    """
    out = dumpsys_output or ""
    if not out.strip():
        return ImeVisibilityState(
            current_ime=None,
            ime_shown=False,
            is_adb_ime=False,
            full_soft_keyboard_shown=False,
        )

    m_id = re.search(r"\bmCurMethodId=([^\s]+)", out) or re.search(r"\bmCurId=([^\s]+)", out)
    cur_ime = m_id.group(1).strip() if m_id else None

    svc_idx = out.find("Input method service state")
    svc_block = out[svc_idx:] if svc_idx != -1 else out

    m_win_vis = re.search(r"\bmWindowVisible=(true|false)\b", svc_block)
    m_view_shown = re.search(r"\bmIsInputViewShown=(true|false)\b", svc_block)
    m_decor_vis = re.search(r"\bmDecorViewVisible=(true|false)\b", svc_block)

    m_mgr_shown = re.search(r"\bmInputShown=(true|false)\b", out) or re.search(
        r"\bisInputShown=(true|false)\b", out
    )
    m_vis_mask = re.search(r"\bmImeWindowVis=(0x[0-9a-fA-F]+|\d+)\b", out)
    vis_mask_shown: Optional[bool] = None
    if m_vis_mask is not None:
        try:
            vis_mask_shown = (int(m_vis_mask.group(1), 0) & 0x2) != 0
        except ValueError:
            vis_mask_shown = False

    has_service_flags = bool(m_win_vis or m_view_shown)
    if has_service_flags:
        win_vis = (m_win_vis.group(1) == "true") if m_win_vis else None
        view_shown = (m_view_shown.group(1) == "true") if m_view_shown else None
        decor_vis = (m_decor_vis.group(1) == "true") if m_decor_vis else None

        if win_vis is False or (view_shown is False and decor_vis is not True):
            svc_visible = False
        else:
            svc_visible = bool(win_vis or view_shown)

        if m_mgr_shown is not None:
            ime_shown = (m_mgr_shown.group(1) == "true") and svc_visible
        else:
            ime_shown = svc_visible
        if vis_mask_shown is False:
            ime_shown = False
    elif vis_mask_shown is not None and m_mgr_shown is not None:
        ime_shown = (m_mgr_shown.group(1) == "true") and vis_mask_shown
    elif vis_mask_shown is not None:
        ime_shown = vis_mask_shown
    elif m_mgr_shown is not None:
        ime_shown = m_mgr_shown.group(1) == "true"
    else:
        ime_shown = False

    norm_cur = _normalize_ime_component(cur_ime)
    norm_adb = _normalize_ime_component(adb_ime)
    adb_pkg = adb_ime.split("/", 1)[0].strip() if "/" in adb_ime else ""
    is_adb = bool(
        norm_cur
        and (norm_cur == norm_adb or (adb_pkg and norm_cur.startswith(f"{adb_pkg}/")))
    )
    full_shown = bool(ime_shown and not is_adb)
    return ImeVisibilityState(
        current_ime=cur_ime,
        ime_shown=ime_shown,
        is_adb_ime=is_adb,
        full_soft_keyboard_shown=full_shown,
    )


def parse_wakefulness(power_out: str) -> str:
    m = re.search(r"mWakefulness=([A-Za-z]+)", power_out)
    if m:
        return m.group(1)
    if "Display Power: state=ON" in power_out:
        return "Awake"
    if "Display Power: state=OFF" in power_out:
        return "Asleep"
    return "Unknown"


def parse_keyguard_locked(policy_output: str) -> bool:
    """MIUI may report showingAndNotOccluded=true even after unlock."""
    out = policy_output
    if (re.search(r"\bshowingAndNotOccluded=false\b|\bmKeyguardOccluded=true\b", out)
            or re.search(r"KeyguardServiceDelegate[\s\S]{0,200}\boccluded=true\b", out)):
        return False
    delegate = re.search(r"KeyguardServiceDelegate[\s\S]{0,160}\bshowing=(true|false)\b", out)
    monitor = re.search(r"\bmIsShowing=(true|false)\b", out)
    if delegate or monitor:
        return any(m and m.group(1) == "true" for m in (delegate, monitor))
    return bool(re.search(
        r"\b(?:mKeyguardShowing|isKeyguardShowing|isStatusBarKeyguard|mShowingLockscreen)=true\b"
        r"|showing=true[\s\S]{0,80}mKeyguard", out,
    ))


def parse_window_focus(win_out: str) -> Tuple[bool, Optional[str], Optional[str]]:
    lines = win_out.splitlines()
    shade = any("mCurrentFocus=" in line and any(
        label in line for label in ("NotificationShade", "ControlCenter", "StatusBar")
    ) for line in lines)
    for marker in ("mCurrentFocus=", "mFocusedApp="):
        for line in lines:
            if marker in line:
                match = re.search(r"([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)/([A-Za-z0-9_.$]+)", line)
                if match:
                    return shade, match.group(1), match.group(2)
    return shade, None, None


def validate_package_name(package: str) -> None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", package):
        raise ValueError(f"Invalid Android package name {package!r}.")


@dataclass(frozen=True)
class DeviceStateSnapshot:
    wakefulness: str
    locked: bool
    notification_shade_open: bool
    foreground_package: Optional[str]
    foreground_activity: Optional[str]
    current_ime: Optional[str] = None


def _query_individual_state(adb: Any, include_ime: bool) -> DeviceStateSnapshot:
    wake = getattr(adb, "get_wakefulness", lambda: "Unknown")()
    locked = getattr(adb, "is_keyguard_locked", lambda: False)()
    shade = getattr(adb, "is_notification_shade_open", lambda: False)()
    package, activity = getattr(adb, "get_foreground_package", lambda: (None, None))()
    ime = getattr(adb, "get_current_ime", lambda: None)() if include_ime else None
    return DeviceStateSnapshot(wake, locked, shade, package, activity, ime)


def query_device_state(adb: Any, include_ime: bool = False) -> DeviceStateSnapshot:
    snapshot = getattr(adb, "get_device_state", None)
    if callable(snapshot):
        return snapshot(include_ime=include_ime)
    return _query_individual_state(adb, include_ime)


def preflight_device_state(
    adb: Any, wake: bool, sleep_fn: Callable[[float], None] = time.sleep, *, include_ime: bool = False,
) -> DeviceStateSnapshot:
    state = query_device_state(adb, include_ime)
    if wake and state.wakefulness in ("Asleep", "Dozing") and hasattr(adb, "wake_and_dismiss_lockscreen"):
        adb.wake_and_dismiss_lockscreen(sleep_fn=sleep_fn)
        state = query_device_state(adb, include_ime)
    return state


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
    - One-shot `shell,v2,raw:<cmd>` and legacy `shell:<cmd>` fallback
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

        sock = self._connect_service(f"shell:{cmd}", max(0.5, deadline - time.monotonic()))
        chunks: List[bytes] = []
        try:
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise socket.timeout("ADB shell timed out")
                sock.settimeout(rem)
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
        except socket.timeout:
            raise
        except OSError as exc:
            raise _AdbTransportInterrupted(f"ADB legacy shell disconnected mid-command: {exc}") from exc
        finally:
            try:
                sock.close()
            except OSError:
                pass
        text = b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
        return text, "", 0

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


def _am_start_failed(returncode: int, output: str) -> bool:
    if returncode != 0:
        return True
    low = (output or "").lower()
    return any(
        tok in low
        for tok in (
            "error:",
            "exception",
            "does not exist",
            "permission denial",
            "unable to resolve",
            "securityexception",
        )
    )


def _parse_resolved_activity(output: str, package: str) -> Optional[str]:
    for raw_line in reversed((output or "").splitlines()):
        line = raw_line.strip()
        if line.startswith(f"{package}/"):
            comp = line.split()[0]
            if re.fullmatch(r"[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+", comp):
                return comp
    return None


@dataclass
class AdbClient:
    """
    Explicit-serial ADB client enforcing `-s <SERIAL>` on every command
    and providing `try ... finally` + signal-safe SogouIME restoration.
    """

    serial: str
    adb_bin: str = field(default_factory=find_adb_binary)
    default_ime: str = SOGOU_IME
    adb_ime: str = ADB_IME
    runner: Optional[RunnerFn] = None
    adb_host: Optional[str] = None
    adb_port: Optional[int] = None
    use_socket: Optional[bool] = None
    use_agent: Optional[bool] = None
    agent: Optional[DroidAgentClient] = None

    def __post_init__(self) -> None:
        if not self.serial or not self.serial.strip():
            raise ValueError("AdbClient requires an explicit non-empty device serial (`-s <SERIAL>`).")
        custom_runner = self.runner is not None
        if self.runner is None:
            self.runner = subprocess.run
        self._is_real_subprocess: bool = (not custom_runner) and (self.runner is _REAL_SUBPROCESS_RUN)
        self._ime_session_depth: int = 0
        self._launch_activity_cache: Dict[str, str] = {}
        self._agent_failed: bool = False
        self._owns_agent: bool = False
        socket_enabled = self._is_real_subprocess if self.use_socket is None else bool(self.use_socket)
        if socket_enabled:
            host, port = _resolve_adb_server_addr(self.adb_host, self.adb_port)
            self._socket_transport: Optional[_AdbSocketTransport] = _AdbSocketTransport(self.serial, host, port)
        else:
            self._socket_transport = None
        if self.use_agent is None:
            env_flag = os.environ.get("DROID_HANDS_AGENT", "1").strip().lower()
            self._agent_enabled: bool = (
                self._is_real_subprocess
                and env_flag not in ("0", "false", "no", "off")
                and resolve_dex_path() is not None
            )
        else:
            self._agent_enabled = bool(self.use_agent)

    @property
    def active_agent(self) -> Optional[DroidAgentClient]:
        """Return currently connected agent if active (without auto-starting)."""
        if self.agent is not None and getattr(self.agent, "is_connected", False):
            return self.agent
        return None

    def ensure_agent(self) -> Optional[DroidAgentClient]:
        """Lazily start on-device droid-ui-agent.dex if enabled; transparently return None on failure."""
        if self.agent is not None and getattr(self.agent, "is_connected", False):
            return self.agent
        if not self._agent_enabled or self._agent_failed:
            return None
        if self.agent is None:
            self.agent = DroidAgentClient(self.adb_bin, self.serial)
            self._owns_agent = True
        try:
            self.agent.start()
            return self.agent
        except Exception:
            self._agent_failed = True
            try:
                self.agent.close()
            except Exception:
                pass
            if self._owns_agent:
                self.agent = None
            return None

    def close(self) -> None:
        agent = getattr(self, "agent", None)
        if agent is not None and getattr(self, "_owns_agent", False):
            self.agent = None
            try:
                agent.close()
            except Exception:
                pass
        transport = getattr(self, "_socket_transport", None)
        if transport is not None:
            transport.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @property
    def in_adb_ime_session(self) -> bool:
        return getattr(self, "_ime_session_depth", 0) > 0

    @classmethod
    def connect(
        cls,
        serial: Optional[str] = None,
        adb_bin: Optional[str] = None,
        default_ime: str = SOGOU_IME,
        runner: Optional[RunnerFn] = None,
        use_agent: Optional[bool] = None,
    ) -> "AdbClient":
        run_fn: RunnerFn = subprocess.run if runner is None else runner
        resolved_bin = adb_bin or find_adb_binary()
        resolved_serial, _ = resolve_serial(serial=serial, adb_bin=resolved_bin, runner=run_fn)
        return cls(
            serial=resolved_serial,
            adb_bin=resolved_bin,
            default_ime=default_ime,
            runner=runner,
            use_agent=use_agent,
        )

    def build_cmd(self, *args: str) -> List[str]:
        return [self.adb_bin, "-s", self.serial, *args]

    def _run_via_socket(
        self,
        cmd: List[str],
        args: Tuple[str, ...],
        *,
        timeout: float,
        binary: bool,
    ) -> Optional[subprocess.CompletedProcess]:
        transport = self._socket_transport
        if transport is None or len(args) < 2:
            return None
        op = args[0]
        if op == "shell" and not binary:
            shell_cmd = args[1] if len(args) == 2 else " ".join(args[1:])
            try:
                out, err, rc = transport.run_shell(shell_cmd, timeout=timeout)
                return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)
            except socket.timeout as exc:
                raise subprocess.TimeoutExpired(cmd, timeout) from exc
            except _AdbTransportInterrupted as exc:
                # Command was already dispatched to device; never replay blindly via subprocess.
                return subprocess.CompletedProcess(cmd, 255, stdout="", stderr=str(exc))
            except (_AdbSocketUnavailable, _AdbServiceRejected, OSError):
                return None
        if op == "exec-out" and binary:
            exec_cmd = args[1] if len(args) == 2 else " ".join(args[1:])
            try:
                data = transport.run_exec_out(exec_cmd, timeout=timeout)
                return subprocess.CompletedProcess(cmd, 0, stdout=data, stderr=b"")
            except socket.timeout as exc:
                raise subprocess.TimeoutExpired(cmd, timeout) from exc
            except (_AdbSocketUnavailable, _AdbServiceRejected, OSError):
                return None
        return None

    def run(
        self,
        *args: str,
        timeout: float = 30.0,
        check: bool = True,
        binary: bool = False,
    ) -> subprocess.CompletedProcess:
        cmd = self.build_cmd(*args)
        try:
            proc = self._run_via_socket(cmd, args, timeout=timeout, binary=binary)
            if proc is None:
                proc = self.runner(
                    cmd,
                    capture_output=True,
                    text=not binary,
                    check=False,
                    timeout=timeout,
                )
        except subprocess.TimeoutExpired as exc:
            raise AdbError(
                "COMMAND_TIMEOUT",
                f"ADB command timed out after {timeout}s: {' '.join(args[:4])}",
                {"serial": self.serial, "args": list(args)},
            ) from exc

        if check and proc.returncode != 0:
            stderr_str = (
                proc.stderr.decode("utf-8", errors="replace")
                if binary and isinstance(proc.stderr, (bytes, bytearray))
                else (proc.stderr or "")
            )
            raise AdbError(
                "COMMAND_FAILED",
                f"ADB command failed (exit {proc.returncode}): {' '.join(args[:5])}",
                {
                    "serial": self.serial,
                    "args": list(args),
                    "returncode": proc.returncode,
                    "stderr": strip_miui_stderr_noise(stderr_str),
                },
            )
        return proc

    def shell(self, command: str, timeout: float = 30.0, check: bool = True) -> subprocess.CompletedProcess:
        return self.run("shell", command, timeout=timeout, check=check, binary=False)

    def get_wakefulness(self) -> str:
        """Return 'Awake', 'Asleep', 'Dozing', or 'Unknown'."""
        proc = self.shell("dumpsys power", timeout=10.0, check=False)
        out = proc.stdout or ""
        return parse_wakefulness(out)

    def is_keyguard_locked(self) -> bool:
        """Detect whether lockscreen/keyguard is currently blocking interaction (Android 13 MIUI + AOSP)."""
        proc = self.shell("dumpsys window policy", timeout=10.0, check=False)
        out = proc.stdout or ""
        if not out.strip():
            proc = self.shell("dumpsys window", timeout=10.0, check=False)
            out = proc.stdout or ""

        return parse_keyguard_locked(out)

    def wake_and_dismiss_lockscreen(self, settle_sec: float = 0.5, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        self.shell("input keyevent KEYCODE_WAKEUP", timeout=8.0, check=False)
        sleep_fn(settle_sec)
        self.swipe(540, 1900, 540, 700, duration_ms=250)
        sleep_fn(settle_sec)

    def _dump_window_focus_lines(self) -> str:
        proc = self.shell("dumpsys window displays", timeout=10.0, check=False)
        out = proc.stdout or ""
        if "mCurrentFocus=" in out or "mFocusedApp=" in out:
            return out
        proc = self.shell("dumpsys window", timeout=10.0, check=False)
        return proc.stdout or ""

    def is_notification_shade_open(self) -> bool:
        """
        Return True when MIUI NotificationShade / ControlCenter / StatusBar has active window focus
        on an awake, unlocked screen (hiding the underlying app and potentially exposing private notifications).
        """
        return parse_window_focus(self._dump_window_focus_lines())[0]

    def get_foreground_package(self) -> Tuple[Optional[str], Optional[str]]:
        """Return (package, activity) of the current focused window."""
        _, package, activity = parse_window_focus(self._dump_window_focus_lines())
        return package, activity

    def get_device_state(self, include_ime: bool = False) -> DeviceStateSnapshot:
        """Collect preflight state via on-device agent (~40ms) or single marked shell response."""
        agent = self.ensure_agent()
        if agent is not None:
            try:
                st = agent.device_state()
                fg = str(st.get("foreground_package") or "") or None
                locked = bool(st.get("locked", False))
                wakefulness = str(st.get("wakefulness") or "Awake")
                shade = bool(st.get("notification_shade_open", False))
                if fg is not None or locked or wakefulness != "Awake" or shade:
                    cur_ime = self.get_current_ime() if include_ime else None
                    return DeviceStateSnapshot(
                        wakefulness=wakefulness,
                        locked=locked,
                        notification_shade_open=shade,
                        foreground_package=fg,
                        foreground_activity=None,
                        current_ime=cur_ime,
                    )
            except AgentError:
                pass
        command = (
            "echo __PA_PWR__; dumpsys power | grep -E 'mWakefulness=|Display Power:'; "
            "echo __PA_POL__; dumpsys window policy; "
            "echo __PA_WIN__; dumpsys window displays | grep -E 'mCurrentFocus=|mFocusedApp='; "
        )
        if include_ime:
            command += "echo __PA_IME__; settings get secure default_input_method; "
        proc = self.shell(command + "echo __PA_END__", timeout=10.0, check=False)
        parts = re.split(r"(?m)^[ \t]*__PA_(PWR|POL|WIN|IME|END)__[ \t]*\r?$", proc.stdout or "")
        markers = parts[1::2]
        complete = markers == ["PWR", "POL", "WIN", "IME", "END"] or (
            not include_ime and markers == ["PWR", "POL", "WIN", "END"]
        )
        if proc.returncode == 0 and complete:
            sections = dict(zip(parts[1::2], parts[2::2]))
            window = sections["WIN"]
            if sections["POL"].strip() and ("mCurrentFocus=" in window or "mFocusedApp=" in window):
                shade, package, activity = parse_window_focus(window)
                return DeviceStateSnapshot(
                    parse_wakefulness(sections["PWR"]), parse_keyguard_locked(sections["POL"]),
                    shade, package, activity, sections["IME"].strip() if include_ime else None,
                )
        return _query_individual_state(self, include_ime)

    def _resolve_launcher_activity(self, package: str) -> Optional[str]:
        proc = self.shell(
            f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {package}",
            timeout=8.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return _parse_resolved_activity(proc.stdout or "", package)

    def _try_am_start(self, component: str) -> bool:
        proc = self.run("shell", "am", "start", "-n", component, timeout=15.0, check=False)
        output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        return not _am_start_failed(proc.returncode, output)

    def launch_app(
        self,
        package: str,
        *,
        activity: Optional[str] = None,
        resolve_activity: Optional[bool] = None,
    ) -> None:
        validate_package_name(package)
        should_resolve = (
            self._is_real_subprocess or self._socket_transport is not None
            if resolve_activity is None
            else bool(resolve_activity)
        )
        component: Optional[str] = None
        if activity:
            component = activity if "/" in activity else f"{package}/{activity}"
        elif package in self._launch_activity_cache:
            component = self._launch_activity_cache[package]
        elif package in KNOWN_LAUNCH_ACTIVITIES:
            component = KNOWN_LAUNCH_ACTIVITIES[package]
        elif should_resolve:
            component = self._resolve_launcher_activity(package)

        if component:
            if self._try_am_start(component):
                self._launch_activity_cache[package] = component
                return
            self._launch_activity_cache.pop(package, None)
            if should_resolve:
                refreshed = self._resolve_launcher_activity(package)
                if refreshed and refreshed != component and self._try_am_start(refreshed):
                    self._launch_activity_cache[package] = refreshed
                    return

        proc = self.run(
            "shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1",
            timeout=15.0, check=False,
        )
        output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        if proc.returncode or "no activities found to run" in output.lower() or "monkey aborted" in output.lower():
            raise AdbError(
                "APP_LAUNCH_FAILED", f"Failed to launch package {package!r}.",
                {"package": package, "output": output},
            )

    def get_current_ime(self) -> str:
        proc = self.shell("settings get secure default_input_method", timeout=8.0, check=False)
        return (proc.stdout or "").strip()

    def get_ime_visibility(self) -> ImeVisibilityState:
        """Query `dumpsys input_method` (or on-device agent fast path) for active IME & keyboard state."""
        agent = self.active_agent
        if agent is not None:
            try:
                st = agent.device_state()
                if st.get("ime_visible") is False:
                    return ImeVisibilityState(
                        current_ime=self.adb_ime if self.in_adb_ime_session else self.default_ime,
                        ime_shown=False,
                        is_adb_ime=self.in_adb_ime_session,
                        full_soft_keyboard_shown=False,
                    )
            except AgentError:
                pass
        proc = self.shell("dumpsys input_method", timeout=10.0, check=False)
        return parse_ime_visibility(proc.stdout or "", adb_ime=self.adb_ime)

    def is_soft_keyboard_shown(self) -> bool:
        """Return True only when a non-AdbIME full soft keyboard (e.g. SogouIME) is visibly shown."""
        return self.get_ime_visibility().full_soft_keyboard_shown

    def dismiss_soft_keyboard_if_shown(
        self,
        settle_sec: float = 0.45,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> ImeVisibilityState:
        """
        Safely collapse a confirmed-visible non-AdbIME soft keyboard with a SINGLE `KEYCODE_BACK`.
        Never presses `BACK` if `dumpsys input_method` reports the soft keyboard is already hidden.
        """
        state = self.get_ime_visibility()
        if not state.full_soft_keyboard_shown:
            return state
        self.keyevent("KEYCODE_BACK")
        sleep_fn(settle_sec)
        return self.get_ime_visibility()

    def ensure_soft_keyboard_hidden(
        self,
        settle_sec: float = 0.45,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> bool:
        """
        Ensure no full-size non-AdbIME virtual keyboard is covering the screen before clean capture.

        Returns `True` if a visible soft keyboard was dismissed, `False` if already hidden.
        Raises `AdbError("IME_KEYBOARD_OCCLUDING", ...)` without pressing `BACK` a second time
        if the keyboard refuses to hide, handing control back to the Agent safely.
        """
        initial = self.get_ime_visibility()
        if not initial.full_soft_keyboard_shown:
            return False
        self.keyevent("KEYCODE_BACK")
        sleep_fn(settle_sec)
        after = self.get_ime_visibility()
        if after.full_soft_keyboard_shown:
            raise AdbError(
                "IME_KEYBOARD_OCCLUDING",
                (
                    f"Soft keyboard ({after.current_ime or 'unknown'}) remains visible after dismiss "
                    "attempt and would occlude clean screenshot; Agent should clear input focus first."
                ),
                {"current_ime": after.current_ime},
            )
        return True

    def set_ime(self, ime_id: str) -> None:
        proc = self.run("shell", "ime", "set", ime_id, timeout=10.0, check=True)
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        if _ime_set_output_failed(combined):
            raise AdbError(
                "IME_SWITCH_FAILED",
                f"Failed to switch IME to {ime_id!r}: {combined.strip()}",
                {"ime": ime_id, "output": combined.strip()},
            )

    def restore_default_ime(self) -> bool:
        """Unconditionally attempt to restore SogouIME (retries once on transient failure)."""
        for attempt in range(2):
            try:
                proc = self.run("shell", "ime", "set", self.default_ime, timeout=10.0, check=False)
                out = f"{proc.stdout or ''}\n{proc.stderr or ''}"
                if proc.returncode == 0 and not _ime_set_output_failed(out):
                    return True
            except AdbError:
                pass
            if attempt == 0:
                time.sleep(0.2)
        return False

    @contextmanager
    def adb_ime_session(self) -> Iterator[None]:
        """
        Re-entrant context manager enforcing the Chinese-input iron rule:
        switch to AdbIME before broadcasting Base64 text, and ALWAYS restore
        SogouIME (`com.sohu.inputmethod.sogou.xiaomi/.SogouIME`) when the outermost
        session exits (plus SIGINT/SIGTERM handlers when on main thread).
        """
        if self._ime_session_depth > 0:
            self._ime_session_depth += 1
            try:
                yield
            finally:
                self._ime_session_depth = max(0, self._ime_session_depth - 1)
            return

        in_main_thread = threading.current_thread() is threading.main_thread()
        prev_sigint = None
        prev_sigterm = None
        restored_in_signal = False

        def _restore_signal_handlers() -> None:
            if in_main_thread:
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)

        def _handle_signal(signum: int, frame: object) -> None:
            nonlocal restored_in_signal
            # Restore original handlers immediately to prevent re-entrant recursion
            _restore_signal_handlers()
            self._ime_session_depth = 0
            restored_in_signal = self.restore_default_ime()
            if signum == signal.SIGINT and callable(prev_sigint):
                prev_sigint(signum, frame)
            raise KeyboardInterrupt(f"Interrupted by signal {signum}; restored {self.default_ime}.")

        if in_main_thread:
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)

        active_exc: Optional[BaseException] = None
        entered = False
        armed_agent: Optional[DroidAgentClient] = None
        try:
            agent = self.active_agent
            if agent is not None:
                if agent.arm_watchdog(self.default_ime, timeout_ms=3000):
                    armed_agent = agent
            self.set_ime(self.adb_ime)
            self._ime_session_depth = 1
            entered = True
            yield
        except BaseException as exc:
            active_exc = exc
            raise
        finally:
            if entered:
                self._ime_session_depth = max(0, self._ime_session_depth - 1)
            _restore_signal_handlers()
            restored = True if restored_in_signal else self.restore_default_ime()
            if restored and armed_agent is not None:
                armed_agent.disarm_watchdog()
            if not restored and active_exc is None:
                raise AdbError(
                    "IME_RESTORE_FAILED",
                    f"Failed to restore default IME {self.default_ime!r}.",
                    {"default_ime": self.default_ime},
                )

    def input_b64_text(
        self,
        text: str,
        chunk_chars: int = 1200,
        chunk_delay: float = 0.2,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """
        Broadcast UTF-8 Base64 text via `ADB_INPUT_B64`.
        Chunks long strings cleanly on character boundaries to avoid shell/Binder limits.
        Note: `ADB_INPUT_B64` appends to the focused EditText; callers must verify emptiness first.
        """
        if not text or not text.strip():
            raise ValueError("Prompt text for ADB_INPUT_B64 must not be empty or whitespace-only.")
        if chunk_chars <= 0:
            raise ValueError("chunk_chars must be positive.")

        chunks = [text[i : i + chunk_chars] for i in range(0, len(text), chunk_chars)]
        for idx, chunk in enumerate(chunks):
            b64 = base64.b64encode(chunk.encode("utf-8")).decode("ascii")
            proc = self.run(
                "shell",
                "am",
                "broadcast",
                "-a",
                "ADB_INPUT_B64",
                "--es",
                "msg",
                b64,
                timeout=12.0,
                check=True,
            )
            out = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            if "Broadcast completed" not in out and "result=0" not in out:
                raise AdbError(
                    "B64_BROADCAST_FAILED",
                    f"ADB_INPUT_B64 broadcast returned unexpected output: {out.strip()}",
                )
            if idx + 1 < len(chunks) and chunk_delay > 0:
                sleep_fn(chunk_delay)

    def tap(self, x: int, y: int) -> None:
        agent = self.active_agent
        if agent is not None:
            try:
                agent.tap(x, y)
                return
            except AgentError:
                pass
        self.run("shell", "input", "tap", str(int(x)), str(int(y)), timeout=10.0, check=True)

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 350,
        *,
        zero_velocity: bool = False,
    ) -> None:
        agent = self.active_agent
        if agent is not None:
            try:
                move_ms = min(int(duration_ms), 220) if zero_velocity else max(80, int(duration_ms))
                hold_ms = 55 if zero_velocity else 0
                agent.drag(x1, y1, x2, y2, move_ms=move_ms, hold_ms=hold_ms)
                return
            except AgentError:
                pass
        self.run(
            "shell",
            "input",
            "swipe",
            str(int(x1)),
            str(int(y1)),
            str(int(x2)),
            str(int(y2)),
            str(int(duration_ms)),
            timeout=12.0,
            check=True,
        )

    def keyevent(self, keycode: str) -> None:
        agent = self.active_agent
        mapped = KEYCODE_MAP.get(str(keycode))
        if agent is not None and mapped is not None:
            try:
                agent.key(mapped)
                return
            except AgentError:
                pass
        self.run("shell", "input", "keyevent", keycode, timeout=10.0, check=True)

    def dump_ui_nodes(self, timeout: float = 15.0) -> List[UiNode]:
        """Dump visible UI nodes via in-memory UiAutomation (~35ms) or fallback XML dump."""
        agent = self.ensure_agent()
        if agent is not None:
            try:
                nodes = agent.dump_nodes(timeout=min(timeout, 10.0))
                if nodes:
                    return nodes
            except AgentError:
                pass
        return parse_ui_nodes(self.dump_ui_xml(timeout=timeout))

    def dump_ui_xml(self, timeout: float = 15.0) -> str:
        """
        Dump fresh UI hierarchy XML in a single ADB round-trip.
        Deletes any previous dump file first so stale XML can never be read if
        `uiautomator dump` fails during active 60fps streaming animation.
        """
        cmd = (
            f"rm -f {REMOTE_UI_DUMP_PATH} && "
            f"uiautomator dump {REMOTE_UI_DUMP_PATH} >/dev/null && "
            f"cat {REMOTE_UI_DUMP_PATH}"
        )
        proc = self.shell(cmd, timeout=timeout, check=False)
        stdout = proc.stdout or ""
        stderr_clean = strip_miui_stderr_noise(proc.stderr or "")
        combined = f"{stdout}\n{stderr_clean}"

        start = stdout.find("<hierarchy")
        end = stdout.rfind("</hierarchy>")
        if start != -1 and end != -1 and end > start:
            return stdout[start : end + len("</hierarchy>")]

        if "could not get idle state" in combined.lower():
            raise AdbError(
                "UI_DUMP_IDLE_BUSY",
                "uiautomator could not get idle state (UI is actively animating or streaming).",
                {"stderr": stderr_clean},
            )

        raise AdbError(
            "UI_DUMP_FAILED",
            f"uiautomator dump did not produce valid <hierarchy> XML (exit {proc.returncode}).",
            {"returncode": proc.returncode, "stderr": stderr_clean, "stdout_head": stdout[:200]},
        )

    def screencap_png(self, timeout: float = 20.0) -> bytes:
        """Capture lossless PNG screenshot directly into host memory and validate PNG integrity."""
        proc = self.run("exec-out", "screencap", "-p", timeout=timeout, check=True, binary=True)
        data: bytes = proc.stdout if isinstance(proc.stdout, (bytes, bytearray)) else b""
        if len(data) < 64 or not data.startswith(PNG_SIGNATURE):
            raise AdbError(
                "SCREENCAP_INVALID",
                f"screencap output is missing valid PNG signature ({len(data)} bytes).",
            )
        if PNG_IEND_TRAILER not in data[-64:]:
            raise AdbError(
                "SCREENCAP_INVALID",
                f"screencap PNG stream appears truncated (missing IEND trailer, {len(data)} bytes).",
            )
        return bytes(data)


def dump_ui_nodes(adb: AdbClient) -> List[UiNode]:
    """Canonical helper preferring `adb.dump_ui_nodes()` while remaining compatible with duck-typed mocks."""
    dump_nodes_fn = getattr(adb, "dump_ui_nodes", None)
    if callable(dump_nodes_fn):
        return list(dump_nodes_fn())
    return parse_ui_nodes(adb.dump_ui_xml())


def get_active_agent(adb: AdbClient) -> Optional[DroidAgentClient]:
    """Return the connected on-device agent (lazily starting it if enabled), or None."""
    ensure_fn = getattr(adb, "ensure_agent", None)
    if callable(ensure_fn):
        agent = ensure_fn()
        if agent is not None:
            return agent
    return getattr(adb, "active_agent", None)
