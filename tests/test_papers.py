"""用临时账号和可提取文字的 PDF 验证隔离、重建失败和混合检索。外部模型一律使用模拟响应。"""

import asyncio
import io
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import uuid4

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.main import DEFAULT_ORIGIN
from tests.app_fixture import initialized_app
from app.rag.settings import RagSettings
from app.rag.store import Scope

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def pdf(text="cedar tree growth was measured twice"):
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=820)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 14 Tf 40 720 Td (" + text.encode("ascii") + b") Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def browser(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=DEFAULT_ORIGIN,
                             headers={"Origin": DEFAULT_ORIGIN, "X-PaperLens-Request": "1"})


@asynccontextmanager
async def running(tmp_path, settings=None):
    app = initialized_app(tmp_path / "agent.sqlite3", rag_settings=settings)
    async with app.router.lifespan_context(app), browser(app) as client:
        yield app, client


async def register(client, name="readerA"):
    response = await client.post("/auth/register", json={"username": name, "password": "sample-secret"})
    assert response.status_code == 201
    return response.json()["user_id"]


async def submit(client, data):
    result = await client.post("/papers/upload", files={"file": ("paper.pdf", data, "application/pdf")})
    assert result.status_code == 202, result.text
    return result.json()


async def wait(client, path, expect="ready"):
    for _ in range(400):
        response = await client.get(path + "/status")
        assert response.status_code == 200, response.text
        state = response.json()
        if (state["ingestion_status"] != "processing" and state["embedding_status"] not in ("pending", "processing")
                and (not state["pending_ingestion_id"] or state["embedding_status"] == "failed")):
            assert state["ingestion_status"] == expect, state
            return state
        await asyncio.sleep(0.025)
    pytest.fail("入库超时")


async def upload(client, data):
    info = await submit(client, data)
    path = "/papers/" + info["paper_id"]
    return path, await wait(client, path)


async def search(client, path, **kwargs):
    response = await client.post(path + "/search", json={"query": "cedar", **kwargs})
    assert response.status_code == 200, response.text
    return response.json()


async def test_account_boundaries_and_dedup(tmp_path):
    data = pdf()
    async with running(tmp_path) as (app, a), browser(app) as b:
        owner, other = await register(a), await register(b, "readerB")
        first, paper = await upload(a, data)
        duplicate = await submit(a, data)
        assert duplicate["duplicate"] and duplicate["paper_id"] == paper["paper_id"]
        assert duplicate["latest_ingestion_id"] == paper["active_ingestion_id"]
        assert (await b.get("/papers")).json() == []
        second, copy = await upload(b, data)
        assert first != second and copy["active_ingestion_id"] != paper["active_ingestion_id"]
        for uid, row in [(owner, paper), (other, copy)]:
            folder = tmp_path / "storage" / "users" / uid / "papers" / row["paper_id"]
            assert (folder / "source.pdf").read_bytes() == data
            batch = folder / "ingestions" / row["active_ingestion_id"]
            assert (batch / "manifest.json").is_file() and not (batch / "bm25.json").exists()
            assert "text" not in json.loads((batch / "manifest.json").read_text("utf8"))["chunks"][0]
        result = await search(a, first)
        hit = result["results"][0]
        assert hit["matched_by"] == ["bm25"] and hit["page_number"] == 1
        assert hit["chunk_id"] != (await search(b, second))["results"][0]["chunk_id"]
        assert not (await search(a, first, query="nonexistent"))["results"]
        assert not (await search(a, first, section_type="methods"))["results"]
        detail = (await a.get(first + "/inspect")).json()
        assert hit["chunk_id"] in detail["sections"][0]["chunk_ids"]
        partial = (await a.get(first + "/read", params={"section_id": hit["section_id"], "limit": 5})).json()
        assert partial["next_offset"] == 5 and partial["results"][0]["text"] == "cedar"
        assert (await a.get(first + "/read", params={"chunk_id": hit["chunk_id"]})).json()["results"][0]["text"] == hit["text"]
        b.headers.update({"X-PaperLens-Service": "spoofed", "X-PaperLens-Owner": owner})
        for url in ("/status", "/inspect", "/read?chunk_id=" + hit["chunk_id"]):
            assert (await b.get(first + url)).status_code == 404
        assert (await b.post(first + "/search", json={"query": "cedar"})).status_code == 404
        assert (await b.post(first + "/reindex")).status_code == 404
        for field in ("section_id", "chunk_id"):
            assert (await b.get(second + "/read", params={field: hit[field]})).status_code == 404
        assert (await b.post(second + "/search", json={"query": "cedar", "ingestion_id": hit["ingestion_id"]})).status_code == 404
        await upload(a, pdf("oak tree"))
        listing = await a.get("/papers?limit=1&offset=1")
        assert listing.headers["X-Total-Count"] == "2" and len(listing.json()) == 1
        assert (await b.get("/papers")).headers["X-Total-Count"] == "1"
        assert not {"user_id", "file_sha256", "path"}.intersection(paper)
        assert (await b.get("/papers", headers={"X-PaperLens-Account": owner})).status_code == 401


