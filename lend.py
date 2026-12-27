#!/usr/bin/python3
"""Lends this host's lines as Moblink relays to streams running elsewhere.

Runs in a container of its own, separate from the forwarder. One moblink-relay process runs for each ready line and
active stream, bound to that line's address for traffic towards the receiver. Streams come either from fixed settings
(LEND_STREAM_URL, LEND_PASSWORD) or from an HTTP control server (LEND_URL, LEND_TOKEN).

Check settings without starting any relay:
    lend.py check
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import http.client
import ipaddress
import json
import os
import queue
import re
import selectors
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

MAX_LINES = 8
MAX_RAW_LINE_ENTRIES = 32
MAX_STREAMS = 4
MAX_RAW_STREAMS = 64
MAX_URLS_PER_STREAM = 4
MAX_RAW_URLS = 16
MAX_RESPONSE_BYTES = 65536
HTTP_TIMEOUT_S = 4.0
POLL_INTERVAL_S = 5.0
AUTH_BACKOFF_S = 60.0
URL_PROBE_TIMEOUT_S = 1.0
URL_REPROBE_AFTER_S = 6.0
URL_REPROBE_MAX_S = 60.0
NET_POLL_INTERVAL_S = 1.0
BURST_COALESCE_S = 0.15
RELAY_RESTART_BACKOFF_S = 2.0
STOP_TIMEOUT_S = 2.0
DEFAULT_STATE_DIR = "/var/lib/stream-forwarder"
DEFAULT_ROUTE_PROBE_IP = "203.0.113.1"

# Linux rtnetlink constants for address, link, route and policy-rule monitoring (no privileges needed).
RTMGRP_LINK = 0x1
RTMGRP_IPV4_IFADDR = 0x10
RTMGRP_IPV4_ROUTE = 0x40
RTMGRP_IPV4_RULE = 0x80
RTM_NEWLINK = 16
RTM_DELLINK = 17
RTM_NEWADDR = 20
RTM_DELADDR = 21
RTM_NEWROUTE = 24
RTM_DELROUTE = 25
RTM_NEWRULE = 32
RTM_DELRULE = 33
IFF_UP = 0x1
IFF_LOWER_UP = 0x10000
IFA_ADDRESS = 1
IFA_LOCAL = 2
RTA_DST = 1
RTA_OIF = 4
RTA_TABLE = 15
FRA_SRC = 2
FRA_IIFNAME = 3
FRA_TABLE = 15
RTN_UNICAST = 1
RTN_BLACKHOLE = 6
RTN_UNREACHABLE = 7
RTN_PROHIBIT = 8
RTN_THROW = 9
RTM_F_CLONED = 0x200
RT_TABLE_DEFAULT = 253
RT_TABLE_MAIN = 254
RT_TABLE_LOCAL = 255
REJECT_ACTIONS = frozenset({"unreachable", "blackhole", "prohibit"})
RELEVANT_ROUTE_TYPES = frozenset({RTN_UNICAST, RTN_BLACKHOLE, RTN_UNREACHABLE, RTN_PROHIBIT, RTN_THROW})

IPV4_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])"
IPV4_RE = re.compile(rf"^{IPV4_OCTET}(?:\.{IPV4_OCTET}){{3}}$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
TOKEN_RE = re.compile(r"^[!-~]{1,1024}$")
HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
PRIVATE_WS_RE = re.compile(r"^ws://([0-9]{1,3}(?:\.[0-9]{1,3}){3}):([1-9][0-9]{0,4})/?$")
DEST_ADDR_RE = re.compile(r"Destination address:\s+([0-9]{1,3}(?:\.[0-9]{1,3}){3}):([0-9]+)")


class ConfigError(ValueError):
    """Invalid user configuration; message never contains raw secret values."""


class ProtocolError(ValueError):
    """Untrusted server returned an unusable or invalid answer (fixed category message only)."""


@dataclass(frozen=True)
class LineSpec:
    address: str
    name: str
    key: str
    line_id: str = ""


@dataclass(frozen=True)
class ServerTarget:
    scheme: str
    host: str
    port: int
    path_query: str
    token: str


@dataclass(frozen=True)
class StreamSpec:
    stream_id: str
    name: str
    urls: tuple[str, ...]
    password: str


@dataclass(frozen=True)
class Settings:
    lines: tuple[LineSpec, ...]
    duplicates: tuple[str, ...]
    server: ServerTarget | None
    fixed_stream: StreamSpec | None
    state_dir: str


@dataclass
class LineStatus:
    ready: bool = False
    device: str | None = None
    ifindex: int | None = None
    table: int | None = None
    reason: str = "missing"
    generation: int = 0
    dirty: bool = False
    settle_until: float = 0.0


@dataclass
class StreamState:
    spec: StreamSpec
    active_url: str | None = None
    probing: bool = False
    last_probe: float = 0.0
    probe_backoff: float = RELAY_RESTART_BACKOFF_S
    unconnected_since: float | None = None
    failover_backoff: float = URL_REPROBE_AFTER_S


@dataclass
class RelayProc:
    line: LineSpec
    stream_id: str
    url: str
    password: str
    generation: int
    proc: subprocess.Popen[bytes]
    stderr: IO[bytes]
    state: str = "connecting"
    password_refused: bool = False
    needs_restart: bool = False
    buf: bytearray = field(default_factory=bytearray)


@dataclass(frozen=True)
class NetlinkEvent:
    kind: str
    address: str | None = None
    ifindex: int | None = None
    table: int | None = None
    prefix: ipaddress.IPv4Network | None = None


def say(message: str) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"{stamp} lend: {message}", flush=True)


def has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def is_utf8_encodable(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def parse_ipv4_token(token: str) -> ipaddress.IPv4Address | None:
    if not IPV4_RE.fullmatch(token):
        return None
    parts = [str(int(part, 10)) for part in token.split(".")]
    return ipaddress.IPv4Address(".".join(parts))


def is_usable_line_ipv4(ip: ipaddress.IPv4Address) -> bool:
    return not (
        ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_reserved or str(ip) == "255.255.255.255"
    )


def is_private_ipv4(ip: ipaddress.IPv4Address) -> bool:
    """RFC 1918 private IPv4 ranges only (10/8, 172.16/12, 192.168/16)."""
    first, second = ip.packed[0], ip.packed[1]
    return first == 10 or (first == 172 and 16 <= second <= 31) or (first == 192 and second == 168)


def parse_private_ws_url(raw: str) -> str | None:
    match = PRIVATE_WS_RE.fullmatch(raw)
    if not match:
        return None
    try:
        ip = ipaddress.IPv4Address(match.group(1))
    except ValueError:
        return None
    port = int(match.group(2))
    if not (1 <= port <= 65535) or not is_private_ipv4(ip):
        return None
    return f"ws://{ip}:{port}"


def validate_server_ws_url(raw: str) -> str | None:
    """Validate a server-supplied WebSocket URL; return normalized private IPv4 ws:// URL or None if unsuitable."""
    if not raw or len(raw) > 2048 or has_control_chars(raw) or any(ch.isspace() for ch in raw):
        raise ProtocolError("invalid-answer")
    if not is_utf8_encodable(raw):
        raise ProtocolError("invalid-answer")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        raise ProtocolError("invalid-answer")
    try:
        port = parsed.port
    except ValueError as err:
        raise ProtocolError("invalid-answer") from err
    if port is None or not (1 <= port <= 65535):
        raise ProtocolError("invalid-answer")
    return parse_private_ws_url(raw)


