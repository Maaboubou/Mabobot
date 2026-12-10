"""Resolve a quoted sticker using its MD5 or a verified same-group snapshot.

This is a read-only, bounded fallback for WeChat's missing sticker download UI.
It never reads account keys, writes process memory, or persists XML/CDN URLs.
The chat path verifies original bytes against the exact quoted UI thumbnail.
When several XML references match the reply text, comparison is by distinct
original file. Display names and reply text alone cannot identify the file.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
import hashlib
import http.client
import io
import ipaddress
from itertools import islice
import math
import ntpath
from pathlib import Path
import re
import socket
import ssl
import sys
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from mabowx.core.locks import EmergencyStopError
from mabowx.logger import wxlog

from .emoticon_files import (
    EmoticonLimits, EmoticonResolutionError, _ImageBudget,
    _cached_original, _persist_original, _read_gif, _validate_image,
)
from .identity import MediaIdentityError


_MD5 = re.compile(r"[0-9a-fA-F]{32}\Z")
_COMPACT = re.compile(
    r"[^:\s]+:[0-9]+:[0-9]+:([0-9a-fA-F]{32}):[^:\r\n]*:[0-9]+\Z"
)
_EMOJI_OPEN = re.compile(rb"<emoji\b(?:[^\"'<>]|\"[^\"]*\"|'[^']*')*>")
_MEDIA_HOSTS = frozenset({
    "wxapp.tc.qq.com", "vweixinf.tc.qq.com", "emoji.qpic.cn", "mmbiz.qpic.cn",
})
# Serialize the expensive scan/download path. Resolved XML is deliberately not
# cached: a later, identical reply can refer to a different message.
_RESOLVE_LOCK = threading.Lock()
_DNS_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="emoticon-dns")
_DNS_SLOTS = threading.BoundedSemaphore(2)


@dataclass(frozen=True)
class QuoteEmoticonCandidate:
    resource_md5: str
    svrid: str
    fromusr: str
    chatusr: str
    reference_format: str
    displayname_matches_ui: bool = False
    displayname_present: bool = False

    @property
    def identity(self) -> tuple[str, str, str, str]:
        return self.resource_md5, self.svrid, self.fromusr, self.chatusr


@dataclass(frozen=True)
class QuoteEmoticonResolution:
    status: str
    path: Path | None = None
    resource_md5: str = ""
    svrid: str = ""
    candidate: QuoteEmoticonCandidate | None = None
    audit: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Budget(_ImageBudget):
    scan_bytes: int = 0
    scans: int = 0
    xml_candidates: int = 0
    reference_count: int = 0
    resource_count: int = 0
    raw_cdn_url_count: int = 0
    allowed_cdn_url_count: int = 0
    rejected_host_count: int = 0

    def consume(self, count: int) -> None:
        self.remaining()
        if self.scan_bytes + count > self.limits.max_scan_bytes:
            raise EmoticonResolutionError("scan_limit_exceeded")
        self.scan_bytes += count

    def document(self) -> None:
        self.remaining()
        self.xml_candidates += 1
        if self.xml_candidates > self.limits.max_xml_candidates:
            raise EmoticonResolutionError("candidate_limit_exceeded")


def _xml_root(raw: str | bytes, max_bytes: int) -> ET.Element | None:
    encoded = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not encoded or len(encoded) > max_bytes:
        return None
    upper = encoded.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        return None
    try:
        return ET.fromstring(encoded)
    except (ET.ParseError, ValueError):
        return None


def _single_text(node: ET.Element, name: str, *, missing: str | None = None) -> str | None:
    matches = node.findall(name)
    if not matches:
        return missing
    if len(matches) != 1 or len(matches[0]):
        return None
    return matches[0].text or ""


def _sticker_attachment_md5(root: ET.Element | None) -> str:
    """Read the resource ID of a sticker sent as a WeChat app message."""
    apps = root.findall("appmsg") if root is not None and root.tag == "msg" else []
    if len(apps) != 1 or _single_text(apps[0], "type") != "8":
        raise EmoticonResolutionError("unsupported_reference")
    attachments = apps[0].findall("appattach")
    if len(attachments) != 1:
        raise EmoticonResolutionError("invalid_reference")
    md5 = _single_text(attachments[0], "emoticonmd5") or ""
    if not _MD5.fullmatch(md5):
        raise EmoticonResolutionError("invalid_reference")
    return md5.lower()


def _parse_quote_document(
    raw: str | bytes, content: str, quote_nickname: str, max_bytes: int, budget: _Budget | None = None,
) -> tuple[QuoteEmoticonCandidate, tuple[str, ...]] | None:
    root = _xml_root(raw, max_bytes)
    if root is None:
        return None
    if root.tag == "msg":
        nodes = root.findall("appmsg")
        if len(nodes) != 1:
            return None
        root = nodes[0]
    if root.tag != "appmsg":
        return None
    title = _single_text(root, "title")
    # QuoteMessage strips the UIA reply's edges, including the U+2005 that
    # WeChat can append after a mention. Apply the same normalization to both
    # inputs; preserve every internal character. The collector still checks
    # every equivalent title so collisions reach thumbnail verification.
    reply_title = content.strip()
    if title is None or not reply_title or title.strip() != reply_title:
        return None
    refs = root.findall("refermsg")
    if len(refs) != 1:
        raise EmoticonResolutionError("invalid_reference")
    ref = refs[0]
    # WeChat's XML uses a contact nickname while UIA can expose a remark or
    # group alias. Self-authored references may have an empty displayname.
    # Never filter candidates with this field: doing so can hide ambiguity.
    if len(ref.findall("displayname")) > 1:
        raise EmoticonResolutionError("invalid_reference")
    displayname = _single_text(ref, "displayname") or ""
    ref_type = _single_text(ref, "type")
    if _single_text(root, "type") != "57" or ref_type not in {"47", "49"}:
        raise EmoticonResolutionError("unsupported_reference")
    svrid = _single_text(ref, "svrid") or ""
    fromusr = _single_text(ref, "fromusr") or ""
    # WeChat can omit the member ID or leave it empty on a sticker reference.
    # Duplicate or nested elements are malformed even when the ID is optional.
    chatusr = _single_text(ref, "chatusr", missing="")
    if (not re.fullmatch(r"[1-9][0-9]{0,19}", svrid)
            or not fromusr or chatusr is None or max(len(fromusr), len(chatusr)) > 256):
        raise EmoticonResolutionError("invalid_reference")
    if chatusr.isspace():
        chatusr = ""
    original = _single_text(ref, "content")
    if original is None:
        raise EmoticonResolutionError("invalid_reference")
    original = original.strip()
    # WeChat can serialize the sticker as <msg>...</msg>:0. The suffix
    # belongs to the reference format; the compact parser needs it intact.
    nested = _xml_root(original.removesuffix(":0"), max_bytes)
    urls: tuple[str, ...] = ()
    if ref_type == "49":
        md5 = _sticker_attachment_md5(nested)
        reference_format = "app_sticker_reference"
    elif nested is not None:
        emojis = list(nested.iter("emoji"))
        if nested.tag not in {"msg", "emoji"} or len(emojis) != 1:
            raise EmoticonResolutionError("invalid_reference")
        emoji = emojis[0]
        md5 = emoji.get("md5", "")
        if not _MD5.fullmatch(md5):
            raise EmoticonResolutionError("invalid_reference")
        md5 = md5.lower()
        url = emoji.get("cdnurl", "")
        if _observe_cdn_url(url, budget):
            urls = (url,)
        reference_format = "emoji_xml"
    else:
        compact = _COMPACT.fullmatch(original)
        if compact is None:
            raise EmoticonResolutionError("unsupported_reference")
        md5 = compact.group(1).lower()
        reference_format = "compact_emotion_reference"
    return QuoteEmoticonCandidate(
        md5, svrid, fromusr, chatusr, reference_format,
        displayname_matches_ui=bool(displayname and quote_nickname and displayname == quote_nickname),
        displayname_present=bool(displayname),
    ), urls


def parse_quote_reference(
    raw: str | bytes, *, content: str, quote_nickname: str,
    max_xml_bytes: int = 64 * 1024,
) -> QuoteEmoticonCandidate | None:
    """Match reply titles after the same edge trimming used by UIA parsing.

    Nonmatching documents return None. A matching but unsupported or malformed
    reference raises a fixed-code EmoticonResolutionError. Displayname matching
    is only metadata because UI remarks and XML nicknames can differ. Internal
    whitespace and punctuation remain significant; this is not fuzzy matching.
    """
    parsed = _parse_quote_document(raw, content, quote_nickname, max_xml_bytes)
    return parsed[0] if parsed else None


def is_allowed_emoticon_url(url: str) -> bool:
    """Accept only exact Tencent media hosts and their scheme's default port."""
    if (not isinstance(url, str) or not url or len(url) > 8192 or "\\" in url
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme in {"http", "https"}
            and parsed.hostname in _MEDIA_HOSTS
            and parsed.username is None and parsed.password is None
            and not parsed.fragment
            and parsed.port in {None, 443 if parsed.scheme == "https" else 80}
        )
    except ValueError:
        return False


