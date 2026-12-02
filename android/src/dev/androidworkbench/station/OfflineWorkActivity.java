package dev.androidworkbench.station;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Bundle;
import android.os.Handler;
import android.text.Editable;
import android.text.InputFilter;
import android.text.InputType;
import android.text.TextWatcher;
import android.util.AtomicFile;
import android.view.Gravity;
import android.view.View;
import android.view.inputmethod.InputMethodManager;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileNotFoundException;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicLong;

public final class OfflineWorkActivity extends Activity {
    private static final int BACKGROUND = Color.rgb(14, 26, 32);
    private static final int PANEL = Color.rgb(41, 64, 74);
    private static final int PRIMARY = Color.rgb(58, 113, 97);
    private static final int INK = Color.rgb(235, 241, 244);
    private static final int MUTED = Color.rgb(158, 184, 191);
    private static final int ACCENT = Color.rgb(150, 224, 197);
    private static final int MAX_TASKS = 20;
    private static final int TASK_LENGTH = 100;
    private static final int DRAFT_LENGTH = 4000;
    private static final String LIST_FILE = "offline-work-list.json";
    private static final String DRAFT_FILE = "offline-work-draft.txt";
    private static final String RECOVERY_FILE = "offline-work-draft-recovery.txt";
    private static final long RECOVERY_DELAY_MS = 500L;
    private static final ExecutorService DISK = Executors.newSingleThreadExecutor();
    private static final AtomicLong OCR_DRAFT_VERSION = new AtomicLong();

    interface DraftReply {
        void finished(String failure);
    }

    static void appendRecognizedText(Context context, String text, DraftReply reply) {
        Context app = context.getApplicationContext();
        DISK.execute(() -> {
            String addition = text.trim();
            if (addition.isEmpty()) {
                reply.finished("没有可保存的识别文字。");
                return;
            }
            try {
                String saved = readFile(app, DRAFT_FILE, 4 * DRAFT_LENGTH);
                String current = readFile(app, RECOVERY_FILE, 4 * DRAFT_LENGTH, saved);
                String updated = current;
                if (current.isEmpty()) {
                    updated = addition;
                } else if (!current.equals(addition) && !current.endsWith("\n\n" + addition)) {
                    updated = current + "\n\n" + addition;
                }
                if (updated.length() > DRAFT_LENGTH) {
                    reply.finished("草稿容量不足。请缩短识别文字或整理已有草稿。");
                    return;
                }
                try {
                    commitDraft(app, updated);
                } finally {
                    // The recovery file may have advanced even if a later write failed.
                    OCR_DRAFT_VERSION.incrementAndGet();
                }
                reply.finished(null);
            } catch (IOException | RuntimeException error) {
                reply.finished("未能确认草稿保存。请打开草稿检查，识别文字仍在当前页面。");
            }
        });
    }
    private static final String[] TEMPLATES = {
            "选题：\n目标读者：\n他们遇到的具体问题：\n手头的证据或案例：\n下一步：",
            "调研问题：\n来源和日期：\n已经核实的事实：\n待验证的推断：\n下一步核验：",
            "交付物：\n验收依据：\n本次结果：\n待修问题：\n下一步与截止时间："
    };

    private interface ListEdit {
        void apply(List<Task> tasks) throws IOException;
    }

    private static final class ListFullException extends IOException {}

    private static final class Task {
        final String id;
        final String text;
        boolean done;

        Task(String id, String text, boolean done) {
            this.id = id;
            this.text = text;
            this.done = done;
        }
    }

