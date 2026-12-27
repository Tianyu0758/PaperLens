"""4C 传输验收。假凭据配合 MockTransport，任何测试均不向云端发送真实请求。"""

import asyncio
import base64
from copy import deepcopy
import json
import os
from unittest.mock import patch

import httpx
import pytest

from tests.langfuse_4c import auth, cloud, synthetic, wire

PROJECT = "demo-project"
ORIGIN = "https://jp.cloud.langfuse.com"
FAKE = "sk-lf-" + "example" * 4
PUBLIC = "pk-lf-" + "testonly" * 3
CREDS = ORIGIN, PROJECT, FAKE, PUBLIC


@pytest.fixture(scope="module")
def sample():
    if os.environ.get("PAPERLENS_TEST_POSTGRES") != "1":
        pytest.skip("合成任务需要临时 PostgreSQL")
    return synthetic.collect()


@pytest.mark.parametrize("url", ["http://jp.cloud.langfuse.com/project/sample1",
                                 "https://example.org/project/sample1",
                                 "https://jp.cloud.langfuse.com.evil.invalid/project/sample1",
                                 "https://jp.cloud.langfuse.com/organization/abcdef"])
def test_reject_wrong_target(url):
    with pytest.raises(ValueError):
        auth.project_url(url)


@pytest.mark.skipif(os.name != "nt", reason="Windows 本机凭据保护")
def test_key_roundtrip(tmp_path):
    path = tmp_path / "trial.dpapi"
    with patch.object(auth, "location", return_value=path):
        auth.save(f"{ORIGIN}/project/{PROJECT}/settings?query=ignored", FAKE)
        assert FAKE.encode() not in path.read_bytes()
        assert auth.load() == CREDS[:3]
        auth.save(f"{ORIGIN}/project/{PROJECT}", FAKE, PUBLIC)
        assert auth.load() == CREDS and PUBLIC.encode() not in path.read_bytes()
        auth.save(f"{ORIGIN}/project/{PROJECT}", FAKE * 5, PUBLIC)
        assert auth.load() == CREDS
        with pytest.raises(ValueError):
            auth.save(f"{ORIGIN}/project/{PROJECT}", FAKE + FAKE + "different", PUBLIC)
        assert auth.load() == CREDS


@pytest.mark.parametrize("field,value", [("text", "marker"), ("name", "marker"), ("count", "marker"),
                                         ("session", "marker"), ("parent_id", "marker"), ("duration_ns", None)])
def test_reject_unexpected_values(sample, field, value):
    rows = deepcopy(sample)
    rows[0][field] = value
    with pytest.raises(ValueError):
        wire.encode(rows)


def test_local_presentation_checks_stay_local(sample):
    save = next(row for row in sample if (row["kind"], row["name"]) == ("presentation", "save"))
    assert "issues" not in save
    assert "metadata.issues" not in json.dumps(wire.encode(sample))
    rows = deepcopy(sample)
    next(row for row in rows if row["kind"] == "presentation")["issues"] = 0
    with pytest.raises(ValueError):
        wire.encode(rows)


def test_queue_and_query(sample):
    observed = {}
    actions = []
    attempts = []

    def transport(req):
        assert req.url.host == "jp.cloud.langfuse.com"
        assert req.headers["authorization"] == "Basic " + base64.b64encode(f"{PUBLIC}:{FAKE}".encode()).decode()
        actions.append(req.method)
        if req.url.path == "/api/public/projects":
            return httpx.Response(200, json={"data": [{"id": PROJECT, "name": "PaperLens-4C"}]})
        if req.method == "POST":
            assert req.url.path == "/api/public/otel/v1/traces"
            assert req.headers["x-langfuse-ingestion-version"] == "4"
            for marker in [FAKE, PUBLIC, "cedar", "only-a-test-key", "api.example", "paper.pdf",
                           "private-secret", "model_name", "user_id", "run_id", "session_id",
                           "langfuse.observation.input", "langfuse.observation.output"]:
                assert marker.encode() not in req.content
            payload = json.loads(req.content)
            for span in payload["resourceSpans"][0]["scopeSpans"][0]["spans"]:
                attrs = {x["key"]: x["value"]["stringValue"] for x in span["attributes"]}
                observed.setdefault(span["traceId"], []).append({
                    "id": span["spanId"], "parentObservationId": span.get("parentSpanId"),
                    "traceId": span["traceId"], "projectId": PROJECT, "name": span["name"],
                    "sessionId": attrs["langfuse.session.id"], "environment": attrs["langfuse.environment"],
                    "type": attrs["langfuse.observation.type"].upper(),
                    "traceName": attrs["langfuse.trace.name"],
                    "metadata": {"source": attrs["langfuse.observation.metadata.source"],
                                 "cache_hit": attrs.get("langfuse.observation.metadata.cache_hit")},
                    "usageDetails": json.loads(attrs.get("langfuse.observation.usage_details", "{}")),
                })
            return httpx.Response(200, json={"partialSuccess": {"rejectedSpans": "0"}})
        assert req.url.path == "/api/public/v2/observations"
        tid = req.url.params["traceId"]
        attempts.append(tid)
        return httpx.Response(200, json={"data": observed[tid] if attempts.count(tid) > 1 else []})

    async def demo():
        async with cloud.connect(CREDS, transport=httpx.MockTransport(transport)) as client:
            await cloud.preflight(client, PROJECT)
            exporter = cloud.TestExporter()
            assert exporter.offer(sample)
            assert not exporter.offer(sample) and exporter.dropped == 1
            await exporter.deliver(client)
            receipt = cloud.expected(sample)
            await cloud.verify(client, PROJECT, receipt, delays=(0, 0))
            assert actions.count("POST") == 1 and len(attempts) == 4
            first = next(iter(observed.values()))[0]
            first["parentObservationId"] = "mismatch"
            with pytest.raises(cloud.CloudError):
                await cloud.verify(client, PROJECT, receipt, delays=(0,))
            assert actions.count("POST") == 1

    asyncio.run(demo())


