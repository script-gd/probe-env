"""Optional Linux/macOS smoke tests for accepting and rejecting candidate layouts."""
from pathlib import Path
import resource
import subprocess
import tempfile

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as tmp:
    exe = Path(tmp) / "locator"
    subprocess.run(["c++", "-std=c++17", "-O2", str(Path(__file__).with_suffix(".cpp")), "-o", str(exe)], check=True)
    subprocess.run([str(exe), "valid"], check=True)
    for case, expected in [
        ("duplicate", "reference counter not uniquely identified"),
        ("invalid-size", "unsupported editor allocation layout"),
        ("unequal-size", "invalid probe objects"),
        ("no-method", "expected exactly one shared member pointer position"),
    ]:
        p = subprocess.run([str(exe), case], capture_output=True, text=True)
        if p.returncode == 0 or "RC_REJECT," + expected not in p.stderr:
            raise RuntimeError((case, p.returncode, p.stderr))
    print("Accepted one unique offset, rejected four unsupported fixtures")
