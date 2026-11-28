from contextlib import redirect_stdout
import hashlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

import deduplicate


class DeduplicationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.output = self.folder / "reports"

    def archive(self, name, entries):
        with ZipFile(self.folder / name, "w", ZIP_DEFLATED) as target:
            for member, data in entries:
                target.writestr(member, data)

    def scan(self):
        with redirect_stdout(io.StringIO()):
            return deduplicate.run(self.folder, self.output)

    def test_groups_within_and_across_archives_and_tracks_duplicate_paths(self):
        data = b"x" * (deduplicate.BLOCK_BYTES + 7)
        with self.assertWarns(UserWarning):
            self.archive("a.zip", [("dir/", b""), ("dir/copy.jpg", data), ("dir/copy.jpg", data),
                                   ("Roskakori/clip.mp4", b"ignored"), ("a.json", b"ignored")])
        self.archive("b.zip", [("other.MOV", data), ("unique.jpg", b"unique")])
        report = self.scan()
        group = report["groups"][hashlib.sha256(data).hexdigest()]
        self.assertEqual([(row["archive"], row["path"], row["index"]) for row in group["copies"]],
                         [("a.zip", "dir/copy.jpg", 1), ("a.zip", "dir/copy.jpg", 2),
                          ("b.zip", "other.MOV", 0)])
        self.assertTrue(report["inventory_matches"])
        self.assertEqual(report["inventory_media_files"], 4)
        self.assertEqual(report["error_count"], 0)
        self.assertEqual(report["read_bytes_this_run"], len(data) * 3 + 6)
        self.assertEqual(report["saved_bytes"], len(data) * 2)
        self.assertEqual(report["unique_bytes"], len(data) + 6)
        self.assertEqual(report["duplicate_groups"], 1)

    def test_resume_and_changed_archive(self):
        self.archive("a.zip", [("a.jpg", b"a")])
        self.archive("b.zip", [("b.jpg", b"b")])
        original = deduplicate.hash_entry

        def interrupt_second(source, info, progress):
            if info.filename == "b.jpg":
                raise KeyboardInterrupt
            return original(source, info, progress)

        with patch.object(deduplicate, "hash_entry", interrupt_second), self.assertRaises(KeyboardInterrupt):
            self.scan()
        resumed = self.scan()
        self.assertEqual(resumed["read_bytes_this_run"], 1)
        self.assertEqual(resumed["archives"][0]["cached_files"], 1)
        with patch.object(ZipFile, "open", side_effect=AssertionError("Reopened cached file")):
            warm = self.scan()
        self.assertEqual(warm["groups"], resumed["groups"])
        self.assertEqual(warm["read_bytes_this_run"], 0)
        self.archive("b.zip", [("b.jpg", b"changed")])
        changed = self.scan()
        self.assertEqual(changed["read_bytes_this_run"], 7)
        self.assertEqual(changed["unique_bytes"], 8)

    def test_retry_failed_entries_and_ignore_unfinished_downloads(self):
        self.archive("a.zip", [("a.jpg", b"a"), ("b.mp4", b"bb")])
        (self.folder / "pending.zip.part").write_bytes(b"incomplete")
        original = deduplicate.hash_entry

        def fail_one(source, info, progress):
            if info.filename == "b.mp4":
                raise BadZipFile("Bad CRC")
            return original(source, info, progress)

        with patch.object(deduplicate, "hash_entry", fail_one):
            partial = self.scan()
        self.assertTrue(partial["preliminary"])
        self.assertEqual(partial["found_archives"], 1)
        self.assertEqual(partial["error_count"], 1)
        self.assertFalse(partial["inventory_matches"])
        self.assertEqual(partial["processed_files"], 1)
        fixed = self.scan()
        self.assertTrue(fixed["inventory_matches"])
        self.assertEqual(fixed["read_bytes_this_run"], 2)
