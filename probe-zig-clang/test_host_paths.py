"""Host-independent trace parsing plus checks using the actual host pathlib."""
from pathlib import Path
import os
import tempfile
import unittest

import extract_and_link as extract


class HostPathTests(unittest.TestCase):
    def test_tool_names(self):
        self.assertEqual(extract.tool_name(r"C:\Program Files\LLVM\bin\LLD-LINK.EXE"), "lld-link")
        self.assertEqual(extract.tool_name(r"C:\tools\zig.exe"), "zig")
        self.assertEqual(extract.tool_name("/opt/llvm/bin/ld64.lld"), "ld64.lld")
        self.assertEqual(extract.tool_name("ld.lld.exe"), "ld.lld")

    def test_paths_and_non_path_operands(self):
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp).resolve()
            source = stage / "seed.c"
            source.write_text("int f(void) { return 1; }")
            self.assertEqual(extract.trace_path(str(source), stage), source)
            self.assertEqual(extract.trace_path("seed.c", stage), source)
            self.assertIsNone(extract.trace_path("-MACHINE:ARM64", stage))
            self.assertIsNone(extract.trace_path("-MLLVM:-float-abi=hard", stage))
            self.assertIsNone(extract.trace_path("@response.rsp", stage))
            if os.name == "nt":
                self.assertIsNone(extract.trace_path("bad:colon", stage))
            trace = rf"C:\tools\zig.exe clang.exe {source} -target aarch64-unknown-linux-gnu"
            self.assertIsNotNone(extract.source_command(trace, source, stage))
            alt = str(stage).replace("\\", "/").replace("/", "\\")
            self.assertTrue(extract.references_path(f"-joined:{alt}/seed.o", stage))
            if os.name == "nt":
                self.assertTrue(extract.references_path(str(stage).swapcase(), stage))

    def test_driver_dispatch_from_host_bin(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            extension = ".exe" if os.name == "nt" else ""
            generic = directory / ("lld" + extension)
            generic.touch()
            target = extract.TARGETS["aarch64-macos"]
            self.assertEqual(extract.lld_command(str(directory), target),
                             [str(generic), "-flavor", "darwin"])
            named = directory / ("ld64.lld" + extension)
            named.touch()
            self.assertEqual(extract.lld_command(str(directory), target), [str(named)])
            if os.name == "nt":
                self.assertEqual(extract.executable(str(directory / "lld")), generic)

    def test_exe_suffix_in_verbose_trace(self):
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp).resolve()
            seed = stage / "seed.obj"
            seed.write_bytes(b"seed")
            output = stage / "libgdcc_probe.dll"
            trace = rf"C:\tools\lld-link.exe -DLL -OUT:{output} -MACHINE:ARM64 {seed}"
            target = extract.TARGETS["aarch64-windows"]
            parsed = extract.linker_command(trace, target, seed, output, stage)
            self.assertIn("-MACHINE:ARM64", parsed)


if __name__ == "__main__":
    unittest.main()
