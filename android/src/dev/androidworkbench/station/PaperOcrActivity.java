package dev.androidworkbench.station;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Bundle;
import android.text.Editable;
import android.text.InputFilter;
import android.text.InputType;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.SurfaceView;
import android.view.View;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.IOException;
import java.io.InputStream;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

public final class PaperOcrActivity extends Activity implements PaperCamera.Listener {
    private static final int PICK = 31;
    private static final int CAMERA_PERMISSION = 32;
    private static final int INK = Color.rgb(235, 241, 244);
    private static final int MUTED = Color.rgb(158, 184, 191);
    private static final ExecutorService OCR = Executors.newSingleThreadExecutor();
    private static final ExecutorService NOTES = Executors.newSingleThreadExecutor();

    private PaperCamera camera;
    private SurfaceView preview;
    private TextView status;
    private CheckBox vertical;
    private EditText text;
    private Button open;
    private Button capture;
    private Button pick;
    private Button draft;
    private Button note;
    private boolean resumed;
    private boolean previewRequested = true;
    private boolean ready;
    private boolean picking;
    private boolean capturing;
    private boolean recognizing;
    private boolean writing;
    private boolean permissionRequested;
    private boolean cameraError;
    private Future<?> pending;
    private String savedDraft;
    private String savedNote;

    private interface ImageRead {
        String recognize() throws IOException;
    }

    @Override protected void onCreate(Bundle previous) {
        super.onCreate(previous);
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(Color.rgb(14, 26, 32));
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(18), dp(12), dp(18), dp(20));
        page.setFocusableInTouchMode(true);
        scroll.addView(page);
        setContentView(scroll);

        LinearLayout header = new LinearLayout(this);
        header.setGravity(Gravity.CENTER_VERTICAL);
        TextView title = label("本机纸面识字", 24, INK);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        header.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        header.addView(button("返回", this::finish));
        page.addView(header);

        status = label("让文字尽量占满画面。也可以选择手机中的图片。", 14, MUTED);
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        page.addView(status);
        vertical = new CheckBox(this);
        vertical.setText("竖排中文");
        vertical.setTextColor(INK);
        page.addView(vertical);

        preview = new SurfaceView(this);
        preview.setContentDescription("后摄纸面取景");
        int width = Math.min(dp(205), getResources().getDisplayMetrics().widthPixels - dp(36));
        LinearLayout.LayoutParams frame = new LinearLayout.LayoutParams(width, width * 4 / 3);
        frame.gravity = Gravity.CENTER_HORIZONTAL;
        page.addView(preview, frame);

        LinearLayout actions = new LinearLayout(this);
        open = button("打开后摄", this::openCamera);
        capture = button("拍照识字", this::takePicture);
        pick = button("从图片识字", this::selectPicture);
        for (Button action : new Button[]{open, capture, pick}) {
            actions.addView(action, new LinearLayout.LayoutParams(0, -2, 1));
        }
        page.addView(actions);

