# SPDX-License-Identifier: GPL-3.0-only
"""Lyrix server: synced lyrics for whatever is playing.

Windows reads the playing song from the system media controls (winsdk). The Android app has no WinRT, so it pushes the
state in instead (media_push.py, android_main.py). The rest, the page included, is shared.

    python server.py                  open in the browser
    python server.py --app            open in a standalone Edge/Chrome window
    python server.py --proxy http://127.0.0.1:10809

http://127.0.0.1:8765/api/debug shows what Windows reports.
"""
import argparse
import asyncio
import datetime as dt
import faulthandler
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
import uvicorn
from fastapi import FastAPI, Response, WebSocket
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from translator import Translator
from version import __version__
try:
    from winsdk.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as SessionManager,
    )
    from winsdk.windows.storage.streams import Buffer, DataReader, InputStreamOptions
    HAVE_WINSDK = True
except ImportError:
    if sys.platform == "win32":
        raise                  # on windows this means a broken install (pip install winsdk)
    HAVE_WINSDK = False        # android / tests: the media state is pushed in, see media_push.py

FROZEN = getattr(sys, "frozen", False)            # built with PyInstaller (build.bat)
# ROOT = bundled files, DATA_DIR = where we can write (cache, downloads, cookies)
ROOT = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).parent) if FROZEN else Path(__file__).parent
if os.environ.get("LYRICS_DATA_DIR"):
    DATA_DIR = Path(os.environ["LYRICS_DATA_DIR"])
elif FROZEN and sys.platform == "win32":        # the exe can sit anywhere (desktop...), so keep its data somewhere else
    DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Lyrix"
elif FROZEN:
    DATA_DIR = Path(sys.executable).parent
else:
    DATA_DIR = ROOT
DOWNLOADS = DATA_DIR / "downloads"
DOWNLOADS.mkdir(parents=True, exist_ok=True)
CACHE_DIR = DATA_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
LRCLIB = "https://lrclib.net/api"
PLAYING = 4  # GlobalSystemMediaTransportControlsSessionPlaybackStatus.PLAYING
PROXY = None
COOKIES_BROWSER = None   # e.g. "firefox"
COOKIES_FILE = DATA_DIR / "cookies.txt"   # optional Netscape cookies file, picked up automatically
CONFIG_FILE = CACHE_DIR / "config.json"
DL = {}        # download progress by result id
RESULTS = {}   # search result id -> page url (SoundCloud)


# ---- title cleanup ----
AUDIO_EXT = re.compile(r"\.(mp3|m4a|flac|wav|ogg|opus|aac|wma)$", re.I)
NOISE = r"(?:feat|ft|with|remaster(?:ed)?|live|version|edit|mix|mono|stereo|deluxe|bonus|radio|explicit|from)"


def normalize(title, artist):
    """telegram and local files often have the file name as title and no artist"""
    t = AUDIO_EXT.sub("", title.strip()).replace("_", " ")
    t = re.sub(r"^\d{1,3}\s*[.\-)]\s+", "", t)
    t = re.sub(r"\s*[\(\[]\s*\d{2,3}\s*kbps\s*[\)\]]", "", t, flags=re.I)
    a = artist.strip()
    if (not a or a.lower().startswith("unknown")) and " - " in t:
        a, t = [x.strip() for x in t.split(" - ", 1)]
    if a.lower().startswith("unknown"):
        a = ""
    return t.strip(), a


def clean_title(t):
    t = re.sub(rf"\s*[\(\[][^\)\]]*\b{NOISE}\b[^\)\]]*[\)\]]", "", t, flags=re.I)
    t = re.sub(rf"\s+-\s+.*\b{NOISE}\b.*$", "", t, flags=re.I)
    return t.strip() or t


def main_artist(a):
    return re.split(r"\s*(?:,|&|;|/|\bfeat\.?|\bft\.?|\bx\b)\s*", a, flags=re.I)[0].strip() or a


def split_yt_title(title, channel):
    t = re.sub(r"[\(\[][^\)\]]*(official|lyric|audio|video|visuali[sz]er|\bhd\b|4k|\bm/?v\b)[^\)\]]*[\)\]]",
               "", title, flags=re.I)
    t = re.sub(r"\s*\|.*$", "", t).strip()
    ch = re.sub(r"\s*(-\s*topic|vevo|official)$", "", channel, flags=re.I).strip()
    if " - " in t:
        left, right = (x.strip() for x in t.split(" - ", 1))
        # soundcloud uploads are often "Song - Artist": swap them if the channel name
        # matches the right side better than the left
        if ch and overlap(ch, right) >= 0.5 and overlap(ch, right) > overlap(ch, left):
            return right, left
        return left, right
    return ch, t


def toks(s):
    return set(re.findall(r"\w+", (s or "").lower()))


def overlap(query, cand):
    q = toks(query)
    return len(q & toks(cand)) / len(q) if q else 0.0


# ---- windows media session (all WinRT calls run in one task) ----
async def read_thumbnail(ref):
    if ref is None:
        return None
    try:
        stream = await ref.open_read_async()
        size = int(stream.size) or 5_000_000
        buf = Buffer(size)
        await stream.read_async(buf, buf.capacity, InputStreamOptions.READ_AHEAD)
        reader = DataReader.from_buffer(buf)
        data = bytearray(reader.unconsumed_buffer_length)
        reader.read_bytes(data)
        stream.close()
        return bytes(data) or None
    except Exception:
        return None


