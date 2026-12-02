package dev.androidworkbench.station;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.graphics.BitmapFactory;
import android.graphics.SurfaceTexture;
import android.hardware.Camera;
import android.os.Handler;
import android.os.HandlerThread;

import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;

@SuppressWarnings("deprecation")
final class CameraCapture {
    private static final int MAX_EDGE = 1280;
    private static final int DOCUMENT_MAX_EDGE = 2592;
    private static final int SCAN_MAX_BYTES = 12 * 1024 * 1024;
    private static final long AUTOFOCUS_WAIT_MS = 1200;
    private static final Handler WORKER = newHandler("Workbench camera");
    private static final Handler WATCHDOG = newHandler("Workbench camera deadline");
    private static boolean busy;

    private static Handler newHandler(String name) {
        HandlerThread thread = new HandlerThread(name);
        thread.start();
        return new Handler(thread.getLooper());
    }

    interface Callback {
        void complete(JSONObject result, Exception error);
    }

    private CameraCapture() {}

    static Runnable capture(Context context, String id, int index, Callback callback) {
        return capture(context, id, index, false, callback);
    }

    static Runnable capture(Context context, String id, int index, boolean document, Callback callback) {
        return enqueue(context, id, index, document, false, callback);
    }

    static Runnable captureScan(Context context, String id, Callback callback) {
        return enqueue(context, id, 0, true, true, callback);
    }

    private static Runnable enqueue(Context context, String id, int index, boolean document,
                                    boolean scan, Callback callback) {
        Request request = new Request(context.getApplicationContext(), id, index, document, scan, callback);
        WATCHDOG.postDelayed(request.timeout, document ? 7500 : 6000);
        WORKER.post(request::start);
        return () -> request.abort(new IOException("已离开拍照界面"));
    }

    private static final class Request {
        final Context context;
        final String id;
        final int index;
        final boolean document;
        final boolean scan;
        final Callback callback;
        final AtomicBoolean complete = new AtomicBoolean();
        final Runnable timeout = this::timeOut;
        Session session;

        Request(Context context, String id, int index, boolean document, boolean scan, Callback callback) {
            this.context = context;
            this.id = id;
            this.index = index;
            this.document = document;
            this.scan = scan;
            this.callback = callback;
        }

        void start() {
            if (complete.get()) return;
            try {
                if (busy) throw new IOException("相机正在拍摄");
                if (scan) checkScanQueue();
                if (context.checkSelfPermission(Manifest.permission.CAMERA)
                        != PackageManager.PERMISSION_GRANTED) {
                    throw new SecurityException("未授予相机权限");
                }
                if (index < 0 || index >= Camera.getNumberOfCameras()) {
                    throw new IllegalArgumentException("相机编号无效");
                }
                if (complete.get()) return;
                busy = true;
                session = new Session(this);
                session.start();
            } catch (Exception error) {
                report(null, error);
            }
        }

        private void timeOut() {
            abort(new IOException(document ? "文档相机没有在 7.5 秒内返回照片" : "相机没有在 6 秒内返回照片"));
        }

        void abort(Exception error) {
            if (!complete.compareAndSet(false, true)) return;
            WATCHDOG.removeCallbacks(timeout);
            // Camera owns the hardware until this cleanup actually runs on the camera thread.
            WORKER.post(() -> {
                if (session != null) session.finish(null, null);
            });
            callback.complete(null, error);
        }

        boolean report(JSONObject result, Exception error) {
            if (!complete.compareAndSet(false, true)) return false;
            WATCHDOG.removeCallbacks(timeout);
            callback.complete(result, error);
            return true;
        }

        private void checkScanQueue() throws IOException {
            int count = StationFiles.scanCount(context);
            if (count < 0) throw new IOException("无法读取照片队列");
            if (count >= StationFiles.SCAN_QUEUE_LIMIT) {
                throw new IOException("已有 " + StationFiles.SCAN_QUEUE_LIMIT
                        + " 张待入箱照片，请等 Mac 收取后再拍");
            }
        }

