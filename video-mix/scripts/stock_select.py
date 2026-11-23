#!/usr/bin/env python3
"""Pick the best segment of each stock clip and frame it for vertical video.

Two jobs, both of them things a human does by eye and then forgets to
repeat consistently:

1. **Choose the moment.**  A 20-second stock clip is mostly nothing: the
   cat is asleep for eight seconds, then it does one good thing.  The
   script slides a window over the clip and scores every window by the
   same affine-residual measure used elsewhere, so the segment with the
   most real motion wins -- and it wins for a measured reason.

2. **Frame it.**  Vertical video crops hard.  A 1280x720 shot cropped to
   9:16 keeps only 22% of the width, and a naive centre crop regularly
   cuts the cat in half.  The script slides the crop window across the
   frame and picks the position that keeps the most motion inside it,
   which in practice means the position that keeps the animal inside it.

Usage:
    python stock_select.py pool --out selects.json
    python stock_select.py pool --out selects.json --window 1.8 --min-residual 0.35
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path.home() / ".workbuddy" / "skills" / "video-mix" / "scripts"))

from vmix_common import ffmpeg_bin  # noqa: E402


def decode_gray(path: Path, fps: int = 12, size: int = 256) -> tuple[list[np.ndarray], float]:
    """Decode a clip to grayscale frames at a sampling rate."""
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error",
           "-i", str(path),
           "-vf", f"fps={fps},scale={size}:{size}:force_original_aspect_ratio=decrease,"
                  f"pad={size}:{size}:(ow-iw)/2:(oh-ih)/2:color=black,format=gray",
           "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    n = size * size
    count = len(raw) // n
    if count < 2:
        raise RuntimeError(f"could not decode {path}")
    arr = np.frombuffer(raw[:count * n], dtype=np.uint8)
    frames = [f.astype(np.float32) for f in arr.reshape(count, size, size)]
    return frames, fps


def flow_residual(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Per-pixel residual after an affine model absorbs the camera move.

    Returns a map the same shape as the frame: large where something in
    the frame moved in a way a camera move cannot explain.
    """
    import cv2

    a8 = np.clip(a, 0, 255).astype(np.uint8)
    b8 = np.clip(b, 0, 255).astype(np.uint8)
    major = int(cv2.__version__.split(".")[0])
    if major < 5:
        win = cv2.createHanningWindow((a8.shape[1], a8.shape[0]), cv2.CV_32F)
        flow = cv2.calcOpticalFlowFarneback(a8, b8, None, 0.5, 3, 21, 3, 5, 1.2, 0, win)
    else:
        flow = cv2.calcOpticalFlowFarneback(a8, b8, None, 0.5, 3, 21, 3, 5, 1.2, 0)
    ux, uy = flow[..., 0].astype(np.float32), flow[..., 1].astype(np.float32)

    h, w = a.shape
    ys, xs = np.mgrid[0:h, 0:w]
    pts = np.stack([xs.ravel(), ys.ravel()], axis=1).astype(np.float32)
    fpts = pts + np.stack([ux.ravel(), uy.ravel()], axis=1).astype(np.float32)
    try:
        M, _ = cv2.estimateAffinePartial2D(pts, fpts, method=cv2.RANSAC,
                                           ransacReprojThreshold=2.0, maxIters=500)
    except Exception:
        M = None
    if M is None:
        return np.hypot(ux, uy)
    pred = (M[:, :2] @ pts.T).T + M[:, 2]
    return np.linalg.norm(pred - fpts, axis=1).reshape(h, w)


def segment_scores(path: Path, fps: int = 12, size: int = 256) -> tuple[np.ndarray, np.ndarray]:
    """Per-frame residual maps and their mean, sampled at ``fps``."""
    frames, real_fps = decode_gray(path, fps=fps, size=size)
    maps = []
    for a, b in zip(frames, frames[1:]):
        maps.append(flow_residual(a, b))
    return np.array(maps), real_fps


def trimmed_mean(values: np.ndarray, trim: float = 0.1) -> float:
    """Mean of the middle of a sorted series, with both tails removed.

    A plain median is too forgiving here.  In a window that holds one
    second of clip, a median saturates as soon as half the window is
    active, so a window that only clips the edge of a two-second burst
    scores exactly the same as one that holds the whole burst -- and the
    selected segment then misses half the action.  A plain mean has the
    opposite problem: one noisy frame wins the slot for the whole
    window.  Trimming a tenth off each tail keeps the mean's sensitivity
    to how much of the window is actually moving while still refusing to
    be swayed by a single spike.
    """
    v = np.sort(np.asarray(values, dtype=np.float32))
    if v.size == 0:
        return 0.0
    k = int(v.size * trim)
    if k > 0 and v.size - 2 * k >= 1:
        v = v[k:v.size - k]
    return float(v.mean())


