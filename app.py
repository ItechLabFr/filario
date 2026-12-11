import os, sys, re, json, sqlite3, secrets, hashlib, hmac, time, html, io, zipfile, shutil, threading, subprocess, tempfile, urllib.request, urllib.parse
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from contextlib import contextmanager

VERSION = "1.0.0-beta.1"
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
:root{color-scheme:dark;--bg:#101820;--panel:#17232e;--line:#314352;--accent:#56d2c1;--text:#eaf1f5}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px system-ui,sans-serif}a{color:var(--accent);text-decoration:none}aside{width:218px;background:#111e28;border-right:1px solid var(--line);position:fixed;inset:0 auto 0 0;padding:24px 16px;overflow:auto}aside h1{font-size:29px;margin:0;color:var(--accent)}aside small{color:#9eafbc}nav{display:grid;gap:4px;margin-top:22px}nav a{padding:10px 12px;border-radius:8px;color:#c7d7e1}nav a:hover,nav a.active{background:#24404a;color:var(--accent)}main{margin-left:218px;padding:32px;max-width:1600px}h2{font-size:29px;margin-top:0}h3{margin:0 0 16px}form:not(.inline),.panel,.metric{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px;margin:0 0 20px}.fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:13px;margin-bottom:15px}label{display:grid;gap:6px;color:#b8cbd7}input,select{width:100%;padding:10px;color:var(--text);background:#101820;border:1px solid var(--line);border-radius:7px;min-width:0}button{background:#56d2c1;color:#10232b;border:0;border-radius:7px;padding:9px 13px;font-weight:650;cursor:pointer}button:hover{filter:brightness(.9)}.inline{display:inline-block;margin:3px}.inline select{display:inline;width:auto}.scroll{overflow:auto;border:1px solid var(--line);border-radius:10px;margin-bottom:24px}table{width:100%;border-collapse:collapse;background:var(--panel)}th,td{text-align:left;padding:12px;border-bottom:1px solid var(--line);vertical-align:middle}th{color:#b4c6d1;white-space:nowrap}td{overflow-wrap:anywhere}tr:last-child td{border-bottom:0}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px}.metric b{display:block;font-size:30px;color:var(--accent);margin-top:7px}.notice{padding:12px;background:#24404a;border-radius:8px;margin-bottom:20px}.muted{color:#a7bac7}progress{accent-color:var(--accent);width:100px}pre{white-space:pre-wrap;overflow-wrap:anywhere}.login{max-width:440px;margin:10vh auto;padding:20px}@media(max-width:720px){aside{position:static;width:auto;border-right:0}nav{display:flex;flex-wrap:wrap;margin-top:12px}nav a{padding:7px}main{margin:0;padding:18px}.fields{grid-template-columns:1fr}}
"""
NAV=[("/","Vue générale"),("/spools","Filaments"),("/printers","Imprimantes"),("/files","Fichiers"),("/jobs","Production"),("/maintenance","Maintenance"),("/products","Produits"),("/orders","Commandes"),("/history","Historique"),("/settings","Administration")]
def page(path,title,body,csrf=None,msg=""):
    menu='<aside><h1>Filario</h1><small>Atelier 3D · '+VERSION+'</small><nav>'+''.join('<a class="'+("active" if p==path else "")+'" href="'+p+'">'+t+'</a>' for p,t in NAV)+'</nav>'+action("/logout",csrf,0,"Déconnexion")+'</aside>' if csrf else ""
    return '<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>'+esc(title)+' · Filario</title><style>'+CSS+'</style></head><body>'+menu+'<main '+('class="login"' if not csrf else '')+'><h2>'+esc(title)+'</h2>'+('<div class="notice">'+esc(msg)+'</div>' if msg else '')+body+'</main></body></html>'

def options(c,t):
    return [(x["id"],x["name"]) for x in c.execute("SELECT id,name FROM "+t+" ORDER BY name")]

def render(path,csrf,q):
    with db() as c:
        if path=="/":
            metrics=[("Bobines",c.execute("SELECT count(*) FROM spools").fetchone()[0]),("Filament restant",str(round(c.execute("SELECT coalesce(sum(grams),0) FROM spools").fetchone()[0]/1000,2))+" kg"),("Imprimantes",c.execute("SELECT count(*) FROM printers").fetchone()[0]),("Production en cours",c.execute("SELECT count(*) FROM jobs WHERE status='running'").fetchone()[0]),("Pièces terminées",c.execute("SELECT coalesce(sum(quantity),0) FROM jobs WHERE status='done'").fetchone()[0]),("Commandes ouvertes",c.execute("SELECT count(*) FROM orders WHERE status='open'").fetchone()[0])]
            body='<div class="metrics">'+''.join('<div class="metric">'+esc(k)+'<b>'+esc(v)+'</b></div>' for k,v in metrics)+'</div><h3>Bobines à réapprovisionner (moins de 200 g)</h3>'+table(["Bobine","Restant"],[(esc(x["name"]),esc(x["grams"])) for x in c.execute("SELECT * FROM spools WHERE grams<200 ORDER BY grams")])+'<h3>Activité récente</h3>'+history(c,10)
            return "Vue générale",body
        if path=="/spools":
            s=c.execute("SELECT * FROM spools WHERE id=?",(int(q.get("edit","0")),)).fetchone()
            def val(k,d=""): return s[k] if s else d
            b='<input type="hidden" name="id" value="'+str(s["id"] if s else 0)+'">'+field("name","Nom",value=val("name"))+field("brand","Marque",value=val("brand"))+field("material","Matériau",value=val("material","PLA"))+field("color","Couleur",value=val("color","#56d2c1"))+field("initial","Poids initial (g)","number",val("initial",1000))+field("grams","Poids restant (g)","number",val("grams",1000))+field("price","Prix (€)","number",val("price",0))+field("location","Emplacement",value=val("location"),required=False)
            body=form("/spools",csrf,b,"Modifier la bobine" if s else "Nouvelle bobine")
            rows=[]
            for x in c.execute("SELECT * FROM spools ORDER BY id DESC"):
                rows.append((esc(x["id"]),esc(x["name"]),esc(x["brand"]),esc(x["material"]),esc(x["color"]),esc(x["grams"])+" g <progress max='"+str(x["initial"])+"' value='"+str(x["grams"])+"'></progress>",esc(x["price"]),esc(x["location"]),'<a href="/spools?edit='+str(x["id"])+'">Modifier</a> '+action("/delete/spools",csrf,x["id"],"Supprimer")))
            return "Filaments",body+table(["ID","Nom","Marque","Matière","Couleur","Restant","Prix €","Emplacement","Actions"],rows)
        if path=="/printers":
            p=c.execute("SELECT * FROM printers WHERE id=?",(int(q.get("edit","0")),)).fetchone()
            def val(k,d=""): return p[k] if p else d
            b='<input type="hidden" name="id" value="'+str(p["id"] if p else 0)+'">'+field("name","Nom",value=val("name"))+field("model","Modèle",value=val("model"))+select("driver","Connecteur",[(x,x) for x in ("manual","octoprint","moonraker")],val("driver","manual"))+field("url","URL réseau",value=val("url"),required=False)+field("api_key","Nouvelle clé API (vide = conserver)","password",required=False)+select("status","État manuel",[(x,x) for x in ("available","busy","offline","maintenance")],val("status","available"))
            body=form("/printers",csrf,b,"Configurer une imprimante")
            rows=[]
            for x in c.execute("SELECT * FROM printers ORDER BY name"):
                a='<a href="/printers?edit='+str(x["id"])+'">Modifier</a> '+action("/delete/printers",csrf,x["id"],"Supprimer")
                if x["driver"]!="manual": a+=' <a href="/printer-status?id='+str(x["id"])+'">État réel</a>'
                rows.append((esc(x["name"]),esc(x["model"]),esc(x["driver"]),esc(x["status"]),a))
            return "Imprimantes",body+table(["Nom","Modèle","Connecteur","État manuel","Actions"],rows)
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