    private ScrollView scroll;
    private LinearLayout listPage;
    private LinearLayout draftPage;
    private LinearLayout rows;
    private EditText taskInput;
    private EditText draft;
    private TextView listStatus;
    private TextView draftStatus;
    private Button addTask;
    private Button saveDraft;
    private Button copyDraft;
    private final List<Button> templateButtons = new ArrayList<>();
    private List<Task> tasks = new ArrayList<>();
    private String savedDraft = "";
    private long loadedOcrDraftVersion;
    private boolean showDraft;
    private boolean listReady;
    private boolean draftReady;
    private boolean listBusy;
    private boolean draftBusy;
    private boolean recoveryPending;
    private final Handler handler = new Handler();
    private final Runnable recoveryTick = this::flushRecovery;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(BACKGROUND);
        LinearLayout page = column();
        page.setPadding(dp(20), dp(18), dp(20), dp(20));
        page.setFocusableInTouchMode(true);
        scroll.addView(page);
        setContentView(scroll);

        LinearLayout header = row();
        TextView title = label("离线工作", 25, INK);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        header.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        Button back = button("返回", PANEL);
        back.setOnClickListener(view -> onBackPressed());
        header.addView(back);
        page.addView(header);

        LinearLayout tabs = row();
        Button listTab = button("任务清单", PANEL);
        listTab.setOnClickListener(view -> switchPage(false));
        addWeighted(tabs, listTab);
        Button draftTab = button("写作草稿", PANEL);
        draftTab.setOnClickListener(view -> switchPage(true));
        addWeighted(tabs, draftTab);
        page.addView(tabs);

        listPage = column();
        buildList();
        page.addView(listPage);
        draftPage = column();
        buildDraft();
        page.addView(draftPage);

