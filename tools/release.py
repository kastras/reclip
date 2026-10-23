import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import native, security

MAX_REPORT_AGE = 48 * 3600
REPORT_FILES = ("pip-audit.json", "trivy.json", "native.json", "security.json", "tests.log")
POLICY = "pip-audit-clean+trivy-scoped-exceptions+native-scoped-exceptions+runtime-guards+tests-pass"


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def image_id(image):
    return run(["docker", "image", "inspect", image, "--format", "{{.Id}}"],
               capture_output=True, text=True).stdout.strip()


def tooling_image():
    digest = hashlib.sha256((ROOT / "Dockerfile.tools").read_bytes()
                            + (ROOT / "requirements-tools.txt").read_bytes()).hexdigest()[:16]
    image = f"reclip-tools:{digest}"
    run(["docker", "build", "-f", str(ROOT / "Dockerfile.tools"), "-t", image, str(ROOT)])
    return image_id(image)


def lock_dependencies(args):
    image = tooling_image()
    stems = ("requirements", "requirements-tools")
    with tempfile.TemporaryDirectory(prefix="reclip-lock-") as directory:
        work = Path(directory)
        for stem in stems:
            for suffix in ("in", "txt"):
                name = f"{stem}.{suffix}"
                (work / name).write_bytes((ROOT / name).read_bytes())
        for stem in stems:
            command = ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
                       "-e", "HOME=/tmp", "-e", "PIP_ONLY_BINARY=:all:",
                       "-v", f"{work}:/work", image, "pip-compile", "--generate-hashes",
                       "--no-header", "--no-annotate", "--no-emit-index-url", "--no-emit-trusted-host",
                       "--strip-extras", "--allow-unsafe", "--cache-dir", "/tmp/pip-tools",
                       "--output-file", f"{stem}.txt", f"{stem}.in"]
            if args.upgrade:
                command.append("--upgrade")
            run(command)
        for stem in stems:
            (ROOT / f"{stem}.txt").write_bytes((work / f"{stem}.txt").read_bytes())


def blocking_findings(report):
    return [v for result in report.get("Results", [])
            for v in result.get("Vulnerabilities", []) or []
            if v.get("Severity") in ("HIGH", "CRITICAL")]


def validate_scan_reports(audit, trivy):
    if not isinstance(audit.get("dependencies"), list) or not audit["dependencies"]:
        raise ValueError("El informe Python no contiene dependencias analizadas")
    types = {result.get("Type") for result in trivy.get("Results", [])}
    if not {"debian", "python-pkg"}.issubset(types):
        raise ValueError("Trivy no ha analizado los paquetes del sistema y de Python")


def runtime_evidence(image):
    result = run(["docker", "run", "--rm", *security.RUN_FLAGS, "--network", "none",
                  "--entrypoint", "python", image, "tools/security.py"], capture_output=True, text=True)
    evidence = json.loads(result.stdout)
    if evidence["spec_sha256"] != file_hash(ROOT / "tools/security-exceptions.json"):
        raise ValueError("La imagen no contiene la politica de excepciones aprobada")
    security.validate_evidence(evidence["evidence"])
    return evidence["evidence"]