async def test_guard_uploads_and_internal_api(tmp_path):
    async with running(tmp_path, RagSettings(max_bytes=1024)) as (app, client):
        assert (await client.get("/papers")).status_code == 401
        assert (await client.post("/papers/upload")).status_code == 401
        uid = await register(client)
        files = {"file": ("test.pdf", pdf(), "application/pdf")}
        assert (await client.post("/papers/upload", files=files, headers={"Origin": "https://other.test"})).status_code == 403
        assert (await client.post("/papers/upload", files=files, data={"user_id": uid})).status_code == 422
        assert (await client.get("/papers?user_id=" + uid)).status_code == 422
        assert (await client.post("/papers/abc/search", json={"query": "hi", "user_id": uid})).status_code == 422
        assert (await client.post("/papers/abc/reindex", json={"user_id": uid})).status_code == 422
        for name, data, mime, code in [
            ("file.txt", pdf(), "application/pdf", 415), ("paper.pdf", pdf(), "text/plain", 415),
            ("fake.pdf", b"invalid", "application/pdf", 415), ("empty.pdf", b"", "application/pdf", 422),
            ("large.pdf", b"%PDF-" + b"x" * 1024, "application/pdf", 413),
        ]:
            response = await client.post("/papers/upload", files={"file": (name, data, mime)})
            assert response.status_code == code
        assert not list(tmp_path.rglob("*.part"))
        assert (await client.get("/papers")).json() == []
        async with browser(app.state.rag.internal) as internal:
            internal.cookies.update(client.cookies)
            assert (await internal.get("/papers", headers={"X-PaperLens-Owner": uid})).status_code == 403
        assert (await client.post("/upload", files=files)).status_code == 404


async def test_reindex_preserves_active_batch_until_success(tmp_path, monkeypatch):
    async with running(tmp_path) as (app, client):
        await register(client)
        path, paper = await upload(client, pdf())
        batch = paper["active_ingestion_id"]
        old = (await search(client, path))["results"][0]
        gate = Event()

        def pause_then_fail(*args):
            gate.wait(timeout=5)
            raise RuntimeError("private diagnostic message")

        with monkeypatch.context() as patch:
            patch.setattr(app.state.rag.service.processor, "extract", pause_then_fail)
            try:
                assert (await client.post(path + "/reindex")).status_code == 202
                assert (await client.post(path + "/reindex")).status_code == 409
                assert (await search(client, path))["ingestion_id"] == batch
            finally:
                gate.set()
            failure = await wait(client, path, "failed")
        assert failure["status"] == "ready" and "private" not in failure["error_message"]
        assert (await search(client, path))["ingestion_id"] == batch
        assert (await client.post(path + "/reindex")).status_code == 202
        assert (await wait(client, path))["active_ingestion_id"] != batch
        assert (await client.post(path + "/search", json={"query": "cedar", "ingestion_id": batch})).status_code == 409
        assert (await client.get(path + "/read", params={"chunk_id": old["chunk_id"]})).status_code == 404
        assert (await search(client, path))["results"][0]["chunk_id"] != old["chunk_id"]


