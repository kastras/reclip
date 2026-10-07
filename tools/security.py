import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess


RUN_FLAGS = ["--user", "1000:1000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true"]
MAX_EXCEPTION_AGE = datetime.timedelta(days=7)


def collect_evidence():
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    fstab = Path("/etc/fstab").read_text()
    perl = subprocess.run(["perl", "-MArchive::Tar", "-e", "1"], capture_output=True, text=True)
    return {
        "uid": os.geteuid(), "gid": os.getegid(),
        "cap_eff": int(status["CapEff"].strip(), 16),
        "cap_prm": int(status["CapPrm"].strip(), 16),
        "cap_bnd": int(status["CapBnd"].strip(), 16),
        "no_new_privs": int(status["NoNewPrivs"].strip()),
        "fstab_empty": not any(line.strip() and not line.lstrip().startswith("#") for line in fstab.splitlines()),
        "infocmp_absent": shutil.which("infocmp") is None and not Path("/usr/bin/infocmp").exists(),
        "homed_absent": not Path("/usr/lib/systemd/systemd-homed").exists() and shutil.which("systemd-homed") is None,
        "archive_tar_absent": perl.returncode != 0 and "Can't locate Archive/Tar.pm" in perl.stderr,
        "docker_socket_absent": not any(Path(p).exists() for p in ("/var/run/docker.sock", "/run/docker.sock")),
    }


def validate_evidence(evidence):
    expected = {"uid": 1000, "gid": 1000, "cap_eff": 0, "cap_prm": 0, "cap_bnd": 0,
                "no_new_privs": 1, "fstab_empty": True, "infocmp_absent": True,
                "homed_absent": True, "archive_tar_absent": True, "docker_socket_absent": True}
    if evidence != expected:
        raise ValueError("No se cumplen las condiciones de las excepciones de seguridad")


def validate_exception_period(spec, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    approved = datetime.datetime.fromisoformat(spec["approved_at"])
    expires = datetime.datetime.fromisoformat(spec["expires_at"])
    if approved.tzinfo is None or expires.tzinfo is None or not approved <= now < expires:
        raise ValueError("Las excepciones de seguridad han caducado o aun no son validas")
    if not datetime.timedelta(0) < expires - approved <= MAX_EXCEPTION_AGE or not spec.get("approval"):
        raise ValueError("Las excepciones requieren aprobacion y un plazo maximo de siete dias")


def assess_findings(report, spec, evidence, image, now=None):
    validate_evidence(evidence)
    validate_exception_period(spec, now)
    entries = {}
    for entry in spec["exceptions"]:
        if entry["cve"] in entries or not entry.get("reason") or entry["condition"] not in {
            "unprivileged", "infocmp_absent", "homed_absent", "archive_tar_absent"
        }:
            raise ValueError("Excepcion duplicada, incompleta o sin condicion verificable")
        if not spec["package_groups"].get(entry["group"]):
            raise ValueError("La excepcion no identifica paquetes y versiones")
        entries[entry["cve"]] = entry
    accepted, blocking = [], []
    for result in report.get("Results", []):
        for finding in result.get("Vulnerabilities", []) or []:
            if finding.get("Severity") not in ("HIGH", "CRITICAL"):
                continue
            entry = entries.get(finding.get("VulnerabilityID"))
            group = spec["package_groups"].get(entry["group"], {}) if entry else {}
            record = dict(finding, target_type=result.get("Type"))
            if entry and result.get("Type") == "debian" and finding["Severity"] == "HIGH" and not finding.get("FixedVersion") and group.get(finding.get("PkgName")) == finding.get("InstalledVersion"):
                accepted.append(dict(record, reason=entry["reason"], condition=entry["condition"]))
            else:
                blocking.append(record)
    return {"image_id": image, "evidence": evidence, "accepted": accepted, "blocking": blocking,
            "approved_at": spec["approved_at"], "expires_at": spec["expires_at"]}


def validate_service(service):
    options = set(service.get("security_opt", []))
    if service.get("user") != "1000:1000" or set(service.get("cap_drop", [])) != {"ALL"} or service.get("cap_add") or options not in ({"no-new-privileges:true"}, {"no-new-privileges"}):
        raise ValueError("Compose debe usar UID 1000, cap_drop ALL y no-new-privileges")
    if service.get("privileged") or service.get("devices") or service.get("device_cgroup_rules") or service.get("group_add"):
        raise ValueError("No se permiten privilegios, dispositivos ni grupos adicionales")
    if any(service.get(key) == "host" for key in ("pid", "ipc", "network_mode")):
        raise ValueError("No se permiten namespaces compartidos con el host")
    for mount in service.get("volumes", []):
        if mount.get("target") not in {"/app/data", "/app/downloads"} or mount.get("type") not in {"volume", "bind"}:
            raise ValueError("Solo se permiten los volumenes de datos y descargas")
        if mount.get("type") == "bind":
            source = Path(mount.get("source", ""))
            if not source.is_absolute() or source.name != Path(mount["target"]).name or any(
                source == Path(p) or Path(p) in source.parents for p in ("/proc", "/sys", "/dev", "/etc", "/run", "/var/run", "/var/lib/docker")
            ):
                raise ValueError("El bind mount no identifica un directorio privado de la aplicacion")


def validate_volume(volume):
    if volume.get("Driver") != "local" or volume.get("Options"):
        raise ValueError("El volumen real no cumple las condiciones de montaje aprobadas")


def validate_container(container):
    host = container["HostConfig"]
    config = container["Config"]
    service = {"user": config.get("User"), "cap_drop": host.get("CapDrop") or [],
               "cap_add": host.get("CapAdd"), "security_opt": host.get("SecurityOpt") or [],
               "privileged": host.get("Privileged"), "devices": host.get("Devices"),
               "device_cgroup_rules": host.get("DeviceCgroupRules"), "group_add": host.get("GroupAdd"),
               "pid": host.get("PidMode"), "ipc": host.get("IpcMode"), "network_mode": host.get("NetworkMode"),
               "volumes": [{"target": m["Destination"], "type": m["Type"], "source": m["Source"]} for m in container.get("Mounts", [])]}
    validate_service(service)


if __name__ == "__main__":
    path = Path(__file__).with_name("security-exceptions.json")
    print(json.dumps({"evidence": collect_evidence(), "spec_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}, indent=2))
