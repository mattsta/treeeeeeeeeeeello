"""Markdown → HTML for card descriptions, comments, and attachments.

CommonMark plus tables, strikethrough, task lists, autolinks, highlighted
fenced code, and TeX math. Raw HTML in the source is escaped (html=False), so
rendered output is safe to inline.

Math is emitted as `<span class="math inline">` / `<div class="math block">`
holding escaped TeX, typeset in the browser by KaTeX:
  * `\\( … \\)` and `\\[ … \\]` are always recognized (unambiguous).
  * `$ … $` and `$$ … $$` only with `dollars=True` (attachment files), because
    card text is full of currency ("$150k … $3k") that would parse as math.
"""

from __future__ import annotations

import re
from functools import cache

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.tasklists import tasklists_plugin

from . import highlight


def _bracket_inline(state: StateInline, silent: bool) -> bool:
    """\\( inline \\) and \\[ display \\] inside a line of text."""
    opener = state.src[state.pos : state.pos + 2]
    if opener not in ("\\(", "\\["):
        return False
    closer = "\\)" if opener == "\\(" else "\\]"
    end = state.src.find(closer, state.pos + 2)
    if end < 0 or end == state.pos + 2:
        return False
    if not silent:
        token = state.push(
            "math_inline" if opener == "\\(" else "math_inline_double", "math", 0
        )
        token.content = state.src[state.pos + 2 : end].strip()
        token.markup = opener
    state.pos = end + 2
    return True


def _bracket_block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """A \\[ … \\] display block starting a line, possibly spanning lines."""
    first = state.src[state.bMarks[start] + state.tShift[start] : state.eMarks[start]]
    if not first.startswith("\\["):
        return False
    body, line = first[2:], start
    while not body.rstrip().endswith("\\]"):
        line += 1
        if line >= end:
            return False
        body += (
            "\n"
            + state.src[state.bMarks[line] + state.tShift[line] : state.eMarks[line]]
        )
    if silent:
        return True
    token = state.push("math_block", "math", 0)
    token.block = True
    token.content = body.rstrip()[:-2].strip()
    token.markup = "\\["
    token.map = [start, line + 1]
    state.line = line + 1
    return True


@cache
def _parser(dollars: bool) -> MarkdownIt:
    def fenced(
        code: str, lang: str, _attrs: str
    ) -> str:  # ```lang blocks get highlighted
        return highlight.block(code, lang.strip() or None) if lang.strip() else ""

    md = (
        MarkdownIt(
            "commonmark",
            {"html": False, "linkify": True, "typographer": False, "highlight": fenced},
        )
        .enable(["table", "strikethrough", "linkify"])
        .use(tasklists_plugin)
        # Registers the math token renderers; with dollars=False its $ rules are disabled below.
        .use(
            dollarmath_plugin,
            allow_labels=False,
            allow_space=False,
            allow_digits=False,
            double_inline=True,
        )
    )
    if not dollars:
        md.disable(["math_inline", "math_block"])
    md.inline.ruler.before("escape", "math_bracket_inline", _bracket_inline)
    md.block.ruler.before(
        "fence",
        "math_bracket_block",
        _bracket_block,
        {"alt": ["paragraph", "reference", "blockquote", "list"]},
    )

    def link_open(
        renderer, tokens, idx, options, env
    ):  # external links open in a new tab
        tokens[idx].attrSet("target", "_blank")
        tokens[idx].attrSet("rel", "noopener noreferrer")
        return renderer.renderToken(tokens, idx, options, env)

    md.add_render_rule("link_open", link_open)
    return md


# Trello's editor stores markdown typed or pasted as plain text with every
# markdown character backslash-escaped ("\## Title", "\*\*bold\*\*",
# "wal\_level"), which would render literally. For Trello-sourced text we drop
# a backslash before ASCII punctuation, restoring the markdown the author wrote.
# Math delimiters \( \) \[ \] are kept so TeX survives.
_TRELLO_ESCAPE = re.compile(r"\\(?![()\[\]])([!-/:-@\[-`{-~])")


def plain(text: str) -> str:
    """Markdown as one would read it aloud, for short previews: links by their words,
    no emphasis marks, headings, bullets or fences."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)\s]*\)", r"\1", unescape_trello(text))
    text = re.sub(r"^\s*(#{1,6}|[-*+]|>|`{3}\w*)\s+", "", text, flags=re.MULTILINE)
    return re.sub(r"\*\*|__|`", "", text).strip()


def unescape_trello(text: str) -> str:
    return _TRELLO_ESCAPE.sub(r"\1", text)


def render(text: str | None, trello: bool = False, dollars: bool = False) -> str:
    """Render markdown. `trello=True` undoes Trello editor escaping first;
    `dollars=True` also treats $…$ / $$…$$ as math."""
    source = text or ""
    return _parser(dollars).render(unescape_trello(source) if trello else source)