async def test_retry_and_restart(tmp_path, monkeypatch):
    data = pdf()
    async with running(tmp_path) as (app, client):
        uid = await register(client)
        service = app.state.rag.service
        with monkeypatch.context() as patch:
            patch.setattr(service.processor, "extract", lambda *_: 1/0)
            info = await submit(client, data)
            path = "/papers/" + info["paper_id"]
            assert (await wait(client, path, "failed"))["status"] == "failed"
            assert (await client.get(path + "/inspect")).status_code == 409
        ready_path, state = await upload(client, data)
        assert ready_path == path and info["latest_ingestion_id"] != state["active_ingestion_id"]
        _, resumed = service.store.begin(uid, "pypdf", None, paper_id=info["paper_id"])
    async with running(tmp_path) as (_, client):
        assert (await client.post("/auth/login", json={"username": "readerA", "password": "sample-secret"})).is_success
        assert (await wait(client, path))["active_ingestion_id"] == resumed.ingestion_id
        assert (await search(client, path))["ingestion_id"] == resumed.ingestion_id


async def test_wrong_disk_scope_rejected(tmp_path):
    async with running(tmp_path) as (app, client):
        uid = await register(client)
        path, state = await upload(client, pdf())
        scope = Scope(uid, state["paper_id"], state["active_ingestion_id"])
        folder = app.state.rag.service.store.folder(scope)
        target = folder / "sections.json"
        contents = json.loads(target.read_text(encoding="utf8"))
        contents["scope"]["user_id"] = str(uuid4())
        target.write_text(json.dumps(contents), encoding="utf8")
        with app.state.rag.service.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE paperlens_retrieval.chunk_contents SET text='corrupt' WHERE ingestion_id=%s",
                                 (scope.ingestion_id,))
        assert (await client.get(path + "/inspect")).status_code == 503
        assert (await client.post(path + "/search", json={"query": "cedar"})).status_code == 503


async def test_polling_does_not_renew_login(tmp_path):
    now = datetime.now(UTC)
    app = initialized_app(tmp_path / "agent.sqlite3", clock=lambda: now)
    async with app.router.lifespan_context(app), browser(app) as client:
        await register(client)
        path, _ = await upload(client, pdf())
        now += timedelta(minutes=119)
        for route in ("/papers", path + "/status", path + "/inspect"):
            assert (await client.get(route)).status_code == 200
        now += timedelta(minutes=1)
        assert (await client.get(path + "/status")).status_code == 401
        assert (await client.post(path + "/search", json={"query": "cedar"})).status_code == 401


async def test_concurrent_upload_and_trash_visibility(tmp_path):
    async with running(tmp_path) as (app, client):
        await register(client)
        data = pdf()
        results = await asyncio.gather(*(submit(client, data) for _ in range(4)))
        assert sum(not item["duplicate"] for item in results) == 1
        assert len({item["latest_ingestion_id"] for item in results}) == 1
        path = "/papers/" + results[0]["paper_id"]
        await wait(client, path)
        # 只模拟论文已移入回收站的数据库状态，后续再接入真实删除流程。
        with app.state.rag.service.store.db.connection(write=True) as db:
            db.execute("UPDATE papers SET status='trashed' WHERE paper_id=?", (results[0]["paper_id"],))
        assert (await client.get("/papers")).json() == []
        assert (await client.get(path + "/status")).status_code == 404
        assert (await client.post(path + "/search", json={"query": "cedar"})).status_code == 404
        assert (await client.post(path + "/reindex")).status_code == 404
        assert (await client.post("/papers/upload", files={"file": ("paper.pdf", data, "application/pdf")})).status_code == 409


