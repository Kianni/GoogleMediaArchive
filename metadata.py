"""Catalogue Takeout metadata locally, preserving every JSON and media occurrence."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
from zipfile import ZipFile, ZIP_DEFLATED

import deduplicate
import embedded
from inventory import in_trash
from metadata_dates import ORDER, decide, embedded_dates, google_date, path_dates


def match_json(path, doc, paths, names):
    base = re.sub(r"\.supplemental-metadata(\(\d+\))?$", lambda m: m[1] or "",
                  path.stem, flags=re.I)
    numbered = re.sub(r"^(.*)(\.[^.()]+)(\(\d+\))$", r"\1\3\2", base)
    choices = list(paths.get(path.parent / base, []))
    method = "name"
    if numbered != base:
        choices.extend(paths.get(path.parent / numbered, []))
        method = "numbered"
    title = doc.get("title")
    if not choices and numbered == base and isinstance(title, str) and PurePosixPath(title).name == title:
        choices = paths.get(path.parent / title, [])
        method = "title"
    if len(choices) == 1:
        return method, choices
    if choices:
        return "ambiguous", choices
    return "unmatched", names.get(title, []) if isinstance(title, str) else []


def collect_json(folder, archives, groups, bundle):
    paths, names = defaultdict(list), defaultdict(list)
    for group in groups.values():
        for c in group["copies"]:
            p = PurePosixPath(c["path"])
            ref = f"{c['archive']}#{c['index']}"
            c["id"] = ref
            paths[p].append(ref)
            names[p.name].append(ref)
    docs, taken = {}, {}
    matches, albums = defaultdict(list), defaultdict(list)
    with ZipFile(bundle, "x", compression=ZIP_DEFLATED) as out:
        for n, arc in enumerate(archives, 1):
            with ZipFile(folder / arc) as src:
                for i, entry in enumerate(src.infolist()):
                    p = PurePosixPath(entry.filename)
                    if p.suffix.lower() != ".json" or entry.is_dir() or in_trash(p):
                        continue
                    key = f"{n:02d}/{i}.json"
                    raw = src.read(entry)
                    out.writestr(key, raw)
                    row = {"archive": arc, "path": entry.filename, "index": i,
                           "sha256": hashlib.sha256(raw).hexdigest()}
                    docs[key] = row
                    try:
                        doc = json.loads(raw)
                    except (UnicodeError, ValueError) as exc:
                        row.update(kind="invalid", error=str(exc))
                        continue
                    if p.name.lower() == "metadata.json" and isinstance(doc, dict) and "photoTakenTime" not in doc:
                        row.update(kind="album", title=doc.get("title"))
                        albums[p.parent].append(key)
                    elif isinstance(doc, dict) and ("photoTakenTime" in doc or
                            ".supplemental-metadata" in p.name.lower() or "creationTime" in doc):
                        method, candidates = match_json(p, doc, paths, names)
                        row.update(kind="media", match=method, candidates=candidates)
                        if method in ("name", "numbered", "title"):
                            matches[candidates[0]].append(key)
                            taken[key] = google_date(doc, key)
                    else:
                        row["kind"] = "other"
            print(f"JSON {n}/{len(archives)} archives, {len(docs)} documents", flush=True)
    for group in groups.values():
        for c in group["copies"]:
            p = PurePosixPath(c["path"])
            c["json"] = matches.get(c["id"], [])
            c["albums"] = albums.get(p.parent, [])
            if p.stem.casefold().endswith("-muokattu"):
                original = p.with_name(p.stem[:-len("-muokattu")] + p.suffix)
                c["possible_originals"] = paths.get(original, [])
    return docs, taken


def save_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def catalogue(groups, tags_path, taken, output):
    by_source, years = Counter(), Counter()
    unknown = review = conflicts = errors = warnings = edited = 0
    seen = set()
    with tags_path.open(encoding="utf-8") as src, output.open("x", encoding="utf-8") as out:
        for line in src:
            row = json.loads(line)
            digest = row["sha256"]
            if digest in seen:
                raise ValueError("Repeated embedded metadata record")
            seen.add(digest)
            group = groups[digest]
            tags = row["tags"]
            errors += int(any(k.endswith(":Error") for k in tags))
            warnings += int(any(k.endswith(":Warning") for k in tags))
            candidates = embedded_dates(tags)
            for c in group["copies"]:
                candidates.extend(taken[k] for k in c["json"] if taken[k])
                candidates.extend(path_dates(PurePosixPath(c["path"]), c["id"]))
            decision = decide(candidates)
            if decision["selected"] is not None:
                selected = candidates[decision["selected"]]
                by_source[selected["source"]] += 1
                years[selected["value"][:4]] += 1
            unknown += decision["status"] == "unknown"
            review += decision["status"] == "review"
            conflicts += bool(decision["conflicts"])
            edited += any("possible_originals" in c for c in group["copies"])
            record = {"sha256": digest, **group, "candidates": candidates, **decision}
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
    if seen != groups.keys():
        raise ValueError("Embedded metadata coverage differs from Phase 2")
    return {"unique_files": len(groups), "unique_bytes": sum(g["bytes"] for g in groups.values()),
            "sources": {source: by_source[source] for source in ORDER}, "years": dict(sorted(years.items())),
            "without_candidates": unknown, "needs_date_review": review,
            "without_selected_date": unknown + review, "conflicting_files": conflicts,
            "edited_unique_files": edited, "exiftool_errors": errors, "exiftool_warnings": warnings}


def run(folder, output, tool):
    output.mkdir(parents=True, exist_ok=True)
    snapshot = deduplicate.run(folder, output)
    if snapshot["error_count"] or not snapshot["inventory_matches"]:
        raise ValueError("Phase 2 inventory mismatch or read errors")
    groups = snapshot["groups"]
    archives = [a["archive"] for a in snapshot["archives"]]
    identities = {name: deduplicate.fingerprint(folder / name) for name in archives}
    tags, version = embedded.tag_file(groups, folder, output, tool)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = output / f"metadata-{stamp}"
    target.mkdir()
    docs, taken = collect_json(folder, archives, groups, target / "original-json.zip")
    save_json(target / "json-index.json", docs)
    summary = catalogue(groups, tags, taken, target / "media.jsonl")
    if any(deduplicate.fingerprint(folder / name) != identity for name, identity in identities.items()):
        raise ValueError("Source archives changed during cataloguing")
    summary.update(archives=archives, exiftool_version=version, embedded_file="../" + tags.name,
                   json_files=len(docs), json_kinds=dict(Counter(d["kind"] for d in docs.values())),
                   json_matching=dict(Counter(d["match"] for d in docs.values() if "match" in d)),
                   media_occurrences=snapshot["processed_files"],
                   occurrences_with_json=sum(bool(c["json"]) for g in groups.values() for c in g["copies"]),
                   edited_occurrences=sum("possible_originals" in c for g in groups.values() for c in g["copies"]),
                   preliminary=snapshot["preliminary"] or bool(summary["exiftool_errors"]) or
                               any(d["kind"] == "invalid" for d in docs.values()))
    save_json(target / "summary.json", summary)
    return target, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(r"C:\PhotoArchive"))
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent / "reports")
    parser.add_argument("--exiftool", default="exiftool")
    args = parser.parse_args()
    tool = shutil.which(args.exiftool)
    if not tool:
        parser.exit(2, "ExifTool not found. See README.md or pass --exiftool PATH.\n")
    target, summary = run(args.source, args.output_dir, str(Path(tool).resolve()))
    print(json.dumps(summary, indent=2))
    print(f"Report: {target / 'summary.json'}")
    if summary["exiftool_errors"] or summary["json_kinds"].get("invalid"):
        parser.exit(1, "Catalogue saved with metadata read errors. See summary.json.\n")


if __name__ == "__main__":
    main()
