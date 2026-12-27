"""Run with python3 -m unittest. Checks lend.py settings, IDs, fallbacks, netlink, untrusted server and supervision."""

import http.server
import io
import ipaddress
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import lend

HERE = Path(__file__).resolve().parent
PYTHON = sys.executable


def run_check(**env_overrides: str) -> tuple[int, str]:
    env = {
        "PATH": os.environ["PATH"],
        "LEND_ADDRESSES": "192.0.2.10 cell-a, 192.0.2.11 cell-b",
        "LEND_URL": "https://control.example/lend",
        "LEND_TOKEN": "tok_secret_value_12345",
        **env_overrides,
    }
    done = subprocess.run(  # noqa: S603
        [PYTHON, str(HERE / "lend.py"), "check"],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return done.returncode, done.stdout + done.stderr


def _pack_rta(rta_type: int, value: bytes) -> bytes:
    rta_len = 4 + len(value)
    pad = ((rta_len + 3) & ~3) - rta_len
    return struct.pack("=HH", rta_len, rta_type) + value + (b"\x00" * pad)


def _pack_nlmsg(msg_type: int, payload: bytes) -> bytes:
    msg_len = 16 + len(payload)
    pad = ((msg_len + 3) & ~3) - msg_len
    return struct.pack("=IHHII", msg_len, msg_type, 0, 0, 0) + payload + (b"\x00" * pad)


def _nl_addr(msg_type: int, ip: str, ifindex: int) -> bytes:
    hdr = struct.pack("=BBBBI", socket.AF_INET, 24, 0, 0, ifindex)
    return _pack_nlmsg(msg_type, hdr + _pack_rta(lend.IFA_LOCAL, socket.inet_aton(ip)))


def _nl_link(msg_type: int, ifindex: int, flags: int) -> bytes:
    hdr = struct.pack("=BBHiII", socket.AF_UNSPEC, 0, 0, ifindex, flags, 0xFFFFFFFF)
    return _pack_nlmsg(msg_type, hdr)


def _nl_route(
    msg_type: int,
    *,
    table: int = lend.RT_TABLE_MAIN,
    dst: str | None = None,
    dst_len: int = 0,
    oif: int | None = None,
    rtm_type: int = lend.RTN_UNICAST,
    metric: int = 0,
) -> bytes:
    hdr = struct.pack("=BBBBBBBBI", socket.AF_INET, dst_len, 0, 0, table if table < 256 else 0, 0, 0, rtm_type, 0)
    attrs = _pack_rta(lend.RTA_TABLE, struct.pack("=I", table))
    if metric:
        attrs += _pack_rta(lend.RTA_PRIORITY, struct.pack("=I", metric))
    if dst is not None:
        attrs += _pack_rta(lend.RTA_DST, socket.inet_aton(dst))
    if oif is not None:
        attrs += _pack_rta(lend.RTA_OIF, struct.pack("=I", oif))
    return _pack_nlmsg(msg_type, hdr + attrs)


def _nl_rule(
    msg_type: int,
    *,
    src: str | None = None,
    src_len: int = 0,
    table: int = 0,
    iif: bytes | None = None,
) -> bytes:
    hdr = struct.pack("=BBBBBBBBI", socket.AF_INET, 0, src_len, 0, table if table < 256 else 0, 0, 0, 1, 0)
    attrs = b""
    if src is not None:
        attrs += _pack_rta(lend.FRA_SRC, socket.inet_aton(src))
    if table:
        attrs += _pack_rta(lend.FRA_TABLE, struct.pack("=I", table))
    if iif is not None:
        attrs += _pack_rta(lend.FRA_IIFNAME, iif + b"\x00")
    return _pack_nlmsg(msg_type, hdr + attrs)


class LendSettingsTest(unittest.TestCase):
    def test_valid_settings_pass(self) -> None:
        cases = [
            {},
            {"LEND_ADDRESSES": "192.0.2.10"},
            {"LEND_ADDRESSES": "192.0.2.10 192.0.2.11"},
            {"LEND_ADDRESSES": "192.0.2.07 cell.a, 192.0.2.11 Starlink_2, 192.0.2.12"},
            {"LEND_ADDRESSES": ", ".join(f"192.0.2.{10 + i} l{i}a" for i in range(8))},
            {"LEND_ADDRESSES": "192.0.2.10 cell-a, 192.0.2.10 cell-b"},
            {"LEND_URL": "http://localhost:8080/lend"},
            {"LEND_URL": "http://127.0.0.1:8080/lend"},
            {"LEND_URL": "http://[::1]:8080/lend"},
            {"LEND_URL": "", "LEND_TOKEN": "", "LEND_STREAM_URL": "ws://192.0.2.20:7777", "LEND_PASSWORD": "pw"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(run_check(**overrides), (0, ""))

    def test_invalid_addresses_refused_without_echoing_values(self) -> None:
        cases = [
            ("", "LEND_ADDRESSES needs at least one line"),
            ("none", "LEND_ADDRESSES needs at least one line"),
            ("192.0.2.10 cell-a\n192.0.2.11 cell-b", "LEND_ADDRESSES has to be on one line"),
            ("cell-a 192.0.2.10", "entry 1 in LEND_ADDRESSES has to start with an IPv4 address"),
            ("192.0.2.10 cell-a 3", "entry 1 in LEND_ADDRESSES has to look like: address name"),
            (
                "192.0.2.10 cell-a, 192.0.2.11 cell-a",
                "the name of entry 2 in LEND_ADDRESSES is taken: every name only once",
            ),
            (
                "192.0.2.10 Cell-A, 192.0.2.11 cell-a",
                "the name of entry 2 in LEND_ADDRESSES is taken: every name only once",
            ),
            (
                "192.0.2.10 12345",
                "the name of entry 1 in LEND_ADDRESSES has to have 1 to 32 letters, digits, dots, underscores or"
                " hyphens, at least one of them a letter",
            ),
            (
                "192.0.2.10 $(id)",
                "the name of entry 1 in LEND_ADDRESSES has to have 1 to 32 letters, digits, dots, underscores or"
                " hyphens, at least one of them a letter",
            ),
            ("127.0.0.1 loop", "entry 1 in LEND_ADDRESSES is not a usable IPv4 address"),
            ("0.0.0.0 any", "entry 1 in LEND_ADDRESSES is not a usable IPv4 address"),
            ("224.0.0.1 mcast", "entry 1 in LEND_ADDRESSES is not a usable IPv4 address"),
            (", ".join(f"192.0.2.{10 + i}" for i in range(9)), "LEND_ADDRESSES can have at most 8 lines"),
        ]
        for addresses, expected in cases:
            with self.subTest(addresses=addresses):
                self.assertEqual(run_check(LEND_ADDRESSES=addresses), (1, expected + "\n"))

    def test_mode_and_url_checks_never_leak_token_or_password(self) -> None:
        secret_token = "VERY_SECRET_TOKEN_XYZ"  # noqa: S105
        secret_pw = "VERY_SECRET_PW_XYZ"  # noqa: S105
        cases = [
            ({"LEND_URL": "", "LEND_TOKEN": ""}, "set either LEND_URL or LEND_STREAM_URL"),
            (
                {"LEND_STREAM_URL": "ws://192.0.2.5:7777", "LEND_PASSWORD": secret_pw},
                "set either LEND_URL or LEND_STREAM_URL, not both",
            ),
            (
                {"LEND_URL": "http://192.0.2.5/lend", "LEND_TOKEN": secret_token},
                "LEND_URL has to use https:// (http:// is only allowed for localhost)",
            ),
            (
                {"LEND_URL": "http://control.example/lend", "LEND_TOKEN": secret_token},
                "LEND_URL has to use https:// (http:// is only allowed for localhost)",
            ),
            (
                {"LEND_URL": "https://user:pass@control.example/lend", "LEND_TOKEN": secret_token},
                "LEND_URL can't contain a username or password",
            ),
            ({"LEND_TOKEN": ""}, "LEND_URL needs a LEND_TOKEN"),
            (
                {"LEND_TOKEN": f"{secret_token}\r\nX-Injected: 1"},
                "LEND_TOKEN can't contain spaces or control characters",
            ),
            (
                {
                    "LEND_URL": "",
                    "LEND_TOKEN": "",
                    "LEND_STREAM_URL": "http://192.0.2.5:7777",
                    "LEND_PASSWORD": secret_pw,
                },
                "LEND_STREAM_URL has to look like ws://host:port",
            ),
            (
                {"LEND_URL": "", "LEND_TOKEN": "", "LEND_STREAM_URL": "ws://192.0.2.5", "LEND_PASSWORD": secret_pw},
                "the port in LEND_STREAM_URL has to be between 1 and 65535",
            ),
            (
                {"LEND_URL": "", "LEND_TOKEN": "", "LEND_STREAM_URL": "ws://192.0.2.5:7777", "LEND_PASSWORD": ""},
                "LEND_STREAM_URL needs a LEND_PASSWORD",
            ),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                code, out = run_check(**overrides)
                self.assertEqual((code, out), (1, expected + "\n"))
                self.assertNotIn(secret_token, out)
                self.assertNotIn(secret_pw, out)

    def test_compose_distinct_image_tag_and_no_lend_id(self) -> None:
        compose = (HERE / "docker-compose.yml").read_text(encoding="utf-8")
        lend_yml = (HERE / "lend.yml").read_text(encoding="utf-8")
        example_env = (HERE / "example.env").read_text(encoding="utf-8")
        fwd_img = next(line.strip() for line in compose.splitlines() if line.strip().startswith("image:"))
        lend_img = next(line.strip() for line in lend_yml.splitlines() if line.strip().startswith("image:"))
        self.assertNotEqual(fwd_img, lend_img)
        self.assertNotIn("LEND_ID", lend_yml)
        self.assertNotIn("LEND_ID", example_env)
        cfg = lend.parse_settings(
            {"LEND_ADDRESSES": "192.0.2.10 cell-a", "LEND_URL": "http://localhost:18080", "LEND_TOKEN": "tok"}
        )
        self.assertFalse(hasattr(cfg, "lend_id"))


class BrokenUrlTest(unittest.TestCase):
    def test_unclosed_bracket_is_a_settings_error(self) -> None:
        with self.assertRaisesRegex(lend.ConfigError, "LEND_URL has to look like"):
            lend.parse_server_url("https://[::1")
        with self.assertRaisesRegex(lend.ConfigError, "LEND_STREAM_URL has to look like"):
            lend.parse_fixed_stream_url("ws://[::1")


class LineIdPersistenceTest(unittest.TestCase):
    def test_state_file_persists_locks_and_rejects_duplicates(self) -> None:
        lines, _ = lend.parse_line_entries("192.0.2.10 cell-a, 192.0.2.11")
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            first, lock1 = lend.resolve_line_ids(lines, d1)
            try:
                # Holding the lock rejects a second instance on the same volume.
                with self.assertRaises(lend.ConfigError):
                    lend.resolve_line_ids(lines, d1)
            finally:
                os.close(lock1)

            second, lock2 = lend.resolve_line_ids(lines, d1)
            os.close(lock2)
            other, lock_other = lend.resolve_line_ids(lines, d2)
            os.close(lock_other)

            self.assertEqual([x.line_id for x in first], [x.line_id for x in second])
            self.assertNotEqual([x.line_id for x in first], [x.line_id for x in other])
            for item in first:
                uuid.UUID(item.line_id)
            mode = (Path(d1) / "ids.json").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

            # Named line keeps its UUID when reconfigured with a new IP.
            moved, _ = lend.parse_line_entries("192.0.2.99 cell-a, 192.0.2.11")
            after_move, lock3 = lend.resolve_line_ids(moved, d1)
            os.close(lock3)
            self.assertEqual(after_move[0].line_id, first[0].line_id)

            # Duplicate UUIDs across keys in ids.json are rejected.
            ids_path = Path(d1) / "ids.json"
            doc = json.loads(ids_path.read_text(encoding="utf-8"))
            doc["ids"]["addr:192.0.2.11"] = first[0].line_id
            ids_path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaises(lend.ConfigError):
                lend.resolve_line_ids(lines, d1)


class ServerResponseParsingTest(unittest.TestCase):
    def test_valid_response_filters_to_private_ipv4_ws_only(self) -> None:
        sid = str(uuid.uuid4())
        rfc1918_c = str(ipaddress.IPv4Address((192 << 24) | (168 << 16) | (1 << 8) | 5))
        cgnat = str(ipaddress.IPv4Address((100 << 24) | (64 << 16) | 1))
        body = json.dumps(
            {
                "to": [
                    {
                        "id": sid,
                        "name": "Camera 1",
                        "urls": [
                            "ws://8.8.8.8:41234",
                            "ws://127.0.0.1:41234",
                            "ws://169.254.169.254:41234",
                            f"ws://{cgnat}:41234",
                            f"wss://{rfc1918_c}:41234",
                            f"ws://{rfc1918_c}:41234/evil?a=1",
                            "ws://10.0.1.50:41234/",
                            "ws://172.16.5.9:41234",
                            f"ws://{rfc1918_c}:41234",
                        ],
                        "password": "-dash-password",
                    }
                ]
            }
        ).encode()
        streams, skipped_ids = lend.parse_server_response(body)
        self.assertEqual(skipped_ids, frozenset())
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0].stream_id, sid)
        self.assertEqual(streams[0].urls, ("ws://10.0.1.50:41234", "ws://172.16.5.9:41234", f"ws://{rfc1918_c}:41234"))
        self.assertEqual(streams[0].password, "-dash-password")

    def test_caps_at_four_streams_and_four_urls(self) -> None:
        payload = {
            "to": [
                {
                    "id": str(uuid.uuid4()),
                    "name": f"Cam {i}",
                    "urls": [f"ws://10.0.{i}.{j}:41234" for j in range(1, 7)],
                    "password": "pw",
                }
                for i in range(6)
            ]
        }
        streams, skipped_ids = lend.parse_server_response(json.dumps(payload).encode())
        self.assertEqual(skipped_ids, frozenset())
        self.assertEqual(len(streams), 4)
        self.assertEqual(len(streams[0].urls), 4)

    def test_broken_responses_are_rejected(self) -> None:
        sid = str(uuid.uuid4())
        bad_bodies: list[bytes] = [
            b"x" * (lend.MAX_RESPONSE_BYTES + 1),
            b"{not json",
            b"[" * 1500 + b"]" * 1500,
            b"[]",
            b"{}",
            json.dumps({"to": "nope"}).encode(),
            json.dumps({"to": [{"id": "not-a-uuid", "urls": ["ws://10.0.0.1:1"], "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "name": None, "urls": ["ws://10.0.0.1:1"], "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": "ws://10.0.0.1:1", "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": [], "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": [123], "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": ["unavailable"], "password": "pw"}]}).encode(),
            json.dumps(
                {
                    "to": [
                        {
                            "id": sid,
                            "urls": [
                                "ws://10.0.0.1:1",
                                "ws://10.0.0.2:1",
                                "ws://10.0.0.3:1",
                                "ws://10.0.0.4:1",
                                123,
                            ],
                            "password": "pw",
                        }
                    ]
                }
            ).encode(),
            json.dumps({"to": [{"id": sid, "urls": ["ws://10.0.0.1:1"], "password": ""}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": ["ws://10.0.0.1:1"], "password": "a\nb"}]}).encode(),
            b'{"to":[{"id":"' + sid.encode() + b'","urls":["ws://10.0.0.1:1"],"password":"\\ud800"}]}',
            json.dumps(
                {
                    "to": [
                        {"id": sid, "urls": ["ws://10.0.0.1:1"], "password": "pw"},
                        {"id": sid, "urls": ["ws://10.0.0.2:1"], "password": "pw"},
                    ]
                }
            ).encode(),
        ]
        for body in bad_bodies:
            with self.subTest(body=body[:80]), self.assertRaises(lend.ProtocolError):
                lend.parse_server_response(body)

    def test_malformed_alternative_rejects_the_snapshot(self) -> None:
        for bad in ("ws://[::1", "ws://a\uff0fb:80", "ws://host:65536", "ws://:80", "ws://[bad]:1", {}, None):
            entry = {"id": str(uuid.uuid4()), "urls": ["ws://10.0.0.1:42", bad], "password": "pw"}
            with self.subTest(bad=bad), self.assertRaises(lend.ProtocolError):
                lend.parse_server_response(json.dumps({"to": [entry]}).encode())

    def test_stream_with_only_non_private_urls_is_marked_skipped(self) -> None:
        sid = str(uuid.uuid4())
        body = json.dumps(
            {"to": [{"id": sid, "name": "Bad", "urls": ["ws://127.0.0.1:9999"], "password": "pw"}]}
        ).encode()
        streams, skipped_ids = lend.parse_server_response(body)
        self.assertEqual(streams, ())
        self.assertEqual(skipped_ids, frozenset({sid}))


class FakeNetworkProbe(lend.NetworkProbe):
    def __init__(
        self,
        addrs: dict[str, str],
        routes: dict[str, str | None],
        *,
        ifindexes: dict[str, int] | None = None,
        tables: dict[str, int | None] | None = None,
        rule_list: list[dict[str, Any]] | None = None,
        table_map: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        super().__init__()
        self.addrs = dict(addrs)
        self.routes = dict(routes)
        self.ifindexes = (
            dict(ifindexes) if ifindexes is not None else {dev: i + 1 for i, dev in enumerate(addrs.values())}
        )
        self.tables = dict(tables) if tables is not None else {}
        self.rule_list = rule_list
        self.table_map = table_map or {}

    def up_ipv4_addresses(self) -> tuple[dict[str, str], dict[str, int]]:
        return dict(self.addrs), dict(self.ifindexes)

    def route_info(self, source_ip: str, dest_ip: str) -> lend.Route:
        return lend.Route(self.routes.get(source_ip), self.tables.get(source_ip, lend.RT_TABLE_MAIN))

    def rules(self) -> list[dict[str, Any]] | None:
        return self.rule_list

    def table_routes(self, table: str) -> list[dict[str, Any]] | None:
        return self.table_map.get(table, [])


class FallbackCheckTest(unittest.TestCase):
    def test_warns_only_when_line_can_fall_through_to_other_interface(self) -> None:
        lines, _ = lend.parse_line_entries("192.0.2.10 cell-a, 192.0.2.11 cell-b")
        base_rules: list[dict[str, Any]] = [
            {"priority": 0, "src": "all", "table": "local"},
            {"priority": 100, "src": "192.0.2.10", "table": "101"},
            {"priority": 101, "src": "192.0.2.11", "table": "102"},
            {"priority": 32766, "src": "all", "table": "main"},
        ]
        # cell-a has unreachable default in table 101; cell-b does not -> warns only for cell-b.
        probe = FakeNetworkProbe(
            addrs={"192.0.2.10": "eth1", "192.0.2.11": "eth2"},
            routes={"192.0.2.10": "eth1", "192.0.2.11": "eth2"},
            rule_list=base_rules,
            table_map={
                "main": [{"dst": "default", "dev": "eth0"}],
                "101": [{"dst": "default", "dev": "eth1"}, {"type": "unreachable", "dst": "default", "metric": 1000}],
                "102": [{"dst": "default", "dev": "eth2"}],
            },
        )
        warnings = lend.check_line_fallbacks(lines, probe)
        self.assertEqual(len(warnings), 1)
        self.assertIn("cell-b", warnings[0])
        self.assertIn("table 102", warnings[0])
        self.assertIn("eth0", warnings[0])

        # Adding a lower-priority unreachable rule before main clears the warning for cell-b too.
        guarded_rules = [
            *base_rules[:3],
            {"priority": 32000, "src": "192.0.2.11", "action": "unreachable"},
            base_rules[3],
        ]
        probe.rule_list = guarded_rules
        self.assertEqual(lend.check_line_fallbacks(lines, probe), [])

        # Line not present on host and with no specific rule -> no warning.
        absent_probe = FakeNetworkProbe(
            addrs={},
            routes={},
            rule_list=[
                {"priority": 0, "src": "all", "table": "local"},
                {"priority": 32766, "src": "all", "table": "main"},
            ],
            table_map={"main": [{"dst": "default", "dev": "eth0"}]},
        )
        self.assertEqual(lend.check_line_fallbacks(lines, absent_probe), [])


class MockControlServer:
    def __init__(self) -> None:
        self.status = 200
        self.body: bytes = b'{"to":[]}'
        self.headers: dict[str, str] = {}
        self.hang = False
        self.delay_s = 0.0
        self.raw_response: bytes | None = None
        self.short_by = 0
        self.drip_delay_s = 0.0
        self.redirect_hit = False
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.request_times: list[float] = []
        self.lock = threading.Lock()
        self.unblock = threading.Event()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                auth = self.headers.get("Authorization", "")
                if self.path == "/redirected":
                    with parent.lock:
                        parent.redirect_hit = True
                    self.send_response(200)
                    self.end_headers()
                    return
                with parent.lock:
                    parent.request_times.append(time.monotonic())
                    parent.requests.append((auth, json.loads(raw.decode())))
                    hang = parent.hang
                    delay_s = parent.delay_s
                    status = parent.status
                    body = parent.body
                    extra = dict(parent.headers)
                    short_by = parent.short_by
                    drip_delay_s = parent.drip_delay_s
                if parent.raw_response is not None:
                    self.wfile.write(parent.raw_response)
                    return
                if hang:
                    parent.unblock.wait(timeout=15)
                    return
                if delay_s > 0:
                    time.sleep(delay_s)
                self.send_response(status)
                for key, val in extra.items():
                    self.send_header(key, val)
                self.send_header("Content-Length", str(len(body) + short_by))
                self.end_headers()
                if drip_delay_s > 0:
                    for byte in body:
                        try:
                            self.wfile.write(bytes([byte]))
                            self.wfile.flush()
                        except OSError:
                            return
                        time.sleep(drip_delay_s)
                elif body:
                    self.wfile.write(body)

            def log_message(self, *_: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.unblock.set()
        self.server.shutdown()
        self.server.server_close()


class ServerClientTest(unittest.TestCase):
    def test_only_complete_frames_end_a_stream(self) -> None:
        srv = MockControlServer()
        self.addCleanup(srv.close)
        client = lend.ServerClient(lend.ServerTarget("http", "127.0.0.1", srv.port, "/", "tok"))
        sup = lend.Supervisor(lend.Settings((), (), None, None, ""))
        self.addCleanup(sup.run)
        self.addCleanup(sup.request_stop)
        sid = str(uuid.uuid4())
        spec = lend.StreamSpec(sid, "Cam", ("ws://10.0.0.1:42",), "pw")
        for frame in (
            b'HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{"to":[]}',
            b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n9\r\n{"to":[]}\r\n0\r\n\r\n',
        ):
            sup._apply_streams((spec,))
            for cut in range(len(frame) + 1):
                srv.raw_response = frame[:cut]
                try:
                    status, body = client.post({})
                except (OSError, http.client.HTTPException, lend.ProtocolError):
                    self.assertLess(cut, len(frame))
                else:
                    sup._handle_poll_result("poll_ok", (sup.poll_seq, status, body), time.monotonic())
                    self.assertEqual(cut, len(frame))
                self.assertEqual(sid in sup.streams, cut < len(frame))

    def test_refusals_also_require_unambiguous_complete_framing(self) -> None:
        for response in (
            b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n",
            b"HTTP/1.1 403 Forbidden\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nx\r\n0\r\nNote: end\r\n\r\n",
        ):
            for cut in range(len(response)):
                with self.subTest(cut=cut), self.assertRaises(lend.ProtocolError):
                    lend._read_response(io.BytesIO(response[:cut]))
            self.assertEqual(lend._read_response(io.BytesIO(response))[0], int(response.split()[1]))
        for framing in (
            b"Content-Length: 0\r\nContent-Length: 0\r\n\r\n",
            b"Content-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
            b"Transfer-Encoding: chunked\r\n\r\n1\r\nx!!0\r\n\r\n",
        ):
            with self.assertRaises(lend.ProtocolError):
                lend._read_response(io.BytesIO(b"HTTP/1.1 401 Unauthorized\r\n" + framing))

    def test_expired_lookup_cannot_send_after_successor(self) -> None:
        srv = MockControlServer()
        self.addCleanup(srv.close)
        client = lend.ServerClient(lend.ServerTarget("http", "localhost", srv.port, "/", "tok"), timeout=0.5)
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "resolving"
            # Install the delay in the request process before it imports the client.
            startup = Path(folder) / "sitecustomize.py"
            startup.write_text(
                f"""import os, socket, time
def slow(*args, **kwargs):
    with open({str(marker)!r}, "w") as f:
        f.write(str(os.getpid()))
    time.sleep(1)
    return lookup(*args, **kwargs)
lookup = socket.getaddrinfo
socket.getaddrinfo = slow
"""
            )
            with patch.dict(os.environ, PYTHONPATH=folder), self.assertRaises(TimeoutError):
                client.post({"seq": 1})
            with self.assertRaises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)
            self.assertEqual(client.post({"seq": 2})[0], 200)
            time.sleep(0.7)
            self.assertEqual([body for _, body in srv.requests], [{"seq": 2}])

    def test_no_redirects_size_limit_incomplete_and_abort(self) -> None:
        srv = MockControlServer()
        self.addCleanup(srv.close)
        target = lend.ServerTarget("http", "127.0.0.1", srv.port, "/lend", "tok123")
        client = lend.ServerClient(target, timeout=2.0)

        # 302 redirect is NOT followed
        srv.status = 302
        srv.headers = {"Location": f"http://127.0.0.1:{srv.port}/redirected"}
        srv.body = b""
        status, _ = client.post({"lines": []})
        self.assertEqual(status, 302)
        self.assertFalse(srv.redirect_hit)

        # Oversized body is rejected
        srv.status = 200
        srv.headers = {}
        srv.body = b"{" + b" " * (lend.MAX_RESPONSE_BYTES + 10) + b"}"
        with self.assertRaises(lend.ProtocolError):
            client.post({"lines": []})

        # Short Content-Length body is rejected as incomplete
        srv.body = b'{"to":[]}'
        srv.short_by = 5
        with self.assertRaises(lend.ProtocolError):
            client.post({"lines": []})
        srv.short_by = 0

        # Hung server is interrupted promptly by abort()
        srv.hang = True
        done = threading.Event()
        errors: list[Exception] = []

        def call() -> None:
            try:
                client.post({"lines": []})
            except Exception as err:
                errors.append(err)
            finally:
                done.set()

        t0 = time.monotonic()
        threading.Thread(target=call, daemon=True).start()
        while len(srv.requests) < 4 and time.monotonic() - t0 < 1:
            time.sleep(0.01)
        self.assertEqual(len(srv.requests), 4)
        worker = client._active
        self.assertIsNotNone(worker)
        client.abort()
        with self.assertRaises(ProcessLookupError):
            os.kill(worker.pid, 0)
        self.assertTrue(done.wait(timeout=2.0))
        self.assertTrue(errors)
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_hard_deadline_on_drip_and_headers(self) -> None:
        srv = MockControlServer()
        self.addCleanup(srv.close)
        srv.body = b'{"to":[]}'
        srv.drip_delay_s = 0.15
        c_drip = lend.ServerClient(lend.ServerTarget("http", "127.0.0.1", srv.port, "/", "tok"), timeout=0.4)
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            c_drip.post({})
        self.assertLess(time.monotonic() - t0, 0.7)

        # Hung headers respect the same deadline.
        srv.drip_delay_s = 0.0
        srv.hang = True
        c_hang = lend.ServerClient(lend.ServerTarget("http", "127.0.0.1", srv.port, "/", "tok"), timeout=0.4)
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            c_hang.post({})
        self.assertLess(time.monotonic() - t0, 0.7)


STUB_RELAY = f"""#!{PYTHON}
import os, signal, sys, time
from pathlib import Path
args = sys.argv[1:]
mode_file = Path(os.environ["STUB_MODE_FILE"])
log_file = Path(os.environ["STUB_ARGS_FILE"])
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}} {{' '.join(args)}}\\n")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
mode = mode_file.read_text(encoding="utf-8").strip() if mode_file.exists() else "ok"
url = next((a.split("=", 1)[1] for a in args if a.startswith("--streamer-url=")), "")
if mode == "ok":
    print("[INFO  moblink_relay] Status: Connected to streamer", file=sys.stderr, flush=True)
elif mode == "silent_first":
    if url.endswith(":4001"):
        print("[INFO  moblink_relay] Status: Connecting to streamer", file=sys.stderr, flush=True)
    else:
        print("[INFO  moblink_relay] Status: Connected to streamer", file=sys.stderr, flush=True)
elif mode == "always_silent":
    print("[INFO  moblink_relay] Status: Connecting to streamer", file=sys.stderr, flush=True)
elif mode == "wrong_pw":
    print("[INFO  moblink_relay] Status: Wrong password", file=sys.stderr, flush=True)
    # Released moblink-relay v1.1.0 immediately logs Connecting right after Wrong password.
    print("[INFO  moblink_relay] Status: Connecting to streamer", file=sys.stderr, flush=True)
elif mode == "rst_wedge":
    print("[INFO  moblink_relay] Status: Connected to streamer", file=sys.stderr, flush=True)
    time.sleep(0.2)
    print(
        "[DEBUG moblink_rust::relay] Error processing message: IO error: Connection reset by peer (os error 104)",
        file=sys.stderr,
        flush=True,
    )
while True:
    time.sleep(0.2)
"""


class SupervisorLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.stub_relay = self.tmp / "moblink-relay"
        self.stub_relay.write_text(STUB_RELAY, encoding="utf-8")
        self.stub_relay.chmod(0o755)
        self.mode_file = self.tmp / "mode"
        self.args_file = self.tmp / "args"
        self.mode_file.write_text("ok", encoding="utf-8")
        os.environ["STUB_MODE_FILE"] = str(self.mode_file)
        os.environ["STUB_ARGS_FILE"] = str(self.args_file)
        self.addCleanup(os.environ.pop, "STUB_MODE_FILE", None)
        self.addCleanup(os.environ.pop, "STUB_ARGS_FILE", None)

    def wait_until(self, predicate: Any, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("condition not met before timeout")

    def _relay_state(self, sup: lend.Supervisor, addr: str, stream_id: str) -> str | None:
        relay = sup.relays.get((addr, stream_id))
        return relay.state if relay is not None else None

    def _make_lines(self, spec: str) -> tuple[lend.LineSpec, ...]:
        lines, _ = lend.parse_line_entries(spec)
        resolved, lock_fd = lend.resolve_line_ids(lines, str(self.tmp))
        os.close(lock_fd)
        return resolved

    def test_server_lifecycle_broken_answers_auth_route_and_hung_shutdown(self) -> None:
        srv = MockControlServer()
        self.addCleanup(srv.close)
        stream_id = str(uuid.uuid4())
        probe = FakeNetworkProbe(
            addrs={"192.0.2.10": "eth1", "192.0.2.11": "eth2"},
            routes={"192.0.2.10": "eth1", "192.0.2.11": "eth0"},
            tables={"192.0.2.10": 101, "192.0.2.11": 102},
        )
        settings = lend.Settings(
            lines=self._make_lines("192.0.2.10 cell-a, 192.0.2.11 cell-b"),
            duplicates=(),
            server=lend.ServerTarget("http", "127.0.0.1", srv.port, "/lend", "tok-abc"),
            fixed_stream=None,
            state_dir=str(self.tmp),
        )
        srv.body = json.dumps(
            {
                "to": [
                    {
                        "id": stream_id,
                        "name": "Cam 1",
                        "urls": ["ws://10.0.0.9:4000", "ws://10.0.0.2:4000"],
                        "password": "-first-pw",
                    }
                ]
            }
        ).encode()

        sup = lend.Supervisor(
            settings,
            relay_bin=str(self.stub_relay),
            net_probe=probe,
            poll_interval=0.25,
            auth_backoff=0.4,
            net_poll_interval=0.15,
            burst_coalesce=0.05,
            probe_fn=lambda urls: urls[-1],
        )
        thread = threading.Thread(target=sup.run, daemon=True)
        thread.start()

        # 1. Only cell-a starts (cell-b falls through to eth0 -> paused).
        self.wait_until(lambda: self._relay_state(sup, "192.0.2.10", stream_id) == "waits")
        self.assertNotIn(("192.0.2.11", stream_id), sup.relays)
        pid_a1 = sup.relays[("192.0.2.10", stream_id)].proc.pid
        started_args = self.args_file.read_text(encoding="utf-8")
        self.assertIn("--password=-first-pw", started_args)
        self.assertIn("--streamer-url=ws://10.0.0.2:4000", started_args)
        self.wait_until(lambda: any(req[1]["lines"][0]["to"].get(stream_id) == "waits" for req in srv.requests))
        self.assertEqual(srv.requests[-1][0], "Bearer tok-abc")
        self.assertEqual(srv.requests[-1][1]["lines"][1]["to"], {})

        # 2. Give cell-b its own route -> cell-b joins automatically.
        probe.routes["192.0.2.11"] = "eth2"
        self.wait_until(lambda: self._relay_state(sup, "192.0.2.11", stream_id) == "waits")
        pid_b1 = sup.relays[("192.0.2.11", stream_id)].proc.pid

        # 3. Broken answers (500, bad JSON, short Content-Length, malformed URL, unusable replacement) preserve PIDs.
        broken_cases: list[tuple[int, bytes, int]] = [
            (500, b"boom", 0),
            (200, b"not-json", 0),
            (200, b'{"to":[]}', 5),
            (200, json.dumps({"to": [{"id": stream_id, "urls": ["unavailable"], "password": "pw"}]}).encode(), 0),
            (
                200,
                json.dumps({"to": [{"id": stream_id, "urls": ["ws://127.0.0.1:9999"], "password": "pw"}]}).encode(),
                0,
            ),
        ]
        for bad_status, bad_body, short_by in broken_cases:
            srv.status, srv.body, srv.short_by = bad_status, bad_body, short_by
            before_count = len(srv.requests)
            self.wait_until(lambda n=before_count: len(srv.requests) >= n + 2)
            self.assertEqual(sup.relays[("192.0.2.10", stream_id)].proc.pid, pid_a1)
            self.assertEqual(sup.relays[("192.0.2.11", stream_id)].proc.pid, pid_b1)
        srv.short_by = 0

        # 4. Wrong password is reported and preserved despite immediate "Connecting to streamer" log.
        self.mode_file.write_text("wrong_pw", encoding="utf-8")
        srv.status = 200
        srv.body = json.dumps(
            {"to": [{"id": stream_id, "name": "Cam 1", "urls": ["ws://10.0.0.2:4001"], "password": "bad"}]}
        ).encode()
        self.wait_until(lambda: any(req[1]["lines"][0]["to"].get(stream_id) == "password" for req in srv.requests))
        self.assertNotEqual(sup.relays[("192.0.2.10", stream_id)].proc.pid, pid_a1)

        # 5. HTTP 401 ends all relays immediately, then 200 restores and hung shutdown exits fast.
        srv.status, srv.body = 401, b""
        self.wait_until(lambda: len(sup.relays) == 0 and sup.auth_refused)
        self.mode_file.write_text("ok", encoding="utf-8")
        srv.status = 200
        srv.body = json.dumps(
            {"to": [{"id": stream_id, "name": "Cam 1", "urls": ["ws://10.0.0.2:4002"], "password": "good"}]}
        ).encode()
        self.wait_until(lambda: len(sup.relays) == 2)
        pids = [r.proc.pid for r in sup.relays.values()]
        srv.hang = True
        time.sleep(0.3)
        t0 = time.monotonic()
        sup.request_stop()
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - t0, 2.5)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_poll_cadence_from_start_late_discard_and_fixed_log_category(self) -> None:
        srv = MockControlServer()
        self.addCleanup(srv.close)
        srv.delay_s = 0.25
        probe = FakeNetworkProbe(addrs={"192.0.2.10": "eth1"}, routes={"192.0.2.10": "eth1"})
        settings = lend.Settings(
            lines=self._make_lines("192.0.2.10 cell-a"),
            duplicates=(),
            server=lend.ServerTarget("http", "127.0.0.1", srv.port, "/lend", "tok"),
            fixed_stream=None,
            state_dir=str(self.tmp),
        )
        sup = lend.Supervisor(
            settings,
            relay_bin=str(self.stub_relay),
            net_probe=probe,
            poll_interval=0.55,
            net_poll_interval=1.0,
        )
        thread = threading.Thread(target=sup.run, daemon=True)
        thread.start()
        try:
            self.wait_until(lambda: len(srv.request_times) >= 2, timeout=4.0)
            spacing = srv.request_times[1] - srv.request_times[0]
            self.assertLess(spacing, 0.72, f"spacing {spacing:.3f}s drifted past start-to-start cadence")
        finally:
            sup.request_stop()
            thread.join(timeout=3.0)

        # Late result with stale sequence number is discarded.
        sid = str(uuid.uuid4())
        sup.poll_seq = 5
        sup._handle_poll_result(
            "poll_ok",
            (4, 200, json.dumps({"to": [{"id": sid, "urls": ["ws://10.0.0.1:7777"], "password": "pw"}]}).encode()),
            time.monotonic(),
        )
        self.assertNotIn(sid, sup.streams)

        # Bad raw HTTP status line never leaks raw server text into logs.
        raw_sock = socket.socket()
        raw_sock.bind(("127.0.0.1", 0))
        raw_sock.listen(1)
        self.addCleanup(raw_sock.close)

        def send_bad_status() -> None:
            conn, _ = raw_sock.accept()
            conn.recv(4096)
            conn.sendall(b"GARBAGE SECRET_RAW_SERVER_LINE\r\n\r\n")
            conn.close()

        threading.Thread(target=send_bad_status, daemon=True).start()
        bad_settings = lend.Settings(
            lines=settings.lines,
            duplicates=(),
            server=lend.ServerTarget("http", "127.0.0.1", raw_sock.getsockname()[1], "/", "tok"),
            fixed_stream=None,
            state_dir=str(self.tmp),
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            sup2 = lend.Supervisor(bad_settings, relay_bin=str(self.stub_relay), net_probe=probe, poll_interval=10.0)
            t2 = threading.Thread(target=sup2.run, daemon=True)
            t2.start()
            try:
                self.wait_until(lambda: bool(sup2.last_server_error), timeout=3.0)
            finally:
                sup2.request_stop()
                t2.join(timeout=3.0)
        self.assertIn("(http)", sup2.last_server_error)
        self.assertNotIn("SECRET_RAW_SERVER_LINE", buf.getvalue())

    def test_refusal_password_rotation_and_removal_clear_stale_state(self) -> None:
        probe = FakeNetworkProbe(addrs={"192.0.2.10": "eth1"}, routes={"192.0.2.10": "eth1"})
        settings = lend.Settings(
            lines=self._make_lines("192.0.2.10 cell-a"),
            duplicates=(),
            server=lend.ServerTarget("http", "127.0.0.1", 18080, "/lend", "tok"),
            fixed_stream=None,
            state_dir=str(self.tmp),
        )
        sup = lend.Supervisor(settings, relay_bin="/bin/false", net_probe=probe)
        self.addCleanup(sup.run)
        self.addCleanup(sup.request_stop)
        sid = str(uuid.uuid4())
        now = time.monotonic()

        def body(port: int = 7777, pw: str = "pw1") -> bytes:
            return json.dumps({"to": [{"id": sid, "urls": [f"ws://10.0.0.1:{port}"], "password": pw}]}).encode()

        # 1. 403 refusal clears observed_dests, blocked_pairs and restart_after, keeping 60 s backoff.
        sup.poll_seq = 1
        sup.poll_started_at = now
        sup._handle_poll_result("poll_ok", (1, 200, body()), now)
        sup.observed_dests[sid] = "192.0.2.2"
        sup.blocked_pairs.add(("192.0.2.10", sid))
        sup.restart_after[("192.0.2.10", sid)] = now + 5.0
        sup._handle_poll_result("poll_ok", (1, 403, b""), now)
        self.assertEqual(sup.observed_dests, {})
        self.assertEqual(sup.blocked_pairs, set())
        self.assertEqual(sup.restart_after, {})
        self.assertEqual(round(sup.next_poll_at - now), 60)

        # 2. Password-only rotation clears observed_dests, blocked_pairs and restart_after.
        sup._handle_poll_result("poll_ok", (1, 200, body(port=7777, pw="pw1")), now)
        sup.observed_dests[sid] = "192.0.2.2"
        sup.blocked_pairs.add(("192.0.2.10", sid))
        sup.restart_after[("192.0.2.10", sid)] = now + 5.0
        sup._handle_poll_result("poll_ok", (1, 200, body(port=7777, pw="pw2")), now)
        self.assertEqual(sup.observed_dests, {})
        self.assertEqual(sup.blocked_pairs, set())
        self.assertEqual(sup.restart_after, {})

        # 3. Stream removal drops pending retry timer.
        sup.restart_after[("192.0.2.10", sid)] = now - 1.0
        sup._apply_streams(())
        self.assertEqual(sup.restart_after, {})

    def test_destination_route_can_use_another_table(self) -> None:
        addr, dest = "192.0.2.11", "198.51.100.1"
        probe = FakeNetworkProbe({addr: "eth2"}, {addr: "eth2"}, tables={addr: 102})
        settings = lend.Settings(self._make_lines(addr + " cell-b"), (), None, None, str(self.tmp))
        sup = lend.Supervisor(settings, net_probe=probe)
        self.addCleanup(sup.run)
        self.addCleanup(sup.request_stop)
        sup.observed_dests["fixed"] = dest
        with patch.object(probe, "route_info", side_effect=[lend.Route("eth2", 102), lend.Route("eth2", 103)]):
            sup.refresh_lines()
        for table, expected in ((102, []), (103, [addr])):
            event = _nl_route(lend.RTM_DELROUTE, table=table, dst=dest, dst_len=32, oif=20)
            self.assertEqual(sup._affected_lines(lend.parse_netlink_events(event)[0])[0], expected)
        hdr = struct.pack("=BBBBBBBBI", socket.AF_INET, 32, 0, 0, 0, 0, 0, 1, 0)
        rule = _pack_nlmsg(lend.RTM_NEWRULE, hdr + _pack_rta(lend.RTA_DST, socket.inet_aton(dest)))
        event = lend.parse_netlink_events(rule)[0]
        self.assertEqual(sup._affected_lines(event)[0], [addr])
        sup.observed_dests.clear()
        self.assertEqual(sup._affected_lines(event)[0], [])
        probe.tables[addr] = 104
        sup.refresh_lines()
        self.assertEqual(sup.line_status[addr].generation, 1)

    def test_failed_snapshot_preparation_preserves_previous_session(self) -> None:
        sup = lend.Supervisor(lend.Settings((), (), None, None, str(self.tmp)))
        self.addCleanup(sup.run)
        self.addCleanup(sup.request_stop)
        sid = str(uuid.uuid4())
        spec = lend.StreamSpec(sid, "Cam", ("ws://10.0.0.1:42",), "pw")
        sup._apply_streams((spec,))
        before = sup.streams[sid]
        replacement = {"id": str(uuid.uuid4()), "urls": ["ws://10.0.0.2:43"], "password": "changed"}
        body = json.dumps({"to": [replacement]}).encode()
        with patch("lend.StreamState", side_effect=ValueError("private data")):
            sup._handle_poll_result("poll_ok", (sup.poll_seq, 200, body), time.monotonic())
        self.assertIs(sup.streams[sid], before)
        self.assertNotIn("private data", sup.last_server_error)

    def test_netlink_burst_coalescing_carrier_and_unrelated_events(self) -> None:
        probe = FakeNetworkProbe(
            addrs={"192.0.2.10": "eth1", "192.0.2.11": "eth2"},
            routes={"192.0.2.10": "eth1", "192.0.2.11": "eth2"},
            ifindexes={"eth1": 10, "eth2": 20},
            tables={"192.0.2.10": 101, "192.0.2.11": 102},
        )
        settings = lend.Settings(
            lines=self._make_lines("192.0.2.10 cell-a, 192.0.2.11 cell-b"),
            duplicates=(),
            server=None,
            fixed_stream=lend.StreamSpec("fixed", "fixed", ("ws://10.0.0.2:7777",), "pw"),
            state_dir=str(self.tmp),
        )
        sup = lend.Supervisor(
            settings,
            relay_bin=str(self.stub_relay),
            net_probe=probe,
            net_poll_interval=10.0,
            burst_coalesce=0.05,
        )
        self.addCleanup(sup.run)
        self.addCleanup(sup.request_stop)
        now = time.monotonic()
        sup.refresh_lines()
        sup.reconcile(now)
        pid_a0 = sup.relays[("192.0.2.10", "fixed")].proc.pid
        pid_b0 = sup.relays[("192.0.2.11", "fixed")].proc.pid
        self.wait_until(
            lambda: self.args_file.exists() and len(self.args_file.read_text(encoding="utf-8").splitlines()) == 2
        )
        starts_before = 2

        # 1. Unrelated container start/stop and address renewal on another interface -> 0 restarts!
        unrelated = (
            _nl_link(lend.RTM_NEWLINK, 99, lend.IFF_UP)
            + _nl_link(lend.RTM_DELLINK, 99, 0)
            + _nl_addr(lend.RTM_DELADDR, "172.18.0.5", 99)
            + _nl_addr(lend.RTM_NEWADDR, "172.18.0.5", 99)
            + _nl_route(lend.RTM_DELROUTE, table=254, dst="172.18.0.0", dst_len=16, oif=99)
            + _nl_route(lend.RTM_NEWROUTE, table=254, dst="172.18.0.0", dst_len=16, oif=99)
            + _nl_rule(lend.RTM_NEWRULE, src="172.18.0.5", src_len=32, table=200)
            + _nl_rule(lend.RTM_NEWRULE, iif=b"veth99", table=200)
            + _nl_route(lend.RTM_NEWROUTE, table=199, dst="198.51.100.1", dst_len=32, oif=20)
            + _nl_route(lend.RTM_NEWROUTE, table=102, dst="198.51.100.1", dst_len=32, oif=20)
            + _nl_route(lend.RTM_NEWROUTE, table=199, oif=20)
            + _nl_route(lend.RTM_NEWROUTE, table=102, rtm_type=lend.RTN_UNREACHABLE, metric=1000)
        )
        sup._apply_netlink_events(lend.parse_netlink_events(unrelated), now)
        sup.refresh_lines()
        sup.reconcile(now + 0.1)
        self.assertEqual(sup.relays[("192.0.2.10", "fixed")].proc.pid, pid_a0)
        self.assertEqual(sup.relays[("192.0.2.11", "fixed")].proc.pid, pid_b0)

        # 2. Short rule burst on cell-b while final snapshot looks healthy -> exactly 1 restart of cell-b, 0 of cell-a!
        burst = _nl_rule(lend.RTM_NEWRULE, src="192.0.2.11", src_len=32) + _nl_rule(
            lend.RTM_DELRULE, src="192.0.2.11", src_len=32
        )
        t1 = now + 0.2
        sup._apply_netlink_events(lend.parse_netlink_events(burst), t1)
        sup.refresh_lines()
        sup.reconcile(t1)
        self.assertNotIn(("192.0.2.11", "fixed"), sup.relays)
        self.assertEqual(sup.relays[("192.0.2.10", "fixed")].proc.pid, pid_a0)
        # Another event in the same burst before settle_until still produces only 1 restart.
        sup._apply_netlink_events(lend.parse_netlink_events(_nl_route(lend.RTM_DELROUTE, table=102)), t1 + 0.02)
        sup.refresh_lines()
        sup.reconcile(t1 + 0.02)
        self.assertNotIn(("192.0.2.11", "fixed"), sup.relays)
        sup.reconcile(t1 + 0.1)
        pid_b1 = sup.relays[("192.0.2.11", "fixed")].proc.pid
        self.assertNotEqual(pid_b1, pid_b0)
        self.assertEqual(sup.relays[("192.0.2.10", "fixed")].proc.pid, pid_a0)
        self.wait_until(lambda: len(self.args_file.read_text(encoding="utf-8").splitlines()) == starts_before + 1)

        # 3. Carrier drop (IFF_UP without IFF_LOWER_UP) on eth2 invalidates only cell-b.
        t2 = t1 + 0.3
        sup._apply_netlink_events(lend.parse_netlink_events(_nl_link(lend.RTM_NEWLINK, 20, lend.IFF_UP)), t2)
        sup.refresh_lines()
        sup.reconcile(t2 + 0.1)
        pid_b2 = sup.relays[("192.0.2.11", "fixed")].proc.pid
        self.assertNotEqual(pid_b2, pid_b1)
        self.assertEqual(sup.relays[("192.0.2.10", "fixed")].proc.pid, pid_a0)

        # 4. Unclear global rule (from all) conservatively restarts both lines.
        t3 = t2 + 0.3
        sup._apply_netlink_events(lend.parse_netlink_events(_nl_rule(lend.RTM_NEWRULE, src_len=0)), t3)
        sup.refresh_lines()
        sup.reconcile(t3 + 0.1)
        self.assertNotEqual(sup.relays[("192.0.2.10", "fixed")].proc.pid, pid_a0)
        self.assertNotEqual(sup.relays[("192.0.2.11", "fixed")].proc.pid, pid_b2)

    def test_late_rotation_after_login_or_password_refusal(self) -> None:
        self.mode_file.write_text("always_silent")
        addr = "192.0.2.10"
        urls = ("ws://10.0.0.2:4001", "ws://10.0.0.2:4002")
        spec = lend.StreamSpec("cam", "Cam", urls, "pw")
        settings = lend.Settings(self._make_lines(addr + " cell-a"), (), None, spec, str(self.tmp))
        for status in ("Connected to streamer", "Wrong password"):
            with self.subTest(status=status):
                sup = lend.Supervisor(
                    settings, relay_bin=str(self.stub_relay), probe_fn=lambda candidates: candidates[0]
                )
                self.addCleanup(sup.run)
                self.addCleanup(sup.request_stop)
                sup.line_status[addr].ready = True
                now = time.monotonic()
                sup.reconcile(now)
                relay = sup.relays[addr, "cam"]
                stream = sup.streams["cam"]
                stream.unconnected_since = now - 10
                sup.reconcile(now)
                self.wait_until(lambda s=sup: not s.events.empty())
                sup._process_relay_log(relay, "Status: " + status)
                sup._drain_events(now)
                sup.reconcile(now)
                self.assertEqual(stream.active_url, urls[0])
                self.assertIs(sup.relays[addr, "cam"], relay)

    def test_second_address_rotation_and_backoff_on_silent_listener(self) -> None:
        self.mode_file.write_text("silent_first", encoding="utf-8")
        probe = FakeNetworkProbe(addrs={"192.0.2.10": "eth1"}, routes={"192.0.2.10": "eth1"})
        srv = MockControlServer()
        self.addCleanup(srv.close)
        sid = str(uuid.uuid4())
        srv.body = json.dumps(
            {
                "to": [
                    {
                        "id": sid,
                        "name": "Cam 1",
                        "urls": ["ws://10.0.0.2:4001", "ws://10.0.0.2:4002"],
                        "password": "pw",
                    }
                ]
            }
        ).encode()
        settings = lend.Settings(
            lines=self._make_lines("192.0.2.10 cell-a"),
            duplicates=(),
            server=lend.ServerTarget("http", "127.0.0.1", srv.port, "/lend", "tok"),
            fixed_stream=None,
            state_dir=str(self.tmp),
        )
        probed_orders: list[tuple[str, ...]] = []

        def fake_probe(urls: tuple[str, ...]) -> str | None:
            probed_orders.append(urls)
            return urls[0]

        sup = lend.Supervisor(
            settings,
            relay_bin=str(self.stub_relay),
            net_probe=probe,
            poll_interval=2.0,
            net_poll_interval=1.0,
            url_reprobe_after=0.35,
            url_reprobe_max=1.4,
            probe_fn=fake_probe,
        )
        thread = threading.Thread(target=sup.run, daemon=True)
        thread.start()
        try:
            # First picks :4001 (stays connecting), then rotates to :4002 and logs in!
            self.wait_until(lambda: self._relay_state(sup, "192.0.2.10", sid) == "waits", timeout=4.0)
            self.assertEqual(sup.streams[sid].active_url, "ws://10.0.0.2:4002")
            self.assertGreaterEqual(len(probed_orders), 2)
            self.assertEqual(probed_orders[0], ("ws://10.0.0.2:4001", "ws://10.0.0.2:4002"))
            self.assertEqual(probed_orders[1], ("ws://10.0.0.2:4002",))
        finally:
            sup.request_stop()
            thread.join(timeout=3.0)

        # When all addresses stay silent, failover backoff grows slowly instead of thrashing.
        self.mode_file.write_text("always_silent", encoding="utf-8")
        sup2 = lend.Supervisor(
            settings,
            relay_bin=str(self.stub_relay),
            net_probe=probe,
            poll_interval=2.0,
            net_poll_interval=1.0,
            url_reprobe_after=0.2,
            url_reprobe_max=0.8,
            probe_fn=lambda urls: urls[0],
        )
        t2 = threading.Thread(target=sup2.run, daemon=True)
        t2.start()
        try:
            self.wait_until(lambda: sid in sup2.streams and sup2.streams[sid].failover_backoff >= 0.8, timeout=4.0)
        finally:
            sup2.request_stop()
            t2.join(timeout=3.0)

    def test_rst_wedge_restarts_relay(self) -> None:
        self.mode_file.write_text("rst_wedge", encoding="utf-8")
        probe = FakeNetworkProbe(addrs={"192.0.2.10": "eth1"}, routes={"192.0.2.10": "eth1"})
        settings = lend.Settings(
            lines=self._make_lines("192.0.2.10 cell-a"),
            duplicates=(),
            server=None,
            fixed_stream=lend.StreamSpec("fixed", "fixed", ("ws://10.0.0.2:7777",), "pw"),
            state_dir=str(self.tmp),
        )
        sup = lend.Supervisor(settings, relay_bin=str(self.stub_relay), net_probe=probe, net_poll_interval=0.2)
        thread = threading.Thread(target=sup.run, daemon=True)
        thread.start()
        try:
            self.wait_until(
                lambda: self.args_file.exists() and len(self.args_file.read_text().splitlines()) >= 2,
                timeout=6.0,
            )
        finally:
            sup.request_stop()
            thread.join(timeout=3.0)


class ProbeUrlTest(unittest.TestCase):
    def test_picks_first_answering_in_order(self) -> None:
        s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s1.bind(("127.0.0.1", 0))
        s1.listen(1)
        p1 = s1.getsockname()[1]
        self.addCleanup(s1.close)

        closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        closed.bind(("127.0.0.1", 0))
        dead_port = closed.getsockname()[1]
        closed.close()

        chosen = lend.probe_first_answering_url((f"ws://127.0.0.1:{dead_port}", f"ws://127.0.0.1:{p1}"), timeout=0.5)
        self.assertEqual(chosen, f"ws://127.0.0.1:{p1}")


if __name__ == "__main__":
    unittest.main()
