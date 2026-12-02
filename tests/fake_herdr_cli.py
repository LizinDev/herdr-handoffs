#!/usr/bin/env -S python3 -I -B
"""A fake `herdr` executable for black-box tests: FakeHerdr (tests/fakes.py) with its state in the JSON file named
by FAKE_HERDR_STATE, so a plugin run as a subprocess (bin/handoffs, from any tree) talks to it via HERDR_BIN_PATH.
Never contacts a real Herdr server."""
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.fakes import FakeHerdr  # noqa: E402


def main():
    path = os.environ["FAKE_HERDR_STATE"]
    with open(path + ".lock", "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        with open(path) as f:
            fake = FakeHerdr().load(json.load(f))
        try:
            p = fake(["herdr", *sys.argv[1:]])
        except subprocess.TimeoutExpired:
            p = subprocess.CompletedProcess(sys.argv, 1, "", "timed out")
        with open(path + ".tmp", "w") as f:
            json.dump(fake.state(), f)
        os.replace(path + ".tmp", path)
    sys.stdout.write(p.stdout or "")
    sys.stderr.write(p.stderr or "")
    return p.returncode


if __name__ == "__main__":
    sys.exit(main())
