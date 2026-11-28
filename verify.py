"""Independently verify an exported media archive without modifying it."""

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import time


VERSION = 1
FILETIME_EPOCH = 116444736000000000
CREATION_TOLERANCE_100NS = 100_000  # exFAT creation time uses 10 ms units.
MODIFICATION_TOLERANCE_100NS = 20_000_000  # exFAT modification time uses 2 s units.
HASH_BLOCK_BYTES = 1024**2
TEMPORARY_SUFFIXES = (".partial", ".tmp")
SHA256 = re.compile(r"[0-9a-f]{64}")


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def plan_digest(records, target):
    digest = hashlib.sha256()
    digest.update(f"export-plan-v{VERSION}\n".encode())
    identity = {key: target[key] for key in
                ("label", "filesystem", "serial", "cluster_bytes")}
    digest.update(canonical(identity).encode("utf-8"))
    for record in records:
        digest.update(canonical(record).encode("utf-8") + b"\n")
    return digest.hexdigest()


def read_plan(path):
    path = Path(path).resolve()
    with path.open(encoding="utf-8") as stream:
        try:
            header = json.loads(next(stream))
        except StopIteration as exc:
            raise ValueError("Export plan is empty") from exc
        records = [json.loads(line) for line in stream if line.strip()]
    if header.get("type") != "header" or header.get("version") != VERSION:
        raise ValueError("Unsupported export plan")
    if len(records) != header.get("files"):
        raise ValueError("Export plan file count differs from its header")
    if sum(record.get("bytes", -1) for record in records) != header.get("logical_bytes"):
        raise ValueError("Export plan byte count differs from its header")
    if plan_digest(records, header["target"]) != header.get("plan_id"):
        raise ValueError("Export plan digest mismatch")
    destinations = set()
    hashes = set()
    for record in records:
        destination = record.get("destination")
        path_parts = PurePosixPath(destination or "")
        if (not destination or path_parts.is_absolute() or ".." in path_parts.parts or
                destination in destinations):
            raise ValueError(f"Unsafe or duplicate destination: {destination!r}")
        digest = record.get("sha256", "")
        if not SHA256.fullmatch(digest) or digest in hashes:
            raise ValueError(f"Invalid or duplicate SHA-256: {digest!r}")
        if not isinstance(record.get("bytes"), int) or record["bytes"] < 0:
            raise ValueError(f"Invalid size for {destination!r}")
        destinations.add(destination)
        hashes.add(digest)
    return header, records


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
    return {
        "root": root,
        "label": label.value,
        "filesystem": filesystem.value,
        "serial": f"{serial.value:08X}",
        "max_component": max_component.value,
    }


def require_expected_volume(actual, expected):
    for key in ("label", "filesystem", "serial"):
        left = actual.get(key)
        right = expected.get(key)
        if isinstance(left, str) and isinstance(right, str):
            left, right = left.casefold(), right.casefold()
        if left != right:
            raise ValueError(
                f"Target volume changed: {key} is {actual.get(key)!r}, "
                f"expected {expected.get(key)!r}")


