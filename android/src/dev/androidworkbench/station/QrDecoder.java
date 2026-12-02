package dev.androidworkbench.station;

import android.graphics.Bitmap;
import android.graphics.BitmapFactory;

import com.google.zxing.BinaryBitmap;
import com.google.zxing.DecodeHintType;
import com.google.zxing.LuminanceSource;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.RGBLuminanceSource;
import com.google.zxing.ReaderException;
import com.google.zxing.common.HybridBinarizer;
import com.google.zxing.qrcode.QRCodeReader;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.util.Arrays;
import java.util.Collections;
import java.util.Map;

final class QrDecoder {
    private static final int MAX_FILE = 10 * 1024 * 1024;
    private static final Map<DecodeHintType, ?> HINTS =
            Collections.singletonMap(DecodeHintType.TRY_HARDER, Boolean.TRUE);

    private QrDecoder() {}

    // Reuse the bounded compressed buffer for both decode passes, without a full-size copy.
    private static final class ImageBytes extends ByteArrayOutputStream {
        ImageBytes() { super(64 * 1024); }

        void append(byte[] block, int length) throws IOException {
            if (count + length > MAX_FILE) throw new IOException("请选择不超过 10 MiB 的图片");
            if (count + length > buf.length) {
                buf = Arrays.copyOf(buf, Math.min(MAX_FILE, Math.max(buf.length * 2, count + length)));
            }
            System.arraycopy(block, 0, buf, count, length);
            count += length;
        }

        Bitmap decode(BitmapFactory.Options options) {
            return BitmapFactory.decodeByteArray(buf, 0, count, options);
        }

        void release() { buf = null; }
    }

    private static String decode(LuminanceSource source) {
        String value = attempt(source);
        return value == null ? attempt(source.invert()) : value;
    }

    private static String attempt(LuminanceSource source) {
        try {
            String text = new QRCodeReader().decode(new BinaryBitmap(new HybridBinarizer(source)), HINTS).getText();
            return text != null && text.length() > 0 && text.length() <= 4096 ? text : null;
        } catch (ReaderException miss) {
            return null;
        }
    }

    static String camera(byte[] data, int width, int height) {
        if (data == null || width < 1 || height < 1 || (long) width * height > data.length
                || (long) width * height > 1_300_000) return null;
        return decode(new PlanarYUVLuminanceSource(data, width, height, 0, 0, width, height, false));
    }

    static String picture(InputStream input) throws IOException {
        ImageBytes bytes = new ImageBytes();
        byte[] block = new byte[16 * 1024];
        for (int n; (n = input.read(block)) != -1; ) {
            if (Thread.currentThread().isInterrupted()) throw new IOException("图片识别已取消");
            if (n == 0) throw new IOException("无法读取图片");
            bytes.append(block, n);
        }
        BitmapFactory.Options bounds = new BitmapFactory.Options();
        bounds.inJustDecodeBounds = true;
        bytes.decode(bounds);
        int width = bounds.outWidth;
        int height = bounds.outHeight;
        if (width < 1 || height < 1 || width > 16000 || height > 16000) {
            throw new IOException("图片无法读取或尺寸过大");
        }
        BitmapFactory.Options options = new BitmapFactory.Options();
        options.inSampleSize = 1;
        while ((long) (width / options.inSampleSize) * (height / options.inSampleSize) > 1_800_000
                || Math.max(width, height) / options.inSampleSize > 2048) options.inSampleSize *= 2;
        Bitmap bitmap = bytes.decode(options);
        bytes.release();
        if (bitmap == null) throw new IOException("图片无法读取");
        try {
            int w = bitmap.getWidth();
            int h = bitmap.getHeight();
            if ((long) w * h > 1_900_000 || Math.max(w, h) > 2050) throw new IOException("图片尺寸过大");
            int[] pixels = new int[w * h];
            bitmap.getPixels(pixels, 0, w, 0, 0, w, h);
            return decode(new RGBLuminanceSource(w, h, pixels));
        } finally {
            bitmap.recycle();
        }
    }
}
