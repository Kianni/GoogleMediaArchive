"""Hash media in Takeout ZIPs and retain the source of every occurrence."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import lzma
import os
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
from time import monotonic
from zipfile import BadZipFile, ZipFile
import zlib

import inventory


READ_ERRORS = (OSError, BadZipFile, EOFError, RuntimeError, ValueError, zlib.error, lzma.LZMAError)
BLOCK_BYTES = 1024**2


def fingerprint(path):
    stat = path.stat()
    return [str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def load_checkpoint(path, identity):
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    if isinstance(cache, dict) and cache.get("identity") == identity and cache.get("version") == 1:
        rows = cache.get("hashes")
        if isinstance(rows, dict):
            return rows
    return {}


def save_checkpoint(path, identity, hashes):
    # Replace only a fully written checkpoint, even when two runs overlap.
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp_path = Path(temp.name)
    try:
        with temp_path.open("w", encoding="utf-8") as stream:
            json.dump({"version": 1, "identity": identity, "hashes": hashes}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


class Progress:
    def __init__(self, files, size):
        self.files = files
        self.size = size
        self.hashed = 0
        self.cached = 0
        self.cached_bytes = 0
        self.read_bytes = 0
        self.next_update = 0

    def show(self, force=False):
        now = monotonic()
        if force or now >= self.next_update:
            self.next_update = now + 2
            print(f"Media {self.hashed + self.cached}/{self.files} "
                  f"(hashed {self.hashed}, cached {self.cached}); "
                  f"read {self.read_bytes / 1024**3:.3f} GiB this run, "
                  f"cached {self.cached_bytes / 1024**3:.3f} GiB, "
                  f"inventory {self.size / 1024**3:.3f} GiB", flush=True)


def hash_entry(source, info, progress):
    digest = hashlib.sha256()
    size = 0
    with source.open(info) as stream:
        while block := stream.read(BLOCK_BYTES):
            digest.update(block)
            size += len(block)
            progress.read_bytes += len(block)
            progress.show()
    if size != info.file_size:
        raise BadZipFile("Uncompressed size mismatch")
    return digest.hexdigest()


def process_archive(archive, cache_dir, progress):
    cache_path = cache_dir / (archive.name + ".json")
    hashes = {}
    errors = []
    reused = 0
    try:
        identity = fingerprint(archive)
        cached = load_checkpoint(cache_path, identity)
        with ZipFile(archive, "r") as source:
            for index, info in enumerate(source.infolist()):
                path = PurePosixPath(info.filename)
                if info.is_dir() or inventory.in_trash(path):
                    continue
                if inventory.category(path.suffix[1:].lower()) not in ("photo", "video"):
                    continue
                key = str(index)
                row = {"path": info.filename, "bytes": info.file_size, "crc": info.CRC}
                old = cached.get(key)
                if (isinstance(old, dict) and all(old.get(k) == v for k, v in row.items())
                        and isinstance(old.get("sha256"), str)
                        and re.fullmatch("[0-9a-f]{64}", old["sha256"])):
                    digest = old["sha256"]
                    reused += 1
                    progress.cached += 1
                    progress.cached_bytes += info.file_size
                else:
                    try:
                        digest = hash_entry(source, info, progress)
                    except READ_ERRORS as exc:
                        errors.append({"index": index, "path": info.filename, "error": str(exc)})
                        continue
                    progress.hashed += 1
                hashes[key] = {**row, "sha256": digest}
        if fingerprint(archive) != identity:
            raise OSError("Archive changed during processing")
    except READ_ERRORS as exc:
        return {}, {"archive": archive.name, "errors": [{"error": str(exc)}], "cached_files": 0}

    if len(hashes) != reused or not cache_path.exists() or errors or not hashes:
        save_checkpoint(cache_path, identity, hashes)
    return hashes, {"archive": archive.name, "cached_files": reused, "errors": errors}


def run(folder, output_dir):
    # Refresh Phase 1 in memory so new downloads are included in the comparison.
    snapshot = inventory.build_report(folder)
    categories = snapshot["outside_trash"]["categories"]
    media = [categories[kind] for kind in ("photo", "video")]
    expected_files = sum(row["files"] for row in media)
    expected_bytes = sum(row["bytes"] for row in media)
    progress = Progress(expected_files, expected_bytes)
    groups = {}
    archives = []
    for item in snapshot["archives"]:
        name = item["name"]
        if item["status"] != "readable":
            archives.append({"archive": name, "errors": [{"error": item["error"]}], "files": 0})
            continue
        print(f"Archive: {name}", flush=True)
        hashes, status = process_archive(folder / name, output_dir / "hash-cache", progress)
        status["files"] = len(hashes)
        archives.append(status)
        for key, row in hashes.items():
            group = groups.setdefault(row["sha256"], {"bytes": row["bytes"], "copies": []})
            group["copies"].append({"archive": name, "path": row["path"], "index": int(key)})
        progress.show(force=True)

    files = sum(len(group["copies"]) for group in groups.values())
    size = sum(group["bytes"] * len(group["copies"]) for group in groups.values())
    unique_size = sum(group["bytes"] for group in groups.values())
    matched = files == expected_files and size == expected_bytes
    errors = sum(len(item["errors"]) for item in archives)
    return {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "source": str(folder.resolve()), "found_archives": snapshot["found_archives"],
        "expected_archives": snapshot["expected_archives"], "archives": archives,
        "preliminary": snapshot["preliminary"] or not matched or bool(errors),
        "error_count": errors, "inventory_matches": matched,
        "inventory_media_files": expected_files, "inventory_media_bytes": expected_bytes,
        "processed_files": files, "processed_bytes": size, "unique_files": len(groups),
        "unique_bytes": unique_size, "duplicate_copies": files - len(groups),
        "duplicate_groups": sum(len(group["copies"]) > 1 for group in groups.values()),
        "saved_bytes": size - unique_size, "read_bytes_this_run": progress.read_bytes,
        "groups": groups,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(r"C:\PhotoArchive"))
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent / "reports")
    args = parser.parse_args()
    try:
        report = run(args.source, args.output_dir)
        path = inventory.write_report(report, args.output_dir, "deduplication")
    except OSError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Archives: {report['found_archives']}/{report['expected_archives']}, "
          f"preliminary: {report['preliminary']}, errors: {report['error_count']}")
    print(f"Inventory comparison: {report['processed_files']}/{report['inventory_media_files']} files, "
          f"match: {report['inventory_matches']}")
    print(f"Unique: {report['unique_files']} files, {report['unique_bytes']} bytes; "
          f"duplicate copies: {report['duplicate_copies']}, saved: {report['saved_bytes']} bytes")
    print(f"Report: {path}")
    if report["error_count"] or not report["inventory_matches"]:
        parser.exit(1)


if __name__ == "__main__":
    main()
