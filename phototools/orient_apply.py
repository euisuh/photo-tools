"""Apply orient/proposals.csv: write EXIF Orientation only. Journal only. Rollback: --rollback."""
import csv,hashlib,os,shutil,subprocess,sys,unicodedata as U
ROOTS={"master":"/Volumes/MASTER/98_photo","euisuh":"/Volumes/euisuh/98_photo","t7":"/Volumes/T7/98_photo"}
BK="/path/to/_orient_backup"  # legacy script: set ROOTS and BK for your drives
J=os.path.expanduser("~/Documents/photo-tools/orient/applied.csv")
MAP={"1":"8","2":"3","3":"6"}
def sha(p):
    h=hashlib.sha256()
    with open(p,"rb") as f:
        for b in iter(lambda:f.read(1<<20),b""): h.update(b)
    return h.hexdigest()
def ori(p):
    o=subprocess.run(["exiftool","-n","-s3","-Orientation",p],capture_output=True,text=True).stdout.strip()
    return o or "none"
def find(root,rel):
    p=os.path.join(root,rel)
    if os.path.exists(p): return p
    for f in (U.normalize("NFD",rel),U.normalize("NFC",rel)):
        q=os.path.join(root,f)
        if os.path.exists(q): return q
def apply():
    rows=list(csv.reader(open(os.path.expanduser("~/Documents/photo-tools/orient/proposals.csv"))))
    out=open(J,"a",newline=""); w=csv.writer(out)
    for name,root in ROOTS.items():
        for _,rel,k,_c in rows:
            p=find(root,rel)
            if not p: w.writerow([name,rel,"missing"]); continue
            o=ori(p)
            if o not in("none","1"): w.writerow([name,rel,"skip-orient-"+o]); continue
            s0=sha(p); b=os.path.join(BK,name,rel); os.makedirs(os.path.dirname(b),exist_ok=True)
            if not os.path.exists(b): shutil.copy2(p,b)
            r=subprocess.run(["exiftool","-P","-overwrite_original","-Orientation#="+MAP[k],p],capture_output=True,text=True)
            n=ori(p)
            ok=n==MAP[k]
            w.writerow([name,rel,"ok" if ok else "FAIL",o,n,s0,sha(p) if ok else "",r.stderr.strip()[:80]]); out.flush()
def rollback():  # restores tag from journal only (originals not kept)
    for r in csv.reader(open(J)):
        if r[2]!="ok": continue
        p=find(ROOTS[r[0]],r[1])
        if p: subprocess.run(["exiftool","-m","-P","-overwrite_original","-Orientation#="+("" if r[3]=="none" else r[3]),p],capture_output=True)
if __name__=="__main__": rollback() if "--rollback" in sys.argv else apply()
