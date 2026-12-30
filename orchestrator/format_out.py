"""Claude-CLI-style rich terminal Markdown rendering and live thinking spinner."""

from __future__ import annotations

from contextlib import contextmanager
import os
import re
import sys
import threading
import time
from typing import Iterator, TextIO


from orchestrator.memory import sanitize_terminal_text

_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_NUM_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
_BUL_RE = re.compile(r"^(\s*)[-*]\s+(.*)$")
_HEAD_RE = re.compile(r"^(#{1,4})\s+(.*)$")


def _use_color(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return bool(hasattr(stream, "isatty") and stream.isatty())


def _style_inline(text: str, color: bool) -> str:
    text = _LINK_RE.sub(lambda m: f"{m.group(1)}" if m.group(2).startswith("file://") else f"{m.group(1)} ({m.group(2)})", text)
    if not color:
        return text
    text = _CODE_RE.sub(lambda m: f"\033[38;5;117m{m.group(1)}\033[0m", text)
    text = _BOLD_RE.sub(lambda m: f"\033[1m{m.group(1)}\033[0m", text)
    return text


def render_markdown(text: str, *, color: bool | None = None, stream: TextIO | None = None) -> str:
    """Render agent Markdown cleanly for terminal reading (plain text automatically when piped)."""
    target = sys.stdout if stream is None else stream
    use_c = _use_color(target) if color is None else color
    text = sanitize_terminal_text(text)
    out: list[str] = []
    in_fence = False
    fence_lang = ""

    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            if not in_fence:
                in_fence = True
                fence_lang = stripped[3:].strip()
                if use_c:
                    label = f" {fence_lang} " if fence_lang else ""
                    out.append(f"\033[2m┌──{label}" + "─" * max(4, 48 - len(label)) + "\033[0m")
                else:
                    out.append(raw)
            else:
                in_fence = False
                fence_lang = ""
                out.append("\033[2m└" + "─" * 51 + "\033[0m" if use_c else raw)
            continue

        if in_fence:
            out.append(f"\033[2m│\033[0m \033[38;5;252m{raw}\033[0m" if use_c else raw)
            continue

        hm = _HEAD_RE.match(raw)
        if hm:
            hashes, title = hm.group(1), hm.group(2).strip()
            low = title.lower()
            if use_c:
                if "must fix" in low:
                    accent = "\033[1;31m"
                elif "should fix" in low:
                    accent = "\033[1;33m"
                elif "nice to have" in low:
                    accent = "\033[1;36m"
                elif len(hashes) <= 2:
                    accent = "\033[1;97m"
                else:
                    accent = "\033[1;34m"
                out.append(f"\n{accent}▌ {title}\033[0m")
            else:
                out.append(f"\n{title}")
            continue

        if raw.startswith("Verdict:") and use_c:
            tone = "\033[1;32m" if "ship" in raw.lower() else "\033[1;33m"
            out.append(f"\n{tone}● {raw}\033[0m")
            continue

        if (raw.startswith("Lean:") or raw.startswith("Not checked:")) and use_c:
            out.append(f"\033[2m  {raw}\033[0m")
            continue

        nm = _NUM_RE.match(raw)
        if nm:
            indent, num, body = nm.group(1), nm.group(2), nm.group(3)
            bullet = f"\033[1;37m{num}.\033[0m" if use_c else f"{num}."
            out.append(f"\n{indent}{bullet} {_style_inline(body, use_c)}")
            continue

        bm = _BUL_RE.match(raw)
        if bm:
            indent, body = bm.group(1), bm.group(2)
            dot = "\033[2m•\033[0m" if use_c else "•"
            out.append(f"{indent}  {dot} {_style_inline(body, use_c)}")
            continue

        out.append(_style_inline(raw, use_c))

    return "\n".join(out).lstrip("\n") + "\n"


def format_event_line(
    glyph: str,
    label: str,
    detail: str,
    *,
    tone: str = "cyan",
    plain_fallback: str | None = None,
    stream: TextIO | None = None,
) -> str:
    """Format a compact status/event line for worker panes and watch feeds."""
    target = sys.stdout if stream is None else stream
    use_c = _use_color(target)
    clean_label = sanitize_terminal_text(label)
    clean_detail = sanitize_terminal_text(detail)
    if not use_c:
        return sanitize_terminal_text(plain_fallback) if plain_fallback is not None else f"{clean_label}: {clean_detail}"
    color_code = {
        "cyan": "\033[1;36m",
        "green": "\033[1;32m",
        "yellow": "\033[1;33m",
        "red": "\033[1;31m",
        "dim": "\033[2m",
    }.get(tone, "\033[1;36m")
    return f"{color_code}{glyph} {clean_label}\033[0m  \033[2m{clean_detail}\033[0m"


def print_agent_output(text: str, *, header: str | None = None, stream: TextIO | None = None) -> None:
    """Print formatted agent response with an optional subtle header rule."""
    target = sys.stdout if stream is None else stream
    use_c = _use_color(target)
    if header and use_c:
        clean_header = sanitize_terminal_text(header)
        target.write(f"\n\033[1;36m◆ {clean_header}\033[0m\n\033[2m" + "─" * 60 + "\033[0m\n")
    target.write(render_markdown(text, color=use_c, stream=target))
    target.flush()


@contextmanager
def thinking_spinner(label: str, *, stream: TextIO | None = None) -> Iterator[None]:
    """Show a subtle animated spinner on stderr while an agent turn runs in a TTY."""
    target = sys.stderr if stream is None else stream
    if not _use_color(target):
        yield
        return
    clean_label = sanitize_terminal_text(label)
    frames = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
    stop = threading.Event()
    start = time.monotonic()

    def _spin() -> None:
        idx = 0
        while not stop.wait(0.1):
            elapsed = int(time.monotonic() - start)
            target.write(f"\r\033[36m{frames[idx % len(frames)]}\033[0m \033[2m{clean_label} ({elapsed}s)…\033[0m")
            target.flush()
            idx += 1

    thread = threading.Thread(target=_spin, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=0.5)
        target.write("\r\033[K")
        target.flush()
