#!/usr/bin/env python3
"""Sledování pronájmů ve Zlíně a okolí – stahuje nabídky, drží historii cen, chystá data pro web."""
import datetime as dt, json, math, pathlib, re, statistics, time, unicodedata
import urllib.parse as up, urllib.robotparser
from zoneinfo import ZoneInfo
import requests, yaml
from bs4 import BeautifulSoup

ROOT = pathlib.Path(__file__).resolve().parent
CFG = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
DATA, DOCS = ROOT / "data", ROOT / "docs"
DATA.mkdir(exist_ok=True); DOCS.mkdir(exist_ok=True)
NOW = dt.datetime.now(ZoneInfo("Europe/Prague"))
TODAY = NOW.date().isoformat()
ALLOWED = {"1+kk", "1+1", "2+kk", "2+1", "pokoj", None}
GROUPS = {"1+kk / 1+1": {"1+kk", "1+1"}, "2+kk / 2+1": {"2+kk", "2+1"}, "pokoj": {"pokoj"}}
PRICE_KEYS = ("price", "priceCzk", "price_czk", "rent", "cena", "priceTotal")

S = requests.Session()
S.headers.update({"User-Agent": CFG["user_agent"], "Accept-Language": "cs-CZ,cs;q=0.9"})
_robots = {}

# ---------- pomocné funkce ----------
def load(p, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

def save(p, obj):
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")

def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s.lower()).strip()

def med(xs):
    xs = [x for x in xs if x]
    return round(statistics.median(xs)) if xs else None

def int_price(x):
    if isinstance(x, dict):
        x = x.get("value_raw") or x.get("value") or x.get("amount")
    if isinstance(x, (int, float)):
        v = int(x)
    else:
        m = re.search(r"\d[\d \xa0.]*", str(x or ""))
        v = int(re.sub(r"\D", "", m.group())) if m else None
    return v if v and 1000 <= v <= 100000 else None

DISP_RE = re.compile(r"\b(?:disp_)?([1-6])\s*(?:\+|_)\s*(kk|1)\b")
def disp_of(text):
    t = norm(text)
    m = DISP_RE.search(t)
    if m:
        return f"{m.group(1)}+{m.group(2)}"
    if "garson" in t:
        return "1+kk"
    if any(w in t for w in ("spolubydl", "pokoj", "podnajem")):
        return "pokoj"
    return None

def area_of(text):
    m = re.search(r"(\d{1,3}(?:[.,]\d)?)\s*m(?:2|²)", str(text or ""))
    return float(m.group(1).replace(",", ".")) if m else None

def haversine(a, b, c, d):
    r = math.radians
    h = math.sin(r(c - a) / 2) ** 2 + math.cos(r(a)) * math.cos(r(c)) * math.sin(r(d - b) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))

ZONES = sorted(((norm(k), v) for k, v in CFG["zones"].items()), key=lambda kv: -len(kv[0]))
def zone_minutes(s):
    s = norm(s)
    return next((v for k, v in ZONES if k in s), None)

# ---------- síť ----------
def robots_ok(url):
    p = up.urlparse(url); base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = S.get(base + "/robots.txt", timeout=20)
            rp.parse(r.text.splitlines() if r.ok else [])
        except requests.RequestException:
            rp.parse([])
        _robots[base] = rp
    return _robots[base].can_fetch(S.headers["User-Agent"], url)

def fetch(url):
    time.sleep(CFG.get("delay_s", 4))
    r = S.get(url, timeout=30); r.raise_for_status()
    return r.text

def page_url(url, mode, i):
    if i == 0 or mode == "none":
        return url
    p = up.urlparse(url)
    if mode == "bazos":
        return p._replace(path=p.path.rstrip("/") + f"/{i * 20}/").geturl()
    if mode.startswith("query:"):
        q = dict(up.parse_qsl(p.query)); q[mode.split(":", 1)[1]] = str(i + 1)
        return p._replace(query=up.urlencode(q, safe="+,")).geturl()
    return url

