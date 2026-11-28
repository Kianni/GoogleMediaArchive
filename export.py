"""Plan and safely export unique Takeout media directly from ZIP archives."""

import argparse
from collections import Counter, defaultdict
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
import time
import unicodedata
from zipfile import ZipFile


VERSION = 1
ARCHIVE_DIRECTORY = "GoogleMediaArchive"
EXPECTED_LABEL = "foto_arch"
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL",
                  *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
FILETIME_EPOCH = 116444736000000000
# exFAT modification time has two-second base granularity. Windows rounds up to
# the next representable even second, while creation time retains 10 ms units.
TIMESTAMP_TOLERANCE_100NS = 20_000_000


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def allocated(size, cluster):
    return 0 if size == 0 else math.ceil(size / cluster) * cluster


def utf16_units(value):
    return len(value.encode("utf-16-le")) // 2


def trim_utf16(value, limit):
    while value and utf16_units(value) > limit:
        value = value[:-1]
    return value


def sanitize_name(name, suffix=""):
    normalized = unicodedata.normalize("NFC", name)
    cleaned = INVALID_NAME.sub("_", normalized).rstrip(" .")
    if not cleaned:
        cleaned = "unnamed"
    path = PurePosixPath(cleaned)
    extension = "".join(path.suffixes)
    stem = cleaned[:-len(extension)] if extension else cleaned
    if stem.upper() in RESERVED_NAMES:
        stem = "_" + stem
    tail = suffix + extension
    stem = trim_utf16(stem, 255 - utf16_units(tail))
    return (stem or "unnamed") + tail


def collision_key(value):
    return unicodedata.normalize("NFC", value).casefold()


def volume_info(target):
    target = str(Path(target).resolve())
    volume_path = ctypes.create_unicode_buffer(261)
    if not ctypes.windll.kernel32.GetVolumePathNameW(target, volume_path, len(volume_path)):
        raise ctypes.WinError()
    label = ctypes.create_unicode_buffer(261)
    filesystem = ctypes.create_unicode_buffer(261)
    serial = wintypes.DWORD()
    max_component = wintypes.DWORD()
    flags = wintypes.DWORD()
    root = volume_path.value
    if not ctypes.windll.kernel32.GetVolumeInformationW(
            root, label, len(label), ctypes.byref(serial), ctypes.byref(max_component),
            ctypes.byref(flags), filesystem, len(filesystem)):
        raise ctypes.WinError()
    sectors = wintypes.DWORD()
    bytes_per_sector = wintypes.DWORD()
    free_clusters = wintypes.DWORD()
    total_clusters = wintypes.DWORD()
    if not ctypes.windll.kernel32.GetDiskFreeSpaceW(
            root, ctypes.byref(sectors), ctypes.byref(bytes_per_sector),
            ctypes.byref(free_clusters), ctypes.byref(total_clusters)):
        raise ctypes.WinError()
    cluster = sectors.value * bytes_per_sector.value
    return {
        "root": root, "label": label.value, "filesystem": filesystem.value,
        "serial": f"{serial.value:08X}", "cluster_bytes": cluster,
        "free_bytes": free_clusters.value * cluster,
        "total_bytes": total_clusters.value * cluster,
        "max_component": max_component.value,
    }


def require_flash(info, expected=None):
    if info["label"].casefold() != EXPECTED_LABEL.casefold():
        raise ValueError(f"Target volume label is {info['label']!r}, expected {EXPECTED_LABEL!r}")
    if info["filesystem"].casefold() != "exfat":
        raise ValueError(f"Target filesystem is {info['filesystem']!r}, expected 'exFAT'")
    if expected:
        for key in ("label", "filesystem", "serial", "cluster_bytes"):
            left, right = info[key], expected[key]
            if isinstance(left, str):
                left, right = left.casefold(), right.casefold()
            if left != right:
                raise ValueError(f"Target volume changed: {key} is {info[key]!r}, expected {expected[key]!r}")


def selected_timestamp(candidate):
    if not candidate or candidate.get("precision") != "timestamp":
        return None
    value = candidate.get("value")
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    # A naive embedded timestamp is installed as the same local wall-clock time.
    if stamp.tzinfo is None:
        stamp = stamp.astimezone()
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = stamp.astimezone(timezone.utc) - epoch
    return ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1_000


