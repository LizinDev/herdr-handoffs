"""The shell and helper scripts in bin/: handoffs-run, native-interp and the build scripts."""
import os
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


def elf_dynamic(runpath):
    """A 64-bit ELF file with a loader and a DT_RUNPATH (PT_LOAD maps the whole file at address 0)."""
    data_at = 64 + 3 * 56
    strtab_at = data_at + len(LOADER) + 1
    strtab = b"\0" + runpath + b"\0"
    dyn_at = strtab_at + len(strtab)
    dyn = struct.pack("<qQqQqQ", 5, strtab_at, 29, 1, 0, 0)   # DT_STRTAB, DT_RUNPATH (offset 1), DT_NULL
    size = dyn_at + len(dyn)
    return elf([(3, data_at, len(LOADER) + 1), (1, 0, size), (2, dyn_at, len(dyn))], LOADER + b"\0" + strtab + dyn)


NATIVE = Path(os.environ.get("HANDOFFS_BIN") or ROOT / "rust" / "target" / "release" / "handoffs")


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

    def test_paths_adds_the_runpath_directories(self):
        f = self.tmp / "dyn"
        f.write_bytes(elf_dynamic(b"/nix/store/a-glibc/lib::$ORIGIN/../lib:relative:/nix/store/b-gcc-lib/lib"))
        p = self.interp("--paths", str(f))
        self.assertEqual((p.returncode, p.stdout, p.stderr),
                         (0, f"{LOADER.decode()}\n/nix/store/a-glibc/lib\n/nix/store/b-gcc-lib/lib\n", ""))
        self.assertEqual(self.interp(str(f)).stdout, LOADER.decode() + "\n")   # without --paths: the loader only
        p = self.interp("--paths", self.binary("static", [(1, 0, 0)]))
        self.assertEqual((p.returncode, p.stdout), (0, ""))

    @unittest.skipUnless(NATIVE.is_file(), f"no native build at {NATIVE}")
    def test_paths_of_the_native_build_all_exist(self):
        p = self.interp("--paths", str(NATIVE))
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        self.assertEqual(lines[:1], self.interp(str(NATIVE)).stdout.splitlines())
        for line in lines:
            self.assertTrue(Path(line).exists(), line)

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
        for args, msg in (((), "usage: native-interp [--paths] BINARY"), (("--paths",), "usage:"), ((str(script),), "not a 64-bit ELF file"),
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

    def test_every_recorded_directory_must_exist(self):
        here = self.bin / "handoffs-run"
        self.interp(f"{here}\n{self.bin}\n{self.tmp}")   # no newline at the end
        self.assertEqual(self.go("hook"), "native hook\n")
        self.interp(f"{here}\n{self.bin}\n{self.tmp / 'gcc-lib-gone'}\n")
        self.assertEqual(self.go("hook"), "python hook\n")

    def test_a_record_that_is_not_a_file_is_ignored(self):
        (self.bin / "handoffs-native.interp").mkdir()
        self.assertEqual(self.go("hook"), "native hook\n")

    def test_python_without_a_native_build(self):
        self.native.chmod(0o644)
        self.assertEqual(self.go("hook"), "python hook\n")
        self.native.unlink()
        self.assertEqual(self.go("hook"), "python hook\n")


def elf_on_path(name):
    """The first `name` on PATH that is a real program, not a wrapper script that would look up the real one on a
    PATH this test has emptied."""
    for d in os.environ.get("PATH", "").split(os.pathsep):
        f = Path(d) / name
        if os.access(f, os.X_OK):
            with f.resolve().open("rb") as fh:
                if fh.read(4) == b"\x7fELF":
                    return f.resolve()
    raise unittest.SkipTest(f"no {name} program on PATH")


class BuildScripts(Tmp):
    """bin/build-native (and bin/build-native-nix) record what bin/handoffs-run checks. A failed probe means no
    record, never a failed build. cargo and nix are stubs that "build" a prepared file."""

    SCRIPTS = tuple(n for n in ("build-native", "build-native-nix") if (BIN / n).exists())
    TOOLS = ("dirname", "install", "mv", "rm", "mkdir", "cp")

    def build(self, script, product, python=True):
        root = self.tmp / f"tree-{script}"
        (root / "bin").mkdir(parents=True)
        for n in (script, "native-interp"):
            shutil.copy(BIN / n, root / "bin" / n)
        stale = root / "bin" / "handoffs-native.interp"
        stale.write_text("/an/older/record\n")
        tools = self.tmp / f"tools-{script}-{python}"
        tools.mkdir()
        for n, out in (("cargo", "rust/target/release"), ("nix", ".nix-result/bin")):
            stub = tools / n
            stub.write_text(f'#!/bin/sh\nmkdir -p {out} && cp "$PRODUCT" {out}/handoffs\n')
            stub.chmod(0o755)
        for n in self.TOOLS + (("python3",) if python else ()):
            (tools / n).symlink_to(elf_on_path(n))
        p = run(["/bin/sh", str(root / "bin" / script)], env={"PATH": str(tools), "PRODUCT": str(product)})
        leftovers = sorted(f.name for f in (root / "bin").glob("*.tmp"))
        record = stale.read_text() if stale.exists() else None
        return p, record, leftovers, root

    def stub(self):
        f = self.tmp / "stub"   # runs (`debug parse status` exits 0) but is not an ELF file
        f.write_text("#!/bin/sh\nexit 0\n")
        f.chmod(0o755)
        return f

    @unittest.skipUnless(NATIVE.is_file(), f"no native build at {NATIVE}")
    def test_records_the_loader_and_runpath(self):
        want = run([sys.executable, "-I", "-B", str(BIN / "native-interp"), "--paths", str(NATIVE)]).stdout
        for script in self.SCRIPTS:
            with self.subTest(script):
                p, record, leftovers, root = self.build(script, NATIVE)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual((record, leftovers), (want, []))
                self.assertTrue((root / "bin" / "handoffs-native").is_file())

    def test_a_failed_probe_leaves_no_record(self):
        for script in self.SCRIPTS:
            with self.subTest(script):
                p, record, leftovers, root = self.build(script, self.stub())
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("not a 64-bit ELF file", p.stderr)
                self.assertEqual((record, leftovers), (None, []))
                self.assertTrue((root / "bin" / "handoffs-native").is_file())

    def test_no_python3_leaves_no_record(self):
        for script in self.SCRIPTS:
            with self.subTest(script):
                p, record, leftovers, _ = self.build(script, self.stub(), python=False)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual((record, leftovers), (None, []))


if __name__ == "__main__":
    unittest.main()
