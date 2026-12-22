"""Deterministic metadata-only tag proposals."""

from bisect import bisect_left
import csv
from pathlib import PurePosixPath
import re
from .config import nfc, slug, PHOTO_EXTS, VIDEO_EXTS, RAW_EXTS
from .exif import timestamp
from .geo import country_slug, valid_gps


def load_places(path):
    with open(path, encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def folder_hints(rel, places):
    folder = nfc(str(PurePosixPath(rel).parent)).casefold()
    result = {}
    for row in places:
        token = nfc(row["token"]).casefold()
        hangul = re.search(r"[가-힣]", token)
        if (token in folder) if hangul else re.search(r"(?<![^\W_])" + re.escape(token) + r"(?![^\W_])", folder):
            for namespace in ("country", "place"):
                if row.get(namespace):
                    result[namespace] = slug(row[namespace])
    return result


def tags_for(record, folder_hints, neighbours):
    path = PurePosixPath(nfc(record.get("rel", record.get("rel_nfc", ""))))
    hints = folder_hints or {}
    tags = []

    def add(tag, conf="high", src="rule"):
        if tag not in [t[0] for t in tags]:
            tags.append((tag, conf, src))

    ext = path.suffix.lower()[1:]
    screenshot = path.name.startswith(("Screenshot", "스크린샷", "WIN_")) or any(p.endswith("Screenshots") for p in path.parts[:-1])
    if screenshot or (ext == "png" and not record.get("model")):
        add("kind:screenshot", "high" if screenshot else "medium")
    else:
        kind = "photo" if ext in PHOTO_EXTS else "video" if ext in VIDEO_EXTS else "raw" if ext in RAW_EXTS else None
        if kind:
            add("kind:" + kind)
    if any(re.search(r"(^| )Pa( |$)", part) for part in path.parts):
        add("origin:pa")
    for prefix, origin in (("KakaoTalk_", "kakaotalk"), ("WhatsApp", "whatsapp"), ("SNOW_", "snow"), ("beauty_", "snow")):
        if path.stem.startswith(prefix):
            add("origin:" + origin)
    if "merge" in path.stem.lower():
        add("origin:merge-export")
    if record.get("model") and slug(record["model"]):
        add("device:" + slug(record["model"]))
    statuses = {"QUARANTINE_PA_DUPES": "quarantine-dupe", "_Non-media": "non-media", "_Unsorted": "unsorted", "0000": "no-date"}
    if path.parts and path.parts[0] in statuses:
        add("status:" + statuses[path.parts[0]])
    location = {}
    cities = record.get("cities")
    if cities is not None and valid_gps(record.get("lat"), record.get("lon")):
        city, cc, _ = cities.nearest(record["lat"], record["lon"])
        location = {"country": country_slug(cc), "place": city}
        for namespace, value in location.items():
            add(f"{namespace}:{value}", "high", "gps")
        if any(hints.get(k) and hints[k] != v for k, v in location.items()):
            add("status:needs-review")
    elif hints:
        location = {k: slug(hints[k]) for k in ("country", "place") if hints.get(k)}
        for namespace, value in location.items():
            add(f"{namespace}:{value}", "medium", "folder")
    elif neighbours:
        if not isinstance(neighbours, GPSNeighbours):
            neighbours = GPSNeighbours(neighbours)
        for tag, _, _ in neighbours.nearest(path, timestamp(record.get("taken_utc")),
                                             record.get("neighbour_hours", 3)):
            add(tag, "medium", "nbr")
            namespace, value = tag.split(":", 1)
            location[namespace] = value
    if not location:
        add("status:needs-review")
    return tags


class GPSNeighbours:
    def __init__(self, records):
        buckets = {}
        for record in records:
            tags = [t for t in record.get("tags", []) if t[2] == "gps" and t[0].startswith(("country:", "place:"))]
            taken = timestamp(record.get("taken_utc")) if tags else None
            if taken is None:
                continue
            path = PurePosixPath(nfc(record.get("rel", record.get("rel_nfc", ""))))
            by_time = buckets.setdefault((path.parent, bool(taken.tzinfo)), {})
            candidate = str(path), tags
            if taken not in by_time or candidate < by_time[taken]:
                by_time[taken] = candidate
        self.buckets = {key: (sorted(by_time), by_time) for key, by_time in buckets.items()}

    def nearest(self, path, taken, hours):
        if taken is None:
            return []
        times, by_time = self.buckets.get((path.parent, bool(taken.tzinfo)), ([], {}))
        i = bisect_left(times, taken)
        candidates = [(abs((taken - t).total_seconds()), *by_time[t]) for t in times[max(0, i - 1):i + 1]]
        if candidates:
            delta, _, tags = min(candidates)
            if delta <= hours * 3600:
                return tags
        return []
