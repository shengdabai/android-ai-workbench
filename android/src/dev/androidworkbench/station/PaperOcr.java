package dev.androidworkbench.station;

import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Matrix;

import com.googlecode.tesseract.android.TessBaseAPI;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;

final class PaperOcr {
    private static final int MAX_BYTES = 12 * 1024 * 1024;
    private static final int MAX_PIXELS = 2_000_000;
    private static final int MAX_EDGE = 2300;
    private static final int MAX_TEXT_UNITS = 4000;
    private static final String TRUNCATED = "\n\n[后续文字因长度上限省略]";
    private static final String MODEL_DIRECTORY = "paper-ocr-tessdata-4.1.0";
    private static final Object MODEL_LOCK = new Object();
    private static final String CHINESE_HASH = "a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730";
    private static final String ENGLISH_HASH = "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2";
    private static final String VERTICAL_HASH = "ea672a78157199c333aa12ec4e74550077689b545df5fc770903716850c8b2e5";

    private PaperOcr() {}

    static String recognize(Context context, byte[] image, int clockwiseRotation) throws IOException {
        return recognize(context, image, clockwiseRotation, false);
    }

    static String recognize(Context context, byte[] image, int clockwiseRotation, boolean vertical)
            throws IOException {
        if (image == null) throw new IOException("没有收到图片。");
        return recognizeImage(context, image, image.length, clockwiseRotation, vertical);
    }

    static String recognize(Context context, InputStream input, int clockwiseRotation) throws IOException {
        return recognize(context, input, clockwiseRotation, false);
    }

    static String recognize(Context context, InputStream input, int clockwiseRotation, boolean vertical)
            throws IOException {
        if (input == null) throw new IOException("无法读取图片。");
        try {
            ImageBuffer image = new ImageBuffer();
            byte[] chunk = new byte[32 * 1024];
            for (int length; (length = input.read(chunk)) != -1; ) {
                if (Thread.currentThread().isInterrupted()) throw new IOException("已取消识字。");
                if (length == 0) throw new IOException("无法继续读取图片。");
                if (image.size() + length > MAX_BYTES) throw new IOException("图片超过 12 MiB。");
                image.write(chunk, 0, length);
            }
            return recognizeImage(context, image.bytes(), image.size(), clockwiseRotation, vertical);
        } catch (OutOfMemoryError error) {
            throw new IOException("图片占用内存过多，请裁剪后再试。", error);
        }
    }

    private static final class ImageBuffer extends ByteArrayOutputStream {
        byte[] bytes() {
            return buf;
        }
    }

    private static String recognizeImage(Context context, byte[] data, int length, int clockwiseRotation,
            boolean vertical) throws IOException {
        if (length < 1 || length > MAX_BYTES) throw new IOException("请使用不超过 12 MiB 的图片。");
        if (clockwiseRotation % 90 != 0) throw new IOException("无法确定图片方向。");
        Bitmap bitmap = null;
        TessBaseAPI engine = null;
        try {
            bitmap = decode(data, length, clockwiseRotation);
            File modelPath = prepareModels(context, vertical);
            if (Thread.currentThread().isInterrupted()) throw new IOException("已取消识字。");
            engine = new TessBaseAPI();
            String language = vertical ? "chi_sim_vert" : "chi_sim+eng";
            if (!engine.init(modelPath.getAbsolutePath(), language, TessBaseAPI.OEM_LSTM_ONLY)) {
                throw new IOException("本机文字模型无法加载。");
            }
            engine.setPageSegMode(vertical ? TessBaseAPI.PageSegMode.PSM_SINGLE_BLOCK_VERT_TEXT
                    : TessBaseAPI.PageSegMode.PSM_AUTO);
            engine.setVariable("user_defined_dpi", "300");
            engine.setImage(bitmap);
            return cleanText(engine.getUTF8Text());
        } catch (OutOfMemoryError error) {
            throw new IOException("图片占用内存过多，请裁剪后再试。", error);
        } catch (LinkageError | RuntimeException error) {
            throw new IOException("本机识字暂时不可用，请重试。", error);
        } finally {
            try {
                if (engine != null) engine.recycle();
            } finally {
                if (bitmap != null) bitmap.recycle();
            }
        }
    }

