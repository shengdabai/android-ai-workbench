package dev.androidworkbench.station;

import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.hardware.Camera;
import android.hardware.ConsumerIrManager;
import android.hardware.Sensor;
import android.hardware.SensorManager;
import android.os.BatteryManager;
import android.os.Build;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

@SuppressWarnings("deprecation")
final class StationInfo {
    static final String PREFS = "display";
    static final String NO_QUOTA = "等待 Mac 发送额度";
    static final String NO_MESSAGE = "按住音量减键或下方按钮说话";

    private StationInfo() {}

    static JSONObject read(Context context) throws JSONException {
        JSONArray cameras = new JSONArray();
        int count = Camera.getNumberOfCameras();
        for (int index = 0; index < count; index++) {
            Camera.CameraInfo camera = new Camera.CameraInfo();
            Camera.getCameraInfo(index, camera);
            cameras.put(new JSONObject()
                    .put("id", index)
                    .put("facing", camera.facing == Camera.CameraInfo.CAMERA_FACING_FRONT
                            ? "front" : "back")
                    .put("orientation", camera.orientation));
        }
        ConsumerIrManager ir = (ConsumerIrManager) context.getSystemService(Context.CONSUMER_IR_SERVICE);
        SensorManager sensors = (SensorManager) context.getSystemService(Context.SENSOR_SERVICE);
        boolean ambient = sensors != null && sensors.getDefaultSensor(Sensor.TYPE_AMBIENT_TEMPERATURE) != null;
        Intent battery = context.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        boolean batteryPresent = battery != null && battery.getBooleanExtra(BatteryManager.EXTRA_PRESENT, false);
        int level = batteryPresent ? battery.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) : -1;
        int scale = batteryPresent ? battery.getIntExtra(BatteryManager.EXTRA_SCALE, 0) : 0;
        int temperature = batteryPresent ? battery.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, 0) : 0;

        return StationFiles.result(true)
                .put("model", Build.MODEL)
                .put("android_api", Build.VERSION.SDK_INT)
                .put("camera_count", count)
                .put("cameras", cameras)
                .put("ir", ir != null && ir.hasIrEmitter())
                .put("ambient_temperature_sensor", ambient)
                .put("battery_level_percent", level >= 0 && scale > 0
                        ? Math.round(level * 100f / scale) : JSONObject.NULL)
                .put("battery_temperature_c", temperature != 0 ? temperature / 10.0 : JSONObject.NULL);
    }
}
