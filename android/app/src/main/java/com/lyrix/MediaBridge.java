// SPDX-License-Identifier: GPL-3.0-only
package com.lyrix;

import android.media.session.MediaController;
import android.media.session.PlaybackState;
import android.util.Log;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Between the media session and the Python server. push() / pushArt() hand over the newest state and cover; one that
 * hasn't been delivered yet is replaced by a newer one of the same kind, but a state never replaces a cover.
 * seek() and control() are called from Python when the page asks for them.
 */
public final class MediaBridge {
    private static volatile MediaController controller;
    private static final ExecutorService PUSH = Executors.newSingleThreadExecutor(r -> {
        Thread t = new Thread(r, "lyrix-push");
        t.setDaemon(true);
        return t;
    });
    private static final Object LOCK = new Object();
    private static String pendingState;     // LOCK
    private static String pendingArt;       // LOCK
    private static volatile boolean artLost;

    private MediaBridge() {}

    static void setController(MediaController c) {
        controller = c;
    }

    static void push(String stateJson) {
        synchronized (LOCK) {
            pendingState = stateJson;
        }
        PUSH.execute(MediaBridge::deliver);
    }

    static void pushArt(String artJson) {
        synchronized (LOCK) {
            pendingArt = artJson;
        }
        PUSH.execute(MediaBridge::deliver);
    }

    /** true once if a cover didn't make it to Python, so it gets sent again */
    static boolean takeArtLost() {
        boolean lost = artLost;
        artLost = false;
        return lost;
    }

    private static void deliver() {
        String state, art;
        synchronized (LOCK) {
            state = pendingState;
            art = pendingArt;
            pendingState = null;
            pendingArt = null;
        }
        if (state == null && art == null) return;
        try {
            PyObject module = Python.getInstance().getModule("android_main");
            if (state != null) module.callAttr("media_update", state);
            if (art != null) module.callAttr("media_art", art);
        } catch (Throwable e) {
            if (art != null) artLost = true;
            Log.w(LyricsApp.TAG, "could not hand the media state to Python: " + e);
        }
    }

    /** read the sessions again and send what they say right now (the screen just came back, for example) */
    static void requestRefresh(android.content.Context context) {
        MediaWatcher.get(context).refreshNow();
    }

    /** from Python: jump to a position in seconds */
    public static void seek(double seconds) {
        MediaController c = controller;
        if (c != null) {
            try {
                c.getTransportControls().seekTo((long) (seconds * 1000));
            } catch (RuntimeException e) {
                Log.w(LyricsApp.TAG, "seek failed: " + e);
            }
        }
    }

    /** from Python: "toggle", "next" or "prev" */
    public static void control(String cmd) {
        MediaController c = controller;
        if (c == null || cmd == null) return;
        try {
            MediaController.TransportControls t = c.getTransportControls();
            switch (cmd) {
                case "toggle": {
                    PlaybackState ps = c.getPlaybackState();
                    int s = ps == null ? PlaybackState.STATE_NONE : ps.getState();
                    if (s == PlaybackState.STATE_PLAYING || s == PlaybackState.STATE_BUFFERING) t.pause(); else t.play();
                    break;
                }
                case "next":
                    t.skipToNext();
                    break;
                case "prev":
                    t.skipToPrevious();
                    break;
                default:
                    break;
            }
        } catch (RuntimeException e) {
            Log.w(LyricsApp.TAG, "control failed: " + e);
        }
    }
}