    private static Bitmap decode(byte[] data, int length, int clockwiseRotation) throws IOException {
        BitmapFactory.Options bounds = new BitmapFactory.Options();
        bounds.inJustDecodeBounds = true;
        BitmapFactory.decodeByteArray(data, 0, length, bounds);
        if (bounds.outWidth < 1 || bounds.outHeight < 1 || bounds.outWidth > 16000
                || bounds.outHeight > 16000
                || (!"image/jpeg".equals(bounds.outMimeType) && !"image/png".equals(bounds.outMimeType))) {
            throw new IOException("请使用可读取的 JPEG 或 PNG 图片。");
        }
        BitmapFactory.Options options = new BitmapFactory.Options();
        options.inPreferredConfig = Bitmap.Config.ARGB_8888;
        int sample = 1;
        while (true) {
            int width = (bounds.outWidth + sample - 1) / sample;
            int height = (bounds.outHeight + sample - 1) / sample;
            if ((long) width * height <= MAX_PIXELS && Math.max(width, height) <= MAX_EDGE) break;
            sample *= 2;
        }
        options.inSampleSize = sample;
        Bitmap decoded = BitmapFactory.decodeByteArray(data, 0, length, options);
        if (decoded == null) throw new IOException("无法打开图片。");
        Bitmap result = decoded;
        try {
            if ((long) decoded.getWidth() * decoded.getHeight() > MAX_PIXELS
                    || Math.max(decoded.getWidth(), decoded.getHeight()) > MAX_EDGE) {
                throw new IOException("图片尺寸过大，请裁剪后再试。");
            }
            Matrix transform = orientationMatrix(jpegOrientation(data, length), clockwiseRotation);
            if (!transform.isIdentity()) {
                result = Bitmap.createBitmap(decoded, 0, 0, decoded.getWidth(), decoded.getHeight(),
                        transform, true);
            }
            if (result.hasAlpha()) {
                Bitmap opaque = Bitmap.createBitmap(result.getWidth(), result.getHeight(), Bitmap.Config.ARGB_8888);
                try {
                    Canvas canvas = new Canvas(opaque);
                    canvas.drawColor(Color.WHITE);
                    canvas.drawBitmap(result, 0, 0, null);
                    opaque.setHasAlpha(false);
                } catch (RuntimeException | Error failure) {
                    opaque.recycle();
                    throw failure;
                }
                if (result != decoded) result.recycle();
                result = opaque;
            }
            return result;
        } catch (IOException | RuntimeException | Error failure) {
            result.recycle();
            throw failure;
        } finally {
            if (result != decoded) decoded.recycle();
        }
    }

    private static Matrix orientationMatrix(int orientation, int fallback) {
        Matrix matrix = new Matrix();
        switch (orientation) {
            case 2: matrix.setScale(-1, 1); break;
            case 3: matrix.setRotate(180); break;
            case 4: matrix.setScale(1, -1); break;
            case 5: matrix.setRotate(90); matrix.postScale(-1, 1); break;
            case 6: matrix.setRotate(90); break;
            case 7: matrix.setRotate(-90); matrix.postScale(-1, 1); break;
            case 8: matrix.setRotate(-90); break;
            // Camera1's setRotation(0) can emit Orientation=1 for sensor-aligned pixels.
            // An explicit non-identity EXIF orientation already describes the correction.
            default: matrix.setRotate(fallback % 360); break;
        }
        return matrix;
    }

    private static int jpegOrientation(byte[] image, int length) {
        if (length < 4 || u8(image[0]) != 0xff || u8(image[1]) != 0xd8) return 0;
        int position = 2;
        while (position + 3 < length && u8(image[position++]) == 0xff) {
            while (position < length && u8(image[position]) == 0xff) position++;
            if (position + 2 >= length) return 0;
            int marker = u8(image[position++]);
            if (marker == 0xda || marker == 0xd9) return 0;
            int size = u8(image[position]) * 256 + u8(image[position + 1]);
            if (size < 2 || size > length - position) return 0;
            int payload = position + 2;
            if (marker == 0xe1 && size >= 16 && image[payload] == 'E' && image[payload + 1] == 'x'
                    && image[payload + 2] == 'i' && image[payload + 3] == 'f'
                    && image[payload + 4] == 0 && image[payload + 5] == 0) {
                int orientation = tiffOrientation(image, payload + 6, size - 8);
                if (orientation != 0) return orientation;
            }
            position += size;
        }
        return 0;
    }