        text = new EditText(this);
        text.setTextColor(INK);
        text.setHintTextColor(MUTED);
        text.setHint("识别结果可在这里修改");
        text.setTextSize(17);
        text.setGravity(Gravity.TOP | Gravity.START);
        text.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE);
        text.setFilters(new InputFilter[]{new InputFilter.LengthFilter(4000)});
        text.setMinLines(4);
        text.setMaxLines(9);
        page.addView(text, new LinearLayout.LayoutParams(-1, -2));
        LinearLayout saves = new LinearLayout(this);
        draft = button("追加到草稿", () -> save(true));
        note = button("存为工作速记", () -> save(false));
        saves.addView(draft, new LinearLayout.LayoutParams(0, -2, 1));
        saves.addView(note, new LinearLayout.LayoutParams(0, -2, 1));
        page.addView(saves);
        text.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) { updateButtons(); }
            @Override public void afterTextChanged(Editable editable) {}
        });

        camera = new PaperCamera(preview, this);
        if (previous != null) {
            vertical.setChecked(previous.getBoolean("vertical"));
            text.setText(previous.getString("text", ""));
            savedDraft = previous.getString("savedDraft");
            savedNote = previous.getString("savedNote");
            previewRequested = previous.getBoolean("previewRequested", true);
        }
        preview.setVisibility(previewRequested ? View.VISIBLE : View.GONE);
        page.requestFocus();
        updateButtons();
    }

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        if (!allowed() && previewRequested && !recognizing) showPermissionHint();
        updateCamera();
    }

    @Override protected void onPause() {
        resumed = false;
        capturing = false;
        updateCamera();
        super.onPause();
    }

    @Override protected void onDestroy() {
        camera.close();
        if (pending != null) pending.cancel(true);
        super.onDestroy();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        state.putBoolean("vertical", vertical.isChecked());
        state.putBoolean("previewRequested", previewRequested);
        state.putString("text", text.getText().toString());
        state.putString("savedDraft", savedDraft);
        state.putString("savedNote", savedNote);
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (!focused) capturing = false;
        if (camera != null && resumed) updateCamera();
    }

    private boolean allowed() {
        return checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED;
    }

    private void updateCamera() {
        camera.active(resumed && hasWindowFocus() && allowed() && previewRequested && !picking && !recognizing);
        updateButtons();
    }

    private void updateButtons() {
        boolean available = !recognizing && !picking && !capturing && !writing;
        boolean hasText = text.length() > 0;
        String current = hasText ? text.getText().toString().trim() : "";
        open.setEnabled(available && !ready);
        capture.setEnabled(available && ready);
        pick.setEnabled(available);
        vertical.setEnabled(available);
        text.setEnabled(!recognizing);
        draft.setEnabled(available && !current.isEmpty() && !current.equals(savedDraft));
        note.setEnabled(available && !current.isEmpty() && !current.equals(savedNote));
    }

    private void showPermissionHint() {
        status.setText(permissionRequested && !shouldShowRequestPermissionRationale(Manifest.permission.CAMERA)
                ? "可在系统设置开启相机权限，或从图片识字。"
                : "点「打开后摄」可授权相机。也可以从图片识字。");
    }

    private void openCamera() {
        cameraError = false;
        previewRequested = true;
        preview.setVisibility(View.VISIBLE);
        if (!allowed()) {
            if (!permissionRequested || shouldShowRequestPermissionRationale(Manifest.permission.CAMERA)) {
                permissionRequested = true;
                requestPermissions(new String[]{Manifest.permission.CAMERA}, CAMERA_PERMISSION);
            } else {
                showPermissionHint();
            }
            return;
        }
        status.setText("正在打开后摄。");
        updateCamera();
    }

    @Override public void onRequestPermissionsResult(int request, String[] names, int[] results) {
        super.onRequestPermissionsResult(request, names, results);
        if (request != CAMERA_PERMISSION) return;
        if (!allowed()) showPermissionHint();
        updateCamera();
    }

    private void takePicture() {
        if (!ready || capturing || recognizing) return;
        capturing = true;
        cameraError = false;
        status.setText("正在对焦和拍照。");
        camera.capture();
        updateButtons();
    }

    @Override public void ready(boolean cameraReady) {
        ready = cameraReady;
        if (cameraReady && !cameraError) status.setText("让文字占满画面，然后点「拍照识字」。");
        updateButtons();
    }

    @Override public void image(byte[] jpeg, int clockwiseRotation) {
        if (!capturing) return;
        capturing = false;
        boolean columnText = vertical.isChecked();
        recognize(() -> PaperOcr.recognize(getApplicationContext(), jpeg, clockwiseRotation, columnText));
    }

    @Override public void error(String message) {
        capturing = false;
        ready = false;
        cameraError = true;
        status.setText(message);
        updateButtons();
    }

    private void selectPicture() {
        if (picking || recognizing) return;
        picking = true;
        updateCamera();
        Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType("image/*")
                .putExtra(Intent.EXTRA_LOCAL_ONLY, true);
        try {
            startActivityForResult(intent, PICK);
        } catch (RuntimeException error) {
            picking = false;
            updateCamera();
            status.setText("手机上没有可用的本地图片选择器。");
        }
    }

    @Override protected void onActivityResult(int request, int code, Intent data) {
        super.onActivityResult(request, code, data);
        if (request != PICK) return;
        picking = false;
        Uri uri = data == null ? null : data.getData();
        if (code != RESULT_OK || uri == null) {
            updateCamera();
            return;
        }
        if (!"content".equals(uri.getScheme())) {
            updateCamera();
            status.setText("无法读取这张图片。");
            return;
        }
        boolean columnText = vertical.isChecked();
        recognize(() -> {
            try (InputStream stream = getApplicationContext().getContentResolver().openInputStream(uri)) {
                return PaperOcr.recognize(getApplicationContext(), stream, 0, columnText);
            }
        });
    }

    private void recognize(ImageRead input) {
        previewRequested = false;
        recognizing = true;
        preview.setVisibility(View.GONE);
        updateCamera();
        status.setText("手机正在本机识字。首次加载语言模型需要一些时间。");
        pending = OCR.submit(() -> {
            String recognized = "";
            String failure = null;
            try {
                recognized = input.recognize();
            } catch (IOException error) {
                failure = error.getCause() == null ? error.getMessage() : "本机识字失败。请裁剪图片后重试。";
            } catch (RuntimeException error) {
                failure = "无法读取图片或识别失败。";
            }
            String value = recognized;
            String message = failure;
            runOnUiThread(() -> {
                if (isDestroyed() || isFinishing()) return;
                recognizing = false;
                pending = null;
                if (message != null) {
                    status.setText(message);
                } else if (value.isEmpty()) {
                    status.setText("未识别到文字。请让纸面清晰、光线充足后再试。");
                } else {
                    savedDraft = null;
                    savedNote = null;
                    text.setText(value);
                    status.setText("识别完成。可以修改文字，再选择保存。");
                }
                updateButtons();
            });
        });
    }

    private void save(boolean toDraft) {
        String value = text.getText().toString().trim();
        if (value.isEmpty() || writing) return;
        writing = true;
        status.setText("正在保存。");
        updateButtons();
        if (toDraft) {
            OfflineWorkActivity.appendRecognizedText(getApplicationContext(), value,
                    failure -> finishSave(true, value, failure));
        } else {
            NOTES.execute(() -> {
                String failure;
                try {
                    failure = TextQueue.publish(getApplicationContext(), "note", value);
                } catch (RuntimeException error) {
                    failure = "未能确认速记保存。识别文字仍在当前页面。";
                }
                finishSave(false, value, failure);
            });
        }
    }

    private void finishSave(boolean toDraft, String value, String failure) {
        runOnUiThread(() -> {
            if (isDestroyed()) return;
            writing = false;
            if (failure != null) {
                status.setText(failure);
            } else if (toDraft) {
                savedDraft = value;
                status.setText("已保存到手机草稿。可在离线工作台查看。");
            } else {
                savedNote = value;
                status.setText("速记已保存在手机。Mac 工作台上线后会收取。");
            }
            updateButtons();
        });
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private TextView label(String value, int size, int color) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(size);
        view.setTextColor(color);
        return view;
    }

    private Button button(String title, Runnable action) {
        Button view = new Button(this);
        view.setText(title);
        view.setTextSize(14);
        view.setTextColor(INK);
        view.setAllCaps(false);
        view.setMinHeight(dp(48));
        view.setOnClickListener(button -> action.run());
        return view;
    }
}
