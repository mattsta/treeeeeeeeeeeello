# A tour in pictures

Every picture here was taken on **Tranquility Commons**, a made-up colony of 41 people
and one cat on the Moon: 522 cards on three boards, the biggest with 30 lists. You can
walk through it yourself, no Trello account needed:

```sh
uv run treeeeeeeeeeeello demo
uv run treeeeeeeeeeeello --data-dir data/demo serve
```

The demo is always busy as of today: due dates, activity and history are laid out
around the moment you make it. It lives in its own folder and never touches your store.

- [Boards](#boards): [the card panel](#boards), [together, live](#together-live), [attachments](#attachments)
- [Finding things](#finding-things): [by meaning](#finding-things), [the report](#the-report), [many cards at once](#many-cards-at-once)
- [Topics nobody had to file](#topics-nobody-had-to-file): [the explorer](#topics-nobody-had-to-file), [make the topics yours](#make-the-topics-yours)
- [Boards that build themselves](#boards-that-build-themselves): [from rules](#boards-that-build-themselves), [from your own categories](#sorted-by-a-model-corrected-by-you)
- [Trust](#trust): [history](#trust), [measuring search](#which-search-is-best), [health](#health)
- [Other systems](#other-systems)

## Boards

![A board with a card open beside it: description, checklist and local changes](images/board.webp)

Lists and cards as you know them, with everything about a card in the panel beside the
board. Here someone renamed a card. The purple block shows what the source says and what
you say, side by side, and one button puts it back. Your edits stay on your machine;
Trello never hears of them.

The home page has your real boards by workspace, and above them the ones that build
themselves:

![The home page with synthetic workspaces above the real boards](images/home.webp)

More: [the web UI](USING.md#the-web-ui).

### Together, live

![Three people on one board, one of them dragging a card](images/live.webp)

Three people have this board open. Bo is dragging "Move the UV lamp to tank 3": you see
Bo's cursor, the card Bo picked up, and where it would land. The small **S** marks the
card Sana has open. While Sana edits a field, nobody else can overwrite it.

More: [the live protocol](LIVE.md).

### Attachments

![A markdown attachment with a table and a formula](images/attachment.webp)

Attachments open in place: markdown with tables and maths, highlighted code, images, PDFs.

![A React component from an attachment, running](images/live-component.webp)

A `.tsx` attachment can **run**. This one is a status dashboard attached to a card. It
runs in a sandboxed frame that can't reach the app or your data, and only when you press
the button.

## Finding things

![Search results from three models side by side](images/search.webp)

"What do we do if the sun gets angry" shares hardly a word with the cards it finds. Three
small models on your own machine each rank every card by meaning, and the green badge
marks the cards all three agree on. Exact words, card refs and file names work too.

More: [local embeddings](MODELS.md#local-embeddings), including how to get the models.

### The report

![The report: totals, activity by month, due dates, unchecked items](images/report.webp)

What is alive, what went quiet, what is late. Every number and every column of the chart
opens the cards behind it.

### Many cards at once

![Ten overdue cards, five of them selected](images/bulk.webp)

Select cards in any list like this one, then archive, move or annotate them in one step,
and undo it in one step.

More: [changing cards](USING.md#changing-cards).

## Topics nobody had to file

![The cluster explorer: topics, a map of all cards, and the cards of one topic](images/explorer.webp)

Nobody made a list called "the cat". The explorer reads every card and finds the
subjects running through them: 16 cards about Captain Whiskers, spread over 16
different lists on two boards. The map shows each card as a dot, with up to three topics
coloured. Below it is why the topic exists, and its cards, the most typical first.

Every setting is on the page, and you can compare models or sweep many settings to
see which groupings are stable.

More: [the cluster explorer](MODELS.md#the-cluster-explorer).

### Make the topics yours

![Topics as a board, with names given by a person](images/topics.webp)

Save what you found as a board. A **live** one regroups as your cards change. A
**snapshot** like this one stays put for you to curate: rename a topic, merge two, drag
cards across, split off a new one. Every step is kept and can be restored, and
**Compare with now** shows what has grown or gone quiet since.

More: [synthetic boards](BOARDS.md#synthetic-boards).

## Boards that build themselves

![A board of the 60 most pressing cards, in three columns, with the reason on each card](images/rules.webp)

A few lines of rules choose cards from all your boards, rank them and group them. Each
card says why it is there. This one is the whole colony's to-do list:

```toml
description = "Every open card, ranked by due date, recent life and unfinished checklists"

[score]
plugin = "priority.v1"

[layout]
group_by = "score_band"
limit = 60
```

More: [grouping](BOARDS.md#grouping), and [writing a plugin](BOARDS.md#your-own-plugin).

### Sorted by a model, corrected by you

![Cards sorted into categories by a chat model, two of them pinned by hand](images/categories.webp)

Describe your own categories in plain words and a chat model on your machine sorts the
cards into them. When it gets one wrong, drag the card. It is **pinned** there, through
every rebuild, and remembers what the rules had chosen. The model thought the cat's hair
in the air filters was about staying alive, which is fair.

More: [categorizing with a chat model](MODELS.md#categorizing-with-a-chat-model).

## Trust

![The history of one card: created, then moved to another list](images/history.webp)

Nothing is overwritten. Every version of every card, list and board is kept, with what
changed, when, and which sync brought it. You can compare any two.

More: [history](USING.md#history-what-changed-and-when).

### Which search is best?

![Grading search results without knowing which strategy found them](images/grading.webp)

It depends on your cards, so you can measure it. Grade results without seeing who found
them, one key per card, and get a score for every model and strategy.

More: [evaluation](MODELS.md#which-search-works-best-evaluation).

### Health

![Health checks, all passing, next to the operator actions](images/health.webp)

One page checks the store, its history, files, backups, memory and models, and has the
buttons to look after them. Whatever takes time runs as a job you can watch.

More: [operating it](OPERATIONS.md).

## Other systems

![The sources page: what boards come from, and what can be imported](images/sources.webp)

Boards can come from CSV, markdown task lists, GitHub issues or a Trello export, and get
all of the above. The colony itself arrived this way. You see what would change before
anything is written, and an adapter for another system starts from a working template.

More: [boards from other systems](USING.md#boards-from-other-systems).

---

Every picture you have seen has a command line behind it, too:

```sh
uv run treeeeeeeeeeeello --data-dir data/demo report
uv run treeeeeeeeeeeello --data-dir data/demo cards --status overdue
uv run treeeeeeeeeeeello --data-dir data/demo card TC-185
uv run treeeeeeeeeeeello --data-dir data/demo history card TC-185 --diff
uv run treeeeeeeeeeeello --data-dir data/demo synth show "Storm watch"
```
