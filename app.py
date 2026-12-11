#!/usr/bin/env python3
"""Tech News Aggregator: a single-file, dependency-free news reader.

Collects articles from the RSS/Atom feeds (and optional NewsAPI queries) listed
in config.json, removes duplicate stories, and serves a small web UI.

Run:  python app.py           then open http://127.0.0.1:8000
"""

import gzip
import html
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
USER_AGENT = "TechNewsAggregator/1.0 (+personal RSS reader)"
MAX_FEED_BYTES = 8 * 1024 * 1024
SUMMARY_CHARS = 300

# Files the web server (and the static build) may serve: url -> (file in static/, content type)
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
}

log = logging.getLogger("news")


# --------------------------------------------------------------------------- config

def load_config():
    path = os.environ.get("NEWS_CONFIG", os.path.join(BASE_DIR, "config.json"))
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    s = cfg.setdefault("settings", {})
    s.setdefault("host", "127.0.0.1")
    s.setdefault("port", 8000)
    s.setdefault("refresh_minutes", 30)
    s.setdefault("max_age_days", 7)
    s.setdefault("max_items_per_source", 40)
    s.setdefault("request_timeout_seconds", 15)
    s.setdefault("fetch_workers", 8)
    s.setdefault("rate_limit_backoff_minutes", 60)
    s.setdefault("cache_file", "data/cache.json")
    # Environment variables override the file.
    if os.environ.get("NEWS_HOST"):
        s["host"] = os.environ["NEWS_HOST"]
    if os.environ.get("NEWS_PORT"):
        s["port"] = int(os.environ["NEWS_PORT"])
    if os.environ.get("NEWS_REFRESH_MINUTES"):
        s["refresh_minutes"] = float(os.environ["NEWS_REFRESH_MINUTES"])
    if not os.path.isabs(s["cache_file"]):
        s["cache_file"] = os.path.join(BASE_DIR, s["cache_file"])
    if not cfg.get("topics"):
        raise SystemExit("config.json has no topics defined")
    return cfg


# --------------------------------------------------------------------------- helpers

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
SAFE_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}


def clean_text(raw, limit=None):
    """Strip HTML tags/entities and collapse whitespace."""
    if not raw:
        return ""
    text = html.unescape(TAG_RE.sub(" ", raw))
    text = html.unescape(text)  # some feeds double-escape
    text = TAG_RE.sub(" ", text)
    text = WS_RE.sub(" ", text).strip()
    if limit and len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0]
        text = cut.rstrip(",;:.-") + "…"
    return text


def parse_date(value):
    if not value:
        return None
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)  # RFC 822 (RSS)
    except (TypeError, ValueError, IndexError):
        dt = None
    if dt is None:
        try:
            iso = value.replace("Z", "+00:00")
            if re.match(r".*[+-]\d{4}$", iso):  # +0000 -> +00:00
                iso = iso[:-2] + ":" + iso[-2:]
            dt = datetime.fromisoformat(iso)  # ISO 8601 (Atom)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


TRACKING_PARAMS = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|source$|rss$|cmpid)", re.I)


def canonical_url(url):
    try:
        p = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    query = urllib.parse.urlencode(
        [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not TRACKING_PARAMS.match(k)]
    )
    path = p.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(("", host, path, query, ""))


STOP_WORDS = {"a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with",
              "is", "are", "as", "at", "by", "from", "its", "it", "this", "that", "new"}


def title_tokens(title, source_name=""):
    t = title.lower()
    # Google News and others append " - Publisher" to titles.
    t = re.sub(r"\s+[-|–—]\s+[^-|–—]{2,40}$", "", t)
    words = re.findall(r"[a-z0-9]+", t)
    return frozenset(w for w in words if w not in STOP_WORDS)


def is_http_url(url):
    return isinstance(url, str) and url.lower().startswith(("http://", "https://"))


# --------------------------------------------------------------------------- fetching

class RateLimited(Exception):
    def __init__(self, retry_after=None):
        super().__init__("rate limited (HTTP 429)")
        self.retry_after = retry_after


