package dev.androidworkbench.station;

import android.Manifest;
import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.ImageFormat;
import android.graphics.Typeface;
import android.hardware.Camera;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.view.Gravity;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.IOException;
import java.io.InputStream;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

@SuppressWarnings("deprecation")
public final class QrActivity extends Activity implements SurfaceHolder.Callback {
    private static final int PICK = 21;
    private static final int CAMERA_PERMISSION = 22;
    private static final int INK = Color.rgb(235, 241, 244);
    private static final int MUTED = Color.rgb(158, 184, 191);

    private final ExecutorService files = Executors.newSingleThreadExecutor();
    private final ExecutorService frames = Executors.newSingleThreadExecutor();
    private final HandlerThread cameraThread = new HandlerThread("Workbench QR preview");
    private Handler worker;
    private volatile int generation;
    // The camera object is confined to the camera worker and its callback looper.
    private Camera camera;
    private boolean decoding;
    private boolean oneShotFocus;
    private long focusedAt;
    private boolean resumed;
    private boolean requested = true;
    private boolean askedPermission;
    private boolean picking;
    private boolean importing;
    private boolean openWanted;
    private SurfaceHolder openingTarget;
    private int importToken;
    private SurfaceHolder target;
    private SurfaceView preview;
    private TextView status;
    private TextView output;
    private Button start;
    private Button pick;
    private Button copy;
    private Button save;
    private String result;

    @Override protected void onCreate(Bundle savedState) {
        super.onCreate(savedState);
        cameraThread.start();
        worker = new Handler(cameraThread.getLooper());
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(Color.rgb(14, 26, 32));
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(18), dp(12), dp(18), dp(20));
        scroll.addView(page);
        setContentView(scroll);

        LinearLayout titleRow = new LinearLayout(this);
        titleRow.setGravity(Gravity.CENTER_VERTICAL);
        TextView title = label("本机扫码", 25, INK);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        titleRow.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        Button back = button("返回", () -> finish());
        titleRow.addView(back);
        page.addView(titleRow);

        preview = new SurfaceView(this);
        preview.setContentDescription("后置相机取景");
        preview.getHolder().addCallback(this);
        int width = Math.min(dp(226), getResources().getDisplayMetrics().widthPixels - dp(36));
        LinearLayout.LayoutParams previewSize = new LinearLayout.LayoutParams(width, width * 4 / 3);
        previewSize.gravity = Gravity.CENTER_HORIZONTAL;
        page.addView(preview, previewSize);