@pytest.mark.parametrize("reason", ["timeout", "partial", "redirect", "denied"])
def test_never_resend_on_failure(sample, reason):
    calls = []

    def transport(req):
        calls.append(req.method)
        if reason == "timeout":
            raise httpx.ReadTimeout("private-secret")
        if reason == "partial":
            return httpx.Response(200, json={"partialSuccess": {"rejectedSpans": 1}})
        if reason == "redirect":
            return httpx.Response(307, headers={"Location": "https://example.org/"})
        return httpx.Response(403, json={"message": "private-secret"})

    async def run():
        exporter = cloud.TestExporter()
        assert exporter.offer(sample)
        async with cloud.connect(CREDS, transport=httpx.MockTransport(transport)) as client:
            with pytest.raises((cloud.CloudError, httpx.ReadTimeout)):
                await exporter.deliver(client)
            with pytest.raises(asyncio.QueueEmpty):
                await exporter.deliver(client)
        assert calls == ["POST"]

    asyncio.run(run())


def test_project_mismatch_never_uploads():
    def transport(req):
        assert req.method == "GET"
        return httpx.Response(200, json={"data": [{"id": PROJECT, "name": "unrelated"}]})

    async def scenario():
        async with cloud.connect(CREDS, transport=httpx.MockTransport(transport)) as client:
            with pytest.raises(cloud.CloudError):
                await cloud.preflight(client, PROJECT)

    asyncio.run(scenario())


def test_upload_then_restart_only_reads(sample, tmp_path, monkeypatch):
    """超时后只按本机核对清单查询，不再发送 OTLP 数据。"""
    receipt = cloud.expected(sample)
    writes = []
    reads = []
    check_path = tmp_path / "fake-key"
    monkeypatch.setattr(auth, "location", lambda: check_path)

    def transport(req):
        if req.url.path == "/api/public/projects":
            return httpx.Response(200, json={"data": [{"id": PROJECT, "name": "PaperLens-4C"}]})
        if req.url.path == "/api/public/v2/metrics":
            query = json.loads(req.url.params["query"])
            assert query["view"] == "billable-units" and query["filters"][0]["value"] == wire.ENVIRONMENT
            return httpx.Response(200, json={"data": [{"unitType": key, "count_count": value}
                for key, value in [("trace", 2), ("observation", 27)]] if writes else []})
        if req.method == "POST":
            writes.append(req.method)
            raise httpx.ReadTimeout("timeout")
        tid = req.url.params["traceId"]
        reads.append(tid)
        trace = receipt["traces"][tid]
        root = next(name for parent, name, kind in trace["nodes"].values() if not parent)
        rows = [{"projectId": PROJECT, "id": sid, "sessionId": trace["session"], "traceId": tid,
                 "traceName": wire.TRACES[root.split("/")[-1]],
                 "metadata": {"source": "synthetic", "cache_hit": name == "tool/inspect_paper"},
                 "environment": wire.ENVIRONMENT, "name": name, "type": kind,
                 "parentObservationId": parent, "usageDetails": {"input": 17, "output": 4, "total": 21}}
                for sid, (parent, name, kind) in trace["nodes"].items()]
        return httpx.Response(200, json={"data": rows})

    original = cloud.connect
    monkeypatch.setattr(cloud, "connect", lambda creds: original(creds, transport=httpx.MockTransport(transport)))
    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(cloud.run(CREDS, sample))
    saved = check_path.with_name("langfuse-4c-receipt.json").read_text()
    assert FAKE not in saved and "cedar" not in saved and "resourceSpans" not in saved
    assert sum(json.loads(saved)["before"].values()) == 0
    asyncio.run(cloud.run(CREDS))
    assert len(writes) == 1 and set(reads) == set(receipt["traces"])

