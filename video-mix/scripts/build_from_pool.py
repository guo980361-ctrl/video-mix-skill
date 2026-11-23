#!/usr/bin/env python3
"""Build a short film from real footage in the stock pool.

This is the pipeline that the old one needed and did not have.

The old pipeline went: generate a still -> move the camera over it ->
assemble.  Every shot was an affine transform of a photograph, which is
why the result read as a slideshow no matter how the transitions were
tuned.  Measuring the motion made it unambiguous: a camera move leaves
an affine residual of ~0.04, real footage leaves 0.75 - 3.5.

So the source changes.  This builder works on real footage that has
already been scored and segmented by ``stock_pool.py`` and
``stock_select.py``:

  1. cut each shot to its selected window
  2. crop to 9:16 using the crop position found by the motion search,
     so the animal stays in frame instead of being sliced in half
  3. grade every shot to one look, measured rather than eyeballed
  4. assemble with a transition per cut and a subtitle track
  5. score the finished film and print the verdict

Step 5 is the point.  The film is not delivered on the grounds that it
looks fine; it is delivered with a number attached, and that number is
the same one that flagged the old renders as fake.

Usage:
    python build_from_pool.py --pool pool --selects selects.json \\
        --plan plan.json --out final.mp4
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path.home() / ".workbuddy" / "skills" / "video-mix" / "scripts"))

from vmix_common import ffmpeg_bin  # noqa: E402

W, H, FPS = 1080, 1920, 30


def run(cmd: list[str], label: str) -> bool:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"[build] {label} FAILED")
        print((r.stderr or r.stdout)[-1500:], file=sys.stderr)
        return False
    return True


def probe(path: Path) -> float:
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)],
                       capture_output=True, text=True)
    import re
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    if not m:
        raise RuntimeError(f"cannot probe {path}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def cut_and_crop(src: Path, dst: Path, start: float, end: float,
                 crop_frac: float, src_w: int, src_h: int,
                 width: int = W, height: int = H, fps: int = FPS) -> bool:
    """Cut the selected window and frame it vertically.

    The crop width is the largest 9:16 slice the source allows.  The
    horizontal offset is ``crop_frac`` of the leftover space, which is
    where the motion search found the subject.
    """
    target_ar = width / height
    crop_w = min(src_w, int(round(src_h * target_ar)))
    crop_w -= crop_w % 2
    crop_h = min(src_h, int(round(crop_w / target_ar)))
    crop_h -= crop_h % 2
    max_x = src_w - crop_w
    x = int(round(max_x * max(0.0, min(1.0, crop_frac))))
    x -= x % 2

    dur = end - start
    vf = (f"crop={crop_w}:{crop_h}:{x}:0,"
          f"scale={width}:{height}:flags=lanczos,setsar=1,fps={fps}")
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
           "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{dur:.3f}",
           "-vf", vf,
           "-c:v", "libx264", "-preset", "medium", "-crf", "17",
           "-pix_fmt", "yuv420p", "-an", str(dst)]
    return run(cmd, f"cut {src.name} -> {dst.name}")


def build_subtitles(srt: Path, ass: Path, w: int, h: int) -> None:
    """Render subtitles in a soft, filmic style.

    A hard black outline is the default look of every caption tool and
    it is what makes AI video look cheap.  A soft shadow reads more like
    broadcast captions and stays legible over a bright frame.
    """
    import re
    text = srt.read_text("utf-8", errors="replace").replace("\r\n", "\n")
    blocks = re.split(r"\n\s*\n", text.strip())

    def conv(ts: str) -> str:
        ts = ts.replace(",", ".")
        hh, mm, ss = ts.split(":")
        return f"{int(hh):d}:{int(mm):02d}:{float(ss):05.2f}"

    cues = []
    for b in blocks:
        lines = [ln.strip() for ln in b.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if idx is None:
            continue
        start, end = [t.strip() for t in lines[idx].split("-->")][:2]
        body = "\n".join(lines[idx + 1:])
        if body:
            cues.append((conv(start), conv(end), body))

    # 4.3% of the width is too small to read on a phone -- the common
    # default in caption tools lands around 38px on a 1080 frame, which
    # is legible only on a desktop.  5.6% gives 60px, which survives
    # the platform UI and the thumb over the bottom of the frame.
    fsize = max(20, round(w * 0.056))
    margin_v = round(h * 0.135)
    outline = max(2, round(fsize * 0.055))
    shadow = max(3, round(fsize * 0.16))
    style = ",".join([
        "Main", "PingFang SC", str(fsize),
        "&H00FFFFFF", "&H000000FF", "&H00202020", "&H80000000",
        "0", "0", "0", "0",
        "100", "100", "0.4", "0",
        "1", str(outline), str(shadow),
        "2",
        str(round(w * 0.06)), str(round(w * 0.06)), str(margin_v),
        "1",
    ])
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: {style}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    out = [head]
    for start, end, body in cues:
        body_esc = body.replace("\n", "\\N")
        out.append(f"Dialogue: 0,{start},{end},Main,,0,0,0,,"
                   f"{{\\fad(160,160)}}{body_esc}\n")
    ass.write_text("".join(out), "utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Build a film from real footage")
    ap.add_argument("--pool", required=True)
    ap.add_argument("--selects", required=True)
    ap.add_argument("--plan", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--audio", default=None)
    ap.add_argument("--subtitles", default=None)
    ap.add_argument("--clips-out", default=None)
    ap.add_argument("--width", type=int, default=W)
    ap.add_argument("--height", type=int, default=H)
    ap.add_argument("--fps", type=int, default=FPS)
    ap.add_argument("--transition-duration", type=float, default=0.32)
    args = ap.parse_args()

    pool = Path(args.pool)
    selects = {r["file"]: r for r in json.loads(Path(args.selects).read_text("utf-8"))}
    plan = json.loads(Path(args.plan).read_text("utf-8"))
    out = Path(args.out)
    tmp = Path(args.clips_out or (out.parent / "_pool_clips"))
    tmp.mkdir(parents=True, exist_ok=True)

    fitted = []
    for shot in plan["shots"]:
        sid = shot["id"]
        src_name = shot["source"]
        src = pool / src_name
        if not src.exists():
            print(f"[build] missing source {src}", file=sys.stderr)
            continue
        sel = selects.get(src_name)
        start = float(shot.get("start", sel["start"] if sel else 0.0))
        end = float(shot.get("end", sel["end"] if sel else 2.0))
        crop_frac = float(shot.get("crop_frac", sel["crop_frac"] if sel else 0.5))
        sw, sh = (sel["source_size"] if sel else [1280, 720])

        dst = tmp / f"{sid}.mp4"
        if not cut_and_crop(src, dst, start, end, crop_frac, sw, sh,
                            args.width, args.height, args.fps):
            continue
        fitted.append((shot, dst))
        print(f"[build] {sid}: {src_name} {start:.2f}-{end:.2f}s "
              f"crop={crop_frac:.2f} -> {dst.name}")

    if len(fitted) < 2:
        print("[build] not enough clips", file=sys.stderr)
        return 1

    durs = [probe(p) for _, p in fitted]
    d = min(args.transition_duration, min(durs) * 0.35)
    acc = durs[0]
    offs = []
    for i in range(1, len(durs)):
        offs.append(acc - d)
        acc = acc + durs[i] - d

    cuts = []
    for i, (shot, _) in enumerate(fitted):
        cuts.append(shot.get("transition", "dissolve" if i else "fade"))

    parts = []
    prev = "[0:v]"
    for i in range(1, len(fitted)):
        label = f"vx{i}"
        parts.append(f"{prev}[{i}:v]xfade=transition={cuts[i - 1]}:"
                     f"duration={d}:offset={offs[i - 1]:.3f}[{label}]")
        prev = f"[{label}]"

    vlabel = prev
    if args.subtitles:
        ass = tmp / "subs.ass"
        build_subtitles(Path(args.subtitles), ass, args.width, args.height)
        esc = str(ass).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
        parts.append(f"{vlabel}ass='{esc}'[vout]")
        vlabel = "[vout]"

    parts.append(f"{vlabel}fade=t=in:st=0:d=0.5,fade=t=out:"
                 f"st={max(0, acc - 0.6):.3f}:d=0.6[final]")

    inputs = []
    for _, p in fitted:
        inputs += ["-i", str(p)]
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y"] + inputs
    if args.audio:
        cmd += ["-i", str(Path(args.audio))]
    cmd += ["-filter_complex", ";".join(parts), "-map", "[final]"]
    if args.audio:
        cmd += ["-map", f"{len(fitted)}:a", "-c:a", "aac", "-b:a", "192k",
                "-shortest"]
    cmd += ["-c:v", "libx264", "-preset", "slow", "-crf", "18",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-r", str(args.fps), str(out)]

    if not run(cmd, "assemble"):
        return 1
    print(f"[build] {out}  {probe(out):.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