        status = label("正在准备相机。也可从手机图片识别。", 14, MUTED);
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        page.addView(status);
        LinearLayout actions = new LinearLayout(this);
        start = button("开始扫码", this::requestScan);
        pick = button("从图片识别", this::pickImage);
        actions.addView(start, new LinearLayout.LayoutParams(0, -2, 1));
        actions.addView(pick, new LinearLayout.LayoutParams(0, -2, 1));
        page.addView(actions);
        output = label("", 16, INK);
        output.setTextIsSelectable(true);
        output.setVisibility(View.GONE);
        LinearLayout exports = new LinearLayout(this);
        copy = button("复制扫码结果", this::copyResult);
        save = button("存为工作速记", this::saveResult);
        copy.setEnabled(false);
        save.setEnabled(false);
        exports.addView(copy, new LinearLayout.LayoutParams(0, -2, 1));
        exports.addView(save, new LinearLayout.LayoutParams(0, -2, 1));
        page.addView(exports);
        page.addView(output);
    }

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        if (requested && !cameraAllowed() && result == null && !importing) showPermissionHint();
        updatePreview();
    }

    @Override protected void onPause() {
        resumed = false;
        updatePreview(true);
        super.onPause();
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (worker != null && resumed) updatePreview();
    }

    @Override protected void onDestroy() {
        generation++;
        importToken++;
        worker.post(this::closeCamera);
        cameraThread.quitSafely();
        frames.shutdownNow();
        files.shutdownNow();
        super.onDestroy();
    }

    @Override public void surfaceCreated(SurfaceHolder holder) {
        target = holder;
        updatePreview();
    }

    @Override public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {}

    @Override public void surfaceDestroyed(SurfaceHolder holder) {
        target = null;
        updatePreview(true);
    }

    private void updatePreview() { updatePreview(false); }

    private void updatePreview(boolean waitForClose) {
        final SurfaceHolder holder = target;
        final boolean canStart = resumed && hasWindowFocus() && requested && !picking && !importing
                && holder != null && cameraAllowed();
        if (canStart == openWanted && (!canStart || holder == openingTarget)) {
            if (waitForClose && !canStart) waitForCameraWorker();
            return;
        }
        openWanted = canStart;
        openingTarget = canStart ? holder : null;
        final int token = ++generation;
        worker.post(() -> {
            if (token != generation) return;
            closeCamera();
            if (canStart) openCamera(holder, token);
        });
        if (waitForClose && !canStart) waitForCameraWorker();
    }

    private void waitForCameraWorker() {
        CountDownLatch barrier = new CountDownLatch(1);
        if (!worker.post(barrier::countDown)) return;
        try {
            barrier.await(350, TimeUnit.MILLISECONDS);
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        }
    }

    private void openCamera(SurfaceHolder holder, int token) {
        try {
            Camera.CameraInfo info = new Camera.CameraInfo();
            int rear = -1;
            for (int i = 0; i < Camera.getNumberOfCameras(); i++) {
                Camera.getCameraInfo(i, info);
                if (info.facing == Camera.CameraInfo.CAMERA_FACING_BACK) { rear = i; break; }
            }
            if (rear < 0) throw new IOException("没有可用后置相机");
            camera = Camera.open(rear);
            if (token != generation) { closeCamera(); return; }
            Camera.Parameters params = camera.getParameters();
            Camera.Size size = chooseSize(params.getSupportedPreviewSizes());
            if (size == null) throw new IOException("未找到可用的相机预览尺寸");
            params.setPreviewSize(size.width, size.height);
            params.setPreviewFormat(ImageFormat.NV21);
            List<String> modes = params.getSupportedFocusModes();
            boolean auto = false;
            if (modes != null && modes.contains(Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE)) {
                params.setFocusMode(Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE);
            } else if (modes != null && modes.contains(Camera.Parameters.FOCUS_MODE_AUTO)) {
                params.setFocusMode(Camera.Parameters.FOCUS_MODE_AUTO);
                auto = true;
            }
            try {
                camera.setParameters(params);
            } catch (RuntimeException unsupportedCombination) {
                params = camera.getParameters();
                params.setPreviewSize(size.width, size.height);
                params.setPreviewFormat(ImageFormat.NV21);
                camera.setParameters(params);
                auto = Camera.Parameters.FOCUS_MODE_AUTO.equals(params.getFocusMode());
            }
            camera.setDisplayOrientation(info.orientation);
            camera.setPreviewDisplay(holder);
            camera.setErrorCallback((error, source) -> {
                if (source == camera && token == generation) stopWithError(token);
            });
            camera.startPreview();
            oneShotFocus = auto;
            focusedAt = -3000;
            publishStatus(token, "将二维码放入取景画面，手机会自动识别。");
            scheduleFrame(token, size.width, size.height);
        } catch (IOException | RuntimeException error) {
            stopWithError(token);
        }
    }

    private static Camera.Size chooseSize(List<Camera.Size> sizes) {
        if (sizes == null) return null;
        Camera.Size best = null;
        long score = Long.MAX_VALUE;
        for (Camera.Size item : sizes) {
            long area = (long) item.width * item.height;
            if (area < 76_800 || area > 1_300_000) continue;
            long cost = Math.abs(area - 460_800) + 1000L * Math.abs(item.width * 3 - item.height * 4);
            if (cost < score) { score = cost; best = item; }
        }
        return best;
    }

    private void scheduleFrame(int token, int width, int height) {
        if (camera == null || token != generation) return;
        if (decoding) {
            worker.postDelayed(() -> scheduleFrame(token, width, height), 450);
            return;
        }
        if (oneShotFocus && SystemClock.elapsedRealtime() - focusedAt >= 3000) {
            focusedAt = SystemClock.elapsedRealtime();
            try { camera.autoFocus((ok, source) -> {}); } catch (RuntimeException ignored) {}
        }
        try {
            camera.setOneShotPreviewCallback((data, source) -> {
                if (source != camera || token != generation) return;
                decoding = true;
                try { frames.execute(() -> decodeFrame(data, width, height, source, token)); }
                catch (RuntimeException stopped) { decoding = false; }
            });
        } catch (RuntimeException error) {
            stopWithError(token);
        }
    }

    private void decodeFrame(byte[] data, int width, int height, Camera source, int token) {
        String result = null;
        boolean failed = false;
        try {
            if (token == generation) result = QrDecoder.camera(data, width, height);
        } catch (RuntimeException | OutOfMemoryError error) {
            failed = true;
        }
        final String found = result;
        final boolean decodeFailed = failed;
        worker.post(() -> {
            decoding = false;
            if (source != camera || token != generation) return;
            if (decodeFailed) {
                stopWithError(token);
            } else if (found != null) {
                closeCamera();
                runOnUiThread(() -> {
                    if (token != generation || !resumed) return;
                    requested = false;
                    showResult(found);
                    updatePreview();
                });
            } else {
                worker.postDelayed(() -> scheduleFrame(token, width, height), 450);
            }
        });
    }

    private void stopWithError(int token) {
        closeCamera();
        runOnUiThread(() -> {
            if (token != generation || !resumed) return;
            requested = false;
            status.setText("相机暂不可用。请重试或从图片识别。");
            updatePreview();
        });
    }

    private void closeCamera() {
        Camera old = camera;
        camera = null;
        if (old == null) return;
        try { old.setErrorCallback(null); } catch (RuntimeException ignored) {}
        try { old.setOneShotPreviewCallback(null); } catch (RuntimeException ignored) {}
        try { old.stopPreview(); } catch (RuntimeException ignored) {}
        try { old.release(); } catch (RuntimeException ignored) {}
    }

    private void publishStatus(int token, String message) {
        runOnUiThread(() -> {
            if (token == generation && resumed) status.setText(message);
        });
    }

    private void requestScan() {
        if (openWanted) return;
        clearResult();
        requested = true;
        preview.setVisibility(View.VISIBLE);
        if (!cameraAllowed()) {
            if (askedPermission && !shouldShowRequestPermissionRationale(Manifest.permission.CAMERA)) {
                showPermissionHint();
            } else {
                askedPermission = true;
                requestPermissions(new String[]{Manifest.permission.CAMERA}, CAMERA_PERMISSION);
            }
        } else {
            status.setText("正在打开相机。");
            updatePreview();
        }
    }

    @Override public void onRequestPermissionsResult(int request, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(request, permissions, results);
        if (request != CAMERA_PERMISSION) return;
        if (!cameraAllowed()) showPermissionHint();
        updatePreview();
    }

    private boolean cameraAllowed() {
        return checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED;
    }

    private void showPermissionHint() {
        status.setText(askedPermission && !shouldShowRequestPermissionRationale(Manifest.permission.CAMERA)
                ? "相机权限未开启。可在系统设置授权，或从手机图片识别。"
                : "点「开始扫码」可授权相机。也可选手机图片。");
    }

    private void pickImage() {
        if (picking || importing) return;
        Intent chooser = new Intent(Intent.ACTION_OPEN_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType("image/*")
                .putExtra(Intent.EXTRA_LOCAL_ONLY, true);
        picking = true;
        updatePreview();
        try {
            startActivityForResult(chooser, PICK);
        } catch (RuntimeException error) {
            picking = false;
            updatePreview();
            status.setText("手机上没有可用的本地图片选择器。");
        }
    }

    @Override protected void onActivityResult(int request, int code, Intent data) {
        super.onActivityResult(request, code, data);
        if (request != PICK) return;
        picking = false;
        if (code != RESULT_OK || data == null || data.getData() == null) {
            updatePreview();
            return;
        }
        Uri uri = data.getData();
        requested = false;
        clearResult();
        preview.setVisibility(View.GONE);
        updatePreview();
        if (!"content".equals(uri.getScheme())) {
            status.setText("无法读取这个图片来源。");
            return;
        }
        importing = true;
        pick.setEnabled(false);
        start.setEnabled(false);
        status.setText("手机正在读取图片。");
        int token = ++importToken;
        files.execute(() -> {
            String found = null;
            String failure = "这张图没有识别出二维码。请试试更清晰的图片。";
            try (InputStream stream = getContentResolver().openInputStream(uri)) {
                if (stream == null) throw new IOException("无法读取图片");
                found = QrDecoder.picture(stream);
            } catch (IOException | RuntimeException error) {
                failure = "无法识别这个文件。请选择清晰图片，文件不超过 10 MiB。";
            } catch (OutOfMemoryError exhausted) {
                failure = "手机内存不足，请选较小或裁剪后的图片。";
            }
            String decoded = found;
            String message = failure;
            runOnUiThread(() -> {
                if (token != importToken || isDestroyed()) return;
                importing = false;
                pick.setEnabled(true);
                start.setEnabled(true);
                if (decoded != null) showResult(decoded);
                else status.setText(message);
            });
        });
    }

    private void showResult(String text) {
        result = text;
        preview.setVisibility(View.GONE);
        output.setText(safeText(text));
        output.setVisibility(View.VISIBLE);
        copy.setEnabled(true);
        save.setEnabled(true);
        status.setText("手机已识别二维码。内容按纯文本显示。");
    }

    private void clearResult() {
        result = null;
        output.setText("");
        output.setVisibility(View.GONE);
        copy.setEnabled(false);
        save.setEnabled(false);
    }

    private void copyResult() {
        if (result == null) return;
        ClipboardManager clipboard = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
        clipboard.setPrimaryClip(ClipData.newPlainText("二维码内容", result));
        status.setText("已复制二维码原文。");
    }

    private void saveResult() {
        String current = result;
        if (current == null) return;
        save.setEnabled(false);
        status.setText("正在保存速记。");
        files.execute(() -> {
            String failure = TextQueue.publish(getApplicationContext(), "note", "二维码（纯文本）：\n" + safeText(current));
            runOnUiThread(() -> {
                if (isDestroyed() || current != result) return;
                if (failure == null) {
                    status.setText("已存为速记。Mac 工作台上线后会收取。");
                } else {
                    status.setText(failure + " 也可复制原文。");
                    save.setEnabled(true);
                }
            });
        });
    }

    static String safeText(String raw) {
        StringBuilder visible = new StringBuilder();
        for (int offset = 0; offset < raw.length(); ) {
            int point = raw.codePointAt(offset);
            offset += Character.charCount(point);
            int kind = Character.getType(point);
            if (point == '\\') visible.append("\\\\");
            else if (kind == Character.CONTROL || kind == Character.FORMAT || kind == Character.SURROGATE
                    || kind == Character.LINE_SEPARATOR || kind == Character.PARAGRAPH_SEPARATOR) {
                visible.append("\\u{").append(Integer.toHexString(point)).append('}');
            } else visible.appendCodePoint(point);
        }
        return visible.toString();
    }

    private TextView label(String value, int size, int color) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(size);
        view.setTextColor(color);
        view.setPadding(0, dp(6), 0, dp(6));
        return view;
    }

    private Button button(String title, Runnable action) {
        Button view = new Button(this);
        view.setText(title);
        view.setTextColor(INK);
        view.setTextSize(14);
        view.setAllCaps(false);
        view.setMinHeight(dp(48));
        view.setOnClickListener(v -> action.run());
        return view;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
