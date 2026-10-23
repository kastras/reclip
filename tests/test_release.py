import argparse
import copy
import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import release
from tools import native
from tools import security


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.reports = self.root / "reports"
        self.reports.mkdir()
        (self.root / "requirements.txt").write_text("flask==3.1.3\n")
        (self.root / "tools").mkdir()
        (self.root / "tools/ffmpeg.json").write_text('{"version":"9.0.2"}\n')
        self.image = "sha256:" + "a" * 64
        self.now = datetime.datetime.now(datetime.timezone.utc)
        self.exception_spec = {"approved_at": (self.now - datetime.timedelta(seconds=10)).isoformat(),
                               "expires_at": (self.now + datetime.timedelta(days=6)).isoformat(),
                               "approval": "test approval", "package_groups": {}, "exceptions": []}
        (self.root / "tools/security-exceptions.json").write_text(json.dumps(self.exception_spec))
        for name in release.REPORT_FILES:
            (self.reports / name).write_text("verified\n")
        (self.reports / "trivy.json").write_text('{"Results":[]}')
        (self.reports / "security.json").write_text(json.dumps({
            "image_id": self.image, "spec_sha256": release.file_hash(self.root / "tools/security-exceptions.json"),
            "evidence": guarded_evidence(), "accepted": [], "blocking": []}))
        self.approval = {
            "image_id": self.image,
            "created_at": self.now.isoformat(),
            "requirements_sha256": release.file_hash(self.root / "requirements.txt"),
            "native_spec_sha256": release.file_hash(self.root / "tools/ffmpeg.json"),
            "exceptions_sha256": release.file_hash(self.root / "tools/security-exceptions.json"),
            "reports": {name: release.file_hash(self.reports / name) for name in release.REPORT_FILES},
            "policy": release.POLICY,
        }
        self.write_approval()
        self.addCleanup(patch.stopall)
        patch.object(release, "ROOT", self.root).start()
        self.inspect = patch.object(release, "image_id", return_value=self.image).start()

    def write_approval(self):
        (self.reports / "approval.json").write_text(json.dumps(self.approval))

    def test_valid_candidate_can_be_loaded(self):
        self.assertEqual(release.load_approval(self.reports)["image_id"], self.image)

    def test_expired_or_future_report_is_rejected(self):
        for seconds in (-release.MAX_REPORT_AGE - 1, 60):
            with self.subTest(seconds=seconds):
                self.approval["created_at"] = (self.now + datetime.timedelta(seconds=seconds)).isoformat()
                self.write_approval()
                with self.assertRaises(ValueError):
                    release.load_approval(self.reports, now=self.now)
        self.inspect.assert_not_called()

    def test_modified_scan_is_rejected_before_image_inspection(self):
        (self.reports / "trivy.json").write_text("changed")
        with self.assertRaises(ValueError):
            release.load_approval(self.reports)
        self.inspect.assert_not_called()

    def test_missing_report_is_rejected(self):
        self.approval["reports"].pop("tests.log")
        self.write_approval()
        with self.assertRaises(ValueError):
            release.load_approval(self.reports)

    def test_changed_dependency_lock_is_rejected(self):
        (self.root / "requirements.txt").write_text("flask==0.0.0\n")
        with self.assertRaises(ValueError):
            release.load_approval(self.reports)

    def test_changed_native_source_or_configuration_is_rejected(self):
        (self.root / "tools/ffmpeg.json").write_text('{"version":"9.0.1"}\n')
        with self.assertRaises(ValueError):
            release.load_approval(self.reports)
        self.inspect.assert_not_called()

    def test_changed_exceptions_are_rejected(self):
        (self.root / "tools/security-exceptions.json").write_text('{}')
        with self.assertRaises(ValueError):
            release.load_approval(self.reports)
        self.inspect.assert_not_called()

    def test_expired_exception_blocks_an_otherwise_fresh_approval(self):
        self.exception_spec["expires_at"] = (self.now + datetime.timedelta(minutes=30)).isoformat()
        (self.root / "tools/security-exceptions.json").write_text(json.dumps(self.exception_spec))
        self.approval["exceptions_sha256"] = release.file_hash(self.root / "tools/security-exceptions.json")
        self.write_approval()
        with self.assertRaises(ValueError):
            release.load_approval(self.reports, now=self.now + datetime.timedelta(hours=1))
        self.inspect.assert_not_called()

    def test_native_exception_expiry_is_checked_again_before_deployment(self):
        self.exception_spec["native_ffmpeg"] = {
            "approved_at": (self.now - datetime.timedelta(seconds=10)).isoformat(),
            "expires_at": (self.now + datetime.timedelta(minutes=30)).isoformat(),
            "approval": "user accepted", "version": "9.0.2", "source_sha256": "hash",
            "exceptions": [{"cve": "CVE-reviewed", "reason": "reviewed"}],
        }
        (self.root / "tools/ffmpeg.json").write_text('{"version":"9.0.2","sha256":"hash"}')
        (self.root / "tools/security-exceptions.json").write_text(json.dumps(self.exception_spec))
        self.approval["native_spec_sha256"] = release.file_hash(self.root / "tools/ffmpeg.json")
        self.approval["exceptions_sha256"] = release.file_hash(self.root / "tools/security-exceptions.json")
        self.write_approval()
        with self.assertRaises(ValueError):
            release.load_approval(self.reports, now=self.now + datetime.timedelta(hours=1))
        self.inspect.assert_not_called()

    @patch.object(release, "run")
    def test_wrong_manual_approval_never_runs_compose(self, command):
        args = argparse.Namespace(reports=str(self.reports), approve_image="sha256:" + "b" * 64)
        with self.assertRaises(ValueError):
            release.deploy_release(args)
        command.assert_not_called()

    def test_high_severity_without_fix_still_blocks(self):
        high = {"Severity": "HIGH", "FixedVersion": ""}
        medium = {"Severity": "MEDIUM", "FixedVersion": "1.0"}
        report = {"Results": [{"Vulnerabilities": [high, medium]}, {"Vulnerabilities": None}]}
        self.assertEqual(release.blocking_findings(report), [high])

    def test_empty_or_partial_scan_cannot_be_treated_as_clean(self):
        complete = {"Results": [{"Type": "debian"}, {"Type": "python-pkg"}]}
        with self.assertRaises(ValueError):
            release.validate_scan_reports({"dependencies": []}, complete)
        with self.assertRaises(ValueError):
            release.validate_scan_reports({"dependencies": [{"name": "flask"}]},
                                          {"Results": [{"Type": "python-pkg"}]})

    @patch.object(release, "tooling_image", side_effect=RuntimeError("scanner unavailable"))
    def test_failed_new_check_removes_previous_approval(self, tooling):
        with self.assertRaises(RuntimeError):
            release.check_release(argparse.Namespace(reports=str(self.reports), image="reclip:test"))
        self.assertFalse((self.reports / "approval.json").exists())

    def test_image_selection_preserves_secrets_and_replaces_previous_value(self):
        path = self.root / "stack.env"
        path.write_text("SECRET_KEY=unchanged\nRECLIP_IMAGE=old\nTELEGRAM_BOT_TOKEN=unchanged\n")
        path.chmod(0o600)
        release.save_image(path, self.image)
        self.assertEqual(path.read_text(),
                         f"SECRET_KEY=unchanged\nTELEGRAM_BOT_TOKEN=unchanged\nRECLIP_IMAGE={self.image}\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


def guarded_evidence():
    return {"uid": 1000, "gid": 1000, "cap_eff": 0, "cap_prm": 0, "cap_bnd": 0, "no_new_privs": 1,
            "fstab_empty": True, "infocmp_absent": True, "homed_absent": True,
            "archive_tar_absent": True, "docker_socket_absent": True}


class ScopedExceptionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.datetime.now(datetime.timezone.utc)
        self.spec = {"approved_at": self.now.isoformat(),
                     "expires_at": (self.now + datetime.timedelta(days=7)).isoformat(), "approval": "user approved",
                     "package_groups": {"acl": {"libacl1": "2.3.2-2+b1"}},
                     "exceptions": [{"cve": "CVE-2026-54369", "group": "acl", "condition": "unprivileged", "reason": "no privileged caller"}]}
        self.finding = {"VulnerabilityID": "CVE-2026-54369", "PkgName": "libacl1",
                        "InstalledVersion": "2.3.2-2+b1", "Severity": "HIGH"}

    def assess(self, finding=None, target="debian"):
        return security.assess_findings({"Results": [{"Type": target, "Vulnerabilities": [finding or self.finding]}]},
                                        self.spec, guarded_evidence(), "sha256:test", self.now)

    def test_reviewed_unfixed_version_is_accepted_and_bound_to_image(self):
        result = self.assess()
        self.assertEqual(len(result["accepted"]), 1)
        self.assertEqual(result["blocking"], [])
        self.assertEqual(result["image_id"], "sha256:test")

    def test_new_cve_version_package_critical_or_available_fix_never_gets_waiver(self):
        for change in ({"VulnerabilityID": "CVE-new"}, {"InstalledVersion": "2.3.2-3"},
                       {"PkgName": "other"}, {"Severity": "CRITICAL"}, {"FixedVersion": "2.4.0"}):
            with self.subTest(change=change):
                result = self.assess(dict(self.finding, **change))
                self.assertEqual(len(result["blocking"]), 1)
                self.assertEqual(result["accepted"], [])
        self.assertEqual(len(self.assess(target="python-pkg")["blocking"]), 1)

    def test_expiry_future_approval_and_more_than_seven_days_are_rejected(self):
        for changes in ({"expires_at": self.now.isoformat()},
                        {"approved_at": (self.now + datetime.timedelta(seconds=1)).isoformat()},
                        {"expires_at": (self.now + datetime.timedelta(days=7, seconds=1)).isoformat()}):
            with self.subTest(changes=changes):
                spec = dict(self.spec, **changes)
                with self.assertRaises(ValueError):
                    security.validate_exception_period(spec, self.now)

    def test_missing_or_lost_runtime_guard_rejects_exceptions(self):
        for change in ({"uid": 0}, {"cap_eff": 1}, {"cap_bnd": 1}, {"no_new_privs": 0},
                       {"infocmp_absent": False}, {"fstab_empty": False}, {"homed_absent": False},
                       {"archive_tar_absent": False}, {"docker_socket_absent": False}):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    security.validate_evidence(dict(guarded_evidence(), **change))
        with self.assertRaises(ValueError):
            security.validate_evidence({})

    def test_duplicate_cve_is_rejected(self):
        self.spec["exceptions"].append(self.spec["exceptions"][0])
        with self.assertRaises(ValueError):
            self.assess()

    def test_compose_guards_cannot_be_overridden(self):
        service = {"user": "1000:1000", "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
                   "volumes": [{"type": "volume", "target": "/app/data", "source": "data"}]}
        security.validate_service(service)
        for change in ({"user": "root"}, {"cap_drop": []}, {"cap_add": ["SYS_ADMIN"]},
                       {"security_opt": []}, {"security_opt": ["no-new-privileges:true", "no-new-privileges:false"]},
                       {"security_opt": ["no-new-privileges:true", "seccomp:unconfined"]},
                       {"privileged": True}, {"pid": "host"},
                       {"devices": ["/dev/dri"]}, {"group_add": ["docker"]},
                       {"volumes": [{"type": "bind", "source": "/", "target": "/app/data"}]},
                       {"volumes": [{"type": "bind", "source": "/var/run/docker.sock", "target": "/var/run/docker.sock"}]}):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    security.validate_service(dict(service, **change))

    def test_existing_volume_options_cannot_bypass_compose_configuration(self):
        security.validate_volume({"Driver": "local", "Options": None})
        for volume in ({"Driver": "local", "Options": {"type": "none", "o": "bind", "device": "/"}},
                       {"Driver": "nfs", "Options": None}):
            with self.assertRaises(ValueError):
                security.validate_volume(volume)

    def test_real_container_configuration_is_checked(self):
        container = {"Config": {"User": "1000:1000"},
                     "HostConfig": {"CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"]},
                     "Mounts": [{"Type": "volume", "Destination": "/app/data", "Source": "/var/lib/docker/volumes/data/_data"}]}
        security.validate_container(container)
        changed = copy.deepcopy(container)
        changed["HostConfig"]["Privileged"] = True
        with self.assertRaises(ValueError):
            security.validate_container(changed)


