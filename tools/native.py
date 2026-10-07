import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import urllib.request


TRACKER_URL = "https://security-tracker.debian.org/tracker/data/json"


def installed_inventory():
    inventory = json.loads(Path("/usr/local/share/reclip/ffmpeg.json").read_text())
    if set(inventory["binaries"]) != {"ffmpeg", "ffprobe"}:
        raise ValueError("El inventario no contiene ambos binarios de FFmpeg")
    for name, expected in inventory["binaries"].items():
        path = Path(shutil.which(name))
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"El binario {name} no coincide con su inventario")
        version = subprocess.run([str(path), "-version"], check=True,
                                 capture_output=True, text=True).stdout.splitlines()[0]
        if not version.startswith(f"{name} version {inventory['version']} "):
            raise ValueError(f"Version inesperada de {name}")
    output = subprocess.run(["ffmpeg", "-decoders"], check=True, capture_output=True, text=True).stdout
    decoders = {parts[1] for line in output.splitlines()
                if len(parts := line.split()) >= 2 and len(parts[0]) == 6 and parts[0][0] in "VAS"}
    return inventory, decoders


def version_at_least(candidate, fixed):
    result = subprocess.run(["dpkg", "--compare-versions", candidate, "ge", fixed])
    if result.returncode not in (0, 1):
        raise ValueError("No se pudieron comparar las versiones de seguridad de FFmpeg")
    return result.returncode == 0


def assess_advisories(spec, advisories, decoders):
    if not advisories:
        raise ValueError("El proveedor no contiene avisos de FFmpeg")
    assessed = []
    for cve, advisory in sorted(advisories.items()):
        release = advisory.get("releases", {}).get("sid", {})
        fixed = release.get("fixed_version")
        decoder = spec.get("excluded_decoders", {}).get(cve)
        if decoder and f"--disable-decoder={decoder}" in spec["configure"] and decoder not in decoders:
            status = "component_absent"
        elif release.get("status") == "resolved" and fixed and version_at_least(spec["debian_security_version"], fixed):
            status = "fixed"
        else:
            status = "blocking"
        assessed.append({"cve": cve, "status": status, "debian_fixed_version": fixed,
                         "excluded_decoder": decoder,
                         "url": f"https://security-tracker.debian.org/tracker/{cve}"})
    return assessed


def main():
    inventory, decoders = installed_inventory()
    with urllib.request.urlopen(TRACKER_URL, timeout=60) as response:
        content = response.read()
    tracker = json.loads(content)
    advisories = assess_advisories(inventory, tracker["ffmpeg"], decoders)
    print(json.dumps({"inventory": inventory, "decoders": sorted(decoders),
                      "provider": TRACKER_URL, "tracker_sha256": hashlib.sha256(content).hexdigest(),
                      "advisories": advisories}, indent=2))


if __name__ == "__main__":
    main()
