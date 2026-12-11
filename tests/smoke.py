import os, urllib.request, urllib.parse, http.cookiejar, re, json, time, io, zipfile, hashlib, hmac
from pathlib import Path
base=os.environ.get("FILARIO_TEST_URL","http://127.0.0.1:8080")
op=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
def get(path):
    with op.open(base+path,timeout=10) as r: return r.read()
def post(path,fields):
    with op.open(base+path,urllib.parse.urlencode(fields).encode(),timeout=10) as r: return r.read()
def csrf(page):
    return re.search(rb'name="csrf" value="([^"]+)"',page)[1].decode()
def wait(version):
    for _ in range(45):
        try:
            if json.loads(get("/health"))["version"]==version: return
        except Exception: pass
        time.sleep(1)
    raise RuntimeError("Expected version not running: "+version)
wait("1.0.0-beta.1")
post("/login",{"csrf":csrf(get("/login")),"password":os.environ["FILARIO_ADMIN_PASSWORD"]})
p=get("/spools"); assert b"Nouvelle bobine" in p
post("/spools",{"csrf":csrf(p),"id":"0","name":"Smoke bobine","brand":"Test","material":"PLA","color":"black","initial":"1000","grams":"900","price":"20","location":"Rack"})
assert b"Smoke bobine" in get("/spools")
for p in ("/","/printers","/files","/jobs","/maintenance","/products","/orders","/history","/settings"): assert b"Filario" in get(p)
assert get("/backup").startswith(b"SQLite format 3")
code=Path("app.py").read_bytes().replace(b'VERSION = "1.0.0-beta.1"',b'VERSION = "1.0.0-beta.2"',1)
v="1.0.0-beta.2"; key=os.environ["FILARIO_UPDATE_KEY"]
sig=hmac.new(key.encode(),(v+"\n"+hashlib.sha256(code).hexdigest()).encode(),hashlib.sha256).hexdigest()
z=io.BytesIO()
with zipfile.ZipFile(z,"w",zipfile.ZIP_DEFLATED) as a:
    a.writestr("app.py",code); a.writestr("manifest.json",json.dumps({"version":v,"signature":sig}))
boundary="FilarioSmokeBoundary"
body=("--"+boundary+'\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n'+csrf(get("/settings"))+"\r\n--"+boundary+'\r\nContent-Disposition: form-data; name="upload"; filename="update.zip"\r\nContent-Type: application/zip\r\n\r\n').encode()+z.getvalue()+("\r\n--"+boundary+"--\r\n").encode()
with op.open(urllib.request.Request(base+"/update",data=body,headers={"Content-Type":"multipart/form-data; boundary="+boundary}),timeout=40) as r: assert r.status==200
wait(v)
assert b"Smoke bobine" in get("/spools")
post("/rollback",{"csrf":csrf(get("/settings"))})
wait("1.0.0-beta.1")
assert b"Smoke bobine" in get("/spools")
print("HTTP, Docker, update and rollback smoke test OK")
