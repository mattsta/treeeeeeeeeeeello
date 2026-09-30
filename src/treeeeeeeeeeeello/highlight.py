"""Server-side syntax highlighting (Pygments), shared by the attachment viewer
and fenced code blocks in markdown."""

from __future__ import annotations

from functools import cache

from pygments import highlight as _highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name, guess_lexer_for_filename
from pygments.lexers.special import TextLexer
from pygments.util import ClassNotFound

MAX_HIGHLIGHT_CHARS = 500_000  # beyond this, plain text keeps the viewer responsive


def _lexer(filename: str | None = None, language: str | None = None, code: str = ""):
    try:
        if language:
            return get_lexer_by_name(language)
        if filename:
            return guess_lexer_for_filename(filename, code[:4096])
    except ClassNotFound:
        pass
    return TextLexer()


def code_lines(
    code: str, filename: str | None = None, language: str | None = None
) -> list[str]:
    """Highlighted HTML, one entry per source line (for line-numbered views)."""
    if len(code) > MAX_HIGHLIGHT_CHARS:
        from markupsafe import escape

        return [str(escape(line)) for line in code.split("\n")]
    html = _highlight(
        code, _lexer(filename, language, code), HtmlFormatter(nowrap=True)
    )
    return html.rstrip("\n").split("\n")


def block(code: str, language: str | None) -> str:
    """A highlighted <pre> block (markdown fenced code)."""
    lexer = _lexer(language=language, code=code) if language else TextLexer()
    return _highlight(code, lexer, HtmlFormatter(cssclass="hl", wrapcode=True))


@cache
def stylesheet() -> str:
    """Token CSS for light and dark themes, scoped to .hl / .code."""
    light = HtmlFormatter(style="default").get_style_defs([".hl", ".code"])
    dark = HtmlFormatter(style="github-dark").get_style_defs([".hl", ".code"])
    return f"{light}\n@media (prefers-color-scheme: dark) {{\n{dark}\n}}\n"
