# test-evidence-check

Compare saved test evidence from two runs — a **baseline** and a **candidate** — and get a deterministic verdict with an exit code. Nothing is executed: the tool only reads files that a reviewer has pinned by SHA256.

Version 0.1.0. A single Python file using only the standard library.

## What it does

- Checks that every evidence file matches the SHA256 recorded in its package manifest.
- Checks that each manifest, and the comparison policy, match the digests pinned in a review record.
- Parses the JUnit XML of both runs and compares test identities and outcomes.
- Reports missing or skipped required tests, added or removed tests, changed test/fixture/config snapshots, known defects and regressions.
- Returns one verdict and an exit code that a script or CI job can act on.

## What it does not do

- It does not run tests and does not prove that tests ran. A SHA256 only binds bytes to a digest that someone supplied.
- It does not decide acceptance. Every report ends with: *Human decides acceptance.*
- It does not fetch anything over the network and does not write files.

## Requirements and platforms

| | Status |
|---|---|
| Python | 3.11, 3.12, 3.13 tested. No third-party packages. |
| Linux | Tested. |
| Windows, macOS | **Not qualified.** The code contains Windows-specific path checks, but they have not been tested on Windows. |

## Quick start

From the repository root, run the bundled synthetic example:

```sh
python3 test_evidence_check.py compare \
  --policy examples/synthetic/policy.json \
  --review examples/synthetic/review.json \
  --review-sha256 "$(cat examples/synthetic/review.json.sha256)" \
  --baseline examples/synthetic/baseline \
  --candidate examples/synthetic/candidate
```

Expected output (exit code 0):

```
ACCEPTABLE (exit 0)
baseline: pass=3 failure=1 error=0 skipped=0
candidate: pass=4 failure=0 error=0 skipped=0
Human decides acceptance. SHA256 binds bytes to a supplied digest and does not prove that tests ran.
```

A candidate that lost a required test (exit code 2):

```sh
python3 test_evidence_check.py compare \
  --policy examples/synthetic/policy.json \
  --review examples/synthetic/review-missing.json \
  --review-sha256 "$(cat examples/synthetic/review-missing.json.sha256)" \
  --baseline examples/synthetic/baseline \
  --candidate examples/synthetic/candidate-missing
```

Add `--json` for machine-readable output. Both text and JSON output are deterministic: the same inputs give the same bytes.

