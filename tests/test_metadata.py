import base64
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import struct
from tempfile import TemporaryDirectory
import unittest
from contextlib import redirect_stdout
from zipfile import ZipFile

from metadata import collect_json, match_json, run
from metadata_dates import decide, disagree, embedded_dates, google_date, path_dates


class DateTests(unittest.TestCase):
    def test_priorities_and_conflicts(self):
        dates = embedded_dates({"ExifIFD:DateTimeOriginal": "2020:05:01 12:30:42",
                                "ExifIFD:OffsetTimeOriginal": "+02:00",
                                "ExifIFD:SubSecTimeOriginal": "123",
                                "QuickTime:CreateDate": "2019:01:01 00:00:00"})
        google = google_date({"photoTakenTime": {"timestamp": "1588329042"}}, "1.json")
        self.assertEqual(dates[0]["value"], "2020-05-01T12:30:42.123000+02:00")
        self.assertFalse(disagree(dates[0], google))
        self.assertEqual(decide([google, *dates])["selected"], 1)
        self.assertTrue(decide(dates)["conflicts"])
        self.assertFalse(disagree({**dates[0], "value": "2020-05-01T08:30:42"}, google))
        self.assertEqual(decide([google, {**google, "value": "2021-05-01T12:30:42+00:00"}])["status"],
                         "review")
        self.assertIsNone(google_date({"creationTime": {"timestamp": "100"}}, "1.json"))
        self.assertEqual(embedded_dates({"IFD0:ModifyDate": "2020:01:01 00:00:00",
                                         "QuickTime:CreateDate": "0000:00:00 00:00:00"}), [])

    def test_precision_year_and_missing(self):
        dates = path_dates(PurePosixPath("Vuosi 2019/IMG_20200229-muokattu.jpg"), "copy")
        self.assertEqual([d["precision"] for d in dates], ["day", "year"])
        self.assertEqual(decide(dates), {"selected": 0, "status": "selected", "conflicts": [[0, 1]]})
        year = path_dates(PurePosixPath("Vuosi 1998/photo.jpg"), "copy")
        self.assertEqual(year[0]["value"], "1998")
        self.assertEqual(decide(year)["selected"], 0)
        self.assertEqual(decide(path_dates(PurePosixPath("album/20230229.jpg"), "c"))["status"], "unknown")

    def test_ambiguous_and_orphan_names(self):
        p = PurePosixPath("album/a.jpg.supplemental-metadata.json")
        doc = {"title": "a.jpg"}
        self.assertEqual(match_json(p, doc, {p.parent / "a.jpg": ["1", "2"]}, {}),
                         ("ambiguous", ["1", "2"]))
        self.assertEqual(match_json(p, doc, {}, {"a.jpg": ["other"]}), ("unmatched", ["other"]))


class CatalogueTests(unittest.TestCase):
    def test_raw_json_cross_archive_numbered_and_album_links(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = ["album/a.jpg", "album/a(1).jpg", "album/a-muokattu.jpg"]
            with ZipFile(root / "a.zip", "w") as src:
                for n in names:
                    src.writestr(n, b"image")
            raw = b'{ "title": "a.jpg", "photoTakenTime": {"timestamp": "10"} }\n'
            with ZipFile(root / "b.zip", "w") as src:
                src.writestr("album/a.jpg.supplemental-metadata(1).json", raw)
                src.writestr("album/metadata.json", b'{"title": "Album"}')
                src.writestr("Roskakori/a.json", b"{}")
            copies = [{"path": n, "archive": "a.zip", "index": i} for i, n in enumerate(names)]
            docs, taken = collect_json(root, ["a.zip", "b.zip"], {"hash": {"copies": copies}},
                                       root / "original-json.zip")
            self.assertEqual(len(docs), 2)
            self.assertEqual(copies[0]["json"], [])
            key, = copies[1]["json"]
            self.assertEqual(docs[key]["match"], "numbered")
            self.assertIsNotNone(taken[key])
            self.assertEqual(copies[2]["possible_originals"], [copies[0]["id"]])
            self.assertEqual(len(copies[1]["albums"]), 1)
            with ZipFile(root / "original-json.zip") as src:
                self.assertEqual(src.read(key), raw)

    def test_real_exiftool_pipeline(self):
        tool = shutil.which(os.environ.get("EXIFTOOL", "exiftool"))
        if not tool:
            self.skipTest("Set EXIFTOOL to run the ExifTool integration test")
        gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")
        # Minimal TIFF with an ExifIFD containing DateTimeOriginal and OffsetTimeOriginal.
        tiff = (b"II" + struct.pack("<HIH", 42, 8, 1)
                + struct.pack("<HHIII", 0x8769, 4, 1, 26, 0)
                + struct.pack("<H", 2)
                + struct.pack("<HHII", 0x9003, 2, 20, 56)
                + struct.pack("<HHIII", 0x9011, 2, 7, 76, 0)
                + b"2020:02:29 10:00:00\0+02:00\0")
        with TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root = Path(tmp)
            with ZipFile(root / "a.zip", "w") as src:
                src.writestr("Vuosi 2001/clip.gif", gif)
                src.writestr("Vuosi 2019/image.tif", tiff)
                src.writestr("Roskakori/photo.jpg", b"ignored")
            target, result = run(root, root / "reports", tool)
            self.assertEqual(result["years"], {"2001": 1, "2020": 1})
            self.assertEqual(result["sources"]["folder_year"], 1)
            self.assertEqual(result["sources"]["embedded_capture"], 1)
            self.assertEqual(sum(result["sources"].values()), 2)
            self.assertEqual(result["unique_bytes"], len(gif) + len(tiff))
            self.assertEqual(result["conflicting_files"], 1)
            rows = [json.loads(s) for s in (target / result["embedded_file"]).read_text(encoding="utf8").splitlines()]
            tags = {row["sha256"]: row["tags"] for row in rows}
            self.assertEqual(tags[hashlib.sha256(gif).hexdigest()]["File:FileType"], "GIF")
            self.assertEqual(tags[hashlib.sha256(tiff).hexdigest()]["ExifIFD:OffsetTimeOriginal"], "+02:00")