def check_release(args):
    reports = Path(args.reports).resolve()
    reports.mkdir(parents=True, exist_ok=True)
    approval = reports / "approval.json"
    approval.unlink(missing_ok=True)
    tools = tooling_image()
    audit = subprocess.run([
        "docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
        "-e", "HOME=/tmp", "-v", f"{ROOT / 'requirements.txt'}:/work/requirements.txt:ro",
        "-v", f"{reports}:/reports", tools, "pip-audit", "-r", "requirements.txt",
        "--require-hashes", "--disable-pip", "--no-deps", "--progress-spinner", "off",
        "--format", "json", "--output", "/reports/pip-audit.json",
    ])
    if audit.returncode not in (0, 1) or not (reports / "pip-audit.json").is_file():
        raise RuntimeError("No se pudo completar el análisis de dependencias")
    run(["docker", "build", "-t", args.image, str(ROOT)])
    candidate = image_id(args.image)
    evidence = runtime_evidence(candidate)
    native = run(["docker", "run", "--rm", *security.RUN_FLAGS, "--network", "bridge", "-e", "TELEGRAM_BOT_TOKEN=",
                  "--entrypoint", "python", candidate, "tools/native.py"], capture_output=True, text=True)
    native_report = json.loads(native.stdout)
    expected = json.loads((ROOT / "tools/ffmpeg.json").read_text())
    if {key: value for key, value in native_report["inventory"].items() if key != "binaries"} != expected:
        raise ValueError("El inventario nativo no coincide con el codigo fuente aprobado")
    (reports / "native.json").write_text(native.stdout)
    native_findings = [v for v in native_report["advisories"] if v["status"] == "blocking"]
    with (reports / "tests.log").open("w") as log:
        tests = subprocess.run([
            "docker", "run", "--rm", *security.RUN_FLAGS, "--network", "none", "-e", "TELEGRAM_BOT_TOKEN=",
            "--entrypoint", "python", candidate, "-m", "unittest", "discover", "-s", "tests", "-v",
        ], stdout=log, stderr=subprocess.STDOUT)
        smoke = subprocess.run([
            "docker", "run", "--rm", *security.RUN_FLAGS, "--network", "none", "-e", "TELEGRAM_BOT_TOKEN=",
            candidate, "python", "-c",
            "import app; assert app.app.test_client().get('/access').status_code == 200; print('Web smoke: OK')",
        ], stdout=log, stderr=subprocess.STDOUT)
    print((reports / "tests.log").read_text())
    images = json.loads((ROOT / "tools/images.json").read_text())
    archive = reports / "image.tar"
    try:
        run(["docker", "image", "save", "-o", str(archive), candidate])
        run([
            "docker", "run", "--rm", "-v", f"{reports}:/reports",
            "-v", "reclip-trivy-cache:/root/.cache/trivy", images["trivy"],
            "image", "--input", "/reports/image.tar", "--scanners", "vuln", "--timeout", "10m",
            "--format", "json", "--output", "/reports/trivy.json",
        ])
    finally:
        archive.unlink(missing_ok=True)
    audit_report = json.loads((reports / "pip-audit.json").read_text())
    trivy_report = json.loads((reports / "trivy.json").read_text())
    validate_scan_reports(audit_report, trivy_report)
    vulnerabilities = [v for d in audit_report["dependencies"] for v in d.get("vulns", [])]
    skipped = [d for d in audit_report["dependencies"] if d.get("skip_reason")]
    spec = json.loads((ROOT / "tools/security-exceptions.json").read_text())
    assessed = security.assess_findings(trivy_report, spec, evidence, candidate)
    assessed["spec_sha256"] = file_hash(ROOT / "tools/security-exceptions.json")
    (reports / "security.json").write_text(json.dumps(assessed, indent=2) + "\n")
    findings = assessed["blocking"]
    print(f"pip-audit: {len(vulnerabilities)} vulnerabilidades, {len(skipped)} paquetes omitidos")
    print(f"Trivy: {len(findings)} avisos bloqueantes; {len(assessed['accepted'])} asociaciones con excepcion temporal")
    print(f"FFmpeg nativo: {len(native_findings)} avisos pendientes")
    print(f"FFmpeg nativo: {sum(v['status'] == 'risk_accepted' for v in native_report['advisories'])} riesgos aceptados temporalmente")
    if findings:
        print(f"CVE distintos: {len({finding['VulnerabilityID'] for finding in findings})}; detalles en trivy.json")
    if audit.returncode or vulnerabilities or skipped or findings or native_findings or tests.returncode or smoke.returncode:
        raise RuntimeError("Candidato bloqueado; revisa los informes antes de actualizar")
    result = {
        "image_id": candidate,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "requirements_sha256": file_hash(ROOT / "requirements.txt"),
        "native_spec_sha256": file_hash(ROOT / "tools/ffmpeg.json"),
        "exceptions_sha256": file_hash(ROOT / "tools/security-exceptions.json"),
        "exceptions_expires_at": spec["expires_at"],
        "reports": {name: file_hash(reports / name) for name in REPORT_FILES},
        "policy": POLICY,
    }
    approval.write_text(json.dumps(result, indent=2) + "\n")
    print(f"Candidato verificado: {candidate}. Despliegue manual disponible; informes en {reports}")


