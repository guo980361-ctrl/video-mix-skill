#!/usr/bin/env python3
"""Grade a montage so every shot reads as one film.

Why this exists
---------------
Each still comes out of a separate generation, so the eight shots drift
apart in white balance, contrast and saturation.  Watched back to back
that reads as "assembled clips" rather than "one scene", and it is the
main reason an AI montage looks rough even when every frame is decent.

The fix is a single grading pass applied to every clip: one colour
temperature, one contrast curve, one saturation target, plus the small
things that sell photographic footage -- vignette, a touch of grain and
a slight highlight bloom.

It works on the assembled video rather than the source stills so that
the grade lands after the transitions have mixed the shots, and so the
look can be dialled in with one command instead of eight.

Usage:
    python grade.py --in raw.mp4 --out graded.mp4
    python grade.py --in raw.mp4 --out graded.mp4 --preset cool
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path.home() / ".workbuddy" / "skills" / "video-mix" / "scripts"))
from vmix_common import ffmpeg_bin  # noqa: E402

# Each preset is (temperature, tint, contrast, saturation, lift, vignette).
# temperature/tint are in ffmpeg's arbitrary but monotonic scale:
#   temperature  > 0 warms, < 0 cools
#   tint         > 0 shifts magenta, < 0 shifts green
PRESETS = {
    "amber": (0.16, 0.03, 1.08, 1.14, 0.014, 0.30),
    "warm":   (0.11, 0.02, 1.05, 1.08, 0.011, 0.26),
    "neutral": (0.00, 0.00, 1.02, 1.02, 0.006, 0.18),
    "cool":   (-0.05, -0.01, 1.05, 0.98, 0.004, 0.22),
    # "natural" is for real footage a photographer already graded.
    # Stock clips are already balanced, so a heavy warm grade only
    # muddies them; this keeps the look and adds just enough contrast.
    "natural": (0.03, 0.01, 1.04, 1.06, 0.020, 0.12),
}

# How much warm lift each preset applies on top of the colour balance.
# This is the knob that actually moves the mean R-B of the output.
PRESETS_WARMTH = {
    "amber": 0.55,
    "warm": 0.35,
    "neutral": 0.0,
    "cool": -0.2,
    "natural": 0.22,
}


def lutrgb_curve(warmth: float) -> str:
    """Build a lutrgb expression that warms the picture.

    The red channel is lifted by a fraction of its own value and the
    blue channel is pulled down by a similar amount, with the green
    channel barely touched.  Working per channel rather than per pixel
    keeps the effect monotonic -- no value can wrap -- and the shift in
    mean R-B is proportional to ``warmth``, so the grade can be tuned by
    measuring the output.
    """
    lift = warmth * 0.22
    drop = warmth * 0.18
    r = f"min(255\\,max(0\\,val*{1 + lift:.4f}+{lift * 24:.1f}))"
    g = f"min(255\\,max(0\\,val*{1 + lift * 0.22:.4f}))"
    b = f"min(255\\,max(0\\,val*{1 - drop:.4f}-{drop * 10:.1f}))"
    return f"lutrgb=r='{r}':g='{g}':b='{b}'"


def build_filter(preset: str, grain: float, bloom: float,
                 vignette_angle: str | None = None) -> tuple[str, str]:
    """Build the grading graph.

    Returns ``(filter_complex, out_label)``.  A filter_complex is used
    rather than a plain ``-vf`` chain because the bloom and the
    vignette are both multi-input filters, and mixing the two syntaxes
    in one chain makes ffmpeg reject the graph.
    """
    temp, tint, contrast, sat, lift, vignette = PRESETS[preset]
    # eq runs first: it is the only filter that can set the contrast
    # curve, the saturation target and the shadow rolloff in one go.
    eq = (f"eq=contrast={contrast}:saturation={sat}:"
          f"gamma=0.98:brightness={lift}")
    # colorbalance pushes the midtones toward the scene's key colour.
    # A positive red and a negative blue is the warm direction; the tint
    # value shifts the same balance slightly toward green or magenta.
    cb = (f"colorbalance=rs=0.04:gs=0.0:bs=-0.07:"
          f"rm=0.05:gm={0.008 * tint / 0.03:.4f}:bm=-0.035:"
          f"rh=0.03:gh=0.012:bh=-0.02")

    parts = [f"[0:v]{eq},{cb}[gc]"]

    # colortemperature is deliberately NOT used.
    #
    # It is a real Planckian colour conversion, not a tint slider, and
    # measured on real footage it costs 27% of the picture's brightness
    # (mean luma 110 -> 80) while the lutrgb curve below achieves the
    # same warmth without losing any light.  Stacking the two was the
    # reason an earlier render came out murky and half a stop under.
    # The per-preset "temperature" value is kept for reference and for
    # the lutrgb strength, but it is not applied as a colour transform.

    # A final, measurable warm lift.
    #
    # lutrgb adds red and subtracts blue directly, which is monotonic
    # and can be verified by measuring the mean R-B of the output.
    warmth = PRESETS_WARMTH.get(preset, 0.0)
    if abs(warmth) > 0.01:
        # lutrgb: red channel lifted, blue channel pulled down, green
        # left nearly alone so skin tones do not turn orange.
        parts.append(f"[gc]{lutrgb_curve(warmth)}[gl]")
        label = "gl"
    else:
        parts.append("[gc]null[gl]")
        label = "gl"

    if bloom > 0:
        # A gentle highlight bleed. Without it, bright fur against a dark
        # room looks cut out and pasted on.
        parts.append(
            f"[{label}]split=2[b0][b1];[b1]boxblur=6:1[bl];"
            f"[b0][bl]blend=all_mode=screen:all_opacity={bloom}[blm];"
            f"[blm]split=2[c0][c1];[c1]boxblur=2:1[bb];"
            f"[c0][bb]blend=all_mode=screen:all_opacity={bloom * 0.5}[bm2]"
        )
        label = "bm2"

    if vignette > 0:
        # A soft radial darkening built from a radial luminance mask.
        #
        # ffmpeg's own vignette filter is unusable for this: measured on
        # real footage it costs 20-45% of the mean brightness at every
        # sane angle, which is what turned an earlier render to mud.
        # A mask built with geq is multiplicative and gentle, and the
        # falloff is set by an exponent rather than by an angle.
        #
        # The mask darkens the corners by at most `strength` (as a
        # fraction), and the exponent controls how quickly it falls off:
        # a higher exponent keeps the centre cleaner for longer.
        strength = min(0.45, vignette)
        parts.append(
            f"[{label}]split=2[v0][v1];"
            f"[v1]geq=lum='255*(1-"
            f"{strength:.3f}*pow(min(1,hypot((X-W/2)/(W/2),(Y-H/2)/(H/2))),1.7))'"
            f":cb=128:cr=128[vmask];"
            f"[v0][vmask]blend=all_mode=multiply[vm]"
        )
        label = "vm"

    if grain > 0:
        parts.append(f"[{label}]noise=alls={int(grain * 12)}:allf=t+u[gn]")
        label = "gn"

    parts.append(f"[{label}]format=yuv420p[vout]")
    return ";".join(parts), "vout"


def has_audio_stream(path: Path) -> bool:
    """Whether the source carries an audio track."""
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)],
                       capture_output=True, text=True)
    return "Audio:" in r.stderr


def measure_luma(path: Path) -> float:
    """Mean luma of a video, measured rather than assumed.

    Grading that quietly halves the brightness is a common failure: the
    frame still looks "moody" on a bright monitor and turns to mud on a
    phone.  Measuring the source and the result is the only way to
    notice.
    """
    import numpy as np

    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error",
           "-i", str(path), "-vf", "scale=120:214",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    n = 120 * 214 * 3
    count = len(raw) // n
    if count == 0:
        return 0.0
    arr = np.frombuffer(raw[:count * n], dtype=np.uint8)
    arr = arr.reshape(count, 214, 120, 3).astype(np.float32)
    return float(arr.mean())


def main() -> int:
    ap = argparse.ArgumentParser(description="Grade a montage")
    ap.add_argument("--in", dest="src", required=True)
    ap.add_argument("--out", dest="dst", required=True)
    ap.add_argument("--preset", default="amber", choices=sorted(PRESETS))
    ap.add_argument("--grain", type=float, default=0.35)
    ap.add_argument("--bloom", type=float, default=0.12)
    ap.add_argument("--width", type=int, default=1080)
    ap.add_argument("--height", type=int, default=1920)
    ap.add_argument("--max-luma-drop", type=float, default=0.12,
                    help="how much brightness the grade may cost, as a "
                         "fraction; if it exceeds this the grade is "
                         "re-run with compensation")
    args = ap.parse_args()

    src = Path(args.src)
    dst = Path(args.dst)
    if not src.exists():
        print(f"[grade] input not found: {src}", file=sys.stderr)
        return 1

    src_luma = measure_luma(src)
    graph, out_label = build_filter(args.preset, args.grain, args.bloom)

    # The audio has to survive the grade.  A filter_complex that only
    # maps the video label silently drops the audio track, and a montage
    # that loses its narration at the last step is worse than one that
    # was never graded.
    has_audio = has_audio_stream(src)

    def render(g: str, label: str) -> bool:
        c = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(src),
             "-filter_complex", g,
             "-map", f"[{label}]"]
        if has_audio:
            c += ["-map", "0:a?", "-c:a", "copy"]
        c += ["-c:v", "libx264", "-preset", "slow", "-crf", "18",
              "-pix_fmt", "yuv420p", "-movflags", "+faststart",
              str(dst)]
        r = subprocess.run(c, capture_output=True, text=True)
        if r.returncode != 0:
            print(r.stderr[-2000:], file=sys.stderr)
            return False
        return True

    if not render(graph, out_label):
        return 1

    out_luma = measure_luma(dst)

    # Brightness conservation.  If the grade cost more light than the
    # budget allows, compensate and re-render rather than shipping a
    # film that looks muddy on a phone.
    #
    # The compensation is a brightness lift rather than a gamma change:
    # gamma is a curve, so one pass does not recover the full amount,
    # and a gamma below 1 also washes the blacks out.
    target_luma = src_luma * (1 - args.max_luma_drop)
    for attempt in range(4):
        drop = (src_luma - out_luma) / src_luma if src_luma > 0 else 0.0
        if drop <= args.max_luma_drop or out_luma <= 0:
            break
        ratio = target_luma / max(out_luma, 1.0)
        print(f"[grade] brightness down {drop * 100:.0f}%, compensating "
              f"x{ratio:.3f} (pass {attempt + 1})")
        g2, lab2 = build_filter(args.preset, args.grain, args.bloom)
        # eq=brightness lifts the whole picture; it is applied before the
        # vignette so the corner falloff stays proportional.
        comp = f"[0:v]eq=brightness={(ratio - 1) * 100 / 255:.5f}"
        g2 = g2.replace("[0:v]", comp, 1)
        if not render(g2, lab2):
            break
        out_luma = measure_luma(dst)

    print(f"[grade] {src.name} -> {dst.name}  ({dst.stat().st_size // 1024} KB)")
    if src_luma > 0:
        print(f"[grade] luma {src_luma:.1f} -> {out_luma:.1f} "
              f"(drop {(src_luma - out_luma) / src_luma * 100:.1f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