def _observe_cdn_url(url: str, budget: _Budget | None) -> bool:
    allowed = is_allowed_emoticon_url(url)
    if url and budget is not None:
        # Count sightings across the scans without retaining rejected URLs.
        budget.raw_cdn_url_count += 1
        if allowed:
            budget.allowed_cdn_url_count += 1
        else:
            try:
                host = urlsplit(url).hostname
            except ValueError:
                host = None
            budget.rejected_host_count += int(host is not None and host not in _MEDIA_HOSTS)
    return allowed


def _overlap_blocks(
    chunks: Iterable[tuple[bytes, bool]], overlap: int, budget: _Budget,
) -> Iterable[bytes]:
    tail = b""
    for data, contiguous in chunks:
        budget.remaining()
        block = (tail if contiguous else b"") + data
        tail = block[-overlap:]
        yield block


def _matching_documents(data: bytes, limit: int, budget: _Budget):
    # Look for document starts, not occurrences of a potentially one-character
    # reply. Searching backwards 64KiB at every short-title hit is quadratic.
    # Comparing parsed titles also accepts CDATA and numeric/XML entities.
    start = data.find(b"<appmsg")
    while start >= 0:
        budget.remaining()
        end = data.find(b"</appmsg>", start, min(len(data), start + limit))
        if end >= 0:
            yield data[start:end + 9]
        start = data.find(b"<appmsg", start + 7)


