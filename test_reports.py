"""Run with python3 -m unittest.

Set STREAM_STATUS_TOOLS to validate every sample; add STREAM_STATUS_REQUIRE=1 to fail if it is unset.
"""

import http.client
import json
import os
import re
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import metrics
from reports import IDLE, INVALID, STALLED, UNAVAILABLE, VALID_FOR_MS, Line, Reports

if os.environ.get("STREAM_STATUS_TOOLS"):
    sys.path.insert(0, os.environ["STREAM_STATUS_TOOLS"])
    import stream_status
elif os.environ.get("STREAM_STATUS_REQUIRE") == "1":
    raise RuntimeError("STREAM_STATUS_REQUIRE=1 requires STREAM_STATUS_TOOLS to point to stream-status/tools")
else:
    stream_status = None


def finding(status, code):
    return next(f for f in status["findings"] if f["code"] == code)


def checked(status, name):
    return next(c for c in status["checked"] if c["subject"]["id"] == name)["state"]


class ReportsTest(unittest.TestCase):
    def setUp(self):
        self.reports = Reports("test-id", "srtla")

    def sample(self, now, *, lines=None, sent=None, wrong=False, wall=None):
        wall = 1700000000 + now if wall is None else wall
        pages = self.reports.documents(now, wall, wrong, sent, lines or {})
        status = pages["status.json"]
        self.state = pages["state.json"]
        self.assertEqual(self.state["status"], status)
        self.assertEqual(self.state["version"], status["source"]["seq"])
        for page in [self.state, pages["descriptor.json"]]:
            self.assertEqual(page["format"], "stream-components")
            self.assertEqual(page["component"], status["source"]["id"])
            self.assertEqual(page["boot"], status["source"]["boot"])
        if stream_status:
            self.assertEqual(stream_status.validate(status), [])
        return status

    def test_disabled_and_invalid(self):
        self.reports = Reports("test-id", "off")
        off = self.sample(0)
        self.assertEqual(off["live"]["state"], "not_live")
        self.assertEqual(off["findings"], [])
        self.assertEqual(self.state["routes"], [])
        self.assertEqual(self.reports.descriptor["jobs"], [])
        self.reports = Reports("test-id", "invalid")
        invalid = self.sample(2, wrong=True)
        self.assertEqual(invalid["source"]["id"], off["source"]["id"])
        self.assertNotEqual(invalid["source"]["boot"], off["source"]["boot"])
        self.assertEqual(invalid["source"]["seq"], 0)
        self.assertIs(finding(invalid, INVALID)["still_live"], False)
        self.assertEqual(checked(invalid, "sender"), "finding")

    def test_srt_progress_is_local_only(self):
        self.reports = Reports("test-id", "srt", "a" * 32)
        self.assertEqual(checked(self.sample(0, sent=400), "sender"), "unknown")
        status = self.sample(2, sent=500)
        self.assertEqual(status["session_id"], "a" * 32)
        self.assertEqual(status["live"], {"state": "unknown", "since": None})
        self.assertEqual(checked(status, "sender"), "fine")
        self.assertEqual(checked(status, "input"), "unknown")
        self.assertEqual(checked(status, "platform"), "unknown")
        self.assertEqual(len(self.state["routes"]), 2)
        self.sample(6, sent=500)
        stalled = self.sample(8, sent=500)
        self.assertEqual(finding(stalled, STALLED)["severity"], "warning")
        self.assertIsNone(finding(stalled, STALLED)["still_live"])
        self.assertEqual(self.state["routes"], [])
        self.assertEqual(finding(self.sample(10, sent=20), STALLED)["status"], "unknown")
        self.assertEqual(finding(self.sample(12, sent=50), STALLED)["status"], "cleared")

    def test_component_jobs_match_mode(self):
        for mode, jobs in [
            ("srt", ["forward"]),
            ("srtla", ["forward", "bond", "links.use"]),
            ("adapt", ["forward", "bond", "links.use", "encode"]),
        ]:
            descriptor = Reports("test-id", mode, moblink=True, input_protocol="rtmps").descriptor
            self.assertEqual([j["job"] for j in descriptor["jobs"]], jobs)
            ports = descriptor["jobs"][0]["ports"]
            self.assertEqual(ports[0]["protocols"], ["rtmps"])
            self.assertEqual(ports[1]["protocols"], ["srt" if mode == "srt" else "srtla"])

    def test_only_new_acknowledgements_mean_live(self):
        self.reports = Reports("test-id", "adapt")

        def observe(t, count):
            return self.sample(t, lines={"main": None if count is None else Line(True, 6000, count)})

        self.assertEqual(observe(0, 100)["live"]["state"], "unknown")
        live = observe(2, 101)
        self.assertEqual(live["live"]["state"], "live")
        self.assertEqual(live["live"]["since"], live["generated"])
        self.assertEqual(observe(4, 102)["live"], live["live"])
        self.assertEqual(observe(6, None)["live"]["state"], "unknown")
        self.assertEqual(observe(8, 200)["live"]["state"], "unknown")
        self.assertEqual(observe(10, 201)["live"]["state"], "live")
        self.assertEqual(observe(12, 1)["live"]["state"], "unknown")
        self.assertEqual(observe(20, 200)["live"]["state"], "unknown")
        self.assertEqual(self.state["routes"], [])

    def test_line_registration_loss_missing_data_and_recovery(self):
        def observe(t, up):
            line = None if up is None else Line(up, 0, 0)
            return self.sample(t, lines={"main": Line(True, 3000, t), "second": line})

        for t in (0, 2, 4):
            self.assertFalse(observe(t, False)["findings"])
            self.assertEqual(self.state["ports"][-1], {"port": "links", "state": "up"})
        self.assertEqual(checked(observe(6, True), "second"), "fine")
        down = observe(8, False)
        self.assertIs(finding(down, UNAVAILABLE)["still_live"], True)
        self.assertEqual(checked(down, "second"), "finding")
        missing = observe(10, None)
        self.assertEqual(checked(missing, "second"), "unknown")
        self.assertEqual(finding(missing, UNAVAILABLE)["status"], "unknown")
        self.assertEqual(finding(observe(12, True), UNAVAILABLE)["status"], "cleared")
        self.assertFalse(observe(312, True)["findings"])

    def test_idle_uses_continuous_samples_and_hysteresis(self):
        def observe(t, bits=1024, main=3000):
            other = None if bits is None else Line(True, bits, 0)
            return self.sample(t, lines={"main": Line(True, main, t), "second": other})

        for t in range(0, 22, 2):
            self.assertFalse(observe(t, main=1024)["findings"])
        for t in range(22, 38, 2):
            self.assertFalse(observe(t)["findings"])
        observe(38, None)
        for t in range(40, 60, 2):
            self.assertFalse(observe(t)["findings"])
        status = observe(60)
        idle = finding(status, IDLE)
        self.assertEqual(idle["severity"], "info")
        self.assertIs(idle["still_live"], True)
        self.assertEqual(
            {e["key"]: e["value"] for e in idle["evidence"]},
            {"link.tx_rate": 1024, "link.quiet_ms": 20000, "bond.carrying_links": 1},
        )
        self.assertEqual(finding(observe(62, 1800), IDLE)["since"], idle["since"])
        self.assertEqual(finding(observe(64, None), IDLE)["status"], "unknown")
        self.assertEqual(finding(observe(66), IDLE)["status"], "active")
        recovered = finding(observe(68, 2048), IDLE)
        self.assertEqual(recovered["status"], "cleared")
        self.assertEqual(finding(observe(70), IDLE)["since"], recovered["since"])
        self.assertEqual(idle["status"], "active")

    def test_clock_change_and_many_relays(self):
        for t in range(0, 14, 2):
            lines = {f"relay-{i}": Line(False, 0, 0) for i in range(95)}
            status = self.sample(t, lines=lines)
        self.assertEqual(len(status["checked"]), 64)
        self.assertLessEqual(len(status["findings"]), 64)
        moved = self.sample(14, lines=lines, wall=1600000000)
        self.assertTrue(all(f["since"] <= moved["generated"] for f in moved["findings"]))
        self.sample(16, lines={"main": Line(True, 10000, 50)}, wall=1600000002)
        stepped = self.sample(18, lines={"main": Line(True, 10000, 60)})
        self.assertFalse(any(f["code"] == UNAVAILABLE for f in stepped["findings"]))
        self.assertEqual(finding(stepped, STALLED)["status"], "cleared")

    def test_named_lines_carry_a_label(self):
        lines = {"main": Line(True, 4096, 1), "second": Line(False, 0, 1), "line-3": Line(True, 4096, 1)}
        self.reports.documents(0, 1700000000, False, None, lines, {"second": "cell-a"})
        lines = {"main": Line(True, 4096, 2), "second": Line(False, 0, 1), "line-3": Line(True, 4096, 2)}
        pages = self.reports.documents(10, 1700000010, False, None, lines, {"second": "cell-a"})
        status = pages["status.json"]
        if stream_status:
            self.assertEqual(stream_status.validate(status), [])
        subjects = {c["subject"]["id"]: c["subject"] for c in status["checked"]}
        self.assertEqual(subjects["second"], {"kind": "link", "id": "second", "label": "cell-a"})
        self.assertEqual(subjects["main"], {"kind": "link", "id": "main"})
        self.assertEqual(subjects["line-3"], {"kind": "link", "id": "line-3"})
        self.assertEqual(finding(status, UNAVAILABLE)["subject"], subjects["second"])


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name)
        for override in [
            patch.dict(os.environ, {}, clear=True),
            patch.object(metrics, "RUN", self.run_dir),
            patch.object(metrics, "MODE", "srtla"),
            patch.object(metrics.Handler, "token", None),
            patch.object(metrics.Handler, "reports", None),
            patch.object(metrics.Handler, "text", ""),
        ]:
            override.start()
            self.addCleanup(override.stop)

    def test_a_wrong_port_does_not_end_the_metrics(self):
        for value, port in [
            ("", 9099),
            ("1", 1),
            ("65535", 65535),
            ("0", None),
            ("65536", None),
            ("http", None),
            ("9099\n", None),
            ("9" * 5000, None),
        ]:
            with self.subTest(value=value), patch.dict(os.environ, METRICS_PORT=value):
                self.assertEqual(metrics.port("METRICS_PORT", "9099"), port)
        (self.run_dir / "wrong").touch()
        with patch.object(metrics, "SRTLA_PORT", None):
            self.assertIn("stream_forwarder_state 3\n", metrics.Stream().page())

    def test_bad_settings_fail_closed(self):
        self.assertEqual(metrics.report_settings(), (None, None))
        for settings in [
            {"STREAM_STATUS_ID": "abc"},
            {"STREAM_STATUS_ID": "test.host"},
            {"STREAM_STATUS_ID": "x" * 65},
            {"STREAM_STATUS_TOKEN": "a" * 64},
            {"STREAM_STATUS_ID": "test", "STREAM_SESSION_ID": "abcd"},
            {"STREAM_STATUS_ID": "test", "STREAM_STATUS_TOKEN": "short"},
        ]:
            with patch.dict(os.environ, settings), self.assertRaises(ValueError):
                metrics.report_settings()

    def test_one_scrape_privacy_and_line_identity(self):
        os.environ.update(
            STREAM_STATUS_ID="forwarder-test",
            STREAM="private-stream",
            MOBLINK="on",
            SOURCE_URL="rtmps://media.example/private?pass=secret",
            SRTLA_URL="srtla://host:5000",
        )
        reports, token = metrics.report_settings()
        self.assertFalse(token)
        stream = metrics.Stream()
        (self.run_dir / "fixed").write_text("192.0.2.1 10\n192.0.2.4 1\n192.0.2.5 1\n")
        relays = self.run_dir / "relays"
        relays.write_text("192.0.2.2 mob1-Phone\n192.0.2.3 mob2-Phone\n")
        link = {"up": 1, "stall_gated": 0, "bitrate_bytes_per_second": 256, "srtla_ack_entries_total": 9}
        answer = {f"192.0.2.{n}": link for n in range(1, 6)}
        with patch.object(metrics, "links", return_value=answer) as scrape:
            text = stream.page()
            metrics.publish(reports, stream)
            scrape.assert_called_once()
            self.assertIn('stream_forwarder_line_bits_per_second{line="Phone 2"} 2048', text)
            self.assertIn('stream_forwarder_mode{mode="srtla"} 1', text)
            relays.write_text("192.0.2.3 mob2-Phone\n")
            link["srtla_ack_entries_total"] += 1
            text = stream.page()
            self.assertIn('stream_forwarder_line_up{line="Phone 2"} 1', text)
            self.assertIn('stream_forwarder_line_up{line="line 3"} 1', text)
            self.assertEqual(set(stream.observed), {"main", "second", "line-3", "relay-2"})
            metrics.publish(reports, stream)
            self.assertEqual(scrape.call_count, 2)
        folder = self.run_dir / "status"
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        pages = {file.name: json.loads(file.read_text()) for file in folder.iterdir()}
        self.assertEqual(pages["status.json"], pages["state.json"]["status"])
        self.assertEqual(pages["state.json"]["version"], pages["status.json"]["source"]["seq"])
        if stream_status:
            self.assertEqual(stream_status.validate(pages["status.json"]), [])
        self.assertNotIn("endpoints", pages["descriptor.json"])
        self.assertEqual(checked(pages["status.json"], "line-3"), "fine")
        self.assertEqual(checked(pages["status.json"], "relay-2"), "fine")
        self.assertEqual(pages["status.json"]["live"]["state"], "live")
        for private in ["192.0.2.", "private", "Phone", "mob2", "secret", "://", "media.example"]:
            self.assertNotIn(private, json.dumps(pages))

    def test_names_label_lines_but_not_report_ids(self):
        os.environ["STREAM_STATUS_ID"] = "forwarder-test"
        reports, _ = metrics.report_settings()
        stream = metrics.Stream()
        hostile = ['x"} 1', "a{b", "a=b", "\\n", "123", "Main", "second", "cell-a", "x" * 33]
        addresses = [f"192.0.2.{n}" for n in range(1, 4 + len(hostile))]
        (self.run_dir / "fixed").write_text("".join(f"{a} 1\n" for a in addresses))
        # The main line never takes a name, the second has one, the third none, then names that can't be labels
        (self.run_dir / "names").write_text("\n".join(["evil", "cell-a", "", *hostile]) + "\n")
        (self.run_dir / "relays").write_text("192.0.2.99 mob1-cell-a\n")
        link = {"up": 1, "stall_gated": 0, "bitrate_bytes_per_second": 256, "srtla_ack_entries_total": 9}
        with patch.object(metrics, "links", return_value=dict.fromkeys([*addresses, "192.0.2.99"], link)):
            text = stream.page()
            metrics.publish(reports, stream)
        lines = re.findall(r'^stream_forwarder_line_up\{line="([^"]*)"\} 1$', text, re.M)
        defaults = [f"line {n}" for n in range(4, 4 + len(hostile))]
        self.assertEqual(lines, ["main", "cell-a", "line 3", *defaults, "cell-a 2"])
        self.assertEqual(text.count("\n"), len(text.splitlines()))
        self.assertEqual(len(re.findall(r"^stream_forwarder_line_up", text, re.M)), len(lines))
        status = json.loads((self.run_dir / "status" / "status.json").read_text())
        subjects = [c["subject"] for c in status["checked"] if c["subject"]["kind"] == "link"]
        ids = ["main", "second", "line-3", *(d.replace(" ", "-") for d in defaults), "relay-1"]
        self.assertEqual([subject["id"] for subject in subjects], ids)
        self.assertEqual([subject.get("label") for subject in subjects], [None, "cell-a", *[None] * (len(ids) - 2)])
        for name in [*hostile[:4], "evil", "Main", "x" * 33]:
            self.assertNotIn(name, text)
            self.assertNotIn(json.dumps(name)[1:-1], json.dumps(status))

    def test_a_skipped_further_line_is_down(self):
        stream = metrics.Stream()
        (self.run_dir / "fixed").write_text("192.0.2.1 10\n192.0.2.3 1\n")
        (self.run_dir / "names").write_text("\ncell-b\n")
        # Someone else had these addresses at the start. A name that can't be a label falls back to the place.
        (self.run_dir / "skipped").write_text("192.0.2.2 cell-a\n192.0.2.4 cell-b\n\n")
        link = {"up": 1, "stall_gated": 0, "bitrate_bytes_per_second": 256, "srtla_ack_entries_total": 9}
        with patch.object(metrics, "links", return_value=dict.fromkeys(["192.0.2.1", "192.0.2.3"], link)):
            text = stream.page()
        lines = re.findall(r'^stream_forwarder_line_up\{line="([^"]*)"\} (\d)$', text, re.M)
        self.assertEqual(lines, [("main", "1"), ("cell-b", "1"), ("cell-a", "0"), ("line 4", "0")])
        self.assertIn("stream_forwarder_state 2", text)

    def test_a_line_that_is_down_sends_nothing(self):
        stream = metrics.Stream()
        (self.run_dir / "fixed").write_text("192.0.2.1 10\n192.0.2.2 1\n")
        # srtla_send goes on reporting the last bitrate of a line it lost.
        link = {"up": 1, "stall_gated": 0, "bitrate_bytes_per_second": 256, "srtla_ack_entries_total": 9}
        with patch.object(metrics, "links", return_value={"192.0.2.1": {**link, "up": 0}, "192.0.2.2": link}):
            text = stream.page()
        self.assertIn('stream_forwarder_line_bits_per_second{line="main"} 0\n', text)
        self.assertIn("stream_forwarder_bits_per_second 2048\n", text)

    def test_reports_name_a_skipped_line_and_a_standstill_beside_it(self):
        stream, reports = metrics.Stream(), Reports("test-id", "srtla")
        (self.run_dir / "fixed").write_text("192.0.2.1 10\n")
        (self.run_dir / "skipped").write_text("192.0.2.2 cell-a\n")
        link = {"up": 1, "stall_gated": 0, "bitrate_bytes_per_second": 256}
        for now in range(0, 24, 2):
            answer = {"192.0.2.1": {**link, "srtla_ack_entries_total": min(now, 10)}}
            with patch.object(metrics, "links", return_value=answer):
                stream.page()
            documents = reports.documents(now, 1700000000 + now, False, None, stream.observed, stream.labels)
            status = documents["status.json"]
            self.assertEqual(documents["state.json"]["status"], status)
            self.assertEqual(documents["state.json"]["version"], status["source"]["seq"])
            if stream_status:
                self.assertEqual(stream_status.validate(status), [])
            if now == 10:
                self.assertEqual(status["live"]["state"], "live")
                self.assertEqual(finding(status, UNAVAILABLE)["subject"]["id"], "second")
        self.assertEqual(finding(status, STALLED)["status"], "active")

    def test_partial_or_failed_scrape_is_unknown(self):
        (self.run_dir / "fixed").write_text("192.0.2.1 10\n")
        stream = metrics.Stream()
        with patch("http.client.HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = (
                b'srtla_send_link_up{ip="192.0.2.1"} 1\n'
                b'srtla_send_link_bitrate_bytes_per_second{ip="192.0.2.1"} NaN\n'
                b'srtla_send_link_rtt_ms{ip="192.0.2.1"} broken\n'
            )
            stream.page()
            self.assertEqual(stream.observed, {"main": None})
            response.status = 503
            self.assertFalse(metrics.links())
            connect.return_value.request.side_effect = TimeoutError
            self.assertFalse(metrics.links())

    def test_http_and_file_agreement_authentication_and_expiry(self):
        os.environ["STREAM_STATUS_ID"] = "test-id"
        reports, metrics.Handler.token = metrics.report_settings()
        stream = metrics.Stream()
        metrics.Handler.text = stream.page()
        metrics.publish(reports, stream)
        server = metrics.Server(("127.0.0.1", 0), metrics.Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(path, status, token=""):
            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            try:
                connection.request("GET", path, headers={"Authorization": "Bearer " + token} if token else {})
                response = connection.getresponse()
                self.assertEqual(response.status, status)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                body = response.read()
                if status != 200:
                    self.assertFalse(body)
                return body
            finally:
                connection.close()

        get("/status.json", 404)
        self.assertEqual(get("/metrics", 200).decode(), metrics.Handler.text)
        token = os.environ["STREAM_STATUS_TOKEN"] = "a" * 64
        reports, metrics.Handler.token = metrics.report_settings()
        metrics.publish(reports, stream)
        for path, name in metrics.REPORT_PATHS.items():
            get(path, 401)
            get(path, 401, "b" * 64)
            get(path + "?token=" + token, 401)
            body = get(path, 200, token)
            self.assertEqual(body, get(path, 200, token))
            self.assertEqual(body, (self.run_dir / "status" / name).read_bytes())
            self.assertNotIn(token.encode(), body)
        stamp, pages = metrics.Handler.reports
        metrics.Handler.reports = stamp - VALID_FOR_MS / 1000, pages
        get("/sc/state", 503, token)
        get("/metrics", 200)
        get("/unknown", 404, token)

    def test_suspected_stall_prometheus_page(self):
        (self.run_dir / "fixed").write_text("192.0.2.1 10\n")
        recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        recv_sock.bind(("127.0.0.1", 0))
        recv_sock.setblocking(False)
        send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(recv_sock.close)
        self.addCleanup(send_sock.close)
        addr = recv_sock.getsockname()

        stream = metrics.Stream()
        stream.progress_sock = recv_sock
        link = {"up": 1, "stall_gated": 0, "bitrate_bytes_per_second": 256}
        now, wall = 100.0, 1700000100.0

        def scrape(acks, queued, sent=None, *, end=False, step=2.0, slow_http=0.0):
            nonlocal now, wall
            now += step
            wall += step
            if sent is not None or end:
                body = (f"total_size={sent}\n" if sent is not None else "") + ("progress=end\n" if end else "")
                send_sock.sendto(body.encode(), addr)
            ans = {"192.0.2.1": {**link, "srtla_ack_entries_total": acks, "data_packets_queued_total": queued}}
            times = iter([now, now + slow_http])
            with (
                patch.object(metrics, "links", return_value=ans),
                patch.object(metrics.time, "monotonic", side_effect=lambda: next(times, now + slow_http)),
                patch.object(metrics.time, "time", return_value=wall),
            ):
                return stream.page()

        self.assertIn("stream_forwarder_suspected_stall -1\n", scrape(10, 10, 1000))
        healthy = scrape(20, 20, 2000)
        self.assertIn("stream_forwarder_suspected_stall 0\n", healthy)
        self.assertIn("stream_forwarder_state 2\n", healthy)
        self.assertNotIn("suspected_stall_since_timestamp_seconds", healthy)

        stall_wall = int(wall + 2)
        for i in range(10):
            text = scrape(20, 20, 3000 + i * 1000)
            self.assertIn("stream_forwarder_suspected_stall 0\n", text)
        stalled = scrape(20, 20, 14000)
        self.assertIn("stream_forwarder_suspected_stall 1\n", stalled)
        self.assertIn(f"stream_forwarder_suspected_stall_since_timestamp_seconds {stall_wall}\n", stalled)
        self.assertIn("stream_forwarder_state 1\n", stalled)
        self.assertIn('stream_forwarder_line_up{line="main"} 1\n', stalled)

        # A slow HTTP scrape (> STALL_GAP) forces unknown instead of trusting stale data.
        self.assertIn("stream_forwarder_suspected_stall -1\n", scrape(20, 20, 15000, slow_http=6.0))
        # Re-establish healthy delivery and recover cleanly.
        self.assertIn("stream_forwarder_suspected_stall -1\n", scrape(20, 20, 16000))
        recovered = scrape(30, 30, 17000)
        self.assertIn("stream_forwarder_suspected_stall 0\n", recovered)
        self.assertNotIn("suspected_stall_since_timestamp_seconds", recovered)
        # Clean ffmpeg exit (progress=end) resets to unknown.
        self.assertIn("stream_forwarder_suspected_stall -1\n", scrape(30, 30, 17000, end=True))

    def test_progress_socket_is_local_and_only_in_srtla(self):
        send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(send_sock.close)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]
        with patch.object(metrics, "METRICS_PORT", free_port):
            psock = metrics.open_progress_socket()
            self.assertIsNotNone(psock)
            if psock is None:
                return
            self.addCleanup(psock.close)
            self.assertEqual(psock.gettimeout(), 0.0)
            self.assertEqual(metrics.drain_progress(psock), (None, False))
            send_sock.sendto(b"total_size=42\n", ("127.0.0.1", free_port))
            self.assertEqual(metrics.drain_progress(psock), (42, False))
        # Only MODE=srtla emits suspected_stall or binds the progress socket.
        for mode in ("srt", "adapt", "off"):
            with patch.object(metrics, "MODE", mode), patch.object(metrics, "links", return_value={}):
                self.assertIsNone(metrics.open_progress_socket())
                self.assertNotIn("suspected_stall", metrics.Stream().page())


