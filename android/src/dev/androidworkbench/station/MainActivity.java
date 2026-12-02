package dev.androidworkbench.station;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.Typeface;
import android.media.AudioManager;
import android.media.MediaRecorder;
import android.os.Bundle;
import android.os.Handler;
import android.os.SystemClock;
import android.text.InputType;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

public final class MainActivity extends Activity {
    private static final int INK = Color.rgb(235, 241, 244);
    private static final int MUTED = Color.rgb(158, 184, 191);
    private static final int ACCENT = Color.rgb(150, 224, 197);
    private static final int MIN_RECORDING_MS = 350;
    private static final int MAX_RECORDING_MS = 12000;
    private static final int QUICK_ACTION_DEBOUNCE_MS = 900;
    private static final int NOTE_QUEUE_LIMIT = 6;
    private static final int DESK_QUEUE_LIMIT = 4;
    private static final int DESK_REFRESH_MS = 500;
    private static final int SCAN_REFRESH_MS = 1500;
    private static final String START_DESK = "启动 Mac 工作台";
    private static final String STOP_DESK = "停止 Mac 工作台";

    private enum RecordingKind {
        VOICE("voice", "按住说话"),
        NOTE("note", "按住录速记");

        final String prefix;
        final String label;

        RecordingKind(String prefix, String label) {
            this.prefix = prefix;
            this.label = label;
        }
    }

    private final Handler handler = new Handler();
    private final Runnable startVolumeRecording = () -> {
        if (this.volumeHeld && hasWindowFocus()) {
            volumeUsed = true;
            startRecording(RecordingKind.VOICE);
        }
    };
    private final Runnable stopAtLimit = () -> finishRecording(hasWindowFocus());
    private final Runnable refreshScanQueue = this::showScanQueue;
    private final Runnable refreshInfo = new Runnable() {
        @Override
        public void run() {
            showInfo();
            handler.postDelayed(this, 30000);
        }
    };
    private final Runnable refreshDesk = new Runnable() {
        @Override
        public void run() {
            showDeskStatus();
            handler.postDelayed(this, DESK_REFRESH_MS);
        }
    };
    private final SharedPreferences.OnSharedPreferenceChangeListener changed =
            (prefs, key) -> {
                if ("quota".equals(key) || "message".equals(key)) showDisplay();
                if (CommandReceiver.INBOX_RECEIPT.equals(key)) showScanQueue();
            };