def _collect_references(reader, content: str, nickname: str, budget: _Budget, *, allow_ambiguous=False):
    resources: dict[str, tuple[dict[tuple[str, str, str, str], QuoteEmoticonCandidate], set[str]]] = {}
    for block in _overlap_blocks(reader.chunks(budget), budget.limits.max_xml_bytes, budget):
        for raw in _matching_documents(block, budget.limits.max_xml_bytes, budget):
            parsed = _parse_quote_document(raw, content, nickname, budget.limits.max_xml_bytes, budget)
            if parsed is None:
                continue
            budget.document()
            candidate, found_urls = parsed
            candidates, urls = resources.setdefault(candidate.resource_md5, ({}, set()))
            budget.reference_count += int(candidate.identity not in candidates)
            budget.resource_count = len(resources)
            candidates[candidate.identity] = candidate
            if not allow_ambiguous and (len(resources) > 1 or len(candidates) > 1):
                raise EmoticonResolutionError("ambiguous_reference")
            if len(resources) > budget.limits.max_reference_resources:
                raise EmoticonResolutionError("candidate_limit_exceeded")
            urls.update(found_urls)
            if len(urls) > budget.limits.max_urls:
                raise EmoticonResolutionError("candidate_limit_exceeded")
    # A full pass is required even after finding a match. Otherwise a later
    # region could contain another conversation's equally plausible reply.
    budget.remaining()
    if not resources:
        raise EmoticonResolutionError("reference_not_found")
    return resources