def open_attributes(path):
    create_file = ctypes.windll.kernel32.CreateFileW
    create_file.restype = wintypes.HANDLE
    handle = create_file(str(Path(path).resolve()), 0x80, 0x7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError()
    return handle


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


def filetime_value(timestamp_ns):
    return timestamp_ns // 100 + FILETIME_EPOCH


def timestamp_deltas(path, timestamp_ns, time_reader=get_file_times):
    expected = filetime_value(timestamp_ns)
    created, modified = time_reader(path)
    return abs(created - expected), abs(modified - expected)


class Progress:
    def __init__(self, files, total_bytes):
        self.files = files
        self.total_bytes = total_bytes
        self.done_files = 0
        self.read_bytes = 0
        self.started = time.perf_counter()
        self.last_output = 0.0

    def add_bytes(self, count):
        self.read_bytes += count
        self.show()

    def finish_file(self):
        self.done_files += 1
        self.show(force=self.done_files == self.files)

    def show(self, force=False):
        now = time.perf_counter()
        if not force and now - self.last_output < 1.0:
            return
        elapsed = max(now - self.started, 1e-9)
        percent = 100.0 * self.read_bytes / self.total_bytes if self.total_bytes else 100.0
        speed = self.read_bytes / elapsed / 1024**2
        print(
            f"Verify {self.done_files}/{self.files} files, "
            f"{self.read_bytes / 1024**3:.2f}/{self.total_bytes / 1024**3:.2f} GiB, "
            f"{percent:.2f}%, {speed:.2f} MiB/s",
            flush=True,
        )
        self.last_output = now


def file_sha256(path, progress):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while block := stream.read(HASH_BLOCK_BYTES):
            digest.update(block)
            progress.add_bytes(len(block))
    return digest.hexdigest()


def relative_files(root):
    files = set()
    for path in root.rglob("*"):
        if path.is_file():
            files.add(path.relative_to(root).as_posix())
    return files


def compact_record(record):
    return {
        "path": record["destination"],
        "bytes": record["bytes"],
        "sha256": record["sha256"],
        "selected_date": record["selected_date"],
        "alternatives": record["alternatives"],
        "conflicts": record["conflicts"],
    }


def verify_catalog(path, header, records):
    result = {
        "path": str(path),
        "exists": path.is_file(),
        "sha256": None,
        "sha256_matches": False,
        "rows": 0,
        "complete": False,
        "errors": [],
    }
    if not path.is_file():
        result["errors"].append("catalog is missing")
        return result
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while block := stream.read(HASH_BLOCK_BYTES):
                digest.update(block)
        result["sha256"] = digest.hexdigest()
        result["sha256_matches"] = result["sha256"] == header["catalog_sha256"]
        if not result["sha256_matches"]:
            result["errors"].append("catalog SHA-256 mismatch")
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            first = stream.readline()
            if not first:
                raise ValueError("catalog is empty")
            catalog_header = json.loads(first)
            expected_header = {
                "version": VERSION,
                "plan_id": header["plan_id"],
                "files": len(records),
            }
            if catalog_header != expected_header:
                result["errors"].append("catalog header differs from export plan")
            for index, record in enumerate(records, 1):
                line = stream.readline()
                if not line:
                    result["errors"].append(
                        f"catalog ended before media row {index}")
                    break
                result["rows"] += 1
                if json.loads(line) != compact_record(record):
                    result["errors"].append(
                        f"catalog row {index} differs from export plan")
            if stream.readline():
                result["errors"].append("catalog contains extra rows")
    except (OSError, EOFError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        result["errors"].append(f"catalog cannot be read: {exc}")
    result["complete"] = not result["errors"] and result["rows"] == len(records)
    return result


def verify_archive(plan_path, target=None, output_dir=None, info_reader=volume_info,
                   time_reader=get_file_times):
    started_utc = utc_now()
    started = time.perf_counter()
    header, records = read_plan(plan_path)
    target = Path(target or header["target"]["root"]).resolve()
    actual_volume = info_reader(target)
    require_expected_volume(actual_volume, header["target"])
    archive_root = target / header["archive_directory"]
    if not archive_root.is_dir():
        raise FileNotFoundError(f"Archive directory is missing: {archive_root}")

    expected_media = {record["destination"] for record in records}
    catalog_name = header["catalog_file"]
    expected_files = expected_media | {catalog_name}
    actual_files = relative_files(archive_root)
    missing = sorted(expected_media - actual_files)
    extra = sorted(actual_files - expected_files)
    temporary = sorted(
        path for path in actual_files
        if path.casefold().endswith(TEMPORARY_SUFFIXES)
    )

    size_mismatches = []
    hash_mismatches = []
    timestamp_mismatches = []
    read_errors = []
    hashes_checked = 0
    bytes_read = 0
    timestamp_checked = 0
    creation_max_delta = 0
    modification_max_delta = 0
    progress = Progress(len(records), header["logical_bytes"])

    for record in records:
        relative = record["destination"]
        path = archive_root.joinpath(*PurePosixPath(relative).parts)
        if relative in missing:
            progress.finish_file()
            continue
        try:
            actual_size = path.stat().st_size
            if actual_size != record["bytes"]:
                size_mismatches.append({
                    "path": relative,
                    "expected": record["bytes"],
                    "actual": actual_size,
                })
            digest = file_sha256(path, progress)
            hashes_checked += 1
            bytes_read += actual_size
            if digest != record["sha256"]:
                hash_mismatches.append({
                    "path": relative,
                    "expected": record["sha256"],
                    "actual": digest,
                })
            if record.get("timestamp_ns") is not None:
                creation_delta, modification_delta = timestamp_deltas(
                    path, record["timestamp_ns"], time_reader=time_reader)
                timestamp_checked += 1
                creation_max_delta = max(creation_max_delta, creation_delta)
                modification_max_delta = max(modification_max_delta, modification_delta)
                if (creation_delta > CREATION_TOLERANCE_100NS or
                        modification_delta > MODIFICATION_TOLERANCE_100NS):
                    timestamp_mismatches.append({
                        "path": relative,
                        "creation_delta_ms": creation_delta / 10_000,
                        "modification_delta_ms": modification_delta / 10_000,
                    })
        except OSError as exc:
            read_errors.append({"path": relative, "error": str(exc)})
        progress.finish_file()

    catalog = verify_catalog(archive_root / catalog_name, header, records)
    success = not any((
        missing, extra, temporary, size_mismatches, hash_mismatches,
        timestamp_mismatches, read_errors, catalog["errors"],
    ))
    ended_utc = utc_now()
    report = {
        "version": VERSION,
        "phase": "verification",
        "status": "success" if success else "failed",
        "read_only": True,
        "started_utc": started_utc,
        "ended_utc": ended_utc,
        "duration_seconds": time.perf_counter() - started,
        "plan": str(Path(plan_path).resolve()),
        "plan_id": header["plan_id"],
        "hash_reference": "Phase 2 SHA-256 values preserved in the export plan",
        "target": str(target),
        "volume": actual_volume,
        "expected_media_files": len(records),
        "media_files_found": len(expected_media & actual_files),
        "hashes_checked": hashes_checked,
        "expected_logical_bytes": header["logical_bytes"],
        "bytes_read": bytes_read,
        "timestamps_checked": timestamp_checked,
        "creation_max_delta_ms": creation_max_delta / 10_000,
        "modification_max_delta_ms": modification_max_delta / 10_000,
        "missing_files": missing,
        "extra_files": extra,
        "temporary_files": temporary,
        "size_mismatches": size_mismatches,
        "hash_mismatches": hash_mismatches,
        "timestamp_mismatches": timestamp_mismatches,
        "read_errors": read_errors,
        "catalog": catalog,
        "error_count": sum(map(len, (
            missing, extra, temporary, size_mismatches, hash_mismatches,
            timestamp_mismatches, read_errors, catalog["errors"],
        ))),
    }
    report_path = None
    if output_dir is not None:
        output_dir = Path(output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        report_path = output_dir / f"verification-{stamp}.json"
        with report_path.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    return report, report_path


def parser():
    result = argparse.ArgumentParser(
        description="Independently verify an exported media archive in read-only mode.")
    result.add_argument("--plan", required=True, help="Path to Phase 4 plan.jsonl")
    result.add_argument("--target", help="Target volume root; defaults to the root in the plan")
    result.add_argument("--output-dir", default="reports", help="Local report directory")
    return result


def main():
    args = parser().parse_args()
    try:
        report, report_path = verify_archive(
            args.plan, target=args.target, output_dir=args.output_dir)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Verification stopped: {exc}")
        return 2
    print(f"Verification {report['status']}. Report: {report_path}")
    return 0 if report["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
