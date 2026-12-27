"""Shows text from a package, with everything that could mislead a reader escaped."""

import re
import unicodedata

# Characters that show as nothing, or as a space, but are not in a category that
# `visible` already escapes.
BLANK = {
    *(0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0),
    *(*range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0000, 0xE1000)),
    *(0x2065, *range(0xFFF0, 0xFFF9)),  # Not assigned, but defined to be invisible.
}
ESCAPED = {"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp", "Zs"}
ESCAPE = re.compile(r"<(?=U\+|0x)")


def decode(data: bytes) -> str:
    """Decode without losing anything: invalid bytes become lone surrogates."""
    return data.decode("utf-8", "surrogateescape")


def is_invalid(char: str) -> bool:
    """Tell whether `decode` made this from a byte that is not UTF-8."""
    return "\udc80" <= char <= "\udcff"


def visible(text: str) -> str:
    """Show control, invisible and undecodable characters as escapes.

    Text that already looks like an escape is escaped too, so that no two
    different texts look the same.
    """
    return harmless(ESCAPE.sub(_escape("<"), text))


def harmless(text: str) -> str:
    """Escape hidden characters only. For text that may already hold escapes."""
    return "".join(c if c in "\n\t " or not _is_hidden(c) else _escape(c) for c in text)


def visible_name(path: str) -> str:
    """Show a path on one line."""
    return visible(path).replace("\n", _escape("\n")).replace("\t", _escape("\t"))


def visible_text(data: bytes) -> str:
    return visible(decode(data))


def _is_hidden(char: str) -> bool:
    return unicodedata.category(char) in ESCAPED or ord(char) in BLANK


def _escape(char: str) -> str:
    code = ord(char)
    return f"<0x{code - 0xDC00:02X}>" if is_invalid(char) else f"<U+{code:04X}>"
