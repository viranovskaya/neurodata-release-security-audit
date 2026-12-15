from __future__ import annotations

from contextlib import nullcontext, redirect_stderr, redirect_stdout
import csv
from datetime import date, datetime, timezone
import hashlib
from html.parser import HTMLParser
from importlib import metadata, util
import io
import json
from numbers import Number
import os
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile
import zlib
from xml.etree.ElementTree import ParseError
from xml.parsers.expat import ExpatError

from neurodata_security_audit.cli import main
from neurodata_security_audit.containers import _zip_directory_bounds, inspect_archive
from neurodata_security_audit.detectors import find_emails
from neurodata_security_audit.imaging import inspect_dicom_metadata
from neurodata_security_audit.html_report import render_html
from neurodata_security_audit.models import (
    CoverageEntry,
    Finding,
    ManifestEntry,
    ReferenceEntry,
    ScanReport,
    classify_release,
)
from neurodata_security_audit.readers import (
    FormatReaderUnavailable,
    _hdf5_text_values,
    _read_mat5_text,
    inspect_eeglab_metadata,
    inspect_matlab_metadata,
    inspect_mne_info,
    inspect_office_metadata,
)
from neurodata_security_audit.reporting import render_json, render_markdown
from neurodata_security_audit.scanner import (
    ScanPolicy,
    _release_collision_findings,
    _tree_signature,
    scan_dataset,
)
from neurodata_security_audit.structured import inspect_delimited


def _write_edf(path: Path, patient: str, recording: str, start_date: str) -> None:
    header = bytearray(b" " * 256)
    header[0:8] = b"0       "
    header[8:88] = patient.encode("ascii").ljust(80)[:80]
    header[88:168] = recording.encode("ascii").ljust(80)[:80]
    header[168:176] = start_date.encode("ascii").ljust(8)[:8]
    header[176:184] = b"12000000"
    header[184:192] = b"256     "
    path.write_bytes(header)


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


