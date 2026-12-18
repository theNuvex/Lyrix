# SPDX-License-Identifier: GPL-3.0-only
"""Entry points the Android app calls through Chaquopy.

start(port, data_dir)           runs the server, blocks (the app calls it on its own thread)
media_update(json, art=None)    what is playing, fields are listed in media_push.py
media_art(json)                 the cover of the playing track, sent on its own once it is encoded

Commands from the page (seek, play/pause, next, previous) go back through com.lyrix.MediaBridge to the player.
"""
import json
import os
import threading

_lock = threading.Lock()
_started = False
_pending = None        # newest update that came in before the server was up
_pending_art = None    # the same for the cover
_server = None


def start(port=8765, data_dir=None):
    global _started, _pending, _pending_art, _server
    os.environ.setdefault("LYRICS_DATA_DIR", data_dir or os.environ.get("HOME") or ".")
    os.environ["LYRICS_ANDROID"] = "1"
    import server
    _server = server

    try:
        from java import jclass                       # only exists inside the Android app
        bridge = jclass("com.lyrix.MediaBridge")

        def hook(name, value):
            try:
                if name == "seek":
                    bridge.seek(float(value))
                else:
                    bridge.control(str(value))
            except Exception as e:
                print("media command failed:", e)

        server.media.command_hook = hook
    except Exception as e:
        print("no Java bridge:", e)
    with _lock:                                       # pass on what came in while the server was loading
        pending, _pending, art, _pending_art, _started = _pending, None, _pending_art, None, True
    if pending is not None:
        server.media.update(pending)
    if art is not None:
        server.media.update_art(art)
    server.serve(port)


def _decode(text):
    try:
        d = json.loads(text)
    except (TypeError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def media_update(text, art=None):
    d = _decode(text)
    if d is None:
        return
    if art:
        d["art_b64"] = art
    global _pending
    with _lock:
        if not _started:
            _pending = d
            return
    _server.media.update(d)


def media_art(text):
    d = _decode(text)
    if d is None:
        return
    global _pending_art
    with _lock:
        if not _started:
            _pending_art = d
            return
    _server.media.update_art(d)