class Media:
    def __init__(self):
        self.mgr = None
        self.session = None
        self.latest = None
        self.ready = False
        self.cmds = deque()
        self.covers = {}
        self.cover_key = self.cover_hash = None
        self.cover_tries = 0
        self.own_key = None          # fallback clock for players without a timeline
        self.own_pos, self.own_t, self.own_playing = 0.0, 0.0, False
        self.last_log = None
        self.last_good = None
        self.errors = 0

    async def _mgr(self):
        if self.mgr is None:
            self.mgr = await SessionManager.request_async()
        return self.mgr

    async def choose(self):
        """playing beats paused, windows' current session breaks ties"""
        mgr = await self._mgr()
        cur = mgr.get_current_session()
        cur_id = cur.source_app_user_model_id if cur else None
        seen, best = set(), None
        for s in ([cur] if cur else []) + list(mgr.get_sessions()):
            sid = s.source_app_user_model_id
            if sid in seen:
                continue
            seen.add(sid)
            try:
                props = await s.try_get_media_properties_async()
                if props is None or not (props.title or "").strip():
                    continue
                playing = int(s.get_playback_info().playback_status) == PLAYING
            except Exception:
                continue
            score = (playing, sid == cur_id)
            if best is None or score > best[0]:
                best = (score, s, props, playing, sid)
        return best

    async def snapshot(self):
        best = await self.choose()
        if best is None:
            self.session = None
            return None
        _, session, props, playing, sid = best
        self.session = session

        title, artist = normalize(props.title, props.artist or props.album_artist or "")
        album = props.album_title or ""
        if title.lower() in ("advertisement", "ad"):
            # ads (youtube, spotify): keep the song on screen, paused, until the ad is over
            return {**self.last_good, "playing": False, "ad": True, "rate": 0.0} if self.last_good else None
        key = hashlib.md5(f"{sid}\x00{title}\x00{artist}\x00{album}".encode()).hexdigest()[:12]

        if key != self.cover_key:
            self.cover_key, self.cover_hash, self.cover_tries = key, None, 0
        if self.cover_hash is None and self.cover_tries < 8:
            self.cover_tries += 1
            data = await read_thumbnail(props.thumbnail)
            if data:
                h = hashlib.md5(data).hexdigest()[:16]
                self.covers[h] = data
                while len(self.covers) > 24:
                    self.covers.pop(next(iter(self.covers)))
                self.cover_hash = h

        tl = session.get_timeline_properties()
        start, end = tl.start_time.total_seconds(), tl.end_time.total_seconds()
        duration = max(0.0, end - start)
        pos = None
        try:
            lu = tl.last_updated_time
            if lu.tzinfo is None:
                lu = lu.replace(tzinfo=dt.timezone.utc)
            age = (dt.datetime.now(dt.timezone.utc) - lu).total_seconds()
            if duration > 0 and lu.year > 2000:          # timeline looks real
                pos = tl.position.total_seconds() - start
                if playing and 0 <= age < 86400:
                    pos += age
        except Exception:
            pass

        approx = pos is None
        if approx:  # player gives no usable position: count time ourselves
            now = time.monotonic()
            if self.own_key != key:
                self.own_key, self.own_pos = key, 0.0
            elif self.own_playing:
                self.own_pos += now - self.own_t
            self.own_t, self.own_playing = now, playing
            pos = self.own_pos
        if duration:
            pos = min(pos, duration)

        tag = (sid, key, approx)
        if tag != self.last_log:
            self.last_log = tag
            print(f"[media] {sid}: {artist or '?'} - {title} | duration={duration:.0f}s | "
                  f"position={'approximate (player has no timeline)' if approx else 'ok'}")

        snap = {"key": key, "title": title, "artist": artist, "album": album,
                "duration": duration, "pos": max(0.0, pos), "playing": playing,
                "cover": self.cover_hash, "approx": approx, "ad": False,
                "t": time.monotonic(), "rate": 1.0 if playing else 0.0}     # lets the websocket loop bring pos up to date
        self.last_good = snap
        return snap

    async def run_cmd(self, name, value):
        s = self.session
        if s is None:
            return
        if name == "seek":
            self.own_pos, self.own_t = value, time.monotonic()
            await s.try_change_playback_position_async(int(value * 10_000_000))
        elif value == "toggle":
            await s.try_toggle_play_pause_async()
        elif value == "next":
            await s.try_skip_next_async()
        elif value == "prev":
            await s.try_skip_previous_async()

    async def debug(self):
        mgr = await self._mgr()
        out = []
        for s in mgr.get_sessions():
            try:
                p = await s.try_get_media_properties_async()
                tl = s.get_timeline_properties()
                out.append({"app": s.source_app_user_model_id, "title": p.title, "artist": p.artist,
                            "album_artist": p.album_artist, "status": int(s.get_playback_info().playback_status),
                            "start": tl.start_time.total_seconds(), "end": tl.end_time.total_seconds(),
                            "position": tl.position.total_seconds(), "last_updated": str(tl.last_updated_time)})
            except Exception as e:
                out.append({"error": str(e)})
        cur = mgr.get_current_session()
        return {"current": cur.source_app_user_model_id if cur else None, "sessions": out}


media = Media()
if not HAVE_WINSDK:
    from media_push import PushMedia
    media = PushMedia(normalize)


SETTLE = 2.5            # seconds of fast polling after something changed
_settle = {"until": 0.0}
media.waiters = set()   # one Event per open page, set when there is something new to send


def settle_now():
    _settle["until"] = time.monotonic() + SETTLE
    poke = getattr(media, "poke", None)
    if poke is not None:
        poke.set()


async def poller():
    media.loop, media.poke = asyncio.get_running_loop(), asyncio.Event()   # PushMedia.update() pokes this
    seen = None
    while True:
        changed = False
        try:
            if media.cmds:
                settle_now()
            while media.cmds:
                await media.run_cmd(*media.cmds.popleft())
            snap = media.latest = await media.snapshot()
            media.errors = 0
            state = (snap["key"], snap["playing"], snap.get("stalled")) if snap else None
            if state != seen:
                seen, changed = state, True
                settle_now()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            media.errors += 1
            print("media error:", e)
            if media.errors >= 5:
                media.latest = None
        media.ready = True
        fast = time.monotonic() < _settle["until"]
        if changed or fast:
            for ev in list(media.waiters):
                ev.set()
        try:
            await asyncio.wait_for(media.poke.wait(), 0.1 if fast else 0.35)
        except asyncio.TimeoutError:
            pass
        media.poke.clear()


# ---- lyrics (lrclib) ----
UA = {"User-Agent": f"Lyrix/{__version__}"}
_http = {"c": None, "t": 0.0, "log": 0.0}
YT_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ytdlp")   # downloads must never starve the web requests below


def http(force=False):
    """shared client. httpx reads the system proxy only when a client is created, so this one is rebuilt every 90 s"""
    now = time.time()
    if force or _http["c"] is None or now - _http["t"] > 90:
        old = _http["c"]
        _http["c"], _http["t"] = httpx.AsyncClient(timeout=10, headers=UA), now
        if old is not None:
            asyncio.get_running_loop().call_later(30, lambda: asyncio.ensure_future(old.aclose()))
    return _http["c"]


async def fetch(url, **kw):
    try:
        return await http().get(url, **kw)
    except httpx.ProxyError:                       # the configured proxy is dead: try a direct connection
        async with httpx.AsyncClient(timeout=10, headers=UA, trust_env=False) as direct:
            return await direct.get(url, **kw)
    except httpx.TimeoutException:
        raise
    except httpx.TransportError:                   # stale connection or the network changed: rebuild the client and retry once
        if time.time() - _http["log"] > 30:
            _http["log"] = time.time()
            print("[net] connection problem, refreshing the HTTP client (your proxy/VPN settings may have changed)")
        return await http(force=True).get(url, **kw)
lyric_cache, art_cache, img_cache = {}, {}, {}
LYRICS_FILE = CACHE_DIR / "lyrics.json"
try:
    disk_lyrics = json.loads(LYRICS_FILE.read_text("utf-8"))
except Exception:
    disk_lyrics = {}


SAVE_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="save")
_save_waiting = set()


