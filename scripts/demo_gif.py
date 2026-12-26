"""Records a real `python -m client.chat` session and renders it as docs/demo.gif.

    uv run --with pillow python scripts/demo_gif.py record   # runs the agent (needs GEMINI_API_KEY)
    uv run --with pillow python scripts/demo_gif.py render   # transcript -> docs/demo.gif

`record` drives the real CLI through pipes: it types each question at the `you>` prompt and
answers `y` when the server asks for approval (MCP elicitation). Everything the CLI prints is
kept as is. `render` replays that transcript in a terminal-like frame; waiting time (model
latency, free-tier retries) is compressed, nothing else is changed.
Use a separate database (SAV_DATABASE_URL), e.g. sav_demo, so the demo writes nowhere else.
"""

import asyncio
import codecs
import json
import os
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRANSCRIPT = ROOT / "docs" / "demo_session.json"
GIF = ROOT / "docs" / "demo.gif"
QUESTIONS = [
    "La cliente yasmine.trabelsi@example.tn se plaint d'un retard. Trouve sa commande la plus "
    "en retard et ouvre-lui un ticket.",
    "Rembourse-lui les frais de livraison de ORD-0050002 en geste commercial, en bon d'achat.",
    "Résume le ticket TCK-003001.",
]
PROMPT, APPROVE = "you> ", "Approve? [y/N] "


async def record() -> None:
    env = {
        **os.environ,
        "SAV_DATABASE_URL": os.environ.get(
            "SAV_DATABASE_URL", "postgresql+psycopg://sav:sav@127.0.0.1:5434/sav_demo"
        ),
        "SAV_TODAY": "2026-12-15",
        "SAV_STDIO_ROLE": "agent",
        "SAV_LOG_LEVEL": "WARNING",
        "PYTHONIOENCODING": "utf-8",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-m",
        "client.chat",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=ROOT,
        env=env,
    )
    assert proc.stdin and proc.stdout
    events: list[dict[str, str]] = []
    pending, buffer = list(QUESTIONS), ""
    decoder = codecs.getincrementaldecoder("utf-8")()  # characters can span several bytes
    while True:
        chunk = await proc.stdout.read(1)
        if not chunk:
            break
        buffer += decoder.decode(chunk)
        if buffer.endswith(PROMPT) or buffer.endswith(APPROVE):
            events.append({"kind": "out", "text": buffer})
            reply = "y" if buffer.endswith(APPROVE) else (pending.pop(0) if pending else "/quit")
            events.append({"kind": "in", "text": reply})
            print(f"> {reply}", file=sys.stderr)
            buffer = ""
            proc.stdin.write((reply + "\n").encode())
            await proc.stdin.drain()
    if buffer:
        events.append({"kind": "out", "text": buffer})
    await proc.wait()
    TRANSCRIPT.write_text(json.dumps(events, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Wrote {TRANSCRIPT}", file=sys.stderr)


def render() -> None:
    from PIL import Image, ImageDraw, ImageFont

    cols, rows, size = 96, 30, 15
    font = ImageFont.truetype("C:/Windows/Fonts/consola.ttf", size)
    bold = ImageFont.truetype("C:/Windows/Fonts/consolab.ttf", size)
    cw = round(font.getlength("M"))
    lh = size + 5
    width, height = cols * cw + 32, rows * lh + 56
    colours = {
        "in": (229, 192, 123),
        "you": (97, 175, 239),
        "agent": (152, 195, 121),
        "tool": (130, 137, 151),
        "ask": (224, 108, 117),
        "text": (220, 223, 228),
    }

    events = json.loads(TRANSCRIPT.read_text(encoding="utf-8"))
    lines: list[tuple[str, str]] = []  # (style, text)
    frames: list[Image.Image] = []
    durations: list[int] = []

    def style_of(text: str) -> str:
        if text.startswith("you> "):
            return "you"
        if text.startswith("agent> "):
            return "agent"
        if text.startswith(("  · ", "  [")):
            return "tool"
        if text.startswith("[server asks]") or text.startswith("Approve?"):
            return "ask"
        return "text"

    def add_text(text: str, style: str | None = None) -> None:
        parts = text.split("\n")
        for i, part in enumerate(parts):
            if i > 0 or not lines:
                lines.append(("text", ""))
            st, current = lines.pop()
            merged = current + part
            line_style = st if current else (style or style_of(merged))
            if style == "in":
                line_style = "in"
            wrapped = textwrap.wrap(merged, cols, drop_whitespace=False) or [""]
            if line_style == "tool" and len(wrapped) > 2:  # long tool arguments: keep 2 rows
                wrapped = [wrapped[0], wrapped[1][: cols - 1] + "…"]
            for k, w in enumerate(wrapped):
                lines.append((line_style, w if k == 0 else w.lstrip()))

    def snap(ms: int) -> None:
        img = Image.new("RGB", (width, height), (30, 33, 40))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, width, 30], fill=(44, 48, 56))
        for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
            d.ellipse([14 + i * 20, 9, 26 + i * 20, 21], fill=c)
        d.text(
            (width // 2 - 150, 7),
            "python -m client.chat  (MCP over stdio)",
            font=font,
            fill=(160, 165, 175),
        )
        for row, (st, text) in enumerate(lines[-rows:]):
            y = 42 + row * lh
            d.text(
                (16, y),
                text,
                font=bold if st in ("you", "agent", "ask") else font,
                fill=colours[st],
            )
        frames.append(img)
        durations.append(ms)

    for ev in events:
        if ev["kind"] == "out":
            text = ev["text"]
            for chunk in text.splitlines(keepends=True):
                add_text(chunk)
                if chunk.strip():
                    snap(90 if chunk.startswith("  · ") else 160)
        else:
            reply = ev["text"]
            step = max(1, len(reply) // 18)
            for i in range(step, len(reply) + step, step):
                add_text(reply[i - step : i], "in")
                snap(45)
            add_text("\n")
            snap(700)  # the agent works here: waiting time is compressed
    durations[-1] = 4000
    frames[0].save(
        GIF, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True
    )
    print(f"Wrote {GIF}: {len(frames)} frames, {GIF.stat().st_size // 1024} KB")


if __name__ == "__main__":
    if sys.argv[1:] == ["record"]:
        asyncio.run(record())
    elif sys.argv[1:] == ["render"]:
        render()
    else:
        sys.exit(__doc__)
