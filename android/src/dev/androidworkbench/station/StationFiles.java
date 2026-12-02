package dev.androidworkbench.station;

import android.content.Context;
import android.system.ErrnoException;
import android.system.Os;
import android.system.OsConstants;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.UUID;
import java.util.regex.Pattern;

final class StationFiles {
    static final int SCAN_QUEUE_LIMIT = 3;
    private static final Pattern SCAN_NAME = Pattern.compile("scan-[a-f0-9]{32}\\.jpg");

    private StationFiles() {}

    static String newId() {
        return UUID.randomUUID().toString().replace("-", "");
    }

    static File file(Context context, String name) {
        return new File(context.getFilesDir(), name);
    }

    static void publish(File destination, byte[] contents) throws IOException {
        File temporary = stage(destination, contents);
        try {
            move(temporary, destination);
        } finally {
            temporary.delete();
        }
    }

    static File stage(File destination, byte[] contents) throws IOException {
        File temporary = new File(destination.getParentFile(),
                "." + destination.getName() + "." + newId() + ".part");
        boolean ready = false;
        try {
            try (FileOutputStream stream = new FileOutputStream(temporary)) {
                stream.write(contents);
                stream.getFD().sync();
            }
            ready = true;
            return temporary;
        } finally {
            if (!ready) temporary.delete();
        }
    }

    static void linkNew(File temporary, File destination) throws IOException {
        try {
            Os.link(temporary.getPath(), destination.getPath());
        } catch (ErrnoException error) {
            throw new IOException("无法保存待入箱照片", error);
        }
        String syncError = "照片已写入，但无法确认保存完成";
        try {
            FileDescriptor directory = Os.open(destination.getParent(),
                    OsConstants.O_RDONLY | OsConstants.O_NOFOLLOW | OsConstants.O_CLOEXEC, 0);
            try {
                // Android's public SDK omits O_DIRECTORY, so check the opened descriptor.
                if (!OsConstants.S_ISDIR(Os.fstat(directory).st_mode)) {
                    throw new IOException(syncError);
                }
                Os.fsync(directory);
            } finally {
                Os.close(directory);
            }
        } catch (ErrnoException error) {
            throw new IOException(syncError, error);
        }
    }

    static int scanCount(Context context) {
        String[] names = context.getFilesDir().list((dir, name) -> SCAN_NAME.matcher(name).matches());
        return names == null ? -1 : names.length;
    }

    static void move(File source, File destination) throws IOException {
        if (!source.renameTo(destination)) {
            throw new IOException("无法保存 " + destination.getName());
        }
    }

    static void reply(Context context, String id, JSONObject reply) throws IOException {
        publish(file(context, id + ".json"),
                (reply.toString() + "\n").getBytes(StandardCharsets.UTF_8));
    }

    static JSONObject result(boolean ok) throws JSONException {
        return new JSONObject().put("ok", ok);
    }

    static void prune(Context context, String namePattern, int limit) {
        File[] files = context.getFilesDir().listFiles(
                (dir, name) -> name.matches(namePattern));
        if (files == null || files.length <= limit) return;
        Arrays.sort(files, (left, right) -> Long.compare(right.lastModified(), left.lastModified()));
        for (int index = limit; index < files.length; index++) files[index].delete();
    }
}