def save_json_async(path, data, limit):
    """write a cache file in the background, one entry at a time (a single json.dumps of a big cache holds the
        GIL and froze the phone for a moment after every new song). keeps the newest `limit` entries
    """
    while len(data) > limit:
        data.pop(next(iter(data)), None)
    if path in _save_waiting:               # a write is already queued and will pick up the latest data
        return
    _save_waiting.add(path)

    def job():
        _save_waiting.discard(path)
        try:
            parts = [f"{json.dumps(k, ensure_ascii=False)}:{json.dumps(v, ensure_ascii=False)}" for k, v in list(data.items())]
            tmp = path.with_suffix(".tmp")
            tmp.write_text("{" + ",".join(parts) + "}", "utf-8")
            tmp.replace(path)
        except (OSError, ValueError, TypeError, RuntimeError):
            pass
    SAVE_POOL.submit(job)


def save_lyrics():
    save_json_async(LYRICS_FILE, disk_lyrics, 600)
LRC_TS = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")


def parse_lrc(text):
    out = []
    for raw in text.splitlines():
        stamps = LRC_TS.findall(raw)
        if not stamps:
            continue
        body = re.sub(r"<\d+:\d+(?:\.\d+)?>", "", LRC_TS.sub("", raw)).strip()
        for m, s in stamps:
            out.append({"t": round(int(m) * 60 + float(s.replace(":", ".")), 3), "text": body})
    out.sort(key=lambda x: x["t"])
    return out


def to_payload(rec):
    if not rec:
        return None
    if rec.get("instrumental"):
        return {"instrumental": True}
    if rec.get("syncedLyrics"):
        lines = parse_lrc(rec["syncedLyrics"])
        if lines:
            return {"synced": True, "lines": lines}
    if rec.get("plainLyrics"):
        return {"synced": False, "lines": [l.strip() for l in rec["plainLyrics"].splitlines()]}
    return None


