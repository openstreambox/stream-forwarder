"""Run with python3 -m unittest. Set STREAM_STATUS_TOOLS to the reference tools directory to validate every sample."""

import http.client
import json
import os
import re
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
