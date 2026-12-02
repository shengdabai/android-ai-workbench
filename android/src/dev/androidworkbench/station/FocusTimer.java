package dev.androidworkbench.station;

import android.app.AlarmManager;
import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.SystemClock;

import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public final class FocusTimer extends BroadcastReceiver {
    private static final String PREFS = "focus_timer";
    private static final String TOKEN = "token";
    private static final String END = "end_elapsed_ms";
    private static final String MINUTES = "minutes";
    private static final String FINISHED = "finished";
    private static final String FINISH = "dev.androidworkbench.station.FOCUS_FINISH";
    private static final int ALARM_REQUEST = 147;
    private static final int OPEN_REQUEST = 148;
    private static final int NOTIFICATION_ID = 149;
    private static final ExecutorService WORKER = Executors.newSingleThreadExecutor();

    interface Reply {
        void complete(String error);
    }

    static final class State {
        final String token;
        final long end;
        final int minutes;
        final boolean finished;

        State(SharedPreferences prefs) {
            token = prefs.getString(TOKEN, null);
            end = prefs.getLong(END, 0);
            minutes = prefs.getInt(MINUTES, 0);
            finished = prefs.getBoolean(FINISHED, false);
        }

        boolean active() {
            return token != null;
        }

        long remainingMillis() {
            return Math.max(0, end - SystemClock.elapsedRealtime());
        }
    }

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    static State state(Context context) {
        return new State(prefs(context));
    }

    private static PendingIntent alarmIntent(Context context, String token, int flags) {
        Intent intent = new Intent(context, FocusTimer.class).setAction(FINISH);
        if (token != null) intent.putExtra(TOKEN, token);
        return PendingIntent.getBroadcast(context, ALARM_REQUEST, intent,
                flags | PendingIntent.FLAG_IMMUTABLE);
    }

    private static AlarmManager alarms(Context context) {
        return (AlarmManager) context.getSystemService(Context.ALARM_SERVICE);
    }

    private static NotificationManager notifications(Context context) {
        return (NotificationManager) context.getSystemService(Context.NOTIFICATION_SERVICE);
    }

    private static void cancelAlarm(Context context) {
        PendingIntent pending = alarmIntent(context, null, PendingIntent.FLAG_NO_CREATE);
        if (pending == null) return;
        alarms(context).cancel(pending);
        pending.cancel();
    }

    static void start(Context context, int minutes, Reply reply) {
        Context app = context.getApplicationContext();
        WORKER.execute(() -> {
            if (state(app).active()) {
                reply.complete("已有专注计时。请先停止，再选择时长。");
                return;
            }
            if (minutes != 1 && minutes != 5 && minutes != 25) {
                reply.complete("请选择 1、5 或 25 分钟。");
                return;
            }
            String token = UUID.randomUUID().toString();
            long end = SystemClock.elapsedRealtime() + minutes * 60_000L;
            if (!prefs(app).edit().clear().putString(TOKEN, token).putLong(END, end)
                    .putInt(MINUTES, minutes).commit()) {
                prefs(app).edit().clear().apply();
                reply.complete("无法保存计时，请重试。");
                return;
            }
            try {
                PendingIntent pending = alarmIntent(app, token, PendingIntent.FLAG_CANCEL_CURRENT);
                alarms(app).setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, end, pending);
            } catch (SecurityException | IllegalStateException error) {
                cancelAlarm(app);
                prefs(app).edit().clear().apply();
                reply.complete("系统无法设置专注提醒，请重试。");
                return;
            }
            notifications(app).cancel(NOTIFICATION_ID);
            reply.complete(null);
        });
    }

    static void cancel(Context context, Reply reply) {
        Context app = context.getApplicationContext();
        WORKER.execute(() -> {
            boolean saved = prefs(app).edit().clear().commit();
            cancelAlarm(app);
            notifications(app).cancel(NOTIFICATION_ID);
            reply.complete(saved ? null : "提醒已取消，无法保存计时状态。");
        });
    }

    static void restore(Context context, Reply reply) {
        Context app = context.getApplicationContext();
        WORKER.execute(() -> {
            State timer = state(app);
            if (timer.active()) {
                PendingIntent pending = alarmIntent(app, null, PendingIntent.FLAG_NO_CREATE);
                if (pending == null) {
                    prefs(app).edit().clear().apply();
                    reply.complete("上次计时被系统中断。请选择时长重新开始。");
                    return;
                } else if (timer.remainingMillis() == 0) {
                    finish(app, timer.token);
                } else {
                    try {
                        // A pending intent can outlive the scheduled alarm. Setting the same
                        // intent again replaces any alarm that is still present.
                        alarms(app).setExactAndAllowWhileIdle(
                                AlarmManager.ELAPSED_REALTIME_WAKEUP, timer.end, pending);
                    } catch (SecurityException | IllegalStateException error) {
                        cancelAlarm(app);
                        prefs(app).edit().clear().apply();
                        reply.complete("无法恢复后台提醒。请重新开始计时。");
                        return;
                    }
                }
            }
            reply.complete(null);
        });
    }

    private static void finish(Context context, String token) {
        State timer = state(context);
        if (token == null || !token.equals(timer.token) || timer.remainingMillis() > 0) return;
        prefs(context).edit().clear().putInt(MINUTES, timer.minutes).putBoolean(FINISHED, true).commit();
        cancelAlarm(context);
        Intent open = new Intent(context, ToolsActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent link = PendingIntent.getActivity(context, OPEN_REQUEST, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Notification note = new Notification.Builder(context)
                .setSmallIcon(android.R.drawable.ic_lock_idle_alarm)
                .setContentTitle("专注结束")
                .setContentText(timer.minutes + " 分钟专注完成")
                .setContentIntent(link)
                .setDefaults(Notification.DEFAULT_SOUND)
                .setCategory(Notification.CATEGORY_REMINDER)
                .setAutoCancel(true)
                .build();
        notifications(context).notify(NOTIFICATION_ID, note);
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        if (!FINISH.equals(intent.getAction())) return;
        PendingResult pending = goAsync();
        Context app = context.getApplicationContext();
        String token = intent.getStringExtra(TOKEN);
        WORKER.execute(() -> {
            try {
                finish(app, token);
            } finally {
                pending.finish();
            }
        });
    }
}
