"""Daily metadata refresh for Y Llyfr Du. No API key, audio or video downloads."""
from __future__ import annotations

import datetime as dt
import email.utils
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "disasters.json"
UTC = dt.timezone.utc
ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"
PODCASTS = {
    "coridor": ("Y Coridor Ansicrwydd", "https://www.bbc.co.uk/programmes/p07jh2vj",
                "https://podcasts.files.bbci.co.uk/p07jh2vj.rss"),
    "rest": ("The Rest Is Football", "https://www.therestisfootball.com/",
             "https://feeds.megaphone.fm/GLT8847082992"),
}
CHANNEL = "UCQ-YJstgVdAiCT52TiBWDbg"
GOSSIP_SOURCES = {"bbc.com", "bbc.co.uk", "skysports.com", "theguardian.com",
                  "espn.com", "goal.com", "football-italia.net", "kicker.de",
                  "reuters.com", "apnews.com", "theathletic.com", "nytimes.com"}
GOSSIP_TERMS = re.compile(r"\b(?:transfer\w*|rumou?r\w*|gossip|signing\w*|loan\w*)\b", re.I)
EXCLUDE = re.compile(r"\b(?:betting|bet builder|odds|predictions?|rugby|basketball|horse racing)\b", re.I)


def stamp():
    return dt.datetime.now(UTC).isoformat()


def fetch(url):
    """Fetch RSS/Atom metadata only. Existing news_feed.py imports this function."""
    if not url.startswith("https://"):
        raise ValueError("HTTPS feed required")
    req = urllib.request.Request(url, headers={
        "User-Agent": "Y-Llyfr-Du/1.0 (public RSS reader)",
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    })
    with urllib.request.urlopen(req, timeout=20) as response:
        data = response.read(8_000_001)
    if len(data) > 8_000_000:
        raise ValueError("Feed exceeds size limit")
    return data


def dated(value):
    try:
        try:
            d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            d = email.utils.parsedate_to_datetime(value)
        if not d.tzinfo:
            d = d.replace(tzinfo=UTC)
        d = d.astimezone(UTC)
        if d > dt.datetime.now(UTC) + dt.timedelta(days=1):
            return None
        return d.isoformat()
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def secure_url(url):
    url = (url or "").strip()
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme == "http" and p.hostname in {
            "www.bbc.co.uk", "open.live.bbc.co.uk", "www.therestisfootball.com",
            "traffic.megaphone.fm", "pdst.fm"
        }:
            url = "https://" + url[7:]
            p = urllib.parse.urlparse(url)
        return url if p.scheme == "https" and p.hostname and not p.username else ""
    except ValueError:
        return ""


def unique(rows, limit, key):
    result, seen = [], set()
    for row in sorted(rows, key=lambda x: dated(x.get("published", "")) or "", reverse=True):
        if not dated(row.get("published", "")):
            continue
        k = key(row)
        if k and k not in seen:
            seen.add(k)
            result.append(row)
            if len(result) >= limit:
                break
    return result


def podcast_items(key):
    name, site, url = PODCASTS[key]
    root = ET.fromstring(fetch(url))
    channel = root.find("channel")
    if channel is None:
        raise ValueError("No RSS channel")
    title = channel.findtext("title", "").lower()
    if name.lower() not in title:
        raise ValueError("Unexpected podcast channel")
    rows = []
    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        published = dated(item.findtext("pubDate") or "")
        link = secure_url(item.findtext("link")) or site
        enclosure = item.find("enclosure")
        audio = secure_url(enclosure.get("url")) if enclosure is not None else ""
        if title and published:
            row = dict(title=title, published=published, link=link)
            if audio:
                row["audio"] = audio
            rows.append(row)
    return unique(rows, 4, lambda x: x["title"].strip().casefold())


def video_items():
    root = ET.fromstring(fetch("https://www.youtube.com/feeds/videos.xml?channel_id=" + CHANNEL))
    rows = []
    for e in root.findall(ATOM+"entry"):
        vid = e.findtext(YT+"videoId", "")
        author = e.findtext(YT+"channelId", "")
        title = (e.findtext(ATOM+"title") or "").strip()
        published = dated(e.findtext(ATOM+"published") or "")
        if author == CHANNEL and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) and title and published:
            rows.append(dict(id=vid, title=title, published=published))
    return unique(rows, 6, lambda x: x["id"])