class StallTrackerTest(unittest.TestCase):
    @staticmethod
    def line(acks, queued, *, up=1, gated=0):
        return {
            "up": up,
            "stall_gated": gated,
            "srtla_ack_entries_total": acks,
            "data_packets_queued_total": queued,
        }

    def arm(self, tracker, *, start=0.0):
        self.assertEqual(
            tracker.step(start, 1700000000 + start, {"a": self.line(10, 10)}, 1000),
            (metrics.STALL_UNKNOWN, None),
        )
        self.assertEqual(
            tracker.step(start + 2, 1700000002 + start, {"a": self.line(20, 20)}, 2000),
            (metrics.STALL_OK, None),
        )

    def test_healthy_stream_reports_ok(self):
        tracker = metrics.StallTracker()
        self.arm(tracker)
        for i in range(1, 20):
            t = 2 + 2 * i
            res = tracker.step(t, 1700000000 + t, {"a": self.line(20 + 10 * i, 20 + 10 * i)}, 2000 + 1000 * i)
            self.assertEqual(res, (metrics.STALL_OK, None))

    def test_slow_stream_batched_acks_never_stalls(self):
        # Measured 1-frame-per-3s cadence: sent and queued grow every 3 s, ACKs jump by 10 every 30 s.
        tracker = metrics.StallTracker()
        acks = queued = sent = 0
        self.assertEqual(tracker.step(0, 1700000000, {"a": self.line(0, 0)}, 0), (metrics.STALL_UNKNOWN, None))
        for t in range(2, 100, 2):
            frame = t % 6 in (2, 0)
            if frame:
                queued += 1
                sent += 800
            if t in (36, 66, 96):
                acks += 10
            res = tracker.step(t, 1700000000 + t, {"a": self.line(acks, queued)}, sent if frame else None)
            self.assertEqual(res, (metrics.STALL_OK, None), f"unexpected state at t={t}")

    def test_stalled_reports_suspected_with_since_and_recovers(self):
        for recovery in ("acks", "queued"):
            with self.subTest(recovery=recovery):
                tracker = metrics.StallTracker()
                self.arm(tracker)
                # Standstill starts at t=4 (wall=1700000004).
                for i in range(10):
                    t = 4 + 2 * i
                    self.assertEqual(
                        tracker.step(t, 1700000000 + t, {"a": self.line(20, 20)}, 3000 + 1000 * i),
                        (metrics.STALL_OK, None),
                    )
                # At t=24 (20 s elapsed), suspected stall becomes 1 with start timestamp.
                self.assertEqual(
                    tracker.step(24, 1700000024, {"a": self.line(20, 20)}, 14000),
                    (metrics.STALL_SUSPECTED, 1700000004),
                )
                # Wall clock stepping backwards clamps since so it is never in the future.
                self.assertEqual(
                    tracker.step(26, 1600000000, {"a": self.line(20, 20)}, 15000),
                    (metrics.STALL_SUSPECTED, 1600000000),
                )
                # Recovery via ACKs or queued packets clears immediately.
                line = self.line(30, 20) if recovery == "acks" else self.line(20, 21)
                self.assertEqual(tracker.step(28, 1600000002, {"a": line}, 16000), (metrics.STALL_OK, None))

    def test_missing_incomplete_stale_and_quiet_source(self):
        # Missing HTTP scrape clears delivery proof (restarted exporter at 0,0 must stay unknown, never stalled/ok).
        tracker = metrics.StallTracker()
        self.arm(tracker)
        self.assertEqual(tracker.step(4, 1700000004, {}, 3000), (metrics.STALL_UNKNOWN, None))
        for i in range(15):
            t = 6 + 2 * i
            self.assertEqual(
                tracker.step(t, 1700000000 + t, {"a": self.line(0, 0)}, 4000 + 1000 * i),
                (metrics.STALL_UNKNOWN, None),
            )

        # Missing any required field on a line is unknown and clears delivery proof.
        for field in metrics.STALL_FIELDS:
            with self.subTest(missing=field):
                tr = metrics.StallTracker()
                self.arm(tr)
                partial = dict(self.line(20, 20))
                del partial[field]
                self.assertEqual(tr.step(4, 1700000004, {"a": partial}, 3000), (metrics.STALL_UNKNOWN, None))
                self.assertEqual(tr.step(6, 1700000006, {"a": self.line(0, 0)}, 4000), (metrics.STALL_UNKNOWN, None))
                for i in range(12):
                    t = 8 + 2 * i
                    self.assertEqual(
                        tr.step(t, 1700000000 + t, {"a": self.line(0, 0)}, 5000 + 1000 * i),
                        (metrics.STALL_UNKNOWN, None),
                    )

        # Missing local progress (None > STALL_INPUT_WINDOW) is unknown, never ok or stalled.
        tr = metrics.StallTracker()
        self.arm(tr)
        for t in (4, 6):
            self.assertEqual(tr.step(t, 1700000000 + t, {"a": self.line(20, 20)}, None), (metrics.STALL_OK, None))
        for t in (8, 10, 12):
            self.assertEqual(tr.step(t, 1700000000 + t, {"a": self.line(20, 20)}, None), (metrics.STALL_UNKNOWN, None))

        # Quiet source (sent arrives unchanged) or no ungated up line is ok (not a silent stall).
        tr = metrics.StallTracker()
        self.arm(tr)
        for i in range(15):
            t = 4 + 2 * i
            self.assertEqual(tr.step(t, 1700000000 + t, {"a": self.line(20, 20)}, 2000), (metrics.STALL_OK, None))
        for flags in ({"up": 0, "gated": 0}, {"up": 1, "gated": 1}):
            tr = metrics.StallTracker()
            self.arm(tr)
            for i in range(15):
                t = 4 + 2 * i
                self.assertEqual(
                    tr.step(t, 1700000000 + t, {"a": self.line(20, 20, **flags)}, 3000 + 1000 * i),
                    (metrics.STALL_OK, None),
                )

    def test_counter_drop_and_line_change_restart_window(self):
        # Drop in acks, queued or sent after 18 s of standstill clears proof and restarts window.
        for kind in ("acks", "queued", "sent"):
            with self.subTest(drop=kind):
                tr = metrics.StallTracker()
                self.arm(tr)
                for i in range(10):
                    t = 4 + 2 * i
                    self.assertEqual(
                        tr.step(t, 1700000000 + t, {"a": self.line(20, 20)}, 3000 + 1000 * i),
                        (metrics.STALL_OK, None),
                    )
                if kind == "acks":
                    ans, sent = {"a": self.line(5, 20)}, 14000
                elif kind == "queued":
                    ans, sent = {"a": self.line(20, 5)}, 14000
                else:
                    ans, sent = {"a": self.line(20, 20)}, 500
                self.assertEqual(tr.step(24, 1700000024, ans, sent), (metrics.STALL_UNKNOWN, None))
                # Without new delivery, stays unknown even after > 20 s flat.
                for i in range(1, 13):
                    t = 24 + 2 * i
                    self.assertEqual(
                        tr.step(t, 1700000000 + t, ans, sent + 1000 * i),
                        (metrics.STALL_UNKNOWN, None),
                    )
                # Fresh ACK re-arms, and then a full new 20 s window is required.
                rearmed = {
                    "a": self.line(
                        ans["a"]["srtla_ack_entries_total"] + 10,
                        ans["a"]["data_packets_queued_total"] + 10,
                    )
                }
                self.assertEqual(tr.step(50, 1700000050, rearmed, sent + 14000), (metrics.STALL_OK, None))
                for i in range(10):
                    t = 52 + 2 * i
                    self.assertEqual(
                        tr.step(t, 1700000000 + t, rearmed, sent + 15000 + 1000 * i),
                        (metrics.STALL_OK, None),
                    )
                self.assertEqual(
                    tr.step(72, 1700000072, rearmed, sent + 26000),
                    (metrics.STALL_SUSPECTED, 1700000052),
                )

        # Losing the delivering line while keeping an idle line clears proof (stays unknown).
        tr = metrics.StallTracker()
        self.assertEqual(
            tr.step(0, 1700000000, {"a": self.line(10, 10), "b": self.line(0, 0)}, 1000),
            (metrics.STALL_UNKNOWN, None),
        )
        self.assertEqual(
            tr.step(2, 1700000002, {"a": self.line(20, 20), "b": self.line(0, 0)}, 2000),
            (metrics.STALL_OK, None),
        )
        self.assertEqual(tr.step(4, 1700000004, {"b": self.line(0, 0)}, 3000), (metrics.STALL_UNKNOWN, None))
        for i in range(1, 14):
            t = 4 + 2 * i
            self.assertEqual(
                tr.step(t, 1700000000 + t, {"b": self.line(0, 0)}, 3000 + 1000 * i),
                (metrics.STALL_UNKNOWN, None),
            )

    def test_sampling_gap_restarts_window(self):
        tr = metrics.StallTracker()
        self.arm(tr)
        for i in range(10):
            t = 4 + 2 * i
            self.assertEqual(
                tr.step(t, 1700000000 + t, {"a": self.line(20, 20)}, 3000 + 1000 * i),
                (metrics.STALL_OK, None),
            )
        # Gap of 6 s (> STALL_GAP=5 s) resets window and clears delivery proof.
        self.assertEqual(tr.step(28, 1700000028, {"a": self.line(20, 20)}, 14000), (metrics.STALL_UNKNOWN, None))
        self.assertEqual(tr.step(30, 1700000030, {"a": self.line(20, 20)}, 15000), (metrics.STALL_UNKNOWN, None))
        # Re-delivering re-arms and needs a fresh 20 s window.
        self.assertEqual(tr.step(32, 1700000032, {"a": self.line(30, 30)}, 16000), (metrics.STALL_OK, None))
        for i in range(10):
            t = 34 + 2 * i
            self.assertEqual(
                tr.step(t, 1700000000 + t, {"a": self.line(30, 30)}, 17000 + 1000 * i),
                (metrics.STALL_OK, None),
            )
        self.assertEqual(
            tr.step(54, 1700000054, {"a": self.line(30, 30)}, 28000),
            (metrics.STALL_SUSPECTED, 1700000034),
        )

    def test_one_of_several_lines_alive_never_stalls(self):
        tr = metrics.StallTracker()
        self.assertEqual(
            tr.step(0, 1700000000, {"a": self.line(10, 10), "b": self.line(10, 10)}, 1000),
            (metrics.STALL_UNKNOWN, None),
        )
        self.assertEqual(
            tr.step(2, 1700000002, {"a": self.line(20, 20), "b": self.line(20, 20)}, 2000),
            (metrics.STALL_OK, None),
        )
        # Line a freezes while line b advances (alternating acks and queued).
        b_acks = b_queued = 20
        for i in range(1, 18):
            t = 2 + 2 * i
            if i % 2:
                b_queued += 5
            else:
                b_acks += 10
            ans = {"a": self.line(20, 20), "b": self.line(b_acks, b_queued)}
            self.assertEqual(tr.step(t, 1700000000 + t, ans, 2000 + 1000 * i), (metrics.STALL_OK, None))
        # Once both lines freeze while at least one is up, suspected stall fires after 20 s.
        frozen = {"a": self.line(20, 20, up=0), "b": self.line(b_acks, b_queued, up=1)}
        start = 38
        for i in range(10):
            t = start + 2 * i
            self.assertEqual(tr.step(t, 1700000000 + t, frozen, 20000 + 1000 * i), (metrics.STALL_OK, None))
        self.assertEqual(
            tr.step(start + 20, 1700000000 + start + 20, frozen, 31000),
            (metrics.STALL_SUSPECTED, 1700000000 + start),
        )


