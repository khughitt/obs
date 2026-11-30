"""Reader places, refs, bounded raw-byte access and presentation helpers."""
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Iterator


@dataclass(frozen=True)
class Place:
    harness: str
    home: str
    profile: str | None
    store: str
    relpath: str
    path: Path


@dataclass(frozen=True)
class Line:
    number: int
    raw: bytes
    complete: bool
    digest: str | None = None


def ref(place: Place, line: int | None = None, block: int | None = None) -> str:
    """`<home>:<relpath>#L<line>[#<block>]`; `file:<relpath>` for an explicit file."""
    home = "file" if place.store == "explicit" else place.home
    if block is not None and line is None:
        raise ValueError("a block ref needs a line")
    out = f"{home}:{place.relpath}"
    if line is not None:
        out += f"#L{line}"
        if block is not None:
            out += f"#{block}"
    return out


def lines(path: Path, size: int) -> Iterator[Line]:
    """Every physical line in the first `size` bytes, blank ones included, read one line
    at a time. Only a last line without a newline (or cut by the bound) is incomplete."""
    remaining = size
    number = 0
    with path.open("rb") as handle:
        while remaining > 0:
            raw = handle.readline(remaining)
            if not raw:
                return
            remaining -= len(raw)
            number += 1
            yield Line(number, raw, raw.endswith(b"\n"))


def sha256(line: Line) -> str:
    return line.digest if line.digest is not None else hashlib.sha256(line.raw).hexdigest()


_ESCAPE = re.compile(
    r'\\u([dD][89abAB][0-9a-fA-F]{2})\\u([dD][c-fC-F][0-9a-fA-F]{2})'
    r'|\\(u[0-9a-fA-F]{4}|["\\/bfnrt])')
_SIMPLE = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def unescape_lenient(text: str) -> str:
    """Undo JSON string escapes where they are well formed and leave the rest as is."""
    def one(match: re.Match) -> str:
        if match.group(1):
            high, low = int(match.group(1), 16), int(match.group(2), 16)
            return chr(0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00))
        body = match.group(3)
        if body[0] != "u":
            return _SIMPLE[body]
        code = int(body[1:], 16)
        # An unpaired surrogate cannot be encoded: leave it as written.
        return match.group(0) if 0xD800 <= code <= 0xDFFF else chr(code)
    return _ESCAPE.sub(one, text)



@dataclass
class FileRead:
    place: Place
    records: list[dict]
    unparsed: list[dict]
    header: dict = field(default_factory=dict)
    links: list[dict] = field(default_factory=list)
    raw_of: dict[int, bytes] = field(default_factory=dict)
    path_facts: dict | None = None


_SURROGATE = re.compile("[\ud800-\udfff]")


def cut(text: str, limit: int) -> tuple[str, int, bool]:
    """`text` cut to at most `limit` UTF-8 bytes on a character boundary, the full byte
    length, and whether it was cut. A lone surrogate, which valid JSON can spell as a
    `\\ud800` escape (`json` joins only paired ones), has no UTF-8 form: each becomes one
    U+FFFD, in the text returned and in the length."""
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError:
        text = _SURROGATE.sub("\ufffd", text)
        encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text, len(encoded), False
    return encoded[:limit].decode("utf-8", errors="ignore"), len(encoded), True
