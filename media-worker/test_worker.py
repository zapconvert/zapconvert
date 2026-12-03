"""Unit tests for the ZapConvert media worker (no external dependencies)."""

import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import worker


class TestFfmpegArgs(unittest.TestCase):
    def test_existing_ops_preserved(self):
        for op in ("audio", "mp4", "compress-video", "gif", "pdf-docx", "pdf-xlsx"):
            self.assertIn(op, worker.OUTPUT)

    def test_new_conversion_ops_registered(self):
        expected = {
            "audio-wav": ("wav", "audio/wav"),
            "audio-flac": ("flac", "audio/flac"),
            "audio-m4a": ("m4a", "audio/mp4"),
            "audio-ogg": ("ogg", "audio/ogg"),
            "audio-opus": ("opus", "audio/opus"),
            "webm": ("webm", "video/webm"),
            "webp-anim": ("webp", "image/webp"),
            "mute-video": ("mp4", "video/mp4"),
        }
        for op, meta in expected.items():
            self.assertEqual(worker.OUTPUT[op], meta)

    def test_audio_formats_args(self):
        wav_cmd = worker.ffmpeg_args("audio-wav", "in.mp3", "out.wav", {"sample_rate": 48000})
        self.assertIn("pcm_s16le", wav_cmd)
        self.assertIn("-ar", wav_cmd)
        self.assertIn("48000", wav_cmd)

        flac_cmd = worker.ffmpeg_args("audio-flac", "in.wav", "out.flac", {})
        self.assertIn("flac", flac_cmd)
        self.assertIn("-vn", flac_cmd)

        m4a_cmd = worker.ffmpeg_args("audio-m4a", "in.mp3", "out.m4a", {"bitrate": 256})
        self.assertIn("aac", m4a_cmd)
        self.assertIn("256k", m4a_cmd)
        self.assertIn("+faststart", m4a_cmd)

        ogg_cmd = worker.ffmpeg_args("audio-ogg", "in.wav", "out.ogg", {"bitrate": 320})
        self.assertIn("libvorbis", ogg_cmd)
        self.assertIn("320k", ogg_cmd)

        opus_cmd = worker.ffmpeg_args("audio-opus", "in.wav", "out.opus", {"bitrate": 96})
        self.assertIn("libopus", opus_cmd)
        self.assertIn("96k", opus_cmd)

    def test_video_formats_args(self):
        webm_cmd = worker.ffmpeg_args("webm", "in.mp4", "out.webm", {"strength": "max", "height": 720})
        self.assertIn("libvpx-vp9", webm_cmd)
        self.assertIn("38", webm_cmd)
        self.assertIn("libopus", webm_cmd)
        self.assertTrue(any("720" in a for a in webm_cmd))

        webp_cmd = worker.ffmpeg_args("webp-anim", "in.mp4", "out.webp", {"seconds": 10, "quality": 80, "scale": 0.5})
        self.assertIn("libwebp", webp_cmd)
        self.assertIn("80", webp_cmd)
        self.assertIn("-t", webp_cmd)
        self.assertIn("10.000", webp_cmd)

        mute_cmd = worker.ffmpeg_args("mute-video", "in.mp4", "out.mp4", {"start": 2, "end": 7})
        self.assertIn("-an", mute_cmd)
        self.assertIn("-ss", mute_cmd)
        self.assertIn("2.000", mute_cmd)
        self.assertIn("-t", mute_cmd)
        self.assertIn("5.000", mute_cmd)

    def test_malformed_params_fallback_safely(self):
        bad = {"bitrate": "not-a-num", "scale": "nan", "height": None, "seconds": "inf", "quality": -999}
        self.assertIn("192k", worker.ffmpeg_args("audio", "in.wav", "out.mp3", bad))
        self.assertIn("libwebp", worker.ffmpeg_args("webp-anim", "in.mp4", "out.webp", bad))
        self.assertIn("scale=trunc(iw*1.0/2)*2:-2", worker.scale_filter(bad))
        self.assertEqual(worker.trim_window({"start": "nan", "end": "inf"}), (None, None))


class TestWorkerHttp(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.orig_work = worker.WORK
        self.orig_token = worker.TOKEN
        worker.WORK = self.tmpdir
        worker.TOKEN = "secret-token"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), worker.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        worker.WORK = self.orig_work
        worker.TOKEN = self.orig_token
        os.rmdir(self.tmpdir)

    def _req(self, method, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        resp_headers = dict(resp.getheaders())
        conn.close()
        return status, resp_headers, data

    def test_health_reports_ops(self):
        status, _, data = self._req("GET", "/health")
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertEqual(payload["status"], "up")
        self.assertEqual(payload["ops"], sorted(worker.OUTPUT.keys()))

    def test_auth_and_validation(self):
        status, _, _ = self._req("POST", "/convert", b"abc", {"X-Op": "audio-wav"})
        self.assertEqual(status, 401)

        status, _, _ = self._req(
            "POST", "/convert", b"abc", {"X-Worker-Token": "secret-token", "X-Op": "nonexistent"}
        )
        self.assertEqual(status, 400)

    def test_convert_streams_and_cleans_scratch_dir(self):
        def fake_run_job(op, src, dst, params):
            self.assertEqual(op, "audio-flac")
            self.assertTrue(os.path.exists(src))
            with open(dst, "wb") as f:
                f.write(b"fLaC-fake-bytes")

        with mock.patch.object(worker, "run_job", side_effect=fake_run_job):
            status, hdrs, body = self._req(
                "POST",
                "/convert",
                b"raw-wav-input",
                {
                    "X-Worker-Token": "secret-token",
                    "X-Op": "audio-flac",
                    "X-Ext": "wav",
                    "X-Params": json.dumps(["not-a-dict"]),
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("Content-Type"), "audio/flac")
        self.assertEqual(body, b"fLaC-fake-bytes")
        # Scratch directory must be empty right after the server handler finishes its finally block.
        import time
        deadline = time.monotonic() + 1.0
        while os.listdir(self.tmpdir) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(os.listdir(self.tmpdir), [])


if __name__ == "__main__":
    unittest.main()
