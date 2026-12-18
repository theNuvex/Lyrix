// SPDX-License-Identifier: GPL-3.0-only
package com.lyrix;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ComponentName;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Insets;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.service.notification.NotificationListenerService;
import android.util.Log;
import android.view.DisplayCutout;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.TextView;

import java.net.HttpURLConnection;
import java.net.URL;
import java.util.Locale;

/**
 * A full-screen WebView with the page the Python server in this app serves. "Starting" is shown until the server
 * answers, and a hint at the bottom if notification access is off.
 *
 * The window is edge to edge with transparent bars, so the page's colours also fill the status and navigation bar. The
 * page is told how much room the bars, the cutout and the keyboard take and keeps its content clear of them.
 */
public class MainActivity extends Activity {
    private static final String TAG = LyricsApp.TAG;
    private static final String URL_BASE = "http://127.0.0.1:" + LyricsApp.PORT + "/";
    private static final int BG = 0xFF0C0C12;           // the colour the page starts with

    private FrameLayout root;
    private WebView web;
    private TextView status;
    private TextView hint;
    private boolean pageRequested;
    private boolean askedThisRun;
    private boolean immersive;                          // "Hide status bar" in the page's settings
    private volatile String insets = "0,0,0,0,0";      // top, right, bottom, left, keyboard (css px)

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        setupEdgeToEdge();

        root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        createWebView();

