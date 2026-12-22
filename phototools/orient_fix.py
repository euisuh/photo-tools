"""Pre-2010 orientation fixes: `orient-review` (read-only contact sheet) and `orient-apply` (master only).

The CLIP scorer (orient.py) writes orient/scan.csv (id,rel,class,conf; class k = CCW quarter turns to
upright). `review` renders low-confidence candidates as one local HTML sheet whose Export button gives
orient_decisions.csv (path,sha256,action,rotation; action accept|flip). `apply` edits only the EXIF
Orientation tag on the master, after copying the original into _index/quarantine/, and logs a ledger
`replace` row plus _index/orient_journal.csv so every drive follows at its next union sync.
"""

import base64
import csv
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unicodedata

from . import config
from .ledger import HEX, add_row
from .metadata import atomic_output, metadata_open, writer_lock
from .regroup import FILES, IDX, now, rd, wr
from .sync import check_root, digest, target_path
from .union import fold, move_exclusive, quarantine, state_row

ROT = {1: "ccw90", 2: "180", 3: "cw90"}        # scan class -> proposed rotation
EXIF = {"ccw90": "8", "180": "3", "cw90": "6"}  # rotation -> EXIF Orientation value
FLIP = {"ccw90": "cw90", "cw90": "ccw90"}      # 180 has no opposite
# journal state machine per (path, old sha): started -> edited -> ledgered -> done; side exits failed, aborted, undone
ACTIVE = ("started", "edited", "ledgered", "done")
UNDO_STATES = ("undo_started", "restored", "undo_ledgered")  # undo: undo_started -> restored -> undo_ledgered -> undone
# side exits: failed/aborted (media untouched or put back), conflict/aborted-conflict (someone else wrote the path; left for a human)
JOURNAL = ["ts", "status", "path", "old_sha256", "new_sha256", "tag_before", "tag_after", "rotation", "quarantine"]
DEFAULT_ORIENT = Path("~/Documents/photo-tools/orient").expanduser()
DEFAULT_OUT = Path("~/Documents/photo-tools/reports/orient_review_pre2010.html").expanduser()


def nfc(s):
    return unicodedata.normalize("NFC", s)


def exiftool(*args):
    return subprocess.run(["exiftool", *args], capture_output=True)


def tag_of(path):
    return exiftool("-n", "-s3", "-Orientation", str(path)).stdout.decode().strip() or "none"


def other_tags(path):
    """Every tag except Orientation and file-system ones: must survive an edit."""
    # Offset/Start tags are pointers into the file: rewriting the EXIF header moves them by a byte while the bytes
    # they point at stay equal, so the thumbnail payload is compared by hash instead.
    tags = exiftool("-a", "-G1", "-s", "-n", "-x", "Orientation", "-x", "File:all", "-x", "ExifTool:all",
                    "-x", "System:all", "-x", "ThumbnailOffset", "-x", "PreviewImageStart", "-x", "JpgFromRawStart",
                    "-x", "OtherImageStart", str(path)).stdout
    thumb = hashlib.sha256(exiftool("-b", "-ThumbnailImage", str(path)).stdout).hexdigest()
    return tags + f"[payload]       ThumbnailImageSha256 : {thumb}\n".encode()


# ---------------------------------------------------------------- review

def candidates(orient_dir, lo, hi, before):
    """(rel, rotation, score) for pre-`before` files scored lo<=conf<hi, plus proposals, not yet applied."""
    orient_dir = Path(orient_dir)
    applied = set()
    if (orient_dir / "applied.csv").exists():
        with (orient_dir / "applied.csv").open(encoding="utf-8") as f:
            for r in csv.reader(f):
                if len(r) > 2 and r[2] == "ok":
                    applied.update((nfc(r[1]), nfc(f"{r[1]},{r[2]}")))  # a rel with a comma was split by the old journal
    out = {}
    for name, keep in (("scan.csv", lambda c, conf: c != 0 and lo <= conf < hi), ("proposals.csv", lambda c, conf: c != 0)):
        path = orient_dir / name
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as f:
            for r in csv.reader(f):
                if len(r) < 4:
                    continue
                rel, k, conf = nfc(r[1]), int(r[2]), float(r[3])
                if rel[:4] < before and rel not in applied and keep(k, conf) and k in ROT:
                    out[rel] = (rel, ROT[k], conf)
    return sorted(out.values(), key=lambda t: -t[2])


