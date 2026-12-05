"""Keep the podcast episodes on the site in sync with the YouTube "Podcasts" playlist.

data/episodes.json is the list of episodes. This script:

1. Reads the playlist's public RSS feed (no API key needed).
2. Adds every video that is not in data/episodes.json yet, with the next episode number.
3. Fills in any missing durations from the video's YouTube page.
4. Rewrites the generated blocks in podcasts.html and index.html from data/episodes.json.

It never removes an episode. To change a title or a description, edit data/episodes.json;
the next run rewrites the HTML from it.

Usage:
    python scripts/sync-podcasts.py                # fetch from YouTube, then render
    python scripts/sync-podcasts.py --render-only  # render the HTML from data/episodes.json only

Python 3.9+, standard library only.
"""

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "episodes.json"
PODCASTS_HTML = ROOT / "podcasts.html"
INDEX_HTML = ROOT / "index.html"

FEED_URL = "https://www.youtube.com/feeds/videos.xml?playlist_id={}"
WATCH_URL = "https://www.youtube.com/watch?v={}&hl=en"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}
# Dates show as the month in Pakistan time (UTC+5, no daylight saving).
PKT = dt.timezone(dt.timedelta(hours=5))
DESCRIPTION_MAX = 220
PLAY_PATH = '<polygon points="6,3 20,12 6,21"/>'


class FetchError(Exception):
    """The network or YouTube failed. Usually temporary."""


# ─── FETCH ──────────────────────────────────────────────


def fetch(url, attempts=3):
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
            )
            with urllib.request.urlopen(req, timeout=30) as res:
                return res.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            last = err
            if attempt < attempts - 1:
                time.sleep(5 * (attempt + 1))
    raise FetchError(f"{url}: {last}")


def read_feed(playlist_id):
    """Return the playlist's videos from its RSS feed (YouTube lists the newest 15)."""
    xml_text = fetch(FEED_URL.format(playlist_id))
    root = ET.fromstring(xml_text)  # A non-XML answer is a real failure: let it raise.
    videos = []
    for entry in root.findall("atom:entry", NS):
        video_id = entry.findtext("yt:videoId", default="", namespaces=NS).strip()
        title = entry.findtext("atom:title", default="", namespaces=NS).strip()
        published = entry.findtext("atom:published", default="", namespaces=NS).strip()
        description = entry.findtext("media:group/media:description", default="", namespaces=NS)
        if not video_id or not title or not published:
            continue
        videos.append(
            {
                "videoId": video_id,
                "title": title,
                "published": to_pkt_date(published),
                "description": first_sentence(description or ""),
            }
        )
    return videos


def read_watch_page(video_id):
    """Return (seconds, upcoming) from the video's page. seconds is None when not found."""
    page = fetch(WATCH_URL.format(video_id), attempts=2)
    upcoming = '"isUpcoming":true' in page
    match = re.search(r'"lengthSeconds":"(\d+)"', page)
    if match and int(match.group(1)) > 0:
        return int(match.group(1)), upcoming
    match = re.search(r'itemprop="duration" content="PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?"', page)
    if match and any(match.groups()):
        h, m, s = (int(g or 0) for g in match.groups())
        total = h * 3600 + m * 60 + s
        if total > 0:
            return total, upcoming
    return None, upcoming


# ─── TEXT HELPERS ───────────────────────────────────────


def to_pkt_date(iso):
    stamp = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return stamp.astimezone(PKT).date().isoformat()


ABBREVIATIONS = ("Dr", "Mr", "Mrs", "Ms", "Prof", "Sr", "Jr", "St", "vs", "e.g", "i.e", "U.S", "U.K")


def first_sentence(text):
    """First sentence of the first paragraph, cut at a word if it is very long."""
    paragraph = text.strip().split("\n", 1)[0].strip() if text.strip() else ""
    sentence = paragraph
    for match in re.finditer(r"[.!?](?=\s+[A-Z0-9\"'(])", paragraph):
        before = paragraph[: match.start()]
        if any(before.endswith(a) for a in ABBREVIATIONS):
            continue
        sentence = paragraph[: match.end()]
        break
    if len(sentence) > DESCRIPTION_MAX:
        sentence = sentence[: DESCRIPTION_MAX].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return sentence


def split_guest(title):
    """'Topic | Ft. Guest' -> ('Topic', 'Ft. Guest')."""
    match = re.match(r"^(.*?)\s*\|\s*ft\.?\s+(.+)$", title, re.IGNORECASE)
    if match:
        return match.group(1).strip(), "Ft. " + match.group(2).strip()
    return title.strip(), ""


def format_duration(seconds):
    if not seconds:
        return ""
    minutes = int(seconds) // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest}m" if rest else f"{hours}h"


