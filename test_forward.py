"""Run with python3 -m unittest. Checks how forward.sh reads ADDITIONAL_ADDRESSES, through its settings check."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