        page.requestFocus();
        switchPage(saved != null && saved.getBoolean("draft_page"));
        loadList();
        loadDraft(saved == null ? null : saved.getString("working_draft"),
                saved == null ? null : saved.getString("saved_draft_baseline"));
    }

    @Override protected void onResume() {
        super.onResume();
        if (draftReady && loadedOcrDraftVersion != OCR_DRAFT_VERSION.get()) reloadDraftAfterOcr();
    }

    private void buildList() {
        LinearLayout addRow = row();
        taskInput = input("输入一件要做的事", TASK_LENGTH);
        taskInput.setSingleLine(true);
        addWeighted(addRow, taskInput);
        addTask = button("添加事项", PRIMARY);
        addTask.setEnabled(false);
        addTask.setOnClickListener(view -> addTask());
        addRow.addView(addTask);
        listPage.addView(addRow);
        listStatus = status("正在读取任务清单");
        listPage.addView(listStatus);
        rows = column();
        listPage.addView(rows);
    }

    private void buildDraft() {
        LinearLayout choices = row();
        String[] names = {"选题模板", "调研模板", "复盘模板"};
        for (int i = 0; i < names.length; i++) {
            final String template = TEMPLATES[i];
            Button item = button(names[i], PANEL);
            item.setEnabled(false);
            item.setOnClickListener(view -> insertTemplate(template));
            templateButtons.add(item);
            addWeighted(choices, item);
        }
        draftPage.addView(choices);
        draft = input("写下草稿，完成后点保存", DRAFT_LENGTH);
        draft.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE);
        draft.setMinLines(6);
        draft.setMaxLines(12);
        draft.setGravity(Gravity.TOP | Gravity.START);
        draft.setEnabled(false);
        draft.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence value, int start, int count, int after) {}
            @Override public void onTextChanged(CharSequence value, int start, int before, int count) {}
            @Override public void afterTextChanged(Editable value) {
                if (!draftReady) return;
                recoveryPending = true;
                handler.removeCallbacks(recoveryTick);
                handler.postDelayed(recoveryTick, RECOVERY_DELAY_MS);
            }
        });
        draftPage.addView(draft, new LinearLayout.LayoutParams(-1, -2));

        LinearLayout actions = row();
        saveDraft = button("保存草稿", PRIMARY);
        saveDraft.setEnabled(false);
        saveDraft.setOnClickListener(view -> saveDraft(false));
        addWeighted(actions, saveDraft);
        copyDraft = button("复制草稿", PANEL);
        copyDraft.setEnabled(false);
        copyDraft.setOnClickListener(view -> copyDraft());
        addWeighted(actions, copyDraft);
        draftPage.addView(actions);
        draftStatus = status("正在读取草稿");
        draftPage.addView(draftStatus);
    }

    private void switchPage(boolean nextIsDraft) {
        if (showDraft != nextIsDraft) hideKeyboard();
        showDraft = nextIsDraft;
        listPage.setVisibility(showDraft ? View.GONE : View.VISIBLE);
        draftPage.setVisibility(showDraft ? View.VISIBLE : View.GONE);
        scroll.smoothScrollTo(0, 0);
    }

    @Override
    protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        state.putBoolean("draft_page", showDraft);
        if (draftReady && loadedOcrDraftVersion == OCR_DRAFT_VERSION.get()) {
            state.putString("working_draft", draft.getText().toString());
            state.putString("saved_draft_baseline", savedDraft);
        }
    }

    @Override
    protected void onStop() {
        flushRecovery();
        super.onStop();
    }

    @Override
    public void onBackPressed() {
        if (draftBusy || listBusy) return;
        if (!draftReady || savedDraft.contentEquals(draft.getText())) {
            finish();
            return;
        }
        new AlertDialog.Builder(this)
                .setMessage("草稿还有未保存的改动。")
                .setPositiveButton("保存并返回", (dialog, which) -> saveDraft(true))
                .setNegativeButton("放弃改动", (dialog, which) -> discardRecovery())
                .setNeutralButton("继续编辑", null)
                .show();
    }

    private void loadList() {
        DISK.execute(() -> {
            try {
                List<Task> loaded = readTasks(getApplicationContext());
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    tasks = loaded;
                    listReady = true;
                    renderTasks();
                });
            } catch (IOException | JSONException error) {
                runOnUiThread(() -> {
                    if (!isDestroyed()) listStatus.setText("读取清单失败，原有资料已保留。");
                });
            }
        });
    }

    private void reloadDraftAfterOcr() {
        if (isDestroyed()) return;
        stopPendingRecovery();
        draftBusy = false;
        draftReady = false;
        draft.setEnabled(false);
        setDraftActions(false);
        loadDraft(null, null);
    }

    private void loadDraft(String unsaved, String baseline) {
        DISK.execute(() -> {
            try {
                String value = readFile(getApplicationContext(), DRAFT_FILE, 4 * DRAFT_LENGTH);
                String journal = readFile(getApplicationContext(), RECOVERY_FILE, 4 * DRAFT_LENGTH, null);
                if (value.length() > DRAFT_LENGTH || (journal != null && journal.length() > DRAFT_LENGTH)) {
                    throw new IOException("draft length");
                }
                String recovered = journal == null ? value : journal;
                boolean useSnapshot = unsaved != null && value.equals(baseline);
                String working = useSnapshot ? unsaved : recovered;
                long version = OCR_DRAFT_VERSION.get();
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    if (version != OCR_DRAFT_VERSION.get()) {
                        reloadDraftAfterOcr();
                        return;
                    }
                    loadedOcrDraftVersion = version;
                    savedDraft = value;
                    draft.setText(working);
                    draftReady = true;
                    draft.setEnabled(true);
                    setDraftActions(true);
                    if (!value.equals(working)) {
                        draftStatus.setText("已恢复未保存的草稿。");
                    } else {
                        draftStatus.setText(value.isEmpty() ? "草稿只保存在此手机。" : "已读取手机上的草稿。");
                    }
                    if (useSnapshot && !working.equals(recovered)) {
                        recoveryPending = true;
                        handler.postDelayed(recoveryTick, RECOVERY_DELAY_MS);
                    }
                });
            } catch (IOException error) {
                runOnUiThread(() -> {
                    if (!isDestroyed()) draftStatus.setText("读取草稿失败，原有资料已保留。");
                });
            }
        });
    }

    private void addTask() {
        String value = taskInput.getText().toString().trim();
        if (value.isEmpty() || value.indexOf('\n') >= 0 || value.indexOf('\r') >= 0) {
            listStatus.setText("请输入一行事项。");
            return;
        }
        editList(current -> {
            if (current.size() >= MAX_TASKS) throw new ListFullException();
            current.add(new Task(StationFiles.newId(), value, false));
        }, () -> {
            if (value.contentEquals(taskInput.getText())) taskInput.setText("");
            hideKeyboard();
        });
    }

    private void editList(ListEdit edit, Runnable complete) {
        if (!listReady || listBusy) return;
        listBusy = true;
        renderTasks();
        DISK.execute(() -> {
            try {
                Context app = getApplicationContext();
                List<Task> current = readTasks(app);
                edit.apply(current);
                writeTasks(app, current);
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    tasks = current;
                    listBusy = false;
                    renderTasks();
                    if (complete != null) complete.run();
                });
            } catch (IOException | JSONException error) {
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    listBusy = false;
                    renderTasks();
                    listStatus.setText(error instanceof ListFullException ? "清单最多保存 20 项。"
                            : "保存清单失败。请检查手机空间后重试。");
                });
            }
        });
    }

    private void renderTasks() {
        rows.removeAllViews();
        addTask.setEnabled(listReady && !listBusy && tasks.size() < MAX_TASKS);
        int remaining = 0;
        for (Task task : tasks) {
            if (!task.done) remaining++;
            LinearLayout line = row();
            CheckBox checked = new CheckBox(this);
            checked.setText(task.text);
            checked.setTextColor(INK);
            checked.setTextSize(16);
            checked.setMinHeight(dp(48));
            checked.setButtonTintList(ColorStateList.valueOf(ACCENT));
            checked.setChecked(task.done);
            checked.setEnabled(!listBusy);
            checked.setOnCheckedChangeListener((view, done) -> editList(current -> {
                for (Task item : current) {
                    if (item.id.equals(task.id)) item.done = done;
                }
            }, null));
            addWeighted(line, checked);
            Button remove = button("删除", PANEL);
            remove.setContentDescription("删除事项 " + task.text);
            remove.setEnabled(!listBusy);
            remove.setOnClickListener(view -> new AlertDialog.Builder(this)
                    .setMessage("删除这项任务？")
                    .setPositiveButton("删除事项", (dialog, which) ->
                            editList(current -> {
                                for (int index = 0; index < current.size(); index++) {
                                    if (current.get(index).id.equals(task.id)) {
                                        current.remove(index);
                                        break;
                                    }
                                }
                            }, null))
                    .setNegativeButton("取消", null)
                    .show());
            line.addView(remove);
            rows.addView(line);
        }
        if (listBusy) listStatus.setText("正在保存清单");
        else if (tasks.isEmpty()) listStatus.setText("还没有事项。");
        else if (tasks.size() == MAX_TASKS) listStatus.setText("清单已满。剩余 " + remaining + " 项待办。");
        else listStatus.setText("剩余 " + remaining + " 项待办");
    }

    private void insertTemplate(String template) {
        if (!draftReady || draftBusy) return;
        if (draft.getText().toString().trim().isEmpty()) {
            applyTemplate(template);
            return;
        }
        new AlertDialog.Builder(this)
                .setMessage("用模板替换当前编辑内容？已保存的草稿会保留，直到你再次保存。")
                .setPositiveButton("替换内容", (dialog, which) -> applyTemplate(template))
                .setNegativeButton("取消", null)
                .show();
    }

    private void applyTemplate(String template) {
        draft.setText(template);
        draft.setSelection(template.length());
        draftStatus.setText("模板已填入，编辑后点保存。");
    }

    private void setDraftActions(boolean enabled) {
        saveDraft.setEnabled(enabled);
        copyDraft.setEnabled(enabled);
        for (Button item : templateButtons) item.setEnabled(enabled);
    }

    private void stopPendingRecovery() {
        handler.removeCallbacks(recoveryTick);
        recoveryPending = false;
    }

    private void flushRecovery() {
        if (!draftReady || !recoveryPending) return;
        stopPendingRecovery();
        String value = draft.getText().toString();
        Context app = getApplicationContext();
        long version = loadedOcrDraftVersion;
        DISK.execute(() -> {
            if (version != OCR_DRAFT_VERSION.get()) return;
            try {
                writeFile(app, RECOVERY_FILE, value);
            } catch (IOException error) {
                runOnUiThread(() -> {
                    if (!isDestroyed()) draftStatus.setText("无法保存恢复副本。可手动保存草稿。");
                });
            }
        });
    }

    private void discardRecovery() {
        stopPendingRecovery();
        draftBusy = true;
        draft.setEnabled(false);
        setDraftActions(false);
        Context app = getApplicationContext();
        long version = loadedOcrDraftVersion;
        DISK.execute(() -> {
            if (version != OCR_DRAFT_VERSION.get()) {
                runOnUiThread(this::reloadDraftAfterOcr);
                return;
            }
            try {
                clearRecovery(app);
                runOnUiThread(() -> {
                    if (!isDestroyed()) finish();
                });
            } catch (IOException error) {
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    draftBusy = false;
                    draft.setEnabled(true);
                    setDraftActions(true);
                    draftStatus.setText("无法清除恢复副本。草稿仍在。");
                });
            }
        });
    }

    private void saveDraft(boolean closeOnSuccess) {
        if (!draftReady || draftBusy) return;
        String value = draft.getText().toString();
        stopPendingRecovery();
        draftBusy = true;
        setDraftActions(false);
        if (closeOnSuccess) draft.setEnabled(false);
        long version = loadedOcrDraftVersion;
        DISK.execute(() -> {
            if (version != OCR_DRAFT_VERSION.get()) {
                runOnUiThread(this::reloadDraftAfterOcr);
                return;
            }
            try {
                Context app = getApplicationContext();
                commitDraft(app, value);
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    draftBusy = false;
                    savedDraft = value;
                    if (closeOnSuccess) {
                        finish();
                        return;
                    }
                    setDraftActions(true);
                    draftStatus.setText(value.contentEquals(draft.getText()) ? "草稿已保存在手机。"
                            : "上一版已保存，当前改动尚未保存。");
                });
            } catch (IOException error) {
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    draftBusy = false;
                    draft.setEnabled(true);
                    setDraftActions(true);
                    draftStatus.setText("保存失败，编辑内容仍在。请重试。");
                });
            }
        });
    }

    private void copyDraft() {
        String value = draft.getText().toString();
        if (value.trim().isEmpty()) {
            draftStatus.setText("草稿还没有内容。");
            return;
        }
        ClipboardManager clipboard = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
        clipboard.setPrimaryClip(ClipData.newPlainText("工作草稿", value));
        draftStatus.setText("草稿已复制。");
    }

    private static List<Task> readTasks(Context context) throws IOException, JSONException {
        String text = readFile(context, LIST_FILE, 24_000);
        List<Task> result = new ArrayList<>();
        if (text.isEmpty()) return result;
        JSONArray array = new JSONArray(text);
        if (array.length() > MAX_TASKS) throw new IOException("too many tasks");
        Set<String> ids = new HashSet<>();
        for (int i = 0; i < array.length(); i++) {
            JSONObject value = array.getJSONObject(i);
            String id = value.getString("id");
            String task = value.getString("text");
            if (!id.matches("[a-f0-9]{32}") || !ids.add(id)
                    || task.trim().isEmpty() || task.length() > TASK_LENGTH) {
                throw new IOException("invalid task");
            }
            result.add(new Task(id, task, value.getBoolean("done")));
        }
        return result;
    }

    private static void writeTasks(Context context, List<Task> tasks) throws JSONException, IOException {
        JSONArray array = new JSONArray();
        for (Task task : tasks) {
            JSONObject value = new JSONObject();
            value.put("id", task.id);
            value.put("text", task.text);
            value.put("done", task.done);
            array.put(value);
        }
        writeFile(context, LIST_FILE, array.toString());
    }

    private static String readFile(Context context, String name, int limit) throws IOException {
        return readFile(context, name, limit, "");
    }

    private static String readFile(Context context, String name, int limit, String missingValue) throws IOException {
        File path = StationFiles.file(context, name);
        AtomicFile file = new AtomicFile(path);
        // The app only writes bounded files. Check both versions before reading either.
        File backup = new File(path.getPath() + ".bak");
        if (path.length() > limit || backup.length() > limit) throw new IOException("file size");
        try {
            return new String(file.readFully(), StandardCharsets.UTF_8);
        } catch (FileNotFoundException error) {
            if (path.exists() || backup.exists()) throw error;
            return missingValue;
        }
    }

    private static void clearRecovery(Context context) throws IOException {
        File path = StationFiles.file(context, RECOVERY_FILE);
        new AtomicFile(path).delete();
        if (path.exists() || new File(path.getPath() + ".bak").exists()) {
            throw new IOException("cannot clear draft recovery");
        }
    }

    private static void commitDraft(Context context, String value) throws IOException {
        // If interrupted between files, the editor can recover the exact value from the journal.
        writeFile(context, RECOVERY_FILE, value);
        writeFile(context, DRAFT_FILE, value);
        clearRecovery(context);
    }

    private static void writeFile(Context context, String name, String value) throws IOException {
        AtomicFile file = new AtomicFile(StationFiles.file(context, name));
        FileOutputStream stream = file.startWrite();
        try {
            stream.write(value.getBytes(StandardCharsets.UTF_8));
            stream.getFD().sync();
        } catch (IOException error) {
            file.failWrite(stream);
            throw error;
        }
        file.finishWrite(stream);
    }

    private void hideKeyboard() {
        View focus = getCurrentFocus();
        if (focus == null) return;
        InputMethodManager manager = (InputMethodManager) getSystemService(INPUT_METHOD_SERVICE);
        manager.hideSoftInputFromWindow(focus.getWindowToken(), 0);
        focus.clearFocus();
    }

    private LinearLayout column() {
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        return layout;
    }

    private LinearLayout row() {
        LinearLayout layout = new LinearLayout(this);
        layout.setGravity(Gravity.CENTER_VERTICAL);
        return layout;
    }

    private void addWeighted(LinearLayout row, View item) {
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(0, -2, 1);
        if (row.getChildCount() > 0) params.leftMargin = dp(4);
        row.addView(item, params);
    }

    private int dp(int size) {
        return Math.round(size * getResources().getDisplayMetrics().density);
    }

    private TextView label(String text, int size, int color) {
        TextView result = new TextView(this);
        result.setText(text);
        result.setTextSize(size);
        result.setTextColor(color);
        return result;
    }

    private TextView status(String text) {
        TextView result = label(text, 14, MUTED);
        result.setPadding(0, dp(6), 0, dp(6));
        result.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        return result;
    }

    private EditText input(String hint, int limit) {
        EditText item = new EditText(this);
        item.setTextColor(INK);
        item.setHintTextColor(MUTED);
        item.setTextSize(16);
        item.setHint(hint);
        item.setFilters(new InputFilter[]{new InputFilter.LengthFilter(limit)});
        item.setBackgroundTintList(ColorStateList.valueOf(MUTED));
        return item;
    }

    private Button button(String title, int color) {
        Button result = new Button(this);
        result.setText(title);
        result.setAllCaps(false);
        result.setTextColor(INK);
        result.setTextSize(14);
        result.setMinHeight(dp(48));
        result.setBackgroundTintList(new ColorStateList(
                new int[][]{new int[]{-android.R.attr.state_enabled}, {}},
                new int[]{Color.rgb(37, 49, 53), color}));
        return result;
    }
}
