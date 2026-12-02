package dev.androidworkbench.station;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.SystemClock;
import android.util.Log;

import org.json.JSONObject;

public final class CommandReceiver extends BroadcastReceiver {
    private static final String ACTION = "dev.androidworkbench.station.COMMAND";
    static final String INBOX_RECEIPT = "inbox_receipt";
    static final String DESK_SESSION = "desk_session";
    static final String DESK_STATE = "desk_state";
    static final String DESK_ACK = "desk_ack";
    static final String DESK_MESSAGE = "desk_message";
    static final long DESK_TTL_MS = 12000;
    private static long lastDeskHeartbeat = -1;
    private static long deskConnectedSince = -1;

    @Override
    public void onReceive(Context context, Intent intent) {
        if (!ACTION.equals(intent.getAction())) return;
        String command = intent.getStringExtra("command");
        if ("desk-status".equals(command)) {
            try {
                updateDeskStatus(context, intent);
                setResultCode(1);
            } catch (RuntimeException error) {
                setResultCode(0);
            }
            return;
        }
        String id = intent.getStringExtra("id");
        if (id == null || !id.matches("[a-f0-9]{32}")) return;
        if ("capture".equals(command)) {
            PendingResult pending = goAsync();
            CameraCapture.capture(context, id, intent.getIntExtra("camera", 0),
                    intent.getBooleanExtra("document", false), (reply, error) -> {
                try {
                    writeReply(context, id, reply, error);
                } finally {
                    pending.finish();
                }
            });
            return;
        }
        try {
            if ("info".equals(command)) {
                writeReply(context, id, StationInfo.read(context), null);
            } else if ("display".equals(command)) {
                SharedPreferences.Editor display = context
                        .getSharedPreferences(StationInfo.PREFS, Context.MODE_PRIVATE).edit();
                updateText(intent, display, "quota", 768);
                updateText(intent, display, "message", 300);
                String receipt = intent.getStringExtra(INBOX_RECEIPT);
                if (receipt != null) {
                    if (!receipt.matches("(received|retained|unconfirmed):[a-f0-9]{32}")) {
                        throw new IllegalArgumentException("收件回执格式无效");
                    }
                    display.putString(INBOX_RECEIPT, receipt);
                }
                if (!display.commit()) throw new IllegalStateException("无法保存显示内容");
                writeReply(context, id, StationFiles.result(true), null);
            } else {
                throw new IllegalArgumentException("未知指令");
            }
        } catch (Exception error) {
            writeReply(context, id, null, error);
        }
    }

    static boolean hasFreshDeskHeartbeat(long now) {
        return lastDeskHeartbeat >= 0 && now >= lastDeskHeartbeat
                && now - lastDeskHeartbeat < DESK_TTL_MS;
    }

    static boolean deskConnectionCovers(long requestTime) {
        return requestTime >= deskConnectedSince;
    }

    private static void markDeskHeartbeat(long seen) {
        if (lastDeskHeartbeat < 0 || seen < lastDeskHeartbeat || seen - lastDeskHeartbeat >= DESK_TTL_MS) {
            deskConnectedSince = seen;
        }
        lastDeskHeartbeat = seen;
    }

    private static void updateDeskStatus(Context context, Intent intent) {
        String session = intent.getStringExtra(DESK_SESSION);
        String state = intent.getStringExtra(DESK_STATE);
        String ack = intent.getStringExtra(DESK_ACK);
        String message = intent.getStringExtra(DESK_MESSAGE);
        if (!isDeskId(session) || !isDeskState(state)
                || ack == null || (!ack.isEmpty() && !isDeskId(ack))
                || (intent.hasExtra(DESK_MESSAGE) && message == null)) {
            throw new IllegalArgumentException("Mac 工作台状态字段无效");
        }
        String detail = message == null ? "" : cleanText(message, 180);
        SharedPreferences display = context.getSharedPreferences(StationInfo.PREFS, Context.MODE_PRIVATE);
        if (!session.equals(display.getString(DESK_SESSION, ""))
                || !state.equals(display.getString(DESK_STATE, ""))
                || !ack.equals(display.getString(DESK_ACK, ""))
                || !detail.equals(display.getString(DESK_MESSAGE, ""))) {
            display.edit().putString(DESK_SESSION, session)
                    .putString(DESK_STATE, state)
                    .putString(DESK_ACK, ack)
                    .putString(DESK_MESSAGE, detail)
                    .apply();
        }
        markDeskHeartbeat(SystemClock.elapsedRealtime());
    }

    static boolean isDeskId(String value) {
        return value != null && value.matches("[a-f0-9]{32}");
    }

    private static boolean isDeskState(String state) {
        return state != null && state.matches("ready|starting|running|stopping|manual|error");
    }

    private static void updateText(Intent intent, SharedPreferences.Editor display, String name, int limit) {
        String value = intent.getStringExtra(name);
        if (value != null) display.putString(name, cleanText(value, limit));
    }

    private static String cleanText(String value, int limit) {
        String cleaned = value.replaceAll("[\\p{Cc}&&[^\\n]]", "").trim();
        int end = cleaned.offsetByCodePoints(0, Math.min(limit, cleaned.codePointCount(0, cleaned.length())));
        return cleaned.substring(0, end);
    }

    private static void writeReply(Context context, String id, JSONObject reply, Exception error) {
        try {
            if (error != null) {
                String message = error.getMessage();
                if (message == null || message.isEmpty()) message = error.getClass().getSimpleName();
                reply = StationFiles.result(false).put("error", message);
            }
            StationFiles.reply(context, id, reply);
            StationFiles.prune(context, "[a-f0-9]{32}\\.json", 32);
        } catch (Exception failure) {
            Log.e("AndroidWorkbench", "Unable to save response", failure);
        }
    }
}
