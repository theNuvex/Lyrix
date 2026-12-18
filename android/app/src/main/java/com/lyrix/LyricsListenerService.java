// SPDX-License-Identifier: GPL-3.0-only
package com.lyrix;

import android.content.ComponentName;
import android.service.notification.NotificationListenerService;

/**
 * Android only lets an app read media sessions once it has been given notification access, and that is granted to a
 * service like this one. Notifications themselves are never read. The actual work is in MediaWatcher.
 */
public class LyricsListenerService extends NotificationListenerService {

    @Override
    public void onListenerConnected() {
        MediaWatcher watcher = MediaWatcher.get(this);
        watcher.start();
        watcher.refreshNow();
    }

    @Override
    public void onListenerDisconnected() {
        requestRebind(new ComponentName(this, LyricsListenerService.class));
    }
}
