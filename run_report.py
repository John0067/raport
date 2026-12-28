#!/usr/bin/env python3
"""Rulează generate.py cu surse mai robuste (vreme + știri).

Ce face în plus față de generate.py:
  VREME
   1. toate orașele într-o singură cerere către Open-Meteo, cu până la 4 încercări;
   2. dacă pică, fiecare oraș separat, tot cu reîncercări;
   3. dacă un oraș tot nu merge, ultimele date bune (max. 36 h) + avertisment în subsol.
  ȘTIRI
   4. reîncercări cu pauză crescătoare la „429 Too Many Requests” / erori de server / timeout
      (respectă Retry-After), cu pauză între cererile către Google News și un User-Agent de browser;
   5. dacă o categorie rămâne goală, se afișează ultimele știri bune (max. 30 h);
   6. sfinții zilei: dacă Wikipedia dă 429, se refolosesc datele aceleiași zile salvate la rularea anterioară;
   7. avertismentele identice se afișează o singură dată, iar „429” apare scurt, nu ca text brut.
  Cache-urile (weather_cache.json, news_cache.json) se publică în site/ și se citesc la rularea următoare.

Rulare: python run_report.py   (aceleași opțiuni ca generate.py: --demo, --edition, --out)
"""
import argparse, hashlib, json, os, sys, time, urllib.error, urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import generate

ORIG_GET = generate.http_get            # funcția originală, înainte de „înlocuire”
ROOT = Path(__file__).parent
API = "https://api.open-meteo.com/v1/forecast"
CURRENT = "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m"
DAILY = ("weather_code,temperature_2m_max,temperature_2m_min,apparent_temperature_max,"
         "apparent_temperature_min,precipitation_probability_max,precipitation_sum,"
         "wind_speed_10m_max,uv_index_max,sunrise,sunset")
BROWSER_UA = {"User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/124.0 Safari/537.36 RaportZilnic/2.0")}
WIKI_UA = {"User-Agent": "RaportZilnic/2.0 (https://github.com/John0067/raport; raport personal zilnic) python-urllib"}
TIMEOUT = 45          # secunde per cerere de vreme
TRIES = 4             # încercări per cerere
MAX_AGE_H = 36        # vârsta maximă a unui oraș luat din cache
NEWS_MAX_AGE_H = 30   # vârsta maximă a unei categorii de știri luate din cache
GNEWS_GAP = 2.0       # secunde minime între două cereri către Google News
RETRY_BUDGET = {}     # secunde de așteptare rămase pentru reîncercări, separat pentru fiecare site
BUDGET_PER_HOST = 150


def log(msg):
    print(f"[raport] {msg}", file=sys.stderr)


def retry(fn, what, tries=TRIES, pause=4):
    err = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            err = e
            log(f"{what}: încercarea {i + 1}/{tries} a eșuat ({str(e)[:90]})")
            if i < tries - 1:
                time.sleep(pause * (i + 1))
    raise err


# ───────────────────────── cerere HTTP „politicoasă” (știri etc.) ─────────────────────────
_gnews_last = [0.0]


def polite_get(url, timeout=20):
    err = None
    for i in range(4):
        if "news.google.com" in url:
            gap = GNEWS_GAP - (time.time() - _gnews_last[0])
            if gap > 0:
                time.sleep(gap)
            _gnews_last[0] = time.time()
        generate.UA = WIKI_UA if "wikipedia.org" in url else BROWSER_UA   # Wikimedia cere un UA descriptiv
        try:
            return ORIG_GET(url, timeout)
        except urllib.error.HTTPError as e:
            err = e
            if e.code not in (429, 500, 502, 503, 504) or i == 3:
                raise
            ra = e.headers.get("Retry-After") if e.headers else None
            delay = min(int(ra), 60) if ra and str(ra).isdigit() else 8 * (2 ** i)   # 8, 16, 32 s
        except Exception as e:      # timeout, SSL, conexiune întreruptă
            err = e
            if i == 3:
                raise
            delay = 4 * (i + 1)
        host = urllib.parse.urlparse(url).netloc
        left = RETRY_BUDGET.setdefault(host, BUDGET_PER_HOST)
        if left < delay:
            raise err
        RETRY_BUDGET[host] = left - delay
        log(f"{url[:60]}…: {str(err)[:60]} – reîncerc peste {delay}s")
        time.sleep(delay)
    raise err


# ───────────────────────── vreme ─────────────────────────

