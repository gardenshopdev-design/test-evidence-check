"""Acceptance checks for the standalone synthetic evidence comparator."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "synthetic"
SCRIPT = ROOT / "test_evidence_check.py"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_bytes((json.dumps(value, sort_keys=True) + "\n").encode())


def snapshot(root):
    return {p.relative_to(root).as_posix(): sha(p) for p in root.rglob("*") if p.is_file()}


class Acceptance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "demo"
        shutil.copytree(DEMO, self.root)

    def pin(self, role, folder):
        directory = self.root / folder
        path = directory / "manifest.json"
        manifest = read(path)
        for relative, record in manifest["files"].items():
            record["sha256"] = sha(directory / relative)
        write(path, manifest)
        review_path = self.root / "review.json"
        review = read(review_path)
        review[role]["manifest_sha256"] = sha(path)
        review["policy_sha256"] = sha(self.root / "policy.json")
        write(review_path, review)
        return sha(review_path)

    def scenario(self, folder="candidate", review="review.json", pin=None, as_json=True):
        args = [sys.executable, "-B", str(SCRIPT), "compare", "--policy", str(self.root / "policy.json"),
                "--review", str(self.root / review), "--baseline", str(self.root / "baseline"),
                "--candidate", str(self.root / folder)]
        if pin is None:
            pin = (self.root / (review + ".sha256")).read_text().strip()
        if pin:
            args.extend(["--review-sha256", pin])
        if as_json:
            args.append("--json")
        result = subprocess.run(args, capture_output=True, check=False)
        self.assertEqual(result.stderr, b"")
        return result

    def assert_report(self, code, findings=(), **kwargs):
        result = self.scenario(**kwargs)
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, code, report)
        self.assertEqual(report["exit_code"], code, report)
        issues = {finding["code"] for finding in report["findings"]}
        self.assertTrue(set(findings) <= issues, report)
        return report

    def rewrite(self, edit, folder="candidate", exit_code=None):
        directory = self.root / folder
        path = directory / "results.xml"
        tree = ET.parse(path)
        suite = tree.getroot()
        edit(suite)
        suite.attrib.clear()
        suite.set("name", "configuration")
        path.write_bytes(ET.tostring(suite, encoding="utf-8"))
        if exit_code is not None:
            run_path = directory / "run.json"
            run = read(run_path)
            run["exit_code"] = exit_code
            write(run_path, run)
        return self.pin(folder, folder)

    def test_t01_fixed(self):
        self.assertEqual(self.assert_report(0)["findings"], [])

    def test_t02_same_count_different_identity(self):
        pin = self.rewrite(lambda suite: suite[0].set("name", "substitute"))
        self.assert_report(2, {"required_test_missing", "test_added", "test_removed"}, pin=pin)

    def test_t03_required_skip_and_missing_all_pass(self):
        self.assert_report(2, {"required_test_missing", "test_removed"},
                           folder="candidate-missing", review="review-missing.json")
        pin = self.rewrite(lambda suite: ET.SubElement(suite[0], "skipped"))
        self.assert_report(2, {"required_test_skipped"}, pin=pin)

    def assert_snapshot_change(self, path, kind):
        with (self.root / "candidate" / path).open("ab") as stream:
            stream.write(b"\nchanged\n")
        pin = self.pin("candidate", "candidate")
        report = self.assert_report(1, {"snapshot_changed"}, pin=pin)
        delta = next(f for f in report["findings"] if f["code"] == "snapshot_changed")
        self.assertEqual((delta["path"], delta["candidate"]["kind"]), (path, kind))

    def test_t04_test_changed(self):
        self.assert_snapshot_change("oracle/config-tests.txt", "test")

    def test_t05_fixture_changed(self):
        self.assert_snapshot_change("oracle/fixture.json", "fixture")

    def test_t06_config_changed(self):
        self.assert_snapshot_change("oracle/test-settings.json", "config")

    def test_t07_missing_evidence(self):
        (self.root / "candidate" / "stderr.txt").unlink()
        self.assert_report(2, {"missing_file"})

    def test_t08_digest_mismatch(self):
        (self.root / "candidate" / "stdout.txt").write_bytes(b"tampered")
        self.assert_report(2, {"file_hash_mismatch"})

    def test_t09_comparable_regression_and_noncomparable_regression(self):
        pin = self.rewrite(lambda suite: ET.SubElement(suite[0], "failure"), exit_code=1)
        self.assert_report(3, {"regression"}, pin=pin)
        run_path = self.root / "candidate" / "run.json"
        run = read(run_path)
        run["run_profile"] = "different-profile"
        write(run_path, run)
        pin = self.pin("candidate", "candidate")
        self.assert_report(1, {"possible_regression", "run_profile_differs_from_policy"}, pin=pin)

    def test_t10_duplicate_identity(self):
        pin = self.rewrite(lambda suite: suite[0].set("name", suite[1].get("name")))
        report = self.assert_report(2, {"invalid_junit"}, pin=pin)
        self.assertIn("duplicate", report["findings"][0]["detail"])

    def test_t11_unresolved_and_allowed_defect(self):
        pin = self.rewrite(lambda suite: ET.SubElement(suite[2], "failure"), exit_code=1)
        self.assert_report(1, {"expected_defect_unresolved"}, pin=pin)
        path = self.root / "policy.json"
        policy = read(path)
        policy["baseline_defects"][0]["disposition"] = "known_allowed"
        write(path, policy)
        pin = self.pin("candidate", "candidate")
        self.assert_report(0, pin=pin)

    def test_t12_deterministic_text_and_json(self):
        for as_json in (True, False):
            a = self.scenario(as_json=as_json)
            b = self.scenario(as_json=as_json)
            self.assertEqual((a.returncode, a.stdout), (b.returncode, b.stdout))
            self.assertNotIn(b"\r", a.stdout)

    def test_t14_input_bytes_preserved(self):
        before = snapshot(self.root)
        self.assert_report(0)
        self.assertEqual(before, snapshot(self.root))

    def test_t15_report_run_and_cli_exit_consistency(self):
        pin = self.rewrite(lambda suite: None, exit_code=1)
        self.assert_report(2, {"run_exit_mismatch"}, pin=pin)
        text = self.scenario(pin=pin, as_json=False)
        self.assertEqual(text.returncode, 2)
        self.assertTrue(text.stdout.startswith(b"INSUFFICIENT_EVIDENCE (exit 2)\n"))

    def test_c01_c02_external_pin_and_notice(self):
        self.assert_report(2, {"untrusted_review"}, pin="")
        self.assert_report(2, {"untrusted_review"}, pin="0" * 64)
        path = self.root / "review.json"
        review = read(path)
        review["candidate"]["revision"] = "other"
        write(path, review)
        self.assert_report(2, {"manifest_pin_mismatch"}, pin=sha(path))
        self.assertIn("does not prove", self.assert_report(2, pin="")["notice"])

    def test_c05_limits_and_unsupported_xml(self):
        path = self.root / "candidate" / "results.xml"
        for payload in (b"<!DOCTYPE testsuite><testsuite/>", b"x" * (2 * 1024 * 1024 + 1)):
            path.write_bytes(payload)
            pin = self.pin("candidate", "candidate")
            self.assert_report(2, {"invalid_junit"} if len(payload) < 100 else {"invalid_package"}, pin=pin)

    def test_c05_duplicate_json_counters_and_hidden_cases(self):
        path = self.root / "candidate" / "results.xml"
        scenarios = [
            b'<testsuite name="configuration" tests="9"><testcase classname="config" name="yes"/></testsuite>',
            b'<testsuite name="configuration"><system-out><testcase classname="config" name="hidden"/></system-out></testsuite>',
        ]
        for payload in scenarios:
            with self.subTest(payload=payload):
                path.write_bytes(payload)
                self.assert_report(2, {"invalid_junit"}, pin=self.pin("candidate", "candidate"))
        path = self.root / "policy.json"
        path.write_bytes(b'{"schema": 1, "schema": 1}')
        self.assert_report(2, {"invalid_policy"}, pin=self.pin("candidate", "candidate"))

    def test_c06_priority_and_retention(self):
        def mixed(suite):
            ET.SubElement(suite[0], "failure")
            suite.remove(suite[1])
            ET.SubElement(suite, "testcase", classname="config", name="added")
        pin = self.rewrite(mixed, exit_code=1)
        self.assert_report(2, {"required_test_missing", "test_added", "test_removed", "regression"}, pin=pin)

    def test_c06_regression_over_review(self):
        def mixed(suite):
            ET.SubElement(suite[0], "error")
            ET.SubElement(suite, "testcase", classname="config", name="added")
        pin = self.rewrite(mixed, exit_code=1)
        self.assert_report(3, {"regression", "test_added"}, pin=pin)


if __name__ == "__main__":
    unittest.main()
