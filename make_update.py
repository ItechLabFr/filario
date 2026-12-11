"""Build a signed application update; run on a trusted workstation."""
import argparse, os, re, hashlib, hmac, json, zipfile
from pathlib import Path
p=argparse.ArgumentParser()
p.add_argument("--source",default="app.py")
p.add_argument("--output",required=True)
a=p.parse_args()
key=os.environ.get("FILARIO_UPDATE_KEY","")
if len(key)<32: p.error("FILARIO_UPDATE_KEY must contain at least 32 characters")
code=Path(a.source).read_bytes()
compile(code,a.source,"exec")
m=re.search(rb'^VERSION\s*=\s*"([^"]+)"',code,re.M)
if not m: p.error("VERSION missing")
v=m[1].decode()
digest=hashlib.sha256(code).hexdigest()
sig=hmac.new(key.encode(),(v+"\n"+digest).encode(),hashlib.sha256).hexdigest()
with zipfile.ZipFile(a.output,"w",zipfile.ZIP_DEFLATED) as z:
    z.writestr("app.py",code)
    z.writestr("manifest.json",json.dumps({"version":v,"signature":sig}))
print(a.output)
