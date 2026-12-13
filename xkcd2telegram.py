#!/usr/bin/env python3
"""
xkcd2telegram - post new xkcd comics (image + title + hover text) to a Telegram channel.

Separate from rss2telegram on purpose. Started by a systemd timer every 30 minutes: it
looks at https://xkcd.com/rss.xml, posts every comic newer than the last one it posted,
and exits. The only state is one number, written only when a new comic was posted
(about three times a week). xkcd publishes on Monday, Wednesday and Friday.

Optional backfill: also post the old comics, a fixed number per day spread evenly between a
first and a last time of day, oldest first (from #1 up to a number you choose), using xkcd's
JSON interface. Independent of the live
check: a problem in one never blocks the other.

Modes:
  (no option)  check and post
  --dry-run    show what would be posted; send nothing, write nothing
  --find-ids   list chats this bot has recently seen (to find the channel ID)
"""

import argparse
import datetime as dt
import html
import json
import logging
import os
import re
import sys
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import feedparser
import requests

log = logging.getLogger("xkcd2tg")

FEED_URL = "https://xkcd.com/rss.xml"
COMIC_JSON_URL = "https://xkcd.com/{num}/info.0.json"
TELEGRAM_API = "https://api.telegram.org"
COMIC_LINK = re.compile(r"^https?://(?:www\.)?xkcd\.com/(\d+)/?$")   # excludes e.g. store.xkcd.com news
CAPTION_LIMIT = 1000        # Telegram allows 1024 characters in a caption; keep a margin