def compact_candidate(candidate):
    if candidate is None:
        return None
    return {key: candidate[key] for key in ("source", "value", "precision", "tag")
            if key in candidate}


def locate_metadata(path=None):
    if path:
        result = Path(path)
    else:
        choices = sorted(Path(__file__).resolve().parent.joinpath("reports").glob("metadata-*/summary.json"))
        if not choices:
            raise FileNotFoundError("No Phase 3 metadata report found")
        result = choices[-1].parent
    if not result.joinpath("summary.json").is_file() or not result.joinpath("media.jsonl").is_file():
        raise FileNotFoundError("Metadata directory must contain summary.json and media.jsonl")
    return result.resolve()


def destination_folder(candidate):
    if not candidate:
        return ("UnknownDate",)
    value = candidate["value"]
    if candidate["precision"] == "year":
        return (value[:4], "UnknownMonth")
    return (value[:4], value[5:7])


def build_records(metadata, source):
    summary = json.loads(metadata.joinpath("summary.json").read_text(encoding="utf-8"))
    if summary.get("preliminary"):
        raise ValueError("Phase 3 report is preliminary")
    records = []
    used = defaultdict(set)
    with metadata.joinpath("media.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            item = json.loads(line)
            selected = item["candidates"][item["selected"]] if item["selected"] is not None else None
            folder = destination_folder(selected)
            copy = item["copies"][0]
            original = PurePosixPath(copy["path"]).name
            name = sanitize_name(original)
            key = collision_key(name)
            renamed = name != unicodedata.normalize("NFC", original)
            collision = key in used[folder]
            if collision:
                name = sanitize_name(original, "__" + item["sha256"][:12])
                key = collision_key(name)
            if key in used[folder]:
                raise ValueError(f"Unresolved destination collision for {original!r}")
            used[folder].add(key)
            destination = PurePosixPath(*folder, name).as_posix()
            alternatives = [compact_candidate(candidate) for candidate in item["candidates"]]
            record = {
                "sha256": item["sha256"], "bytes": item["bytes"],
                "source": {"archive": copy["archive"], "path": copy["path"], "index": copy["index"]},
                "destination": destination,
                "selected_date": compact_candidate(selected),
                "alternatives": alternatives, "conflicts": item["conflicts"],
                "timestamp_ns": selected_timestamp(selected),
                "name_sanitized": renamed, "name_collision": collision,
            }
            records.append(record)
    if len(records) != summary["unique_files"]:
        raise ValueError("Phase 3 unique-file count differs from media catalogue")
    if sum(record["bytes"] for record in records) != summary["unique_bytes"]:
        raise ValueError("Phase 3 unique byte count differs from media catalogue")
    validate_sources(records, source)
    return records


def validate_sources(records, source):
    groups = defaultdict(list)
    for record in records:
        groups[record["source"]["archive"]].append(record)
    for archive, rows in groups.items():
        with ZipFile(source / archive) as zip_file:
            entries = zip_file.infolist()
            for row in rows:
                ref = row["source"]
                entry = entries[ref["index"]]
                if entry.filename != ref["path"] or entry.file_size != row["bytes"]:
                    raise ValueError(f"Source ZIP directory differs for {ref['path']!r}")


def plan_digest(records, target):
    digest = hashlib.sha256()
    digest.update(f"export-plan-v{VERSION}\n".encode())
    digest.update(canonical({key: target[key] for key in
                             ("label", "filesystem", "serial", "cluster_bytes")}).encode("utf-8"))
    for record in records:
        digest.update(canonical(record).encode("utf-8") + b"\n")
    return digest.hexdigest()


def catalog_bytes(records, plan_id):
    rows = [canonical({"version": VERSION, "plan_id": plan_id, "files": len(records)})]
    for record in records:
        rows.append(canonical({
            "path": record["destination"], "bytes": record["bytes"], "sha256": record["sha256"],
            "selected_date": record["selected_date"], "alternatives": record["alternatives"],
            "conflicts": record["conflicts"],
        }))
    return gzip.compress(("\n".join(rows) + "\n").encode("utf-8"), compresslevel=9, mtime=0)


def entry_bytes(name):
    return 64 + math.ceil(utf16_units(name) / 15) * 32


def directory_allocation(records, cluster, catalog_name="catalog.jsonl.gz"):
    children = defaultdict(list)
    directories = {PurePosixPath(".")}
    for record in records:
        path = PurePosixPath(record["destination"])
        parent = PurePosixPath(".")
        for part in path.parts[:-1]:
            child = parent / part
            if child not in directories:
                children[parent].append(part)
                directories.add(child)
            parent = child
        children[parent].append(path.name)
    children[PurePosixPath(".")].append(catalog_name)
    total = 0
    for directory in directories:
        stream_bytes = 32 + sum(entry_bytes(name) for name in children[directory])
        total += allocated(stream_bytes, cluster)
    return total, len(directories)


def create_plan(source, metadata, output, target_path, info_reader=volume_info):
    source = Path(source).resolve()
    metadata = locate_metadata(metadata)
    target_path = Path(target_path).resolve()
    target = info_reader(target_path)
    require_flash(target)
    records = build_records(metadata, source)
    plan_id = plan_digest(records, target)
    catalog = catalog_bytes(records, plan_id)
    cluster = target["cluster_bytes"]
    media_allocated = sum(allocated(record["bytes"], cluster) for record in records)
    directory_bytes, directories = directory_allocation(records, cluster)
    # The destination directory adds an entry to the existing volume root.
    root_growth_allowance = cluster
    catalog_allocated = allocated(len(catalog), cluster)
    required = media_allocated + directory_bytes + root_growth_allowance + catalog_allocated
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    directory = Path(output).resolve() / f"export-plan-{timestamp}"
    directory.mkdir(parents=True)
    catalog_path = directory / "catalog.jsonl.gz"
    catalog_path.write_bytes(catalog)
    header = {
        "type": "header", "version": VERSION, "created_utc": utc_now(), "plan_id": plan_id,
        "source": str(source), "metadata": str(metadata), "target": target,
        "archive_directory": ARCHIVE_DIRECTORY, "catalog_file": catalog_path.name,
        "catalog_sha256": hashlib.sha256(catalog).hexdigest(),
        "files": len(records), "logical_bytes": sum(r["bytes"] for r in records),
        "media_allocated_bytes": media_allocated, "catalog_bytes": len(catalog),
        "catalog_allocated_bytes": catalog_allocated, "directory_count": directories,
        "directory_allocated_bytes": directory_bytes,
        "root_growth_allowance_bytes": root_growth_allowance,
        "required_bytes": required, "free_bytes_at_plan": target["free_bytes"],
        "remaining_bytes": target["free_bytes"] - required,
        "timestamps_to_set": sum(r["timestamp_ns"] is not None for r in records),
        "approximate_dates_without_timestamp": sum(
            r["selected_date"] is not None and r["timestamp_ns"] is None for r in records),
        "unknown_dates": sum(r["selected_date"] is None for r in records),
        "sanitized_names": sum(r["name_sanitized"] for r in records),
        "name_collisions": sum(r["name_collision"] for r in records),
    }
    if header["remaining_bytes"] < 0:
        raise OSError(f"Target is short by {-header['remaining_bytes']} bytes")
    plan_path = directory / "plan.jsonl"
    with plan_path.open("x", encoding="utf-8") as stream:
        stream.write(canonical(header) + "\n")
        for record in records:
            stream.write(canonical(record) + "\n")
    with directory.joinpath("summary.json").open("x", encoding="utf-8") as stream:
        json.dump(header, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    return plan_path, header


def read_plan(path):
    path = Path(path).resolve()
    with path.open(encoding="utf-8") as stream:
        header = json.loads(next(stream))
        records = [json.loads(line) for line in stream]
    if header.get("version") != VERSION or header.get("type") != "header":
        raise ValueError("Unsupported export plan")
    if len(records) != header["files"]:
        raise ValueError("Export plan is truncated")
    if plan_digest(records, header["target"]) != header["plan_id"]:
        raise ValueError("Export plan digest mismatch")
    catalog = path.parent / header["catalog_file"]
    if hashlib.sha256(catalog.read_bytes()).hexdigest() != header["catalog_sha256"]:
        raise ValueError("Local compact catalogue digest mismatch")
    return header, records, catalog


def file_sha256(path, callback=None):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while block := stream.read(1024**2):
            digest.update(block)
            if callback:
                callback(len(block))
    return digest.hexdigest()


def filetime_value(timestamp_ns):
    return timestamp_ns // 100 + FILETIME_EPOCH


def open_attributes(path, write=False):
    access = 0x100 if write else 0x80  # FILE_WRITE_ATTRIBUTES / FILE_READ_ATTRIBUTES
    create_file = ctypes.windll.kernel32.CreateFileW
    create_file.restype = wintypes.HANDLE
    handle = create_file(
        str(Path(path).resolve()), access, 0x7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError()
    return handle


def set_file_times(path, timestamp_ns):
    value = filetime_value(timestamp_ns)
    stamp = wintypes.FILETIME(value & 0xFFFFFFFF, value >> 32)
    handle = open_attributes(path, write=True)
    try:
        if not ctypes.windll.kernel32.SetFileTime(
                handle, ctypes.byref(stamp), None, ctypes.byref(stamp)):
            raise ctypes.WinError()
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def get_file_times(path):
    created, accessed, modified = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    handle = open_attributes(path)
    try:
        if not ctypes.windll.kernel32.GetFileTime(
                handle, ctypes.byref(created), ctypes.byref(accessed), ctypes.byref(modified)):
            raise ctypes.WinError()
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)
    combine = lambda value: (value.dwHighDateTime << 32) | value.dwLowDateTime
    return combine(created), combine(modified)


def timestamps_match(path, timestamp_ns):
    if timestamp_ns is None:
        return True
    expected = filetime_value(timestamp_ns)
    created, modified = get_file_times(path)
    return (abs(created - expected) <= TIMESTAMP_TOLERANCE_100NS and
            abs(modified - expected) <= TIMESTAMP_TOLERANCE_100NS)


def verify_existing(path, record, repair_timestamp=True):
    if path.stat().st_size != record["bytes"] or file_sha256(path) != record["sha256"]:
        raise FileExistsError(f"Existing file differs from export plan: {path}")
    repaired = False
    if not timestamps_match(path, record["timestamp_ns"]):
        if not repair_timestamp:
            raise ValueError(f"Existing file timestamp differs from export plan: {path}")
        set_file_times(path, record["timestamp_ns"])
        if not timestamps_match(path, record["timestamp_ns"]):
            raise OSError(f"Could not install expected timestamps: {path}")
        repaired = True
    return repaired


def copy_record(zip_file, record, destination, partial, progress):
    ref = record["source"]
    entry = zip_file.infolist()[ref["index"]]
    if entry.filename != ref["path"] or entry.file_size != record["bytes"]:
        raise ValueError(f"Source ZIP directory differs for {ref['path']!r}")
    if partial.exists():
        partial.unlink()
    source_hash = hashlib.sha256()
    size = 0
    try:
        with zip_file.open(entry) as src, partial.open("xb") as out:
            while block := src.read(1024**2):
                out.write(block)
                source_hash.update(block)
                size += len(block)
                progress.copied_bytes += len(block)
                progress.inflight_bytes += len(block)
                progress.show()
            out.flush()
            os.fsync(out.fileno())
        if size != record["bytes"] or source_hash.hexdigest() != record["sha256"]:
            raise ValueError(f"Source checksum differs for {ref['path']!r}")
        if file_sha256(partial, lambda _: progress.show()) != record["sha256"]:
            raise OSError(f"Written checksum differs for {partial}")
        if destination.exists():
            raise FileExistsError(f"Destination appeared during copy: {destination}")
        os.rename(partial, destination)
        if record["timestamp_ns"] is not None:
            set_file_times(destination, record["timestamp_ns"])
            if not timestamps_match(destination, record["timestamp_ns"]):
                raise OSError(f"Could not verify timestamps for {destination}")
    except BaseException:
        # Keep a complete final file for safe continuation. Partial files are private to this plan.
        if partial.exists() and (partial.stat().st_size != record["bytes"] or
                                 file_sha256(partial) != record["sha256"]):
            partial.unlink()
        raise


def atomic_state(path, value):
    with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        for attempt in range(10):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


class Progress:
    def __init__(self, files, total_bytes):
        self.files = files
        self.total_bytes = total_bytes
        self.completed = 0
        self.completed_bytes = 0
        self.copied_bytes = 0
        self.inflight_bytes = 0
        self.started = time.monotonic()
        self.next_update = 0

    def show(self, force=False):
        now = time.monotonic()
        if not force and now < self.next_update:
            return
        self.next_update = now + 2
        current_bytes = self.completed_bytes + self.inflight_bytes
        percent = 100 if not self.total_bytes else 100 * current_bytes / self.total_bytes
        elapsed = max(now - self.started, 0.001)
        speed = self.copied_bytes / elapsed / 2**20
        print(f"Export {self.completed}/{self.files} files, "
              f"{current_bytes / 2**30:.2f}/{self.total_bytes / 2**30:.2f} GiB, "
              f"{percent:.2f}%, {speed:.2f} MiB/s", flush=True)


class VerificationProgress:
    def __init__(self, files, total_bytes):
        self.files = files
        self.total_bytes = total_bytes
        self.completed = 0
        self.read_bytes = 0
        self.started = time.monotonic()
        self.next_update = 0

    def add(self, size):
        self.read_bytes += size
        self.show()

    def show(self, force=False):
        now = time.monotonic()
        if not force and now < self.next_update:
            return
        self.next_update = now + 2
        percent = 100 if not self.total_bytes else 100 * self.read_bytes / self.total_bytes
        speed = self.read_bytes / max(now - self.started, 0.001) / 2**20
        print(f"Verify existing {self.completed}/{self.files} files, "
              f"{self.read_bytes / 2**30:.2f}/{self.total_bytes / 2**30:.2f} GiB, "
              f"{percent:.2f}%, {speed:.2f} MiB/s", flush=True)


def execute_plan(plan_path, target_path=None, info_reader=volume_info):
    header, records, catalog = read_plan(plan_path)
    target_path = Path(target_path or header["target"]["root"]).resolve()
    current = info_reader(target_path)
    require_flash(current, header["target"])
    archive_root = target_path / header["archive_directory"]
    verified = set()
    missing_allocated = 0
    reclaimable_allocated = 0
    existing = []
    reusable_partials = set()
    for record in records:
        destination = archive_root.joinpath(*PurePosixPath(record["destination"]).parts)
        if destination.exists():
            existing.append((record, destination))
        else:
            partial = destination.with_name(
                "." + destination.name + "." + header["plan_id"][:12] + ".partial")
            if (partial.exists() and partial.stat().st_size == record["bytes"] and
                    file_sha256(partial) == record["sha256"]):
                reusable_partials.add(record["sha256"])
            else:
                missing_allocated += allocated(record["bytes"], current["cluster_bytes"])
                if partial.exists():
                    reclaimable_allocated += allocated(
                        partial.stat().st_size, current["cluster_bytes"])
    if existing:
        check = VerificationProgress(len(existing), sum(record["bytes"] for record, _ in existing))
        for record, destination in existing:
            if destination.stat().st_size != record["bytes"] or \
                    file_sha256(destination, check.add) != record["sha256"]:
                raise FileExistsError(f"Existing file differs from export plan: {destination}")
            if not timestamps_match(destination, record["timestamp_ns"]):
                set_file_times(destination, record["timestamp_ns"])
                if not timestamps_match(destination, record["timestamp_ns"]):
                    raise OSError(f"Could not install expected timestamps: {destination}")
            verified.add(record["sha256"])
            check.completed += 1
        check.show(force=True)
    target_catalog = archive_root / "catalog.jsonl.gz"
    catalog_partial = archive_root / (
        "." + target_catalog.name + "." + header["plan_id"][:12] + ".partial")
    reusable_catalog = False
    if target_catalog.exists():
        if file_sha256(target_catalog) != header["catalog_sha256"]:
            raise FileExistsError(f"Existing catalogue differs: {target_catalog}")
        catalog_allocated = 0
    else:
        reusable_catalog = (catalog_partial.exists() and
                            catalog_partial.stat().st_size == header["catalog_bytes"] and
                            file_sha256(catalog_partial) == header["catalog_sha256"])
        if reusable_catalog:
            catalog_allocated = 0
        else:
            catalog_allocated = allocated(header["catalog_bytes"], current["cluster_bytes"])
            if catalog_partial.exists():
                reclaimable_allocated += allocated(
                    catalog_partial.stat().st_size, current["cluster_bytes"])
    remaining_required = (missing_allocated + catalog_allocated +
                          header["directory_allocated_bytes"] + header["root_growth_allowance_bytes"])
    effective_free = current["free_bytes"] + reclaimable_allocated
    if effective_free < remaining_required:
        raise OSError(f"Target is short by {remaining_required - effective_free} bytes")
    state_path = Path(plan_path).with_name("state.json")
    state = {"version": VERSION, "plan_id": header["plan_id"],
             "completed_files": 0, "completed_bytes": 0}
    if state_path.exists():
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if loaded.get("plan_id") != header["plan_id"]:
            raise ValueError("Local export state belongs to another plan")
        state = loaded
    progress = Progress(len(records), header["logical_bytes"])
    archive_root.mkdir(exist_ok=True)
    open_archives = {}
    try:
        for record in records:
            destination = archive_root.joinpath(*PurePosixPath(record["destination"]).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if record["sha256"] in verified:
                pass
            else:
                archive = record["source"]["archive"]
                zip_file = open_archives.setdefault(
                    archive, ZipFile(Path(header["source"]) / archive))
                partial = destination.with_name(
                    "." + destination.name + "." + header["plan_id"][:12] + ".partial")
                if record["sha256"] in reusable_partials:
                    if destination.exists():
                        raise FileExistsError(f"Destination appeared during resume: {destination}")
                    os.rename(partial, destination)
                    if record["timestamp_ns"] is not None:
                        set_file_times(destination, record["timestamp_ns"])
                        if not timestamps_match(destination, record["timestamp_ns"]):
                            raise OSError(f"Could not verify timestamps for {destination}")
                else:
                    copy_record(zip_file, record, destination, partial, progress)
            state["completed_files"] = progress.completed + 1
            state["completed_bytes"] = progress.completed_bytes + record["bytes"]
            atomic_state(state_path, state)
            progress.completed += 1
            progress.completed_bytes += record["bytes"]
            progress.inflight_bytes = 0
            progress.show()
    finally:
        for zip_file in open_archives.values():
            zip_file.close()
    if target_catalog.exists():
        if file_sha256(target_catalog) != header["catalog_sha256"]:
            raise FileExistsError(f"Existing catalogue differs: {target_catalog}")
    else:
        if not reusable_catalog:
            if catalog_partial.exists():
                catalog_partial.unlink()
            with catalog.open("rb") as src, catalog_partial.open("xb") as out:
                while block := src.read(1024**2):
                    out.write(block)
                out.flush()
                os.fsync(out.fileno())
            if file_sha256(catalog_partial) != header["catalog_sha256"]:
                raise OSError("Written compact catalogue checksum differs")
        os.rename(catalog_partial, target_catalog)
    progress.show(force=True)
    return target_catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    planning = subparsers.add_parser("plan", help="create a read-only export plan")
    planning.add_argument("--source", type=Path, default=Path(r"C:\PhotoArchive"))
    planning.add_argument("--metadata", type=Path)
    planning.add_argument("--output-dir", type=Path,
                          default=Path(__file__).resolve().parent / "reports")
    planning.add_argument("--target", type=Path, default=Path("D:/"))
    running = subparsers.add_parser("run", help="execute a previously reviewed plan")
    running.add_argument("--plan", type=Path, required=True)
    running.add_argument("--target", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "plan":
            path, summary = create_plan(args.source, args.metadata, args.output_dir, args.target)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            print(f"Plan: {path}")
        else:
            catalogue = execute_plan(args.plan, args.target)
            print(f"Export complete. Catalogue: {catalogue}")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