def _collect_cdn_urls(reader, resource_md5s: set[str], budget: _Budget) -> dict[str, set[str]]:
    urls: dict[str, set[str]] = {md5: set() for md5 in resource_md5s}
    for block in _overlap_blocks(reader.chunks(budget), budget.limits.max_xml_bytes, budget):
        start = block.find(b"<emoji")
        while start >= 0:
            budget.remaining()
            match = _EMOJI_OPEN.match(block, start, min(len(block), start + 16384))
            start = block.find(b"<emoji", start + 6)
            if match is None:
                continue
            raw = match.group()
            if not raw.endswith(b"/>"):
                raw += b"</emoji>"
            root = _xml_root(raw, 16384)
            if root is None:
                continue
            resource_urls = urls.get(root.get("md5", "").lower())
            if resource_urls is None:
                continue
            budget.document()
            url = root.get("cdnurl", "")
            if _observe_cdn_url(url, budget):
                resource_urls.add(url)
                if len(resource_urls) > budget.limits.max_urls:
                    raise EmoticonResolutionError("candidate_limit_exceeded")
    budget.remaining()
    return urls


def _process_identity(pid: int) -> tuple[int, float]:
    import psutil

    process = psutil.Process(pid)
    if (process.name().casefold() != "weixin.exe"
            or ntpath.basename(process.exe()).casefold() != "weixin.exe"
            or any(arg.startswith("--type=") for arg in process.cmdline())
            or not process.is_running()):
        raise EmoticonResolutionError("process_identity_mismatch")
    return pid, process.create_time()


class _WindowsMemoryReader:
    """A process handle with no write, injection, or suspend permissions."""

    def __init__(self, pid: int):
        if sys.platform != "win32":
            raise EmoticonResolutionError("unsupported_platform")
        import ctypes
        from ctypes import wintypes

        if ctypes.sizeof(ctypes.c_void_p) != 8:
            raise EmoticonResolutionError("unsupported_platform")
        self.identity = _process_identity(pid)
        self._ctypes = ctypes

        class MemoryInfo(ctypes.Structure):
            _fields_ = [
                ("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wintypes.DWORD), ("_alignment", wintypes.DWORD),
                ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD),
                ("_alignment2", wintypes.DWORD),
            ]

        self._memory_info = MemoryInfo
        self._kernel = kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        kernel.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        kernel.VirtualQueryEx.restype = ctypes.c_size_t
        kernel.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                            ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        kernel.ReadProcessMemory.restype = wintypes.BOOL
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        self._handle = kernel.OpenProcess(0x0410, False, pid)
        if not self._handle:
            raise EmoticonResolutionError("process_access_denied")
        try:
            self.assert_identity()
        except Exception:
            self.close()
            raise

    def assert_identity(self) -> None:
        from ctypes import wintypes
        exit_code = wintypes.DWORD()
        if (not self._kernel.GetExitCodeProcess(self._handle, self._ctypes.byref(exit_code))
                or exit_code.value != 259 or _process_identity(self.identity[0]) != self.identity):
            raise EmoticonResolutionError("process_identity_changed")

    def chunks(self, budget: _Budget) -> Iterable[tuple[bytes, bool]]:
        c = self._ctypes
        info = self._memory_info()
        address = 0
        budget.scans += 1
        while address < 0x7FFFFFFFFFFF:
            budget.remaining()
            if not self._kernel.VirtualQueryEx(self._handle, address, c.byref(info), c.sizeof(info)):
                # ERROR_INVALID_PARAMETER is Windows' normal end-of-address-space
                # signal. Other failures cannot prove a complete scan.
                if c.get_last_error() != 87:
                    raise EmoticonResolutionError("memory_scan_incomplete")
                break
            base, size = int(info.BaseAddress or 0), int(info.RegionSize)
            if size <= 0 or base + size <= address:
                raise EmoticonResolutionError("memory_scan_incomplete")
            address = base + size
            if not (info.State == 0x1000 and info.Type == 0x20000 and info.Protect in {4, 8, 0x40}):
                continue
            contiguous = False
            for offset in range(0, size, budget.limits.chunk_bytes):
                count = min(budget.limits.chunk_bytes, size - offset)
                budget.consume(count)
                buffer = c.create_string_buffer(count)
                received = c.c_size_t()
                ok = self._kernel.ReadProcessMemory(self._handle, base + offset, buffer, count, c.byref(received))
                budget.remaining()
                if not ok or received.value != count:
                    # Pages may change during a live scan; silently skipping
                    # them would allow an unseen conflicting quote.
                    raise EmoticonResolutionError("memory_scan_incomplete")
                yield buffer.raw, contiguous
                contiguous = True
        self.assert_identity()

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


