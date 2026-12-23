"""Credentials and discovery: auth-url, whoami, workspaces."""

from __future__ import annotations

from typing import Annotated

import typer

from ..client import TrelloClient, TrelloError, authorize_url
from ..config import ConfigError, load_api_key, load_credentials
from .common import (
    JsonOpt,
    client,
    console,
    emit,
    fail,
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


def register(app: typer.Typer) -> None:
    app.command("auth-url")(auth_url_cmd)
    app.command()(whoami)
    app.command()(workspaces)
