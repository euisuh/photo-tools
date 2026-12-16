"""Pure event proposals; callers exclude existing titled folders."""

from .exif import timestamp
from .geo import haversine, valid_gps


def cluster(files, gap_hours, distance_km):
    if gap_hours < 0 or distance_km < 0:
        raise ValueError("Cluster thresholds cannot be negative")
    groups = []
    previous_gps = None
    previous_time = None
    for record in sorted(files, key=lambda r: timestamp(r["taken_utc"])):
        taken = timestamp(record["taken_utc"])
        gps = (record.get("lat"), record.get("lon"))
        has_gps = valid_gps(*gps)
        split = previous_time is not None and (taken - previous_time).total_seconds() > gap_hours * 3600
        if has_gps and previous_gps and haversine(*previous_gps, *gps) > distance_km:
            split = True
        if not groups or split:
            groups.append([])
            previous_gps = None
        groups[-1].append(record)
        if has_gps:
            previous_gps = gps
        previous_time = taken
    return groups


def propose(cluster, min_files):
    if not cluster:
        raise ValueError("Cannot name an empty cluster")
    taken = min(timestamp(r["taken_utc"]) for r in cluster)
    dump = len(cluster) < min_files
    def values(record):
        return [t if isinstance(t, str) else t[0] for t in record.get("tags", [])]
    pa = all("origin:pa" in values(r) for r in cluster)
    if dump:
        name = f"{taken.year}-Q{(taken.month - 1) // 3 + 1}{' Pa' if pa else ''} Dump"
    else:
        places = sorted({t.split(":", 1)[1] for r in cluster for t in values(r) if t.startswith("place:")})
        name = f"{taken:%Y-%m-%d} {places[0] if len(places) == 1 else '?'} ?"
    return {"name": name, "dump": dump}