class NativeAuditTests(unittest.TestCase):
    def setUp(self):
        self.spec = {"debian_security_version": "7:9.0.2-1", "configure": ["--disable-decoder=dvdsub"],
                     "excluded_decoders": {"CVE-2026-6385": "dvdsub"}}

    def test_unfixed_advisory_only_excluded_when_decoder_is_actually_absent(self):
        advisory = {"CVE-2026-6385": {"releases": {"sid": {"status": "open"}}}}
        for decoders, expected in (({"aac"}, "component_absent"), ({"dvdsub"}, "blocking")):
            self.assertEqual(native.assess_advisories(self.spec, advisory, decoders)[0]["status"], expected)
        self.spec["configure"] = []
        self.assertEqual(native.assess_advisories(self.spec, advisory, set())[0]["status"], "blocking")

    @patch.object(native, "version_at_least", return_value=False)
    def test_newer_fix_is_not_mistaken_for_included_patch(self, compare):
        advisory = {"CVE-new": {"releases": {"sid": {"status": "resolved", "fixed_version": "7:9.0.2-3"}}}}
        self.assertEqual(native.assess_advisories(self.spec, advisory, set())[0]["status"], "blocking")
        compare.assert_called_once_with("7:9.0.2-1", "7:9.0.2-3")

    @patch.object(native, "version_at_least", return_value=True)
    def test_included_fix_is_recorded(self, compare):
        advisory = {"CVE-fixed": {"releases": {"sid": {"status": "resolved", "fixed_version": "7:9.0.2-1"}}}}
        self.assertEqual(native.assess_advisories(self.spec, advisory, set())[0]["status"], "fixed")

    def test_unknown_release_or_empty_provider_blocks(self):
        self.assertEqual(native.assess_advisories(self.spec, {"CVE-new": {}}, set())[0]["status"], "blocking")
        with self.assertRaises(ValueError):
            native.assess_advisories(self.spec, {}, set())


class NativeExceptionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.datetime.now(datetime.timezone.utc)
        self.inventory = {"version": "9.0.2", "sha256": "source-hash"}
        self.policy = {"approved_at": (self.now - datetime.timedelta(seconds=1)).isoformat(),
                       "expires_at": (self.now + datetime.timedelta(days=6)).isoformat(),
                       "approval": "user accepted risk", "version": "9.0.2", "source_sha256": "source-hash",
                       "exceptions": [{"cve": "CVE-reviewed", "reason": "accepted for this release"}]}
        self.advisory = {"cve": "CVE-reviewed", "status": "blocking", "provider_status": "open",
                         "debian_fixed_version": None}

    def test_only_reviewed_unfixed_advisory_is_accepted_and_risk_remains_visible(self):
        unknown = dict(self.advisory, cve="CVE-new")
        records = native.apply_exceptions(self.inventory, [self.advisory, unknown], self.policy, self.now)
        self.assertEqual(records[0]["status"], "risk_accepted")
        self.assertEqual(records[0]["expires_at"], self.policy["expires_at"])
        self.assertEqual(records[0]["reason"], "accepted for this release")
        self.assertEqual(records[1]["status"], "blocking")
        self.assertEqual(self.advisory["status"], "blocking")

    def test_available_fix_or_unknown_provider_status_cannot_be_excepted(self):
        for advisory in (dict(self.advisory, debian_fixed_version="7:9.0.2-3"),
                         dict(self.advisory, provider_status=None)):
            self.assertEqual(native.apply_exceptions(self.inventory, [advisory], self.policy, self.now)[0]["status"], "blocking")

    def test_expiry_version_source_or_missing_approval_rejects_policy(self):
        for changes in ({"expires_at": self.now.isoformat()}, {"version": "9.0.3"},
                        {"source_sha256": "different"}, {"approval": ""},
                        {"expires_at": (self.now + datetime.timedelta(days=8)).isoformat()}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                native.validate_exceptions(self.inventory, dict(self.policy, **changes), self.now)

    def test_duplicate_or_unjustified_exception_is_rejected(self):
        self.policy["exceptions"].append(dict(self.policy["exceptions"][0]))
        with self.assertRaises(ValueError):
            native.validate_exceptions(self.inventory, self.policy, self.now)
        self.policy["exceptions"] = [{"cve": "CVE-reviewed", "reason": ""}]
        with self.assertRaises(ValueError):
            native.validate_exceptions(self.inventory, self.policy, self.now)


if __name__ == "__main__":
    unittest.main()
