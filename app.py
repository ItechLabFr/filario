import os, sys, re, json, sqlite3, secrets, hashlib, hmac, time, html, io, zipfile, shutil, threading, subprocess, tempfile, urllib.request, urllib.parse
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from contextlib import contextmanager

VERSION = "1.0.0-beta.2"
DATA = Path(os.environ.get("FILARIO_DATA", "/data"))
DB = DATA / "filario.sqlite3"
RELEASE = DATA / "release"
MAX_BODY = 24 * 1024 * 1024
PASSWORD = os.environ.get("FILARIO_ADMIN_PASSWORD", "")
UPDATE_KEY = os.environ.get("FILARIO_UPDATE_KEY", "")
SECURE = os.environ.get("FILARIO_SECURE_COOKIE", "0") == "1"
LOCK = threading.Lock()
ATTEMPTS = {}
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS spools(id INTEGER PRIMARY KEY, name TEXT NOT NULL, brand TEXT NOT NULL, material TEXT NOT NULL, color TEXT NOT NULL, grams REAL NOT NULL CHECK(grams>=0), initial REAL NOT NULL CHECK(initial>0), price REAL NOT NULL CHECK(price>=0), location TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS printers(id INTEGER PRIMARY KEY, name TEXT NOT NULL, model TEXT NOT NULL, driver TEXT NOT NULL, url TEXT NOT NULL, api_key TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, name TEXT NOT NULL, content BLOB NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, name TEXT NOT NULL, printer INTEGER REFERENCES printers(id), spool INTEGER REFERENCES spools(id), file INTEGER REFERENCES files(id), grams REAL NOT NULL CHECK(grams>=0), quantity INTEGER NOT NULL CHECK(quantity>0), status TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance(id INTEGER PRIMARY KEY, printer INTEGER NOT NULL REFERENCES printers(id), name TEXT NOT NULL, due TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, name TEXT NOT NULL, sku TEXT NOT NULL UNIQUE, quantity INTEGER NOT NULL CHECK(quantity>=0), price REAL NOT NULL CHECK(price>=0));
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, customer TEXT NOT NULL, product INTEGER NOT NULL REFERENCES products(id), quantity INTEGER NOT NULL CHECK(quantity>0), status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, created INTEGER NOT NULL, message TEXT NOT NULL);
"""
@contextmanager
def db(write=False):
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    try:
        if write: c.execute("BEGIN IMMEDIATE")
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()

def init():
    DATA.mkdir(parents=True, exist_ok=True)
    RELEASE.mkdir(exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)

def event(c, msg):
    c.execute("INSERT INTO events(created,message) VALUES(?,?)", (int(time.time()), msg))

def esc(s):
    return html.escape(str(s), quote=True)

def field(name, label, kind="text", value="", required=True):
    return '<label>'+esc(label)+'<input name="'+esc(name)+'" type="'+kind+'" value="'+esc(value)+'" '+("required" if required else "")+(' step="any"' if kind=="number" else "")+'></label>'

def select(name, label, items, selected=""):
    return '<label>'+esc(label)+'<select name="'+name+'">'+''.join('<option value="'+esc(v)+'" '+("selected" if str(v)==str(selected) else "")+'>'+esc(t)+'</option>' for v,t in items)+'</select></label>'

def form(action, csrf, body, title, button="Enregistrer", upload=False):
    return '<form method="post" action="'+action+'" '+('enctype="multipart/form-data"' if upload else '')+'><input type="hidden" name="csrf" value="'+esc(csrf)+'"><h3>'+esc(title)+'</h3><div class="fields">'+body+'</div><button>'+esc(button)+'</button></form>'

def action(path, csrf, ident, text, extra=""):
    return '<form class="inline" method="post" action="'+path+'"><input type="hidden" name="csrf" value="'+esc(csrf)+'"><input type="hidden" name="id" value="'+str(ident)+'">'+extra+'<button>'+esc(text)+'</button></form>'

def table(headers, rows):
    return '<div class="scroll"><table><thead><tr>'+''.join('<th>'+esc(x)+'</th>' for x in headers)+'</tr></thead><tbody>'+(''.join('<tr>'+''.join('<td>'+str(x)+'</td>' for x in row)+'</tr>' for row in rows) or '<tr><td colspan="'+str(len(headers))+'">Aucune donnée</td></tr>')+'</tbody></table></div>'

def num(f,k,lo=0,hi=100000000,integer=False):
    v = int(f[k]) if integer else float(f[k])
    if not lo<=v<=hi: raise ValueError("Valeur hors limites : "+k)
    return v

def txt(f,k,optional=False):
    v = str(f.get(k,"")).strip()
    if len(v)>500 or (not optional and not v): raise ValueError("Champ invalide : "+k)
    return v

def choice(f,k,values):
    v=txt(f,k)
    if v not in values: raise ValueError("Choix invalide")
    return v

def ident(f,k="id"):
    return num(f,k,1,2**53,True)

def token_hash(t):
    return hashlib.sha256(t.encode()).hexdigest()

def cookie_value(name,value,age):
    return name+"="+value+"; Path=/; HttpOnly; SameSite=Strict; Max-Age="+str(age)+("; Secure" if SECURE else "")

def backup(target):
    with sqlite3.connect(DB) as source, sqlite3.connect(target) as dest:
        source.backup(dest)

def transition(c, job_id, target):
    j=c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not j: raise ValueError("Tâche introuvable")
    allowed={"waiting":{"running","cancelled"},"running":{"done","failed","cancelled"},"failed":{"waiting"},"done":set(),"cancelled":set()}
    if target not in allowed[j["status"]]: raise ValueError("Transition impossible")
    if target=="running":
        if c.execute("SELECT 1 FROM jobs WHERE printer=? AND status='running'",(j["printer"],)).fetchone(): raise ValueError("Imprimante déjà occupée")
        need=j["grams"]*j["quantity"]
        remaining=c.execute("SELECT grams FROM spools WHERE id=?",(j["spool"],)).fetchone()
        reserved=c.execute("SELECT COALESCE(SUM(grams*quantity),0) FROM jobs WHERE spool=? AND status='running'",(j["spool"],)).fetchone()[0]
        if not remaining or remaining[0]-reserved<need: raise ValueError("Filament disponible insuffisant")
    if target=="done":
        changed=c.execute("UPDATE spools SET grams=grams-? WHERE id=? AND grams>=?",(j["grams"]*j["quantity"],j["spool"],j["grams"]*j["quantity"])).rowcount
        if changed!=1: raise ValueError("Stock insuffisant")
    c.execute("UPDATE jobs SET status=? WHERE id=?",(target,job_id))
    event(c,"Tâche "+str(job_id)+" : "+target)

def version_tuple(v):
    m=re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?",v)
    if not m: raise ValueError("Version invalide")
    return tuple(map(int,m.groups()[:3]))+(int(m[4]) if m[4] else 10**9,)

def validate_update(blob,key):
    if len(key)<32: raise ValueError("Clé de mise à jour non configurée")
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        if sorted(z.namelist())!=["app.py","manifest.json"]: raise ValueError("ZIP non conforme : app.py et manifest.json uniquement")
        if any(x.file_size>4*1024*1024 for x in z.infolist()): raise ValueError("Archive trop grande")
        manifest=json.loads(z.read("manifest.json"))
        code=z.read("app.py")
        v=manifest["version"]
        if version_tuple(v)<=version_tuple(VERSION): raise ValueError("Version non supérieure")
        digest=hashlib.sha256(code).hexdigest()
        sig=hmac.new(key.encode(),(v+"\n"+digest).encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig,manifest["signature"]): raise ValueError("Signature invalide")
        compile(code,"app.py","exec")
        return v,code

def atomic(path,content):
    fd,tmp=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(content); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def apply_update(blob):
    with LOCK:
        v,code=validate_update(blob,UPDATE_KEY)
        with tempfile.TemporaryDirectory(dir=DATA) as d:
            candidate=Path(d)/"app.py"
            candidate.write_bytes(code)
            env=dict(os.environ,FILARIO_DATA=str(Path(d)/"testdata"))
            result=subprocess.run([sys.executable,str(candidate),"--self-test"],env=env,capture_output=True,timeout=25)
            if result.returncode or ("SELFTEST OK "+v).encode() not in result.stdout: raise ValueError("Autotest de la nouvelle version refusé")
        backup(RELEASE/"before-update.sqlite3")
        atomic(RELEASE/"previous.py",Path(__file__).read_bytes())
        atomic(RELEASE/"current.py",code)
        return v

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*a,**kw): return None

def printer_request(p,endpoint,method="GET",payload=None):
    url=p["url"].rstrip("/")
    parsed=urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http","https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment: raise ValueError("URL imprimante invalide")
    headers={"X-Api-Key":p["api_key"],"Content-Type":"application/json"}
    req=urllib.request.Request(url+endpoint,data=json.dumps(payload).encode() if payload is not None else (b"" if method=="POST" else None),headers=headers,method=method)
    with urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(req,timeout=5) as r:
        raw=r.read(1024*1024)
        return json.loads(raw) if raw else {}

CSS="""
:root{color-scheme:light;--bg:#f4f6fa;--panel:#fff;--line:#e1e6ee;--accent:#2563eb;--text:#202b3d;--muted:#66758a}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,sans-serif}a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}aside{width:218px;background:#fff;border-right:1px solid var(--line);position:fixed;inset:0 auto 0 0;padding:20px 12px;overflow:auto;z-index:3}.brand{display:flex;align-items:center;gap:10px;padding:0 6px 21px}.brandmark{display:grid;place-items:center;width:34px;height:34px;background:#2563eb;border-radius:10px;color:white;font-size:23px;font-weight:800}.brand h1{font-size:23px;line-height:1;margin:0;letter-spacing:-1px}.brand small{font-size:10px;color:var(--muted)}nav{display:grid;gap:3px}.navgroup{color:#8290a4;font-size:10px;font-weight:700;letter-spacing:.08em;padding:16px 10px 4px}nav a{display:flex;align-items:center;gap:10px;padding:9px 10px;border-radius:7px;color:#526174;font-weight:500}nav a:hover,nav a.active{background:#eaf1ff;color:#1858d3;text-decoration:none}nav svg{width:18px;height:18px;flex-shrink:0}.topbar{position:sticky;top:0;background:white;border-bottom:1px solid var(--line);margin-left:218px;display:flex;align-items:center;justify-content:space-between;padding:14px 28px;z-index:2;color:#64748b;font-size:13px}.topbar strong{color:#243247}.account{display:flex;gap:8px;align-items:center}.avatar{display:grid;place-items:center;border-radius:50%;background:#e8efff;color:#2563eb;width:28px;height:28px;font-weight:700}main{margin-left:218px;padding:24px 28px;max-width:1800px}h2{font-size:26px;letter-spacing:-.7px;margin:0 0 20px;font-weight:680}h3{font-size:15px;margin:0 0 14px;font-weight:650}form:not(.inline),.panel,.metric,.tile{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:16px;margin:0 0 18px;box-shadow:0 1px 2px #172b4d08}.fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:13px;margin-bottom:15px}label{display:grid;gap:5px;color:#526174;font-weight:500;font-size:12px}input,select{width:100%;padding:9px;color:var(--text);background:white;border:1px solid #d5deeb;border-radius:6px;min-width:0;font:inherit}input:focus,select:focus{outline:2px solid #b8d1ff;outline-offset:1px}button,.primary{display:inline-block;background:var(--accent);color:white;border:1px solid var(--accent);border-radius:6px;padding:8px 12px;font-weight:600;cursor:pointer;font-size:12px;text-decoration:none}button:hover,.primary:hover{filter:brightness(.95);text-decoration:none}.inline{display:inline-block;margin:3px}.inline button{background:#fff;color:#526174;border:1px solid #dbe3ee}.inline button:hover{background:#f1f5fa}.scroll{overflow:auto;border:1px solid var(--line);border-radius:8px;margin-bottom:22px;background:white}table{width:100%;border-collapse:collapse;background:var(--panel)}th,td{text-align:left;padding:11px 12px;border-bottom:1px solid var(--line);vertical-align:middle}th{color:#69788c;white-space:nowrap;font-size:12px;background:#f8fafc}td{overflow-wrap:anywhere}tr:last-child td{border-bottom:0}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:20px}.metric{margin:0;border-bottom:3px solid #5b91ee;font-size:12px;color:var(--muted);padding:13px}.metric b{display:block;font-size:25px;color:var(--text);margin-top:5px;letter-spacing:-.7px}.notice{padding:12px;background:#eaf2ff;border:1px solid #cfe0ff;border-radius:7px;margin-bottom:18px;color:#174eae}.muted{color:var(--muted)}progress{accent-color:var(--accent);width:100px}pre{white-space:pre-wrap;overflow-wrap:anywhere}.login{max-width:440px;margin:10vh auto;padding:20px}.toolbar{display:flex;align-items:end;gap:10px;flex-wrap:wrap;margin-bottom:16px}.toolbar form{display:flex;align-items:end;gap:10px;flex:1;margin:0;padding:0;border:0;box-shadow:none;background:transparent}.toolbar label:first-child{flex:1}.toolbar label{min-width:130px}.toolbar input{min-width:140px}.toolbar .primary{white-space:nowrap}.addbox{margin:0 0 18px}.addbox summary{cursor:pointer;color:var(--accent);font-weight:600;margin-bottom:8px}.addbox form{margin:0}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:13px;margin:0 0 20px}.tile{margin:0;padding:14px;min-width:0}.tile-head{display:flex;align-items:center;justify-content:space-between;gap:8px}.tile h3{margin:0;font-size:14px;overflow-wrap:anywhere}.tile p{margin:4px 0;color:var(--muted);font-size:12px;overflow-wrap:anywhere}.tile-foot{display:flex;align-items:center;justify-content:space-between;gap:4px;flex-wrap:wrap;border-top:1px solid #edf0f5;padding-top:9px;margin-top:12px;font-size:12px}.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;border:1px solid #0002}.pill{font-size:11px;font-weight:600;background:#eff3f8;color:#526174;padding:3px 7px;border-radius:5px;white-space:nowrap}.pill.available{color:#087b48;background:#e6f8ee}.pill.busy{color:#1d5fd1;background:#e7f0ff}.pill.maintenance{color:#9a6008;background:#fff3d8}.pill.offline{color:#a63644;background:#ffe8eb}.bar{height:8px;background:#edf0f4;border-radius:4px;overflow:hidden;margin:12px 0 6px}.bar span{display:block;height:100%;border-radius:4px}.between{display:flex;justify-content:space-between;gap:8px;font-size:11px;color:var(--muted)}.printer-art{height:108px;display:grid;place-items:center;background:linear-gradient(145deg,#f8fafc,#edf2f8);border-radius:6px;margin:12px 0}.printer-art svg{height:85px;width:95px}.groupstrip{display:grid;grid-template-columns:repeat(auto-fit,minmax(115px,1fr));gap:8px;margin:0 0 15px}.groupstrip a{background:white;border:1px solid var(--line);border-radius:6px;padding:9px 12px;font-weight:600;color:#334155}.groupstrip small{display:block;color:var(--muted);font-weight:400}.empty{padding:25px;background:white;border:1px dashed #cbd5e1;border-radius:8px;color:var(--muted);text-align:center;margin-bottom:20px}.section-title{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}.section-title h3{margin:0}.section-title a{font-size:12px}.count{font-size:12px;color:var(--muted);margin:0 0 10px}@media(max-width:850px){aside{width:64px;padding:14px 7px}.brand{padding:0 5px 15px}.brand>div:last-child,.navgroup,nav a span,aside .inline{display:none}nav a{justify-content:center;padding:11px 0}main,.topbar{margin-left:64px;padding-left:16px;padding-right:16px}}@media(max-width:520px){aside{position:static;width:auto;padding:8px 10px;border-bottom:1px solid var(--line)}.brand{padding:0 0 8px}.brand>div:last-child{display:block}nav{display:flex;overflow:auto}nav a{min-width:40px}aside .inline{display:inline-block}.topbar{margin:0;position:static}main{margin:0;padding:15px}.grid{grid-template-columns:1fr}.fields{grid-template-columns:1fr}.toolbar form{flex-wrap:wrap}}
"""
NAV=[("/","Vue générale"),("/spools","Filaments"),("/printers","Imprimantes"),("/files","Fichiers"),("/jobs","Production"),("/maintenance","Maintenance"),("/products","Produits"),("/orders","Commandes"),("/history","Historique"),("/settings","Administration")]

ICONS={"/":"<rect x='3' y='3' width='7' height='7' rx='1'/><rect x='14' y='3' width='7' height='7' rx='1'/><rect x='3' y='14' width='7' height='7' rx='1'/><rect x='14' y='14' width='7' height='7' rx='1'/>","/printers":"<rect x='4' y='3' width='16' height='18' rx='2'/><path d='M7 17h10M8 7h8v6H8zM12 7v3'/>","/spools":"<circle cx='12' cy='12' r='9'/><circle cx='12' cy='12' r='3'/><path d='M12 3v6m9 3h-6m-3 9v-6m-9-3h6'/>","/files":"<path d='M3 7V5h7l3 3h8v12H3z'/>","/jobs":"<path d='M9 5h12M9 12h12M9 19h12M3 5h1M3 12h1M3 19h1'/>","/maintenance":"<path d='M14 6a5 5 0 0 0-6 6L3 17l4 4 5-5a5 5 0 0 0 6-6l-4 3-3-3z'/>","/products":"<path d='m3 7 9-4 9 4v10l-9 4-9-4zM3 7l9 5 9-5M12 12v9'/>","/orders":"<rect x='5' y='5' width='14' height='16' rx='2'/><path d='M9 5V3h6v2M9 11h6m-6 5h6'/>","/history":"<circle cx='12' cy='12' r='9'/><path d='M12 7v5l4 2'/>","/settings":"<circle cx='12' cy='12' r='4'/><path d='M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2'/>"}
def nav_icon(p):
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'+ICONS[p]+'</svg>'
def page(path,title,body,csrf=None,msg=""):
    groups=[("ATELIER",["/","/printers","/jobs","/files"]),("INVENTAIRE",["/spools","/products","/orders"]),("GESTION",["/maintenance","/history","/settings"])]
    labels=dict(NAV)
    menu='<aside><div class="brand"><div class="brandmark">F</div><div><h1>Filario</h1><small>ATELIER 3D</small></div></div><nav>'+''.join('<div class="navgroup">'+g+'</div>'+''.join('<a title="'+esc(labels[p])+'" class="'+("active" if p==path else "")+'" href="'+p+'">'+nav_icon(p)+'<span>'+esc(labels[p])+'</span></a>' for p in paths) for g,paths in groups)+'</nav><div class="navgroup">'+VERSION+'</div>'+action("/logout",csrf,0,"Déconnexion")+'</aside><header class="topbar"><span>Espace de travail / <strong>'+esc(title)+'</strong></span><span class="account"><span class="avatar">A</span> Administrateur</span></header>' if csrf else ""
    return '<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>'+esc(title)+' · Filario</title><style>'+CSS+'</style></head><body>'+menu+'<main '+('class="login"' if not csrf else '')+'><h2>'+esc(title)+'</h2>'+('<div class="notice">'+esc(msg)+'</div>' if msg else '')+body+'</main></body></html>'
def color_value(value):
    v=str(value).strip().lower()
    colors={"noir":"#22252b","blanc":"#e7e9ef","rouge":"#dc3545","bleu":"#2779df","vert":"#22a568","jaune":"#e9b82f","gris":"#8993a2","black":"#22252b","white":"#e7e9ef","red":"#dc3545","blue":"#2779df","green":"#22a568","yellow":"#e9b82f"}
    return v if re.fullmatch(r"#[0-9a-f]{6}",v) else colors.get(v,"#8d9cb2")
def spool_card(x,csrf):
    col=color_value(x["color"]); pct=max(0,min(100,100*x["grams"]/x["initial"]))
    return '<article class="tile"><div class="tile-head"><h3>'+esc(x["brand"])+'</h3><span class="pill">#'+str(x["id"])+'</span></div><p><span class="dot" style="background:'+col+'"></span>'+esc(x["material"])+' · '+esc(x["color"])+'</p><p>'+esc(x["name"])+'</p><div class="bar"><span style="width:'+str(pct)+'%;background:'+col+'"></span></div><div class="between"><span>'+esc(x["grams"])+' g restants</span><span>'+esc(x["initial"])+' g</span></div><p>'+esc(x["location"] or "Sans emplacement")+' · '+esc(x["price"])+' €</p><div class="tile-foot"><a href="/spools?edit='+str(x["id"])+'">Modifier</a>'+action("/delete/spools",csrf,x["id"],"Supprimer")+'</div></article>'
PRINTER_ART='<svg viewBox="0 0 100 90" fill="none" aria-hidden="true"><rect x="17" y="6" width="66" height="77" rx="5" fill="#d0d9e5" stroke="#64758a" stroke-width="2"/><rect x="23" y="13" width="54" height="54" rx="2" fill="#f7fafc" stroke="#8495aa"/><path d="M27 29h46M50 29v11m-5 0h10l-5 8z" stroke="#54677e" stroke-width="2"/><path d="M31 58h38l5 8H26z" fill="#91a2b8"/><rect x="57" y="72" width="17" height="6" rx="2" fill="#2563eb"/><path d="M22 83v4m56-4v4" stroke="#536579" stroke-width="3"/></svg>'
STATUSES={"available":"Disponible","busy":"Occupée","offline":"Hors ligne","maintenance":"Maintenance"}
def printer_card(x,csrf):
    a='<a href="/printers?edit='+str(x["id"])+'">Modifier</a>'+action("/delete/printers",csrf,x["id"],"Supprimer")
    if x["driver"]!="manual": a+='<a href="/printer-status?id='+str(x["id"])+'">État réel</a>'
    return '<article class="tile"><div class="tile-head"><span class="pill '+esc(x["status"])+'">'+esc(STATUSES.get(x["status"],x["status"]))+'</span><span class="pill">'+esc(x["driver"])+'</span></div><div class="printer-art">'+PRINTER_ART+'</div><h3>'+esc(x["name"])+'</h3><p>'+esc(x["model"])+' · État manuel</p><div class="tile-foot">'+a+'</div></article>'
def cards(items):
    return '<div class="grid">'+''.join(items)+'</div>' if items else '<div class="empty">Aucun élément à afficher.</div>'
def toolbar(path,q,filtername,filterlabel,items,addlabel):
    return '<div class="toolbar"><form method="get" action="'+path+'">'+field("search","Rechercher",value=q.get("search",""),required=False)+select(filtername,filterlabel,[("","Tous")]+items,q.get(filtername,""))+'<button>Filtrer</button></form><a href="'+path+'">Réinitialiser</a><a class="primary" href="'+path+'?add=1#editor">+ '+esc(addlabel)+'</a></div>'
def editor(body,q):
    return '<details id="editor" class="addbox" '+("open" if q.get("add") or q.get("edit") else "")+'><summary>Formulaire de configuration</summary>'+body+'</details>'

def options(c,t):
    return [(x["id"],x["name"]) for x in c.execute("SELECT id,name FROM "+t+" ORDER BY name")]

def render(path,csrf,q):
    with db() as c:
        if path=="/":
            metrics=[("Bobines",c.execute("SELECT count(*) FROM spools").fetchone()[0]),("Filament restant",str(round(c.execute("SELECT coalesce(sum(grams),0) FROM spools").fetchone()[0]/1000,2))+" kg"),("Imprimantes",c.execute("SELECT count(*) FROM printers").fetchone()[0]),("Production en cours",c.execute("SELECT count(*) FROM jobs WHERE status='running'").fetchone()[0]),("Pièces terminées",c.execute("SELECT coalesce(sum(quantity),0) FROM jobs WHERE status='done'").fetchone()[0]),("Commandes ouvertes",c.execute("SELECT count(*) FROM orders WHERE status='open'").fetchone()[0])]
            body='<div class="metrics">'+''.join('<div class="metric">'+esc(k)+'<b>'+esc(v)+'</b></div>' for k,v in metrics)+'</div><h3>Bobines à réapprovisionner (moins de 200 g)</h3>'+table(["Bobine","Restant"],[(esc(x["name"]),esc(x["grams"])) for x in c.execute("SELECT * FROM spools WHERE grams<200 ORDER BY grams")])+'<h3>Activité récente</h3>'+history(c,10)
            body+='<div class="section-title"><h3>Parc d’imprimantes</h3><a href="/printers">Voir le parc →</a></div>'+cards([printer_card(x,csrf) for x in c.execute("SELECT * FROM printers ORDER BY name LIMIT 8")])
            return "Vue générale",body
        if path=="/spools":
            s=c.execute("SELECT * FROM spools WHERE id=?",(int(q.get("edit","0")),)).fetchone()
            def val(k,d=""): return s[k] if s else d
            b='<input type="hidden" name="id" value="'+str(s["id"] if s else 0)+'">'+field("name","Nom",value=val("name"))+field("brand","Marque",value=val("brand"))+field("material","Matériau",value=val("material","PLA"))+field("color","Couleur",value=val("color","#56d2c1"))+field("initial","Poids initial (g)","number",val("initial",1000))+field("grams","Poids restant (g)","number",val("grams",1000))+field("price","Prix (€)","number",val("price",0))+field("location","Emplacement",value=val("location"),required=False)
            body=form("/spools",csrf,b,"Modifier la bobine" if s else "Nouvelle bobine")
            allrows=list(c.execute("SELECT * FROM spools ORDER BY id DESC"))
            materials=sorted({x["material"] for x in allrows})
            search=q.get("search","").casefold()
            mat=q.get("material","")
            rows=[x for x in allrows if (not mat or x["material"]==mat) and (not search or search in " ".join(str(x[k]) for k in ("name","brand","material","color","location")).casefold())]
            groups='<div class="groupstrip">'+''.join('<a href="/spools?material='+urllib.parse.quote(m,safe="")+'">'+esc(m)+'<small>'+str(sum(1 for x in allrows if x["material"]==m))+' bobines</small></a>' for m in materials)+'</div>'
            return "Filaments",toolbar("/spools",q,"material","Matériau",[(m,m) for m in materials],"Ajouter une bobine")+editor(body,q)+groups+'<p class="count">'+str(len(rows))+' / '+str(len(allrows))+' bobines</p>'+cards([spool_card(x,csrf) for x in rows])
        if path=="/printers":
            p=c.execute("SELECT * FROM printers WHERE id=?",(int(q.get("edit","0")),)).fetchone()
            def val(k,d=""): return p[k] if p else d
            b='<input type="hidden" name="id" value="'+str(p["id"] if p else 0)+'">'+field("name","Nom",value=val("name"))+field("model","Modèle",value=val("model"))+select("driver","Connecteur",[(x,x) for x in ("manual","octoprint","moonraker")],val("driver","manual"))+field("url","URL réseau",value=val("url"),required=False)+field("api_key","Nouvelle clé API (vide = conserver)","password",required=False)+select("status","État manuel",[(x,x) for x in ("available","busy","offline","maintenance")],val("status","available"))
            body=form("/printers",csrf,b,"Configurer une imprimante")
            allrows=list(c.execute("SELECT * FROM printers ORDER BY name"))
            metrics='<div class="metrics">'+''.join('<div class="metric">'+esc(label)+'<b>'+str(sum(1 for x in allrows if x["status"]==key))+'</b></div>' for key,label in STATUSES.items())+'</div>'
            search=q.get("search","").casefold()
            status=q.get("status","")
            rows=[x for x in allrows if (not status or x["status"]==status) and (not search or search in (x["name"]+" "+x["model"]).casefold())]
            return "Imprimantes",metrics+toolbar("/printers",q,"status","État",list(STATUSES.items()),"Ajouter une imprimante")+editor(body,q)+'<p class="count">'+str(len(rows))+' / '+str(len(allrows))+' imprimantes</p>'+cards([printer_card(x,csrf) for x in rows])
        if path=="/files":
            body=form("/files",csrf,'<label>Modèle ou G-code<input name="upload" type="file" accept=".stl,.obj,.3mf,.gcode" required></label>',"Importer un fichier","Importer",True)
            rows=[(esc(x["name"]),str(x["size"])+" octets",'<a href="/download?id='+str(x["id"])+'">Télécharger</a> '+action("/delete/files",csrf,x["id"],"Supprimer")) for x in c.execute("SELECT id,name,length(content) AS size FROM files ORDER BY id DESC")]
            return "Fichiers",body+table(["Fichier","Taille","Actions"],rows)
        if path=="/jobs":
            b=field("name","Tâche")+select("printer","Imprimante",options(c,"printers"))+select("spool","Bobine",options(c,"spools"))+select("file","Fichier",[("","Aucun")]+options(c,"files"))+field("grams","Grammes par pièce","number",0)+field("quantity","Quantité","number",1)
            rows=[]
            for x in c.execute("SELECT j.*,p.name AS pn,s.name AS sn FROM jobs j JOIN printers p ON p.id=j.printer JOIN spools s ON s.id=j.spool ORDER BY j.id DESC"):
                targets={"waiting":["running","cancelled"],"running":["done","failed","cancelled"],"failed":["waiting"],"done":[],"cancelled":[]}[x["status"]]
                a=' '.join(action("/job-state",csrf,x["id"],t,'<input type="hidden" name="target" value="'+t+'">') for t in targets)
                rows.append((esc(x["name"]),esc(x["pn"]),esc(x["sn"]),esc(x["quantity"]),esc(x["grams"]*x["quantity"]),esc(x["status"]),a))
            return "File de production",'<p class="muted">Suivi manuel : démarrer physiquement sur la machine. La validation « done » déduit le filament prévu.</p>'+form("/jobs",csrf,b,"Nouvelle tâche")+table(["Tâche","Imprimante","Bobine","Pièces","Grammes","État","Actions"],rows)
        if path=="/maintenance":
            b=select("printer","Imprimante",options(c,"printers"))+field("name","Intervention")+field("due","Échéance","date")
            rows=[(esc(x["pn"]),esc(x["name"]),esc(x["due"]),esc(x["status"]),action("/maintenance-done",csrf,x["id"],"Terminer") if x["status"]=="open" else "") for x in c.execute("SELECT m.*,p.name pn FROM maintenance m JOIN printers p ON p.id=m.printer ORDER BY due")]
            return "Maintenance",form("/maintenance",csrf,b,"Planifier une intervention")+table(["Imprimante","Intervention","Échéance","État","Actions"],rows)
        if path=="/products":
            p=c.execute("SELECT * FROM products WHERE id=?",(int(q.get("edit","0")),)).fetchone()
            def val(k,d=""): return p[k] if p else d
            b='<input type="hidden" name="id" value="'+str(p["id"] if p else 0)+'">'+field("name","Produit",value=val("name"))+field("sku","SKU",value=val("sku"))+field("quantity","Stock","number",val("quantity",0))+field("price","Prix (€)","number",val("price",0))
            rows=[(esc(x["name"]),esc(x["sku"]),esc(x["quantity"]),esc(x["price"]),'<a href="/products?edit='+str(x["id"])+'">Modifier</a> '+action("/delete/products",csrf,x["id"],"Supprimer")) for x in c.execute("SELECT * FROM products")]
            return "Produits finis",form("/products",csrf,b,"Produit / stock")+table(["Nom","SKU","Stock","Prix €","Actions"],rows)
        if path=="/orders":
            b=field("customer","Client")+select("product","Produit",options(c,"products"))+field("quantity","Quantité","number",1)
            rows=[(esc(x["id"]),esc(x["customer"]),esc(x["pn"]),esc(x["quantity"]),esc(x["status"]),action("/order-state",csrf,x["id"],"Expédier",'<input type="hidden" name="target" value="shipped">')+" "+action("/order-state",csrf,x["id"],"Annuler",'<input type="hidden" name="target" value="cancelled">') if x["status"]=="open" else "") for x in c.execute("SELECT o.*,p.name pn FROM orders o JOIN products p ON p.id=o.product ORDER BY o.id DESC")]
            return "Commandes",'<p class="muted">La création réserve immédiatement le stock. Une annulation le restitue.</p>'+form("/orders",csrf,b,"Nouvelle commande")+table(["ID","Client","Produit","Quantité","État","Actions"],rows)
        if path=="/history": return "Historique",history(c,200)
        if path=="/settings":
            b='<div class="panel"><h3>Version '+VERSION+'</h3><p>Clé de mise à jour : '+("configurée" if len(UPDATE_KEY)>=32 else "non configurée")+'</p><p><a href="/backup">Télécharger la sauvegarde SQLite (contient les données et clés API)</a></p></div>'
            if len(UPDATE_KEY)>=32: b+=form("/update",csrf,'<label>ZIP signé<input name="upload" type="file" accept=".zip" required></label>',"Mise à jour","Vérifier et installer",True)
            if (RELEASE/"previous.py").exists(): b+=form("/rollback",csrf,'<p>Retour au code précédent. La base actuelle est conservée.</p>',"Retour arrière","Restaurer le code précédent")
            return "Administration",b
        if path=="/printer-status":
            p=c.execute("SELECT * FROM printers WHERE id=?",(int(q["id"]),)).fetchone()
            if not p or p["driver"]=="manual": raise ValueError("Connecteur indisponible")
            endpoint="/api/printer" if p["driver"]=="octoprint" else "/printer/objects/query?print_stats&extruder&heater_bed"
            status=printer_request(p,endpoint)
            return "État réel : "+p["name"],'<div class="panel"><pre>'+esc(json.dumps(status,ensure_ascii=False,indent=2))+'</pre><a href="/printer-status?id='+str(p["id"])+'">Actualiser</a></div>'
    raise ValueError("Page introuvable")

def history(c,limit):
    return table(["Date UTC","Événement"],[(time.strftime("%Y-%m-%d %H:%M:%S",time.gmtime(x["created"])),esc(x["message"])) for x in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?",(limit,))])

def change(path,f,upload):
    with db(True) as c:
        if path.startswith("/delete/"):
            t=path.split("/")[-1]
            if t not in ("spools","printers","files","products"): raise ValueError("Suppression non autorisée")
            c.execute("DELETE FROM "+t+" WHERE id=?",(ident(f),)); dest="/"+t
        elif path=="/spools":
            initial=num(f,"initial",1); grams=num(f,"grams",0,initial)
            values=(txt(f,"name"),txt(f,"brand"),txt(f,"material"),txt(f,"color"),grams,initial,num(f,"price"),txt(f,"location",True))
            i=int(f.get("id","0"))
            if i:
                reserved=c.execute("SELECT coalesce(sum(grams*quantity),0) FROM jobs WHERE spool=? AND status='running'",(i,)).fetchone()[0]
                if grams<reserved: raise ValueError("Poids inférieur au filament réservé")
                c.execute("UPDATE spools SET name=?,brand=?,material=?,color=?,grams=?,initial=?,price=?,location=? WHERE id=?",values+(i,))
            else: c.execute("INSERT INTO spools(name,brand,material,color,grams,initial,price,location) VALUES(?,?,?,?,?,?,?,?)",values)
            dest=path
        elif path=="/printers":
            driver=choice(f,"driver",("manual","octoprint","moonraker"))
            url=txt(f,"url",True)
            if driver!="manual":
                u=urllib.parse.urlsplit(url)
                if u.scheme not in ("http","https") or not u.hostname or u.username or u.password or u.query or u.fragment: raise ValueError("URL HTTP(S) requise")
            i=int(f.get("id","0")); key=txt(f,"api_key",True)
            if i and not key:
                old=c.execute("SELECT api_key FROM printers WHERE id=?",(i,)).fetchone()
                if old: key=old[0]
            vals=(txt(f,"name"),txt(f,"model"),driver,url,key,choice(f,"status",("available","busy","offline","maintenance")))
            if i: c.execute("UPDATE printers SET name=?,model=?,driver=?,url=?,api_key=?,status=? WHERE id=?",vals+(i,))
            else: c.execute("INSERT INTO printers(name,model,driver,url,api_key,status) VALUES(?,?,?,?,?,?)",vals)
            dest=path
        elif path=="/files":
            name,data=upload or ("",b"")
            name=Path(name.replace("\\","/")).name
            if len(name)>200 or not data or Path(name).suffix.lower() not in (".stl",".obj",".3mf",".gcode") or len(data)>20*1024*1024: raise ValueError("Fichier refusé (20 Mio maximum)")
            c.execute("INSERT INTO files(name,content,created) VALUES(?,?,?)",(name,data,int(time.time()))); dest=path
        elif path=="/jobs":
            c.execute("INSERT INTO jobs(name,printer,spool,file,grams,quantity,status,created) VALUES(?,?,?,?,?,?,'waiting',?)",(txt(f,"name"),ident(f,"printer"),ident(f,"spool"),int(f["file"]) if f.get("file") else None,num(f,"grams"),num(f,"quantity",1,100000,True),int(time.time()))); dest=path
        elif path=="/job-state":
            transition(c,ident(f),choice(f,"target",("waiting","running","done","failed","cancelled"))); dest="/jobs"
        elif path=="/maintenance":
            from datetime import date
            due=date.fromisoformat(txt(f,"due")).isoformat()
            c.execute("INSERT INTO maintenance(printer,name,due,status) VALUES(?,?,?,'open')",(ident(f,"printer"),txt(f,"name"),due)); dest=path
        elif path=="/maintenance-done":
            c.execute("UPDATE maintenance SET status='done' WHERE id=?",(ident(f),)); dest="/maintenance"
        elif path=="/products":
            vals=(txt(f,"name"),txt(f,"sku"),num(f,"quantity",0,100000000,True),num(f,"price")); i=int(f.get("id","0"))
            if i: c.execute("UPDATE products SET name=?,sku=?,quantity=?,price=? WHERE id=?",vals+(i,))
            else: c.execute("INSERT INTO products(name,sku,quantity,price) VALUES(?,?,?,?)",vals)
            dest=path
        elif path=="/orders":
            p=ident(f,"product"); n=num(f,"quantity",1,100000,True)
            if c.execute("UPDATE products SET quantity=quantity-? WHERE id=? AND quantity>=?",(n,p,n)).rowcount!=1: raise ValueError("Stock produit insuffisant")
            c.execute("INSERT INTO orders(customer,product,quantity,status) VALUES(?,?,?,'open')",(txt(f,"customer"),p,n)); dest=path
        elif path=="/order-state":
            i=ident(f); target=choice(f,"target",("shipped","cancelled"))
            o=c.execute("SELECT * FROM orders WHERE id=? AND status='open'",(i,)).fetchone()
            if not o: raise ValueError("Commande déjà clôturée")
            if target=="cancelled": c.execute("UPDATE products SET quantity=quantity+? WHERE id=?",(o["quantity"],o["product"]))
            c.execute("UPDATE orders SET status=? WHERE id=?",(target,i)); dest="/orders"
        else: raise ValueError("Action inconnue")
        event(c,"Action "+path)
        return dest

class Handler(BaseHTTPRequestHandler):
    server_version="Filario"
    def log_message(self,fmt,*args):
        # Do not log request query strings or credentials.
        print(self.command,urllib.parse.urlsplit(self.path).path,flush=True)
    def cookies(self):
        try:
            jar=SimpleCookie(self.headers.get("Cookie",""))
            return {k:v.value for k,v in jar.items()}
        except Exception: return {}
    def session(self):
        t=self.cookies().get("filario","")
        with db() as c:
            return c.execute("SELECT csrf FROM sessions WHERE token=? AND expires>?",(token_hash(t),int(time.time()))).fetchone()
    def send(self,status,data,mime="text/html; charset=utf-8",headers=()):
        if isinstance(data,str): data=data.encode()
        self.send_response(status)
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        for k,v in headers: self.send_header(k,v)
        self.end_headers(); self.wfile.write(data)
    def redirect(self,path,headers=()):
        self.send(303,b"","text/plain",(("Location",path),)+tuple(headers))
    def login_page(self,msg="",status=200):
        csrf=secrets.token_urlsafe(32)
        b=form("/login",csrf,field("password","Mot de passe administrateur","password"),"Connexion","Se connecter")
        self.send(status,page("/login","Filario",b,msg=msg),headers=(("Set-Cookie",cookie_value("login_csrf",csrf,600)),))
    def do_GET(self):
        try:
            u=urllib.parse.urlsplit(self.path); path=u.path; q=dict(urllib.parse.parse_qsl(u.query))
            if path=="/health": return self.send(200,json.dumps({"status":"ok","version":VERSION}),"application/json")
            s=self.session()
            if not s: return self.login_page() if path=="/login" else self.redirect("/login")
            csrf=s["csrf"]
            if path=="/login": return self.redirect("/")
            if path=="/download":
                with db() as c: f=c.execute("SELECT * FROM files WHERE id=?",(int(q["id"]),)).fetchone()
                if not f: raise ValueError("Fichier introuvable")
                return self.send(200,f["content"],"application/octet-stream",(("Content-Disposition","attachment; filename*=UTF-8''"+urllib.parse.quote(f["name"],safe="")),))
            if path=="/backup":
                with tempfile.TemporaryDirectory(dir=DATA) as d:
                    target=Path(d)/"backup.sqlite3"; backup(target); data=target.read_bytes()
                return self.send(200,data,"application/octet-stream",(("Content-Disposition",'attachment; filename="filario.sqlite3"'),))
            title,body=render(path,csrf,q)
            self.send(200,page(path,title,body,csrf,q.get("msg","")))
        except Exception as e:
            self.send(400,page("/","Erreur",'<p>'+esc(str(e))+'</p><a href="/">Retour</a>',self.session()["csrf"] if self.session() else None))
    def read_form(self):
        n=int(self.headers.get("Content-Length","0"))
        if n<1 or n>MAX_BODY: raise ValueError("Taille de requête invalide")
        self.connection.settimeout(30)
        raw=self.rfile.read(n); ct=self.headers.get("Content-Type","")
        if ct.startswith("multipart/form-data"):
            from email.parser import BytesParser
            from email.policy import default
            m=BytesParser(policy=default).parsebytes(("Content-Type: "+ct+"\r\nMIME-Version: 1.0\r\n\r\n").encode()+raw)
            f={}; upload=None
            for part in m.iter_parts():
                name=part.get_param("name",header="content-disposition")
                if part.get_filename() is not None:
                    if upload is not None: raise ValueError("Un seul fichier autorisé")
                    upload=(part.get_filename(),part.get_payload(decode=True))
                else: f[name]=part.get_content()
            return f,upload
        if not ct.startswith("application/x-www-form-urlencoded"): raise ValueError("Format non pris en charge")
        return dict(urllib.parse.parse_qsl(raw.decode(),keep_blank_values=True,max_num_fields=40)),None
    def do_POST(self):
        path=urllib.parse.urlsplit(self.path).path
        try:
            f,upload=self.read_form()
            if path=="/login":
                expected=self.cookies().get("login_csrf","")
                if not expected or not hmac.compare_digest(expected,f.get("csrf","")): return self.login_page("Session expirée",403)
                ip=self.client_address[0]; now=time.time()
                with LOCK:
                    recent=[t for t in ATTEMPTS.get(ip,[]) if now-t<300]
                    if len(recent)>=8: return self.login_page("Trop de tentatives. Réessayez plus tard.",429)
                    if len(ATTEMPTS)>10000: ATTEMPTS.clear()
                    ATTEMPTS[ip]=recent+[now]
                if not hmac.compare_digest(PASSWORD.encode(),f.get("password","").encode()): return self.login_page("Identifiants invalides",403)
                token=secrets.token_urlsafe(32)
                with db(True) as c:
                    c.execute("DELETE FROM sessions WHERE expires<?",(int(now),))
                    c.execute("INSERT INTO sessions VALUES(?,?,?)",(token_hash(token),secrets.token_urlsafe(32),int(now)+43200))
                return self.redirect("/",(("Set-Cookie",cookie_value("filario",token,43200)),("Set-Cookie",cookie_value("login_csrf","",0))))
            s=self.session()
            if not s: return self.redirect("/login")
            if not hmac.compare_digest(s["csrf"],f.get("csrf","")): return self.send(403,"Action refusée","text/plain")
            if path=="/logout":
                with db(True) as c: c.execute("DELETE FROM sessions WHERE token=?",(token_hash(self.cookies().get("filario","")),))
                return self.redirect("/login",(("Set-Cookie",cookie_value("filario","",0)),))
            if path in ("/update","/rollback"):
                if path=="/update":
                    if not upload: raise ValueError("ZIP requis")
                    v=apply_update(upload[1]); msg="Installation de "+v
                else:
                    with LOCK:
                        prev=RELEASE/"previous.py"
                        if not prev.exists(): raise ValueError("Aucune version précédente")
                        old=prev.read_bytes(); compile(old,"app.py","exec")
                        atomic(RELEASE/"current.py",old); prev.unlink()
                    msg="Retour arrière demandé"
                self.send(200,page("/settings","Redémarrage",'<p>'+esc(msg)+'. Le service redémarre. <a href="/settings">Revenir à l’administration</a>.</p>',s["csrf"]))
                self.wfile.flush()
                self.server.restart=True
                threading.Thread(target=self.server.shutdown,daemon=True).start()
                return
            dest=change(path,f,upload)
            self.redirect(dest+"?msg="+urllib.parse.quote("Enregistré"))
        except (ValueError,KeyError,TypeError,sqlite3.Error,zipfile.BadZipFile,subprocess.TimeoutExpired) as e:
            s=self.session()
            self.send(400,page("/","Action refusée",'<p>'+esc(str(e))+'</p><a href="/">Retour</a>',s["csrf"] if s else None))

def self_test():
    init()
    change("/spools",{"name":"test","brand":"test","material":"PLA","color":"black","initial":"1000","grams":"1000","price":"20"},None)
    change("/printers",{"name":"test","model":"test","driver":"manual","status":"available"},None)
    change("/files",{},("test.gcode",b"G28"))
    change("/jobs",{"name":"test","printer":"1","spool":"1","file":"1","grams":"100","quantity":"2"},None)
    change("/job-state",{"id":"1","target":"running"},None)
    change("/job-state",{"id":"1","target":"done"},None)
    change("/products",{"name":"test","sku":"A","quantity":"10","price":"5"},None)
    change("/orders",{"customer":"test","product":"1","quantity":"2"},None)
    change("/order-state",{"id":"1","target":"cancelled"},None)
    change("/maintenance",{"printer":"1","name":"test","due":"2027-01-01"},None)
    change("/maintenance-done",{"id":"1"},None)
    with db() as c:
        assert c.execute("SELECT grams FROM spools").fetchone()[0]==800
        assert c.execute("SELECT quantity FROM products").fetchone()[0]==10
    for p,t in NAV: assert render(p,"test",{})[1]
    key="a"*32; code=b"print('test')"; v="999.0.0"
    digest=hashlib.sha256(code).hexdigest(); signature=hmac.new(key.encode(),(v+"\n"+digest).encode(),hashlib.sha256).hexdigest()
    out=io.BytesIO()
    with zipfile.ZipFile(out,"w") as z:
        z.writestr("app.py",code); z.writestr("manifest.json",json.dumps({"version":v,"signature":signature}))
    assert validate_update(out.getvalue(),key)==(v,code)
    try: validate_update(out.getvalue(),"b"*32)
    except ValueError: pass
    else: raise AssertionError("Invalid signature accepted")
    print("SELFTEST OK "+VERSION)

if __name__=="__main__":
    if "--self-test" in sys.argv:
        with tempfile.TemporaryDirectory() as d:
            DATA=Path(d); DB=DATA/"filario.sqlite3"; RELEASE=DATA/"release"
            self_test()
        sys.exit(0)
    if len(PASSWORD)<12: sys.exit("FILARIO_ADMIN_PASSWORD must contain at least 12 characters")
    init()
    server=ThreadingHTTPServer(("0.0.0.0",8080),Handler)
    server.restart=False
    server.serve_forever()
    server.server_close()
    sys.exit(75 if server.restart else 0)
