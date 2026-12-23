"""Detect sideways/upside-down photos (read-only on media). train -> scan -> report; apply is a separate, user-approved step.
CLIP image features of the 4 rotations of each photo + a linear 'upright' scorer trained on self-rotated upright photos.
Run: KMP_DUPLICATE_LIB_OK=TRUE nice python3 -m phototools.orient {train,scan,report} ...
View k = image rotated CCW by 90*k. Proposal k* = CCW turns that make it upright (EXIF value: 1->8, 2->3, 3->6)."""
import argparse, csv, json, os, random, sqlite3, sys, time, unicodedata, base64, io, html
from concurrent.futures import ThreadPoolExecutor
ROOT = "/Volumes/MASTER/98_photo"; DB = os.path.expanduser("~/Documents/photo-tools/index/photos.db")
JSONL = os.path.expanduser("~/Documents/photo-tools/index/exif_master.jsonl"); OUT = os.path.expanduser("~/Documents/photo-tools/orient")
MODEL = "openai/clip-vit-base-patch32"; MEAN = (0.4815, 0.4578, 0.4082); STD = (0.2686, 0.2613, 0.2758)
EXTS = (".jpg", ".jpeg", ".png", ".webp")

def candidates(db):
    tags = {}
    for l in open(JSONL, encoding="utf-8"):
        d = json.loads(l); tags[unicodedata.normalize("NFC", d["SourceFile"])] = d.get("Orientation")
    out = []
    for fid, rel, w, h in db.execute("select id,rel_nfc,w,h from file where kind='photo'"):
        if not rel.lower().endswith(EXTS) or (w or 999) < 200 or (h or 999) < 200: continue
        if tags.get(unicodedata.normalize("NFC", f"{ROOT}/{rel}")) not in (None, 1): continue
        out.append((fid, rel))
    return out

def load(rel):
    import numpy as np
    from PIL import Image, ImageOps
    p = os.path.join(ROOT, rel)
    if not os.path.exists(p): p = os.path.join(ROOT, unicodedata.normalize("NFD", rel))
    try:
        im = Image.open(p); im.draft("RGB", (448, 448)); im = ImageOps.exif_transpose(im).convert("RGB")
        w, h = im.size; s = 224 / min(w, h); im = im.resize((max(224, round(w*s)), max(224, round(h*s))))
        w, h = im.size; l, t = (w-224)//2, (h-224)//2; im = im.crop((l, t, l+224, t+224))
        return (((np.asarray(im, dtype="float32")/255 - MEAN) / STD).transpose(2, 0, 1)).astype("float32")
    except Exception: return None

def feats(rels, model, dev, pool):
    import torch
    arrs = list(pool.map(load, rels)); ok = [i for i, a in enumerate(arrs) if a is not None]
    if not ok: return ok, None
    x = torch.tensor(__import__("numpy").stack([arrs[i] for i in ok])).to(dev)
    views = torch.cat([torch.rot90(x, k, (2, 3)) for k in range(4)])          # [4n,3,224,224], k-major
    with torch.no_grad():
        o = model.get_image_features(pixel_values=views); o = o if hasattr(o, "norm") else o.pooler_output
        f = torch.nn.functional.normalize(o, dim=-1).cpu()
    return ok, f.view(4, len(ok), -1).transpose(0, 1)                         # [n,4,512]

def setup():
    import torch
    from transformers import CLIPModel
    dev = "mps" if torch.backends.mps.is_available() else "cpu"
    return CLIPModel.from_pretrained(MODEL).to(dev).eval(), dev

def train(a):
    import torch
    model, dev = setup(); rows = candidates(sqlite3.connect(DB)); random.seed(1); rows = random.sample(rows, a.n)
    pool = ThreadPoolExecutor(6); G = []
    for i in range(0, len(rows), 32):
        ok, f = feats([r[1] for r in rows[i:i+32]], model, dev, pool)
        if f is not None: G.append(f)
        print(i, flush=True) if i % 640 == 0 else None
    G = torch.cat(G)                                                           # upright views m=0..3
    w = torch.zeros(G.shape[-1], requires_grad=True); opt = torch.optim.Adam([w], lr=0.05, weight_decay=1e-2)
    for _ in range(300):
        sc = (G @ w) * 10; loss = sum(torch.nn.functional.cross_entropy(torch.roll(sc, -r, 1), torch.full((len(G),), (-r) % 4)) for r in range(4))
        opt.zero_grad(); loss.backward(); opt.step()
    # held-out check on last 20%
    n = int(len(G)*.8); w2 = w.detach(); sc = torch.softmax((G[n:] @ w2) * 10, 1); conf, pred = sc.max(1)
    print("holdout upright->upright acc", (pred == 0).float().mean().item(), "false-rotate@0.98", ((pred != 0) & (conf >= .98)).float().mean().item())
    os.makedirs(OUT, exist_ok=True); torch.save(w2, f"{OUT}/w.pt"); print("saved", len(G))

