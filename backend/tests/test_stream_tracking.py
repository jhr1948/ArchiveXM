import asyncio
import unittest
from unittest.mock import patch

from services import stream_tracking as t


class StreamTrackingTests(unittest.TestCase):
    def setUp(self):
        t._streams.clear()

    def tearDown(self):
        t._streams.clear()

    def test_playback_count_and_expiry(self):
        with patch.object(t, "monotonic", return_value=100) as clock:
            a = t.register_stream(1, "xtra", "one", playback=True)
            b = t.register_stream(1, "live", "one", playback=True)
            self.assertEqual(len(t.active_streams()), 0)
            t.heartbeat_stream(a, "wrong")
            self.assertEqual(len(t.active_streams()), 0)
            t.heartbeat_stream(a, "one")
            t.heartbeat_stream(a, "one")
            t.heartbeat_stream(b, "one")
            self.assertEqual(t.active_counts()[1], 2)
            clock.return_value = 159
            t.heartbeat_stream(a, "one")
            clock.return_value = 161
            self.assertEqual(t.active_counts()[1], 1)
            clock.return_value = 220
            self.assertEqual(len(t.active_streams()), 0)
            t.heartbeat_stream(a, "one")
            self.assertEqual(t.active_counts()[1], 1)

    def test_client_details_and_elapsed(self):
        from types import SimpleNamespace
        request = SimpleNamespace(
            headers={"user-agent": "M3You/3.0", "x-real-ip": "192.168.1.42"},
            client=SimpleNamespace(host="172.18.0.2"),
        )
        info = t.playback_client_info(request)
        self.assertEqual(info["source"], "M3You")
        self.assertEqual(info["reported_ip"], "192.168.1.42")
        self.assertEqual(info["client_ip"], "172.18.0.2")
        self.assertEqual(t.playback_client_info(request, "web")["source"], "ArchiveXM Web Player")
        request.headers["user-agent"] = "BossMediaPlayer/1.0"
        self.assertEqual(t.playback_client_info(request)["source"], "Boss Media Player")
        request.headers["user-agent"] = "ExoPlayer/2.19"
        self.assertEqual(t.playback_client_info(request)["source"], "External player (ExoPlayer)")
        request.headers["x-real-ip"] = "not-an-ip"
        self.assertIsNone(t.playback_client_info(request)["reported_ip"])

        with patch.object(t, "monotonic", return_value=100) as clock:
            token = t.register_stream(1, "live", "one", playback=True, client_info=info)
            t.heartbeat_stream(token, "one")
            clock.return_value = 117
            row = t.active_streams()[0]
            self.assertEqual(row["elapsed_seconds"], 17)
            self.assertEqual(row["source"], "M3You")
            self.assertNotIn("started_monotonic", row)
        job = t.register_stream(1, "recording", "two")
        self.assertEqual(next(r for r in t.active_streams() if r["id"] == job)["source"], "ArchiveXM Recorder")

    def test_tag_playlist(self):
        source = (
            '#EXTM3U\n#EXT-X-KEY:URI="/api/streams/c/hls-key/k"\n'
            '/api/streams/c/hls-xtra-resource/encoded%3Fq%3D1\n'
            '/api/streams/c/hls-proxy/seg.aac?existing=1\n'
            'https://example.org/external.aac\n'
        )
        tagged = t.tag_playlist(source, "abc")
        self.assertIn('URI="/api/streams/c/hls-key/k?axm_stream=abc"', tagged)
        self.assertIn("encoded%3Fq%3D1?axm_stream=abc", tagged)
        self.assertIn("seg.aac?existing=1&axm_stream=abc", tagged)
        self.assertIn("https://example.org/external.aac\n", tagged)
        self.assertEqual(t.tag_playlist(tagged, "abc"), tagged)
        self.assertEqual(t.tag_playlist(source.encode(), "abc"), tagged.encode())

    def test_resource_classification(self):
        self.assertTrue(t.is_audio_resource("stream.aac?x=1"))
        self.assertTrue(t.is_audio_resource("seg.ts"))
        self.assertFalse(t.is_audio_resource("playlist.m3u8", "audio/mpegurl"))
        self.assertFalse(t.is_audio_resource("key", "application/octet-stream"))

    def test_job_cleanup_on_error(self):
        class Job:
            bearer_token = "test"

            @t.track_job("download")
            async def run(self, channel_id):
                self_test.assertEqual(t.active_counts()[5], 1)
                raise RuntimeError("failure")
        self_test = self
        with patch.object(t, "credential_for_token", return_value=5):
            with self.assertRaises(RuntimeError):
                asyncio.run(Job().run("channel"))
        self.assertEqual(len(t.active_streams()), 0)

    def test_job_does_not_expire_and_account_removal(self):
        with patch.object(t, "monotonic", return_value=100) as clock:
            job = t.register_stream(2, "recording", "one")
            clock.return_value = 50000
            self.assertEqual(t.active_counts()[2], 1)
            self.assertEqual(t.remove_credential_streams(2), 1)
            t.unregister_stream(job)
            self.assertEqual(len(t.active_streams()), 0)


if __name__ == "__main__":
    unittest.main()
