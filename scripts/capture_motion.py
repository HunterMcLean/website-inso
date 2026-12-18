#!/usr/bin/env python3
"""
Record a short muted looping clip of each site's first seconds (the loader and/or hero
animation), encode it to a small MP4, and write `video` onto the entry.

Run from the project root, on the Mac (needs Playwright + Pillow + `swift`, no ffmpeg):
    python3 scripts/capture_motion.py --only id1,id2
    python3 scripts/capture_motion.py --new            # entries added today that have no video yet
    python3 scripts/capture_motion.py --all-missing    # every entry without a clip

Flags:
    --seconds N       clip length after the first painted frame (default 6)
    --fps N           output frame rate (default 24)
    --mbps X          H.264 average bitrate (default 0.7)
    --concurrency N   pages recorded at once (default 3; higher starves frame rate)
    --min-motion X    mean frame-to-frame diff (0-255) below which a clip is dropped (default 0.6)
    --no-write        record + encode into assets/motion but leave inspiration.json alone

How it records: Chrome DevTools `Page.startScreencast` begins BEFORE navigation, so a loading
animation is captured. Leading blank frames are trimmed, then frames are resampled to a constant
fps (a frame is held until the page repaints). Cookie banners are blocked/dismissed with the same
code as refresh_screenshots.py. Clips whose motion score is below --min-motion are not attached
(the card keeps its still screenshot).
"""
import argparse, asyncio, base64, io, json, shutil, subprocess, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import refresh_screenshots as R  # reuse cookie blocking + dismiss JS + UA/viewport
from PIL import Image, ImageChops, ImageStat
from playwright.async_api import async_playwright

DATA = ROOT / "data" / "inspiration.json"
OUT = ROOT / "assets" / "motion"
CAP_W, CAP_H = 800, 500  # screencast size (viewport is 1440x900, same 16:10)
THUMB = (64, 40)


def is_blank(jpeg: bytes) -> bool:
    im = Image.open(io.BytesIO(jpeg)).convert("L").resize(THUMB)
    return ImageStat.Stat(im).stddev[0] < 4.0


async def record(browser, entry, args, sem):
    async with sem:
        ctx = await browser.new_context(viewport=R.VIEWPORT, user_agent=R.USER_AGENT, ignore_https_errors=True)
        page = await ctx.new_page()
        for pat in R.CMP_BLOCK_PATTERNS:
            await page.route(pat, lambda route: route.abort())
        cdp = await ctx.new_cdp_session(page)
        frames = []

        def on_frame(ev):
            frames.append((ev["metadata"]["timestamp"], base64.b64decode(ev["data"])))
            asyncio.ensure_future(cdp.send("Page.screencastFrameAck", {"sessionId": ev["sessionId"]}))

        cdp.on("Page.screencastFrame", on_frame)
        await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 72,
                                               "maxWidth": CAP_W, "maxHeight": CAP_H, "everyNthFrame": 1})
        err = None
        try:
            await page.goto(entry["url"], wait_until="commit", timeout=25000)
            for delay in (2.0, 2.5):  # banners can arrive late
                await asyncio.sleep(delay)
                try:
                    await page.evaluate(R.COOKIE_DISMISS_JS)
                except Exception:
                    pass
            await asyncio.sleep(args.seconds + 2.0)
        except Exception as ex:
            err = repr(ex)[:120]
        finally:
            try:
                await cdp.send("Page.stopScreencast")
            except Exception:
                pass
            await ctx.close()
        return entry["id"], frames, err


def pick_window(frames, seconds):
    """Return the start time of the most active `seconds`-long stretch, nudged to begin just before
    the first real movement in it, so hover never starts on a static/loading hold."""
    thumbs = [Image.open(io.BytesIO(b)).convert("L").resize(THUMB) for _, b in frames]
    ts = [t for t, _ in frames]
    ch = [0.0] + [ImageStat.Stat(ImageChops.difference(thumbs[i - 1], thumbs[i])).mean[0] for i in range(1, len(thumbs))]
    best_s, best_sum, j = ts[0], -1.0, 0
    for i, s in enumerate(ts):
        while j < len(ts) and ts[j] <= s + seconds:
            j += 1
        tot = sum(ch[i:j])
        if tot > best_sum + 1e-6:          # strict > keeps the earliest window on ties
            best_s, best_sum = s, tot
    onset = next((ts[i] for i in range(len(ts)) if ts[i] >= best_s and ch[i] > 0.5), best_s)
    start = max(ts[0], onset - 0.3)
    return min(start, max(ts[0], ts[-1] - seconds))


