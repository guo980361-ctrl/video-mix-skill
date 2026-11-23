#!/usr/bin/env python3
"""Build a pool of real-motion footage from free stock sources.

Why this exists
---------------
The montage pipeline kept producing "slideshows": every shot was a still
image pushed around by a camera move.  Measuring the motion showed why --
a camera move is an *affine* transform of the frame, so an affine model
explains it completely and the residual collapses to near zero, while
genuine subject movement leaves a large non-affine residual.

The fix is not a better camera move.  It is a source of footage that
actually moves.  This script collects that footage from Mixkit, which
serves free stock video over plain HTTP with no API key, and scores
every download on the same affine-residual scale used by
``measure_motion.py`` so that "real motion" is a measurement, not a
claim.

The pool is what makes the pipeline robust: it costs nothing, it does
not depend on a daily GPU quota, and it never runs dry.

Usage:
    python stock_pool.py --out pool/                 # fetch + score
    python stock_pool.py --out pool/ --only 49058 6999
    python stock_pool.py --out pool/ --score-only     # re-score what is there
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path.home() / ".workbuddy" / "skills" / "video-mix" / "scripts"))

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"}

# Categories whose footage is worth pulling for a pet montage.
CATEGORIES = [
    "https://mixkit.co/free-stock-video/cat/",
    "https://mixkit.co/free-stock-video/kitten/",
    "https://mixkit.co/free-stock-video/pet/",
    "https://mixkit.co/free-stock-video/cute-cat/",
]

# Mixkit serves 720p for every id; 1080p only exists for some, and a
# wrong resolution returns 403 rather than 404, so it has to be probed.
RESOLUTIONS = ["720", "1080"]


def http_get(url: str, timeout: int = 40) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=timeout).read()


def list_candidates(urls: list[str]) -> dict[int, str]:
    """Scrape the category pages for video ids and their slugs."""
    found: dict[int, str] = {}

    def scrape(u: str) -> list[tuple[str, int]]:
        try:
            html = http_get(u).decode("utf-8", "ignore")
        except Exception:
            return []
        return re.findall(r"/free-stock-video/([a-z0-9\-]+)-(\d+)/", html)

    with cf.ThreadPoolExecutor(6) as ex:
        for pairs in ex.map(scrape, urls):
            for slug, vid in pairs:
                if vid.isdigit():
                    found[int(vid)] = slug
    return found


def resolve_url(vid: int) -> str | None:
    """Find a working direct link, preferring the higher resolution."""
    for res in RESOLUTIONS:
        url = f"https://assets.mixkit.co/videos/{vid}/{vid}-{res}.mp4"
        try:
            req = urllib.request.Request(url, headers=UA, method="HEAD")
            r = urllib.request.urlopen(req, timeout=20)
            if r.status == 200:
                return url
        except Exception:
            continue
    return None


def download(vid: int, slug: str, outdir: Path) -> Path | None:
    dst = outdir / f"{vid}.mp4"
    if dst.exists() and dst.stat().st_size > 100_000:
        return dst
    url = resolve_url(vid)
    if not url:
        return None
    try:
        data = http_get(url, timeout=120)
    except Exception:
        return None
    if len(data) < 100_000:
        return None
    dst.write_bytes(data)
    (outdir / f"{vid}.json").write_text(json.dumps(
        {"id": vid, "slug": slug, "url": url, "bytes": len(data)},
        ensure_ascii=False, indent=2), "utf-8")
    return dst


def score(path: Path) -> dict:
    """Score a clip with the same metric used to judge the montage."""
    try:
        from measure_motion import analyze, verdict
        r = analyze(path)
        r["verdict"] = verdict(r["affine_residual"])
        return r
    except Exception as exc:
        return {"file": path.name, "error": str(exc)[:160]}


def probe(path: Path) -> dict:
    """Duration and resolution, via ffmpeg."""
    from vmix_common import ffmpeg_bin
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)],
                       capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    s = re.search(r"(\d{3,5})x(\d{3,5})", r.stderr)
    d = 0.0
    if m:
        d = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return {"duration": round(d, 2),
            "resolution": f"{s.group(1)}x{s.group(2)}" if s else "?"}


def main() -> int:
    ap = argparse.ArgumentParser(description="Build a real-motion footage pool")
    ap.add_argument("--out", default="pool")
    ap.add_argument("--only", nargs="*", type=int)
    ap.add_argument("--score-only", action="store_true")
    ap.add_argument("--min-residual", type=float, default=0.35,
                    help="only keep clips above this affine residual")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)

    if args.score_only:
        clips = sorted(outdir.glob("*.mp4"))
    else:
        cands = list_candidates(CATEGORIES)
        if args.only:
            cands = {k: v for k, v in cands.items() if k in args.only}
        print(f"[pool] {len(cands)} candidates from Mixkit")
        got = []
        with cf.ThreadPoolExecutor(args.workers) as ex:
            futs = {ex.submit(download, vid, slug, outdir): vid
                    for vid, slug in cands.items()}
            for fut in cf.as_completed(futs):
                p = fut.result()
                if p:
                    got.append(p)
                    print(f"[pool]   downloaded {p.name}")
        print(f"[pool] {len(got)} downloaded")
        clips = sorted(got)

    rows = []
    for p in clips:
        r = score(p)
        r.update(probe(p))
        meta = p.with_suffix(".json")
        if meta.exists():
            r["slug"] = json.loads(meta.read_text("utf-8")).get("slug", "")
        rows.append(r)
        print(f"[pool] {p.name:12s} resid={r.get('affine_residual', 0):.4f} "
              f"{r.get('verdict', '')} {r.get('duration', 0)}s "
              f"{r.get('resolution', '')}", file=sys.stderr)

    rows.sort(key=lambda r: -r.get("affine_residual", 0))
    (outdir / "index.json").write_text(json.dumps(
        rows, ensure_ascii=False, indent=2), "utf-8")

    keep = [r for r in rows if r.get("affine_residual", 0) >= args.min_residual]
    print(f"\n[pool] {len(keep)}/{len(rows)} clips above residual "
          f"{args.min_residual}")
    for r in keep:
        print(f"  {r['file']:12s} {r['affine_residual']:.4f}  "
              f"{r.get('duration')}s {r.get('resolution','')} "
              f"{r.get('slug','')}")
    print(f"\n[pool] index -> {outdir / 'index.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
