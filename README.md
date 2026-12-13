# xkcd2telegram

Posts new [xkcd](https://xkcd.com) comics to a Telegram channel: the **image**, the **title**, the **hover text** (the joke's second layer) and a link back. A small, separate tool next to rss2telegram: own folder, own user, own config, own state, own timer. If one breaks, the other does not notice.

Note: xkcd is **not daily**. New comics appear on **Monday, Wednesday and Friday**. This tool checks every 30 minutes, so a comic shows up within about half an hour of publication. (xkcd is licensed CC BY-NC 2.5; every post links back to the original.)

| File | Goes to |
|---|---|
| `xkcd2telegram.py` | `/opt/xkcd2telegram/` |
| `config.example.toml` | `/opt/xkcd2telegram/config.toml` (after editing) |
| `xkcd2telegram.service`, `xkcd2telegram.timer` | `/etc/systemd/system/` |
| state (one number, created automatically) | `/var/lib/xkcd2telegram/state.json` |

## Install

Uses the same two packages as rss2telegram (`python3-feedparser`, `python3-requests`); install them if you have not.

```bash
sudo useradd --system --home-dir /opt/xkcd2telegram --shell /usr/sbin/nologin xkcd2telegram
sudo mkdir -p /opt/xkcd2telegram
sudo cp xkcd2telegram.py /opt/xkcd2telegram/
sudo cp config.example.toml /opt/xkcd2telegram/config.toml
sudo chmod 755 /opt/xkcd2telegram/xkcd2telegram.py
sudo chown root:xkcd2telegram /opt/xkcd2telegram/config.toml
sudo chmod 640 /opt/xkcd2telegram/config.toml      # contains the bot token
```

**Telegram.** You can reuse your existing bot (the same token posts to any number of channels) or make a new one with @BotFather, for example with its own xkcd picture. Create the channel, add the bot as **administrator** with permission to post, and post one message in the channel. Then:

```bash
sudo nano /opt/xkcd2telegram/config.toml                                   # token + chat_id
sudo -u xkcd2telegram python3 /opt/xkcd2telegram/xkcd2telegram.py --find-ids   # shows the channel id
```

Public channel: `chat_id = "@name"` (with quotes). Private channel: the negative number from `--find-ids`, without quotes.

**Look before posting** (nothing is sent or written):

```bash
sudo -u xkcd2telegram python3 /opt/xkcd2telegram/xkcd2telegram.py --dry-run
```

**First real run, then switch on the timer.** The very first run posts the newest comic, which doubles as your test. (Use `systemctl start` for it, not a manual run: the service creates the state folder with the right owner.)

```bash
sudo cp xkcd2telegram.service xkcd2telegram.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start xkcd2telegram.service
sudo journalctl -u xkcd2telegram -n 20 --no-pager      # should say: Posted #NNNN (...)
sudo systemctl enable --now xkcd2telegram.timer
sudo systemctl list-timers xkcd2telegram.timer         # shows the next check (sudo: DietPi has no D-Bus)
```

If you would rather not post anything on that first run, set `first_run = "none"` in the config: it then just remembers the newest comic and waits for the next one.

## How it behaves

- **Every 30 minutes** (at :00 and :30, with up to 2 minutes of random delay) a short run starts, looks at `https://xkcd.com/rss.xml`, posts every comic newer than the last one it posted (oldest first), and exits. Most runs do nothing and print nothing.
- **State** is a few small numbers (`last_num`, plus backfill progress if enabled), written only after a successful post: about three tiny writes a week, plus one a day during a backfill. A power cut can at worst repeat the latest comic once. If the state file is deleted, the next run posts the newest comic again (or nothing, with `first_run = "none"`).
- **Catch-up:** after downtime it posts what it missed, as far as the feed reaches back (the feed lists the 4 most recent items).
- **Non-comic news** in the feed (such as store announcements) is ignored.
- **Message:** the comic as a photo with a caption: bold `#number · title`, the hover text in italics (cut off at about 1000 characters if extremely long), and a link `xkcd.com/number`.
- **Odd comics:** if Telegram refuses a very large or oddly shaped image as a photo, it is sent as a file instead; as a last resort you get the title and link. Interactive comics only show their static preview image; the link leads to the real thing.
- **Failures:** a failed run exits with an error (visible in `systemctl status` and the journal), leaves the state unchanged, and the next run tries again. No alerts are built in.

## Backfill: post the old comics too (optional)

xkcd has more than 3300 comics. With backfill switched on, the tool also posts the old ones in the same channel, **oldest first, a fixed number per day**, using xkcd's JSON interface (the feed only holds the last four). New comics keep arriving live as before; the two are independent, so a problem with one never blocks the other.

**How long does it take?** 3335 old comics at:

| per day | takes about |
|---|---|
| 1 | 9 years |
| 2 | 4.5 years |
| 3 | 3 years |
| 5 | 22 months |
| 10 | 11 months |
| 20 (maximum) | 5.5 months |

One a day is faithful to "a comic a day", but it is a very long project. Pick the pace you like; it can be changed any time. (Posts only go out in the daytime window, so even 20 a day means one roughly every 45 minutes between 08:00 and 22:00.)

**Switch it on** by adding this to `/opt/xkcd2telegram/config.toml`:

```toml
backfill = true
backfill_until = 3335        # the number BEFORE the first comic that was posted live
backfill_per_day = 4
# backfill_time = "08:00"        # first post of the day (default)
# backfill_end_time = "22:00"    # last post of the day (default)
```

Check with `--dry-run` (it shows the next old comic and whether a post is due today), then wait for the next timer run. No restart is needed; the config is read on every run.

**What an archive post looks like:** the same as a live post, with the original publication date and a label at the bottom: `xkcd.com/1 · 2006-01-09 · #archive`. The label is a Telegram hashtag, so you can tap it to see only archive posts. Change or remove it with `backfill_label`.

**Details**
- **When:** the day's posts are spread **evenly** from `backfill_time` to `backfill_end_time` (both default; local time, `timezone` = Europe/Amsterdam). With one per day the post goes out at `backfill_time`. With several, the first is at `backfill_time`, the last at `backfill_end_time`, the rest evenly in between:

  | per day | moments (08:00 to 22:00) |
  |---|---|
  | 1 | 08:00 |
  | 2 | 08:00, 22:00 |
  | 3 | 08:00, 15:00, 22:00 |
  | 4 | 08:00, 12:40, 17:20, 22:00 |
  | 6 | 08:00, 10:48, 13:36, 16:24, 19:12, 22:00 |

  A post goes out at the first check after its moment, so up to about 30 minutes late. At night nothing is posted, so nobody gets woken. `--dry-run` prints today's moments.
- **At most one backfill post per check.** If the Pi was off for a while, the missed ones come out one per check (30 minutes apart) instead of all at once. Never more than `backfill_per_day` per local date.
- **Progress** is stored in the state file (`backfill_next`, `backfill_date`, `backfill_count`), written once per post. See it with `sudo cat /var/lib/xkcd2telegram/state.json`. The log says how many are left after every post.
- **Separate channel:** if you do not want old and new mixed, set `backfill_chat_id` to another channel (the bot must be administrator there too).
- **#404** does not exist (it is an xkcd joke) and is skipped automatically, without using up the day's slot. Comics without an image are skipped too.
- **Problems:** if reading or posting fails, nothing advances and the next run (30 minutes later) tries the same comic again. The finish is logged as `Backfill complete`; after that the setting does nothing.
- **Changing the pace** or time: edit the config, effective from the next run. Lowering `backfill_until` below the current position simply ends the backfill.
- **If the state file is deleted**, the backfill would start again at `backfill_start` (and the newest comic is posted again, as on the first run). To continue where you were, set `backfill_start` to the comic after the last one you saw in the channel.

## Start, stop and autostart

xkcd2telegram has no always-running process. What you switch on and off is the **timer** `xkcd2telegram.timer`, which starts a short run (`xkcd2telegram.service`) every 30 minutes. **The timer starts by itself when the Pi boots**, because the installation enabled it (`enable --now`). After a boot the first check happens at the next :00 or :30 (within 30 minutes), and it posts anything that appeared in the meantime.

| I want to... | Command |
|---|---|
| Stop the checks for now | `sudo systemctl stop xkcd2telegram.timer` |
| Start the checks again | `sudo systemctl start xkcd2telegram.timer` |
| Check that the timer is active | `sudo systemctl is-active xkcd2telegram.timer` (prints `active`) |
| Check that it starts at boot | `sudo systemctl is-enabled xkcd2telegram.timer` (prints `enabled`) |
| Switch off now and for every boot | `sudo systemctl disable --now xkcd2telegram.timer` |
| Switch on now and for every boot | `sudo systemctl enable --now xkcd2telegram.timer` |
| Run one check right now | `sudo systemctl start xkcd2telegram.service` (it ends by itself when done) |
| See when the next check is | `sudo systemctl list-timers xkcd2telegram.timer` |

Notes: you never need to enable the `.service` itself; the timer starts it. Settings in `config.toml` are read at every run, so there is nothing to restart after editing. A run that is busy when you stop the timer finishes normally.

## Everyday commands

| I want to... | Command |
|---|---|
| See when the next check is | `sudo systemctl list-timers xkcd2telegram.timer` |
| Read the log | `sudo journalctl -u xkcd2telegram -n 50 --no-pager` |
| Check now, by hand | `sudo systemctl start xkcd2telegram.service` |
| See what would be posted | `sudo -u xkcd2telegram python3 /opt/xkcd2telegram/xkcd2telegram.py --dry-run` |
| See backfill progress | `sudo cat /var/lib/xkcd2telegram/state.json` |
| Re-post the newest comic | `sudo rm /var/lib/xkcd2telegram/state.json`, then start the service |
| Pause | `sudo systemctl disable --now xkcd2telegram.timer` |
| Edit settings | `sudo nano /opt/xkcd2telegram/config.toml` (picked up on the next run, no restart needed) |

The journal also shows a "Started/Finished" pair for every run (96 lines a day). On DietPi the journal lives in RAM, so this costs no disk writes. Use `grep -v systemd` or look for lines starting with `INFO`/`WARNING`/`ERROR` for the real events.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `HTTP 400 ... chat not found` | Wrong `chat_id`, or the bot is not in that channel. Public channel: `"@name"` with quotes. |
| `HTTP 403` | The bot is not an administrator of the channel, or may not post. |
| `HTTP 401` | Wrong bot token. |
| Nothing for days | Normal on weekends and between comics; xkcd posts Mon/Wed/Fri. Check with `--dry-run` that the feed is readable and what it lists. |
| `Could not read the xkcd feed` | xkcd or your network was unreachable at that moment; it retries 30 minutes later. |
| `State folder ... Permission denied` when running by hand | Run the first real run through `systemctl start xkcd2telegram.service`, which creates the folder with the right owner. |
| A comic appears as a file instead of a photo | Telegram refuses very large or extremely wide/tall images as photos (a few xkcd comics are huge). The file is the original at full size. |

## For developers

One file, standard library plus `feedparser` and `requests`. `fetch_comics` reads the feed, `fetch_comic_json` and `run_backfill` handle the optional archive (xkcd's `/<number>/info.0.json`, a daily quota counted per local date) (only links matching `https://xkcd.com/<number>/` count as comics; the image and hover text are in the item's HTML description), `build_caption` makes the HTML caption within Telegram's 1024-character limit, `post_comic` tries `sendPhoto`, then `sendDocument`, then `sendMessage`, falling back only on HTTP 400 (network or server errors are retried on the next run instead, to avoid duplicates). State is atomic (temp file + rename). Every Telegram call uses a fresh connection (`Connection: close`), and error messages never contain the request URL, because it contains the bot token. `TELEGRAM_API` and `FEED_URL` are module constants, so tests can point them at a local server.
