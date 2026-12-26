"""Run with python3 -m unittest. Checks how forward.sh reads its settings, through its settings check."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar

HERE = Path(__file__).resolve().parent
BASH = shutil.which("bash") or "/bin/bash"
FIELD = "t_additional_addresses"
BAD_WEIGHT = "the weight of entry {} in " + FIELD + " has to be a whole number from 1 to 10"
BAD_NAME = (
    "the name of entry {} in " + FIELD + " has to have 1 to 32 letters, digits, dots, underscores or hyphens,"
    " at least one of them a letter"
)
TAKEN = "the name of entry {} in " + FIELD + " is taken: every name only once, and not main or second"
SHAPE = "entry {} in " + FIELD + " has to look like: address name weight"
START = "entry {} in " + FIELD + " has to start with an IPv4 address"


def check(addresses, **settings):
    env = {
        "PATH": f"{HERE}:{os.environ['PATH']}",
        "STREAM": "t",
        "MODE": "srtla",
        "SOURCE_URL": "rtmp://127.0.0.1:1935/t",
        "SRTLA_URL": "srtla://192.0.2.1:5000",
        "ADDITIONAL_ADDRESSES": addresses,
        **settings,
    }
    # Fixed arguments, only the environment changes
    command = [BASH, HERE / "forward.sh", "check"]
    done = subprocess.run(command, check=False, env=env, capture_output=True, text=True, timeout=10)  # noqa: S603
    return done.returncode, done.stdout + done.stderr


class AddressListTest(unittest.TestCase):
    def test_lists_that_pass(self):
        for addresses in [
            "192.0.2.10 cell-a 3, 192.0.2.11 cell-b",
            "192.0.2.10 cell-a 192.0.2.11 10",
            "192.0.2.10 5,192.0.2.11 Starlink_2",
            "192.0.2.10 cell.a 1, 192.0.2.11 4g 10, 192.0.2.12",
            "192.0.2.10 " + "a" * 32,
            # Lists from before names and weights
            "none",
            "",
            "192.0.2.10",
            "192.0.2.10 192.0.2.11",
            "192.0.2.10,192.0.2.11 , 192.0.2.10,",
        ]:
            with self.subTest(addresses=addresses):
                self.assertEqual(check(addresses), (0, ""))
        self.assertEqual(check("", SECOND_ADDRESS="192.0.2.10 cell-a 2"), (0, ""))
        # srt has one line only and doesn't look at the list.
        self.assertEqual(check("192.0.2.10 main 99", MODE="srt", SRT_URL="srt://192.0.2.1:4000"), (0, ""))

    def test_refusals_name_the_field_never_the_value(self):
        for addresses, said in [
            ("cell-a 192.0.2.10", START.format(1)),
            ("192.0.2.10 cell-a, 3", START.format(2)),
            ("192.0.2.10 cell-a, cell-b", START.format(2)),
            ("192.0.2.10 cell-a, 192.0.2.11 cell-b 2 3", SHAPE.format(2)),
            ("192.0.2.10 cell-a cell-b", SHAPE.format(1)),
            ("192.0.2.10 3 cell-a", SHAPE.format(1)),
            ("192.0.2.10 cell-a, 192.0.2.11 cell-a", TAKEN.format(2)),
            ("192.0.2.10 Cell-A, 192.0.2.11 cell-a", TAKEN.format(2)),
            ("192.0.2.10 main", TAKEN.format(1)),
            ("192.0.2.10 MAIN", TAKEN.format(1)),
            ("192.0.2.10 second", TAKEN.format(1)),
            ("192.0.2.10 cell-a 0", BAD_WEIGHT.format(1)),
            ("192.0.2.10 cell-a 11", BAD_WEIGHT.format(1)),
            ("192.0.2.10 cell-a 1.5", BAD_WEIGHT.format(1)),
            ("192.0.2.10 cell-a -2", BAD_WEIGHT.format(1)),
            ("192.0.2.10 cell-a +3", BAD_WEIGHT.format(1)),
            ("192.0.2.10 03", BAD_WEIGHT.format(1)),
            # A name needs a letter, so whatever looks like a number or an address is a weight, or a new entry.
            ("192.0.2.10 12345", BAD_WEIGHT.format(1)),
            ("192.0.2.10 192.0.2.300", BAD_WEIGHT.format(1)),
            ("192.0.2.10 1.2.3", BAD_WEIGHT.format(1)),
            ("192.0.2.10 " + "a" * 33, BAD_NAME.format(1)),
            ("192.0.2.10 cell/a", BAD_NAME.format(1)),
        ]:
            with self.subTest(addresses=addresses):
                # The whole output is a fixed text, so nothing of the value can be in it.
                self.assertEqual(check(addresses), (1, said + "\n"))

    def test_injection_is_refused(self):
        for name in ['cell"a', "cell'a", "cell{a}", "a=b", "x}", "$(id)", "`id`", "a\\nb", "a;b"]:
            with self.subTest(name=name):
                self.assertEqual(check(f"192.0.2.10 {name} 2"), (1, BAD_NAME.format(1) + "\n"))
        self.assertEqual(check("192.0.2.10 cell-a\n192.0.2.11 }"), (1, FIELD + " has to be on one line\n"))


def number(name, low, high):
    return f"{name} has to be a whole number from {low} to {high}"


class SettingsTest(unittest.TestCase):
    """Settings that would otherwise only fail once the stream should go out, or never say why."""

    adapt: ClassVar = {"MODE": "adapt"}
    moblink: ClassVar = {"MOBLINK": "on", "MOBLINK_PASSWORD": "synthetic", "LAN_GATEWAY": "192.0.2.254"}

    def assert_passes(self, **settings):
        with self.subTest(settings=settings):
            self.assertEqual(check("", **settings), (0, ""))

    def assert_refused(self, said, **settings):
        with self.subTest(settings=settings):
            # The whole output is a fixed text, so nothing of the value can be in it.
            self.assertEqual(check("", **settings), (1, said + "\n"))

    def test_settings_that_pass(self):
        for settings in [
            {"LATENCY_MS": "0"},
            {"LATENCY_MS": "120000"},
            # Compose passes a variable without a value on as an empty one.
            {"LATENCY_MS": "", "LOCAL_PORT": "", "METRICS_PORT": "", "MOBLINK": ""},
            {**self.adapt, "LATENCY_MS": "100"},
            {**self.adapt, "LATENCY_MS": "10000", "MAX_KBPS": "8000", "MIN_KBPS": "3000", "FPS": "60"},
            # adapt only looks at its own latency if it has one.
            {**self.adapt, "LATENCY_MS": "20000", "ADAPT_LATENCY_MS": "2000"},
            {**self.adapt, "MAX_KBPS": "3000", "MIN_KBPS": "3000", "PRESET": "veryfast"},
            # Only adapt encodes.
            {"MAX_KBPS": "1", "FPS": "59.94", "PRESET": "none"},
            {"SOURCE_TIMEOUT_MS": ""},
            {"SOURCE_TIMEOUT_MS": "1000"},
            {"SOURCE_TIMEOUT_MS": "60000", "MODE": "srt", "SRT_URL": "srt://192.0.2.1:4000"},
            # adapt doesn't read the source with ffmpeg.
            {**self.adapt, "SOURCE_TIMEOUT_MS": "5s"},
            self.moblink,
            {**self.moblink, "MOBLINK_PORT": "7778", "MOBLINK_WEIGHT": "10"},
            # off looks at nothing but the port of its metrics.
            {"MODE": "off", "MOBLINK": "on", "LATENCY_MS": "2s", "SOURCE_TIMEOUT_MS": "5s", "SRTLA_URL": "none"},
        ]:
            self.assert_passes(**settings)

    def test_numbers(self):
        for value in ["2s", "2000ms", "-1", "1.5", "0x7d0", "02000", " 2000", "2000\n", "120001", "9" * 30, "a[0]"]:
            self.assert_refused(number("LATENCY_MS", 0, 120000), LATENCY_MS=value)
        for value in ["0", "99", "10001", "2s"]:
            self.assert_refused(number("LATENCY_MS", 100, 10000), **self.adapt, LATENCY_MS=value)
            self.assert_refused(number("ADAPT_LATENCY_MS", 100, 10000), **self.adapt, ADAPT_LATENCY_MS=value)
        for value in ["0", "999", "60001", "5000000", "5s", "1.5", "-1000", "05000", "5000\n", "9" * 30, "a[0]"]:
            for mode in [{}, {"MODE": "srt", "SRT_URL": "srt://192.0.2.1:4000"}]:
                self.assert_refused(number("SOURCE_TIMEOUT_MS", 1000, 60000), **mode, SOURCE_TIMEOUT_MS=value)
        for value in ["0", "65536", "http", "6000/udp"]:
            self.assert_refused(number("LOCAL_PORT", 1, 65535), LOCAL_PORT=value)
            self.assert_refused(number("METRICS_PORT", 1, 65535), METRICS_PORT=value)
            self.assert_refused(number("METRICS_PORT", 1, 65535), MODE="off", METRICS_PORT=value)
        self.assert_refused("LOCAL_PORT and METRICS_PORT have to be different", LOCAL_PORT="9099")

    def test_encoder(self):
        for value in ["299", "30001", "8M", ""]:
            if value:
                self.assert_refused(number("MAX_KBPS", 300, 30000), **self.adapt, MAX_KBPS=value)
                self.assert_refused(number("MIN_KBPS", 300, 30000), **self.adapt, MIN_KBPS=value)
        self.assert_refused("MIN_KBPS can't be higher than MAX_KBPS", **self.adapt, MAX_KBPS="3000", MIN_KBPS="3001")
        for value in ["0", "59.94", "60000/1001", "241"]:
            self.assert_refused(number("FPS", 1, 240), **self.adapt, FPS=value)
        # The preset becomes a part of the pipeline.
        for value in ["Superfast", "superfast ! fakesink", "fast\nslow", "9"]:
            self.assert_refused("PRESET has to be an x264 preset from ultrafast to placebo", **self.adapt, PRESET=value)

    def test_moblink(self):
        for change, said in [
            ({"MOBLINK": "yes"}, "MOBLINK has to be on or off"),
            ({"MOBLINK_PASSWORD": ""}, "MOBLINK=on needs a MOBLINK_PASSWORD"),
            ({"LAN_GATEWAY": ""}, "MOBLINK=on needs an IPv4 address in LAN_GATEWAY"),
            ({"LAN_GATEWAY": "192.0.2.256"}, "MOBLINK=on needs an IPv4 address in LAN_GATEWAY"),
            ({"MOBLINK_PORT": "70000"}, number("MOBLINK_PORT", 1, 65535)),
            ({"MOBLINK_WEIGHT": "11"}, number("MOBLINK_WEIGHT", 1, 10)),
            ({"MOBLINK_PORT": "9099"}, "MOBLINK_PORT has to be different from LOCAL_PORT and METRICS_PORT"),
            ({"MOBLINK_PORT": "6000"}, "MOBLINK_PORT has to be different from LOCAL_PORT and METRICS_PORT"),
        ]:
            self.assert_refused(said, **{**self.moblink, **change})

    def test_srt_needs_no_local_or_relay_port(self):
        srt = {"MODE": "srt", "SRT_URL": "srt://192.0.2.1:4000"}
        # srt opens neither the port of srtla_send nor that of the relays.
        self.assert_passes(**srt, METRICS_PORT="6000")
        self.assert_passes(**srt, LOCAL_PORT="0")
        self.assert_passes(**srt, MOBLINK="on", LAN_GATEWAY="192.0.2.254")
        self.assert_passes(**srt, **self.moblink, MOBLINK_PORT="9099", MOBLINK_WEIGHT="0")
        # It still takes its route over the LAN.
        self.assert_refused("MOBLINK has to be on or off", **srt, MOBLINK="yes")
        self.assert_refused("MOBLINK=on needs an IPv4 address in LAN_GATEWAY", **srt, MOBLINK="on")
        self.assert_refused(number("METRICS_PORT", 1, 65535), **srt, METRICS_PORT="0")

    def test_passphrase_and_stream_id(self):
        address = "srtla://192.0.2.1:5000?"
        for options in [
            "passphrase=" + "a" * 10,
            "passphrase=" + "a" * 79,
            # Only + % and & mean something else in an address.
            "passphrase=a b#c=d?e/f\\g\"h'i$(j)`k`@@SECRET_STREAMID@@",
            # 10 bytes
            "passphrase=" + "\u00e4" * 5,
            "streamid=" + "a" * 512,
            "streamid=" + "%41" * 512,
            "streamid=publish/a%20b&pbkeylen=32&passphrase=" + "a" * 32,
        ]:
            self.assert_passes(SRTLA_URL=address + options)
        for options, said in [
            ("passphrase=" + "a" * 9, "the passphrase in {} has to have 10 to 79 characters"),
            ("passphrase=" + "a" * 80, "the passphrase in {} has to have 10 to 79 characters"),
            # 80 bytes
            ("passphrase=" + "\u00e4" * 40, "the passphrase in {} has to have 10 to 79 characters"),
            ("passphrase=", "the passphrase in {} has to have 10 to 79 characters"),
            ("passphrase=abcdefghij%20", "the passphrase in {} can't contain + or %"),
            ("passphrase=abcde+fghij", "the passphrase in {} can't contain + or %"),
            (
                "passphrase=abcde&fghij",
                "the options in {} have to look like name=value&name=value, and no value can contain a &",
            ),
            ("passphrase=abcdefghij ", "the passphrase in {} can't start or end with a space"),
            ("passphrase= abcdefghij", "the passphrase in {} can't start or end with a space"),
            # A line break copied along from a password manager
            (
                "passphrase=abcdefghij\n",
                "{} can't contain line breaks, tabs or other control characters",
            ),
            ("Passphrase=abcdefghij", "passphrase in {} has to be written in lowercase"),
            ("PBKEYLEN=16", "pbkeylen in {} has to be written in lowercase"),
            ("StreamID=a", "streamid in {} has to be written in lowercase"),
            ("pbkeylen=128", "pbkeylen in {} has to be 0, 16, 24 or 32"),
            ("streamid=a%0Ab", "the stream ID in {} can't contain control characters"),
            ("streamid=a%00b", "the stream ID in {} can't contain control characters"),
            ("streamid=" + "a" * 513, "the stream ID in {} can't have more than 512 characters"),
        ]:
            self.assert_refused(said.format("t_srtla_url"), SRTLA_URL=address + options)


class CommandLineTest(unittest.TestCase):
    def ffmpeg_arguments(self, *, full, **settings):
        """What run gives to ffmpeg, with the defaults at the top of forward.sh. full: srt mode with a stream ID"""
        script = (HERE / "forward.sh").read_text(encoding="utf-8")
        defaults = re.findall(r"^: \"\$\{.*$", script, re.MULTILINE)
        [run] = re.findall(r"^run\(\) \{\n.*?^\}", script, re.MULTILINE | re.DOTALL)
        optional = re.findall(r"^ +((?:progress|ffmpeg_streamid)=\(-.*\))$", script, re.MULTILINE)
        self.assertEqual(len(optional), 2)
        arrays = optional if full else ["progress=()", "ffmpeg_streamid=()"]
        with tempfile.TemporaryDirectory() as folder:
            ffmpeg, written = Path(folder) / "ffmpeg", Path(folder) / "arguments"
            ffmpeg.write_text(f"#!{BASH}\nprintf '%s\\0' \"$@\" > '{written}'\n", encoding="utf-8")
            ffmpeg.chmod(0o755)
            lines = [*defaults, *arrays, "passphrase= streamid= target=srt://target", run, "run"]
            env = {"PATH": f"{folder}:{os.environ['PATH']}", "STREAM": "t", "MODE": "srtla", **settings}
            command = [BASH, "-uc", "\n".join(lines)]
            subprocess.run(command, check=True, env=env, capture_output=True, timeout=10)  # noqa: S603
            return written.read_bytes().decode().split("\0")[:-1]

    def test_source_timeout(self):
        command = (
            "-nostdin -hide_banner -loglevel error -rw_timeout {} -analyzeduration 5000000"
            " -f live_flv -dts_delta_threshold 108000 -i @@SECRET_SOURCE_URL@@"
            " -map 0:v:0 -map 0:a? -c copy -muxdelay 0 -muxpreload 0 -flush_packets 1 -latency 2000000 -pkt_size 1316{}"
            " -f mpegts srt://target"
        )
        # ffmpeg takes microseconds.
        for settings, timeout in [
            ({}, "5000000"),
            ({"SOURCE_TIMEOUT_MS": ""}, "5000000"),
            ({"SOURCE_TIMEOUT_MS": "1000"}, "1000000"),
            ({"SOURCE_TIMEOUT_MS": "60000"}, "60000000"),
        ]:
            with self.subTest(settings=settings):
                self.assertEqual(self.ffmpeg_arguments(full=False, **settings), command.format(timeout, "").split())
                options = " -srt_streamid @@SECRET_STREAMID@@ -progress pipe:1 -stats_period 0.5"
                self.assertEqual(self.ffmpeg_arguments(full=True, **settings), command.format(timeout, options).split())

    def test_srtla_uses_udp_progress_on_metrics_port(self):
        script = (HERE / "forward.sh").read_text(encoding="utf-8")
        self.assertIn(
            '[ "$MODE" = srtla ] && progress=(-progress "udp://127.0.0.1:$METRICS_PORT" -stats_period 0.5)',
            script,
        )


class FollowLinesTest(unittest.TestCase):
    """The main line follows the route of the host, but never at the cost of a line that works."""

    def follow(self, main, listed, route, up, held=(), failing=(), then=()):
        """The address list after the start and some looks, and the main address each time srtla_send was told.

        up: 0 or 1 for each line in the metrics. held: what the host has. failing: for each look but the last, the file
        that can't be put in place then. At the start the first try to put the names in place fails every time.
        then: route, up, held and failing file of further looks, which come instead of the last one.
        """
        script = (HERE / "forward.sh").read_text(encoding="utf-8")
        [choose] = re.findall(r"^  lines=\(\) .*?^  done$", script, re.MULTILINE | re.DOTALL)
        [first] = re.findall(r"^  until write_lines.*$", script, re.MULTILINE)
        functions = re.findall(r"^(?:write|follow)_lines\(\) \{\n.*?^\}", script, re.MULTILINE | re.DOTALL)
        self.assertEqual(len(functions), 2)
        with tempfile.TemporaryDirectory() as folder:
            run_dir = Path(folder)
            looks = []
            for path, states, there, file in [
                *((route, up, held, file) for file in (failing if then else (*failing, "none"))),
                *then,
            ]:
                text = "".join(
                    f'stream_forwarder_line_up{{line="{name}"}} {state}\n'
                    for name, state in zip(["main", "cell-a", "cell-b"], states, strict=False)
                )
                forms = [a if " " in a else f"{a}/24 brd 192.0.2.255" for a in there]
                addresses = "".join(f"2: eth0    inet {form}\n" for form in forms)
                looks.append(f"mock_route='{path}' mock_addresses='{addresses}' broken={file}")
                looks.append(f"printf %s '{text}' > /run/forwarder/metrics; follow_lines")
            lines = [
                "say() { :; }",
                """ip() {
                  if [ "$2" = route ]; then
                    [ -z "$mock_route" ] || echo "192.0.2.100 via 192.0.2.254 dev eth0 src $mock_route uid 0"
                  else
                    [ -n "$mock_addresses" ] && printf %s "$mock_addresses"
                  fi
                }""",
                'mv() { [ "${2##*/}" != "$broken" ] && command mv "$@"; }',
                f"pkill() {{ echo \"$* $(head -n 1 '{folder}/uplinks')\" >> '{folder}/told'; }}",
                f"ip=192.0.2.100 main={main} addresses_field={FIELD} broken=",
                f"additional=({' '.join(listed)}) names=(cell-a cell-b cell-c) weights=(3 1 2)",
                *[choose, *functions, "sleep() { broken=; }", "broken=names", first],
                *looks,
            ]
            command = [BASH, "-uc", "\n".join(lines).replace("/run/forwarder", folder)]
            subprocess.run(command, check=False, capture_output=True, timeout=10)  # noqa: S603
            uplinks = (run_dir / "uplinks").read_text(encoding="utf-8")
            self.assertEqual((run_dir / "fixed").read_text(encoding="utf-8"), uplinks)
            told = (run_dir / "told").read_text(encoding="utf-8") if (run_dir / "told").exists() else ""
            heard = re.findall(r"^-HUP -x srtla_send (\S+) 10$", told, re.MULTILINE)
            self.assertEqual(len(heard), told.count("\n"))
            given = (run_dir / "names").read_text(encoding="utf-8").split("\n")
            return [f"{u} {n}".strip() for u, n in zip(uplinks.splitlines(), given, strict=False)], heard

    def test_main_line(self):
        a, b, main, new = "192.0.2.10", "192.0.2.11", "192.0.2.1", "192.0.2.2"
        same = ["192.0.2.1 10", "192.0.2.10 3 cell-a"]
        moved = ["192.0.2.2 10", "192.0.2.10 3 cell-a"]
        late = ["192.0.2.1 10", "192.0.2.11 1 cell-b", "192.0.2.10 3 cell-a"]
        for case, before, lines, told in [
            ("nothing changed", (main, [a], main, "11", [main, a]), same, 0),
            ("new address", (main, [a], new, "01", [new, a]), moved, 1),
            ("new address, only line", (main, [], new, "0", [new]), ["192.0.2.2 10"], 1),
            # A line can be shown as down for one missing answer. Changing it now could cut the stream.
            ("other route, main line still has its address", (main, [], new, "0", [main, new]), ["192.0.2.1 10"], 1),
            ("other route, main line works", (main, [], new, "1", [main, new]), ["192.0.2.1 10"], 0),
            ("other route, point-to-point", (main, [], new, "0", [f"{main} peer 192.0.2.254/32"]), ["192.0.2.1 10"], 1),
            ("like the start of another address", (main, [], new, "0", ["192.0.2.12"]), ["192.0.2.2 10"], 1),
            ("other route, addresses unknown", (main, [], new, "0"), ["192.0.2.1 10"], 1),
            ("route over a further line", (main, [a], a, "01", [a]), same, 1),
            ("no route", (main, [a], "", "00", [a]), same, 1),
            ("further line is down", (main, [a], main, "10", [main]), same, 1),
            # The further line had its address first and stands in as the main line.
            ("main line comes late", (a, [a, b], main, "11", [main, a, b]), late, 1),
            ("listed twice", (a, [a, b, a], main, "11", [main, a, b]), late, 1),
            # srtla_send isn't told before the list is there, and the next look tries again.
            ("no names", (main, [a], new, "01", [new, a], ["names"]), moved, 1),
            ("no list", (main, [a], new, "01", [new, a], ["uplinks", "uplinks"]), moved, 1),
        ]:
            with self.subTest(case=case):
                found, heard = self.follow(*before)
                self.assertEqual((found, len(heard)), (lines, told))

    def test_main_line_comes_back(self):
        """The address of the main line is gone for a moment, and the route takes another one of the host meanwhile.

        Once that one has taken over, it stays as long as the host has it. It may be the only one that works.
        """
        a, main, other = "192.0.2.10", "192.0.2.1", "192.0.2.2"
        stayed, moved = ["192.0.2.1 10", "192.0.2.10 3 cell-a"], ["192.0.2.2 10", "192.0.2.10 3 cell-a"]
        gone, both, without = [other, a], [main, other, a], [main, a]
        works, dead = (main, "11", both, "none"), (main, "01", both, "none")
        missed = (main, "00", both, "none")
        for case, first, then, lines, heard in [
            # srtla_send never heard of the other address, and the stream is fine again.
            ("before the list was there", "uplinks", [works], stayed, []),
            ("before any of it was there", "names", [works], stayed, []),
            ("the other one works", "none", [works, works], moved, [other]),
            # srtla_send looks again while a line is down, and finds the same list.
            ("the other one is down", "none", [dead, dead, dead], moved, [other] * 4),
            ("missing answers", "none", [missed, works, missed, missed, works], moved, [other] * 4),
            ("only a further line is down", "none", [(main, "10", both, "none")] * 2, moved, [other] * 3),
            ("the other one is gone", "none", [(main, "01", without, "none"), works], stayed, [other, main]),
            # The metrics ask for the address that wasn't put in place, and show the main line as down.
            (
                "the other one is gone for a moment, no list",
                "none",
                [(main, "01", without, "uplinks"), dead, works, works],
                moved,
                [other],
            ),
        ]:
            with self.subTest(case=case):
                self.assertEqual(self.follow(main, [a], other, "01", gone, [first], then), (lines, heard))


class LogTest(unittest.TestCase):
    def test_run_log_stays_small_and_ends_with_the_last_error(self):
        script = (HERE / "forward.sh").read_text(encoding="utf-8")
        [keep_log] = re.findall(r"^keep_log\(\) \{\n.*?^\}", script, re.MULTILINE | re.DOTALL)
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "run.log"
            function = keep_log.replace("/run/forwarder/run.log", str(log))
            for lines, kept in [(0, 0), (1, 1), (999, 999), (1000, 1), (2500, 501)]:
                with self.subTest(lines=lines):
                    text = "".join(f"error {number} " + "x" * 2000 + "\n" for number in range(1, lines + 1))
                    command = [BASH, "-c", f"{function}\nkeep_log"]
                    subprocess.run(command, check=True, input=text, text=True, timeout=10)  # noqa: S603
                    written = log.read_text(encoding="utf-8").splitlines()
                    self.assertEqual(len(written), kept)
                    if kept:
                        self.assertTrue(written[-1].startswith(f"error {lines} "))
                        self.assertEqual(max(map(len, written)), 1000)


if __name__ == "__main__":
    unittest.main()