def scan(a):
    import torch
    model, dev = setup(); w = torch.load(f"{OUT}/w.pt"); db = sqlite3.connect(DB); rows = candidates(db)
    out = f"{OUT}/scan.csv"; done = set()
    if os.path.exists(out): done = {int(r[0]) for r in csv.reader(open(out, encoding="utf-8"))}
    rows = [r for r in rows if r[0] not in done]; print(len(rows), "to scan", flush=True)
    pool = ThreadPoolExecutor(6); f = open(out, "a", newline="", encoding="utf-8"); wr = csv.writer(f); t0 = time.time(); n = 0
    for i in range(0, len(rows), 32):
        chunk = rows[i:i+32]; ok, F = feats([r[1] for r in chunk], model, dev, pool)
        if F is not None:
            P = torch.softmax((F @ w) * 10, 1)
            for j, p in zip(ok, P): wr.writerow([chunk[j][0], chunk[j][1], int(p.argmax()), f"{p.max():.4f}"])
        n += len(chunk)
        if (i // 32) % 20 == 19: f.flush(); print(f"{n}/{len(rows)} {n/(time.time()-t0):.1f}/s", flush=True)
    f.close(); print("done")

def thumb(rel, k):
    from PIL import Image, ImageOps
    p = os.path.join(ROOT, rel); p = p if os.path.exists(p) else os.path.join(ROOT, unicodedata.normalize("NFD", rel))
    im = Image.open(p); im.draft("RGB", (320, 320)); im = ImageOps.exif_transpose(im).convert("RGB"); im.thumbnail((200, 200))
    im = im.rotate(90 * k, expand=True); b = io.BytesIO(); im.save(b, "JPEG", quality=70); return base64.b64encode(b.getvalue()).decode()

def report(a):
    rows = [(int(r[0]), r[1], int(r[2]), float(r[3])) for r in csv.reader(open(f"{OUT}/scan.csv", encoding="utf-8"))]
    prop = sorted([r for r in rows if r[2] != 0 and r[3] >= a.min_conf], key=lambda r: -r[3])
    print(len(rows), "scanned;", len(prop), "proposals;", sum(1 for r in prop if r[3] >= .98), ">=0.98")
    with open(f"{OUT}/proposals.csv", "w", newline="", encoding="utf-8") as f: csv.writer(f).writerows(prop)
    for name, sel in (("auto_ge098", [r for r in prop if r[3] >= .98]), ("review_090_098", [r for r in prop if r[3] < .98])):
        cells = "".join(f'<figure><img src="data:image/jpeg;base64,{thumb(r[1], r[2])}"><figcaption>{r[3]:.3f} rot{r[2]*90}° {html.escape(r[1][-40:])}</figcaption></figure>' for r in sel[:a.max_thumbs])
        os.makedirs(os.path.expanduser("~/Documents/photo-tools/reports"), exist_ok=True)
        open(os.path.expanduser(f"~/Documents/photo-tools/reports/orient_{name}.html"), "w", encoding="utf-8").write(
            f"<meta charset=utf-8><title>{name}</title><style>body{{font:12px sans-serif;background:#fff;color:#111}}figure{{display:inline-block;margin:4px;width:200px;vertical-align:top}}img{{max-width:200px}}</style><h3>{name}: {len(sel)} (showing {min(len(sel),a.max_thumbs)}) — images shown ALREADY rotated as proposed</h3>{cells}")

ap = argparse.ArgumentParser(); sp = ap.add_subparsers(dest="c", required=True)
t = sp.add_parser("train"); t.add_argument("--n", type=int, default=4000); sp.add_parser("scan")
r = sp.add_parser("report"); r.add_argument("--min-conf", type=float, default=0.90); r.add_argument("--max-thumbs", type=int, default=1500)
a = ap.parse_args(); {"train": train, "scan": scan, "report": report}[a.c](a)