        status = label("Starting...", 16, Color.WHITE);
        status.setOnClickListener(v -> { status.setText("Starting..."); waitForServer(); });
        FrameLayout.LayoutParams center = new FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER);
        root.addView(status, center);

        hint = label("Notification access is off, so I cannot see what is playing. Tap here to fix it.", 13, Color.WHITE);
        hint.setBackgroundColor(0xCC202020);
        hint.setPadding(40, 28, 40, 28);
        hint.setVisibility(View.GONE);
        hint.setOnClickListener(v -> showAccessDialog());
        root.addView(hint, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM));

        root.setOnApplyWindowInsetsListener(this::onInsets);
        setContentView(root);
        applyBars();
        root.requestApplyInsets();
        waitForServer();
    }

    private TextView label(String text, int sp, int color) {
        TextView t = new TextView(this);
        t.setText(text);
        t.setTextSize(sp);
        t.setTextColor(color);
        t.setGravity(Gravity.CENTER);
        t.setPadding(48, 24, 48, 24);
        return t;
    }

    // ------------------------------------------------------------------ the WebView

    private void createWebView() {
        web = new WebView(this);
        web.setBackgroundColor(BG);
        web.setOverScrollMode(View.OVER_SCROLL_NEVER);
        web.setVerticalScrollBarEnabled(false);
        web.setHorizontalScrollBarEnabled(false);
        web.setVisibility(View.INVISIBLE);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);                       // settings are in localStorage
        s.setMediaPlaybackRequiresUserGesture(false);       // the built-in player
        s.setUseWideViewPort(true);
        s.setTextZoom(100);
        s.setSupportZoom(false);
        s.setBuiltInZoomControls(false);
        s.setDisplayZoomControls(false);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        if (Build.VERSION.SDK_INT >= 26) web.setRendererPriorityPolicy(WebView.RENDERER_PRIORITY_IMPORTANT, true);
        web.addJavascriptInterface(new JsBridge(), "Android");
        web.setWebChromeClient(new WebChromeClient());
        web.setWebViewClient(new Client());
        root.addView(web, 0, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
    }

    private final class Client extends WebViewClient {
        @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
            Uri u = r.getUrl();
            if ("127.0.0.1".equals(u.getHost())) return false;
            try { startActivity(new Intent(Intent.ACTION_VIEW, u)); } catch (Exception ignored) { }
            return true;
        }

        @Override public void onPageFinished(WebView v, String url) {
            pushInsets();
        }

        @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
            if (r.isForMainFrame()) {
                web.setVisibility(View.INVISIBLE);
                status.setText("Could not reach the lyrics server.\nTap to try again.");
                status.setVisibility(View.VISIBLE);
            }
        }

        /** Android can take the page's process away (memory, a WebView update). make a new WebView instead of dying with it */
        @Override public boolean onRenderProcessGone(WebView v, RenderProcessGoneDetail detail) {
            Log.w(TAG, "the page's process is gone (crashed: " + (Build.VERSION.SDK_INT >= 26 && detail.didCrash()) + "), starting a new one");
            if (v == web) {
                root.removeView(web);
                web.destroy();
                pageRequested = false;
                createWebView();
                status.setText("Starting...");
                status.setVisibility(View.VISIBLE);
                waitForServer();
            }
            return true;
        }
    }

    /** what the page can ask the app for */
    private final class JsBridge {
        @JavascriptInterface public String insets() { return insets; }

        @JavascriptInterface public void setImmersive(final boolean on) {
            runOnUiThread(() -> { immersive = on; applyBars(); });
        }
    }

    /** waits until the Python server answers, then loads the page */
    private void waitForServer() {
        new Thread(() -> {
            long end = System.currentTimeMillis() + 120_000;
            while (System.currentTimeMillis() < end) {
                try {
                    HttpURLConnection c = (HttpURLConnection) new URL(URL_BASE + "api/config").openConnection();
                    c.setConnectTimeout(800);
                    c.setReadTimeout(2000);
                    int code = c.getResponseCode();
                    c.disconnect();
                    if (code == 200) {
                        runOnUiThread(this::showPage);
                        return;
                    }
                } catch (Exception ignored) { }
                try { Thread.sleep(400); } catch (InterruptedException e) { return; }
            }
            runOnUiThread(() -> status.setText("The lyrics server did not start.\nTap to try again."));
        }, "wait-for-server").start();
    }

    private void showPage() {
        if (isFinishing() || isDestroyed()) return;
        status.setVisibility(View.GONE);
        web.setVisibility(View.VISIBLE);
        if (!pageRequested) {
            pageRequested = true;
            web.loadUrl(URL_BASE);
        } else {
            web.reload();
        }
    }

    // ------------------------------------------------------------------ lifecycle

    @Override
    protected void onStart() {
        super.onStart();
        web.onResume();
        web.resumeTimers();
        if (hasListenerAccess() && Build.VERSION.SDK_INT >= 24) {
            // some phones don't bring the listener back after the app was swiped away, so ask
            NotificationListenerService.requestRebind(new ComponentName(this, LyricsListenerService.class));
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        applyBars();
        boolean ok = hasListenerAccess();
        hint.setVisibility(ok ? View.GONE : View.VISIBLE);
        if (!ok && !askedThisRun) {
            askedThisRun = true;
            showAccessDialog();
        }
        web.evaluateJavascript("window.lyrixResume&&lyrixResume()", null);   // position right now
        MediaBridge.requestRefresh(this);                                       // and look at the players again
    }

    @Override
    protected void onStop() {
        web.onPause();
        super.onStop();
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        // close what the page has open (settings, search...) first, leave only when nothing is
        web.evaluateJavascript("window.lyrixBack?lyrixBack():false", value -> {
            if (!"true".equals(value)) moveTaskToBack(true);                    // keeps the process (and the server) alive
        });
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) applyBars();
    }

    @Override
    protected void onDestroy() {
        if (web != null) {
            root.removeView(web);
            web.destroy();
        }
        super.onDestroy();
    }

    // ------------------------------------------------------------------ notification access

    private boolean hasListenerAccess() {
        String enabled = Settings.Secure.getString(getContentResolver(), "enabled_notification_listeners");
        if (enabled == null) return false;
        ComponentName me = new ComponentName(this, LyricsListenerService.class);
        for (String part : enabled.split(":")) {
            ComponentName c = ComponentName.unflattenFromString(part);
            if (c != null && c.equals(me)) return true;
        }
        return false;
    }

    private void showAccessDialog() {
        new AlertDialog.Builder(this)
                .setTitle("Allow notification access")
                .setMessage("Lyrix needs notification access to see which song is playing in Spotify, YouTube Music, "
                        + "Chrome and other players. It does not read your notifications.\n\n"
                        + "If the switch is greyed out (Android 13 and newer): open App info, tap the three dots at the top "
                        + "right, choose \"Allow restricted settings\", then come back and turn the switch on.")
                .setPositiveButton("Notification access", (d, w) -> {
                    try { startActivity(new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)); } catch (Exception ignored) { }
                })
                .setNeutralButton("App info", (d, w) -> {
                    Intent i = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + getPackageName()));
                    try { startActivity(i); } catch (Exception ignored) { }
                })
                .setNegativeButton("Later", null)
                .show();
    }

    // ------------------------------------------------------------------ system bars

    /** draw behind the status bar, the navigation bar and the camera cutout, with both bars transparent */
    @SuppressWarnings("deprecation")
    private void setupEdgeToEdge() {
        Window w = getWindow();
        w.addFlags(WindowManager.LayoutParams.FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS);
        w.setStatusBarColor(Color.TRANSPARENT);
        w.setNavigationBarColor(Color.TRANSPARENT);
        if (Build.VERSION.SDK_INT >= 29) {
            w.setStatusBarContrastEnforced(false);          // no grey scrim behind the bars
            w.setNavigationBarContrastEnforced(false);
        }
        if (Build.VERSION.SDK_INT >= 28) {
            WindowManager.LayoutParams p = w.getAttributes();
            p.layoutInDisplayCutoutMode = Build.VERSION.SDK_INT >= 30
                    ? WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
                    : WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
            w.setAttributes(p);
        }
        if (Build.VERSION.SDK_INT >= 30) {
            w.setDecorFitsSystemWindows(false);
        }
    }

    /** shows or hides the bars ("Hide status bar") and keeps their icons light */
    @SuppressWarnings("deprecation")
    private void applyBars() {
        Window w = getWindow();
        if (Build.VERSION.SDK_INT >= 30) {
            WindowInsetsController c = w.getInsetsController();
            if (c == null) return;
            c.setSystemBarsAppearance(0, WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS);
            if (immersive) {
                c.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                c.hide(WindowInsets.Type.systemBars());
            } else {
                c.show(WindowInsets.Type.systemBars());
            }
        } else {
            int f = View.SYSTEM_UI_FLAG_LAYOUT_STABLE | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION;
            if (immersive) f |= View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY;
            w.getDecorView().setSystemUiVisibility(f);
        }
    }

    /** room taken by the bars, the cutout and the keyboard: given to the page, also used to place the hint */
    @SuppressWarnings("deprecation")
    private WindowInsets onInsets(View v, WindowInsets wi) {
        int t, r, b, l, kb;
        if (Build.VERSION.SDK_INT >= 30) {
            Insets bars = wi.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            Insets ime = wi.getInsets(WindowInsets.Type.ime());
            t = bars.top; r = bars.right; b = bars.bottom; l = bars.left;
            kb = ime.bottom > b ? ime.bottom : 0;
        } else {
            t = wi.getSystemWindowInsetTop(); r = wi.getSystemWindowInsetRight(); l = wi.getSystemWindowInsetLeft();
            b = wi.getStableInsetBottom();
            int all = wi.getSystemWindowInsetBottom();
            kb = all > b ? all : 0;                         // anything above the nav bar is the keyboard
            if (Build.VERSION.SDK_INT >= 28) {
                DisplayCutout dc = wi.getDisplayCutout();
                if (dc != null) {
                    t = Math.max(t, dc.getSafeInsetTop()); r = Math.max(r, dc.getSafeInsetRight());
                    l = Math.max(l, dc.getSafeInsetLeft()); b = Math.max(b, dc.getSafeInsetBottom());
                }
            }
        }
        float d = getResources().getDisplayMetrics().density;
        insets = String.format(Locale.US, "%.1f,%.1f,%.1f,%.1f,%.1f", t / d, r / d, b / d, l / d, kb / d);
        FrameLayout.LayoutParams lp = (FrameLayout.LayoutParams) hint.getLayoutParams();
        lp.bottomMargin = b;
        lp.leftMargin = l;
        lp.rightMargin = r;
        hint.setLayoutParams(lp);
        pushInsets();
        return wi;
    }

    private void pushInsets() {
        if (web != null) web.evaluateJavascript("window.lyrixInsets&&lyrixInsets(" + insets + ")", null);
    }
}