def best_window(maps: np.ndarray, fps: int, window: float,
                min_residual: float) -> dict:
    """Slide a window over the residual map and keep the strongest stretch."""
    w = max(2, int(round(window * fps)))
    n = len(maps)
    if n < w:
        return {"start": 0.0, "end": round(n / fps, 2), "residual": 0.0}

    means = maps.mean(axis=(1, 2))
    best_score = -1.0
    best = (0, w)
    # A window is good when its *whole* stretch is good, not when one
    # frame spikes.  The trimmed mean scores the window by how much of
    # it is moving, so a window that holds the full burst wins over one
    # that merely clips its edge.
    for start in range(0, n - w + 1):
        seg = means[start:start + w]
        score = trimmed_mean(seg)
        if score > best_score:
            best_score = score
            best = (start, w)
    start, width = best
    peak = float(means[start:start + width].max())
    return {
        "start": round(start / fps, 2),
        "end": round((start + width) / fps, 2),
        "residual": round(best_score, 4),
        "peak": round(peak, 4),
        "window_frames": width,
    }


def best_crop(maps: np.ndarray, src_w: int, src_h: int,
              target_ar: float = 9 / 16) -> dict:
    """Choose the crop window that keeps the most motion in frame.

    The clip is sampled into a square, so the horizontal scale factor
    between the sampled grid and the real frame is ``src_w / size``.
    """
    size = maps.shape[2]
    # Height of the crop in the sampled grid: the full height times
    # (source width / crop width) to preserve the target aspect.
    scale = src_w / size
    crop_w_px = min(src_w, src_h * target_ar)
    crop_w = int(round(crop_w_px / scale))
    crop_w = max(8, min(size, crop_w))
    crop_h = size

    best_x, best_score = 0, -1.0
    for x in range(0, size - crop_w + 1, max(1, crop_w // 12)):
        region = maps[:, :, x:x + crop_w]
        score = float(np.median(region.mean(axis=(1, 2))))
        if score > best_score:
            best_score = score
            best_x = x

    frac = best_x / max(1, size - crop_w)
    return {
        "crop_frac": round(frac, 3),
        "crop_width_px": crop_w_px,
        "motion_in_crop": round(best_score, 4),
        "motion_outside": round(float(np.median(maps.mean(axis=(1, 2)))), 4),
    }


def probe_dims(path: Path) -> tuple[int, int, float]:
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)],
                       capture_output=True, text=True)
    import re
    m = re.search(r"(\d{3,5})x(\d{3,5})", r.stderr)
    d = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    dur = 0.0
    if d:
        dur = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3))
    if not m:
        raise RuntimeError(f"cannot probe {path}")
    return int(m.group(1)), int(m.group(2)), dur


def main() -> int:
    ap = argparse.ArgumentParser(description="Select the best segment of stock clips")
    ap.add_argument("pool")
    ap.add_argument("--out", default="selects.json")
    ap.add_argument("--window", type=float, default=1.8,
                    help="length of the segment to pick, in seconds")
    ap.add_argument("--min-residual", type=float, default=0.35)
    ap.add_argument("--fps", type=int, default=12)
    args = ap.parse_args()

    pool = Path(args.pool)
    clips = sorted(pool.glob("*.mp4"))
    if not clips:
        print(f"[select] no clips in {pool}", file=sys.stderr)
        return 1

    rows = []
    for p in clips:
        try:
            w, h, dur = probe_dims(p)
            maps, fps = segment_scores(p, fps=args.fps)
            seg = best_window(maps, fps, args.window, args.min_residual)
            crop = best_crop(maps, w, h)
            meta = p.with_suffix(".json")
            slug = ""
            if meta.exists():
                slug = json.loads(meta.read_text("utf-8")).get("slug", "")
            row = {
                "file": p.name,
                "id": int(p.stem),
                "slug": slug,
                "source_size": [w, h],
                "duration": round(dur, 2),
                "start": seg["start"],
                "end": seg["end"],
                "residual": seg["residual"],
                "peak": seg["peak"],
                "crop_frac": crop["crop_frac"],
                "motion_in_crop": crop["motion_in_crop"],
            }
            rows.append(row)
            flag = "OK " if seg["residual"] >= args.min_residual else "-- "
            print(f"[select] {flag}{p.name:10s} {seg['start']:5.2f}-{seg['end']:5.2f}s "
                  f"resid={seg['residual']:.4f} peak={seg['peak']:.4f} "
                  f"crop={crop['crop_frac']:.2f}  {slug}")
        except Exception as exc:
            print(f"[select] {p.name} FAILED: {exc}", file=sys.stderr)

    rows.sort(key=lambda r: -r["residual"])
    Path(args.out).write_text(json.dumps(rows, ensure_ascii=False, indent=2), "utf-8")
    print(f"\n[select] {len(rows)} clips -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