In the example, the review digest is stored next to the review file for convenience. In real use, obtain `--review-sha256` through a separate channel (for example, from the reviewer's signed message). Without it the verdict is `INSUFFICIENT_EVIDENCE` (`untrusted_review`).

## Exit codes

| Exit | Verdict | Meaning |
|---|---|---|
| 0 | `ACCEPTABLE` | No findings. |
| 1 | `NEEDS_HUMAN_REVIEW` | Changes a human should look at: tests added or removed, snapshot changes, a possible (non-comparable) regression, an unresolved expected defect. |
| 2 | `INSUFFICIENT_EVIDENCE` | Evidence is missing, invalid, unpinned or inconsistent, or a required test is missing or skipped. |
| 3 | `REGRESSION_DETECTED` | A test that passed in the baseline fails in the candidate, and the two runs are comparable. |

When several findings exist, the verdict follows this priority: **2 > 3 > 1 > 0**. Insufficient evidence outranks a regression, because a regression claim is only meaningful on trusted evidence.

A pass → failure change counts as `REGRESSION_DETECTED` only when all of the following hold:
- the policy and both manifests match the review pins;
- all snapshots required by the policy are present;
- both runs are valid and use the policy's `run_profile`;
- the test, fixture and config snapshots are identical in both packages.

Otherwise it is reported as `possible_regression` (exit 1).

## Inputs

### Trust chain

```
--review-sha256 (obtained independently)
  └─ review.json ── pins ──> policy.json
                 ── pins ──> baseline/manifest.json  ── pins ──> every baseline file
                 ── pins ──> candidate/manifest.json ── pins ──> every candidate file
```

### policy.json

| Field | Content |
|---|---|
| `schema` | `1` |
| `required_tests` | List of test identities `[suite, classname, name]`. |
| `baseline_defects` | List of `{"id": [...], "status": "failure"\|"error", "disposition": "known_allowed"\|"fix_required"}`. |
| `inventory` | `{"relative/path": "test"\|"fixture"\|"config"}`. Must contain at least one of each kind. |
| `run_profile` | Label that both runs must share. |

### review.json

| Field | Content |
|---|---|
| `schema` | `1` |
| `origin` | Label of the review record. |
| `policy_sha256` | SHA256 of `policy.json`. |
| `baseline`, `candidate` | `{"manifest_sha256", "subject", "revision", "origin"}`. Both must name the same `subject`. |

### Evidence package (one directory per run)

| File | Kind in manifest |
|---|---|
| `manifest.json` | — (lists all other files) |
| `results.xml` | `evidence` (JUnit XML) |
| `run.json` | `evidence`: `{"schema": 1, "complete": true, "exit_code": 0\|1, "run_profile": "..."}` |
| `stdout.txt`, `stderr.txt` | `evidence` |
| Files named in the policy `inventory` | `test`, `fixture` or `config` |

`manifest.json` has `schema`, `role` (`baseline` or `candidate`), `subject`, `revision`, `origin` and `files`, where `files` maps each relative path to `{"kind", "sha256"}`. A file in the directory that is not listed in the manifest is a finding. `run.json` `exit_code` must be `1` exactly when the JUnit report contains a failure or error.

### Labels and paths

- Labels (suite, class and test names, subject, revision, origin, run profile): 1–200 printable characters, no leading or trailing whitespace.
- Paths: `/`-separated and relative, at most 8 segments.
  - Each segment: up to 64 characters from `A–Z a–z 0–9 _ - .`; it may not start with `.` or end with `.`.
  - Windows reserved names (`CON`, `NUL`, `COM1`, …) are rejected.
  - Paths that differ only by letter case are rejected.
- Symbolic links and reparse points are rejected.

## JUnit support

Accepted structure:
- Root element `<testsuite>`, or `<testsuites>` whose direct children are `<testsuite>` elements. Nested suites are not supported.
- Every `<testsuite>` needs a `name`. Every `<testcase>` needs `classname` and `name`. The test identity is `(suite name, classname, name)` and must be unique.
- Inside `<testcase>`: at most one of `<failure>`, `<error>`, `<skipped>`, plus optional `<system-out>` / `<system-err>`. These elements may carry text but no child elements.
- Inside `<testsuite>`: `<system-out>`, `<system-err>`, and `<properties>` containing only `<property>` elements.
- Counters `tests`, `failures`, `errors`, `skipped` are optional. When present, they must match the test cases.
- UTF-8 only. DTDs and entities are rejected.

Anything else is rejected as `invalid_junit` (exit 2). The tool fails closed: it does not try to guess the meaning of unsupported structures.

Checked with real runner output (Linux):

| Runner | Result |
|---|---|
| pytest 9.1.1, `--junitxml`, `junit_family=xunit2` | Accepted. A baseline/candidate pair gave `ACCEPTABLE`; an injected regression gave `REGRESSION_DETECTED`. |
| Node.js test runner, `--test-reporter=junit`, tests inside `describe(...)` | Accepted. |
| Node.js test runner, `--test-reporter=junit`, top-level `test(...)` without `describe` | **Rejected**: test cases sit directly under `<testsuites>`. Group tests in `describe(...)`. |

Other runners (Jest, Maven Surefire, Gradle, …) have not been tested.

## Privacy note

Evidence files are pinned by hash, so they cannot be cleaned after pinning. Check them before you pin and share them:
- pytest writes a `hostname` attribute into the JUnit report and prints the absolute `rootdir` to stdout.
- Node.js failure messages contain absolute `file://` paths.

The tool ignores these values, but they stay inside the evidence files.

## Limits

| Limit | Value |
|---|---|
| Metadata file (`policy.json`, `review.json`, `manifest.json`, `run.json`) | 256 KiB |
| Any other file | 2 MiB |
| Total package size | 16 MiB |
| Entries per package tree or inventory | 256 |
| Tests per report or policy | 4096 |
| Path depth | 8 segments |

## Findings

| Level | Codes |
|---|---|
| `INSUFFICIENT_EVIDENCE` | `invalid_policy`, `invalid_review`, `untrusted_review`, `policy_pin_mismatch`, `invalid_package`, `manifest_pin_mismatch`, `role_mismatch`, `unlisted_file`, `missing_file`, `invalid_file_kind`, `unreadable_file`, `file_hash_mismatch`, `invalid_junit`, `invalid_run`, `run_exit_mismatch`, `required_snapshot_missing`, `required_test_missing`, `required_test_skipped` |
| `REGRESSION_DETECTED` | `regression` |
| `NEEDS_HUMAN_REVIEW` | `possible_regression`, `test_added`, `test_removed`, `snapshot_changed`, `unexpected_snapshot`, `optional_test_skipped`, `baseline_deviation`, `expected_defect_unresolved`, `unexpected_candidate_failure`, `run_profile_differs_from_policy` |

## Running the tests

```sh
python3 -m unittest discover -s tests -v
# or, if pytest is installed:
python3 -m pytest tests
```

The tests copy the examples into temporary directories and never modify the repository. `python3 -m unittest discover -s tests -t .` does not work, because `tests/` is not a package. Use one of the commands above.

## License

MIT. See [LICENSE](LICENSE).
