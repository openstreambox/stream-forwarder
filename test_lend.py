"""Run with python3 -m unittest. Checks lend.py settings, IDs, untrusted server parsing and supervision."""

import http.server
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any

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
            {"LEND_ID": "a1b2c3d4_host-01"},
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
            (
                {"LEND_URL": "", "LEND_TOKEN": ""},
                "set either LEND_URL or LEND_STREAM_URL",
            ),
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
            (
                {"LEND_TOKEN": ""},
                "LEND_URL needs a LEND_TOKEN",
            ),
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
            (
                {"LEND_ID": "x"},
                "LEND_ID needs 4 to 64 letters, digits, underscores or hyphens",
            ),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                code, out = run_check(**overrides)
                self.assertEqual((code, out), (1, expected + "\n"))
                self.assertNotIn(secret_token, out)
                self.assertNotIn(secret_pw, out)


class LineIdPersistenceTest(unittest.TestCase):
    def test_state_file_persists_and_differs_across_installations(self) -> None:
        lines, _ = lend.parse_line_entries("192.0.2.10 cell-a, 192.0.2.11")
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            first = lend.resolve_line_ids(lines, "", d1)
            second = lend.resolve_line_ids(lines, "", d1)
            other = lend.resolve_line_ids(lines, "", d2)
            self.assertEqual([x.line_id for x in first], [x.line_id for x in second])
            self.assertNotEqual([x.line_id for x in first], [x.line_id for x in other])
            for item in first:
                uuid.UUID(item.line_id)
            mode = (Path(d1) / "ids.json").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)
            # Named line keeps its UUID when its IP changes.
            moved, _ = lend.parse_line_entries("192.0.2.99 cell-a, 192.0.2.11")
            after_move = lend.resolve_line_ids(moved, "", d1)
            self.assertEqual(after_move[0].line_id, first[0].line_id)

    def test_lend_id_derives_stable_distinct_uuids(self) -> None:
        lines, _ = lend.parse_line_entries("192.0.2.10 cell-a, 192.0.2.11")
        a1 = lend.resolve_line_ids(lines, "host-alpha", "/nonexistent")
        a2 = lend.resolve_line_ids(lines, "host-alpha", "/nonexistent")
        b1 = lend.resolve_line_ids(lines, "host-beta", "/nonexistent")
        self.assertEqual([x.line_id for x in a1], [x.line_id for x in a2])
        self.assertNotEqual([x.line_id for x in a1], [x.line_id for x in b1])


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
        streams, skipped = lend.parse_server_response(body)
        self.assertEqual(skipped, 0)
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
        streams, skipped = lend.parse_server_response(json.dumps(payload).encode())
        self.assertEqual(skipped, 0)
        self.assertEqual(len(streams), 4)
        self.assertEqual(len(streams[0].urls), 4)

    def test_broken_responses_are_rejected(self) -> None:
        sid = str(uuid.uuid4())
        bad_bodies: list[bytes] = [
            b"x" * (lend.MAX_RESPONSE_BYTES + 1),
            b"{not json",
            b"[]",
            b"{}",
            json.dumps({"to": "nope"}).encode(),
            json.dumps({"to": [{"id": "not-a-uuid", "urls": ["ws://10.0.0.1:1"], "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": "ws://10.0.0.1:1", "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": [], "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": [123], "password": "pw"}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": ["ws://10.0.0.1:1"], "password": ""}]}).encode(),
            json.dumps({"to": [{"id": sid, "urls": ["ws://10.0.0.1:1"], "password": "a\nb"}]}).encode(),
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

    def test_stream_with_only_non_private_urls_is_skipped(self) -> None:
        body = json.dumps(
            {"to": [{"id": str(uuid.uuid4()), "name": "Bad", "urls": ["ws://127.0.0.1:9999"], "password": "pw"}]}
        ).encode()
        streams, skipped = lend.parse_server_response(body)
        self.assertEqual(streams, ())
        self.assertEqual(skipped, 1)


class FakeNetworkProbe(lend.NetworkProbe):
    def __init__(self, addrs: dict[str, str], routes: dict[str, str | None]) -> None:
        super().__init__()
        self.addrs = dict(addrs)
        self.routes = dict(routes)

    def up_ipv4_addresses(self) -> tuple[dict[str, str], dict[str, int]]:
        return dict(self.addrs), {dev: i + 1 for i, dev in enumerate(self.addrs.values())}

    def route_device(self, source_ip: str, dest_ip: str | None = None) -> str | None:
        return self.routes.get(source_ip)


class MockControlServer:
    def __init__(self) -> None:
        self.status = 200
        self.body: bytes = b'{"to":[]}'
        self.headers: dict[str, str] = {}
        self.hang = False
        self.redirect_hit = False
        self.requests: list[tuple[str, dict[str, Any]]] = []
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
                    parent.requests.append((auth, json.loads(raw.decode())))
                    hang = parent.hang
                    status = parent.status
                    body = parent.body
                    extra = dict(parent.headers)
                if hang:
                    parent.unblock.wait(timeout=15)
                    return
                self.send_response(status)
                for key, val in extra.items():
                    self.send_header(key, val)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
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
    def test_no_redirects_and_size_limit_and_abort(self) -> None:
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
        time.sleep(0.15)
        client.abort()
        self.assertTrue(done.wait(timeout=2.0))
        self.assertTrue(errors)
        self.assertLess(time.monotonic() - t0, 1.5)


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
if mode == "ok":
    print("[INFO  moblink_relay] Status: Connected to streamer", file=sys.stderr, flush=True)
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

    def test_server_lifecycle_errors_auth_route_and_hung_shutdown(self) -> None:
        srv = MockControlServer()
        self.addCleanup(srv.close)
        stream_id = str(uuid.uuid4())
        probe = FakeNetworkProbe(
            addrs={"192.0.2.10": "eth1", "192.0.2.11": "eth2"},
            routes={"192.0.2.10": "eth1", "192.0.2.11": "eth0"},
        )
        lines, _ = lend.parse_line_entries("192.0.2.10 cell-a, 192.0.2.11 cell-b")
        lines = lend.resolve_line_ids(lines, "test-install", str(self.tmp))
        settings = lend.Settings(
            lines=lines,
            duplicates=(),
            server=lend.ServerTarget("http", "127.0.0.1", srv.port, "/lend", "tok-abc"),
            fixed_stream=None,
            lend_id="test-install",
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
            probe_fn=lambda urls: urls[-1],
        )
        thread = threading.Thread(target=sup.run, daemon=True)
        thread.start()

        # 1. Only cell-a starts (cell-b falls through to eth0 -> paused). Uses selected second URL and -first-pw.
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

        # 3. Server returns 500 and then garbage -> changes nothing, same relay PID stays.
        for bad_status, bad_body in [(500, b"boom"), (200, b"not-json")]:
            srv.status, srv.body = bad_status, bad_body
            before_count = len(srv.requests)
            self.wait_until(lambda n=before_count: len(srv.requests) >= n + 2)
            self.assertEqual(sup.relays[("192.0.2.10", stream_id)].proc.pid, pid_a1)

        # 4. Wrong password is reported and preserved despite immediate "Connecting to streamer" log.
        self.mode_file.write_text("wrong_pw", encoding="utf-8")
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

    def test_rst_wedge_restarts_relay(self) -> None:
        self.mode_file.write_text("rst_wedge", encoding="utf-8")
        probe = FakeNetworkProbe(addrs={"192.0.2.10": "eth1"}, routes={"192.0.2.10": "eth1"})
        lines, _ = lend.parse_line_entries("192.0.2.10 cell-a")
        lines = lend.resolve_line_ids(lines, "wedge-test", str(self.tmp))
        settings = lend.Settings(
            lines=lines,
            duplicates=(),
            server=None,
            fixed_stream=lend.StreamSpec("fixed", "fixed", ("ws://10.0.0.2:7777",), "pw"),
            lend_id="wedge-test",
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
