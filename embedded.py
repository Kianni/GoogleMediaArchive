"""Read embedded tags of one verified representative per SHA-256 with ExifTool."""

from collections import defaultdict
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path, PurePosixPath
import os
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from zipfile import ZipFile


@contextmanager
def reader(tool, directory):
    # One process for all batches. Generated ASCII basenames also avoid ARGFILE escaping.
    with TemporaryFile() as errors:
        proc = subprocess.Popen([tool, "-stay_open", "True", "-@", "-"], cwd=directory,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                                env={**os.environ, "LC_ALL": "C"})
        try:
            yield proc
        finally:
            if proc.poll() is None:
                try:
                    proc.stdin.write(b"-stay_open\nFalse\n")
                    proc.stdin.flush()
                except BrokenPipeError:
                    pass
            proc.stdin.close()
            proc.stdout.close()
            proc.wait()


def read_batch(proc, names):
    args = ["-j", "-G1", "-struct", "-api", "LargeFileSupport=1", *names, "-execute1"]
    proc.stdin.write(("\n".join(args) + "\n").encode("ascii"))
    proc.stdin.flush()
    lines = []
    while True:
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("ExifTool terminated before completing the batch")
        if line.strip() == b"{ready1}":
            break
        lines.append(line)
    rows = json.loads(b"".join(lines))
    tags = {r.pop("SourceFile"): {k: v for k, v in r.items()
                                  if not k.startswith("System:") and k != "ExifTool:ExifToolVersion"}
            for r in rows}
    if set(tags) != set(names):
        raise ValueError("ExifTool response did not cover the whole batch")
    return tags


def extract(groups, folder, target, tool):
    by_archive = defaultdict(list)
    for digest, group in groups.items():
        copy = group["copies"][0]
        by_archive[copy["archive"]].append((digest, copy))
    count = size = 0
    total = sum(g["bytes"] for g in groups.values())
    with TemporaryDirectory(prefix="takeout-tags-") as tmp, reader(tool, tmp) as proc, \
            target.open("x", encoding="utf-8") as out:
        directory = Path(tmp)

        def flush(names):
            for name, tags in read_batch(proc, names).items():
                digest = name.split(".")[0]
                out.write(json.dumps({"sha256": digest, "tags": tags}, ensure_ascii=False) + "\n")
                (directory / name).unlink()
            out.flush()

        for archive, items in by_archive.items():
            with ZipFile(folder / archive) as src:
                names = []
                batch_bytes = 0
                for digest, copy in items:
                    info = src.infolist()[copy["index"]]
                    if info.filename != copy["path"] or info.file_size != groups[digest]["bytes"]:
                        raise ValueError("ZIP directory differs from Phase 2")
                    if names and (len(names) >= 64 or batch_bytes + info.file_size > 256 * 1024**2):
                        flush(names)
                        names.clear()
                        batch_bytes = 0
                        print(f"Embedded {count}/{len(groups)}, {size / 2**30:.2f}/{total / 2**30:.2f} GiB",
                              flush=True)
                    name = digest + PurePosixPath(info.filename).suffix.lower()
                    check = hashlib.sha256()
                    with src.open(info) as member, (directory / name).open("xb") as temp:
                        while block := member.read(1024**2):
                            temp.write(block)
                            check.update(block)
                    if check.hexdigest() != digest:
                        raise ValueError("Media SHA-256 differs from Phase 2")
                    names.append(name)
                    batch_bytes += info.file_size
                    count += 1
                    size += info.file_size
                if names:
                    flush(names)
            print(f"{archive}: embedded {count}/{len(groups)}, {size / 2**30:.2f} GiB", flush=True)


def tag_file(groups, folder, output, tool):
    version = subprocess.check_output([tool, "-ver"], encoding="ascii",
                                      env={**os.environ, "LC_ALL": "C"}).strip()
    key = hashlib.sha256(("\n".join(sorted(groups)) + "\n" + version).encode("ascii")).hexdigest()
    path = output / f"embedded-v1-{key}.jsonl"
    if not path.exists():
        with TemporaryDirectory(dir=output) as tmp:
            pending = Path(tmp) / "embedded.jsonl"
            extract(groups, folder, pending, tool)
            pending.replace(path)
    return path, version
