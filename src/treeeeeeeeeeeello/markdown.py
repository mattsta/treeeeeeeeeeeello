"""Markdown → HTML for card descriptions, comments, and attachments.

CommonMark plus tables, strikethrough, task lists, and autolinks. Raw HTML in
the source is escaped (html=False), so rendered output is safe to inline.
"""

from __future__ import annotations

import re
from functools import cache

from markdown_it import MarkdownIt
from mdit_py_plugins.tasklists import tasklists_plugin


@cache
def _parser() -> MarkdownIt:
    md = (
        MarkdownIt("commonmark", {"html": False, "linkify": True, "typographer": False})
        .enable(["table", "strikethrough", "linkify"])
        .use(tasklists_plugin)
    )
    def link_open(renderer, tokens, idx, options, env):  # external links open in a new tab
        tokens[idx].attrSet("target", "_blank")
        tokens[idx].attrSet("rel", "noopener noreferrer")
        return renderer.renderToken(tokens, idx, options, env)

    md.add_render_rule("link_open", link_open)
    return md


# Trello's editor stores markdown typed or pasted as plain text with every
# markdown character backslash-escaped ("\## Title", "\*\*bold\*\*",
# "wal\_level"), which would render literally. For Trello-sourced text we drop
# a backslash before ASCII punctuation, restoring the markdown the author wrote.
_TRELLO_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")


def unescape_trello(text: str) -> str:
    return _TRELLO_ESCAPE.sub(r"\1", text)


def render(text: str | None, trello: bool = False) -> str:
    """Render markdown. `trello=True` first undoes Trello editor escaping."""
    source = text or ""
    return _parser().render(unescape_trello(source) if trello else source)
