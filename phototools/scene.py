"""Phase 3 (optional): offline CLIP scene tags. Read-only on media; writes only src='ml' rows to the DB.
Run: KMP_DUPLICATE_LIB_OK=TRUE python3 -m phototools.scene --db index/photos.db --root /Volumes/MASTER/98_photo [--limit N]
Resumable via done-ids file beside the DB. ponytail: one fixed label list; edit LABELS to tune."""
import argparse, os, sqlite3, unicodedata, time, subprocess, tempfile
LABELS = ["beach","mountain","forest","city street","skyline","indoor room","restaurant food","portrait","group photo",
          "snow","night scene","sunset","museum or gallery","temple or shrine","castle or palace","garden or flowers",
          "boat or sea","car or road","airport or plane","school or classroom","party or event","pet or animal",
          "document or text","screenshot","landscape","baby or child","sports","statue or monument"]
MODEL = "openai/clip-vit-base-patch32"
feat = lambda o: o if hasattr(o, 'norm') else o.pooler_output  # transformers 5 returns an output object
slug = lambda s: s.replace(" or ", "-").replace(" ", "-")


def open_photo(path, image):
    if str(path).lower().endswith((".heic", ".heif")):
        with tempfile.TemporaryDirectory() as directory:
            converted = os.path.join(directory, "photo.jpg")
            subprocess.run(["sips", "-s", "format", "jpeg", "-Z", "448", path, "--out", converted],
                           check=True, capture_output=True)
            with image.open(converted) as photo:
                return photo.convert("RGB")
    with image.open(path) as photo:
        photo.draft("RGB", (448, 448))
        return photo.convert("RGB")

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--db", required=True); ap.add_argument("--root", required=True)
    ap.add_argument("--limit", type=int, default=0); ap.add_argument("--batch", type=int, default=64)
    a = ap.parse_args()
    import torch
    from PIL import Image
    from transformers import CLIPModel, CLIPProcessor
    dev = "mps" if torch.backends.mps.is_available() else "cpu"
    model = CLIPModel.from_pretrained(MODEL).to(dev).eval(); proc = CLIPProcessor.from_pretrained(MODEL)
    with torch.no_grad():
        t = proc(text=[f"a photo of {l}" for l in LABELS], return_tensors="pt", padding=True).to(dev)
        txt = torch.nn.functional.normalize(feat(model.get_text_features(**t)), dim=-1)
    db = sqlite3.connect(a.db); donef = a.db + ".scene_done"
    done = set(map(int, open(donef).read().split())) if os.path.exists(donef) else set()
    rows = [r for r in db.execute("select id,rel_nfc from file where kind='photo' order by id") if r[0] not in done]
    if a.limit: rows = rows[:a.limit]
    print(len(rows), "to do on", dev, flush=True); t0 = time.time(); bad = 0; n = 0
    for i in range(0, len(rows), a.batch):
        chunk, imgs, ids = rows[i:i+a.batch], [], []
        for fid, rel in chunk:
            p = os.path.join(a.root, rel)
            if not os.path.exists(p): p = os.path.join(a.root, unicodedata.normalize("NFD", rel))
            try:
                imgs.append(open_photo(p, Image))
                ids.append(fid)
            except Exception: bad += 1; ids.append(None)
        good = [f for f in ids if f is not None]
        if good:
            with torch.no_grad():
                x = proc(images=imgs, return_tensors="pt").to(dev)
                f = torch.nn.functional.normalize(feat(model.get_image_features(**x)), dim=-1)
                pr = (100 * f @ txt.T).softmax(-1).cpu()
            for fid, row in zip(good, pr):
                top = row.topk(2)
                for v, k in zip(top.values.tolist(), top.indices.tolist()):
                    if v >= 0.3:
                        db.execute("insert or replace into tag(file_id,tag,conf,src) values(?,?,?,'ml')",
                                   (fid, "scene:" + slug(LABELS[k]), "high" if v >= 0.5 else "medium"))
        done.update(c[0] for c in chunk); n += len(chunk)
        if (i // a.batch) % 8 == 7 or i + a.batch >= len(rows):
            db.commit(); open(donef, "w").write("\n".join(map(str, sorted(done))))
            print(f"{n}/{len(rows)} {n/(time.time()-t0):.1f}/s bad={bad}", flush=True)
    db.commit(); print("done", n, "bad", bad)
main() if __name__ == "__main__" else None
