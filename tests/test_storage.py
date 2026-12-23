"""Store size, lossless compaction of recorded model calls, and vacuum."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import threading
import time
from collections import namedtuple
from pathlib import Path

import httpx
import pytest
from sqlite_vec import serialize_float32

from treeeeeeeeeeeello import models, procs, query, storage
from treeeeeeeeeeeello.config import AppConfig, ModelConfig
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.models import ModelClient
from treeeeeeeeeeeello.operations import OperationContext, get
from treeeeeeeeeeeello.plugins.vectors import text_hash, verify
from treeeeeeeeeeeello.store import MIN_PACK_BYTES, Store, body_text, connect
from treeeeeeeeeeeello.web.views import model_call_view

from .conftest import WebServer, cli

META = "id, run_id, at, purpose, method, url, model, request_headers, status, error,"
META += " duration_ms, prompt_tokens, completion_tokens"


def add_call(
    conn: sqlite3.Connection, request: str | None, response: str | None
) -> int:
    """A call as earlier versions recorded it: both bodies as text, no sizes."""
    cur = conn.execute(
        "INSERT INTO model_calls (at, purpose, method, url, model, request_headers,"
        " request_body, status, response_body, duration_ms, prompt_tokens)"
        " VALUES ('2026-01-01T00:00:00Z', 'embed', 'POST', 'http://127.0.0.1:1/v1/embeddings',"
        " 'tiny', '{}', ?, 200, ?, 12.5, 7)",
        (request, response),
    )
    return int(cur.lastrowid or 0)


def embedding_call(rng: random.Random, texts: list[str], dims: int) -> tuple[str, str]:
    vectors = [[rng.gauss(0, 0.03) for _ in range(dims)] for _ in texts]
    request = json.dumps({"model": "tiny", "input": texts}, ensure_ascii=False)
    data = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
    return request, json.dumps({"object": "list", "data": data})


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    cfg = AppConfig(path=None, data_dir=tmp_path / "data")
    with Store(cfg.db_path) as store:
        LocalLayer(store.conn)
    return cfg


@pytest.fixture
def filled(config: AppConfig) -> AppConfig:
    """Twelve embedding calls, plus every awkward body there can be."""
    rng = random.Random(1)
    with Store(config.db_path) as store:
        for i in range(12):
            texts = [f"card {i}.{j} – naïve café 日本語 🗂 " * 5 for j in range(3)]
            call = add_call(store.conn, *embedding_call(rng, texts, 32))
            for j, text in enumerate(texts):
                body = store.conn.execute(
                    "SELECT response_body FROM model_calls WHERE id = ?", (call,)
                ).fetchone()[0]
                store.conn.execute(
                    "INSERT INTO embeddings (item_key, card_id, profile, template, purpose,"
                    " source_hash, text_hash, prefix, dims, vector, call_id, created_at)"
                    " VALUES (?, 'c', 'tiny', 'T0', 'document', 'h', ?, '', 32, ?, ?, 'now')",
                    (
                        f"c{i}.{j}",
                        text_hash(text),
                        serialize_float32(json.loads(body)["data"][j]["embedding"]),
                        call,
                    ),
                )
        long = "x" * MIN_PACK_BYTES
        for request, response in (
            ("", None),  # a GET that got no answer
            ("", ""),
            ("{}", long[:-1]),  # just too short to compress
            (long, "é" * (MIN_PACK_BYTES // 2)),  # exactly at the limit, in bytes
            ("日本語🗂\u2028\r\n\t" * 200, "not json <html>\n" * 100),
            ("a\x00b" * 400, "\ufeff" + "\x00" * 900),  # NUL characters, a BOM
        ):
            add_call(store.conn, request, response)
        store.conn.commit()
    return config


def raw_bodies(config: AppConfig) -> list[tuple]:
    """Every body as its exact UTF-8 bytes, however it is stored."""
    conn = connect(config.db_path, read_only=True)
    rows = conn.execute("SELECT id, request_body, response_body FROM model_calls")
    out = [
        (r[0], *(None if (t := body_text(b)) is None else t.encode() for b in r[1:]))
        for r in rows
    ]
    conn.close()
    return out


def rest(config: AppConfig) -> list[tuple]:
    conn = connect(config.db_path, read_only=True)
    found = [tuple(r) for r in conn.execute(f"SELECT {META} FROM model_calls")]
    conn.close()
    return found


def test_compaction_loses_nothing(filled: AppConfig) -> None:
    conn = connect(filled.db_path)
    bodies, others = raw_bodies(filled), rest(filled)
    listing, views = (
        models.calls(conn),
        [model_call_view(conn, b[0]) for b in bodies],
    )
    checked = verify(conn)
    assert checked["checked"] == 36 and checked["mismatched"] == 0

    result = storage.compact(filled.db_path)
    assert result["calls"] == 15 and result["saved_bytes"] > 0
    assert storage.bodies(conn)["uncompressed"] == 0
    assert raw_bodies(filled) == bodies and rest(filled) == others
    assert verify(conn) == checked
    assert models.calls(conn) == listing  # sizes are still those of the text
    assert [model_call_view(conn, b[0]) for b in bodies] == views
    assert listing[0]["response_bytes"] == 903  # bytes, not characters up to a NUL
    assert storage.compact(filled.db_path)["calls"] == 0  # nothing left to do
    conn.close()


def test_bodies_can_still_be_searched_with_sql(filled: AppConfig) -> None:
    storage.compact(filled.db_path)
    conn = query.connect_readonly(filled.db_path)
    found = query.rows(
        conn,
        "SELECT id FROM model_calls WHERE body_text(request_body) LIKE '%card 7.%'",
    )
    assert [r["id"] for r in found] == [8]
    conn.close()


def test_an_interrupted_compaction_is_resumed(
    filled: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage, "BATCH_BYTES", 1)  # one call per transaction
    before = raw_bodies(filled)

    seen: list[int] = []

    def stop_after_four(message: str, done: int, total: int) -> None:
        seen.append(done)
        if len(seen) == 5:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        storage.compact(filled.db_path, stop_after_four)
    assert raw_bodies(filled) == before
    assert storage.compact(filled.db_path)["calls"] == 15 - 4
    assert raw_bodies(filled) == before


def test_a_body_that_would_not_survive_is_not_replaced(
    filled: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = raw_bodies(filled)
    compress = storage.compress_body
    monkeypatch.setattr(storage, "compress_body", lambda raw: compress(raw[:-1]))
    with pytest.raises(storage.StorageError, match="does not survive"):
        storage.compact(filled.db_path)
    assert raw_bodies(filled) == before


@pytest.mark.parametrize("compacted", [False, True])
def test_the_trigger_allows_only_a_change_of_encoding(
    filled: AppConfig, compacted: bool
) -> None:
    if compacted:
        storage.compact(filled.db_path)
    conn = connect(filled.db_path)
    columns = [r[1] for r in conn.execute("PRAGMA table_info(model_calls)")]
    changes = {c: f"{c} = 'changed'" for c in columns}
    changes |= {
        "id": "id = 9999",
        "response to nothing": "response_body = NULL",
        "other compressed text": "response_body = (SELECT response_body FROM model_calls WHERE id = 2)",
        "wrong size": "request_bytes = 3",
        "rowid": "rowid = 9999",
    }
    for name, change in changes.items():
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(f"UPDATE model_calls SET {change} WHERE id = 1")
            pytest.fail(f"{name} could be changed")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE model_calls SET purpose = 'x' WHERE id = 1")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM model_calls WHERE id = 1")
    conn.execute("UPDATE model_calls SET purpose = purpose")  # changes nothing
    conn.rollback()
    conn.close()
    plain = sqlite3.connect(filled.db_path)  # any other program: no updates at all
    with pytest.raises(sqlite3.OperationalError, match="body_text"):
        plain.execute("UPDATE model_calls SET purpose = purpose")
    plain.close()


def test_a_store_of_the_previous_version_is_upgraded(tmp_path: Path) -> None:
    db = tmp_path / "old.sqlite3"
    Store(db).close()
    old = sqlite3.connect(db)
    old.executescript(
        "DROP TRIGGER model_calls_no_update;"
        "ALTER TABLE model_calls DROP COLUMN request_bytes;"
        "ALTER TABLE model_calls DROP COLUMN response_bytes;"
        "CREATE TRIGGER model_calls_no_update BEFORE UPDATE ON model_calls"
        " BEGIN SELECT RAISE(ABORT, 'model_calls is append-only'); END;"
        "UPDATE meta SET value = '10' WHERE key = 'schema_version';"
    )
    add_call(old, "x" * 5000, "y" * 5000)
    old.commit()
    old.close()
    assert storage.compact(db)["calls"] == 1
    conn = connect(db)
    LocalLayer(conn)
    detail = models.call_detail(conn, 1)
    assert detail["request_body"] == "x" * 5000 and detail["response_bytes"] == 5000
    conn.close()


def test_new_calls_are_recorded_compressed(config: AppConfig) -> None:
    text = "日本語 " * 400
    answer = json.dumps({"data": [{"index": 0, "embedding": [0.25] * 400}]})
    conn = connect(config.db_path)
    client = ModelClient(
        ModelConfig(base_url="http://127.0.0.1:1/v1", embed_model="tiny"),
        conn,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=answer)),
    )
    call_id, vectors = client.embed([text], [], "embed")
    assert vectors == [[0.25] * 400]
    stored = conn.execute("SELECT * FROM model_calls").fetchone()
    assert isinstance(stored["request_body"], bytes)
    assert isinstance(stored["response_body"], bytes)
    detail = models.call_detail(conn, call_id)
    assert json.loads(detail["request_body"])["input"] == [text]
    assert detail["response_body"] == answer
    [listed] = models.calls(conn)
    assert listed["response_bytes"] == len(answer)
    assert listed["request_bytes"] == len(detail["request_body"].encode())
    assert storage.estimate(config.db_path)["calls"] == 0
    conn.close()


def test_a_dry_run_estimates_and_changes_nothing(filled: AppConfig) -> None:
    before = filled.db_path.read_bytes()
    guess = storage.estimate(filled.db_path)
    assert filled.db_path.read_bytes() == before and guess["calls"] == 15
    done = storage.compact(filled.db_path)
    assert guess["before_bytes"] == done["before_bytes"]
    assert guess["estimated_after_bytes"] == pytest.approx(done["after_bytes"], rel=0.1)


@pytest.mark.parametrize("measured", [True, False])
def test_size_covers_every_table_index_and_file(
    filled: AppConfig, measured: bool
) -> None:
    logs = filled.data_dir / "logs"
    logs.mkdir()
    (logs / "server.log").write_text("x" * 1234)
    found = storage.size(filled, measured=measured)
    names = {o["name"]: o for o in found["tables"]}
    assert names["model_calls"]["rows"] == 18 and names["model_calls_run"]
    assert {"name": "logs/", "files": 1, "bytes": 1234} in found["files"]
    assert ("estimated" in found["method"]) is not measured
    total = sum(o["bytes"] for o in found["tables"])
    if measured:
        assert total == found["store"]["live_bytes"]
    else:
        assert 0 < total <= found["store"]["live_bytes"]


def test_vacuum_gives_space_back_and_keeps_every_body(filled: AppConfig) -> None:
    rng = random.Random(2)
    with Store(filled.db_path) as store:
        for _ in range(30):
            add_call(store.conn, *embedding_call(rng, ["a", "b"], 600))
        store.conn.commit()
        store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = raw_bodies(filled)
    storage.compact(filled.db_path)
    result = storage.vacuum(filled)
    assert result["checkpointed"] and result["saved_bytes"] > 0
    assert filled.db_path.stat().st_size == result["after_bytes"]
    assert storage.vacuum_plan(filled)["reclaimable_bytes"] == 0
    assert raw_bodies(filled) == before


def test_vacuum_is_refused_while_a_sync_runs_or_the_disk_is_full(
    filled: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        Store(filled.db_path) as store,
        store.sync_lock(),
        pytest.raises(storage.StorageError, match="another sync"),
    ):
        storage.vacuum(filled)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: usage(9, 9, 0))
    with pytest.raises(storage.StorageError, match="free under"):
        storage.vacuum(filled)


def test_beside_a_running_server(web_server: WebServer) -> None:
    config = AppConfig(path=None, data_dir=web_server.data_dir)
    rng = random.Random(3)
    with Store(config.db_path) as store:
        add_call(store.conn, *embedding_call(rng, ["naïve café"], 400))
        store.conn.commit()
    before = web_server.get("/models/1")
    assert before.status_code == 200 and "naïve café" in before.text

    with pytest.raises(storage.StorageError, match="is serving this store"):
        storage.vacuum(config)
    refused = cli(
        "storage",
        "vacuum",
        "--yes",
        config=web_server.config,
        data_dir=web_server.data_dir,
    )
    assert refused.returncode == 1 and "procs stop" in refused.stderr

    assert "/storage" in web_server.get("/ops").text
    assert "storage/size" in web_server.get("/storage").text
    page = wait_for_page(web_server, "/storage/size?at=1")
    assert "model_calls" in page and "Compress model calls" in page
    assert web_server.post("/ops/storage-compact").status_code == 200
    for _ in range(100):
        if "0 bodies stored as plain text" in (
            page := wait_for_page(web_server, f"/storage/size?at={time.time_ns()}")
        ):
            break
    assert "2 compressed" in page or "1 compressed" in page
    assert web_server.get("/models/1").text == before.text


def wait_for_page(server: WebServer, path: str) -> str:
    for _ in range(100):
        text = server.get(path).text
        if "job-wait" not in text:
            return text
        time.sleep(0.1)
    raise AssertionError(f"{path} never finished: {text}")


def test_cli_and_operations(filled: AppConfig, tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text("")

    def run(*args: str):
        result = cli(*args, config=toml, data_dir=filled.data_dir)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    size = json.loads(run("storage", "size", "--json"))
    assert size["bodies"]["uncompressed"] > 0
    assert "model_calls" in run("storage", "size")
    assert json.loads(run("storage", "compact", "--dry-run", "--json"))["calls"] == 15
    assert (
        json.loads(run("ops", "run", "storage-compact", "--yes", "--json"))["calls"]
        == 15
    )
    assert json.loads(run("storage", "vacuum", "--yes", "--json"))["checkpointed"]
    ctx = OperationContext(filled)
    said: list[str] = []
    summary = get(ctx, "storage-size").run(
        ctx, lambda message, *_: said.append(message)
    )
    assert "model_calls" in summary and "model_calls" in said[-1]
    assert not procs.all_procs(kind="web")


BENCH = int(os.environ.get("STORAGE_BENCH_CALLS", "0"))


@pytest.mark.skipif(not BENCH, reason="set STORAGE_BENCH_CALLS=4900 to measure")
def test_large_store_timings(config: AppConfig) -> None:
    """A store the size of a real one: `STORAGE_BENCH_CALLS=4900 pytest -s -k large_store`."""
    from treeeeeeeeeeeello import doctor

    rng = random.Random(4)
    words = [
        "server",
        "backup",
        "recipe",
        "travel",
        "invoice",
        "garden",
        "release",
        "notes",
        "café",
    ]

    def timed(label: str, fn):
        started = time.perf_counter()
        result = fn()
        print(f"{label}: {time.perf_counter() - started:.2f}s")
        return result

    with Store(config.db_path) as store:
        for i in range(BENCH):
            texts = [" ".join(rng.choices(words, k=60)) for _ in range(11)]
            add_call(store.conn, *embedding_call(rng, texts, 1024))
            if i % 200 == 0:
                store.conn.commit()
        store.conn.commit()
        store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        one = store.conn.execute(
            "SELECT request_body, response_body FROM model_calls WHERE id = 1"
        ).fetchone()
    print(f"\nstore {storage.human(config.db_path.stat().st_size)}")
    for level in (1, 3, 6, 9):
        raw = one[1].encode()
        started = time.perf_counter()
        for _ in range(20):
            packed = storage.zlib.compress(raw, level)
        ms = (time.perf_counter() - started) * 50
        print(f"level {level}: {len(raw)} → {len(packed)} bytes in {ms:.1f} ms")
    timed("size, measured", lambda: storage.size(config, measured=True))
    timed("size, estimated", lambda: storage.size(config, measured=False))
    conn = connect(config.db_path)
    timed("bodies", lambda: storage.bodies(conn))
    timed("quick_check", lambda: conn.execute("PRAGMA quick_check").fetchall())
    timed("fk check", lambda: conn.execute("PRAGMA foreign_key_check").fetchall())
    timed("listing", lambda: models.calls(conn, limit=200))
    print(timed("dry run", lambda: storage.estimate(config.db_path)))
    waits: list[float] = []
    done = threading.Event()

    def other_writer() -> None:
        with Store(config.db_path, init_schema=False) as other:
            while not done.is_set():
                started = time.perf_counter()
                other.conn.execute("INSERT OR REPLACE INTO meta VALUES ('bench', 'x')")
                other.conn.commit()
                waits.append(time.perf_counter() - started)
                time.sleep(0.01)

    writer = threading.Thread(target=other_writer)
    writer.start()
    print(timed("compact", lambda: storage.compact(config.db_path)))
    done.set()
    writer.join()
    print(f"another writer: {len(waits)} writes, longest wait {max(waits):.3f}s")
    timed("listing, compacted", lambda: models.calls(conn, limit=200))
    conn.close()
    print(timed("vacuum", lambda: storage.vacuum(config)))
    timed("doctor", lambda: doctor.run(config))
    assert max(waits) < 5
