import gzip
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import export


class ExportTests(unittest.TestCase):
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
        self.entries = [
            ("Album/Photo.JPG", b"first", "2024-02-03T04:05:06+02:00", "timestamp"),
            ("Other/photo.jpg", b"second", "2024-02-04T05:06:07+02:00", "timestamp"),
            ("Vuosi 2020/bad:name.jpg", b"third", "2020", "year"),
        ]
        with ZipFile(self.source / "takeout.zip", "w") as archive:
            for name, data, _, _ in self.entries:
                archive.writestr(name, data)
        rows = []
        for index, (name, data, value, precision) in enumerate(self.entries):
            digest = hashlib.sha256(data).hexdigest()
            candidate = {
                "source": "embedded_capture" if precision == "timestamp" else "folder_year",
                "value": value, "precision": precision,
            }
            rows.append({
                "sha256": digest, "bytes": len(data),
                "copies": [{"archive": "takeout.zip", "path": name, "index": index}],
                "candidates": [candidate], "selected": 0, "status": "selected", "conflicts": [],
            })
        (self.metadata / "media.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        (self.metadata / "summary.json").write_text(json.dumps({
            "preliminary": False, "unique_files": len(rows),
            "unique_bytes": sum(len(entry[1]) for entry in self.entries),
        }), encoding="utf-8")
        self.volume = {
            "root": str(self.target), "label": "foto_arch", "filesystem": "exFAT",
            "serial": "1234ABCD", "cluster_bytes": 4096, "free_bytes": 10**8,
            "total_bytes": 2 * 10**8, "max_component": 255,
        }

    def info(self, _):
        return dict(self.volume)

    def plan(self):
        return export.create_plan(
            self.source, self.metadata, self.reports, self.target, info_reader=self.info)

    def test_plan_resolves_names_and_calculates_allocated_space(self):
        plan, summary = self.plan()
        header, rows, catalog = export.read_plan(plan)
        destinations = [row["destination"] for row in rows]
        self.assertEqual(destinations[0], "2024/02/Photo.JPG")
        self.assertRegex(destinations[1], r"^2024/02/photo__[0-9a-f]{12}\.jpg$")
        self.assertEqual(destinations[2], "2020/UnknownMonth/bad_name.jpg")
        self.assertEqual(summary["name_collisions"], 1)
        self.assertEqual(summary["sanitized_names"], 1)
        self.assertEqual(summary["timestamps_to_set"], 2)
        self.assertEqual(summary["approximate_dates_without_timestamp"], 1)
        media = sum(export.allocated(len(data), 4096) for _, data, _, _ in self.entries)
        self.assertEqual(summary["media_allocated_bytes"], media)
        self.assertEqual(summary["required_bytes"],
                         media + summary["catalog_allocated_bytes"] +
                         summary["directory_allocated_bytes"] +
                         summary["root_growth_allowance_bytes"])
        catalog_rows = [json.loads(line) for line in gzip.decompress(catalog.read_bytes()).splitlines()]
        self.assertEqual(len(catalog_rows), 4)
        self.assertNotIn("source", catalog_rows[1])
        self.assertEqual(header["plan_id"], catalog_rows[0]["plan_id"])

    def test_export_resume_checksum_catalogue_and_timestamps(self):
        plan, _ = self.plan()
        original = export.copy_record
        calls = 0

        def interrupt_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt
            return original(*args)

        with patch.object(export, "copy_record", interrupt_second), self.assertRaises(KeyboardInterrupt):
            export.execute_plan(plan, self.target, info_reader=self.info)
        header, rows, _ = export.read_plan(plan)
        archive_root = self.target / header["archive_directory"]
        first = archive_root.joinpath(*rows[0]["destination"].split("/"))
        self.assertTrue(first.exists())
        self.assertFalse((archive_root / "catalog.jsonl.gz").exists())
        self.assertTrue(export.timestamps_match(first, rows[0]["timestamp_ns"]))

        catalogue = export.execute_plan(plan, self.target, info_reader=self.info)
        self.assertTrue(catalogue.exists())
        for row in rows:
            path = archive_root.joinpath(*row["destination"].split("/"))
            self.assertEqual(export.file_sha256(path), row["sha256"])
            self.assertTrue(export.timestamps_match(path, row["timestamp_ns"]))

        os.utime(first, None)
        self.assertFalse(export.timestamps_match(first, rows[0]["timestamp_ns"]))
        export.execute_plan(plan, self.target, info_reader=self.info)
        self.assertTrue(export.timestamps_match(first, rows[0]["timestamp_ns"]))
        approximate = archive_root.joinpath(*rows[2]["destination"].split("/"))
        os.utime(approximate, None)
        approximate_times = export.get_file_times(approximate)
        export.execute_plan(plan, self.target, info_reader=self.info)
        self.assertEqual(export.get_file_times(approximate), approximate_times)

    def test_existing_user_file_is_never_overwritten(self):
        plan, _ = self.plan()
        header, rows, _ = export.read_plan(plan)
        destination = self.target / header["archive_directory"]
        destination = destination.joinpath(*rows[0]["destination"].split("/"))
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"user data")
        with self.assertRaises(FileExistsError):
            export.execute_plan(plan, self.target, info_reader=self.info)
        self.assertEqual(destination.read_bytes(), b"user data")

    def test_wrong_volume_is_rejected_before_writing(self):
        plan, _ = self.plan()

        def wrong(_):
            return {**self.volume, "label": "another_disk"}

        with self.assertRaises(ValueError):
            export.execute_plan(plan, self.target, info_reader=wrong)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_exfat_two_second_timestamp_rounding_is_accepted(self):
        expected_ns = 1_700_000_001_000_000_000
        expected = export.filetime_value(expected_ns)
        with patch.object(export, "get_file_times",
                          return_value=(expected, expected + 20_000_000)):
            self.assertTrue(export.timestamps_match(self.target, expected_ns))
        with patch.object(export, "get_file_times",
                          return_value=(expected, expected + 20_000_001)):
            self.assertFalse(export.timestamps_match(self.target, expected_ns))

    def test_incomplete_partial_space_is_reclaimed_for_resume(self):
        plan, summary = self.plan()
        header, rows, _ = export.read_plan(plan)
        destination = self.target / header["archive_directory"]
        destination = destination.joinpath(*rows[0]["destination"].split("/"))
        destination.parent.mkdir(parents=True)
        partial = destination.with_name(
            "." + destination.name + "." + header["plan_id"][:12] + ".partial")
        partial.write_bytes(b"x")
        self.volume["free_bytes"] = summary["required_bytes"] - self.volume["cluster_bytes"]
        export.execute_plan(plan, self.target, info_reader=self.info)
        self.assertFalse(partial.exists())
        self.assertEqual(export.file_sha256(destination), rows[0]["sha256"])

    def test_atomic_state_retries_a_transient_windows_lock(self):
        path = self.reports / "state.json"
        original = export.os.replace
        calls = 0

        def transient_lock(source, destination):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise PermissionError("temporarily locked")
            return original(source, destination)

        with patch.object(export.os, "replace", transient_lock):
            export.atomic_state(path, {"completed_files": 1})
        self.assertEqual(json.loads(path.read_text()), {"completed_files": 1})
        self.assertEqual(calls, 2)
