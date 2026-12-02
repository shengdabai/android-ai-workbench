package dev.androidworkbench.station;

import android.app.Activity;
import android.content.Intent;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Bundle;
import android.os.Handler;
import android.text.InputFilter;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.Locale;
import java.util.Random;
import java.util.Set;

public final class ToolsActivity extends Activity {
    private static final int BACKGROUND = Color.rgb(14, 26, 32);
    private static final int INK = Color.rgb(235, 241, 244);
    private static final int MUTED = Color.rgb(158, 184, 191);
    private static final int ACCENT = Color.rgb(150, 224, 197);
    private static final int PANEL = Color.rgb(41, 64, 74);
    private static final int PRIMARY = Color.rgb(58, 113, 97);
    private static final int[] DURATIONS = {1, 5, 25};

    private final Handler handler = new Handler();
    private final Runnable tick = this::refreshTimer;
    private final Random random = new Random();
    private final Button[] durations = new Button[DURATIONS.length];
    private boolean resumed;
    private boolean busy;
    private String timerError;
    private TextView clock;
    private TextView status;
    private Button cancel;
    private EditText choices;
    private TextView pickResult;
    private TextView diceResult;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(BACKGROUND);
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(20), dp(16), dp(20), dp(20));
        page.setFocusableInTouchMode(true);
        scroll.addView(page);
        setContentView(scroll);

        LinearLayout header = new LinearLayout(this);
        header.setGravity(Gravity.CENTER_VERTICAL);
        TextView title = label("离线工具箱", 26, INK);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        header.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        Button back = button("返回工作站", PANEL);
        back.setOnClickListener(view -> onBackPressed());
        header.addView(back);
        page.addView(header);

        section(page, "专注计时");
        clock = label("--:--", 44, INK);
        clock.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        clock.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_YES);
        page.addView(clock);
        status = label("正在读取计时", 14, MUTED);
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        page.addView(status);
        LinearLayout presets = new LinearLayout(this);
        for (int index = 0; index < DURATIONS.length; index++) {
            int minutes = DURATIONS[index];
            Button start = button(minutes + " 分钟", PRIMARY);
            start.setContentDescription("开始 " + minutes + " 分钟专注");
            start.setEnabled(false);
            start.setOnClickListener(view -> changeTimer(minutes));
            durations[index] = start;
            LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(0, -2, 1);
            if (index > 0) params.leftMargin = dp(4);
            presets.addView(start, params);
        }
        page.addView(presets);
        cancel = button("取消专注", PANEL);
        cancel.setEnabled(false);
        cancel.setOnClickListener(view -> changeTimer(0));
        page.addView(cancel, new LinearLayout.LayoutParams(-1, -2));

        section(page, "随机抽签");
        choices = new EditText(this);
        choices.setTextColor(INK);
        choices.setHintTextColor(MUTED);
        choices.setTextSize(16);
        choices.setHint("每行写一个选项，共 2–12 个");
        choices.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE);
        choices.setMinLines(2);
        choices.setMaxLines(4);
        choices.setGravity(Gravity.TOP | Gravity.START);
        choices.setFilters(new InputFilter[]{new InputFilter.LengthFilter(960)});
        choices.setBackgroundTintList(ColorStateList.valueOf(MUTED));
        page.addView(choices, new LinearLayout.LayoutParams(-1, -2));
        Button draw = button("抽一个", PRIMARY);
        draw.setOnClickListener(view -> drawChoice());
        page.addView(draw, new LinearLayout.LayoutParams(-1, -2));
        pickResult = result();
        page.addView(pickResult);

        section(page, "六面骰子");
        LinearLayout dice = new LinearLayout(this);
        dice.setGravity(Gravity.CENTER_VERTICAL);
        Button roll = button("掷骰子", PANEL);
        roll.setOnClickListener(view -> {
            int points = random.nextInt(6) + 1;
            diceResult.setText("掷出 " + points + " 点");
        });
        dice.addView(roll);
        diceResult = result();
        diceResult.setPadding(dp(12), 0, 0, 0);
        dice.addView(diceResult);
        page.addView(dice);

        if (saved != null) {
            choices.setText(saved.getCharSequence("choices"));
            pickResult.setText(saved.getCharSequence("pick"));
            diceResult.setText(saved.getCharSequence("dice"));
        }
        page.requestFocus();
    }

    @Override
    public void onBackPressed() {
        if (isTaskRoot()) startActivity(new Intent(this, MainActivity.class));
        finish();
    }

    @Override
    protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        state.putCharSequence("choices", choices.getText().toString());
        state.putCharSequence("pick", pickResult.getText());
        state.putCharSequence("dice", diceResult.getText());
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        busy = true;
        FocusTimer.restore(this, this::timerChanged);
    }

    @Override
    protected void onPause() {
        resumed = false;
        handler.removeCallbacks(tick);
        super.onPause();
    }

    private void changeTimer(int minutes) {
        if (busy) return;
        busy = true;
        timerError = null;
        refreshTimer();
        if (minutes == 0) {
            FocusTimer.cancel(this, this::timerChanged);
        } else {
            FocusTimer.start(this, minutes, this::timerChanged);
        }
    }

    private void timerChanged(String error) {
        runOnUiThread(() -> {
            if (isDestroyed()) return;
            busy = false;
            timerError = error;
            refreshTimer();
        });
    }

    private void refreshTimer() {
        handler.removeCallbacks(tick);
        if (!resumed) return;
        FocusTimer.State timer = FocusTimer.state(this);
        long remaining = timer.remainingMillis();
        long seconds = (remaining + 999) / 1000;
        if (timer.active() && remaining == 0 && !busy) {
            busy = true;
            FocusTimer.restore(this, this::timerChanged);
        }
        String time = timer.active()
                ? String.format(Locale.ROOT, "%02d:%02d", seconds / 60, seconds % 60)
                : "--:--";
        if (!time.contentEquals(clock.getText())) {
            clock.setText(time);
            clock.setContentDescription(timer.active()
                    ? "剩余 " + seconds / 60 + " 分 " + seconds % 60 + " 秒" : "当前没有运行中的计时");
        }
        String notice;
        if (timerError != null) notice = timerError;
        else if (timer.active()) notice = seconds == 0 ? "专注结束，正在保存" : "专注进行中";
        else if (timer.finished) notice = "已完成 " + timer.minutes + " 分钟专注";
        else notice = "选择一段时间开始专注";
        if (!notice.contentEquals(status.getText())) status.setText(notice);
        for (Button duration : durations) duration.setEnabled(!busy && !timer.active());
        cancel.setEnabled(!busy && timer.active());
        if (timer.active()) {
            long toNextSecond = remaining % 1000;
            handler.postDelayed(tick, toNextSecond == 0 ? 1000 : toNextSecond);
        }
    }

    private void drawChoice() {
        Set<String> distinct = new LinkedHashSet<>();
        for (String line : choices.getText().toString().split("\\r\\n|\\n|\\r")) {
            String choice = line.trim();
            if (!choice.isEmpty()) distinct.add(choice);
        }
        if (distinct.size() < 2 || distinct.size() > 12) {
            pickResult.setText("请输入 2–12 个不同的选项。");
            return;
        }
        ArrayList<String> options = new ArrayList<>(distinct);
        pickResult.setText("抽中：" + options.get(random.nextInt(options.size())));
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private TextView label(String value, int size, int color) {
        TextView label = new TextView(this);
        label.setText(value);
        label.setTextSize(size);
        label.setTextColor(color);
        return label;
    }

    private TextView result() {
        TextView result = label("", 16, ACCENT);
        result.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        return result;
    }

    private void section(LinearLayout page, String heading) {
        TextView title = label(heading, 17, ACCENT);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        title.setPadding(0, dp(12), 0, dp(4));
        page.addView(title);
    }

    private Button button(String title, int color) {
        Button button = new Button(this);
        button.setText(title);
        button.setTextSize(14);
        button.setTextColor(INK);
        button.setAllCaps(false);
        button.setMinHeight(dp(48));
        button.setBackgroundTintList(new ColorStateList(
                new int[][]{{-android.R.attr.state_enabled}, {}},
                new int[]{Color.rgb(37, 49, 53), color}));
        return button;
    }
}
