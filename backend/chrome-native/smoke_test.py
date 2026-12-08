import json
import struct
import subprocess
from pathlib import Path

root = Path(__file__).resolve().parent.parent
origin = "chrome-extension://oekfjnojjgecaaakfkflmmgfdpcgdhna/"
exe = root / "chrome-native" / "AutoApplyNative.exe"
for url in [
    "https://jobs.ashbyhq.com/fixture/00000000-0000-4000-8000-000000000001/application",
    "https://example.org/application",
    "https://jobs.ashbyhq.com/demo/00000000-0000-4000-8000-000000000000/application",
]:
    raw = json.dumps({"action": "packet", "url": url}).encode()
    p = subprocess.run(
        [str(exe), origin], input=struct.pack("<I", len(raw)) + raw, capture_output=True, timeout=30
    )
    assert p.returncode == 0, (p.returncode, p.stderr[:200])
    assert len(p.stdout) >= 4
    assert struct.unpack("<I", p.stdout[:4])[0] == len(p.stdout) - 4
    r = json.loads(p.stdout[4:])
    assert r["ok"] is False and "fields" not in r
    print("Native host refused:", r["error"], flush=True)
print("Native binary transport passed.")
