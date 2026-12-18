# SPDX-License-Identifier: GPL-3.0-only
"""Media source for everything that isn't Windows (the Android app, tests).

The host app calls update() whenever the track, the play state or the position changes; this class then looks like the
Windows `Media` class in server.py, so the rest of the server doesn't care where the state comes from.

Position: Android players report a position and the moment it was true (elapsedRealtime, ms since boot). That is sent
as is and the current position is worked out here, when it's needed, on the same clock (CLOCK_BOOTTIME), so a message
that sits in a queue for a second doesn't throw the lyrics off.

update() takes a dict, only title is needed:
    app, title, artist, album   what the player says
    duration_ms                 0 if unknown
    pos_ms, pos_at_ms           position and its elapsedRealtime (-1 / 0 if unknown)
    sent_ms                     elapsedRealtime when the app sent the message (used if pos_at_ms is missing)
    playing, buffering          buffering means waiting for data, the position stands still
    speed                       playback speed, 1.0 by default
    art_b64, art_url            cover as base64, or an http(s) address to download it from
    active                      false when nothing is playing
update_art() takes the same track fields plus art_b64. The cover is sent separately because encoding it takes a while.
"""
import asyncio
import base64
import hashlib
import threading
import time
from collections import deque

AD_TITLES = ("advertisement", "ad")
SEEK_GUARD = 2.5          # after a seek we made, ignore stale positions from the player for this long (s)
_BOOT = getattr(time, "CLOCK_BOOTTIME", None)


def boot_now():
    """seconds since boot including sleep, same clock as SystemClock.elapsedRealtime(). None if the system has no such clock"""
    if _BOOT is not None:
        try:
            return time.clock_gettime(_BOOT)
        except OSError:
            pass
    return None


def _clock(kind):
    return (boot_now() if kind == "boot" else None) or time.monotonic()


def _num(v, default=None):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return default
    return n if n == n else default


