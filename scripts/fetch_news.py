#!/usr/bin/env python3
"""Fetch RSS/Atom feeds, sort stories into beats, and write site/data/news.json.

Usage:
  python scripts/fetch_news.py --config feeds.yaml --previous prev.json --out site/data/news.json

--previous is the last published news.json (the workflow downloads it from the live
site), so older stories stay in the archive after they drop off the feeds.
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import html
import json
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

import feedparser
import yaml

USER_AGENT = "metax-news/1.0 (+https://github.com/; RSS reader)"
socket.setdefaulttimeout(20)  # feedparser has no timeout of its own
BEATS = ["rtl", "embedded", "fpga", "industry", "defense"]
TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|source$)")


# ---------- helpers ----------

def clean_text(raw: str, limit: int = 320) -> str:
    """Strip HTML and boilerplate from a feed description and cut it to a teaser."""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"(The post .*? appeared first on .*?\.?$)", "", text).strip()
    text = re.sub(r"(Continue reading|Read more|\[…\]|\[\.\.\.\])\s*.*$", "", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return text


def norm_url(url: str) -> str:
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query) if not TRACKING.match(k)]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower().removeprefix("www."), path, urlencode(query), ""))


def title_key(title: str) -> frozenset:
    words = re.findall(r"[a-z0-9]+", title.lower())
    stop = {"the", "a", "an", "and", "or", "of", "to", "in", "for", "on", "with", "its", "at", "by", "from", "new", "is"}
    return frozenset(w for w in words if w not in stop and len(w) > 1)


def similar(a: frozenset, b: frozenset) -> bool:
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= 0.7


def strip_google_suffix(title: str, source: str, via_google: bool = False) -> tuple[str, str]:
    """Google News titles end with ' - Outlet'. Move the outlet into source."""
    m = re.match(r"^(.*) - ([^-]{2,60})$", title)
    if m and (via_google or source.startswith("Google News")):
        return m.group(1).strip(), m.group(2).strip()
    return title, source


def compile_terms(terms: list[str]) -> list[tuple[str, re.Pattern]]:
    out = []
    for t in terms:
        esc = re.escape(t).replace(r"\ ", r"[\s-]+")
        out.append((t, re.compile(rf"(?<![A-Za-z0-9]){esc}(?:s|es)?(?![A-Za-z0-9])", re.I)))
    return out


# ---------- classification ----------

class Classifier:
    def __init__(self, cfg: dict):
        self.beats = {b: compile_terms(cfg["beats"].get(b, [])) for b in BEATS}
        self.weak = compile_terms(cfg.get("defense_weak", []))
        self.title_only = {t.lower() for t in cfg.get("title_only", [])}

    def _hits(self, terms, title: str, body: str):
        score, matched = 0, []
        for term, rx in terms:
            in_title = bool(rx.search(title))
            in_body = term.lower() not in self.title_only and bool(rx.search(body))
            if in_title or in_body:
                score += 2 if in_title else 1
                matched.append(term)
        return score, matched

    def classify(self, title: str, body: str, default_beat: str | None):
        scores, matched = {}, {}
        for b in BEATS:
            scores[b], matched[b] = self._hits(self.beats[b], title, body)
        weak_score, weak_terms = self._hits(self.weak, title, body)

        strong = len(matched["defense"])
        tech = {b: s for b, s in scores.items() if b != "defense"}
        best_tech = max(tech, key=lambda b: tech[b])
        # Defense-relevant when: two strong terms; or one strong term in the title or next to
        # a weak hint; or, for a story that is already about chips, three weak hints.
        defense_relevant = (
            strong >= 2
            or (strong == 1 and (scores["defense"] >= 2 or weak_score > 0))
            or (strong == 0 and len(weak_terms) >= 3 and tech[best_tech] > 0)
        )

        # Defense only takes the beat when it clearly outscores the technical beats; otherwise
        # the story keeps its technical beat and is flagged for the defense lens.
        if defense_relevant and scores["defense"] >= tech[best_tech] + 2:
            beat = "defense"
        elif tech[best_tech] > 0:
            beat = best_tech
        else:
            beat = default_beat if default_beat in BEATS else None
        if beat == "defense":
            defense_relevant = True

        total = sum(scores.values())
        tags = []
        for b in ([beat] if beat else []) + BEATS:
            for t in matched.get(b, []):
                if t not in tags:
                    tags.append(t)
        if defense_relevant:
            for t in weak_terms:
                if t not in tags:
                    tags.append(t)
        return beat, defense_relevant, tags[:5], total, matched["defense"] + (weak_terms if defense_relevant else [])


# ---------- fetching ----------

IMG_RX = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)


def entry_image(e) -> str:
    """Best-effort story image: media:content, media:thumbnail, enclosure, or first <img>."""
    cands = []
    for m in e.get("media_content", []) or []:
        if (m.get("medium") in (None, "image") or str(m.get("type", "")).startswith("image")) and m.get("url"):
            cands.append(m["url"])
    for m in e.get("media_thumbnail", []) or []:
        if m.get("url"):
            cands.append(m["url"])
    for l in e.get("links", []) or []:
        if l.get("rel") == "enclosure" and str(l.get("type", "")).startswith("image") and l.get("href"):
            cands.append(l["href"])
    for field in ("summary", "description"):
        m = IMG_RX.search(e.get(field) or "")
        if m:
            cands.append(m.group(1))
    for c in e.get("content", []) or []:
        m = IMG_RX.search(c.get("value") or "")
        if m:
            cands.append(m.group(1))
    for url in cands:
        url = html.unescape(url.strip())
        if url.startswith("https://") and not re.search(r"(pixel|feedburner|gravatar|1x1|spacer|emoji)", url, re.I):
            return url[:500]
    return ""


META_RX = re.compile(r"<meta\b[^>]*>", re.I)
ATTR_RX = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
OG_KEYS = ("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src")


def parse_og_image(page: str, base: str) -> str:
    """Return the page's social preview image (og:image, then twitter:image) as an https URL, or ''."""
    found = {}
    for tag in META_RX.findall(page[:300_000]):
        attrs = {k.lower(): (a if a else b) for k, a, b in ATTR_RX.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key in OG_KEYS and attrs.get("content") and key not in found:
            found[key] = attrs["content"]
    for key in OG_KEYS:
        if key not in found:
            continue
        url = urljoin(base, html.unescape(found[key].strip()))
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        if url.startswith("https://") and not re.search(r"(logo|favicon|placeholder)[^/]*\.(png|svg|jpe?g|webp)$", url, re.I):
            return url[:500]
    return ""


def fetch_og_image(url: str) -> str:
    if "news.google.com" in url:
        return ""  # Google News links are redirects that need JavaScript; use generated art
    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) metax-news/1.0", "Accept": "text/html"})
        with urlopen(req, timeout=8) as r:
            if "html" not in (r.headers.get("Content-Type") or ""):
                return ""
            page = r.read(300_000).decode("utf-8", "ignore")
            return parse_og_image(page, r.geturl())
    except Exception:
        return ""