# ---------- parsery ----------
def parse_bazos(html, src):
    out = []
    for it in BeautifulSoup(html, "html.parser").select("div.inzeraty"):
        a = it.select_one("h2.nadpis a")
        if not a:
            continue
        url = up.urljoin(src["url"], a["href"])
        m = re.search(r"/inzerat/(\d+)", url)
        pr, loc, desc = (it.select_one(c) for c in (".inzeratycena", ".inzeratylok", ".popis"))
        title = a.get_text(" ", strip=True)
        out.append(dict(uid=m.group(1) if m else url, url=url, title=title,
                        price=int_price(pr.get_text() if pr else None),
                        locality=loc.get_text(" ", strip=True) if loc else "",
                        text=title + " " + (desc.get_text(" ", strip=True) if desc else "")))
    return out

def parse_idnes(html, src):
    out = []
    for it in BeautifulSoup(html, "html.parser").select(".c-products__item"):
        a = it.select_one("a.c-products__link") or it.find("a", href=True)
        if not a:
            continue
        url = up.urljoin(src["url"], a["href"])
        m = re.search(r"/([0-9a-f]{24})/?", url)
        t, pr, loc = (it.select_one(c) for c in (".c-products__title", ".c-products__price", ".c-products__info"))
        title = (t or a).get_text(" ", strip=True)
        out.append(dict(uid=m.group(1) if m else url, url=url, title=title,
                        price=int_price(pr.get_text() if pr else None),
                        locality=loc.get_text(" ", strip=True) if loc else "", text=title))
    return out

def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)

def flat_text(v):
    if isinstance(v, dict):
        return ", ".join(t for t in (flat_text(x) for x in v.values()) if t)
    return v if isinstance(v, str) else ""

def find_geo(d, depth=0):
    if not isinstance(d, dict) or depth > 2:
        return None, None
    for a, b in (("lat", "lng"), ("lat", "lon"), ("latitude", "longitude"), ("gps_lat", "gps_lon")):
        if isinstance(d.get(a), (int, float)) and isinstance(d.get(b), (int, float)):
            return d[a], d[b]
    for k in ("gps", "geo", "location", "coordinates", "locality", "address"):
        la, lo = find_geo(d.get(k), depth + 1)
        if la:
            return la, lo
    return None, None

def parse_embedded(html, src):
    """Obecný parser: najde v JSON datech stránky (Next.js, JSON-LD) objekty, které vypadají jako inzerát."""
    host = up.urlparse(src["url"]).netloc
    blobs = []
    for s in BeautifulSoup(html, "html.parser").find_all("script"):
        if s.get("id") == "__NEXT_DATA__" or "json" in (s.get("type") or ""):
            try:
                blobs.append(json.loads(s.string or ""))
            except ValueError:
                pass
    out = {}
    for b in blobs:
        for d in walk(b):
            price = next((int_price(d[k]) for k in PRICE_KEYS if k in d and int_price(d[k])), None)
            link = d.get("url") or d.get("uri") or d.get("detailUrl") or d.get("absoluteUrl")
            uid = d.get("hash_id") or d.get("id") or link
            if not (price and isinstance(link, str) and uid):
                continue
            if not link.startswith(("http", "/")):
                link = src.get("link_prefix", "") + link
            link = up.urljoin(src["url"], link)
            if up.urlparse(link).netloc != host:
                continue
            text = " ".join(flat_text(d.get(k)) for k in
                            ("name", "title", "headline", "disposition", "description", "imageAltText"))
            la, lo = find_geo(d)
            area = next((float(d[k]) for k in ("surface", "usable_area", "area", "floorSize")
                         if isinstance(d.get(k), (int, float))), None)
            out[str(uid)] = dict(uid=str(uid), url=link, title=text.strip()[:140] or link, price=price,
                                 area=area, lat=la, lon=lo, text=text,
                                 locality=flat_text(d.get("locality") or d.get("address") or d.get("areaServed")))
    return list(out.values())

PARSERS = {"bazos": parse_bazos, "idnes": parse_idnes, "embedded": parse_embedded}

# ---------- běh ----------
def run_source(src):
    if not robots_ok(src["url"]):
        return [], "skipped", "robots.txt nepovoluje automatický přístup – použijte hlídání přímo na portálu"
    host, found = up.urlparse(src["url"]).netloc, {}
    for i in range(src.get("max_pages", 5)):
        url = page_url(src["url"], src.get("paging", "none"), i)
        if not robots_ok(url):
            break
        try:
            items = PARSERS[src["parser"]](fetch(url), src)
        except requests.RequestException:
            if i == 0:
                raise
            break
        new = 0
        for x in items:
            x["id"] = f"{host}:{x.pop('uid')}"
            if x["id"] not in found:
                found[x["id"]] = x; new += 1
        if not new:
            break
    return list(found.values()), "ok", f"{len(found)} nabídek"

