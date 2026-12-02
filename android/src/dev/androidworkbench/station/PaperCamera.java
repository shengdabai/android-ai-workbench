package dev.androidworkbench.station;

import android.graphics.ImageFormat;
import android.hardware.Camera;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.WindowManager;

import java.io.IOException;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/** Owns the rear camera while the paper capture screen is active. Call on the UI thread. */
@SuppressWarnings("deprecation")
final class PaperCamera implements SurfaceHolder.Callback {
    interface Listener {
        void ready(boolean ready);
        void image(byte[] jpeg, int clockwiseRotation);
        void error(String message);
    }

    private static final int MAX_JPEG_BYTES = 12 * 1024 * 1024;
    private static final int MAX_PICTURE_EDGE = 2300;
    private static final int MAX_PICTURE_PIXELS = 2_000_000;
    private static final long FOCUS_TIMEOUT_MS = 1300;
    private static final long CAPTURE_TIMEOUT_MS = 7500;
    private static final long RELEASE_WAIT_MS = 350;

    private final SurfaceView view;
    private final Listener listener;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final HandlerThread thread = new HandlerThread("Workbench paper camera");
    private final Handler worker;

    // UI-thread state. A generation change invalidates work from the previous surface or activation.
    private SurfaceHolder available;
    private SurfaceHolder requested;
    private boolean enabled;
    private boolean closed;
    private boolean ready;
    private volatile int generation;
    private Shot pending;

    // Camera calls and callbacks are confined to the camera looper.
    private Camera camera;
    private int rotation;
    private boolean autofocus;
    private Shot shot;

    PaperCamera(SurfaceView view, Listener listener) {
        this.view = view;
        this.listener = listener;
        thread.start();
        worker = new Handler(thread.getLooper());
        SurfaceHolder holder = view.getHolder();
        if (holder.getSurface().isValid()) available = holder;
        holder.addCallback(this);
    }

    void active(boolean enabled) {
        if (closed) return;
        this.enabled = enabled;
        update(!enabled);
    }

    void capture() {
        if (!ready || closed || pending != null) return;
        Shot request = new Shot(generation);
        pending = request;
        setReady(false);
        main.postDelayed(request.timeout, CAPTURE_TIMEOUT_MS);
        worker.post(() -> begin(request));
    }

    void close() {
        if (closed) return;
        closed = true;
        enabled = false;
        requested = null;
        generation++;
        cancelPending();
        ready = false;
        view.getHolder().removeCallback(this);
        worker.post(this::release);
        thread.quitSafely();
    }

    @Override public void surfaceCreated(SurfaceHolder holder) {
        available = holder;
        update(false);
    }

    @Override public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {}

    @Override public void surfaceDestroyed(SurfaceHolder holder) {
        if (available == holder) available = null;
        update(true);
    }

    private void update(boolean waitForRelease) {
        if (closed) return;
        SurfaceHolder target = enabled ? available : null;
        if (requested != target) {
            requested = target;
            int token = ++generation;
            cancelPending();
            worker.post(() -> {
                if (token != generation) return;
                release();
                if (target != null) open(target, token);
            });
            setReady(false);
        }
        if (waitForRelease && target == null) awaitRelease();
    }

    private void awaitRelease() {
        CountDownLatch barrier = new CountDownLatch(1);
        if (!worker.post(barrier::countDown)) return;
        try {
            barrier.await(RELEASE_WAIT_MS, TimeUnit.MILLISECONDS);
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        }
    }

    private void open(SurfaceHolder target, int token) {
        try {
            Camera.CameraInfo info = new Camera.CameraInfo();
            int rear = rearCamera(info);
            camera = Camera.open(rear);
            if (token != generation || !target.getSurface().isValid()) {
                release();
                return;
            }
            int degrees = displayDegrees();
            rotation = (info.orientation - degrees + 360) % 360;
            try {
                configure(true);
            } catch (RuntimeException rejected) {
                configure(false);
            }
            camera.setDisplayOrientation(rotation);
            camera.setPreviewDisplay(target);
            camera.setErrorCallback((error, source) -> {
                if (source == camera) fail(token, "相机暂不可用，请重试或从图片识别。");
            });
            camera.startPreview();
            main.post(() -> {
                if (current(token)) setReady(true);
            });
        } catch (IOException | RuntimeException error) {
            fail(token, "无法打开后置相机，请重试或从图片识别。");
        }
    }

    private static int rearCamera(Camera.CameraInfo info) throws IOException {
        int count = Camera.getNumberOfCameras();
        for (int index = 0; index < count; index++) {
            Camera.getCameraInfo(index, info);
            if (info.facing == Camera.CameraInfo.CAMERA_FACING_BACK) return index;
        }
        throw new IOException("No rear camera");
    }

    private int displayDegrees() {
        WindowManager windows = (WindowManager) view.getContext().getSystemService(
                android.content.Context.WINDOW_SERVICE);
        int value = windows == null ? Surface.ROTATION_0 : windows.getDefaultDisplay().getRotation();
        if (value == Surface.ROTATION_90) return 90;
        if (value == Surface.ROTATION_180) return 180;
        if (value == Surface.ROTATION_270) return 270;
        return 0;
    }