def fill_images(items: list, limit: int = 60) -> int:
    """Look up preview images for stories that have none yet, once per story."""
    todo = [i for i in items if not i.get("image") and not i.get("img_tried")][:limit]
    if not todo:
        return 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        found = list(pool.map(lambda i: fetch_og_image(i["url"]), todo))
    for item, img in zip(todo, found):
        item["img_tried"] = True
        if img:
            item["image"] = img
    return sum(1 for f in found if f)


def entry_time(e) -> float | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = e.get(key)
        if t:
            return calendar.timegm(t)
    return None


def fetch_feed(feed: dict) -> tuple[dict, list]:
    started = time.time()
    status = {"name": feed["name"], "url": feed["url"], "ok": False, "items": 0, "error": ""}
    try:
        # feedparser accepts URLs, file paths and raw XML strings, which keeps the tests offline.
        parsed = feedparser.parse(feed["url"], agent=USER_AGENT, request_headers={"Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5"})
        http_status = getattr(parsed, "status", 200)
        if http_status and http_status >= 400:
            status["error"] = f"HTTP {http_status}"
            return status, []
        if parsed.bozo and not parsed.entries:
            status["error"] = f"parse error: {type(parsed.bozo_exception).__name__}"
            return status, []
        status["ok"] = True
        status["items"] = len(parsed.entries)
        return status, parsed.entries
    except Exception as exc:  # network errors, timeouts
        status["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return status, []
    finally:
        status["seconds"] = round(time.time() - started, 1)


def build_items(cfg: dict, now: float) -> tuple[list, list]:
    clf = Classifier(cfg)
    feeds = cfg["feeds"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch_feed, feeds))

    items, statuses = [], []
    for feed, (status, entries) in zip(feeds, results):
        kept = 0
        for e in entries[:60]:
            link = (e.get("link") or "").strip()
            title = clean_text(e.get("title") or "", 220)
            if not link.startswith("https://") or not title:
                continue
            title, source = strip_google_suffix(title, feed["name"], feed.get("via_google", False))
            body = clean_text(e.get("summary") or e.get("description") or "", 2000)
            beat, defense, tags, score, dterms = clf.classify(title, body, feed.get("beat"))
            teaser = clean_text(body, 320)
            tk = title_key(title)
            if tk and len(title_key(teaser) - tk - title_key(source)) <= 2:
                teaser = ""  # e.g. Google News: description is just "<headline> <outlet>"
            if beat is None or (not feed.get("focus") and score == 0):
                continue  # off-topic item from a general feed
            ts = entry_time(e) or now
            if ts > now + 3600:
                ts = now  # clocks in the future: clamp
            items.append({
                "id": hashlib.sha1(norm_url(link).encode()).hexdigest()[:12],
                "title": title,
                "summary": teaser,
                "source": source,
                "url": link,
                "image": entry_image(e),
                "published": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "beat": beat,
                "defense": defense,
                "defense_terms": dterms[:4] if defense else [],
                "tags": tags,
                "score": score,
            })
            kept += 1
        status["kept"] = kept
        statuses.append(status)
    return items, statuses


