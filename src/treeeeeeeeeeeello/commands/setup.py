"""Credentials and discovery: auth-url, whoami, workspaces, account."""

from __future__ import annotations

from typing import Annotated

import typer

from .. import query
from ..client import TrelloClient, TrelloError, authorize_url
from ..config import ConfigError, load_api_key, load_credentials
from .common import (
    JsonOpt,
    client,
    console,
    emit,
    fail,
    open_readonly,
    state,
)


def auth_url_cmd(
    expiration: Annotated[
        str, typer.Option(help="1hour, 1day, 30days, or never.")
    ] = "never",
) -> None:
    """Print the URL that grants a read-only token for API_KEY."""
    try:
        console.print(
            authorize_url(load_api_key(state.env_file), expiration=expiration)
        )
    except ConfigError as exc:
        fail(str(exc))


def whoami(as_json: JsonOpt = False) -> None:
    """Verify credentials and show the member they belong to."""
    try:
        creds = load_credentials(state.env_file)
    except ConfigError as exc:
        fail(str(exc))
        return
    with TrelloClient(creds) as trello:
        try:
            me = trello.me()
        except TrelloError as exc:
            fail(f"{exc}\nCredentials used: {creds.redacted()}")
            return
    emit(
        {
            "id": me["id"],
            "username": me["username"],
            "full_name": me.get("fullName"),
            "workspaces": len(me.get("idOrganizations") or []),
            "token_from": creds.token_source,
        },
        as_json,
    )


def workspaces(as_json: JsonOpt = False) -> None:
    """List Trello workspaces this token can read (use `name` in your config)."""
    with client() as trello:
        orgs = trello.my_organizations()
    emit(
        [
            {
                "id": o["id"],
                "name": o["name"],
                "display_name": o.get("displayName"),
                "url": o.get("url"),
            }
            for o in orgs
        ],
        as_json,
        title="Workspaces",
    )


def account(as_json: JsonOpt = False) -> None:
    """Every board this token can see on Trello, and whether it is mirrored here."""
    with client() as trello:
        try:
            boards = trello.my_boards()
            names = {o["id"]: o["name"] for o in trello.my_organizations()}
        except TrelloError as exc:
            fail(str(exc))
            return
    here = {b["id"] for b in query.boards(open_readonly(), include_closed=True)}
    rows = [
        {
            "name": b["name"],
            "workspace": names.get(b["idOrganization"], "(a workspace you are not in)")
            if b.get("idOrganization")
            else "(no workspace)",
            "state": "closed" if b["closed"] else "open",
            "mirrored": b["id"] in here,
            "last activity": b.get("dateLastActivity"),
            "id": b["id"],
        }
        for b in sorted(boards, key=lambda b: (b["id"] in here, b["name"].lower()))
    ]
    emit(
        rows,
        as_json,
        title="Boards on Trello",
        columns=("name", "workspace", "state", "mirrored", "last activity"),
    )
    if not as_json:
        missing = sum(not r["mirrored"] for r in rows)
        console.print(f"{len(rows)} boards on Trello, {missing} not mirrored here")


def register(app: typer.Typer) -> None:
    app.command("account")(account)
    app.command("auth-url")(auth_url_cmd)
    app.command()(whoami)
    app.command()(workspaces)
