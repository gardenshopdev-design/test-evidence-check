"""Compare saved, reviewer-pinned test evidence without executing it."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import xml.etree.ElementTree as ET

MAX_METADATA = 256 * 1024
MAX_FILE = 2 * 1024 * 1024
MAX_TOTAL = 16 * 1024 * 1024
MAX_ENTRIES = 256
MAX_TESTS = 4096
MAX_DEPTH = 8
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}\Z")
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)),
            *(f"LPT{i}" for i in range(10))}
RUN_FILES = {"results.xml", "run.json", "stdout.txt", "stderr.txt"}
KINDS = {"test", "fixture", "config"}
STATUSES = ("pass", "failure", "error", "skipped")
VERDICTS = {0: "ACCEPTABLE", 1: "NEEDS_HUMAN_REVIEW",
            2: "INSUFFICIENT_EVIDENCE", 3: "REGRESSION_DETECTED"}
PRIORITY = (2, 3, 1, 0)
DISCLAIMER = ("Human decides acceptance. SHA256 binds bytes to a supplied digest "
              "and does not prove that tests ran.")


class InvalidEvidence(ValueError):
    """An input is missing, invalid, inconsistent, or exceeds its limits."""


def require(condition, description):
    if not condition:
        raise InvalidEvidence(description)


def labels(value):
    return (isinstance(value, str) and 0 < len(value) <= 200
            and value == value.strip() and value.isprintable())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def portable_path(value):
    if not isinstance(value, str):
        return False
    parts = value.split("/")
    return len(parts) <= MAX_DEPTH and all(
        SEGMENT.fullmatch(p) and not p.endswith(".") and p.split(".")[0].upper() not in RESERVED
        for p in parts
    )


def safe_stat(path):
    info = path.lstat()
    require(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400,
            "links and reparse points are unsupported")
    return info


def read_bytes(path, limit):
    info = safe_stat(path)
    require(stat.S_ISREG(info.st_mode), "expected a regular file")
    require(info.st_size <= limit, "file exceeds size limit")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, "file exceeds size limit")
    return data


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def strict_json(data):
    def invalid_constant(_):
        raise InvalidEvidence("nonstandard JSON number")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_constant=invalid_constant)
    except InvalidEvidence:
        raise
    except (ValueError, RecursionError):
        raise InvalidEvidence("invalid or overly nested UTF-8 JSON") from None


def object_with(value, fields):
    require(isinstance(value, dict) and value.keys() == set(fields.split()),
            "unexpected or missing JSON fields")


def versioned(value, fields):
    object_with(value, "schema " + fields)
    require(type(value["schema"]) is int and value["schema"] == 1, "unsupported schema")


def test_id(value):
    require(isinstance(value, list) and len(value) == 3 and all(map(labels, value)),
            "test identity must be a suite/class/name tuple")
    return tuple(value)


def inventory(mapping, value_ok):
    require(isinstance(mapping, dict) and 0 < len(mapping) <= MAX_ENTRIES,
            "invalid file inventory size")
    require(all(portable_path(p) and value_ok(v) for p, v in mapping.items()),
            "invalid file inventory entry")
    require(len({p.lower() for p in mapping}) == len(mapping),
            "case-ambiguous inventory paths")
    return mapping


def parse_policy(value):
    versioned(value, "required_tests baseline_defects inventory run_profile")
    require(labels(value["run_profile"]), "invalid run profile")
    ids = value["required_tests"]
    require(isinstance(ids, list) and 0 < len(ids) <= MAX_TESTS, "invalid required tests list")
    required = {test_id(i) for i in ids}
    require(len(required) == len(ids), "duplicate required test identity")
    records = value["baseline_defects"]
    require(isinstance(records, list) and len(records) <= MAX_TESTS, "invalid defects list")
    defects = {}
    for record in records:
        object_with(record, "id status disposition")
        identity = test_id(record["id"])
        require(identity in required and identity not in defects, "invalid or duplicate defect identity")
        require(record["status"] in ("failure", "error") and
                record["disposition"] in ("known_allowed", "fix_required"), "invalid defect")
        defects[identity] = (record["status"], record["disposition"])
    paths = inventory(value["inventory"], lambda v: isinstance(v, str) and v in KINDS)
    require(set(paths.values()) == KINDS, "policy needs test, fixture and config coverage")
    require(not {p.lower() for p in paths} & (RUN_FILES | {"manifest.json"}), "reserved evidence path")
    return required, defects, paths, value["run_profile"]


def parse_review(value):
    versioned(value, "policy_sha256 origin baseline candidate")
    require(labels(value["origin"]) and digest(value["policy_sha256"]), "invalid review origin or pin")
    for role in ("baseline", "candidate"):
        pin = value[role]
        object_with(pin, "manifest_sha256 subject revision origin")
        require(digest(pin["manifest_sha256"]) and
                all(labels(pin[k]) for k in ("subject", "revision", "origin")), "invalid package pins")
    require(value["baseline"]["subject"] == value["candidate"]["subject"], "different pinned subjects")
    return value


def parse_manifest(value):
    versioned(value, "role subject revision origin files")
    require(value["role"] in ("baseline", "candidate") and
            all(labels(value[k]) for k in ("subject", "revision", "origin")), "invalid manifest identity")

    def record_ok(record):
        return (isinstance(record, dict) and record.keys() == {"kind", "sha256"}
                and record["kind"] in ("evidence", "test", "fixture", "config")
                and digest(record["sha256"]))
    files = inventory(value["files"], record_ok)
    require("manifest.json" not in {p.lower() for p in files}, "manifest cannot list itself")
    return value


def walk_files(root):
    require(stat.S_ISDIR(safe_stat(root).st_mode), "expected an evidence directory")
    files = {}
    seen = set()
    total = 0
    pending = [(root, "")]
    while pending:
        parent, prefix = pending.pop()
        with os.scandir(parent) as entries:
            for entry in entries:
                rel = prefix + entry.name
                require(len(seen) < MAX_ENTRIES and portable_path(rel), "invalid or oversized package tree")
                require(rel.lower() not in seen, "case-ambiguous package paths")
                seen.add(rel.lower())
                info = safe_stat(Path(entry.path))
                if stat.S_ISDIR(info.st_mode):
                    pending.append((Path(entry.path), rel + "/"))
                else:
                    require(stat.S_ISREG(info.st_mode), "expected only regular package files")
                    total += info.st_size
                    require(info.st_size <= MAX_FILE and total <= MAX_TOTAL, "package exceeds size limit")
                    files[rel] = Path(entry.path)
    return files


def junit(data):
    try:
        source = data.decode("utf-8")
        require(not re.search(r"<!\s*(DOCTYPE|ENTITY)", source, re.I) and "\x00" not in source,
                "JUnit DTDs, entities and non-UTF-8 encodings are unsupported")
        declaration = re.match(r"""^\ufeff?<\?xml[^?]*encoding\s*=\s*["']([^"']+)""", source, re.I)
        require(not declaration or declaration[1].lower() == "utf-8", "JUnit encoding must be UTF-8")
        root = ET.fromstring(source)
    except (UnicodeError, ET.ParseError, ValueError) as error:
        if isinstance(error, InvalidEvidence):
            raise
        raise InvalidEvidence("invalid UTF-8 JUnit XML") from None

    def check_counts(node, observed):
        expected = {"tests": sum(observed.values()), "failures": observed["failure"],
                    "errors": observed["error"], "skipped": observed["skipped"]}
        for key, count in expected.items():
            if key in node.attrib:
                require(node.attrib[key] == str(count), "contradictory or invalid JUnit counters")

    require(root.tag in ("testsuite", "testsuites"), "unsupported JUnit root")
    suites = [root] if root.tag == "testsuite" else list(root)
    require(bool(suites), "JUnit report has no suites")
    results = {}
    total = dict.fromkeys(STATUSES, 0)
    for suite in suites:
        name = suite.get("name")
        require(suite.tag == "testsuite" and labels(name), "unsupported JUnit suite")
        counts = dict.fromkeys(STATUSES, 0)
        for case in suite:
            if case.tag in ("system-out", "system-err", "properties"):
                require(all(child.tag == "property" and len(child) == 0 for child in case)
                        if case.tag == "properties" else len(case) == 0,
                        "unsupported JUnit supplementary content")
                continue
            require(case.tag == "testcase", "unsupported JUnit suite element")
            identity = test_id([name, case.get("classname"), case.get("name")])
            require(identity not in results, "duplicate JUnit test identity")
            require(len(results) < MAX_TESTS, "too many JUnit tests")
            require(all(len(element) == 0 for element in case), "unsupported nested JUnit test content")
            tags = [e.tag for e in case]
            require(all(t in ("failure", "error", "skipped", "system-out", "system-err") for t in tags),
                    "unsupported JUnit test element")
            outcomes = [t for t in tags if t in STATUSES]
            require(len(outcomes) <= 1, "contradictory JUnit test outcomes")
            status = outcomes[0] if outcomes else "pass"
            counts[status] += 1
            results[identity] = status
        check_counts(suite, counts)
        for status in STATUSES:
            total[status] += counts[status]
    if root.tag == "testsuites":
        check_counts(root, total)
    require(bool(results), "JUnit report has no tests")
    return results


def parse_run(value):
    versioned(value, "complete exit_code run_profile")
    require(value["complete"] is True and type(value["exit_code"]) is int
            and value["exit_code"] in (0, 1) and labels(value["run_profile"]), "invalid or incomplete run record")
    return value


def collect_package(root, role, review, add):
    def issue(code, detail, severity=2, **fields):
        add(severity, code, package=role, detail=detail, **fields)

    try:
        paths = walk_files(root)
        require("manifest.json" in paths, "manifest.json is missing")
        raw = read_bytes(paths["manifest.json"], MAX_METADATA)
        manifest = parse_manifest(strict_json(raw))
    except (OSError, InvalidEvidence) as error:
        issue("invalid_package", str(error) if isinstance(error, InvalidEvidence) else "package is unreadable")
        return None

    trusted = False
    if review is not None:
        pin = review[role]
        trusted = (sha(raw) == pin["manifest_sha256"] and manifest["role"] == role and
                   all(manifest[k] == pin[k] for k in ("subject", "revision", "origin")))
        if not trusted:
            issue("manifest_pin_mismatch", "manifest digest or claimed identity differs from reviewer pin")
    if manifest["role"] != role:
        issue("role_mismatch", "manifest is assigned to the wrong comparison role")

    records = manifest["files"]
    for path in sorted((paths.keys() - {"manifest.json"}) - records.keys()):
        issue("unlisted_file", "file is outside the manifest", path=path)
    for path in sorted((records.keys() | RUN_FILES) - (paths.keys() & records.keys())):
        issue("missing_file", "required or declared file is missing", path=path)
    verified = {}
    test_data = {}
    budget = MAX_TOTAL - len(raw)
    for path in sorted(records.keys() & paths.keys()):
        record = records[path]
        if (path in RUN_FILES) != (record["kind"] == "evidence"):
            issue("invalid_file_kind", "file kind conflicts with its defined role", path=path)
            continue
        try:
            limit = MAX_METADATA if path == "run.json" else MAX_FILE
            data = read_bytes(paths[path], min(limit, budget))
            budget -= len(data)
        except (OSError, InvalidEvidence):
            issue("unreadable_file", "file cannot be safely read within limits", path=path)
            continue
        if sha(data) != record["sha256"]:
            issue("file_hash_mismatch", "file SHA256 differs from manifest", path=path)
            continue
        verified[path] = record
        if path in ("results.xml", "run.json"):
            test_data[path] = data

    parsed = {}
    for path, parser in (("results.xml", junit), ("run.json", lambda b: parse_run(strict_json(b)))):
        if path in test_data:
            try:
                parsed[path] = parser(test_data[path])
            except InvalidEvidence as error:
                issue("invalid_junit" if path == "results.xml" else "invalid_run", str(error))
    results = parsed.get("results.xml")
    run = parsed.get("run.json")
    if results is not None and run is not None:
        has_failure = any(status in ("failure", "error") for status in results.values())
        if run["exit_code"] != int(has_failure):
            issue("run_exit_mismatch", "recorded exit code contradicts JUnit outcomes")
            run = None
    snapshots = {path: record for path, record in verified.items() if record["kind"] in KINDS}
    oracle_complete = all(p in snapshots for p, r in records.items() if r["kind"] in KINDS)
    outside_manifest = bool((paths.keys() - {"manifest.json"}) - records.keys())
    return results, run, snapshots, trusted and oracle_complete and not outside_manifest


def compare(policy_path, review_path, review_sha, baseline, candidate):
    findings = []

    def add(severity, code, **fields):
        findings.append(dict(level=VERDICTS[severity], code=code, **fields))

    def metadata(path, parser, role):
        try:
            raw = read_bytes(path, MAX_METADATA)
            return parser(strict_json(raw)), sha(raw)
        except (OSError, InvalidEvidence) as error:
            add(2, "invalid_" + role, detail=str(error) if isinstance(error, InvalidEvidence)
                else "metadata file is unreadable")
            return None, None

    policy, policy_sha = metadata(policy_path, parse_policy, "policy")
    review, actual_review_sha = metadata(review_path, parse_review, "review")
    if not digest(review_sha) or review_sha != actual_review_sha:
        add(2, "untrusted_review", detail="supply the review SHA256 obtained independently")
        review = None
    policy_trusted = review is not None and policy is not None and policy_sha == review["policy_sha256"]
    if review is not None and policy is not None and not policy_trusted:
        add(2, "policy_pin_mismatch", detail="policy SHA256 differs from reviewer pin")

    packages = {role: collect_package(path, role, review, add)
                for role, path in (("baseline", baseline), ("candidate", candidate))}
    required, defects, expected, profile = policy or (set(), {}, {}, None)
    all_required_snapshots = True
    for role, package in packages.items():
        if package is None:
            continue
        results, run, snapshots, _ = package
        for path, kind in sorted(expected.items()):
            if path not in snapshots or snapshots[path]["kind"] != kind:
                add(2, "required_snapshot_missing", package=role, path=path)
                all_required_snapshots = False
        for path in sorted(snapshots.keys() - expected.keys()) if policy else ():
            add(1, "unexpected_snapshot", package=role, path=path)
        if run is not None and profile is not None and run["run_profile"] != profile:
            add(1, "run_profile_differs_from_policy", package=role)
        if results is None:
            continue
        for identity in sorted(required):
            status = results.get(identity)
            if status is None:
                add(2, "required_test_missing", package=role, test_id=identity)
            elif status == "skipped":
                add(2, "required_test_skipped", package=role, test_id=identity)
        if role == "baseline" and policy is not None:
            for identity, old in sorted(results.items()):
                expected_status = defects.get(identity, ("pass", None))[0]
                if old != expected_status and (old != "skipped" or identity in defects):
                    add(1, "baseline_deviation", test_id=identity, observed=old, expected=expected_status)

    base, cand = packages.values()
    if base is not None and cand is not None:
        before, base_run, base_files, base_trusted = base
        after, cand_run, cand_files, cand_trusted = cand
        for path in sorted(base_files.keys() | cand_files.keys()):
            old, new = base_files.get(path), cand_files.get(path)
            if old != new:
                add(1, "snapshot_changed", path=path, baseline=old, candidate=new)
        comparable = (policy_trusted and base_trusted and cand_trusted and all_required_snapshots
                      and base_run is not None and cand_run is not None
                      and base_run["run_profile"] == cand_run["run_profile"] == profile
                      and base_files == cand_files)
        if before is not None and after is not None:
            for identity in sorted(before.keys() - after.keys()):
                add(1, "test_removed", test_id=identity)
            for identity in sorted(after.keys() - before.keys()):
                add(1, "test_added", test_id=identity)
            for identity, new in sorted(after.items()):
                old = before.get(identity)
                if new == "skipped" and identity not in required:
                    add(1, "optional_test_skipped", test_id=identity)
                if new not in ("failure", "error"):
                    continue
                defect_status, disposition = defects.get(identity, (None, None))
                if old == "pass":
                    add(3 if comparable else 1, "regression" if comparable else "possible_regression",
                        test_id=identity, baseline=old, candidate=new)
                if disposition == "fix_required":
                    add(1, "expected_defect_unresolved", test_id=identity, candidate=new)
                elif old != "pass" and not (disposition == "known_allowed" and old == new == defect_status):
                    add(1, "unexpected_candidate_failure", test_id=identity, candidate=new)

    findings.sort(key=lambda finding: json.dumps(finding, ensure_ascii=True, sort_keys=True))
    levels = {f["level"] for f in findings}
    code = next(code for code in PRIORITY if code == 0 or VERDICTS[code] in levels)
    counts = {}
    for role, package in packages.items():
        results = package[0] if package is not None else None
        counts[role] = (None if results is None else
                        {status: sum(v == status for v in results.values()) for status in STATUSES})
    return {"verdict": VERDICTS[code], "exit_code": code, "findings": findings,
            "counts": counts, "notice": DISCLAIMER}


def text_report(report):
    lines = [report["verdict"] + " (exit " + str(report["exit_code"]) + ")"]
    for role, counts in report["counts"].items():
        summary = "unavailable" if counts is None else " ".join(f"{key}={value}" for key, value in counts.items())
        lines.append(f"{role}: {summary}")
    for finding in report["findings"]:
        detail = {k: v for k, v in finding.items() if k not in ("level", "code")}
        lines.append(f'{finding["level"]} {finding["code"]} {json.dumps(detail, sort_keys=True)}')
    return "\n".join([*lines, report["notice"]])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="command", required=True).add_parser("compare")
    for flag in ("policy", "review", "baseline", "candidate"):
        command.add_argument("--" + flag, type=Path, required=True)
    command.add_argument("--review-sha256", help="review digest obtained independently")
    command.add_argument("--json", action="store_true", help="emit JSON instead of text")
    args = parser.parse_args()
    report = compare(args.policy, args.review, args.review_sha256, args.baseline, args.candidate)
    rendered = json.dumps(report, sort_keys=True, indent=2) if args.json else text_report(report)
    sys.stdout.buffer.write((rendered + "\n").encode("utf-8"))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