def gossip_items():
    q = '(football OR soccer) (transfer OR gossip OR rumours) when:14d'
    u = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        dict(q=q, hl="en-GB", gl="GB", ceid="GB:en"))
    root = ET.fromstring(fetch(u))
    rows = []
    for item in root.findall(".//item"):
        source = item.find("source")
        if source is None:
            continue
        host = urllib.parse.urlparse(source.get("url", "")).hostname or ""
        if not any(host == d or host.endswith("."+d) for d in GOSSIP_SOURCES):
            continue
        name = (source.text or "").strip()
        title = (item.findtext("title") or "").strip()
        if name and title.endswith(" - "+name):
            title = title[:-len(name)-3].strip()
        link = item.findtext("link") or ""
        published = dated(item.findtext("pubDate") or "")
        if not (name and title and published and link.startswith("https://news.google.com/")
                and GOSSIP_TERMS.search(title) and not EXCLUDE.search(title)):
            continue
        if dt.datetime.fromisoformat(published) < dt.datetime.now(UTC)-dt.timedelta(days=21):
            continue
        rows.append(dict(title=title, link=link, source=name, published=published))
    return unique(rows, 12, lambda x: re.sub(r"\W+", " ", x["title"].casefold()).strip())


def refresh_media(key, previous, loader):
    now = stamp()
    result = dict(previous)
    try:
        fresh = loader()
        if not fresh:
            raise ValueError("Feed yielded no qualifying items")
        old = previous.get("items", [])
        identity = (lambda x: x.get("id")) if key == "chrismd" else (lambda x: x["title"].strip().casefold())
        limit = {"coridor": 4, "rest": 4, "chrismd": 6, "gossip": 12}[key]
        result.update(items=unique(fresh + old, limit, identity), checked=now, ok=True)
        result.pop("error", None)
        print(f"{key}: {len(fresh)} feed items; latest {result['items'][0]['published']}", flush=True)
    except Exception as exc:
        result.update(checked=now, ok=False, error=str(exc)[:200])
        print(f"::warning::{key}: {type(exc).__name__}: {exc}; keeping previous items", flush=True)
    return result


def refresh_edition(old):
    # Import only here: the existing news_feed.py imports fetch from this module.
    from news_feed import refresh_news
    d = dict(old)
    media = dict(d.get("media", {}))
    for k in PODCASTS:
        media[k] = refresh_media(k, media.get(k, {}), lambda k=k: podcast_items(k))
    media["chrismd"] = refresh_media("chrismd", media.get("chrismd", {}), video_items)
    media["gossip"] = refresh_media("gossip", media.get("gossip", {}), gossip_items)
    d["media"] = media
    news_ok = False
    try:
        old_news = d.get("news", {})
        candidate = refresh_news(old_news)
        statuses = candidate.get("sources", [])
        news_ok = any(x.get("ok") for x in statuses)
        if news_ok:
            # Keep dated previous headlines on days with little new coverage.
            combined = candidate["items"] + old_news.get("items", [])
            rows = []
            for team in range(6):
                for cat in ("medical", "bad", "general"):
                    valid = [x for x in combined if x.get("team")==team and x.get("category")==cat
                             and dated(x.get("published", ""))
                             and dt.datetime.fromisoformat(dated(x["published"])) >= dt.datetime.now(UTC)-dt.timedelta(days=21)]
                    rows.extend(unique(valid, 4, lambda x: re.sub(r"\W+", " ", x["title"].casefold()).strip()))
            candidate["items"] = sorted(rows, key=lambda x: dated(x["published"]), reverse=True)
            d["news"] = candidate
        print("News:", [(x.get("team"),x.get("ok"),x.get("count")) for x in statuses], flush=True)
        for x in statuses:
            if not x.get("ok"):
                print(f"::warning::News team {x.get('team')}: {x.get('error','feed failed')}", flush=True)
    except Exception as exc:
        print(f"::warning::News: {exc}; keeping previous items", flush=True)
    if not news_ok and not any(v.get("ok") for v in media.values()):
        raise RuntimeError("All sources failed; existing edition left unchanged")
    d["checked"] = stamp()
    # Keep the football archive and daily selections unchanged; Wil stays removed.
    d.pop("wil", None)
    return d


def main():
    if OUTPUT.exists():
        old = json.loads(OUTPUT.read_text(encoding="utf-8"))
    else:
        # Recovery if the starter JSON was not uploaded: read actual seed from index.
        match = re.search(r"const initialEdition=(.*?)\s*;\s*disasterData=initialEdition;",
                          (ROOT/"index.html").read_text(encoding="utf-8"), re.S)
        if not match:
            raise RuntimeError("Cannot locate existing edition")
        old = json.loads(match.group(1))
    if not isinstance(old.get("clips"), list) or not old["clips"]:
        raise ValueError("Existing clip archive missing; refusing to overwrite")
    d = refresh_edition(old)
    assert d["clips"] == old["clips"]
    out = OUTPUT.with_suffix(".json.tmp")
    out.write_text(json.dumps(d, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    json.loads(out.read_text(encoding="utf-8"))
    out.replace(OUTPUT)


if __name__ == "__main__":
    main()
