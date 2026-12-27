package app.voicebridge;

import android.app.*;
import android.content.*;
import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.net.Uri;
import android.os.*;
import android.view.*;
import android.webkit.*;
import java.lang.ref.WeakReference;

/** The call screen. The page itself comes from the PC. */
public class CallActivity extends Activity {
    static volatile boolean accepted;
    private static WeakReference<CallActivity> open = new WeakReference<>(null);
    private WebView web;
    private String id;
    private boolean loudspeaker, routed;
    private AudioManager audio;
    private final Handler clock = new Handler(Looper.getMainLooper());
    // Again and again, because opening the microphone can move the sound back to the earpiece.
    private final Runnable route = new Runnable() {
        @Override public void run() { apply(); clock.postDelayed(this, 1000); }
    };

    @Override protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        open = new WeakReference<>(this);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        audio = getSystemService(AudioManager.class);
        setVolumeControlStream(AudioManager.STREAM_VOICE_CALL);  // the volume keys change the call, also in pauses
        web = pageView(this);
        web.addJavascriptInterface(new Bridge(), "Phone");
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) { return !ours(r.getUrl()); }
            @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) { silence(); finishAndRemoveTask(); }
            }
        });
        setContentView(web);
        load(getIntent());
    }

    /** A view for the PC's own pages. No other page may load in it, because these can use the microphone. */
    static WebView pageView(Activity a) {
        WebView web = new WebView(a);
        web.setBackgroundColor(a.getColor(R.color.background));
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setAllowFileAccess(false);
        web.setWebChromeClient(new WebChromeClient() {
            @Override public void onPermissionRequest(PermissionRequest r) {
                boolean mic = r.getResources().length == 1 && PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(r.getResources()[0]);
                if (mic && ours(r.getOrigin())) r.grant(r.getResources()); else r.deny();
            }
        });
        return web;
    }

    static boolean ours(Uri u) {
        Uri pc = Uri.parse(Config.URL);
        return "https".equals(u.getScheme()) && pc.getHost().equals(u.getHost());
    }

    @Override protected void onNewIntent(Intent i) { super.onNewIntent(i); load(i); }

    private void load(Intent i) {
        String next = i.getStringExtra("id");
        boolean accept = i.getBooleanExtra("accept", false);
        String dial = i.getStringExtra("dial");
        if (dial != null) {
            if (id != null) return;  // a call is already on screen
            id = "dial";
            accepted = true;
            web.loadUrl(Config.URL + "/call?dial=" + Uri.encode(dial) + (i.getBooleanExtra("btw", false) ? "&btw=1" : ""));
            return;
        }
        if (next == null) { finishAndRemoveTask(); return; }
        if (next.equals(id)) {  // already on screen, and Accept was pressed on the notification
            if (accept && !accepted) web.evaluateJavascript("accept()", null);
            return;
        }
        id = next;
        web.loadUrl(Config.URL + "/call?id=" + Uri.encode(id) + (i.getBooleanExtra("resume", false) ? "&resume=1" : accept ? "&accept=1" : ""));
    }

    private void silence() { startService(new Intent(this, LineService.class).setAction(LineService.SILENCE)); }

    private boolean headset() {
        for (AudioDeviceInfo d : audio.getAvailableCommunicationDevices()) {
            int t = d.getType();
            if (t == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || t == AudioDeviceInfo.TYPE_BLE_HEADSET || t == AudioDeviceInfo.TYPE_WIRED_HEADSET
                    || t == AudioDeviceInfo.TYPE_WIRED_HEADPHONES || t == AudioDeviceInfo.TYPE_USB_HEADSET) return true;
        }
        return false;
    }

    private void apply() {
        try {
            if (!loudspeaker) return;
            AudioDeviceInfo now = audio.getCommunicationDevice();
            if (now != null && now.getType() == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER) return;
            for (AudioDeviceInfo d : audio.getAvailableCommunicationDevices()) {
                if (d.getType() != AudioDeviceInfo.TYPE_BUILTIN_SPEAKER) continue;
                routed = true;
                audio.setMode(AudioManager.MODE_IN_COMMUNICATION);
                audio.setCommunicationDevice(d);
            }
        } catch (RuntimeException e) {  // a call without loudspeaker is better than no call
            android.util.Log.w("Voicebridge", "loudspeaker: " + e);
        }
    }

    private void leaveSpeaker() {
        clock.removeCallbacks(route);
        loudspeaker = false;
        if (!routed) return;
        routed = false;
        try {
            audio.clearCommunicationDevice();
            audio.setMode(AudioManager.MODE_NORMAL);
        } catch (RuntimeException e) {
            android.util.Log.w("Voicebridge", "loudspeaker: " + e);
        }
    }

    private void useSpeaker(boolean on) {
        leaveSpeaker();
        loudspeaker = on;
        if (on) route.run();
    }

    static void stopRinging(String id) {
        CallActivity a = open.get();
        if (a != null && !accepted && a.id != null && a.id.equals(id)) a.web.evaluateJavascript("stopRinging()", null);
    }

    static void endCall() {
        CallActivity a = open.get();
        if (a != null) a.web.evaluateJavascript("endCall()", null);
    }

    private void tell(String action, String call) {
        startService(new Intent(this, LineService.class).setAction(action).putExtra("id", call));
    }

    @Override public void onBackPressed() { moveTaskToBack(true); }

    @Override protected void onDestroy() {
        super.onDestroy();
        leaveSpeaker();
        if (open.get() == this) open.clear();
        web.destroy();
    }

    private class Bridge {
        /** "on", "off", or anything else to choose: the loudspeaker unless a headset is there. */
        @JavascriptInterface public boolean speaker(String wish) {
            boolean on = "on".equals(wish) || !"off".equals(wish) && !headset();
            runOnUiThread(() -> useSpeaker(on));
            return on;
        }
        @JavascriptInterface public void accepted(String call) {
            accepted = true;
            runOnUiThread(() -> { id = call; tell(LineService.TALKING, call); });
        }
        @JavascriptInterface public void ended() { runOnUiThread(() -> { silence(); tell(LineService.OVER, id); finishAndRemoveTask(); }); }
    }
}
