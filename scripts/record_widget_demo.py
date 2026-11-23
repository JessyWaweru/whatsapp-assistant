"""Record portfolio demo videos of the website chat widget on the GoHerbal demo page.

Needs the server running locally in demo mode (demo shops never take payment):
    SHOPS_DIR=data/shops/demo DEMO_MODE=true uvicorn app.main:app --port 8000
plus Playwright + Chromium (pip install -r requirements-dev.txt; playwright install chromium) and an ffmpeg
with libx264 and drawtext (apt install ffmpeg, or point --ffmpeg / FFMPEG at a static build).

    python scripts/record_widget_demo.py

Two passes with the same conversation (real model calls, so replies differ a little between them):
  media/widget-demo.mp4           1280x720 desktop page
  media/widget-demo-portrait.mp4  1080x1350: the page laid out at 540x675 and drawn at 2x (sharp, not
                                  scaled), with a caption above the page and the JBN Media line below
  media/widget-demo-thumb.png     the order summary at the end of the desktop video
media/ is git-ignored. The script only types the four lines below: no address or building name.
The wait for each model reply is cut to ~1.5 s of typing dots, so typing and reading stay real time.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
TYPE_DELAY_MS = 60        # per key, like a person
FINAL_HOLD_S = 3.0
MAX_SECONDS = 44.5        # portfolio clips must stay under 45 s
KEEP_DOTS_S = 1.2         # of each model wait, keep this much "typing" before the cut...
KEEP_BEFORE_REPLY_S = 0.3  # ...and this much just before the reply appears

# Real catalogue names (data/goherbal.yaml): "Ginger Root Digestive Tea", KES 380.
CONVERSATION = [
    "Anything for digestion?",
    "How much is the Ginger Root tea?",
    "Do you deliver to Westlands? How much?",
    "I'll take 2",
]

CAPTION_TOP = ["AI chat on your website:", "answers and takes orders"]
CAPTION_BOTTOM = "JBN Media · jbnmedia.org"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

# "layout" is the window size the page sees (CSS px); "zoom" draws it that many times larger.
# Portrait is a 540x675 layout at 2x. Playwright's video ignores device_scale_factor (it records CSS pixels
# and pads the rest), so 2x comes from CSS zoom on a 1080x1350 viewport: the same layout, drawn sharp.
LANDSCAPE = {"name": "widget-demo", "layout": {"width": 1280, "height": 720}, "zoom": 1}
# Dark caption bands (CSS px) at the top and bottom; the page and the chat panel are moved clear of them
# for the recording only.
PORTRAIT = {"name": "widget-demo-portrait", "layout": {"width": 540, "height": 675}, "zoom": 2,
            "band_top": 85, "band_bottom": 55}

# The widget lives in an open Shadow DOM; these run inside the page.
JS_ROOT = "document.querySelector('[data-jbnchat]') && document.querySelector('[data-jbnchat]').shadowRoot"
JS_READY = f"""() => {{ const r = {JS_ROOT}; return !!r && r.querySelectorAll('.m.a').length > 0; }}"""
JS_REPLY_DONE = f"""(n) => {{ const r = {JS_ROOT};
    return r.querySelectorAll('.m.a').length > n && !r.querySelector('.typ').classList.contains('on'); }}"""
JS_COUNT = f"() => {JS_ROOT}.querySelectorAll('.m.a').length"
JS_LAST_REPLY = f"() => {{ const m = Array.from({JS_ROOT}.querySelectorAll('.m.a')).pop(); return m.innerText; }}"
JS_ZOOM = "z => document.addEventListener('DOMContentLoaded', () => { document.documentElement.style.zoom = z; })"
JS_PORTRAIT_LAYOUT = f"""([top, lift, panelMax]) => {{
    const s = document.createElement('style');
    s.textContent = `body{{padding-top:${{top}}px}} main{{padding-top:16px!important}}`;
    document.head.appendChild(s);
    const host = document.querySelector('[data-jbnchat]');
    host.style.setProperty('--b', lift + 'px');
    const p = document.createElement('style');  // px, not vh: viewport units and zoom don't mix reliably
    p.textContent = `.pan{{max-height:${{panelMax}}px!important}}`;
    host.shadowRoot.appendChild(p);
}}"""


def read_pause(reply: str) -> float:
    """Time to read a reply: 2 s + 1 s per 12 words, at most 8 s."""
    return min(8.0, 2.0 + len(reply.split()) / 12)


def record(url: str, raw_dir: Path, setup: dict) -> dict:
    """One recorded pass. Returns the webm path and times (s from the start of the raw video): when the page
    was loaded, the model waits to cut, when the last reply appeared, and the end."""
    out = raw_dir / setup["name"]
    out.mkdir(parents=True, exist_ok=True)
    layout, zoom = setup["layout"], setup["zoom"]
    size = {"width": layout["width"] * zoom, "height": layout["height"] * zoom}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport=size, record_video_dir=str(out), record_video_size=size)
        page = context.new_page()
        if zoom != 1:
            page.add_init_script(f"({JS_ZOOM})({zoom})")
        t0 = time.monotonic()  # the video starts with the page
        clock = lambda: time.monotonic() - t0  # noqa: E731
        page.goto(url, wait_until="load")
        page.wait_for_function(JS_READY, timeout=90_000)  # config loaded, greeting waiting in the closed panel
        if "band_top" in setup:
            top, lift = setup["band_top"], setup["band_bottom"] + 14  # bubble just above the bottom band
            panel_max = layout["height"] - lift - 72 - top - 12   # panel ends 12px below the top band
            page.evaluate(JS_PORTRAIT_LAYOUT, [top, lift, panel_max])
        t_loaded = clock()

        page.wait_for_timeout(1000)  # the closed page, just the bubble
        page.locator(".bub").click()
        box = page.locator("textarea")
        box.wait_for(state="visible")
        page.wait_for_timeout(800)

        cuts, t_last = [], 0.0
        for text in CONVERSATION:
            before = page.evaluate(JS_COUNT)
            box.click()
            box.press_sequentially(text, delay=TYPE_DELAY_MS)
            page.wait_for_timeout(300)
            box.press("Enter")
            t_sent = clock()
            page.wait_for_function(JS_REPLY_DONE, arg=before, timeout=90_000)
            t_last = clock()
            if t_last - KEEP_BEFORE_REPLY_S > t_sent + KEEP_DOTS_S:
                cuts.append((t_sent + KEEP_DOTS_S, t_last - KEEP_BEFORE_REPLY_S))
            reply = page.evaluate(JS_LAST_REPLY)
            pause = read_pause(reply)
            print(f"  {setup['name']}: {text!r} -> {len(reply.split())} words, read {pause:.1f}s")
            page.wait_for_timeout(int(pause * 1000))

        page.wait_for_timeout(int(FINAL_HOLD_S * 1000))
        t_end = clock()
        video = page.video
        context.close()  # the video file is written on close
        webm = Path(video.path())
        browser.close()
    return {"webm": webm, "start": t_loaded, "cuts": cuts, "last": t_last, "end": t_end, "size": size}


def kept(t: float, rec: dict) -> float:
    """A raw-video time on the edited timeline (after the start trim and the cuts)."""
    return t - rec["start"] - sum(min(b, t) - a for a, b in rec["cuts"] if a < t)


def run(cmd: list[str]) -> None:
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode:
        sys.exit(f"ffmpeg failed:\n{res.stderr[-2000:]}")


def duration(ffmpeg: str, path: Path) -> float:
    err = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr
    h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err).groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def encode(ffmpeg: str, rec: dict, out: Path, extra_filters: list[str]) -> float:
    """Trim to the loaded page, cut the model waits, keep under MAX_SECONDS; returns the speed-up used."""
    length = kept(rec["end"], rec)
    speed = max(1.0, length / MAX_SECONDS)  # last resort, only if a very slow run is still too long
    if speed > 1:
        print(f"note: {out.name} is {length:.1f}s after cuts, speeding it up {speed:.2f}x")
    keep = f"between(t,{rec['start']:.3f},{rec['end']:.3f})"
    drop = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in rec["cuts"]) or "0"
    vf = ",".join([f"fps=30,select='{keep}*not({drop})'", f"setpts=N/(30*{speed:.4f})/TB", "fps=30",
                   *extra_filters])
    run([ffmpeg, "-y", "-i", str(rec["webm"]), "-vf", vf, "-an", "-c:v", "libx264", "-preset", "slow",
         "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)])
    return speed


def caption_filters(rec: dict, tmp: Path) -> list[str]:
    """Dark bands with the caption on top and the JBN Media line at the bottom (video px)."""
    files = {}
    for name, text in [("top1", CAPTION_TOP[0]), ("top2", CAPTION_TOP[1]), ("bottom", CAPTION_BOTTOM)]:
        files[name] = tmp / f"caption-{name}.txt"
        files[name].write_text(text, encoding="utf-8")
    bold = FONT_BOLD if Path(FONT_BOLD).exists() else FONT
    top, bottom = PORTRAIT["band_top"] * PORTRAIT["zoom"], PORTRAIT["band_bottom"] * PORTRAIT["zoom"]
    return [
        f"drawbox=x=0:y=0:w=iw:h={top}:color=0x101418:t=fill",
        f"drawbox=x=0:y=ih-{bottom}:w=iw:h={bottom}:color=0x101418:t=fill",
        f"drawtext=fontfile={bold}:textfile={files['top1']}:fontsize=46:fontcolor=white:x=(w-text_w)/2:y=26",
        f"drawtext=fontfile={bold}:textfile={files['top2']}:fontsize=46:fontcolor=0x6fd3a0:x=(w-text_w)/2:y=90",
        f"drawtext=fontfile={FONT}:textfile={files['bottom']}:fontsize=34:fontcolor=0xd0d4d8"
        f":x=(w-text_w)/2:y=h-{bottom}+(({bottom}-text_h)/2)",
    ]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://localhost:8000/demo/goherbal?open=0")
    ap.add_argument("--out", default=str(ROOT / "media"))
    ap.add_argument("--ffmpeg", default=os.environ.get("FFMPEG") or shutil.which("ffmpeg"))
    args = ap.parse_args()
    if not args.ffmpeg:
        sys.exit("ffmpeg not found: install it (sudo apt install ffmpeg) or pass --ffmpeg / set FFMPEG")
    out_dir = Path(args.out)
    raw_dir = out_dir / "raw"
    if raw_dir.exists():
        shutil.rmtree(raw_dir)

    land = record(args.url, raw_dir, LANDSCAPE)
    main_mp4 = out_dir / "widget-demo.mp4"
    speed = encode(args.ffmpeg, land, main_mp4, [])
    # Still: just after the last reply (the order summary) appears.
    at = min(kept(land["last"] + 1.0, land) / speed, duration(args.ffmpeg, main_mp4) - 0.2)
    run([args.ffmpeg, "-y", "-ss", f"{at:.2f}", "-i", str(main_mp4), "-frames:v", "1",
         str(out_dir / "widget-demo-thumb.png")])

    port = record(args.url, raw_dir, PORTRAIT)
    encode(args.ffmpeg, port, out_dir / "widget-demo-portrait.mp4", caption_filters(port, raw_dir))

    for name in ("widget-demo.mp4", "widget-demo-portrait.mp4", "widget-demo-thumb.png"):
        f = out_dir / name
        extra = f", {duration(args.ffmpeg, f):.1f}s" if f.suffix == ".mp4" else ""
        print(f"{f}  {f.stat().st_size / 1e6:.2f} MB{extra}")


if __name__ == "__main__":
    main()