def work_coords():
    w = dict(CFG["work"])
    if w.get("lat"):
        return w
    cache = DATA / "work.json"
    if cache.exists():
        return {**w, **load(cache, {})}
    try:
        r = S.get("https://nominatim.openstreetmap.org/search",
                  params={"q": w["address"], "format": "json", "limit": 1}, timeout=20)
        hit = r.json()[0]
        c = {"lat": float(hit["lat"]), "lon": float(hit["lon"])}
        save(cache, c)
        return {**w, **c}
    except Exception:
        return w

def enrich(l, work):
    blob = " ".join(str(l.get(k) or "") for k in ("title", "text", "locality"))
    l["disp"] = l.get("disp") or disp_of(blob)
    l["area"] = l.get("area") or area_of(blob)
    l["minutes"] = zone_minutes((l.get("locality") or "") + " " + (l.get("title") or ""))
    if l.get("lat") and work.get("lat"):
        l["km"] = round(haversine(l["lat"], l["lon"], work["lat"], work["lon"]), 1)
    l["ppm"] = round(l["price"] / l["area"]) if l.get("area") else None
    l.pop("text", None)
    return l

def main():
    work = work_coords()
    db = load(DATA / "listings.json", {})
    market = load(DATA / "market.json", [])
    status, cap = [], CFG.get("price_cap", 16000)

    for src in CFG["sources"]:
        try:
            items, st, msg = run_source(src)
        except Exception as e:
            items, st, msg = [], "error", f"{type(e).__name__}: {e}"[:200]
        kept = set()
        for l in items:
            if not l.get("price") or l["price"] > cap:
                continue
            l = enrich(l, work)
            if l["disp"] not in ALLOWED:
                continue
            kept.add(l["id"])
            rec = db.get(l["id"])
            if rec is None:
                rec = {**l, "source": src["name"], "first_seen": TODAY,
                       "history": [{"d": TODAY, "p": l["price"]}]}
            else:
                if rec["history"][-1]["p"] != l["price"]:
                    rec["history"].append({"d": TODAY, "p": l["price"]})
                rec.update({k: v for k, v in l.items() if v is not None})
            rec.update(last_seen=TODAY, active=True)
            db[l["id"]] = rec
        if st == "ok":  # stažené nabídky označ jen u zdroje, který dnes proběhl v pořádku
            for k, rec in db.items():
                if rec.get("source") == src["name"] and k not in kept:
                    rec["active"] = False
        status.append(dict(name=src["name"], status=st, msg=msg, kept=len(kept), url=src["url"]))
        print(f"[{st}] {src['name']}: {msg}; po filtru {len(kept)}")

    # stejná nabídka na více portálech
    keyed = {}
    for k, r in db.items():
        r["dups"] = []
        if r.get("active") and r.get("area"):
            keyed.setdefault((r.get("disp"), round(r["area"]), r["price"]), []).append(k)
    for ks in keyed.values():
        for k in ks:
            db[k]["dups"] = [db[o]["url"] for o in ks if o != k]

    active = [r for r in db.values() if r.get("active")]
    snap = {"d": TODAY}
    for g, ds in GROUPS.items():
        rows = [r for r in active if r.get("disp") in ds]
        snap[g] = dict(n=len(rows), median=med(r["price"] for r in rows), ppm=med(r.get("ppm") for r in rows))
    market = [m for m in market if m["d"] != TODAY] + [snap]

    cutoff = (NOW.date() - dt.timedelta(days=60)).isoformat()
    save(DATA / "listings.json", db)
    save(DATA / "market.json", market)
    save(DOCS / "data.json", dict(
        generated=NOW.isoformat(timespec="minutes"), work=work, budget=CFG["budget"],
        max_minutes=CFG["max_minutes"], sources=status, market=market,
        benchmarks=CFG.get("benchmarks", []),
        listings=[r for r in db.values() if r.get("active") or r["last_seen"] >= cutoff]))

if __name__ == "__main__":
    main()