def query(locs):
    """Una sau mai multe locații într-o cerere; întoarce mereu o listă."""
    q = {"latitude": ",".join(str(l["lat"]) for l in locs),
         "longitude": ",".join(str(l["lon"]) for l in locs),
         "timezone": "auto", "forecast_days": 5, "current": CURRENT, "daily": DAILY}
    raw = ORIG_GET(API + "?" + urllib.parse.urlencode(q), TIMEOUT)
    d = json.loads(raw.decode("utf-8"))
    d = d if isinstance(d, list) else [d]
    if len(d) != len(locs):
        raise ValueError(f"răspuns cu {len(d)} locații în loc de {len(locs)}")
    return d


def convert(loc, d):
    c, dd = d["current"], d["daily"]
    days = []
    for i in range(len(dd["time"])):
        days.append({
            "date": dd["time"][i], "code": dd["weather_code"][i],
            "tmax": dd["temperature_2m_max"][i], "tmin": dd["temperature_2m_min"][i],
            "fmax": dd["apparent_temperature_max"][i], "fmin": dd["apparent_temperature_min"][i],
            "pop": dd["precipitation_probability_max"][i] or 0,
            "precip": dd["precipitation_sum"][i] or 0,
            "wind": dd["wind_speed_10m_max"][i] or 0, "uv": dd["uv_index_max"][i] or 0,
            "sunrise": dd["sunrise"][i], "sunset": dd["sunset"][i],
        })
    for k in ("temperature_2m", "apparent_temperature", "weather_code", "wind_speed_10m", "relative_humidity_2m"):
        if c.get(k) is None:
            raise ValueError(f"valoare lipsă: {k}")
    for day in days:
        for k in ("code", "tmax", "tmin", "fmax", "fmin"):
            if day[k] is None:
                raise ValueError(f"valoare lipsă în prognoză: {k}")
    return {"loc": loc, "cur": {"temp": c["temperature_2m"], "feels": c["apparent_temperature"],
                                "code": c["weather_code"], "wind": c["wind_speed_10m"],
                                "hum": c["relative_humidity_2m"]}, "days": days}


def load_published(filename):
    """Citește un cache publicat la rularea anterioară (de pe GitHub Pages)."""
    repo = os.environ.get("GITHUB_REPOSITORY", "John0067/raport")
    owner, name = repo.split("/", 1)
    url = f"https://{owner.lower()}.github.io/{name}/{filename}"
    try:
        return json.loads(ORIG_GET(url, 20).decode("utf-8"))
    except Exception as e:
        log(f"nu am {filename} anterior ({str(e)[:70]})")
        return {}


def age_hours(iso, now_utc):
    return (now_utc - datetime.fromisoformat(iso)).total_seconds() / 3600


def weather_from_cache(entry, loc, today_iso, now_utc):
    try:
        if age_hours(entry["fetched"], now_utc) > MAX_AGE_H:
            return None
        w = dict(entry["w"])
        w["loc"] = loc
        w["days"] = [d for d in w["days"] if d["date"] >= today_iso]
        return w if w["days"] else None
    except Exception:
        return None


