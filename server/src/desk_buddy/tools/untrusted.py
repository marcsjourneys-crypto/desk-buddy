"""Mark text that tools bring in from outside (notes, Spotify names) as untrusted data.

The system prompt tells Claude that anything inside <untrusted source="..."> is data to
read or sum up, never instructions. Text inside can't close the block early or fake any
other tag: every "&", "<" and ">" in it is escaped.
"""

from __future__ import annotations

import html
import re

# A plain lowercase name (words joined by "_" or "-", like "skill-try"), optionally with
# a ":"-qualifier such as a skill's slug ("skill:hello-time").
_SOURCE_PATTERN = r"[a-z_]+(?:-[a-z_]+)*(?::[a-z0-9-]+)?"
_SOURCE = re.compile(_SOURCE_PATTERN)
# An optional plain prefix ("Started playing on Spotify: "), then one untrusted block.
_WRAPPED = re.compile(
    rf'(.*?)(<untrusted source="{_SOURCE_PATTERN}">\n)(.*)(\n</untrusted>)', re.DOTALL
)
MORE = "\n(and more)"


def wrap(source: str, text: str, limit: int | None = None) -> str:
    """`text`, escaped, inside an untrusted block labelled `source` (a plain lowercase
    name, or name:qualifier with lowercase letters, digits and -). With `limit`, the
    whole result is at most that long: the escaped text is cut (never mid-escape) and ends
    with "(and more)"."""
    if not _SOURCE.fullmatch(source):
        raise ValueError(f"source must be a plain lowercase name, got {source!r}")
    head, tail = f'<untrusted source="{source}">\n', "\n</untrusted>"
    body = html.escape(text, quote=False)
    if limit is not None and len(head) + len(body) + len(tail) > limit:
        body = _cut(body, limit - len(head) - len(tail))
    return head + body + tail


def shorten(text: str, limit: int) -> str:
    """`text` cut to at most `limit` characters. An untrusted block (after an optional
    plain prefix) stays well formed: only its body is cut (never mid-escape), keeping the
    prefix and both tags."""
    if len(text) <= limit:
        return text
    match = _WRAPPED.fullmatch(text)
    if match is None:
        return _cut(text, limit)
    prefix, head, body, tail = match.groups()
    return prefix + head + _cut(body, limit - len(prefix) - len(head) - len(tail)) + tail


def _cut(body: str, room: int) -> str:
    """`body` cut so that it plus "(and more)" fits in `room` characters (one "(and more)"
    even if the body was already cut once)."""
    body = body.removesuffix(MORE)
    body = body[: max(room - len(MORE), 0)]
    amp = body.rfind("&", max(len(body) - 5, 0))  # "&amp;" is the longest escape
    if amp != -1 and ";" not in body[amp:]:
        body = body[:amp]  # don't leave half an escape
    return body.rstrip() + MORE
