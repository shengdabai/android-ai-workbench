import array
from datetime import datetime, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

import providers


class AudioTests(unittest.TestCase):
    def decode_sample(self, seconds, amplitude):
        with TemporaryDirectory(prefix="wb-provider-test-") as directory:
            path = Path(directory) / "generated.wav"
            samples = array.array("h", [amplitude, -amplitude] * int(8000 * seconds))
            with wave.open(str(path), "wb") as writer:
                writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                writer.writeframes(samples.tobytes())
            return providers._bounded_audio(path)

    def test_audio_decodes_to_mono_16k_pcm(self):
        self.assertEqual(len(self.decode_sample(1, 1200)), 32000)

    def test_silence_rejected(self):
        with self.assertRaisesRegex(providers.ProviderError, "太安静"):
            self.decode_sample(1, 0)

    def test_short_recording_rejected(self):
        with self.assertRaisesRegex(providers.ProviderError, "太短"):
            self.decode_sample(0.1, 1200)

    def test_long_recording_rejected(self):
        with self.assertRaisesRegex(providers.ProviderError, "超过 16 秒"):
            self.decode_sample(17, 1200)


class QuotaTests(unittest.TestCase):
    fetched = datetime(2026, 11, 12, 2, 30, tzinfo=timezone.utc)

    def test_valid_windows_are_labeled_with_shanghai_times(self):
        window = {
            "usedPercent": 25,
            "windowDurationMins": 300,
            "resetsAt": int(self.fetched.timestamp()),
        }
        response = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": window,
                    "secondary": {"usedPercent": 60, "windowDurationMins": 10080},
                },
            },
        }
        result = providers._quota_text(response, self.fetched)
        self.assertIn("5 小时窗口剩余 75%（11-12 10:30 重置）", result)
        self.assertIn("7 天窗口剩余 40%（重置时间未回传）", result)
        self.assertIn("北京时间 11-12 10:30 查询", result)

    def test_unavailable_windows_are_rejected(self):
        malformed = {
            "rateLimits": {"primary": {"usedPercent": -1, "windowDurationMins": 300}},
        }
        with self.assertRaisesRegex(providers.ProviderError, "暂未提供"):
            providers._quota_text(malformed, self.fetched)


class HomeStatusTests(unittest.TestCase):
    def test_unset_ha_host_raises_without_network(self):
        with patch.dict(os.environ, {"ANDROID_WORKBENCH_HA_HOST": ""}), \
             patch.object(providers, "HA_HOST", ""), \
             patch("providers.http.client.HTTPConnection") as conn:
            with self.assertRaisesRegex(providers.ProviderError, "ANDROID_WORKBENCH_HA_HOST"):
                providers.home_status()
            conn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