def thumb(path):
    """Small base64 JPEG as the file is currently displayed; media is only read. Embedded EXIF thumbnail
    first (tiny read), sips otherwise; "" when neither works."""
    if tag_of(path) in ("none", "1"):  # an embedded thumbnail is stored unrotated, so only trust it then
        b = exiftool("-b", "-ThumbnailImage", str(path)).stdout
        if b[:2] == b"\xff\xd8":
            return base64.b64encode(b).decode()
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "t.jpg"
        subprocess.run(["sips", "-Z", "160", "-s", "format", "jpeg", str(path), "--out", str(out)], capture_output=True)
        return base64.b64encode(out.read_bytes()).decode() if out.exists() else ""


def moved(db, rel):
    name = rel.rsplit("/", 1)[-1]
    rows = db.execute("SELECT rel_nfc FROM file WHERE rel_nfc LIKE ? ESCAPE '\\'", ("%/" + name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"),)).fetchall() if db else []
    rows = [r[0] for r in rows if r[0].rsplit("/", 1)[-1] == name]
    if len(rows) != 1:
        raise OSError(f"not found at {rel}, {len(rows)} index matches by name")
    return rows[0]


def sha_of(db, master, rel, path):
    if db is not None:
        row = db.execute("SELECT sha256 FROM file WHERE rel_nfc=? AND sha256 IS NOT NULL", (rel,)).fetchone()
        if row:
            return row[0]
    return digest(path)


def review(cfg, orient_dir=DEFAULT_ORIENT, out=DEFAULT_OUT, lo=0.5, hi=0.9, before="2010", page=150):
    import sqlite3
    master = check_root(cfg["roots"]["master"])
    db = sqlite3.connect(cfg["paths"]["index_db"]) if Path(cfg["paths"]["index_db"]).exists() else None
    cand, tiles, t0 = candidates(orient_dir, lo, hi, before), [], time.time()
    for i, (rel, rot, score) in enumerate(cand):
        try:
            try:
                p = target_path(master, rel)
                if not p.is_file():
                    raise OSError
            except OSError:  # regrouped since the scan: same file name, unique in the index
                rel = moved(db, rel)
                p = target_path(master, rel)
            tiles.append({"p": rel, "s": sha_of(db, master, rel, p), "r": rot, "c": round(score, 3), "t": thumb(p)})
        except (OSError, ValueError) as error:
            print(f"skip {rel}: {error}")
        if i % 200 == 199:
            print(f"{i + 1}/{len(cand)} thumbnails, {time.time() - t0:.0f}s", flush=True)
    out = config.safe_output(out, cfg["roots"].values())
    out.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(tiles, ensure_ascii=False).replace("</", "<\\/")
    with atomic_output(out) as stream:
        stream.write(PAGE.replace("__DATA__", data).replace("__PAGE__", str(page)))
    print(f"orient-review: {len(tiles)} tiles in {time.time() - t0:.0f}s -> {out}")
    return len(tiles)


PAGE = """<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>방향 검토 2010년 이전</title>
<style>
body{font:14px/1.5 system-ui,sans-serif;margin:0;padding:0 16px 24px;background:#fff;color:#111;word-break:keep-all}
header{position:sticky;top:0;background:#fff;border-bottom:1px solid #ccc;padding:8px 0;z-index:1}
h1{font-size:16px;margin:0 0 4px}
button{font:inherit;padding:4px 10px;border:1px solid #666;background:#f4f4f4;color:#111;border-radius:3px}
#grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(172px,1fr));gap:10px;margin-top:10px}
.t{border:1px solid #ccc;padding:6px;border-radius:3px}.t.a{border-color:#0a6;background:#eefaf4}.t.f{border-color:#b60;background:#fdf3e8}
.box{width:100%;aspect-ratio:1;overflow:hidden;display:flex;align-items:center;justify-content:center;background:#eee}
.box img{max-width:100%;max-height:100%;transition:transform .15s}
.n{font-size:12px;overflow-wrap:anywhere;margin:4px 0}.m{font-size:12px;color:#444}
label{display:block;font-size:13px}
</style>
<header><h1>방향 검토 (2010년 이전, 현재 표시 방향)</h1>
<div>선택 <b id="cnt">0</b> / 전체 <span id="tot"></span> · 페이지 <span id="pg"></span>
<button id="prev">이전</button> <button id="next">다음</button> <button id="all">이 페이지 전체 적용</button>
<button id="exp">orient_decisions.csv 내려받기</button></div>
<div class="m">적용 = 제안 회전을 적용하면 이렇게 보입니다. 유지 = 변경 없음(기본). 반대 = 제안과 반대 방향(180도는 불가). 내려받기에는 적용/반대로 고른 항목만 들어갑니다.</div></header>
<div id="grid"></div>
<script id="d" type="application/json">__DATA__</script>
<script>
var D=JSON.parse(document.getElementById('d').textContent),PER=__PAGE__,pg=0,S={};
var DEG={cw90:90,ccw90:-90,"180":180},OPP={cw90:"ccw90",ccw90:"cw90"};
function eff(i){var a=S[i]||"keep",r=D[i].r;return a=="accept"?r:a=="flip"?OPP[r]:null}
function cls(i){return"t "+({accept:"a",flip:"f"}[S[i]]||"")}
function draw(){var g=document.getElementById('grid');g.innerHTML="";var s=pg*PER,e=Math.min(D.length,s+PER);
for(let i=s;i<e;i++){var d=D[i],t=document.createElement('div');t.className=cls(i);t.id="t"+i;
var o=document.createElement('div');o.className='box';var im=document.createElement('img');im.alt="";
if(d.t)im.src="data:image/jpeg;base64,"+d.t;im.id="i"+i;var r=eff(i);if(r)im.style.transform="rotate("+DEG[r]+"deg)";o.appendChild(im);t.appendChild(o);
var n=document.createElement('div');n.className='n';n.textContent=d.p.split('/').pop();n.title=d.p;t.appendChild(n);
var m=document.createElement('div');m.className='m';m.textContent="제안 "+d.r+" · 점수 "+d.c;t.appendChild(m);
[["accept","적용"],["keep","유지"],["flip","반대"]].forEach(function(c){
if(c[0]=="flip"&&!OPP[d.r])return;var l=document.createElement('label'),x=document.createElement('input');x.type='radio';x.name='r'+i;
x.checked=(S[i]||"keep")==c[0];x.onchange=function(){S[i]=c[0];upd(i)};l.appendChild(x);l.appendChild(document.createTextNode(" "+c[1]));t.appendChild(l)});
g.appendChild(t)}
document.getElementById('pg').textContent=(pg+1)+" / "+Math.max(1,Math.ceil(D.length/PER));cnt()}
function upd(i){var t=document.getElementById('t'+i),im=document.getElementById('i'+i),r=eff(i);t.className=cls(i);im.style.transform=r?"rotate("+DEG[r]+"deg)":"";cnt()}
function cnt(){var n=0;for(var k in S)if(S[k]!="keep")n++;document.getElementById('cnt').textContent=n;document.getElementById('tot').textContent=D.length}
document.getElementById('prev').onclick=function(){if(pg>0){pg--;draw();scrollTo(0,0)}};
document.getElementById('next').onclick=function(){if((pg+1)*PER<D.length){pg++;draw();scrollTo(0,0)}};
document.getElementById('all').onclick=function(){for(var i=pg*PER;i<Math.min(D.length,(pg+1)*PER);i++)S[i]="accept";draw()};
function q(v){v=String(v);return /[",\\n]/.test(v)?'"'+v.replace(/"/g,'""')+'"':v}
document.getElementById('exp').onclick=function(){var L=["path,sha256,action,rotation"];
for(var i=0;i<D.length;i++)if(S[i]&&S[i]!="keep")L.push([D[i].p,D[i].s,S[i],D[i].r].map(q).join(","));
var b=new Blob(["\\ufeff"+L.join("\\n")+"\\n"],{type:"text/csv"}),a=document.createElement('a');a.href=URL.createObjectURL(b);a.download="orient_decisions.csv";document.body.appendChild(a);a.click();a.remove()};
draw();
</script></html>"""


# ---------------------------------------------------------------- apply / undo

def read_decisions(path):
    """-> (rows, errors). A row is {path, sha256, rotation (effective), action}; `keep` rows are dropped."""
    rows, errors = [], []
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not {"path", "sha256", "action"} <= set(reader.fieldnames or ()):
            raise ValueError(f"{path}: needs columns path, sha256, action, rotation")
        for n, r in enumerate(reader, 2):
            r = {k: (v or "").strip() for k, v in r.items() if k}
            act, rot = r["action"].lower(), r.get("rotation", "").lower()
            if act == "keep":
                continue
            if act not in ("accept", "flip"):
                errors.append(f"line {n}: unknown action {act!r}")
            elif rot not in EXIF:
                errors.append(f"line {n}: rotation must be one of {', '.join(EXIF)}")
            elif act == "flip" and rot not in FLIP:
                errors.append(f"line {n}: cannot flip a 180 rotation")
            elif len(r["sha256"]) != 64 or not r["path"]:
                errors.append(f"line {n}: needs path and a 64-char sha256")
            else:
                rows.append({"path": nfc(r["path"]), "sha256": r["sha256"].lower(),
                             "rotation": FLIP[rot] if act == "flip" else rot, "action": act})
    return rows, errors


def step(name):
    """Crash-injection point for tests; a no-op in production."""


def fsync_file(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_dir(path):
    """After a rename has happened an fsync failure is only a warning: the new state is already real."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as error:
        print(f"warning: fsync of {path} failed: {error}")


def durable_wr(master, key, rows):
    wr(master, key, rows)
    fsync_file(master / IDX / FILES[key][0])
    fsync_dir(master / IDX)


def free_name(directory, name):
    dest, n = directory / name, 1
    while os.path.lexists(dest):
        n += 1
        dest = directory / f"{name.split('_', 1)[0]}_{n}_{name.split('_', 1)[1]}"
    return dest


def move_aside(src, dest):
    """Move that can never replace `dest`: union.move_exclusive links atomically (EEXIST if `dest` appeared)
    or, where links are unsupported (exFAT), makes an exclusive copy; the source goes only after `dest`
    re-hashes equal. No check-then-rename window."""
    move_exclusive(src, dest)


def copy_exclusive(src, dest):
    """Durable copy to a name that must not exist (no hard links: exFAT has none); keeps mtime/mode."""
    with open(src, "rb") as a, open(dest, "xb") as b:
        shutil.copyfileobj(a, b, 1 << 20)
        b.flush()
        os.fsync(b.fileno())
    shutil.copystat(src, dest)


def journal_rows(master):
    p = master / IDX / "orient_journal.csv"
    try:
        with metadata_open(p, "r", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def journal_add(master, row):
    p = master / IDX / "orient_journal.csv"
    with metadata_open(p, "a", newline="") as f:
        new = f.tell() == 0
        w = csv.DictWriter(f, JOURNAL)
        if new:
            w.writeheader()
        w.writerow({"ts": now(), **row})
        f.flush()
        os.fsync(f.fileno())
    if new:
        fsync_dir(p.parent)


def jrow(j, status, **more):
    return {**{k: j.get(k, "") for k in JOURNAL if k not in ("ts", "status")}, **more, "status": status}


def final(rows):
    """(path, old sha) -> its latest journal row."""
    return {(fold(r["path"]), r["old_sha256"]): r for r in rows}


def refresh_index(cfg, master, rel, new_sha, path):
    """state.csv + pending_index.csv + photos.db follow the edit, so detect() does not log it as a surprise."""
    st = path.stat()
    state = [r for r in rd(master, "state") if r["rel"] != rel]
    if state or (master / IDX / "state.csv").exists():
        durable_wr(master, "state", state + [state_row(rel, new_sha, st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)])
    pending = rd(master, "pending")
    if not any(r["op"] == "modified" and r["rel"] == rel and r["sha256"] == new_sha for r in pending):
        durable_wr(master, "pending", pending + [{"ts": now(), "op": "modified", "rel": rel, "sha256": new_sha}])
    dbp = Path(cfg["paths"]["index_db"])
    if dbp.exists():
        import sqlite3
        with sqlite3.connect(dbp) as c:  # only sha/size/mtime change; w/h are the stored pixels, unchanged
            c.execute("UPDATE file SET sha256=?,size=?,mtime=? WHERE root=? AND rel_nfc=?",
                      (new_sha, st.st_size, int(st.st_mtime), str(master), rel))


def has_row(ledger, op, rel, sha, new=""):
    return any(r["op"] == op and fold(r["old_rel"]) == fold(rel) and r["sha256"] == sha and (r["new_sha256"] or "") == new
               for r in ledger)


def finish_edit(cfg, master, j):
    """Everything after the swap; safe to repeat. j = journal row."""
    rel, old, new = j["path"], j["old_sha256"], j["new_sha256"]
    path = target_path(master, rel)
    ledger = rd(master, "ledger")
    if not has_row(ledger, "replace", rel, old, new):
        add_row(ledger, "replace", rel, rel, old, path.stat().st_size, "done", new, "orient")
        durable_wr(master, "ledger", ledger)
    step("after-ledger")
    j = {**j, "tag_after": EXIF[j["rotation"]]}
    journal_add(master, jrow(j, "ledgered"))
    refresh_index(cfg, master, rel, new, path)
    journal_add(master, jrow(j, "done"))


def dirs(master, create=False):
    index = master / IDX
    paths = index / "quarantine", index / "orient_tmp"
    for path in (index, *paths):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"Unsafe orientation metadata directory: {path}")
    if create:
        for path in paths:
            path.mkdir(parents=True, exist_ok=True)
    return paths


def recovery_paths(master, row, suffix):
    old, new, name = (row.get(key) for key in ("old_sha256", "new_sha256", "quarantine"))
    if not HEX.fullmatch(old or "") or (not HEX.fullmatch(new or "") and
                                        (new != "" or row["status"] != "started")):
        raise ValueError("Invalid orientation journal digest")
    if not name or name in (".", "..") or re.search(r"[/\\\x00]", name):
        raise ValueError("Invalid orientation quarantine name")
    path = target_path(master, row["path"])
    qdir, tdir = dirs(master)
    q, tmp = qdir / name, tdir / f"{old[:8]}_{path.name}{suffix}"
    for candidate in (q, tmp):
        if candidate.is_symlink() or (candidate.exists() and not candidate.is_file()):
            raise ValueError(f"Unsafe orientation recovery file: {candidate}")
    return path, q, tmp


def edit_one(cfg, master, row):
    """Never overwrites or unlinks media. The edited copy is built in _index/orient_tmp/, the original is
    renamed into _index/quarantine/ (that file IS the preserved original), then the copy is renamed in
    only if the path is still free."""
    rel, old = row["path"], row["sha256"]
    path = target_path(master, rel)
    before_tags, tag0, want = other_tags(path), tag_of(path), EXIF[row["rotation"]]
    qdir, tdir = dirs(master, create=True)
    q = free_name(qdir, f"{old[:8]}_orient_{path.name}")
    tmp = tdir / f"{old[:8]}_{path.name}.orient-tmp"
    base = {"path": rel, "old_sha256": old, "tag_before": tag0, "rotation": row["rotation"], "quarantine": q.name}
    journal_add(master, jrow(base, "started"))
    try:
        tmp.unlink(missing_ok=True)  # our own scratch from an earlier attempt
        done = exiftool("-o", str(tmp), f"-Orientation#={want}", str(path))  # media untouched
        tag1 = tag_of(tmp) if tmp.is_file() else ""
        if done.returncode or tag1 != want or not set(before_tags.splitlines()) <= set(other_tags(tmp).splitlines()):
            raise OSError(f"edit of {rel} failed or touched other tags; media left as it was")
        shutil.copystat(path, tmp)
        fsync_file(tmp)
        new = digest(tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        journal_add(master, jrow(base, "aborted"))
        raise
    base["new_sha256"], base["tag_after"] = new, tag1
    journal_add(master, jrow(base, "edited"))
    fsync_dir(tdir)
    step("before-swap")
    try:
        move_aside(path, q)  # media -> quarantine; whoever is at `path` afterwards is not ours
    except OSError:
        journal_add(master, jrow(base, "aborted"))
        raise
    fsync_dir(qdir)
    fsync_dir(path.parent)
    step("after-aside")
    try:
        same = digest(q) == old
    except OSError:
        same = False
    if not same:  # the file changed after the check: put it back if the path is free, else it stays in quarantine
        try:
            move_aside(q, path)
        except OSError:
            pass
        journal_add(master, jrow(base, "aborted-conflict"))
        raise OSError(f"{rel} changed after the check; its current content is "
                      f"{'back at the path' if path.exists() and not q.exists() else 'in quarantine as ' + q.name}")
    try:
        move_aside(tmp, path)  # install only if nothing appeared at the path meanwhile
    except OSError:
        journal_add(master, jrow(base, "conflict"))
        raise OSError(f"something appeared at {rel}; the edited copy stays in {tmp}, the original in {q.name}") from None
    fsync_dir(path.parent)
    fsync_dir(tdir)
    step("after-swap")
    finish_edit(cfg, master, base)
    return new


def recover(cfg, master, do_apply=False):
    with writer_lock(master, enabled=do_apply):
        if do_apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        return _recover(cfg, master, do_apply)


def _recover(cfg, master, do_apply):
    """Resolve unfinished work by comparing the media with the journal's old/new sha."""
    n = bad = 0
    for (_, old), r in final(journal_rows(master)).items():
        if r["status"] not in ("started", "edited", "ledgered") + UNDO_STATES:
            continue
        rel, new = r["path"], r["new_sha256"]
        try:
            path, q, tmp = recovery_paths(master, r, ".orient-tmp")
            if r["status"] in UNDO_STATES:
                print(f"{'RECOVER' if do_apply else 'WOULD RECOVER':<14} {rel}: finish the interrupted undo")
                if do_apply:
                    revert(cfg, master, r)
                n += 1
                continue
            cur = digest(path) if path.is_file() else ""
            if cur == old:
                what = "abort (media is still the original)"
            elif new and cur == new:
                what = "finish (media has the edit)"
            elif not path.exists() and q.is_file() and digest(q) == old:
                what = "install the edited copy" if new and tmp.is_file() and digest(tmp) == new else "put the original back"
            else:
                raise ValueError("media matches neither the original nor the edited sha")
            print(f"{'RECOVER' if do_apply else 'WOULD RECOVER':<14} {rel}: {r['status']} -> {what}")
            if do_apply:
                if what.startswith("install"):
                    move_aside(tmp, path)
                    fsync_dir(path.parent)
                    finish_edit(cfg, master, r)
                elif what.startswith("finish"):
                    finish_edit(cfg, master, r)
                else:
                    if what.startswith("put"):
                        move_aside(q, path)
                        fsync_dir(path.parent)
                    tmp.unlink(missing_ok=True)
                    journal_add(master, jrow(r, "aborted"))
            n += 1
        except (ValueError, OSError) as error:
            print(f"SKIP    {rel}: {error}")
            bad += 1
    return n, bad


def revert(cfg, master, j):
    """Put the original back, idempotent after a crash at any step (journal: undo_started -> restored ->
    undo_ledgered -> undone). Reverse ledger rows (replace new -> old, restore old) are written only when the
    forward replace row exists, so a crash before the forward row leaves nothing to reverse."""
    rel, old, new = j["path"], j["old_sha256"], j["new_sha256"]
    path, q, tmp = recovery_paths(master, j, ".orient-undo")
    dirs(master, create=True)
    if j["status"] not in UNDO_STATES:
        journal_add(master, jrow(j, "undo_started"))
    cur = digest(path) if path.is_file() else ""
    if cur == new:
        if digest(q) != old:
            raise OSError(f"{q.name} does not hash to {old[:8]}")
        quarantine(master, rel, [], new)  # the edited version is kept, not deleted
        step("mid-restore")
        cur = ""
    if cur == "":
        if os.path.lexists(path):
            raise OSError(f"{rel} is not a regular file; left alone")
        if not (tmp.is_file() and digest(tmp) == old):
            if digest(q) != old:
                raise OSError(f"{q.name} does not hash to {old[:8]}")
            tmp.unlink(missing_ok=True)
            copy_exclusive(q, tmp)
        move_aside(tmp, path)
        fsync_dir(path.parent)
    elif cur != old:
        raise ValueError("current file is neither the edited nor the original version")
    journal_add(master, jrow(j, "restored"))
    step("after-restore")
    ledger = rd(master, "ledger")
    if has_row(ledger, "replace", rel, old, new):
        size = path.stat().st_size
        if not has_row(ledger, "replace", rel, new, old):
            add_row(ledger, "replace", rel, rel, new, size, "done", old, "orient undo")
            durable_wr(master, "ledger", ledger)
        step("after-reverse-replace")
        if not has_row(ledger, "restore", rel, old):
            add_row(ledger, "restore", rel, rel, old, size, "done", "", "orient undo")
            durable_wr(master, "ledger", ledger)
    journal_add(master, jrow(j, "undo_ledgered"))
    refresh_index(cfg, master, rel, old, path)
    journal_add(master, jrow(j, "undone"))


def apply(cfg, decisions, do_apply=False):
    master = check_root(cfg["roots"]["master"])
    rows, errors = read_decisions(decisions)
    for e in errors:
        print(f"SKIP    {e}")
    with writer_lock(master, enabled=do_apply):
        if do_apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        _, bad = _recover(cfg, master, do_apply)
        jr = final(journal_rows(master))
        undone = {(fold(r["path"]), r["old_sha256"]) for r in jr.values() if r["status"] == "undone"}
        bad, n = bad + len(errors), 0
        for row in rows:
            rel, old = row["path"], row["sha256"]
            try:
                if (fold(rel), old) in undone:
                    raise ValueError("an earlier orient edit of this content was undone; not re-applied")
                path = target_path(master, rel)
                if not path.is_file() or digest(path) != old:
                    raise ValueError("file missing or sha256 differs from the decision (changed since review)")
                if tag_of(path) not in ("none", "1"):
                    raise ValueError(f"already has Orientation {tag_of(path)}")
                print(f"{'EDIT' if do_apply else 'WOULD EDIT':<10} {rel} {old[:8]} -> Orientation {EXIF[row['rotation']]} ({row['rotation']})")
                if do_apply:
                    edit_one(cfg, master, row)
                n += 1
            except (ValueError, OSError) as error:
                print(f"SKIP    {rel}: {error}")
                bad += 1
    print(f"orient-apply: {'edited' if do_apply else 'would edit'} {n}, skipped {bad}"
          + ("" if do_apply else " (dry run; --apply to edit the master, other drives follow via union sync)"))
    return bad


def undo(cfg, do_apply=False):
    master = check_root(cfg["roots"]["master"])
    n = bad = 0
    with writer_lock(master, enabled=do_apply):
        if do_apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        for (_, old), r in final(journal_rows(master)).items():
            if r["status"] not in ACTIVE + UNDO_STATES:
                continue
            rel, new = r["path"], r["new_sha256"]
            try:
                path, _, _ = recovery_paths(master, r, ".orient-undo")
                cur = digest(path) if path.is_file() else ""
                if not new:  # crashed before the edit was recorded: nothing to restore
                    if cur != old:
                        raise ValueError("edit state unknown and the file is not the original")
                    print(f"{'UNDO' if do_apply else 'WOULD UNDO':<10} {rel}: edit never happened, closing the journal entry")
                    if do_apply:
                        journal_add(master, jrow(r, "aborted"))
                    continue
                print(f"{'UNDO' if do_apply else 'WOULD UNDO':<10} {rel} {new[:8]} -> {old[:8]}")
                if do_apply:
                    revert(cfg, master, r)
                n += 1
            except (ValueError, OSError) as error:
                print(f"SKIP    {rel}: {error}")
                bad += 1
    print(f"orient-apply --undo: {'restored' if do_apply else 'would restore'} {n}, skipped {bad}")
    return bad
