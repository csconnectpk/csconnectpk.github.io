"""Keep the podcast episodes on the site in sync with the CS Connect YouTube channel.

data/episodes.json is the list of episodes. Each run:

1. Reads the public RSS feed of the "Podcasts" playlist (no API key needed).
2. Reads the feed of the channel's long-form uploads (no Shorts, no live streams).
   An upload that is not in the playlist counts as an episode when its title has
   "| Ft. Guest" and it is at least 20 minutes long. So an episode still appears
   when somebody forgets to add it to the playlist.
3. Adds every new episode with the next episode number.
4. Copies title changes made on YouTube to the site.
5. Fills in missing durations (from the playlist pages, then from the video page).
6. Rewrites the generated blocks in podcasts.html and index.html from data/episodes.json.

It never removes an episode by itself. To take one off the site, delete it from "episodes" and
put its video id in "hidden" in data/episodes.json: the sync never adds a hidden video again.
Episode numbers follow the publish date (1 = oldest) and are recomputed on every run, so
removing an episode renumbers the ones after it. To change a title or a description, edit data/episodes.json;
the next run rewrites the HTML from it. A title you edit stays until the title on
YouTube changes.

Usage:
    python scripts/sync-podcasts.py                # read YouTube, then render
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
PLAYLIST_URL = "https://www.youtube.com/playlist?list={}&hl=en"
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
CHANNEL_MIN_SECONDS = 20 * 60
GUEST_TITLE = re.compile(r"\|\s*ft\.?\s+\S", re.IGNORECASE)
PLAY_PATH = '<polygon points="6,3 20,12 6,21"/>'


class FetchError(Exception):
    """The network or YouTube failed. Usually temporary."""


def warn(message):
    # Shows as a warning on the workflow run. A warning does not fail the run.
    print(f"::warning::{message}")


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
    raise FetchError(f"{url.split('?')[0]}: {last}")


def read_feed(playlist_id):
    """Videos in a playlist's RSS feed. YouTube lists the newest 15."""
    root = ET.fromstring(fetch(FEED_URL.format(playlist_id)))  # Not XML = a real failure: raise.
    now = dt.datetime.now(dt.timezone.utc)
    videos = []
    for entry in root.findall("atom:entry", NS):
        video_id = entry.findtext("yt:videoId", default="", namespaces=NS).strip()
        title = entry.findtext("atom:title", default="", namespaces=NS).strip()
        published = entry.findtext("atom:published", default="", namespaces=NS).strip()
        description = entry.findtext("media:group/media:description", default="", namespaces=NS)
        if not video_id or not title or not published:
            continue
        stamp = parse_time(published)
        videos.append(
            {
                "videoId": video_id,
                "title": title,
                "published": stamp.astimezone(PKT).date().isoformat(),
                "future": stamp > now,  # a premiere that has not started
                "description": first_sentence(description or ""),
            }
        )
    return videos


def read_playlist_page(playlist_id):
    """{videoId: (seconds or None, badge texts)} from a playlist's web page (up to 100 videos)."""
    page = fetch(PLAYLIST_URL.format(playlist_id), attempts=2)
    match = re.search(r"var ytInitialData = (\{.*?\});</script>", page, re.S)
    if not match:
        return {}
    found = {}

    def walk(node):
        if isinstance(node, dict):
            if "lockupViewModel" in node:
                item = node["lockupViewModel"]
                add(item.get("contentId"), json.dumps(item))
            elif "playlistVideoRenderer" in node:
                item = node["playlistVideoRenderer"]
                text = json.dumps(item)
                if item.get("lengthSeconds"):
                    text += f' "text": "{int(item["lengthSeconds"]) // 60}:{int(item["lengthSeconds"]) % 60:02d}"'
                add(item.get("videoId"), text)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    def add(video_id, text):
        if not video_id:
            return
        badges = re.findall(r'"text": "([^"]{1,40})"', text)
        seconds = None
        for badge in badges:
            if re.fullmatch(r"\d+(?::\d\d){1,2}", badge):
                parts = [int(p) for p in badge.split(":")]
                seconds = sum(p * 60 ** i for i, p in enumerate(reversed(parts)))
                break
        found[video_id] = (seconds, badges)

    walk(json.loads(match.group(1)))
    return found


def read_watch_page(video_id):
    """Seconds from the video's own page, or None. YouTube often hides it from servers."""
    page = fetch(WATCH_URL.format(video_id), attempts=2)
    match = re.search(r'"lengthSeconds":"(\d+)"', page)
    if match and int(match.group(1)) > 0:
        return int(match.group(1))
    match = re.search(r'itemprop="duration" content="PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?"', page)
    if match and any(match.groups()):
        h, m, s = (int(g or 0) for g in match.groups())
        return h * 3600 + m * 60 + s or None
    return None


# ─── TEXT HELPERS ───────────────────────────────────────


def parse_time(iso):
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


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
        sentence = sentence[:DESCRIPTION_MAX].rsplit(" ", 1)[0].rstrip(",;:") + "…"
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


def uploads_playlist(channel_id):
    """The channel's long-form uploads: no Shorts, no live streams."""
    return "UULF" + channel_id[2:]


