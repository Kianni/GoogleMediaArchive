import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

import inventory


class InventoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def make_zip(self, name, entries):
        with ZipFile(self.folder / name, "w") as archive:
            for path, data in entries:
                archive.writestr(ZipInfo(path, (2020, 1, 1, 0, 0, 0)), data)

    def test_reads_only_directory_and_counts_each_occurrence(self):
        photo = "Takeout/Google Photos/Album/IMG_20240229.JPG"
        self.make_zip("a.zip", [(photo, b"123"), ("empty/", b""),
                                ("clip.mov", b"12"), ("clip.mov.json", b"invalid JSON"),
                                ("20200101/photo.png", b""), ("notes", b"x")])
        self.make_zip("b.ZIP", [(photo, b"123"), ("VID_2024-01-01.mp4", b"1")])
        with patch.object(ZipFile, "open", side_effect=AssertionError("Read member payload")):
            report = inventory.build_report(self.folder)
        self.assertEqual(report["files"], 7)
        self.assertEqual(report["uncompressed_bytes"], 22)
        self.assertEqual(report["zip_timestamp_years"], {2020: 7})
        self.assertEqual(report["categories"]["photo"], {"files": 3, "bytes": 6})
        self.assertEqual(report["folder_branches"]["Takeout/Google Photos/Album"]["files"], 2)
        self.assertEqual(report["media_filename_dates"], {
            "photo": {"with_date": 2, "without_date": 1},
            "video": {"with_date": 1, "without_date": 1}})
        self.assertEqual(report["largest_files"][0]["path"], "clip.mov.json")
        self.assertEqual(report["json_filename_patterns"]["*.media-extension.json"]["examples"],
                         ["clip.mov.json"])

    def test_incomplete_downloads_and_repeat_runs(self):
        (self.folder / "pending.zip.crdownload").write_bytes(b"unfinished")
        self.assertEqual(inventory.build_report(self.folder)["found_archives"], 0)
        (self.folder / "unfinished.zip").write_bytes(b"truncated")
        for i in range(8):
            self.make_zip(f"{i}.zip", [("a.jpg", b"x")])
        report = inventory.build_report(self.folder)
        self.assertEqual((report["expected_archives"], report["found_archives"],
                          report["readable_archives"]), (9, 9, 8))
        self.assertTrue(report["preliminary"])
        self.assertEqual(report["archives"][-1]["status"], "unreadable")
        first = inventory.write_report(report, self.folder)
        self.make_zip("unfinished.zip", [("b.jpg", b"x")])
        report = inventory.build_report(self.folder)
        self.assertFalse(report["preliminary"])
        second = inventory.write_report(report, self.folder)
        self.assertNotEqual(first, second)
        self.assertEqual(json.loads(first.read_text(encoding="utf-8"))["files"], 8)
        self.assertEqual(json.loads(second.read_text(encoding="utf-8"))["files"], 9)

    def test_large_file_boundary_and_global_top_ten(self):
        parts = []
        for n in range(2):
            self.make_zip(f"{n}.zip", [])
            entries = []
            for i in range(12):
                info = ZipInfo(f"{i}.mov")
                info.file_size = inventory.FOUR_GIB + i - 10
                entries.append(info)
            parts.append((entries, 100))
        with patch.object(inventory, "read_directory", side_effect=parts):
            report = inventory.build_report(self.folder)
        self.assertEqual(report["files_over_4_gib"], {"files": 2, "bytes": 2 * (inventory.FOUR_GIB + 1)})
        sizes = [row["bytes"] for row in report["largest_files"]]
        self.assertEqual(sizes, sorted([item.file_size for entries, _ in parts for item in entries],
                                       reverse=True)[:10])

    def test_trash_counts_include_descendants_and_match_only_directory_names(self):
        base = "Takeout/Google Kuvat/"
        self.make_zip("a.zip", [(base + "Roskakori/sub/clip.mp4", b"123"),
                                (base + "Roskakori/empty/", b""),
                                (base + "Album/Roskakori.jpg", b"12"),
                                (base + "Roskakori 2020/clip.mp4", b"1")])
        self.make_zip("b.zip", [(base + "Roskakori/clip.mp4.json", b"1234"),
                                (base + "Roskakori/a.jpg", b"12"),
                                (base + "Album/Roskakori", b"x")])
        report = inventory.build_report(self.folder)
        trash, outside = report["trash"], report["outside_trash"]
        self.assertEqual((trash["files"], trash["bytes"]), (3, 9))
        self.assertEqual((outside["files"], outside["bytes"]), (3, 4))
        self.assertEqual(trash["categories"]["json"], {"files": 1, "bytes": 4})
        self.assertEqual(outside["categories"]["photo"], {"files": 1, "bytes": 2})
        for kind in inventory.CATEGORIES:
            for key in ("files", "bytes"):
                self.assertEqual(trash["categories"][kind][key] + outside["categories"][kind][key],
                                 report["categories"][kind][key])

    def test_filename_dates(self):
        for stem in ("IMG_20240229", "VID_2024-02-29_114500", "20240229114500",
                     "Screenshot_2024.02.29", "PXL_2024_02_29"):
            self.assertTrue(inventory.has_date_in_name(stem), stem)
        for stem in ("IMG_20230229", "VID_20241301", "IMG_202402291",
                     "IMG_0001", "02-03-2024", "1704067200000"):
            self.assertFalse(inventory.has_date_in_name(stem), stem)

    def test_json_patterns(self):
        cases = {
            "metadata.json": "metadata.json", "abc.JPG.json": "*.media-extension.json",
            "abc.jpg(2).json": "*.media-extension(N).json",
            "abc.jpg.supplemental-metadata.json": "*.supplemental-metadata.json",
            "abc.jpg.supplemental-metadata(1).json": "*.supplemental-metadata(N).json",
            "abc.jpg.supplemental-metad.json": "truncated supplemental-metadata suffix",
            "misc.json": "other *.json",
        }
        for name, expected in cases.items():
            self.assertEqual(inventory.json_pattern(Path(name)), expected)
