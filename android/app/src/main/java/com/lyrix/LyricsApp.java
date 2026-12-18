// SPDX-License-Identifier: GPL-3.0-only
package com.lyrix;

import android.app.Application;
import android.util.Log;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

/** Starts Python, the server and the media watcher as soon as the process exists, with or without a screen. */
public class LyricsApp extends Application {
    public static final int PORT = 8765;
    static final String TAG = "Lyrix";

    @Override
    public void onCreate() {
        super.onCreate();
        if (!Python.isStarted()) {
            Python.start(new AndroidPlatform(this));
        }
        MediaWatcher.get(this).start();
        final String dataDir = getFilesDir().getAbsolutePath();
        Thread server = new Thread(() -> {
            // should run as long as the process does. if it stops anyway (crash, port still held), start it again
            while (true) {
                try {
                    Python.getInstance().getModule("android_main").callAttr("start", PORT, dataDir);
                } catch (Throwable e) {
                    Log.e(TAG, "the lyrics server stopped", e);
                }
                try {
                    Thread.sleep(2000);
                } catch (InterruptedException e) {
                    return;
                }
            }
        }, "lyrics-server");
        server.setDaemon(true);
        server.start();
    }
}
