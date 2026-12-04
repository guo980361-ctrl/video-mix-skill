"""Tests for the motion measurement helper.

The metric is the residual left after a global affine transform explains the
frame-to-frame change. A camera move over a still (zoom / pan) is affine, so
its residual collapses to ~0. Real subject motion is not affine and survives.
"""

import subprocess
import sys
import unittest
from pathlib import Path

import numpy as np

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import measure_motion  # noqa: E402


def _write_clip(path: Path, frames: list[np.ndarray], fps: int = 10) -> Path:
    """Write an RGB clip with the ffmpeg binary bundled with imageio."""
    import imageio.v3 as iio

    iio.imwrite(str(path), np.stack(frames), fps=fps, codec="libx264",
                quality=9, macro_block_size=1)
    return path


def _cam_move_frames(h: int, w: int, n: int, zoom: float = 1.25) -> list[np.ndarray]:
    """Frames produced by a pure zoom: fully explainable by an affine map.

    The output frame size stays constant -- only the crop window into the
    source grows -- otherwise consecutive frames would have different
    dimensions and the flow could not be computed at all.
    """
    rng = np.random.default_rng(7)
    big = rng.integers(0, 255, (int(h * zoom) + 4, int(w * zoom) + 4, 3),
                       dtype=np.uint8).astype(np.float32)
    frames = []
    for i in range(n):
        scale = 1.0 + (zoom - 1.0) * i / max(1, n - 1)
        ch, cw = int(h * scale), int(w * scale)
        y0 = (big.shape[0] - ch) // 2
        x0 = (big.shape[1] - cw) // 2
        crop = big[y0:y0 + h, x0:x0 + w]
        frames.append(np.clip(crop, 0, 255).astype(np.uint8))
    return frames


def _moving_subject_frames(h: int, w: int, n: int) -> list[np.ndarray]:
    """A bright square that translates across a static background."""
    frames = []
    for i in range(n):
        frame = np.zeros((h, w, 3), dtype=np.uint8)
        frame[:, :, 1] = 40
        x = 10 + i * 8
        y = h // 2
        frame[y - 12:y + 12, x:x + 24] = 240
        frames.append(frame)
    return frames


class TestAffineResidual(unittest.TestCase):
    def test_camera_move_scores_near_zero(self):
        """A pure zoom must not be mistaken for subject motion."""
        frames = _cam_move_frames(160, 160, 10)
        gray = [f.astype(np.float32).mean(axis=2) for f in frames]
        r = measure_motion.analyze_frames(gray)
        self.assertLess(r["affine_residual"], 0.35,
                        "a camera move must not look like real motion")
        self.assertEqual(measure_motion.verdict(r["affine_residual"]),
                         "STATIC (camera move only)")

    def test_translating_subject_scores_above_camera_move(self):
        gray_mv = [f.astype(np.float32).mean(axis=2)
                   for f in _moving_subject_frames(160, 160, 10)]
        gray_cam = [f.astype(np.float32).mean(axis=2)
                    for f in _cam_move_frames(160, 160, 10)]
        mv = measure_motion.analyze_frames(gray_mv)
        cam = measure_motion.analyze_frames(gray_cam)
        self.assertGreater(mv["affine_residual"], cam["affine_residual"] * 2,
                           "subject motion must score clearly above a camera move")

    def test_too_few_frames_is_reported(self):
        r = measure_motion.analyze_frames([np.zeros((32, 32), np.float32)])
        self.assertIn("error", r)


class TestVerdict(unittest.TestCase):
    def test_thresholds_split_camera_move_from_real_motion(self):
        self.assertEqual(measure_motion.verdict(0.05), "STATIC (camera move only)")
        self.assertEqual(measure_motion.verdict(0.34), "STATIC (camera move only)")
        self.assertEqual(measure_motion.verdict(0.35), "slight motion")
        self.assertEqual(measure_motion.verdict(0.59), "slight motion")
        self.assertEqual(measure_motion.verdict(0.60), "REAL MOTION")
        self.assertEqual(measure_motion.verdict(1.03), "REAL MOTION")


class TestFullClipCoverage(unittest.TestCase):
    """The measurement must look at the whole clip, not just its head.

    A regression guard.  The decoder used to take the first N frames of the
    file, which on a 30 fps montage means the first 1.6 seconds.  A montage
    whose opening shot was weak therefore reported the residual of that
    opening shot for the entire film, and a strong clip at the end was
    invisible to the check.
    """

    def _late_motion_clip(self, path: Path, seconds: float = 10.0,
                          fps: int = 30) -> Path:
        """Grey for the first half, white for the second half.

        The brightness step makes it trivial to check *where* in the
        clip the decoded frames came from: the first sample is grey,
        the last one is white.  A decoder that only reads the head of
        the file never sees the white part.
        """
        from vmix_common import ffmpeg_bin

        w, h = 320, 240
        cmd = [
            ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=gray:s={w}x{h}:d={seconds / 2:.2f}",
            "-f", "lavfi", "-i", f"color=c=white:s={w}x{h}:d={seconds / 2:.2f}",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[out]",
            "-map", "[out]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-r", str(fps), str(path),
        ]
        subprocess.run(cmd, capture_output=True, text=True, check=False)
        return path

    def test_sampling_reaches_the_end_of_the_clip(self):
        """The decoder must look at the tail, not just the head."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            clip = self._late_motion_clip(Path(tmp) / "late.mp4")
            frames = measure_motion.read_frames(clip)
            self.assertGreater(len(frames), 20,
                               "the decoder should sample the whole clip")
            first = float(frames[0].mean())
            last = float(frames[-1].mean())
            self.assertLess(first, 180,
                            "the first sample should still be in the grey half")
            self.assertGreater(last, 200,
                               "the last sample must come from the white half, "
                               "so the decoder covered the whole clip")

    def test_frame_budget_is_respected(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            clip = self._late_motion_clip(Path(tmp) / "late.mp4", seconds=30.0)
            frames = measure_motion.read_frames(clip, max_frames=40)
            self.assertLessEqual(len(frames), 40)
            self.assertGreater(len(frames), 10,
                               "a long clip must still be sampled")

    def test_aspect_ratio_is_preserved_without_padding(self):
        """Padding would add black bars, which carry no motion."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            clip = _write_clip(Path(tmp) / "wide.mp4",
                               _moving_subject_frames(160, 320, 8))
            frames = measure_motion.read_frames(clip, size=256)
            h, w = frames[0].shape
            self.assertEqual(w, 256)
            self.assertEqual(h % 2, 0)
            # 320x160 is 2:1; a padded square would be 256x256
            self.assertLess(h, 256)


class TestCli(unittest.TestCase):
    def test_cli_runs_on_a_generated_clip(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            clip = _write_clip(Path(tmp) / "clip.mp4",
                               _moving_subject_frames(160, 160, 12))
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "measure_motion.py"), str(clip)],
                capture_output=True, text=True, timeout=300)
            self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
            self.assertIn("affine_resid", proc.stdout)


if __name__ == "__main__":
    unittest.main()