class ConformanceTest(unittest.TestCase):
    """Verify stream-status v0 conformance and component state parity across lifecycle events."""

    def _assert_pages(self, pages, *, reader=None, at_ms=0, expected_seq=None, expected_boot=None):
        status = pages["status.json"]
        state = pages["state.json"]
        descriptor = pages["descriptor.json"]
        self.assertEqual(state["status"], status)
        self.assertEqual(state["version"], status["source"]["seq"])
        self.assertEqual(state["component"], status["source"]["id"])
        self.assertEqual(state["boot"], status["source"]["boot"])
        self.assertEqual(descriptor["component"], status["source"]["id"])
        self.assertEqual(descriptor["boot"], status["source"]["boot"])
        if expected_seq is not None:
            self.assertEqual(status["source"]["seq"], expected_seq)
        if expected_boot is not None:
            self.assertEqual(status["source"]["boot"], expected_boot)
        if stream_status:
            self.assertEqual(stream_status.validate(status), [])
            if reader is not None:
                self.assertEqual(reader.receive(at_ms, status), "accepted")
                view = reader.view(at_ms)
                self.assertTrue(view["fresh"])
                self.assertEqual(view["live"], status["live"]["state"])
                self.assertEqual(view["seq"], status["source"]["seq"])
                self.assertEqual(view["missed"], 0)
                self.assertEqual(view["rejected"], 0)
                self.assertEqual(view["ignored"], 0)
        return status

    def test_require_env_enforces_reference_validator(self):
        if os.environ.get("STREAM_STATUS_REQUIRE") == "1":
            self.assertIsNotNone(stream_status)
        if stream_status is None:
            return
        invalid = {
            "format": "stream-status",
            "v": 0,
            "source": {"id": "test-id", "boot": "b1", "seq": 0},
            "generated": "2026-11-14T21:00:00Z",
            "valid_for_ms": VALID_FOR_MS,
            "live": {"state": "not_live", "since": "2026-11-14T21:00:00Z"},
            "findings": [
                {
                    "code": UNAVAILABLE,
                    "subject": {"kind": "link", "id": "second"},
                    "status": "active",
                    "severity": "warning",
                    "since": "2026-11-14T21:00:00Z",
                    "still_live": True,
                }
            ],
            "checked": [],
        }
        self.assertTrue(stream_status.validate(invalid))

    def test_fault_and_recovery_lifecycle_conformance(self):
        reports = Reports("forwarder-ci-01", "srtla", "a" * 32, moblink=True)
        reader = stream_status.Reader() if stream_status else None
        seq = 0
        at_ms = 0

        def step(now, lines, *, labels=None, wrong=False):
            nonlocal seq, at_ms
            pages = reports.documents(now, 1700000000 + now, wrong, None, lines, labels)
            status = self._assert_pages(
                pages,
                reader=reader,
                at_ms=at_ms,
                expected_seq=seq,
                expected_boot=reports.boot,
            )
            seq += 1
            at_ms += 2000
            return status

        # 1. Startup and registration grace for a new second line.
        step(0, {"main": Line(True, 4096, 10), "second": Line(False, 0, 0)}, labels={"second": "cell-a"})
        s_live = step(2, {"main": Line(True, 4096, 20), "second": Line(False, 0, 0)}, labels={"second": "cell-a"})
        self.assertEqual(s_live["live"]["state"], "live")
        self.assertEqual(checked(s_live, "second"), "unknown")
        self.assertEqual(s_live["findings"], [])

        # 2. Second line finishes registration, then fails and recovers.
        s_up = step(4, {"main": Line(True, 4096, 30), "second": Line(True, 2500, 5)}, labels={"second": "cell-a"})
        self.assertEqual(checked(s_up, "second"), "fine")
        s_down = step(6, {"main": Line(True, 4096, 40), "second": Line(False, 0, 5)}, labels={"second": "cell-a"})
        self.assertEqual(finding(s_down, UNAVAILABLE)["status"], "active")
        self.assertIs(finding(s_down, UNAVAILABLE)["still_live"], True)
        s_rec = step(8, {"main": Line(True, 4096, 50), "second": Line(True, 2500, 8)}, labels={"second": "cell-a"})
        self.assertEqual(finding(s_rec, UNAVAILABLE)["status"], "cleared")

        # 3. Dynamic registration change: a Moblink relay joins, fails past grace, then leaves.
        step(10, {"main": Line(True, 4096, 60), "second": Line(True, 2500, 10), "relay-1": Line(False, 0, 0)})
        step(14, {"main": Line(True, 4096, 70), "second": Line(True, 2500, 12), "relay-1": Line(False, 0, 0)})
        s_rel_down = step(
            16, {"main": Line(True, 4096, 80), "second": Line(True, 2500, 14), "relay-1": Line(False, 0, 0)}
        )
        self.assertTrue(
            any(
                f["code"] == UNAVAILABLE and f["subject"]["id"] == "relay-1" and f["status"] == "active"
                for f in s_rel_down["findings"]
            )
        )
        s_rel_gone = step(18, {"main": Line(True, 4096, 90), "second": Line(True, 2500, 16)})
        self.assertTrue(
            any(
                f["code"] == UNAVAILABLE and f["subject"]["id"] == "relay-1" and f["status"] == "cleared"
                for f in s_rel_gone["findings"]
            )
        )

        # 4. Idle connected period (20 s continuous <= 1024 bit/s) with hysteresis and recovery.
        acks = 100
        for now in range(20, 42, 2):
            acks += 10
            s_idle = step(now, {"main": Line(True, 4096, acks), "second": Line(True, 512, 16)})
        self.assertEqual(finding(s_idle, IDLE)["status"], "active")
        self.assertEqual(
            finding(step(42, {"main": Line(True, 4096, acks + 10), "second": Line(True, 1800, 16)}), IDLE)["status"],
            "active",
        )
        self.assertEqual(
            finding(step(44, {"main": Line(True, 4096, acks + 20), "second": Line(True, 2048, 20)}), IDLE)["status"],
            "cleared",
        )

        # 5. Forwarding stall (ACKs freeze > 5 s) and recovery.
        frozen = acks + 20
        for now in (46, 48, 50, 52):
            s_stall = step(now, {"main": Line(True, 4096, frozen), "second": Line(True, 2048, 20)})
        self.assertEqual(s_stall["live"]["state"], "unknown")
        self.assertEqual(finding(s_stall, STALLED)["status"], "active")
        self.assertEqual(finding(s_stall, STALLED)["severity"], "warning")
        s_resumed = step(54, {"main": Line(True, 4096, frozen + 15), "second": Line(True, 2048, 25)})
        self.assertEqual(s_resumed["live"]["state"], "live")
        self.assertEqual(finding(s_resumed, STALLED)["status"], "cleared")

        # 6. Process restart with same source_id, fresh boot token and seq reset to 0.
        restarted = Reports("forwarder-ci-01", "srtla", "a" * 32, moblink=True)
        self.assertNotEqual(restarted.boot, reports.boot)
        pages_restart = restarted.documents(0, 1700000056, False, None, {"main": Line(True, 4096, 1)})
        self._assert_pages(
            pages_restart,
            reader=reader,
            at_ms=at_ms,
            expected_seq=0,
            expected_boot=restarted.boot,
        )
        if reader is not None:
            self.assertEqual(reader.view(at_ms)["restarts"], 1)

    def test_published_files_and_state_sequence_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            env = {"STREAM_STATUS_ID": "forwarder-disk-01"}
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(metrics, "RUN", run_dir),
                patch.object(metrics, "MODE", "srtla"),
                patch.object(metrics.Handler, "token", None),
                patch.object(metrics.Handler, "reports", None),
                patch.object(metrics.Handler, "text", ""),
            ):
                reports, _ = metrics.report_settings()
                stream = metrics.Stream()
                reader = stream_status.Reader() if stream_status else None
                (run_dir / "fixed").write_text("192.0.2.1 10\n")
                (run_dir / "skipped").write_text("192.0.2.2 cell-a\n")
                link = {"up": 1, "stall_gated": 0, "bitrate_bytes_per_second": 512}

                for seq, acks in enumerate((10, 20, 30, 30, 30, 30, 45)):
                    now = float(seq * 2)
                    wall = 1700000000.0 + now
                    answer = {"192.0.2.1": {**link, "srtla_ack_entries_total": acks}}
                    with (
                        patch.object(metrics, "links", return_value=answer),
                        patch.object(metrics.time, "monotonic", return_value=now),
                        patch.object(metrics.time, "time", return_value=wall),
                    ):
                        stream.page()
                        metrics.publish(reports, stream)
                    folder = run_dir / "status"
                    pages = {
                        name: json.loads((folder / name).read_text())
                        for name in ("status.json", "state.json", "descriptor.json")
                    }
                    self._assert_pages(
                        pages,
                        reader=reader,
                        at_ms=seq * 2000,
                        expected_seq=seq,
                        expected_boot=reports.boot,
                    )
