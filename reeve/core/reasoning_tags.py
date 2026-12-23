"""Display-text hygiene: strip reasoning and tool-call tag leakage.

Small open models frequently leak markup into their final answers:
closed and unterminated `<think>` reasoning blocks, orphan
`<tool_call>`/`<function name=…>` XML (Gemma-style), or a stray closing
tag with no opener. This markup is meaningful to the model but noise —
sometimes embarrassing noise — for the owner reading the answer. The
transcript keeps the raw text (the model needs it); only the display
text is cleaned.
"""

from __future__ import annotations

import re

# Closed blocks (greedy-safe: each stops at its own closing tag), then
# unterminated openers (everything to the end), then stray closers.
_CLOSED_BLOCKS = re.compile(
    r"<think>.*?</think>|<tool_call>.*?</tool_call>|<function\s[^>]*>.*?</function>",
    re.DOTALL,
)
_OPEN_TAIL = re.compile(
    r"<think>.*$|<tool_call>.*$|<function\s[^>]*>.*$",
    re.DOTALL,
)
_STRAY_CLOSERS = re.compile(r"</(think|tool_call|function)>")

_LEADING_BLANKS = re.compile(r"^\s+")


def strip_reasoning_tags(text: str) -> str:
    """Remove leaked reasoning/tool-call markup from display text."""
    if not text:
        return text
    cleaned = _CLOSED_BLOCKS.sub("", text)
    cleaned = _OPEN_TAIL.sub("", cleaned)
    cleaned = _STRAY_CLOSERS.sub("", cleaned)
    cleaned = _LEADING_BLANKS.sub("", cleaned)
    return cleaned.rstrip() or cleaned.strip()