def format_month(iso_date):
    return dt.date.fromisoformat(iso_date).strftime("%b %Y")


def esc(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def esc_attr(text):
    return esc(text).replace('"', "&quot;")


def thumb(video_id):
    return f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg"


def watch(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


# ─── RENDER ─────────────────────────────────────────────


def render_podcast_featured(ep):
    title = ep["title"]
    meta = [f"Episode {ep['number']}", format_duration(ep.get("seconds")), format_month(ep["published"])]
    meta_html = "\n".join(f"            <span>{esc(m)}</span>" for m in meta if m)
    desc = ep.get("description") or ""
    desc_html = f'          <p class="featured-episode__desc">{esc(desc)}</p>\n' if desc else ""
    return (
        '      <span class="featured-episode__label" data-reveal>Featured Episode</span>\n'
        f'      <a href="{watch(ep["videoId"])}" target="_blank" rel="noopener" class="featured-episode" data-reveal>\n'
        '        <div class="featured-episode__thumbnail">\n'
        f'          <img src="{thumb(ep["videoId"])}" alt="{esc_attr(title)}" loading="lazy">\n'
        '          <div class="podcast-spotlight__play-icon">\n'
        f'            <svg width="24" height="24" viewBox="0 0 24 24" fill="#000" stroke="none">{PLAY_PATH}</svg>\n'
        "          </div>\n"
        "        </div>\n"
        '        <div class="featured-episode__content">\n'
        f'          <h2 class="featured-episode__title">{esc(title)}</h2>\n'
        f"{desc_html}"
        '          <div class="featured-episode__meta">\n'
        f"{meta_html}\n"
        "          </div>\n"
        "        </div>\n"
        "      </a>\n"
    )


def render_home_featured(ep):
    topic, guest = split_guest(ep["title"])
    meta = [guest, format_month(ep["published"])]
    meta_html = "\n".join(f"              <span>{esc(m)}</span>" for m in meta if m)
    desc = ep.get("description") or ""
    desc_html = f'            <p class="podcast-spotlight__featured-desc">{esc(desc)}</p>\n' if desc else ""
    return (
        f'        <a href="{watch(ep["videoId"])}" target="_blank" rel="noopener" class="podcast-spotlight__featured" data-reveal>\n'
        '          <div class="podcast-spotlight__featured-thumbnail">\n'
        f'            <img src="{thumb(ep["videoId"])}" alt="{esc_attr(ep["title"])}" loading="lazy">\n'
        '            <div class="podcast-spotlight__play-icon">\n'
        f'              <svg width="22" height="22" viewBox="0 0 24 24" fill="#000" stroke="none">{PLAY_PATH}</svg>\n'
        "            </div>\n"
        "          </div>\n"
        '          <div class="podcast-spotlight__featured-content">\n'
        '            <span class="podcast-spotlight__featured-label">Featured Episode</span>\n'
        f'            <h3 class="podcast-spotlight__featured-title">{esc(topic)}</h3>\n'
        f"{desc_html}"
        '            <div class="podcast-spotlight__featured-meta">\n'
        f"{meta_html}\n"
        "            </div>\n"
        "          </div>\n"
        "        </a>\n"
    )


def render_grid(episodes):
    delays = ["", "delay-1", "delay-2"]
    cards = []
    for i, ep in enumerate(episodes):
        topic, guest = split_guest(ep["title"])
        delay = delays[i % 3]
        reveal = f' data-reveal="{delay}"' if delay else " data-reveal"
        guest_html = f'            <p class="episode-card__guest">{esc(guest)}</p>\n' if guest else ""
        meta = [format_duration(ep.get("seconds")), format_month(ep["published"])]
        meta_html = "\n".join(f"              <span>{esc(m)}</span>" for m in meta if m)
        cards.append(
            f'        <a href="{watch(ep["videoId"])}" target="_blank" rel="noopener" class="episode-card"{reveal}>\n'
            '          <div class="episode-card__thumbnail">\n'
            f'            <img src="{thumb(ep["videoId"])}" alt="{esc_attr(ep["title"])}" loading="lazy">\n'
            f'            <div class="episode-card__play"><svg viewBox="0 0 24 24" fill="#000" stroke="none">{PLAY_PATH}</svg></div>\n'
            "          </div>\n"
            '          <div class="episode-card__body">\n'
            f'            <span class="episode-card__number">EP {ep["number"]:02d}</span>\n'
            f'            <h3 class="episode-card__title">{esc(topic)}</h3>\n'
            f"{guest_html}"
            '            <div class="episode-card__meta">\n'
            f"{meta_html}\n"
            "            </div>\n"
            "          </div>\n"
            "        </a>\n"
        )
    return "\n".join(cards)


def replace_block(html, name, body, indent):
    """Replace the text between <!-- episodes:NAME ... --> and <!-- /episodes:NAME -->."""
    pattern = re.compile(
        r"(<!-- episodes:" + re.escape(name) + r"\b[^>]*-->\n)(.*?)([ \t]*<!-- /episodes:" + re.escape(name) + r" -->)",
        re.S,
    )
    if not pattern.search(html):
        raise SystemExit(f"Marker <!-- episodes:{name} --> not found. Was it removed from the HTML?")
    return pattern.sub(lambda m: m.group(1) + body + indent + m.group(3).lstrip(), html, count=1)


def set_episode_count(html, count):
    pattern = re.compile(r'data-count="\d+"(?=[^>]*data-episode-count)')
    if not pattern.search(html):
        raise SystemExit("The homepage stat with data-episode-count was not found.")
    return pattern.sub(f'data-count="{count}"', html, count=1)


def render(episodes):
    """Return {path: new_html} for every page whose generated blocks changed."""
    latest = episodes[0]
    changed = {}

    podcasts = PODCASTS_HTML.read_text(encoding="utf-8")
    new_podcasts = replace_block(podcasts, "featured", render_podcast_featured(latest), "      ")
    new_podcasts = replace_block(new_podcasts, "grid", "\n" + render_grid(episodes) + "\n", "        ")
    if new_podcasts != podcasts:
        changed[PODCASTS_HTML] = new_podcasts

    index = INDEX_HTML.read_text(encoding="utf-8")
    new_index = replace_block(index, "home-featured", render_home_featured(latest), "        ")
    new_index = set_episode_count(new_index, len(episodes))
    if new_index != index:
        changed[INDEX_HTML] = new_index

    return changed


# ─── SYNC ───────────────────────────────────────────────


def sync(data):
    """Add new playlist videos and fill missing durations. Returns a list of log lines."""
    log = []
    episodes = data["episodes"]
    known = {ep["videoId"] for ep in episodes}

    feed = read_feed(data["playlistId"])
    if not feed:
        log.append("The playlist feed had no videos. Nothing to add.")
        return log

    new = sorted((v for v in feed if v["videoId"] not in known), key=lambda v: v["published"])
    number = max((ep["number"] for ep in episodes), default=0)
    for video in new:
        seconds, upcoming = None, False
        try:
            seconds, upcoming = read_watch_page(video["videoId"])
        except FetchError as err:
            log.append(f"Could not open the page of {video['videoId']} ({err}). Duration left empty for now.")
        if upcoming:
            log.append(f"Skipped {video['videoId']} for now: it is a premiere that has not started.")
            continue
        number += 1
        episodes.append(
            {
                "number": number,
                "videoId": video["videoId"],
                "title": video["title"],
                "published": video["published"],
                "seconds": seconds,
                "description": video["description"],
            }
        )
        log.append(f"Added EP {number:02d}: {video['title']} ({video['videoId']})")

    for ep in episodes:
        if ep.get("seconds") or any(ep["videoId"] == v["videoId"] for v in new):
            continue
        try:
            seconds, _ = read_watch_page(ep["videoId"])
        except FetchError:
            continue
        if seconds:
            ep["seconds"] = seconds
            log.append(f"Filled in the duration of EP {ep['number']:02d}: {format_duration(seconds)}")

    episodes.sort(key=lambda ep: ep["number"], reverse=True)
    return log


def save_json(data):
    DATA.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def set_output(changed):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"changed={'true' if changed else 'false'}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--render-only", action="store_true", help="do not contact YouTube")
    args = parser.parse_args()

    original = DATA.read_text(encoding="utf-8")
    data = json.loads(original)

    if not args.render_only:
        try:
            for line in sync(data):
                print(line)
        except FetchError as err:
            # YouTube's feed fails now and then. The next hourly run tries again.
            print(f"::warning::Could not read the YouTube playlist feed: {err}")

    data["episodes"].sort(key=lambda ep: ep["number"], reverse=True)
    if not data["episodes"]:
        raise SystemExit("data/episodes.json has no episodes.")

    pages = render(data["episodes"])
    json_changed = json.dumps(data, indent=2, ensure_ascii=False) + "\n" != original
    if json_changed:
        save_json(data)
    for path, html in pages.items():
        path.write_text(html, encoding="utf-8")
        print(f"Updated {path.name}")

    changed = json_changed or bool(pages)
    if not changed:
        print(f"No change. The site lists all {len(data['episodes'])} episodes.")
    set_output(changed)


if __name__ == "__main__":
    sys.exit(main())