async def find_lyrics(title, artist, album, duration):
    ck = (title.lower(), artist.lower(), round(duration or 0))
    sk = "|".join(map(str, ck))
    hit = lyric_cache.get(ck)
    if hit and (hit[0] or time.time() - hit[1] < 300):        # misses are only remembered for 5 minutes
        return hit[0]
    if sk in disk_lyrics:
        lyric_cache[ck] = (disk_lyrics[sk], time.time())
        return disk_lyrics[sk]

    ct = clean_title(title)
    ca = main_artist(artist) if artist else ""
    dur = round(duration) if duration else None
    pool, seen = [], set()

    def diff(r):
        return abs(r["duration"] - duration) if duration and r.get("duration") else 0

    def add(x):
        for r in (x if isinstance(x, list) else [x] if x else []):
            if (r.get("instrumental") or r.get("syncedLyrics") or r.get("plainLyrics")) and r.get("id") not in seen:
                seen.add(r.get("id"))
                pool.append(r)

    def good():  # a synced (or instrumental) result with a matching length
        return any((r.get("syncedLyrics") or r.get("instrumental")) and diff(r) <= 3 for r in pool)

    def p(**kw):
        return {k: v for k, v in kw.items() if v}

    steps = []
    if artist:  # /get needs an artist
        steps += [("get", p(track_name=title, artist_name=artist, album_name=album, duration=dur)),
                  ("get", p(track_name=ct, artist_name=ca, duration=dur))]
    steps += [("search", p(track_name=ct, artist_name=ca)), ("search", {"q": f"{ct} {ca}".strip()})]

    # all lookups at once, so one slow request can't hold the rest up
    tasks = [asyncio.create_task(fetch(f"{LRCLIB}/{path}", params=params, timeout=12)) for path, params in steps]
    answered = failed = 0
    try:
        loop = asyncio.get_running_loop()
        deadline, pending = loop.time() + 15, set(tasks)
        while pending and not good():
            done, pending = await asyncio.wait(pending, timeout=max(0.05, deadline - loop.time()), return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for t in done:
                try:
                    r = t.result()
                except httpx.TransportError:
                    failed += 1
                    continue
                except Exception:
                    continue
                answered += 1
                if r.status_code == 200:
                    try:
                        add(r.json())
                    except Exception:
                        pass
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # prefer a synced result with a close length; up to 25 s off is accepted but flagged
    best = None
    for r in sorted((r for r in pool if diff(r) <= 25),
                    key=lambda r: (diff(r) > 12, not r.get("syncedLyrics"), diff(r))):
        best = to_payload(r)
        if best:
            best["meta"] = {"title": r.get("trackName"), "artist": r.get("artistName")}
            best["offby"] = round(r["duration"] - duration) if duration and r.get("duration") else 0
            break

    if not (best and best.get("synced")):                      # LRCLIB has nothing synced: ask LyricsPlus for line timing
        lp = await lp_fetch(title, artist, album, duration)
        if lp.get("lines"):
            best = {"synced": True, "lines": lp["lines"], "source": "LyricsPlus", "offby": 0}
    if best is None and not pool and answered == 0 and failed > 0:
        return {"lines": [], "offline": True}                 # nothing answered: don't cache, so a retry really retries

    lyric_cache[ck] = (best, time.time())
    if best:
        disk_lyrics[sk] = best
        save_lyrics()
    return best


async def lyric_job(send, s):
    try:
        data = await find_lyrics(s["title"], s["artist"], s["album"], s["duration"])
        await send({"type": "lyrics", "key": s["key"], "data": data or {"lines": []}})
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print("lyrics error:", e)
        try:
            await send({"type": "lyrics", "key": s["key"], "data": {"lines": []}})
        except Exception:
            pass


# ---- word-by-word timing (lyricsplus, the service behind YouLy+) ----
KPOE_SERVERS = ["https://lyricsplus.binimum.org", "https://lyricsplus-seven.vercel.app",
                "https://lyricsplus.prjktla.workers.dev", "https://lyrics-plus-backend.vercel.app"]
WORDS_FILE = CACHE_DIR / "words.json"
try:
    disk_words = json.loads(WORDS_FILE.read_text("utf-8"))
except Exception:
    disk_words = {}
words_cache = {}


def save_words():
    save_json_async(WORDS_FILE, disk_words, 250)


def ms(value, fallback=0):
    """the service sends integers as ms and fractions as seconds"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return fallback
    if n != n:
        return fallback
    return round(n * 1000) if not n.is_integer() else max(0, round(n))


def finalize_words(lines, duration, source):
    """sanity checks for every word-timing source"""
    if len(lines) < 3:
        return None
    if sum(1 for l in lines if len(l["syl"]) > 1) < len(lines) * 0.3:
        return None                                    # "word" data that is really one chunk per line
    lines.sort(key=lambda l: l["t"])
    if duration and lines[-1]["end"] > duration + 20:
        return None                                    # a different cut of the song
    return {"synced": True, "words": True, "lines": lines, "source": source}


def convert_kpoe(p, duration=0):
    """lyricsplus payload -> {"lines": [{t, end, text, syl: [[start, end, text]...], bg: [...]}]} or None"""
    if not isinstance(p, dict) or str(p.get("type", "")).lower() != "word":
        return None                                    # line-level results add nothing over LRCLIB
    raw = p.get("lyrics")
    if not isinstance(raw, list):
        d = p.get("data")
        raw = d.get("lyrics") if isinstance(d, dict) else d if isinstance(d, list) else None
    if not raw:
        return None
    lines = []
    for e in raw:
        if not isinstance(e, dict):
            continue
        t0 = ms(e.get("time"))
        end0 = ms(e.get("endTime")) or t0 + ms(e.get("duration"))
        main, bg = [], []
        for sy in e.get("syllabus") or e.get("words") or []:
            if not isinstance(sy, dict) or not isinstance(sy.get("text"), str) or not sy["text"]:
                continue
            st = ms(sy.get("time"), t0)
            en = max(st, st + ms(sy.get("duration")))
            (bg if sy.get("isBackground") else main).append([round(st / 1000, 3), round(en / 1000, 3), sy["text"]])
        if not main and isinstance(e.get("text"), str) and e["text"].strip() and end0 > t0:
            main = [[round(t0 / 1000, 3), round(end0 / 1000, 3), e["text"]]]
        if not main:
            continue
        text = "".join(x[2] for x in main).strip()
        if text:
            end = max(max(x[1] for x in main), end0 / 1000)
            lines.append({"t": main[0][0], "end": round(end, 3), "text": text, "syl": main, "bg": bg})
    meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
    return finalize_words(lines, duration, meta.get("source") or meta.get("provider"))


def ttml_time(value, fallback=0):
    """ttml clock value -> ms (83.4s, 1500ms, 1:23.456, 00:01:23.456)"""
    if not value:
        return fallback
    v = value.strip().lower()
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)(ms|h|m|s)", v)
    if m:
        return max(0, round(float(m.group(1)) * {"ms": 1, "s": 1000, "m": 60000, "h": 3600000}[m.group(2)]))
    try:
        parts = [float(x) for x in v.split(":")]
    except ValueError:
        return fallback
    secs = {3: lambda a: a[0] * 3600 + a[1] * 60 + a[2], 2: lambda a: a[0] * 60 + a[1], 1: lambda a: a[0]}.get(len(parts))
    return max(0, round(secs(parts) * 1000)) if secs else fallback


def parse_ttml(text, duration=0, source="TTML"):
    """ttml with one <span> per word -> same structure as convert_kpoe"""
    data = text.encode("utf-8") if isinstance(text, str) else text
    if not data or len(data) > 3_000_000 or b"<!ENTITY" in data or b"<!DOCTYPE" in data:
        return None                                    # also refuses XML entity tricks from untrusted servers
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    local = lambda e: e.tag.rsplit("}", 1)[-1] if isinstance(e.tag, str) else ""
    attr = lambda e, n: next((v for k, v in e.attrib.items() if k.rsplit("}", 1)[-1] == n), None)
    parent = {c: par for par in root.iter() for c in par}

    def word(sp, begin, end):
        txt = "".join(sp.itertext())
        if sp.tail and sp.tail[:1].isspace() and not txt.endswith(" "):
            txt += " "                                 # a space after the span means a word boundary
        st = ttml_time(sp.get("begin"), begin)
        return [round(st / 1000, 3), round(max(st, ttml_time(sp.get("end"), end)) / 1000, 3), txt]

    lines = []
    for pe in root.iter():
        if local(pe) != "p":
            continue
        begin = ttml_time(pe.get("begin"))
        end = ttml_time(pe.get("end"), begin)
        main, bg = [], []
        for sp in pe.iter():
            if sp is pe or local(sp) != "span":
                continue
            if attr(sp, "role") == "x-bg":              # background vocals: their inner spans are the words
                bg += [word(i, begin, end) for i in sp.iter() if i is not sp and local(i) == "span" and i.get("begin")]
                continue
            par = parent.get(sp)
            if par is not None and attr(par, "role") == "x-bg":
                continue
            if sp.get("begin") and "".join(sp.itertext()).strip():
                main.append(word(sp, begin, end))
        if not main:                                   # a line without word spans: use the whole line
            line_text = "".join(t for ch in [pe] for t in ch.itertext()).strip()
            if line_text and end > begin:
                main = [[round(begin / 1000, 3), round(end / 1000, 3), line_text]]
        if main:
            full = "".join(x[2] for x in main).strip()
            if full:
                lines.append({"t": main[0][0], "end": round(max(max(x[1] for x in main), end / 1000), 3), "text": full, "syl": main, "bg": bg})
    return finalize_words(lines, duration, source)


def lp_client():
    kw = {"timeout": 14, "headers": UA, "follow_redirects": True}     # the bini cache redirects new songs (307)
    if PROXY:
        try:
            return httpx.AsyncClient(proxy=PROXY, **kw)
        except Exception:
            pass
    return httpx.AsyncClient(**kw)


def convert_kpoe_lines(p):
    """line-level lyrics from a lyricsplus payload, for when lrclib has nothing synced"""
    if not isinstance(p, dict):
        return None
    raw = p.get("lyrics")
    if not isinstance(raw, list):
        d = p.get("data")
        raw = d.get("lyrics") if isinstance(d, dict) else d if isinstance(d, list) else None
    out = []
    for e in raw or []:
        if not isinstance(e, dict):
            continue
        text = e.get("text") if isinstance(e.get("text"), str) else "".join(
            sy.get("text", "") for sy in (e.get("syllabus") or []) if isinstance(sy, dict) and not sy.get("isBackground"))
        if text and text.strip():
            out.append({"t": round(ms(e.get("time")) / 1000, 3), "text": text.strip()})
    out.sort(key=lambda l: l["t"])
    return out if len(out) >= 3 else None


lp_cache, lp_inflight = {}, {}


async def src_kpoe(cli, base, params, duration):
    r = await cli.get(f"{base}/v2/lyrics/get", params=params, timeout=12)
    if r.status_code != 200:
        return {"note": f"HTTP {r.status_code}"}
    payload = r.json()
    w = convert_kpoe(payload, duration)
    ln = None if w else convert_kpoe_lines(payload)
    return {"words": w, "lines": ln, "note": "word timing" if w else "line timing only" if ln else "no lyrics"}


async def src_bini(cli, title, artist, album, duration):
    """community cache that serves ttml files (word timing)"""
    q = {"track": title, "artist": artist}
    if album:
        q["album"] = album
    if duration:
        q["duration"] = round(duration)
    r = await cli.get("https://lyrics-api.binimum.org/", params=q, timeout=12)
    if r.status_code != 200:
        return {"note": f"HTTP {r.status_code}"}
    for res in (r.json().get("results") or [])[:3]:
        url = res.get("lyricsUrl") if isinstance(res, dict) else None
        if not url:
            continue
        t = await cli.get(url, timeout=12)
        if t.status_code == 200:
            w = parse_ttml(t.content, duration, "BiniLyrics")
            if w:
                return {"words": w, "note": "word timing"}
    return {"note": "no word timing"}


async def src_unison(cli, title, artist, album, duration):
    q = {"song": title, "artist": artist}
    if album:
        q["album"] = album
    if duration:
        q["duration"] = round(duration)
    r = await cli.get("https://unison.boidu.dev/lyrics", params=q, timeout=12)
    if r.status_code != 200:
        return {"note": f"HTTP {r.status_code}"}
    data = r.json()
    d = data.get("data") if isinstance(data, dict) and data.get("success") else None
    if not isinstance(d, dict) or not d.get("lyrics"):
        return {"note": "no lyrics"}
    fmt = d.get("format") or "lrc"
    if fmt == "ttml":
        w = parse_ttml(d["lyrics"], duration, "Unison")
        return {"words": w, "note": "word timing" if w else "unreadable"}
    if fmt == "lrc" and d.get("syncType") != "plain":
        ln = [{"t": x["t"], "text": x["text"]} for x in parse_lrc(d["lyrics"]) if x["text"]]
        return {"lines": ln if len(ln) >= 3 else None, "note": "line timing only"}
    return {"note": "unsynced only"}


async def _lp_race(params, duration):
    """ask every source at once: the first real word timing wins, a line-only answer is the fallback"""
    res, notes = {"words": None, "lines": None, "notes": []}, []
    title, artist, album = params["title"], params["artist"], params.get("album", "")
    try:
        async with lp_client() as cli:
            jobs = [("binimum.org (cache)", src_bini(cli, title, artist, album, duration)),
                    ("unison.boidu.dev", src_unison(cli, title, artist, album, duration))]
            jobs += [(urlparse(b).hostname, src_kpoe(cli, b, params, duration)) for b in KPOE_SERVERS]
            tasks = {asyncio.create_task(coro): label for label, coro in jobs}
            loop = asyncio.get_running_loop()
            deadline, grace, pending = loop.time() + 15, None, set(tasks)
            try:
                while pending and not res["words"]:
                    limit = deadline if grace is None else min(deadline, grace)
                    done, pending = await asyncio.wait(pending, timeout=max(0.05, limit - loop.time()), return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        break
                    for t in done:
                        label = tasks[t]
                        try:
                            out = t.result()
                        except Exception as e:
                            notes.append(f"{label}: {type(e).__name__}")
                            continue
                        notes.append(f"{label}: {out.get('note')}")
                        if out.get("words"):
                            res["words"] = out["words"]
                            break
                        if out.get("lines") and not res["lines"]:
                            res["lines"], grace = out["lines"], loop.time() + 2.5     # give the others a moment to find word timing
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except Exception as e:
        notes.append(f"error: {type(e).__name__}")
    res["notes"] = notes
    return res


async def lp_fetch(title, artist, album, duration):
    empty = {"words": None, "lines": None, "notes": []}
    if not artist.strip():
        return empty
    ck = (title.lower(), artist.lower(), round(duration or 0))
    sk = "|".join(map(str, ck))
    hit = lp_cache.get(ck)
    if hit and (hit[0]["words"] or hit[0]["lines"] or time.time() - hit[1] < 600):
        return hit[0]
    if sk in disk_words:
        return {"words": disk_words[sk], "lines": None, "notes": ["cache"]}
    if ck in lp_inflight:                                      # lyrics + words ask for the same thing at the same moment
        return await lp_inflight[ck]
    params = {"title": clean_title(title), "artist": main_artist(artist)}
    if album:
        params["album"] = album
    if duration:
        params["duration"] = round(duration)
    task = asyncio.ensure_future(_lp_race(params, duration))
    lp_inflight[ck] = task
    try:
        res = await task
    finally:
        lp_inflight.pop(ck, None)
    lp_cache[ck] = (res, time.time())
    if res["words"]:
        disk_words[sk] = res["words"]
        save_words()
    return res


async def find_words(title, artist, album, duration):
    return (await lp_fetch(title, artist, album, duration))["words"]


async def words_job(send, s):
    try:
        res = await lp_fetch(s["title"], s["artist"], s["album"], s["duration"])
        if res["words"]:
            print(f"[words] {s['artist']} - {s['title']}: word-by-word timing ({res['words'].get('source') or 'LyricsPlus'})")
            await send({"type": "words", "key": s["key"], "data": res["words"]})
        else:
            why = "; ".join(res["notes"]) or "no artist name"
            print(f"[words] {s['artist']} - {s['title']}: no word timing -> {why}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print("words error:", e)


# ---- hi-res artwork (itunes, then deezer) + image proxy ----
IMG_HOSTS = ("mzstatic.com", "dzcdn.net", "ytimg.com", "sndcdn.com", "googleusercontent.com")


def img_allowed(u):
    host = urlparse(u).hostname or ""
    return u.startswith("https://") and any(host == h or host.endswith("." + h) for h in IMG_HOSTS)


async def find_art(title, artist, album, duration):
    ck = (title.lower(), artist.lower(), (album or "").lower())
    hit = art_cache.get(ck)
    if hit and (hit[0]["url"] or time.time() - hit[1] < 300):
        return hit[0]
    ct = clean_title(title)
    ca = main_artist(artist) if artist else ""

    def score(c_title, c_artist, c_album, c_dur, url):
        t, a = overlap(ct, c_title), (overlap(ca, c_artist) if ca else 0.5)
        if ca and overlap(ca, c_title) + overlap(ct, c_artist) > t + a:   # title/artist given in swapped order
            t, a = overlap(ca, c_title), overlap(ct, c_artist)
        if t < 0.6 or (ca and a < 0.5) or not url:
            return None
        s = 2 * t + a
        if album and overlap(album, c_album) > 0.6:
            s += 0.5
        if duration and c_dur and abs(c_dur - duration) <= 5:
            s += 0.5
        return s

    async def itunes():
        r = await fetch("https://itunes.apple.com/search", timeout=6,
                             params={"term": f"{ca} {ct}".strip(), "entity": "song", "limit": 8})
        for it in r.json().get("results", []):
            base = it.get("artworkUrl100") or ""
            urls = [re.sub(r"\d+x\d+bb", f"{n}x{n}bb", base) for n in (1200, 600)] if base else []
            s = score(it.get("trackName"), it.get("artistName"), it.get("collectionName"),
                      (it.get("trackTimeMillis") or 0) / 1000, urls[0] if urls else None)
            if s is not None:
                yield s, urls, "iTunes"

    async def deezer():
        q = f'artist:"{ca}" track:"{ct}"' if ca else ct
        r = await fetch("https://api.deezer.com/search", params={"q": q, "limit": 8}, timeout=6)
        for it in r.json().get("data", []):
            al = it.get("album") or {}
            urls = [u for u in (al.get("cover_xl"), al.get("cover_big")) if u]
            s = score(it.get("title"), (it.get("artist") or {}).get("name"), al.get("title"),
                      it.get("duration"), urls[0] if urls else None)
            if s is not None:
                yield s, urls, "Deezer"

    async def collect(gen):
        try:
            return [x async for x in gen()]
        except Exception:
            return []

    cands = sorted((c for part in await asyncio.gather(collect(itunes), collect(deezer)) for c in part), key=lambda c: -c[0])
    px = lambda u: "/img?u=" + quote(u, safe="")
    if cands:
        # best match first, the others are fallbacks in case a download fails
        urls = [u for c in cands[:3] for u in c[1]]
        res = {"url": px(urls[0]), "alts": [px(u) for u in dict.fromkeys(urls[1:])][:3]}
        print(f"[art] {artist} - {title}: {cands[0][2]} cover")
    else:
        res = {"url": None, "alts": []}
        print(f"[art] {artist} - {title}: no cover found (iTunes/Deezer unreachable or no match)")
    art_cache[ck] = (res, time.time())
    return res


# ---- search + download (yt-dlp) ----
try:                                              # one TLS context for all translation requests, building one each time is slow
    import ssl
    import certifi
    TR_SSL = ssl.create_default_context(cafile=certifi.where())
except Exception:
    TR_SSL = True
TR_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def tr_client(direct=False):
    """new client for every translation job so it picks up the current proxy. direct=True ignores any proxy"""
    kw = {"timeout": httpx.Timeout(8, connect=3), "headers": TR_UA, "follow_redirects": True, "verify": TR_SSL}
    if direct:
        return httpx.AsyncClient(trust_env=False, **kw)
    if PROXY:
        try:
            return httpx.AsyncClient(proxy=PROXY, **kw)
        except Exception:
            pass
    return httpx.AsyncClient(**kw)


TR = Translator(CACHE_DIR, tr_client, lambda: bool(PROXY))


class DlConfig(BaseModel):
    proxy: str = ""
    cookies_browser: str = ""


class CookiesBody(BaseModel):
    text: str = ""


class Translate(BaseModel):
    lines: list[str]
    tl: str = "fa"
    sl: str = "auto"
    title: str = ""
    artist: str = ""
    force: bool = False


class TrTest(BaseModel):
    tl: str = "fa"


def ydl_base():
    o = {"quiet": True, "no_warnings": True, "socket_timeout": 7, "retries": 1, "extractor_retries": 1}
    if PROXY:
        o["proxy"] = PROXY
    return o


def clean_err(e):
    return re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "")[:240]


def friendly(e):
    m = clean_err(e)
    if re.search(r"not a bot|sign in to confirm", m, re.I):
        return ("YouTube is asking this connection to prove it's not a bot (common with VPN addresses). "
                "Try another VPN server, pick a SoundCloud result, or add your YouTube cookies in Settings, Downloads.")
    return m


BAD_WORDS = ("live", "cover", "remix", "reaction", "karaoke", "slowed", "sped up", "speed up", "nightcore",
             "8d", "reverb", "instrumental", "mashup", "tutorial", "lesson", "trailer", "hour")


def rank(item, q):
    """prefer clean studio uploads, push down live/cover/sped-up/long ones unless the query asks for them"""
    ql, t = q.lower(), f"{item['raw']} {item['channel']}".lower()
    s = 3 if item["channel"].lower().endswith("- topic") else 0
    s += 1 if re.search(r"official (audio|music video|video)|\(audio\)", t) else 0
    s -= sum(3 for w in BAD_WORDS if re.search(rf"\b{re.escape(w)}\b", t) and w not in ql)
    if item["duration"] and not 60 <= item["duration"] <= 900:
        s -= 2
    return s


def ydl_search(src, q):
    import yt_dlp
    prefix = {"yt": "ytsearch10", "sc": "scsearch8"}[src]
    with yt_dlp.YoutubeDL({**ydl_base(), "extract_flat": True, "skip_download": True}) as y:
        info = y.extract_info(f"{prefix}:{q}", download=False)
    out = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        rid = f"{src}-{e['id']}"
        page = e.get("url") or e.get("webpage_url")
        if src == "sc":
            if not page:
                continue
            RESULTS[rid] = page
        channel = e.get("channel") or e.get("uploader") or ""
        artist, song = split_yt_title(e.get("title") or "", channel)
        thumb = (f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg" if src == "yt"
                 else ((e.get("thumbnails") or [{}])[-1].get("url")))
        if thumb and "default_avatar" in thumb:        # SoundCloud's grey silhouette is not artwork
            thumb = None
        elif thumb and src == "sc":
            thumb = thumb.replace("-large.", "-t500x500.")
        out.append({"id": rid, "src": src, "artist": artist, "song": song, "raw": e.get("title") or "",
                    "channel": channel, "duration": e.get("duration") or 0, "thumb": thumb})
    out.sort(key=lambda r: -rank(r, q))
    return [r for r in out if not r["duration"] or r["duration"] <= 1500] or out


def ydl_get(rid):
    import yt_dlp
    for f in DOWNLOADS.glob(f"{glob.escape(rid)}.*"):
        if not f.name.endswith((".part", ".ytdl", ".temp")):
            return f.name
    url = f"https://www.youtube.com/watch?v={rid[3:]}" if rid.startswith("yt-") else RESULTS.get(rid)
    if not url:
        raise RuntimeError("This result expired. Search again.")

    def hook(d):
        if d["status"] == "downloading":
            tot = d.get("total_bytes") or d.get("total_bytes_estimate")
            DL[rid] = d["downloaded_bytes"] / tot if tot else None
        elif d["status"] == "finished":
            DL[rid] = 1.0

    opts = {**ydl_base(), "socket_timeout": 12, "retries": 3, "noplaylist": True,
            "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best",   # plays natively, no ffmpeg needed
            "outtmpl": str(DOWNLOADS / f"{rid}.%(ext)s"), "progress_hooks": [hook]}
    if COOKIES_BROWSER:
        opts["cookiesfrombrowser"] = (COOKIES_BROWSER,)
    elif COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)

    # youtube sometimes wants a sign-in from the default client, the others often get through
    clients = [None, ["android_vr"], ["tv"], ["web_safari"]] if rid.startswith("yt-") else [None]
    last = None
    for c in clients:
        o = dict(opts)
        if c:
            o["extractor_args"] = {"youtube": {"player_client": c}}
        try:
            with yt_dlp.YoutubeDL(o) as y:
                info = y.extract_info(url, download=True)
                return Path(y.prepare_filename(info)).name
        except Exception as e:
            last = e
            if not re.search(r"sign in|not a bot|confirm you|cookies|po token|403|forbidden|precondition", str(e), re.I):
                raise
    raise last


# ---- web app ----
def load_config():
    global PROXY, COOKIES_BROWSER
    try:
        c = json.loads(CONFIG_FILE.read_text("utf-8"))
    except Exception:
        c = {}
    PROXY, COOKIES_BROWSER = c.get("proxy") or None, c.get("cookies_browser") or None


def save_config():
    try:
        CONFIG_FILE.write_text(json.dumps({"proxy": PROXY or "", "cookies_browser": COOKIES_BROWSER or ""}), "utf-8")
    except OSError:
        pass


load_config()
PROXY_RE = re.compile(r"^(https?|socks4a?|socks5h?)://\S+$", re.I)
BROWSERS = ("", "firefox", "chrome", "edge", "brave", "opera", "vivaldi", "chromium")


def tidy_downloads(keep=40 if os.environ.get("LYRICS_ANDROID") else 200):
    files = sorted((f for f in DOWNLOADS.iterdir() if f.is_file()), key=lambda f: f.stat().st_mtime, reverse=True)
    for f in files[keep:]:
        try:
            f.unlink()
        except OSError:
            pass


@asynccontextmanager
async def lifespan(_app):
    tidy_downloads()
    task = asyncio.create_task(poller())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/cover/{h}")
async def cover(h: str):
    data = media.covers.get(h)
    if not data:
        return Response(status_code=404)
    mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    return Response(data, media_type=mime, headers={"Cache-Control": "max-age=86400"})


@app.get("/img")
async def img(u: str):
    if not img_allowed(u):
        return Response(status_code=403)
    if u not in img_cache:
        try:
            r = await fetch(u, follow_redirects=True, timeout=10)
            r.raise_for_status()
        except Exception:
            return Response(status_code=502)
        img_cache[u] = (r.content, r.headers.get("content-type", "image/jpeg"))
        while len(img_cache) > 40:
            img_cache.pop(next(iter(img_cache)))
    data, ctype = img_cache[u]
    return Response(data, media_type=ctype, headers={"Cache-Control": "max-age=86400"})


@app.get("/api/lyrics")
async def api_lyrics(title: str, artist: str = "", album: str = "", duration: float = 0):
    return await find_lyrics(title, artist, album, duration) or {"lines": []}


@app.get("/api/words")
async def api_words(title: str, artist: str = "", album: str = "", duration: float = 0):
    return await find_words(title, artist, album, duration) or {"lines": []}


@app.get("/api/art")
async def api_art(title: str, artist: str = "", album: str = "", duration: float = 0):
    try:
        return await find_art(title, artist, album, duration)
    except Exception:
        return {"url": None}


@app.get("/api/search")
async def api_search(q: str, src: str = "yt"):
    if src not in ("yt", "sc"):
        return {"error": "bad source"}
    try:
        return {"results": await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(YT_POOL, ydl_search, src, q), 20)}
    except asyncio.TimeoutError:
        return {"error": "timed out"}
    except Exception as e:
        return {"error": friendly(e)}


@app.get("/api/play")
async def api_play(id: str):
    if not re.fullmatch(r"(yt|sc)-[\w-]{3,40}", id):
        return {"error": "bad id"}
    DL[id] = 0.0
    try:
        return {"url": "/media/" + await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(YT_POOL, ydl_get, id), 240)}
    except asyncio.TimeoutError:
        return {"error": "Download timed out. Check your connection, VPN or proxy."}
    except Exception as e:
        return {"error": friendly(e)}


@app.get("/api/progress")
async def api_progress(id: str):
    return {"pct": DL.get(id)}


@app.get("/api/cached")
async def api_cached():
    return {"ids": [f.stem for f in DOWNLOADS.iterdir()
                    if f.is_file() and not f.name.endswith((".part", ".ytdl", ".temp"))]}


@app.post("/api/translate")
async def api_translate(body: Translate):
    if len(body.lines) > 800:
        return {"error": "That is too many lines to translate."}
    try:
        res = await TR.translate(body.lines, body.tl, body.sl, body.title, body.artist, body.force)
    except Exception as e:
        print("translate error:", repr(e))
        return {"error": clean_err(e) or "Translation failed."}
    who = f"{body.artist} - {body.title}".strip(" -") or "(untitled)"
    if res.get("error"):
        print(f"[translate] {who} -> {body.tl}: {res['error']}")
    elif not res.get("cached"):
        skipped = "; ".join(res.get("notes") or [])[:400]
        print(f"[translate] {who} -> {body.tl}: {res.get('provider')}" + (f" ({res['partial']} lines missing)" if res.get("partial") else "") + (f"   [no answer from: {skipped}]" if skipped else ""))
    return res


@app.post("/api/translate/stream")
async def api_translate_stream(body: Translate):
    """like /api/translate but streams one json object per line as the answer improves. the last one has "final": true"""
    async def gen():
        if len(body.lines) > 800:
            yield json.dumps({"error": "That is too many lines to translate.", "final": True}) + "\n"
            return
        who = f"{body.artist} - {body.title}".strip(" -") or "(untitled)"
        try:
            async for ev in TR.translate_iter(body.lines, body.tl, body.sl, body.title, body.artist, body.force):
                if ev.get("final"):
                    if ev.get("error"):
                        print(f"[translate] {who} -> {body.tl}: {ev['error']}")
                    elif not ev.get("cached"):
                        skipped = "; ".join(ev.get("notes") or [])[:400]      # why the other services did not answer
                        print(f"[translate] {who} -> {body.tl}: {ev.get('provider')}" + (f" ({ev['partial']} lines missing)" if ev.get("partial") else "") + (f"   [no answer from: {skipped}]" if skipped else ""))
                yield json.dumps(ev, ensure_ascii=False) + "\n"
        except Exception as e:
            print("translate error:", repr(e))
            yield json.dumps({"error": clean_err(e) or "Translation failed.", "final": True}) + "\n"
    return StreamingResponse(gen(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Content-Type-Options": "nosniff"})   # nosniff: the browser must not hold back the first lines


@app.get("/api/translate/config")
async def api_translate_config():
    return TR.public_config()


@app.post("/api/translate/config")
async def api_translate_config_set(body: dict):
    err = TR.update_config(body)
    return {"error": err} if err else TR.public_config()


@app.post("/api/translate/test")
async def api_translate_test(body: TrTest):
    return {"results": await TR.test(body.tl)}


@app.post("/api/translate/clear")
async def api_translate_clear():
    return {"cleared": TR.clear_cache()}


@app.get("/icon.png")
async def icon_png():
    return FileResponse(ROOT / "static" / "icon.png", media_type="image/png")


@app.get("/favicon.ico")
async def favicon():
    return FileResponse(ROOT / "static" / "favicon.ico", media_type="image/x-icon")


@app.get("/api/config")
async def api_config_get():
    return {"proxy": PROXY or "", "cookies_browser": COOKIES_BROWSER or "", "cookies_file": COOKIES_FILE.exists(),
            "version": __version__}


@app.post("/api/config")
async def api_config_set(body: DlConfig):
    global PROXY, COOKIES_BROWSER
    proxy = body.proxy.strip()
    if proxy and not PROXY_RE.match(proxy):
        return {"error": "A proxy looks like http://127.0.0.1:10809 or socks5://127.0.0.1:10808"}
    if body.cookies_browser not in BROWSERS:
        return {"error": "Unknown browser"}
    PROXY, COOKIES_BROWSER = proxy or None, body.cookies_browser or None
    save_config()
    return await api_config_get()


@app.post("/api/cookies")
async def api_cookies(body: CookiesBody):
    text = body.text.strip()
    if not text:
        COOKIES_FILE.unlink(missing_ok=True)
        return {"cookies_file": False}
    if len(text) > 2_000_000 or "\t" not in text:
        return {"error": "That doesn't look like a cookies.txt file (Netscape format, tab separated)."}
    if not text.startswith("#"):
        text = "# Netscape HTTP Cookie File\n" + text
    COOKIES_FILE.write_text(text + "\n", "utf-8")
    return {"cookies_file": True}


@app.get("/api/debug")
async def api_debug():
    return await media.debug()


app.mount("/media", StaticFiles(directory=DOWNLOADS), name="media")
app.mount("/fonts", StaticFiles(directory=ROOT / "static" / "fonts", check_dir=False), name="fonts")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    lock = asyncio.Lock()

    out = {"t": time.monotonic()}

    async def send(obj):
        async with lock:
            await ws.send_json(obj)
        out["t"] = time.monotonic()

    state = {"resync": False, "page_key": None, "check": False}
    wake = asyncio.Event()                      # lets the loop below answer right away instead of after its 0.35 s nap
    media.waiters.add(wake)
    settle_now()

    async def command(name, value):
        # windows media calls have to run in the poller task. on android the command goes
        # straight to the player
        if HAVE_WINSDK:
            media.cmds.append((name, value))
        else:
            await media.run_cmd(name, value)
            wake.set()

    async def reader():
        try:
            while True:
                msg = await ws.receive_json()
                kind = msg.get("type")
                if kind == "resync":
                    state["resync"] = True
                    settle_now()
                    wake.set()
                elif kind == "sync":                # the page is back on screen: tell it where we are
                    state["page_key"], state["check"] = msg.get("key"), True
                    settle_now()
                    wake.set()
                elif kind == "seek":
                    settle_now()
                    await command("seek", max(0.0, float(msg.get("pos", 0))))
                elif kind == "cmd" and msg.get("cmd") in ("toggle", "next", "prev"):
                    settle_now()
                    await command("cmd", msg["cmd"])
        except Exception:
            pass

    rtask, ltask, wtask, last = asyncio.create_task(reader()), None, None, object()
    try:
        while not rtask.done():
            if not media.ready:
                await asyncio.sleep(0.1)
                continue
            snap = media.latest
            key = snap["key"] if snap else None
            if state["resync"]:
                state["resync"], last = False, object()
            if state["check"]:                      # the page says what it has: send the track again if that's not the current song
                state["check"] = False
                if state["page_key"] != key:
                    last = object()
            if key != last:
                last = key
                if ltask:
                    ltask.cancel()
                if wtask:
                    wtask.cancel()
                if snap:
                    track = {k: snap[k] for k in ("key", "title", "artist", "album", "duration")}
                    await send({"type": "track", "track": track})
                    ltask = asyncio.create_task(lyric_job(send, snap))
                    wtask = asyncio.create_task(words_job(send, snap))
                else:
                    await send({"type": "track", "track": None})
            if snap:
                pos = snap["pos"]
                if "t" in snap:                 # pos was computed a moment ago, bring it up to date
                    pos += max(0.0, time.monotonic() - snap["t"]) * snap.get("rate", 0.0)
                    if snap["duration"]:
                        pos = min(pos, snap["duration"])
                tick = {"type": "tick", "key": key, "pos": pos, "playing": snap["playing"],
                        "stalled": snap.get("stalled", False), "dur": snap["duration"], "cover": snap["cover"],
                        "approx": snap["approx"], "ad": snap.get("ad", False)}
                if "t" in snap:
                    # page and server share a clock: the page adds the time the tick spent on the way
                    # (a busy page can take a while to get to its messages)
                    tick["ts"], tick["rate"] = time.time(), snap.get("rate", 0.0)
                await send(tick)
            if time.monotonic() - out["t"] > 2:         # keepalive, so the page can tell "quiet" from "connection lost"
                await send({"type": "hb"})
            try:
                await asyncio.wait_for(wake.wait(), 0.35)
            except asyncio.TimeoutError:
                pass
            wake.clear()
    except Exception:
        pass
    finally:
        media.waiters.discard(wake)
        rtask.cancel()
        for t in (ltask, wtask):
            if t:
                t.cancel()


def serve(port=8765, proxy=None):
    """run the server in this thread (android app: no browser, no exit)"""
    global PROXY
    PROXY = proxy or PROXY
    print(f"Lyrix {__version__} running at http://127.0.0.1:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", ws_ping_interval=None, ws_ping_timeout=None)


def open_ui(url, app_mode):
    if app_mode:
        for exe in (shutil.which("msedge"),
                    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                    shutil.which("chrome")):
            if exe and os.path.exists(exe):
                # detached from our console, closing the window must not Ctrl+C the server
                flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0   # DETACHED_PROCESS | NEW_PROCESS_GROUP
                subprocess.Popen([exe, f"--app={url}", "--window-size=1280,780"], creationflags=flags,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True)
                return
    webbrowser.open(url)


def main():
    global PROXY, COOKIES_BROWSER
    faulthandler.enable()   # a native crash prints a traceback instead of just vanishing
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", action="version", version=f"Lyrix {__version__}")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--app", action="store_true", help="open in a standalone Edge/Chrome window (the default for Lyrix.exe)")
    ap.add_argument("--browser", action="store_true", help="Lyrix.exe: open in the normal browser instead of an app window")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--proxy", help="proxy for YouTube/SoundCloud, e.g. http://127.0.0.1:10809 or socks5://127.0.0.1:10808")
    ap.add_argument("--cookies-from-browser", dest="cookies_browser", metavar="BROWSER",
                    help="use this browser's YouTube login (firefox works best); helps with the 'not a bot' check")
    args = ap.parse_args()
    PROXY, COOKIES_BROWSER = args.proxy or PROXY, args.cookies_browser or COOKIES_BROWSER
    url = f"http://127.0.0.1:{args.port}"
    if FROZEN and sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW("Lyrix")
        except Exception:
            pass
    print(f"Lyrix {__version__} running at {url}  (Ctrl+C to stop)" + (f"  proxy={PROXY}" if PROXY else ""))
    if FROZEN:
        print(f"Cache, settings and downloads are kept in {DATA_DIR}")
    if not args.no_browser:
        threading.Timer(1.2, open_ui, (url, args.app or (FROZEN and not args.browser))).start()
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", timeout_graceful_shutdown=2)
    except KeyboardInterrupt:
        pass
    print("Server stopped.")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
