"""Unit tests for multi-TU and separate-resource-seed replay."""
from pathlib import Path
import tempfile
import unittest

import extract_and_link as extract


class MultiTranslationUnitTests(unittest.TestCase):
    def test_multiple_seed_objects_and_separate_seed_expansion(self):
        names = ("x86_64-linux", "aarch64-windows", "aarch64-macos")
        for name in names:
            for seed_count in (1, 3):
                with self.subTest(target=name, seeds=seed_count), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp).resolve()
                    stage = root / "stage"
                    cache = stage / "global-cache"
                    cache.mkdir(parents=True)
                    target = extract.TARGETS[name]
                    suffix = ".obj" if target.os == "windows" else ".o"
                    seeds = [stage / f"seed-{i}{suffix}" for i in range(seed_count)]
                    for seed in seeds:
                        seed.write_bytes(b"seed")
                    seed_out = stage / ("libgdcc_probe" + target.extension)
                    independent = [root / f"independent-{i}{suffix}" for i in range(3)]
                    out = root / seed_out.name
                    runtime = cache / ("dummy.lib" if target.os == "windows" else "libcompiler_rt.a")
                    runtime.write_bytes(b"runtime")
                    paths = " ".join(map(str, seeds))
                    if target.os == "windows":
                        trace = f"lld-link -DLL -OUT:{seed_out} {paths} {runtime}"
                    elif target.os == "linux":
                        trace = f"ld.lld -shared -o {seed_out} {paths} {runtime}"
                    else:
                        trace = (f"zig ld -dylib -platform_version macos 11.0 15.5 "
                                 f"-o {seed_out} {paths} {runtime}")
                    parsed = extract.linker_command(trace, target, seeds, seed_out, stage)
                    zig_lib = root / "zig" / "lib"
                    darwin = zig_lib / "libc" / "darwin"
                    darwin.mkdir(parents=True)
                    (darwin / "libSystem.tbd").write_text("stub")
                    (darwin / "SDKSettings.json").write_text("{}")
                    pack = extract.Pack(root / "pack", [cache, zig_lib])
                    if target.os == "macos":
                        replay = extract.build_macho_args(
                            parsed, target, stage, zig_lib, seeds, independent, out, pack,
                        )
                    else:
                        replay = extract.replay_elf_coff(
                            parsed, target, stage, seeds, independent, out, pack,
                        )
                    self.assertEqual([arg for arg in replay if arg in set(map(str, independent))],
                                     list(map(str, independent)))
                    self.assertNotIn(str(stage), " ".join(replay))
                    self.assertEqual((root / "pack" / "runtime" / runtime.name).read_bytes(),
                                     b"runtime")

    def test_missing_or_duplicate_seed_is_an_error(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            stage = root / "stage"
            stage.mkdir()
            target = extract.TARGETS["x86_64-linux"]
            a, b = stage / "a.o", stage / "b.o"
            for item in (a, b):
                item.write_bytes(b"seed")
            seeds = [a, b]
            output = stage / "libgdcc_probe.so"
            with self.assertRaises(RuntimeError):
                extract.linker_command(f"ld.lld -shared -o {output} {a}",
                                       target, seeds, output, stage)
            with self.assertRaises(RuntimeError):
                extract.replay_elf_coff(
                    ["-shared", "-o", str(output), str(a), str(a), str(b)],
                    target, stage, seeds, [root / "a.o", root / "b.o"],
                    root / output.name, extract.Pack(root / "pack", [stage]),
                )

    def test_project_options(self):
        extract.validate_cflags(["-std=c23", "-Wno-macro-redefined", "-Wno-pointer-sign"])
        for flag in ("--target=x86_64-linux-gnu", "-flto", "-I/usr/include", "-L/usr/lib", "-shared"):
            with self.subTest(flag=flag), self.assertRaises(RuntimeError):
                extract.validate_cflags([flag])
        target = extract.TARGETS["x86_64-linux"]
        self.assertEqual(extract.library_basename("libgdcc_probe", target), "libgdcc_probe.so")
        self.assertEqual(extract.library_basename("libgdcc_probe.so", target), "libgdcc_probe.so")
        with self.assertRaises(RuntimeError):
            extract.library_basename("../libgdcc_probe", target)
        source = Path("/foo/project/runtime.c")
        self.assertEqual(extract.project_include_args(source, [source.parent, Path("/foo/sdk")]),
                         ["-I", str(source.parent), "-I", str(Path("/foo/sdk"))])


if __name__ == "__main__":
    unittest.main()