    private SharedPreferences display;
    private TextView deskStatus;
    private Button deskButton;
    private String deskAction;
    private String deskPendingId;
    private String deskPendingSession;
    private String deskPendingAction;
    private long deskPendingAt;
    private long deskLastSentAt = -QUICK_ACTION_DEBOUNCE_MS;
    private String deskNotice = "";
    private long deskNoticeUntil;
    private TextView diagnostics;
    private TextView quota;
    private TextView message;
    private TextView activityStatus;
    private TextView workStatus;
    private TextView noteStatus;
    private Button hold;
    private Button noteHold;
    private Button photo;
    private Button scan;
    private TextView scanStatus;
    private String scanNotice = "";
    private boolean resumed;
    private ImageView preview;
    private Runnable cancelPhoto;
    private MediaRecorder recorder;
    private RecordingKind recordingKind;
    private File recordingFile;
    private String recordingId;
    private long recordedAt;
    private boolean volumeHeld;
    private boolean volumeUsed;
    private Button touchButton;
    private int touchPointerId = -1;
    private AlertDialog textDialog;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        display = getSharedPreferences(StationInfo.PREFS, MODE_PRIVATE);
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(Color.rgb(14, 26, 32));
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(22), dp(24), dp(22), dp(24));
        scroll.addView(page);
        setContentView(scroll);

        TextView title = label("Android 工作站", 28, INK);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        page.addView(title);
        section(page, "Mac 工作台");
        deskStatus = label("", 15, INK);
        deskStatus.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        page.addView(deskStatus);
        deskButton = button(START_DESK, Color.rgb(58, 113, 97));
        deskButton.setBackgroundTintList(new ColorStateList(
                new int[][]{new int[]{-android.R.attr.state_enabled}, new int[0]},
                new int[]{Color.rgb(42, 58, 63), Color.rgb(58, 113, 97)}));
        deskButton.setEnabled(false);
        deskButton.setOnClickListener(view -> enqueueDeskAction());
        page.addView(deskButton);
        Button qr = button("本机扫码", Color.rgb(58, 113, 97));
        qr.setOnClickListener(view -> startActivity(new Intent(this, QrActivity.class)));
        page.addView(qr);
        Button paper = button("本机纸面识字", Color.rgb(58, 113, 97));
        paper.setOnClickListener(view -> startActivity(new Intent(this, PaperOcrActivity.class)));
        page.addView(paper);
        Button offlineWork = button("离线工作台", Color.rgb(41, 64, 74));
        offlineWork.setOnClickListener(view -> startActivity(new Intent(this, OfflineWorkActivity.class)));
        page.addView(offlineWork);
        Button tools = button("离线工具箱", Color.rgb(41, 64, 74));
        tools.setOnClickListener(view -> startActivity(new Intent(this, ToolsActivity.class)));
        page.addView(tools);
        diagnostics = label("", 15, MUTED);
        diagnostics.setPadding(0, dp(12), 0, dp(10));
        page.addView(diagnostics);
        CheckBox keepScreenOn = new CheckBox(this);
        keepScreenOn.setText("在此页面保持亮屏");
        keepScreenOn.setTextSize(14);
        keepScreenOn.setTextColor(MUTED);
        keepScreenOn.setButtonTintList(ColorStateList.valueOf(ACCENT));
        keepScreenOn.setOnCheckedChangeListener((button, checked) -> page.setKeepScreenOn(checked));
        page.addView(keepScreenOn);

        section(page, "AI 额度");
        quota = label("", 16, INK);
        page.addView(quota);

        section(page, "语音控制");
        message = label("", 16, INK);
        page.addView(message);
        hold = button(RecordingKind.VOICE.label, Color.rgb(58, 113, 97));
        hold.setContentDescription("按住说话，松手结束");
        hold.setOnTouchListener((view, event) -> holdTouch(hold, RecordingKind.VOICE, event));
        page.addView(hold);
        activityStatus = label("", 14, ACCENT);
        page.addView(activityStatus);

        photo = button("拍一张后置照片", Color.rgb(41, 64, 74));
        photo.setOnClickListener(view -> takeLocalPhoto());
        page.addView(photo);
        preview = new ImageView(this);
        preview.setContentDescription("刚拍摄的照片");
        preview.setScaleType(ImageView.ScaleType.FIT_CENTER);
        preview.setVisibility(View.GONE);
        LinearLayout.LayoutParams previewSize = new LinearLayout.LayoutParams(-1, dp(150));
        previewSize.topMargin = dp(8);
        page.addView(preview, previewSize);

        section(page, "工作收件箱");
        scanStatus = label("", 14, MUTED);
        scanStatus.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        page.addView(scanStatus);
        noteHold = button(RecordingKind.NOTE.label, Color.rgb(58, 113, 97));
        noteHold.setContentDescription("按住录速记，松手保存录音");
        noteHold.setOnTouchListener((view, event) -> holdTouch(noteHold, RecordingKind.NOTE, event));
        page.addView(noteHold);
        noteStatus = label("", 14, ACCENT);
        noteStatus.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        page.addView(noteStatus);
        Button writeText = button("写速记或选题", Color.rgb(41, 64, 74));
        writeText.setContentDescription("写速记或选题，保存后等待 Mac 入箱");
        writeText.setOnClickListener(view -> openTextDialog());
        page.addView(writeText);
        scan = button("拍照识字 / 扫码入箱", Color.rgb(41, 64, 74));
        scan.setContentDescription("拍照识字 / 扫码入箱，支持离线保存，Mac 工作台上线后识别");
        scan.setOnClickListener(view -> takeDocumentScan());
        page.addView(scan);
        workStatus = label("快捷操作需要 Mac 工作会话在线。恢复连接后若未收到结果，请重试。", 14, MUTED);
        workStatus.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        page.addView(workStatus);
        addQuickAction(page, "刷新 AI 额度", "quota");
        addQuickAction(page, "工作收件箱状态", "inbox-count");
    }

    private String freshDeskSession(long now) {
        if (!CommandReceiver.hasFreshDeskHeartbeat(now)) return null;
        String session = display.getString(CommandReceiver.DESK_SESSION, null);
        return CommandReceiver.isDeskId(session) ? session : null;
    }

    private void enqueueDeskAction() {
        if (!hasWindowFocus()) return;
        showDeskStatus();
        long now = SystemClock.elapsedRealtime();
        String session = freshDeskSession(now);
        String action = deskAction;
        if (session == null || action == null) return;
        try {
            String id = StationFiles.newId();
            byte[] payload = new JSONObject()
                    .put("action", action)
                    .put("session", session)
                    .put("sent_ms", now)
                    .toString().getBytes(StandardCharsets.UTF_8);
            StationFiles.prune(this, "desk-[a-f0-9]{32}\\.json", DESK_QUEUE_LIMIT - 1);
            StationFiles.publish(StationFiles.file(this, "desk-" + id + ".json"), payload);
            deskPendingId = id;
            deskPendingSession = session;
            deskPendingAction = action;
            deskPendingAt = now;
            deskLastSentAt = now;
            deskNoticeUntil = 0;
        } catch (Exception error) {
            showDeskNotice("无法保存工作台请求，请重试。", now);
        }
        showDeskStatus();
    }

    private void showDeskStatus() {
        long now = SystemClock.elapsedRealtime();
        String session = freshDeskSession(now);
        if (session == null) {
            clearDeskPending();
            deskNoticeUntil = 0;
            renderDesk("Mac 控制器离线。请检查 USB 连接和控制器是否在 Mac 上运行。", START_DESK, null);
            return;
        }

        if (deskPendingId != null) {
            String ack = display.getString(CommandReceiver.DESK_ACK, "");
            if (!session.equals(deskPendingSession) || deskPendingId.equals(ack)
                    || !CommandReceiver.deskConnectionCovers(deskPendingAt)) {
                clearDeskPending();
            } else if (now - deskPendingAt >= CommandReceiver.DESK_TTL_MS) {
                clearDeskPending();
                showDeskNotice("Mac 未确认请求，可重试。", now);
            }
        }
        if (deskPendingId != null) {
            boolean stopping = "stop".equals(deskPendingAction);
            String actionLabel = stopping ? "停止" : "启动";
            renderDesk("等待 Mac 确认" + actionLabel + "请求。", stopping ? STOP_DESK : START_DESK, null);
            return;
        }

        String state = display.getString(CommandReceiver.DESK_STATE, "");
        String status;
        String title = START_DESK;
        String action = null;
        switch (state) {
            case "ready":
                status = "Mac 控制器已连接，工作台可启动。";
                action = "start";
                break;
            case "starting":
                status = "Mac 工作台正在启动。";
                break;
            case "running":
                status = "Mac 工作台正在运行。";
                title = STOP_DESK;
                action = "stop";
                break;
            case "stopping":
                status = "Mac 工作台正在停止。";
                title = STOP_DESK;
                break;
            case "manual":
                status = "工作台已在 Mac 上手动启动。请在 Mac 停止。";
                title = "工作台已在运行";
                break;
            case "error":
                status = "Mac 工作台遇到错误，可重试启动。";
                action = "start";
                break;
            default:
                status = "等待 Mac 控制器报告状态。";
                break;
        }
        String detail = display.getString(CommandReceiver.DESK_MESSAGE, "");
        if (!detail.isEmpty()) status = detail;
        if (now < deskNoticeUntil) status += "\n" + deskNotice;
        if (now - deskLastSentAt < QUICK_ACTION_DEBOUNCE_MS) action = null;
        renderDesk(status, title, action);
    }

    private void clearDeskPending() {
        deskPendingId = null;
        deskPendingSession = null;
        deskPendingAction = null;
    }

    private void showDeskNotice(String notice, long now) {
        deskNotice = notice;
        deskNoticeUntil = now + 6000;
    }

    private void renderDesk(String status, String title, String action) {
        deskAction = action;
        if (!status.contentEquals(deskStatus.getText())) deskStatus.setText(status);
        if (!title.contentEquals(deskButton.getText())) deskButton.setText(title);
        deskButton.setEnabled(action != null);
    }

    private void addQuickAction(LinearLayout page, String title, String command) {
        Button action = button(title, Color.rgb(41, 64, 74));
        action.setOnClickListener(view -> enqueueQuickAction(action, title, command));
        page.addView(action);
    }

    private void enqueueQuickAction(Button action, String title, String command) {
        if (!hasWindowFocus() || !action.isEnabled()) return;
        action.setEnabled(false);
        handler.postDelayed(() -> action.setEnabled(true), QUICK_ACTION_DEBOUNCE_MS);
        try {
            byte[] payload = new JSONObject().put("command", command).toString()
                    .getBytes(StandardCharsets.UTF_8);
            File entry = StationFiles.file(this, "quick-" + StationFiles.newId() + ".json");
            StationFiles.publish(entry, payload);
            StationFiles.prune(this, "quick-[a-f0-9]{32}\\.json", 6);
            workStatus.setText(title + "已排队。恢复连接后若未收到结果，请重试。");
        } catch (Exception error) {
            workStatus.setText(title + "排队失败，请重试。");
        }
    }

    private void openTextDialog() {
        if (!hasWindowFocus() || textDialog != null) return;
        LinearLayout body = new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL);
        body.setPadding(dp(20), dp(8), dp(20), 0);
        EditText input = new EditText(this);
        input.setHint("写下速记或选题");
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE
                | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        input.setMinLines(3);
        input.setMaxLines(8);
        body.addView(input, new LinearLayout.LayoutParams(-1, -2));
        TextView error = new TextView(this);
        error.setTextSize(14);
        error.setTextColor(Color.rgb(255, 160, 150));
        error.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        error.setVisibility(View.GONE);
        body.addView(error);

        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle("写速记或选题")
                .setView(body)
                .setPositiveButton("存速记", null)
                .setNegativeButton("存选题", null)
                .setNeutralButton("取消", null)
                .create();
        dialog.setCanceledOnTouchOutside(false);
        dialog.setOnDismissListener(d -> {
            if (textDialog == d) textDialog = null;
        });
        if (dialog.getWindow() != null) {
            dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_VISIBLE);
        }
        textDialog = dialog;
        dialog.show();
        // Replace the default handlers so a failed save never dismisses the dialog.
        dialog.getButton(DialogInterface.BUTTON_POSITIVE).setOnClickListener(
                view -> saveText(dialog, input, error, "note", "速记"));
        dialog.getButton(DialogInterface.BUTTON_NEGATIVE).setOnClickListener(
                view -> saveText(dialog, input, error, "idea", "选题"));
        dialog.getButton(DialogInterface.BUTTON_NEUTRAL).setOnClickListener(view -> dialog.dismiss());
        input.requestFocus();
    }

    private void saveText(AlertDialog dialog, EditText input, TextView error, String kind, String title) {
        if (textDialog != dialog || !dialog.isShowing()) return;
        String failure = TextQueue.publish(this, kind, input.getText().toString());
        if (failure != null) {
            error.setText(failure);
            error.setVisibility(View.VISIBLE);
            return;
        }
        noteStatus.setText(title + "已保存在手机，等待 Mac 入箱。");
        showScanQueue();
        textDialog = null;
        dialog.dismiss();
    }


    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        display.registerOnSharedPreferenceChangeListener(changed);
        showDisplay();
        showScanQueue();
        refreshDesk.run();
        refreshInfo.run();
    }

    @Override
    protected void onPause() {
        resumed = false;
        handler.removeCallbacks(refreshInfo);
        handler.removeCallbacks(refreshDesk);
        handler.removeCallbacks(refreshScanQueue);
        cancelForegroundActions();
        display.unregisterOnSharedPreferenceChangeListener(changed);
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        if (textDialog != null) {
            AlertDialog dialog = textDialog;
            textDialog = null;
            dialog.dismiss();
        }
        super.onDestroy();
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (!hasFocus) cancelForegroundActions();
        if (hasFocus && deskButton != null) showDeskStatus();
    }

    private void cancelForegroundActions() {
        cancelVoiceInput();
        if (cancelPhoto != null) cancelPhoto.run();
    }

    private void cancelVoiceInput() {
        handler.removeCallbacks(startVolumeRecording);
        volumeHeld = false;
        volumeUsed = false;
        clearTouch();
        finishRecording(false);
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode != KeyEvent.KEYCODE_VOLUME_DOWN || touchButton != null || !hasWindowFocus()) {
            return super.onKeyDown(keyCode, event);
        }
        if (event.getRepeatCount() == 0) {
            volumeHeld = true;
            volumeUsed = false;
            handler.postDelayed(startVolumeRecording, 350);
        }
        return true;
    }

    @Override
    public boolean onKeyUp(int keyCode, KeyEvent event) {
        if (keyCode != KeyEvent.KEYCODE_VOLUME_DOWN || !volumeHeld) return super.onKeyUp(keyCode, event);
        handler.removeCallbacks(startVolumeRecording);
        volumeHeld = false;
        if (volumeUsed) {
            finishRecording(hasWindowFocus() && !event.isCanceled());
        } else if (!event.isCanceled()) {
            AudioManager audio = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
            if (audio != null) audio.adjustSuggestedStreamVolume(AudioManager.ADJUST_LOWER,
                    AudioManager.USE_DEFAULT_STREAM_TYPE, AudioManager.FLAG_SHOW_UI);
        }
        return true;
    }

    private boolean holdTouch(Button button, RecordingKind kind, MotionEvent event) {
        switch (event.getActionMasked()) {
            case MotionEvent.ACTION_DOWN:
                if (volumeHeld || touchButton != null || !hasWindowFocus()) break;
                touchButton = button;
                touchPointerId = event.getPointerId(0);
                button.getParent().requestDisallowInterceptTouchEvent(true);
                button.setPressed(true);
                startRecording(kind);
                break;
            case MotionEvent.ACTION_MOVE:
                if (touchButton != button) break;
                if (!inButton(button, event, event.findPointerIndex(touchPointerId))) {
                    clearTouch();
                    finishRecording(false);
                }
                break;
            case MotionEvent.ACTION_UP:
            case MotionEvent.ACTION_POINTER_UP:
                if (touchButton == button && event.getPointerId(event.getActionIndex()) == touchPointerId) {
                    boolean save = hasWindowFocus() && inButton(button, event, event.getActionIndex());
                    clearTouch();
                    finishRecording(save);
                }
                break;
            case MotionEvent.ACTION_CANCEL:
                if (touchButton == button) {
                    clearTouch();
                    finishRecording(false);
                }
                break;
            default:
                break;
        }
        return true;
    }

    private boolean inButton(Button button, MotionEvent event, int pointer) {
        return pointer >= 0 && event.getX(pointer) >= 0 && event.getX(pointer) < button.getWidth()
                && event.getY(pointer) >= 0 && event.getY(pointer) < button.getHeight();
    }

    private void clearTouch() {
        if (touchButton == null) return;
        touchButton.setPressed(false);
        if (touchButton.getParent() != null) {
            touchButton.getParent().requestDisallowInterceptTouchEvent(false);
        }
        touchButton = null;
        touchPointerId = -1;
    }

    private Button recordingButton(RecordingKind kind) {
        return kind == RecordingKind.NOTE ? noteHold : hold;
    }

    private TextView recordingStatus(RecordingKind kind) {
        return kind == RecordingKind.NOTE ? noteStatus : activityStatus;
    }

    private void startRecording(RecordingKind kind) {
        if (recorder != null || recordingFile != null || !hasWindowFocus()) return;
        TextView status = recordingStatus(kind);
        if (kind == RecordingKind.NOTE) {
            String blocked = noteQueueBlocker();
            if (blocked != null) {
                status.setText(blocked);
                return;
            }
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            status.setText("请授予麦克风权限，再按住录音。");
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, 1);
            return;
        }

        recordingKind = kind;
        recordingId = StationFiles.newId();
        recordingFile = StationFiles.file(this, "." + kind.prefix + "-" + recordingId + ".part");
        try {
            recorder = new MediaRecorder();
            recorder.setAudioSource(MediaRecorder.AudioSource.MIC);
            recorder.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4);
            recorder.setAudioEncoder(MediaRecorder.AudioEncoder.AAC);
            recorder.setAudioChannels(1);
            recorder.setAudioSamplingRate(16000);
            recorder.setAudioEncodingBitRate(32000);
            recorder.setOutputFile(recordingFile.getPath());
            recorder.setOnErrorListener((source, what, extra) -> {
                if (source == recorder) {
                    finishRecording(false);
                    status.setText("录音设备出错");
                }
            });
            recorder.prepare();
            recorder.start();
            recordedAt = SystemClock.elapsedRealtime();
            handler.postDelayed(stopAtLimit, MAX_RECORDING_MS);
            recordingButton(kind).setText("正在录音 · 松手结束");
            status.setText("正在录音，最长 12 秒。");
        } catch (Exception error) {
            finishRecording(false);
            status.setText("录音启动失败");
        }
    }

    private void finishRecording(boolean save) {
        if (recorder == null && recordingFile == null) return;
        RecordingKind kind = recordingKind;
        handler.removeCallbacks(stopAtLimit);
        boolean longEnough = recordedAt > 0
                && SystemClock.elapsedRealtime() - recordedAt >= MIN_RECORDING_MS;
        if (recorder != null) {
            MediaRecorder active = recorder;
            recorder = null;
            try {
                active.stop();
            } catch (RuntimeException error) {
                save = false;
            } finally {
                active.release();
            }
        }

        String result = "录音已取消";
        if (recordingFile != null) {
            try {
                if (save && longEnough && recordingFile.length() > 0) {
                    result = publishRecording(kind);
                } else if (save) {
                    result = "按住时间太短，请重试。";
                }
            } catch (Exception error) {
                result = "无法保存录音";
            } finally {
                if (recordingFile.exists()) recordingFile.delete();
                recordingFile = null;
            }
        }
        recordedAt = 0;
        recordingKind = null;
        recordingId = null;
        recordingButton(kind).setText(kind.label);
        recordingStatus(kind).setText(result);
    }

    private int noteQueueCount() {
        String[] pending = getFilesDir().list((directory, name) -> name.matches("note-[a-f0-9]{32}\\.m4a"));
        return pending == null ? -1 : pending.length;
    }

    private String noteQueueBlocker() {
        int pending = noteQueueCount();
        if (pending < 0) return "无法读取速记队列，请重试。";
        if (pending >= NOTE_QUEUE_LIMIT) {
            return "已有 6 条待转写速记。请连接 Mac，等速记入箱后再录。";
        }
        return null;
    }

    private String publishRecording(RecordingKind kind) throws IOException {
        if (kind == RecordingKind.NOTE) {
            String blocked = noteQueueBlocker();
            if (blocked != null) return blocked;
        }
        StationFiles.move(recordingFile, StationFiles.file(this, kind.prefix + "-" + recordingId + ".m4a"));
        if (kind == RecordingKind.NOTE) {
            showScanQueue();
            return "速记录音已保存在手机，等待 Mac 转写入箱。";
        }
        StationFiles.prune(this, "voice-[a-f0-9]{32}\\.m4a", 6);
        return "录音已保存，等待 Mac 识别。";
    }

    private void takeLocalPhoto() {
        if (!hasWindowFocus() || cancelPhoto != null || !cameraPermission(activityStatus)) return;
        setPhotoBusy(true);
        preview.setImageDrawable(null);
        preview.setVisibility(View.GONE);
        activityStatus.setText("正在拍照");
        String id = StationFiles.newId();
        cancelPhoto = CameraCapture.capture(this, id, 0, (result, error) -> {
            Bitmap thumbnail = error == null ? readThumbnail(id, result) : null;
            runOnUiThread(() -> {
                if (isDestroyed()) return;
                cancelPhoto = null;
                setPhotoBusy(false);
                if (error != null) {
                    activityStatus.setText("拍照失败：" + error.getMessage());
                    return;
                }
                activityStatus.setText("照片已保存到工作站 · "
                        + result.optInt("width") + " × " + result.optInt("height"));
                if (thumbnail != null) {
                    preview.setImageBitmap(thumbnail);
                    preview.setVisibility(View.VISIBLE);
                }
            });
        });
    }

    private boolean cameraPermission(TextView status) {
        if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) return true;
        status.setText("请授予相机权限，再拍照。");
        requestPermissions(new String[]{Manifest.permission.CAMERA}, 2);
        return false;
    }

    private void setPhotoBusy(boolean busy) {
        photo.setEnabled(!busy);
        scan.setEnabled(!busy);
    }

    private void takeDocumentScan() {
        if (!hasWindowFocus() || cancelPhoto != null) return;
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            scanNotice = "请授予相机权限，再拍照。";
            showScanQueue();
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 2);
            return;
        }
        setPhotoBusy(true);
        scanNotice = "正在拍摄文档。";
        showScanQueue();
        cancelPhoto = CameraCapture.captureScan(this, StationFiles.newId(), (result, error) ->
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    cancelPhoto = null;
                    setPhotoBusy(false);
                    scanNotice = error == null ? "照片已保存。" : "拍照失败：" + error.getMessage();
                    showScanQueue();
                }));
    }

    private void showScanQueue() {
        handler.removeCallbacks(refreshScanQueue);
        int photos = StationFiles.scanCount(this);
        int texts = TextQueue.count(this);
        int recordings = noteQueueCount();
        String status = "待收：文字 " + queueSize(texts, TextQueue.TEXT_QUEUE_LIMIT)
                + " · 录音 " + queueSize(recordings, NOTE_QUEUE_LIMIT)
                + " · 照片 " + queueSize(photos, StationFiles.SCAN_QUEUE_LIMIT)
                + "\n" + inboxReceiptLabel();
        if (!scanNotice.isEmpty()) status += "\n" + scanNotice;
        if (!status.contentEquals(scanStatus.getText())) scanStatus.setText(status);
        if (resumed && (photos != 0 || texts != 0 || recordings != 0)) {
            handler.postDelayed(refreshScanQueue, SCAN_REFRESH_MS);
        }
    }

    private static String queueSize(int count, int limit) {
        return count < 0 ? "未知" : count + "/" + limit;
    }

    private String inboxReceiptLabel() {
        String receipt = display.getString(CommandReceiver.INBOX_RECEIPT, "");
        int separator = receipt.indexOf(':');
        if (separator < 0) return "尚未收到入箱回执";
        String id = receipt.substring(separator + 1);
        if (!CommandReceiver.isDeskId(id)) return "尚未收到入箱回执";
        String status;
        switch (receipt.substring(0, separator)) {
            case "received": status = "Mac 已入箱"; break;
            case "retained": status = "本次未收取，文件留在手机"; break;
            case "unconfirmed": status = "Mac 已入箱，手机出队未确认"; break;
            default: return "尚未收到入箱回执";
        }
        return "最近回执：" + status + " · " + id;
    }

    private Bitmap readThumbnail(String id, JSONObject result) {
        int edge = Math.max(result.optInt("width"), result.optInt("height"));
        BitmapFactory.Options options = new BitmapFactory.Options();
        options.inSampleSize = 1;
        while (edge / options.inSampleSize > 480) options.inSampleSize *= 2;
        return BitmapFactory.decodeFile(StationFiles.file(this, id + ".jpg").getPath(), options);
    }

    private void showInfo() {
        try {
            JSONObject info = StationInfo.read(this);
            String battery = info.isNull("battery_level_percent") ? "未报告"
                    : info.optInt("battery_level_percent") + "%";
            String temperature = info.isNull("battery_temperature_c") ? "未报告"
                    : info.optDouble("battery_temperature_c") + " °C";
            diagnostics.setText("电量 " + battery + "  ·  电池温度 " + temperature
                    + "\n相机 " + info.optInt("camera_count") + " 个  ·  红外 "
                    + (info.optBoolean("ir") ? "可用" : "不可用")
                    + "\n环境温度传感器 "
                    + (info.optBoolean("ambient_temperature_sensor") ? "已检测到" : "未检测到"));
        } catch (Exception error) {
            diagnostics.setText("暂时无法读取设备诊断");
        }
    }

    private void showDisplay() {
        quota.setText(display.getString("quota", StationInfo.NO_QUOTA));
        message.setText(display.getString("message", StationInfo.NO_MESSAGE));
    }

    private void section(LinearLayout parent, String title) {
        TextView section = label(title, 14, ACCENT);
        section.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        section.setPadding(0, dp(16), 0, dp(5));
        parent.addView(section);
    }

    private TextView label(String text, int size, int color) {
        TextView label = new TextView(this);
        label.setText(text);
        label.setTextSize(size);
        label.setTextColor(color);
        label.setLineSpacing(dp(4), 1f);
        return label;
    }

    private Button button(String text, int color) {
        Button button = new Button(this);
        button.setText(text);
        button.setAllCaps(false);
        button.setTextSize(16);
        button.setTextColor(INK);
        button.setBackgroundTintList(ColorStateList.valueOf(color));
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-1, dp(56));
        params.topMargin = dp(8);
        button.setLayoutParams(params);
        return button;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
