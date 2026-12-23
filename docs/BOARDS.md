# Synthetic boards and plugins

Boards made by rules over your real cards, and the plugins those rules use.
Nothing here changes a real board.

- [Plugins](#plugins)
- [Synthetic boards](#synthetic-boards)
- [Grouping](#grouping)
- [Your own plugin](#your-own-plugin)

## Plugins

Plugins analyze your cards without changing them. Every run is recorded with
its parameters and the exact data snapshot it saw.

```sh
uv run treeeeeeeeeeeello plugins list
uv run treeeeeeeeeeeello plugins run stale -p days=365 --board "Reading List"
uv run treeeeeeeeeeeello plugins run priority.v1 -p 'weights={due=3, activity=1}'
uv run treeeeeeeeeeeello plugins runs                 # provenance of every run
```

On the web, **Runs → Plugins** (`/plugins`) lists every plugin with its
parameters and runs one over the boards you choose, as a background job that
ends on the page of the recorded run.

## Synthetic boards

A **synthetic workspace** is a board defined by rules, like a live mailbox
filter:

- selectors choose the cards,
- a scorer ranks them,
- a layout groups them into lists.

Building it records which rule placed each card and why, and never touches
your real boards. Four starter workspaces are created the first time the web
UI starts: _Priority · all boards_, _Due & in progress_, _With attachments_,
and _Stale · 1 year+_. They appear at the top of the home page, next to
**+ New synthetic workspace**, which opens a TOML editor that shows
validation errors inline.

A synthetic board is built when you open it, and rebuilt only if its rules or
your boards changed since the last build. In read-only mode it shows the last
build and marks it stale.

**Pinning.** If the rules put a card in the wrong column, drag it to the right
one. The card is pinned there: the pin shows on the card, survives every
rebuild, and never changes your real boards. × on the pin (or dragging the card
back) returns it to where the rules put it. Boards grouped by category also show
their empty categories, so you can drag cards into them. Snapshot boards don't
use pins; you curate their topics directly.

```sh
uv run treeeeeeeeeeeello synth pin "Infra triage" aB3dE5gH "Doing"   # leave the column out to unpin
uv run treeeeeeeeeeeello synth pins "Infra triage"     # every pin: what the rules chose, who, when
uv run treeeeeeeeeeeello synth unpin "Infra triage" --all
```

**All pins** on a board lists them too, including pins the board can't show
because the rules no longer select the card.

```sh
uv run treeeeeeeeeeeello synth example > triage.toml   # annotated template
uv run treeeeeeeeeeeello synth define "Infra triage" -f triage.toml
uv run treeeeeeeeeeeello synth build "Infra triage"
uv run treeeeeeeeeeeello synth show "Infra triage"
uv run treeeeeeeeeeeello synth edit "Infra triage"     # $EDITOR; checked before it is saved
uv run treeeeeeeeeeeello synth history "Infra triage"  # every version, in words
uv run treeeeeeeeeeeello synth diff "Infra triage"     # what the last change did (or: diff NAME OLD NEW)
uv run treeeeeeeeeeeello synth restore "Infra triage" 12
uv run treeeeeeeeeeeello synth retire "Infra triage"   # unretire brings it back
```

Every save is a new version, and none is ever deleted: **Versions** on a board
shows them with their differences. A **retired** board is hidden from the lists
and no longer built, with everything kept; `/synthetic` and `synth list
--retired` still show it. Retiring is itself a version (`retired = true`).

Snapshot boards are curated by dragging on the web, or with:

```sh
uv run treeeeeeeeeeeello synth topic list "My topics"
uv run treeeeeeeeeeeello synth topic rename "My topics" "servers" "infrastructure"
uv run treeeeeeeeeeeello synth topic merge "My topics" "backups" "infrastructure"
uv run treeeeeeeeeeeello synth topic split "My topics" "monitoring" aB3dE5gH cD4eF6gH
uv run treeeeeeeeeeeello synth topic move "My topics" aB3dE5gH "infrastructure"
uv run treeeeeeeeeeeello synth compare "My topics"     # stored vectors only; --embed computes missing ones
```

## Grouping

`[layout] group_by` decides the columns:

| `group_by`   | Columns                                                                                          |
| ------------ | ------------------------------------------------------------------------------------------------ |
| `list`       | the cards' real lists                                                                            |
| `board`      | the cards' real boards                                                                           |
| `label`      | their first label                                                                                |
| `score_band` | high, medium and low thirds of a `[score]`                                                       |
| `category`   | your own categories, chosen by a chat model ([MODELS](MODELS.md#categorizing-with-a-chat-model)) |
| `cluster`    | topics found in the cards' text (below)                                                          |
| `fixed`      | recorded groups, as in explorer snapshots                                                        |
| `none`       | a single column                                                                                  |

`cluster` groups cards by topic from their embeddings (by default
`U-mean/md512c`: sub-document vectors that carry the card's own title but not
its board or list, so clusters are topics rather than boards),
using UMAP then HDBSCAN, with names from
c-TF-IDF. The defaults were chosen by [measurement](MODELS.md#the-cluster-explorer). Its
options:

- `min_cluster_size` (15): the smallest group worth calling a topic.
- `min_samples` (1): lower leaves fewer cards unclustered; 0 means the library
  default (= `min_cluster_size`), which leaves most cards unclustered on this
  data.
- `cluster_selection`: `eom` (the default) or `leaf` (many small topics, more
  cards unclustered).
- `cluster_reducer` (`umap` or `pca`), `cluster_dims` (16; 0 = full space) and
  `cluster_epsilon`.
- `profile`: the embedding model to cluster with (default: `[embedding] default`).

`group_by = "fixed"` places cards into recorded `[[layout.groups]]` (`name`,
`cards`), in the recorded order. New cards go to "(new since snapshot)".
Explorer snapshots use it, with a `[snapshot]` table recording how they were
made. Board names cannot contain "/".

- `cluster_method = "kmeans"` with `clusters = k` forces every card into a topic.
- `reassign_outliers = 0.6` (opt-in) moves an unclustered card into its nearest
  topic when their cosine similarity reaches the threshold. The card's reason
  records its similarity.

`template` (`U-mean`, `U-head`, or `T0`…`T5`) chooses the card vectors that get clustered.

To try settings before making a board, use the explorer: [MODELS](MODELS.md#the-cluster-explorer).

## Your own plugin

Built-in plugins: `text`, `label`, `has`, and `stale` (selectors), `similar`
(embedding scorer), and `priority.v1`
(scorer: due pressure, recency, checklist progress, discussion). Other
packages can add plugins through the `treeeeeeeeeeeello.plugins` entry-point
group.

A plugin is a small object with a name, a version, a kind, and a `run` that turns
cards into results. This one selects cards whose title is a question:

```python
from dataclasses import dataclass

from treeeeeeeeeeeello.plugins.base import PluginContext, Result


@dataclass
class Questions:
    name: str = "questions"
    version: str = "1"
    kind: str = "selector"  # selector | scorer | classifier
    description: str = "Cards whose title is a question."

    def params_schema(self) -> dict:
        return {"properties": {"mark": {"type": "string", "default": "?"}}}

    def run(self, ctx: PluginContext, params: dict) -> list[Result]:
        return [
            Result(card["id"], 1.0, "its title is a question")
            for card in ctx.cards
            if card["name"].rstrip().endswith(params["mark"])
        ]
```

Register it in your package's `pyproject.toml`, and it appears in `plugins list`,
on `/plugins`, and in synthetic boards:

```toml
[project.entry-points."treeeeeeeeeeeello.plugins"]
questions = "my_package:Questions"
```

Good habits: give every result a reason a person can read, since it is shown on the
card; raise the version when results would change; never write to the store, because the
runner records the run and its results for you.