def build_clip(entry_id, frames, args, frames_root):
    """Trim leading blanks, pick the most active stretch, resample to constant fps, write JPEGs.
    Returns (n_frames, motion)."""
    frames = sorted(frames, key=lambda f: f[0])
    start = next((i for i, (_, b) in enumerate(frames) if not is_blank(b)), None)
    if start is None:
        return 0, 0.0
    frames = frames[start:]
    t0 = pick_window(frames, args.seconds)
    t_end = frames[-1][0]
    # A page that stops repainting stops sending frames, so its last frame is really held on for a while:
    # credit 1.5 s of hold and never make a clip shorter than 3 s.
    n = int(min(args.seconds, max(t_end + 1.5 - t0, 3.0)) * args.fps)
    d = frames_root / entry_id
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    j, thumbs = 0, []
    for k in range(n):
        t = t0 + k / args.fps
        while j + 1 < len(frames) and frames[j + 1][0] <= t:
            j += 1
        (d / f"{k:04d}.jpg").write_bytes(frames[j][1])
        thumbs.append(Image.open(io.BytesIO(frames[j][1])).convert("L").resize(THUMB))
    # motion = mean abs diff between frames ~0.33 s apart
    step = max(1, args.fps // 3)
    diffs = []
    for k in range(step, len(thumbs), step):
        a, b = thumbs[k - step], thumbs[k]
        diffs.append(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])
    return n, (sum(diffs) / len(diffs) if diffs else 0.0)


async def main_async(targets, args, frames_root):
    sem = asyncio.Semaphore(args.concurrency)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        results = await asyncio.gather(*[record(browser, e, args, sem) for e in targets])
        await browser.close()
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only")
    ap.add_argument("--new", action="store_true")
    ap.add_argument("--all-missing", action="store_true")
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--fps", type=int, default=24)
    ap.add_argument("--mbps", type=float, default=0.7)
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--min-motion", type=float, default=0.6)
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--batch", type=int, default=24, help="sites per batch (bounds memory; each batch is saved before the next)")
    ap.add_argument("--retry", action="store_true", help="with --all-missing, also redo sites previously judged static/failed")
    args = ap.parse_args()

    db = json.loads(DATA.read_text())
    entries = db["entries"]
    if args.only:
        ids = set(args.only.split(","))
        targets = [e for e in entries if e["id"] in ids]
    elif args.new:
        targets = [e for e in entries if not e.get("video") and e.get("source") == "claude-add"
                   and e.get("screenshotCapturedAt", "")[:10] == time.strftime("%Y-%m-%d")]
    elif args.all_missing:
        targets = [e for e in entries if not e.get("video")]
    else:
        sys.exit("pick --only, --new or --all-missing")
    if not targets:
        sys.exit("nothing to record")

    report_path = ROOT / "data" / "motion-report.json"
    report = json.loads(report_path.read_text()) if report_path.exists() else {}
    if args.all_missing and not args.retry:
        # don't re-record sites already judged static / failed in an earlier run
        targets = [e for e in targets if report.get(e["id"], {}).get("status") not in ("static", "failed")]
        if not targets:
            sys.exit("nothing to record (use --retry to redo static/failed ones)")

    print(f"Recording {len(targets)} site(s), {args.seconds:g}s each, {args.concurrency} at a time, batches of {args.batch}...")
    by_id = {e["id"]: e for e in entries}
    total_kept = 0
    # Batches keep memory bounded (raw screencast frames are big) and make the run resumable:
    # every batch is encoded and written to inspiration.json before the next one starts.
    for bi in range(0, len(targets), args.batch):
        chunk = targets[bi:bi + args.batch]
        frames_root = Path(tempfile.mkdtemp(prefix="motion-frames-"))
        print(f"\n== batch {bi // args.batch + 1}/{(len(targets) + args.batch - 1) // args.batch} ({len(chunk)} sites) ==", flush=True)
        results = asyncio.run(main_async(chunk, args, frames_root))

        keep = []
        for entry_id, frames, err in results:
            n, motion = build_clip(entry_id, frames, args, frames_root) if frames else (0, 0.0)
            status = "ok" if n and motion >= args.min_motion else ("failed" if not n else "static")
            report[entry_id] = {"status": status, "motion": round(motion, 2), "frames": len(frames), "error": err}
            print(f"  {entry_id:46s} {status:7s} motion={motion:5.2f} raw_frames={len(frames)}" + (f" ERR {err}" if err else ""), flush=True)
            if status == "ok":
                keep.append(entry_id)
        del results

        if keep:
            for d in list(frames_root.iterdir()):   # encode only the keepers
                if d.name not in keep:
                    shutil.rmtree(d)
            OUT.mkdir(parents=True, exist_ok=True)
            subprocess.run(["swift", str(ROOT / "scripts" / "encode_motion.swift"), str(frames_root), str(OUT),
                            str(args.fps), str(args.mbps)], check=True)
            if not args.no_write:
                ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                for i in keep:
                    if (OUT / f"{i}.mp4").exists():
                        by_id[i]["video"] = f"assets/motion/{i}.mp4"
                        by_id[i]["videoCapturedAt"] = ts
                DATA.write_text(json.dumps(db, indent=2, ensure_ascii=False))
                subprocess.run(["node", str(ROOT / "scripts" / "build-inspiration-js.js")], check=True, cwd=ROOT)
            total_kept += len(keep)
        shutil.rmtree(frames_root, ignore_errors=True)
        report_path.write_text(json.dumps(report, indent=2))

    print(f"\nKept {total_kept}/{len(targets)} clips -> assets/motion/")


if __name__ == "__main__":
    main()
