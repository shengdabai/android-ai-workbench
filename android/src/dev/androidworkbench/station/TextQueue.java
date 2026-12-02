package dev.androidworkbench.station;

import android.content.Context;

import org.json.JSONException;
import org.json.JSONObject;

import java.nio.ByteBuffer;
import java.nio.CharBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.CharsetEncoder;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;

/** Shared limit and atomic publication for manual notes and QR notes. */
final class TextQueue {
    static final int TEXT_QUEUE_LIMIT = 6;
    private static final int TEXT_MAX_UNITS = 1000;
    private static final int TEXT_MAX_BYTES = 8192;
    private static final String TEXT_ENTRY_PATTERN = "text-[a-f0-9]{32}\\.json";

    private TextQueue() {}

    static int count(Context context) {
        String[] names = context.getFilesDir().list((directory, name) -> name.matches(TEXT_ENTRY_PATTERN));
        return names == null ? -1 : names.length;
    }

    static synchronized String publish(Context context, String kind, String text) {
        if (text.length() > TEXT_MAX_UNITS) return "内容过长，最多 " + TEXT_MAX_UNITS + " 字符。草稿已保留。";
        if (text.indexOf('\u0000') >= 0) return "内容包含无效字符，请修改后再存。";
        if (isBlank(text)) return "内容为空，请先写点什么。";
        byte[] payload;
        try {
            payload = textPayload(kind, text);
        } catch (CharacterCodingException | JSONException invalid) {
            return "内容包含无效字符，请修改后再存。";
        }
        if (payload.length > TEXT_MAX_BYTES) return "内容过长，请缩短后再存。草稿已保留。";
        int pending = count(context);
        if (pending < 0) return "无法读取文字队列，请重试。草稿已保留。";
        if (pending >= TEXT_QUEUE_LIMIT) {
            return "已有 " + TEXT_QUEUE_LIMIT + " 条待入箱文字。请连接 Mac，等入箱后再存。草稿已保留。";
        }
        try {
            StationFiles.publish(StationFiles.file(context, "text-" + StationFiles.newId() + ".json"), payload);
        } catch (Exception failed) {
            return "保存失败，请重试。草稿已保留。";
        }
        return null;
    }

    private static boolean isBlank(String text) {
        for (int index = 0; index < text.length(); index++) {
            char c = text.charAt(index);
            if (!Character.isWhitespace(c) && !Character.isSpaceChar(c)) return false;
        }
        return true;
    }

    private static byte[] textPayload(String kind, String text)
            throws CharacterCodingException, JSONException {
        String json = new JSONObject().put("kind", kind).put("text", text).toString();
        // Strict encoding: unpaired surrogates are rejected instead of replaced.
        CharsetEncoder encoder = StandardCharsets.UTF_8.newEncoder()
                .onMalformedInput(CodingErrorAction.REPORT)
                .onUnmappableCharacter(CodingErrorAction.REPORT);
        ByteBuffer encoded = encoder.encode(CharBuffer.wrap(json));
        byte[] bytes = new byte[encoded.remaining()];
        encoded.get(bytes);
        return bytes;
    }

}
