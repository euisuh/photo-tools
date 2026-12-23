"""SQLite inventory; media are only read."""

from contextlib import closing
import sqlite3
from pathlib import Path
from .config import media_files, nfc, safe_output, same_mtime
from .metadata import check_file
from .sync import digest, target_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS file(
 id INTEGER PRIMARY KEY, root TEXT, rel_nfc TEXT, size INT, mtime INT,
 sha256 TEXT NULL, taken_utc TEXT NULL, tz TEXT NULL, lat REAL NULL,
 lon REAL NULL, model TEXT NULL, w INT, h INT, kind TEXT, taken_local TEXT NULL,
 UNIQUE(root,rel_nfc));
CREATE TABLE IF NOT EXISTS tag(
 file_id INT, tag TEXT, conf TEXT CHECK(conf IN('high','medium','low')),
 src TEXT, PRIMARY KEY(file_id,tag,src));
CREATE TABLE IF NOT EXISTS event(
 folder_rel TEXT PRIMARY KEY, start_utc, end_utc, country, place, title, n INT);
CREATE TABLE IF NOT EXISTS volume(root TEXT PRIMARY KEY, name TEXT, uuid TEXT);
"""


def connect(path, roots=()):
    path = safe_output(path, roots)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    columns = {r[1] for r in connection.execute("PRAGMA table_info(file)")}
    if "sha256" in columns:
        connection.execute("CREATE INDEX IF NOT EXISTS file_sha256 ON file(sha256)")
    if "taken_local" not in columns:
        # camera-local taken time recorded by ingest; grouping uses it when there is no filename prefix
        connection.execute("ALTER TABLE file ADD COLUMN taken_local TEXT NULL")
    return connection


def index(connection, root, records=(), mtime_tolerance=0):
    root = Path(root).resolve()
    metadata = {nfc(r.get("rel", r.get("rel_nfc"))): r for r in records}
    count = 0
    seen = set()
    with connection:
        for path in media_files(root):
            rel = nfc(path.relative_to(root).as_posix())
            if rel in seen:
                raise ValueError(f"NFC path collision: {rel}")
            seen.add(rel)
            stat = path.stat()
            old = connection.execute("SELECT * FROM file WHERE root=? AND rel_nfc=?", (str(root), rel)).fetchone()
            mtime = int(stat.st_mtime)
            equal_time = same_mtime(mtime, old["mtime"]) if old and mtime_tolerance == 2 else old and mtime == old["mtime"]
            unchanged = old and old["size"] == stat.st_size and equal_time
            meta = metadata.get(rel, {})
            fields = ("taken_utc", "tz", "lat", "lon", "model", "w", "h", "taken_local")
            values = [meta.get(k, old[k] if unchanged else None) for k in fields]
            connection.execute("""INSERT INTO file(root,rel_nfc,size,mtime,sha256,taken_utc,tz,lat,lon,model,w,h,taken_local,kind)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(root,rel_nfc) DO UPDATE SET
                size=excluded.size,mtime=excluded.mtime,sha256=excluded.sha256,
                taken_utc=excluded.taken_utc,tz=excluded.tz,lat=excluded.lat,lon=excluded.lon,
                model=excluded.model,w=excluded.w,h=excluded.h,taken_local=excluded.taken_local,kind=excluded.kind""",
                (str(root), rel, stat.st_size, mtime, old["sha256"] if unchanged else None,
                 *values, old["kind"] if unchanged else None))
            if old and not unchanged:
                connection.execute("DELETE FROM tag WHERE file_id=?", (old["id"],))
            count += 1
    return count


def transfer_capture_times(path, roots, views):
    """Fill master inventory from matching ingested content on mounted volumes."""
    path = safe_output(path, roots.values())
    if not path.is_file():
        return
    check_file(path.stat(), path)
    master = roots["master"]
    with closing(connect(path, roots.values())) as con, con:
        dates = {}
        for vol, root in roots.items():
            if vol == "master":
                continue
            for rel, sha, local in con.execute("SELECT rel_nfc,sha256,taken_local FROM file "
                                               "WHERE root=? AND taken_local IS NOT NULL", (str(root),)):
                held = views[vol].held.get(nfc(rel).lower())
                if held and held[1] == sha:
                    dates.setdefault(sha, set()).add(local)
        if not dates:
            return
        known = set(map(tuple, con.execute("SELECT rel_nfc,sha256 FROM file "
                                          "WHERE root=? AND taken_local IS NOT NULL", (str(master),))))
        directories = {}
        for sha, times in dates.items():
            if len(times) != 1:
                continue
            for rel in views["master"].shas.get(sha, ()):
                if (rel, sha) in known:
                    continue
                photo = target_path(master, rel, directories)
                info = photo.stat()
                if digest(photo) != sha:
                    continue
                old = con.execute("SELECT id,sha256 FROM file WHERE root=? AND rel_nfc=?",
                                  (str(master), rel)).fetchone()
                if old and old["sha256"] != sha:
                    con.execute("DELETE FROM tag WHERE file_id=?", (old["id"],))
                    con.execute("DELETE FROM file WHERE id=?", (old["id"],))
                con.execute("INSERT INTO file(root,rel_nfc,size,mtime,sha256,taken_local) VALUES(?,?,?,?,?,?) "
                            "ON CONFLICT(root,rel_nfc) DO UPDATE SET taken_local=excluded.taken_local, "
                            "size=excluded.size,mtime=excluded.mtime",
                            (str(master), rel, info.st_size, int(info.st_mtime), sha, next(iter(times))))


def remember_roots(connection, roots, ids):
    """Record which volume each mounted root is, so a later mount-path change maps exactly."""
    with connection:
        connection.executemany("INSERT OR REPLACE INTO volume VALUES(?,?,?)",
                               [(str(r), n, ids[n]["uuid"]) for n, r in roots.items() if n in ids])


def stale_roots(db_path, roots, ids, hints=None, explicit=None):
    """Read-only. ([(old_root, new_root, name, rows)], [unmapped old roots]) for file.root values
    that are not a currently mounted root. A stale root maps to a volume only exactly: by the
    volume table (uuid recorded earlier), a [roots] hint naming that path, or an explicit
    {old_root: name}. Never by sampling: the drives mirror each other."""
    db_path = Path(db_path)
    if not db_path.exists():
        return [], []
    con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='file'").fetchone():
            return [], []
        has_volume = con.execute("SELECT 1 FROM sqlite_master WHERE name='volume'").fetchone()
        known = dict(con.execute("SELECT root, uuid FROM volume")) if has_volume else {}
        stored = con.execute("SELECT root, count(*) FROM file GROUP BY root").fetchall()
    finally:
        con.close()
    current = {str(r): ids[n]["uuid"] for n, r in roots.items() if n in ids}
    by_uuid = {i["uuid"]: n for n, i in ids.items() if n in roots}
    by_hint = {str(Path(v).expanduser()): n for n, v in (hints or {}).items() if v and n in roots}
    moves, unmapped = [], []
    for old in known.keys() & current.keys():
        if known[old] != current[old]:
            raise ValueError(f"photos.db records drive uuid {known[old]} at {old}, "
                             f"but mounted drive uuid is {current[old]}")
    mounted = {str(r) for r in roots.values()}
    for old, rows in stored:
        if old in mounted:
            continue
        u = known.get(old)
        name = (explicit or {}).get(old) or by_uuid.get(u) or by_hint.get(old)
        if u and name in roots and ids[name]["uuid"] != u:
            raise ValueError(f"photos.db rows under {old} belong to drive uuid {u}, but {name} is drive uuid "
                             f"{ids[name]['uuid']}; refusing to map them (check [roots] hints / --from)")
        if name in roots:
            moves.append((old, str(roots[name]), name, rows))
        else:
            unmapped.append(old)  # volume not plugged, or not identifiable: left alone
    return moves, unmapped


def rehome(db_path, moves, roots, ids, apply=False):
    """Rewrite file.root for each stale root. Refuses when rows already exist under the new root
    for the same rel (they would be duplicates) or two old roots map to one volume."""
    targets = [new for _, new, _, _ in moves]
    if len(set(targets)) != len(targets):
        raise ValueError("two stored roots map to the same mounted volume; fix by hand")
    if not Path(db_path).exists() or not moves:
        print("rehome-root: nothing to do")
        return  # never creates a database
    con = sqlite3.connect(db_path) if apply else sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True)
    try:
        has_volume = con.execute("SELECT 1 FROM sqlite_master WHERE name='volume'").fetchone()
        known = dict(con.execute("SELECT root, uuid FROM volume")) if has_volume else {}
        for old, new, name, rows in moves:
            if known.get(old) and known[old] != ids[name]["uuid"]:  # never rows of one drive onto another
                raise ValueError(f"{old} is drive uuid {known[old]}, {name} is {ids[name]['uuid']}; refusing")
            clash = con.execute("SELECT count(*) FROM file a JOIN file b ON a.rel_nfc=b.rel_nfc "
                                "WHERE a.root=? AND b.root=?", (old, new)).fetchone()[0]
            if clash:
                raise ValueError(f"{clash} rows exist under both {old} and {new}; refusing to merge")
            print(f"{'rehomed' if apply else 'would rehome'} {rows} rows of {name}: {old} -> {new}")
        if apply:
            con.executescript(SCHEMA)
            with con:
                for old, new, _, _ in moves:
                    con.execute("UPDATE file SET root=? WHERE root=?", (new, old))
                    con.execute("DELETE FROM volume WHERE root=?", (old,))
            con.row_factory = sqlite3.Row
            remember_roots(con, roots, ids)
    finally:
        con.close()


def require_current_roots(cfg):
    """Refuse to run on a photos.db whose rows point at an old mount path: treating them as
    missing would re-ingest and duplicate."""
    moves, unmapped = stale_roots(cfg["paths"]["index_db"], cfg["roots"], cfg.get("volume_ids", {}),
                                  cfg.get("root_hints"))
    if moves:
        lines = "; ".join(f"{name}: {old} -> {new} ({rows} rows)" for old, new, name, rows in moves)
        raise ValueError(f"photos.db stores volumes under old mount paths ({lines}). "
                         "Run `python3 -m phototools rehome-root` to review, then `rehome-root --apply`.")
    if unmapped and Path(cfg["paths"]["index_db"]).exists():
        con = sqlite3.connect(Path(cfg["paths"]["index_db"]).as_uri() + "?mode=ro", uri=True)
        try:
            empty = [n for n, r in cfg["roots"].items()
                     if not con.execute("SELECT 1 FROM file WHERE root=? LIMIT 1", (str(r),)).fetchone()]
        finally:
            con.close()
        if "master" in empty:  # master's rows are probably under an old path nobody can identify
            raise ValueError(f"photos.db has no rows for master at {cfg['roots']['master']} but has rows under "
                             f"unmounted {', '.join(unmapped)}. If one of those is master's old path, run "
                             "`python3 -m phototools rehome-root --from OLD --to master` (dry run, then --apply).")


def save_tags(connection, file_id, tags):
    connection.execute("DELETE FROM tag WHERE file_id=? AND src!='ml'", (file_id,))
    connection.executemany("INSERT OR REPLACE INTO tag VALUES(?,?,?,?)", [(file_id, *tag) for tag in tags])
    kind = next((tag.split(":", 1)[1] for tag, _, _ in tags if tag.startswith("kind:")), None)
    connection.execute("UPDATE file SET kind=? WHERE id=?", (kind, file_id))
