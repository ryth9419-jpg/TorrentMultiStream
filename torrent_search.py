#!/usr/bin/env python3
"""
Multi Torrent Search - searches many torrent sites at once.
GTK3 app that runs on Bazzite's system Python (PyGObject).

Sites that show a Cloudflare / "are you human" check are opened in a small
browser window (cf_helper.py) so you can pass the check yourself.
"""
import base64
import gzip
import random
import socket
import struct
import html
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

# The dock matches windows to apps by this name, so it must equal the .desktop file name
GLib.set_prgname("multi-torrent-search")
GLib.set_application_name("Multi Torrent Search")

APP_NAME = "Multi Torrent Search"
APP_ID = "multi-torrent-search"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(os.path.expanduser("~/.config"), APP_ID)
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"

TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://open.demonii.com:1337/announce",
]

CATEGORIES = ["All", "Apps", "Games", "Movies", "TV", "Music", "Books", "Anime", "Other"]

# ----------------------------------------------------------------- helpers

def strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def to_int(s, default=-1):
    try:
        return int(str(s).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def unix_date(ts):
    try:
        ts = int(ts)
        if ts > 0:
            return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        pass
    return ""


def parse_size(s):
    m = re.search(r"([\d.,]+)\s*(bytes?|[KMGTP]i?B|B)\b", s or "", re.I)
    if not m:
        return -1
    try:
        num = float(m.group(1).replace(",", ""))
    except ValueError:
        return -1
    unit = m.group(2).upper()
    mult = {"B": 1, "BYTE": 1, "BYTES": 1,
            "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12, "PB": 1e15,
            "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3, "TIB": 1024 ** 4, "PIB": 1024 ** 5}
    return int(num * mult.get(unit, 1))


def format_size(n):
    if n is None or n < 0:
        return "–"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return "–"


def make_magnet(infohash, name):
    tr = "".join("&tr=" + urllib.parse.quote(t, safe="") for t in TRACKERS)
    return f"magnet:?xt=urn:btih:{infohash}&dn={urllib.parse.quote(name or '')}{tr}"


def hash_from_magnet(m):
    mm = re.search(r"btih:([A-Za-z0-9]{32,40})", m or "")
    return mm.group(1).lower() if mm else None


def name_from_magnet(m):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(m).query)
        return q.get("dn", [""])[0]
    except Exception:
        return ""


def load_json(txt):
    try:
        return json.loads(txt)
    except ValueError:
        # Page came back through the browser window wrapped in HTML
        return json.loads(strip_tags(txt))


CAT_WORDS = [
    ("Adult", ["xxx", "porn", "adult"]),
    ("Anime", ["anime"]),
    ("TV", ["tv", "television", "series", "episode"]),
    ("Movies", ["movie", "film", "video", "documentar"]),
    ("Games", ["game"]),
    ("Apps", ["app", "software", "program", "linux", "windows", "mac", "unix", "pc"]),
    ("Books", ["book", "comic", "manga", "literature", "text"]),
    ("Music", ["music", "audio", "mp3", "flac", "lossless", "etree"]),
]

NAME_HINTS = [
    ("TV", r"\bS\d{1,2}E\d{1,3}\b|\bseason\s?\d+\b|\bcomplete series\b"),
    ("Movies", r"\b(1080p|720p|2160p|bluray|blu-ray|bdrip|brrip|webrip|web-dl|hdrip|dvdrip|x264|x265|hevc)\b"),
    ("Books", r"\b(epub|mobi|pdf|azw3|ebook|audiobook|cbr|cbz)\b"),
    ("Music", r"\b(flac|mp3|320kbps|discography|album|lossless)\b"),
    ("Apps", r"\b(iso|x64|x86_64|amd64|linux|ubuntu|fedora|debian|arch|portable|setup|appimage|flatpak|software)\b"),
]


def norm_cat(text, name=""):
    t = (text or "").lower()
    for key, words in CAT_WORDS:
        if any(w in t for w in words):
            return key
    for key, rx in NAME_HINTS:
        if re.search(rx, name or "", re.I):
            return key
    return "Other"


class Result:
    def __init__(self, name, source, size=-1, seeders=-1, leechers=-1,
                 category="Other", date="", magnet=None, infohash=None,
                 torrent_url=None, page_url=None, resolver=None):
        self.name = (name or "").strip() or "(no name)"
        self.source = source
        self.size = size if size is not None else -1
        self.seeders = seeders if seeders is not None else -1
        self.leechers = leechers if leechers is not None else -1
        self.category = category or "Other"
        self.date = date or ""
        self.magnet = magnet
        self.infohash = (infohash or hash_from_magnet(magnet) or "").lower() or None
        self.torrent_url = torrent_url
        self.page_url = page_url
        self.resolver = resolver
        self.live = False   # True once seeds were checked with the trackers

    def key(self):
        return self.infohash or self.torrent_url or self.page_url or self.name

    def get_magnet(self):
        if self.magnet:
            return self.magnet
        if self.infohash:
            self.magnet = make_magnet(self.infohash, self.name)
        elif self.resolver:
            self.magnet = self.resolver(self)
            self.infohash = hash_from_magnet(self.magnet)
        return self.magnet

# ----------------------------------------------------------------- network

class ChallengeError(Exception):
    pass


COOKIES = http.cookiejar.CookieJar()
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(COOKIES))
BROWSER_DOMAINS = set()       # sites that needed the check window this session
BROWSER_LOCK = threading.Lock()  # only one check window at a time
CURRENT_HELPER = {"proc": None}
_tl = threading.local()       # which source/search the current thread works for
STATUS_HOOK = {"fn": None}

CHALLENGE_RE = re.compile(
    r"just a moment|attention required|checking your browser|cf-chl|cf_chl_opt|"
    r"verify you are human|ddos-guard|captcha", re.I)


def looks_like_challenge(status, text, server=""):
    if status in (403, 429, 503) and CHALLENGE_RE.search(text[:30000]):
        return True
    # Cloudflare / DDoS-Guard "you have been blocked" pages - a real browser often gets through
    if status in (403, 503) and ("cloudflare" in (server or "").lower() or "ddos-guard" in (server or "").lower()
                                 or re.search(r"cloudflare|cf-ray|ray id", text[:30000], re.I)):
        return True
    if re.search(r"<title>\s*(just a moment|attention required|ddos-guard)", text[:5000], re.I):
        return True
    return False


def notify(msg):
    fn = STATUS_HOOK["fn"]
    if fn and getattr(_tl, "name", None):
        fn(_tl.sid, _tl.name, msg)


# ---- Tor ---------------------------------------------------------------------
# Searches can go through Tor's SOCKS proxy. Site names are looked up by Tor
# itself (remote DNS), so a provider's DNS blocks don't apply either.

import http.client
import ssl

TOR_OWN_PORT = 9060          # the Tor this app starts itself
TOR_DIR = os.path.join(os.path.expanduser("~/.local/share"), APP_ID, "tor")
TOR = {"on": False, "port": None, "proc": None, "ip": None}


def _recvn(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("Tor closed the connection")
        buf += chunk
    return buf


def socks5_connect(host, port, timeout, proxy_port=None):
    proxy_port = proxy_port or TOR["port"]
    if not proxy_port:
        raise OSError("Tor isn't connected")
    t = timeout if isinstance(timeout, (int, float)) else 45
    sock = socket.create_connection(("127.0.0.1", proxy_port), t)
    try:
        sock.sendall(b"\x05\x01\x00")
        if _recvn(sock, 2) != b"\x05\x00":
            raise OSError("Tor proxy refused the connection")
        name = host.encode("idna")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack(">H", port))
        rep = _recvn(sock, 4)
        if rep[1] != 0:
            why = {4: "site unreachable", 5: "connection refused", 6: "timed out"}.get(rep[1], f"code {rep[1]}")
            raise OSError(f"Tor couldn't reach the site ({why})")
        atyp = rep[3]
        if atyp == 1:
            _recvn(sock, 4)
        elif atyp == 3:
            _recvn(sock, _recvn(sock, 1)[0])
        elif atyp == 4:
            _recvn(sock, 16)
        _recvn(sock, 2)
        return sock
    except Exception:
        sock.close()
        raise


class TorHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socks5_connect(self.host, self.port, self.timeout)


class TorHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        sock = socks5_connect(self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class TorHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(TorHTTPConnection, req)


class TorHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self):
        super().__init__(context=ssl.create_default_context())

    def https_open(self, req):
        return self.do_open(TorHTTPSConnection, req, context=self._context)


TOR_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), TorHTTPHandler(), TorHTTPSHandler(),
    urllib.request.HTTPCookieProcessor(COOKIES))


def socks_alive(port):
    try:
        s = socket.create_connection(("127.0.0.1", port), 1.5)
        s.sendall(b"\x05\x01\x00")
        ok = _recvn(s, 2) == b"\x05\x00"
        s.close()
        return ok
    except OSError:
        return False


def tor_check(port):
    """Asks the Tor Project's checker through this port. Returns the exit IP or raises."""
    saved = TOR["port"]
    TOR["port"] = port
    try:
        with TOR_OPENER.open("https://check.torproject.org/api/ip", timeout=40) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    finally:
        TOR["port"] = saved
    if not d.get("IsTor"):
        raise RuntimeError("that connection isn't going through Tor")
    return d.get("IP") or "?"


