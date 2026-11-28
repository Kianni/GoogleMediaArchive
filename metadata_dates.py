"""Capture-date candidates, ordered by source and compared at their actual precision."""

from datetime import date, datetime, timedelta, timezone
from itertools import combinations
import re

from inventory import NAME_DATE


ORDER = ("embedded_capture", "google_photo_taken", "container_created", "filename", "folder_year")
CAPTURE_TAGS = ("ExifIFD:DateTimeOriginal", "Keys:CreationDate", "UserData:DateTimeOriginal",
                "ItemList:ContentCreateDate", "RIFF:DateTimeOriginal", "XMP-exif:DateTimeOriginal")
CONTAINER_TAGS = ("QuickTime:CreateDate", "ASF:CreationDate")


def embedded_dates(tags):
    result = []
    for tag in (*CAPTURE_TAGS, *CONTAINER_TAGS):
        raw = tags.get(tag)
        if not isinstance(raw, str):
            continue
        match = re.fullmatch(r"(\d{4}):(\d\d):(\d\d) (\d\d:\d\d:\d\d)(\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?", raw)
        if not match:
            continue
        year, month, day, clock, fraction, zone = match.groups()
        if tag == "ExifIFD:DateTimeOriginal":
            zone = zone or tags.get("ExifIFD:OffsetTimeOriginal")
            sub = str(tags.get("ExifIFD:SubSecTimeOriginal", ""))
            if not fraction and sub.isdigit():
                fraction = "." + sub
        try:
            value = datetime.fromisoformat(f"{year}-{month}-{day}T{clock}{fraction or ''}{zone or ''}")
        except ValueError:
            continue
        result.append({"source": "embedded_capture" if tag in CAPTURE_TAGS else "container_created",
                       "value": value.isoformat(), "precision": "timestamp", "tag": tag, "raw": raw})
    return result


def google_date(doc, key):
    try:
        raw = doc["photoTakenTime"]["timestamp"]
        value = datetime.fromtimestamp(int(raw), timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    return {"source": "google_photo_taken", "value": value.isoformat(), "precision": "timestamp",
            "json": key, "raw": raw}


def path_dates(path, copy_id):
    dates = []
    for match in NAME_DATE.finditer(path.stem):
        y, _, m, d = match.groups()
        try:
            value = date(int(y), int(m), int(d))
        except ValueError:
            continue
        dates.append({"source": "filename", "value": value.isoformat(), "precision": "day",
                      "copy": copy_id})
    for part in path.parts[:-1]:
        match = re.fullmatch(r"Vuosi ((?:19|20)\d\d)", part)
        if match:
            dates.append({"source": "folder_year", "value": match[1], "precision": "year",
                          "copy": copy_id})
    return dates


def disagree(a, b):
    av, bv = a["value"], b["value"]
    if "year" in (a["precision"], b["precision"]):
        year, other = (a, b) if a["precision"] == "year" else (b, a)
        if other["source"] == "google_photo_taken":
            dt = datetime.fromisoformat(other["value"])
            return not ((dt - timedelta(hours=14)).year <= int(year["value"])
                        <= (dt + timedelta(hours=14)).year)
        return av[:4] != bv[:4]
    if "day" in (a["precision"], b["precision"]):
        # A filename describes a local day. A UTC timestamp may fall on an adjacent day.
        if a["precision"] == b["precision"]:
            return av != bv
        day, instant = (a, b) if a["precision"] == "day" else (b, a)
        dt = datetime.fromisoformat(instant["value"])
        if instant["source"] == "google_photo_taken":
            return not ((dt - timedelta(hours=14)).date().isoformat() <= day["value"]
                        <= (dt + timedelta(hours=14)).date().isoformat())
        return day["value"] != dt.date().isoformat()
    left, right = datetime.fromisoformat(av), datetime.fromisoformat(bv)
    if (left.tzinfo is None) != (right.tzinfo is None):
        aware, local = (right, left) if left.tzinfo is None else (left, right)
        delta = local - aware.astimezone(timezone.utc).replace(tzinfo=None)
        return abs(delta) > timedelta(hours=14)
    return left.replace(microsecond=0) != right.replace(microsecond=0)


def decide(candidates):
    if not candidates:
        return {"selected": None, "status": "unknown", "conflicts": []}
    best = min(ORDER.index(c["source"]) for c in candidates)
    peers = [i for i, c in enumerate(candidates) if ORDER.index(c["source"]) == best]
    # Prefer a known offset when two capture tags carry the same level of evidence.
    chosen = next((i for i in peers if candidates[i]["precision"] == "timestamp" and
                   datetime.fromisoformat(candidates[i]["value"]).tzinfo is not None), peers[0])
    conflicts = []
    review = False
    for i, j in combinations(range(len(candidates)), 2):
        if disagree(candidates[i], candidates[j]):
            conflicts.append([i, j])
            if i in peers and j in peers and candidates[i]["value"][:10] != candidates[j]["value"][:10]:
                review = True
    return {"selected": None if review else chosen,
            "status": "review" if review else "selected", "conflicts": conflicts}
