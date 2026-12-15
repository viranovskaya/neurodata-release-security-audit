"""Data stored in an audit report."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

Severity = Literal["high", "review", "info"]
EntryType = Literal[
    "file",
    "directory",
    "format_directory",
    "symlink",
    "other",
    "unreadable",
]
CoverageStatus = Literal[
    "fully_inspected_metadata",
    "header_or_structure_only",
    "payload_not_opened",
    "unsupported_manual_review",
    "not_traversed",
]
ContainerMemberType = Literal[
    "file",
    "directory",
    "symlink",
    "hardlink",
    "special",
    "unknown",
]
ReferenceStatus = Literal[
    "valid_internal",
    "missing",
    "external",
    "through_symlink",
    "case_mismatch",
    "not_regular_file",
]
ReleaseState = Literal[
    "integrity_failed",
    "high_findings",
    "review_findings",
    "coverage_gaps",
    "no_data",
    "insufficient_coverage",
    "clear",
]

_SEVERITY_ORDER = {"high": 0, "review": 1, "info": 2}
_COVERAGE_ORDER = {
    "fully_inspected_metadata": 0,
    "header_or_structure_only": 1,
    "payload_not_opened": 2,
    "unsupported_manual_review": 3,
    "not_traversed": 4,
}


def classify_release(summary: Mapping[str, object]) -> tuple[ReleaseState, int]:
    """Return the single release-decision state shared by every renderer."""
    coverage_gaps = int(summary["unsupported_manual_review"]) + int(
        summary["not_traversed"]
    )
    if not (
        bool(summary["manifest_recheck_passed"])
        and bool(summary["release_tree_recheck_passed"])
    ):
        return "integrity_failed", coverage_gaps
    if int(summary["findings_high"]):
        return "high_findings", coverage_gaps
    if int(summary["findings_review"]):
        return "review_findings", coverage_gaps
    if coverage_gaps:
        return "coverage_gaps", coverage_gaps
    if not summary["files_inspected"]:
        return ("insufficient_coverage" if summary["manifest_files"] else "no_data"), 0
    return "clear", 0


NO_INSPECTION = {
    "no_data": "NO DATA: no files found. Select a populated dataset folder and scan again.",
    "insufficient_coverage": "INSUFFICIENT COVERAGE: no metadata inspected. Include the associated metadata files and scan again.",
}


def inspection_counts(data: dict) -> dict[str, int]:
    """Partition reader targets; schema 2 retains overlapping activity logs."""
    inspected = set(data["files_inspected"])
    skipped = {item["path"] for item in data["skipped_files"]}
    counts = dict(full=0, bounded=0, partial=0, skipped=0)
    for entry in data["coverage"]:
        if entry["entry_type"] not in {"file", "format_directory"}:
            continue
        path = entry["path"]
        if path not in inspected:
            counts["skipped"] += 1
        elif path in skipped or entry["status"] in {"unsupported_manual_review", "not_traversed"}:
            counts["partial"] += 1
        elif entry["status"] == "fully_inspected_metadata":
            counts["full"] += 1
        else:
            counts["bounded"] += 1
    return counts


def inspection_summary(data: dict) -> str:
    return ("Full metadata: {full} | Header/structure only: {bounded} | "
            "Partial: {partial} | Skipped: {skipped}").format(**inspection_counts(data))


def release_message(summary: Mapping[str, object]) -> str:
    state, _ = classify_release(summary)
    if state in NO_INSPECTION:
        return "HOLD - " + NO_INSPECTION[state]
    return {
        "integrity_failed": "STOP - scan integrity failed; run a new audit.",
        "high_findings": "HOLD - resolve high-priority findings before release.",
        "review_findings": "HOLD - curator review required.",
        "coverage_gaps": "HOLD - manual review required for incomplete coverage.",
        "clear": "NOT APPROVED - review coverage and format limits before sharing.",
    }[state]


@dataclass(frozen=True)
class Finding:
    code: str
    severity: Severity
    path: str
    location: str
    evidence: str
    message: str

    def sort_key(self) -> tuple[int, str, str, str, str, str]:
        return (
            _SEVERITY_ORDER[self.severity],
            self.path,
            self.location,
            self.code,
            self.evidence,
            self.message,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "location": self.location,
            "evidence": self.evidence,
            "message": self.message,
        }


@dataclass(frozen=True)
class SkippedFile:
    path: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "reason": self.reason}


@dataclass(frozen=True)
class CoverageEntry:
    path: str
    entry_type: EntryType
    status: CoverageStatus
    reason: str

    def sort_key(self) -> tuple[str, int, str]:
        return (self.path, _COVERAGE_ORDER[self.status], self.entry_type)

    def to_dict(self) -> dict[str, str]:
        return {
            "path": self.path,
            "entry_type": self.entry_type,
            "status": self.status,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    size_bytes: int
    sha256: str

    def to_dict(self) -> dict[str, str | int]:
        return {
            "path": self.path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class ContainerMember:
    container_path: str
    member_path: str
    member_type: ContainerMemberType
    size_bytes: int
    compressed_bytes: int
    encrypted: bool

    def sort_key(self) -> tuple[str, str, str]:
        return (self.container_path, self.member_path, self.member_type)

    def to_dict(self) -> dict[str, str | int | bool]:
        return {
            "container_path": self.container_path,
            "member_path": self.member_path,
            "member_type": self.member_type,
            "size_bytes": self.size_bytes,
            "compressed_bytes": self.compressed_bytes,
            "encrypted": self.encrypted,
        }


@dataclass(frozen=True)
class ReferenceEntry:
    source_path: str
    location: str
    target: str
    status: ReferenceStatus
    reason: str

    def sort_key(self) -> tuple[str, str, str]:
        return (self.source_path, self.location, self.target)

    def to_dict(self) -> dict[str, str]:
        return {
            "source_path": self.source_path,
            "location": self.location,
            "target": self.target,
            "status": self.status,
            "reason": self.reason,
        }


@dataclass
class ScanReport:
    scanner_version: str
    files_inspected: list[str] = field(default_factory=list)
    skipped_files: list[SkippedFile] = field(default_factory=list)
    coverage: list[CoverageEntry] = field(default_factory=list)
    manifest: list[ManifestEntry] = field(default_factory=list)
    container_members: list[ContainerMember] = field(default_factory=list)
    references: list[ReferenceEntry] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    manifest_recheck_passed: bool = True
    release_tree_recheck_passed: bool = True
    schema_version: str = "2"

    def normalized(self) -> ScanReport:
        findings = sorted(set(self.findings), key=Finding.sort_key)
        skipped = sorted(set(self.skipped_files), key=lambda item: (item.path, item.reason))
        coverage = sorted(set(self.coverage), key=CoverageEntry.sort_key)
        manifest = sorted(set(self.manifest), key=lambda item: item.path)
        container_members = sorted(
            set(self.container_members),
            key=ContainerMember.sort_key,
        )
        references = sorted(set(self.references), key=ReferenceEntry.sort_key)
        return ScanReport(
            scanner_version=self.scanner_version,
            files_inspected=sorted(set(self.files_inspected)),
            skipped_files=skipped,
            coverage=coverage,
            manifest=manifest,
            container_members=container_members,
            references=references,
            findings=findings,
            manifest_recheck_passed=self.manifest_recheck_passed,
            release_tree_recheck_passed=self.release_tree_recheck_passed,
            schema_version=self.schema_version,
        )

    def to_dict(self) -> dict[str, object]:
        report = self.normalized()
        counts = {severity: 0 for severity in ("high", "review", "info")}
        for finding in report.findings:
            counts[finding.severity] += 1
        coverage_counts = {status: 0 for status in _COVERAGE_ORDER}
        for entry in report.coverage:
            coverage_counts[entry.status] += 1
        return {
            "schema_version": report.schema_version,
            "scanner_version": report.scanner_version,
            "summary": {
                "files_inspected": len(report.files_inspected),
                "files_skipped": len(report.skipped_files),
                "entries_total": len(report.coverage),
                "manifest_files": len(report.manifest),
                "container_members": len(report.container_members),
                "references_checked": len(report.references),
                "references_valid": sum(
                    item.status == "valid_internal" for item in report.references
                ),
                "manifest_recheck_passed": report.manifest_recheck_passed,
                "release_tree_recheck_passed": (
                    report.release_tree_recheck_passed
                ),
                "fully_inspected_metadata": coverage_counts[
                    "fully_inspected_metadata"
                ],
                "header_or_structure_only": coverage_counts[
                    "header_or_structure_only"
                ],
                "payload_not_opened": coverage_counts["payload_not_opened"],
                "unsupported_manual_review": coverage_counts[
                    "unsupported_manual_review"
                ],
                "not_traversed": coverage_counts["not_traversed"],
                "findings_high": counts["high"],
                "findings_review": counts["review"],
                "findings_info": counts["info"],
            },
            "files_inspected": report.files_inspected,
            "skipped_files": [item.to_dict() for item in report.skipped_files],
            "coverage": [item.to_dict() for item in report.coverage],
            "manifest": [item.to_dict() for item in report.manifest],
            "container_members": [
                item.to_dict() for item in report.container_members
            ],
            "references": [item.to_dict() for item in report.references],
            "findings": [item.to_dict() for item in report.findings],
        }
