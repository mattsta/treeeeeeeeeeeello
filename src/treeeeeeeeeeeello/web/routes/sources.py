"""Sources: Trello and imported boards (TIX, docs/INTERCHANGE.md)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse

from ...store import Store, connect
from ..deps import DB, Web, log


def register(app: FastAPI, web: Web) -> None:
    def upload_document(upload_id: str) -> tuple[dict, dict, Path]:
        """(meta, TIX document, base folder) of a kept upload, converted by its adapter."""
        from ...interchange import adapters as tix_adapters
        from ...interchange import load as tix_load
        from ...interchange import sources as tix_sources

        meta, path = tix_sources.upload(web.config.data_dir, upload_id)
        if meta["adapter"] == "tix":
            return meta, tix_load(path), path.parent
        adapter = tix_adapters.get(meta["adapter"], web.config)
        return (
            meta,
            adapter.convert(path, meta.get("options") or {}),
            (path if path.is_dir() else path.parent),
        )

    @app.get("/sources", response_class=HTMLResponse)
    def sources_page(request: Request, ctx: DB):
        from ...interchange import adapters as tix_adapters
        from ...interchange import sources as tix_sources

        return web.render(
            request,
            "sources.html",
            sources=tix_sources.sources(ctx.conn),
            uploads=tix_sources.uploads(web.config.data_dir),
            adapters=sorted(
                tix_adapters.all_adapters(web.config).values(), key=lambda a: a.name
            ),
        )

    @app.post("/sources/upload", response_class=HTMLResponse)
    async def sources_upload(
        request: Request,
        file: UploadFile,
        adapter: Annotated[str, Form()] = "tix",
        options: Annotated[str, Form()] = "",
    ):
        """Keep the file, then preview what importing it would do (a job)."""
        from ...interchange import sources as tix_sources

        parsed = dict(
            line.split("=", 1)
            for line in options.replace(",", "\n").splitlines()
            if "=" in line
        )
        parsed = {k.strip(): v.strip() for k, v in parsed.items()}
        payload = await file.read()
        try:
            meta = tix_sources.save_upload(
                web.config.data_dir, file.filename or "upload", payload, adapter, parsed
            )
        except (tix_sources.UploadError, OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        log.info("upload %s kept for import (%s)", meta["id"], adapter)
        return web.render(request, "_source_preview_wait.html", upload=meta)

    @app.get("/sources/preview/{upload_id}", response_class=HTMLResponse)
    def sources_preview(request: Request, upload_id: str):
        """A dry run of importing an upload: what would be added, changed, removed."""
        from ...interchange import importer

        def work(jc):
            jc.progress("converting and validating")
            meta, doc, base = upload_document(upload_id)
            jc.progress("comparing with the store")
            with Store(web.config.db_path) as store:
                result = importer.import_document(
                    store, doc, web.config.data_dir, base, dry_run=True
                )
            return {"preview": result, "upload": meta}

        job = web.jobs.submit(
            "preview",
            f"preview|{upload_id}|{snapshot_now()}",
            f"import preview of {upload_id}",
            work,
            {"upload": upload_id},
        )
        if job.status == "failed":
            return web.render(
                request, "_source_result.html", error=job.error, upload_id=upload_id
            )
        return web.job_partial(
            request,
            job,
            "_source_result.html",
            upload_id=upload_id,
            error=None,
            imported=False,
        )

    @app.post("/sources/import/{upload_id}", response_class=HTMLResponse)
    def sources_import(request: Request, upload_id: str):
        """Import an upload (again): one audited run, under the sync lock."""
        from ...interchange import importer

        def work(jc):
            jc.progress("converting and validating")
            meta, doc, base = upload_document(upload_id)
            jc.progress("importing")
            with Store(web.config.db_path) as store, store.sync_lock():
                result = importer.import_document(store, doc, web.config.data_dir, base)
            web.hub.notify_all(
                {
                    "type": "resync",
                    "why": f"boards imported from {result['source']['name']}",
                }
            )
            return {"preview": result, "upload": meta}

        job = web.jobs.submit(
            "import",
            f"import|{upload_id}|{time.time()}",
            f"import {upload_id}",
            work,
            {"upload": upload_id},
        )
        return web.render(
            request, "_source_import_wait.html", job=job.view(), upload_id=upload_id
        )

    @app.get("/sources/imported/{job_id}", response_class=HTMLResponse)
    def sources_imported(request: Request, job_id: int):
        job = web.jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404,
                "that import job is no longer in memory; see Sources for the result",
            )
        if job.status == "failed":
            return web.render(
                request,
                "_source_result.html",
                error=job.error,
                upload_id=job.params.get("upload"),
            )
        return web.job_partial(
            request,
            job,
            "_source_result.html",
            upload_id=job.params.get("upload"),
            error=None,
            imported=True,
        )

    def snapshot_now() -> str:
        conn = connect(web.config.db_path, read_only=True)
        try:
            return web.snapshot(conn)
        finally:
            conn.close()
