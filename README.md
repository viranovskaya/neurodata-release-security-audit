# NeuroData Release Security Audit

[![Tests](https://github.com/viranovskaya/neurodata-release-security-audit/actions/workflows/tests.yml/badge.svg)](https://github.com/viranovskaya/neurodata-release-security-audit/actions/workflows/tests.yml)
[![Beta release](https://img.shields.io/github/v/release/viranovskaya/neurodata-release-security-audit?include_prereleases&label=beta)](https://github.com/viranovskaya/neurodata-release-security-audit/releases)
[![MIT license](https://img.shields.io/github/license/viranovskaya/neurodata-release-security-audit)](LICENSE)

**A local final check for EEG and neuroimaging datasets before sharing them.**

[Get the researcher beta package](https://neurodata-audit-researcher-beta.viranovskaya.workers.dev/)
· [Download v0.3.0b6 from GitHub](https://github.com/viranovskaya/neurodata-release-security-audit/releases/tag/v0.3.0b6)
· [See supported formats](#supported-formats)

Point the audit at a dataset on your computer. It checks privacy-relevant
metadata, forgotten files, broken references and scan coverage, then writes a
readable report. Dataset files are not uploaded or modified.

![Top of an HTML audit report: a hold, the reason, next step and coverage summary](docs/assets/synthetic-report-preview.png)

*Actual report generated from the included [synthetic reviewer demo](examples/reviewer_demo).
The demo deliberately produces a hold; no participant data appears in this image.*

> **Beta software:** this tool helps a human curator find things to review. It
> does not prove anonymity, approve a release, or replace legal, ethical or
> scientific review.

## Quick start

Use Python 3.10–3.13 (CI covers 3.10, 3.12 and 3.13). Download the wheel and
`SHA256SUMS` from the
[`v0.3.0b6` prerelease](https://github.com/viranovskaya/neurodata-release-security-audit/releases/tag/v0.3.0b6). In the download folder, calculate the wheel hash and compare it with the wheel's line in `SHA256SUMS` before installing:

```bash
shasum -a 256 neurodata_release_security_audit-0.3.0b6-py3-none-any.whl
# Linux: sha256sum neurodata_release_security_audit-0.3.0b6-py3-none-any.whl
```

On Windows PowerShell, compare this result with the wheel entry in
`SHA256SUMS`:

```powershell
(Get-FileHash .\neurodata_release_security_audit-0.3.0b6-py3-none-any.whl -Algorithm SHA256).Hash
```

Then install it in a fresh environment:

The examples select Python 3.13 explicitly. Install it first, or replace `3.13`
with an installed supported version (3.10–3.13). A generic `python3` or `py`
command may select a newer, unsupported interpreter. Check the selected version
with `python3.13 --version` or `py -3.13 --version` before proceeding.

macOS or Linux:

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python3 -m pip install ./neurodata_release_security_audit-0.3.0b6-py3-none-any.whl
```

Windows PowerShell:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .\neurodata_release_security_audit-0.3.0b6-py3-none-any.whl
```

Start the local browser interface:

```bash
neurodata-security-audit ui
```

On Windows, run `.\.venv\Scripts\neurodata-security-audit.exe ui` instead.

Your browser will open a temporary page on `127.0.0.1`.

1. Enter the full path to the dataset folder.
2. Enter a separate, new folder for the reports.
3. Choose **Run local audit**.
4. Open the HTML report and review every high, review and coverage item.

The dataset stays on your computer. The interface reads it in place and writes
`audit.json`, `audit.md` and `audit.html` to the report folder. It never
uploads dataset files or report contents.

Close the terminal process with `Ctrl+C` when you finish.

## What the audit checks

- participant, staff, device and acquisition metadata;
- names, dates, IDs, local paths, email addresses, credentials and known private
  terms in supported fields;
- every file, folder, symlink and unsupported filesystem entry in the release;
- linked files used by BrainVision, EEGLAB and supported BIDS structures;
- ZIP and TAR member names and structure without extraction;
- whether files or symlink targets changed during the scan;
- whether a file was fully inspected, inspected only at header level, skipped,
  unsupported or left for manual review.

Finding values are masked in reports, but paths and other metadata may still
identify people or reveal private information. Keep reports private until a
human has reviewed and redacted them.

## Supported formats

The base install handles BIDS metadata, small text/configuration files,
BrainVision headers, EDF/BDF headers, XLSX, DOCX, ZIP and TAR. Optional readers
extend metadata coverage:

| Format | What is inspected | Extra |
|---|---|---|
| BIDS JSON/TSV/CSV and small text files | decoded metadata and bounded text | base |
| BrainVision | header and marker metadata, linked-file references | base |
| EDF/BDF | common fixed header, not signal samples | base |
| XLSX/DOCX | bounded text, comments, core metadata, macros and external links | base |
| ZIP/TAR | member names and archive structure, not member payloads | base |
| FIF, KIT, MFF | metadata through optional MNE readers, without preload | `formats` |
| EEGLAB SET, MATLAB | bounded metadata and selected text; classic MAT5 nested structures have explicit partial-coverage limits | `formats` |
| NIfTI | header metadata, not voxels | `imaging` |
| DICOM | metadata before Pixel Data, not pixels | `imaging` |

For mixed datasets, install both optional groups:

```bash
python3 -m pip install \
  "./neurodata_release_security_audit-0.3.0b6-py3-none-any.whl[formats,imaging]"
```

Format support is intentionally bounded. XLSX inline-string cells are scanned
within the Office XML budgets; numeric cells and formula results are not read
as text metadata. ZIP directories declaring over 10,000 members or over 8 MiB
of metadata are left for manual review before their member list is loaded. A
supported extension does not mean that every payload or every re-identification
risk inside that format is inspected.

## How to read the result

The report separates **findings**, **coverage** and **scan integrity**.

| State | Meaning | What to do |
|---|---|---|
| `STOP` | the release changed during the scan or the audit could not complete safely | do not use this report; make a stable copy and scan again |
| `HOLD` | findings need review, coverage is incomplete, or no metadata was inspected | resolve findings and coverage gaps; for NO DATA or INSUFFICIENT COVERAGE, select the dataset with its metadata and rescan |
| `NOT APPROVED` | no automatic hold; sharing still requires a human decision | review format limits and the release context |

Passing integrity checks only means that the selected release stayed stable
during the audit. It is not proof that the dataset is safe to publish.

## Command-line use

The same audit can run without the browser:

```bash
neurodata-security-audit scan /path/to/dataset \
  --json /path/to/reports/audit.json \
  --markdown /path/to/reports/audit.md \
  --html /path/to/reports/audit.html
```

Report paths must be outside the dataset and must not already exist. Exit status
is `0` when there is no high-priority finding, `1` when a high-priority finding
creates a hold, and `2` when scanning, integrity checking or report publication
fails. Exit status `0` can still mean HOLD. Read the decision, not just the exit code.

The displayed counts separate full metadata, bounded header/structure checks,
partial checks and skipped targets. Each file or recording directory is counted
once. Ordinary folders and links belong to the separate inventory. CLI
`inspected` is full plus bounded. Schema 2 retains its original activity logs:
a partly read file can appear in both `files_inspected` and `skipped_files`.
Do not add those two JSON counts to estimate dataset size.

If you downloaded the researcher beta ZIP or cloned this repository, you can
try its synthetic demo from the unpacked kit or repository root. The standalone
wheel does not include the demo. It deliberately returns a hold:

```bash
mkdir -p /tmp/neurodata-audit-demo-reports
neurodata-security-audit scan examples/reviewer_demo \
  --json /tmp/neurodata-audit-demo-reports/audit.json \
  --markdown /tmp/neurodata-audit-demo-reports/audit.md \
  --html /tmp/neurodata-audit-demo-reports/audit.html
```

If you know private names or identifiers that should never appear in the
release, keep them in a text file outside the dataset and add:

```bash
neurodata-security-audit scan /path/to/dataset \
  --sensitive-terms /private/path/known_identifiers.txt \
  --json /path/to/reports/audit.json \
  --markdown /path/to/reports/audit.md \
  --html /path/to/reports/audit.html
```

Treat audit reports and sensitive-term files as private working material.

## Review a corrected dataset

After fixing a private working copy, scan it again to new report paths. You can
then create a checklist or compare two reports from the same dataset:

```bash
neurodata-security-audit checklist reports/audit.json \
  --tsv review/audit-checklist.tsv

neurodata-security-audit compare \
  reports/baseline.json reports/current.json \
  --confirm-same-dataset \
  --json review/comparison.json \
  --markdown review/comparison.md
```

Documenting an expected or false-positive match records a curator decision. It
does not remove the original finding or turn the audit into release approval.

## What the audit does not do

- prove that a dataset is anonymous;
- certify GDPR, HIPAA, ethics or other legal compliance;
- assess signal, image or tabular re-identification risk;
- deface MRI images, run OCR, inspect image pixels or signal samples;
- scan encrypted archive contents, archive member payloads or Office embedded
  objects;
- inspect NIfTI extension contents or DICOM metadata after the first Pixel Data
  element;
- provide malware analysis, clinical validation or scientific validation;
- protect against a malicious local user controlling the computer during the
  scan.

See the [scope](docs/v0.2_scope.md), [report schema](docs/report_schema.md),
[remediation guide](docs/remediation_guide.md) and [security policy](SECURITY.md)
for the detailed boundaries.

## Evidence and reproducibility

The repository contains code, synthetic fixtures, redacted benchmark labels and
aggregate calibration records. It does not contain participant datasets or
reports generated from potentially sensitive source metadata.

Current evidence includes:

- a 50-case synthetic leak benchmark with 103 labelled findings;
- generated BrainVision, EDF/BDF, FIF, NIfTI and DICOM fixtures;
- three hash-pinned public EEGLAB, KIT and MFF smoke fixtures;
- a fixed, bounded 50-dataset OpenNeuro calibration;
- a fixed public [MATLAB/Office calibration](docs/matlab_office_calibration.md);
- exploratory report-comprehension pilots, which are not leak-detection or
  psychometric validation.

The [historical evidence record](docs/publication_evidence.md) separates the
corrected masking-evaluator replay from historical scores and records a narrow
[MNE-plus-audit workflow comparison](docs/workflow_comparison_protocol.md).
These are bounded engineering checks, not a ranking of privacy tools.
See [the v0.3.0b2 changes and limits](docs/release_0.3.0b2.md) for the later
MATLAB/EEGLAB reader and detection changes.
The [v0.3.0b3 update](docs/release_0.3.0b3.md) adds archive safety limits,
nested DICOM and XLSX coverage fixes, and Windows report-writing checks.
The [v0.3.0b4 update](docs/release_0.3.0b4.md) fixes identifying field-name
masking, indirect HDF5 reads, parser resource limits and incomplete coverage.
The [v0.3.0b5 update](docs/release_0.3.0b5.md) tightens HDF5 reference and
allocation boundaries, Office XML rejection, Markdown safety and artifact checks.
In v0.3.0b6, empty or signal-only inputs no longer look clear. Reports separate
partial inspections from skipped targets and distinguish masked paths that
would otherwise look identical.

The 50-dataset run used scanner **0.2.0.dev0**. It is historical engineering
evidence, not a recalibration of the current beta. It is not a representative privacy
study and not evidence that any source dataset is unsafe. Its exact scope is in
the [calibration record](docs/public_50_dataset_calibration.md).

CI tests Python 3.10, 3.12 and 3.13, base and optional-reader installs, exact
installed wheels outside the source checkout, clean installs on Linux, macOS
and Windows, deterministic builds and report-schema validation.

## Development install

```bash
git clone https://github.com/viranovskaya/neurodata-release-security-audit.git
cd neurodata-release-security-audit
git checkout v0.3.0b6
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install ".[formats,imaging]"
python3 -m unittest -v
```

## Feedback and citation

This is a public beta. Practical reports from researchers using their own local
release copies are especially useful. Do not attach datasets, raw identifiers
or unredacted audit reports to public issues. Use the private reporting path in
[`SECURITY.md`](SECURITY.md) for a possible privacy or security issue.

If you use the software, cite the release described in
[`CITATION.cff`](CITATION.cff). GitHub Releases are the only package
distribution channel for this beta; it is not published on PyPI.

Released under the [MIT License](LICENSE).
