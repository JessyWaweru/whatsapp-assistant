"""Record a portfolio demo video of the website chat widget on the GoHerbal demo page.

Needs the server running locally in demo mode (demo shops never take payment):
    SHOPS_DIR=data/shops/demo DEMO_MODE=true uvicorn app.main:app --port 8000
and Playwright + Chromium (pip install playwright; playwright install chromium) and an ffmpeg with
libx264 and drawtext (apt install ffmpeg, or point --ffmpeg / FFMPEG at a static build).

    python scripts/record_widget_demo.py

Writes media/widget-demo.mp4 (1280x720), media/widget-demo-portrait.mp4 (1080x1350) and
media/widget-demo-thumb.png. media/ is git-ignored. Uses real LLM calls, so replies differ per run.
The script only types the four lines below: no address or building name, delivery area only.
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
SIZE = {"width": 1280, "height": 720}
TYPE_DELAY_MS = 60      # per key, like a person
READ_PAUSE_S = 2.5      # after each reply has appeared
FINAL_HOLD_S = 3.0
MAX_SECONDS = 44.5      # portfolio clip must stay under 45 s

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

# The widget lives in an open Shadow DOM; these run inside the page.
JS_ROOT = "document.querySelector('[data-jbnchat]') && document.querySelector('[data-jbnchat]').shadowRoot"
JS_READY = f"""() => {{ const r = {JS_ROOT}; return !!r && r.querySelectorAll('.m.a').length > 0; }}"""
JS_REPLY_DONE = f"""(n) => {{ const r = {JS_ROOT};
    return r.querySelectorAll('.m.a').length > n && !r.querySelector('.typ').classList.contains('on'); }}"""
JS_COUNT = f"() => {JS_ROOT}.querySelectorAll('.m.a').length"


def record(url: str, raw_dir: Path) -> tuple[Path, float, float, float]:
    """Run the chat in a recorded browser. Returns (webm, page-loaded offset, last-reply offset, end offset),
    offsets in seconds from the start of the raw video."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport=SIZE, record_video_dir=str(raw_dir), record_video_size=SIZE)
        page = context.new_page()
        t0 = time.monotonic()  # the video starts with the page
        page.goto(url, wait_until="load")
        page.wait_for_function(JS_READY, timeout=90_000)  # config loaded, greeting shown
        t_loaded = time.monotonic() - t0

        # The demo page opens the panel on load; close it so the video shows the bubble being opened.
        page.evaluate("window.JBNChat.close()")
        page.wait_for_timeout(1200)
        page.locator(".bub").click()
        box = page.locator("textarea")
        box.wait_for(state="visible")
        page.wait_for_timeout(800)

        t_last = 0.0
        for text in CONVERSATION:
            before = page.evaluate(JS_COUNT)
            box.click()
            box.press_sequentially(text, delay=TYPE_DELAY_MS)
            page.wait_for_timeout(300)
            box.press("Enter")
            page.wait_for_function(JS_REPLY_DONE, arg=before, timeout=90_000)
            t_last = time.monotonic() - t0
            page.wait_for_timeout(int(READ_PAUSE_S * 1000))

        page.wait_for_timeout(int(FINAL_HOLD_S * 1000))
        t_end = time.monotonic() - t0
        video = page.video
        context.close()  # the video file is written on close
        webm = Path(video.path())
        browser.close()
    return webm, t_loaded, t_last, t_end


def run(cmd: list[str]) -> None:
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode:
        sys.exit(f"ffmpeg failed:\n{res.stderr[-2000:]}")


def duration(ffmpeg: str, path: Path) -> float:
    err = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr
    h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err).groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def convert(ffmpeg: str, webm: Path, out_dir: Path, start: float, length: float, thumb_at: float) -> None:
    speed = max(1.0, length / MAX_SECONDS)  # only if a slow run went over: speed up a little
    if speed > 1:
        print(f"note: {length:.1f}s is over {MAX_SECONDS}s, speeding the clip up {speed:.2f}x")
    x264 = ["-an", "-c:v", "libx264", "-preset", "slow", "-crf", "20", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart"]
    main = out_dir / "widget-demo.mp4"
    run([ffmpeg, "-y", "-i", str(webm), "-ss", f"{start:.2f}", "-t", f"{length:.2f}",
         "-vf", f"setpts=(PTS-STARTPTS)/{speed},fps=30", *x264, str(main)])

    # Portrait 1080x1350: the 1280x720 clip scaled to 1080 wide, centred on dark, captions above and below.
    texts = {}
    for name, text in [("top1", CAPTION_TOP[0]), ("top2", CAPTION_TOP[1]), ("bottom", CAPTION_BOTTOM)]:
        texts[name] = webm.parent / f"caption-{name}.txt"
        texts[name].write_text(text, encoding="utf-8")
    bold = FONT_BOLD if Path(FONT_BOLD).exists() else FONT
    vf = ",".join([
        "scale=1080:-2", "pad=1080:1350:0:(oh-ih)/2:color=0x101418",
        f"drawtext=fontfile={bold}:textfile={texts['top1']}:fontsize=54:fontcolor=white:x=(w-text_w)/2:y=200",
        f"drawtext=fontfile={bold}:textfile={texts['top2']}:fontsize=54:fontcolor=0x6fd3a0:x=(w-text_w)/2:y=272",
        f"drawtext=fontfile={FONT}:textfile={texts['bottom']}:fontsize=40:fontcolor=0xd0d4d8:x=(w-text_w)/2:y=h-250",
    ])
    run([ffmpeg, "-y", "-i", str(main), "-vf", vf, *x264, str(out_dir / "widget-demo-portrait.mp4")])

    # Still: shortly after the last reply (the order summary) appears, with the whole exchange on screen.
    at = min(thumb_at / speed, duration(ffmpeg, main) - 0.2)
    run([ffmpeg, "-y", "-ss", f"{at:.2f}", "-i", str(main), "-frames:v", "1", str(out_dir / "widget-demo-thumb.png")])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://localhost:8000/demo/goherbal")
    ap.add_argument("--out", default=str(ROOT / "media"))
    ap.add_argument("--ffmpeg", default=os.environ.get("FFMPEG") or shutil.which("ffmpeg"))
    args = ap.parse_args()
    if not args.ffmpeg:
        sys.exit("ffmpeg not found: install it (sudo apt install ffmpeg) or pass --ffmpeg / set FFMPEG")
    out_dir = Path(args.out)
    raw_dir = out_dir / "raw"
    if raw_dir.exists():
        shutil.rmtree(raw_dir)

    webm, t_loaded, t_last, t_end = record(args.url, raw_dir)
    print(f"raw video {webm} (page loaded at {t_loaded:.1f}s, ends {t_end:.1f}s)")
    convert(args.ffmpeg, webm, out_dir, t_loaded, t_end - t_loaded, t_last - t_loaded + 1.0)
    for name in ("widget-demo.mp4", "widget-demo-portrait.mp4", "widget-demo-thumb.png"):
        f = out_dir / name
        extra = f", {duration(args.ffmpeg, f):.1f}s" if f.suffix == ".mp4" else ""
        print(f"{f}  {f.stat().st_size / 1e6:.2f} MB{extra}")


if __name__ == "__main__":
    main()
