from __future__ import annotations

import ipaddress
import os
import re
import select
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

DEFAULT_ADB_CANDIDATES: Tuple[str, ...] = (
    str(Path.home() / ".local/bin/adb"),
    str(Path.home() / ".local/opt/platform-tools/adb"),
    "/opt/homebrew/bin/adb",
    "/usr/local/bin/adb",
)

RunnerFn = Callable[..., subprocess.CompletedProcess]

_MDNS_HW_HINT_RE = re.compile(r"^adb-([A-Za-z0-9]+)-[A-Za-z0-9]+(?:[- (].*)?$")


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
        except (subprocess.SubprocessError, OSError, ValueError):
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
    enriched: List[DeviceTransport] = []
    responsive: List[DeviceTransport] = []
    unresponsive: List[DeviceTransport] = []
    for t in online:
        hw = _probe_hw_serial(resolved_adb, t.serial, runner=run_fn)
        if hw is None:
            hinted = DeviceTransport(
                serial=t.serial,
                state=t.state,
                product=t.product,
                model=t.model,
                device=t.device,
                transport_id=t.transport_id,
                hw_serial=_extract_mdns_hw_hint(t.serial),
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
