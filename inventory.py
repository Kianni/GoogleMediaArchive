"""Inventory Google Takeout archives using ZIP directory entries only."""

import argparse
from collections import Counter
from datetime import date, datetime, timezone
import heapq
import json
from pathlib import Path, PurePosixPath
import re
from zipfile import BadZipFile, ZipFile


EXPECTED_ARCHIVES = 9
FOUR_GIB = 4 * 1024**3
PHOTO = set("jpg jpeg jpe jfif png gif webp heic heif avif tif tiff bmp dng raw "
            "cr2 cr3 nef nrw arw raf rw2 orf pef srw".split())
VIDEO = set("mp4 mov m4v avi mkv webm mpg mpeg mts m2ts ts 3gp 3g2 wmv "
            "asf flv vob ogv m2v mpeg4".split())
CATEGORIES = ("photo", "video", "json", "other", "no_extension")
# YYYYMMDD or YYYY-MM-DD (also dots and underscores), optionally followed by HHMMSS.
NAME_DATE = re.compile(
    r"(?<![0-9])((?:19|20)[0-9]{2})([-._]?)([0-9]{2})\2([0-9]{2})"
    r"(?=(?:[0-9]{6})?(?![0-9]))"
)


def has_date_in_name(stem):
    for match in NAME_DATE.finditer(stem):
        year, _, month, day = match.groups()
        try:
            date(int(year), int(month), int(day))
        except ValueError:
            continue
        return True
    return False


def category(extension):
    if extension in PHOTO:
        return "photo"
    if extension in VIDEO:
        return "video"
    if extension == "json":
        return "json"
    return "other" if extension else "no_extension"


def json_pattern(path):
    # Describe the filename only. A matching name does not establish its contents.
    stem = path.stem.lower()
    if stem == "metadata":
        return "metadata.json"
    if re.search(r"\.supplemental-metadata\(\d+\)$", stem):
        return "*.supplemental-metadata(N).json"
    if stem.endswith(".supplemental-metadata"):
        return "*.supplemental-metadata.json"
    suffix = stem.rsplit(".", 1)[-1]
    if "." in stem and len(suffix) >= 4 and "supplemental-metadata".startswith(suffix):
        return "truncated supplemental-metadata suffix"
    media_name = re.sub(r"\(\d+\)$", "", stem)
    if category(PurePosixPath(media_name).suffix[1:]) in ("photo", "video"):
        return "*.media-extension.json" if media_name == stem else "*.media-extension(N).json"
    return "other *.json"


def read_directory(archive):
    before = archive.stat()
    with ZipFile(archive, "r") as source:
        entries = [item for item in source.infolist() if not item.is_dir()]
    after = archive.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino, after.st_size, after.st_mtime_ns
    ):
        raise OSError("Archive changed while reading its directory")
    return entries, after.st_size


def add_size(table, key, size):
    row = table.setdefault(key, {"files": 0, "bytes": 0})
    row["files"] += 1
    row["bytes"] += size


def in_trash(path):
    return "Roskakori" in path.parts[:-1]


def build_report(folder):
    archives = sorted((p for p in folder.iterdir() if p.suffix.lower() == ".zip"
                       and p.is_file()), key=lambda p: p.name)
    archive_rows = []
    categories = {name: {"files": 0, "bytes": 0} for name in CATEGORIES}
    trash_categories = {name: {"files": 0, "bytes": 0} for name in CATEGORIES}
    extensions = {}
    folders = {}
    years = Counter()
    name_dates = {name: {"with_date": 0, "without_date": 0} for name in ("photo", "video")}
    json_names = {}
    large = {"files": 0, "bytes": 0}
    largest = []
    readable = 0
    disk_bytes = 0

    for archive in archives:
        try:
            entries, archive_bytes = read_directory(archive)
        except (OSError, BadZipFile, UnicodeError, NotImplementedError) as exc:
            archive_rows.append({"name": archive.name, "status": "unreadable", "error": str(exc)})
            continue
        readable += 1
        disk_bytes += archive_bytes
        total = 0
        for item in entries:
            path = PurePosixPath(item.filename)
            size = item.file_size
            total += size
            extension = path.suffix[1:].lower()
            kind = category(extension)
            add_size(categories, kind, size)
            if in_trash(path):
                add_size(trash_categories, kind, size)
            add_size(extensions, extension or "(none)", size)
            branch = "/".join(path.parts[:-1][:3]) or "."
            add_size(folders, branch, size)
            years[item.date_time[0]] += 1
            if kind in name_dates:
                field = "with_date" if has_date_in_name(path.stem) else "without_date"
                name_dates[kind][field] += 1
            if kind == "json":
                scheme = json_names.setdefault(json_pattern(path), {"files": 0, "examples": []})
                scheme["files"] += 1
                if len(scheme["examples"]) < 3 and path.name not in scheme["examples"]:
                    scheme["examples"].append(path.name)
            if size > FOUR_GIB:
                large["files"] += 1
                large["bytes"] += size
        archive_rows.append({"name": archive.name, "status": "readable", "disk_bytes": archive_bytes,
                             "files": len(entries), "uncompressed_bytes": total})
        for item in heapq.nlargest(10, entries, key=lambda entry: entry.file_size):
            largest.append({"archive": archive.name, "path": item.filename, "bytes": item.file_size})
        largest = sorted(largest, key=lambda row: row["bytes"], reverse=True)[:10]

    outside_categories = {
        kind: {key: value - trash_categories[kind][key] for key, value in counts.items()}
        for kind, counts in categories.items()
    }

    def summarize(counts):
        return {"files": sum(row["files"] for row in counts.values()),
                "bytes": sum(row["bytes"] for row in counts.values()), "categories": counts}

    return {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "preliminary": readable != EXPECTED_ARCHIVES or readable != len(archives),
        "expected_archives": EXPECTED_ARCHIVES, "found_archives": len(archives),
        "readable_archives": readable, "readable_zip_disk_bytes": disk_bytes,
        "files": sum(row["files"] for row in categories.values()),
        "uncompressed_bytes": sum(row["bytes"] for row in categories.values()),
        "archives": archive_rows, "categories": categories, "extensions": extensions,
        "trash": summarize(trash_categories), "outside_trash": summarize(outside_categories),
        "folder_branches": folders, "zip_timestamp_years": dict(sorted(years.items())),
        "media_filename_dates": name_dates, "json_filename_patterns": json_names,
        "files_over_4_gib": large, "largest_files": largest,
    }


def write_report(report, output_dir, prefix="inventory"):
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = output_dir / f"{prefix}-{stamp}.json"
    with path.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, ensure_ascii=False)
        output.write("\n")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(r"C:\PhotoArchive"))
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent / "reports")
    args = parser.parse_args()
    try:
        report = build_report(args.source)
        path = write_report(report, args.output_dir)
    except OSError as exc:
        parser.exit(1, f"{exc}\n")
    status = "preliminary" if report["preliminary"] else "complete"
    print(f"Archives found: {report['found_archives']}/{EXPECTED_ARCHIVES}, "
          f"readable: {report['readable_archives']}, report: {status}")
    print(f"Files: {report['files']}, uncompressed: {report['uncompressed_bytes'] / 1024**3:.2f} GiB")
    for key, label in (("trash", "Roskakori"), ("outside_trash", "Outside Roskakori")):
        group = report[key]
        print(f"{label}: {group['files']} files, {group['bytes'] / 1024**3:.2f} GiB")
    print(f"Report: {path}")


if __name__ == "__main__":
    main()
