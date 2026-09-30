"""Live preview of .tsx/.jsx attachments ("artifact-style").

The runner page (`GET /a/{id}/run`) is loaded in an iframe with
`sandbox="allow-scripts"`, so it runs in an opaque origin: it cannot read the
app's DOM, cookies, or API, and its CSP forbids connecting back to this
server. Inside it:

1. Sucrase transpiles the source (TypeScript + JSX, automatic runtime).
2. Bare imports resolve through an import map: React/ReactDOM are pinned;
   any other package is rewritten to esm.sh with React marked external, so
   every library shares one React instance. Any npm package works.
3. Tailwind's browser runtime styles className-based components.
4. The default export (or first exported component) is mounted; transpile,
   import, and render errors are shown in the frame and posted to the parent.

Nothing here loads unless the user presses Run; after the first run the
browser's HTTP cache serves the CDN modules.
"""

from __future__ import annotations

import json

REACT_VERSION = "19.3.0"
SUCRASE_VERSION = "3.35.1"
TAILWIND_BROWSER_VERSION = "4.3.3"

ESM = "https://esm.sh"
JSDELIVR = "https://cdn.jsdelivr.net"

RUNNABLE_EXTS = {".tsx", ".jsx"}


def import_map() -> str:
    react = f"{ESM}/react@{REACT_VERSION}"
    dom = f"{ESM}/react-dom@{REACT_VERSION}"
    deps = f"?deps=react@{REACT_VERSION}"
    return json.dumps(
        {
            "imports": {
                "react": react,
                "react/": f"{react}/",
                "react-dom": f"{dom}{deps}",
                "react-dom/client": f"{dom}/client{deps}",
                "react-dom/": f"{dom}/",
            }
        }
    )


def module_cdn_prefix() -> str:
    """Where non-React bare imports are fetched from (React stays shared)."""
    return ESM


def external_query() -> str:
    return "?external=react,react-dom"


def sucrase_url() -> str:
    return f"{ESM}/sucrase@{SUCRASE_VERSION}"


def tailwind_url() -> str:
    return f"{JSDELIVR}/npm/@tailwindcss/browser@{TAILWIND_BROWSER_VERSION}"


def content_security_policy() -> str:
    """Only the two CDNs, inline runner code, and the transpiled blob module.
    No connect-src to this server: the frame can't read the store."""
    cdns = f"{ESM} {JSDELIVR}"
    return "; ".join(
        [
            "default-src 'none'",
            f"script-src 'unsafe-inline' {cdns} blob:",
            f"style-src 'unsafe-inline' {cdns}",
            "img-src https: data: blob:",
            "font-src https: data:",
            f"connect-src {cdns}",
            "base-uri 'none'",
            "form-action 'none'",
        ]
    )
