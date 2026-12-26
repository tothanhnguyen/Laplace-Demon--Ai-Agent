"""SyncHttpxAdapter/TavilyClient: HTTP status mapping, bounded bodies, malformed payloads."""

import httpx
import pytest

from laplace.config import Settings
from laplace.services.budget import TurnBudget
from laplace.services.web import SyncHttpxAdapter, TavilyClient
from laplace.tools.base import ToolFailure


def _adapter(handler, **kwargs) -> SyncHttpxAdapter:
    async def async_handler(request):
        return handler(request)

    return SyncHttpxAdapter(transport=httpx.MockTransport(async_handler), **kwargs)


def _post(adapter, timeout=5.0):
    return adapter.post_json("https://api.test/x", headers={}, payload={}, timeout_seconds=timeout)


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [(400, "invalid_input", False), (401, "configuration_error", False),
     (403, "configuration_error", False), (408, "timeout", True), (504, "timeout", True),
     (429, "upstream_error", True), (503, "upstream_error", True), (418, "upstream_error", False)],
)
def test_status_codes_map_to_error_classes(status, code, retryable) -> None:
    with _adapter(lambda _r: httpx.Response(status, json={})) as adapter:
        with pytest.raises(ToolFailure) as info:
            _post(adapter)
    assert info.value.error_code == code and info.value.retryable is retryable


def test_bodies_are_bounded_and_must_be_json_objects() -> None:
    with _adapter(lambda _r: httpx.Response(200, content=b"x" * 50), max_response_bytes=10) as a:
        with pytest.raises(ToolFailure, match="too large"):
            _post(a)
    with _adapter(lambda _r: httpx.Response(200, content=b"not json")) as a:
        with pytest.raises(ToolFailure, match="malformed"):
            _post(a)
    with _adapter(lambda _r: httpx.Response(200, json=[1, 2])) as a:
        with pytest.raises(ToolFailure, match="malformed"):
            _post(a)
    with pytest.raises(ValueError):
        SyncHttpxAdapter(max_response_bytes=0)


def test_transport_errors_and_bad_timeouts() -> None:
    def boom(_request):
        raise httpx.ConnectError("down")

    with _adapter(boom) as adapter:
        with pytest.raises(ToolFailure) as info:
            _post(adapter)
    assert info.value.error_code == "upstream_error" and info.value.retryable
    with _adapter(lambda _r: httpx.Response(200, json={})) as adapter:
        for timeout in (0, float("inf"), -1):
            with pytest.raises(ToolFailure) as bad:
                _post(adapter, timeout)
            assert bad.value.error_code == "configuration_error"


def _client(handler) -> TavilyClient:
    return TavilyClient("secret", 5, budget=TurnBudget(settings=Settings(_env_file=None)),
                        adapter=_adapter(handler))


@pytest.mark.parametrize(
    "raw",
    [["not a dict"], [{"title": 1, "url": "https://a.test", "content": "c"}],
     [{"title": "t", "url": "https://a.test", "content": "c", "score": True}]],
)
def test_malformed_search_results_are_rejected(raw) -> None:
    with _client(lambda _r: httpx.Response(200, json={"results": raw})) as client:
        with pytest.raises(ToolFailure, match="malformed search"):
            client.search("q", max_results=3, topic="general")
    with _client(lambda _r: httpx.Response(200, json={"results": "x"})) as client:
        with pytest.raises(ToolFailure, match="malformed search"):
            client.search("q", max_results=3, topic="general")


def test_non_finite_scores_are_malformed() -> None:
    with pytest.raises(ToolFailure, match="malformed search"):
        TavilyClient._parse_search_result(
            {"title": "t", "url": "https://a.test", "content": "c", "score": float("nan")}
        )


def test_search_skips_private_urls_dedupes_and_caps_results() -> None:
    results = [
        {"title": "a", "url": "http://localhost/x", "content": "private"},
        {"title": " A  B ", "url": "https://a.test/p", "content": " c  d ", "score": 0.5},
        {"title": "dup", "url": "https://a.test/p", "content": "again"},
        {"title": "b", "url": "https://b.test/", "content": "e"},
        {"title": "c", "url": "https://c.test/", "content": "f"},
    ]
    with _client(lambda _r: httpx.Response(200, json={"results": results})) as client:
        found = client.search("q", max_results=2, topic="general")
    assert [r.url for r in found] == ["https://a.test/p", "https://b.test/"]
    assert found[0].title == "A B" and found[0].content == "c d" and found[0].score == 0.5


def test_extract_handles_empty_and_malformed_payloads() -> None:
    payload = {"results": [{"url": "https://a.test/p", "raw_content": "  "}], "failed_results": []}
    with _client(lambda _r: httpx.Response(200, json=payload)) as client:
        with pytest.raises(ToolFailure, match="could not extract"):
            client.extract(("https://a.test/p",), query="q", chunks_per_source=1)
    with _client(lambda _r: httpx.Response(200, json={"results": [{"url": 1}]})) as client:
        with pytest.raises(ToolFailure, match="malformed extract"):
            client.extract(("https://a.test/p",), query="q", chunks_per_source=1)
    with _client(lambda _r: httpx.Response(200, json={"results": {}})) as client:
        with pytest.raises(ToolFailure, match="malformed extract"):
            client.extract(("https://a.test/p",), query="q", chunks_per_source=1)
    good = {"results": [{"url": "https://a.test/p", "raw_content": " text "},
                        {"url": "http://127.0.0.1/", "raw_content": "private"}]}
    with _client(lambda _r: httpx.Response(200, json=good)) as client:
        found = client.extract(("https://a.test/p",), query="q", chunks_per_source=1)
    assert [(r.url, r.content) for r in found] == [("https://a.test/p", "text")]
