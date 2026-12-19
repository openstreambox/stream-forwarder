"""Run with python3 -m unittest. Checks that release.sh stops at a build that failed, with a stand-in for docker."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASH = shutil.which("bash") or "/bin/bash"
DOCKER = """#!/bin/bash
echo "$*" >> "$LOG"
if [ "$1 $2" = "buildx build" ]; then
  [[ " $* " != *" --target $BROKEN "* ]] || exit 1
  while [ $# -gt 0 ]; do
    [ "$1" = --metadata-file ] && echo "$METADATA" > "$2"
    shift
  done
fi
exit 0
"""


class ReleaseTest(unittest.TestCase):
    def release(self, *arguments, broken="none", metadata="{}"):
        """The exit code, the output and the docker commands of release.sh in a folder of its own."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "bin").mkdir()
            (root / "tests").mkdir()
            shutil.copy(HERE / "release.sh", root)
            for name, text in [
                ("bin/docker", DOCKER),
                ("bin/git", "#!/bin/bash\necho 0123\n"),
                ("tests/smoke.sh", '#!/bin/bash\necho "smoke $*" >> "$LOG"\n'),
                ("sources.sh", '#!/bin/bash\necho "sources $*" >> "$LOG"\n'),
            ]:
                (root / name).write_text(text)
                (root / name).chmod(0o755)
            env = {
                "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
                "TMPDIR": folder,
                "LOG": str(root / "log"),
                "BROKEN": broken,
                "METADATA": metadata,
            }
            command = [BASH, root / "release.sh", *arguments]
            done = subprocess.run(command, check=False, env=env, capture_output=True, text=True, timeout=20)  # noqa: S603
            return done.returncode, done.stdout + done.stderr, (root / "log").read_text()

    def test_a_failed_build_ends_the_release(self):
        for arguments in [("2026.01.31",), ("2026.01.31", "push")]:
            for broken in ["base", "forwarder"]:
                with self.subTest(arguments=arguments, broken=broken):
                    code, said, log = self.release(
                        *arguments, broken=broken, metadata='{"containerimage.digest": "sha256:' + "0" * 64 + '"}'
                    )
                    self.assertNotEqual(code, 0)
                    self.assertNotIn("built", said)
                    for later in ["smoke", "sources", "imagetools"]:
                        self.assertNotIn(later, log)

    def test_a_push_needs_the_digests(self):
        for metadata in ["{}", '{"containerimage.digest": ""}', '{"containerimage.digest": "sha256:12"}']:
            with self.subTest(metadata=metadata):
                code, said, log = self.release("2026.01.31", "push", metadata=metadata)
                self.assertNotEqual(code, 0)
                self.assertIn("no digest for the pushed base image", said)
                self.assertNotIn("built", said)
                # The base image has no digest, so the forwarder image is neither built nor pushed.
                self.assertNotIn("--target forwarder", log)
                self.assertNotIn("smoke", log)

    def test_a_local_run_checks_what_it_built(self):
        code, said, log = self.release("2026.01.31")
        self.assertEqual(code, 0, said)
        self.assertIn("smoke stream-forwarder:2026.01.31-forwarder", log)
        self.assertIn("sources stream-forwarder:2026.01.31-forwarder --size", log)
        self.assertNotIn("imagetools", log)


if __name__ == "__main__":
    unittest.main()