DEFAULTS = {
    "first_run": "latest",          # "latest": post the newest comic on the very first run; "none": stay silent
    "state_file": "/var/lib/xkcd2telegram/state.json",
    "request_timeout_seconds": 20,
    "user_agent": "xkcd2telegram/1.0 (personal comic forwarder)",
    "timezone": "Europe/Amsterdam",
    # backfill of old comics (all optional; off unless backfill = true)
    "backfill": False,
    "backfill_start": 1,            # first comic to post
    "backfill_until": None,         # last comic to post (required when backfill = true)
    "backfill_time": "08:00",       # local time of the day's first backfill post
    "backfill_end_time": "22:00",   # local time of the day's last post (only matters when per_day > 1)
    "backfill_per_day": 1,
    "backfill_chat_id": None,       # other channel for the archive; default: chat_id
    "backfill_label": "#archive",   # shown at the end of archive captions; "" = none
}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_config(path):
    try:
        with open(path, "rb") as f:
            cfg = {**DEFAULTS, **tomllib.load(f)}
    except (OSError, tomllib.TOMLDecodeError) as e:
        sys.exit(f"Cannot read config {path}: {e}")
    if not cfg.get("bot_token"):
        sys.exit("Config error: bot_token is missing")
    if cfg["first_run"] not in ("latest", "none"):
        sys.exit('Config error: first_run must be "latest" or "none"')
    try:
        cfg["_tz"] = ZoneInfo(cfg["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        sys.exit(f"Config error: unknown timezone '{cfg['timezone']}' (example: Europe/Amsterdam)")
    if cfg["backfill"]:
        for key in ("backfill_start", "backfill_until", "backfill_per_day"):
            v = cfg[key]
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                sys.exit(f"Config error: {key} must be a whole number of 1 or more"
                         + (" (set it to the last comic number to backfill)" if key == "backfill_until" else ""))
        if cfg["backfill_until"] < cfg["backfill_start"]:
            sys.exit("Config error: backfill_until must not be smaller than backfill_start")
        if cfg["backfill_per_day"] > 20:
            sys.exit("Config error: backfill_per_day is limited to 20")
        for key in ("backfill_time", "backfill_end_time"):
            try:
                cfg["_" + key] = dt.datetime.strptime(str(cfg[key]), "%H:%M").time()
            except ValueError:
                sys.exit(f"Config error: {key} must look like HH:MM")
        if cfg["backfill_per_day"] > 1 and cfg["_backfill_end_time"] <= cfg["_backfill_time"]:
            sys.exit("Config error: backfill_end_time must be later than backfill_time when backfill_per_day is more than 1")
    return cfg


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

class TelegramError(Exception):
    def __init__(self, message, http=None):
        super().__init__(message)
        self.http = http


class Telegram:
    def __init__(self, token, timeout):
        self.base = f"{TELEGRAM_API}/bot{token}"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["Connection"] = "close"      # fresh connection per call (no stale keep-alive)

    def call(self, method, **payload):
        try:
            r = self.session.post(f"{self.base}/{method}", json=payload, timeout=self.timeout)
        except requests.RequestException as e:
            # Never include str(e): it contains the URL, and the URL contains the bot token.
            raise TelegramError(f"{method}: network error ({type(e).__name__})")
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code == 200 and data.get("ok"):
            return data.get("result")
        raise TelegramError(f"{method}: HTTP {r.status_code} {data.get('description', '')}".strip(), r.status_code)


# --------------------------------------------------------------------------
# The feed
# --------------------------------------------------------------------------

class _ImgFinder(HTMLParser):
    def __init__(self):
        super().__init__()
        self.img = None

    def handle_starttag(self, tag, attrs):
        if tag == "img" and self.img is None:
            self.img = dict(attrs)


def fetch_comics(session, url, timeout):
    """Return all comics in the feed as dicts, oldest first. Non-comic items are skipped."""
    r = session.get(url, timeout=timeout)
    r.raise_for_status()
    comics = []
    for e in feedparser.parse(r.content).entries:
        m = COMIC_LINK.match((e.get("link") or "").strip())
        if not m:
            continue
        finder = _ImgFinder()
        finder.feed(e.get("summary") or e.get("description") or "")
        img = (finder.img or {}).get("src", "")
        if img.startswith("//"):
            img = "https:" + img
        if not img.startswith("http"):
            log.warning("comic %s has no usable image in the feed; skipped", m.group(1))
            continue
        num = int(m.group(1))
        comics.append({
            "num": num,
            "title": " ".join((e.get("title") or "").split()),
            "img": img,
            "alt": (finder.img.get("title") or finder.img.get("alt") or "").strip(),
            "url": f"https://xkcd.com/{num}/",
        })
    if not comics:
        raise ValueError("no comics found in feed")
    return sorted(comics, key=lambda c: c["num"])


def fetch_comic_json(session, num, timeout):
    """One old comic via xkcd's JSON interface. None if it does not exist (#404 is a joke) or has no image."""
    r = session.get(COMIC_JSON_URL.format(num=num), timeout=timeout)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    d = r.json()
    img = str(d.get("img", ""))
    if img.startswith("//"):
        img = "https:" + img
    if not img.startswith("http"):
        return None
    try:
        date = f"{int(d['year']):04d}-{int(d['month']):02d}-{int(d['day']):02d}"
    except (KeyError, ValueError, TypeError):
        date = ""
    return {
        "num": num,
        "title": " ".join(str(d.get("safe_title") or d.get("title") or f"#{num}").split()),
        "img": img,
        "alt": str(d.get("alt", "")).strip(),
        "url": f"https://xkcd.com/{num}/",
        "date": date,
    }


def build_caption(c, label=""):
    """Bold '#num · title', the hover text in italics, and a link back (plus date and label for archive posts)."""
    heading = f"#{c['num']} \u00b7 {c['title']}"
    linktext = f"xkcd.com/{c['num']}"
    extras = [e for e in (c.get("date"), label) if e]
    tail_plain = " \u00b7 ".join([linktext] + extras)
    room = CAPTION_LIMIT - len(heading) - len(tail_plain) - 4        # 4 = the two blank-line separators
    alt = c["alt"]
    if len(alt) > room:
        alt = alt[:max(0, room - 1)].rstrip() + "\u2026"
    parts = [f"<b>{html.escape(heading)}</b>"]
    if alt:
        parts.append(f"<i>{html.escape(alt)}</i>")
    parts.append(" \u00b7 ".join([f'<a href="{c["url"]}">{linktext}</a>'] + [html.escape(e) for e in extras]))
    return "\n\n".join(parts)


def post_comic(tg, chat_id, c, label=""):
    """Photo first; if Telegram refuses the image (too large, odd shape) send it as a file; last resort: a link."""
    caption = build_caption(c, label)
    try:
        tg.call("sendPhoto", chat_id=chat_id, photo=c["img"], caption=caption, parse_mode="HTML")
        return "photo"
    except TelegramError as e:
        if e.http != 400:       # network trouble etc.: do not fall back, just retry on the next run
            raise
        log.warning("#%d: photo refused (%s); trying as file", c["num"], e)
    try:
        tg.call("sendDocument", chat_id=chat_id, document=c["img"], caption=caption, parse_mode="HTML")
        return "file"
    except TelegramError as e:
        if e.http != 400:
            raise
        log.warning("#%d: file refused (%s); sending a link instead", c["num"], e)
    tg.call("sendMessage", chat_id=chat_id, text=f"#{c['num']} \u00b7 {c['title']}\n{c['url']}")
    return "link"


# --------------------------------------------------------------------------
# State: a few small numbers, written only after something was posted
#   last_num        newest comic posted live
#   backfill_next   next old comic to post
#   backfill_date   local date (YYYY-MM-DD) of the latest backfill post
#   backfill_count  how many backfill posts went out on that date
# --------------------------------------------------------------------------

def load_state(path):
    """The state dict, or None if there is no (readable) state file yet."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("not a dict")
        return d
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("State file unreadable (%s); treating this as a first run", e)
        return None


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def now_local(cfg):
    return dt.datetime.now(cfg["_tz"])


# --------------------------------------------------------------------------
# Backfill: old comics, N per day, oldest first
# --------------------------------------------------------------------------

def backfill_slot_times(cfg):
    """The day's backfill moments as seconds after midnight, evenly spread from first to last time."""
    t0 = cfg["_backfill_time"].hour * 3600 + cfg["_backfill_time"].minute * 60
    n = cfg["backfill_per_day"]
    if n == 1:
        return [t0]
    t1 = cfg["_backfill_end_time"].hour * 3600 + cfg["_backfill_end_time"].minute * 60
    return [int(round((t0 + (t1 - t0) * i / (n - 1)) / 60)) * 60 for i in range(n)]


def fmt_slots(cfg):
    return ", ".join(f"{t // 3600:02d}:{t % 3600 // 60:02d}" for t in backfill_slot_times(cfg))


def backfill_slots(cfg, state, now):
    """How many of today's backfill moments have passed without a post (0 if off or finished)."""
    if not cfg["backfill"]:
        return 0
    if state.get("backfill_next", cfg["backfill_start"]) > cfg["backfill_until"]:
        return 0
    secs = now.hour * 3600 + now.minute * 60 + now.second
    reached = sum(1 for t in backfill_slot_times(cfg) if t <= secs)
    done = state.get("backfill_count", 0) if state.get("backfill_date") == now.date().isoformat() else 0
    return max(0, reached - done)


def run_backfill(cfg, state, http, tg):
    """Post the old comic that is due, at most one per run (so a catch-up drips out instead of arriving
    as a burst). Returns 0 on success (or nothing to do), 1 on a problem to retry later."""
    now = now_local(cfg)
    slots = min(1, backfill_slots(cfg, state, now))
    target = cfg["backfill_chat_id"] or cfg["chat_id"]
    posted = 0
    while posted < slots:
        num = state.get("backfill_next", cfg["backfill_start"])
        if num > cfg["backfill_until"]:
            break
        try:
            comic = fetch_comic_json(http, num, cfg["request_timeout_seconds"])
        except Exception as e:
            log.error("Backfill #%d: could not read it: %s: %s (will retry on the next run)", num, type(e).__name__, e)
            return 1
        if comic is None:                       # does not exist (#404) or has no image: skip, no slot used
            log.info("Backfill #%d does not exist or has no image; skipped", num)
            state["backfill_next"] = num + 1
            save_state(cfg["state_file"], state)
            continue
        try:
            how = post_comic(tg, target, comic, cfg["backfill_label"])
        except TelegramError as e:
            log.error("Backfill #%d: could not post: %s (will retry on the next run)", num, e)
            return 1
        today = now.date().isoformat()
        state["backfill_count"] = (state.get("backfill_count", 0) if state.get("backfill_date") == today else 0) + 1
        state["backfill_date"] = today
        state["backfill_next"] = num + 1
        save_state(cfg["state_file"], state)
        posted += 1
        log.info("Backfill: posted #%d (%s) as %s; %d to go", num, comic["title"], how,
                 max(0, cfg["backfill_until"] - num))
        if num >= cfg["backfill_until"]:
            log.info("Backfill complete: reached #%d", cfg["backfill_until"])
    return 0


def find_ids(cfg):
    tg = Telegram(cfg["bot_token"], cfg["request_timeout_seconds"])
    try:
        updates = tg.call("getUpdates", timeout=0) or []
    except TelegramError as e:
        sys.exit(f"getUpdates failed: {e}")
    chats = {}
    for u in updates:
        for kind in ("message", "channel_post", "edited_channel_post", "my_chat_member"):
            chat = (u.get(kind) or {}).get("chat")
            if chat:
                chats[chat["id"]] = chat
    if not chats:
        print("No chats found. Post in the channel (bot must be admin) or message the bot, then run again.")
    for cid, chat in chats.items():
        name = chat.get("title") or chat.get("username") or chat.get("first_name") or "?"
        print(f"{cid:>16}   {chat.get('type'):<8}  {name}")


def main():
    ap = argparse.ArgumentParser(description="Post new xkcd comics to a Telegram channel.")
    ap.add_argument("--config", default=os.environ.get("XKCD2TG_CONFIG", "/opt/xkcd2telegram/config.toml"))
    ap.add_argument("--dry-run", action="store_true", help="show what would be posted; send and write nothing")
    ap.add_argument("--find-ids", action="store_true", help="list chat IDs the bot has seen")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    cfg = load_config(args.config)
    if args.find_ids:
        find_ids(cfg)
        return 0
    if not cfg.get("chat_id") and not args.dry_run:
        sys.exit("Config error: chat_id is missing")

    http = requests.Session()
    http.headers["User-Agent"] = cfg["user_agent"]
    http.headers["Connection"] = "close"
    tg = Telegram(cfg["bot_token"], cfg["request_timeout_seconds"])
    rc = 0

    # ---- live: new comics from the feed ----
    try:
        comics = fetch_comics(http, FEED_URL, cfg["request_timeout_seconds"])
    except Exception as e:
        log.error("Could not read the xkcd feed: %s: %s", type(e).__name__, e)
        comics = None
        rc = 1

    state = load_state(cfg["state_file"])
    if comics is not None:
        last = (state or {}).get("last_num")
        if last is None:
            if cfg["first_run"] == "latest":
                todo = comics[-1:]
            else:
                todo = []
                if not args.dry_run:
                    state = {**(state or {}), "last_num": comics[-1]["num"]}
                    save_state(cfg["state_file"], state)
                    log.info("First run: remembered #%d, nothing posted", comics[-1]["num"])
        else:
            todo = [c for c in comics if c["num"] > last]

        if args.dry_run:
            print(f"Feed has {len(comics)} comics (newest #{comics[-1]['num']}); last posted: {last}")
            for c in todo:
                print(f"\nWould post #{c['num']}: {c['title']}\n  image: {c['img']}\n\n{build_caption(c)}")
            if not todo:
                print("Nothing new to post.")
        else:
            for c in todo:                          # oldest first
                try:
                    how = post_comic(tg, cfg["chat_id"], c)
                except TelegramError as e:
                    log.error("#%d: could not post: %s (will retry on the next run)", c["num"], e)
                    rc = 1
                    break
                state = {**(state or {}), "last_num": c["num"]}
                save_state(cfg["state_file"], state)
                log.info("Posted #%d (%s) as %s", c["num"], c["title"], how)

    # ---- backfill: old comics, N per day ----
    if cfg["backfill"]:
        state = state or {}
        if args.dry_run:
            now = now_local(cfg)
            nxt = state.get("backfill_next", cfg["backfill_start"])
            slots = backfill_slots(cfg, state, now)
            print(f"\nBackfill: next #{nxt} of {cfg['backfill_until']}, {cfg['backfill_per_day']} per day at "
                  f"{fmt_slots(cfg)} ({cfg['timezone']}); due right now: {slots}")
            if nxt <= cfg["backfill_until"]:
                try:
                    c = fetch_comic_json(http, nxt, cfg["request_timeout_seconds"])
                    print(f"Next one: #{nxt} {c['title']} ({c['date']})" if c else f"Next one: #{nxt} does not exist (skipped)")
                except Exception as e:
                    print(f"Could not read #{nxt}: {type(e).__name__}: {e}")
        else:
            rc = max(rc, run_backfill(cfg, state, http, tg))
    return rc


if __name__ == "__main__":
    sys.exit(main())
