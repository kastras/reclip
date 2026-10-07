import hashlib
import json
import os
from pathlib import Path
import subprocess
import urllib.request


def main():
    spec = json.loads(Path(__file__).with_name("ffmpeg.json").read_text())
    archive = Path("/tmp/ffmpeg.tar.xz")
    with urllib.request.urlopen(spec["url"], timeout=120) as response:
        archive.write_bytes(response.read())
    if hashlib.sha256(archive.read_bytes()).hexdigest() != spec["sha256"]:
        raise ValueError("El codigo fuente de FFmpeg no coincide con el hash aprobado")
    subprocess.run(["tar", "-xf", str(archive), "-C", "/tmp"], check=True)
    source = Path(f"/tmp/ffmpeg-{spec['version']}")
    subprocess.run(["./configure", *spec["configure"]], cwd=source, check=True)
    subprocess.run(["make", f"-j{min(os.cpu_count() or 1, 6)}"], cwd=source, check=True)
    subprocess.run(["make", "install"], cwd=source, check=True)
    spec["binaries"] = {
        name: hashlib.sha256(Path(f"/opt/ffmpeg/bin/{name}").read_bytes()).hexdigest()
        for name in ("ffmpeg", "ffprobe")
    }
    destination = Path("/opt/ffmpeg/share/reclip")
    destination.mkdir(parents=True)
    (destination / "ffmpeg.json").write_text(json.dumps(spec, indent=2) + "\n")


if __name__ == "__main__":
    main()
