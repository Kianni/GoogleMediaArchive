import gzip
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import export
import verify


class VerificationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.metadata = self.root / "metadata"
        self.reports = self.root / "reports"
        self.target = self.root / "target"
        for path in (self.source, self.metadata, self.reports, self.target):
            path.mkdir()
        self.volume = {
            "root": str(self.target), "label": "foto_arch", "filesystem": "exFAT",
            "serial": "1234ABCD", "cluster_bytes": 4096, "free_bytes": 10**8,
            "total_bytes": 2 * 10**8, "max_component": 255,
        }

    def info(self, _):
        return dict(self.volume)

    def fixture(self, count=3):
        rows = []
        for index in range(count):
            data = f"media-{index}".encode()
            digest = hashlib.sha256(data).hexdigest()
            candidate = {
                "source": "google_photo_taken", "value": "2024-02-03T04:05:06+00:00",
                "precision": "timestamp",
            }
            rows.append({
                "sha256": digest, "bytes": len(data),
                "copies": [{"archive": "takeout.zip", "path": f"photo-{index}.jpg", "index": index}],
                "candidates": [candidate], "selected": 0, "status": "selected", "conflicts": [],
            })
        (self.metadata / "media.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        (self.metadata / "summary.json").write_text(json.dumps({
            "preliminary": False, "unique_files": len(rows),
            "unique_bytes": sum(row["bytes"] for row in rows),
        }), encoding="utf-8")
        from zipfile import ZipFile
        with ZipFile(self.source / "takeout.zip", "w") as archive:
            for index in range(count):
                archive.writestr(f"photo-{index}.jpg", f"media-{index}".encode())
        plan, _ = export.create_plan(
            self.source, self.metadata, self.reports, self.target, info_reader=self.info)
        header, records, catalog = export.read_plan(plan)
        archive_root = self.target / header["archive_directory"]
        for index, record in enumerate(records):
            path = archive_root.joinpath(*record["destination"].split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"media-{index}".encode())
        (archive_root / header["catalog_file"]).write_bytes(catalog.read_bytes())
        return plan, header, records, archive_root

    @staticmethod
    def exact_time(_, timestamp_ns):
        value = verify.filetime_value(timestamp_ns)
        return value, value

    def test_success_is_complete_and_does_not_modify_target(self):
        plan, _, records, archive_root = self.fixture()
        before = {
            path.relative_to(archive_root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in archive_root.rglob("*") if path.is_file()
        }
        time_reader = lambda path: self.exact_time(path, records[0]["timestamp_ns"])
        report, report_path = verify.verify_archive(
            plan, self.target, self.reports, info_reader=self.info, time_reader=time_reader)
        after = {
            path.relative_to(archive_root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in archive_root.rglob("*") if path.is_file()
        }
        self.assertEqual(report["status"], "success")
        self.assertEqual(report["hashes_checked"], 3)
        self.assertTrue(report["catalog"]["complete"])
        self.assertEqual(before, after)
        self.assertTrue(report_path.is_file())

    def test_detects_missing_extra_temporary_content_and_mismatches(self):
        plan, _, records, archive_root = self.fixture(4)
        paths = [archive_root.joinpath(*row["destination"].split("/")) for row in records]
        paths[0].unlink()
        paths[1].write_bytes(b"MEDIA-1")
        paths[2].write_bytes(b"wrong-size")
        (archive_root / "extra.bin").write_bytes(b"extra")
        (archive_root / ".copy.partial").write_bytes(b"partial")

        def wrong_time(path):
            record = records[paths.index(path)]
            expected = verify.filetime_value(record["timestamp_ns"])
            return expected, expected + verify.MODIFICATION_TOLERANCE_100NS + 1

        report, _ = verify.verify_archive(
            plan, self.target, info_reader=self.info, time_reader=wrong_time)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(len(report["missing_files"]), 1)
        self.assertEqual(len(report["extra_files"]), 2)
        self.assertEqual(len(report["temporary_files"]), 1)
        self.assertEqual(len(report["size_mismatches"]), 1)
        self.assertEqual(len(report["hash_mismatches"]), 2)
        self.assertEqual(len(report["timestamp_mismatches"]), 3)

    def test_detects_complete_gzip_catalogue_with_missing_row(self):
        plan, header, records, archive_root = self.fixture()
        catalog_path = archive_root / header["catalog_file"]
        with gzip.open(catalog_path, "rt", encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream]
        catalog_path.write_bytes(gzip.compress(
            ("\n".join(verify.canonical(row) for row in rows[:-1]) + "\n").encode("utf-8"),
            mtime=0,
        ))
        header["catalog_sha256"] = hashlib.sha256(catalog_path.read_bytes()).hexdigest()
        lines = plan.read_text(encoding="utf-8").splitlines()
        lines[0] = verify.canonical(header)
        plan.write_text("\n".join(lines) + "\n", encoding="utf-8")
        time_reader = lambda path: self.exact_time(path, records[0]["timestamp_ns"])
        report, _ = verify.verify_archive(
            plan, self.target, info_reader=self.info, time_reader=time_reader)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(report["catalog"]["sha256_matches"])
        self.assertFalse(report["catalog"]["complete"])
        self.assertIn("catalog ended before media row 3", report["catalog"]["errors"])


if __name__ == "__main__":
    unittest.main()