async def test_hybrid_scopes_real_local_postgres(tmp_path):
    settings = RagSettings(grobid_url="http://127.0.0.1:8070", embedding_url="http://127.0.0.1:8003",
                           reranker_url="http://127.0.0.1:8004")
    tei = b"""<TEI xmlns="http://www.tei-c.org/ns/1.0"><teiHeader><fileDesc><titleStmt>
        <title>Example Lab hereby grants permission to reproduce the figures in this article.
        Tree study</title></titleStmt></fileDesc></teiHeader><text><body>
        <div><head>Methods</head><p>cedar tree growth was measured twice</p></div>
        <div><head>Results</head><p>oak tree growth was faster</p></div></body></text></TEI>"""
    foreign_id = None

    def respond(request):
        assert "cookie" not in request.headers and "x-paperlens-owner" not in request.headers
        if request.url.path == "/api/processFulltextDocument":
            return httpx.Response(200, content=tei)
        body = json.loads(request.content)
        if request.url.path == "/v1/embeddings":
            return httpx.Response(200, json={"data": [
                {"index": i, "embedding": [1., 0.] if "cedar" in text else [0., 1.]}
                for i, text in enumerate(body["input"])]})
        assert request.url.path == "/rerank"
        return httpx.Response(200, json={"results": [
            {"chunk_id": foreign_id or doc["chunk_id"], "score": 0.9}
            for doc in body["documents"][:body["top_k"]]]})

    async with running(tmp_path, settings) as (app, a), browser(app) as b:
        service = app.state.rag.service
        service.processor.http.close()
        service.processor.http = httpx.Client(transport=httpx.MockTransport(respond))
        uid = await register(a)
        await register(b, "readerB")
        data = pdf()
        path, row = await upload(a, data)
        second, _ = await upload(b, data)
        assert row["parser"] == "grobid" and row["chunk_count"] == 2
        assert row["title"] == "Tree study"
        assert (await a.get("/papers")).json()[0]["title"] == "Tree study"
        assert (await a.post(path + "/reindex")).status_code == 202
        active = await wait(a, path)
        scope = Scope(uid, row["paper_id"], active["active_ingestion_id"])
        with service.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM paperlens_retrieval.chunk_contents "
                                        "WHERE paper_id IN (%s,%s) AND embedding IS NOT NULL",
                                        (row["paper_id"], second.split("/")[-1])).scalar_one() == 6
        directory = service.store.chunks(scope)
        assert len(directory) == 2
        assert service.retrieval().batch_data(uid, scope, directory)[1:] == (settings.embedding_model, 2)
        result = await search(a, path)
        assert result["mode"] == "hybrid" and result["reranked"]
        assert result["results"][0]["matched_by"] == ["bm25", "dense"]
        assert {hit["ingestion_id"] for hit in result["results"]} == {scope.ingestion_id}
        other = await search(b, second)
        foreign_id = other["results"][0]["chunk_id"]
        fallback = await search(a, path, top_k=1)
        assert not fallback["reranked"] and fallback["warnings"]
        assert fallback["results"][0]["chunk_id"] != foreign_id


