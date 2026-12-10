import json
import os
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from modules.config import format_time, unique_output_path
from modules.ffmpeg_builder import build_ffmpeg_command
from modules.media_probe import _nvenc_cache, get_media_info, supports_nvenc
from modules.processor import process_batch
from modules.ui.app import VideoBatchProcessor
from modules.ui.tab_crop import apply_global_crop
from modules.ui.tab_cut import (
    apply_global_cut,
    set_cut_end_current,
    set_cut_start_current,
)
from modules.ui import tab_upscale


def _ffprobe_all(path):
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-show_chapters", path,
    ]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
    return json.loads(r.stdout)


class TestAuditFixes(unittest.TestCase):
    def test_1_cut_duration_subtitles_chapters_and_av_sync(self):
        with tempfile.TemporaryDirectory() as td:
            srt_path = os.path.join(td, "subs.srt")
            with open(srt_path, "w", encoding="utf-8") as f:
                f.write(
                    "1\n00:00:00,500 --> 00:00:01,500\nEarly\n\n"
                    "2\n00:00:02,000 --> 00:00:03,000\nMiddle\n\n"
                    "3\n00:00:04,500 --> 00:00:05,500\nLate\n"
                )
            meta_path = os.path.join(td, "chapters.txt")
            with open(meta_path, "w", encoding="utf-8") as f:
                f.write(
                    ";FFMETADATA1\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=3000\ntitle=Ch1\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=3000\nEND=6000\ntitle=Ch2\n"
                )
            src_mkv = os.path.join(td, "input.mkv")
            # 6s video, audio delayed by +0.25s, subtitles, chapters
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=6",
                    "-itsoffset", "0.25", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                    "-i", srt_path,
                    "-i", meta_path,
                    "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
                    "-map_metadata", "3",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-c:s", "srt",
                    src_mkv,
                ],
                check=True,
            )

            info = get_media_info(src_mkv)
            opts = {
                "container_format": ".mkv",
                "audio_only": False,
                "video_convert": False,
                "audio_convert": False,
                "remove_hdr": False,
                "crop_enabled": False,
                "crop_overrides": {},
                "crop_global": {"mode": "pixels", "left": 0, "right": 0, "top": 0, "bottom": 0},
                "cut_enabled": True,
                "cut_overrides": {},
                "cut_global": {"enabled": True, "start": 1.0, "end": 3.5},
                "resolution_profiles": {},
                "subtitle_insert": False,
                "subtitle_keep": "all",
                "subtitle_languages": [],
                "audio_keep_mode": "all",
                "audio_languages": [],
                "audio_tracks_to_keep": "",
                "encoder": "cpu (x265)",
                "quality": 28,
            }
            cmd = build_ffmpeg_command(src_mkv, opts, info)
            out_mkv = cmd[-1]
            subprocess.run(cmd, check=True)

            probed = _ffprobe_all(out_mkv)
            out_dur = float(probed["format"]["duration"])
            self.assertGreaterEqual(out_dur, 2.3)
            self.assertLessEqual(out_dur, 2.7)

            # Verify subtitles do not extend past 2.7s
            out_srt = os.path.join(td, "out_subs.srt")
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", out_mkv, "-map", "0:s:0", out_srt],
                check=True,
            )
            with open(out_srt, "r", encoding="utf-8") as f:
                sub_text = f.read()
            self.assertNotIn("Late", sub_text)

            # Verify chapters do not extend past 2.7s
            for ch in probed.get("chapters", []):
                self.assertLessEqual(float(ch["end_time"]), 2.7)

            # Verify audio relative offset (~0.25s) is preserved when cutting from 0.0
            opts_offset = dict(opts)
            opts_offset["cut_global"] = {"enabled": True, "start": 0.0, "end": 2.5}
            opts_offset["subtitle_keep"] = "none"
            cmd2 = build_ffmpeg_command(src_mkv, opts_offset, info)
            subprocess.run(cmd2, check=True)
            probed2 = _ffprobe_all(cmd2[-1])
            v_stream = next(s for s in probed2["streams"] if s["codec_type"] == "video")
            a_stream = next(s for s in probed2["streams"] if s["codec_type"] == "audio")
            v_start = float(v_stream.get("start_time", 0.0))
            a_start = float(a_stream.get("start_time", 0.0))
            self.assertGreater(a_start - v_start, 0.15)

    def test_2_global_cut_crop_persistence_and_ms_precision(self):
        root = tk.Tk()
        root.withdraw()
        try:
            with patch.object(VideoBatchProcessor, "refresh_files", lambda self: None):
                app = VideoBatchProcessor(root)
            app.files = ["vid1.mkv", "vid2.mkv"]
            app.info = {
                "vid1.mkv": {"width": 1920, "height": 1080, "duration": 20.0, "fps": 25.0, "audio_streams": [], "audio_count": 0, "hdr_type": "SDR", "is_hdr": False},
                "vid2.mkv": {"width": 1280, "height": 720, "duration": 30.0, "fps": 25.0, "audio_streams": [], "audio_count": 0, "hdr_type": "SDR", "is_hdr": False},
            }
            app.refresh_list()
            app.file_list.selection_set(0)
            with patch.object(app, "load_preview", lambda *a, **kw: None):
                app.on_file_selected()

                # Set cut with millisecond precision
                app.preview_seconds = 1.345
                set_cut_start_current(app)
                self.assertEqual(app.vars["cut_start"].get(), "00:00:01.345")

                app.preview_seconds = 8.678
                set_cut_end_current(app)
                self.assertEqual(app.vars["cut_end"].get(), "00:00:08.678")

                apply_global_cut(app)

                # Set global crop
                app.vars["crop_left"].set("10")
                app.vars["crop_right"].set("20")
                with patch("modules.ui.tab_crop.messagebox.showinfo"):
                    apply_global_crop(app)

                # Switch to second video; global cut/crop should still be preserved
                app.file_list.selection_clear(0, "end")
                app.file_list.selection_set(2)
                app.on_file_selected()

                opts = app.collect_options()
                self.assertTrue(opts["cut_global"]["enabled"])
                self.assertAlmostEqual(opts["cut_global"]["start"], 1.345, places=3)
                self.assertAlmostEqual(opts["cut_global"]["end"], 8.678, places=3)
                self.assertEqual(opts["crop_global"]["left"], 10.0)
                self.assertEqual(opts["crop_global"]["right"], 20.0)
        finally:
            root.destroy()

    def test_3_ai_upscale_cancel_and_error_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.mp4")
            with open(src, "wb") as f:
                f.write(b"fake")

            fake_info = {
                "width": 320, "height": 240, "sar": 1.0,
                "rate": "25/1", "fps": 25.0, "duration": 2.0,
                "interlaced": False, "audio": [], "subs": [],
            }
            opts = {
                "target_h": 720, "deinterlace": "Never", "throttle": 0.0,
                "quality": 22, "encoder": "cpu (x265)", "nvenc_preset": "p5",
            }

            class FakePipe:
                def __init__(self, data_chunk=None, block_write=False):
                    self.data_chunk = data_chunk
                    self.block_write = block_write
                    self.closed = threading.Event()

                def read(self, n):
                    if self.closed.is_set():
                        return b""
                    return self.data_chunk or (b"\x01" * n)

                def write(self, data):
                    if self.block_write:
                        self.closed.wait(timeout=5.0)
                        raise BrokenPipeError("pipe closed")
                    return len(data)

                def close(self):
                    self.closed.set()

                def readline(self):
                    return b""

            class FakeProc:
                def __init__(self, stdout=None, stdin=None):
                    self.stdout = stdout
                    self.stdin = stdin
                    self.stderr = FakePipe()
                    self.returncode = None
                    self.killed = False

                def poll(self):
                    return self.returncode

                def terminate(self):
                    self.kill()

                def kill(self):
                    self.killed = True
                    self.returncode = -9
                    if self.stdout:
                        self.stdout.close()
                    if self.stdin:
                        self.stdin.close()

                def wait(self, timeout=None):
                    if self.returncode is None:
                        self.returncode = 0
                    return self.returncode

            frame_size = 320 * 240 * 3
            procs_created = []

            def fake_popen(cmd, **kwargs):
                if "pipe:1" in cmd:
                    p = FakeProc(stdout=FakePipe(data_chunk=b"\x10" * frame_size))
                else:
                    out_p = cmd[-1]
                    with open(out_p, "wb") as pf:
                        pf.write(b"partial")
                    p = FakeProc(stdin=FakePipe(block_write=True))
                procs_created.append(p)
                return p

            import numpy as np

            # Case A: User cancellation while writer is blocked
            stop_ev = threading.Event()
            call_count = {"n": 0}

            def fake_run_model_cancel(model, half, arr, ow, oh):
                call_count["n"] += 1
                if call_count["n"] >= 2:
                    stop_ev.set()
                return np.zeros((arr.shape[0], oh, ow, 3), dtype=np.uint8)

            with patch.object(tab_upscale, "probe_video", return_value=fake_info), \
                 patch.object(tab_upscale, "get_model", return_value=(object(), 4, False)), \
                 patch.object(tab_upscale, "_run_model", side_effect=fake_run_model_cancel), \
                 patch.object(tab_upscale.subprocess, "Popen", side_effect=fake_popen):
                t0 = time.monotonic()
                status, _ = tab_upscale.upscale_file(src, opts, "model.pth", stop_ev, lambda *a: None)
                elapsed = time.monotonic() - t0
                self.assertEqual(status, "cancelled")
                self.assertLess(elapsed, 3.0)
                self.assertTrue(all(p.killed for p in procs_created))
                self.assertEqual([f for f in os.listdir(td) if "upscaled" in f], [])

            # Case B: _run_model raises OOM -> cleans up and does NOT set stop_ev
            procs_created.clear()
            stop_ev2 = threading.Event()

            with patch.object(tab_upscale, "probe_video", return_value=fake_info), \
                 patch.object(tab_upscale, "get_model", return_value=(object(), 4, False)), \
                 patch.object(tab_upscale, "_run_model", side_effect=RuntimeError("CUDA OOM")), \
                 patch.object(tab_upscale.subprocess, "Popen", side_effect=fake_popen):
                t0 = time.monotonic()
                with self.assertRaises(RuntimeError):
                    tab_upscale.upscale_file(src, opts, "model.pth", stop_ev2, lambda *a: None)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 3.0)
                self.assertFalse(stop_ev2.is_set())
                self.assertTrue(all(p.killed for p in procs_created))
                self.assertEqual([f for f in os.listdir(td) if "upscaled" in f], [])

    def test_4_unique_output_paths_and_same_language_subs(self):
        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "movie")
            p1 = unique_output_path(base, "_processed", ".mkv", timestamp="20261210_120000")
            with open(p1, "wb") as f:
                f.write(b"1")
            p2 = unique_output_path(base, "_processed", ".mkv", timestamp="20261210_120000")
            self.assertNotEqual(p1, p2)
            self.assertTrue(p2.endswith("_processed_20261210_120000_1.mkv"))

            # Build command uses -n (never -y) and timestamped output
            with patch("modules.ffmpeg_builder.subtitle_streams", return_value=[]):
                cmd = build_ffmpeg_command(
                    os.path.join(td, "movie.mkv"),
                    {"container_format": ".mkv", "encoder": "cpu (x265)", "quality": 27, "subtitle_keep": "none"},
                    {"width": 1920, "height": 1080, "audio_streams": [], "is_hdr": False},
                )
            self.assertIn("-n", cmd)
            self.assertNotIn("-y", cmd)

            # Same-language subtitle extraction creates two distinct files
            s1 = os.path.join(td, "s1.srt")
            s2 = os.path.join(td, "s2.srt")
            with open(s1, "w", encoding="utf-8") as f:
                f.write("1\n00:00:00,000 --> 00:00:01,000\nTrack 1\n")
            with open(s2, "w", encoding="utf-8") as f:
                f.write("1\n00:00:00,000 --> 00:00:01,000\nTrack 2\n")
            mkv = os.path.join(td, "dual_eng.mkv")
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=2",
                    "-i", s1, "-i", s2,
                    "-map", "0:v:0", "-map", "1:s:0", "-map", "2:s:0",
                    "-metadata:s:s:0", "language=eng",
                    "-metadata:s:s:1", "language=eng",
                    "-c:v", "libx264", "-c:s", "srt",
                    mkv,
                ],
                check=True,
            )
            info = get_media_info(mkv)
            opts = {
                "audio_only": False, "extract_subs": True, "subtitle_insert": False,
                "export_audio": False, "video_convert": False, "audio_convert": False,
                "remove_hdr": False, "crop_enabled": False, "crop_overrides": {},
                "crop_global": {"mode": "pixels", "left": 0, "right": 0, "top": 0, "bottom": 0},
                "cut_enabled": False, "cut_overrides": {},
                "cut_global": {"enabled": False, "start": 0, "end": 0},
                "resolution_profiles": {}, "subtitle_keep": "all",
                "audio_tracks_to_keep": "", "audio_keep_mode": "all",
            }
            _, errs = process_batch([mkv], {mkv: info}, opts)
            self.assertEqual(errs, [])
            srt_files = sorted(f for f in os.listdir(td) if f.startswith("dual_eng.eng") and f.endswith(".srt"))
            self.assertEqual(len(srt_files), 2)

    def test_5_preview_no_feedback_loop_and_process_cancel(self):
        root = tk.Tk()
        root.withdraw()
        try:
            with patch.object(VideoBatchProcessor, "refresh_files", lambda self: None):
                app = VideoBatchProcessor(root)
            app.files = ["vid1.mkv"]
            app.info = {
                "vid1.mkv": {"width": 320, "height": 240, "duration": 10.0, "fps": 25.0, "audio_streams": [], "audio_count": 0, "hdr_type": "SDR", "is_hdr": False},
            }
            app.refresh_list()
            app.file_list.selection_set(0)

            scheduled = []
            with patch.object(app, "schedule_preview", lambda t: scheduled.append(t)):
                # Programmatic slider updates must NOT schedule previews
                app._set_sliders(4.5)
                self.assertEqual(scheduled, [])

            # Rapid load_preview kills prior active preview process
            killed = []

            class DummyProc:
                def poll(self):
                    return None

                def kill(self):
                    killed.append(True)

            app.preview_proc = DummyProc()
            app._cancel_preview_process()
            self.assertEqual(killed, [True])
            self.assertIsNone(app.preview_proc)
        finally:
            root.destroy()

    def test_6_nvenc_runtime_probe(self):
        _nvenc_cache.clear()
        with patch("modules.media_probe.subprocess.run") as mock_run:
            mock_run.return_value.returncode = 1
            self.assertFalse(supports_nvenc(preset="p5", tune="hq"))
            called_cmd = mock_run.call_args[0][0]
            self.assertIn("hevc_nvenc", called_cmd)
            self.assertNotIn("-encoders", called_cmd)
            # Cached on second call
            self.assertFalse(supports_nvenc(preset="p5", tune="hq"))
            self.assertEqual(mock_run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
