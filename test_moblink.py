"""Run with python3 -m unittest. Runs moblink.sh with stand-ins for ip, pkill and the Moblink streamer."""

import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASH = shutil.which("bash") or "/bin/bash"
FIXED = "192.0.2.1 10\n"
RELAY = "10.0.0.2 1\n"
STUBS = {
    "ip": """case "$*" in
  rule) printf '0:\\tfrom all lookup local\\n'; cat "$STUB/rules" 2> /dev/null ;;
  "-o -4 addr show up") cat "$STUB/addrs" 2> /dev/null ;;
esac""",
    "pkill": 'echo "$*" >> "$STUB/pkill"',
    "moblink-streamer": "exec sleep 600",
}


class RelayListTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.run_dir = self.dir / "run"
        self.run_dir.mkdir()
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, body in STUBS.items():
            (bin_dir / name).write_text("#!/bin/bash\n" + body + "\n")
            (bin_dir / name).chmod(0o755)
        script = (HERE / "moblink.sh").read_text()
        self.assertIn("run=/run/forwarder\n", script)
        (self.dir / "moblink.sh").write_text(script.replace("run=/run/forwarder\n", f"run={self.run_dir}\n"))
        # The list srtla_send used before the helper started again
        (self.run_dir / "uplinks").write_text(FIXED + "10.0.0.9 1\n")
        self.relay(True)
        env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB": str(self.dir),
            "MOBLINK_PASSWORD": "synthetic",
            "STREAM": "t",
        }
        self.helper = subprocess.Popen(  # noqa: S603
            [BASH, self.dir / "moblink.sh", "192.0.2.100", "5000"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.addCleanup(self.stop)

    def stop(self):
        os.killpg(self.helper.pid, signal.SIGTERM)
        self.helper.wait(timeout=10)
        if self.helper.stdout:
            self.helper.stdout.close()

    def relay(self, there):
        (self.dir / "addrs").write_text("7: mob1-Phone    inet 10.0.0.2/32 scope global mob1-Phone\n" if there else "")
        (self.dir / "rules").write_text("300:\tfrom 10.0.0.2 lookup 301\n" if there else "")

    def reloads(self):
        hups = self.dir / "pkill"
        return hups.read_text().count("-HUP -x srtla_send") if hups.exists() else 0

    def wait_for(self, uplinks, reloads):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (self.run_dir / "uplinks").read_text() == uplinks and self.reloads() == reloads:
                return
            time.sleep(0.1)
        self.assertEqual(((self.run_dir / "uplinks").read_text(), self.reloads()), (uplinks, reloads))

    def test_a_list_that_cant_be_written_leaves_the_one_in_use(self):
        # No fixed lines to read: the list in use stays, nothing reloads
        time.sleep(1.5)
        self.assertEqual(((self.run_dir / "uplinks").read_text(), self.reloads()), (FIXED + "10.0.0.9 1\n", 0))
        # The next round tries again, and drops the relay of the streamer that ended
        (self.run_dir / "fixed").write_text(FIXED)
        self.wait_for(FIXED + RELAY, 1)
        self.assertEqual((self.run_dir / "relays").read_text(), "10.0.0.2 mob1-Phone\n")
        # The relay goes while the new list can't be written
        (self.run_dir / "uplinks.new").mkdir()
        self.relay(False)
        time.sleep(1.5)
        self.assertEqual(((self.run_dir / "uplinks").read_text(), self.reloads()), (FIXED + RELAY, 1))
        self.assertEqual((self.run_dir / "relays").read_text(), "10.0.0.2 mob1-Phone\n")
        (self.run_dir / "uplinks.new").rmdir()
        self.wait_for(FIXED, 2)
        self.assertEqual((self.run_dir / "relays").read_text(), "\n")
        self.assertFalse((self.run_dir / "relays.new").exists())


if __name__ == "__main__":
    unittest.main()