def browser_fetch(url):
    helper = os.path.join(HERE, "cf_helper.py")
    with BROWSER_LOCK:
        notify("waiting for site check…")
        try:
            extra = [f"socks5://127.0.0.1:{TOR['port']}"] if TOR["on"] else []
            proc = subprocess.Popen([sys.executable, helper, url, UA] + extra,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace")
        except OSError as e:
            raise ChallengeError(f"couldn't start check window ({e})")
        CURRENT_HELPER["proc"] = proc
        try:
            out, err = proc.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise ChallengeError("site check timed out")
        finally:
            CURRENT_HELPER["proc"] = None
    if proc.returncode == 4:
        raise ChallengeError("site check window couldn't use Tor")
    if proc.returncode == 3:
        raise ChallengeError("needs a site check, but WebKitGTK isn't installed")
    if proc.returncode == 2:
        raise ChallengeError("site check window was closed")
    if proc.returncode != 0:
        last = (err or "").strip().splitlines()
        raise ChallengeError("site check failed" + (f": {last[-1]}" if last else ""))
    return out


def http_get(url, data=None, headers=None, browser_ok=True, timeout=20):
    domain = urllib.parse.urlparse(url).hostname
    if TOR["on"]:
        if not TOR["port"]:
            raise RuntimeError("Tor is still connecting")
        opener, timeout = TOR_OPENER, max(timeout, 45)   # Tor is slower
    else:
        opener = OPENER
    if browser_ok and data is None and domain in BROWSER_DOMAINS:
        return browser_fetch(url)
    h = {"User-Agent": UA,
         "Accept": "text/html,application/xhtml+xml,application/json,application/xml;q=0.9,*/*;q=0.8",
         "Accept-Language": "en-US,en;q=0.5",
         "Accept-Encoding": "gzip"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with opener.open(req, timeout=timeout) as r:
            status, raw, hdrs = r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        status, hdrs = e.code, e.headers
        try:
            raw = e.read()
        except Exception:
            raw = b""
    if "gzip" in (hdrs.get("Content-Encoding") or ""):
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    text = raw.decode(hdrs.get_content_charset() or "utf-8", "replace")
    if looks_like_challenge(status, text, hdrs.get("Server") or ""):
        if browser_ok and data is None:
            BROWSER_DOMAINS.add(domain)
            return browser_fetch(url)
        raise ChallengeError("blocked by a site check")
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    return text


def q(s):
    return urllib.parse.quote(s)

# ----------------------------------------------------------------- sources
# Each source: function(query, base_url) -> list[Result]

def src_knaben(query, base):
    body = json.dumps({
        "search_field": "title", "query": query,
        "order_by": "seeders", "order_direction": "desc",
        "from": 0, "size": 150, "hide_unsafe": True, "hide_xxx": False,
    }).encode()
    d = load_json(http_get(base + "/v1", data=body, headers={"Content-Type": "application/json"}))
    out = []
    for h in d.get("hits", []):
        cat = h.get("category") or ""
        if isinstance(cat, list):
            cat = " ".join(map(str, cat))
        tracker = h.get("tracker") or ""
        out.append(Result(
            name=h.get("title"), source=f"Knaben/{tracker}" if tracker else "Knaben",
            size=to_int(h.get("bytes")), seeders=to_int(h.get("seeders")),
            leechers=to_int(h.get("peers")), category=norm_cat(cat, h.get("title")),
            date=str(h.get("date") or "")[:10], magnet=h.get("magnetUrl"),
            infohash=h.get("hash"), torrent_url=h.get("link"), page_url=h.get("details")))
    return out


TPB_CATS = {1: "Music", 2: "Movies", 3: "Apps", 4: "Games", 5: "Adult", 6: "Other"}


def src_tpb(query, base, url=None):
    items = load_json(http_get(url or f"{base}/q.php?q={q(query)}&cat=0"))
    out = []
    for it in items:
        ih = it.get("info_hash", "")
        if not ih or set(ih) == {"0"} or str(it.get("id")) == "0":
            continue
        code = to_int(it.get("category"), 0)
        cat = TPB_CATS.get(code // 100, "Other")
        if code in (205, 208, 212):
            cat = "TV"
        elif code in (601, 602):
            cat = "Books"
        out.append(Result(
            name=it.get("name"), source="ThePirateBay", size=to_int(it.get("size")),
            seeders=to_int(it.get("seeders")), leechers=to_int(it.get("leechers")),
            category=cat, date=unix_date(it.get("added")), infohash=ih,
            page_url=f"https://thepiratebay.org/description.php?id={it.get('id')}"))
    return out


def resolve_page_magnet(result):
    txt = http_get(result.page_url)
    m = re.search(r'href="(magnet:\?xt=urn:btih:[^"]+)"', txt)
    return html.unescape(m.group(1)) if m else None


X1337_CATS = {"movies": "Movies", "tv": "TV", "games": "Games", "music": "Music",
              "apps": "Apps", "anime": "Anime", "documentaries": "Movies",
              "xxx": "Adult", "ebook": "Books", "other": "Other"}


def src_1337x(query, base, url=None):
    txt = http_get(url or f"{base}/sort-search/{q(query)}/seeders/desc/1/")
    out = []
    for row in re.findall(r"<tr>(.*?)</tr>", txt, re.S):
        m = re.search(r'<a href="(/torrent/[^"]+)"[^>]*>(.*?)</a>', row, re.S)
        if not m:
            continue
        seeds = re.search(r'class="coll-2[^"]*">\s*(\d+)', row)
        leech = re.search(r'class="coll-3[^"]*">\s*(\d+)', row)
        size = re.search(r'class="coll-4[^"]*">([^<]+)<', row)
        date = re.search(r'class="coll-date[^"]*">([^<]+)<', row)
        icon = re.search(r"flaticon-([a-z]+)", row)
        name = strip_tags(m.group(2))
        out.append(Result(
            name=name, source="1337x",
            size=parse_size(size.group(1)) if size else -1,
            seeders=to_int(seeds.group(1)) if seeds else -1,
            leechers=to_int(leech.group(1)) if leech else -1,
            category=X1337_CATS.get(icon.group(1), norm_cat("", name)) if icon else norm_cat("", name),
            date=date.group(1).strip() if date else "",
            page_url=base + m.group(1), resolver=resolve_page_magnet))
    return out


def src_nyaa(query, base, url=None):
    txt = http_get(url or f"{base}/?page=rss&q={q(query)}&c=0_0&f=0&s=seeders&o=desc")
    root = ET.fromstring(txt.encode("utf-8"))
    ns = {"nyaa": "https://nyaa.si/xmlns/nyaa"}
    out = []
    for item in root.iter("item"):
        title = item.findtext("title") or ""
        date = ""
        try:
            date = parsedate_to_datetime(item.findtext("pubDate")).strftime("%Y-%m-%d")
        except Exception:
            pass
        out.append(Result(
            name=title, source="Nyaa",
            size=parse_size(item.findtext("nyaa:size", namespaces=ns)),
            seeders=to_int(item.findtext("nyaa:seeders", namespaces=ns)),
            leechers=to_int(item.findtext("nyaa:leechers", namespaces=ns)),
            category=norm_cat(item.findtext("nyaa:category", namespaces=ns), title),
            date=date, infohash=item.findtext("nyaa:infoHash", namespaces=ns),
            torrent_url=item.findtext("link"), page_url=item.findtext("guid")))
    return out


def magnet_chunks(txt):
    """Pairs each magnet link on a page with the HTML just before it (its card/row)."""
    out, last = [], 0
    for m in re.finditer(r'href="(magnet:\?xt=urn:btih:[^"]+)"', txt):
        out.append((html.unescape(m.group(1)), txt[last:m.start()]))
        last = m.end()
    return out


def _last(rx, s):
    found = re.findall(rx, s, re.I | re.S)
    return found[-1] if found else None


def src_bitsearch(query, base):
    txt = http_get(f"{base}/search?q={q(query)}&sort=seeders")
    out = _bitsearch_cards(txt, base)
    if not out:
        # layout changed? fall back to the general-purpose reader
        rows = re.split(r"<(?:li|article|div)[^>]+class=[\"'][^\"']*(?:card|result|item)", txt)[1:]
        out = generic_rows(txt, "BitSearch", base, rows=rows) or generic_rows(txt, "BitSearch", base)
    return out


def _bitsearch_cards(txt, base):
    out = []
    for magnet, chunk in magnet_chunks(txt):
        title = _last(r'<a[^>]+href="(/torrent[s]?/[^"]+)"[^>]*>(.*?)</a>', chunk)
        name = strip_tags(title[1]) if title else ""
        name = name or name_from_magnet(magnet)
        seeds = _last(r"seed(?:er)?s?[^\d<]{0,40}(?:<[^>]+>\s*){0,4}([\d,]+)", chunk)
        leech = _last(r"leech(?:er)?s?[^\d<]{0,40}(?:<[^>]+>\s*){0,4}([\d,]+)", chunk)
        size = _last(r"(\d+(?:\.\d+)?\s?(?:[KMGT]i?B))\b", chunk)
        cat = _last(r'class="[^"]*category[^"]*"[^>]*>(.*?)</', chunk)
        out.append(Result(
            name=name, source="BitSearch", size=parse_size(size) if size else -1,
            seeders=to_int(seeds), leechers=to_int(leech),
            category=norm_cat(strip_tags(cat or ""), name), magnet=magnet,
            page_url=base + title[0] if title else None))
    return out


def src_limetorrents(query, base, url=None):
    txt = http_get(url or f"{base}/search/all/{q(query)}/seeds/1/")
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", txt, re.S):
        h = re.search(r"/torrent/([A-Fa-f0-9]{40})\.torrent", row)
        if not h:
            continue
        t = re.search(r'<a href="(/[^"]+-torrent-\d+\.html)"[^>]*>(.*?)</a>', row, re.S)
        name = strip_tags(t.group(2)) if t else ""
        cat = re.search(r"in\s*<a[^>]*>([^<]+)</a>", row)
        size = re.search(r'<td class="tdnormal">\s*([\d.,]+\s*[KMGT]?B)\s*</td>', row)
        seeds = re.search(r'class="tdseed"[^>]*>\s*([\d,]+)', row)
        leech = re.search(r'class="tdleech"[^>]*>\s*([\d,]+)', row)
        out.append(Result(
            name=name, source="LimeTorrents",
            size=parse_size(size.group(1)) if size else -1,
            seeders=to_int(seeds.group(1)) if seeds else -1,
            leechers=to_int(leech.group(1)) if leech else -1,
            category=norm_cat(cat.group(1) if cat else "", name),
            infohash=h.group(1), page_url=base + t.group(1) if t else None))
    return out


def src_torrents_csv(query, base):
    d = load_json(http_get(f"{base}/service/search?q={q(query)}&size=100"))
    items = d.get("torrents", []) if isinstance(d, dict) else d
    out = []
    for it in items:
        name = it.get("name")
        out.append(Result(
            name=name, source="Torrents-CSV", size=to_int(it.get("size_bytes")),
            seeders=to_int(it.get("seeders")), leechers=to_int(it.get("leechers")),
            category=norm_cat("", name), date=unix_date(it.get("created_unix")),
            infohash=it.get("infohash")))
    return out


ARCHIVE_CATS = {"software": "Apps", "movies": "Movies", "audio": "Music", "etree": "Music",
                "texts": "Books", "image": "Other", "data": "Other"}


def src_archive(query, base, raw_query=None):
    params = urllib.parse.urlencode([
        ("q", (raw_query or f'({query})') + ' AND format:"Archive BitTorrent"'),
        ("fl[]", "identifier"), ("fl[]", "title"), ("fl[]", "mediatype"),
        ("fl[]", "item_size"), ("fl[]", "publicdate"),
        ("sort[]", "downloads desc"), ("rows", "100"), ("output", "json")])
    d = load_json(http_get(f"{base}/advancedsearch.php?{params}"))
    out = []
    for doc in d.get("response", {}).get("docs", []):
        ident = doc.get("identifier")
        if not ident:
            continue
        title = doc.get("title") or ident
        if isinstance(title, list):
            title = title[0]
        mt = doc.get("mediatype") or ""
        out.append(Result(
            name=title, source="Internet Archive", size=to_int(doc.get("item_size")),
            category=ARCHIVE_CATS.get(mt, norm_cat(mt, title)),
            date=str(doc.get("publicdate") or "")[:10],
            torrent_url=f"{base}/download/{ident}/{ident}_archive.torrent",
            page_url=f"{base}/details/{ident}"))
    return out


# ---- more sites ------------------------------------------------------------

SIZE_RX = r"(\d+(?:[.,]\d+)?\s?(?:[KMGT]i?B))\b"


def peer_counts(row):
    """Seeds and leechers from a result's HTML. Tries the usual class names
    (torrentz-style u/d spans first) and green/red coloured numbers."""
    def num(rx):
        m = re.search(rx, row, re.I)
        return to_int(m.group(1)) if m else -1
    cls = r"""class=["'](?:[^"']*\s)?%s(?:\s[^"']*)?["'][^>]*>\s*(?:<[^>]+>\s*)*([\d,]+)(?![\d.,]*\s*[KMGT]?i?B)"""
    se = num(cls % "u")
    le = num(cls % "d") if se >= 0 else -1
    if se < 0:
        se = num(cls % r"(?:tdseed|seeds?|seeders?|s)")
        le = num(cls % r"(?:tdleech|leech|leechers?|leeches|l)")
    if se < 0:
        se = num(r"""color=["'](?:green|#0?08000|#00?aa00)["'][^>]*>\s*(?:<[^>]+>\s*)*([\d,]+)""")
    if le < 0:
        le = num(r"""color=["'](?:red|#ff0000|#f00)["'][^>]*>\s*(?:<[^>]+>\s*)*([\d,]+)""")
    return se, le


def generic_rows(txt, source, base, rows=None):
    """Best-effort parser for sites that list torrents in table rows / blocks
    containing a magnet link or a 40-character info-hash in a link."""
    if rows is None:
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", txt, re.S | re.I)
    out = []
    for row in rows:
        mag = re.search(r"""href=["'](magnet:\?xt=urn:btih:[^"']+)["']""", row, re.I)
        magnet = html.unescape(mag.group(1)) if mag else None
        ih = None
        if not magnet:
            h = re.search(r"""href=["'][^"']*?(?<![0-9A-Fa-f])([0-9A-Fa-f]{40})(?![0-9A-Fa-f])[^"']*["']""", row)
            if not h:
                continue
            ih = h.group(1)
        cands, page = [], None
        for attrs, inner in re.findall(r"<a\b([^>]*)>(.*?)</a>", row, re.S | re.I):
            if "magnet:" in attrs:
                continue
            hm = re.search(r"""href=["']([^"']+)["']""", attrs)
            href = html.unescape(hm.group(1)) if hm else ""
            t = strip_tags(inner)
            tm = re.search(r"""title=["']([^"']{4,})["']""", attrs)
            for c in ([html.unescape(tm.group(1)).strip()] if tm else []) + ([t] if t else []):
                if not re.fullmatch(r"[\d.,\s]+|download.*|magnet.*|.*\.torrent|torrent", c, re.I):
                    cands.append((len(c), c, href))
        if cands:
            _, name, href = max(cands)
            if href and not href.startswith(("magnet:", "javascript")) and not href.endswith(".torrent"):
                page = href if href.startswith("http") else base + "/" + href.lstrip("/")
        else:
            name = name_from_magnet(magnet or "")
        rest = html.unescape(re.sub(r"<[^>]+>", " ", row)).replace(name, " ")
        size = re.search(SIZE_RX, rest, re.I)
        se, le = peer_counts(row)
        out.append(Result(
            name=name, source=source,
            size=parse_size(size.group(1).replace(",", ".")) if size else -1,
            seeders=se, leechers=le,
            category=norm_cat(rest[:600], name), magnet=magnet, infohash=ih, page_url=page))
    return out


def src_yts(query, base, browse=False):
    url = f"{base}/api/v2/list_movies.json?sort_by=seeds&limit=50"
    if not browse:
        url += "&query_term=" + q(query)
    d = load_json(http_get(url))
    out = []
    for m in (d.get("data") or {}).get("movies") or []:
        title = m.get("title_long") or m.get("title") or ""
        for t in m.get("torrents") or []:
            out.append(Result(
                name=f"{title} [{t.get('quality', '')} {t.get('type', '')}]".strip(), source="YTS",
                size=to_int(t.get("size_bytes")), seeders=to_int(t.get("seeds")),
                leechers=to_int(t.get("peers")), category="Movies",
                date=unix_date(t.get("date_uploaded_unix")), infohash=t.get("hash"),
                page_url=m.get("url")))
    return out


def src_animetosho(query, base, browse=False):
    d = load_json(http_get(f"{base}/json" + ("" if browse else f"?q={q(query)}")))
    out = []
    for it in d if isinstance(d, list) else []:
        out.append(Result(
            name=it.get("title"), source="AnimeTosho", size=to_int(it.get("total_size")),
            seeders=to_int(it.get("seeders")), leechers=to_int(it.get("leechers")),
            category="Anime", date=unix_date(it.get("timestamp")),
            magnet=it.get("magnet_uri"), infohash=it.get("info_hash"),
            torrent_url=it.get("torrent_url"), page_url=it.get("link")))
    return out


def src_tgx(query, base):
    txt = http_get(f"{base}/torrents.php?search={q(query)}&sort=seeders&order=desc")
    rows = re.split(r"""<div[^>]+class=["'][^"']*tgxtablerow""", txt)[1:]
    return generic_rows(txt, "TorrentGalaxy", base, rows=rows)


def src_magnetdl(query, base):
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    if not slug:
        return []
    return generic_rows(http_get(f"{base}/{slug[0]}/{slug}/se/desc/"), "MagnetDL", base)


def src_glotorrents(query, base):
    txt = http_get(f"{base}/search_results.php?search={q(query)}&cat=0&incldead=0"
                   f"&inclexternal=0&lang=0&sort=seeders&order=desc")
    return generic_rows(txt, "GloTorrents", base)


def src_torrentdownload(query, base):
    return generic_rows(http_get(f"{base}/search?q={q(query)}"), "TorrentDownload", base)


def src_linuxtracker(query, base):
    txt = http_get(f"{base}/index.php?page=torrents&search={q(query)}&category=0&active=1")
    res = generic_rows(txt, "LinuxTracker", base)
    for r in res:
        r.category = "Apps"
    return res


def src_academic(query, base):
    return generic_rows(http_get(f"{base}/browse.php?search={q(query)}"), "AcademicTorrents", base)


def src_bt4g(query, base):
    txt = http_get(f"{base}/search?q={q(query)}&page=rss&orderby=seeders")
    root = ET.fromstring(txt.encode("utf-8"))
    out = []
    for item in root.iter("item"):
        title = item.findtext("title") or ""
        link = item.findtext("link") or ""
        desc = strip_tags(item.findtext("description") or "")
        date = ""
        try:
            date = parsedate_to_datetime(item.findtext("pubDate")).strftime("%Y-%m-%d")
        except Exception:
            pass
        sz = re.search(SIZE_RX, desc, re.I)
        out.append(Result(
            name=title, source="BT4G", size=parse_size(sz.group(1)) if sz else -1,
            category=norm_cat(desc, title), date=date,
            magnet=link if link.startswith("magnet:") else None,
            infohash=None if link.startswith("magnet:") else hex_hash_any(link + " " + desc)))
    return out


def hex_hash_any(text):
    m = re.search(r"(?<![0-9a-fA-F])([0-9a-fA-F]{40})(?![0-9a-fA-F])", text or "")
    return m.group(1) if m else None


# ---- your own sites ----------------------------------------------------------

CUSTOM_PATTERNS = ["/search?q={q}", "/search/{q}/", "/search/{q}/1/", "/?s={q}",
                   "/search.php?q={q}", "/torrents.php?search={q}", "/s/?q={q}", "/search?query={q}"]


def make_custom_func(name, template):
    """Search function for a site the user added. If the address has {q} in it,
    that's where the search words go; otherwise common search addresses are tried."""
    def func(query, base):
        tpl = template.rstrip("/")
        if "{q}" in tpl:
            # Sites write search words differently in their addresses:
            # "night%20of", "night-of" or "night+of". Try each until one gives results.
            slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
            words = [q(query), slug, urllib.parse.quote_plus(query)]
            last_err = None
            for w in dict.fromkeys(words):
                try:
                    res = generic_rows_any(http_get(tpl.replace("{q}", w)), name, _site_root(tpl))
                except ChallengeError:
                    raise
                except Exception as e:
                    last_err = e
                    continue
                if res:
                    return res
            if last_err:
                raise last_err
            return []
        last_err = None
        for pat in CUSTOM_PATTERNS:
            try:
                res = generic_rows_any(http_get(tpl + pat.replace("{q}", q(query))), name, tpl)
            except ChallengeError:
                raise
            except Exception as e:
                last_err = e
                continue
            if res:
                return res
        if last_err:
            raise last_err
        return []
    return func


def _site_root(url):
    u = urllib.parse.urlparse(url)
    return f"{u.scheme}://{u.netloc}"


def result_blocks(txt):
    """Different ways sites group one result: table rows, <dl> entries,
    list items, or <div>/<article> boxes. Returns each style that finds 3+."""
    styles = [
        re.findall(r"<tr[^>]*>(.*?)</tr>", txt, re.S | re.I),
        re.findall(r"<dl[^>]*>(.*?)</dl>", txt, re.S | re.I),
        re.findall(r"<li[^>]*>(.*?)</li>", txt, re.S | re.I),
        re.split(r"<(?:div|article)[^>]+class=[\"'][^\"']*(?:card|result|item|torrent|row|entry)[^\"']*[\"']", txt, flags=re.I)[1:],
    ]
    return [b for b in styles if len(b) >= 3]


def page_link_rows(txt, source, base):
    """For sites that hide magnet links in their results list (e.g. EZTV).
    Takes table rows that have a size and a link to a details page; the magnet
    is fetched from that page when you copy or play the result."""
    for blocks in result_blocks(txt):
        res = _page_link_rows(blocks, source, base)
        if len(res) >= 2:
            return res
    return []


def _page_link_rows(blocks, source, base):
    out, seen = [], set()
    for row in blocks:
        plain = html.unescape(re.sub(r"<[^>]+>", " ", row))
        size = re.search(SIZE_RX, plain, re.I)
        if not size:
            continue
        best = None
        for attrs, inner in re.findall(r"<a\b([^>]*)>(.*?)</a>", row, re.S | re.I):
            hm = re.search(r"""href=["']([^"'#]+)["']""", attrs)
            if not hm:
                continue
            href = html.unescape(hm.group(1))
            if href.startswith(("javascript", "mailto")) or href.endswith(".torrent"):
                continue
            t = strip_tags(inner)
            if len(t) >= 8 and (best is None or len(t) > len(best[0])):
                best = (t, href)
        if not best:
            continue
        page = best[1] if best[1].startswith("http") else base + "/" + best[1].lstrip("/")
        if page in seen:
            continue
        seen.add(page)
        se, le = peer_counts(row)
        out.append(Result(
            name=best[0], source=source,
            size=parse_size(size.group(1).replace(",", ".")),
            seeders=se, leechers=le,
            category=norm_cat("", best[0]), page_url=page, resolver=resolve_page_magnet))
    return out


def generic_rows_any(txt, name, base):
    res = generic_rows(txt, name, base)
    if not res:
        for blocks in result_blocks(txt):
            res = generic_rows(txt, name, base, rows=blocks)
            if len(res) >= 2:
                break
    if not res:
        blocks = re.split(r"<(?:li|article|div)[^>]+class=[\"'][^\"']*(?:card|result|item|torrent)", txt)[1:]
        res = generic_rows(txt, name, base, rows=blocks)
    if not res:   # magnets hidden on the results page: use each result's own page
        res = page_link_rows(txt, name, base)
    if not res:   # last resort: every magnet link on the page
        res = [Result(name=name_from_magnet(m) or "(no name)", source=name, magnet=m,
                      category=norm_cat("", name_from_magnet(m)))
               for m, _chunk in magnet_chunks(txt)]
    return res


# ---- browsing a category with an empty search (each site's "top" list)

class CantBrowse(Exception):
    pass


TPB_BROWSE = {"Apps": [300], "Games": [400], "Movies": [201, 207], "TV": [205, 208],
              "Music": [101, 104], "Books": [601], "Other": [600]}
X1337_BROWSE = {"Apps": "Apps", "Games": "Games", "Movies": "Movies", "TV": "TV",
                "Music": "Music", "Anime": "Anime", "Other": "Other"}
NYAA_BROWSE = {"Apps": "6_1", "Games": "6_2", "Books": "3_0", "Music": "2_0",
               "Anime": "1_0", "Movies": "4_0", "TV": "4_0"}
LIME_BROWSE = {"Apps": "Applications", "Games": "Games", "Movies": "Movies", "TV": "TV-shows",
               "Music": "Music", "Anime": "Anime", "Other": "Other"}
ARCHIVE_BROWSE = {"Apps": "mediatype:software", "Games": "mediatype:software AND subject:(game OR games)",
                  "Movies": "mediatype:movies", "Music": "mediatype:audio", "Books": "mediatype:texts"}


def _need(table, cat):
    if cat not in table:
        raise CantBrowse()
    return table[cat]


def browse_tpb(cat, base):
    out = []
    for code in _need(TPB_BROWSE, cat):
        out += src_tpb("", base, url=f"{base}/precompiled/data_top100_{code}.json")
    return out


def browse_1337x(cat, base):
    return src_1337x("", base, url=f"{base}/sort-cat/{_need(X1337_BROWSE, cat)}/seeders/desc/1/")


def browse_nyaa(cat, base):
    return src_nyaa("", base, url=f"{base}/?page=rss&q=&c={_need(NYAA_BROWSE, cat)}&f=0&s=seeders&o=desc")


def browse_lime(cat, base):
    return src_limetorrents("", base, url=f"{base}/browse-torrents/{_need(LIME_BROWSE, cat)}/seeds/1/")


def browse_archive(cat, base):
    return src_archive("", base, raw_query=_need(ARCHIVE_BROWSE, cat))


def browse_yts(cat, base):
    _need({"Movies": 1}, cat)
    return src_yts("", base, browse=True)


def browse_animetosho(cat, base):
    _need({"Anime": 1}, cat)
    return src_animetosho("", base, browse=True)


SOURCES = [
    {"key": "knaben", "name": "Knaben", "url": "https://api.knaben.org", "func": src_knaben},
    {"key": "tpb", "name": "ThePirateBay", "url": "https://apibay.org", "func": src_tpb, "browse": browse_tpb},
    {"key": "1337x", "name": "1337x", "url": "https://1337x.to", "func": src_1337x, "browse": browse_1337x},
    {"key": "nyaa", "name": "Nyaa", "url": "https://nyaa.si", "func": src_nyaa, "browse": browse_nyaa},
    {"key": "bitsearch", "name": "BitSearch", "url": "https://bitsearch.eu", "func": src_bitsearch},
    {"key": "lime", "name": "LimeTorrents", "url": "https://www.limetorrents.lol", "func": src_limetorrents, "browse": browse_lime},
    {"key": "tcsv", "name": "Torrents-CSV", "url": "https://torrents-csv.com", "func": src_torrents_csv},
    {"key": "archive", "name": "Internet Archive", "url": "https://archive.org", "func": src_archive, "browse": browse_archive},
    {"key": "yts", "name": "YTS (movies)", "url": "https://yts.mx", "func": src_yts, "browse": browse_yts},
    {"key": "animetosho", "name": "AnimeTosho (anime)", "url": "https://feed.animetosho.org", "func": src_animetosho, "browse": browse_animetosho},
    {"key": "tgx", "name": "TorrentGalaxy", "url": "https://torrentgalaxy.to", "func": src_tgx},
    {"key": "magnetdl", "name": "MagnetDL", "url": "https://www.magnetdl.com", "func": src_magnetdl},
    {"key": "glo", "name": "GloTorrents", "url": "https://glodls.to", "func": src_glotorrents},
    {"key": "tdl", "name": "TorrentDownload", "url": "https://www.torrentdownload.info", "func": src_torrentdownload},
    {"key": "bt4g", "name": "BT4G", "url": "https://bt4gprx.com", "func": src_bt4g},
    {"key": "linuxtracker", "name": "LinuxTracker (Linux distros)", "url": "https://linuxtracker.org", "func": src_linuxtracker},
    {"key": "academic", "name": "AcademicTorrents (datasets, courses)", "url": "https://academictorrents.com", "func": src_academic},
]

# ----------------------------------------------------------------- live seeds
# Asks public trackers directly (UDP "scrape", BEP 15) how many seeders/leechers
# a torrent has right now, instead of trusting the website's old numbers.

SCRAPE_TRACKERS = [
    ("tracker.opentrackr.org", 1337),
    ("open.stealth.si", 80),
    ("tracker.torrent.eu.org", 451),
    ("open.demonii.com", 1337),
    ("exodus.desync.com", 6969),
    ("tracker.dler.org", 6969),
]


def hex_hash(h):
    h = (h or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", h):
        return h.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", h):
        try:
            return base64.b32decode(h.upper()).hex()
        except ValueError:
            return None
    return None


def udp_scrape(host, port, hashes, timeout=4):
    """Returns {hash: (seeders, leechers)} from one tracker. Raises on failure."""
    addr = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    out = {}
    try:
        tid = random.getrandbits(32)
        sock.sendto(struct.pack(">QII", 0x41727101980, 0, tid), addr)
        data, _ = sock.recvfrom(2048)
        action, rtid, conn = struct.unpack(">IIQ", data[:16])
        if action != 0 or rtid != tid:
            raise RuntimeError("bad connect reply")
        for i in range(0, len(hashes), 70):
            chunk = hashes[i:i + 70]
            tid = random.getrandbits(32)
            pkt = struct.pack(">QII", conn, 2, tid) + b"".join(bytes.fromhex(h) for h in chunk)
            sock.sendto(pkt, addr)
            data, _ = sock.recvfrom(8 + 12 * len(chunk) + 64)
            action, rtid = struct.unpack(">II", data[:8])
            if action != 2 or rtid != tid:
                continue
            for j, h in enumerate(chunk):
                off = 8 + 12 * j
                if off + 12 > len(data):
                    break
                seeders, _completed, leechers = struct.unpack(">III", data[off:off + 12])
                out[h] = (seeders, leechers)
    finally:
        sock.close()
    return out


def live_seeds(hashes):
    """Asks all trackers at once; keeps the highest count each one reports."""
    hashes = sorted(set(h for h in hashes if h))
    best, answered = {}, 0
    if not hashes:
        return best, 0
    lock = threading.Lock()

    def one(t):
        nonlocal answered
        try:
            res = udp_scrape(t[0], t[1], hashes)
        except Exception:
            return
        with lock:
            answered += 1
            for h, (se, le) in res.items():
                old = best.get(h, (-1, -1))
                best[h] = (max(old[0], se), max(old[1], le))
    threads = [threading.Thread(target=one, args=(t,), daemon=True) for t in SCRAPE_TRACKERS]
    for th in threads:
        th.start()
    for th in threads:
        th.join(15)
    return best, answered


# ----------------------------------------------------------------- config

def load_config():
    cfg = {"enabled": {}, "urls": {}, "category": "All", "hide_adult": True, "auto_live": True,
           "min_size": "", "max_size": "", "size_unit": "GB", "dark": True,
           "custom_sites": [], "removed": []}
    try:
        with open(CONFIG_FILE) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_FILE, "w") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass

# ----------------------------------------------------------------- play / open

ENGINE_DIR = os.path.join(os.path.expanduser("~/.local/share"), APP_ID, "engine")
DOWNLOAD_DIR = os.path.join(os.path.expanduser("~/Downloads"), "Multi Torrent Search")
BREW_BIN = "/home/linuxbrew/.linuxbrew/bin"
STREAM_EXT = {
    # video
    "mp4", "mkv", "avi", "mov", "webm", "m4v", "wmv", "flv", "mpg", "mpeg", "ts",
    "m2ts", "ogv", "3gp", "vob",
    # audio
    "mp3", "flac", "m4a", "aac", "ogg", "opus", "wav", "wma", "alac", "ape", "mka",
}


def ext_of(name):
    return os.path.splitext(name or "")[1].lower().lstrip(".")


def find_tool(name):
    if name in ("node", "npm"):
        # Prefer an LTS Node from Homebrew if it's installed (newest Node can break webtorrent)
        for v in ("22", "24"):
            c = f"/home/linuxbrew/.linuxbrew/opt/node@{v}/bin/{name}"
            if os.path.exists(c):
                return c
    p = shutil.which(name)
    if p:
        return p
    c = os.path.join(BREW_BIN, name)
    return c if os.path.exists(c) else None


def engine_env():
    env = dict(os.environ)
    env["PATH"] = BREW_BIN + ":" + os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")
    return env


def engine_ready():
    return bool(find_tool("node")) and os.path.isdir(
        os.path.join(ENGINE_DIR, "node_modules", "webtorrent"))


def vlc_cmd(url):
    if shutil.which("vlc"):
        return ["vlc", url]
    if shutil.which("flatpak"):
        try:
            if subprocess.run(["flatpak", "info", "org.videolan.VLC"],
                              capture_output=True, timeout=10).returncode == 0:
                return ["flatpak", "run", "org.videolan.VLC", url]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


class SetupWindow(Gtk.Window):
    """One-time install of Node.js (via Homebrew) + the webtorrent engine."""

    def __init__(self, parent, on_ready, title="Set up streaming", markup=None):
        super().__init__(title=title)
        self.set_transient_for(parent)
        self.set_default_size(620, 420)
        self.on_ready = on_ready
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_border_width(12)
        self.add(box)
        lbl = Gtk.Label(xalign=0)
        lbl.set_line_wrap(True)
        lbl.set_markup(markup or
            "<b>Play / Open needs a small download engine (WebTorrent).</b>\n"
            "This one-time setup installs Node.js with Homebrew (if you don't have it) "
            "and the engine into ~/.local/share. It can take a few minutes.")
        box.pack_start(lbl, False, False, 0)
        self.log = Gtk.TextView(editable=False, monospace=True)
        self.log.set_wrap_mode(Gtk.WrapMode.CHAR)
        sw = Gtk.ScrolledWindow()
        sw.add(self.log)
        box.pack_start(sw, True, True, 0)
        row = Gtk.Box(spacing=6)
        box.pack_start(row, False, False, 0)
        self.btn = Gtk.Button(label="Install")
        self.btn.get_style_context().add_class("suggested-action")
        self.btn.connect("clicked", self.start)
        row.pack_end(self.btn, False, False, 0)
        close = Gtk.Button(label="Close")
        close.connect("clicked", lambda b: self.destroy())
        row.pack_end(close, False, False, 0)

    def write(self, text):
        buf = self.log.get_buffer()
        buf.insert(buf.get_end_iter(), text)
        self.log.scroll_to_mark(buf.get_insert(), 0, False, 0, 0)
        return False

    def start(self, *a):
        self.btn.set_sensitive(False)
        threading.Thread(target=self.work, daemon=True).start()

    def run(self, cmd, cwd=None):
        GLib.idle_add(self.write, "$ " + " ".join(cmd) + "\n")
        p = subprocess.Popen(cmd, cwd=cwd, env=engine_env(), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace")
        for line in p.stdout:
            GLib.idle_add(self.write, line)
        return p.wait()

    def work(self):
        ok = False
        try:
            if not find_tool("node"):
                brew = find_tool("brew")
                if not brew:
                    GLib.idle_add(self.write, "\nHomebrew wasn't found. Install Node.js another way "
                                              "(e.g. 'ujust install-brew' or Node from nodejs.org), then try again.\n")
                    return
                if self.run([brew, "install", "node"]) != 0:
                    GLib.idle_add(self.write, "\nInstalling Node.js failed (see above).\n")
                    return
            npm = find_tool("npm")
            if not npm:
                GLib.idle_add(self.write, "\nnpm not found even though Node.js is installed.\n")
                return
            os.makedirs(ENGINE_DIR, exist_ok=True)
            with open(os.path.join(ENGINE_DIR, "package.json"), "w") as f:
                json.dump({"name": "mts-engine", "private": True, "type": "module"}, f)
            if self.run([npm, "install", "webtorrent@2", "--no-audit", "--no-fund"], cwd=ENGINE_DIR) != 0:
                GLib.idle_add(self.write, "\nInstalling the engine failed (see above).\n")
                return
            ok = engine_ready()
        except Exception as e:
            GLib.idle_add(self.write, f"\nError: {e}\n")
        finally:
            GLib.idle_add(self.finished, ok)

    def finished(self, ok):
        if ok:
            self.write("\nAll set! Starting…\n")
            GLib.timeout_add(800, self._go)
        else:
            self.btn.set_sensitive(True)
            self.btn.set_label("Try again")
        return False

    def _go(self):
        self.destroy()
        self.on_ready()
        return False


class TorSetupWindow(SetupWindow):
    def __init__(self, parent, on_ready):
        super().__init__(parent, on_ready, title="Set up Tor", markup=(
            "<b>Tor mode needs Tor installed.</b>\n"
            "This installs Tor with Homebrew (one time, a minute or two). "
            "Already use Tor Browser? Close this, open Tor Browser and connect it, "
            "then press 🧅 Tor again — the app uses Tor Browser's connection, bridges included."))

    def work(self):
        ok = False
        try:
            brew = find_tool("brew")
            if not brew:
                GLib.idle_add(self.write, "\nHomebrew wasn't found. Use Tor Browser instead "
                                          "(see the note above).\n")
                return
            if self.run([brew, "install", "tor"]) != 0:
                GLib.idle_add(self.write, "\nInstalling Tor failed (see above).\n")
                return
            ok = bool(find_tool("tor"))
        except Exception as e:
            GLib.idle_add(self.write, f"\nError: {e}\n")
        finally:
            GLib.idle_add(self.finished, ok)


class PlayWindow(Gtk.Window):
    """Downloads one file from a torrent; streams video/audio to VLC, opens everything else."""

    def __init__(self, parent, result, link):
        super().__init__(title="Play / Open — " + result.name[:60])
        self.set_transient_for(parent)
        self.set_default_size(680, 440)
        self.result, self.link = result, link
        self.mode, self.url, self.path = None, None, None
        self.launched = self.finished_ok = False
        self.proc = None

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_border_width(12)
        self.add(box)
        title = Gtk.Label(xalign=0)
        title.set_markup(f"<b>{GLib.markup_escape_text(result.name)}</b>")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        box.pack_start(title, False, False, 0)
        self.status = Gtk.Label(label="Starting engine…", xalign=0)
        self.status.set_line_wrap(True)
        box.pack_start(self.status, False, False, 0)
        self.bar = Gtk.ProgressBar(show_text=True)
        box.pack_start(self.bar, False, False, 0)

        self.files = Gtk.ListStore(str, str, int)
        self.list = Gtk.TreeView(model=self.files)
        r = Gtk.CellRendererText()
        r.set_property("ellipsize", Pango.EllipsizeMode.MIDDLE)
        c = Gtk.TreeViewColumn("File", r, text=0)
        c.set_expand(True)
        self.list.append_column(c)
        self.list.append_column(Gtk.TreeViewColumn("Size", Gtk.CellRendererText(), text=1))
        self.list.get_selection().connect("changed", self.update_button)
        self.list.connect("row-activated", lambda *a: self.on_action())
        sw = Gtk.ScrolledWindow()
        sw.add(self.list)
        box.pack_start(sw, True, True, 0)

        row = Gtk.Box(spacing=6)
        box.pack_start(row, False, False, 0)
        self.action = Gtk.Button(label="Play / Open")
        self.action.get_style_context().add_class("suggested-action")
        self.action.set_sensitive(False)
        self.action.connect("clicked", lambda b: self.on_action())
        row.pack_end(self.action, False, False, 0)
        folder = Gtk.Button(label="Open folder")
        folder.connect("clicked", lambda b: self.open_folder())
        row.pack_start(folder, False, False, 0)
        stop = Gtk.Button(label="Stop & close")
        stop.connect("clicked", lambda b: self.destroy())
        row.pack_end(stop, False, False, 0)
        self.meta = {}
        self.connect("destroy", self.on_destroy)
        GLib.idle_add(self.start_engine)

    # --- engine process
    def start_engine(self):
        try:
            os.makedirs(DOWNLOAD_DIR, exist_ok=True)
            shutil.copy(os.path.join(HERE, "engine.mjs"), os.path.join(ENGINE_DIR, "engine.mjs"))
            self.proc = subprocess.Popen(
                [find_tool("node"), os.path.join(ENGINE_DIR, "engine.mjs"), self.link, DOWNLOAD_DIR],
                cwd=ENGINE_DIR, env=engine_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
        except Exception as e:
            self.status.set_text(f"Couldn't start the engine: {e}")
            return False
        self.err_tail = []
        threading.Thread(target=self.read_out, daemon=True).start()
        threading.Thread(target=self.read_err, daemon=True).start()
        self.status.set_text("Finding peers and getting the file list…")
        return False

    def read_out(self):
        proc = self.proc
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            GLib.idle_add(self.on_msg, msg)
        GLib.idle_add(self.on_exit, proc.wait())

    def read_err(self):
        for line in self.proc.stderr:
            self.err_tail = (self.err_tail + [line.strip()])[-5:]

    def send(self, obj):
        try:
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError, AttributeError):
            pass

    # --- messages from engine
    def on_msg(self, m):
        t = m.get("type")
        if t == "status":
            self.status.set_text(f"Finding peers and getting the file list… ({m.get('peers', 0)} peers)")
            self.bar.pulse()
        elif t == "meta":
            self.show_files(m.get("files", []))
        elif t == "ready":
            self.url, self.path = m.get("url"), m.get("path")
        elif t == "progress":
            self.on_progress(m)
        elif t == "done":
            self.path = m.get("path") or self.path
            self.on_done()
        elif t == "error":
            self.status.set_text("Error: " + str(m.get("message")))
        return False

    def on_exit(self, code):
        if code and not self.finished_ok:
            tail = " ".join(self.err_tail)[-300:]
            self.status.set_text(f"The engine stopped (code {code}). {tail}")
        return False

    def show_files(self, files):
        self.files.clear()
        best, best_score = None, (-1, -1)
        for f in files:
            self.files.append([f["path"], format_size(f["length"]), f["i"]])
            score = (1 if ext_of(f["name"]) in STREAM_EXT else 0, f["length"])
            if score > best_score:
                best, best_score = f["i"], score
        for i, row in enumerate(self.files):
            if row[2] == best:
                self.list.get_selection().select_path(Gtk.TreePath(i))
        self.action.set_sensitive(True)
        if len(files) == 1:
            self.on_action()
        else:
            self.status.set_text(f"{len(files)} files in this torrent — pick one and press the button.")

    def update_button(self, sel):
        model, it = sel.get_selected()
        if it is None:
            return
        name = model[it][0]
        self.action.set_label("Stream in VLC" if ext_of(name) in STREAM_EXT else "Download & open")

    def on_action(self):
        if self.mode:
            if self.mode == "stream" and self.url:
                self.launch_player()
            elif self.path and self.finished_ok:
                self.open_file()
            return
        model, it = self.list.get_selection().get_selected()
        if it is None:
            return
        name, idx = model[it][0], model[it][2]
        self.mode = "stream" if ext_of(name) in STREAM_EXT else "open"
        self.list.set_sensitive(False)
        self.action.set_label("Play again" if self.mode == "stream" else "Open")
        self.action.set_sensitive(False)
        self.status.set_text("Buffering…" if self.mode == "stream" else "Downloading…")
        self.send({"cmd": "select", "index": idx})

    def on_progress(self, m):
        got, total = m.get("downloaded", 0), max(m.get("length", 1), 1)
        frac = min(got / total, 1.0)
        self.bar.set_fraction(frac)
        self.bar.set_text(f"{frac * 100:.1f}%")
        line = (f"{format_size(got)} of {format_size(total)} · "
                f"{format_size(m.get('speed', 0))}/s · {m.get('peers', 0)} peers")
        if self.mode == "stream":
            if not self.launched and self.url and got >= min(5 * 1024 * 1024, total):
                self.launch_player()
            if self.launched:
                line += "  —  playing in VLC (keep this window open while watching)"
            else:
                line = "Buffering… " + line
        self.status.set_text(line)

    def on_done(self):
        self.finished_ok = True
        self.bar.set_fraction(1.0)
        self.bar.set_text("100%")
        if self.mode == "open":
            self.open_file()
            self.action.set_sensitive(True)
        else:
            self.status.set_text("Fully downloaded. Saved in " + DOWNLOAD_DIR)

    # --- launching apps
    def launch_player(self):
        self.launched = True
        self.action.set_sensitive(True)
        cmd = vlc_cmd(self.url)
        if cmd:
            try:
                subprocess.Popen(cmd, start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except OSError:
                pass
        # No VLC: try the default player for this file type
        try:
            ctype, _ = Gio.content_type_guess(self.path or self.url, None)
            app = Gio.AppInfo.get_default_for_type(ctype, False)
            if app and app.launch_uris([self.url], None):
                return
        except GLib.Error:
            pass
        self.status.set_text("VLC isn't installed — get it from Bazaar/Flathub, then press Play again.")

    def open_file(self):
        try:
            Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(self.path, None), None)
            self.status.set_text("Done — opened " + os.path.basename(self.path))
        except GLib.Error:
            self.status.set_text("Downloaded, but no app opens this file type — opening the folder.")
            self.open_folder()

    def open_folder(self):
        folder = os.path.dirname(self.path) if self.path else DOWNLOAD_DIR
        os.makedirs(folder, exist_ok=True)
        try:
            Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(folder, None), None)
        except GLib.Error:
            pass

    def on_destroy(self, *a):
        if self.proc and self.proc.poll() is None:
            self.send({"cmd": "quit"})
            p = self.proc
            GLib.timeout_add(3000, lambda: (p.poll() is None and p.kill(), False)[1])


# ----------------------------------------------------------------- UI

COMMON_CSS = b"""
button, entry, spinbutton, combobox button { border-radius: 10px; }
.linked > * , .linked > combobox button { border-radius: 0; }
.linked > :first-child, .linked > combobox:first-child button {
  border-top-left-radius: 10px; border-bottom-left-radius: 10px; }
.linked > :last-child, .linked > combobox:last-child button {
  border-top-right-radius: 10px; border-bottom-right-radius: 10px; }
popover, popover.background { border-radius: 14px; }
.card { border-radius: 14px; padding: 6px; }
.card scrolledwindow, .card treeview { border-radius: 10px; }
treeview.view header button { padding: 6px 10px; font-weight: bold; border-radius: 0; }
.site-status { font-size: 0.9em; }
.site-ok { color: #57e389; }
.site-err { color: #f66151; }
.site-wait { color: #9a9996; }
.side-title { font-weight: bold; font-size: 1.15em; }
.tor-bar progress { background-color: #9141ac; border-radius: 6px; min-height: 8px; }
.tor-bar trough { border-radius: 6px; min-height: 8px; }
.tor-bar.tor-ok progress { background-color: #2ec27e; }
.tor-bar.tor-fail progress { background-color: #e01b24; }
.tor-bar text { font-weight: bold; }
"""

DARK_CSS = b"""
window.background, .background { background-color: #17171c; color: #e6e6ec; }
headerbar { background-image: none; background-color: #1d1d24; border-bottom: 1px solid #2b2b34; box-shadow: none; }
.card { background-color: #202028; border: 1px solid #2d2d37; }
treeview.view { background-color: #202028; color: #e6e6ec; }
treeview.view:hover { background-color: #2a2a34; }
treeview.view:selected, treeview.view:selected:focus { background-color: #3584e4; color: #ffffff; }
treeview.view header button { background-image: none; background-color: #262630; color: #b8b8c2;
  border: none; border-bottom: 1px solid #33333e; }
entry, button:not(.suggested-action):not(.destructive-action):not(.titlebutton),
combobox button { background-image: none; background-color: #282831; color: #e6e6ec;
  border: 1px solid #383843; box-shadow: none; }
button:not(.suggested-action):not(.destructive-action):hover { background-color: #31313c; }
button.suggested-action { background-image: none; background-color: #3584e4; color: #fff; border: none; }
button.suggested-action:hover { background-color: #4a90e8; }
button.destructive-action { background-image: none; background-color: #c01c28; color: #fff; border: none; }
button.destructive-action:hover { background-color: #d62a36; }
popover, popover.background { background-color: #202028; border: 1px solid #33333e; }
textview, textview text { background-color: #1b1b22; color: #e6e6ec; }
progressbar progress { background-color: #3584e4; border-radius: 6px; }
progressbar trough { background-color: #2a2a34; border-radius: 6px; }
scrollbar { background-color: transparent; border: none; }
scrollbar slider { background-color: #4a4a56; border-radius: 8px; min-width: 6px; min-height: 6px; }

/* drop-down lists, right-click menus, tooltips */
menu, .menu, .context-menu, window.popup, window.popup.background,
combobox window, combobox menu {
  background-image: none; background-color: #202028; color: #e6e6ec;
  border: 1px solid #33333e; border-radius: 8px; padding: 4px; }
menu menuitem, .menu menuitem, .context-menu menuitem, combobox menuitem {
  background-image: none; background-color: transparent; color: #e6e6ec;
  padding: 6px 14px; border-radius: 6px; }
menu menuitem label, .menu menuitem label, combobox menuitem label, menuitem label,
menu menuitem cellview, combobox menuitem cellview { color: #e6e6ec; }
menu menuitem:hover, .menu menuitem:hover, combobox menuitem:hover,
menu menuitem:hover label, combobox menuitem:hover label,
menu menuitem:hover cellview, combobox menuitem:hover cellview {
  background-color: #3584e4; color: #ffffff; }
menuitem:disabled label { color: #77767b; }
menu arrow, .menu arrow { background-color: #202028; color: #e6e6ec; }
menu separator, .menu separator { background-color: #33333e; }
combobox button cellview, combobox button label { color: #e6e6ec; }
tooltip, tooltip.background { background-color: #202028; color: #e6e6ec;
  border: 1px solid #33333e; border-radius: 8px; }
tooltip label, tooltip * { color: #e6e6ec; }
messagedialog, messagedialog.background, dialog, dialog.background {
  background-color: #1d1d24; color: #e6e6ec; }
messagedialog label, dialog label { color: #e6e6ec; }
checkbutton label, label { color: inherit; }
"""

LIGHT_CSS = b"""
.card { background-color: #ffffff; border: 1px solid #deddda; }
"""

_THEME = {"provider": None}


def apply_theme(dark):
    settings = Gtk.Settings.get_default()
    if settings is not None:
        settings.set_property("gtk-application-prefer-dark-theme", bool(dark))
    if _THEME["provider"] is None:
        _THEME["provider"] = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), _THEME["provider"], Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    try:
        _THEME["provider"].load_from_data(COMMON_CSS + (DARK_CSS if dark else LIGHT_CSS))
    except GLib.Error as e:
        print("Theme CSS problem:", e, file=sys.stderr)
        try:
            _THEME["provider"].load_from_data(b"")
        except GLib.Error:
            pass


COL_NAME, COL_SIZE, COL_SEED, COL_LEECH, COL_CAT, COL_SRC, COL_DATE, COL_IDX, COL_LIVE = range(9)


class App(Gtk.Window):
    def __init__(self):
        super().__init__(title=APP_NAME)
        self.set_default_size(1150, 680)
        for ic in (os.path.join(HERE, "icon.svg"),):
            try:
                self.set_icon_from_file(ic)
            except GLib.Error:
                pass
        self.cfg = load_config()
        apply_theme(self.cfg.get("dark", True))
        hb = Gtk.HeaderBar(show_close_button=True)
        hb.set_title(APP_NAME)
        hb.set_subtitle(f"{len(SOURCES)} sites")
        self.header = hb
        self.theme_btn = Gtk.Button(label="☀" if self.cfg.get("dark", True) else "🌙")
        self.theme_btn.set_tooltip_text("Switch light / dark theme")
        self.theme_btn.connect("clicked", self.toggle_theme)
        hb.pack_end(self.theme_btn)
        self.tor_btn = Gtk.ToggleButton(label="🧅 Tor")
        self.tor_btn.set_tooltip_text("Send searches through the Tor network to get past blocked sites "
                                      "(downloads are NOT sent through Tor)")
        self.tor_handler = self.tor_btn.connect("toggled", self.on_tor_toggled)
        hb.pack_end(self.tor_btn)
        self.warned_tor = False
        self.set_titlebar(hb)
        self.raw_count = 0
        self.site_rows = {}
        self.pool = ThreadPoolExecutor(max_workers=18)
        self.search_id = 0
        self.results, self.by_key = [], {}
        self.status, self.pending = {}, set()
        self._min_bytes = self._max_bytes = None
        self.browse_cat = None
        self.play_windows = set()
        STATUS_HOOK["fn"] = lambda sid, name, msg: GLib.idle_add(self._src_status, sid, name, msg)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_border_width(10)
        self.add(root)

        # --- top bar
        top = Gtk.Box(spacing=6)
        root.pack_start(top, False, False, 0)

        # Tor connection progress (only shown while connecting / just connected)
        self.tor_bar = Gtk.ProgressBar(show_text=True)
        self.tor_bar.get_style_context().add_class("tor-bar")
        self.tor_reveal = Gtk.Revealer()
        self.tor_reveal.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.tor_reveal.add(self.tor_bar)
        root.pack_start(self.tor_reveal, False, False, 0)
        self.tor_hide_id = None
        self.entry = Gtk.SearchEntry()
        self.entry.set_placeholder_text("Search all sites…  (e.g. ubuntu iso, blender, linux mint)")
        self.entry.connect("activate", self.on_search)
        top.pack_start(self.entry, True, True, 0)

        self.cat_combo = Gtk.ComboBoxText()
        for c in CATEGORIES:
            self.cat_combo.append_text(c)
        self.cat_combo.set_active(CATEGORIES.index(self.cfg.get("category", "All"))
                                  if self.cfg.get("category") in CATEGORIES else 0)
        self.cat_combo.connect("changed", self.on_filter_changed)
        top.pack_start(self.cat_combo, False, False, 0)

        size_box = Gtk.Box(spacing=0)
        size_box.get_style_context().add_class("linked")
        self.min_entry = Gtk.Entry(placeholder_text="Min size")
        self.max_entry = Gtk.Entry(placeholder_text="Max size")
        for e, key in ((self.min_entry, "min_size"), (self.max_entry, "max_size")):
            e.set_width_chars(7)
            e.set_text(self.cfg.get(key, ""))
            e.set_tooltip_text("Size limit — leave empty for no limit (decimals OK, e.g. 1.5)")
            e.connect("changed", self.on_filter_changed)
            size_box.pack_start(e, False, False, 0)
        self.unit_combo = Gtk.ComboBoxText()
        for u in ("MB", "GB"):
            self.unit_combo.append_text(u)
        self.unit_combo.set_active(0 if self.cfg.get("size_unit") == "MB" else 1)
        self.unit_combo.connect("changed", self.on_filter_changed)
        size_box.pack_start(self.unit_combo, False, False, 0)
        top.pack_start(size_box, False, False, 0)

        self.hide_adult = Gtk.CheckButton.new_with_label("Hide adult")
        self.hide_adult.set_active(self.cfg.get("hide_adult", True))
        self.hide_adult.connect("toggled", self.on_filter_changed)
        top.pack_start(self.hide_adult, False, False, 0)

        self.auto_live = Gtk.CheckButton.new_with_label("Live seeds")
        self.auto_live.set_tooltip_text("After each search, ask the trackers for up-to-date seed counts "
                                        "(numbers with a ✓ are live)")
        self.auto_live.set_active(self.cfg.get("auto_live", True))
        self.auto_live.connect("toggled", self._on_auto_live)
        top.pack_start(self.auto_live, False, False, 0)

        self.sites_btn = sites_btn = Gtk.MenuButton()
        sites_btn.set_label("Addresses")
        sites_btn.set_tooltip_text("Change a site's web address if it moves")
        top.pack_start(sites_btn, False, False, 0)

        self.search_btn = Gtk.Button(label="Search")
        self.search_btn.set_size_request(90, -1)
        self.search_btn.get_style_context().add_class("suggested-action")
        self.search_btn.connect("clicked", self.on_search_btn)
        top.pack_start(self.search_btn, False, False, 0)

        # --- results table
        self.store = Gtk.ListStore(str, GObject.TYPE_INT64, int, int, str, str, str, int, bool)
        self.store.set_sort_column_id(COL_SEED, Gtk.SortType.DESCENDING)
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        self.tree.set_rubber_banding(True)
        self.tree.connect("row-activated", lambda *a: self.copy_links("magnet"))
        self.tree.connect("button-press-event", self.on_tree_click)
        self.tree.connect("key-press-event", self.on_tree_key)
        for title, idx in (("Name", COL_NAME), ("Size", COL_SIZE), ("Seeds", COL_SEED),
                           ("Leech", COL_LEECH), ("Category", COL_CAT), ("Source", COL_SRC),
                           ("Date", COL_DATE)):
            r = Gtk.CellRendererText()
            if idx in (COL_SIZE, COL_SEED, COL_LEECH):
                col = Gtk.TreeViewColumn(title, r)
                col.set_cell_data_func(r, self._fmt_cell, idx)
                r.set_property("xalign", 1.0)
            else:
                col = Gtk.TreeViewColumn(title, r, text=idx)
            if idx in (COL_NAME, COL_SRC):
                r.set_property("ellipsize", Pango.EllipsizeMode.END)
            if idx == COL_NAME:
                col.set_expand(True)
                col.set_min_width(320)
            if idx == COL_SRC:
                col.set_min_width(110)
            col.set_sort_column_id(idx)
            col.set_resizable(True)
            self.tree.append_column(col)
        middle = Gtk.Box(spacing=8)
        root.pack_start(middle, True, True, 0)
        middle.pack_start(self._build_sidebar(), False, False, 0)
        self.sites_btn.set_popover(self._build_sites_popover())
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.get_style_context().add_class("card")
        sw = Gtk.ScrolledWindow()
        sw.add(self.tree)
        card.pack_start(sw, True, True, 0)
        middle.pack_start(card, True, True, 0)

        # --- action buttons
        actions = Gtk.Box(spacing=6)
        root.pack_start(actions, False, False, 0)
        play = Gtk.Button(label="▶ Play / Open")
        play.get_style_context().add_class("suggested-action")
        play.connect("clicked", lambda b: self.play_selected())
        actions.pack_start(play, False, False, 0)
        for label, cb in (("Copy magnet link", lambda b: self.copy_links("magnet")),
                          ("Copy .torrent link", lambda b: self.copy_links("torrent")),
                          ("Open in torrent app", lambda b: self.open_in_client()),
                          ("Open web page", lambda b: self.open_pages()),
                          ("Check live seeds", lambda b: self.check_live(selected_only=True))):
            b = Gtk.Button(label=label)
            b.connect("clicked", cb)
            actions.pack_start(b, False, False, 0)
        self.spinner = Gtk.Spinner()
        actions.pack_end(self.spinner, False, False, 0)
        clear_btn = Gtk.Button(label="Clear cache")
        clear_btn.get_style_context().add_class("destructive-action")
        clear_btn.set_tooltip_text("Delete everything in " + DOWNLOAD_DIR)
        clear_btn.connect("clicked", lambda b: self.clear_cache())
        actions.pack_end(clear_btn, False, False, 0)
        folder_btn = Gtk.Button(label="📁 Downloads folder")
        folder_btn.set_tooltip_text(DOWNLOAD_DIR)
        folder_btn.connect("clicked", lambda b: self.open_downloads())
        actions.pack_end(folder_btn, False, False, 0)
        self.info = Gtk.Label(xalign=1)
        self.info.set_ellipsize(Pango.EllipsizeMode.END)
        actions.pack_end(self.info, True, True, 0)

        self.status_label = Gtk.Label(xalign=0)
        self.status_label.set_line_wrap(True)
        self.status_label.get_style_context().add_class("dim-label")
        self.status_label.set_text("Tip: hover a site's status for details. ▶ Play / Open streams videos in VLC or opens other files. Double-click (or Ctrl+C) copies the magnet link. "
                                   "Click column headers to sort. Shift/Ctrl-click to pick several.")
        root.pack_start(self.status_label, False, False, 0)

        self.connect("destroy", self.on_quit)
        self.entry.grab_focus()
        if self.cfg.get("tor"):
            GLib.idle_add(lambda: (self.tor_btn.set_active(True), False)[1])

    def sources(self):
        removed = set(self.cfg.get("removed", []))
        out = [x for x in SOURCES if x["key"] not in removed]
        for c in self.cfg.get("custom_sites", []):
            out.append({"key": c["key"], "name": c["name"], "url": c["url"],
                        "func": make_custom_func(c["name"], c["url"]), "custom": True})
        return out

    # ---- sidebar with a tick box per site
    def _build_sidebar(self):
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        side.get_style_context().add_class("card")
        side.set_size_request(270, -1)
        head = Gtk.Box(spacing=4)
        title = Gtk.Label(label="Sites", xalign=0)
        title.get_style_context().add_class("side-title")
        head.pack_start(title, True, True, 4)
        for label, val in (("All", True), ("None", False)):
            b = Gtk.Button(label=label)
            b.set_relief(Gtk.ReliefStyle.NONE)
            b.connect("clicked", self._set_all_sites, val)
            head.pack_start(b, False, False, 0)
        side.pack_start(head, False, False, 0)
        self.site_box = box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_border_width(4)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.add(box)
        side.pack_start(sw, True, True, 0)
        add = Gtk.Button(label="＋ Add site")
        add.set_tooltip_text("Add your own torrent site to search")
        add.connect("clicked", lambda b: self.add_site_dialog())
        side.pack_start(add, False, False, 0)
        self._fill_sites()
        return side

    def _fill_sites(self):
        box = self.site_box
        for child in box.get_children():
            box.remove(child)
        self.site_rows = {}
        for s in self.sources():
            row = Gtk.Box(spacing=4)
            cb = Gtk.CheckButton.new_with_label(s["name"])
            cb.get_child().set_ellipsize(Pango.EllipsizeMode.END)
            cb.set_active(self.cfg["enabled"].get(s["key"], True))
            cb.connect("toggled", self._on_site_toggled, s["key"])
            st = Gtk.Label(xalign=1)
            st.set_ellipsize(Pango.EllipsizeMode.END)
            st.set_max_width_chars(14)
            st.get_style_context().add_class("site-status")
            rm = Gtk.Button(label="×")
            rm.set_relief(Gtk.ReliefStyle.NONE)
            rm.set_tooltip_text("Remove " + s["name"])
            rm.connect("clicked", lambda b, src=s: self.remove_site(src))
            row.pack_start(cb, True, True, 0)
            row.pack_end(rm, False, False, 0)
            row.pack_end(st, False, False, 0)
            box.pack_start(row, False, False, 0)
            self.site_rows[s["name"]] = (cb, st)
        box.show_all()
        self.update_status()
        if hasattr(self, "header"):
            self.header.set_subtitle(f"{len(self.site_rows)} sites")

    def _sites_changed(self):
        save_config(self.cfg)
        self._fill_sites()
        self.sites_btn.set_popover(self._build_sites_popover())

    def add_site_dialog(self):
        dlg = Gtk.Dialog(title="Add a site", transient_for=self, modal=True)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        ok = dlg.add_button("Add", Gtk.ResponseType.OK)
        ok.get_style_context().add_class("suggested-action")
        dlg.set_default_response(Gtk.ResponseType.OK)
        grid = Gtk.Grid(column_spacing=8, row_spacing=8)
        grid.set_border_width(12)
        help_ = Gtk.Label(xalign=0)
        help_.set_line_wrap(True)
        help_.set_max_width_chars(60)
        help_.set_markup(
            "Paste the site's address, e.g. <tt>https://example.com</tt>\n\n"
            "<small>Better: search the site for <b>test</b> in your browser, copy that page's "
            "address and replace <b>test</b> with <b>{q}</b>, e.g. "
            "<tt>https://example.com/search?q={q}</tt></small>")
        name_e = Gtk.Entry(placeholder_text="Name (e.g. My Site)")
        url_e = Gtk.Entry(placeholder_text="https://…")
        url_e.set_width_chars(46)
        url_e.set_activates_default(True)
        grid.attach(help_, 0, 0, 2, 1)
        grid.attach(Gtk.Label(label="Name", xalign=0), 0, 1, 1, 1)
        grid.attach(name_e, 1, 1, 1, 1)
        grid.attach(Gtk.Label(label="Address", xalign=0), 0, 2, 1, 1)
        grid.attach(url_e, 1, 2, 1, 1)
        dlg.get_content_area().add(grid)
        dlg.show_all()
        while True:
            if dlg.run() != Gtk.ResponseType.OK:
                break
            url = url_e.get_text().strip()
            if url and "://" not in url:
                url = "https://" + url
            if not re.match(r"https?://[^/\s]+\.[^/\s]+", url):
                url_e.get_style_context().add_class("error")
                continue
            name = name_e.get_text().strip() or urllib.parse.urlparse(url).netloc
            if any(x["name"] == name for x in self.sources()):
                name += " (2)"
            key = "custom_" + re.sub(r"[^a-z0-9]+", "_", name.lower()) + f"_{len(self.cfg['custom_sites'])}"
            self.cfg["custom_sites"].append({"key": key, "name": name, "url": url})
            self.cfg["enabled"][key] = True
            self._sites_changed()
            self.set_info(f"Added {name}")
            break
        dlg.destroy()

    def remove_site(self, src):
        dlg = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                buttons=Gtk.ButtonsType.NONE, text=f"Remove {src['name']}?")
        dlg.format_secondary_text("You can add it back later." if src.get("custom")
                                  else "You can bring it back with Addresses → Restore removed sites.")
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Remove", Gtk.ResponseType.OK).get_style_context().add_class("destructive-action")
        resp = dlg.run()
        dlg.destroy()
        if resp != Gtk.ResponseType.OK:
            return
        if src.get("custom"):
            self.cfg["custom_sites"] = [c for c in self.cfg["custom_sites"] if c["key"] != src["key"]]
        else:
            self.cfg.setdefault("removed", []).append(src["key"])
        self.cfg["enabled"].pop(src["key"], None)
        self._sites_changed()
        self.set_info(f"Removed {src['name']}")

    def restore_sites(self, *a):
        self.cfg["removed"] = []
        self._sites_changed()
        self.set_info("Removed built-in sites restored")

    def _set_all_sites(self, btn, val):
        for cb, _st in self.site_rows.values():
            cb.set_active(val)

    def toggle_theme(self, *a):
        self.cfg["dark"] = not self.cfg.get("dark", True)
        save_config(self.cfg)
        apply_theme(self.cfg["dark"])
        self.theme_btn.set_label("☀" if self.cfg["dark"] else "🌙")

    # ---- addresses popover
    def _build_sites_popover(self):
        pop = Gtk.Popover()
        grid = Gtk.Grid(column_spacing=8, row_spacing=6)
        grid.set_border_width(10)
        head = Gtk.Label(xalign=0)
        head.set_markup("<b>Site addresses</b>  (change one if a site moves to a new domain)")
        grid.attach(head, 0, 0, 2, 1)
        self.url_entries = {}
        srcs = self.sources()
        for i, s in enumerate(srcs, start=1):
            cb = Gtk.Label(label=s["name"], xalign=0)
            e = Gtk.Entry()
            e.set_width_chars(34)
            e.set_text(self.cfg["urls"].get(s["key"], s["url"]))
            e.connect("changed", self._on_url_changed, s)
            self.url_entries[s["key"]] = e
            grid.attach(cb, 0, i, 1, 1)
            grid.attach(e, 1, i, 1, 1)
        btns = Gtk.Box(spacing=6)
        reset = Gtk.Button(label="Reset addresses")
        reset.connect("clicked", self._reset_urls)
        btns.pack_end(reset, False, False, 0)
        if self.cfg.get("removed"):
            restore = Gtk.Button(label=f"Restore removed sites ({len(self.cfg['removed'])})")
            restore.connect("clicked", self.restore_sites)
            btns.pack_end(restore, False, False, 0)
        grid.attach(btns, 1, len(srcs) + 1, 1, 1)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_propagate_natural_width(True)
        sw.set_propagate_natural_height(True)
        sw.set_max_content_height(520)
        sw.add(grid)
        sw.show_all()
        pop.add(sw)
        return pop

    def _on_site_toggled(self, cb, key):
        self.cfg["enabled"][key] = cb.get_active()
        save_config(self.cfg)

    def _on_url_changed(self, e, s):
        t = e.get_text().strip().rstrip("/")
        if s.get("custom"):
            for c in self.cfg["custom_sites"]:
                if c["key"] == s["key"] and t:
                    c["url"] = t
            save_config(self.cfg)
            return
        if t and t != s["url"]:
            self.cfg["urls"][s["key"]] = t
        else:
            self.cfg["urls"].pop(s["key"], None)
        save_config(self.cfg)

    def _reset_urls(self, *a):
        for s in self.sources():
            if not s.get("custom") and s["key"] in self.url_entries:
                self.url_entries[s["key"]].set_text(s["url"])

    # ---- search
    def on_search_btn(self, *a):
        if self.pending:
            self.stop_search()
        else:
            self.on_search()

    def set_searching(self, on):
        ctx = self.search_btn.get_style_context()
        if on:
            self.search_btn.set_label("Stop")
            ctx.remove_class("suggested-action")
            ctx.add_class("destructive-action")
            self.spinner.start()
        else:
            self.search_btn.set_label("Search")
            ctx.remove_class("destructive-action")
            ctx.add_class("suggested-action")
            self.spinner.stop()

    def stop_search(self):
        self.search_id += 1          # results still arriving are ignored
        for n in self.pending:
            self.status[n] = "stopped"
        self.pending = set()
        p = CURRENT_HELPER.get("proc")
        if p:
            try:
                p.kill()
            except OSError:
                pass
        self.set_searching(False)
        self.update_status()
        self.refill()

    def on_search(self, *a):
        query = self.entry.get_text().strip()
        self.browse_cat = None
        if not query:
            cat = self.cat_combo.get_active_text()
            if cat in (None, "All"):
                self.set_info("Type something to search, or pick a category and press Enter to browse it")
                return
            self.browse_cat = cat
        self.search_id += 1
        sid = self.search_id
        self.results, self.by_key = [], {}
        self.raw_count = 0
        self.refill()
        all_src = self.sources()
        enabled = [s for s in all_src if self.cfg["enabled"].get(s["key"], True)]
        if not enabled:
            self.set_info("No sites are switched on (see Sites).")
            return
        self.status = {s["name"]: ("searching…" if s in enabled else "") for s in all_src}
        self.pending = {s["name"] for s in enabled}
        self.set_searching(True)
        self.update_status()
        for s in enabled:
            self.pool.submit(self.run_source, sid, s, query, self.browse_cat)

    def run_source(self, sid, src, query, browse_cat=None):
        _tl.sid, _tl.name = sid, src["name"]
        base = (src["url"] if src.get("custom") else self.cfg["urls"].get(src["key"], src["url"])).rstrip("/")
        try:
            if browse_cat:
                if "browse" not in src:
                    raise CantBrowse()
                res = src["browse"](browse_cat, base)
            else:
                res = src["func"](query, base)
            msg = str(len(res))
        except CantBrowse:
            res, msg = [], "can't browse (needs search words)"
        except ChallengeError as e:
            res, msg = [], str(e)
        except Exception as e:  # one broken site shouldn't stop the others
            res, msg = [], "error: " + (str(e) or type(e).__name__)[:80]
        GLib.idle_add(self.add_results, sid, src["name"], res, msg)

    def _src_status(self, sid, name, msg):
        if sid == self.search_id and name in self.pending:
            self.status[name] = msg
            self.update_status()
        return False

    def add_results(self, sid, name, res, msg):
        if sid != self.search_id:
            return False
        self.raw_count += len(res)
        for r in res:
            k = r.key()
            old = self.by_key.get(k)
            if old is None:
                self.by_key[k] = r
                self.results.append(r)
                continue
            if r.source not in old.source:
                old.source += ", " + r.source
            if r.seeders > old.seeders:
                old.seeders, old.leechers = r.seeders, r.leechers
            if old.size < 0:
                old.size = r.size
            if old.category == "Other":
                old.category = r.category
            old.magnet = old.magnet or r.magnet
            old.torrent_url = old.torrent_url or r.torrent_url
            old.page_url = old.page_url or r.page_url
        self.status[name] = msg
        self.pending.discard(name)
        if not self.pending:
            self.set_searching(False)
            if self.auto_live.get_active():
                GLib.idle_add(lambda: (self.check_live(selected_only=False), False)[1])
        self.refill()
        self.update_status()
        return False

    def update_status(self):
        for name, (cb, st) in self.site_rows.items():
            msg = self.status.get(name, "")
            ctx = st.get_style_context()
            for c in ("site-ok", "site-err", "site-wait"):
                ctx.remove_class(c)
            if msg.isdigit():
                ctx.add_class("site-ok" if int(msg) else "site-wait")
                st.set_text(msg)
            elif msg in ("searching…", "stopped", "waiting for site check…"):
                ctx.add_class("site-wait")
                st.set_text(msg)
            elif msg.startswith("can't browse"):
                ctx.add_class("site-wait")
                st.set_text("can't browse")
            elif msg:
                ctx.add_class("site-err")
                st.set_text("error" if msg.startswith("error") else "blocked")
            else:
                st.set_text("")
            st.set_tooltip_text(msg or None)

    # ---- table
    def _size_limit(self, entry):
        t = entry.get_text().strip().replace(",", ".")
        if not t:
            entry.get_style_context().remove_class("error")
            return None
        try:
            v = float(t)
        except ValueError:
            entry.get_style_context().add_class("error")
            return None
        entry.get_style_context().remove_class("error")
        mult = 1024 ** 2 if self.unit_combo.get_active_text() == "MB" else 1024 ** 3
        return v * mult

    def _passes(self, r):
        if self.hide_adult.get_active() and r.category == "Adult":
            return False
        lo, hi = self._min_bytes, self._max_bytes
        if lo is not None or hi is not None:
            if r.size < 0:          # unknown size can't be checked against a limit
                return False
            if lo is not None and r.size < lo:
                return False
            if hi is not None and r.size > hi:
                return False
        cat = self.cat_combo.get_active_text()
        return cat in (None, "All") or r.category == cat

    def refill(self):
        self._min_bytes = self._size_limit(self.min_entry)
        self._max_bytes = self._size_limit(self.max_entry)
        self.tree.set_model(None)
        self.store.clear()
        shown = 0
        for i, r in enumerate(self.results):
            if self._passes(r):
                self.store.append([r.name, r.size, r.seeders, r.leechers,
                                   r.category, r.source, r.date, i, r.live])
                shown += 1
        self.tree.set_model(self.store)
        if self.results:
            unique = len(self.results)
            dupes = max(self.raw_count - unique, 0)
            extra = []
            if dupes:
                extra.append(f"{dupes} duplicates merged")
            if unique - shown:
                extra.append(f"{unique - shown} hidden by filters")
            self.set_info(f"Showing {shown} of {self.raw_count} found"
                          + (f"  ({', '.join(extra)})" if extra else ""))

    def on_filter_changed(self, *a):
        self.cfg["category"] = self.cat_combo.get_active_text() or "All"
        self.cfg["hide_adult"] = self.hide_adult.get_active()
        self.cfg["min_size"] = self.min_entry.get_text().strip()
        self.cfg["max_size"] = self.max_entry.get_text().strip()
        self.cfg["size_unit"] = self.unit_combo.get_active_text() or "GB"
        save_config(self.cfg)
        self.refill()

    def _fmt_cell(self, col, cell, model, it, idx):
        v = model[it][idx]
        if idx == COL_SIZE:
            cell.set_property("text", format_size(v))
            return
        live = model[it][COL_LIVE]
        cell.set_property("text", "–" if v < 0 else (f"{v:,} ✓" if live else f"{v:,}"))
        if idx == COL_SEED:
            cell.set_property("foreground", "#2ec27e" if v > 0 else "#e01b24")
            cell.set_property("foreground-set", v >= 0)

    def selected(self):
        model, paths = self.tree.get_selection().get_selected_rows()
        return [self.results[model[p][COL_IDX]] for p in paths]

    def on_tree_click(self, tree, ev):
        if ev.type == Gdk.EventType.BUTTON_PRESS and ev.button == 3:
            hit = tree.get_path_at_pos(int(ev.x), int(ev.y))
            if hit:
                sel = tree.get_selection()
                if not sel.path_is_selected(hit[0]):
                    sel.unselect_all()
                    sel.select_path(hit[0])
            menu = Gtk.Menu()
            for label, cb in (("Play / Open", lambda *_: self.play_selected()),
                              ("Check live seeds", lambda *_: self.check_live(selected_only=True)),
                              ("Copy magnet link", lambda *_: self.copy_links("magnet")),
                              ("Copy .torrent link", lambda *_: self.copy_links("torrent")),
                              ("Copy name", lambda *_: self.copy_names()),
                              ("Open in torrent app", lambda *_: self.open_in_client()),
                              ("Open web page", lambda *_: self.open_pages())):
                mi = Gtk.MenuItem(label=label)
                mi.connect("activate", cb)
                menu.append(mi)
            menu.show_all()
            menu.attach_to_widget(tree, None)
            menu.popup_at_pointer(ev)
            return True
        return False

    def on_tree_key(self, tree, ev):
        if ev.state & Gdk.ModifierType.CONTROL_MASK and ev.keyval in (Gdk.KEY_c, Gdk.KEY_C):
            self.copy_links("magnet")
            return True
        return False

    # ---- actions
    def set_info(self, text):
        self.info.set_text(text)

    def _copy(self, text):
        cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        cb.set_text(text, -1)
        cb.store()

    def copy_names(self):
        items = self.selected()
        if items:
            self._copy("\n".join(r.name for r in items))
            self.set_info(f"Copied {len(items)} name(s)")

    def _resolve_links(self, items, kind, done):
        links, failed = [], 0
        for r in items:
            try:
                if kind == "torrent":
                    link = r.torrent_url
                    if not link:
                        m = r.get_magnet()
                        h = hash_from_magnet(m)
                        link = f"https://itorrents.org/torrent/{h.upper()}.torrent" if h and len(h) == 40 else m
                else:
                    link = r.get_magnet() or r.torrent_url
            except Exception:
                link = None
            if link:
                links.append(link)
            else:
                failed += 1
        GLib.idle_add(done, links, failed)

    def _with_links(self, kind, done):
        items = self.selected()
        if not items:
            self.set_info("Select a result first")
            return
        self.set_info("Getting links…")
        threading.Thread(target=self._resolve_links, args=(items, kind, done), daemon=True).start()

    def copy_links(self, kind):
        def done(links, failed):
            if links:
                self._copy("\n".join(links))
            what = "magnet" if kind == "magnet" else ".torrent"
            msg = f"Copied {len(links)} {what} link(s)"
            if failed:
                msg += f" — {failed} couldn't be fetched"
            self.set_info(msg)
            return False
        self._with_links(kind, done)

    def _launch(self, uri):
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
            return True
        except GLib.Error:
            return False

    def open_in_client(self):
        if not self.tor_download_ok():
            return

        def done(links, failed):
            ok = sum(1 for l in links if self._launch(l))
            if links and not ok:
                self.set_info("No torrent app is set to open magnet links (try qBittorrent / Transmission)")
            else:
                self.set_info(f"Sent {ok} link(s) to your torrent app")
            return False
        self._with_links("magnet", done)

    def open_pages(self):
        items = self.selected()
        n = sum(1 for r in items if (r.page_url or r.torrent_url) and self._launch(r.page_url or r.torrent_url))
        self.set_info(f"Opened {n} page(s)" if n else "No web page for that result")

    def _on_auto_live(self, cb):
        self.cfg["auto_live"] = cb.get_active()
        save_config(self.cfg)

    def check_live(self, selected_only=True):
        if TOR["on"]:
            if selected_only:
                self.set_info("Live seeds are paused in Tor mode (trackers can't be asked through Tor)")
            return
        if selected_only:
            items = self.selected()
            if not items:
                self.set_info("Select results first (Ctrl+A selects all)")
                return
        else:
            items = sorted((r for r in self.results if self._passes(r)),
                           key=lambda r: r.seeders, reverse=True)[:400]
        sid = self.search_id
        self.set_info(f"Checking live seeds for {len(items)} result(s)…")
        self.spinner.start()

        def work():
            # 1337x results need their page opened to get the hash (only for picked ones)
            if selected_only:
                for r in items:
                    if not r.infohash and r.resolver:
                        try:
                            r.get_magnet()
                        except Exception:
                            pass
            hashes = [hex_hash(r.infohash) for r in items]
            best, answered = live_seeds(hashes)
            GLib.idle_add(self._live_done, sid, items, hashes, best, answered)
        threading.Thread(target=work, daemon=True).start()

    def _live_done(self, sid, items, hashes, best, answered):
        if not self.pending:
            self.spinner.stop()
        if sid != self.search_id:
            return False
        self.refill()
        if not answered:
            self.set_info("No trackers answered — your connection may be blocking UDP")
            return False
        n = 0
        for r, h in zip(items, hashes):
            if h and h in best:
                r.seeders, r.leechers = best[h]
                r.live = True
                n += 1
        self.refill()
        self.set_info(f"Live seeds updated for {n} result(s) ({answered} trackers answered)")
        return False

    # ---- Tor mode
    def _set_tor_btn(self, active):
        self.tor_btn.handler_block(self.tor_handler)
        self.tor_btn.set_active(active)
        self.tor_btn.handler_unblock(self.tor_handler)

    def tor_progress(self, frac, text, state=None, hide_after=0):
        ctx = self.tor_bar.get_style_context()
        ctx.remove_class("tor-ok")
        ctx.remove_class("tor-fail")
        if state:
            ctx.add_class("tor-" + state)
        self.tor_bar.set_fraction(max(0.0, min(frac, 1.0)))
        self.tor_bar.set_text(text)
        self.tor_reveal.set_reveal_child(True)
        if self.tor_hide_id:
            GLib.source_remove(self.tor_hide_id)
            self.tor_hide_id = None
        if hide_after:
            def hide():
                self.tor_reveal.set_reveal_child(False)
                self.tor_hide_id = None
                return False
            self.tor_hide_id = GLib.timeout_add_seconds(hide_after, hide)
        return False

    def _tor_btn_lit(self, on):
        ctx = self.tor_btn.get_style_context()
        (ctx.add_class if on else ctx.remove_class)("suggested-action")

    def on_tor_toggled(self, btn):
        if not btn.get_active():
            self.tor_off()
            return
        if self.pending:
            self.stop_search()
        self.tor_btn.set_sensitive(False)
        TOR["on"], TOR["port"] = True, None       # block direct searching from now on
        self.header.set_subtitle("connecting to Tor…")
        self.tor_progress(0.02, "🧅 Connecting to Tor… 0%")
        threading.Thread(target=self._tor_connect, daemon=True).start()

    def _tor_connect(self):
        def say(frac, msg):
            GLib.idle_add(self.tor_progress, frac, msg)
        # 1) a Tor that's already running: ours, the system's, or Tor Browser's
        for port in (TOR_OWN_PORT, 9050, 9150):
            if socks_alive(port):
                say(0.5, {9150: "🧅 Found Tor Browser — checking it…",
                          9050: "🧅 Found Tor running — checking it…"}.get(port, "🧅 Found Tor — checking it…"))
                try:
                    ip = tor_check(port)
                    GLib.idle_add(self._tor_ready, port, ip)
                    return
                except Exception:
                    pass
        # 2) start our own
        tor = find_tool("tor")
        if not tor:
            GLib.idle_add(self._tor_need_install)
            return
        os.makedirs(TOR_DIR, mode=0o700, exist_ok=True)
        try:
            proc = subprocess.Popen(
                [tor, "--SocksPort", str(TOR_OWN_PORT), "--DataDirectory", TOR_DIR,
                 "--Log", "notice stdout"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        except OSError as e:
            GLib.idle_add(self._tor_failed, f"couldn't start Tor ({e})")
            return
        TOR["proc"] = proc
        last = ""
        for line in proc.stdout:
            m = re.search(r"Bootstrapped (\d+)%(?:[^:]*:\s*(.*))?", line)
            if m:
                pct = int(m.group(1))
                step = (m.group(2) or "").strip().rstrip(".")
                say(pct / 100 * 0.92, f"🧅 Connecting to Tor… {pct}%" + (f"  ({step})" if step and pct < 100 else ""))
                if m.group(1) == "100":
                    break
            last = line.strip()
        else:
            GLib.idle_add(self._tor_failed, "Tor stopped: " + last[-160:])
            return
        threading.Thread(target=lambda: [None for _ in proc.stdout], daemon=True).start()  # keep pipe drained
        say(0.96, "🧅 Connected — making sure it really goes through Tor…")
        try:
            ip = tor_check(TOR_OWN_PORT)
        except Exception as e:
            GLib.idle_add(self._tor_failed, f"Tor started but the check failed ({e})")
            return
        GLib.idle_add(self._tor_ready, TOR_OWN_PORT, ip)

    def _tor_ready(self, port, ip):
        if not self.tor_btn.get_active():     # switched off meanwhile
            return False
        TOR["port"], TOR["ip"] = port, ip
        BROWSER_DOMAINS.clear()               # site checks must be redone through Tor
        self.tor_btn.set_sensitive(True)
        self.cfg["tor"] = True
        save_config(self.cfg)
        who = {9150: "Tor Browser", 9050: "system Tor"}.get(port, "Tor")
        self.header.set_subtitle(f"🧅 Connected via {who} · exit IP {ip}")
        self._tor_btn_lit(True)
        self.tor_progress(1.0, f"✓ Connected to Tor via {who} (exit IP {ip}) — your searches are now private",
                          state="ok", hide_after=6)
        self.set_info("Live seeds are paused while using Tor (trackers can't be asked through Tor)")
        return False

    def _tor_failed(self, msg):
        self.tor_off(keep_pref=True)
        self.tor_progress(1.0, "✗ Couldn't connect to Tor — " + msg, state="fail", hide_after=12)
        return False

    def _tor_need_install(self):
        self.tor_off(keep_pref=True)
        self.tor_reveal.set_reveal_child(False)

        def ready():
            self.tor_btn.set_active(True)
        TorSetupWindow(self, ready).show_all()
        return False

    def tor_off(self, keep_pref=False):
        TOR["on"], TOR["port"], TOR["ip"] = False, None, None
        p = TOR.get("proc")
        if p and p.poll() is None:
            p.terminate()
        TOR["proc"] = None
        BROWSER_DOMAINS.clear()
        self._set_tor_btn(False)
        self._tor_btn_lit(False)
        self.tor_btn.set_sensitive(True)
        if not keep_pref:
            self.cfg["tor"] = False
            save_config(self.cfg)
            self.set_info("Tor off — searches use your normal connection")
            self.tor_reveal.set_reveal_child(False)
        self.header.set_subtitle(f"{len(self.site_rows)} sites")

    def tor_download_ok(self):
        """Downloads never go through Tor. Warn once per session before one starts."""
        if not TOR["on"] or self.warned_tor:
            return True
        dlg = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                                buttons=Gtk.ButtonsType.NONE, text="Downloads don't go through Tor")
        dlg.format_secondary_text(
            "Tor only hides your searches. Downloading or streaming uses your normal connection, "
            "so your internet provider and everyone sharing the torrent can see your real IP address.\n\n"
            "Torrenting through Tor can't be done safely and slows Tor down for people who rely on it, "
            "so this app doesn't do it. Use a VPN if you need downloads hidden.")
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Continue anyway", Gtk.ResponseType.OK)
        resp = dlg.run()
        dlg.destroy()
        if resp == Gtk.ResponseType.OK:
            self.warned_tor = True
            return True
        return False

    def open_downloads(self):
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        try:
            Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(DOWNLOAD_DIR, None), None)
        except GLib.Error:
            self.set_info("Couldn't open " + DOWNLOAD_DIR)

    def clear_cache(self):
        total = files = 0
        for dirpath, _dirs, names in os.walk(DOWNLOAD_DIR):
            for n in names:
                try:
                    total += os.path.getsize(os.path.join(dirpath, n))
                    files += 1
                except OSError:
                    pass
        if not files:
            self.set_info("The downloads folder is already empty")
            return
        msg = f"This permanently deletes {files} file(s) ({format_size(total)}) in\n{DOWNLOAD_DIR}"
        if self.play_windows:
            msg += "\n\nAny downloads or streams that are running will be stopped."
        dlg = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                                buttons=Gtk.ButtonsType.NONE, text="Clear all downloads?")
        dlg.format_secondary_text(msg)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Delete everything", Gtk.ResponseType.OK).get_style_context().add_class("destructive-action")
        resp = dlg.run()
        dlg.destroy()
        if resp != Gtk.ResponseType.OK:
            return
        wait = 0
        for w in list(self.play_windows):
            w.destroy()
            wait = 2500  # give the engines a moment to let go of their files
        self.set_info("Clearing downloads…")
        GLib.timeout_add(wait or 1, self._do_clear)

    def _do_clear(self):
        def work():
            failed = 0
            for name in os.listdir(DOWNLOAD_DIR):
                path = os.path.join(DOWNLOAD_DIR, name)
                try:
                    if os.path.isdir(path) and not os.path.islink(path):
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                except OSError:
                    failed += 1
            GLib.idle_add(self.set_info, "Downloads cleared" if not failed
                          else f"Cleared, but {failed} item(s) couldn't be deleted")
        threading.Thread(target=work, daemon=True).start()
        return False

    def play_selected(self):
        items = self.selected()
        if not items:
            self.set_info("Select a result first")
            return
        if not self.tor_download_ok():
            return
        r = items[0]
        if not engine_ready():
            SetupWindow(self, lambda: self.play_result(r)).show_all()
            return
        self.play_result(r)

    def play_result(self, r):
        self.set_info("Getting link…")

        def work():
            try:
                link = r.get_magnet() or r.torrent_url
            except Exception:
                link = r.torrent_url
            GLib.idle_add(self._open_player, r, link)
        threading.Thread(target=work, daemon=True).start()

    def _open_player(self, r, link):
        if not link:
            self.set_info("Couldn't get a link for that result")
        else:
            self.set_info("")
            w = PlayWindow(self, r, link)
            self.play_windows.add(w)
            w.connect("destroy", lambda win: self.play_windows.discard(win))
            w.show_all()
        return False

    def on_quit(self, *a):
        tp = TOR.get("proc")
        if tp and tp.poll() is None:
            tp.terminate()
        p = CURRENT_HELPER.get("proc")
        if p:
            try:
                p.kill()
            except OSError:
                pass
        Gtk.main_quit()


