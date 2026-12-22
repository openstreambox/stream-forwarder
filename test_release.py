"""Run with python3 -m unittest. Checks with a stand-in for docker that release.sh stops at a bad build or digest."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
IMAGE = "ghcr.io/openstreambox/stream-forwarder"
BASE = "sha256:" + "0" * 64
FORWARDER = "sha256:" + "f" * 64

BASH = shutil.which("bash") or "/bin/bash"
DOCKER = """#!/bin/bash
echo "$*" >> "$LOG"
if [ "$1 $2" = "buildx build" ]; then
  [[ " $* " != *" --target $BROKEN "* ]] || exit 1
  while [ $# -gt 0 ]; do
    [ "$1" = --target ] && target=$2
    if [ "$1" = --metadata-file ]; then
      metadata=METADATA_$target
      echo "${!metadata}" > "$2"
    fi
    shift
  done
fi
exit 0
"""


def metadata(digest):
    """Buildx metadata with this digest as JSON text."""
    return json.dumps({"containerimage.digest": digest})


class ReleaseTest(unittest.TestCase):
    def release(self, *arguments, broken="none", base="{}", forwarder="{}"):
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
                "METADATA_base": base,
                "METADATA_forwarder": forwarder,
            }
            command = [BASH, root / "release.sh", *arguments]
            done = subprocess.run(command, check=False, env=env, capture_output=True, text=True, timeout=20)  # noqa: S603
            return done.returncode, done.stdout + done.stderr, (root / "log").read_text()

    def test_a_failed_build_ends_the_release(self):
        for arguments in [("2026.01.31",), ("2026.01.31", "push")]:
            for broken in ["base", "forwarder"]:
                with self.subTest(arguments=arguments, broken=broken):
                    code, said, log = self.release(
                        *arguments, broken=broken, base=metadata(BASE), forwarder=metadata(FORWARDER)
                    )
                    self.assertNotEqual(code, 0)
                    self.assertNotIn("built", said)
                    for later in ["smoke", "sources", "imagetools"]:
                        self.assertNotIn(later, log)

    def test_a_push_needs_the_digests(self):
        for base in ["{}", metadata(""), metadata("sha256:12")]:
            with self.subTest(base=base):
                code, said, log = self.release("2026.01.31", "push", base=base, forwarder=metadata(FORWARDER))
                self.assertNotEqual(code, 0)
                self.assertIn("no digest for the pushed base image", said)
                self.assertNotIn("built", said)
                # The base image has no digest, so the forwarder image is neither built nor pushed.
                self.assertNotIn("--target forwarder", log)
                self.assertNotIn("smoke", log)

    def test_a_push_takes_only_a_full_digest(self):
        # Bash's $(…) would drop the trailing newlines and the NUL and leave a digest that looks right.
        broken = [
            BASE + "\n",
            BASE + "\n\n",
            BASE[:-1] + "\0" + BASE[-1],
            BASE + "\0",
            " " + BASE,
            BASE.upper(),
            "sha256:" + "0" * 63,
            "sha256:" + "0" * 65,
            "sha512:" + "0" * 64,
            "0" * 64,
            BASE + "\nsha256:" + "1" * 64,
            None,
            64,
            [BASE],
        ]
        for which in ["base", "forwarder"]:
            for digest in broken:
                with self.subTest(which=which, digest=digest):
                    images = {"base": metadata(BASE), "forwarder": metadata(FORWARDER)}
                    images[which] = metadata(digest)
                    code, said, log = self.release("2026.01.31", "push", **images)
                    self.assertNotEqual(code, 0)
                    self.assertIn(f"no digest for the pushed {which} image: {digest!r}", said)
                    self.assertNotIn("built", said)
                    for later in ["smoke", "sources", "imagetools"]:
                        self.assertNotIn(later, log)
                    if which == "base":
                        self.assertNotIn("--target forwarder", log)

    def test_a_push_uses_the_digests(self):
        # The stand-in has no files for docker cp, so the run stops later. What counts here is the images it used.
        _, said, log = self.release("2026.01.31", "push", base=metadata(BASE), forwarder=metadata(FORWARDER))
        self.assertIn(f"built {IMAGE}@{BASE} and {IMAGE}@{FORWARDER}\n", said)
        self.assertIn(f"smoke {IMAGE}@{FORWARDER}\n", log)

    def test_a_local_run_checks_what_it_built(self):
        code, said, log = self.release("2026.01.31")
        self.assertEqual(code, 0, said)
        self.assertIn("smoke stream-forwarder:2026.01.31-forwarder", log)
        self.assertIn("sources stream-forwarder:2026.01.31-forwarder --size", log)
        self.assertNotIn("imagetools", log)


if __name__ == "__main__":
    unittest.main()