def load_approval(reports, now=None):
    reports = Path(reports)
    approval = json.loads((reports / "approval.json").read_text())
    now = now or datetime.datetime.now(datetime.timezone.utc)
    created = datetime.datetime.fromisoformat(approval["created_at"])
    age = (now - created).total_seconds()
    if not 0 <= age <= MAX_REPORT_AGE:
        raise ValueError("El análisis ha caducado; vuelve a ejecutar check")
    if approval.get("policy") != POLICY:
        raise ValueError("Política de análisis no reconocida")
    if set(approval["reports"]) != set(REPORT_FILES):
        raise ValueError("Faltan informes de análisis")
    for name in REPORT_FILES:
        if file_hash(reports / name) != approval["reports"][name]:
            raise ValueError("Los informes han cambiado desde el análisis")
    if file_hash(ROOT / "requirements.txt") != approval["requirements_sha256"]:
        raise ValueError("Las dependencias han cambiado desde el análisis")
    if file_hash(ROOT / "tools/ffmpeg.json") != approval["native_spec_sha256"]:
        raise ValueError("El codigo fuente o la configuracion de FFmpeg han cambiado desde el analisis")
    if file_hash(ROOT / "tools/security-exceptions.json") != approval["exceptions_sha256"]:
        raise ValueError("Las excepciones han cambiado desde el analisis")
    spec = json.loads((ROOT / "tools/security-exceptions.json").read_text())
    security.validate_exception_period(spec, now)
    native.validate_exceptions(json.loads((ROOT / "tools/ffmpeg.json").read_text()), spec.get("native_ffmpeg"), now)
    candidate = approval["image_id"]
    guards = json.loads((reports / "security.json").read_text())
    if guards["image_id"] != candidate or guards["spec_sha256"] != approval["exceptions_sha256"]:
        raise ValueError("Las excepciones no pertenecen a la imagen aprobada")
    assessed = security.assess_findings(json.loads((reports / "trivy.json").read_text()), spec,
                                        guards["evidence"], candidate, now)
    if assessed["blocking"]:
        raise ValueError("La imagen tiene avisos sin excepcion valida")
    if image_id(candidate) != candidate:
        raise ValueError("La imagen analizada no está disponible")
    return approval