        void saveScan(byte[] bytes, JSONObject result) throws IOException {
            checkScanQueue();
            File destination = StationFiles.file(context, "scan-" + id + ".jpg");
            File temporary = StationFiles.stage(destination, bytes);
            try {
                if (!complete.compareAndSet(false, true)) return;
                WATCHDOG.removeCallbacks(timeout);
                try {
                    StationFiles.linkNew(temporary, destination);
                } catch (IOException error) {
                    callback.complete(null, error);
                    return;
                }
                callback.complete(result, null);
            } finally {
                temporary.delete();
            }
        }
    }

    private static final class Session {
        final Request request;
        Camera camera;
        SurfaceTexture texture;
        boolean finished;
        boolean takingPicture;
        boolean documentMode;
        boolean documentFallback;
        boolean autofocus;
        final Runnable focusFallback = () -> WORKER.post(this::takePicture);

        Session(Request request) {
            this.request = request;
        }

        void start() {
            try {
                Camera.CameraInfo info = new Camera.CameraInfo();
                Camera.getCameraInfo(request.index, info);
                if (request.scan && info.facing != Camera.CameraInfo.CAMERA_FACING_BACK) {
                    throw new IOException("未找到后置相机");
                }
                if (cancelIfExpired()) return;
                camera = Camera.open(request.index);
                if (cancelIfExpired()) return;
                camera.setErrorCallback((reason, source) ->
                        finish(null, new IOException("相机硬件错误 " + reason)));

                documentMode = request.document && info.facing == Camera.CameraInfo.CAMERA_FACING_BACK;
                Camera.Size preview;
                if (documentMode) {
                    try {
                        preview = configure(info.orientation, true);
                    } catch (RuntimeException rejectedParameters) {
                        documentFallback = true;
                        if (cancelIfExpired()) return;
                        preview = configure(info.orientation, false);
                    }
                } else {
                    preview = configure(info.orientation, false);
                }
                if (cancelIfExpired()) return;
                texture = new SurfaceTexture(1);
                if (preview != null) texture.setDefaultBufferSize(preview.width, preview.height);
                camera.setPreviewTexture(texture);
                camera.startPreview();
                if (!cancelIfExpired()) WORKER.postDelayed(autofocus ? this::focusDocument : this::takePicture, 650);
            } catch (Exception error) {
                finish(null, error);
            }
        }

        private Camera.Size configure(int orientation, boolean highResolution) {
            Camera.Parameters params = camera.getParameters();
            Camera.Size picture = highResolution
                    ? largestBounded(params.getSupportedPictureSizes(), DOCUMENT_MAX_EDGE)
                    : smallerSize(params.getSupportedPictureSizes());
            if (highResolution && picture == null) {
                throw new IllegalArgumentException("相机没有可用的文档照片尺寸");
            }
            if (picture != null) params.setPictureSize(picture.width, picture.height);
            Camera.Size preview = smallerSize(params.getSupportedPreviewSizes());
            if (preview != null) params.setPreviewSize(preview.width, preview.height);
            params.setJpegQuality(highResolution ? 92 : 85);
            params.setRotation(orientation);
            if (documentMode) {
                Camera.Size configuredPicture = params.getPictureSize();
                if (configuredPicture == null
                        || Math.max(configuredPicture.width, configuredPicture.height) > DOCUMENT_MAX_EDGE) {
                    throw new IllegalArgumentException("相机没有可用的文档照片尺寸");
                }
                List<String> flashModes = params.getSupportedFlashModes();
                if (flashModes != null && flashModes.contains(Camera.Parameters.FLASH_MODE_OFF)) {
                    params.setFlashMode(Camera.Parameters.FLASH_MODE_OFF);
                }
                List<String> focusModes = params.getSupportedFocusModes();
                boolean supportsAutoFocus = focusModes != null && focusModes.contains(Camera.Parameters.FOCUS_MODE_AUTO);
                if (highResolution && supportsAutoFocus) {
                    params.setFocusMode(Camera.Parameters.FOCUS_MODE_AUTO);
                }
                autofocus = supportsAutoFocus && Camera.Parameters.FOCUS_MODE_AUTO.equals(params.getFocusMode());
            }
            camera.setParameters(params);
            return preview;
        }

