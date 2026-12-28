#!/usr/bin/env python3
"""Henter kulturarrangementer fra åpne kilder og oppdaterer events.json.

Kilder (se data/sources.json):
  * ticketmaster – Ticketmaster Discovery API (krever miljøvariabelen TM_API_KEY)
  * jsonld       – arrangørens egne programsider med schema.org/Event (JSON-LD),
                   evt. ved å følge lenker til enkeltarrangementer
  * tribe        – WordPress «The Events Calendar» sitt åpne REST-API
  * ical         – .ics-kalenderstrømmer

Regler:
  * robots.txt respekteres for alle nettsider (API-er med nøkkel unntatt).
  * Maks ett kall i sekundet per vert, tydelig User-Agent.
  * Manuelt registrerte arrangementer beholdes og berikes, aldri overskrives.
  * firstSeen/lastSeen registreres for hvert arrangement; isNew = sett første gang
    de siste NEW_DAYS dagene (men ikke ved en kildes aller første kjøring).

Bare standardbiblioteket brukes, så det trengs ingen pip install.
"""
import argparse
import datetime as dt
import gzip
import html
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from html.parser import HTMLParser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVENTS = os.path.join(ROOT, "events.json")
SOURCES = os.path.join(ROOT, "data", "sources.json")
GEOCACHE = os.path.join(ROOT, "data", "geocache.json")

UA = "Kulturkart-eventbot/1.0 (+https://github.com/jimthgu-spec/Kulturkalender)"
TZ = dt.timezone(dt.timedelta(hours=1))  # norsk vintertid; brukes bare til datostempel
NEW_DAYS = 14
GONE_DAYS = 7          # hentede arrangementer som ikke er sett på 7 dager fjernes
HORIZON_DAYS = 400     # ikke ta med arrangementer lenger fram enn dette

REGIONS = {  # navn: (lat, lng, radius km)
    "Romsdal": (62.737, 7.16, 75),
    "Trondheim": (63.43, 10.39, 45),
    "Oslo": (59.913, 10.75, 45),
    "Bergen": (60.392, 5.322, 45),
}

LOG = []


def log(*a):
    s = " ".join(str(x) for x in a)
    LOG.append(s)
    print(s, flush=True)


# ---------------------------------------------------------------- HTTP

_last_hit = {}
_robots = {}


def _host(url):
    return urllib.parse.urlsplit(url).netloc.lower()