class PushMedia:
    def __init__(self, normalize):
        self.normalize = normalize
        self.session = None
        self.latest = None
        self.ready = False
        self.cmds = deque()
        self.covers = {}                 # cover hash -> image bytes (served at /cover/<hash>)
        self.command_hook = None         # f(name, value) passes seek / play-pause / next / previous on to the player
        self.loop = None                 # the poller sets these, so a state change can wake it up
        self.poke = None
        self.errors = 0
        self._raw = None                 # the last state that was pushed in
        self._art = {}                   # track key -> cover hash
        self._art_urls = {}              # image address -> [cover hash or None, tries, last try]
        self._bg = set()                 # background tasks (keeps them from being garbage collected)
        self._lock = threading.Lock()
        self._guard = None               # a seek we made and the player has not confirmed yet
        self._gone_at = 0.0              # when the player last said "nothing is playing"
        self.own_key = None              # fallback clock for players that report no position
        self.own_pos, self.own_t, self.own_playing = 0.0, 0.0, False
        self.last_log = None
        self.last_good = None

    # ---- helpers ----
    def _key(self, d):
        title = str(d.get("title") or "").strip()
        t, a = self.normalize(title, str(d.get("artist") or ""))
        app, album = str(d.get("app") or ""), str(d.get("album") or "")
        return hashlib.md5(f"{app}\x00{t}\x00{a}\x00{album}".encode()).hexdigest()[:12], t, a, app, album

    def _wake(self):
        loop, ev = self.loop, self.poke
        if loop is not None and ev is not None:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:                    # the loop is shutting down
                pass

    @staticmethod
    def _pos_now(raw):
        """where the song is now, going by this report"""
        pos = raw["pos"]
        if pos is None or not raw["advancing"]:
            return pos
        return pos + max(0.0, _clock(raw["clock"]) - raw["at"]) * raw["speed"]

    def _store_art(self, key, art):
        try:
            data = base64.b64decode(art)
            if data:
                h = hashlib.md5(data).hexdigest()[:16]
                self._store_cover(h, data)
                self._art[key] = h
                while len(self._art) > 64:
                    self._art.pop(next(iter(self._art)))
        except Exception:
            pass

    # ---- input (called from any thread) ----
    def update(self, d):
        if not isinstance(d, dict):
            return
        title = str(d.get("title") or "").strip()
        if d.get("active", True) is False or not title:
            with self._lock:
                if self._raw is not None:
                    self._gone_at = time.monotonic()
                self._raw = None
            self._wake()
            return
        key, t, a, app, album = self._key(d)
        mono = time.monotonic()
        playing, buffering = bool(d.get("playing")), bool(d.get("buffering"))
        speed = _num(d.get("speed"), 1.0) or 1.0

        pos = _num(d.get("pos_ms"))
        pos = pos / 1000.0 if pos is not None and pos >= 0 else None
        stamp, sent = (_num(d.get("pos_at_ms"), 0.0) or 0.0) / 1000.0, (_num(d.get("sent_ms"), 0.0) or 0.0) / 1000.0
        if pos is not None and boot_now() is not None and (stamp > 0 or sent > 0):
            at, clock = stamp if stamp > 0 else sent, "boot"       # the moment the report was true, on the shared clock
        else:
            at, clock = mono, "mono"
        raw = {"app": app, "key": key, "title": t, "artist": a, "album": album,
               "duration": max(0.0, (_num(d.get("duration_ms"), 0.0) or 0.0) / 1000.0),
               "pos": pos, "at": at, "clock": clock, "playing": playing, "advancing": playing and not buffering,
               "stalled": playing and buffering, "speed": speed, "art_url": d.get("art_url") or None}
        if d.get("art_b64"):
            self._store_art(key, d["art_b64"])

        with self._lock:
            g = self._guard
            if g and (g["key"] != key or mono >= g["until"]):
                g = self._guard = None
            if g and pos is not None:
                expect = g["to"] + ((mono - g["t0"]) * speed if raw["advancing"] else 0.0)
                if abs(self._pos_now(raw) - expect) > 1.0:
                    # the player still reports where it was before our seek, keep what we show
                    raw["pos"], raw["at"], raw["clock"] = expect, mono, "mono"
                else:
                    self._guard = None                              # it has caught up
            self._raw = raw
        self._wake()

    def update_art(self, d):
        if isinstance(d, dict) and d.get("art_b64") and str(d.get("title") or "").strip():
            self._store_art(self._key(d)[0], d["art_b64"])
            self._wake()

    def _store_cover(self, h, data):
        self.covers[h] = data
        while len(self.covers) > 24:
            self.covers.pop(next(iter(self.covers)))

    async def _fetch_cover(self, url):
        entry = self._art_urls[url]
        try:
            import httpx
            async with httpx.AsyncClient(timeout=6, follow_redirects=True) as cli:
                r = await cli.get(url)
            if r.status_code == 200 and r.content:
                h = hashlib.md5(r.content).hexdigest()[:16]
                self._store_cover(h, r.content)
                entry[0] = h
        except Exception:
            pass

    def _cover_for(self, key, url):
        """cover to show. a cover that needs downloading is fetched in the background, so it never holds the poller up
        (an address that failed is retried a couple of times, later)"""
        cover = self._art.get(key)
        if cover or not url:
            return cover
        entry = self._art_urls.get(url)
        if entry is None:
            entry = self._art_urls[url] = [None, 0, 0.0]
            while len(self._art_urls) > 64:
                self._art_urls.pop(next(iter(self._art_urls)))
        if entry[0]:
            self._art[key] = entry[0]
            return entry[0]
        now = time.monotonic()
        if entry[1] < 3 and now - entry[2] > 20:
            entry[1], entry[2] = entry[1] + 1, now
            task = asyncio.ensure_future(self._fetch_cover(url))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)
        return None

    # ---- what server.py uses ----
    async def snapshot(self):
        with self._lock:
            raw = dict(self._raw) if self._raw else None
        if raw is None:
            # players briefly report "nothing" between songs. keep the last one for a moment so the page
            # doesn't flash "Nothing playing" and fetch the same lyrics again
            if self.last_good and time.monotonic() - self._gone_at < 1.5:
                return self.last_good
            self.session = None
            self.last_good = None
            return None
        self.session = raw["app"]
        title, artist, key = raw["title"], raw["artist"], raw["key"]
        if title.lower() in AD_TITLES:
            # ads: keep the song on screen, paused, until the ad is over
            return {**self.last_good, "playing": False, "ad": True, "rate": 0.0} if self.last_good else None

        cover = self._cover_for(key, raw["art_url"])
        duration, playing, advancing = raw["duration"], raw["playing"], raw["advancing"]
        pos = self._pos_now(raw)
        approx = pos is None
        if approx:                                   # no usable position: count time ourselves
            now = time.monotonic()
            if self.own_key != key:
                self.own_key, self.own_pos = key, 0.0
            elif self.own_playing:
                self.own_pos += now - self.own_t
            self.own_t, self.own_playing = now, advancing
            pos = self.own_pos
        if duration:
            pos = min(pos, duration)

        tag = (raw["app"], key, approx)
        if tag != self.last_log:
            self.last_log = tag
            print(f"[media] {raw['app']}: {artist or '?'} - {title} | duration={duration:.0f}s | "
                  f"position={'approximate (player has no timeline)' if approx else 'ok'}")
        snap = {"key": key, "title": title, "artist": artist, "album": raw["album"], "duration": duration,
                "pos": max(0.0, pos), "playing": playing, "stalled": raw["stalled"], "cover": cover, "approx": approx,
                "ad": False, "t": time.monotonic(), "rate": raw["speed"] if advancing else 0.0}
        self.last_good = snap
        return snap

    async def run_cmd(self, name, value):
        if name == "seek":
            v, now = float(value), time.monotonic()
            with self._lock:
                if self._raw is not None:                         # show the new position at once...
                    self._raw["pos"], self._raw["at"], self._raw["clock"] = v, now, "mono"
                    # ...and don't let a report that was already on its way (from before the seek) take it back
                    self._guard = {"key": self._raw["key"], "to": v, "t0": now, "until": now + SEEK_GUARD}
            self.own_pos, self.own_t = v, now
        self._wake()
        if self.command_hook:
            await asyncio.get_running_loop().run_in_executor(None, self.command_hook, name, value)

    async def debug(self):
        with self._lock:
            raw = dict(self._raw) if self._raw else None
        return {"current": raw["app"] if raw else None, "sessions": [raw] if raw else []}
