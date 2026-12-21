"""The shell and helper scripts in bin/: handoffs-run and native-interp."""
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"


def run(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, **kw)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="handoffs-scripts-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


LOADER = b"/lib64/ld-linux-x86-64.so.2"


def elf(segments, tail=b""):
    """A minimal little-endian 64-bit ELF file: a header, the program headers (type, offset, size), then `tail`."""
    head = bytearray(64)
    head[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<Q", head, 32, 64)
    struct.pack_into("<HH", head, 54, 56, len(segments))
    phdrs = b"".join(struct.pack("<IIQQQQQQ", kind, 0, off, 0, 0, size, size, 0) for kind, off, size in segments)
    return bytes(head) + phdrs + tail


class NativeInterp(Tmp):
    def interp(self, *args):
        return run([sys.executable, "-I", "-B", str(BIN / "native-interp"), *args])

    def binary(self, name, segments, tail=b""):
        f = self.tmp / name
        f.write_bytes(elf(segments, tail))
        return str(f)

    def test_help_exits_0(self):
        for flag in ("-h", "--help"):
            p = self.interp(flag)
            self.assertEqual((p.returncode, p.stderr), (0, ""))
            self.assertIn("Usage: native-interp BINARY", p.stdout)

    def test_prints_the_exact_loader(self):
        at = 64 + 2 * 56
        f = self.binary("dyn", [(1, 0, 0), (3, at, len(LOADER) + 1)], LOADER + b"\0")
        p = self.interp(f)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, LOADER.decode() + "\n", ""))
        self.assertEqual(self.interp(f, "ignored").stdout, LOADER.decode() + "\n")   # extra arguments are ignored

    def test_static_binary_prints_nothing(self):
        p = self.interp(self.binary("static", [(1, 0, 0)]))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))

    def test_segment_cut_by_the_end_of_the_file(self):
        # What is there, or an empty line. The build scripts only call it on a binary that has just run, so a
        # cut segment does not happen there.
        at = 64 + 56
        p = self.interp(self.binary("trunc", [(3, at, 8)]))
        self.assertEqual((p.returncode, p.stdout), (0, "\n"))
        p = self.interp(self.binary("half", [(3, at, len(LOADER))], LOADER[:5]))
        self.assertEqual((p.returncode, p.stdout), (0, LOADER[:5].decode() + "\n"))

    def test_failures_exit_1(self):
        script = self.tmp / "script"
        script.write_text("#!/bin/sh\n")
        tiny = self.tmp / "tiny"
        tiny.write_bytes(b"\x7fELF\x02\x01")
        for args, msg in (((), "usage: native-interp BINARY"), ((str(script),), "not a 64-bit ELF file"),
                          ((str(tiny),), "not a 64-bit ELF file"), ((str(self.tmp / "missing"),), "No such file"),
                          (("--help", "extra"), "No such file")):
            with self.subTest(args=args):
                p = self.interp(*args)
                self.assertEqual((p.returncode, p.stdout), (1, ""))
                self.assertIn(msg, p.stderr)


class HandoffsRun(Tmp):
    """bin/handoffs-run: the native build while its loader exists, else the Python launcher."""

    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        shutil.copy(BIN / "handoffs-run", self.bin)
        self.native = self.bin / "handoffs-native"
        self.native.write_text('#!/bin/sh\necho native "$@"\n')
        self.native.chmod(0o755)
        (self.bin / "handoffs").write_text('import sys\nprint("python", *sys.argv[1:])\n')

    def go(self, *args):
        p = run(["/bin/sh", str(self.bin / "handoffs-run"), *args])
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def interp(self, text):
        (self.bin / "handoffs-native.interp").write_text(text)

    def test_native_without_a_recorded_loader(self):
        self.assertEqual(self.go("status", "a b"), "native status a b\n")
        self.interp("")
        self.assertEqual(self.go("status"), "native status\n")

    def test_native_while_the_loader_exists(self):
        self.interp(f"{self.bin / 'handoffs-run'}\n")
        self.assertEqual(self.go("hook"), "native hook\n")

    def test_python_when_the_loader_is_gone(self):
        self.interp(f"{self.tmp / 'gone' / 'ld-linux-x86-64.so.2'}\n")
        self.assertEqual(self.go("hook", "a b"), "python hook a b\n")

    def test_python_without_a_native_build(self):
        self.native.chmod(0o644)
        self.assertEqual(self.go("hook"), "python hook\n")
        self.native.unlink()
        self.assertEqual(self.go("hook"), "python hook\n")


if __name__ == "__main__":
    unittest.main()