def _parse_raw_line_entries(stripped: str) -> tuple[list[tuple[str, str]], set[str]]:
    raw_entries: list[tuple[str, str]] = []
    taken_names: set[str] = set()
    for chunk in stripped.split(","):
        expect = "addr"
        for token in chunk.split():
            parsed_ip = parse_ipv4_token(token)
            if parsed_ip is not None:
                if len(raw_entries) >= MAX_RAW_LINE_ENTRIES:
                    raise ConfigError(f"LEND_ADDRESSES can have at most {MAX_LINES} lines")
                if not is_usable_line_ipv4(parsed_ip):
                    raise ConfigError(f"entry {len(raw_entries) + 1} in LEND_ADDRESSES is not a usable IPv4 address")
                raw_entries.append((str(parsed_ip), ""))
                expect = "name"
                continue
            if expect == "addr":
                raise ConfigError(f"entry {len(raw_entries) + 1} in LEND_ADDRESSES has to start with an IPv4 address")
            if expect == "none":
                raise ConfigError(f"entry {len(raw_entries)} in LEND_ADDRESSES has to look like: address name")
            if not (NAME_RE.fullmatch(token) and re.search("[A-Za-z]", token)):
                raise ConfigError(
                    f"the name of entry {len(raw_entries)} in LEND_ADDRESSES has to have 1 to 32 letters,"
                    " digits, dots, underscores or hyphens, at least one of them a letter"
                )
            lowered = token.lower()
            if lowered in taken_names:
                raise ConfigError(
                    f"the name of entry {len(raw_entries)} in LEND_ADDRESSES is taken: every name only once"
                )
            taken_names.add(lowered)
            raw_entries[-1] = (raw_entries[-1][0], token)
            expect = "none"
    return raw_entries, taken_names


def parse_line_entries(raw: str) -> tuple[tuple[LineSpec, ...], tuple[str, ...]]:
    if "\n" in raw or "\r" in raw or has_control_chars(raw):
        raise ConfigError("LEND_ADDRESSES has to be on one line")
    stripped = raw.strip()
    if not stripped or stripped.lower() == "none":
        raise ConfigError("LEND_ADDRESSES needs at least one line")

    raw_entries, taken_names = _parse_raw_line_entries(stripped)
    if not raw_entries:
        raise ConfigError("LEND_ADDRESSES needs at least one line")

    deduped: list[LineSpec] = []
    duplicates: list[str] = []
    seen_addrs: set[str] = set()
    default_num = 1
    for addr, name in raw_entries:
        if addr in seen_addrs:
            duplicates.append(f"{name} ({addr})" if name else addr)
            continue
        seen_addrs.add(addr)
        if name:
            deduped.append(LineSpec(address=addr, name=name, key=f"name:{name.lower()}"))
            continue
        while f"line-{default_num}" in taken_names:
            default_num += 1
        auto_name = f"line-{default_num}"
        taken_names.add(auto_name)
        default_num += 1
        deduped.append(LineSpec(address=addr, name=auto_name, key=f"addr:{addr}"))

    if len(deduped) > MAX_LINES:
        raise ConfigError(f"LEND_ADDRESSES can have at most {MAX_LINES} lines")
    return tuple(deduped), tuple(duplicates)


def parse_server_url(raw: str) -> tuple[str, str, int, str]:
    if not raw or has_control_chars(raw) or any(ch.isspace() for ch in raw):
        raise ConfigError("LEND_URL can't contain spaces or control characters")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("https", "http"):
        raise ConfigError("LEND_URL has to use https:// (http:// is only allowed for localhost)")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError("LEND_URL can't contain a username or password")
    if parsed.fragment:
        raise ConfigError("LEND_URL can't contain a fragment")
    host = parsed.hostname
    if not host:
        raise ConfigError("LEND_URL has to look like https://host/path")
    if parsed.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1"):
        raise ConfigError("LEND_URL has to use https:// (http:// is only allowed for localhost)")
    if re.fullmatch(r"[0-9.]+", host) and parse_ipv4_token(host) is None:
        raise ConfigError("the host in LEND_URL is not an IPv4 address")
    try:
        port = parsed.port
    except ValueError as err:
        raise ConfigError("the port in LEND_URL has to be between 1 and 65535") from err
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    elif not (1 <= port <= 65535):
        raise ConfigError("the port in LEND_URL has to be between 1 and 65535")
    path = parsed.path or "/"
    path_query = f"{path}?{parsed.query}" if parsed.query else path
    return parsed.scheme, host, port, path_query


def parse_fixed_stream_url(raw: str) -> str:
    if not raw or has_control_chars(raw) or any(ch.isspace() for ch in raw):
        raise ConfigError("LEND_STREAM_URL can't contain spaces or control characters")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme != "ws":
        raise ConfigError("LEND_STREAM_URL has to look like ws://host:port")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ConfigError("LEND_STREAM_URL has to look like ws://host:port")
    if parsed.path not in ("", "/"):
        raise ConfigError("LEND_STREAM_URL has to look like ws://host:port")
    host = parsed.hostname
    if not host or not HOST_RE.fullmatch(host):
        raise ConfigError("LEND_STREAM_URL has to look like ws://host:port")
    if re.fullmatch(r"[0-9.]+", host):
        ip = parse_ipv4_token(host)
        if ip is None or ip.is_unspecified or ip.is_multicast or str(ip) == "255.255.255.255":
            raise ConfigError("the host in LEND_STREAM_URL is not a usable IPv4 address")
        host = str(ip)
    try:
        port = parsed.port
    except ValueError as err:
        raise ConfigError("the port in LEND_STREAM_URL has to be between 1 and 65535") from err
    if port is None or not (1 <= port <= 65535):
        raise ConfigError("the port in LEND_STREAM_URL has to be between 1 and 65535")
    return f"ws://{host}:{port}"


def parse_settings(env: dict[str, str] | os._Environ[str]) -> Settings:
    lines, duplicates = parse_line_entries(env.get("LEND_ADDRESSES", ""))
    lend_url = env.get("LEND_URL", "")
    lend_token = env.get("LEND_TOKEN", "")
    stream_url = env.get("LEND_STREAM_URL", "")
    stream_password = env.get("LEND_PASSWORD", "")
    state_dir = env.get("LEND_STATE_DIR", "") or DEFAULT_STATE_DIR

    if lend_url and stream_url:
        raise ConfigError("set either LEND_URL or LEND_STREAM_URL, not both")
    if not lend_url and not stream_url:
        raise ConfigError("set either LEND_URL or LEND_STREAM_URL")

    server: ServerTarget | None = None
    fixed_stream: StreamSpec | None = None
    if lend_url:
        scheme, host, port, path_query = parse_server_url(lend_url)
        if not lend_token:
            raise ConfigError("LEND_URL needs a LEND_TOKEN")
        if not TOKEN_RE.fullmatch(lend_token):
            raise ConfigError("LEND_TOKEN can't contain spaces or control characters")
        server = ServerTarget(scheme=scheme, host=host, port=port, path_query=path_query, token=lend_token)
    else:
        normalized_url = parse_fixed_stream_url(stream_url)
        if not stream_password:
            raise ConfigError("LEND_STREAM_URL needs a LEND_PASSWORD")
        if len(stream_password) > 256 or has_control_chars(stream_password) or not is_utf8_encodable(stream_password):
            raise ConfigError("LEND_PASSWORD has to be 1 to 256 characters without control characters")
        fixed_stream = StreamSpec(stream_id="fixed", name="fixed", urls=(normalized_url,), password=stream_password)

    if has_control_chars(state_dir):
        raise ConfigError("LEND_STATE_DIR can't contain control characters")

    return Settings(
        lines=lines,
        duplicates=duplicates,
        server=server,
        fixed_stream=fixed_stream,
        state_dir=state_dir,
    )