def http_get(url, timeout, headers=None):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, application/json;q=0.9, */*;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        **(headers or {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_FEED_BYTES + 1)
            encoding = (resp.headers.get("Content-Encoding") or "").lower()
    except urllib.error.HTTPError as e:
        if e.code == 429 or (e.code == 503 and e.headers.get("Retry-After")):
            ra = e.headers.get("Retry-After")
            raise RateLimited(int(ra) if ra and ra.isdigit() else None)
        raise
    if len(data) > MAX_FEED_BYTES:
        raise ValueError("feed too large")
    if encoding == "gzip" or data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    elif encoding == "deflate":
        data = zlib.decompress(data)
    return data


def local(tag):
    """'{namespace}name' -> 'name'"""
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def parse_xml(data):
    text = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        # Many feeds use HTML entities (&nbsp;, &rsquo;...) that XML doesn't know.
        s = text.decode("utf-8", errors="replace")
        s = re.sub(r"^<\?xml[^>]*\?>", "", s)
        s = re.sub(r"&([a-zA-Z][a-zA-Z0-9]*);",
                   lambda m: m.group(0) if m.group(1) in SAFE_ENTITIES else html.unescape(m.group(0)), s)
        s = re.sub(r"&(?!#?[a-zA-Z0-9]+;)", "&amp;", s)  # bare ampersands
        return ET.fromstring(s)


def parse_feed(data):
    """Parse RSS 2.0, RSS 1.0/RDF or Atom into a list of raw item dicts."""
    root = parse_xml(data)
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        f = {"title": "", "link": "", "summary": "", "date": None}
        content = ""
        for child in el:
            name = local(child.tag)
            text = (child.text or "").strip()
            if name == "title":
                f["title"] = clean_text("".join(child.itertext()))
            elif name == "link":
                href = child.get("href")
                rel = child.get("rel", "alternate")
                if href and rel == "alternate" and not f["link"]:
                    f["link"] = href.strip()
                elif text and not f["link"]:
                    f["link"] = text
            elif name == "guid" and not f["link"] and child.get("isPermaLink", "true") != "false" and is_http_url(text):
                f["link"] = text
            elif name in ("description", "summary") and not f["summary"]:
                f["summary"] = "".join(child.itertext())
            elif name in ("encoded", "content") and not content:
                content = "".join(child.itertext())
            elif name in ("pubdate", "published", "date", "issued") and not f["date"]:
                f["date"] = parse_date(text)
            elif name in ("updated", "modified") and not f["date"]:
                f["date"] = parse_date(text)
            elif name == "source" and text:
                f["source_override"] = clean_text(text)  # e.g. publisher in Google News
        if not f["summary"]:
            f["summary"] = content
        f["summary"] = clean_text(f["summary"], SUMMARY_CHARS)
        if f["title"] and is_http_url(f["link"]):
            items.append(f)
    return items


def fetch_newsapi(source, timeout):
    key = os.environ.get(source.get("api_key_env", "NEWSAPI_KEY"), "").strip()
    if not key:
        return None  # not configured -> skipped
    params = urllib.parse.urlencode({
        "q": source["query"], "language": source.get("language", "en"),
        "sortBy": "publishedAt", "pageSize": 50,
    })
    data = http_get("https://newsapi.org/v2/everything?" + params, timeout, {"X-Api-Key": key})
    payload = json.loads(data.decode("utf-8"))
    if payload.get("status") != "ok":
        if payload.get("code") == "rateLimited":
            raise RateLimited()
        raise ValueError(payload.get("message", "NewsAPI error"))
    items = []
    for a in payload.get("articles", []):
        if not a.get("title") or a.get("title") == "[Removed]" or not is_http_url(a.get("url")):
            continue
        items.append({
            "title": clean_text(a["title"]),
            "link": a["url"],
            "summary": clean_text(a.get("description") or "", SUMMARY_CHARS),
            "date": parse_date(a.get("publishedAt")),
            "source_override": (a.get("source") or {}).get("name"),
        })
    return items


# --------------------------------------------------------------------------- store

class NewsStore:
    def __init__(self, cfg):
        self.cfg = cfg
        self.settings = cfg["settings"]
        self.lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.articles = []          # deduplicated, newest first
        self.source_status = {}     # key -> dict
        self.backoff_until = {}     # key -> epoch seconds
        self.last_refresh = None
        self.refreshing = False
        self._load_cache()

    # ---- persistence so a restart shows news immediately
    def _load_cache(self):
        path = self.settings["cache_file"]
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.articles = data.get("articles", [])
            self.last_refresh = data.get("last_refresh")
            log.info("Loaded %d cached articles", len(self.articles))
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            log.warning("Ignoring unreadable cache: %s", e)

    def _save_cache(self):
        path = self.settings["cache_file"]
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"last_refresh": self.last_refresh, "articles": self.articles}, f)
            os.replace(tmp, path)
        except OSError as e:
            log.warning("Could not write cache: %s", e)

    # ---- fetching
    def _jobs(self):
        for topic_id, topic in self.cfg["topics"].items():
            for src in topic.get("sources", []):
                if src.get("enabled", True) is False:
                    continue
                yield topic_id, src

    def _fetch_one(self, topic_id, src):
        key = f"{topic_id}:{src['name']}"
        status = {"topic": topic_id, "name": src["name"], "ok": False, "count": 0,
                  "message": "", "checked": now_iso()}
        if time.time() < self.backoff_until.get(key, 0):
            until = datetime.fromtimestamp(self.backoff_until[key], timezone.utc)
            status["message"] = f"rate-limited; retrying after {until:%H:%M} UTC"
            return key, status, []
        timeout = self.settings["request_timeout_seconds"]
        try:
            if src.get("type") == "newsapi":
                raw = fetch_newsapi(src, timeout)
                if raw is None:
                    status["message"] = f"skipped: set {src.get('api_key_env', 'NEWSAPI_KEY')} to enable"
                    status["skipped"] = True
                    return key, status, []
            else:
                raw = parse_feed(http_get(src["url"], timeout))
        except RateLimited as e:
            wait = e.retry_after or self.settings["rate_limit_backoff_minutes"] * 60
            self.backoff_until[key] = time.time() + wait
            status["message"] = "rate-limited (HTTP 429); backing off"
            log.warning("%s: rate limited", key)
            return key, status, []
        except Exception as e:  # any failure stays contained to this source
            msg = getattr(e, "reason", None) or e
            status["message"] = f"{type(e).__name__}: {msg}"[:200]
            log.warning("%s: %s", key, status["message"])
            return key, status, []

        keywords = [k.lower() for k in src.get("keywords", [])]
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.settings["max_age_days"])
        out = []
        for it in raw:
            if keywords:
                hay = (it["title"] + " " + it["summary"]).lower()
                if not any(k in hay for k in keywords):
                    continue
            dt = it["date"]
            if dt and dt < cutoff:
                continue
            if dt and dt > datetime.now(timezone.utc) + timedelta(hours=2):
                dt = datetime.now(timezone.utc)  # clamp bogus future dates
            out.append({
                "title": it["title"],
                "url": it["link"],
                "summary": it["summary"],
                "source": it.get("source_override") or src["name"],
                "published": (dt or datetime.now(timezone.utc)).isoformat(),
                "date_known": dt is not None,
                "topics": [topic_id],
            })
            if len(out) >= self.settings["max_items_per_source"]:
                break
        status.update(ok=True, count=len(out), message="ok")
        return key, status, out

    def refresh(self):
        if not self.refresh_lock.acquire(blocking=False):
            return False  # already running
        self.refreshing = True
        try:
            started = time.time()
            jobs = list(self._jobs())
            collected, statuses = [], {}
            with ThreadPoolExecutor(max_workers=self.settings["fetch_workers"]) as pool:
                for key, status, items in pool.map(lambda j: self._fetch_one(*j), jobs):
                    statuses[key] = status
                    collected.extend(items)

            fresh_ok = any(s["ok"] for s in statuses.values())
            with self.lock:
                # Keep previously collected articles if a source failed this round.
                cutoff = (datetime.now(timezone.utc) - timedelta(days=self.settings["max_age_days"])).isoformat()
                previous = [a for a in self.articles if a["published"] >= cutoff]
                self.articles = deduplicate(collected + previous)
                self.source_status = statuses
                if fresh_ok or not self.last_refresh:
                    self.last_refresh = now_iso()
                self._save_cache()
            ok = sum(1 for s in statuses.values() if s["ok"])
            log.info("Refresh done in %.1fs: %d/%d sources ok, %d articles",
                     time.time() - started, ok, len(statuses), len(self.articles))
            return True
        finally:
            self.refreshing = False
            self.refresh_lock.release()

    def refresh_async(self):
        self.refreshing = True  # so the UI sees it immediately
        threading.Thread(target=self.refresh, daemon=True).start()

    def scheduler(self):
        interval = max(1.0, float(self.settings["refresh_minutes"])) * 60
        while True:
            try:
                self.refresh()
            except Exception:  # never let the scheduler die
                log.exception("Refresh failed")
            time.sleep(interval)

    # ---- snapshot served to the page (live server) or written to data.json (static site)
    def snapshot(self, live=True):
        with self.lock:
            counts = {"all": len(self.articles)}
            for t in self.cfg["topics"]:
                counts[t] = sum(1 for a in self.articles if t in a["topics"])
            return {
                "live": live,
                "generated": now_iso(),
                "last_refresh": self.last_refresh,
                "refreshing": self.refreshing,
                "refresh_minutes": self.settings["refresh_minutes"],
                "topics": [{"id": t, "label": v.get("label", t), "short": v.get("short") or v.get("label", t)}
                           for t, v in self.cfg["topics"].items()],
                "counts": counts,
                "sources": sorted(self.source_status.values(), key=lambda s: (s["topic"], s["name"])),
                "articles": list(self.articles),
            }


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def deduplicate(articles):
    """Merge the same story reported by several sources (or in several topics).

    Two articles are duplicates if their canonical URLs match, or their titles
    share >= 75% of significant words (Jaccard similarity).
    The earliest-published copy is kept; other sources are listed under "also".
    """
    articles = sorted(articles, key=lambda a: a["published"])  # oldest first = original
    kept, by_url, by_title = [], {}, {}
    for a in articles:
        cu = canonical_url(a["url"])
        toks = title_tokens(a["title"])
        match = by_url.get(cu) or by_title.get(toks)
        if match is None and len(toks) >= 4:
            for k in kept:
                kt = k["_toks"]
                if len(kt) < 4 or abs(len(kt) - len(toks)) > max(len(kt), len(toks)) * 0.5:
                    continue
                if len(toks & kt) / len(toks | kt) >= 0.75:
                    match = k
                    break
        if match is not None:
            for t in a["topics"]:
                if t not in match["topics"]:
                    match["topics"].append(t)
            names = {match["source"]} | {s["source"] for s in match["also"]}
            if a["source"] not in names:
                match["also"].append({"source": a["source"], "url": a["url"]})
            for s in a.get("also", []):
                if s["source"] not in names:
                    match["also"].append(s)
            if not match["date_known"] and a.get("date_known"):
                match["published"], match["date_known"] = a["published"], True
            continue
        a = dict(a, topics=list(a["topics"]), also=list(a.get("also", [])), _toks=toks)
        kept.append(a)
        by_url[cu] = a
        by_title.setdefault(toks, a)
    for a in kept:
        a.pop("_toks", None)
    kept.sort(key=lambda a: a["published"], reverse=True)
    return kept


# --------------------------------------------------------------------------- web server

def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TechNews/1.0"

        def log_message(self, fmt, *args):  # keep the console quiet
            log.debug("%s - %s", self.address_string(), fmt % args)

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/data.json":
                self._json(store.snapshot(live=True))
            elif path in STATIC_FILES:
                name, ctype = STATIC_FILES[path]
                with open(os.path.join(STATIC_DIR, name), "rb") as f:
                    self._send(200, f.read(), ctype)
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            if urllib.parse.urlsplit(self.path).path == "/api/refresh":
                store.refresh_async()
                self._json({"started": True})
            else:
                self._json({"error": "not found"}, 404)

    return Handler


def build_static(cfg, outdir, seed=None):
    """Fetch everything once and write a static site (index.html + data.json) to outdir.

    Used by the GitHub Actions workflow to publish on GitHub Pages. `seed` is the
    previously published data.json, so articles from a source that is briefly down
    are kept.
    """
    import shutil
    os.makedirs(outdir, exist_ok=True)
    cfg["settings"]["cache_file"] = os.path.abspath(seed) if seed else os.path.join(os.path.abspath(outdir), "data.json")
    store = NewsStore(cfg)
    store.refresh()
    for name, _ in set(STATIC_FILES.values()):
        shutil.copyfile(os.path.join(STATIC_DIR, name), os.path.join(outdir, name))
    with open(os.path.join(outdir, "data.json"), "w", encoding="utf-8") as f:
        json.dump(store.snapshot(live=False), f, separators=(",", ":"))
    open(os.path.join(outdir, ".nojekyll"), "w").close()
    log.info("Static site written to %s (%d articles)", outdir, len(store.articles))


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Tech News aggregator")
    ap.add_argument("--build", metavar="DIR", help="fetch once and write a static site to DIR, then exit")
    ap.add_argument("--seed", metavar="FILE", help="with --build: previous data.json to keep older articles")
    args = ap.parse_args()
    logging.basicConfig(level=os.environ.get("NEWS_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_config()
    if args.build:
        build_static(cfg, args.build, args.seed)
        return
    s = cfg["settings"]
    store = NewsStore(cfg)
    threading.Thread(target=store.scheduler, daemon=True).start()
    server = ThreadingHTTPServer((s["host"], int(s["port"])), make_handler(store))
    log.info("Tech News running at http://%s:%s  (refresh every %s min, Ctrl+C to stop)",
             "localhost" if s["host"] in ("127.0.0.1", "0.0.0.0") else s["host"], s["port"], s["refresh_minutes"])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopping")
        server.server_close()


if __name__ == "__main__":
    main()