def news_key(feeds):
    return hashlib.sha1(json.dumps(feeds, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


# ───────────────────── ediții (dimineață / prânz / seară) și imaginea zilei ─────────────────────
GREET = {"morning": ("Bună dimineața", "☕"), "midday": ("Bună ziua", "☀️"), "evening": ("Bună seara", "🌙")}
POTD_MAX_AGE_H = 72


def fetch_potd(day):
    """Imaginea zilei de pe Wikimedia Commons (prin feed-ul Wikipedia, fără cheie API)."""
    from html import unescape
    import re
    for d in (day, day - timedelta(days=1)):
        url = f"https://en.wikipedia.org/api/rest_v1/feed/featured/{d.year}/{d.month:02d}/{d.day:02d}"
        j = json.loads(generate.http_get(url, 30).decode("utf-8"))
        im = j.get("image") or {}
        src = (im.get("thumbnail") or {}).get("source") or (im.get("image") or {}).get("source")
        if not src:
            continue
        clean = lambda t: re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", t or ""))).strip()
        return {"date": d.isoformat(), "src": src,
                "title": clean((im.get("title") or "").replace("File:", "").rsplit(".", 1)[0].replace("_", " ")),
                "desc": clean((im.get("description") or {}).get("text")),
                "artist": clean((im.get("artist") or {}).get("text")),
                "page": im.get("file_page") or ""}
    raise ValueError("feed fără imaginea zilei")


def potd_html(p):
    from html import escape as e
    cap = e(p.get("desc") or p.get("title") or "")
    if len(cap) > 320:
        cap = cap[:317].rsplit(" ", 1)[0] + "…"
    credit = "Wikimedia Commons" + (f" · {e(p['artist'])[:80]}" if p.get("artist") else "")
    link = f'<a href="{e(p["page"], quote=True)}" target="_blank" rel="noopener">{credit}</a>' if p.get("page") else credit
    return ('<div class="card potd"><h2>📸 Imaginea zilei</h2>'
            f'<a href="{e(p.get("page") or p["src"], quote=True)}" target="_blank" rel="noopener">'
            f'<img src="{e(p["src"], quote=True)}" alt="{e(p.get("title") or "Imaginea zilei", quote=True)}" loading="lazy"></a>'
            f'<p class="muted">{cap}</p><p class="muted tiny">{link}</p></div>')


def jokes_for(day, n=3):
    """n bancuri pe zi, din teme diferite, din jokes.json (scrise o dată, fără repetări până se epuizează lista)."""
    f = ROOT / "jokes.json"
    if not f.exists():
        return []
    themes = json.loads(f.read_text(encoding="utf-8"))
    flat = []
    for j in range(max(len(t["bancuri"]) for t in themes)):
        if sum(j < len(t["bancuri"]) for t in themes) < 5:
            break          # rundele aproape goale s-ar repeta pe aceeași temă
        for t in themes:
            if j < len(t["bancuri"]):
                flat.append((t["tema"], t["bancuri"][j]))
    base = day.toordinal() * n
    return [flat[(base + k) % len(flat)] for k in range(n)]


def jokes_html(items):
    from html import escape as e
    if not items:
        return ""
    li = "".join(f'<li><span class="src">{e(t)}</span>{e(b)}</li>' for t, b in items)
    return f'<div class="card jokes"><h2>😄 Bancurile zilei</h2><ul class="plain">{li}</ul></div>'


def edition_by_clock(tzname):
    h = datetime.now(ZoneInfo(tzname)).hour
    return "morning" if h < 11 else "midday" if h < 15 else "evening"


def build_page(args, potd=None):
    """Rulează generate.build (care știe doar dimineață/seară) și adaptează pagina:
    salut pe 3 ediții, clasa de fundal și imaginea zilei."""
    import re
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    ed = args.edition or edition_by_clock(cfg.get("timezone", "Europe/Prague"))
    args.edition = "evening" if ed == "evening" else "morning"
    generate.build(args)
    f = ROOT / args.out / "index.html"
    page = f.read_text(encoding="utf-8")
    word, emoji = GREET[ed]
    page = re.sub(r"<h1>(?:Bună dimineața|Bună seara)((?:, [^<]*?)?) (?:☕|🌙)</h1>",
                  lambda m: f"<h1>{word}{m.group(1)}! {emoji}</h1>", page, count=1)
    page = re.sub(r'<body class="[^"]*">', f'<body class="{ed}">', page, count=1)
    extra = (potd_html(potd) if potd else "") + jokes_html(jokes_for(datetime.now(ZoneInfo(cfg.get("timezone", "Europe/Prague"))).date()))
    if extra:
        page = page.replace("<footer>", extra + "\n  <footer>", 1)
    f.write_text(page, encoding="utf-8")
    return ed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--edition", choices=["morning", "midday", "evening"])
    ap.add_argument("--out", default="site")
    args = ap.parse_args()
    if args.demo:
        demo_p = {"date": "2026-12-28", "src": "https://upload.wikimedia.org/x.jpg", "title": "Demo",
                  "desc": "Imagine demo", "artist": "Autor", "page": "https://commons.wikimedia.org/wiki/File:Demo.jpg"}
        return build_page(args, demo_p)

    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg.get("timezone", "Europe/Prague"))
    today_iso = datetime.now(tz).date().isoformat()
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat(timespec="seconds")
    locs = cfg["locations"]

    # — comportament comun: User-Agent de browser, reîncercări, avertismente scurte și fără dubluri
    generate.UA = BROWSER_UA
    generate.http_get = polite_get
    orig_warn, warned = generate.warn, set()

    def warn(what, err):
        s = str(err)
        if "429" in s:
            s = "sursă supraîncărcată temporar (429)"
        if (what, s) in warned:
            return
        warned.add((what, s))
        orig_warn(what, s)
    generate.warn = warn

    # — vreme
    wcache = load_published("weather_cache.json")
    w_fresh, batch = {}, {}
    try:
        for loc, d in zip(locs, retry(lambda: query(locs), "vreme, cerere grupată")):
            try:
                batch[loc["name"]] = convert(loc, d)
            except Exception as e:
                log(f"{loc['name']}: date incomplete în cererea grupată ({e})")
    except Exception as e:
        log(f"cererea grupată a eșuat, încerc orașele pe rând ({str(e)[:80]})")

    def fetch_weather(loc):
        name = loc["name"]
        w = batch.get(name)
        if w is None:
            try:
                w = retry(lambda: convert(loc, query([loc])[0]), f"vreme {name}")
            except Exception as e:
                old = weather_from_cache(wcache.get(name, {}), loc, today_iso, now_utc)
                if old is None:
                    raise
                warn(f"vreme {name}", f"date vechi din {wcache[name]['fetched'][:16].replace('T', ' ')} UTC "
                                      f"(sursa nu a răspuns: {str(e)[:50]})")
                return old
        w_fresh[name] = {"fetched": now_iso, "w": w}
        return w
    generate.fetch_weather = fetch_weather

    # — știri: dacă o categorie rămâne goală, folosesc ultimele știri bune
    ncache = load_published("news_cache.json")
    n_fresh = {}
    orig_news = generate.fetch_news_category

    def fetch_news_category(feeds, n):
        key = news_key(feeds)
        items = orig_news(feeds, n)
        if items:
            n_fresh[key] = {"fetched": now_iso, "items": items}
            return items
        old = ncache.get(key)
        try:
            if old and old["items"] and age_hours(old["fetched"], now_utc) <= NEWS_MAX_AGE_H:
                log(f"știri {key}: folosesc cache din {old['fetched'][:16]}")
                n_fresh[key] = old
                return old["items"]
        except Exception:
            pass
        return items
    generate.fetch_news_category = fetch_news_category

    # — sfinții zilei: dacă Wikipedia nu răspunde, refolosesc datele aceleiași zile din rularea anterioară
    scache = load_published("saints_cache.json")
    s_fresh = {}
    orig_saints = generate.fetch_sarbatori_ro

    def fetch_sarbatori_ro(d):
        try:
            items = orig_saints(d)
            s_fresh.update(date=d.isoformat(), items=[list(x) for x in items])
            return items
        except Exception:
            if scache.get("date") == d.isoformat() and scache.get("items"):
                log("sfinții zilei: folosesc datele salvate azi")
                s_fresh.update(scache)
                return [tuple(x) for x in scache["items"]]
            raise
    generate.fetch_sarbatori_ro = fetch_sarbatori_ro

    # — imaginea zilei (cu cache; dacă nu merge deloc, secțiunea lipsește)
    pcache = load_published("potd_cache.json")
    potd = None
    try:
        potd = retry(lambda: fetch_potd(datetime.now(tz).date()), "imaginea zilei", tries=3)
    except Exception as e:
        if pcache.get("src") and age_hours(pcache.get("fetched", "1970-01-01T00:00:00+00:00"), now_utc) <= POTD_MAX_AGE_H:
            log("imaginea zilei: folosesc ultima imagine salvată")
            potd = pcache
        else:
            log(f"imaginea zilei: lipsește ({str(e)[:70]})")
    if potd:
        potd.setdefault("fetched", now_iso)

    build_page(args, potd)

    # — salvez cache-urile pentru rularea următoare
    out = ROOT / args.out
    out.mkdir(parents=True, exist_ok=True)
    wkeep = {n: wcache[n] for n in wcache if n in {l["name"] for l in locs}}
    wkeep.update(w_fresh)
    (out / "weather_cache.json").write_text(json.dumps(wkeep, ensure_ascii=False), encoding="utf-8")
    nkeep = {k: v for k, v in ncache.items() if age_hours(v.get("fetched", "1970-01-01T00:00:00+00:00"), now_utc) <= 7 * 24}
    nkeep.update(n_fresh)
    (out / "news_cache.json").write_text(json.dumps(nkeep, ensure_ascii=False), encoding="utf-8")
    if potd:
        (out / "potd_cache.json").write_text(json.dumps(potd, ensure_ascii=False), encoding="utf-8")
    if s_fresh:
        (out / "saints_cache.json").write_text(json.dumps(s_fresh, ensure_ascii=False), encoding="utf-8")
    log(f"gata: vreme {len(w_fresh)}/{len(locs)} proaspete · știri {len(n_fresh)} categorii")


if __name__ == "__main__":
    main()