    private void configure(boolean preferAuto) {
        Camera.Parameters parameters = camera.getParameters();
        Camera.Size picture = choosePicture(parameters.getSupportedPictureSizes());
        if (picture == null) throw new IllegalArgumentException("No bounded paper capture size");
        parameters.setPictureSize(picture.width, picture.height);
        parameters.setPictureFormat(ImageFormat.JPEG);
        parameters.setJpegQuality(preferAuto ? 91 : 85);
        // Request sensor-oriented pixels. The recognizer applies the preview rotation once.
        parameters.setRotation(0);
        if (preferAuto) {
            Camera.Size preview = choosePreview(parameters.getSupportedPreviewSizes(), picture);
            if (preview != null) parameters.setPreviewSize(preview.width, preview.height);
        }
        List<String> flashes = parameters.getSupportedFlashModes();
        if (flashes != null && flashes.contains(Camera.Parameters.FLASH_MODE_OFF)) {
            parameters.setFlashMode(Camera.Parameters.FLASH_MODE_OFF);
        }
        List<String> focus = parameters.getSupportedFocusModes();
        if (preferAuto && focus != null && focus.contains(Camera.Parameters.FOCUS_MODE_AUTO)) {
            parameters.setFocusMode(Camera.Parameters.FOCUS_MODE_AUTO);
        }
        String mode = parameters.getFocusMode();
        autofocus = Camera.Parameters.FOCUS_MODE_AUTO.equals(mode)
                || Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE.equals(mode);
        camera.setParameters(parameters);
    }

    private static Camera.Size choosePicture(List<Camera.Size> sizes) {
        if (sizes == null) return null;
        Camera.Size best = null;
        long bestArea = 0;
        for (Camera.Size size : sizes) {
            long area = (long) size.width * size.height;
            if (Math.max(size.width, size.height) > MAX_PICTURE_EDGE || area > MAX_PICTURE_PIXELS) continue;
            if (area > bestArea) {
                best = size;
                bestArea = area;
            }
        }
        return best;
    }

    private static Camera.Size choosePreview(List<Camera.Size> sizes, Camera.Size picture) {
        if (sizes == null) return null;
        Camera.Size best = null;
        double score = Double.POSITIVE_INFINITY;
        double aspect = (double) picture.width / picture.height;
        for (Camera.Size size : sizes) {
            long area = (long) size.width * size.height;
            if (area < 76_800 || area > 921_600) continue;
            double distortion = Math.abs((double) size.width / size.height - aspect);
            double cost = 1_000_000 * distortion + Math.abs(area - 307_200);
            if (cost < score) {
                score = cost;
                best = size;
            }
        }
        return best;
    }

    private final class Shot {
        final int token;
        final Runnable timeout = () -> expire(this);
        final Runnable focusFallback = () -> take(this, true);
        boolean taking;

        Shot(int token) { this.token = token; }
    }

    private void begin(Shot request) {
        if (request.token != generation || camera == null || shot != null) return;
        shot = request;
        if (!autofocus) {
            take(request, false);
            return;
        }
        worker.postDelayed(request.focusFallback, FOCUS_TIMEOUT_MS);
        try {
            camera.autoFocus((success, source) -> {
                if (source == camera) take(request, false);
            });
        } catch (RuntimeException failure) {
            take(request, true);
        }
    }

    private void take(Shot request, boolean cancelFocus) {
        if (shot != request || request.token != generation || camera == null || request.taking) return;
        request.taking = true;
        worker.removeCallbacks(request.focusFallback);
        if (cancelFocus) {
            try { camera.cancelAutoFocus(); } catch (RuntimeException ignored) {}
        }
        try {
            // Camera1 permits restarting the preview only after the JPEG callback returns.
            camera.takePicture(null, null, (jpeg, source) -> worker.post(() -> finish(request, jpeg, source)));
        } catch (RuntimeException error) {
            fail(request.token, "拍照失败，请保持纸面清晰后重试。");
        }
    }

    private void finish(Shot request, byte[] jpeg, Camera source) {
        if (shot != request || request.token != generation || source != camera) return;
        shot = null;
        boolean valid = jpeg != null && jpeg.length >= 4 && jpeg.length <= MAX_JPEG_BYTES
                && jpeg[0] == (byte) 0xff && jpeg[1] == (byte) 0xd8;
        int degrees = rotation;
        boolean restarted = false;
        try {
            camera.startPreview();
            restarted = true;
        } catch (RuntimeException error) {
            release();
        }
        boolean previewReady = restarted;
        main.post(() -> {
            if (!current(request.token) || pending != request) return;
            cancelPending();
            if (!previewReady) requested = null;
            if (valid) listener.image(jpeg, degrees);
            else listener.error("照片不完整或超过 12 MiB，请重拍。");
            if (current(request.token)) setReady(previewReady);
        });
    }

    private void expire(Shot request) {
        if (!current(request.token) || pending != request) return;
        abandon(request.token, "相机未及时返回照片，请重试。");
    }

    private void abandon(int token, String message) {
        if (!current(token)) return;
        requested = null;
        int closing = ++generation;
        cancelPending();
        worker.post(() -> {
            if (closing == generation) release();
        });
        setReady(false);
        listener.error(message);
    }

    private void fail(int token, String message) {
        release();
        main.post(() -> abandon(token, message));
    }

    private void release() {
        if (shot != null) worker.removeCallbacks(shot.focusFallback);
        shot = null;
        Camera current = camera;
        camera = null;
        if (current == null) return;
        try { current.setErrorCallback(null); } catch (RuntimeException ignored) {}
        try { current.stopPreview(); } catch (RuntimeException ignored) {}
        try { current.release(); } catch (RuntimeException ignored) {}
    }

    private void cancelPending() {
        if (pending == null) return;
        main.removeCallbacks(pending.timeout);
        pending = null;
    }

    private boolean current(int token) { return !closed && token == generation; }

    private void setReady(boolean value) {
        if (ready == value) return;
        ready = value;
        listener.ready(value);
    }
}