        private void focusDocument() {
            if (finished || cancelIfExpired() || takingPicture) return;
            WATCHDOG.postDelayed(focusFallback, AUTOFOCUS_WAIT_MS);
            try {
                camera.autoFocus((success, source) -> WORKER.post(this::takePicture));
            } catch (RuntimeException ignored) {
                takePicture();
            }
        }

        void takePicture() {
            if (finished || cancelIfExpired() || takingPicture) return;
            takingPicture = true;
            WATCHDOG.removeCallbacks(focusFallback);
            try {
                camera.takePicture(null, null, (bytes, source) -> finish(bytes, null));
            } catch (RuntimeException error) {
                finish(null, error);
            }
        }

        private boolean cancelIfExpired() {
            if (!request.complete.get()) return false;
            finish(null, null);
            return true;
        }

        void finish(byte[] bytes, Exception error) {
            if (finished) return;
            finished = true;
            WATCHDOG.removeCallbacks(focusFallback);
            if (camera != null) {
                try {
                    camera.stopPreview();
                } catch (RuntimeException ignored) {
                }
                try {
                    camera.release();
                } catch (RuntimeException ignored) {
                }
            }
            if (texture != null) {
                try {
                    texture.release();
                } catch (RuntimeException ignored) {
                }
            }
            busy = false;

            if (request.complete.get()) return;
            JSONObject reply = null;
            File published = null;
            if (error == null) {
                try {
                    if (bytes == null || bytes.length < 4) throw new IOException("相机返回空照片");
                    if (request.scan) {
                        if (bytes.length > SCAN_MAX_BYTES) throw new IOException("照片超过 12 MiB");
                        if ((bytes[0] & 0xff) != 0xff || (bytes[1] & 0xff) != 0xd8
                                || (bytes[bytes.length - 2] & 0xff) != 0xff
                                || (bytes[bytes.length - 1] & 0xff) != 0xd9) {
                            throw new IOException("相机返回不完整的 JPEG");
                        }
                    }
                    BitmapFactory.Options bounds = new BitmapFactory.Options();
                    bounds.inJustDecodeBounds = true;
                    BitmapFactory.decodeByteArray(bytes, 0, bytes.length, bounds);
                    if (bounds.outWidth < 1 || bounds.outHeight < 1) {
                        throw new IOException("相机返回无效照片");
                    }
                    if (documentMode && Math.max(bounds.outWidth, bounds.outHeight) > DOCUMENT_MAX_EDGE) {
                        throw new IOException("相机返回的文档照片超过尺寸上限");
                    }
                    if (request.complete.get()) return;
                    reply = StationFiles.result(true)
                            .put("camera", request.index)
                            .put("width", bounds.outWidth)
                            .put("height", bounds.outHeight)
                            .put("bytes", bytes.length);
                    if (request.document) {
                        reply.put("document", documentMode).put("document_fallback", documentFallback);
                    }
                    if (request.scan) {
                        request.saveScan(bytes, reply);
                        return;
                    }
                    File destination = StationFiles.file(request.context, request.id + ".jpg");
                    StationFiles.publish(destination, bytes);
                    published = destination;
                } catch (Exception fileError) {
                    error = fileError;
                }
            }
            boolean reported = request.report(reply, error);
            if (published != null) {
                if (!reported || error != null) {
                    published.delete();
                } else {
                    StationFiles.prune(request.context, "[a-f0-9]{32}\\.jpg", 12);
                }
            }
        }
    }

    private static Camera.Size smallerSize(List<Camera.Size> sizes) {
        if (sizes == null || sizes.isEmpty()) return null;
        Camera.Size best = largestBounded(sizes, MAX_EDGE);
        if (best != null) return best;
        Camera.Size smallest = sizes.get(0);
        for (Camera.Size size : sizes) {
            if ((long) size.width * size.height < (long) smallest.width * smallest.height) smallest = size;
        }
        return smallest;
    }

    private static Camera.Size largestBounded(List<Camera.Size> sizes, int maxEdge) {
        if (sizes == null) return null;
        Camera.Size best = null;
        for (Camera.Size size : sizes) {
            if (Math.max(size.width, size.height) <= maxEdge
                    && (best == null || (long) size.width * size.height > (long) best.width * best.height)) {
                best = size;
            }
        }
        return best;
    }
}
