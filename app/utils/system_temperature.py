"""Best-effort hardware temperature discovery for the system dashboard.

Temperature support varies considerably by operating system. Linux commonly
exposes sensors through psutil, while Windows needs a hardware monitor that
publishes its sensors through WMI. All sources are optional so a missing
sensor can never break the main system-status response.
"""

import copy
import json
import math
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import psutil


_CACHE_SECONDS = 20.0
_MISSING_SENSOR_SECONDS = 300.0
_cache_lock = threading.Lock()
_next_refresh = 0.0
_monitor_retry_at = 0.0
_refreshing = False
_cache_value = {"available": False, "sensors": [], "sources": [], "message": "正在读取温度传感器"}


def _is_windows() -> bool:
    return os.name == "nt"


def _valid_celsius(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # Keep legitimate sub-zero ambient readings while rejecting values that
    # are outside the range of consumer hardware sensors.
    if not math.isfinite(number) or number <= -40 or number > 150:
        return None
    return round(number, 1)


def _sensor_type(name: str, group: str = "", parent: str = "") -> str:
    sensor_path = parent.casefold()
    if any(token in sensor_path for token in ("/amdcpu/", "/intelcpu/", "/cpu/")):
        return "cpu"
    if any(token in sensor_path for token in ("/gpu/", "/atigpu/", "/nvidiagpu/")):
        return "gpu"
    if any(token in sensor_path for token in ("/ssd/", "/hdd/", "/nvme/")):
        return "storage"
    if "/lpc/" in sensor_path:
        return "system"

    haystack = " ".join((name, group, parent)).casefold()
    if any(token in haystack for token in (
        "coretemp", "k10temp", "zenpower", "amdcpu", "intelcpu", "cpu", "tctl", "tdie",
    )):
        return "cpu"
    if any(token in haystack for token in ("amdgpu", "nvidia", "gpu", "graphics")):
        return "gpu"
    if any(token in haystack for token in ("nvme", "ssd", "hdd", "drive", "storage")):
        return "storage"
    if any(token in haystack for token in (
        "acpi", "thermal zone", "motherboard", "mainboard", "chipset", "pch", "system",
    )):
        return "system"
    return "other"


def _reading(
    name: str,
    value: Any,
    source: str,
    *,
    group: str = "",
    parent: str = "",
    sensor_type: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    celsius = _valid_celsius(value)
    if celsius is None:
        return None
    clean_name = str(name or group or "温度").strip()[:80]
    return {
        "name": clean_name,
        "type": sensor_type or _sensor_type(clean_name, group, parent),
        "celsius": celsius,
        "source": source,
    }


def _read_psutil_temperatures() -> List[Dict[str, Any]]:
    reader = getattr(psutil, "sensors_temperatures", None)
    if not callable(reader):
        return []
    try:
        groups = reader(fahrenheit=False) or {}
    except (AttributeError, NotImplementedError, OSError, RuntimeError):
        return []

    readings: List[Dict[str, Any]] = []
    for group, entries in groups.items():
        for entry in entries or []:
            label = getattr(entry, "label", "") or str(group)
            item = _reading(label, getattr(entry, "current", None), "psutil", group=str(group))
            if item:
                readings.append(item)
    return readings


def _powershell_executable() -> Optional[str]:
    return shutil.which("powershell.exe") or shutil.which("pwsh") or shutil.which("powershell")


def _temperature_number(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return _valid_celsius(value)
    match = re.search(r"[-+]?\d+(?:[.,]\d+)?", str(value or ""))
    if not match:
        return None
    return _valid_celsius(match.group(0).replace(",", "."))


def _parse_lhm_http_payload(payload: Any) -> List[Dict[str, Any]]:
    readings: List[Dict[str, Any]] = []

    def visit(node: Any, ancestors: List[str]) -> None:
        if not isinstance(node, dict):
            return
        name = str(node.get("Text") or node.get("Name") or "").strip()
        sensor_id = str(node.get("SensorId") or "")
        sensor_kind = str(node.get("Type") or "").casefold()
        is_temperature = sensor_kind == "temperature" or "/temperature/" in sensor_id.casefold()
        if is_temperature:
            value = _temperature_number(node.get("RawValue"))
            if value is None:
                value = _temperature_number(node.get("Value"))
            item = _reading(
                name or "温度",
                value,
                "LibreHardwareMonitor HTTP",
                parent=" ".join(ancestors + [sensor_id]),
            )
            if item:
                readings.append(item)
        next_ancestors = ancestors + ([name] if name else [])
        for child in node.get("Children") or []:
            visit(child, next_ancestors)

    visit(payload, [])
    return readings


def _read_lhm_http_temperatures() -> List[Dict[str, Any]]:
    try:
        addresses = ["127.0.0.1"]
        for info in socket.getaddrinfo(socket.gethostname(), 8085, socket.AF_INET):
            address = info[4][0]
            if address not in addresses:
                addresses.append(address)
    except OSError:
        addresses = ["127.0.0.1"]

    # LHM 0.9.6 offers either all interfaces or one concrete local interface,
    # but not a dedicated loopback entry. Try both safe, machine-local forms.
    for address in addresses:
        request = Request(
            f"http://{address}:8085/data.json",
            headers={"User-Agent": "Mabobot-SystemMonitor/1.0"},
        )
        try:
            with urlopen(request, timeout=0.5) as response:
                payload = json.loads(response.read().decode("utf-8-sig"))
        except (OSError, HTTPError, URLError, TimeoutError, UnicodeError, json.JSONDecodeError):
            continue
        readings = _parse_lhm_http_payload(payload)
        if readings:
            return readings
    return []


def _read_windows_monitor_temperatures() -> List[Dict[str, Any]]:
    executable = _powershell_executable()
    if not executable:
        return []

    # Both monitor applications expose the same Sensor WMI shape. Query both
    # namespaces in one process and ignore whichever one is not running.
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$items = @()
foreach ($monitor in @(
    @{ Namespace = 'root/LibreHardwareMonitor'; Source = 'LibreHardwareMonitor' },
    @{ Namespace = 'root/OpenHardwareMonitor'; Source = 'OpenHardwareMonitor' }
)) {
    try {
        $items += @(Get-CimInstance -Namespace $monitor.Namespace -ClassName Sensor |
            Where-Object { $_.SensorType -eq 'Temperature' } |
            ForEach-Object {
                [PSCustomObject]@{
                    name = [string]$_.Name
                    value = [double]$_.Value
                    parent = [string]$_.Parent
                    source = $monitor.Source
                }
            })
    } catch {}
}
@($items) | ConvertTo-Json -Compress
""".strip()
    kwargs: Dict[str, Any] = {
        "args": [executable, "-NoProfile", "-NonInteractive", "-Command", script],
        "capture_output": True,
        "text": True,
        "encoding": "utf-8-sig",
        "errors": "replace",
        "timeout": 5,
        "check": False,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(**kwargs)
        if result.returncode != 0 or not result.stdout.strip():
            return []
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []

    if isinstance(payload, dict):
        payload = [payload]
    readings: List[Dict[str, Any]] = []
    for sensor in payload if isinstance(payload, list) else []:
        if not isinstance(sensor, dict):
            continue
        item = _reading(
            sensor.get("name", "温度"),
            sensor.get("value"),
            str(sensor.get("source") or "HardwareMonitor"),
            parent=str(sensor.get("parent") or ""),
        )
        if item:
            readings.append(item)
    return readings


def _read_nvidia_temperatures() -> List[Dict[str, Any]]:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return []
    kwargs: Dict[str, Any] = {
        "args": [
            executable,
            "--query-gpu=name,temperature.gpu",
            "--format=csv,noheader,nounits",
        ],
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 3,
        "check": False,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(**kwargs)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []

    readings: List[Dict[str, Any]] = []
    for index, line in enumerate(result.stdout.splitlines()):
        if "," not in line:
            continue
        name, value = line.rsplit(",", 1)
        item = _reading(
            f"GPU {index + 1} · {name.strip()}",
            value.strip(),
            "nvidia-smi",
            sensor_type="gpu",
        )
        if item:
            readings.append(item)
    return readings


def _storage_sensor_priority(name: str) -> Optional[int]:
    """Rank storage readings without mistaking auxiliary values for live temperature."""
    normalized = re.sub(r"[_\-/]+", " ", str(name or "").casefold())
    normalized = re.sub(r"\s+", " ", normalized).strip()

    # Hardware monitors commonly expose historical or secondary NVMe values
    # beside the live drive temperature. They must never represent the drive
    # on the compact dashboard, even when their value happens to be highest.
    if re.search(r"\bmax(?:imum)?\b", normalized):
        return None
    if re.search(r"\bhot\s*spot\b", normalized):
        return None
    indexed_temperature = re.search(
        r"\btemp(?:erature)?\s*(?:sensor\s*)?(?:#\s*)?(\d+)\b",
        normalized,
    )
    if indexed_temperature and int(indexed_temperature.group(1)) >= 2:
        return None

    # These are the usual live/primary labels reported by smartmontools,
    # psutil/hwmon, LibreHardwareMonitor, and OpenHardwareMonitor.
    if re.search(r"\bcomposite\b", normalized):
        return 0
    if normalized in {"drivetemp", "drive temp", "drive temperature"}:
        return 0
    if re.fullmatch(
        r"(?:(?:current|device|disk|storage|ssd|hdd|nvme) )?"
        r"temp(?:erature)?(?: (?:celsius|current|#? ?1))?",
        normalized,
    ):
        return 0

    # Unknown but non-auxiliary labels remain usable as a last resort. Their
    # source order is more predictable than selecting whichever reports the
    # highest value.
    return 1


def _select_storage_reading(candidates: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    ranked = [
        (priority, item)
        for item in candidates
        if (priority := _storage_sensor_priority(item.get("name", ""))) is not None
    ]
    if not ranked:
        return None

    primary = [item for priority, item in ranked if priority == 0]
    if primary:
        # There may be several physical drives. Taking the hottest *primary*
        # reading is useful, unlike taking the maximum across every auxiliary
        # sensor exposed by every drive.
        return max(primary, key=lambda item: item["celsius"])
    return ranked[0][1]


def _summarize(readings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    labels = {
        "cpu": "CPU",
        "gpu": "GPU",
        "storage": "存储",
        "system": "主板",
        "other": "其他",
    }
    summary: List[Dict[str, Any]] = []
    for sensor_type in ("cpu", "gpu", "storage", "system", "other"):
        candidates = [item for item in readings if item["type"] == sensor_type]
        if not candidates:
            continue
        selected = (
            _select_storage_reading(candidates)
            if sensor_type == "storage"
            else max(candidates, key=lambda item: item["celsius"])
        )
        if selected is None:
            continue
        summary.append({
            "label": labels[sensor_type],
            "type": sensor_type,
            "celsius": selected["celsius"],
            "source": selected["source"],
            "sensor_name": selected["name"],
        })
    return summary


def collect_temperature_status() -> Dict[str, Any]:
    global _monitor_retry_at
    readings = _read_psutil_temperatures()
    if _is_windows() and time.monotonic() >= _monitor_retry_at:
        monitor = _read_lhm_http_temperatures() or _read_windows_monitor_temperatures()
        if not monitor:
            # A working GPU sensor should not cause repeated failed CPU probes.
            _monitor_retry_at = time.monotonic() + _MISSING_SENSOR_SECONDS
        readings.extend(monitor)
    if not any(item["type"] == "gpu" for item in readings):
        readings.extend(_read_nvidia_temperatures())

    # Multiple sources can report the same sensor. Keep the first source while
    # making the response stable and compact for the dashboard.
    unique: List[Dict[str, Any]] = []
    seen = set()
    for item in readings:
        key = (item["type"], item["name"].casefold(), item["celsius"])
        if key not in seen:
            seen.add(key)
            unique.append(item)

    sensors = _summarize(unique)
    sources = list(dict.fromkeys(item["source"] for item in unique))
    if sensors:
        message = None
    elif _is_windows():
        message = "未检测到温度传感器；请运行 LibreHardwareMonitor 并开启 Remote Web Server"
    else:
        message = "当前系统未暴露可读取的温度传感器"
    return {
        "available": bool(sensors),
        "sensors": sensors,
        "sources": sources,
        "message": message,
    }


def _refresh_temperature():
    global _next_refresh, _cache_value, _refreshing
    try:
        value = collect_temperature_status()
    except Exception:
        value = {"available": False, "sensors": [], "sources": [], "message": "温度传感器读取失败"}
    with _cache_lock:
        _cache_value = value
        _next_refresh = time.monotonic() + (_CACHE_SECONDS if value["available"] else _MISSING_SENSOR_SECONDS)
        _refreshing = False


def get_temperature_status(force_refresh: bool = False) -> Dict[str, Any]:
    """Serve the last snapshot immediately, including during a background probe."""
    global _refreshing
    with _cache_lock:
        if not _refreshing and (force_refresh or time.monotonic() >= _next_refresh):
            _refreshing = True
            threading.Thread(target=_refresh_temperature, name="temperature-probe", daemon=True).start()
        return copy.deepcopy(_cache_value)