def save_image(env_file, image):
    path = Path(env_file)
    original = path.stat()
    lines = [line for line in path.read_text().splitlines()
             if not line.strip().startswith(("RECLIP_IMAGE=", "export RECLIP_IMAGE="))]
    lines.append(f"RECLIP_IMAGE={image}")
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        output.write("\n".join(lines) + "\n")
    try:
        temporary.chmod(original.st_mode & 0o777)
        if os.getuid() == 0:
            os.chown(temporary, original.st_uid, original.st_gid)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def deploy_release(args):
    approval = load_approval(args.reports)
    if args.approve_image != approval["image_id"]:
        raise ValueError("Debes aprobar explícitamente el identificador de la imagen analizada")
    prefix = ["docker", "compose"]
    environment = dict(os.environ, RECLIP_IMAGE=approval["image_id"])
    if args.portainer_volume:
        images = json.loads((ROOT / "tools/images.json").read_text())
        prefix = ["docker", "run", "--rm", "-e", f"RECLIP_IMAGE={approval['image_id']}",
                  "-v", "/var/run/docker.sock:/var/run/docker.sock",
                  "-v", f"{args.portainer_volume}:/data:ro", images["compose"], "compose"]
    compose = prefix + ["--env-file", args.env_file, "--project-name", args.project,
                        "-f", args.compose]
    config = json.loads(run(compose + ["config", "--format", "json"], env=environment,
                            capture_output=True, text=True).stdout)
    service = config["services"]["reclip"]
    if service.get("image") != approval["image_id"] or "build" in service:
        raise ValueError("Compose debe usar la imagen analizada, sin reconstrucción")
    security.validate_service(service)
    for volume in config.get("volumes", {}).values():
        if volume.get("driver_opts") or volume.get("driver", "local") != "local":
            raise ValueError("No se permiten volumenes con opciones de montaje privilegiadas")
        existing = json.loads(run(["docker", "volume", "inspect", volume["name"]],
                                  capture_output=True, text=True).stdout)[0]
        security.validate_volume(existing)
    runtime_evidence(approval["image_id"])
    previous = subprocess.run(["docker", "inspect", "reclip", "--format", "{{.Image}}"],
                              capture_output=True, text=True)
    run(compose + ["up", "-d", "--no-build", "--pull", "never", "reclip"], env=environment)
    if image_id(approval["image_id"]) != run(
        ["docker", "inspect", "reclip", "--format", "{{.Image}}"],
        capture_output=True, text=True,
    ).stdout.strip():
        raise RuntimeError("El contenedor no usa la imagen aprobada")
    container = json.loads(run(["docker", "inspect", "reclip"], capture_output=True, text=True).stdout)[0]
    security.validate_container(container)
    live = json.loads(run(["docker", "exec", "reclip", "python", "tools/security.py"],
                         capture_output=True, text=True).stdout)
    security.validate_evidence(live["evidence"])
    if live["spec_sha256"] != approval["exceptions_sha256"]:
        raise RuntimeError("Produccion no usa las excepciones aprobadas")
    deployment = dict(approval, previous_image_id=previous.stdout.strip() if previous.returncode == 0 else None,
                       compose=args.compose, project=args.project, runtime_evidence=live["evidence"])
    (Path(args.reports) / "deployment.json").write_text(json.dumps(deployment, indent=2) + "\n")
    if args.portainer_volume:
        run(["docker", "run", "--rm", "--user", "0", "--network", "none",
             "-v", f"{args.portainer_volume}:/data", "--entrypoint", "python", approval["image_id"],
             "-c", "import sys; from tools.release import save_image; save_image(sys.argv[1], sys.argv[2])",
             args.env_file, approval["image_id"]])
    else:
        save_image(args.env_file, approval["image_id"])
    print("Imagen aprobada desplegada; imagen anterior registrada en deployment.json")


def main():
    parser = argparse.ArgumentParser(description="Actualizaciones verificadas y despliegue manual de ReClip")
    commands = parser.add_subparsers(dest="command", required=True)
    lock = commands.add_parser("lock")
    lock.add_argument("--upgrade", action="store_true")
    lock.set_defaults(handler=lock_dependencies)
    check = commands.add_parser("check")
    check.add_argument("--image", default="reclip:candidate")
    check.add_argument("--reports", default=str(ROOT / "reports"))
    check.set_defaults(handler=check_release)
    deploy = commands.add_parser("deploy")
    deploy.add_argument("--approve-image", required=True)
    deploy.add_argument("--compose", default=str(ROOT / "docker-compose.yaml"))
    deploy.add_argument("--env-file", default=str(ROOT / ".env"))
    deploy.add_argument("--project", default="reclip")
    deploy.add_argument("--reports", default=str(ROOT / "reports"))
    deploy.add_argument("--portainer-volume")
    deploy.set_defaults(handler=deploy_release)
    args = parser.parse_args()
    try:
        args.handler(args)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, RuntimeError) as error:
        parser.exit(1, f"Error: {error}\n")


if __name__ == "__main__":
    main()
