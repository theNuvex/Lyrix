// SPDX-License-Identifier: GPL-3.0-only
package com.lyrix;

import android.content.ComponentName;
import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.media.MediaMetadata;
import android.media.session.MediaController;
import android.media.session.MediaSessionManager;
import android.media.session.PlaybackState;
import android.net.Uri;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.util.Base64;
import android.util.Log;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Finds the media session that is playing and tells the Python server about it.
 *
 * Reading media sessions needs notification access, but the listener service that comes with it doesn't have to be
 * bound for that to work. So this starts with the app process instead of waiting for Android to bind the service
 * (which can take a while, and some phones don't do it at all after the app was swiped away). Waiting for it was what
 * left the page on "Nothing playing".
 *
 * Runs on one background thread.
 */
final class MediaWatcher {
    private static final String TAG = LyricsApp.TAG;
    private static final long BEAT_MS = 2000;
    private static final int FULL_REFRESH_EVERY = 3;     // beats between two reads of the session list
    private static final long RESEND_MS = 8000;          // an unchanged state is sent again after this long, just in case
    private static final String INACTIVE = "{\"active\":false}";

    private static MediaWatcher instance;

    static synchronized MediaWatcher get(Context context) {
        if (instance == null) instance = new MediaWatcher(context.getApplicationContext());
        return instance;
    }

    private final Context context;
    private final ComponentName listener;
    private final HandlerThread thread = new HandlerThread("lyrix-media");
    private final Handler bg;
    private final ExecutorService art = Executors.newSingleThreadExecutor(r -> {
        Thread t = new Thread(r, "lyrix-art");
        t.setDaemon(true);
        return t;
    });

    // only touched on the background thread
    private MediaSessionManager manager;
    private boolean registered;
    private boolean accessLogged;
    private MediaController current;
    private MediaMetadata meta;                           // cached, asking again copies the cover every time
    private int beats;
    private String lastArtSig = "";
    private String lastState = "";
    private long lastPushAt;
    private boolean inactiveSent;
    private boolean started;

    private final MediaSessionManager.OnActiveSessionsChangedListener onSessions = this::refresh;

    private final MediaController.Callback callback = new MediaController.Callback() {
        @Override public void onMetadataChanged(MediaMetadata m) { meta = m; send(); }
        @Override public void onPlaybackStateChanged(PlaybackState s) { refresh(); }
        @Override public void onSessionDestroyed() { refresh(); }
    };

    private final Runnable beat = new Runnable() {
        @Override public void run() {
            try {
                if (!registered) register();
                if (++beats % FULL_REFRESH_EVERY == 0) refresh(); else send();   // the full read also notices another player starting
            } catch (Throwable e) {
                Log.w(TAG, "beat: " + e);
            }
            bg.postDelayed(this, BEAT_MS);
        }
    };

    private MediaWatcher(Context context) {
        this.context = context;
        this.listener = new ComponentName(context, LyricsListenerService.class);
        thread.start();
        bg = new Handler(thread.getLooper());
    }

    /** can be called any number of times */
    void start() {
        run(() -> {
            if (started) return;
            started = true;
            bg.post(beat);
        });
    }

    /** read everything again and send it whether it changed or not (the screen just opened) */
    void refreshNow() {
        run(() -> {
            lastState = "";
            lastArtSig = "";
            if (current != null) meta = metadataOf(current);
            if (!registered) register();
            refresh();
        });
    }

    private void run(Runnable r) {
        bg.post(() -> {
            try {
                r.run();
            } catch (Throwable e) {
                Log.w(TAG, "media watcher: " + e);
            }
        });
    }

    private void register() {
        manager = (MediaSessionManager) context.getSystemService(Context.MEDIA_SESSION_SERVICE);
        try {
            manager.addOnActiveSessionsChangedListener(onSessions, listener, bg);
            registered = true;
            accessLogged = false;
        } catch (SecurityException e) {                 // notification access isn't on (yet)
            if (!accessLogged) Log.i(TAG, "waiting for notification access");
            accessLogged = true;
        }
    }

    private void refresh() {
        if (manager == null) return;
        try {
            refresh(manager.getActiveSessions(listener));
        } catch (SecurityException e) {
            registered = false;
        } catch (RuntimeException e) {                  // the media service is restarting
            Log.w(TAG, "cannot read media sessions: " + e);
        }
    }

    private void refresh(List<MediaController> sessions) {
        run(() -> {
            MediaController playing = null, keep = null, first = null;
            if (sessions != null) {
                for (MediaController c : sessions) {
                    boolean isCurrent = current != null && c.getSessionToken().equals(current.getSessionToken());
                    boolean isPlaying = isPlaying(c.getPlaybackState());
                    if (isCurrent) keep = c;
                    if (isPlaying && playing == null && c.getMetadata() != null) playing = c;
                    if (first == null && !isPlaying && c.getMetadata() != null) first = c;
                }
            }
            // stay on the current session while it plays (two players at once shouldn't make us flip between them),
            // else the first one that plays, else the one we had, else the newest
            MediaController best;
            if (keep != null && isPlaying(keep.getPlaybackState())) best = keep;
            else if (playing != null) best = playing;
            else best = keep != null ? keep : first;
            attach(best);
            send();
        });
    }

    private static boolean isPlaying(PlaybackState ps) {
        if (ps == null) return false;
        int s = ps.getState();
        return s == PlaybackState.STATE_PLAYING || s == PlaybackState.STATE_BUFFERING;
    }

    private static MediaMetadata metadataOf(MediaController c) {
        try {
            return c.getMetadata();
        } catch (RuntimeException e) {
            return null;
        }
    }

    private void attach(MediaController c) {
        if (c == null && current == null) return;
        if (c != null && current != null && c.getSessionToken().equals(current.getSessionToken())) return;
        if (current != null) {
            try { current.unregisterCallback(callback); } catch (Exception ignored) { }
        }
        current = c;
        meta = null;
        MediaBridge.setController(c);
        lastArtSig = "";
        lastState = "";
        if (c != null) {
            try {
                c.registerCallback(callback, bg);
            } catch (Exception e) {
                Log.w(TAG, "registerCallback: " + e);
            }
            meta = metadataOf(c);
        }
    }

    private static String titleOf(MediaMetadata md) {
        return first(md.getString(MediaMetadata.METADATA_KEY_TITLE), md.getString(MediaMetadata.METADATA_KEY_DISPLAY_TITLE));
    }

    private void send() {
        final MediaController c = current;
        if (c == null) {
            pushInactive();
            return;
        }
        MediaMetadata md = meta;
        if (md == null || titleOf(md) == null) {         // the player hasn't announced it yet, or we missed it
            md = meta = metadataOf(c);
        }
        if (md == null || titleOf(md) == null) {
            pushInactive();
            return;
        }
        String title = titleOf(md);
        String artist = first(md.getString(MediaMetadata.METADATA_KEY_ARTIST), md.getString(MediaMetadata.METADATA_KEY_ALBUM_ARTIST),
                md.getString(MediaMetadata.METADATA_KEY_DISPLAY_SUBTITLE));
        String album = first(md.getString(MediaMetadata.METADATA_KEY_ALBUM));
        if (artist == null) artist = "";
        if (album == null) album = "";
        long duration = Math.max(0, md.getLong(MediaMetadata.METADATA_KEY_DURATION));

        PlaybackState ps = c.getPlaybackState();
        int state = ps == null ? PlaybackState.STATE_NONE : ps.getState();
        boolean buffering = state == PlaybackState.STATE_BUFFERING;
        boolean playing = state == PlaybackState.STATE_PLAYING || buffering;
        float speed = ps == null || ps.getPlaybackSpeed() <= 0 ? 1f : ps.getPlaybackSpeed();
        long pos = ps == null ? -1 : ps.getPosition();
        long posAt = ps == null ? 0 : ps.getLastPositionUpdateTime();
        if (pos == PlaybackState.PLAYBACK_POSITION_UNKNOWN || pos < 0) {
            pos = -1;
            posAt = 0;
        }
        String pkg = c.getPackageName();
        String artUrl = artUrl(md);

        long now = SystemClock.elapsedRealtime();
        String sig = pkg + "|" + title + "|" + artist + "|" + album + "|" + duration + "|" + state + "|" + pos + "|" + posAt
                + "|" + speed + "|" + artUrl;
        if (sig.equals(lastState) && now - lastPushAt < RESEND_MS) {
            sendArt(md, pkg, title, artist, album);
            return;
        }
        try {
            JSONObject o = new JSONObject();
            o.put("active", true);
            o.put("app", pkg);
            o.put("title", title);
            o.put("artist", artist);
            o.put("album", album);
            o.put("duration_ms", duration);
            o.put("pos_ms", pos);                        // what the player reported...
            o.put("pos_at_ms", posAt);                   // ...and when (elapsedRealtime)
            o.put("sent_ms", now);
            o.put("playing", playing);
            o.put("buffering", buffering);
            o.put("speed", speed);
            if (artUrl != null) o.put("art_url", artUrl);
            lastState = sig;
            lastPushAt = now;
            inactiveSent = false;
            MediaBridge.push(o.toString());
        } catch (Exception e) {
            Log.w(TAG, "could not build the message: " + e);
        }
        sendArt(md, pkg, title, artist, album);
    }

    private static String artUrl(MediaMetadata md) {
        String uri = first(md.getString(MediaMetadata.METADATA_KEY_ART_URI), md.getString(MediaMetadata.METADATA_KEY_ALBUM_ART_URI),
                md.getString(MediaMetadata.METADATA_KEY_DISPLAY_ICON_URI));
        return uri != null && (uri.startsWith("http://") || uri.startsWith("https://")) ? uri : null;
    }

    private static Bitmap artBitmap(MediaMetadata md) {
        Bitmap bmp = md.getBitmap(MediaMetadata.METADATA_KEY_ART);
        if (bmp == null) bmp = md.getBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART);
        if (bmp == null) bmp = md.getBitmap(MediaMetadata.METADATA_KEY_DISPLAY_ICON);
        return bmp;
    }

    /** the cover is encoded once per track on its own thread and sent separately. an http(s) address goes in the state instead, Python downloads it */
    private void sendArt(MediaMetadata md, String pkg, String title, String artist, String album) {
        try {
            if (artUrl(md) != null) return;
            if (MediaBridge.takeArtLost()) lastArtSig = "";
            final Bitmap bmp = artBitmap(md);
            final String uri = bmp != null ? null : first(md.getString(MediaMetadata.METADATA_KEY_ART_URI),
                    md.getString(MediaMetadata.METADATA_KEY_ALBUM_ART_URI), md.getString(MediaMetadata.METADATA_KEY_DISPLAY_ICON_URI));
            if (bmp == null && uri == null) return;
            String sig = pkg + "|" + title + "|" + artist + "|" + album + "|"
                    + (bmp != null ? bmp.getWidth() + "x" + bmp.getHeight() + ":" + bmp.getGenerationId() : uri);
            if (sig.equals(lastArtSig)) return;
            lastArtSig = sig;
            final JSONObject o = new JSONObject();
            o.put("app", pkg);
            o.put("title", title);
            o.put("artist", artist);
            o.put("album", album);
            art.execute(() -> {
                try {
                    Bitmap src = bmp != null ? bmp : loadUri(uri);
                    if (src == null) return;
                    o.put("art_b64", encode(src));
                    MediaBridge.pushArt(o.toString());
                } catch (Throwable e) {
                    Log.w(TAG, "cover failed: " + e);
                }
            });
        } catch (Exception e) {
            Log.w(TAG, "cover: " + e);
        }
    }

    private Bitmap loadUri(String uri) {
        try (InputStream in = context.getContentResolver().openInputStream(Uri.parse(uri))) {
            return in == null ? null : BitmapFactory.decodeStream(in);
        } catch (Exception e) {
            return null;
        }
    }

    private static String encode(Bitmap b) {
        float scale = Math.min(1f, 640f / Math.max(b.getWidth(), b.getHeight()));
        Bitmap soft = b;
        if (b.getConfig() == Bitmap.Config.HARDWARE) {   // can't be scaled or compressed as is
            soft = b.copy(Bitmap.Config.ARGB_8888, false);
            if (soft == null) return "";
        }
        Bitmap out = scale < 1f
                ? Bitmap.createScaledBitmap(soft, Math.max(1, Math.round(soft.getWidth() * scale)), Math.max(1, Math.round(soft.getHeight() * scale)), true)
                : soft;
        ByteArrayOutputStream bo = new ByteArrayOutputStream();
        out.compress(Bitmap.CompressFormat.JPEG, 88, bo);
        return Base64.encodeToString(bo.toByteArray(), Base64.NO_WRAP);
    }

    private void pushInactive() {
        if (inactiveSent) return;
        inactiveSent = true;
        lastState = "";
        MediaBridge.push(INACTIVE);
    }

    private static String first(String... values) {
        for (String v : values) {
            if (v != null && !v.trim().isEmpty()) return v.trim();
        }
        return null;
    }
}
