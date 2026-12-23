"""GitHub issues: the JSON of `gh issue list --json …` or of the REST API
(/repos/OWNER/REPO/issues), one repository per file.

    gh issue list -R acme/web --state all --limit 1000 \\
      --json number,title,body,state,labels,assignees,author,createdAt,updatedAt,closedAt,url,comments,milestone \\
      > issues.json

One board per repository. Lists are the issue state (Open, Closed) unless
-o lists=label:<prefix> takes them from labels such as "status: in progress"
(issues without one go to the first list). Comments are included when present
(gh's `comments`; the REST list only has a count, kept under x). Pull requests
in a REST dump are skipped.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, ClassVar

from . import Adapter, AdapterError, palette_color, slugify


class GitHubIssues(Adapter):
    name = "github"
    system = "github"
    description = "GitHub issues JSON (gh issue list --json … or the REST API), one repository per file"
    input_help = "a .json file of issues"
    options: ClassVar[dict[str, str]] = {
        "key": "source key (default: gh)",
        "repo": "owner/name (default: read from the issue URLs)",
        "lists": "state (default) or label:<prefix>, e.g. label:status:",
    }

    def convert(self, path: Path, options: dict[str, str]) -> dict[str, Any]:
        self.check_options(options, self.options)
        issues = json.loads(path.read_text())
        if isinstance(issues, dict) and "items" in issues:  # a search API result
            issues = issues["items"]
        if not isinstance(issues, list):
            raise AdapterError("expected a JSON array of issues")
        issues = [i for i in issues if "pull_request" not in i]
        repo = options.get("repo") or self._repo(issues)
        mode = options.get("lists", "state")
        prefix = mode.split(":", 1)[1] if mode.startswith("label:") else None
        if mode != "state" and prefix is None:
            raise AdapterError("lists must be 'state' or 'label:<prefix>'")

        people: dict[str, dict[str, Any]] = {}
        labels: dict[str, dict[str, Any]] = {}
        lists: dict[str, dict[str, Any]] = (
            {}
            if prefix is not None
            else {
                "open": {"id": "open", "name": "Open"},
                "closed": {"id": "closed", "name": "Closed"},
            }
        )
        milestones = False
        cards, events = [], []

        def person(p: dict[str, Any] | None) -> str | None:
            login = (p or {}).get("login")
            if login:
                people.setdefault(
                    login,
                    {
                        "id": login,
                        "handle": login,
                        "name": (p or {}).get("name") or login,
                    },
                )
            return login

        for issue in sorted(issues, key=lambda i: i["number"]):
            number = issue["number"]
            cid = f"{repo}#{number}"
            state = str(issue.get("state", "open")).lower()
            names = [lab["name"] for lab in issue.get("labels") or []]
            for lab in issue.get("labels") or []:
                if prefix is not None and lab["name"].lower().startswith(
                    prefix.lower()
                ):
                    continue
                labels.setdefault(
                    slugify(lab["name"]),
                    {
                        "id": slugify(lab["name"]),
                        "name": lab["name"],
                        "color": palette_color(lab.get("color")),
                    },
                )
            if prefix is not None:
                status = next(
                    (
                        n[len(prefix) :].strip()
                        for n in names
                        if n.lower().startswith(prefix.lower())
                    ),
                    None,
                )
                status = status or ("Closed" if state == "closed" else "Open")
                list_id = slugify(status)
                lists.setdefault(list_id, {"id": list_id, "name": status})
            else:
                list_id = "closed" if state == "closed" else "open"
            created = issue.get("createdAt") or issue.get("created_at")
            updated = issue.get("updatedAt") or issue.get("updated_at")
            author = person(issue.get("author") or issue.get("user"))
            card: dict[str, Any] = {
                "id": cid,
                "ref": f"{repo.split('/')[-1]}#{number}",
                "name": issue["title"],
                "list": list_id,
                "description": issue.get("body") or None,
                "created_at": created,
                "updated_at": updated,
                "url": issue.get("url")
                if "github.com" in str(issue.get("url", ""))
                else issue.get("html_url"),
                "labels": [slugify(n) for n in names if slugify(n) in labels],
                "people": [
                    p for p in (person(a) for a in issue.get("assignees") or []) if p
                ],
            }
            milestone = (issue.get("milestone") or {}).get("title")
            if milestone:
                milestones = True
                card["fields"] = {"milestone": milestone}
            comments = issue.get("comments")
            if isinstance(comments, list):
                card["comments"] = [
                    {
                        "id": str(c.get("id") or n),
                        "text": c.get("body") or "",
                        "at": c.get("createdAt") or c.get("created_at"),
                        **(
                            {"author": a}
                            if (a := person(c.get("author") or c.get("user")))
                            else {}
                        ),
                    }
                    for n, c in enumerate(comments, start=1)
                ]
            elif isinstance(comments, int):
                card["x"] = {"comment_count": comments}
            cards.append({k: v for k, v in card.items() if v not in (None, [], {})})
            if created:
                events.append(
                    {
                        "id": f"{number}-created",
                        "type": "created",
                        "at": created,
                        "card": cid,
                        **({"person": author} if author else {}),
                    }
                )
            closed_at = issue.get("closedAt") or issue.get("closed_at")
            if closed_at and state == "closed":
                events.append(
                    {
                        "id": f"{number}-closed",
                        "type": "moved",
                        "at": closed_at,
                        "card": cid,
                        "list": list_id,
                        **({"from_list": "open"} if prefix is None else {}),
                    }
                )
        owner = repo.split("/")[0]
        board = {
            "id": repo,
            "name": repo,
            "workspace": owner,
            "url": f"https://github.com/{repo}",
            "lists": list(lists.values()) or [{"id": "open", "name": "Open"}],
            "labels": list(labels.values()),
            "cards": cards,
            "events": events,
            "people": sorted(people),
        }
        if milestones:
            board["fields"] = [{"id": "milestone", "name": "Milestone", "type": "text"}]
        if prefix is not None and not lists:
            board["lists"] = [{"id": "open", "name": "Open"}]
        return {
            "format": "tix/1",
            "source": self.source(
                options.get("key") or "gh",
                "github",
                f"{owner} on GitHub",
                f"https://github.com/{owner}",
            ),
            "complete": True,
            "people": list(people.values()),
            "workspaces": [
                {"id": owner, "name": owner, "url": f"https://github.com/{owner}"}
            ],
            "boards": [board],
        }

    @staticmethod
    def _repo(issues: list[dict[str, Any]]) -> str:
        for issue in issues:
            for key in ("url", "html_url", "repository_url"):
                m = re.search(
                    r"github\.com/(?:repos/)?([^/]+/[^/]+?)(?:/issues|/pull|$)",
                    str(issue.get(key, "")),
                )
                if m:
                    return m.group(1)
        raise AdapterError(
            "could not tell the repository from the issues; pass -o repo=owner/name"
        )
