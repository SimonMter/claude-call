package app.voicebridge;

import android.app.*;
import android.content.*;
import android.content.pm.ServiceInfo;
import android.media.*;
import android.net.*;
import android.os.*;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.*;
import org.json.JSONObject;

/** Keeps the line to the PC open and rings when the PC says so. */
public class LineService extends Service {
    static final String DECLINE = "decline", SILENCE = "silence", TALKING = "talking", OVER = "over", HANGUP = "hangup";
    static final int ONGOING = 1, RINGING = 2, MISSED = 3;
    static volatile boolean connected;
    static volatile String ringing, talking;
    private long talkingSince;

    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService posts = Executors.newSingleThreadExecutor();
    private final Object wake = new Object();
    private volatile boolean running = true;
    private volatile HttpURLConnection line;
    private NotificationManager notes;
    private ConnectivityManager.NetworkCallback network;
    private final Runnable ringTimeout = () -> stopRinging(ringing, true);

    static void start(Context c) { c.startForegroundService(new Intent(c, LineService.class)); }

    @Override public IBinder onBind(Intent i) { return null; }

    @Override public void onCreate() {
        notes = getSystemService(NotificationManager.class);
        NotificationChannel quiet = new NotificationChannel("line", "Connection to your PC", NotificationManager.IMPORTANCE_MIN);
        NotificationChannel calls = new NotificationChannel("calls", "Calls from Claude", NotificationManager.IMPORTANCE_HIGH);
        calls.setSound(RingtoneManager.getDefaultUri(RingtoneManager.TYPE_RINGTONE), new AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_NOTIFICATION_RINGTONE).setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION).build());
        calls.setVibrationPattern(new long[] {0, 900, 700});
        calls.enableVibration(true);
        calls.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
        // Used when the call screen opens by itself: same ringtone, but no pop-up on top of it.
        NotificationChannel open = new NotificationChannel("calls_open", "Calls while the phone is in use", NotificationManager.IMPORTANCE_DEFAULT);
        open.setSound(calls.getSound(), calls.getAudioAttributes());
        open.setVibrationPattern(calls.getVibrationPattern());
        open.enableVibration(true);
        notes.createNotificationChannel(open);
        NotificationChannel missed = new NotificationChannel("missed", "Missed calls", NotificationManager.IMPORTANCE_DEFAULT);
        NotificationChannel current = new NotificationChannel("current", "Current call", NotificationManager.IMPORTANCE_LOW);
        current.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
        notes.createNotificationChannel(current);
        notes.createNotificationChannel(quiet);
        notes.createNotificationChannel(calls);
        notes.createNotificationChannel(missed);
        startForeground(ONGOING, ongoing(), ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        network = new ConnectivityManager.NetworkCallback() {
            @Override public void onAvailable(Network n) { synchronized (wake) { wake.notifyAll(); } }
        };
        getSystemService(ConnectivityManager.class).registerDefaultNetworkCallback(network);
        new Thread(this::holdLine, "line").start();
    }

    @Override public int onStartCommand(Intent i, int flags, int startId) {
        String action = i == null ? null : i.getAction();
        if (DECLINE.equals(action)) {
            String id = i.getStringExtra("id");
            post(id, "decline");
            stopRinging(id, false);
        } else if (SILENCE.equals(action)) {
            main.removeCallbacks(ringTimeout);
            ringing = null;
            notes.cancel(RINGING);
        } else if (TALKING.equals(action)) {
            main.removeCallbacks(ringTimeout);
            ringing = null;
            notes.cancel(RINGING);
            talking = i.getStringExtra("id");
            talkingSince = System.currentTimeMillis();
            showOngoing();
        } else if (OVER.equals(action)) {
            callOver();
        } else if (HANGUP.equals(action)) {
            post(i.getStringExtra("id"), "hangup");
            callOver();
            CallActivity.endCall();
        }
        return START_STICKY;
    }

    @Override public void onDestroy() {
        running = false;
        connected = false;
        getSystemService(ConnectivityManager.class).unregisterNetworkCallback(network);
        HttpURLConnection c = line;
        if (c != null) posts.execute(c::disconnect);
        posts.shutdown();
    }

    private void callOver() {
        if (talking == null) return;
        talking = null;
        showOngoing();
    }

    /** One permanent notification: the current call, or else the state of the line. */
    private void showOngoing() {
        int type = ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE;
        try {
            // The microphone type lets the call go on while another app is open.
            startForeground(ONGOING, ongoing(), talking == null ? type : type | ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE);
        } catch (RuntimeException e) {
            startForeground(ONGOING, ongoing(), type);
        }
    }

    private Notification ongoing() {
        if (talking != null) {
            int f = PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT;
            PendingIntent back = PendingIntent.getActivity(this, 5, callIntent(talking, false).putExtra("resume", true), f);
            PendingIntent hangUp = PendingIntent.getService(this, 6, new Intent(this, LineService.class).setAction(HANGUP).putExtra("id", talking), f);
            return new Notification.Builder(this, "current").setSmallIcon(R.drawable.small).setOngoing(true)
                .setStyle(Notification.CallStyle.forOngoingCall(claude(), hangUp)).setContentText("Tap to return to the call")
                .setCategory(Notification.CATEGORY_CALL).setVisibility(Notification.VISIBILITY_PUBLIC)
                .setUsesChronometer(true).setWhen(talkingSince).setShowWhen(true).setContentIntent(back)
                .setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE).build();
        }
        return new Notification.Builder(this, "line").setSmallIcon(R.drawable.small).setOngoing(true)
            .setContentTitle(connected ? "Claude can call you" : "Not connected to your PC")
            .setContentIntent(PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE)).build();
    }

    private void setConnected(boolean now) {
        if (connected == now) return;
        connected = now;
        if (talking == null) notes.notify(ONGOING, ongoing());
    }

    private Person claude() {
        return new Person.Builder().setName("Claude").setImportant(true)
            .setIcon(android.graphics.drawable.Icon.createWithResource(this, R.drawable.icon)).build();
    }

    private void holdLine() {
        long pause = 2000;
        while (running) {
            try {
                HttpURLConnection c = line = (HttpURLConnection) new URL(Config.URL + "/phone").openConnection();
                c.setConnectTimeout(10000);
                c.setReadTimeout(100000);  // the PC sends something every 45 seconds
                try (BufferedReader in = new BufferedReader(new InputStreamReader(c.getInputStream(), StandardCharsets.UTF_8))) {
                    for (String text; running && (text = in.readLine()) != null; ) {
                        setConnected(true);
                        pause = 2000;
                        JSONObject event = new JSONObject(text);
                        main.post(() -> handle(event));
                    }
                } finally { c.disconnect(); }
            } catch (Exception e) {
                android.util.Log.i("Voicebridge", "line: " + e);
            }
            setConnected(false);
            synchronized (wake) {
                try { if (running) wake.wait(pause); } catch (InterruptedException e) { return; }
            }
            pause = Math.min(pause * 2, 60000);
        }
    }

    private void handle(JSONObject e) {
        String id = e.optString("id");
        switch (e.optString("type")) {
            case "ring" -> ring(id, e.optString("about"));
            case "hello" -> { if (talking != null && !talking.equals(e.optString("call"))) callOver(); }
            case "cancel" -> { if (id.equals(talking)) callOver(); if (id.equals(ringing)) stopRinging(id, e.optBoolean("missed")); }
            case "accepted" -> { if (id.equals(ringing) && !CallActivity.accepted) stopRinging(id, false); }
            default -> { }
        }
    }

    private Intent callIntent(String id, boolean accept) {
        return new Intent(this, CallActivity.class).putExtra("id", id).putExtra("accept", accept)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_NO_USER_ACTION);
    }

    private void ring(String id, String about) {
        if (id.equals(ringing)) return;
        getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "voicebridge:ring").acquire(15000);
        ringing = id;
        CallActivity.accepted = false;
        int f = PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT;
        PendingIntent open = PendingIntent.getActivity(this, 1, callIntent(id, false), f);
        PendingIntent accept = PendingIntent.getActivity(this, 2, callIntent(id, true), f);
        PendingIntent decline = PendingIntent.getService(this, 3, new Intent(this, LineService.class).setAction(DECLINE).putExtra("id", id), f);
        // On a locked phone Android opens the call screen. On one in use it only shows a pop-up,
        // unless this app may appear on top: then the screen is opened here.
        boolean inUse = getSystemService(PowerManager.class).isInteractive() && !getSystemService(KeyguardManager.class).isKeyguardLocked();
        boolean openNow = inUse && android.provider.Settings.canDrawOverlays(this);
        Notification n = new Notification.Builder(this, openNow ? "calls_open" : "calls").setSmallIcon(R.drawable.small)
            .setStyle(Notification.CallStyle.forIncomingCall(claude(), decline, accept)).setContentText(about)
            .setCategory(Notification.CATEGORY_CALL).setVisibility(Notification.VISIBILITY_PUBLIC)
            .setOngoing(true).setContentIntent(open).setFullScreenIntent(open, true).build();
        n.flags |= Notification.FLAG_INSISTENT;  // keep ringing until answered
        notes.cancel(MISSED);
        notes.notify(RINGING, n);
        if (openNow) startActivity(callIntent(id, false));
        main.removeCallbacks(ringTimeout);
        main.postDelayed(ringTimeout, 60000);
        // Without notification permission nothing is shown, so let the PC use its fallback.
        if (notes.areNotificationsEnabled()) post(id, "ringing");
    }

    private void stopRinging(String id, boolean missed) {
        main.removeCallbacks(ringTimeout);
        ringing = null;
        notes.cancel(RINGING);
        CallActivity.stopRinging(id);
        if (missed) notes.notify(MISSED, new Notification.Builder(this, "missed").setSmallIcon(R.drawable.small)
            .setContentTitle("Missed call from Claude").setContentText("Tap to read what it said").setAutoCancel(true)
            .setContentIntent(PendingIntent.getActivity(this, 4, new Intent(Intent.ACTION_VIEW, Uri.parse(Config.URL + "/")), PendingIntent.FLAG_IMMUTABLE)).build());
    }

    private void post(String id, String action) { posts.execute(() -> send("/call", "{\"id\":" + JSONObject.quote(id) + ",\"action\":\"" + action + "\"}")); }

    /** Returns the HTTP status, or -1 when the PC cannot be reached. */
    static int send(String path, String json) {
        return request(path, json, null);
    }

    static String get(String path) {
        StringBuilder body = new StringBuilder();
        return request(path, null, body) == 200 ? body.toString() : null;
    }

    private static int request(String path, String json, StringBuilder answer) {
        try {
            HttpURLConnection c = (HttpURLConnection) new URL(Config.URL + path).openConnection();
            c.setConnectTimeout(8000);
            c.setReadTimeout(8000);
            if (json != null) {
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                try (OutputStream out = c.getOutputStream()) { out.write(json.getBytes(StandardCharsets.UTF_8)); }
            }
            int code = c.getResponseCode();
            if (answer != null && code == 200) try (InputStream in = c.getInputStream()) { answer.append(new String(in.readAllBytes(), StandardCharsets.UTF_8)); }
            c.disconnect();
            return code;
        } catch (IOException e) { return -1; }
    }
}