def integrate_desktop():
    """Installs a .desktop file + icon so the dock and app grid show the proper icon."""
    appimage = os.environ.get("APPIMAGE")
    try:
        icon_dir = os.path.expanduser("~/.local/share/icons/hicolor/scalable/apps")
        os.makedirs(icon_dir, exist_ok=True)
        icon_dst = os.path.join(icon_dir, APP_ID + ".svg")
        with open(os.path.join(HERE, "icon.svg"), "rb") as f:
            icon = f.read()
        if not os.path.exists(icon_dst) or open(icon_dst, "rb").read() != icon:
            with open(icon_dst, "wb") as f:
                f.write(icon)
            subprocess.run(["gtk-update-icon-cache", "-q", "-t", "-f",
                            os.path.expanduser("~/.local/share/icons/hicolor")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not appimage:
            return
        app_dir = os.path.expanduser("~/.local/share/applications")
        os.makedirs(app_dir, exist_ok=True)
        desk = os.path.join(app_dir, APP_ID + ".desktop")
        # If another launcher (e.g. Gear Lever) already starts this AppImage, hide ours
        # from the app grid so there aren't two - it's still used for the dock icon.
        hidden = False
        for n in os.listdir(app_dir):
            if n.endswith(".desktop") and n != APP_ID + ".desktop":
                try:
                    if os.path.basename(appimage) in open(os.path.join(app_dir, n), errors="replace").read():
                        hidden = True
                        break
                except OSError:
                    pass
        content = ("[Desktop Entry]\nType=Application\nName=Multi Torrent Search\n"
                   "Comment=Search many torrent sites at once\n"
                   f'Exec="{appimage}"\nIcon={APP_ID}\nStartupWMClass={APP_ID}\n'
                   "Categories=Network;FileTransfer;\nTerminal=false\n"
                   + ("NoDisplay=true\n" if hidden else ""))
        old = open(desk).read() if os.path.exists(desk) else ""
        if old != content:
            with open(desk, "w") as f:
                f.write(content)
            subprocess.run(["update-desktop-database", "-q", app_dir],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def main():
    integrate_desktop()
    Gtk.Window.set_default_icon_name(APP_ID)
    win = App()
    win.show_all()
    Gtk.main()
    os._exit(0)  # don't wait for slow sites still loading


if __name__ == "__main__":
    main()
