"""Terminal escape hygiene for captured output.

A command's output reaches the model as text, never through a terminal.
What a person would not see — colour and cursor codes, progress lines
that overwrite themselves, control bytes — is noise that costs tokens
and can bury the one line that matters. The program itself is left
alone: it runs exactly as it would when piped, and only the captured
text is cleaned, before trimming and before the model reads it.
"""

from __future__ import annotations

import re

# ECMA-48 sequences, longest forms first: OSC (window title, hyperlinks;
# ended by BEL or ST, or by the next ESC the way a terminal does it),
# DCS/SOS/PM/APC up to ST, CSI (SGR colours, cursor moves, erases), a CSI
# the tail window cut off, then the short two- and three-byte escapes
# (save/restore cursor, charset, reset). A lone ESC goes too.
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b[PX^_][\s\S]*?\x1b\\"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\[?[0-?]*[ -/]*$"
    r"|\x1b[ -/]*[0-~]"
    r"|\x1b"
)
# Control bytes with no meaning in text; tab, newline and CR are handled
# separately (CR is the progress-bar overwrite).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_output(text: str) -> str:
    """Captured output without terminal codes, control bytes and overwritten text.

    A carriage return means "back to the start of the line": the text
    after the last one is what the line shows, as on a real terminal.
    `CRLF` stays a plain line break.
    """
    text = _ANSI_RE.sub("", text)
    text = _CONTROL_RE.sub("", text)
    if "\r" in text:
        text = "\n".join(
            line.rsplit("\r", 1)[-1] for line in text.replace("\r\n", "\n").split("\n")
        )
    return text