    private static int tiffOrientation(byte[] image, int offset, int length) {
        ByteBuffer tiff = ByteBuffer.wrap(image, offset, length).slice();
        int order = tiff.getShort(0) & 0xffff;
        if (order == 0x4949) tiff.order(ByteOrder.LITTLE_ENDIAN);
        else if (order != 0x4d4d) return 0;
        if ((tiff.getShort(2) & 0xffff) != 42) return 0;
        long directory = tiff.getInt(4) & 0xffffffffL;
        if (directory < 8 || directory > length - 2) return 0;
        int entries = tiff.getShort((int) directory) & 0xffff;
        int start = (int) directory + 2;
        if (entries > (length - start) / 12) return 0;
        for (int index = 0; index < entries; index++) {
            int entry = start + 12 * index;
            if ((tiff.getShort(entry) & 0xffff) == 0x0112 && tiff.getShort(entry + 2) == 3
                    && tiff.getInt(entry + 4) == 1) {
                int value = tiff.getShort(entry + 8) & 0xffff;
                return value >= 1 && value <= 8 ? value : 0;
            }
        }
        return 0;
    }

    private static int u8(byte value) {
        return value & 255;
    }

    private static File prepareModels(Context context, boolean vertical) throws IOException {
        synchronized (MODEL_LOCK) {
            File parent = new File(context.getFilesDir(), MODEL_DIRECTORY);
            File models = new File(parent, "tessdata");
            if (!models.isDirectory() && !models.mkdirs() && !models.isDirectory()) {
                throw new IOException("无法创建本机文字模型目录。");
            }
            if (vertical) {
                prepareModel(context, models, "chi_sim_vert", VERTICAL_HASH);
            } else {
                prepareModel(context, models, "chi_sim", CHINESE_HASH);
                prepareModel(context, models, "eng", ENGLISH_HASH);
            }
            return parent;
        }
    }

    private static void prepareModel(Context context, File directory, String language, String hash)
            throws IOException {
        String name = language + ".traineddata";
        File model = new File(directory, name);
        File temporary = new File(directory, "." + name + ".part");
        try {
            byte[] chunk = new byte[32 * 1024];
            if (model.isFile()) {
                try (InputStream input = new FileInputStream(model)) {
                    if (hash.equals(hex(copyWithDigest(input, null, chunk)))) return;
                }
            }
            try (InputStream input = context.getAssets().open("ocr/" + name);
                    FileOutputStream output = new FileOutputStream(temporary)) {
                if (!hash.equals(hex(copyWithDigest(input, output, chunk)))) {
                    throw new IOException("本机文字模型校验失败。");
                }
                output.getFD().sync();
            }
            if (!temporary.renameTo(model)) throw new IOException("无法保存本机文字模型。");
        } finally {
            if (temporary.exists()) temporary.delete();
        }
    }

    private static byte[] copyWithDigest(InputStream input, FileOutputStream output, byte[] chunk)
            throws IOException {
        MessageDigest digest;
        try {
            digest = MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException error) {
            throw new IOException("无法检查本机文字模型。", error);
        }
        for (int length; (length = input.read(chunk)) != -1; ) {
            if (Thread.currentThread().isInterrupted()) throw new IOException("已取消识字。");
            digest.update(chunk, 0, length);
            if (output != null) output.write(chunk, 0, length);
        }
        return digest.digest();
    }

    private static String hex(byte[] bytes) {
        char[] chars = "0123456789abcdef".toCharArray();
        StringBuilder text = new StringBuilder(bytes.length * 2);
        for (byte value : bytes) {
            text.append(chars[u8(value) >>> 4]).append(chars[u8(value) & 15]);
        }
        return text.toString();
    }

    private static String cleanText(String value) {
        if (value == null) return "";
        String text = value.replace("\r\n", "\n").replace('\r', '\n').replace("\u0000", "").trim();
        if (text.length() <= MAX_TEXT_UNITS) return text;
        int limit = MAX_TEXT_UNITS - TRUNCATED.length();
        if (Character.isHighSurrogate(text.charAt(limit - 1))) limit--;
        return text.substring(0, limit).trim() + TRUNCATED;
    }
}
