package app.voicebridge;

import android.Manifest;
import android.app.*;
import android.content.*;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.*;
import android.provider.Settings;
import android.view.*;
import android.webkit.*;
import android.widget.*;
import org.json.*;

/** Recent calls, Claude sessions, messages and settings. The page comes from the PC; this adds what only an app can do. */
public class MainActivity extends Activity {
    private WebView web;
    private View offline;
    private boolean failed, resumed;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Runnable retry = new Runnable() { @Override public void run() { if (resumed) { failed = false; web.loadUrl(Config.URL + "/"); } } };

    @Override protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        web = CallActivity.pageView(this);
        web.addJavascriptInterface(new Shell(), "Shell");
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) { return !CallActivity.ours(r.getUrl()); }
            @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) { if (r.isForMainFrame()) lost(); }
            @Override public void onReceivedHttpError(WebView v, WebResourceRequest r, WebResourceResponse e) { if (r.isForMainFrame()) lost(); }
            @Override public void onPageFinished(WebView v, String url) { if (!failed) { offline.setVisibility(View.GONE); web.setVisibility(View.VISIBLE); } }
        });
        web.setVisibility(View.INVISIBLE);
        FrameLayout all = new FrameLayout(this);
        all.addView(web, new FrameLayout.LayoutParams(-1, -1));
        TextView t = new TextView(this);
        t.setText("Connecting to your PC…");
        t.setTextSize(18);
        t.setTextColor(0xfff7f1ec);
        t.setGravity(Gravity.CENTER);
        int side = Math.round(32 * getResources().getDisplayMetrics().density);
        t.setPadding(side, side, side, side);
        offline = t;
        all.addView(t, new FrameLayout.LayoutParams(-1, -1));
        setContentView(all);
        web.loadUrl(Config.URL + "/");
        LineService.start(this);
    }

    private void lost() {
        failed = true;
        ((TextView) offline).setText("Your PC cannot be reached.\n\nCheck that Tailscale is on and that the PC is running. This screen reconnects by itself.");
        offline.setVisibility(View.VISIBLE);
        web.setVisibility(View.INVISIBLE);
        main.removeCallbacks(retry);
        main.postDelayed(retry, 3000);
    }

    @Override protected void onResume() { super.onResume(); resumed = true; web.onResume(); if (failed) { main.removeCallbacks(retry); main.post(retry); } }
    @Override protected void onPause() { super.onPause(); resumed = false; web.onPause(); main.removeCallbacks(retry); }
    @Override protected void onDestroy() { super.onDestroy(); web.destroy(); }

    private boolean has(String p) { return checkSelfPermission(p) == PackageManager.PERMISSION_GRANTED; }
    private void settings(String action) { startActivity(new Intent(action, Uri.parse("package:" + getPackageName()))); }
    private void call(Intent extras) { startActivity(extras.setClass(this, CallActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); }

    /** True if this was asked before. Android ignores repeated requests, so then open the settings page. */
    private boolean asked(String what) {
        SharedPreferences p = getPreferences(MODE_PRIVATE);
        boolean before = p.getBoolean(what, false);
        p.edit().putBoolean(what, true).apply();
        return before;
    }

    private class Shell {
        private void add(JSONArray list, boolean fine, String id, String title, String why) throws JSONException {
            if (!fine) list.put(new JSONObject().put("id", id).put("title", title).put("why", why));
        }

        /** What still has to be allowed on the phone. */
        @JavascriptInterface public String missing() throws JSONException {
            NotificationManager n = getSystemService(NotificationManager.class);
            JSONArray list = new JSONArray();
            add(list, n.areNotificationsEnabled(), "notifications", "Allow notifications", "Needed to ring");
            add(list, has(Manifest.permission.RECORD_AUDIO), "mic", "Allow the microphone", "Needed to hear you during a call");
            add(list, Build.VERSION.SDK_INT < 34 || n.canUseFullScreenIntent(), "fullscreen", "Allow full-screen calls", "Shows the call on the lock screen");
            add(list, Settings.canDrawOverlays(MainActivity.this), "ontop", "Allow appearing on top", "Shows the call while you use the phone. Find Claude in the list and turn it on");
            add(list, getSystemService(PowerManager.class).isIgnoringBatteryOptimizations(getPackageName()), "battery", "Allow running in the background", "Without this, Android cuts the connection");
            return list.toString();
        }

        @JavascriptInterface public void fix(String id) {
            main.post(() -> {
                switch (id) {
                    case "notifications" -> {
                        if (Build.VERSION.SDK_INT >= 33 && !asked(id)) requestPermissions(new String[] {Manifest.permission.POST_NOTIFICATIONS}, 1);
                        else startActivity(new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, getPackageName()));
                    }
                    case "mic" -> {
                        if (!asked(id)) requestPermissions(new String[] {Manifest.permission.RECORD_AUDIO}, 2);
                        else settings(Settings.ACTION_APPLICATION_DETAILS_SETTINGS);
                    }
                    case "fullscreen" -> settings(Settings.ACTION_MANAGE_APP_USE_FULL_SCREEN_INTENT);
                    case "ontop" -> settings(Settings.ACTION_MANAGE_OVERLAY_PERMISSION);
                    case "battery" -> settings(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
                }
            });
        }

        @JavascriptInterface public void dial(String pane, boolean btw) { main.post(() -> call(new Intent().putExtra("dial", pane).putExtra("btw", btw))); }
        @JavascriptInterface public void resume(String id) { main.post(() -> call(new Intent().putExtra("id", id).putExtra("resume", true))); }

        /** Rings after 5 seconds, so that there is time to lock the phone. */
        @JavascriptInterface public void testCall() {
            new Thread(() -> {
                SystemClock.sleep(5000);
                if (LineService.send("/call-me", "{}") != 200) main.post(() -> Toast.makeText(MainActivity.this, "Could not start the test call", Toast.LENGTH_LONG).show());
            }).start();
        }
    }
}