def _lock_state_dir(folder: Path) -> int:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(folder / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as err:
        raise ConfigError(
            f"cannot lock state directory {folder} (mount a writable lend-state volume): {err.strerror}"
        ) from err
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as err:
        os.close(fd)
        if err.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            raise ConfigError(
                f"state directory {folder} is already locked by another lend instance"
                " (use a separate volume per installation)"
            ) from err
        raise ConfigError(f"cannot lock state directory {folder}: {err.strerror}") from err
    return fd


def _load_saved_ids(ids_path: Path) -> dict[str, str]:
    saved: dict[str, str] = {}
    if not ids_path.exists():
        return saved
    try:
        raw_doc = json.loads(ids_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ConfigError(f"cannot read saved line IDs from {ids_path}: {err}") from err
    if not isinstance(raw_doc, dict) or not isinstance(raw_doc.get("ids"), dict):
        raise ConfigError(f"saved line IDs file {ids_path} is invalid")
    seen_uuids: set[str] = set()
    for key, val in raw_doc["ids"].items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise ConfigError(f"saved line IDs file {ids_path} is invalid")
        try:
            normalized = str(uuid.UUID(val))
        except ValueError as err:
            raise ConfigError(f"saved line IDs file {ids_path} has a non-UUID entry") from err
        if normalized in seen_uuids:
            raise ConfigError(f"saved line IDs file {ids_path} has a duplicate UUID")
        seen_uuids.add(normalized)
        saved[key] = normalized
    return saved


def _write_saved_ids(folder: Path, ids_path: Path, saved: dict[str, str]) -> None:
    payload = (json.dumps({"version": 1, "ids": saved}, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path = folder / f".ids.json.{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, ids_path)
    except OSError as err:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise ConfigError(
            f"cannot write line IDs to {ids_path} (mount a writable lend-state volume): {err.strerror}"
        ) from err


def resolve_line_ids(lines: tuple[LineSpec, ...], state_dir: str) -> tuple[tuple[LineSpec, ...], int]:
    folder = Path(state_dir)
    lock_fd = _lock_state_dir(folder)
    try:
        ids_path = folder / "ids.json"
        saved = _load_saved_ids(ids_path)
        used = set(saved.values())
        changed = not ids_path.exists()
        resolved: list[LineSpec] = []
        for line in lines:
            line_uuid = saved.get(line.key)
            if line_uuid is None:
                line_uuid = str(uuid.uuid4())
                while line_uuid in used:
                    line_uuid = str(uuid.uuid4())
                saved[line.key] = line_uuid
                used.add(line_uuid)
                changed = True
            resolved.append(dataclasses.replace(line, line_id=line_uuid))
        if changed:
            _write_saved_ids(folder, ids_path, saved)
        return tuple(resolved), lock_fd
    except Exception:
        with contextlib.suppress(OSError):
            os.close(lock_fd)
        raise


def _extract_private_urls(raw_urls: Any) -> tuple[str, ...]:
    if not isinstance(raw_urls, list) or not (1 <= len(raw_urls) <= MAX_RAW_URLS):
        raise ProtocolError("invalid-answer")
    usable: list[str] = []
    for raw_url in raw_urls:
        if not isinstance(raw_url, str):
            raise ProtocolError("invalid-answer")
        normalized = validate_server_ws_url(raw_url)
        if normalized is not None and normalized not in usable and len(usable) < MAX_URLS_PER_STREAM:
            usable.append(normalized)
    return tuple(usable)


def _parse_stream_entry(item: Any, seen_ids: set[str]) -> tuple[str, StreamSpec | None]:
    if not isinstance(item, dict):
        raise ProtocolError("invalid-answer")
    raw_id = item.get("id")
    if not isinstance(raw_id, str):
        raise ProtocolError("invalid-answer")
    try:
        stream_id = str(uuid.UUID(raw_id))
    except ValueError as err:
        raise ProtocolError("invalid-answer") from err
    if stream_id in seen_ids:
        raise ProtocolError("invalid-answer")
    seen_ids.add(stream_id)

    raw_name = item.get("name", "")
    if (
        not isinstance(raw_name, str)
        or len(raw_name) > 64
        or has_control_chars(raw_name)
        or not is_utf8_encodable(raw_name)
    ):
        raise ProtocolError("invalid-answer")

    raw_password = item.get("password")
    if (
        not isinstance(raw_password, str)
        or not (1 <= len(raw_password) <= 256)
        or has_control_chars(raw_password)
        or not is_utf8_encodable(raw_password)
    ):
        raise ProtocolError("invalid-answer")

    usable_urls = _extract_private_urls(item.get("urls"))
    if not usable_urls:
        return stream_id, None
    return stream_id, StreamSpec(stream_id=stream_id, name=raw_name, urls=usable_urls, password=raw_password)


def parse_server_response(raw_bytes: bytes) -> tuple[tuple[StreamSpec, ...], frozenset[str]]:
    """Validate an entire untrusted server JSON snapshot before applying.

    Returns (usable_streams, skipped_stream_ids_without_private_url).
    """
    if len(raw_bytes) > MAX_RESPONSE_BYTES:
        raise ProtocolError("oversized")
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as err:
        raise ProtocolError("invalid-json") from err
    if not isinstance(doc, dict):
        raise ProtocolError("invalid-answer")
    raw_to = doc.get("to")
    if not isinstance(raw_to, list) or len(raw_to) > MAX_RAW_STREAMS:
        raise ProtocolError("invalid-answer")

    seen_ids: set[str] = set()
    streams: list[StreamSpec] = []
    skipped_ids: set[str] = set()
    for item in raw_to:
        stream_id, spec = _parse_stream_entry(item, seen_ids)
        if spec is None:
            skipped_ids.add(stream_id)
        elif len(streams) < MAX_STREAMS:
            streams.append(spec)
    return tuple(streams), frozenset(skipped_ids)


def _close_conn(conn: http.client.HTTPConnection) -> None:
    with contextlib.suppress(OSError):
        sock = conn.sock
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        conn.close()


class ServerClient:
    """Strict, no-redirect, hard-deadline and bounded-size HTTP/HTTPS client."""

    def __init__(self, target: ServerTarget, timeout: float = HTTP_TIMEOUT_S) -> None:
        self.target = target
        self.timeout = timeout
        self._lock = threading.Lock()
        self._aborted = False
        self._active: tuple[list[http.client.HTTPConnection | None], threading.Event, threading.Event] | None = None
        self._ssl_ctx = ssl.create_default_context() if target.scheme == "https" else None

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            active = self._active
        if active is not None:
            conn_box, cancelled, done = active
            cancelled.set()
            with self._lock:
                conn = conn_box[0]
            if conn is not None:
                _close_conn(conn)
            done.set()

    def _read_bounded_body(
        self,
        conn: http.client.HTTPConnection,
        response: http.client.HTTPResponse,
        deadline: float,
        cancelled: threading.Event,
    ) -> bytes:
        raw_cl = response.getheader("Content-Length")
        if raw_cl is not None:
            try:
                content_length = int(raw_cl.strip())
            except ValueError as err:
                raise ProtocolError("invalid-headers") from err
            if content_length < 0 or content_length > MAX_RESPONSE_BYTES:
                raise ProtocolError("oversized")
        chunks: list[bytes] = []
        total = 0
        while True:
            if cancelled.is_set():
                raise TimeoutError("request cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("request timed out")
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            try:
                chunk = response.read1(4096)
            except http.client.IncompleteRead as err:
                raise ProtocolError("incomplete") from err
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise ProtocolError("oversized")
            chunks.append(chunk)
        if (response.length is not None and response.length > 0) or (response.chunked and not response.isclosed()):
            raise ProtocolError("incomplete")
        return b"".join(chunks)

    def _open_conn(self, timeout: float) -> http.client.HTTPConnection:
        if self.target.scheme == "https":
            return http.client.HTTPSConnection(
                self.target.host, self.target.port, timeout=timeout, context=self._ssl_ctx
            )
        return http.client.HTTPConnection(self.target.host, self.target.port, timeout=timeout)

    def _run_post(
        self,
        body: bytes,
        deadline: float,
        conn_box: list[http.client.HTTPConnection | None],
        cancelled: threading.Event,
    ) -> tuple[int, bytes]:
        conn = self._open_conn(max(0.01, deadline - time.monotonic()))
        with self._lock:
            conn_box[0] = conn
        try:
            if cancelled.is_set():
                raise TimeoutError("request cancelled")
            headers = {
                "Authorization": f"Bearer {self.target.token}",
                "Content-Type": "application/json",
                "User-Agent": "stream-forwarder-lend",
                "Connection": "close",
            }
            conn.request("POST", self.target.path_query, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                return response.status, b""
            return response.status, self._read_bounded_body(conn, response, deadline, cancelled)
        finally:
            with self._lock:
                conn_box[0] = None
            _close_conn(conn)

    def post(self, payload: dict[str, Any]) -> tuple[int, bytes]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        deadline = time.monotonic() + self.timeout
        conn_box: list[http.client.HTTPConnection | None] = [None]
        cancelled = threading.Event()
        done = threading.Event()
        result: list[tuple[int, bytes]] = []
        error: list[BaseException] = []

        with self._lock:
            if self._aborted:
                raise OSError("aborted")
            self._active = (conn_box, cancelled, done)

        def worker() -> None:
            try:
                result.append(self._run_post(body, deadline, conn_box, cancelled))
            except BaseException as err:
                error.append(err)
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        try:
            finished = done.wait(timeout=max(0.0, deadline - time.monotonic()))
            if not finished or cancelled.is_set():
                cancelled.set()
                with self._lock:
                    conn = conn_box[0]
                    aborted = self._aborted
                if conn is not None:
                    _close_conn(conn)
                if aborted:
                    raise OSError("aborted")
                raise TimeoutError("request timed out")
            if error:
                raise error[0]
            return result[0]
        finally:
            with self._lock:
                if self._active is not None and self._active[2] is done:
                    self._active = None


def _tcp_accepts(url: str, timeout: float) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if not parsed.hostname or not parsed.port:
        return False
    try:
        with socket.create_connection((parsed.hostname, parsed.port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_first_answering_url(urls: tuple[str, ...], timeout: float = URL_PROBE_TIMEOUT_S) -> str | None:
    """Connect to every URL in parallel and return the lowest-index URL that accepts TCP."""
    if not urls:
        return None
    if len(urls) == 1:
        return urls[0] if _tcp_accepts(urls[0], timeout) else None

    results: dict[int, bool] = {}
    cond = threading.Condition()

    def check(idx: int, url: str) -> None:
        ok = _tcp_accepts(url, timeout)
        with cond:
            results[idx] = ok
            cond.notify_all()

    for idx, url in enumerate(urls):
        threading.Thread(target=check, args=(idx, url), daemon=True).start()

    deadline = time.monotonic() + timeout + 0.5
    with cond:
        while True:
            for idx, url in enumerate(urls):
                state = results.get(idx)
                if state is True:
                    return url
                if state is None:
                    break
            else:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return next((url for idx, url in enumerate(urls) if results.get(idx) is True), None)
            cond.wait(timeout=remaining)


def open_netlink_socket() -> socket.socket | None:
    try:
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE)
        sock.bind((0, RTMGRP_LINK | RTMGRP_IPV4_IFADDR | RTMGRP_IPV4_ROUTE | RTMGRP_IPV4_RULE))
        sock.setblocking(False)
        return sock
    except OSError:
        return None


def _parse_rtattrs(payload: bytes, start: int) -> dict[int, bytes]:
    attrs: dict[int, bytes] = {}
    offset = start
    end = len(payload)
    while offset + 4 <= end:
        rta_len, rta_type = struct.unpack_from("=HH", payload, offset)
        if rta_len < 4 or offset + rta_len > end:
            break
        attrs[rta_type] = payload[offset + 4 : offset + rta_len]
        offset += (rta_len + 3) & ~3
    return attrs


def _parse_addr_event(nlmsg_type: int, payload: bytes) -> list[NetlinkEvent]:
    if len(payload) < 8 or payload[0] != socket.AF_INET:
        return []
    ifa_index = struct.unpack_from("=I", payload, 4)[0]
    attrs = _parse_rtattrs(payload, 8)
    kind = "addr_del" if nlmsg_type == RTM_DELADDR else "addr_new"
    addrs = {
        socket.inet_ntoa(attrs[key][:4]) for key in (IFA_LOCAL, IFA_ADDRESS) if key in attrs and len(attrs[key]) >= 4
    }
    if not addrs:
        return [NetlinkEvent(kind, ifindex=ifa_index)]
    return [NetlinkEvent(kind, address=addr, ifindex=ifa_index) for addr in addrs]


def _parse_route_event(payload: bytes) -> list[NetlinkEvent]:
    if len(payload) < 12:
        return []
    family, dst_len, _src_len, _tos, rtm_table, _proto, _scope, rtm_type, rtm_flags = struct.unpack_from(
        "=BBBBBBBBI", payload, 0
    )
    if family != socket.AF_INET or (rtm_flags & RTM_F_CLONED):
        return []
    attrs = _parse_rtattrs(payload, 12)
    table = struct.unpack_from("=I", attrs[RTA_TABLE], 0)[0] if len(attrs.get(RTA_TABLE, b"")) >= 4 else rtm_table
    if table == RT_TABLE_LOCAL or rtm_type not in RELEVANT_ROUTE_TYPES:
        return []
    oif = struct.unpack_from("=I", attrs[RTA_OIF], 0)[0] if len(attrs.get(RTA_OIF, b"")) >= 4 else None
    prefix: ipaddress.IPv4Network | None = None
    if dst_len == 0:
        prefix = ipaddress.IPv4Network("0.0.0.0/0")
    elif dst_len <= 32 and len(attrs.get(RTA_DST, b"")) >= 4:
        prefix = ipaddress.IPv4Network((socket.inet_ntoa(attrs[RTA_DST][:4]), dst_len), strict=False)
    return [NetlinkEvent("route", ifindex=oif, table=table, prefix=prefix)]


def _parse_rule_event(payload: bytes) -> list[NetlinkEvent]:
    if len(payload) < 12:
        return []
    family, _dst_len, src_len, _tos, rtm_table, _r1, _r2, _action, _flags = struct.unpack_from("=BBBBBBBBI", payload, 0)
    if family != socket.AF_INET:
        return []
    attrs = _parse_rtattrs(payload, 12)
    raw_iif = attrs.get(FRA_IIFNAME, b"").rstrip(b"\x00")
    if raw_iif and raw_iif != b"lo":
        return []
    table = (
        struct.unpack_from("=I", attrs[FRA_TABLE], 0)[0] if len(attrs.get(FRA_TABLE, b"")) >= 4 else (rtm_table or None)
    )
    prefix: ipaddress.IPv4Network | None = None
    if src_len == 0:
        prefix = ipaddress.IPv4Network("0.0.0.0/0")
    elif src_len <= 32 and len(attrs.get(FRA_SRC, b"")) >= 4:
        prefix = ipaddress.IPv4Network((socket.inet_ntoa(attrs[FRA_SRC][:4]), src_len), strict=False)
    return [NetlinkEvent("rule", table=table, prefix=prefix)]


def parse_netlink_events(data: bytes) -> list[NetlinkEvent]:
    """Parse IPv4 address, link, route and policy-rule events from a raw rtnetlink datagram."""
    events: list[NetlinkEvent] = []
    offset = 0
    total = len(data)
    while offset + 16 <= total:
        nlmsg_len, nlmsg_type, _flags, _seq, _pid = struct.unpack_from("=IHHII", data, offset)
        if nlmsg_len < 16 or offset + nlmsg_len > total:
            break
        payload = data[offset + 16 : offset + nlmsg_len]
        if nlmsg_type in (RTM_DELADDR, RTM_NEWADDR):
            events.extend(_parse_addr_event(nlmsg_type, payload))
        elif nlmsg_type in (RTM_NEWLINK, RTM_DELLINK) and len(payload) >= 16:
            _family, _pad, _type, ifi_index, ifi_flags, _change = struct.unpack_from("=BBHiII", payload, 0)
            down = nlmsg_type == RTM_DELLINK or not (ifi_flags & IFF_UP) or not (ifi_flags & IFF_LOWER_UP)
            events.append(NetlinkEvent("link_down" if down else "link_up", ifindex=ifi_index))
        elif nlmsg_type in (RTM_NEWROUTE, RTM_DELROUTE):
            events.extend(_parse_route_event(payload))
        elif nlmsg_type in (RTM_NEWRULE, RTM_DELRULE):
            events.extend(_parse_rule_event(payload))
        offset += (nlmsg_len + 3) & ~3
    return events


def _parse_table_id(raw: Any) -> int | None:
    if raw is None:
        return RT_TABLE_MAIN
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        named = {"main": RT_TABLE_MAIN, "default": RT_TABLE_DEFAULT, "local": RT_TABLE_LOCAL}
        if raw in named:
            return named[raw]
        if raw.isdigit():
            return int(raw)
    return None


class NetworkProbe:
    """Queries live IPv4 addresses, carrier, policy rules and routes via iproute2 (unprivileged)."""

    def __init__(self, ip_bin: str | None = None, probe_dst: str = DEFAULT_ROUTE_PROBE_IP) -> None:
        self.ip_bin = ip_bin or shutil.which("ip") or "/usr/sbin/ip"
        self.probe_dst = probe_dst

    def _run_ip_json(self, args: list[str]) -> list[dict[str, Any]] | None:
        try:
            done = subprocess.run(  # noqa: S603
                [self.ip_bin, "-4", "-j", *args],
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0 or not done.stdout.strip():
            return None
        try:
            parsed = json.loads(done.stdout)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None

    def up_ipv4_addresses(self) -> tuple[dict[str, str], dict[str, int]]:
        """Return ({ipv4: dev_name}, {dev_name: ifindex}) for UP, carrier-present non-loopback interfaces."""
        data = self._run_ip_json(["addr", "show", "up"])
        addrs: dict[str, str] = {}
        ifindexes: dict[str, int] = {}
        if not data:
            return addrs, ifindexes
        for iface in data:
            dev = iface.get("ifname")
            ifindex = iface.get("ifindex")
            flags = iface.get("flags") or []
            if not isinstance(dev, str) or dev == "lo" or not isinstance(ifindex, int):
                continue
            if "UP" not in flags or "LOWER_UP" not in flags or "NO-CARRIER" in flags:
                continue
            for info in iface.get("addr_info") or []:
                local = info.get("local")
                if info.get("family") == "inet" and isinstance(local, str):
                    addrs.setdefault(local, dev)
                    ifindexes[dev] = ifindex
        return addrs, ifindexes

    def route_info(self, source_ip: str, dest_ip: str | None = None) -> tuple[str | None, int | None]:
        """Return (outgoing_device, table_id) for (source_ip -> dest_ip), or (None, None) if unreachable."""
        data = self._run_ip_json(["-N", "route", "get", dest_ip or self.probe_dst, "from", source_ip])
        if not data or not isinstance(data[0], dict):
            return None, None
        dev = data[0].get("dev")
        if not isinstance(dev, str):
            return None, None
        return dev, _parse_table_id(data[0].get("table"))

    def route_device(self, source_ip: str, dest_ip: str | None = None) -> str | None:
        return self.route_info(source_ip, dest_ip)[0]

    def rules(self) -> list[dict[str, Any]] | None:
        return self._run_ip_json(["rule", "list"])

    def table_routes(self, table: str) -> list[dict[str, Any]] | None:
        return self._run_ip_json(["route", "show", "table", table])


def _rule_matches_source(rule: dict[str, Any], line_ip: ipaddress.IPv4Address) -> tuple[bool, bool]:
    """Return (matches, is_specific) for an ip -4 -j rule entry."""
    if any(key in rule for key in ("iif", "oif", "fwmark", "dst", "ipproto", "sport", "dport")):
        return False, False
    src = rule.get("src")
    if src in (None, "all"):
        return True, False
    if not isinstance(src, str):
        return False, False
    srclen = rule.get("srclen", 32)
    try:
        net = ipaddress.IPv4Network(f"{src}/{srclen}", strict=False)
    except ValueError:
        return False, False
    return (line_ip in net), True


def _table_has_reject_default(probe: NetworkProbe, table: str) -> bool:
    routes = probe.table_routes(table) or []
    return any(r.get("dst") == "default" and r.get("type") in REJECT_ACTIONS for r in routes)


def check_line_fallbacks(lines: tuple[LineSpec, ...], probe: NetworkProbe) -> list[str]:
    """Warn about configured lines present on this host that would fall through to another interface without a route."""
    rules = probe.rules()
    if not rules:
        return []
    main_routes = probe.table_routes("main") or []
    main_default_devs = {r["dev"] for r in main_routes if r.get("dst") == "default" and isinstance(r.get("dev"), str)}
    if not main_default_devs:
        return []
    addrs, _ = probe.up_ipv4_addresses()
    warnings: list[str] = []
    for line in lines:
        line_ip = ipaddress.IPv4Address(line.address)
        line_dev = addrs.get(line.address)
        has_specific_rule = any(_rule_matches_source(r, line_ip) == (True, True) for r in rules)
        if line_dev is None and not has_specific_rule:
            continue
        warning = _check_one_line_fallback(line, line_ip, line_dev, rules, main_default_devs, probe)
        if warning is not None:
            warnings.append(warning)
    return warnings


def _check_one_line_fallback(
    line: LineSpec,
    line_ip: ipaddress.IPv4Address,
    line_dev: str | None,
    rules: list[dict[str, Any]],
    main_default_devs: set[str],
    probe: NetworkProbe,
) -> str | None:
    first_table: str | None = None
    for rule in rules:
        matches, _ = _rule_matches_source(rule, line_ip)
        if not matches:
            continue
        table = rule.get("table")
        if table in ("local", "255"):
            continue
        if rule.get("action") in REJECT_ACTIONS:
            return None
        if isinstance(table, str) and table not in ("main", "default", "254", "253"):
            if first_table is None:
                first_table = table
            if _table_has_reject_default(probe, table):
                return None
            continue
        if table in ("main", "254"):
            other_devs = sorted(d for d in main_default_devs if d != line_dev)
            if not other_devs:
                return None
            via = ", ".join(other_devs)
            if first_table is not None:
                return (
                    f"warning: line {line.name} ({line.address}) has no unreachable fallback route in table"
                    f" {first_table}; without its route traffic can fall through via {via}"
                )
            return (
                f"warning: line {line.name} ({line.address}) has no policy routing fallback before table main;"
                f" without its route traffic can fall through via {via}"
            )
    return None


class Supervisor:
    """Manages host line readiness, server polling, URL selection and moblink-relay processes."""

    def __init__(
        self,
        settings: Settings,
        *,
        relay_bin: str | None = None,
        net_probe: NetworkProbe | None = None,
        poll_interval: float = POLL_INTERVAL_S,
        auth_backoff: float = AUTH_BACKOFF_S,
        net_poll_interval: float = NET_POLL_INTERVAL_S,
        http_timeout: float = HTTP_TIMEOUT_S,
        burst_coalesce: float = BURST_COALESCE_S,
        url_reprobe_after: float = URL_REPROBE_AFTER_S,
        url_reprobe_max: float = URL_REPROBE_MAX_S,
        probe_fn: Any = None,
    ) -> None:
        self.settings = settings
        self.relay_bin = relay_bin or shutil.which("moblink-relay") or "/usr/local/bin/moblink-relay"
        self.net_probe = net_probe or NetworkProbe()
        self.poll_interval = poll_interval
        self.auth_backoff = auth_backoff
        self.net_poll_interval = net_poll_interval
        self.burst_coalesce = burst_coalesce
        self.url_reprobe_after = url_reprobe_after
        self.url_reprobe_max = url_reprobe_max
        self.probe_fn = probe_fn or probe_first_answering_url

        self.lines: tuple[LineSpec, ...] = settings.lines
        self.line_status: dict[str, LineStatus] = {line.address: LineStatus() for line in self.lines}
        self.streams: dict[str, StreamState] = {}
        self.observed_dests: dict[str, str] = {}
        self.blocked_pairs: set[tuple[str, str]] = set()
        self.relays: dict[tuple[str, str], RelayProc] = {}
        self.restart_after: dict[tuple[str, str], float] = {}

        self.client = ServerClient(settings.server, timeout=http_timeout) if settings.server else None
        self.auth_refused = False
        self.last_server_error = ""
        self.poll_in_flight = False
        self.poll_seq = 0
        self.poll_started_at = 0.0
        self.next_poll_at = 0.0
        self.next_net_check_at = 0.0
        self.stop_requested = False

        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        os.set_blocking(self.wake_w, False)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.wake_r, selectors.EVENT_READ, ("wake", None))
        self.netlink_sock = open_netlink_socket()
        if self.netlink_sock is not None:
            self.selector.register(self.netlink_sock, selectors.EVENT_READ, ("netlink", None))

        if settings.fixed_stream is not None:
            self.streams[settings.fixed_stream.stream_id] = StreamState(
                spec=settings.fixed_stream,
                active_url=settings.fixed_stream.urls[0],
                failover_backoff=url_reprobe_after,
            )

    def wake(self) -> None:
        with contextlib.suppress(OSError):
            os.write(self.wake_w, b"x")

    def request_stop(self) -> None:
        self.stop_requested = True
        if self.client is not None:
            self.client.abort()
        self.wake()

    def _drain_wake(self) -> None:
        while True:
            try:
                if not os.read(self.wake_r, 1024):
                    break
            except OSError:
                break

    def _mark_line_dirty(self, addr: str, now: float) -> None:
        st = self.line_status[addr]
        st.dirty = True
        st.settle_until = max(st.settle_until, now + self.burst_coalesce)
        self.next_net_check_at = 0.0

    def _affected_lines(self, ev: NetlinkEvent) -> tuple[list[str], bool]:
        """Return (addresses_to_invalidate, should_refresh_now) for one netlink event."""
        hit: list[str] = []
        refresh = False
        if ev.kind == "unclear":
            hit, refresh = [line.address for line in self.lines], True
        elif ev.kind == "addr_del":
            if ev.address is not None:
                if ev.address in self.line_status:
                    hit, refresh = [ev.address], True
            else:
                by_idx = [a for a, st in self.line_status.items() if st.ifindex == ev.ifindex]
                hit, refresh = (by_idx or [line.address for line in self.lines]), True
        elif ev.kind == "addr_new":
            refresh = ev.address in self.line_status
        elif ev.kind == "link_down":
            hit = [a for a, st in self.line_status.items() if st.ifindex is not None and st.ifindex == ev.ifindex]
            refresh = bool(hit)
        elif ev.kind == "link_up":
            refresh = any(not st.ready for st in self.line_status.values())
        elif ev.kind == "route":
            hit, refresh = self._route_affected_lines(ev)
        elif ev.kind == "rule":
            hit, refresh = self._rule_affected_lines(ev)
        return hit, refresh

    def _route_affected_lines(self, ev: NetlinkEvent) -> tuple[list[str], bool]:
        targets = [ipaddress.IPv4Address(self.net_probe.probe_dst)]
        targets.extend(ipaddress.IPv4Address(dest) for dest in self.observed_dests.values())
        prefix_relevant = ev.prefix is None or ev.prefix.prefixlen == 0 or any(t in ev.prefix for t in targets)
        hit: list[str] = []
        refresh = False
        for line in self.lines:
            st = self.line_status[line.address]
            if ev.ifindex is not None and st.ifindex is not None and ev.ifindex == st.ifindex:
                hit.append(line.address)
                refresh = True
            elif prefix_relevant and (st.table is None or ev.table == st.table):
                if st.ready:
                    hit.append(line.address)
                refresh = True
        return hit, refresh

    def _rule_affected_lines(self, ev: NetlinkEvent) -> tuple[list[str], bool]:
        hit: list[str] = []
        for line in self.lines:
            if ev.prefix is None or ev.prefix.prefixlen == 0 or ipaddress.IPv4Address(line.address) in ev.prefix:
                hit.append(line.address)
        return hit, bool(hit)

    def _apply_netlink_events(self, events: list[NetlinkEvent], now: float) -> None:
        for ev in events:
            affected, should_refresh = self._affected_lines(ev)
            for addr in affected:
                self._mark_line_dirty(addr, now)
            if should_refresh:
                self.next_net_check_at = 0.0

    def _handle_netlink(self, now: float) -> None:
        if self.netlink_sock is None:
            return
        events: list[NetlinkEvent] = []
        while True:
            try:
                data = self.netlink_sock.recv(65536)
            except OSError as err:
                if err.errno == errno.ENOBUFS:
                    events.append(NetlinkEvent("unclear"))
                break
            events.extend(parse_netlink_events(data))
        if events:
            self._apply_netlink_events(events, now)

    def refresh_lines(self) -> None:
        """Single decision point for every line's readiness, generation, and per-stream route blocks."""
        addrs, ifindexes = self.net_probe.up_ipv4_addresses()
        for line in self.lines:
            st = self.line_status[line.address]
            was_ready, prev_dev, prev_reason = st.ready, st.device, st.reason
            had_bounce = st.dirty
            st.dirty = False
            dev = addrs.get(line.address)
            if dev is None:
                st.ready, st.device, st.ifindex, st.table, st.reason = False, None, None, None, "missing"
                if was_ready or prev_reason != "missing":
                    st.generation += 1
                    say(f"line {line.name} ({line.address}) is down, waiting for its address or carrier")
                continue
            ifindex = ifindexes.get(dev)
            route_dev, table_id = self.net_probe.route_info(line.address)
            if route_dev != dev:
                st.ready, st.device, st.ifindex, st.table, st.reason = False, dev, ifindex, None, "no-route"
                if was_ready or prev_reason != "no-route":
                    st.generation += 1
                    say(f"line {line.name} ({line.address}) has no route of its own, pausing")
                continue
            changed_dev = prev_dev is not None and prev_dev != dev
            if changed_dev or (was_ready and had_bounce):
                st.generation += 1
                if had_bounce and not changed_dev and any(a == line.address for a, _ in self.relays):
                    say(f"line {line.name} ({line.address}) network changed, restarting")
            st.ready, st.device, st.ifindex, st.table, st.reason = True, dev, ifindex, table_id, "ready"
            if not was_ready:
                say(f"line {line.name} ({line.address}) is ready on {dev}")
            for stream_id, dest_ip in list(self.observed_dests.items()):
                pair = (line.address, stream_id)
                if self.net_probe.route_device(line.address, dest_ip) != dev:
                    if pair not in self.blocked_pairs:
                        say(f"line {line.name} ({line.address}) route to stream {stream_id} leaves its interface")
                    self.blocked_pairs.add(pair)
                elif pair in self.blocked_pairs:
                    self.blocked_pairs.discard(pair)
                    say(f"line {line.name} ({line.address}) route to stream {stream_id} is back on {dev}")

    def _build_report_payload(self) -> dict[str, Any]:
        reported_lines: list[dict[str, Any]] = []
        for line in self.lines:
            st = self.line_status[line.address]
            to_map: dict[str, str] = {}
            if st.ready:
                for stream_id, stream in self.streams.items():
                    proc = self.relays.get((line.address, stream_id))
                    if proc is not None:
                        to_map[stream_id] = proc.state
                    elif stream.active_url is None:
                        to_map[stream_id] = "connecting"
            reported_lines.append({"id": line.line_id, "name": line.name, "to": to_map})
        return {"lines": reported_lines}

    def _start_poll(self, now: float) -> None:
        if self.client is None or self.poll_in_flight:
            return
        self.poll_in_flight = True
        self.poll_seq += 1
        seq = self.poll_seq
        self.poll_started_at = now
        payload = self._build_report_payload()
        client = self.client

        def worker() -> None:
            try:
                status, body = client.post(payload)
                self.events.put(("poll_ok", (seq, status, body)))
            except TimeoutError:
                self.events.put(("poll_err", (seq, "timeout")))
            except ProtocolError as err:
                self.events.put(("poll_err", (seq, str(err))))
            except ssl.SSLError:
                self.events.put(("poll_err", (seq, "tls")))
            except socket.gaierror:
                self.events.put(("poll_err", (seq, "dns")))
            except http.client.HTTPException:
                self.events.put(("poll_err", (seq, "http")))
            except OSError:
                self.events.put(("poll_err", (seq, "network")))
            except Exception:
                self.events.put(("poll_err", (seq, "error")))
            finally:
                self.wake()

        threading.Thread(target=worker, daemon=True).start()

    def _clear_stream_runtime(self, stream_id: str) -> None:
        self.observed_dests.pop(stream_id, None)
        self.blocked_pairs = {p for p in self.blocked_pairs if p[1] != stream_id}
        self.restart_after = {k: v for k, v in self.restart_after.items() if k[1] != stream_id}

    def _handle_poll_result(self, kind: str, data: Any, now: float) -> None:
        seq = data[0]
        if seq != self.poll_seq:
            return
        self.poll_in_flight = False
        base = self.poll_started_at or now
        interval = self.auth_backoff if self.auth_refused else self.poll_interval

        if kind == "poll_err":
            self._note_server_error(f"server request failed ({data[1]}), keeping current relays")
            self.next_poll_at = max(now, base + interval)
            return

        status, body = data[1], data[2]
        if status in (401, 403):
            if not self.auth_refused:
                say(f"server refused authorization (HTTP {status}), stopping all relays")
            self.auth_refused = True
            self.last_server_error = ""
            self.streams.clear()
            self.observed_dests.clear()
            self.blocked_pairs.clear()
            self.restart_after.clear()
            self._stop_all_relays()
            self.next_poll_at = max(now, base + self.auth_backoff)
            return

        if status != 200:
            self._note_server_error(f"server returned HTTP {status}, keeping current relays")
            self.next_poll_at = max(now, base + interval)
            return

        try:
            specs, skipped_ids = parse_server_response(body)
        except ProtocolError as err:
            self._note_server_error(f"ignoring invalid server answer ({err}), keeping current relays")
            self.next_poll_at = max(now, base + interval)
            return

        if skipped_ids & set(self.streams):
            self._note_server_error("ignoring invalid server answer (unusable-replacement), keeping current relays")
            self.next_poll_at = max(now, base + interval)
            return

        if self.auth_refused or self.last_server_error:
            say("server answered again")
        self.auth_refused = False
        self.last_server_error = ""
        if skipped_ids:
            say(f"ignored {len(skipped_ids)} stream(s) without a private IPv4 ws:// address")
        self._apply_streams(specs)
        self.next_poll_at = max(now, base + self.poll_interval)

    def _note_server_error(self, message: str) -> None:
        if message != self.last_server_error:
            say(message)
            self.last_server_error = message

    def _apply_streams(self, specs: tuple[StreamSpec, ...]) -> None:
        incoming = {spec.stream_id: spec for spec in specs}
        for gone_id in list(self.streams):
            if gone_id not in incoming:
                say(f"stream {gone_id} ended")
                del self.streams[gone_id]
                self._clear_stream_runtime(gone_id)
        for stream_id, spec in incoming.items():
            existing = self.streams.get(stream_id)
            if existing is None:
                active = spec.urls[0] if len(spec.urls) == 1 else None
                self.streams[stream_id] = StreamState(
                    spec=spec,
                    active_url=active,
                    failover_backoff=self.url_reprobe_after,
                )
                say(f"stream {stream_id} added ({len(spec.urls)} address(es))")
                continue
            url_removed = existing.active_url is not None and existing.active_url not in spec.urls
            urls_changed = existing.spec.urls != spec.urls
            pw_changed = existing.spec.password != spec.password
            existing.spec = spec
            if url_removed:
                existing.active_url = spec.urls[0] if len(spec.urls) == 1 else None
                existing.last_probe = 0.0
                existing.probe_backoff = RELAY_RESTART_BACKOFF_S
                existing.unconnected_since = None
                existing.failover_backoff = self.url_reprobe_after
                self._clear_stream_runtime(stream_id)
                say(f"stream {stream_id} moved to a new address")
            elif pw_changed:
                existing.unconnected_since = None
                existing.failover_backoff = self.url_reprobe_after
                self._clear_stream_runtime(stream_id)
                say(f"stream {stream_id} has a new password")
            elif urls_changed:
                existing.probe_backoff = RELAY_RESTART_BACKOFF_S

    def _start_url_probe(self, stream: StreamState, candidates: tuple[str, ...], now: float) -> None:
        if stream.probing or not candidates:
            return
        stream.probing = True
        stream.last_probe = now
        stream_id = stream.spec.stream_id
        all_urls = stream.spec.urls

        def worker() -> None:
            chosen = self.probe_fn(candidates)
            self.events.put(("url_probe", (stream_id, all_urls, chosen)))
            self.wake()

        threading.Thread(target=worker, daemon=True).start()

    def _handle_url_probe(self, stream_id: str, all_urls: tuple[str, ...], chosen: str | None, now: float) -> None:
        stream = self.streams.get(stream_id)
        if stream is None:
            return
        stream.probing = False
        if stream.spec.urls != all_urls:
            return
        if chosen is not None and chosen != stream.active_url:
            stream.active_url = chosen
            stream.probe_backoff = RELAY_RESTART_BACKOFF_S
            stream.unconnected_since = now
            self._clear_stream_runtime(stream_id)
            say(f"stream {stream_id} using {chosen}")
        elif stream.active_url is None:
            stream.probe_backoff = min(self.url_reprobe_max, stream.probe_backoff * 2.0)

    def _start_relay(self, line: LineSpec, stream: StreamState, generation: int) -> None:
        active_url = stream.active_url
        if active_url is None:
            return
        cmd = [
            self.relay_bin,
            f"--id={line.line_id}",
            f"--name={line.name}",
            f"--streamer-url={active_url}",
            f"--password={stream.spec.password}",
            f"--bind-address={line.address}",
            "--log-level=moblink_rust::relay=debug,moblink_relay=info",
            "--no-log-timestamps",
        ]
        try:
            proc = subprocess.Popen(  # noqa: S603
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except OSError as err:
            say(f"cannot start moblink-relay for {line.name}: {err.strerror}")
            self.restart_after[line.address, stream.spec.stream_id] = time.monotonic() + RELAY_RESTART_BACKOFF_S
            return
        stderr = proc.stderr
        if stderr is None:
            return
        os.set_blocking(stderr.fileno(), False)
        relay = RelayProc(
            line=line,
            stream_id=stream.spec.stream_id,
            url=active_url,
            password=stream.spec.password,
            generation=generation,
            proc=proc,
            stderr=stderr,
        )
        key = (line.address, stream.spec.stream_id)
        self.relays[key] = relay
        self.selector.register(stderr, selectors.EVENT_READ, ("relay", key))

    def _detach_relay(self, relay: RelayProc) -> bool:
        with contextlib.suppress(KeyError, ValueError):
            self.selector.unregister(relay.stderr)
        with contextlib.suppress(OSError):
            relay.stderr.close()
        if relay.proc.poll() is None:
            with contextlib.suppress(OSError):
                relay.proc.terminate()
            return True
        relay.proc.wait()
        return False

    def _stop_relays(self, keys: list[tuple[str, str]]) -> None:
        to_stop = [
            relay for key in keys if (relay := self.relays.pop(key, None)) is not None and self._detach_relay(relay)
        ]
        if not to_stop:
            return
        deadline = time.monotonic() + STOP_TIMEOUT_S
        remaining = to_stop
        while remaining and time.monotonic() < deadline:
            still: list[RelayProc] = []
            for relay in remaining:
                if relay.proc.poll() is None:
                    still.append(relay)
                else:
                    relay.proc.wait()
            remaining = still
            if remaining:
                time.sleep(0.05)
        for relay in remaining:
            with contextlib.suppress(OSError):
                relay.proc.kill()
            relay.proc.wait()

    def _stop_all_relays(self) -> None:
        self._stop_relays(list(self.relays))

    def _handle_relay_stderr(self, key: tuple[str, str]) -> None:
        relay = self.relays.get(key)
        if relay is None:
            return
        eof = False
        while True:
            try:
                chunk = os.read(relay.stderr.fileno(), 4096)
            except OSError as err:
                if err.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                eof = True
                break
            if not chunk:
                eof = True
                break
            relay.buf.extend(chunk)
            if len(relay.buf) > 16384:
                del relay.buf[:-4096]
        while b"\n" in relay.buf:
            idx = relay.buf.index(b"\n")
            raw_line = bytes(relay.buf[:idx]).decode("utf-8", errors="replace").strip()
            del relay.buf[: idx + 1]
            self._process_relay_log(relay, raw_line)
        if eof:
            relay.needs_restart = True

    def _check_observed_dest(self, relay: RelayProc, line: str) -> None:
        dest_match = DEST_ADDR_RE.search(line)
        if not dest_match:
            return
        dest_ip = dest_match.group(1)
        self.observed_dests[relay.stream_id] = dest_ip
        st = self.line_status[relay.line.address]
        pair = (relay.line.address, relay.stream_id)
        if st.device is not None and self.net_probe.route_device(relay.line.address, dest_ip) != st.device:
            if pair not in self.blocked_pairs:
                say(
                    f"line {relay.line.name} ({relay.line.address}) route to stream {relay.stream_id}"
                    " leaves its interface"
                )
            self.blocked_pairs.add(pair)

    def _process_relay_log(self, relay: RelayProc, line: str) -> None:
        if "Status: Connected to streamer" in line:
            if relay.state != "waits":
                say(f"{relay.line.name} -> {relay.stream_id}: logged in")
            relay.state = "waits"
            relay.password_refused = False
        elif "Status: Wrong password" in line:
            if not relay.password_refused:
                say(f"{relay.line.name} -> {relay.stream_id}: password refused")
            relay.state = "password"
            relay.password_refused = True
        elif "Status: Connecting to streamer" in line:
            if not relay.password_refused:
                relay.state = "connecting"
        elif "Message handling failed with error:" in line:
            if relay.state == "waits":
                relay.state = "connecting"
        elif "Error processing message:" in line and "Connection reset without closing handshake" not in line:
            # Released moblink-relay v1.1.0 breaks out of its reader without scheduling a reconnect on other IO errors.
            relay.needs_restart = True
            relay.state = "connecting"
        else:
            self._check_observed_dest(relay, line)

    def _reconcile_urls(self, now: float) -> None:
        for stream_id, stream in self.streams.items():
            urls = stream.spec.urls
            if len(urls) <= 1:
                stream.active_url = urls[0]
                continue
            if stream.active_url is None:
                if now - stream.last_probe >= stream.probe_backoff:
                    self._start_url_probe(stream, urls, now)
                continue
            relays_for_stream = [r for (_, sid), r in self.relays.items() if sid == stream_id]
            any_reached = any(r.state in ("waits", "password") for r in relays_for_stream)
            if any_reached or not relays_for_stream:
                stream.unconnected_since = None
                if any_reached:
                    stream.failover_backoff = self.url_reprobe_after
                continue
            if stream.unconnected_since is None:
                stream.unconnected_since = now
            elif now - stream.unconnected_since >= stream.failover_backoff and not stream.probing:
                idx = urls.index(stream.active_url) if stream.active_url in urls else -1
                rotated = urls[idx + 1 :] + urls[:idx] if idx >= 0 else urls
                stream.unconnected_since = now
                stream.failover_backoff = min(self.url_reprobe_max, stream.failover_backoff * 2.0)
                self._start_url_probe(stream, rotated, now)

    def _should_stop_relay(self, key: tuple[str, str], relay: RelayProc) -> bool:
        addr, stream_id = key
        st = self.line_status.get(addr)
        target = self.streams.get(stream_id)
        return (
            st is None
            or not st.ready
            or key in self.blocked_pairs
            or target is None
            or target.active_url is None
            or relay.url != target.active_url
            or relay.password != target.spec.password
            or relay.generation != st.generation
        )

    def reconcile(self, now: float) -> None:
        self._reconcile_urls(now)
        to_stop: list[tuple[str, str]] = []
        to_backoff: list[tuple[str, str]] = []
        for key, relay in list(self.relays.items()):
            if self._should_stop_relay(key, relay):
                to_stop.append(key)
            elif relay.proc.poll() is not None or relay.needs_restart:
                to_stop.append(key)
                to_backoff.append(key)
        if to_stop:
            self._stop_relays(to_stop)
        for key in to_backoff:
            self.restart_after[key] = now + RELAY_RESTART_BACKOFF_S

        for key in [k for k in self.restart_after if k[1] not in self.streams]:
            del self.restart_after[key]

        for line in self.lines:
            st = self.line_status[line.address]
            if not st.ready or now < st.settle_until:
                continue
            for stream_id, stream in self.streams.items():
                key = (line.address, stream_id)
                if stream.active_url is None or key in self.relays or key in self.blocked_pairs:
                    continue
                if now < self.restart_after.get(key, 0.0):
                    continue
                self.restart_after.pop(key, None)
                self._start_relay(line, stream, st.generation)

    def _drain_events(self, now: float) -> None:
        while True:
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                break
            if kind in ("poll_ok", "poll_err"):
                self._handle_poll_result(kind, data, now)
            elif kind == "url_probe":
                stream_id, urls, chosen = data
                self._handle_url_probe(stream_id, urls, chosen, now)

    def _next_timeout(self, now: float) -> float:
        deadlines = [self.next_net_check_at]
        if self.client is not None and not self.poll_in_flight:
            deadlines.append(self.next_poll_at)
        deadlines.extend(self.restart_after.values())
        deadlines.extend(st.settle_until for st in self.line_status.values() if st.settle_until > now)
        soonest = min(deadlines)
        return max(0.05, min(0.5, soonest - now))

    def run(self) -> int:
        for shown in self.settings.duplicates:
            say(f"{shown} is listed twice, going on with its first entry")
        shown_lines = ", ".join(f"{line.name} {line.address}" for line in self.lines)
        mode_desc = "server" if self.client is not None else "fixed stream"
        say(f"lending ({mode_desc}): {shown_lines}")
        try:
            while not self.stop_requested:
                now = time.monotonic()
                if now >= self.next_net_check_at:
                    self.refresh_lines()
                    self.next_net_check_at = now + self.net_poll_interval
                self._drain_events(now)
                self.reconcile(now)
                if self.client is not None and not self.poll_in_flight and now >= self.next_poll_at:
                    self._start_poll(now)
                timeout = self._next_timeout(time.monotonic())
                for key, _ in self.selector.select(timeout=timeout):
                    kind, payload = key.data
                    if kind == "wake":
                        self._drain_wake()
                    elif kind == "netlink":
                        self._handle_netlink(time.monotonic())
                    elif kind == "relay":
                        self._handle_relay_stderr(payload)
        finally:
            self._stop_all_relays()
            self.selector.close()
            if self.netlink_sock is not None:
                self.netlink_sock.close()
            os.close(self.wake_r)
            os.close(self.wake_w)
        return 0


def wait_until_stopped() -> int:
    stop = threading.Event()

    def handle_signal(_signum: int, _frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    stop.wait()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    check_only = args == ["check"]
    if args and not check_only:
        print("usage: lend.py [check]", file=sys.stderr)
        return 2
    try:
        settings = parse_settings(os.environ)
    except ConfigError as err:
        if check_only:
            print(err)
            return 1
        say(f"wrong setting, nothing is lent: {err}")
        return wait_until_stopped()
    if check_only:
        for warning in check_line_fallbacks(settings.lines, NetworkProbe()):
            print(warning, file=sys.stderr)
        return 0
    try:
        resolved_lines, lock_fd = resolve_line_ids(settings.lines, settings.state_dir)
    except ConfigError as err:
        say(f"cannot start: {err}")
        return wait_until_stopped()
    try:
        settings = dataclasses.replace(settings, lines=resolved_lines)
        supervisor = Supervisor(settings)

        def handle_signal(_signum: int, _frame: Any) -> None:
            supervisor.request_stop()

        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)
        return supervisor.run()
    finally:
        with contextlib.suppress(OSError):
            os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
