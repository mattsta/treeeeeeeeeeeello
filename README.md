# treeeeeeeeeeeello

A private, local copy of your Trello account that you can search, analyse and
rearrange, without ever changing Trello.

It mirrors everything your account can see into one SQLite file: boards (closed ones
too), lists, cards, checklists, comments, custom fields, attachments and the full
action history. On top of that it gives you a fast web UI, a complete command line, and
tools Trello doesn't have.

- **Read-only towards Trello.** It only ever sends GET requests, so a read-only token
  is enough. Your edits stay in a local layer that you can undo.
- **Yours.** The data, the search models and the optional chat model all run on your
  machine.
- **Nothing is forgotten.** Every version of every object is kept, with what changed
  and when.
- **Quick to refresh.** An unchanged board costs no request of its own; a changed one
  about three, whatever its size.

![A board with a card open beside it](docs/images/board.webp)

**[Take the tour in pictures →](docs/TOUR.md)**

## What Trello doesn't have

**Topics nobody had to file.** It reads every card and finds the subjects running through
them, across lists and boards. Save them as a board, then rename, merge and split them.

![The cluster explorer: topics, a map of all cards, and the cards of one topic](docs/images/explorer.webp)

**Search by meaning.** "What do we do if the sun gets angry" finds the solar storm plan.
Several small models on your machine answer side by side.

![Search results from three models side by side](docs/images/search.webp)

**Boards that build themselves.** From rules, or from categories you describe in plain
words. Drag a card to correct it and it stays there.

![Cards sorted into categories by a chat model, two pinned by hand](docs/images/categories.webp)

## What you can do with it

|                                             | In the browser         | In the terminal               | Guide                                                   |
| ------------------------------------------- | ---------------------- | ----------------------------- | ------------------------------------------------------- |
| Browse and edit boards, live with others    | `/`                    | `cards`, `local …`            | [USING](docs/USING.md)                                  |
| Search by text, reference or meaning        | `/search`              | `search`, `search --semantic` | [USING](docs/USING.md)                                  |
| See what is active, stuck or overdue        | `/report`              | `report`                      | [USING](docs/USING.md)                                  |
| Change many cards at once, with undo        | any card list          | `local bulk`, `local undo`    | [USING](docs/USING.md#changing-cards)                   |
| See every version of anything               | `/changes`, `/history` | `changes`, `history --diff`   | [USING](docs/USING.md#history-what-changed-and-when)    |
| Bring in CSV, Markdown, GitHub issues       | `/sources`             | `interchange import`          | [USING](docs/USING.md#boards-from-other-systems)        |
| Build boards from rules, and pin exceptions | `/synthetic`           | `synth …`                     | [BOARDS](docs/BOARDS.md)                                |
| Find topics across all your cards           | `/explore`             | `cluster map`                 | [MODELS](docs/MODELS.md#the-cluster-explorer)           |
| Sort cards into your own categories         | a synthetic board      | `synth build`                 | [MODELS](docs/MODELS.md#categorizing-with-a-chat-model) |
| Keep it synced, backed up and healthy       | `/ops`, `/backups`     | `ops`, `backups`, `doctor`    | [OPERATIONS](docs/OPERATIONS.md)                        |

## Try it without a Trello account

You need [uv](https://docs.astral.sh/uv/), which also fetches the right Python (3.14 or
newer). It is tested on macOS and Linux.

```sh
uv sync
uv run treeeeeeeeeeeello demo
uv run treeeeeeeeeeeello --data-dir data/demo serve
```

Then open http://127.0.0.1:8421. You are now running a small colony on the Moon: 522 cards
about leaking airlocks, green water tanks, a festival and a cat. It has its own folder,
`data/demo`; delete that when you are done. Search by meaning and topics also need
[a local model](docs/MODELS.md#local-embeddings).

## Setup

1. **Get an API key** from your [Power-Up admin page](https://trello.com/power-ups/admin)
   and put it in a file named `.env` (gitignored):

   ```
   API_KEY=<the 32-character key>
   ```

2. **Get a read-only token.** Open the link this prints, approve, and add the token to
   `.env` as `TRELLO_TOKEN=<it starts with ATTA>`. The Power-Up's "Secret" is not a token.

   ```sh
   uv run treeeeeeeeeeeello auth-url
   uv run treeeeeeeeeeeello whoami       # checks both
   ```

3. **List your workspaces.** The configuration file is yours and gitignored. Everything
   it can hold is in [CONFIGURATION](docs/CONFIGURATION.md).

   ```sh
   cp workspaces.config.example.toml workspaces.config.toml
   uv run treeeeeeeeeeeello workspaces   # the names to put in it
   ```

4. **Fetch everything, and look at it.**

   ```sh
   uv run treeeeeeeeeeeello fetch-all
   uv run treeeeeeeeeeeello account      # every board on Trello, and whether it is here
   uv run treeeeeeeeeeeello serve
   ```

From then on, `fetch-all` or **Sync now** brings only what changed. To have the running
server sync and back up by itself, turn on
[`[schedule]`](docs/OPERATIONS.md#backups-and-the-schedule).

## A few things to try

```sh
uv run treeeeeeeeeeeello report                                   # what is alive, what is stuck
uv run treeeeeeeeeeeello cards --status overdue
uv run treeeeeeeeeeeello search "invoice"
uv run treeeeeeeeeeeello local bulk archive --board "Kitchen Redo" --list Done --dry-run
uv run treeeeeeeeeeeello changes --limit 20
uv run treeeeeeeeeeeello sql "SELECT list, count(*) FROM card_overview GROUP BY list"
```

Add `--json` to any reading command to pipe it into `jq` or a script, and `--help` to
anything for its options. In the browser, `?` lists the keyboard shortcuts of a page.

## Privacy

- The web server listens on your machine only and has no login. Read
  [this](docs/OPERATIONS.md#the-web-server-and-other-processes) before exposing it.
- `data/`, `.env` and your configuration are gitignored. Backups and exports contain
  your cards, including those on boards other people shared with you.
- Three things use the internet: syncing, downloading models, and pressing **Run** on a
  `.tsx` attachment, which loads its imports from public CDNs in a sandboxed frame.

## Documentation

|                                        |                                                             |
| -------------------------------------- | ----------------------------------------------------------- |
| [TOUR](docs/TOUR.md)                   | every feature in pictures                                   |
| [USING](docs/USING.md)                 | finding, reading and changing cards; history; other sources |
| [BOARDS](docs/BOARDS.md)               | synthetic boards, pins, snapshots, plugins                  |
| [MODELS](docs/MODELS.md)               | search by meaning, topics, evaluation, categories           |
| [OPERATIONS](docs/OPERATIONS.md)       | syncing, health, backups, disk space, troubleshooting       |
| [CONFIGURATION](docs/CONFIGURATION.md) | every setting and environment variable                      |
| [REFERENCE](docs/REFERENCE.md)         | every command and web address (generated)                   |
| [ARCHITECTURE](docs/ARCHITECTURE.md)   | how it works inside, and why                                |
| [LIVE](docs/LIVE.md)                   | the live-board protocol                                     |
| [INTERCHANGE](docs/INTERCHANGE.md)     | the TIX format, and writing an adapter                      |
| [DEVELOPMENT](docs/DEVELOPMENT.md)     | working on the code: layout, tests, adding things           |

---

An independent project, not affiliated with or endorsed by Atlassian or Trello. Trello is
a trademark of Atlassian. The browser libraries included here keep their own licences, in
[`web/static/vendor`](src/treeeeeeeeeeeello/web/static/vendor).
