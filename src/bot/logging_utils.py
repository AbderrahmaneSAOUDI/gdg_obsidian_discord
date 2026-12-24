"""Colored terminal logging formatter and configuration for the GDG Discord bot."""

from __future__ import annotations

import logging
import os
import re
import sys

RESET = "\x1b[0m"
DIM_GRAY = "\x1b[90m"
DIM_BLUE = "\x1b[34m"
BRIGHT_CYAN = "\x1b[96m"
BRIGHT_GREEN = "\x1b[92m"
BRIGHT_YELLOW = "\x1b[93m"
BRIGHT_RED = "\x1b[91m"
BRIGHT_MAGENTA = "\x1b[95m"
BRIGHT_BLUE = "\x1b[94m"
BOLD_YELLOW = "\x1b[1;33m"
BOLD_RED = "\x1b[1;31m"
BOLD_MAGENTA = "\x1b[1;35m"

LEVEL_COLORS = {
    logging.DEBUG: "\x1b[36m",
    logging.INFO: BRIGHT_CYAN,
    logging.WARNING: BOLD_YELLOW,
    logging.ERROR: BOLD_RED,
    logging.CRITICAL: BOLD_MAGENTA,
}

TAG_COLORS = {
    "[MESSAGE]": BRIGHT_GREEN,
    "[EDIT]": BRIGHT_YELLOW,
    "[DELETE]": BRIGHT_RED,
    "[BULK DELETE]": BOLD_RED,
    "[JOIN]": BRIGHT_GREEN,
    "[LEAVE]": BRIGHT_RED,
    "[MEMBER]": BRIGHT_CYAN,
    "[BAN]": BOLD_MAGENTA,
    "[UNBAN]": BRIGHT_MAGENTA,
    "[CHANNEL]": BRIGHT_BLUE,
    "[ROLE]": BRIGHT_MAGENTA,
    "[THREAD]": BRIGHT_BLUE,
    "[VOICE]": BRIGHT_CYAN,
    "[INTERACTION]": BRIGHT_YELLOW,
    "[SCAN]": BRIGHT_CYAN,
    "[CLEAR]": BRIGHT_MAGENTA,
    "[EXPORT]": BRIGHT_GREEN,
}


def should_use_color(stream: object | None = None) -> bool:
    """Return True when ANSI colors should be emitted for the target stream."""
    if os.getenv("NO_COLOR"):
        return False
    force = os.getenv("FORCE_COLOR", "").strip().lower()
    if force and force not in {"0", "false", "no"}:
        return True
    target = stream if stream is not None else sys.stderr
    isatty = getattr(target, "isatty", None)
    return bool(isatty and isatty())


_PARENS_RE = re.compile(r"\((?!s\))[^()]+\)")


def _colorize_parens(text: str) -> str:
    return _PARENS_RE.sub(lambda m: f"{BRIGHT_GREEN}{m.group(0)}{RESET}", text)


def colorize_tag(message: str) -> str:
    """Color a leading [TAG] prefix and parenthesized metadata segments."""
    for tag, color in TAG_COLORS.items():
        if message.startswith(tag):
            return f"{color}{tag}{RESET}{_colorize_parens(message[len(tag) :])}"
    return _colorize_parens(message)


class ColorFormatter(logging.Formatter):
    """Readable ANSI-colored formatter preserving full tracebacks on errors."""

    def __init__(self, *, use_color: bool = True) -> None:
        super().__init__(datefmt="%Y-%m-%d %H:%M:%S")
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record, self.datefmt)
        message = record.getMessage()
        level = record.levelname

        if self.use_color:
            level_color = LEVEL_COLORS.get(record.levelno, "")
            colored_msg = colorize_tag(message)
            line = (
                f"{DIM_GRAY}{timestamp}{RESET} "
                f"{level_color}{level:<8}{RESET} "
                f"{DIM_BLUE}{record.name}{RESET}: {colored_msg}"
            )
        else:
            line = f"{timestamp} {level:<8} {record.name}: {message}"

        if record.exc_info:
            if not record.exc_text:
                record.exc_text = self.formatException(record.exc_info)
            if record.exc_text:
                line = f"{line}\n{record.exc_text}"
        if record.stack_info:
            line = f"{line}\n{self.formatStack(record.stack_info)}"
        return line


def configure_logging(level: int = logging.INFO) -> None:
    """Configure root logging with colored terminal output when supported."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ColorFormatter(use_color=should_use_color(handler.stream)))
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    root.addHandler(handler)