def sync(data):
    """Add new episodes, copy title changes, fill durations. Prints what it does."""
    episodes = data["episodes"]
    uploads = uploads_playlist(data["channelId"])

    playlist_feed, channel_feed = [], []
    try:
        playlist_feed = read_feed(data["playlistId"])
    except FetchError as err:
        warn(f"Could not read the Podcasts playlist feed. The next run tries again. {err}")
    try:
        channel_feed = read_feed(uploads)
    except FetchError as err:
        warn(f"Could not read the channel uploads feed. The next run tries again. {err}")

    pages = {}
    for name, playlist_id in (("Podcasts playlist", data["playlistId"]), ("channel uploads", uploads)):
        try:
            found = read_playlist_page(playlist_id)
            print(f"Read {len(found)} videos from the {name} page.")
            for video_id, info in found.items():
                pages.setdefault(video_id, info)
        except FetchError as err:
            print(f"Could not read the {name} page ({err}).")

    def seconds_of(video_id):
        seconds = (pages.get(video_id) or (None, []))[0]
        if seconds:
            return seconds
        try:
            return read_watch_page(video_id)
        except FetchError:
            return None

    def upcoming(video):
        badges = (pages.get(video["videoId"]) or (None, []))[1]
        return video["future"] or any(
            re.fullmatch(r"(upcoming|live|live now|premiere|premieres?\b.*|premiering\b.*)", b.strip(), re.I)
            for b in badges
        )

    # Title changes made on YouTube.
    on_youtube = {v["videoId"]: v for v in channel_feed + playlist_feed}
    for ep in episodes:
        video = on_youtube.get(ep["videoId"])
        if not video:
            continue
        if "youtubeTitle" not in ep:
            ep["youtubeTitle"] = video["title"]
        elif video["title"] != ep["youtubeTitle"]:
            print(f"EP {ep['number']:02d} title changed on YouTube: {video['title']}")
            ep["title"] = ep["youtubeTitle"] = video["title"]

    # New episodes: everything in the playlist, plus guest uploads that are missing from it.
    hidden = set(data.get("hidden", []))
    known = {ep["videoId"] for ep in episodes} | hidden
    in_playlist = {v["videoId"] for v in playlist_feed}
    candidates = [v for v in playlist_feed if v["videoId"] not in known]
    for video in channel_feed:
        if video["videoId"] in known or video["videoId"] in in_playlist:
            continue
        if not GUEST_TITLE.search(video["title"]):
            continue  # not an episode, e.g. a session or a tutorial
        video["seconds"] = seconds_of(video["videoId"])
        if not video["seconds"] or video["seconds"] < CHANNEL_MIN_SECONDS:
            print(f"Not added: '{video['title']}' is on the channel but not in the playlist, and is "
                  f"not known to be {CHANNEL_MIN_SECONDS // 60}+ minutes long.")
            continue
        video["fromChannel"] = True
        candidates.append(video)

    number = max((ep["number"] for ep in episodes), default=0)
    for video in sorted(candidates, key=lambda v: v["published"]):
        if upcoming(video):
            print(f"Not added yet: '{video['title']}' is a premiere or live stream that has not ended.")
            continue
        number += 1
        seconds = video.get("seconds") or seconds_of(video["videoId"])
        episodes.append(
            {
                "number": number,
                "videoId": video["videoId"],
                "title": video["title"],
                "youtubeTitle": video["title"],
                "published": video["published"],
                "seconds": seconds,
                "description": video["description"],
            }
        )
        where = " from the channel (it is not in the Podcasts playlist)" if video.get("fromChannel") else ""
        print(f"Added EP {number:02d}{where}: {video['title']} ({video['videoId']})")
        if not seconds:
            warn(f"No duration found for EP {number:02d} yet. The next runs try again.")

    added = {ep["videoId"] for ep in episodes} - known
    for ep in episodes:
        if ep.get("seconds") or ep["videoId"] in added:
            continue
        seconds = seconds_of(ep["videoId"])
        if seconds:
            ep["seconds"] = seconds
            print(f"Filled in the duration of EP {ep['number']:02d}: {format_duration(seconds)}")

    episodes.sort(key=lambda ep: ep["number"], reverse=True)


def renumber(episodes):
    """Number the episodes by publish date: 1 is the oldest."""
    for number, ep in enumerate(sorted(episodes, key=lambda ep: (ep["published"], ep["videoId"])), start=1):
        ep["number"] = number


def to_json(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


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
        sync(data)

    hidden = set(data.get("hidden", []))
    data["episodes"] = [ep for ep in data["episodes"] if ep["videoId"] not in hidden]
    renumber(data["episodes"])
    data["episodes"].sort(key=lambda ep: ep["number"], reverse=True)
    if not data["episodes"]:
        raise SystemExit("data/episodes.json has no episodes.")

    pages = render(data["episodes"])
    json_changed = to_json(data) != original
    if json_changed:
        DATA.write_text(to_json(data), encoding="utf-8")
    for path, html in pages.items():
        path.write_text(html, encoding="utf-8")
        print(f"Updated {path.name}")

    changed = json_changed or bool(pages)
    if not changed:
        print(f"No change. The site lists all {len(data['episodes'])} episodes.")
    set_output(changed)


if __name__ == "__main__":
    sys.exit(main())