def merge(new: list, previous: list, keep_days: int, max_items: int, now: float) -> list:
    """Combine fresh items with the archive, dropping duplicates by URL and near-identical titles."""
    cutoff = now - keep_days * 86400
    by_id, keys = {}, []
    # Newer data wins for the same URL, but keep the earliest "first_seen".
    for item in previous:
        if item.get("id") and item.get("url", "").startswith("https://"):
            by_id[item["id"]] = item
    for item in new:
        old = by_id.get(item["id"])
        item["first_seen"] = old.get("first_seen", item["published"]) if old else datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if old and not item.get("image") and old.get("image"):
            item["image"] = old["image"]
        if old and old.get("img_tried"):
            item["img_tried"] = True
        by_id[item["id"]] = item

    def ts(i):
        try:
            return datetime.strptime(i["published"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            return 0

    ordered = sorted(by_id.values(), key=lambda i: (ts(i), i.get("score", 0)), reverse=True)
    out = []
    for item in ordered:
        if ts(item) < cutoff:
            continue
        k = title_key(item["title"])
        if any(similar(k, other) for other in keys):
            continue  # same story from another outlet
        keys.append(k)
        out.append(item)
        if len(out) >= max_items:
            break
    return out


def load_previous(path: str | None) -> list:
    if not path:
        return []
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data.get("items", []) if isinstance(data, dict) else []
    except Exception as exc:
        print(f"warning: could not read previous data ({exc}); starting fresh", file=sys.stderr)
        return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="feeds.yaml")
    ap.add_argument("--previous", default=None)
    ap.add_argument("--out", default="site/data/news.json")
    ap.add_argument("--no-images", action="store_true", help="skip looking up preview images on article pages")
    args = ap.parse_args(argv)

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    now = time.time()
    fresh, statuses = build_items(cfg, now)
    previous = load_previous(args.previous)
    items = merge(fresh, previous, cfg.get("keep_days", 30), cfg.get("max_items", 600), now)
    found = 0 if args.no_images else fill_images(items, cfg.get("image_lookups_per_run", 60))

    out = {
        "generated": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "counts": {b: sum(1 for i in items if i["beat"] == b) for b in BEATS},
        "feeds": statuses,
        "items": items,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    ok = sum(1 for s in statuses if s["ok"])
    print(f"{len(fresh)} relevant items from {ok}/{len(statuses)} feeds; archive now {len(items)} stories; {found} new preview images")
    for s in statuses:
        if not s["ok"]:
            print(f"  feed failed: {s['name']} <{s['url']}> {s['error']}")
    # Fail the run only if every feed failed, so one bad source never blanks the site.
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