async def test_text_first_retry_and_manual_version_choice(tmp_path, monkeypatch):
    settings = RagSettings(embedding_url="http://127.0.0.1:8003")
    async with running(tmp_path, settings) as (app, a), browser(app) as b:
        await register(a)
        await register(b, "readerB")
        processor = app.state.rag.service.processor
        gate, received = Event(), Event()

        def failing(texts):
            received.set()
            gate.wait(8)
            raise httpx.ConnectTimeout("private")

        monkeypatch.setattr(processor, "embed", failing)
        initial = await submit(a, pdf())
        path = "/papers/" + initial["paper_id"]
        try:
            assert await asyncio.to_thread(received.wait, 5)
            hit = await search(a, path)
            assert hit["mode"] == "bm25" and "cedar tree growth" in hit["results"][0]["text"]
            cid = hit["results"][0]["chunk_id"]
        finally:
            gate.set()
        failed = await wait(a, path)
        old = failed["active_ingestion_id"]
        assert failed["embedding_next_retry_at"] and failed["retrieval_mode"] == "bm25"
        retry = path + "/batches/" + old + "/retry-embedding"
        assert (await b.post(retry)).status_code == 404
        monkeypatch.setattr(processor, "embed", lambda texts: [[1., 0.] for _ in texts])
        assert (await a.post(retry)).status_code == 202
        ready = await wait(a, path)
        assert ready["retrieval_mode"] == "hybrid" and ready["active_ingestion_id"] == old
        assert (await search(a, path))["results"][0]["chunk_id"] == cid

        monkeypatch.setattr(processor, "embed", lambda texts: [[1., 0., 0.] for _ in texts])
        mismatch = await search(a, path)
        assert mismatch["mode"] == "bm25" and mismatch["warnings"]

        def invalid(texts):
            raise ValueError("bad embedding")

        monkeypatch.setattr(processor, "embed", invalid)
        result = await search(a, path)
        assert result["mode"] == "bm25" and result["warnings"]
        assert (await a.post(path + "/reindex")).status_code == 202
        state = await wait(a, path)
        assert state["retrieval_mode"] == "hybrid" and state["embedding_status"] == "failed"
        assert state["active_ingestion_id"] == old and state["pending_ingestion_id"]
        assert (await a.post(path + "/reindex")).status_code == 409
        base = path + "/batches/" + state["pending_ingestion_id"]
        confirm = base + "/activate?expected=" + old
        assert (await b.post(confirm)).status_code == 404
        assert (await b.post(base + "/keep?expected=" + old)).status_code == 404
        unchanged = (await a.get(path + "/status")).json()
        assert unchanged["active_ingestion_id"] == old
        assert unchanged["pending_ingestion_id"] == state["pending_ingestion_id"]
        assert (await a.post(base + "/activate?expected=" + str(uuid4()))).status_code == 409
        assert (await a.post(base + "/keep?expected=" + old)).is_success
        assert (await a.post(confirm)).status_code == 409
        assert (await a.post(path + "/reindex")).status_code == 202
        candidate = (await wait(a, path))["pending_ingestion_id"]
        choice = path + "/batches/" + candidate + "/activate?expected=" + old
        for _ in range(2):
            activated = (await a.post(choice)).json()
            assert activated["active_ingestion_id"] == candidate and activated["retrieval_mode"] == "bm25"
        assert (await a.get(path + "/read", params={"chunk_id": cid, "ingestion_id": old})).status_code == 409


async def test_missing_pdf_on_restart_does_not_block_other_papers(tmp_path):
    async with running(tmp_path) as (app, client):
        uid = await register(client)
        pid, _ = app.state.rag.service.store.begin(uid, "pypdf", None, digest="no-file")
    async with running(tmp_path) as (_, client):
        await client.post("/auth/login", json={"username": "readerA", "password": "sample-secret"})
        failed = await wait(client, "/papers/" + pid, "failed")
        assert "缺失" in failed["error_message"]
        assert (await upload(client, pdf()))[1]["status"] == "ready"


async def test_incoming_directory_checks_existing_parents_and_rejects_redirection(tmp_path, monkeypatch):
    from pathlib import Path

    async with running(tmp_path) as (app, client):
        uid = await register(client)
        service = app.state.rag.service
        incoming = service.store.storage / "users" / uid / "temp" / "uploads"
        resolve = Path.resolve
        unexpected = tmp_path / "unexpected"

        def race(path, strict=False):
            # 模拟 Windows 首次并发创建目录期间，非严格解析返回不完整路径。
            if path == incoming and not path.exists() and not strict:
                return unexpected
            return resolve(path, strict=strict)

        monkeypatch.setattr(Path, "resolve", race)
        assert (await upload(client, pdf()))[1]["status"] == "ready"

        def redirected(path, strict=False):
            return unexpected if path == incoming.parent else resolve(path, strict=strict)

        monkeypatch.setattr(Path, "resolve", redirected)
        response = await client.post("/papers/upload", files={"file": ("new.pdf", pdf("oak"), "application/pdf")})
        assert response.status_code == 503
        assert not unexpected.exists() and not list(incoming.iterdir())
        assert len((await client.get("/papers")).json()) == 1
