"""Attribute final native linker-map bytes; never count symbol and input rows twice.

ELF LLD v20 map uses actual input section contributions (including synthesized
sections). Darwin ld's map exposes live symbol ranges, not per-object
contributions for every section, so its archive accounting is a lower bound.
Section/map sizes are not file sizes: instructions/data can be included while
headers, padding, linkedit metadata and other synthesized bytes may be absent.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from pathlib import Path
import re

# Actual LLVM 20.1.8 lld/ELF/MapFile.cpp writeHeader format: fixed-width
# address/LMA/size/alignment followed by one space, then Out/In/Symbol with
# precisely 0/8/16 extra spaces respectively.
_ELF_ROW = re.compile(
    r"^\s*([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+(\d+) (.*)$"
)
_MACH_OBJECT = re.compile(r"^\s*\[\s*(\d+)\]\s+(.+)$")
_MACH_SECTION = re.compile(r"^\s*(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\s+(\S+)\s+(\S+)")
_MACH_SYMBOL = re.compile(r"^\s*(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\s+\[\s*(\d+)\]\s+(.*)")
_ARCHIVE = re.compile(r"([^/\\()]+\.(?:a|lib))\([^)]*\)")

_OTHER_TARGETS = (
    "AMDGPU", "ARM", "AVR", "BPF", "Hexagon", "Lanai", "LoongArch", "Mips",
    "MSP430", "NVPTX", "PowerPC", "RISCV", "Sparc", "SPIRV", "SystemZ",
    "VE", "WebAssembly", "XCore", "M68k", "Xtensa", "ARC", "CSKY",
)


def archive_name(src: str) -> str:
    """Return archive basename (or a standalone object/synthesis label)."""
    if not src or src.startswith("<internal>") or "linker synthesized" in src.lower():
        return "<linker synthesized>"
    m = _ARCHIVE.search(src)
    if m:
        return m.group(1)
    return src.replace("\\", "/").rsplit("/", 1)[-1]


def category(name: str) -> str:
    n = name.removeprefix("lib").removesuffix(".a").removesuffix(".lib")
    if n.startswith("LLVMX86"):
        return "LLVM backend X86"
    if n.startswith("LLVMAArch64"):
        return "LLVM backend AArch64"
    if any(n.startswith("LLVM" + t) for t in _OTHER_TARGETS):
        return "LLVM other target backends"
    if n.startswith("clang"):
        return "Clang frontend/driver"
    if n.startswith("lld"):
        return "LLD"
    if n.startswith(("LLVM", "Polly")):
        return "LLVM common"
    if name.startswith("<") and name != "<linker synthesized>":
        return name
    if name == "<linker synthesized>":
        return "Linker synthesized"
    if name.startswith("bridge.cpp."):
        return "JNI bridge"
    return "Other objects/libraries"


def _sorted(c: Counter) -> dict:
    return dict(sorted(c.items(), key=lambda p: (-p[1], p[0])))


def _categorized(c: Counter) -> dict:
    result = Counter()
    for name, size in c.items():
        result[category(name)] += size
    return _sorted(result)


def _finish(kind: str, method: str, sections: Counter, attributed_sections: Counter,
            by_archive: Counter, memory_only: Counter, rows: int, **extra) -> dict:
    return {
        "format": kind,
        "method": method,
        "counted_rows": rows,
        "attributed_bytes": sum(by_archive.values()),
        "memory_only_bytes": sum(memory_only.values()),
        "sections": _sorted(sections),
        "attributed_sections": _sorted(attributed_sections),
        "by_archive": _sorted(by_archive),
        "by_category": _categorized(by_archive),
        "top_archives": dict(by_archive.most_common(30)),
        "memory_only_by_archive": _sorted(memory_only),
        **extra,
    }


def _elf(path: Path) -> dict:
    sections, attributed, by_archive, memory_only = (Counter() for _ in range(4))
    output = "<unknown>"
    rows = 0
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _ELF_ROW.match(line.rstrip("\n"))
            if not m:
                continue
            size = int(m[3], 16)
            value = m[5]
            indent = len(value) - len(value.lstrip(" "))
            if indent == 0 and value.startswith(".") and " " not in value:
                output = value
                sections[output] += size
            elif indent == 8 and ":(" in value:
                # Input section row (NOT denormalized symbol rows). The ELF
                # map's input group may also be synthesized (<internal>).
                source = value.strip().split(":(", 1)[0]
                archive = archive_name(source)
                target = memory_only if output in (".bss", ".tbss", ".sbss", ".lbss") else by_archive
                target[archive] += size
                attributed[output] += size
                rows += 1
    return _finish("elf", "LLD input-section sizes; excludes known NOBITS from file attribution",
                   sections, attributed, by_archive, memory_only, rows,
                   note="Map attribution misses ELF headers, padding and output-section residuals; use section table for actual on-disk sizes.")


def _macho(path: Path) -> dict:
    sections, attributed, by_archive, memory_only = (Counter() for _ in range(4))
    objects = {}
    ranges = []
    symbols = []
    mode = None
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("# Object files:"):
                mode = "objects"
                continue
            if line.startswith("# Sections:"):
                mode = "sections"
                continue
            if line.startswith("# Symbols:"):
                mode = "symbols"
                continue
            if line.startswith("# Dead Stripped Symbols:"):
                # Do not count dead symbols as present in the linked image.
                break
            if line.startswith("#"):
                continue
            if mode == "objects":
                m = _MACH_OBJECT.match(line)
                if m:
                    objects[int(m[1])] = archive_name(m[2])
            elif mode == "sections":
                m = _MACH_SECTION.match(line)
                if m:
                    start, size = int(m[1], 16), int(m[2], 16)
                    key = m[3] + "," + m[4]
                    sections[key] += size
                    ranges.append((start, start + size, key))
            elif mode == "symbols":
                m = _MACH_SYMBOL.match(line)
                if m:
                    start, size = int(m[1], 16), int(m[2], 16)
                    if size:
                        symbols.append((start, start + size, int(m[3])))
    ranges.sort()
    starts = [r[0] for r in ranges]
    # Merge overlapping aliases by retaining each live byte only once. The
    # first sorted symbol wins if two different object IDs claim the same
    # range; record overlap rather than pretending attribution is exact.
    rows, overlap_bytes = 0, 0
    ends = {}
    for start, end, idx in sorted(symbols, key=lambda s: (s[0], -s[1], s[2])):
        i = bisect_right(starts, start) - 1
        if i >= 0 and start < ranges[i][1]:
            _, sec_end, key = ranges[i]
            end = min(end, sec_end)
        else:
            key = "<unknown section>"
        actual_start = max(start, ends.get(key, start))
        overlap_bytes += max(0, min(end, actual_start) - start)
        if end <= actual_start:
            continue
        ends[key] = end
        size = end - actual_start
        archive = objects.get(idx, "<unknown object>")
        target = memory_only if key.rsplit(",", 1)[-1] in ("__bss", "__common", "__thread_bss") else by_archive
        target[archive] += size
        attributed[key] += size
        rows += 1
    return _finish("macho", "Apple linker live symbol ranges; no dead-strip rows or duplicate alias byte ranges",
                   sections, attributed, by_archive, memory_only, rows,
                   overlap_bytes=overlap_bytes,
                   note="Archive counts are partial live-symbol attribution, not section contribution sizes; strings, unwind data, linkedit and other non-symbol material may be unattributed.")


def _pe(path: Path) -> dict:
    """MSVC map symbol-address distance proxy; not an exact object byte count."""
    from collections import defaultdict
    from bisect import bisect_left
    sec_re = re.compile(r'^ (\d{4}):([\da-f]+)\s+([\da-f]+)H\s+(\S+)\s+(CODE|DATA)\s*$', re.I)
    sym_re = re.compile(r'^ (\d{4}):([\da-f]+)\s+(\S+)\s+([\da-f]{16})\s+(?:(f)\s+)?(?:(i)\s+)?(.+?)\s*$', re.I)
    sections, attributed, by_archive, memory_only = (Counter() for _ in range(4))
    spans = []
    symbols = defaultdict(lambda: defaultdict(list))
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            m = sec_re.match(line)
            if m:
                seg, off, length, name, cls = m.groups()
                spans.append((int(seg), int(off,16), int(length,16), name, cls))
                continue
            m = sym_re.match(line)
            if m:
                seg, off, sym, rva, fn, folded, owner = m.groups()
                if int(seg):
                    archive = owner.split(":",1)[0] if ":" in owner else owner
                    symbols[int(seg)][int(off,16)].append((archive, bool(folded)))
    positions = {seg: sorted(syms) for seg, syms in symbols.items()}
    rows = 0
    for seg, start, size, name, cls in spans:
        sections[name] += size
        if not size or (cls != "CODE" and name not in (".rdata",".data",".bss")):
            continue
        end = start + size
        allpos = positions.get(seg, [])
        pos = allpos[bisect_left(allpos,start):bisect_left(allpos,end)]
        ctr = memory_only if name == ".bss" else by_archive
        ctr["<no symbol>"] += (pos[0] if pos else end)-start
        for i,p in enumerate(pos):
            owners = symbols[seg][p]
            aset = {a for a,folded in owners if not folded} or {a for a,_ in owners}
            by = next(iter(aset)) if len(aset) == 1 else "<shared/ambiguous>"
            n = (pos[i+1] if i+1<len(pos) else end)-p
            ctr[by] += n
            attributed[name] += n
            rows += 1
    return _finish("pe", "MSVC map symbol RVA distance estimates for code and principal data ranges; ICF aliases handled conservatively",
                   sections, attributed, by_archive, memory_only, rows,
                   note="Not exact library bytes; excludes unwind, relocation, export and most loader metadata, alignment and PE headers.")


def summarize_map(path: Path, kind: str) -> dict:
    """Summarize Linux ELF lld map or macOS Apple ld map."""
    path = Path(path)
    kind = kind.lower()
    if kind in ("linux", "linux-x64", "linux-arm64", "elf"):
        return _elf(path)
    if kind in ("mac", "macos", "macos-x64", "macos-arm64", "darwin", "mach-o", "macho"):
        return _macho(path)
    if kind in ("pe", "windows", "windows-x64", "windows-arm64"):
        return _pe(path)
    raise ValueError(f"Unsupported map format: {kind}")
