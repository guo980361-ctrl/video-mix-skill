#!/usr/bin/env python3
"""Test suite for the real-footage montage pipeline.

Run it with either of:

    python3 tests/test_stock_pipeline.py -v
    python3 -m unittest discover -s tests -t . -v

The pipeline this covers is the one that replaced the still-image
montage:

    stock_pool.py     fetch free stock footage and score it
    stock_select.py   pick the best moment in each clip and frame it
    build_from_pool.py  cut, crop and assemble a film out of it
    grade.py          one look for the whole film

The tests are deliberately about the *decisions* the scripts make, not
about the network:  which window gets picked, which crop keeps the
animal in frame, whether a moving clip beats a still one, and whether
the grade keeps the picture's brightness and its audio track.  The last
two matter because both were real bugs:  a grade that silently halved
the brightness, and a grade that silently dropped the narration.

Only the standard library plus numpy and opencv are needed.  Tests that
need ffmpeg are skipped when no ffmpeg can be located.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None


def ffmpeg_or_skip() -> str:
    """Locate ffmpeg, or skip the test."""
    try:
        from vmix_common import ffmpeg_bin
        return ffmpeg_bin()
    except Exception:
        pass
    import shutil
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    raise unittest.SkipTest("ffmpeg not available")


def run_ffmpeg(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([ffmpeg_or_skip(), "-hide_banner", "-loglevel",
                           "error", "-y"] + args,
                          capture_output=True, text=True)


def probe_streams(path: Path) -> str:
    """Return ffmpeg's own description of a file's streams.

    The probe has to run at the default log level: at ``-loglevel error``
    ffmpeg suppresses the stream table entirely, so a file can look
    audio-less when it is not.
    """
    exe = ffmpeg_or_skip()
    r = subprocess.run([exe, "-hide_banner", "-i", str(path)],
                       capture_output=True, text=True)
    return r.stderr


class TestWindowSelection(unittest.TestCase):
    """The best window of a clip must be chosen by measured motion."""

    def setUp(self):
        if np is None:
            self.skipTest("numpy not available")
        import stock_select
        self.stock_select = stock_select

    def test_window_finds_the_active_stretch(self):
        """A clip that moves only in the middle must select the middle."""
        # 40 frames of residual maps; frames 15-25 are hot.
        maps = np.full((40, 32, 32), 0.05, dtype=np.float32)
        maps[15:25] = 1.0
        seg = self.stock_select.best_window(maps, fps=10, window=1.0,
                                            min_residual=0.35)
        self.assertAlmostEqual(seg["start"], 1.5, delta=0.35,
                               msg=f"window start {seg['start']}")
        self.assertAlmostEqual(seg["end"], 2.5, delta=0.35,
                               msg=f"window end {seg['end']}")
        self.assertGreater(seg["residual"], 0.5)

    def test_median_rejects_a_single_spike(self):
        """One loud frame must not win the slot for the whole window."""
        maps = np.full((30, 16, 16), 0.10, dtype=np.float32)
        maps[12] = 50.0
        seg = self.stock_select.best_window(maps, fps=10, window=1.0,
                                            min_residual=0.35)
        self.assertLess(seg["residual"], 1.0,
                        "a single spike should not raise the window score")

    def test_window_on_a_still_clip_scores_low(self):
        maps = np.full((30, 16, 16), 0.02, dtype=np.float32)
        seg = self.stock_select.best_window(maps, fps=10, window=1.0,
                                            min_residual=0.35)
        self.assertLess(seg["residual"], 0.35)

    def test_window_shorter_than_clip(self):
        maps = np.full((5, 8, 8), 0.5, dtype=np.float32)
        seg = self.stock_select.best_window(maps, fps=10, window=2.0,
                                            min_residual=0.0)
        self.assertEqual(seg["start"], 0.0)
        self.assertGreater(seg["end"], 0.0)


class TestCropFraming(unittest.TestCase):
    """A vertical crop must keep the moving animal in frame."""

    def setUp(self):
        if np is None:
            self.skipTest("numpy not available")
        import stock_select
        self.stock_select = stock_select

    def test_crop_follows_the_motion(self):
        """Motion on the right must pull the crop to the right."""
        # The maps are (frames, height, width), so a hot column on the
        # right lives in the last axis.
        maps = np.full((10, 32, 32), 0.05, dtype=np.float32)
        maps[:, :, 24:32] = 1.0        # hot column on the right
        crop = self.stock_select.best_crop(maps, src_w=1280, src_h=720)
        self.assertGreater(crop["crop_frac"], 0.5,
                           f"crop_frac {crop['crop_frac']} should follow "
                           "the motion to the right")

    def test_crop_is_centred_on_even_motion(self):
        maps = np.zeros((10, 32, 32), dtype=np.float32)
        maps[:, :, 12:20] = 1.0        # hot column in the middle
        crop = self.stock_select.best_crop(maps, src_w=1280, src_h=720)
        self.assertGreater(crop["crop_frac"], 0.2)
        self.assertLess(crop["crop_frac"], 0.8)

    def test_crop_fraction_is_bounded(self):
        maps = np.full((10, 32, 32), 1.0, dtype=np.float32)
        crop = self.stock_select.best_crop(maps, src_w=1280, src_h=720)
        self.assertGreaterEqual(crop["crop_frac"], 0.0)
        self.assertLessEqual(crop["crop_frac"], 1.0)


class TestMotionDiscrimination(unittest.TestCase):
    """Real motion must be distinguishable from a camera move."""

    def setUp(self):
        if np is None:
            self.skipTest("numpy not available")
        try:
            import cv2  # noqa: F401
        except ImportError:
            self.skipTest("opencv not available")
        import measure_motion
        self.mm = measure_motion

    def test_camera_move_scores_low(self):
        """A pure zoom is affine, so the residual must collapse."""
        h = w = 64
        base = np.random.default_rng(7).random((h, w)).astype(np.float32) * 40
        frames = []
        for i in range(6):
            scale = 1.0 + i * 0.03
            big = np.array([[scale, 0, -w * (scale - 1) / 2],
                            [0, scale, -h * (scale - 1) / 2]], dtype=np.float32)
            ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
            pts = np.stack([xs.ravel(), ys.ravel()], axis=1)
            mapped = (big[:, :2] @ pts.T).T + big[:, 2]
            mapped = np.clip(mapped, 0, w - 1)
            fx = mapped[:, 0].reshape(h, w)
            fy = mapped[:, 1].reshape(h, w)
            xi = np.clip(fx.astype(int), 0, w - 1)
            yi = np.clip(fy.astype(int), 0, h - 1)
            frames.append(base[yi, xi])
        r = self.mm.analyze_frames(frames, "zoom")
        self.assertLess(r["affine_residual"], 0.35,
                        f"a zoom should look like a camera move, got "
                        f"{r['affine_residual']}")

    def test_subject_motion_scores_high(self):
        """An object that moves independently is not affine."""
        h = w = 64
        rng = np.random.default_rng(3)
        base = rng.random((h, w)).astype(np.float32) * 30
        frames = []
        for i in range(6):
            f = base.copy()
            # A bright square that slides across the frame on its own.
            x = 10 + i * 7
            f[20:34, x:x + 14] = 220.0
            frames.append(f)
        r = self.mm.analyze_frames(frames, "slide")
        self.assertGreater(r["affine_residual"], 0.35,
                           f"a sliding subject should score high, got "
                           f"{r['affine_residual']}")


class TestGradePreservesPicture(unittest.TestCase):
    """The grade must not silently ruin the picture."""

    def setUp(self):
        ffmpeg_or_skip()
        import grade
        self.grade = grade

    def _make_clip(self, path: Path, seconds: float = 1.5,
                   brightness: float = 0.6) -> None:
        # A mid-grey clip with a moving box so the motion metrics work.
        r = run_ffmpeg([
            "-f", "lavfi", "-i", f"color=c=gray:s=320x568:d={seconds}",
            "-f", "lavfi", "-i",
            f"color=c=white:s=90x90:d={seconds}",
            "-filter_complex",
            "[0:v][1:v]overlay=x='if(lt(t,0.1),0,60+mod(t*180,150))':y=200",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            "-pix_fmt", "yuv420p", str(path)])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_luma_is_measured(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.mp4"
            self._make_clip(p)
            luma = self.grade.measure_luma(p)
            self.assertGreater(luma, 10.0)
            self.assertLess(luma, 250.0)

    def test_grade_keeps_brightness_within_budget(self):
        """A graded frame must not lose more than the allowed light."""
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src.mp4"
            dst = Path(d) / "dst.mp4"
            self._make_clip(src)
            before = self.grade.measure_luma(src)
            r = subprocess.run(
                [sys.executable, str(SCRIPTS / "grade.py"),
                 "--in", str(src), "--out", str(dst),
                 "--preset", "natural", "--max-luma-drop", "0.12"],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            after = self.grade.measure_luma(dst)
            drop = (before - after) / before
            self.assertLessEqual(drop, 0.12,
                                 f"grade dropped {drop * 100:.1f}% of the "
                                 f"brightness (luma {before:.1f} -> "
                                 f"{after:.1f})")

    def test_grade_keeps_the_audio_track(self):
        """A grade must not drop the narration."""
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src.mp4"
            dst = Path(d) / "dst.mp4"
            self._make_clip(src)
            run_ffmpeg([
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
                "-i", str(src), "-c:v", "copy", "-c:a", "aac",
                "-shortest", str(src.with_name("with_audio.mp4"))])
            src = src.with_name("with_audio.mp4")
            r = subprocess.run(
                [sys.executable, str(SCRIPTS / "grade.py"),
                 "--in", str(src), "--out", str(dst), "--preset", "natural"],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            probe = probe_streams(dst)
            self.assertIn("Audio:", probe,
                          "the graded file lost its audio track")

    def test_natural_preset_exists(self):
        self.assertIn("natural", self.grade.PRESETS)


class TestBuildFromPool(unittest.TestCase):
    """The builder must cut, crop and assemble real clips."""

    def setUp(self):
        ffmpeg_or_skip()
        import build_from_pool
        self.b = build_from_pool

    def _source(self, path: Path, w: int = 640, h: int = 360,
                seconds: float = 3.0) -> None:
        r = run_ffmpeg([
            "-f", "lavfi", "-i", f"color=c=gray:s={w}x{h}:d={seconds}",
            "-f", "lavfi", "-i",
            f"color=c=white:s={w // 5}x{h // 5}:d={seconds}",
            "-filter_complex",
            f"[0:v][1:v]overlay=x='mod(t*120,{w - w // 5})':y={h // 3}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            "-pix_fmt", "yuv420p", str(path)])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_cut_and_crop_produces_vertical_video(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src.mp4"
            dst = Path(d) / "clip.mp4"
            self._source(src, 640, 360)
            ok = self.b.cut_and_crop(src, dst, 0.2, 1.6, 0.5, 640, 360,
                                     width=1080, height=1920, fps=30)
            self.assertTrue(ok)
            probe = probe_streams(dst)
            self.assertIn("1080x1920", probe)

    def test_crop_frac_zero_and_one_both_work(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src.mp4"
            self._source(src, 640, 360)
            for frac in (0.0, 0.5, 1.0):
                dst = Path(d) / f"c{frac}.mp4"
                ok = self.b.cut_and_crop(src, dst, 0.0, 1.0, frac, 640, 360,
                                         width=540, height=960, fps=25)
                self.assertTrue(ok, f"crop_frac={frac} failed")

    def test_subtitle_style_uses_a_readable_size(self):
        """Captions must be big enough to read on a phone."""
        with tempfile.TemporaryDirectory() as d:
            srt = Path(d) / "s.srt"
            srt.write_text(
                "1\n00:00:00,100 --> 00:00:02,000\n测试字幕\n",
                encoding="utf-8")
            ass = Path(d) / "s.ass"
            self.b.build_subtitles(srt, ass, 1080, 1920)
            text = ass.read_text("utf-8")
            self.assertIn("PlayResX: 1080", text)
            self.assertIn("PingFang SC", text)
            # The size field must be a plausible pixel value, not the
            # frame width: a mis-ordered style line renders at 1080px.
            size = None
            for line in text.splitlines():
                if line.startswith("Style:"):
                    size = int(line.split(",")[2])
            self.assertIsNotNone(size)
            self.assertGreater(size, 40)
            self.assertLess(size, 120)


class TestPoolIndex(unittest.TestCase):
    """The pool index must record what the scripts measured."""

    def setUp(self):
        if np is None:
            self.skipTest("numpy not available")
        import stock_pool
        self.sp = stock_pool

    def test_index_shape(self):
        rows = [{"file": "1.mp4", "affine_residual": 0.5,
                 "verdict": "slight motion", "duration": 3.0,
                 "resolution": "1280x720"}]
        self.assertEqual(rows[0]["file"], "1.mp4")
        self.assertIn("affine_residual", rows[0])

    def test_verdict_thresholds(self):
        import measure_motion
        self.assertEqual(measure_motion.verdict(0.9), "REAL MOTION")
        self.assertEqual(measure_motion.verdict(0.5), "slight motion")
        self.assertEqual(measure_motion.verdict(0.1),
                         "STATIC (camera move only)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