class ScannerTests(unittest.TestCase):
    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_eeglab_rejects_unbounded_strings_before_dataset_read(self) -> None:
        import h5py
        import numpy as np

        for dtype in (h5py.string_dtype("utf-8"), "S3000000",
                      np.dtype([("payload", h5py.string_dtype("utf-8"))])):
            with self.subTest(dtype=dtype), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "wide.set"
                with h5py.File(path, "w") as document:
                    subject = document.create_group("EEG").create_dataset("subject", (1,), dtype=dtype)
                    if np.dtype(dtype).fields:
                        subject[0] = ("x" * 3000000,)
                        subject.attrs["MATLAB_class"] = np.bytes_("char")
                    else:
                        subject[0] = "x" * 3000000
                reads = []
                original = h5py.Dataset.__getitem__

                def tracked(item, key, *args, **kwargs):
                    reads.append(item.name)
                    return original(item, key, *args, **kwargs)

                with patch.object(h5py.Dataset, "__getitem__", tracked):
                    report = scan_dataset(Path(directory))
                self.assertEqual([], reads)
                self.assertEqual("unsupported_manual_review", report.coverage[0].status)

    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_eeglab_text_reads_share_one_byte_budget(self) -> None:
        import h5py
        import numpy as np

        path = self.root / "budget.set"
        with h5py.File(path, "w") as document:
            eeg = document.create_group("EEG")
            for field in ("comments", "subject"):
                eeg.create_dataset(field, data=np.array([b"x"], dtype="S40000"))
        sizes = []
        original = h5py.Dataset.__getitem__

        def tracked(item, key, *args, **kwargs):
            sizes.append(item.nbytes)
            return original(item, key, *args, **kwargs)

        with patch.object(h5py.Dataset, "__getitem__", tracked):
            report = scan_dataset(self.root)
        self.assertLessEqual(sum(sizes), 65536)
        self.assertEqual("unsupported_manual_review", report.coverage[0].status)

    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_eeglab_reference_cannot_read_a_signal_alias(self) -> None:
        import h5py
        import numpy as np

        path = self.root / "reference.set"
        with h5py.File(path, "w") as document:
            eeg = document.create_group("EEG")
            data = eeg.create_dataset("data", data=np.array([65, 66, 67], dtype="uint16"))
            data.attrs["MATLAB_class"] = np.bytes_("char")
            subject = eeg.create_dataset("subject", (1,), dtype=h5py.ref_dtype)
            subject[0] = data.ref
        reads = []
        original = h5py.Dataset.__getitem__

        def tracked(item, key, *args, **kwargs):
            reads.append(item.name)
            return original(item, key, *args, **kwargs)

        with patch.object(h5py.Dataset, "__getitem__", tracked):
            report = scan_dataset(self.root)
        self.assertNotIn("/EEG/data", reads)
        self.assertEqual("unsupported_manual_review", report.coverage[0].status)

    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_hdf5_variable_length_class_is_not_loaded(self) -> None:
        import h5py
        import numpy as np

        for extension in ("set", "mat"):
            with self.subTest(extension=extension), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / f"attribute.{extension}"
                with h5py.File(path, "w") as document:
                    text = document.create_dataset("subject", data=np.array([65], dtype="uint16"))
                    text.attrs["MATLAB_class"] = "x" * 3000000
                reads = []
                original = h5py.AttributeManager.__getitem__

                def tracked(attrs, key):
                    reads.append(key)
                    return original(attrs, key)

                with patch.object(h5py.AttributeManager, "__getitem__", tracked):
                    report = scan_dataset(Path(directory))
                self.assertNotIn("MATLAB_class", reads)
                self.assertEqual("unsupported_manual_review", report.coverage[0].status)

    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_eeglab_bounded_reference_text_is_still_inspected(self) -> None:
        import h5py
        import numpy as np

        path = self.root / "text-reference.set"
        with h5py.File(path, "w") as document:
            text = document.create_group("#refs#").create_dataset(
                "text", data=np.array([ord(x) for x in "synthetic@example.org"], dtype="uint16"),
            )
            text.attrs["MATLAB_class"] = np.bytes_("char")
            subject = document.create_group("EEG").create_dataset("subject", (1,), dtype=h5py.ref_dtype)
            subject[0] = text.ref
        report = scan_dataset(self.root)
        self.assertIn("DIRECT_EMAIL", {x.code for x in report.findings})
        self.assertNotIn("synthetic@example.org", render_json(report))

    def test_office_rejects_declarations_in_every_xml_encoding(self) -> None:
        for encoding in ("utf-8", "utf-16", "utf-16-be", "utf-32"):
            with self.subTest(encoding=encoding):
                path = self.root / "entities.docx"
                xml = '<!DOCTYPE doc [<!ENTITY x "synthetic@example.org">]><doc>&x;</doc>'
                with zipfile.ZipFile(path, "w") as document:
                    document.writestr("[Content_Types].xml", "<Types />")
                    document.writestr("word/document.xml", xml.encode(encoding))
                with self.assertRaises((ValueError, ParseError, ExpatError)):
                    inspect_office_metadata(path, path.name, "docx")

    def test_office_keeps_safe_utf16_text_coverage(self) -> None:
        path = self.root / "unicode.docx"
        xml = '<document><p>synthetic@example.org</p></document>'
        with zipfile.ZipFile(path, "w") as document:
            document.writestr("[Content_Types].xml", "<Types />")
            document.writestr("word/document.xml", xml.encode("utf-16"))
        findings = inspect_office_metadata(path, path.name, "docx")
        self.assertIn("DIRECT_EMAIL", {finding.code for finding in findings})

    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_eeglab_signal_identity_cannot_hide_in_the_text_pool(self) -> None:
        import h5py
        import numpy as np

        path = self.root / "hard-alias.set"
        with h5py.File(path, "w") as document:
            data = document.create_group("EEG").create_dataset("data", data=np.array([65], dtype="uint16"))
            data.attrs["MATLAB_class"] = np.bytes_("char")
            document.create_group("#refs#")["alias"] = data
            excluded = {int(h5py.h5o.get_info(data.id).addr)}
            with patch.object(h5py.Dataset, "__getitem__", side_effect=AssertionError("Signal payload read")), \
                 self.assertRaisesRegex(ValueError, "signal references"):
                _hdf5_text_values(document["#refs#/alias"], h5py, excluded=excluded)

    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_eeglab_unknown_signal_layout_is_refused_before_indirect_reads(self) -> None:
        import h5py
        import numpy as np

        for layout in ("group", "softlink"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "signal-layout.set"
                with h5py.File(path, "w") as document:
                    eeg = document.create_group("EEG")
                    pool = document.create_group("#refs#")
                    if layout == "group":
                        data = eeg.create_group("data").create_dataset("samples", data=np.array([65], dtype="uint16"))
                        pool["alias"] = data
                    else:
                        data = pool.create_dataset("alias", data=np.array([65], dtype="uint16"))
                        eeg["data"] = h5py.SoftLink("/#refs#/alias")
                    data.attrs["MATLAB_class"] = np.bytes_("char")
                    eeg.create_dataset("subject", (1,), dtype=h5py.ref_dtype)[0] = data.ref
                reads = []
                original = h5py.Dataset.__getitem__

                def tracked(item, key, *args, **kwargs):
                    reads.append(item.name)
                    return original(item, key, *args, **kwargs)

                with patch.object(h5py.Dataset, "__getitem__", tracked):
                    report = scan_dataset(Path(directory))
                self.assertEqual([], reads)
                self.assertEqual("unsupported_manual_review", report.coverage[0].status)

    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_eeglab_indirect_signal_and_unknown_eeg_roots_are_not_read(self) -> None:
        import h5py
        import numpy as np

        for layout in ("reference-data", "soft-eeg", "dataset-eeg"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "indirect.set"
                with h5py.File(path, "w") as document:
                    signal = document.create_group("#refs#").create_dataset(
                        "signal", data=np.array([65, 66, 67], dtype="uint16"))
                    signal.attrs["MATLAB_class"] = np.bytes_("char")
                    if layout == "reference-data":
                        eeg = document.create_group("EEG")
                        eeg.create_dataset("data", (1,), dtype=h5py.ref_dtype)[0] = signal.ref
                        eeg.create_dataset("subject", (1,), dtype=h5py.ref_dtype)[0] = signal.ref
                    else:
                        document.create_dataset("subject", (1,), dtype=h5py.ref_dtype)[0] = signal.ref
                        if layout == "soft-eeg":
                            document.create_group("hidden")["data"] = signal
                            document["EEG"] = h5py.SoftLink("/hidden")
                        else:
                            document["EEG"] = signal
                reads = []
                original = h5py.Dataset.__getitem__

                def tracked(item, key, *args, **kwargs):
                    reads.append(item.name)
                    return original(item, key, *args, **kwargs)

                with patch.object(h5py.Dataset, "__getitem__", tracked):
                    report = scan_dataset(Path(directory))
                self.assertEqual([], reads)
                self.assertEqual("unsupported_manual_review", report.coverage[0].status)

    def test_markdown_keeps_archive_names_as_literal_text(self) -> None:
        marker = "![synthetic](https://example.invalid/pixel)"
        with zipfile.ZipFile(self.root / "markup.zip", "w") as archive:
            archive.writestr(marker, b"")
        markdown = render_markdown(scan_dataset(self.root))
        self.assertNotIn(marker, markdown)
        self.assertIn(r"\!\[synthetic\]\(https://example.invalid/pixel\)", markdown)

    def test_office_budget_accepts_a_valid_zip64_directory(self) -> None:
        path = self.root / "small-zip64.docx"
        with patch.object(zipfile, "ZIP64_LIMIT", 0), zipfile.ZipFile(path, "w") as document:
            document.writestr("[Content_Types].xml", "<Types />")
            document.writestr("word/document.xml", "<document><p>synthetic</p></document>")
        self.assertEqual([], inspect_office_metadata(path, path.name, "docx"))

    def test_office_member_budget_does_not_trust_a_forged_zip_count(self) -> None:
        path = self.root / "forged.xlsx"
        with zipfile.ZipFile(path, "w") as document:
            for index in range(1001):
                document.writestr(str(index), b"")
        data = bytearray(path.read_bytes())
        end = data.rfind(b"PK\x05\x06")
        struct.pack_into("<HH", data, end + 8, 1, 1)
        path.write_bytes(data)
        with patch.object(zipfile.ZipFile, "_RealGetContents",
                          side_effect=AssertionError("Forged count bypassed the member budget")):
            with self.assertRaises(ValueError):
                inspect_office_metadata(path, path.name, "xlsx")

    def test_failed_structured_parsing_leaves_a_coverage_gap(self) -> None:
        for extension, text, code in (
            ("json", '{"participant_name": "synthetic",}', "MALFORMED_JSON"),
            ("xml", "<participant_name>synthetic", "MALFORMED_XML"),
            ("xml", '<!DOCTYPE p [<!ENTITY x "synthetic">]><p>&x;</p>', "UNSAFE_XML_DECLARATION"),
            ("csv", "participant_name\n" + "x" * 140000 + "\n", "MALFORMED_TABLE"),
        ):
            with self.subTest(extension=extension, code=code):
                path = self.root / f"metadata.{extension}"
                path.write_text(text, encoding="utf-8")
                report = scan_dataset(self.root)
                self.assertIn(code, {item.code for item in report.findings})
                self.assertEqual("unsupported_manual_review", report.coverage[0].status)
                self.assertEqual([path.name], [item.path for item in report.skipped_files])
                self.assertTrue(report.manifest_recheck_passed)
                path.unlink()

    def test_office_directory_limits_apply_before_zip_table_loading(self) -> None:
        path = self.root / "oversized.xlsx"
        for count, name_size in ((1001, 1), (2, 65500)):
            with self.subTest(count=count, name_size=name_size):
                with zipfile.ZipFile(path, "w") as document:
                    for index in range(count):
                        document.writestr(f"{index}-" + "x" * name_size, b"")
                with patch("neurodata_security_audit.readers._OFFICE_MAX_DIRECTORY_BYTES",
                           64 * 1024, create=True), patch.object(zipfile.ZipFile, "_RealGetContents",
                                  side_effect=AssertionError("ZIP table loaded before budget check")):
                    with self.assertRaises(ValueError):
                        inspect_office_metadata(path, path.name, "xlsx")

    def test_email_search_finishes_on_a_full_budget_percent_run(self) -> None:
        try:
            result = subprocess.run(
                [sys.executable, "-B", "-c",
                 "from neurodata_security_audit.detectors import find_emails; "
                 "assert find_emails('%' * (2 * 1024 * 1024)) == ()"],
                capture_output=True, text=True, timeout=3, check=False,
            )
        except subprocess.TimeoutExpired:
            self.fail("Email matching exceeded its time budget on bounded text")
        self.assertEqual(0, result.returncode, result.stderr)

    def test_email_search_preserves_percent_local_parts_and_boundaries(self) -> None:
        self.assertEqual(
            ("%alice@example.org", "bob%lab@example.org", "carol@example.org"),
            find_emails("%alice@example.org bob%lab@example.org carol@example.org éhidden@example.org"),
        )

    @unittest.skipUnless(util.find_spec("h5py"), "h5py is not installed")
    def test_hdf5_indirect_sources_do_not_affect_the_scan(self) -> None:
        import h5py
        import numpy as np

        outside = Path(self.temp_dir.name) / "outside.h5"
        for extension in ("mat", "set"):
            for storage in ("soft-external", "virtual", "external-storage"):
                with self.subTest(extension=extension, storage=storage):
                    for previous in self.root.glob("linked.*"):
                        previous.unlink()
                    seed = "aliceexample"
                    text = f"participant_name: {seed}"
                    with h5py.File(outside, "w") as source:
                        source.create_dataset("notes", data=np.array([text.encode()], dtype="S64"))
                    path = self.root / f"linked.{extension}"
                    raw = Path(self.temp_dir.name) / "outside.raw"
                    raw.write_bytes(text.encode().ljust(64))
                    with h5py.File(path, "w", libver="latest") as document:
                        if storage == "soft-external":
                            document["outside"] = h5py.ExternalLink(str(outside), "/notes")
                            document["comments"] = h5py.SoftLink("/outside")
                        elif storage == "virtual":
                            layout = h5py.VirtualLayout(shape=(1,), dtype="S64")
                            layout[:] = h5py.VirtualSource(str(outside), "notes", shape=(1,))
                            document.create_virtual_dataset("comments", layout)
                        else:
                            document.create_dataset("comments", shape=(1,), dtype="S64",
                                                    external=[(str(raw), 0, 64)])
                    policy = ScanPolicy(sensitive_terms=(seed,))
                    first = scan_dataset(self.root, policy)
                    self.assertFalse(any(item.code == "KNOWN_IDENTIFIER" for item in first.findings),
                                     "The reader consumed text outside the release manifest")
                    self.assertTrue(any(item.code in {
                        "EXTERNAL_DATA_REFERENCE", "FORMAT_METADATA_UNREADABLE",
                        "EEGLAB_METADATA_UNREADABLE", "MATLAB_METADATA_COVERAGE_LIMIT",
                        "EEGLAB_METADATA_COVERAGE_LIMIT",
                    } for item in first.findings))
                    if extension == "set" and storage != "soft-external":
                        self.assertEqual("unsupported_manual_review", first.coverage[0].status)
                    with h5py.File(outside, "r+") as source:
                        source["notes"][0] = b"changed synthetic external note"
                    raw.write_bytes(b"changed synthetic external note".ljust(64))
                    second = scan_dataset(self.root, policy)
                    self.assertEqual(render_json(first), render_json(second))
                    path.unlink()

    def test_private_phone_field_names_are_masked_in_every_report(self) -> None:
        seed = "aliceexample"
        for suffix in ("phone", "phone_number", "telephone", "mobile"):
            key = f"{seed}_{suffix}"
            for extension, text in (
                ("json", json.dumps({"participant": {key: "+1 202 555 0199"}})),
                ("csv", f"{key}\n+1 202 555 0199\n"),
                ("xml", f"<participant><{key}>+1 202 555 0199</{key}></participant>"),
            ):
                with self.subTest(suffix=suffix, extension=extension):
                    path = self.root / f"metadata.{extension}"
                    path.write_text(text, encoding="utf-8")
                    report = scan_dataset(self.root, ScanPolicy(sensitive_terms=(seed,)))
                    self.assertIn("DIRECT_PHONE", {item.code for item in report.findings})
                    for render in (render_json, render_markdown, render_html):
                        self.assertNotIn(seed, render(report))
                    path.unlink()

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_nested_text_and_signal_skip(self) -> None:
        import numpy as np
        from scipy.io import savemat

        for compressed in (False, True):
            path = self.root / "nested.mat"
            savemat(path, {"EEG": {"data": np.full((2, 30000), 1234567.125),
                                   "comments": "participant_name: Zorava Synthperson",
                                   "nested": {"note": "zorava.synthetic@example.invalid"}}},
                    do_compression=compressed)
            fields, complete = _read_mat5_text(path)
            self.assertFalse(complete)
            self.assertIn((("EEG", "data"), None), fields)
            self.assertIn((("EEG", "comments"), "participant_name: Zorava Synthperson"), fields)
            self.assertIn((("EEG", "nested", "note"), "zorava.synthetic@example.invalid"), fields)
            if not compressed:
                raw = path.read_bytes()
                marker = struct.pack("<d", 1234567.125)
                start = raw.index(marker)
                stream = io.BytesIO(raw)
                original = stream.read
                reads = []

                def tracked(count=-1):
                    reads.append((stream.tell(), count))
                    return original(count)

                stream.read = tracked
                with patch.object(Path, "open", return_value=stream):
                    observed, _ = _read_mat5_text(path)
                self.assertEqual(fields, observed)
                self.assertLess(sum(n for _, n in reads), 4096)
                self.assertTrue(all(p+n <= start or p >= start+480000 for p,n in reads))

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_character_rows_cells_and_unicode(self) -> None:
        import numpy as np
        from scipy.io import savemat

        path = self.root / "strings.mat"
        savemat(path, {"record": {"rows": np.array(["alpha", "bravo"]),
                                  "notes": np.array(["one", "два"], dtype=object),
                                  "empty": ""}})
        fields, complete = _read_mat5_text(path)
        self.assertFalse(complete)
        self.assertIn((("record", "rows"), "alpha"), fields)
        self.assertIn((("record", "rows"), "bravo"), fields)
        self.assertIn((("record", "notes"), "два"), fields)

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_zero_product_dimensions_have_bounded_work(self) -> None:
        from scipy.io import whosmat

        # Bound the probe itself: a regression must fail, not exhaust memory.
        def bounded_range(*args):
            result = range(*args)
            self.assertLessEqual(len(result), 10000)
            return result

        for endian in ("<", ">"):
            def element(kind, payload):
                return (struct.pack(endian + "II", kind, len(payload)) + payload
                        + b"\0" * (-len(payload) % 8))

            def matrix(kind, shape, name, body):
                return element(14, element(6, struct.pack(endian + "II", kind, 0))
                               + element(5, struct.pack(endian + "ii", *shape))
                               + element(1, name) + body)

            header = (b"MATLAB 5.0 MAT-file, synthetic empty matrix".ljust(116, b" ")
                      + b"\0" * 8 + struct.pack(endian + "H", 256)
                      + (b"IM" if endian == "<" else b"MI"))
            for shape in ((20000, 0), (0, 20000), (2147483647, 0),
                          (0, 2147483647), (0, 0)):
                child = matrix(4, shape, b"", element(16, b""))
                root = matrix(2, (1, 1), b"EEG", element(5, struct.pack(endian + "i", 9))
                              + element(1, b"comments\0") + child)
                seed = b"zorava.synthetic@example.invalid"
                sibling = matrix(4, (1, len(seed)), b"comments", element(16, seed))
                for compressed in (False, True):
                    body = root
                    if compressed:
                        packed = zlib.compress(root)
                        body = struct.pack(endian + "II", 15, len(packed)) + packed
                    path = self.root / "empty.set"
                    path.write_bytes(header + body + sibling)
                    with self.subTest(endian=endian, shape=shape, compressed=compressed):
                        self.assertEqual(whosmat(path, chars_as_strings=False)[0],
                                         ("EEG", (1, 1), "struct"))
                        with patch("neurodata_security_audit.readers.range",
                                   bounded_range, create=True):
                            fields, complete = _read_mat5_text(path)
                            mat = inspect_matlab_metadata(path, "synthetic.mat")
                            eeg = inspect_eeglab_metadata(path, "synthetic.set")
                        self.assertFalse(complete)
                        self.assertEqual(fields, [(("EEG",), None),
                                                  (("comments",), seed.decode())])
                        for findings, warning in ((mat, "MATLAB_METADATA_COVERAGE_LIMIT"),
                                                  (eeg, "EEGLAB_METADATA_COVERAGE_LIMIT")):
                            self.assertTrue(any(f.code == warning for f in findings))
                            self.assertTrue(any(f.code == "DIRECT_EMAIL" for f in findings))

    def test_selective_mat5_empty_arrays_still_validate_content(self) -> None:
        def element(kind, payload):
            return struct.pack("<II", kind, len(payload)) + payload + b"\0" * (-len(payload) % 8)

        header = (b"MATLAB 5.0 MAT-file, synthetic empty validation".ljust(116, b" ")
                  + b"\0" * 8 + struct.pack("<H", 256) + b"IM")
        prefix = (element(6, struct.pack("<II", 4, 0))
                  + element(5, struct.pack("<ii", 20000, 0)) + element(1, b"empty"))
        for content, expected_complete in ((element(16, b""), True),
                                           (element(16, b"x"), False),
                                           (element(16, b"\xff"), False),
                                           (element(99, b""), False),
                                           (element(16, b"") + b"\0" * 8, False)):
            for compressed in (False, True):
                body = element(14, prefix + content)
                if compressed:
                    packed = zlib.compress(body)
                    body = struct.pack("<II", 15, len(packed)) + packed
                path = self.root / "empty-validation.mat"
                path.write_bytes(header + body)
                with self.subTest(content=content, compressed=compressed):
                    fields, complete = _read_mat5_text(path)
                    self.assertEqual(fields, [])
                    self.assertEqual(complete, expected_complete)

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_compressed_budget_is_visible(self) -> None:
        import numpy as np
        from scipy.io import savemat

        path = self.root / "compressed.mat"
        savemat(path, {"record": {"data": np.zeros((1, 100000)),
                                  "note": "zorava.synthetic@example.invalid"}},
                do_compression=True)
        with patch("neurodata_security_audit.readers._MAT5_MAX_INFLATED_BYTES", 65536):
            fields, complete = _read_mat5_text(path)
        self.assertFalse(complete)
        self.assertEqual([], fields)

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_budgets_are_cumulative_and_nested(self) -> None:
        from scipy.io import savemat

        path = self.root / "budget.mat"
        savemat(path, {"record": {"first": "a" * 6000, "second": "b" * 6000}})
        fields, complete = _read_mat5_text(path)
        self.assertFalse(complete)
        self.assertIn((("record", "first"), "a" * 6000), fields)
        self.assertFalse(any(v == "b" * 6000 for _,v in fields))
        for compressed in (False, True):
            value = {"note": "private synthetic text"}
            for _ in range(12):
                value = {"nested": value}
            savemat(path, {"record": value}, do_compression=compressed)
            self.assertFalse(_read_mat5_text(path)[1])
        savemat(path, {"record": {f"field{i}": "synthetic" for i in range(101)}})
        self.assertFalse(_read_mat5_text(path)[1])

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_corruption_fails_closed(self) -> None:
        from scipy.io import savemat

        path = self.root / "damaged.mat"
        for compressed in (False, True):
            savemat(path, {"record": {"participant_name": "Zorava Synthperson"}},
                    do_compression=compressed)
            raw = path.read_bytes()
            variants = [raw[:n] for n in (128, 129, 135, len(raw)-1, len(raw)-7)]
            variants += [raw[:132] + struct.pack("<I", 0xffffffff) + raw[136:],
                         raw[:124] + b"\xff\xff" + raw[126:]]
            if compressed:
                variants.append(raw[:-1] + bytes([raw[-1] ^ 0xff]))
            for damaged in variants:
                path.write_bytes(damaged)
                with self.subTest(compressed=compressed, size=len(damaged)):
                    self.assertFalse(_read_mat5_text(path)[1])

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_big_endian_small_tags(self) -> None:
        # Independent big-endian fixture; not generated by the new reader.
        def element(kind, value):
            return struct.pack(">II", kind, len(value)) + value + b"\0" * (-len(value) % 8)

        header = b"MATLAB 5.0 MAT-file, synthetic big endian".ljust(116, b" ")
        header += b"\0" * 8 + struct.pack(">H", 0x0100) + b"MI"
        content = element(6, struct.pack(">II", 4, 0))
        content += element(5, struct.pack(">ii", 1, 3))
        content += struct.pack(">I", (1 << 16) | 1) + b"s\0\0\0"
        content += struct.pack(">I", (3 << 16) | 16) + b"abc\0"
        path = self.root / "big.mat"
        path.write_bytes(header + element(14, content))
        fields, complete = _read_mat5_text(path)
        self.assertTrue(complete)
        self.assertEqual([(("s",), "abc")], fields)
        from scipy.io import loadmat
        self.assertEqual("abc", str(loadmat(path, squeeze_me=True)["s"]))

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_unknown_class_and_bad_encoding_stay_partial(self) -> None:
        from scipy.io import savemat

        path = self.root / "unknown.mat"
        savemat(path, {"note": "synthetic"})
        raw = bytearray(path.read_bytes())
        # First top-level matrix: tag[128:136], flags tag[136:144], flags[144:152].
        for kind in (3, 16, 17, 18):
            changed = raw.copy()
            changed[144:148] = struct.pack("<I", kind)
            path.write_bytes(changed)
            fields, complete = _read_mat5_text(path)
            self.assertFalse(complete)
            self.assertTrue(all(value is None for _,value in fields))
        raw[raw.index(b"synthetic")] = 0xff
        path.write_bytes(raw)
        self.assertFalse(_read_mat5_text(path)[1])

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_compressed_budget_applies_across_variables(self) -> None:
        from scipy.io import savemat

        path = self.root / "several.mat"
        savemat(path, {"first": {"note": "a" * 1000},
                       "second": {"note": "b" * 1000}}, do_compression=True)
        raw = path.read_bytes()
        compressed_size = struct.unpack("<I", raw[132:136])[0]
        first_size = len(zlib.decompress(raw[136:136+compressed_size]))
        with patch("neurodata_security_audit.readers._MAT5_MAX_INFLATED_BYTES", first_size + 1):
            fields, complete = _read_mat5_text(path)
        self.assertFalse(complete)
        self.assertIn((("first", "note"), "a" * 1000), fields)
        self.assertFalse(any(value == "b" * 1000 for _,value in fields))

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_mat5_cli_preserves_sibling_and_masks_nested_fields(self) -> None:
        from scipy.io import savemat

        path = self.root / "nested.set"
        savemat(path, {"EEG": {"comments": "participant_name: Zorava Synthperson"}},
                do_compression=True)
        (self.root / "control.json").write_text('{"TaskName":"rest"}')
        for damaged in (False, True):
            if damaged:
                path.write_bytes(path.read_bytes()[:-3])
            report = scan_dataset(self.root)
            self.assertIn("control.json", report.files_inspected)
            self.assertTrue(any(f.code in {"EEGLAB_METADATA_COVERAGE_LIMIT", "EEGLAB_METADATA_UNREADABLE"}
                                for f in report.findings))
            for text in (render_json(report), render_markdown(report), render_html(report)):
                self.assertNotIn("Zorava Synthperson", text)
            if not damaged:
                self.assertIn("SUBJECT_NAME_FIELD", {f.code for f in report.findings})

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_nested_mat5_and_eeglab_find_names_without_loadmat_or_mne(self) -> None:
        from scipy.io import savemat

        for suffix, document in (
            ("mat", {"record": {"participant_name": "Zorava Synthperson"}}),
            ("set", {"EEG": {"data": [[1., 2.]],
                              "comments": "participant_name: Zorava Synthperson"}}),
        ):
            path = self.root / ("nested." + suffix)
            savemat(path, document, do_compression=True)
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            with patch("scipy.io.loadmat") as load, patch(
                "neurodata_security_audit.readers._load_mne"
            ) as mne:
                findings = (inspect_matlab_metadata(path, path.name) if suffix == "mat"
                            else inspect_eeglab_metadata(path, path.name))
            load.assert_not_called()
            mne.assert_not_called()
            self.assertIn("SUBJECT_NAME_FIELD", {f.code for f in findings})
            self.assertTrue(any(f.code.endswith("COVERAGE_LIMIT") for f in findings))
            self.assertNotIn("Zorava", json.dumps([f.to_dict() for f in findings]))
            self.assertEqual(before, hashlib.sha256(path.read_bytes()).hexdigest())

    @unittest.skipUnless(util.find_spec("scipy"), "scipy is not installed")
    def test_selective_eeglab_never_replaces_flat_sibling_results(self) -> None:
        import numpy as np
        from scipy.io import loadmat, savemat

        path = self.root / "mixed.set"
        for compressed in (False, True):
            savemat(path, {"EEG": {"data": np.zeros((1, 100000)),
                                   "comments": "participant_name: Zorava Synthperson"},
                           "comments": "zorava.synthetic@example.invalid"},
                    do_compression=compressed)
            with patch("neurodata_security_audit.readers._MAT5_MAX_INFLATED_BYTES", 65536), \
                    patch("scipy.io.loadmat", wraps=loadmat) as load:
                findings = inspect_eeglab_metadata(path, path.name)
            self.assertIn("DIRECT_EMAIL", {f.code for f in findings})
            self.assertIn("EEGLAB_METADATA_COVERAGE_LIMIT", {f.code for f in findings})
            self.assertEqual(["comments"], load.call_args.kwargs["variable_names"])
            if not compressed:
                self.assertIn("SUBJECT_NAME_FIELD", {f.code for f in findings})

    def test_name_placeholder_policy_is_consistent_and_not_silent(self) -> None:
        from neurodata_security_audit.detectors import KnownTermMatcher, scan_text
        from neurodata_security_audit.readers import inspect_edf_header
        from neurodata_security_audit.structured import inspect_json, inspect_xml

        for value in ("Anonymous", " ANONYMOUS ", "sub-001", "SUB-002"):
            with self.subTest(value=value):
                edf = self.root / "coded.edf"
                _write_edf(edf, f"X X X {value.strip()}", "X", "01.01.85")
                groups = (
                    scan_text(f"participant_name: {value}", "sample.txt"),
                    inspect_json(json.dumps({"participant_name": value}), "sample.json"),
                    inspect_xml(f"<participant_name>{value}</participant_name>", "sample.xml"),
                    inspect_delimited(f"participant_name\n{value}\n", "sample.csv", ","),
                    inspect_mne_info({"subject_info": {"first_name": value}}, "sample.fif"),
                    inspect_edf_header(edf.read_bytes(), "sample.edf"),
                )
                for findings in groups:
                    names = [f for f in findings if f.code == "SUBJECT_NAME_FIELD"]
                    self.assertEqual(1, len(names))
                    self.assertEqual("review", names[0].severity)
                    self.assertIn("does not establish de-identification", names[0].message)
                    self.assertNotIn(value.strip(), names[0].evidence)
        found = scan_text("participant_name: Anonymous", "sample.txt",
                          KnownTermMatcher(("Anonymous",)))
        self.assertTrue(any(f.severity == "high" for f in found))

    def test_name_placeholder_prefixes_do_not_hide_real_values(self) -> None:
        from neurodata_security_audit.detectors import scan_text
        from neurodata_security_audit.structured import inspect_json

        for value in ("Anonymous Zorava", "Anonymous_Zorava", "sub-001 Zorava",
                      "sub-001@example.invalid", "sub-001; private", "sub-Zorava"):
            with self.subTest(value=value):
                for findings in (
                    scan_text(f"participant_name: {value}", "sample.txt"),
                    inspect_json(json.dumps({"participant_name": value}), "sample.json"),
                ):
                    self.assertTrue(any(f.code == "SUBJECT_NAME_FIELD" and f.severity == "high"
                                        for f in findings))

    def test_claimed_shifted_date_does_not_authorise_release(self) -> None:
        from neurodata_security_audit.structured import inspect_json

        findings = inspect_json(json.dumps({
            "date_of_birth": "1900-01-01", "Description": "shifted and approved",
        }), "sample.json")
        birth, = [f for f in findings if f.code == "BIRTH_DATE_FIELD"]
        self.assertEqual("high", birth.severity)
        self.assertIn("may be original, shifted or a placeholder", birth.message)
        self.assertNotIn("1900", birth.evidence)

    def test_secret_overlap_is_deduplicated_without_losing_distinct_values(self) -> None:
        from neurodata_security_audit.detectors import scan_text

        token = "ghp_" + "SYNTHETIC" * 4
        for text, expected in ((f"api_key={token}", 1),
                               (f"api_key={token}\napi_key={token}", 2),
                               (f"api_key={token} password=syntheticPassword", 2)):
            found = [f for f in scan_text(text, ".env") if f.code == "POTENTIAL_SECRET"]
            self.assertEqual(expected, len(found))
            self.assertTrue(all(token not in f.evidence for f in found))

    def test_classic_eeglab_selects_only_bounded_text_not_structs_or_samples(self) -> None:
        try:
            from scipy.io import loadmat, savemat
        except ImportError:
            self.skipTest("scipy is not installed")
        from neurodata_security_audit.readers import _read_classic_eeglab_metadata

        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                path = self.root / "bounded.set"
                savemat(path, {"comments": "a" * 6000, "history": "b" * 6000,
                               "subject": {"nested": "Zorava Synthperson"},
                               "data": [[1., 2., 3.]]}, do_compression=compressed)
                with patch("scipy.io.loadmat", wraps=loadmat) as reader:
                    metadata, complete = _read_classic_eeglab_metadata(path)
                self.assertFalse(complete)
                self.assertEqual(["comments"], list(metadata))
                self.assertEqual(["comments"], reader.call_args.kwargs["variable_names"])
                self.assertEqual(1, reader.call_count)

    def test_oversized_eeglab_text_preserves_sibling_and_visible_warning(self) -> None:
        try:
            from scipy.io import loadmat, savemat
        except ImportError:
            self.skipTest("scipy is not installed")
        path = self.root / "oversize.set"
        savemat(path, {"comments": "a" * 11000,
                       "history": "zorava.synthetic@example.invalid", "data": "sample.fdt"})
        (self.root / "sample.fdt").write_bytes(b"synthetic samples not inspected")
        with patch("scipy.io.loadmat", wraps=loadmat) as reader:
            findings = inspect_eeglab_metadata(path, path.name)
        self.assertEqual(["data", "history"], reader.call_args.kwargs["variable_names"])
        self.assertTrue({"EEGLAB_METADATA_COVERAGE_LIMIT", "DIRECT_EMAIL"}
                        <= {f.code for f in findings})

    def test_empty_eeglab_fields_and_numeric_session_are_not_coverage_gaps(self) -> None:
        try:
            from scipy.io import loadmat, savemat
        except ImportError:
            self.skipTest("scipy is not installed")
        from neurodata_security_audit.readers import _read_classic_eeglab_metadata

        for session in ([], 1, 1.0):
            path = self.root / "session.set"
            savemat(path, {"session": session, "group": [], "subject": "",
                           "comments": "small note", "data": [[1., 2.]]})
            with patch("scipy.io.loadmat", wraps=loadmat) as reader:
                metadata, complete = _read_classic_eeglab_metadata(path)
            self.assertTrue(complete)
            self.assertEqual({"comments": ["small note"]}, metadata)
            self.assertEqual(["comments"], reader.call_args.kwargs["variable_names"])

    def test_nonempty_eeglab_session_struct_or_array_is_still_limited(self) -> None:
        try:
            from scipy.io import loadmat, savemat
        except ImportError:
            self.skipTest("scipy is not installed")
        from neurodata_security_audit.readers import _read_classic_eeglab_metadata

        for session in ({"name": "Zorava Synthperson"}, [1., 2.]):
            path = self.root / "session.set"
            savemat(path, {"session": session, "comments": "small note"})
            with patch("scipy.io.loadmat", wraps=loadmat) as reader:
                metadata, complete = _read_classic_eeglab_metadata(path)
            self.assertFalse(complete)
            self.assertEqual({"comments": ["small note"]}, metadata)
            self.assertEqual(["comments"], reader.call_args.kwargs["variable_names"])

    def test_text_identity_placeholders_do_not_depend_on_whitespace(self) -> None:
        from neurodata_security_audit.detectors import scan_text

        for label in ("participant_name", "medical_record_number", "source_id", "participant_address"):
            for separator in (":", "=", ",", "\t"):
                for whitespace in ("", " ", "\t", "  \t"):
                    for value in ("x", "N/A", "na", "none", "", "   "):
                        with self.subTest(label=label, separator=separator, whitespace=whitespace, value=value):
                            self.assertEqual([], scan_text(f"{label}{separator}{whitespace}{value}  ", "sample.txt"))

    def test_text_identity_values_starting_like_placeholders_still_flag(self) -> None:
        from neurodata_security_audit.detectors import scan_text

        for label, code in (("participant_name", "SUBJECT_NAME_FIELD"),
                            ("medical_record_number", "DIRECT_PERSONAL_ID"),
                            ("source_id", "LINKED_SOURCE_ID"),
                            ("participant_address", "POSTAL_ADDRESS_FIELD")):
            for value in ("Zorava Synthperson", "Xander Example", "None Such", "X 123"):
                with self.subTest(label=label, value=value):
                    self.assertIn(code, {f.code for f in scan_text(f"{label}: {value}", "sample.txt")})

    def test_exact_identity_aliases_keep_masked_locations(self) -> None:
        from neurodata_security_audit.structured import inspect_json, inspect_xml

        for key, value, code in (("participant_full_name", "Zorava Synthperson", "SUBJECT_NAME_FIELD"),
                                 ("subject_dob", "1987-03-19", "BIRTH_DATE_FIELD"),
                                 ("emergency_contact_number", "+1 202 555 0146", "DIRECT_PHONE")):
            with self.subTest(key=key):
                found = inspect_json(json.dumps({"participant": {key: value}}), "sample.json")
                self.assertEqual([(code, "high", "JSON field participant.<field>")],
                                 [(f.code, f.severity, f.location) for f in found])
                table = inspect_delimited(f"{key}\n{value}\n", "sample.csv", ",")
                self.assertEqual([code], [f.code for f in table])
                xml = inspect_xml(f"<participant><{key}>{value}</{key}></participant>", "sample.xml")
                self.assertEqual([code], [f.code for f in xml])
                for placeholder in ("n/a", "none", ""):
                    self.assertEqual([], inspect_json(json.dumps({key: placeholder}), "sample.json"))

    def test_identity_alias_lookalikes_are_not_generalised(self) -> None:
        from neurodata_security_audit.structured import inspect_json

        metadata = {"participant_full_name_format": "Family Given",
                    "subject_dob_policy": "shifted",
                    "emergency_contact_number_count": 3,
                    "emergency_contact_number_format": "international"}
        self.assertEqual([], inspect_json(json.dumps(metadata), "sample.json"))

    def test_real_classic_matlab_char_dimensions_bound_loading(self) -> None:
        try:
            from scipy.io import loadmat, savemat, whosmat
        except ImportError:
            self.skipTest("scipy is not installed")
        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                path = self.root / "bounded.mat"
                savemat(path, {"huge": "x" * 11037, "small": "participant: seed@example.invalid"},
                        do_compression=compressed)
                self.assertEqual((1,), whosmat(path)[0][1])
                with patch("scipy.io.loadmat", wraps=loadmat) as reader:
                    findings = inspect_matlab_metadata(path, path.name)
                self.assertEqual(["small"], reader.call_args.kwargs["variable_names"])
                self.assertIn("MATLAB_METADATA_COVERAGE_LIMIT", {f.code for f in findings})
                self.assertIn("DIRECT_EMAIL", {f.code for f in findings})

    def test_classic_matlab_char_budget_is_cumulative(self) -> None:
        try:
            from scipy.io import loadmat, savemat
        except ImportError:
            self.skipTest("scipy is not installed")
        path = self.root / "budget.mat"
        savemat(path, {"first": "a" * 6000, "second": "b" * 6000})
        with patch("scipy.io.loadmat", wraps=loadmat) as reader:
            findings = inspect_matlab_metadata(path, path.name)
        self.assertEqual(["first"], reader.call_args.kwargs["variable_names"])
        self.assertIn("MATLAB_METADATA_COVERAGE_LIMIT", {f.code for f in findings})
        self.assertIn("Partial: 1", render_markdown(scan_dataset(self.root)))

    def _clean_report(self) -> ScanReport:
        (self.root / "metadata.json").write_text('{"TaskName":"rest"}', encoding="utf-8")
        return scan_dataset(self.root)

    def test_no_inspection_is_not_clear(self) -> None:
        for name, state, label in [
            ("", "no_data", "NO DATA"),
            ("signal.eeg", "insufficient_coverage", "INSUFFICIENT COVERAGE"),
        ]:
            with self.subTest(name=name):
                if name:
                    (self.root / name).write_bytes(b"synthetic")
                report = scan_dataset(self.root)
                self.assertEqual(classify_release(report.to_dict()["summary"])[0], state)
                for render in (render_html, render_markdown):
                    page = render(report)
                    self.assertIn(label, page)
                    self.assertNotIn("No listed file needs correction", page)
                    self.assertNotIn("No immediate remediation tasks.", page)
                    self.assertNotIn("No high or review findings", page)

    def test_release_state_has_one_shared_precedence(self) -> None:
        summary = {
            "manifest_files": 1,
            "files_inspected": 1,
            "manifest_recheck_passed": True,
            "release_tree_recheck_passed": True,
            "findings_high": 0,
            "findings_review": 0,
            "unsupported_manual_review": 0,
            "not_traversed": 0,
        }
        cases = (
            ({}, ("clear", 0)),
            ({"not_traversed": 2}, ("coverage_gaps", 2)),
            ({"findings_review": 1}, ("review_findings", 0)),
            ({"findings_high": 1}, ("high_findings", 0)),
            ({"manifest_recheck_passed": False}, ("integrity_failed", 0)),
            (
                {
                    "manifest_recheck_passed": False,
                    "findings_high": 1,
                    "findings_review": 1,
                    "unsupported_manual_review": 1,
                    "not_traversed": 1,
                },
                ("integrity_failed", 2),
            ),
        )
        for updates, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(classify_release({**summary, **updates}), expected)

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "dataset"
        self.root.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _codes(self) -> list[str]:
        return [finding.code for finding in scan_dataset(self.root).findings]

    def test_clean_bids_and_brainvision(self) -> None:
        (self.root / "dataset_description.json").write_text(
            '{"Name": "Synthetic EEG", "BIDSVersion": "1.10.1"}\n',
            encoding="utf-8",
        )
        eeg_dir = self.root / "sub-01" / "eeg"
        eeg_dir.mkdir(parents=True)
        (eeg_dir / "sub-01_task-rest_eeg.vhdr").write_text(
            "Brain Vision Data Exchange Header File Version 1.0\n"
            "[Common Infos]\n"
            "DataFile=sub-01_task-rest_eeg.eeg\n"
            "MarkerFile=sub-01_task-rest_eeg.vmrk\n",
            encoding="utf-8",
        )
        (eeg_dir / "sub-01_task-rest_eeg.vmrk").write_text(
            "Brain Vision Data Exchange Marker File, Version 1.0\n"
            "[Marker Infos]\n"
            "Mk1=Stimulus,S 1,10,1,0\n",
            encoding="utf-8",
        )
        (eeg_dir / "sub-01_task-rest_eeg.eeg").write_bytes(b"synthetic")

        report = scan_dataset(self.root)
        self.assertEqual([], [item for item in report.findings if item.severity == "high"])
        self.assertIn(
            "sub-01/eeg/sub-01_task-rest_eeg.eeg",
            [item.path for item in report.skipped_files],
        )

    def test_reviewer_demo_matches_the_documented_result(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        demo = project_root / "examples" / "reviewer_demo"
        policy = ScanPolicy(sensitive_terms=("Jane Doe", "SITEA-0042"))
        report = scan_dataset(demo, policy)
        self.assertEqual(
            {
                "files_inspected": 5,
                "files_skipped": 2,
                "entries_total": 9,
                "manifest_files": 7,
                "manifest_recheck_passed": True,
                "release_tree_recheck_passed": True,
                "container_members": 0,
                "references_checked": 2,
                "references_valid": 1,
                "fully_inspected_metadata": 5,
                "header_or_structure_only": 2,
                "payload_not_opened": 1,
                "unsupported_manual_review": 1,
                "not_traversed": 0,
                "findings_high": 5,
                "findings_review": 6,
                "findings_info": 0,
            },
            report.to_dict()["summary"],
        )
        rendered = render_json(report) + render_markdown(report)
        for value in (
            "Jane Doe",
            "SITEA-0042",
            "study.contact@example.org",
            "/Users/reviewer/private/SITEA-0042.csv",
            "20260722123456789012",
        ):
            self.assertNotIn(value, rendered)

    def test_direct_values_are_detected_and_masked(self) -> None:
        email = "alice.researcher@example.org"
        phone = "+1 202 555 0199"
        local_path = "/Users/alice/private/participants.csv"
        token = "ghp_" + "A" * 32
        (self.root / "notes.txt").write_text(
            f"Contact: {email}\nPhone: {phone}\nSource: {local_path}\nToken: {token}\n",
            encoding="utf-8",
        )

        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue(
            {"DIRECT_EMAIL", "DIRECT_PHONE", "LOCAL_PATH", "POTENTIAL_SECRET"}
            <= codes
        )

        rendered = render_json(report) + render_markdown(report)
        for secret in (email, phone, local_path, token):
            self.assertNotIn(secret, rendered)

    def test_public_contact_email_requires_review_but_is_not_high(self) -> None:
        public_email = "study.contact@example.org"
        participant_email = "participant.contact@example.org"
        (self.root / "README").write_text(
            f"Contact: {public_email}\n"
            f"Participant contact: {participant_email}\n",
            encoding="utf-8",
        )
        (self.root / "notes.txt").write_text(
            f"Contact: {public_email}\n",
            encoding="utf-8",
        )

        findings = [
            item
            for item in scan_dataset(self.root).findings
            if item.code == "DIRECT_EMAIL"
        ]

        self.assertEqual(
            [
                ("README", "high"),
                ("README", "review"),
                ("notes.txt", "high"),
            ],
            sorted((item.path, item.severity) for item in findings),
        )

    def test_public_readme_participant_email_labels_remain_high(self) -> None:
        values = (
            "participant@example.org",
            "subject01@example.org",
            "patient@example.org",
            "donor@example.org",
            "volunteer@example.org",
            "participant.field@example.org",
        )
        (self.root / "README").write_text(
            f"Participant: {values[0]}\n"
            f"Subject 01: {values[1]}\n"
            f"Patient-email = {values[2]}\n"
            f"Donor: {values[3]}\n"
            f"Volunteer address: {values[4]}\n"
            f"participant_email: {values[5]}\n",
            encoding="utf-8",
        )

        report = scan_dataset(self.root)
        findings = [
            item for item in report.findings if item.code == "DIRECT_EMAIL"
        ]

        self.assertEqual(["high"] * 6, [item.severity for item in findings])
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_json_arrays_and_keys_are_scanned(self) -> None:
        values = (
            "participant@example.org",
            "/Users/alice/private/participants.csv",
            "ghp_" + "A" * 32,
        )
        key_email = "second.participant@example.org"
        (self.root / "metadata.json").write_text(
            json.dumps(
                {
                    "values": list(values),
                    "nested": [["safe", values[0]]],
                    "keyed": {key_email: "x"},
                }
            ),
            encoding="utf-8",
        )
        (self.root / "top_level_array.json").write_text(
            json.dumps(list(values)),
            encoding="utf-8",
        )
        (self.root / "top_level_scalar.json").write_text(
            json.dumps(values[0]),
            encoding="utf-8",
        )

        report = scan_dataset(self.root)
        codes = {item.code for item in report.findings}

        self.assertTrue(
            {"DIRECT_EMAIL", "LOCAL_PATH", "POTENTIAL_SECRET"} <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values + (key_email,):
            self.assertNotIn(value, rendered)

    def test_json_public_and_participant_contacts_use_different_severity(self) -> None:
        (self.root / "dataset_description.json").write_text(
            json.dumps(
                {
                    "Authors": [{"Email": "author@example.org"}],
                    "Participant": {"Email": "participant@example.org"},
                }
            ),
            encoding="utf-8",
        )

        findings = [
            item
            for item in scan_dataset(self.root).findings
            if item.code == "DIRECT_EMAIL"
        ]

        self.assertEqual(
            ["high", "review"],
            sorted(item.severity for item in findings),
        )

    def test_json_string_values_are_scanned_after_decoding(self) -> None:
        (self.root / "scan.json").write_text(
            json.dumps(
                {
                    "SequenceVariant": r"SK\SP\MP",
                    "Source": r"\\server\share\file.edf",
                }
            ),
            encoding="utf-8",
        )

        findings = [
            item
            for item in scan_dataset(self.root).findings
            if item.code == "NETWORK_PATH"
        ]

        self.assertEqual(1, len(findings))
        self.assertEqual("JSON value <field>", findings[0].location)

    def test_network_and_machine_values_are_detected_and_masked(self) -> None:
        values = (
            r"\\acquisition-server\eeg\sub-01",
            "/mnt/lab/eeg/sub-01",
            "acquisition-pc.local",
            "10.20.30.40",
            "AA:BB:CC:DD:EE:FF",
            "lab.operator",
        )
        (self.root / "runtime.log").write_text(
            "UNC path: \\\\acquisition-server\\eeg\\sub-01\n"
            "Data path: /mnt/lab/eeg/sub-01\n"
            "Hostname: acquisition-pc.local\n"
            "IP address: 10.20.30.40\n"
            "MAC address: AA:BB:CC:DD:EE:FF\n"
            "Username: lab.operator\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue(
            {
                "NETWORK_PATH",
                "LOCAL_HOSTNAME",
                "NETWORK_ADDRESS",
                "DEVICE_ADDRESS",
                "ACCOUNT_NAME",
            }
            <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_credentials_and_database_url_are_detected_and_masked(self) -> None:
        database_url = "postgresql://" + "dbuser:db-password@internal-db/study"
        values = ("correct-horse-battery", database_url)
        (self.root / "settings.toml").write_text(
            'password = "correct-horse-battery"\n'
            f'database_url = "{database_url}"\n',
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        secret_findings = [
            finding for finding in report.findings if finding.code == "POTENTIAL_SECRET"
        ]
        self.assertGreaterEqual(len(secret_findings), 2)
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_structured_credentials_use_field_names_and_are_masked(self) -> None:
        values = (
            "alpha-bravo-charlie-delta-001",
            "refresh-value-for-challenge-002",
        )
        (self.root / "runtime.json").write_text(
            json.dumps(
                {
                    "runtime": {
                        "clientSecret": values[0],
                        "refreshToken": values[1],
                    }
                }
            ),
            encoding="utf-8",
        )

        report = scan_dataset(self.root)
        findings = [
            finding for finding in report.findings if finding.code == "POTENTIAL_SECRET"
        ]
        self.assertEqual(
            [
                "JSON field runtime.client_secret",
                "JSON field runtime.refresh_token",
            ],
            [finding.location for finding in findings],
        )
        rendered = render_json(report) + render_markdown(report) + render_html(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_structured_credential_placeholders_are_ignored(self) -> None:
        (self.root / "runtime.json").write_text(
            json.dumps({"clientSecret": "n/a", "password": "unknown"}),
            encoding="utf-8",
        )
        self.assertNotIn("POTENTIAL_SECRET", set(self._codes()))

    def test_short_structured_credentials_are_not_missed(self) -> None:
        values = ("q", "ab", "abc", "abcd", "abcde", "abcdef", "abcdefg")
        for value in values:
            with self.subTest(length=len(value)):
                (self.root / "runtime.json").write_text(
                    json.dumps({"password": value}),
                    encoding="utf-8",
                )
                findings = [
                    finding
                    for finding in scan_dataset(self.root).findings
                    if finding.code == "POTENTIAL_SECRET"
                ]
                self.assertEqual(1, len(findings))
                self.assertEqual(
                    f"<redacted:potential-secret,length={len(value)}>",
                    findings[0].evidence,
                )

    def test_similar_structured_keys_are_not_credentials(self) -> None:
        (self.root / "runtime.json").write_text(
            json.dumps(
                {
                    "tokenCount": 10,
                    "passwordPolicy": "strong",
                    "clientId": "public-app",
                    "secretariat": "office",
                    "apiKeyName": "main",
                }
            ),
            encoding="utf-8",
        )
        self.assertNotIn("POTENTIAL_SECRET", set(self._codes()))

    def test_common_service_tokens_and_basic_auth_are_masked(self) -> None:
        values = (
            "glpat-" + "A" * 28,
            "xoxb-" + "1" * 24,
            "AIza" + "A" * 35,
            "sk-proj-" + "B" * 24,
            "eyJ" + "a" * 12 + "." + "b" * 16 + "." + "c" * 16,
            "https://" + "lab-user:private-password@internal.example.org/api",
        )
        (self.root / ".env.service").write_text(
            "\n".join(values) + "\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        findings = [item for item in report.findings if item.code == "POTENTIAL_SECRET"]
        self.assertEqual(len(values), len(findings))
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_short_token_examples_are_not_treated_as_credentials(self) -> None:
        (self.root / "README").write_text(
            "Examples: glpat-example, xoxb-example, sk-example and eyJ.demo.value\n",
            encoding="utf-8",
        )
        self.assertNotIn("POTENTIAL_SECRET", set(self._codes()))

    def test_source_config_and_notebook_files_are_scanned(self) -> None:
        (self.root / "pipeline.py").write_text(
            'source_path = "/data/private/eeg"\n',
            encoding="utf-8",
        )
        notebook = {
            "cells": [
                {
                    "cell_type": "code",
                    "source": ["hostname: acquisition-pc\n"],
                    "outputs": [],
                    "metadata": {},
                    "execution_count": None,
                }
            ],
            "metadata": {},
            "nbformat": 4,
            "nbformat_minor": 5,
        }
        (self.root / "analysis.ipynb").write_text(
            json.dumps(notebook),
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        self.assertEqual(
            ["analysis.ipynb", "pipeline.py"],
            report.files_inspected,
        )
        codes = {finding.code for finding in report.findings}
        self.assertIn("NETWORK_PATH", codes)
        self.assertIn("LOCAL_HOSTNAME", codes)

    def test_sensitive_os_and_editor_files_are_visible(self) -> None:
        (self.root / ".env").write_text("EXAMPLE_MODE=true\n", encoding="utf-8")
        (self.root / ".env.production").write_text(
            "api_key=synthetic-secret-value\n",
            encoding="utf-8",
        )
        (self.root / "id_rsa").write_text(
            "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nsynthetic\n",
            encoding="utf-8",
        )
        (self.root / "private.pem").write_text(
            "-----BEGIN " + "PRIVATE KEY-----\nsynthetic\n",
            encoding="utf-8",
        )
        (self.root / ".DS_Store").write_bytes(b"synthetic")
        (self.root / "notes.swp").write_bytes(b"synthetic")
        codes = set(self._codes())
        self.assertIn("SENSITIVE_CONFIG_FILE", codes)
        self.assertIn("POTENTIAL_SECRET", codes)
        self.assertIn("OS_METADATA_FILE", codes)
        self.assertIn("UNEXPECTED_FILE", codes)
        report = scan_dataset(self.root)
        self.assertIn(".env.production", report.files_inspected)
        self.assertIn("private.pem", report.files_inspected)

    def test_case_variants_of_sensitive_files_and_directories_are_visible(self) -> None:
        token = "ghp_" + "A" * 32
        (self.root / ".ENV").write_text(f"api_key={token}\n", encoding="utf-8")
        git_dir = self.root / ".GIT"
        git_dir.mkdir()
        (git_dir / "config").write_text(
            "contact = hidden@example.org\n",
            encoding="utf-8",
        )

        report = scan_dataset(self.root)
        codes = {item.code for item in report.findings}
        self.assertTrue(
            {"SENSITIVE_CONFIG_FILE", "POTENTIAL_SECRET", "UNEXPECTED_DIRECTORY"}
            <= codes
        )
        self.assertIn(".ENV", report.files_inspected)
        self.assertIn(".GIT", [item.path for item in report.skipped_files])
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn(token, rendered)
        self.assertNotIn("hidden@example.org", rendered)

    def test_patch_and_editor_backup_files_are_visible(self) -> None:
        private_path = "/Users/alice/private/subject-key.tsv"
        (self.root / "changes.patch").write_text(
            f"old_path={private_path}\n",
            encoding="utf-8",
        )
        (self.root / "notes.txt~").write_text("old copy\n", encoding="utf-8")
        report = scan_dataset(self.root)
        codes = {item.code for item in report.findings}
        self.assertIn("UNEXPECTED_FILE", codes)
        self.assertIn("LOCAL_PATH", codes)
        self.assertIn("changes.patch", report.files_inspected)
        self.assertNotIn(private_path, render_json(report) + render_markdown(report))

    def test_common_archive_and_backup_names_are_visible(self) -> None:
        for name in (
            "old-release.tar.gz",
            "old-release.tgz",
            "participants.backup",
            "notes.save",
        ):
            (self.root / name).write_bytes(b"synthetic")
        report = scan_dataset(self.root)
        unexpected = [item for item in report.findings if item.code == "UNEXPECTED_FILE"]
        self.assertEqual(4, len(unexpected))

    def test_zip_member_table_is_checked_without_opening_payloads(self) -> None:
        archive_path = self.root / "release.zip"
        secret = "ghp_" + "A" * 32
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("safe/sub-01.txt", secret)
            archive.writestr("../private/Jane Doe.txt", b"identifier")
            archive.writestr("nested/data.tar.gz", b"nested archive payload")

        with patch.object(
            zipfile.ZipFile,
            "open",
            side_effect=AssertionError("archive payload must not be opened"),
        ):
            report = scan_dataset(
                self.root,
                ScanPolicy(sensitive_terms=("Jane Doe",)),
            )

        self.assertEqual(3, len(report.container_members))
        codes = {item.code for item in report.findings}
        self.assertTrue(
            {
                "ARCHIVE_MEMBER_PATH_TRAVERSAL",
                "KNOWN_IDENTIFIER",
                "NESTED_ARCHIVE",
            }
            <= codes
        )
        self.assertNotIn("POTENTIAL_SECRET", codes)
        entry = next(item for item in report.coverage if item.path == "release.zip")
        self.assertEqual("header_or_structure_only", entry.status)
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn(secret, rendered)
        self.assertNotIn("Jane Doe", rendered)

    def test_tar_links_are_listed_but_not_followed_or_extracted(self) -> None:
        archive_path = self.root / "release.tar"
        with tarfile.open(archive_path, "w") as archive:
            directory = tarfile.TarInfo("safe")
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
            link = tarfile.TarInfo("safe/external-link")
            link.type = tarfile.SYMTYPE
            link.linkname = "../../private/participant.tsv"
            archive.addfile(link)

        with (
            patch.object(
                tarfile.TarFile,
                "extract",
                side_effect=AssertionError("archive members must not be extracted"),
            ),
            patch.object(
                tarfile.TarFile,
                "extractall",
                side_effect=AssertionError("archive members must not be extracted"),
            ),
        ):
            report = scan_dataset(self.root)

        codes = {item.code for item in report.findings}
        self.assertIn("ARCHIVE_SPECIAL_MEMBER", codes)
        self.assertIn("ARCHIVE_LINK_PATH_TRAVERSAL", codes)
        member_type = {
            item.member_path: item.member_type for item in report.container_members
        }
        self.assertEqual("symlink", member_type["safe/external-link"])

    def test_encrypted_zip_is_an_explicit_high_severity_boundary(self) -> None:
        archive_path = self.root / "release.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("placeholder", b"fixture")
        info = SimpleNamespace(
            filename="data/sub-01.txt",
            flag_bits=1,
            external_attr=0,
            file_size=100,
            compress_size=80,
            is_dir=lambda: False,
        )

        class FakeZip:
            def __enter__(self):
                return self

            def __exit__(self, *args: object) -> None:
                return None

            @staticmethod
            def infolist():
                return [info]

        with patch(
            "neurodata_security_audit.containers.zipfile.ZipFile",
            return_value=FakeZip(),
        ):
            report = scan_dataset(self.root)

        self.assertIn(
            "ENCRYPTED_ARCHIVE",
            {item.code for item in report.findings},
        )
        entry = next(item for item in report.coverage if item.path == "release.zip")
        self.assertEqual("unsupported_manual_review", entry.status)
        self.assertTrue(report.container_members[0].encrypted)

    def test_zip_expansion_risk_uses_member_metadata_only(self) -> None:
        archive_path = self.root / "release.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("placeholder", b"fixture")
        info = SimpleNamespace(
            filename="data/large.bin",
            flag_bits=0,
            external_attr=0,
            file_size=200 * 1024 * 1024,
            compress_size=1,
            is_dir=lambda: False,
        )

        class FakeZip:
            def __enter__(self):
                return self

            def __exit__(self, *args: object) -> None:
                return None

            @staticmethod
            def infolist():
                return [info]

        with patch(
            "neurodata_security_audit.containers.zipfile.ZipFile",
            return_value=FakeZip(),
        ):
            report = scan_dataset(self.root)

        self.assertIn(
            "ARCHIVE_EXPANSION_RISK",
            {item.code for item in report.findings},
        )

    def test_archive_member_limit_fails_visibly(self) -> None:
        archive_path = self.root / "release.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("first.txt", b"one")
            archive.writestr("second.txt", b"two")

        result = inspect_archive(
            archive_path,
            "release.zip",
            max_members=1,
        )

        self.assertFalse(result.complete)
        self.assertEqual(0, len(result.members))
        self.assertIn(
            "ARCHIVE_MEMBER_LIMIT",
            {item.code for item in result.findings},
        )

    def test_zip_directory_budget_fails_before_loading_member_table(self) -> None:
        archive_path = self.root / "release.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("first.txt", b"one")

        result = inspect_archive(
            archive_path,
            "release.zip",
            max_directory_bytes=20,
        )

        self.assertFalse(result.complete)
        self.assertEqual((), result.members)
        self.assertIn("ARCHIVE_DIRECTORY_LIMIT", {item.code for item in result.findings})

    def test_zip64_directory_budget_is_read_without_loading_members(self) -> None:
        archive_path = self.root / "large.zip"
        zip64_record = struct.pack(
            "<4sQHHIIQQQQ", b"PK\x06\x06", 44, 45, 45, 0, 0, 7, 7, 123, 0
        )
        locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, 0, 1)
        end_record = struct.pack(
            "<4sHHHHIIH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF,
            0xFFFFFFFF, 0xFFFFFFFF, 0,
        )
        archive_path.write_bytes(zip64_record + locator + end_record)

        self.assertEqual((7, 123), _zip_directory_bounds(archive_path))
        result = inspect_archive(archive_path, "large.zip", max_members=6)
        self.assertFalse(result.complete)
        self.assertIn("ARCHIVE_MEMBER_LIMIT", {item.code for item in result.findings})

    def test_tar_reader_does_not_cache_every_member(self) -> None:
        archive_path = self.root / "release.tar"
        with tarfile.open(archive_path, "w") as archive:
            for index in range(4):
                archive.addfile(tarfile.TarInfo(f"item-{index}.txt"))

        original_next = tarfile.TarFile.next

        def checked_next(handle):
            self.assertLessEqual(len(handle.members), 1)
            return original_next(handle)

        with patch.object(tarfile.TarFile, "next", checked_next):
            result = inspect_archive(archive_path, "release.tar")

        self.assertTrue(result.complete)
        self.assertEqual(4, len(result.members))

    def test_tar_pax_long_names_remain_visible_after_cache_release(self) -> None:
        archive_path = self.root / "release.tar"
        names = [f"sub-{index}/" + "x" * 140 + ".txt" for index in range(2)]
        with tarfile.open(archive_path, "w", format=tarfile.PAX_FORMAT) as archive:
            for name in names:
                archive.addfile(tarfile.TarInfo(name))

        result = inspect_archive(archive_path, "release.tar")

        self.assertTrue(result.complete)
        self.assertEqual(names, [member.member_path for member in result.members])

    def test_overlong_archive_name_marks_collision_coverage_partial(self) -> None:
        archive_path = self.root / "release.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("very-long-synthetic-name.txt", b"fixture")

        result = inspect_archive(
            archive_path,
            "release.zip",
            max_name_chars=8,
        )

        self.assertFalse(result.complete)
        self.assertIn("ARCHIVE_MEMBER_NAME_LIMIT", {item.code for item in result.findings})
        self.assertNotIn("very-long", result.members[0].member_path)

    def test_corrupt_archive_fails_visibly(self) -> None:
        (self.root / "release.zip").write_bytes(b"not a zip")

        report = scan_dataset(self.root)

        self.assertIn(
            "ARCHIVE_UNREADABLE",
            {item.code for item in report.findings},
        )
        entry = next(item for item in report.coverage if item.path == "release.zip")
        self.assertEqual("unsupported_manual_review", entry.status)

    def test_sensitive_configuration_directory_is_visible_and_scanned(self) -> None:
        secret = "AKIA" + "A" * 16
        private_directory = self.root / ".aws"
        private_directory.mkdir()
        (private_directory / "credentials").write_text(
            f"aws_access_key_id={secret}\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        codes = {item.code for item in report.findings}
        self.assertIn("SENSITIVE_CONFIG_DIRECTORY", codes)
        self.assertIn("SENSITIVE_CONFIG_FILE", codes)
        self.assertIn("POTENTIAL_SECRET", codes)
        self.assertIn(".aws/credentials", report.files_inspected)
        self.assertNotIn(secret, render_json(report) + render_markdown(report))

    def test_ordinary_release_paths_are_not_treated_as_remnants(self) -> None:
        github = self.root / ".github" / "workflows"
        github.mkdir(parents=True)
        (github / "checks.yml").write_text("name: checks\n", encoding="utf-8")
        (self.root / "recording.fif.gz").write_bytes(b"")
        (self.root / "participants.tsv").write_text(
            "participant_id\tage\nsub-01\t34\n",
            encoding="utf-8",
        )
        codes = set(self._codes())
        self.assertNotIn("UNEXPECTED_DIRECTORY", codes)
        self.assertNotIn("UNEXPECTED_FILE", codes)
        self.assertNotIn("SENSITIVE_CONFIG_DIRECTORY", codes)
        self.assertNotIn("SUBJECT_KEY_FILE", codes)

    def test_sensitive_config_evidence_does_not_repeat_a_known_id(self) -> None:
        known_id = "SITEA-0042"
        (self.root / f".env.{known_id}").write_text(
            "EXAMPLE_MODE=true\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root, ScanPolicy(sensitive_terms=(known_id,)))
        rendered = render_json(report) + render_markdown(report)
        self.assertIn("SENSITIVE_CONFIG_FILE", {item.code for item in report.findings})
        self.assertNotIn(known_id, rendered)

    def test_structured_technical_fields_are_detected_and_masked(self) -> None:
        values = {
            "hostname": "acquisition-pc",
            "ipAddress": "10.20.30.40",
            "macAddress": "AA:BB:CC:DD:EE:FF",
            "username": "lab.operator",
        }
        (self.root / "runtime.json").write_text(
            json.dumps({"runtime": values}),
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue(
            {"LOCAL_HOSTNAME", "NETWORK_ADDRESS", "DEVICE_ADDRESS", "ACCOUNT_NAME"}
            <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values.values():
            self.assertNotIn(value, rendered)

    def test_public_url_and_placeholder_secret_are_not_flagged(self) -> None:
        (self.root / "README").write_text(
            "Documentation: https://example.org/data/demo\n"
            "Password: n/a\n"
            "Hostname: localhost\n"
            "IP address: 127.0.0.1\n",
            encoding="utf-8",
        )
        (self.root / "runtime.json").write_text(
            json.dumps(
                {
                    "hostname": "localhost",
                    "ipAddress": "127.0.0.1",
                    "username": "unknown",
                }
            ),
            encoding="utf-8",
        )
        codes = set(self._codes())
        self.assertNotIn("NETWORK_PATH", codes)
        self.assertNotIn("POTENTIAL_SECRET", codes)
        self.assertNotIn("LOCAL_HOSTNAME", codes)
        self.assertNotIn("NETWORK_ADDRESS", codes)
        self.assertNotIn("ACCOUNT_NAME", codes)

    def test_home_paths_for_supported_platforms_are_masked(self) -> None:
        paths = (
            "/Users/alice/private/participants.csv",
            "/home/alice/private/participants.csv",
            r"C:\Users\alice\private\participants.csv",
        )
        (self.root / "paths.txt").write_text("\n".join(paths), encoding="utf-8")
        report = scan_dataset(self.root)
        local_paths = [finding for finding in report.findings if finding.code == "LOCAL_PATH"]
        self.assertEqual(3, len(local_paths))
        rendered = render_json(report) + render_markdown(report)
        for path in paths:
            self.assertNotIn(path, rendered)

    def test_private_term_finds_known_name_in_text(self) -> None:
        known_name = "Jane Doe"
        (self.root / "notes.txt").write_text(
            f"Participant: {known_name}\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root, ScanPolicy(sensitive_terms=(known_name,)))
        self.assertIn("KNOWN_IDENTIFIER", {finding.code for finding in report.findings})
        self.assertNotIn(known_name, render_json(report) + render_markdown(report))

    def test_private_term_is_masked_in_report_paths(self) -> None:
        known_id = "Jane_Doe"
        (self.root / f"{known_id}_notes.txt").write_text("synthetic\n", encoding="utf-8")
        report = scan_dataset(self.root, ScanPolicy(sensitive_terms=(known_id,)))
        rendered = render_json(report) + render_markdown(report)
        self.assertIn("KNOWN_IDENTIFIER", {finding.code for finding in report.findings})
        self.assertNotIn(known_id, rendered)
        self.assertIn("<redacted:known-identifier-001>_notes.txt", rendered)

    def test_private_term_does_not_match_inside_another_word(self) -> None:
        (self.root / "notes.txt").write_text(
            "The annotations were checked.\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root, ScanPolicy(sensitive_terms=("Ann",)))
        self.assertNotIn("KNOWN_IDENTIFIER", {finding.code for finding in report.findings})

    def test_masked_identifiers_keep_report_paths_distinct(self) -> None:
        known_ids = ("SC4001_01", "SC4002_01")
        for known_id in known_ids:
            (self.root / f"{known_id}_notes.txt").write_text("synthetic\n", encoding="utf-8")
        report = scan_dataset(self.root, ScanPolicy(sensitive_terms=known_ids))
        self.assertEqual(
            [
                "<redacted:known-identifier-001>_notes.txt",
                "<redacted:known-identifier-002>_notes.txt",
            ],
            report.files_inspected,
        )

    def test_email_in_filename_is_detected_and_masked(self) -> None:
        emails = ("alice.researcher@example.org", "bob.researcher@example.org")
        for email in emails:
            (self.root / email).write_text("synthetic\n", encoding="utf-8")
        report = scan_dataset(self.root)
        rendered = render_json(report) + render_markdown(report)
        self.assertIn("DIRECT_EMAIL", {finding.code for finding in report.findings})
        for email in emails:
            self.assertNotIn(email, rendered)
        self.assertEqual(
            ["<redacted:email-001>", "<redacted:email-002>"],
            [item.path for item in report.skipped_files],
        )

    def test_phone_personal_id_and_secret_in_filenames_are_masked(self) -> None:
        values = (
            "phone_+34600123456",
            "mrn_MRN928374",
            "ghp_" + "A" * 32,
        )
        for value in values:
            (self.root / f"{value}.txt").write_text("synthetic\n", encoding="utf-8")
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue(
            {"DIRECT_PHONE", "DIRECT_PERSONAL_ID", "POTENTIAL_SECRET"} <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)
        self.assertIn("<redacted:sensitive-path-", rendered)

    def test_birth_and_recording_dates_in_paths_are_detected_and_masked(self) -> None:
        values = ("dob_1990-01-02", "recording_date_2026-07-22")
        for value in values:
            (self.root / f"{value}.txt").write_text("synthetic\n", encoding="utf-8")
        report = scan_dataset(self.root)
        codes = {item.code for item in report.findings}
        self.assertIn("BIRTH_DATE_FIELD", codes)
        self.assertIn("EXACT_RECORDING_DATE", codes)
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_local_path_embedded_in_release_path_is_masked(self) -> None:
        private_directory = self.root / "export" / "Users" / "alice" / "private"
        private_directory.mkdir(parents=True)
        (private_directory / "notes.txt").write_text("synthetic\n", encoding="utf-8")

        report = scan_dataset(self.root)
        self.assertIn("LOCAL_PATH", {item.code for item in report.findings})
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn("/Users/alice/private", rendered)

    def test_empty_sensitive_directory_names_are_checked_and_masked(self) -> None:
        known_name = "Jane_Doe"
        (self.root / known_name).mkdir()
        (self.root / "participant_identity_mapping").mkdir()

        report = scan_dataset(
            self.root,
            ScanPolicy(sensitive_terms=(known_name,)),
        )
        codes = {item.code for item in report.findings}
        self.assertIn("KNOWN_IDENTIFIER", codes)
        self.assertIn("SUBJECT_KEY_FILE", codes)
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn(known_name, rendered)

    def test_private_terms_are_deduplicated_case_insensitively(self) -> None:
        policy = ScanPolicy(sensitive_terms=("Jane Doe", "jane doe", "JANE DOE"))
        self.assertEqual(("Jane Doe",), policy.sensitive_terms)

    def test_private_term_can_match_edf_subject_code(self) -> None:
        known_id = "SC4001_01"
        _write_edf(
            self.root / "coded.edf",
            f"X X X {known_id}",
            "Startdate X X X X",
            "01.01.85",
        )
        report = scan_dataset(self.root, ScanPolicy(sensitive_terms=(known_id,)))
        self.assertIn("KNOWN_IDENTIFIER", {finding.code for finding in report.findings})
        self.assertNotIn(known_id, render_json(report))

    def test_private_terms_reject_values_that_are_too_short(self) -> None:
        with self.assertRaises(ValueError):
            ScanPolicy(sensitive_terms=("ab",))

    def test_brainvision_exact_timestamp(self) -> None:
        (self.root / "recording.vmrk").write_text(
            "[Marker Infos]\nMk1=New Segment,,1,1,0,20260722123456789012\n",
            encoding="utf-8",
        )
        self.assertIn("EXACT_RECORDING_DATE", self._codes())

    def test_brainvision_source_filename_is_masked(self) -> None:
        source_name = "Jane_Doe_original_recording.eeg"
        (self.root / "sub-01_task-rest_eeg.vhdr").write_text(
            "[Common Infos]\n"
            f"DataFile={source_name}\n"
            "MarkerFile=sub-01_task-rest_eeg.vmrk\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        self.assertIn("SOURCE_FILENAME", {finding.code for finding in report.findings})
        self.assertNotIn(source_name, render_json(report) + render_markdown(report))

    def test_brainvision_internal_references_are_checked(self) -> None:
        header = self.root / "sub-01_task-rest_eeg.vhdr"
        marker = self.root / "sub-01_task-rest_eeg.vmrk"
        signal = self.root / "sub-01_task-rest_eeg.eeg"
        header.write_text(
            "[Common Infos]\n"
            f"DataFile={signal.name}\n"
            f"MarkerFile={marker.name}\n",
            encoding="utf-8",
        )
        marker.write_text(
            "[Common Infos]\n"
            f"DataFile={signal.name}\n",
            encoding="utf-8",
        )
        signal.write_bytes(b"synthetic signal")

        report = scan_dataset(self.root)

        self.assertEqual(3, len(report.references))
        self.assertEqual(
            {"valid_internal"},
            {item.status for item in report.references},
        )
        self.assertNotIn(
            "MISSING_DATA_REFERENCE",
            {item.code for item in report.findings},
        )

    def test_brainvision_external_case_and_symlink_references_are_visible(self) -> None:
        case_target = self.root / "Signal.EEG"
        case_target.write_bytes(b"synthetic signal")
        real_target = self.root / "real.eeg"
        real_target.write_bytes(b"synthetic signal")
        symlink = self.root / "linked.eeg"
        symlink.symlink_to(real_target)
        header = self.root / "recording.vhdr"
        header.write_text(
            "[Common Infos]\n"
            "DataFile=signal.eeg\n"
            "MarkerFile=linked.eeg\n"
            "DataFile=../../private/source.eeg\n",
            encoding="utf-8",
        )

        report = scan_dataset(self.root)

        statuses = {item.status for item in report.references}
        self.assertTrue(
            {"case_mismatch", "through_symlink", "external"} <= statuses
        )
        codes = {item.code for item in report.findings}
        self.assertTrue(
            {
                "CASE_MISMATCHED_REFERENCE",
                "REFERENCE_THROUGH_SYMLINK",
                "EXTERNAL_DATA_REFERENCE",
            }
            <= codes
        )

    def test_bids_intended_for_reference_is_resolved_from_dataset_root(self) -> None:
        target = self.root / "sub-01" / "func" / "sub-01_task-rest_bold.nii.gz"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"synthetic image")
        sidecar = self.root / "sub-01" / "fmap" / "sub-01_phasediff.json"
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text(
            json.dumps(
                {
                    "IntendedFor": [
                        "bids::sub-01/func/sub-01_task-rest_bold.nii.gz"
                    ]
                }
            ),
            encoding="utf-8",
        )

        with patch(
            "neurodata_security_audit.scanner.inspect_nifti_metadata",
            return_value=[],
        ):
            report = scan_dataset(self.root)

        reference = next(
            item for item in report.references if item.source_path.endswith(".json")
        )
        self.assertEqual("valid_internal", reference.status)
        self.assertEqual(
            "sub-01/func/sub-01_task-rest_bold.nii.gz",
            reference.target,
        )

    def test_missing_bids_intended_for_reference_is_visible(self) -> None:
        sidecar = self.root / "sub-01" / "fmap" / "sub-01_phasediff.json"
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text(
            json.dumps({"IntendedFor": ["bids::sub-01/func/missing.nii.gz"]}),
            encoding="utf-8",
        )

        report = scan_dataset(self.root)

        self.assertIn(
            "MISSING_DATA_REFERENCE",
            {item.code for item in report.findings},
        )
        reference = report.references[0]
        self.assertEqual("missing", reference.status)
        self.assertEqual("<missing-reference>", reference.target)

    def test_structured_json_fields_are_detected_and_masked(self) -> None:
        values = {
            "date_of_birth": "1990-01-02",
            "phone": "+34 600 123 456",
            "participant_name": "Jane Doe",
            "recording_date": "2026-07-22",
        }
        (self.root / "sidecar.json").write_text(json.dumps(values), encoding="utf-8")
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue(
            {"BIRTH_DATE_FIELD", "DIRECT_PHONE", "SUBJECT_NAME_FIELD", "EXACT_RECORDING_DATE"}
            <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values.values():
            self.assertNotIn(value, rendered)

    def test_camel_case_json_fields_are_detected_and_masked(self) -> None:
        values = {
            "DateOfBirth": "1990-01-02",
            "PhoneNumber": "+34 600 123 456",
            "PatientName": "Jane Doe",
            "AcquisitionDateTime": "2026-07-22T10:30:00",
        }
        (self.root / "sidecar.json").write_text(
            json.dumps(values),
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue(
            {
                "BIRTH_DATE_FIELD",
                "DIRECT_PHONE",
                "SUBJECT_NAME_FIELD",
                "EXACT_RECORDING_DATE",
            }
            <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values.values():
            self.assertNotIn(value, rendered)

    def test_common_name_field_aliases_are_detected_and_masked(self) -> None:
        values = {
            "givenName": "Jane",
            "familyName": "Doe",
            "forename": "Alice",
            "surname": "Smith",
        }
        (self.root / "participants.json").write_text(
            json.dumps({"participant": values}),
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        findings = [
            item for item in report.findings if item.code == "SUBJECT_NAME_FIELD"
        ]
        self.assertEqual(len(values), len(findings))
        rendered = render_json(report) + render_markdown(report)
        for value in values.values():
            self.assertNotIn(value, rendered)

    def test_nested_participant_name_is_detected_but_author_name_is_not(self) -> None:
        document = {
            "participant": {"fullName": "Jane Doe"},
            "Authors": [{"name": "Researcher Name"}],
        }
        (self.root / "sidecar.json").write_text(
            json.dumps(document),
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        name_findings = [
            finding
            for finding in report.findings
            if finding.code == "SUBJECT_NAME_FIELD"
        ]
        self.assertEqual(1, len(name_findings))
        self.assertEqual("JSON field participant.full_name", name_findings[0].location)
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn("Jane Doe", rendered)

    def test_untrusted_json_keys_are_not_repeated_in_locations(self) -> None:
        private_key = "Jane_Doe_MRN928374"
        birth_date = "1990-01-02"
        document = {"participant": {private_key: {"dateOfBirth": birth_date}}}
        (self.root / "sidecar.json").write_text(
            json.dumps(document),
            encoding="utf-8",
        )

        report = scan_dataset(self.root)
        finding = next(
            item for item in report.findings if item.code == "BIRTH_DATE_FIELD"
        )
        self.assertEqual(
            "JSON field participant.<field>.date_of_birth",
            finding.location,
        )
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn(private_key, rendered)
        self.assertNotIn(birth_date, rendered)

    def test_structured_personal_ids_addresses_and_linked_ids_are_masked(self) -> None:
        values = {
            "medicalRecordNumber": "MRN-928374",
            "streetAddress": "12 Example Street",
            "patientId": "HOSP-0042",
        }
        document = {
            "patient": values,
            "Authors": [{"name": "Researcher Name", "address": "University Lab"}],
        }
        (self.root / "sidecar.json").write_text(
            json.dumps(document),
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("DIRECT_PERSONAL_ID", codes)
        self.assertIn("POSTAL_ADDRESS_FIELD", codes)
        self.assertIn("LINKED_SOURCE_ID", codes)
        address_findings = [
            finding
            for finding in report.findings
            if finding.code == "POSTAL_ADDRESS_FIELD"
        ]
        self.assertEqual(1, len(address_findings))
        rendered = render_json(report) + render_markdown(report)
        for value in values.values():
            self.assertNotIn(value, rendered)
        self.assertNotIn("University Lab", rendered)

    def test_additional_direct_id_fields_are_detected_and_masked(self) -> None:
        values = {
            "driverLicenseNumber": "D-9283746",
            "taxpayerId": "TAX-9283746",
            "healthInsuranceId": "INS-9283746",
            "personalNumber": "PN-9283746",
        }
        (self.root / "participants.json").write_text(
            json.dumps({"participant": values}),
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        findings = [
            item for item in report.findings if item.code == "DIRECT_PERSONAL_ID"
        ]
        self.assertEqual(len(values), len(findings))
        rendered = render_json(report) + render_markdown(report)
        for value in values.values():
            self.assertNotIn(value, rendered)

    def test_bids_scans_acquisition_time_is_reviewed_and_masked(self) -> None:
        acquisition_time = "2026-07-22T10:30:00"
        (self.root / "sub-01_scans.tsv").write_text(
            f"filename\tacq_time\neeg/sub-01_task-rest_eeg.edf\t{acquisition_time}\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        self.assertIn("EXACT_RECORDING_DATE", {finding.code for finding in report.findings})
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn(acquisition_time, rendered)

    def test_labelled_text_personal_fields_are_detected_and_masked(self) -> None:
        values = (
            "MRN-928374",
            "12 Example Street",
            "HOSP-0042",
        )
        (self.root / "notes.txt").write_text(
            "Medical record number: MRN-928374\n"
            "Patient address: 12 Example Street\n"
            "Original subject ID: HOSP-0042\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue(
            {"DIRECT_PERSONAL_ID", "POSTAL_ADDRESS_FIELD", "LINKED_SOURCE_ID"}
            <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_standard_bids_participant_id_is_not_treated_as_source_id(self) -> None:
        (self.root / "participants.tsv").write_text(
            "participant_id\tage\nsub-01\t34\n",
            encoding="utf-8",
        )
        self.assertNotIn("LINKED_SOURCE_ID", self._codes())

    def test_participants_table_fields_are_detected_and_masked(self) -> None:
        values = ("1990-01-02", "Jane Doe", "+34 600 123 456")
        (self.root / "participants.tsv").write_text(
            "participant_id\tdate_of_birth\tname\tphone\n"
            f"sub-01\t{values[0]}\t{values[1]}\t{values[2]}\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue({"BIRTH_DATE_FIELD", "SUBJECT_NAME_FIELD", "DIRECT_PHONE"} <= codes)
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_common_phone_column_aliases_are_detected(self) -> None:
        value = "+34 600 111 222"
        (self.root / "participants.tsv").write_text(
            "participant_id\temergency_contact_phone\n"
            f"sub-01\t{value}\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        finding = next(
            item for item in report.findings if item.code == "DIRECT_PHONE"
        )
        self.assertEqual(
            "row 2, column emergency_contact_phone",
            finding.location,
        )
        self.assertNotIn(value, render_json(report) + render_markdown(report))

    def test_dataset_name_is_not_treated_as_participant_name(self) -> None:
        (self.root / "dataset_description.json").write_text(
            '{"Name": "Synthetic EEG", "BIDSVersion": "1.10.1", '
            '"Authors": [{"name": "Researcher Name", '
            '"full_name": "Researcher Name"}]}\n',
            encoding="utf-8",
        )
        self.assertNotIn("SUBJECT_NAME_FIELD", self._codes())

    def test_malformed_json_is_visible_and_scan_continues(self) -> None:
        (self.root / "broken.json").write_text('{"Name":', encoding="utf-8")
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        report = scan_dataset(self.root)
        self.assertIn("MALFORMED_JSON", {finding.code for finding in report.findings})
        self.assertIn("README", report.files_inspected)

    def test_malformed_table_is_visible(self) -> None:
        with patch(
            "neurodata_security_audit.structured.csv.DictReader",
            side_effect=csv.Error("synthetic test error"),
        ):
            findings = inspect_delimited(
                "participant_id\tage\nsub-01\t34\n",
                "participants.tsv",
                "\t",
            )
        self.assertEqual(["MALFORMED_TABLE"], [item.code for item in findings])
        self.assertNotIn(
            "synthetic test error",
            findings[0].evidence + findings[0].message + findings[0].location,
        )

    def test_xml_personal_and_device_fields_are_detected_and_masked(self) -> None:
        values = (
            "Jane",
            "Doe",
            "HOSP-0042",
            "1990-01-02",
            "2026-07-22T10:30:00Z",
            "Acquisition Operator",
            "EGI-300-928374",
        )
        mff = self.root / "recording.mff"
        mff.mkdir()
        (mff / "subject.xml").write_text(
            "<recording><subject><firstName>Jane</firstName><lastName>Doe</lastName>"
            "<id>HOSP-0042</id><dateOfBirth>1990-01-02</dateOfBirth></subject>"
            "<recordTime>2026-07-22T10:30:00Z</recordTime>"
            "<operator>Acquisition Operator</operator>"
            "<device><serialNumber>EGI-300-928374</serialNumber></device></recording>",
            encoding="utf-8",
        )
        with patch(
            "neurodata_security_audit.scanner.inspect_mne_format",
            side_effect=FormatReaderUnavailable("synthetic"),
        ):
            report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertTrue(
            {
                "SUBJECT_NAME_FIELD",
                "LINKED_SOURCE_ID",
                "BIRTH_DATE_FIELD",
                "EXACT_RECORDING_DATE",
                "PERSONNEL_FIELD",
                "DEVICE_IDENTIFIER",
                "FORMAT_READER_UNAVAILABLE",
            }
            <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_untrusted_xml_tags_are_not_repeated_in_locations(self) -> None:
        private_tag = "Jane_Doe_MRN928374"
        birth_date = "1990-01-02"
        mff = self.root / "recording.mff"
        mff.mkdir()
        (mff / "subject.xml").write_text(
            f"<subject><{private_tag}><dateOfBirth>{birth_date}</dateOfBirth>"
            f"</{private_tag}></subject>",
            encoding="utf-8",
        )

        with patch(
            "neurodata_security_audit.scanner.inspect_mne_format",
            side_effect=FormatReaderUnavailable("synthetic"),
        ):
            report = scan_dataset(self.root)
        finding = next(
            item for item in report.findings if item.code == "BIRTH_DATE_FIELD"
        )
        self.assertEqual(
            "XML field subject.<field>.date_of_birth",
            finding.location,
        )
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn(private_tag, rendered)
        self.assertNotIn(birth_date, rendered)

    def test_xml_document_type_is_not_parsed(self) -> None:
        (self.root / "metadata.xml").write_text(
            '<!DOCTYPE root [<!ENTITY name "Jane Doe">]><root>&name;</root>',
            encoding="utf-8",
        )
        codes = set(self._codes())
        self.assertIn("UNSAFE_XML_DECLARATION", codes)
        self.assertNotIn("MALFORMED_XML", codes)

    def test_mff_dynamic_patient_fields_use_their_labels(self) -> None:
        values = (
            "Jane",
            "Doe",
            "HOSP-0042",
            "Participant called after recording",
        )
        mff = self.root / "recording.mff"
        mff.mkdir()
        (mff / "subject.xml").write_text(
            "<patient><fields>"
            "<field><name>First (Given) Name</name><data>Jane</data></field>"
            "<field><name>Last (Family) Name</name><data>Doe</data></field>"
            "<field><name>Patient ID</name><data>HOSP-0042</data></field>"
            "<field><name>Comments</name>"
            "<data>Participant called after recording</data></field>"
            "<field><name>Age</name><data>29</data></field>"
            "<field><name>Technician</name><data></data></field>"
            "</fields></patient>",
            encoding="utf-8",
        )

        report = scan_dataset(self.root)
        codes = [finding.code for finding in report.findings]
        self.assertEqual(2, codes.count("SUBJECT_NAME_FIELD"))
        self.assertIn("LINKED_SOURCE_ID", codes)
        self.assertIn("FREE_TEXT_METADATA", codes)
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_mne_info_privacy_fields_are_detected_and_masked(self) -> None:
        values = (
            "Jane",
            "Quinn",
            "Doe",
            "HOSP-0042",
            "42",
            "2026-07-22T10:30:00+00:00",
            "Acquisition Operator",
            "DEVICE-928374",
            "SITE-A",
            "/Users/operator/private/project",
            "Internal Project 42",
            "Participant was called after recording",
            "Processing Operator",
            "ORIGINAL-GUID-928374",
        )
        info = {
            "subject_info": {
                "first_name": values[0],
                "middle_name": values[1],
                "last_name": values[2],
                "birthday": date(1990, 1, 2),
                "his_id": values[3],
                "id": 42,
            },
            "meas_date": datetime(2026, 7, 22, 10, 30, tzinfo=timezone.utc),
            "experimenter": values[6],
            "device_info": {"serial": values[7], "site": values[8]},
            "working_dir": values[9],
            "file_id": {"machid": [101, 202], "secs": 0},
            "meas_id": {"machid": [101, 202], "secs": 0},
            "proj_id": 42,
            "proj_name": values[10],
            "description": values[11],
            "proc_history": [
                {
                    "experimenter": values[12],
                    "date": datetime(2026, 7, 21, tzinfo=timezone.utc),
                }
            ],
            "helium_info": {"orig_file_guid": values[13]},
        }
        findings = inspect_mne_info(info, "sub-01_task-rest_eeg.fif")
        report = scan_dataset(self.root)
        report.findings.extend(findings)
        codes = {finding.code for finding in findings}
        self.assertTrue(
            {
                "SUBJECT_NAME_FIELD",
                "BIRTH_DATE_FIELD",
                "LINKED_SOURCE_ID",
                "EXACT_RECORDING_DATE",
                "PERSONNEL_FIELD",
                "DEVICE_IDENTIFIER",
                "LOCAL_PATH",
                "ACQUISITION_SYSTEM_ID",
                "PROJECT_IDENTIFIER",
                "FREE_TEXT_METADATA",
            }
            <= codes
        )
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_untrusted_mne_mapping_keys_are_not_repeated_in_locations(self) -> None:
        private_key = "Jane_Doe_MRN928374"
        findings = inspect_mne_info(
            {
                "subject_info": None,
                "proc_history": {
                    private_key: {
                        "experimenter": "Acquisition Operator",
                    }
                },
            },
            "sub-01_task-rest_eeg.fif",
        )
        personnel = next(item for item in findings if item.code == "PERSONNEL_FIELD")
        self.assertEqual("MNE Info proc_history.experimenter", personnel.location)
        report = scan_dataset(self.root)
        report.findings.extend(findings)
        self.assertNotIn(private_key, render_json(report) + render_markdown(report))

    def test_fif_and_eeglab_use_metadata_only_readers(self) -> None:
        for name in ("sub-01_task-rest_eeg.fif", "sub-01_task-rest_eeg.set"):
            (self.root / name).write_bytes(b"synthetic-format-placeholder")

        closed: list[str] = []

        class FakeRaw:
            preload = False
            info = {"meas_date": datetime(2026, 7, 22, tzinfo=timezone.utc)}

            def close(self) -> None:
                closed.append("set")

        io_module = SimpleNamespace(
            read_info=lambda path, verbose: {
                "subject_info": {"his_id": "HOSP-0042"}
            },
            read_raw_eeglab=lambda path, preload, verbose: FakeRaw(),
        )
        with (
            patch(
                "neurodata_security_audit.readers._load_mne",
                return_value=SimpleNamespace(io=io_module),
            ),
            patch(
                "neurodata_security_audit.scanner.inspect_eeglab_metadata",
                return_value=[],
            ),
        ):
            report = scan_dataset(self.root)

        self.assertEqual(
            ["sub-01_task-rest_eeg.fif", "sub-01_task-rest_eeg.set"],
            report.files_inspected,
        )
        self.assertEqual(["set"], closed)
        self.assertTrue(
            {"LINKED_SOURCE_ID", "EXACT_RECORDING_DATE"}
            <= {finding.code for finding in report.findings}
        )

    def test_nifti_reader_inspects_header_without_loading_voxels(self) -> None:
        nifti = self.root / "sub-01_T1w.nii"
        nifti.write_bytes(b"synthetic-nifti-placeholder")
        values = (
            "Jane Doe",
            "study.contact@example.org",
            "/Users/operator/private/original.nii",
            "HOSP-0042",
        )

        class FakeHeader(dict):
            extensions: tuple[object, ...] = ()

        class FakeImage:
            header = FakeHeader(
                {
                    "descrip": (
                        f"Participant {values[0]}, contact {values[1]}"
                    ).encode(),
                    "aux_file": values[2].encode(),
                    "intent_name": b"rest",
                    "db_name": values[3].encode(),
                }
            )

            @property
            def dataobj(self):
                raise AssertionError("voxel data must not be accessed")

        class FakeNibabel:
            @staticmethod
            def load(path: str, *, mmap: bool, keep_file_open: bool):
                self.assertEqual(nifti.resolve(), Path(path))
                self.assertFalse(mmap)
                self.assertFalse(keep_file_open)
                return FakeImage()

        with patch(
            "neurodata_security_audit.imaging._load_nibabel",
            return_value=FakeNibabel(),
        ):
            report = scan_dataset(
                self.root,
                ScanPolicy(sensitive_terms=("Jane Doe",)),
            )

        codes = {item.code for item in report.findings}
        self.assertTrue(
            {
                "KNOWN_IDENTIFIER",
                "DIRECT_EMAIL",
                "LOCAL_PATH",
                "FREE_TEXT_METADATA",
                "SOURCE_FILENAME",
                "LINKED_SOURCE_ID",
            }
            <= codes
        )
        coverage = next(item for item in report.coverage if item.path == nifti.name)
        self.assertEqual("header_or_structure_only", coverage.status)
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    def test_nifti_extension_is_a_visible_coverage_boundary(self) -> None:
        nifti = self.root / "sub-01_T1w.nii.gz"
        nifti.write_bytes(b"synthetic-nifti-placeholder")

        class FakeExtension:
            @staticmethod
            def get_code() -> int:
                return 6

        class FakeHeader(dict):
            extensions = (FakeExtension(),)

        image = SimpleNamespace(
            header=FakeHeader(
                {
                    "descrip": b"",
                    "aux_file": b"",
                    "intent_name": b"",
                    "db_name": b"",
                }
            )
        )
        with patch(
            "neurodata_security_audit.imaging._load_nibabel",
            return_value=SimpleNamespace(load=lambda *args, **kwargs: image),
        ):
            report = scan_dataset(self.root)
        extension = next(
            item for item in report.findings if item.code == "NIFTI_EXTENSION_PRESENT"
        )
        self.assertEqual("<nifti-extension-code:6>", extension.evidence)

    def test_missing_nifti_reader_is_visible(self) -> None:
        nifti = self.root / "sub-01_T1w.nii"
        nifti.write_bytes(b"synthetic-nifti-placeholder")
        with patch(
            "neurodata_security_audit.scanner.inspect_nifti_metadata",
            side_effect=FormatReaderUnavailable("synthetic"),
        ):
            report = scan_dataset(self.root)
        self.assertIn(
            "FORMAT_READER_UNAVAILABLE",
            {item.code for item in report.findings},
        )
        coverage = next(item for item in report.coverage if item.path == nifti.name)
        self.assertEqual("unsupported_manual_review", coverage.status)

    def test_unreadable_nifti_metadata_is_visible_without_error_details(self) -> None:
        nifti = self.root / "sub-01_T1w.nii"
        nifti.write_bytes(b"synthetic-nifti-placeholder")
        private_error = "Jane Doe at /Users/jane/private"
        with patch(
            "neurodata_security_audit.scanner.inspect_nifti_metadata",
            side_effect=ValueError(private_error),
        ):
            report = scan_dataset(self.root)
        self.assertIn(
            "FORMAT_METADATA_UNREADABLE",
            {item.code for item in report.findings},
        )
        self.assertNotIn(private_error, render_json(report) + render_markdown(report))

    def test_nifti_pair_image_is_treated_as_payload(self) -> None:
        image = self.root / "sub-01_T1w.img"
        image.write_bytes(b"synthetic image payload")

        report = scan_dataset(self.root)

        entry = next(item for item in report.coverage if item.path == image.name)
        self.assertEqual("payload_not_opened", entry.status)
        self.assertNotIn(image.name, report.files_inspected)

    def test_dicom_reader_inspects_nested_metadata_without_pixels(self) -> None:
        dicom = self.root / "sub-01_scan.dcm"
        dicom.write_bytes(b"synthetic-dicom-placeholder")
        values = (
            "Jane Doe",
            "19900102",
            "HOSP-0042",
            "Example Hospital",
            "Acquisition Operator",
            "SCANNER-928374",
            "study.contact@example.org",
            "1.2.826.0.1.3680043.8.498.1234",
            "12 Main Street",
        )

        class FakeTag:
            is_private = False
            group = 0
            element = 0

        class FakeElement:
            def __init__(self, keyword: str, vr: str, value: object):
                self.keyword = keyword
                self.VR = vr
                self.value = value
                self.tag = FakeTag()

        nested = [[FakeElement("PatientAddress", "LO", values[8])]]
        dataset = [
            FakeElement("PatientName", "PN", values[0]),
            FakeElement("PatientBirthDate", "DA", values[1]),
            FakeElement("PatientID", "LO", values[2]),
            FakeElement("InstitutionName", "LO", values[3]),
            FakeElement("OperatorsName", "PN", values[4]),
            FakeElement("DeviceSerialNumber", "LO", values[5]),
            FakeElement("StudyDescription", "LO", values[6]),
            FakeElement("StudyInstanceUID", "UI", values[7]),
            FakeElement("BurnedInAnnotation", "CS", "YES"),
            FakeElement("RecognizableVisualFeatures", "CS", "YES"),
            FakeElement("PatientIdentityRemoved", "CS", "NO"),
            FakeElement("ReferencedStudySequence", "SQ", nested),
        ]

        class FakeDataset(list):
            @property
            def pixel_array(self):
                raise AssertionError("pixel data must not be accessed")

        class FakePydicom:
            @staticmethod
            def dcmread(
                path: str,
                *,
                stop_before_pixels: bool,
                force: bool,
                defer_size: int,
            ):
                self.assertEqual(dicom.resolve(), Path(path))
                self.assertTrue(stop_before_pixels)
                self.assertFalse(force)
                self.assertEqual(1024 * 1024, defer_size)
                return FakeDataset(dataset)

        with patch(
            "neurodata_security_audit.imaging._load_pydicom",
            return_value=FakePydicom(),
        ):
            report = scan_dataset(
                self.root,
                ScanPolicy(sensitive_terms=("Jane Doe",)),
            )

        codes = {item.code for item in report.findings}
        self.assertTrue(
            {
                "SUBJECT_NAME_FIELD",
                "BIRTH_DATE_FIELD",
                "LINKED_SOURCE_ID",
                "SITE_IDENTIFIER",
                "PERSONNEL_FIELD",
                "DEVICE_IDENTIFIER",
                "DIRECT_EMAIL",
                "FREE_TEXT_METADATA",
                "DICOM_UID",
                "BURNED_IN_ANNOTATION",
                "DICOM_IDENTITY_NOT_REMOVED",
                "POSTAL_ADDRESS_FIELD",
            }
            <= codes
        )
        coverage = next(item for item in report.coverage if item.path == dicom.name)
        self.assertEqual("header_or_structure_only", coverage.status)
        rendered = render_json(report) + render_markdown(report)
        for value in values:
            self.assertNotIn(value, rendered)

    @unittest.skipUnless(util.find_spec("pydicom"), "pydicom is not installed")
    def test_real_dicom_sequence_dataset_is_inspected(self) -> None:
        from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
        from pydicom.sequence import Sequence
        from pydicom.uid import ExplicitVRLittleEndian, generate_uid

        dicom = self.root / "nested.dcm"
        metadata = FileMetaDataset()
        metadata.TransferSyntaxUID = ExplicitVRLittleEndian
        metadata.MediaStorageSOPClassUID = generate_uid()
        metadata.MediaStorageSOPInstanceUID = generate_uid()
        dataset = FileDataset(str(dicom), {}, file_meta=metadata, preamble=b"\0" * 128)
        nested = Dataset()
        nested.PatientName = "Zorava^Synthperson"
        dataset.ReferencedStudySequence = Sequence([Dataset(), nested])
        dataset.save_as(dicom, enforce_file_format=True)

        report = scan_dataset(self.root)

        self.assertIn("SUBJECT_NAME_FIELD", {item.code for item in report.findings})
        self.assertNotIn("Zorava", render_json(report))

    def test_dicom_private_binary_and_documents_are_not_opened(self) -> None:
        dicom = self.root / "sub-01_scan.dcm"
        dicom.write_bytes(b"synthetic-dicom-placeholder")

        class FakeTag:
            def __init__(self, private: bool, group: int, element: int):
                self.is_private = private
                self.group = group
                self.element = element

        class RefuseValue:
            def __str__(self):
                raise AssertionError("binary value must not be read")

        class FakeElement:
            def __init__(
                self,
                keyword: str,
                vr: str,
                tag: FakeTag,
            ):
                self.keyword = keyword
                self.VR = vr
                self.tag = tag

            @property
            def value(self):
                return RefuseValue()

        dataset = [
            FakeElement(
                "",
                "OB",
                FakeTag(True, 0x0019, 0x100A),
            ),
            FakeElement(
                "EncapsulatedDocument",
                "OB",
                FakeTag(False, 0x0042, 0x0011),
            ),
            FakeElement(
                "PixelData",
                "OB",
                FakeTag(False, 0x7FE0, 0x0010),
            ),
        ]
        with patch(
            "neurodata_security_audit.imaging._load_pydicom",
            return_value=SimpleNamespace(
                dcmread=lambda *args, **kwargs: dataset,
            ),
        ):
            report = scan_dataset(self.root)

        codes = {item.code for item in report.findings}
        self.assertTrue(
            {
                "DICOM_PRIVATE_TAG",
                "ENCAPSULATED_DOCUMENT_PRESENT",
                "DICOM_PIXEL_DATA_PRESENT",
            }
            <= codes
        )

    def test_dicom_nested_metadata_depth_is_bounded(self) -> None:
        dicom = self.root / "sub-01_scan.dcm"
        dicom.write_bytes(b"synthetic-dicom-placeholder")

        tag = SimpleNamespace(is_private=False, group=0, element=0)
        nested: list[object] = [
            SimpleNamespace(
                keyword="PatientID",
                VR="LO",
                value="HOSP-0042",
                tag=tag,
            )
        ]
        for _ in range(18):
            nested = [[
                SimpleNamespace(
                    keyword="ReferencedStudySequence",
                    VR="SQ",
                    value=nested,
                    tag=tag,
                )
            ]]

        with patch(
            "neurodata_security_audit.imaging._load_pydicom",
            return_value=SimpleNamespace(
                dcmread=lambda *args, **kwargs: nested[0],
            ),
        ):
            report = scan_dataset(self.root)
        self.assertIn(
            "DICOM_METADATA_LIMIT",
            {item.code for item in report.findings},
        )
        coverage = next(item for item in report.coverage if item.path == dicom.name)
        self.assertEqual("unsupported_manual_review", coverage.status)
        self.assertIn(
            dicom.name,
            {item.path for item in report.skipped_files},
        )

    def test_empty_dicom_sequence_items_obey_element_budget(self) -> None:
        dicom = self.root / "many-items.dcm"
        dicom.write_bytes(b"synthetic-dicom-placeholder")
        sequence = SimpleNamespace(
            keyword="ReferencedStudySequence",
            VR="SQ",
            value=[[], [], []],
            tag=SimpleNamespace(is_private=False),
        )
        with patch(
            "neurodata_security_audit.imaging._load_pydicom",
            return_value=SimpleNamespace(dcmread=lambda *args, **kwargs: [sequence]),
        ):
            findings = inspect_dicom_metadata(dicom, dicom.name, max_elements=2)

        self.assertIn("DICOM_METADATA_LIMIT", {item.code for item in findings})

    def test_extensionless_dicom_preamble_is_detected(self) -> None:
        dicom = self.root / "scan0001"
        dicom.write_bytes(b"\x00" * 128 + b"DICM")
        with patch(
            "neurodata_security_audit.scanner.inspect_dicom_metadata",
            return_value=[],
        ):
            report = scan_dataset(self.root)
        self.assertIn(dicom.name, report.files_inspected)
        entry = next(item for item in report.coverage if item.path == dicom.name)
        self.assertEqual("header_or_structure_only", entry.status)

    def test_missing_dicom_reader_is_visible(self) -> None:
        dicom = self.root / "sub-01_scan.dcm"
        dicom.write_bytes(b"synthetic-dicom-placeholder")
        with patch(
            "neurodata_security_audit.scanner.inspect_dicom_metadata",
            side_effect=FormatReaderUnavailable("synthetic"),
        ):
            report = scan_dataset(self.root)
        self.assertIn(
            "FORMAT_READER_UNAVAILABLE",
            {item.code for item in report.findings},
        )
        entry = next(item for item in report.coverage if item.path == dicom.name)
        self.assertEqual("unsupported_manual_review", entry.status)

    def test_unreadable_dicom_metadata_hides_error_details(self) -> None:
        dicom = self.root / "sub-01_scan.dcm"
        dicom.write_bytes(b"synthetic-dicom-placeholder")
        private_error = "Jane Doe at /Users/jane/private"
        with patch(
            "neurodata_security_audit.scanner.inspect_dicom_metadata",
            side_effect=ValueError(private_error),
        ):
            report = scan_dataset(self.root)
        self.assertIn(
            "FORMAT_METADATA_UNREADABLE",
            {item.code for item in report.findings},
        )
        self.assertNotIn(private_error, render_json(report) + render_markdown(report))

    def test_empty_mne_identifiers_are_not_reported(self) -> None:
        findings = inspect_mne_info(
            {
                "file_id": {"machid": [0, 0], "secs": 0},
                "meas_id": None,
                "subject_info": None,
            },
            "sub-01_task-rest_eeg.fif",
        )
        self.assertNotIn(
            "ACQUISITION_SYSTEM_ID",
            {finding.code for finding in findings},
        )

    def test_numeric_mne_identifier_is_not_treated_as_an_array(self) -> None:
        class NumericScalar(Number):
            def __eq__(self, other: object) -> bool:
                return other == 1

            def reshape(self, *args: object) -> object:
                raise AssertionError("numeric scalars must not be expanded")

        findings = inspect_mne_info(
            {
                "file_id": {"machid": NumericScalar()},
                "subject_info": None,
            },
            "sub-01_task-rest_eeg.fif",
        )
        self.assertIn(
            "ACQUISITION_SYSTEM_ID",
            {finding.code for finding in findings},
        )

    def test_preloaded_eeglab_signal_fails_visibly(self) -> None:
        (self.root / "recording.set").write_bytes(b"synthetic-format-placeholder")

        class FakeRaw:
            preload = True
            info = {}

            def close(self) -> None:
                pass

        io_module = SimpleNamespace(
            read_raw_eeglab=lambda path, preload, verbose: FakeRaw(),
        )
        with patch(
            "neurodata_security_audit.readers._read_eeglab_metadata",
            return_value=({}, True),
        ), patch(
            "neurodata_security_audit.readers._load_mne",
            return_value=SimpleNamespace(io=io_module),
        ):
            report = scan_dataset(self.root)
        self.assertIn(
            "FORMAT_PRELOADED_SIGNAL",
            {finding.code for finding in report.findings},
        )

    def test_small_bids_text_metadata_is_fully_inspected(self) -> None:
        files = {
            ".bidsignore": "private/source/**\n",
            ".gitattributes": "*.edf annex.largefiles=anything\n",
            "sub-01_dwi.bval": "0 1000 1000\n",
            "sub-01_dwi.bvec": "1 0 0\n0 1 0\n0 0 1\n",
        }
        for name, content in files.items():
            (self.root / name).write_text(content, encoding="utf-8")

        report = scan_dataset(self.root)

        inspected = set(report.files_inspected)
        self.assertTrue(set(files) <= inspected)
        coverage = {item.path: item.status for item in report.coverage}
        self.assertTrue(
            all(coverage[name] == "fully_inspected_metadata" for name in files)
        )

    def test_kit_reader_uses_preload_false(self) -> None:
        kit = self.root / "sub-01_task-rest_meg.con"
        kit.write_bytes(b"synthetic-format-placeholder")
        calls: list[bool] = []

        class FakeRaw:
            preload = False
            info = {"subject_info": {"his_id": "HOSP-0042"}}

            def close(self) -> None:
                pass

        def read_raw_kit(path, preload, verbose):
            calls.append(preload)
            return FakeRaw()

        io_module = SimpleNamespace(read_raw_kit=read_raw_kit)
        with patch(
            "neurodata_security_audit.readers._load_mne",
            return_value=SimpleNamespace(io=io_module),
        ):
            report = scan_dataset(self.root)

        self.assertEqual([False], calls)
        self.assertIn(kit.name, report.files_inspected)
        self.assertIn(
            "LINKED_SOURCE_ID",
            {finding.code for finding in report.findings},
        )
        self.assertNotIn(
            "FORMAT_READER_UNAVAILABLE",
            {finding.code for finding in report.findings},
        )

    def test_eeglab_private_fields_are_detected_and_masked(self) -> None:
        values = {
            "subject": ["HOSP-0042"],
            "filename": ["Jane_Doe_original.set"],
            "filepath": ["/Users/operator/private/eeg"],
            "comments": ["Contact: eeg.operator@example.org"],
        }
        with patch(
            "neurodata_security_audit.readers._read_eeglab_metadata",
            return_value=(values, True),
        ):
            findings = inspect_eeglab_metadata(
                self.root / "sub-01_task-rest_eeg.set",
                "sub-01_task-rest_eeg.set",
                None,
            )
        codes = {finding.code for finding in findings}
        self.assertTrue(
            {
                "LINKED_SOURCE_ID",
                "SOURCE_FILENAME",
                "LOCAL_PATH",
                "DIRECT_EMAIL",
                "FREE_TEXT_METADATA",
            }
            <= codes
        )
        report = scan_dataset(self.root)
        report.findings.extend(findings)
        rendered = render_json(report) + render_markdown(report)
        for value in (
            "HOSP-0042",
            "Jane_Doe_original.set",
            "/Users/operator/private/eeg",
            "eeg.operator@example.org",
        ):
            self.assertNotIn(value, rendered)

    def test_eeglab_external_data_file_reference_is_checked(self) -> None:
        set_file = self.root / "recording.set"
        fdt_file = self.root / "recording.fdt"
        set_file.write_bytes(b"synthetic-format-placeholder")
        fdt_file.write_bytes(b"synthetic signal")
        references = []

        with patch(
            "neurodata_security_audit.readers._read_eeglab_metadata",
            return_value=({"data": [fdt_file.name]}, True),
        ):
            findings = inspect_eeglab_metadata(
                set_file,
                set_file.name,
                dataset_root=self.root,
                reference_entries=references,
            )

        self.assertEqual([], findings)
        self.assertEqual(1, len(references))
        self.assertEqual("valid_internal", references[0].status)
        self.assertEqual(fdt_file.name, references[0].target)

    def test_nested_eeglab_metadata_gap_is_visible(self) -> None:
        with patch(
            "neurodata_security_audit.readers._read_eeglab_metadata",
            return_value=({}, False),
        ):
            findings = inspect_eeglab_metadata(
                self.root / "legacy.set",
                "legacy.set",
                None,
            )
        self.assertEqual(["EEGLAB_METADATA_COVERAGE_LIMIT"], [x.code for x in findings])

    def test_nested_eeglab_structure_does_not_call_mne(self) -> None:
        (self.root / "recording.set").write_bytes(b"synthetic-format-placeholder")

        with (
            patch(
                "neurodata_security_audit.readers._read_eeglab_metadata",
                return_value=({}, False),
            ),
            patch(
                "neurodata_security_audit.readers._load_mne",
                side_effect=AssertionError("MNE reader must not be called"),
            ),
        ):
            report = scan_dataset(self.root)

        self.assertIn(
            "EEGLAB_METADATA_COVERAGE_LIMIT",
            {finding.code for finding in report.findings},
        )
        self.assertEqual(
            ["recording.set"],
            [item.path for item in report.skipped_files],
        )

    def test_external_eeglab_data_reference_does_not_call_mne(self) -> None:
        (self.root / "recording.set").write_bytes(b"synthetic-format-placeholder")
        external_path = "../../private/participant_data.fdt"

        with (
            patch(
                "neurodata_security_audit.readers._read_eeglab_metadata",
                return_value=({"data": [external_path]}, True),
            ),
            patch(
                "neurodata_security_audit.readers._load_mne",
                side_effect=AssertionError("MNE reader must not be called"),
            ),
        ):
            report = scan_dataset(self.root)

        self.assertIn(
            "EXTERNAL_DATA_REFERENCE",
            {finding.code for finding in report.findings},
        )
        self.assertNotIn(
            external_path,
            render_json(report) + render_markdown(report),
        )

    def test_missing_eeglab_metadata_reader_is_visible(self) -> None:
        (self.root / "recording.set").write_bytes(b"synthetic-format-placeholder")

        class FakeRaw:
            preload = False
            info = {}

            def close(self) -> None:
                pass

        with (
            patch(
                "neurodata_security_audit.scanner.inspect_eeglab_metadata",
                side_effect=FormatReaderUnavailable(),
            ),
            patch(
                "neurodata_security_audit.readers._load_mne",
                return_value=SimpleNamespace(
                    io=SimpleNamespace(
                        read_raw_eeglab=lambda path, preload, verbose: FakeRaw()
                    )
                ),
            ),
        ):
            report = scan_dataset(self.root)

        self.assertIn(
            "EEGLAB_METADATA_READER_UNAVAILABLE",
            {finding.code for finding in report.findings},
        )

    def test_unreadable_eeglab_private_metadata_is_visible(self) -> None:
        (self.root / "recording.set").write_bytes(b"synthetic-format-placeholder")
        private_error = "Jane Doe at /Users/jane/private"
        with (
            patch(
                "neurodata_security_audit.scanner.inspect_eeglab_metadata",
                side_effect=RuntimeError(private_error),
            ),
            patch(
                "neurodata_security_audit.scanner.inspect_mne_format",
                return_value=[],
            ),
        ):
            report = scan_dataset(self.root)
        self.assertIn(
            "EEGLAB_METADATA_UNREADABLE",
            {finding.code for finding in report.findings},
        )
        self.assertNotIn(private_error, render_json(report) + render_markdown(report))

    def test_unreadable_optional_format_metadata_is_visible(self) -> None:
        (self.root / "recording.fif").write_bytes(b"synthetic-format-placeholder")
        private_error = "Jane Doe at /Users/jane/private"
        with patch(
            "neurodata_security_audit.scanner.inspect_mne_format",
            side_effect=RuntimeError(private_error),
        ):
            report = scan_dataset(self.root)
        self.assertIn(
            "FORMAT_METADATA_UNREADABLE",
            {finding.code for finding in report.findings},
        )
        self.assertNotIn(private_error, render_json(report) + render_markdown(report))

    def test_formats_extra_includes_mff_xml_reader(self) -> None:
        try:
            requirements = metadata.requires("neurodata-release-security-audit") or []
            text = "\n".join(requirements)
        except metadata.PackageNotFoundError:
            pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
            text = pyproject.read_text(encoding="utf-8")
        self.assertIn("defusedxml>=0.7.1", text)

    def test_mff_reader_uses_preload_false_and_xml_remains_inspected(self) -> None:
        mff = self.root / "recording.mff"
        mff.mkdir()
        (mff / "info.xml").write_text(
            "<recording><recordTime>2026-07-22T10:30:00Z</recordTime></recording>",
            encoding="utf-8",
        )
        calls: list[tuple[bool, bool]] = []

        class FakeRaw:
            preload = False
            info = {"subject_info": {"his_id": "HOSP-0042"}}

            def close(self) -> None:
                pass

        def read_raw_egi(path, preload, events_as_annotations, verbose):
            calls.append((preload, events_as_annotations))
            return FakeRaw()

        io_module = SimpleNamespace(read_raw_egi=read_raw_egi)
        with patch(
            "neurodata_security_audit.readers._load_mne",
            return_value=SimpleNamespace(io=io_module),
        ):
            report = scan_dataset(self.root)
        self.assertEqual([(False, True)], calls)
        self.assertIn("recording.mff", report.files_inspected)
        self.assertIn("recording.mff/info.xml", report.files_inspected)
        from neurodata_security_audit.models import inspection_counts
        # Both the recording directory and its XML are metadata targets.
        self.assertEqual(inspection_counts(report.to_dict()), dict(full=2, bounded=0, partial=0, skipped=0))
        self.assertTrue(
            {"LINKED_SOURCE_ID", "EXACT_RECORDING_DATE"}
            <= {finding.code for finding in report.findings}
        )
        self.assertNotIn(
            "FORMAT_READER_UNAVAILABLE",
            {finding.code for finding in report.findings},
        )

    def test_empty_and_lfs_optional_formats_are_visible_without_reader(self) -> None:
        (self.root / "empty.set").write_bytes(b"")
        (self.root / "pointer.fif").write_text(
            "version https://git-lfs.github.com/spec/v1\n"
            "oid sha256:0000000000000000000000000000000000000000000000000000000000000000\n"
            "size 123456\n",
            encoding="ascii",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("EMPTY_PLACEHOLDER", codes)
        self.assertIn("GIT_LFS_POINTER", codes)
        self.assertNotIn("FORMAT_READER_UNAVAILABLE", codes)
        coverage = {item.path: item.status for item in report.coverage}
        self.assertEqual("unsupported_manual_review", coverage["empty.set"])
        self.assertEqual("unsupported_manual_review", coverage["pointer.fif"])

    def test_empty_nifti_is_reported_as_a_placeholder(self) -> None:
        path = self.root / "sub-01_T1w.nii.gz"
        path.write_bytes(b"")

        report = scan_dataset(self.root)

        codes = {finding.code for finding in report.findings}
        self.assertIn("EMPTY_PLACEHOLDER", codes)
        self.assertNotIn("FORMAT_METADATA_UNREADABLE", codes)
        entry = next(item for item in report.coverage if item.path == path.name)
        self.assertEqual("unsupported_manual_review", entry.status)

    def test_clean_and_leaky_edf_headers(self) -> None:
        _write_edf(self.root / "clean.edf", "X X X X", "Startdate X X X X", "01.01.85")
        clean_report = scan_dataset(self.root)
        clean_high = [item for item in clean_report.findings if item.severity == "high"]
        self.assertEqual([], clean_high)

        _write_edf(
            self.root / "leaky.edf",
            "P001 F 01-JAN-1990 Jane_Doe",
            "Startdate 22-JUL-2026 Hospital X",
            "22.07.26",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings if finding.path == "leaky.edf"}
        self.assertTrue(
            {
                "SUBJECT_FIELD_POPULATED",
                "SUBJECT_NAME_FIELD",
                "BIRTH_DATE_FIELD",
                "EXACT_RECORDING_DATE",
                "RECORDING_INFO_FIELD",
            }
            <= codes
        )
        rendered = render_json(report)
        self.assertNotIn("Jane_Doe", rendered)
        self.assertNotIn("01-JAN-1990", rendered)

    def test_alphanumeric_edf_subject_code_is_not_treated_as_name(self) -> None:
        _write_edf(
            self.root / "coded.edf",
            "X X X SC4001_01",
            "Startdate X X X X",
            "01.01.85",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("SUBJECT_FIELD_POPULATED", codes)
        self.assertNotIn("SUBJECT_NAME_FIELD", codes)

    def test_malformed_edf_does_not_stop_scan(self) -> None:
        (self.root / "broken.edf").write_bytes(b"short")
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        report = scan_dataset(self.root)
        self.assertIn("MALFORMED_HEADER", {finding.code for finding in report.findings})
        self.assertIn("README", report.files_inspected)

    def test_hdf5_identity_fallback_does_not_swallow_control_flow(self) -> None:
        class Group:
            id = object()

            @staticmethod
            def keys():
                return []

        fake_h5py = SimpleNamespace(
            Group=Group,
            Dataset=type("Dataset", (), {}),
            h5o=SimpleNamespace(
                get_info=lambda _: (_ for _ in ()).throw(KeyboardInterrupt())
            ),
        )

        with self.assertRaises(KeyboardInterrupt):
            _hdf5_text_values(Group(), fake_h5py)

    def test_git_lfs_pointer_is_not_reported_as_malformed_edf(self) -> None:
        (self.root / "recording.edf").write_text(
            "version https://git-lfs.github.com/spec/v1\n"
            "oid sha256:0000000000000000000000000000000000000000000000000000000000000000\n"
            "size 123456\n",
            encoding="ascii",
        )
        codes = set(self._codes())
        self.assertIn("GIT_LFS_POINTER", codes)
        self.assertNotIn("MALFORMED_HEADER", codes)

    def test_empty_edf_fixture_is_not_reported_as_malformed(self) -> None:
        (self.root / "recording.edf").write_bytes(b"")
        codes = set(self._codes())
        self.assertIn("EMPTY_PLACEHOLDER", codes)
        self.assertNotIn("MALFORMED_HEADER", codes)
        report = scan_dataset(self.root)
        entry = next(item for item in report.coverage if item.path == "recording.edf")
        self.assertEqual("unsupported_manual_review", entry.status)

    def test_participant_key_and_backup_are_visible(self) -> None:
        (self.root / "participant_name_key.xlsx").write_bytes(b"synthetic")
        (self.root / "notes.bak").write_text("old", encoding="utf-8")
        codes = set(self._codes())
        self.assertIn("SUBJECT_KEY_FILE", codes)
        self.assertIn("FORMAT_METADATA_UNREADABLE", codes)
        report = scan_dataset(self.root)
        self.assertNotIn(
            "participant_name_key.xlsx",
            [item.path for item in report.findings if item.code == "UNEXPECTED_FILE"],
        )

    def test_plain_license_file_is_inspected(self) -> None:
        (self.root / "LICENSE").write_text("Public research license\n", encoding="utf-8")
        report = scan_dataset(self.root)
        self.assertIn("LICENSE", report.files_inspected)
        self.assertNotIn("LICENSE", [item.path for item in report.skipped_files])

    def test_xlsx_text_external_links_and_macros_are_visible(self) -> None:
        workbook = self.root / "metadata.xlsx"
        with zipfile.ZipFile(workbook, "w") as document:
            document.writestr("[Content_Types].xml", "<Types />")
            document.writestr("xl/workbook.xml", "<workbook />")
            document.writestr(
                "xl/sharedStrings.xml",
                "<sst><si><t>participant: alice@example.org</t></si></sst>",
            )
            document.writestr(
                "xl/_rels/workbook.xml.rels",
                '<Relationships><Relationship TargetMode="External" '
                'Target="file:///Users/alice/private.xlsx" /></Relationships>',
            )
            document.writestr("xl/vbaProject.bin", b"not-opened")

        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("DIRECT_EMAIL", codes)
        self.assertIn("EXTERNAL_DATA_REFERENCE", codes)
        self.assertIn("OFFICE_MACRO_CONTENT", codes)
        self.assertIn("metadata.xlsx", report.files_inspected)
        coverage = next(item for item in report.coverage if item.path == "metadata.xlsx")
        self.assertEqual("header_or_structure_only", coverage.status)
        rendered = render_json(report)
        self.assertNotIn("alice@example.org", rendered)
        self.assertNotIn("/Users/alice", rendered)

    def test_xlsx_inline_string_is_inspected_without_numeric_cells(self) -> None:
        workbook = self.root / "inline.xlsx"
        with zipfile.ZipFile(workbook, "w") as document:
            document.writestr("[Content_Types].xml", "<Types />")
            document.writestr("xl/workbook.xml", "<workbook />")
            document.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetData><row><c t="inlineStr"><is><t>alice@example.org</t></is></c>'
                '<c><v>123456</v></c></row></sheetData></worksheet>',
            )

        report = scan_dataset(self.root)
        self.assertIn("DIRECT_EMAIL", {item.code for item in report.findings})
        self.assertNotIn("alice@example.org", render_json(report))

    def test_office_relationship_member_name_is_not_reported(self) -> None:
        workbook = self.root / "metadata.xlsx"
        with zipfile.ZipFile(workbook, "w") as document:
            document.writestr("[Content_Types].xml", "<Types />")
            document.writestr("xl/workbook.xml", "<workbook />")
            document.writestr(
                "xl/_rels/alice@example.org.rels",
                '<Relationships><Relationship TargetMode="External" '
                'Target="https://example.org/data" /></Relationships>',
            )

        report = scan_dataset(self.root)
        self.assertIn(
            "EXTERNAL_DATA_REFERENCE",
            {finding.code for finding in report.findings},
        )
        self.assertNotIn("alice@example.org", render_json(report))

    def test_office_metadata_limits_fail_visibly(self) -> None:
        cases = (
            (
                "member-count.docx",
                {"[Content_Types].xml": "<Types />", "word/document.xml": "<p />"},
                "_OFFICE_MAX_MEMBERS",
                1,
            ),
            (
                "member-size.docx",
                {"[Content_Types].xml": "<Types />", "word/document.xml": "<p>text</p>"},
                "_OFFICE_MAX_MEMBER_BYTES",
                5,
            ),
            (
                "total-size.docx",
                {
                    "[Content_Types].xml": "<Types />",
                    "word/document.xml": "<p>first</p>",
                    "word/comments.xml": "<p>second</p>",
                },
                "_OFFICE_MAX_TEXT_BYTES",
                10,
            ),
            (
                "forbidden-xml.docx",
                {
                    "[Content_Types].xml": "<Types />",
                    "word/document.xml": '<!DOCTYPE p [<!ENTITY x "text">]><p>&x;</p>',
                },
                None,
                None,
            ),
        )
        for filename, members, constant, limit in cases:
            with self.subTest(filename=filename):
                path = self.root / filename
                with zipfile.ZipFile(path, "w") as document:
                    for name, value in members.items():
                        document.writestr(name, value)
                context = (
                    patch(f"neurodata_security_audit.readers.{constant}", limit)
                    if constant is not None
                    else nullcontext()
                )
                with context, self.assertRaises(ValueError):
                    inspect_office_metadata(path, filename, "docx")
                path.unlink()

    def test_docx_text_and_unsafe_member_are_visible(self) -> None:
        document_path = self.root / "notes.docx"
        with zipfile.ZipFile(document_path, "w") as document:
            document.writestr("[Content_Types].xml", "<Types />")
            document.writestr(
                "word/document.xml",
                "<document><p>/Users/alice/private/session.txt</p></document>",
            )
            document.writestr("../outside.xml", "<not-opened />")

        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("LOCAL_PATH", codes)
        self.assertIn("OFFICE_MEMBER_PATH_TRAVERSAL", codes)
        self.assertIn("notes.docx", report.files_inspected)
        rendered = render_json(report)
        self.assertNotIn("/Users/alice", rendered)

    def test_invalid_office_package_is_not_treated_as_clean(self) -> None:
        (self.root / "broken.docx").write_bytes(b"not a zip")
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("FORMAT_METADATA_UNREADABLE", codes)
        self.assertNotIn("broken.docx", report.files_inspected)
        coverage = next(item for item in report.coverage if item.path == "broken.docx")
        self.assertEqual("unsupported_manual_review", coverage.status)

    def test_matlab_text_is_scanned_without_loading_numeric_arrays(self) -> None:
        try:
            import numpy as np
            from scipy.io import loadmat, savemat
        except ImportError:
            self.skipTest("scipy is not installed")
        path = self.root / "analysis.mat"
        savemat(
            path,
            {
                "participant_note": "participant: alice@example.org",
                "signal": np.zeros((2, 1000)),
            },
        )

        with patch("scipy.io.loadmat", wraps=loadmat) as mocked_loadmat:
            report = scan_dataset(self.root)
        self.assertEqual(1, mocked_loadmat.call_count)
        self.assertEqual(
            ["participant_note"],
            mocked_loadmat.call_args.kwargs["variable_names"],
        )
        self.assertIn("DIRECT_EMAIL", {finding.code for finding in report.findings})
        self.assertIn("analysis.mat", report.files_inspected)
        coverage = next(item for item in report.coverage if item.path == "analysis.mat")
        self.assertEqual("header_or_structure_only", coverage.status)
        self.assertNotIn("alice@example.org", render_json(report))

    def test_matlab_73_text_and_nested_layout_are_bounded(self) -> None:
        try:
            import h5py
            import numpy as np
        except ImportError:
            self.skipTest("h5py and numpy are not installed")
        path = self.root / "analysis-v73.mat"
        with h5py.File(path, "w") as document:
            text = document.create_dataset(
                "participant_note",
                data=np.array([ord(char) for char in "alice@example.org"], dtype="uint16"),
            )
            # Fixed-width class metadata has a trustworthy pre-read byte size.
            text.attrs["MATLAB_class"] = np.bytes_("char")
            document.create_group("nested")

        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("DIRECT_EMAIL", codes)
        self.assertIn("MATLAB_METADATA_COVERAGE_LIMIT", codes)
        self.assertNotIn("FORMAT_METADATA_UNREADABLE", codes)
        self.assertIn("analysis-v73.mat", report.files_inspected)
        self.assertNotIn("alice@example.org", render_json(report))

    def test_matlab_external_variable_name_is_not_reported(self) -> None:
        try:
            import h5py
        except ImportError:
            self.skipTest("h5py is not installed")
        path = self.root / "external-v73.mat"
        with h5py.File(path, "w") as document:
            document["alice@example.org"] = h5py.ExternalLink("outside.h5", "/data")

        report = scan_dataset(self.root)
        self.assertIn(
            "EXTERNAL_DATA_REFERENCE",
            {finding.code for finding in report.findings},
        )
        self.assertNotIn("alice@example.org", render_json(report))

    def test_matlab_73_text_uses_one_file_level_budget(self) -> None:
        try:
            import h5py
            import numpy as np
        except ImportError:
            self.skipTest("h5py and numpy are not installed")
        path = self.root / "many-text-values.mat"
        values = ("first@example.org", "second@example.org", "third@example.org")
        with h5py.File(path, "w") as document:
            for index, value in enumerate(values):
                text = document.create_dataset(
                    f"note_{index}",
                    data=np.array([ord(char) for char in value], dtype="uint16"),
                )
                text.attrs["MATLAB_class"] = np.bytes_("char")

        for element_limit, variable_limit in ((40, 100), (1000, 2)):
            with self.subTest(
                element_limit=element_limit,
                variable_limit=variable_limit,
            ), patch(
                "neurodata_security_audit.readers._MATLAB_MAX_TEXT_ELEMENTS",
                element_limit,
            ), patch(
                "neurodata_security_audit.readers._MATLAB_MAX_TEXT_VARIABLES",
                variable_limit,
            ):
                findings = inspect_matlab_metadata(path, path.name)
            self.assertEqual(
                2,
                sum(finding.code == "DIRECT_EMAIL" for finding in findings),
            )
            self.assertIn(
                "MATLAB_METADATA_COVERAGE_LIMIT",
                {finding.code for finding in findings},
            )

    def test_matlab_73_fixed_width_string_respects_byte_budget(self) -> None:
        try:
            import h5py
            import numpy as np
        except ImportError:
            self.skipTest("h5py and numpy are not installed")
        path = self.root / "wide-string.mat"
        with h5py.File(path, "w") as document:
            document.create_dataset(
                "note",
                data=np.array([b"alice@example.org"], dtype="S200000"),
            )

        findings = inspect_matlab_metadata(path, path.name)

        self.assertNotIn("DIRECT_EMAIL", {finding.code for finding in findings})
        self.assertIn(
            "MATLAB_METADATA_COVERAGE_LIMIT",
            {finding.code for finding in findings},
        )

    def test_oversized_classic_matlab_text_is_not_loaded(self) -> None:
        try:
            import scipy.io  # noqa: F401
        except ImportError:
            self.skipTest("scipy is not installed")
        path = self.root / "large-text.mat"
        path.write_bytes(b"classic-mat")
        with (
            patch(
                "scipy.io.whosmat",
                return_value=[("huge_text", (100_000_000,), "char")],
            ),
            patch("scipy.io.loadmat") as mocked_loadmat,
        ):
            report = scan_dataset(self.root)

        mocked_loadmat.assert_not_called()
        self.assertIn(
            "MATLAB_METADATA_COVERAGE_LIMIT",
            {finding.code for finding in report.findings},
        )
        self.assertIn("large-text.mat", report.files_inspected)

    def test_missing_matlab_reader_is_visible(self) -> None:
        (self.root / "analysis.mat").write_bytes(b"synthetic")
        with patch(
            "neurodata_security_audit.scanner.inspect_matlab_metadata",
            side_effect=FormatReaderUnavailable("synthetic"),
        ):
            report = scan_dataset(self.root)
        self.assertIn("FORMAT_READER_UNAVAILABLE", {item.code for item in report.findings})
        self.assertNotIn("analysis.mat", report.files_inspected)

    def test_nested_matlab_metadata_has_a_visible_coverage_limit(self) -> None:
        try:
            from scipy.io import savemat
        except ImportError:
            self.skipTest("scipy is not installed")
        savemat(self.root / "nested.mat", {"participant": {"note": "private"}})
        report = scan_dataset(self.root)
        self.assertIn(
            "MATLAB_METADATA_COVERAGE_LIMIT",
            {item.code for item in report.findings},
        )

    def test_development_directory_is_visible_but_not_traversed(self) -> None:
        git_dir = self.root / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text(
            "contact = alice@example.org\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("UNEXPECTED_DIRECTORY", codes)
        self.assertNotIn("DIRECT_EMAIL", codes)
        self.assertIn(".git", [item.path for item in report.skipped_files])

    def test_external_symlink_is_not_followed(self) -> None:
        outside = Path(self.temp_dir.name) / "outside.txt"
        outside.write_text("alice@example.org", encoding="utf-8")
        link = self.root / "external.txt"
        os.symlink(outside, link)
        original_resolve = Path.resolve

        def controlled_resolve(path: Path, *args, **kwargs):
            if path == link:
                raise AssertionError("scanner resolved the symlink target")
            return original_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", controlled_resolve):
            report = scan_dataset(self.root)
        codes = {finding.code for finding in report.findings}
        self.assertIn("EXTERNAL_SYMLINK", codes)
        self.assertNotIn("DIRECT_EMAIL", codes)

    def test_internal_symlink_is_visible_but_not_followed(self) -> None:
        target = self.root / "notes.txt"
        target.write_text("Synthetic dataset\n", encoding="utf-8")
        link = self.root / "linked_notes.txt"
        os.symlink(target.name, link)
        report = scan_dataset(self.root)
        self.assertIn("SYMLINK_REVIEW", {finding.code for finding in report.findings})
        self.assertIn(link.name, [item.path for item in report.skipped_files])

    def test_regular_file_replaced_by_symlink_is_not_opened(self) -> None:
        source = self.root / "notes.txt"
        source.write_text("Synthetic dataset\n", encoding="utf-8")
        outside = Path(self.temp_dir.name) / "outside.txt"
        outside.write_text("Contact: alice@example.org\n", encoding="utf-8")
        from neurodata_security_audit.scanner import _open_regular_file

        opens = 0

        def replace_before_second_open(path: Path, token):
            nonlocal opens
            if path.name == source.name:
                opens += 1
                if opens == 2:
                    source.unlink()
                    source.symlink_to(outside)
            return _open_regular_file(path, token)

        with patch(
            "neurodata_security_audit.scanner._open_regular_file",
            side_effect=replace_before_second_open,
        ):
            report = scan_dataset(self.root)

        codes = {finding.code for finding in report.findings}
        self.assertIn("UNREADABLE_FILE", codes)
        self.assertIn("MANIFEST_RECHECK_FAILED", codes)
        self.assertNotIn("DIRECT_EMAIL", codes)

    def test_identifier_in_symlink_name_is_detected_and_masked(self) -> None:
        known_id = "SITEA-0042"
        target = self.root / "notes.txt"
        target.write_text("Synthetic dataset\n", encoding="utf-8")
        link = self.root / f"{known_id}_notes.txt"
        os.symlink(target.name, link)

        report = scan_dataset(
            self.root,
            ScanPolicy(sensitive_terms=(known_id,)),
        )
        codes = {item.code for item in report.findings}
        self.assertIn("KNOWN_IDENTIFIER", codes)
        self.assertIn("SYMLINK_REVIEW", codes)
        self.assertNotIn(known_id, render_json(report) + render_markdown(report))

    def test_symlink_loop_does_not_stop_scan(self) -> None:
        os.symlink("loop", self.root / "loop")
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        report = scan_dataset(self.root)
        self.assertIn("UNRESOLVED_SYMLINK", {finding.code for finding in report.findings})
        self.assertIn("README", report.files_inspected)

    def test_unreadable_directory_does_not_stop_scan(self) -> None:
        locked = self.root / "locked"
        locked.mkdir()
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        original_iterdir = Path.iterdir

        def controlled_iterdir(path: Path):
            if path.name == locked.name:
                raise PermissionError("synthetic test error")
            return original_iterdir(path)

        with patch.object(Path, "iterdir", controlled_iterdir):
            report = scan_dataset(self.root)
        self.assertIn("UNREADABLE_DIRECTORY", {finding.code for finding in report.findings})
        self.assertIn("README", report.files_inspected)

    def test_unreadable_entry_does_not_stop_scan(self) -> None:
        blocked = self.root / "blocked.txt"
        blocked.write_text("synthetic", encoding="utf-8")
        readme = self.root / "README"
        readme.write_text("Synthetic dataset\n", encoding="utf-8")
        entries = iter(
            [
                ("entry_error", blocked, "blocked.txt"),
                ("file", readme, "README"),
            ]
        )
        with patch("neurodata_security_audit.scanner._walk", return_value=entries):
            report = scan_dataset(self.root)
        self.assertIn("UNREADABLE_ENTRY", {finding.code for finding in report.findings})
        self.assertIn("README", report.files_inspected)
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn(str(blocked), rendered)

    def test_unreadable_file_does_not_stop_scan(self) -> None:
        blocked = self.root / "blocked.txt"
        blocked.write_text("synthetic", encoding="utf-8")
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        from neurodata_security_audit.scanner import _open_regular_file
        blocked_opens = 0

        def controlled_open(path: Path, token):
            nonlocal blocked_opens
            if path.name == blocked.name:
                blocked_opens += 1
            if path.name == blocked.name and blocked_opens == 2:
                raise PermissionError("synthetic test error")
            return _open_regular_file(path, token)

        with patch(
            "neurodata_security_audit.scanner._open_regular_file",
            side_effect=controlled_open,
        ):
            report = scan_dataset(self.root)
        self.assertIn("UNREADABLE_FILE", {finding.code for finding in report.findings})
        self.assertIn("README", report.files_inspected)

    def test_oversized_text_is_reported_and_skipped(self) -> None:
        (self.root / "large.txt").write_text("a" * 20, encoding="utf-8")
        report = scan_dataset(self.root, ScanPolicy(max_text_bytes=10))
        self.assertIn("TEXT_FILE_TOO_LARGE", {finding.code for finding in report.findings})
        self.assertEqual([], report.files_inspected)
        self.assertEqual(["large.txt"], [item.path for item in report.skipped_files])

    def test_output_is_deterministic_and_source_is_unchanged(self) -> None:
        source = self.root / "notes.txt"
        source.write_text("Contact: alice@example.org\n", encoding="utf-8")
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        first = render_json(scan_dataset(self.root))
        second = render_json(scan_dataset(self.root))
        after = hashlib.sha256(source.read_bytes()).hexdigest()
        self.assertEqual(first, second)
        self.assertEqual(before, after)
        self.assertEqual("2", json.loads(first)["schema_version"])

    def test_every_release_entry_has_one_coverage_record(self) -> None:
        data_dir = self.root / "sub-01" / "eeg"
        data_dir.mkdir(parents=True)
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        (data_dir / "recording.eeg").write_bytes(b"synthetic signal")
        (data_dir / "notes.unknown").write_bytes(b"opaque")

        report = scan_dataset(self.root)
        expected = {
            path.relative_to(self.root).as_posix()
            for path in self.root.rglob("*")
        }
        coverage_paths = [item.path for item in report.coverage]
        self.assertEqual(expected, set(coverage_paths))
        self.assertEqual(len(expected), len(coverage_paths))

        status = {item.path: item.status for item in report.coverage}
        self.assertEqual("fully_inspected_metadata", status["README"])
        self.assertEqual("header_or_structure_only", status["sub-01"])
        self.assertEqual("payload_not_opened", status["sub-01/eeg/recording.eeg"])
        self.assertEqual(
            "unsupported_manual_review",
            status["sub-01/eeg/notes.unknown"],
        )

    def test_manifest_hashes_every_regular_file_without_changing_it(self) -> None:
        text = self.root / "README"
        signal = self.root / "recording.eeg"
        text.write_text("Synthetic dataset\n", encoding="utf-8")
        signal.write_bytes(b"\x00\x01synthetic signal")
        before = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (text, signal)
        }

        report = scan_dataset(self.root)

        manifest = {item.path: item for item in report.manifest}
        self.assertEqual({"README", "recording.eeg"}, set(manifest))
        self.assertEqual(before["README"], manifest["README"].sha256)
        self.assertEqual(before["recording.eeg"], manifest["recording.eeg"].sha256)
        self.assertEqual(text.stat().st_size, manifest["README"].size_bytes)
        self.assertEqual(signal.stat().st_size, manifest["recording.eeg"].size_bytes)
        after = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (text, signal)
        }
        self.assertEqual(before, after)

    def test_file_change_between_manifest_passes_is_visible(self) -> None:
        source = self.root / "README"
        source.write_text("Synthetic dataset\n", encoding="utf-8")

        with patch(
            "neurodata_security_audit.scanner._sha256_file",
            side_effect=["0" * 64, "1" * 64],
        ):
            report = scan_dataset(self.root)

        self.assertFalse(report.manifest_recheck_passed)
        self.assertIn(
            "FILE_CHANGED_DURING_SCAN",
            {item.code for item in report.findings},
        )
        entry = next(item for item in report.coverage if item.path == "README")
        self.assertEqual("unsupported_manual_review", entry.status)

    def test_release_tree_change_during_scan_is_visible(self) -> None:
        source = self.root / "README"
        source.write_text("Synthetic dataset\n", encoding="utf-8")
        with patch(
            "neurodata_security_audit.scanner._tree_signature",
            side_effect=[
                {"README": ("file", "")},
                {
                    "README": ("file", ""),
                    "late-file.txt": ("file", ""),
                },
            ],
        ):
            report = scan_dataset(self.root)

        self.assertFalse(report.release_tree_recheck_passed)
        self.assertIn(
            "RELEASE_TREE_CHANGED_DURING_SCAN",
            {item.code for item in report.findings},
        )
        late = next(item for item in report.coverage if item.path == "late-file.txt")
        self.assertEqual("unsupported_manual_review", late.status)

    def test_symlink_target_change_during_scan_is_visible(self) -> None:
        link = self.root / "recording-link"
        os.symlink("first-target", link)
        with patch(
            "neurodata_security_audit.scanner._tree_signature",
            side_effect=[
                {"recording-link": ("symlink", "signature-a")},
                {"recording-link": ("symlink", "signature-b")},
            ],
        ):
            report = scan_dataset(self.root)

        self.assertFalse(report.release_tree_recheck_passed)
        finding = next(
            item
            for item in report.findings
            if item.code == "RELEASE_TREE_CHANGED_DURING_SCAN"
        )
        self.assertEqual("<tree-entry:symlink-target-changed>", finding.evidence)
        rendered = render_json(report) + render_markdown(report)
        self.assertNotIn("first-target", rendered)
        self.assertNotIn("second-target", rendered)

    def test_tree_signature_reads_symlink_target_without_opening_it(self) -> None:
        outside = Path(self.temp_dir.name) / "outside.txt"
        outside.write_text("must not be read", encoding="utf-8")
        link = self.root / "recording-link"
        os.symlink(outside, link)

        with patch.object(
            Path,
            "open",
            side_effect=AssertionError("symlink target must not be opened"),
        ):
            signature = _tree_signature(self.root)

        expected = hashlib.sha256(os.fsencode(str(outside))).hexdigest()
        self.assertEqual(("symlink", expected), signature[link.name])

    def test_ignored_directory_descendants_are_inventoried_but_not_parsed(self) -> None:
        ignored = self.root / ".git"
        nested = ignored / "objects"
        nested.mkdir(parents=True)
        secret = "ghp_" + "A" * 32
        payload = nested / "private.txt"
        payload.write_text(secret, encoding="utf-8")

        report = scan_dataset(self.root)

        coverage = {item.path: item.status for item in report.coverage}
        self.assertEqual("not_traversed", coverage[".git"])
        self.assertEqual("not_traversed", coverage[".git/objects"])
        self.assertEqual("not_traversed", coverage[".git/objects/private.txt"])
        self.assertIn(
            ".git/objects/private.txt",
            {item.path for item in report.manifest},
        )
        self.assertNotIn("POSSIBLE_CREDENTIAL", {item.code for item in report.findings})
        self.assertNotIn(secret, render_json(report) + render_markdown(report))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO fixture requires os.mkfifo")
    def test_special_filesystem_entry_is_accounted_for_without_opening_it(self) -> None:
        fifo = self.root / "acquisition.pipe"
        os.mkfifo(fifo)

        report = scan_dataset(self.root)

        entry = next(item for item in report.coverage if item.path == fifo.name)
        self.assertEqual("other", entry.entry_type)
        self.assertEqual("unsupported_manual_review", entry.status)
        self.assertIn(
            "SPECIAL_FILESYSTEM_ENTRY",
            {item.code for item in report.findings},
        )
        self.assertNotIn(fifo.name, {item.path for item in report.manifest})

    def test_release_filename_collisions_are_visible(self) -> None:
        manifest = [
            ManifestEntry("sub-01/eeg/data.edf", 1, "0" * 64),
            ManifestEntry("sub-02/eeg/data.edf", 1, "1" * 64),
            ManifestEntry("sub-03/eeg/Data.EDF", 1, "2" * 64),
            ManifestEntry("Sub-04/eeg/file.txt", 1, "3" * 64),
            ManifestEntry("sub-04/eeg/file.txt", 1, "4" * 64),
            ManifestEntry("sub-05/notes.txt", 1, "5" * 64),
            ManifestEntry("sub-06/notes.txt", 1, "6" * 64),
        ]

        codes = {
            item.code for item in _release_collision_findings(manifest)
        }

        self.assertTrue(
            {
                "CASE_COLLIDING_RELEASE_PATH",
                "DUPLICATE_BASENAME",
                "CASE_COLLIDING_BASENAME",
            }
            <= codes
        )

    def test_scan_does_not_open_network_connections(self) -> None:
        (self.root / "dataset_description.json").write_text(
            '{"Name": "Synthetic EEG", "BIDSVersion": "1.10.1"}\n',
            encoding="utf-8",
        )
        with patch.object(socket, "socket", side_effect=AssertionError("network access")):
            report = scan_dataset(self.root)
        self.assertEqual(["dataset_description.json"], report.files_inspected)

    def test_markdown_report_escapes_filename_markup(self) -> None:
        filename = "notes|<script>.txt"
        (self.root / filename).write_text("Contact: alice@example.org\n", encoding="utf-8")
        rendered = render_markdown(scan_dataset(self.root))
        self.assertNotIn("<script>", rendered)
        self.assertIn("notes\\|&lt;script&gt;.txt", rendered)

    def test_markdown_report_explains_what_to_check(self) -> None:
        (self.root / "notes.txt").write_text(
            "Contact: alice@example.org\n",
            encoding="utf-8",
        )
        rendered = render_markdown(scan_dataset(self.root))
        self.assertIn("| What to check |", rendered)
        self.assertIn(
            "Confirm this email is intentionally public; otherwise remove it.",
            rendered,
        )

    def test_html_report_is_deterministic_and_self_contained(self) -> None:
        (self.root / "notes.txt").write_text(
            "Contact: alice@example.org\n",
            encoding="utf-8",
        )
        report = scan_dataset(self.root)

        first = render_html(report)
        second = render_html(report)

        self.assertEqual(first, second)
        self.assertTrue(first.startswith("<!doctype html>"))
        self.assertIn("<title>NeuroData release security audit</title>", first)
        self.assertIn("DIRECT_EMAIL", first)
        self.assertNotIn("alice@example.org", first)
        self.assertNotIn("<script", first.lower())
        self.assertNotIn("https://", first)

    def test_html_report_can_show_a_study_case_label(self) -> None:
        rendered = render_html(
            ScanReport(scanner_version="test"),
            report_label="Report C",
        )

        self.assertIn(
            "<title>NeuroData release security audit — Report C</title>",
            rendered,
        )
        self.assertIn(
            "<h1>NeuroData release security audit — Report C</h1>",
            rendered,
        )
        self.assertIn("This is a separate audit case in the study.", rendered)

    def test_findings_with_the_same_location_have_a_total_order(self) -> None:
        common = {
            "code": "MISSING_DATA_REFERENCE",
            "severity": "review",
            "path": "sub-01/fmap/image.json",
            "location": "JSON field IntendedFor",
            "message": "Check the reference.",
        }
        shorter = Finding(evidence="<redacted:file-reference,length=8>", **common)
        longer = Finding(evidence="<redacted:file-reference,length=12>", **common)

        forward = ScanReport(
            scanner_version="test",
            findings=[shorter, longer],
        ).to_dict()["findings"]
        reverse = ScanReport(
            scanner_version="test",
            findings=[longer, shorter],
        ).to_dict()["findings"]

        self.assertEqual(forward, reverse)

    def test_html_report_escapes_untrusted_markup(self) -> None:
        filename = 'notes"><img src=x onerror=alert(1)>.txt'
        (self.root / filename).write_text(
            "Contact: alice@example.org\n",
            encoding="utf-8",
        )

        rendered = render_html(scan_dataset(self.root))

        self.assertNotIn("<img src=x onerror=alert(1)>", rendered)
        self.assertIn(
            "notes&quot;&gt;&lt;img src=x onerror=alert(1)&gt;.txt",
            rendered,
        )

    def test_html_report_warns_that_unrecognized_filename_text_can_remain(self) -> None:
        filename = "family-reference-green-owl.txt"
        (self.root / filename).write_text("release note\n", encoding="utf-8")

        rendered = render_html(scan_dataset(self.root))

        self.assertIn(filename, rendered)
        self.assertIn("Keep this report private.", rendered)
        self.assertIn(
            "unrecognized identifying text may remain in\n  relative paths or locations",
            rendered,
        )
        self.assertIn("before sharing or publishing it", rendered)

    def test_html_report_puts_high_findings_first_with_safe_fix_steps(self) -> None:
        (self.root / "notes.txt").write_text(
            "Participant: private.person@example.org\n",
            encoding="utf-8",
        )

        rendered = render_html(scan_dataset(self.root))

        self.assertIn('href="#what-to-do"', rendered)
        self.assertIn('<section id="what-to-do">', rendered)
        self.assertIn("Do not release this copy yet.", rendered)
        self.assertIn("<th>File</th>", rendered)
        self.assertIn("<th>Field or location</th>", rendered)
        self.assertIn("Work on a private copy", rendered)
        self.assertIn("The audit never deletes", rendered)
        self.assertIn('<section id="coverage-gaps">', rendered)
        self.assertNotIn("private.person@example.org", rendered)

    def test_markdown_report_has_a_human_remediation_checklist(self) -> None:
        (self.root / "notes.txt").write_text(
            "Participant: private.person@example.org\n",
            encoding="utf-8",
        )

        rendered = render_markdown(scan_dataset(self.root))

        self.assertIn("## What to do next", rendered)
        self.assertIn("**Do not release this copy yet.**", rendered)
        self.assertIn("| Priority | File | Field or location | What to do |", rendered)
        self.assertIn("After each correction:", rendered)
        self.assertIn("## Places needing manual review", rendered)
        self.assertIn("Files and folders accounted for:", rendered)
        self.assertIn(
            "The accounted total includes files, folders, symlinks and "
            "unsupported filesystem entries. The manifest contains regular "
            "files only.",
            rendered,
        )
        self.assertNotIn("private.person@example.org", rendered)

    def test_review_only_report_asks_for_a_curator_decision(self) -> None:
        report = ScanReport(
            scanner_version="test",
            findings=[
                Finding(
                    code="FREE_TEXT_METADATA",
                    severity="review",
                    path="sub-01/eeg/sub-01_task-rest_eeg.set",
                    location="EEGLAB field comments",
                    evidence="<redacted:free-text,length=14>",
                    message="Review free text before release.",
                )
            ],
        )

        rendered = render_html(report)

        self.assertIn("Review before release.", rendered)
        self.assertIn("need a curator decision", rendered)
        self.assertIn("sub-01/eeg/sub-01_task-rest_eeg.set", rendered)
        self.assertIn("EEGLAB field comments", rendered)
        self.assertIn("HOLD — curator review required", rendered)
        self.assertIn(
            "The dataset stayed unchanged during this scan — not release clearance",
            rendered,
        )

    def test_clean_html_report_keeps_coverage_limits_visible(self) -> None:
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        (self.root / "recording.eeg").write_bytes(b"\x00")

        rendered = render_html(scan_dataset(self.root))

        self.assertIn("No high or review findings in the", rendered)
        self.assertIn("This is not proof of anonymity.", rendered)
        self.assertIn("No immediate remediation tasks.", rendered)
        self.assertIn(
            "No listed file needs correction — release still unconfirmed",
            rendered,
        )
        self.assertIn(
            "The dataset stayed unchanged during this scan — not proof of anonymity",
            rendered,
        )
        self.assertIn(
            "Yes — for the next review step, with the stated coverage and format "
            "limits.",
            rendered,
        )
        self.assertIn("Skipped: 1", rendered)
        self.assertIn("Full metadata: 1", rendered)

    def test_html_report_starts_with_a_plain_release_decision(self) -> None:
        high = Finding(
            code="DIRECT_EMAIL",
            severity="high",
            path="notes.txt",
            location="line 1",
            evidence="<redacted:email,length=18>",
            message="Remove this email.",
        )
        review = Finding(
            code="FREE_TEXT_METADATA",
            severity="review",
            path="recording.set",
            location="comments",
            evidence="<redacted:free-text,length=12>",
            message="Review this field.",
        )
        coverage = CoverageEntry(
            path="recording.xyz",
            entry_type="file",
            status="unsupported_manual_review",
            reason="No supported metadata reader.",
        )
        cases = (
            (
                "integrity",
                ScanReport(
                    scanner_version="test",
                    manifest_recheck_passed=False,
                ),
                "No.",
                "The dataset changed while it was being checked",
                "Do not use this report for a release decision.",
            ),
            (
                "high",
                ScanReport(scanner_version="test", findings=[high]),
                "No.",
                "1 high-priority issue must be fixed first.",
                "fix the issue on a private copy",
            ),
            (
                "review",
                ScanReport(scanner_version="test", findings=[review]),
                "Not yet.",
                "1 review item remains. A curator must classify each as expected",
                "Review every item, record the decision",
            ),
            (
                "coverage",
                ScanReport(scanner_version="test", coverage=[coverage]),
                "Not yet.",
                "1 listed entry was not fully checked by the scanner.",
                "Open Files needing manual review",
            ),
            (
                "clean",
                self._clean_report(),
                "Not confirmed yet.",
                "found no blocker, but the coverage and format limits",
                "This report is not approval to share.",
            ),
        )

        for name, report, answer, reason, next_step in cases:
            with self.subTest(name=name):
                rendered = render_html(report)
                self.assertIn("Can this dataset be\n      shared now?", rendered)
                self.assertIn(f'<div class="share-answer">{answer}</div>', rendered)
                self.assertIn(reason, rendered)
                self.assertIn(next_step, rendered)
                self.assertIn('aria-labelledby="share-decision-title"', rendered)

    def test_html_report_separates_finding_list_from_release_clearance(self) -> None:
        stable = render_html(self._clean_report())
        unstable = render_html(
            ScanReport(
                scanner_version="test",
                release_tree_recheck_passed=False,
            )
        )

        question = "Can this finding list be used for the next review step?"
        self.assertIn(question, stable)
        self.assertIn(
            "Yes — for the next review step, with the stated coverage and format "
            "limits.",
            stable,
        )
        self.assertIn("This is not permission to share the dataset.", stable)
        self.assertIn(question, unstable)
        self.assertIn(
            "No. This finding list is provisional until a new scan passes both "
            "integrity checks.",
            unstable,
        )
        self.assertIn(
            "Do not use this report for a release decision.",
            unstable,
        )

    def test_html_report_has_no_trailing_whitespace(self) -> None:
        rendered = render_html(ScanReport(scanner_version="test"))

        for line in rendered.splitlines():
            self.assertEqual(line, line.rstrip())

    def test_zero_findings_with_coverage_gap_stays_on_hold(self) -> None:
        report = ScanReport(
            scanner_version="test",
            coverage=[
                CoverageEntry(
                    path="sub-01/unknown.bin",
                    entry_type="file",
                    status="unsupported_manual_review",
                    reason="No supported metadata reader.",
                )
            ],
        )

        rendered = render_html(report)
        markdown = render_markdown(report)

        for report_text in (rendered, markdown):
            self.assertIn(
                "No automated findings, but release remains on hold.",
                report_text,
            )
            self.assertIn("1 unsupported or untraversed entry", report_text)
            self.assertNotIn("No immediate remediation tasks.", report_text)
            self.assertNotIn(
                "No high or review findings in the areas checked.",
                report_text,
            )
        self.assertIn('href="#coverage-gaps"', rendered)
        self.assertIn("HOLD — manually review 1 listed entry", rendered)
        self.assertNotIn("not counted as inspected", rendered)
        self.assertIn("Skipped: 1", rendered)

    def test_integrity_failure_overrides_all_remediation_states(self) -> None:
        cases = (
            ("manifest", False, True, []),
            ("tree", True, False, []),
            ("both", False, False, []),
            (
                "with-findings",
                False,
                True,
                [
                    Finding(
                        code="DIRECT_EMAIL",
                        severity="high",
                        path="notes.txt",
                        location="line 1",
                        evidence="<redacted:email,length=18>",
                        message="Remove this email.",
                    )
                ],
            ),
        )
        for name, manifest_passed, tree_passed, findings in cases:
            with self.subTest(name=name):
                report = ScanReport(
                    scanner_version="test",
                    findings=findings,
                    manifest_recheck_passed=manifest_passed,
                    release_tree_recheck_passed=tree_passed,
                )

                html = render_html(report)
                markdown = render_markdown(report)

                for rendered in (html, markdown):
                    self.assertIn(
                        "Do not release or rely on this report yet.",
                        rendered,
                    )
                    self.assertIn("before using the individual findings", rendered)
                    self.assertIn("only after both integrity checks pass", rendered)
                    self.assertNotIn("No immediate remediation tasks", rendered)
                self.assertIn("Resolve integrity failure", html)
                self.assertIn("STOP — scan integrity failed", html)
                self.assertIn("<h2>Provisional findings</h2>", html)
                self.assertIn(
                    "Do not act on individual findings",
                    html,
                )
                self.assertNotIn('<div class="label">Findings</div>', html)
                self.assertNotIn("<h2>Findings by severity</h2>", html)

    def test_html_summary_links_to_explanations_and_hides_empty_reference_card(
        self,
    ) -> None:
        report = ScanReport(
            scanner_version="test",
            files_inspected=["README"],
            coverage=[
                CoverageEntry(
                    path="README",
                    entry_type="file",
                    status="fully_inspected_metadata",
                    reason="Text inspected.",
                )
            ],
        )

        rendered = render_html(report)

        self.assertIn('href="#inventory"', rendered)
        self.assertIn('href="#all-findings"', rendered)
        self.assertIn('href="#coverage"', rendered)
        self.assertIn("Full metadata: 1", rendered)
        self.assertNotIn("Cross-file references checked", rendered)
        self.assertNotIn("Valid cross-file references", rendered)
        self.assertIn("1 / 1", rendered)
        self.assertIn(
            "Coverage categories are mutually exclusive and use the same",
            rendered,
        )

    def test_html_reference_card_states_valid_and_checked_counts(self) -> None:
        report = ScanReport(
            scanner_version="test",
            references=[
                ReferenceEntry(
                    source_path="sub-01/eeg/header.vhdr",
                    location="DataFile",
                    target="signal.eeg",
                    status="valid_internal",
                    reason="Internal file exists.",
                ),
                ReferenceEntry(
                    source_path="sub-01/eeg/header.vhdr",
                    location="MarkerFile",
                    target="events.vmrk",
                    status="missing",
                    reason="Target is missing.",
                ),
            ],
        )

        rendered = render_html(report)

        self.assertIn("Valid cross-file references", rendered)
        self.assertIn("1 valid of 2 checked", rendered)
        self.assertNotIn("Cross-file references checked", rendered)

    def test_html_bars_use_one_denominator_for_mixed_counts(self) -> None:
        report = ScanReport(
            scanner_version="test",
            coverage=[
                CoverageEntry(
                    path="README",
                    entry_type="file",
                    status="fully_inspected_metadata",
                    reason="Text inspected.",
                ),
                CoverageEntry(
                    path="sub-01",
                    entry_type="directory",
                    status="header_or_structure_only",
                    reason="Directory inspected.",
                ),
                CoverageEntry(
                    path="sub-01/eeg",
                    entry_type="directory",
                    status="header_or_structure_only",
                    reason="Directory inspected.",
                ),
            ],
        )

        rendered = render_html(report)

        self.assertIn('style="width:33.333%"', rendered)
        self.assertIn('style="width:66.667%"', rendered)
        self.assertIn('<span class="count">1 / 3</span>', rendered)
        self.assertIn('<span class="count">2 / 3</span>', rendered)

    def test_html_decision_sentences_have_visible_spaces(self) -> None:
        high = Finding(
            code="DIRECT_EMAIL",
            severity="high",
            path="notes.txt",
            location="line 1",
            evidence="<redacted:email,length=18>",
            message="Remove this email.",
        )
        review = Finding(
            code="FREE_TEXT_METADATA",
            severity="review",
            path="recording.set",
            location="EEGLAB field comments",
            evidence="<redacted:free-text,length=12>",
            message="Review this field.",
        )
        cases = (
            (
                "integrity",
                ScanReport(
                    scanner_version="test",
                    manifest_recheck_passed=False,
                ),
                "report yet. The release",
            ),
            (
                "high",
                ScanReport(scanner_version="test", findings=[high]),
                "copy yet. Resolve",
            ),
            (
                "review",
                ScanReport(scanner_version="test", findings=[review]),
                "release. The scanner",
            ),
            (
                "clean",
                self._clean_report(),
                "areas checked. This is",
            ),
        )

        for name, report, expected in cases:
            with self.subTest(name=name):
                parser = _VisibleTextParser()
                parser.feed(render_html(report))
                self.assertIn(expected, parser.text())

    def test_cli_writes_reports_and_returns_finding_status(self) -> None:
        (self.root / "notes.txt").write_text("Contact: alice@example.org\n", encoding="utf-8")
        output = Path(self.temp_dir.name) / "reports"
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(
                [
                    "scan",
                    str(self.root),
                    "--json",
                    str(output / "audit.json"),
                    "--markdown",
                    str(output / "audit.md"),
                    "--html",
                    str(output / "audit.html"),
                ]
            )
        self.assertEqual(1, code)
        output_text = stdout.getvalue()
        self.assertIn("RELEASE STATE: HOLD", output_text)
        self.assertIn(f"report={output / 'audit.html'}", output_text)
        self.assertTrue((output / "audit.json").is_file())
        self.assertTrue((output / "audit.md").is_file())
        html = (output / "audit.html").read_text(encoding="utf-8")
        self.assertIn("<!doctype html>", html)
        self.assertNotIn("alice@example.org", html)

    def test_short_headers_are_skipped_not_bounded(self) -> None:
        from neurodata_security_audit.models import inspection_counts
        _write_edf(self.root / "control.edf", "X", "", "")
        (self.root / "short.edf").write_bytes(b"x")
        (self.root / "short.bdf").write_bytes(b"x" * 255)
        data = scan_dataset(self.root).to_dict()
        self.assertEqual(inspection_counts(data), dict(full=0, bounded=1, partial=0, skipped=2))
        self.assertEqual(data["summary"]["unsupported_manual_review"], 2)

    def test_masked_paths_do_not_merge_reader_activity(self) -> None:
        from neurodata_security_audit.scanner import _redact_report_paths
        from neurodata_security_audit.detectors import KnownTermMatcher
        from neurodata_security_audit.models import inspection_counts, SkippedFile
        good, bad = "Alice.json", "ALICE.json"
        report = ScanReport(scanner_version="test", files_inspected=[good, bad],
                            skipped_files=[SkippedFile(bad, "Malformed")],
                            coverage=[CoverageEntry(good, "file", "fully_inspected_metadata", "OK"),
                                      CoverageEntry(bad, "file", "unsupported_manual_review", "Malformed")])
        masked = _redact_report_paths(report, KnownTermMatcher(("Alice",)))
        self.assertNotIn("alice", render_json(masked).lower())
        self.assertEqual(inspection_counts(masked.to_dict()), dict(full=1, bounded=0, partial=1, skipped=0))

    def test_independent_coverage_matrix(self) -> None:
        # Literal expectations: full, bounded, partial, skipped. Do not derive
        # these from the report's overlapping schema-2 activity lists.
        from neurodata_security_audit.models import inspection_counts
        cases = [
            ({}, "no_data", (0, 0, 0, 0)),
            ({"nested/": ""}, "no_data", (0, 0, 0, 0)),
            ({"nested/a.eeg": "signal"}, "insufficient_coverage", (0, 0, 0, 1)),
            ({"a.xyz": "unknown"}, "coverage_gaps", (0, 0, 0, 1)),
            ({"a.json": "{}", "x.eeg": "signal"}, "clear", (1, 0, 0, 1)),
            ({"a.json": "{", "b.json": "{}"}, "review_findings", (1, 0, 1, 0)),
            ({"a.json": '{"email":"probe@example.org"', "x.eeg": "signal"},
             "high_findings", (0, 0, 1, 1)),
            ({"a.edf": ""}, "coverage_gaps", (0, 0, 0, 1)),
            ({"a.set": "version https://git-lfs.github.com/spec/v1\n"},
             "coverage_gaps", (0, 0, 0, 1)),
        ]
        for i, (files, state, expected) in enumerate(cases):
            with self.subTest(case=i):
                root = self.root / str(i)
                root.mkdir()
                for name, value in files.items():
                    path = root / name
                    if name.endswith("/"):
                        path.mkdir()
                    else:
                        path.parent.mkdir(exist_ok=True)
                        path.write_text(value, encoding="utf-8")
                report = scan_dataset(root)
                data = report.to_dict()
                self.assertEqual(classify_release(data["summary"])[0], state)
                counts = inspection_counts(data)
                self.assertEqual(tuple(counts[k] for k in ("full", "bounded", "partial", "skipped")), expected)
                for render in (render_json, render_markdown, render_html):
                    self.assertNotIn("probe@example.org", render(report))

    def test_partial_text_is_not_counted_twice_in_views(self) -> None:
        (self.root / "bad.json").write_text('{"field":', encoding="utf-8")
        report = scan_dataset(self.root)
        for text in (render_html(report), render_markdown(report)):
            self.assertIn("Full metadata: 0", text)
            self.assertIn("Partial: 1", text)
            self.assertIn("Skipped: 0", text)
            self.assertNotIn("not counted as inspected", text)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["scan", str(self.root)]), 0)
        self.assertIn("inspected=0 partial=1 skipped=0", stdout.getvalue())

    def test_cli_holds_without_changing_exit_codes(self) -> None:
        for name, label in [("", "NO DATA"), ("signal.eeg", "INSUFFICIENT COVERAGE"),
                            ("unknown.xyz", "manual review"), ("bad.json", "curator review")]:
            with self.subTest(name=name):
                if name:
                    (self.root / name).write_bytes(b"synthetic")
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    self.assertEqual(main(["scan", str(self.root)]), 0)
                self.assertIn("RELEASE STATE: HOLD", stdout.getvalue())
                self.assertIn(label, stdout.getvalue())

    def test_cli_clean_scan_still_requires_release_decision(self) -> None:
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        stdout = io.StringIO()

        with redirect_stdout(stdout):
            code = main(["scan", str(self.root)])

        self.assertEqual(0, code)
        self.assertIn("RELEASE STATE: NOT APPROVED", stdout.getvalue())

    def test_cli_scan_help_explains_reports_and_exit_status(self) -> None:
        stdout = io.StringIO()

        with redirect_stdout(stdout), self.assertRaises(SystemExit) as raised:
            main(["scan", "--help"])

        self.assertEqual(0, raised.exception.code)
        rendered = " ".join(stdout.getvalue().split())
        self.assertIn("new files outside DATASET", rendered)
        self.assertIn("0 = no high finding", rendered)
        self.assertIn("1 = high finding and HOLD", rendered)
        self.assertIn("2 = scan, integrity, or report-write failure", rendered)

    def test_cli_scan_error_does_not_repeat_private_path(self) -> None:
        private_path = Path(self.temp_dir.name) / "private-user" / "missing-dataset"
        stderr = io.StringIO()

        with redirect_stderr(stderr):
            code = main(["scan", str(private_path)])

        rendered = stderr.getvalue()
        self.assertEqual(2, code)
        self.assertIn("scan failed (FileNotFoundError)", rendered)
        self.assertNotIn(str(private_path), rendered)

    def test_cli_release_state_is_safe_on_ascii_stdout(self) -> None:
        (self.root / "notes.txt").write_text(
            "Contact: alice@example.org\n",
            encoding="utf-8",
        )
        output = Path(self.temp_dir.name) / "r\N{LATIN SMALL LETTER E WITH ACUTE}port.json"
        raw_stdout = io.BytesIO()
        ascii_stdout = io.TextIOWrapper(raw_stdout, encoding="ascii")

        with redirect_stdout(ascii_stdout):
            code = main(["scan", str(self.root), "--json", str(output)])
        ascii_stdout.flush()
        rendered = raw_stdout.getvalue().decode("ascii")

        self.assertEqual(1, code)
        self.assertTrue(output.is_file())
        self.assertIn("RELEASE STATE: HOLD -", rendered)
        self.assertIn("r\\xe9port.json", rendered)

    def test_cli_repeats_paths_without_expanding_local_context(self) -> None:
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        stdout = io.StringIO()

        with (
            patch("neurodata_security_audit.cli.write_texts_new"),
            redirect_stdout(stdout),
        ):
            code = main(
                [
                    "scan",
                    str(self.root),
                    "--json",
                    "reports/audit.json",
                    "--markdown",
                    "~/private-audit.md",
                ]
            )

        rendered = stdout.getvalue()
        self.assertEqual(0, code)
        self.assertIn("report=reports/audit.json", rendered)
        self.assertIn("report=~/private-audit.md", rendered)
        self.assertNotIn(str(Path.home()), rendered)

    def test_html_explains_findings_and_coverage_terms(self) -> None:
        rendered = render_html(ScanReport(scanner_version="test"))

        self.assertIn("How to read this report:", rendered)
        self.assertIn("high = resolve before release", rendered)
        self.assertIn("coverage gap = the scanner did not fully inspect", rendered)

    def test_cli_handles_report_write_error(self) -> None:
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        stderr = io.StringIO()
        with (
            patch(
                "neurodata_security_audit.cli.write_texts_new",
                side_effect=PermissionError("synthetic"),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(stderr),
        ):
            code = main(["scan", str(self.root), "--json", "audit.json"])
        self.assertEqual(2, code)
        self.assertIn("could not write report (PermissionError)", stderr.getvalue())

    def test_cli_refuses_existing_report_before_publishing_other_outputs(self) -> None:
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        output = Path(self.temp_dir.name) / "reports"
        output.mkdir()
        existing = output / "audit.json"
        existing.write_text("keep\n", encoding="utf-8")
        markdown = output / "audit.md"

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = main(
                [
                    "scan",
                    str(self.root),
                    "--json",
                    str(existing),
                    "--markdown",
                    str(markdown),
                ]
            )

        self.assertEqual(2, code)
        self.assertEqual("keep\n", existing.read_text(encoding="utf-8"))
        self.assertFalse(markdown.exists())

    def test_cli_refuses_symlink_report_destination(self) -> None:
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        output = Path(self.temp_dir.name) / "report.json"
        outside = Path(self.temp_dir.name) / "outside.json"
        outside.write_text("keep\n", encoding="utf-8")
        output.symlink_to(outside)

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = main(["scan", str(self.root), "--json", str(output)])

        self.assertEqual(2, code)
        self.assertTrue(output.is_symlink())
        self.assertEqual("keep\n", outside.read_text(encoding="utf-8"))

    def test_cli_rejects_duplicate_report_destinations(self) -> None:
        (self.root / "README").write_text("Synthetic dataset\n", encoding="utf-8")
        output = Path(self.temp_dir.name) / "audit.txt"

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = main(
                [
                    "scan",
                    str(self.root),
                    "--json",
                    str(output),
                    "--markdown",
                    str(output),
                ]
            )

        self.assertEqual(2, code)
        self.assertFalse(output.exists())

    def test_cli_returns_error_when_integrity_recheck_fails(self) -> None:
        report = ScanReport(
            scanner_version="test",
            release_tree_recheck_passed=False,
        )
        stdout = io.StringIO()
        with (
            patch(
                "neurodata_security_audit.cli.scan_dataset",
                return_value=report,
            ),
            redirect_stdout(stdout),
        ):
            code = main(["scan", str(self.root)])

        self.assertEqual(2, code)
        self.assertIn("integrity=failed", stdout.getvalue())

    def test_cli_rejects_report_inside_dataset(self) -> None:
        report_path = self.root / "audit.json"
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(["scan", str(self.root), "--json", str(report_path)])
        self.assertEqual(2, code)
        self.assertFalse(report_path.exists())
        self.assertIn("Report paths must be outside", stderr.getvalue())

    def test_cli_rejects_html_report_inside_dataset(self) -> None:
        report_path = self.root / "audit.html"
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(["scan", str(self.root), "--html", str(report_path)])
        self.assertEqual(2, code)
        self.assertFalse(report_path.exists())
        self.assertIn("Report paths must be outside", stderr.getvalue())

    def test_cli_rejects_sensitive_terms_inside_dataset(self) -> None:
        term_file = self.root / "private_terms.txt"
        term_file.write_text("Jane Doe\n", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(
                [
                    "scan",
                    str(self.root),
                    "--sensitive-terms",
                    str(term_file),
                ]
            )
        self.assertEqual(2, code)
        self.assertIn("sensitive term file must be outside", stderr.getvalue())

    def test_cli_reads_private_term_file(self) -> None:
        known_name = "Jane Doe"
        (self.root / "notes.txt").write_text(known_name, encoding="utf-8")
        term_file = Path(self.temp_dir.name) / "private_terms.txt"
        term_file.write_text(f"# one value per line\n{known_name}\n", encoding="utf-8")
        report_path = Path(self.temp_dir.name) / "audit.json"
        with redirect_stdout(io.StringIO()):
            code = main(
                [
                    "scan",
                    str(self.root),
                    "--sensitive-terms",
                    str(term_file),
                    "--json",
                    str(report_path),
                ]
            )
        self.assertEqual(1, code)
        rendered = report_path.read_text(encoding="utf-8")
        self.assertIn("KNOWN_IDENTIFIER", rendered)
        self.assertNotIn(known_name, rendered)


if __name__ == "__main__":
    unittest.main()