def _public_address(host: str, port: int, budget: _Budget) -> str:
    # getaddrinfo has no portable deadline. Limit its outstanding workers as
    # well as the caller's wait, so a stalled resolver cannot accumulate work.
    if not _DNS_SLOTS.acquire(timeout=budget.remaining()):
        raise EmoticonResolutionError("deadline_exceeded")
    try:
        future = _DNS_POOL.submit(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
    except Exception:
        _DNS_SLOTS.release()
        raise
    future.add_done_callback(lambda _future: _DNS_SLOTS.release())
    try:
        addresses = future.result(timeout=budget.remaining())
    except FutureTimeout:
        raise EmoticonResolutionError("deadline_exceeded") from None
    ips = [item[4][0] for item in addresses]
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise EmoticonResolutionError("cdn_address_rejected")
    return ips[0]


def _download_original(url: str, budget: _Budget) -> bytes:
    if not is_allowed_emoticon_url(url):
        raise EmoticonResolutionError("cdn_url_rejected")
    parsed = urlsplit(url)
    host = parsed.hostname
    port = 443 if parsed.scheme == "https" else 80
    ip = _public_address(host, port, budget)
    timeout = min(5.0, budget.remaining())
    connection = (
        http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
        if parsed.scheme == "https" else http.client.HTTPConnection(host, port, timeout=timeout)
    )
    # Pin the validated public address while retaining the hostname for Host,
    # TLS SNI and certificate checks. No second DNS lookup or environment proxy.
    connection._create_connection = lambda _address, timeout=None, source_address=None: socket.create_connection(
        (ip, port), min(5.0, budget.remaining()), source_address,
    )
    response = None
    deadline_timer = None
    try:
        connection.connect()
        transport = connection.sock

        def stop_transport() -> None:
            # shutdown interrupts a socket.makefile() reader too; close alone
            # does not interrupt a response that owns another socket reference.
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        deadline_timer = threading.Timer(budget.remaining(), stop_transport)
        deadline_timer.daemon = True
        deadline_timer.start()
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        connection.request("GET", target, headers={"Accept": "image/*", "Connection": "close"})
        if connection.sock is not None:
            connection.sock.settimeout(min(5.0, budget.remaining()))
        response = connection.getresponse()
        if response.status != 200:
            raise EmoticonResolutionError("cdn_http_error")  # Redirects are never followed.
        if response.getheader("Content-Encoding", "identity").lower() not in {"", "identity"}:
            raise EmoticonResolutionError("cdn_encoding_rejected")
        length = response.getheader("Content-Length")
        if length is not None:
            try:
                expected = int(length)
            except ValueError:
                raise EmoticonResolutionError("cdn_length_invalid") from None
            if expected < 0 or expected > budget.limits.max_download_bytes:
                raise EmoticonResolutionError("download_limit_exceeded")
        parts, size = [], 0
        while True:
            budget.remaining()
            # HTTP/1.0/Connection:close may detach the socket from connection.
            raw_socket = getattr(getattr(response.fp, "raw", None), "_sock", None)
            if raw_socket is not None:
                raw_socket.settimeout(min(5.0, budget.remaining()))
            chunk = response.read1(min(65536, budget.limits.max_download_bytes + 1 - size))
            budget.remaining()
            if not chunk:
                break
            size += len(chunk)
            if size > budget.limits.max_download_bytes:
                raise EmoticonResolutionError("download_limit_exceeded")
            parts.append(chunk)
        return b"".join(parts)
    finally:
        if deadline_timer is not None:
            deadline_timer.cancel()
        if response is not None:
            response.close()
        connection.close()


def _resolve_sent_gif(md5, load_candidates, verify_thumbnail, budget, audit):
    """Verify one snapshot by exact MD5 first, or by a unique visual match."""
    limit = budget.limits.max_fallback_candidates
    try:
        paths = list(islice(load_candidates(budget.remaining(), limit), limit + 1))
        audit["fallback_candidate_count"] = len(paths)
        if len(paths) > limit:
            raise OverflowError
    except OverflowError:
        audit.update(fallback_candidate_count=limit + 1, fallback_outcome="candidate_limit_exceeded")
        return None
    except EmergencyStopError:
        raise
    except Exception:
        audit["fallback_outcome"] = "lookup_failed"
        return None

    try:
        indexed = []
        for path in paths:
            try:
                data = _read_gif(path, budget)
            except EmoticonResolutionError as exc:
                if exc.status == "deadline_exceeded":
                    raise
                continue
            indexed.append((path, hashlib.md5(data, usedforsecurity=False).hexdigest()))

        exact = [(path, digest) for path, digest in indexed if digest == md5]
        selected = None
        for path, digest in exact or indexed:
            data = _read_gif(path, budget)
            try:
                info = _validate_image(data, digest, budget)
            except EmoticonResolutionError as exc:
                if exc.status in {"deadline_exceeded", "resource_md5_mismatch"}:
                    raise
                continue
            if info["format"] != "gif":
                continue
            if selected is not None and data == selected[0]:
                continue  # Repeated sends of identical bytes give the same original.
            match = verify_thumbnail(io.BytesIO(data), budget.remaining())
            if match.get("timed_out") or not isinstance(match.get("matched"), bool):
                audit["fallback_outcome"] = "thumbnail_unavailable"
                return None
            if match["matched"]:
                if selected is not None:
                    audit["fallback_outcome"] = "ambiguous"
                    return None
                selected = data, info, match, digest
        budget.remaining()
    except EmergencyStopError:
        raise
    except MediaIdentityError:
        audit["fallback_outcome"] = "thumbnail_unavailable"
        return None
    except Exception:
        audit["fallback_outcome"] = "verification_failed"
        return None

    if selected is not None:
        audit["fallback_outcome"] = "exact_md5" if exact else "thumbnail_match"
    else:
        audit["fallback_outcome"] = "visual_mismatch" if indexed else "no_candidates"
    return selected


def _fetch_original(resource_md5: str, urls: set[str], budget: _Budget):
    if not urls:
        raise EmoticonResolutionError("cdn_not_found")
    last_error = "cdn_unavailable"
    for url in sorted(urls):
        budget.remaining()
        try:
            data = _download_original(url, budget)
            return data, _validate_image(data, resource_md5, budget)
        except EmoticonResolutionError as exc:
            if exc.status in {"deadline_exceeded", "process_identity_changed"}:
                raise
            last_error = exc.status
        except Exception:
            # HTTP exceptions can contain signed URLs.
            last_error = "cdn_unavailable"
    raise EmoticonResolutionError(last_error)


def resolve_quote_emoticon(
    *, pid: int, content: str, quote_nickname: str, chat_name: str,
    output_dir: Path, timeout: float = 15.0, limits: EmoticonLimits | None = None,
    verify_thumbnail: Callable[[Path | io.BytesIO, float], dict] | None = None,
    chat_id: str = "",
    sent_gif_candidates: Callable[[float, int], Iterable[Path]] | None = None,
) -> QuoteEmoticonResolution:
    """Resolve the original image for the current quote.

    `pid` must come from the message's owning WeChat window. `chat_name` is
    required context, not proof that the process XML belongs to that chat.
    The thumbnail verifier can disambiguate distinct files. Without it, require
    a single reference identity and leave the UI verification to the caller.
    The optional snapshot lookup is bound to the captured native group ID by
    the caller and is used only when that group matches the reference XML.
    All expected failures are returned as fixed statuses with no URL leakage.
    """
    started = time.monotonic()
    if (isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0
            or not isinstance(content, str) or not content.strip() or len(content) > 4096
            or not isinstance(quote_nickname, str) or len(quote_nickname) > 512
            or not isinstance(chat_name, str) or not chat_name or len(chat_name) > 512
            or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 60):
        return QuoteEmoticonResolution(status="invalid_request")
    budget = _Budget(started + timeout, limits or EmoticonLimits())
    candidate = None
    reader = None
    acquired = False
    audit: dict[str, Any] = {
        "requires_ui_verification": True, "cached_hit_count": 0,
        "fallback_candidate_count": 0, "fallback_outcome": "not_attempted",
    }
    status, result_path = "internal_error", None
    resource_md5 = ""
    try:
        acquired = _RESOLVE_LOCK.acquire(timeout=budget.remaining())
        if not acquired:
            raise EmoticonResolutionError("deadline_exceeded")
        budget.remaining()
        reader = _WindowsMemoryReader(pid)
        resources = _collect_references(
            reader, content, quote_nickname, budget, allow_ambiguous=verify_thumbnail is not None,
        )
        reader.assert_identity()
        directory = Path(output_dir).expanduser().resolve()
        cached = {md5: _cached_original(directory, md5, budget) for md5 in resources}
        audit["cached_hit_count"] = sum(value is not None for value in cached.values())
        missing_urls = {md5 for md5, (_, urls) in resources.items() if not urls and not cached[md5]}
        cdn_urls = _collect_cdn_urls(reader, missing_urls, budget) if missing_urls else {}
        if missing_urls:
            reader.assert_identity()
        selected = None
        for md5, (references, urls) in resources.items():
            data = b""
            original_md5 = md5
            match = None
            if cached_file := cached[md5]:
                path, info = cached_file
            else:
                path = None
                try:
                    data, info = _fetch_original(md5, urls or cdn_urls.get(md5, set()), budget)
                except EmoticonResolutionError as exc:
                    if exc.status != "cdn_not_found" or sent_gif_candidates is None:
                        raise
                    if not chat_id or len(resources) != 1 or any(ref.fromusr != chat_id for ref in references.values()):
                        audit["fallback_outcome"] = "unconfirmed_chat_or_reference"
                        raise
                    if verify_thumbnail is None:
                        audit["fallback_outcome"] = "thumbnail_unavailable"
                        raise
                    fallback = _resolve_sent_gif(md5, sent_gif_candidates, verify_thumbnail, budget, audit)
                    if fallback is None:
                        raise
                    data, info, match, original_md5 = fallback
            if verify_thumbnail is not None:
                if match is None:
                    match = verify_thumbnail(path if path is not None else io.BytesIO(data), budget.remaining())
                if match.get("timed_out"):
                    raise EmoticonResolutionError("deadline_exceeded")
                if not match["matched"]:
                    continue
                if selected is not None:
                    raise EmoticonResolutionError("ambiguous_reference")
            selected = md5, references, path, data, info, match, original_md5
        if selected is None:
            raise EmoticonResolutionError("visual_mismatch")
        resource_md5, references, path, data, info, match, original_md5 = selected
        if len(references) == 1:
            candidate = next(iter(references.values()))
            audit.update(displayname_matches_ui=candidate.displayname_matches_ui,
                         displayname_present=candidate.displayname_present)
        reader.assert_identity()
        budget.remaining()
        result_path = path or _persist_original(directory, original_md5, data, info["extension"], budget)
        audit.update(info, cache_hit=path is not None, original_md5=original_md5)
        if match is not None:
            audit["visual"] = match
            audit["requires_ui_verification"] = False
        status = "ready"
    except EmoticonResolutionError as exc:
        status = exc.status
        result_path = None
    except (EmergencyStopError, MediaIdentityError):
        status = "verification_aborted"
        raise
    except Exception:
        status = "resolution_failed"
        result_path = None
    finally:
        if reader is not None:
            reader.close()
        if acquired:
            _RESOLVE_LOCK.release()
        audit.update(scan_bytes=budget.scan_bytes, scans=budget.scans, xml_candidates=budget.xml_candidates,
                     elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                     reference_count=budget.reference_count, resource_count=budget.resource_count,
                     raw_cdn_url_count=budget.raw_cdn_url_count, allowed_cdn_url_count=budget.allowed_cdn_url_count,
                     rejected_host_count=budget.rejected_host_count)
        if status != "ready":
            wxlog.warning(
                "引用表情解析失败 status=%s reference_count=%d resource_count=%d cached_hit_count=%d "
                "raw_cdn_url_count=%d allowed_cdn_url_count=%d rejected_host_count=%d "
                "fallback_candidate_count=%d fallback_outcome=%s",
                status, audit["reference_count"], audit["resource_count"], audit["cached_hit_count"],
                audit["raw_cdn_url_count"], audit["allowed_cdn_url_count"], audit["rejected_host_count"],
                audit["fallback_candidate_count"], audit["fallback_outcome"],
            )
    audit.pop("extension", None)
    return QuoteEmoticonResolution(
        status=status, path=result_path,
        resource_md5=resource_md5 if status == "ready" else "",
        svrid=candidate.svrid if candidate else "", candidate=candidate, audit=audit,
    )