def robots_ok(url):
    p = urllib.parse.urlsplit(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            body, status = _raw_get(base + "/robots.txt", check_robots=False)
            if status >= 400:
                rp.parse([])  # ingen robots.txt = alt tillatt
            else:
                rp.parse(body.decode("utf-8", "replace").splitlines())
        except Exception:
            rp.parse([])
        _robots[base] = rp
    return _robots[base].can_fetch(UA, url)


def _raw_get(url, check_robots=True, headers=None, timeout=25):
    if check_robots and not robots_ok(url):
        raise PermissionError("robots.txt tillater ikke " + url)
    p = urllib.parse.urlsplit(url)
    url = urllib.parse.urlunsplit((p.scheme, p.netloc.encode("idna").decode() if not p.netloc.isascii() else p.netloc,
                                   urllib.parse.quote(p.path, safe="/%:@!$&'()*+,;=~"),
                                   urllib.parse.quote(p.query, safe="/%:@!$&'()*+,;=~?"), ""))
    h = _host(url)
    wait = 1.0 - (time.time() - _last_hit.get(h, 0))
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/json,text/calendar;q=0.9,*/*;q=0.5",
        "Accept-Encoding": "gzip",
        "Accept-Language": "nb-NO,nb;q=0.9,no;q=0.8,en;q=0.5",
        **(headers or {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            status = r.status
    except urllib.error.HTTPError as e:
        body, status = e.read() or b"", e.code
    finally:
        _last_hit[h] = time.time()
    return body, status


def get_text(url, **kw):
    body, status = _raw_get(url, **kw)
    if status >= 400:
        raise IOError(f"HTTP {status} for {url}")
    return body.decode("utf-8", "replace")


def get_json(url, **kw):
    return json.loads(get_text(url, **kw))


# ---------------------------------------------------------------- hjelpere

def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("ø", "o").replace("æ", "ae").replace("å", "a")
    return re.sub(r"[^a-z0-9]+", "", s)


def slug(s, n=60):
    s = unicodedata.normalize("NFKD", str(s or "").lower())
    s = s.replace("ø", "o").replace("æ", "ae").replace("å", "a")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:n] or "x"


def km(a_lat, a_lng, b_lat, b_lng):
    r = math.pi / 180
    x = (math.sin((b_lat - a_lat) * r / 2) ** 2 +
         math.cos(a_lat * r) * math.cos(b_lat * r) * math.sin((b_lng - a_lng) * r / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(x))


def region_for(lat, lng, city=None):
    best = None
    for name, (rl, rg, rad) in REGIONS.items():
        d = km(lat, lng, rl, rg)
        if d <= rad and (best is None or d < best[0]):
            best = (d, name)
    return best[1] if best else (city or "Norge")


def strip_html(s, n=300):
    s = re.sub(r"<[^>]+>", " ", str(s or ""))
    s = re.sub(r"\s+", " ", html.unescape(s)).strip()
    if len(s) > n:
        s = s[:n].rsplit(" ", 1)[0] + " …"
    return s


def parse_dt(s):
    """Returnerer (YYYY-MM-DD, HH:MM|None) fra ISO-tekst."""
    if not s:
        return None, None
    s = str(s).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}))?", s)
    if not m:
        return None, None
    d, t = m.group(1), m.group(2)
    # Konverter UTC/offset-tid til norsk lokaltid når det er oppgitt sone.
    if t and re.search(r"(Z|[+-]\d{2}:?\d{2})$", s):
        try:
            x = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
            local = x.astimezone(oslo_tz_for(x))
            d, t = local.strftime("%Y-%m-%d"), local.strftime("%H:%M")
        except ValueError:
            pass
    if t == "00:00":
        t = None
    return d, t


def oslo_tz_for(x):
    """Enkel norsk sommertid: siste søndag i mars 01 UTC – siste søndag i oktober 01 UTC."""
    y = x.astimezone(dt.timezone.utc).year

    def last_sunday(month):
        d = dt.datetime(y, month + 1, 1, 1, tzinfo=dt.timezone.utc) - dt.timedelta(days=1)
        return d - dt.timedelta(days=(d.weekday() + 1) % 7)
    u = x.astimezone(dt.timezone.utc)
    summer = last_sunday(3) <= u < last_sunday(10)
    return dt.timezone(dt.timedelta(hours=2 if summer else 1))


KIND_WORDS = [
    ("festival", "festival"), ("standup", "standup"), ("stand-up", "standup"), ("komikk", "standup"),
    ("humor", "standup"), ("comedy", "standup"), ("teater", "teater"), ("forestilling", "teater"),
    ("musikal", "teater"), ("opera", "teater"), ("ballett", "teater"), ("dans", "teater"),
    ("barn", "familie"), ("familie", "familie"), ("konsert", "konsert"), ("jazz", "konsert"),
    ("musikk", "konsert"), ("music", "konsert"), ("theatre", "teater"), ("theater", "teater"),
]


def guess_kind(*texts, default="konsert"):
    t = " ".join(str(x or "") for x in texts).lower()
    for w, k in KIND_WORDS:
        if w in t:
            return k
    return default


SPORT = re.compile(r"formula ?1|grand prix|\bf1\b|fotball|champions league|premier league|eliteserien|"
                   r"\b(vm|em|ol)[- ]|håndball|ishockey|\bstorskjerm\b.*\bkamp", re.I)

SKIP_TITLE = re.compile(
    r"\b(vip|parkering|parking|gavekort|gift ?card|upgrade|oppgradering|hospitality|"
    r"pakke|package|garderobe|meet ?& ?greet|fast ?lane|camping|bussbillett|shuttle)\b", re.I)


# ---------------------------------------------------------------- geokoding

class Geo:
    def __init__(self, known):
        try:
            self.cache = json.load(open(GEOCACHE, encoding="utf-8"))
        except (OSError, ValueError):
            self.cache = {}
        self.known = known  # norm(venue+city) -> (lat, lng) fra eksisterende data
        self.calls = 0

    def lookup(self, venue, city, address=None):
        for k in (norm(f"{venue}{city}"), norm(venue)):
            if k in self.known:
                return self.known[k]
        q = ", ".join(x for x in (venue, address, city, "Norge") if x)
        key = norm(q)
        if key in self.cache:
            v = self.cache[key]
            return tuple(v) if v else None
        if self.calls >= 40:  # vær snill mot Nominatim
            return None
        self.calls += 1
        res = None
        for qq in (q, ", ".join(x for x in (address, city, "Norge") if x)):
            try:
                url = ("https://nominatim.openstreetmap.org/search?format=jsonv2&limit=1&countrycodes=no&q="
                       + urllib.parse.quote(qq))
                r = get_json(url, check_robots=False)
                if r:
                    res = (round(float(r[0]["lat"]), 5), round(float(r[0]["lon"]), 5))
                    break
            except Exception as e:  # noqa: BLE001
                log("  geokoding feilet:", qq, e)
                break
        self.cache[key] = list(res) if res else None
        return res

    def save(self):
        with open(GEOCACHE, "w", encoding="utf-8") as f:
            json.dump(self.cache, f, ensure_ascii=False, indent=1, sort_keys=True)


# ---------------------------------------------------------------- Ticketmaster

TM_KIND = {"Music": "konsert", "Arts & Theatre": "teater", "Family": "familie", "Film": "annet",
           "Miscellaneous": "annet"}
TM_STATUS = {"onsale": "i_salg", "offsale": "utsolgt", "rescheduled": "i_salg", "postponed": "ukjent",
             "cancelled": None, "canceled": None}


def fetch_ticketmaster(src, ctx):
    key = os.environ.get("TM_API_KEY", "").strip()
    if not key:
        log("  hopper over: TM_API_KEY er ikke satt (se README)")
        return None
    out = []
    today = dt.date.today()
    seen = set()
    # Del opp i 2-månedersvinduer så vi holder oss under API-ets grense på 1000 treff per søk.
    for i in range(0, HORIZON_DAYS, 60):
        a = today + dt.timedelta(days=i)
        b = today + dt.timedelta(days=i + 60)
        page = 0
        while True:
            q = {
                "apikey": key, "countryCode": "NO", "locale": "*", "size": 200, "page": page,
                "sort": "date,asc",
                "startDateTime": a.strftime("%Y-%m-%dT00:00:00Z"),
                "endDateTime": b.strftime("%Y-%m-%dT00:00:00Z"),
            }
            url = "https://app.ticketmaster.com/discovery/v2/events.json?" + urllib.parse.urlencode(q)
            try:
                data = get_json(url, check_robots=False)
            except Exception as e:  # noqa: BLE001
                log("  Ticketmaster-feil:", str(e).replace(key, "***"))
                return out or None
            for ev in data.get("_embedded", {}).get("events", []):
                if ev["id"] in seen:
                    continue
                seen.add(ev["id"])
                e = tm_event(ev)
                if e:
                    out.append(e)
            pg = data.get("page", {})
            page += 1
            if page >= pg.get("totalPages", 0) or page * 200 >= 1000:
                break
            time.sleep(0.25)
    return out


def tm_event(ev):
    cls = (ev.get("classifications") or [{}])[0]
    seg = (cls.get("segment") or {}).get("name")
    if seg == "Sports":
        return None
    name = ev.get("name", "").strip()
    if not name or SKIP_TITLE.search(name):
        return None
    status = TM_STATUS.get(((ev.get("dates") or {}).get("status") or {}).get("code"), "ukjent")
    if status is None:
        return None  # avlyst
    venue = ((ev.get("_embedded") or {}).get("venues") or [{}])[0]
    loc = venue.get("location") or {}
    try:
        lat, lng = float(loc["latitude"]), float(loc["longitude"])
    except (KeyError, TypeError, ValueError):
        return None
    start = (ev.get("dates") or {}).get("start") or {}
    d = start.get("localDate")
    if not d:
        return None
    t = (start.get("localTime") or "")[:5] or None
    kind = TM_KIND.get(seg, "annet")
    genre = (cls.get("genre") or {}).get("name", "")
    sub = (cls.get("subGenre") or {}).get("name", "")
    if re.search(r"comedy|stand", genre + sub, re.I):
        kind = "standup"
    if re.search(r"festival", name, re.I):
        kind = "festival"
    sales = ((ev.get("sales") or {}).get("public") or {})
    sales_start = None
    ss = sales.get("startDateTime")
    if ss and not sales.get("startTBD"):
        sd, _ = parse_dt(ss)
        if sd and sd > dt.date.today().isoformat():
            sales_start = sd
            if status == "i_salg":
                status = "ukjent"
    presale = None
    for p in (ev.get("sales") or {}).get("presales") or []:
        pd_, _ = parse_dt(p.get("startDateTime"))
        if pd_ and (presale is None or pd_ < presale):
            presale = pd_
    imgs = sorted((i for i in ev.get("images") or [] if i.get("ratio") == "16_9"),
                  key=lambda i: -i.get("width", 0))
    image = next((i["url"] for i in imgs if i.get("width", 0) <= 1300), imgs[0]["url"] if imgs else None)
    price = None
    pr = ev.get("priceRanges") or []
    if pr and pr[0].get("min"):
        price = f"fra {int(pr[0]['min'])} kr"
    city = (venue.get("city") or {}).get("name") or ""
    return {
        "title": name, "kind": kind, "venue": venue.get("name") or city, "city": city,
        "start": d, "end": None, "time": t,
        "desc": strip_html(ev.get("info") or ev.get("pleaseNote") or ""),
        "bookUrl": ev.get("url"), "infoUrl": None, "status": status, "salesStart": sales_start,
        "presaleStart": presale, "price": price, "lat": lat, "lng": lng, "image": image,
        "extId": "tm:" + ev["id"],
    }


# ---------------------------------------------------------------- JSON-LD

EVENT_TYPES = re.compile(r"Event$|^Festival$")


class _LD(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.links, self._in, self._buf, self.meta = [], [], False, [], {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and "ld+json" in (a.get("type") or "").lower():
            self._in, self._buf = True, []
        elif tag == "a" and a.get("href"):
            self.links.append(a["href"])
        elif tag == "meta" and a.get("property") in ("og:image", "og:title", "og:description"):
            self.meta[a["property"]] = a.get("content")

    def handle_endtag(self, tag):
        if tag == "script" and self._in:
            self._in = False
            self.blocks.append("".join(self._buf))

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def _walk(o):
    if isinstance(o, list):
        for x in o:
            yield from _walk(x)
    elif isinstance(o, dict):
        t = o.get("@type")
        ts = t if isinstance(t, list) else [t]
        if any(isinstance(x, str) and EVENT_TYPES.search(x) for x in ts):
            yield o
        for k in ("@graph", "itemListElement", "item", "subEvent", "mainEntity", "event", "events"):
            if k in o:
                yield from _walk(o[k])


def parse_page(text):
    p = _LD()
    try:
        p.feed(text)
    except Exception:  # noqa: BLE001
        pass
    found = []
    for b in p.blocks:
        b = b.strip().rstrip(";")
        try:
            found.extend(_walk(json.loads(b)))
        except ValueError:
            try:  # noen sider har linjeskift/kontrolltegn i strengene
                found.extend(_walk(json.loads(re.sub(r"[\x00-\x1f]", " ", b))))
            except ValueError:
                continue
    return found, p.links, p.meta


def _first(x):
    return x[0] if isinstance(x, list) and x else x


def ld_event(o, src, page_url, meta=None):
    name = strip_html(o.get("name"), 160)
    if not name or SKIP_TITLE.search(name) or SPORT.search(name):
        return []
    flag = None
    m = re.match(r"^\s*(FÅ BILL(?:ETTER)?(?: IGJEN)?|UTSOLGT|NYTT|EKSTRAFORESTILLING)\s*[!:.\-–]*\s*", name, re.I)
    if m:
        flag = m.group(1).upper()
        name = name[m.end():] or name
    # «Tittel — Kulturhuset i Bergen» → «Tittel»
    parts = re.split(r"\s+[—–|-]\s+", name)
    if len(parts) > 1:
        tail = norm(parts[-1])
        if tail and (tail in norm(src.get("name")) or tail in norm(src.get("venue")) or norm(src.get("venue") or "x") in tail
                     or "kulturhus" in tail or "billett" in tail):
            name = " – ".join(parts[:-1])
    if str(o.get("eventStatus", "")).endswith(("EventCancelled", "EventPostponed")):
        return []
    loc = _first(o.get("location")) or {}
    if isinstance(loc, str):
        loc = {"name": loc}
    addr = loc.get("address") or {}
    if isinstance(addr, str):
        addr = {"streetAddress": addr}
    geo = loc.get("geo") or {}
    venue = strip_html(loc.get("name"), 80) or src.get("venue") or ""
    city = (addr.get("addressLocality") or src.get("city") or "").strip()
    lat = lng = None
    try:
        lat, lng = float(geo["latitude"]), float(geo["longitude"])
    except (KeyError, TypeError, ValueError):
        if src.get("lat") and (not loc.get("name") or norm(loc.get("name")) in norm(src.get("venue", "")) or
                               norm(src.get("venue", "")) in norm(loc.get("name"))):
            lat, lng = src["lat"], src["lng"]
    offers = _first(o.get("offers")) or {}
    avail = str(offers.get("availability", ""))
    status = ("utsolgt" if "SoldOut" in avail else "faa_igjen" if "Limited" in avail
              else "i_salg" if "InStock" in avail or "OnlineOnly" in avail
              else "ukjent")
    sales_start = None
    vf, _ = parse_dt(offers.get("validFrom"))
    if vf and vf > dt.date.today().isoformat():
        sales_start = vf
        if status == "i_salg":
            status = "ukjent"
    if "PreOrder" in avail or "PreSale" in avail:
        status = "ukjent"
    if flag and flag.startswith("FÅ"):
        status = "faa_igjen"
    elif flag == "UTSOLGT":
        status = "utsolgt"
    price = None
    p = offers.get("lowPrice") or offers.get("price")
    try:
        if p and float(p) > 0:
            price = f"fra {int(float(p))} kr"
    except (TypeError, ValueError):
        pass
    img = _first(o.get("image"))
    if isinstance(img, dict):
        img = img.get("url")
    if not img and meta:
        img = meta.get("og:image")
    url = o.get("url") or page_url
    if isinstance(url, list):
        url = url[0]
    url = urllib.parse.urljoin(page_url, url) if url else page_url
    t = o.get("@type")
    t = " ".join(t) if isinstance(t, list) else str(t)
    if "ScreeningEvent" in t or src.get("kind") == "kino":
        wp = _first(o.get("workPresented"))
        if isinstance(wp, dict) and wp.get("name"):
            name = strip_html(wp["name"], 160)
            img = img or (_first(wp.get("image")) if isinstance(_first(wp.get("image")), str) else None)
        name = re.sub(r"\s*[\(\[–-]\s*(2D|3D|IMAX|ATMOS|norsk tale|engelsk tale|org\.? ?versjon|ov)\s*[\)\]]?\s*$", "", name, flags=re.I)
        t = "ScreeningEvent"
    kind = {"ScreeningEvent": "kino", "MusicEvent": "konsert", "TheaterEvent": "teater", "ComedyEvent": "standup",
            "ChildrensEvent": "familie", "Festival": "festival", "DanceEvent": "teater"}.get(
        t.split()[0], None) or guess_kind(name, o.get("description"), src.get("kind"),
                                          default=src.get("kind") or "annet")
    sd, st = parse_dt(o.get("startDate"))
    ed, _ = parse_dt(o.get("endDate"))
    if not sd:
        return []
    base = {
        "title": name, "kind": kind, "venue": venue, "city": city, "start": sd,
        "end": ed if ed and ed != sd else None, "time": st,
        "desc": strip_html(o.get("description")), "bookUrl": offers.get("url") or url, "infoUrl": url,
        "status": status, "salesStart": sales_start, "price": price, "lat": lat, "lng": lng,
        "image": img if isinstance(img, str) and img.startswith("http") else None,
        "address": " ".join(x for x in (addr.get("streetAddress"), addr.get("postalCode")) if x) or None,
        "extId": f"{src['id']}:{norm(url)[-80:]}:{sd}",
    }
    # Lange spilleperioder (f.eks. teater 1.–30. mars) blir ett arrangement med end-dato.
    return [base]


def fetch_jsonld(src, ctx):
    urls = src["url"] if isinstance(src["url"], list) else [src["url"]]
    out, pages, follow = [], 0, []
    pat = re.compile(src["follow"]) if src.get("follow") else None
    for u in urls:
        text = get_text(u)
        pages += 1
        found, links, meta = parse_page(text)
        for o in found:
            out.extend(ld_event(o, src, u))
        if pat:
            for l in links:
                full = urllib.parse.urljoin(u, l).split("#")[0]
                if _host(full) == _host(u) and pat.search(urllib.parse.urlsplit(full).path) and full not in follow:
                    follow.append(full)
    for u in follow[: src.get("maxFollow", 60)]:
        try:
            found, _, meta = parse_page(get_text(u))
        except Exception as e:  # noqa: BLE001
            log("   ", u, e)
            continue
        pages += 1
        for o in found:
            out.extend(ld_event(o, src, u, meta))
    log(f"  {pages} sider lest, {len(follow)} lenker fulgt")
    if not out:  # hjelp til å sette opp «follow»: vis typiske lenker på siden
        paths = []
        for l in links:
            full = urllib.parse.urljoin(urls[0], l)
            if _host(full) == _host(urls[0]):
                pth = urllib.parse.urlsplit(full).path
                if pth.count("/") >= 2 and pth not in paths:
                    paths.append(pth)
        log("  ingen JSON-LD-arrangementer; eksempler på lenker:", " ".join(paths[:25]))
    return out


# ---------------------------------------------------------------- WordPress «The Events Calendar»

def fetch_tribe(src, ctx):
    out = []
    url = src["url"].rstrip("/") + "/wp-json/tribe/events/v1/events?per_page=50&start_date=" + dt.date.today().isoformat()
    for _ in range(10):
        data = get_json(url)
        for ev in data.get("events", []):
            v = ev.get("venue") or {}
            if isinstance(v, list):
                v = v[0] if v else {}
            sd, st = parse_dt(ev.get("start_date"))
            ed, _ = parse_dt(ev.get("end_date"))
            lat = v.get("geo_lat") or src.get("lat")
            lng = v.get("geo_lng") or src.get("lng")
            cats = " ".join(c.get("name", "") for c in ev.get("categories") or [])
            out.append({
                "title": strip_html(ev.get("title"), 160), "kind": guess_kind(cats, ev.get("title"), default=src.get("kind") or "annet"),
                "venue": html.unescape(v.get("venue") or src.get("venue") or ""), "city": v.get("city") or src.get("city") or "",
                "start": sd, "end": ed if ed != sd else None, "time": st,
                "desc": strip_html(ev.get("excerpt") or ev.get("description")),
                "bookUrl": ev.get("website") or ev.get("url"), "infoUrl": ev.get("url"),
                "status": "ukjent", "salesStart": None, "price": strip_html(ev.get("cost"), 40) or None,
                "lat": float(lat) if lat else None, "lng": float(lng) if lng else None,
                "image": (ev.get("image") or {}).get("url") if isinstance(ev.get("image"), dict) else None,
                "address": v.get("address"), "extId": f"{src['id']}:{ev.get('id')}",
            })
        url = data.get("next_rest_url")
        if not url:
            break
    return out


# ---------------------------------------------------------------- iCal

def fetch_ical(src, ctx):
    text = get_text(src["url"])
    text = re.sub(r"\r?\n[ \t]", "", text)  # bretting
    out = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        f = {}
        for line in block.strip().splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            f.setdefault(k.split(";")[0].upper(), v.replace("\\,", ",").replace("\\n", " ").replace("\\;", ";"))
        def ics_dt(v):
            m = re.match(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2}))?(Z)?", v or "")
            if not m:
                return None, None
            iso = f"{m[1]}-{m[2]}-{m[3]}" + (f"T{m[4]}:{m[5]}:00" + ("Z" if m[6] else "") if m[4] else "")
            return parse_dt(iso)
        sd, st = ics_dt(f.get("DTSTART"))
        ed, _ = ics_dt(f.get("DTEND"))
        if not sd or not f.get("SUMMARY") or SPORT.search(f["SUMMARY"]) or SKIP_TITLE.search(f["SUMMARY"]):
            continue
        out.append({
            "title": strip_html(f["SUMMARY"], 160), "kind": guess_kind(f.get("CATEGORIES"), f["SUMMARY"], default=src.get("kind") or "annet"),
            "venue": src.get("venue") or strip_html(f.get("LOCATION"), 80), "city": src.get("city", ""),
            "start": sd, "end": ed if ed and ed > sd else None, "time": st, "desc": strip_html(f.get("DESCRIPTION")),
            "bookUrl": f.get("URL"), "infoUrl": f.get("URL"), "status": "ukjent", "salesStart": None, "price": None,
            "lat": src.get("lat"), "lng": src.get("lng"), "image": None, "address": f.get("LOCATION"),
            "extId": f"{src['id']}:{f.get('UID') or norm(f['SUMMARY'])}:{sd}",
        })
    return out


# ---------------------------------------------------------------- innebygd JSON (Next.js o.l.)

TITLE_KEYS = ("name", "title", "eventName", "event_name", "movieTitle", "headline", "productionName")
TIME_KEYS = ("startDate", "start_date", "startTime", "start_time", "startsAt", "starts_at", "start", "time",
             "showtime", "showTime", "dateTime", "datetime", "eventDate", "event_date", "showStart", "eventStart")
SKIP_OBJ = ("modified", "date_gmt", "filesize", "mime_type", "post_type")
BAD_TIME = re.compile(r"stamp|creat|updat|modif|publi|expir|valid|birth|release|sale", re.I)
URL_KEYS = ("url", "event_url", "eventUrl", "ticketUrl", "ticket_url", "ticket_link", "product_url", "link", "purchaseUrl")
IMG_KEYS = ("image", "imageUrl", "image_url", "poster", "posterUrl", "cover", "thumbnail", "featuredImage")
PLACE_KEYS = ("place", "venue", "hall", "stage", "location", "scene", "venueName", "auditorium")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _str(v):
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        for k in ("name", "title", "label", "rendered", "url", "src", "iso"):
            if isinstance(v.get(k), str):
                return v[k].strip()
    return None


def _pick(d, keys, test=None):
    for k in keys:
        v = _str(d.get(k))
        if v and (test is None or test(v)):
            return v
    return None


def embedded_json(text):
    out = []
    for m in re.finditer(r'<script[^>]+type="application/json"[^>]*>(.*?)</script>', text, re.S):
        try:
            out.append(json.loads(html.unescape(m.group(1)) if m.group(1).lstrip().startswith("{&") else m.group(1)))
        except ValueError:
            pass
    for m in re.finditer(r'JSON\.parse\(decodeURIComponent\("([^"]+)"\)\)', text):
        try:
            out.append(json.loads(urllib.parse.unquote(m.group(1))))
        except ValueError:
            pass
    return out


def walk_events(o, inherited=None, depth=0):
    """Finn ordbøker som ser ut som arrangementer (har tittel og dato)."""
    if depth > 40:
        return
    if isinstance(o, list):
        for x in o:
            yield from walk_events(x, inherited, depth + 1)
        return
    if not isinstance(o, dict):
        return
    if any(k in o for k in SKIP_OBJ):
        return
    title = _pick(o, TITLE_KEYS)
    when = _pick(o, TIME_KEYS, lambda v: bool(DATE_RE.match(v)))
    if not when:  # andre nøkler med «date»/«time»/«start» i navnet
        for k, v in o.items():
            if re.search(r"date|time|start", k, re.I) and not BAD_TIME.search(k):
                v = _str(v)
                if v and DATE_RE.match(v):
                    when = v
                    break
    if when and (title or inherited):
        yield o, (title or inherited.get("title")), when, inherited
    ctx = inherited
    if title and not when:
        ctx = {"title": title, "url": _pick(o, URL_KEYS), "image": _pick(o, IMG_KEYS, lambda v: v.startswith("http")),
               "obj": o}
    for k, v in o.items():
        if isinstance(v, (dict, list)) and k not in ("_links", "seo", "yoast_head_json", "menu", "menuHeader", "footer"):
            yield from walk_events(v, ctx, depth + 1)


def fetch_embedded(src, ctx):
    urls = src["url"] if isinstance(src["url"], list) else [src["url"]]
    out, seen = [], set()
    debug = os.environ.get("KK_DEBUG")
    for u in urls:
        text = get_text(u)
        blobs = embedded_json(text)
        n = 0
        for blob in blobs:
            for o, title, when, inh in walk_events(blob):
                n += 1
                if debug and n <= 4:
                    log("   rå:", json.dumps({k: (v if not isinstance(v, (dict, list)) else type(v).__name__) for k, v in o.items()},
                                           ensure_ascii=False)[:600], "| arvet:", (inh or {}).get("title"))
                sd, st = parse_dt(when)
                end = _pick(o, ("endDate", "end_date", "endTime", "end", "endsAt"), lambda v: bool(DATE_RE.match(v)))
                ed, _ = parse_dt(end)
                title = strip_html(title, 160)
                if not sd or not title or SKIP_TITLE.search(title) or SPORT.search(title):
                    continue
                url = _pick(o, URL_KEYS) or (inh or {}).get("url")
                if url and not url.startswith("http"):
                    url = urllib.parse.urljoin(u, url if "/" in url else src.get("urlPrefix", "") + url)
                place = _pick(o, PLACE_KEYS)
                img = _pick(o, IMG_KEYS, lambda v: v.startswith("http")) or (inh or {}).get("image")
                stat = json.dumps(o.get("status") or o.get("availability") or o.get("soldOut") or "", ensure_ascii=False).lower()
                status = ("utsolgt" if "utsolgt" in stat or "sold" in stat or stat == "true" else
                          "faa_igjen" if "få" in stat or "few" in stat or "limited" in stat else
                          "i_salg" if url else "ukjent")
                key = (norm(title), sd, st)
                if key in seen:
                    continue
                seen.add(key)
                venue = src.get("venue") or ""
                if place and src.get("venue") and norm(place) not in norm(venue):
                    venue = f"{src['venue']}, {place}"
                out.append({
                    "title": title, "kind": guess_kind(src.get("kind"), title, default=src.get("kind") or "annet")
                    if src.get("kind") != "kino" else "kino",
                    "venue": venue, "city": src.get("city", ""), "start": sd, "end": ed if ed and ed > sd else None,
                    "time": st, "desc": strip_html(_pick(o, ("description", "excerpt", "lead", "ingress", "intro")) or ""),
                    "bookUrl": url or u, "infoUrl": url or u, "status": status, "salesStart": None, "price": None,
                    "lat": src.get("lat"), "lng": src.get("lng"), "image": img, "address": None,
                    "extId": f"{src['id']}:{norm(title)[:40]}:{sd}:{st}",
                })
        log(f"  {len(blobs)} JSON-blokker, {n} arrangementslignende objekter")
        if debug and not n:
            hits = re.findall(r'"([A-Za-z_]+)":\s*"(20\d\d-\d\d-\d\d[^"]{0,20})"', json.dumps(blobs, ensure_ascii=False))
            log("   datofelt:", sorted({k for k, _ in hits})[:40], hits[:5])
            log("   start:", json.dumps(blobs, ensure_ascii=False)[:1500])
    return out


# ---------------------------------------------------------------- DX-kulturhus (Gatsby page-data)

DX_KIND = [("kino", "kino"), ("film", "kino"), ("konsert", "konsert"), ("teater", "teater"), ("revy", "teater"),
           ("framsyning", "teater"), ("forestilling", "teater"), ("barn", "familie"), ("familie", "familie"),
           ("humor", "standup"), ("standup", "standup"), ("stand-up", "standup"), ("festival", "festival")]


def _dx_walk(o):
    if isinstance(o, list):
        for x in o:
            yield from _dx_walk(x)
    elif isinstance(o, dict):
        if isinstance(o.get("title"), str) and isinstance(o.get("tickets"), list) and o["tickets"] \
                and isinstance(o["tickets"][0], dict) and "date" in o["tickets"][0]:
            yield o
            return
        for v in o.values():
            if isinstance(v, (dict, list)):
                yield from _dx_walk(v)


def fetch_dx(src, ctx):
    """Kulturhus på DX-plattformen (dx.no, billetter via ebillett). Programmet ligger som
    JSON i /page-data/<side>/page-data.json, den samme fila nettsiden selv laster."""
    base = src["url"].rstrip("/")
    out = []
    for page in src.get("pages", ["kulturprogram"]):
        data = get_json(f"{base}/page-data/{page.strip('/')}/page-data.json")
        n = 0
        for prod in _dx_walk(data):
            title = strip_html(prod["title"], 160)
            if not title or SKIP_TITLE.search(title) or SPORT.search(title):
                continue
            cat = str(prod.get("category") or "")
            kind = src.get("kind") or next((k for w, k in DX_KIND if w in cat.lower()), None) \
                or guess_kind(cat, title, default="annet")
            link = prod.get("link") or ""
            info = urllib.parse.urljoin(base + "/", link) if link else None
            img = prod.get("image") if isinstance(prod.get("image"), str) else None
            for t in prod["tickets"]:
                sd, st = parse_dt(str(t.get("date") or "").replace(" ", "T"))
                if not sd:
                    continue
                n += 1
                cnt = t.get("count")
                status = ("utsolgt" if cnt == 0 else "faa_igjen" if isinstance(cnt, int) and cnt < 20
                          else "i_salg" if t.get("link") else "ukjent")
                loc = strip_html(t.get("location"), 60)
                venue = src.get("venue") or ""
                if loc and norm(loc) not in norm(venue):
                    venue = f"{venue}, {loc}" if venue else loc
                out.append({
                    "title": title, "kind": kind, "venue": venue, "city": src.get("city", ""),
                    "start": sd, "end": None, "time": st, "desc": strip_html(prod.get("description") or ""),
                    "bookUrl": t.get("link") or info, "infoUrl": info, "status": status, "salesStart": None,
                    "price": None, "lat": src.get("lat"), "lng": src.get("lng"), "image": img, "address": None,
                    "extId": f"{src['id']}:{t.get('id') or norm(title) + sd}",
                })
        log(f"  {page}: {n} visninger/arrangementer")
    return out


FETCHERS = {"dx": fetch_dx, "embedded": fetch_embedded, "ticketmaster": fetch_ticketmaster, "jsonld": fetch_jsonld, "tribe": fetch_tribe, "ical": fetch_ical}


# ---------------------------------------------------------------- sammenslåing

def group_screenings(src, items):
    """Kino: én oppføring per film og kino. Teater o.l. med 3+ datoer: én oppføring for hele
    spilleperioden. Første og siste dato blir start/end."""
    groups, rest = {}, []
    for it in items:
        k = norm(it["title"]) + "|" + norm(it.get("venue") or it.get("city"))
        groups.setdefault(k, []).append(it)
    for k, xs in groups.items():
        kino = xs[0].get("kind") == "kino"
        if not kino and (len(xs) < 3 or xs[0].get("kind") == "festival"):
            rest.extend(xs)
            continue
        xs.sort(key=lambda x: (x["start"], x.get("time") or ""))
        f = dict(xs[0])
        last = max((x.get("end") or x["start"]) for x in xs)
        f["end"] = last if last != f["start"] else None
        f["time"] = xs[0].get("time") if len(xs) == 1 else None
        n = len(xs)
        days = len({x["start"] for x in xs})
        word = (("visning", "visninger") if kino else ("forestilling", "forestillinger")
                if xs[0].get("kind") in ("teater", "familie", "standup") else ("dato", "datoer"))
        f["desc"] = f.get("desc") or (f"{n} {word[n > 1]}" + (f" over {days} dager" if days > 1 else ""))
        f["screenings"] = n
        f["status"] = "i_salg" if any(x.get("status") in ("i_salg", "faa_igjen") for x in xs) else xs[0].get("status")
        f["extId"] = f"{src['id']}:{'kino' if kino else 'run'}:{k}"
        rest.append(f)
    return rest


def dedupe_key(e):
    return norm(e["title"])[:40] + "|" + e["start"] + "|" + norm(e.get("city"))


def same_event(a, b):
    if a["start"] != b["start"]:
        return False
    ta, tb = norm(a["title"]), norm(b["title"])
    if not ta or not tb:
        return False
    if not (ta[:14] in tb or tb[:14] in ta):
        return False
    if a.get("lat") and b.get("lat"):
        return km(a["lat"], a["lng"], b["lat"], b["lng"]) < 3
    return norm(a.get("city")) == norm(b.get("city"))


FILL = ("image", "salesStart", "presaleStart", "price", "desc", "time", "infoUrl", "bookUrl", "end")


def merge(existing, fetched_by_source, meta, today, report):
    tstr = today.isoformat()
    events = list(existing)
    by_ext = {}
    for e in events:
        for x in e.get("extIds") or []:
            by_ext[x] = e
    idx = {}
    for e in events:
        idx.setdefault((e["start"]), []).append(e)

    for sid, items in fetched_by_source.items():
        first_run = sid not in meta["sourceBaseline"]
        added = updated = 0
        for f in items:
            ext = f.pop("extId")
            hit = by_ext.get(ext)
            if not hit:
                hit = next((e for e in idx.get(f["start"], []) if same_event(e, f)), None)
            if hit:
                updated += 1
                if ext not in hit.setdefault("extIds", []):
                    hit["extIds"].append(ext)
                if sid not in hit.setdefault("sources", []):
                    hit["sources"].append(sid)
                hit["lastSeen"] = tstr
                manual = hit.get("origin") == "manuell"
                for k in FILL:
                    if f.get(k) and not hit.get(k):
                        hit[k] = f[k]
                # Billettstatus fra kilden er ferskere enn manuell registrering,
                # men bare hvis den faktisk sier noe.
                if f.get("status") and f["status"] != "ukjent":
                    hit["status"] = f["status"]
                if not manual:
                    if f.get("screenings"):
                        hit["end"], hit["desc"], hit["screenings"] = f.get("end"), f.get("desc"), f.get("screenings")
                    for k in ("salesStart", "presaleStart", "price", "time", "image"):
                        if f.get(k):
                            hit[k] = f[k]
                    if f.get("salesStart") is None and hit.get("salesStart") and hit["salesStart"] <= tstr:
                        hit["salesStart"] = None
                by_ext[ext] = hit
                continue
            if f.get("lat") is None:
                continue
            added += 1
            e = {
                "id": slug(f["title"], 40) + "-" + f["start"].replace("-", "") + "-" + slug(f.get("city") or "", 12),
                "title": f["title"], "kind": f["kind"], "region": region_for(f["lat"], f["lng"], f.get("city")),
                "venue": f.get("venue") or "", "city": f.get("city") or "",
                "start": f["start"], "end": f.get("end"), "time": f.get("time"),
                "desc": f.get("desc") or "", "bookUrl": f.get("bookUrl"), "status": f.get("status") or "ukjent",
                "salesStart": f.get("salesStart"), "presaleStart": f.get("presaleStart"), "spotifyUrl": None,
                "infoUrl": f.get("infoUrl"), "top": None, "why": None, "price": f.get("price"),
                "runOpen": False, "isNew": False, "screenings": f.get("screenings"), "venueKey": slug(f.get("venue"), 24),
                "lat": round(f["lat"], 5), "lng": round(f["lng"], 5), "image": f.get("image"),
                "origin": "auto", "sources": [sid], "extIds": [ext],
                "firstSeen": meta["sourceBaseline"].get(sid, tstr) if first_run else tstr,
                "lastSeen": tstr,
            }
            if first_run:
                e["baseline"] = True
            ids = {x["id"] for x in events}
            while e["id"] in ids:
                e["id"] += "-2"
            events.append(e)
            idx.setdefault(e["start"], []).append(e)
            by_ext[ext] = e
        if first_run and items:
            meta["sourceBaseline"][sid] = tstr
        report[sid].update(added=added, matched=updated)
    return events


def finalize(events, meta, today, ok_sources):
    tstr = today.isoformat()
    keep = []
    removed = 0
    for e in events:
        end = e.get("end") or e["start"]
        if e.get("runOpen"):
            end = (dt.date.fromisoformat(e["start"]) + dt.timedelta(days=42)).isoformat()
        if end < (today - dt.timedelta(days=1)).isoformat():
            removed += 1
            continue
        if dt.date.fromisoformat(e["start"]) > today + dt.timedelta(days=HORIZON_DAYS):
            continue
        # Hentede arrangementer som forsvinner fra alle kildene sine (og kildene fungerte) fjernes etter en uke.
        if e.get("origin") == "auto" and e.get("lastSeen"):
            srcs = set(e.get("sources") or [])
            if srcs and srcs <= ok_sources and e["lastSeen"] < (today - dt.timedelta(days=GONE_DAYS)).isoformat():
                removed += 1
                continue
        e.setdefault("firstSeen", meta["baseline"])
        fs = e["firstSeen"]
        e["isNew"] = (not e.get("baseline") and fs > meta["baseline"]
                      and fs >= (today - dt.timedelta(days=NEW_DAYS)).isoformat())
        if e.get("salesStart") and e["salesStart"] <= tstr and e.get("status") == "ukjent":
            e["status"] = "i_salg"
        keep.append(e)
    keep.sort(key=lambda e: (e["start"], e.get("time") or "", e["title"]))
    return keep, removed


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="ikke skriv filer")
    ap.add_argument("--only", help="kjør bare kilder med disse id-ene (kommaseparert)")
    args = ap.parse_args()

    today = dt.date.today()
    data = json.load(open(EVENTS, encoding="utf-8"))
    sources = json.load(open(SOURCES, encoding="utf-8"))
    meta = data.setdefault("meta", {})
    if "baseline" not in meta:
        # Første automatiske kjøring: dagens manuelle data er utgangspunktet.
        meta["baseline"] = (today - dt.timedelta(days=1)).isoformat()
        for e in data["events"]:
            e.setdefault("origin", "manuell")
            e["firstSeen"] = today.isoformat() if e.get("isNew") else meta["baseline"]
    meta.setdefault("sourceBaseline", {})

    known = {}
    for e in data["events"]:
        if e.get("lat"):
            known.setdefault(norm(f"{e['venue']}{e['city']}"), (e["lat"], e["lng"]))
            known.setdefault(norm(e["venue"]), (e["lat"], e["lng"]))
    geo = Geo(known)

    only = set(args.only.split(",")) if args.only else None
    fetched, report, ok = {}, {}, set()
    for src in sources:
        if src.get("disabled") or (only and src["id"] not in only):
            continue
        log(f"== {src['id']} ({src['type']}) {src.get('url', '')}")
        report[src["id"]] = {"name": src["name"], "ok": False}
        try:
            items = FETCHERS[src["type"]](src, {})
        except Exception as e:  # noqa: BLE001
            log("  FEIL:", type(e).__name__, str(e)[:200])
            report[src["id"]]["error"] = str(e)[:200]
            continue
        if items is None:
            report[src["id"]]["error"] = "ikke konfigurert"
            continue
        good = []
        horizon = (today + dt.timedelta(days=HORIZON_DAYS)).isoformat()
        for it in items:
            if not it.get("start") or (it.get("end") or it["start"]) < today.isoformat() or it["start"] > horizon:
                continue
            if it.get("lat") is None and (it.get("venue") or it.get("address")):
                c = geo.lookup(it.get("venue"), it.get("city"), it.get("address"))
                if c:
                    it["lat"], it["lng"] = c
            it.pop("address", None)
            good.append(it)
        good = group_screenings(src, good)
        # dupliser innen samme kilde
        uniq = {}
        for it in good:
            uniq.setdefault(dedupe_key(it), it)
        fetched[src["id"]] = list(uniq.values())
        ok.add(src["id"])
        with_geo = sum(1 for x in uniq.values() if x.get("lat") is not None)
        report[src["id"]].update(ok=True, found=len(uniq), placed=with_geo)
        log(f"  {len(items)} funnet, {len(uniq)} kommende unike, {with_geo} med posisjon")
        for x in list(uniq.values())[:3]:
            log("   ·", x["start"], x.get("time"), x["title"][:60], "|", x.get("venue"), x.get("city"), x.get("status"))

    before = len(data["events"])
    events = merge(data["events"], fetched, meta, today, report)
    events, removed = finalize(events, meta, today, ok)
    data["events"] = events
    now = dt.datetime.now(dt.timezone.utc).astimezone(oslo_tz_for(dt.datetime.now(dt.timezone.utc)))
    data["updated"] = now.isoformat(timespec="minutes")
    names = [s["name"] for s in sources if s["id"] in ok and report[s["id"]].get("found")]
    data["sources"] = sorted(set(data.get("sources", [])) | set(names))
    meta["lastRun"] = data["updated"]
    meta["report"] = report

    new_count = sum(1 for e in events if e.get("isNew"))
    log(f"\nFør: {before}  Etter: {len(events)}  Fjernet (passert/borte): {removed}  Nye (isNew): {new_count}")
    by_region = {}
    for e in events:
        by_region[e["region"]] = by_region.get(e["region"], 0) + 1
    log("Per region:", json.dumps(by_region, ensure_ascii=False))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## Kulturkart – henting\n\n| Kilde | Status | Funnet | Med posisjon | Nye | Koblet til eksisterende |\n|---|---|---|---|---|---|\n")
            for sid, r in report.items():
                f.write(f"| {r['name']} | {'✅' if r['ok'] else '❌ ' + r.get('error', '')[:80]} | {r.get('found', '')} | "
                        f"{r.get('placed', '')} | {r.get('added', '')} | {r.get('matched', '')} |\n")
            f.write(f"\n**Totalt:** {len(events)} arrangementer ({removed} fjernet, {new_count} merket som nye)\n\n")
            f.write("Per region: " + ", ".join(f"{k} {v}" for k, v in sorted(by_region.items(), key=lambda x: -x[1])) + "\n")

    if args.dry_run:
        log("(tørrkjøring – ingenting skrevet)")
        return
    with open(EVENTS, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    geo.save()


if __name__ == "__main__":
    sys.exit(main())
