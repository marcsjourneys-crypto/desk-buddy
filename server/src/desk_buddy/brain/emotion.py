"""Emotion tags. Every reply starts with one, e.g. "[happy] Hi!"; it drives the eyes.

The tags are the expression library's usable names (read once per turn by the loop);
EMOTIONS, the seven built-ins, is the default and the fallback.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

EMOTIONS = ("neutral", "happy", "sad", "surprised", "sleepy", "thinking", "curious")
DEFAULT_EMOTION = "neutral"

MAX_NAME = 20  # an expression's name: 2 to 20 lowercase letters (expressions._NAME)
_NAME = re.compile(rf"[a-z]{{2,{MAX_NAME}}}")
# Any tag-shaped word at the reply's start, in any case: stripped even when it isn't a
# known name.
_ANY_LEAD = re.compile(rf"\[[A-Za-z]{{2,{MAX_NAME}}}\]")
# A reply's start that could still turn into a tag (known or not) as more text arrives.
_LEAD_PREFIX = re.compile(rf"\[[A-Za-z]{{0,{MAX_NAME}}}")


def _names(names: Sequence[str]) -> tuple[str, ...]:
    """The valid names, lowercased, once each, in order; the seven built-ins if none."""
    seen: dict[str, None] = {}
    for name in names:
        if isinstance(name, str) and _NAME.fullmatch(name.lower()):
            seen.setdefault(name.lower(), None)
    return tuple(seen) or EMOTIONS


class EmotionParser:
    """Splits a streamed reply into its emotion and the text to speak.

    `names` are the known tags (the library's usable expressions; the seven built-ins by
    default). The leading tag (after optional whitespace) sets `emotion` and is removed
    together with the whitespace after it; known tags match in any case. Any other
    tag-shaped word there (2 to 20 letters in brackets, any case, such as "[Angry]") is
    removed too and means DEFAULT_EMOTION; no tag means DEFAULT_EMOTION and the text
    passes through. Known tags later in the reply are removed so they are never spoken;
    other bracketed text such as "[1]" or "[angry]" is kept. Text that could still turn
    into a tag is held back until it is decided. The output does not depend on chunking.
    """

    def __init__(self, names: Sequence[str] = EMOTIONS) -> None:
        self.names = _names(names)
        self._tag = re.compile(
            r"\[(" + "|".join(re.escape(n) for n in self.names) + r")\]", re.IGNORECASE
        )
        self._hold = max(len(n) for n in self.names) + 2  # the longest known tag
        self.emotion: str | None = None  # None until the leading tag is decided
        self._buf = ""
        self._skip_space = False

    def feed(self, text: str) -> str:
        self._buf += text
        if self.emotion is None and not self._decide_lead(final=False):
            return ""
        return self._release(final=False)

    def flush(self) -> str:
        if self.emotion is None:
            self._decide_lead(final=True)
        return self._release(final=True)

    def _decide_lead(self, *, final: bool) -> bool:
        head = self._buf.lstrip()
        if not final:
            if not head:
                return False
            if _LEAD_PREFIX.fullmatch(head):
                return False  # could still become a tag
        match = self._tag.match(head)
        if match:
            self.emotion = match.group(1).lower()
            self._buf = head[match.end() :]
            self._skip_space = True
        elif unknown := _ANY_LEAD.match(head):
            self.emotion = DEFAULT_EMOTION  # a tag we don't know: never spoken
            self._buf = head[unknown.end() :]
            self._skip_space = True
        else:
            self.emotion = DEFAULT_EMOTION
            self._buf = head
        return True

    def _release(self, *, final: bool) -> str:
        if self._skip_space:
            self._buf = self._buf.lstrip()
            self._skip_space = not self._buf
        text, hold = self._buf, ""
        if not final:
            i = text.rfind("[")
            if i != -1 and "]" not in text[i:] and len(text) - i < self._hold:
                text, hold = text[:i], text[i:]
        self._buf = hold
        return self._tag.sub("", text)
