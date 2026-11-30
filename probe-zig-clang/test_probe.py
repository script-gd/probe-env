"""Fast unit tests; the workflow's toolchain jobs remain the real experiment."""
from pathlib import Path
import tempfile
import unittest

import extract_and_link as extract
import verify


class ReplayTest(unittest.TestCase):
    def test_elf_and_coff_replay(self):
        for name in ("x86_64-linux", "aarch64-windows"):
            with self.subTest(target=name), tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
                root = Path(tmp).resolve()
                stage = root / "stage"
                cache = stage / "global-cache"
                cache.mkdir(parents=True)
                target = extract.TARGETS[name]
                seed = stage / ("seed.obj" if target.os == "windows" else "seed.o")
                seed.write_bytes(b"reference")
                runtime = cache / ("dummy.lib" if target.os == "windows" else "libc.so.6")
                runtime.write_bytes(b"runtime")
                seed_library = stage / ("libprobe" + target.extension)
                object_file = root / ("independent.obj" if target.os == "windows" else "independent.o")
                output = root / seed_library.name
                if target.os == "windows":
                    trace = f"lld-link -DLL -OUT:{seed_library} -IMPLIB:{stage/'seed.lib'} {seed} {runtime}"
                else:
                    trace = f"ld.lld -shared -o {seed_library} -soname {seed_library.name} {seed} {runtime}"
                parsed = extract.linker_command(trace, target, seed, seed_library, stage)
                pack = extract.Pack(root / "pack", [cache])
                replay = extract.replay_elf_coff(parsed, target, stage, seed, object_file, output, pack)
                self.assertIn(str(object_file), replay)
                self.assertNotIn(str(stage), " ".join(replay))
                self.assertEqual((root / "pack" / "runtime" / runtime.name).read_bytes(), b"runtime")
                if target.os == "linux":
                    self.assertEqual(replay[-2:], ["-z", "defs"])

    def test_macho_rebuild(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp).resolve()
            stage = root / "stage"
            cache = stage / "global-cache"
            cache.mkdir(parents=True)
            zig_lib = root / "zig-lib"
            darwin = zig_lib / "libc" / "darwin"
            darwin.mkdir(parents=True)
            (darwin / "libSystem.tbd").write_text("stub")
            (darwin / "SDKSettings.json").write_text("{}")
            seed = stage / "seed.o"
            seed.write_bytes(b"reference")
            runtime = cache / "libcompiler_rt.a"
            runtime.write_bytes(b"runtime")
            output = root / "libprobe.dylib"
            target = extract.TARGETS["aarch64-macos"]
            trace = f"zig ld -arch arm64 -dylib -platform_version macos 11.0 11.0 -o {stage/output.name} {seed} {runtime}"
            args = extract.linker_command(trace, target, seed, stage / output.name, stage)
            pack = extract.Pack(root / "pack", [zig_lib, cache])
            result = extract.build_macho_args(args, target, stage, zig_lib, seed, root / "independent.o", output, pack)
            self.assertIn("-adhoc_codesign", result)
            self.assertIn(str(root / "pack" / "runtime" / "libSystem.tbd"), result)
            self.assertNotIn(str(stage), " ".join(result))

    def test_header_and_abi_query(self):
        for target in extract.TARGETS.values():
            arch, name, _ = verify.parse_target(target.zig)
            self.assertEqual((arch, name), (target.arch, target.os))
        with self.assertRaises(verify.VerificationError):
            verify.check_binary_header(b"not a library", "aarch64", "windows")


if __name__ == "__main__":
    unittest.main()
