"""vault_search의 AutoRAG 엔진 시험. 네트워크 없이 가짜 AutoRAG 응답을 쓴다.

- 경로 매핑(사본 절대 경로 → 볼트 상대 경로, archive: 머리)
- vault 필터(main / archive / all)와 scope 전달
- include_wiki=false면 Wiki/ 제외
- 실패(연결 거부·시간 초과·401·도구 오류) 시 qa로 넘어가기
- 기본 동작(엔진 qa + main)은 그대로
"""

from __future__ import annotations

import asyncio
import json
import socket
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP

import vault_mcp.autorag as autorag
import vault_mcp.external as external
from vault_mcp.config import Config
from vault_mcp.server import build_server

T_ROOT = "/srv/autorag/vaults/main-vault"
S_ROOT = "/srv/autorag/vaults/archive-vault"
ROOTS_ENV = f"{T_ROOT}=main,{S_ROOT}=archive"
FAKE_TOKEN = "fake-token-for-tests-only-0123456789abcdef"


def _payload(result):
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return result.content[0].text


def _search_payload(*files: tuple[str, float, str], stale: bool = False) -> dict:
    """AutoRAG autorag.search 응답 꼴(candidateFiles + results)."""
    results = []
    candidates = []
    for i, (source, score, text) in enumerate(files, start=1):
        root = T_ROOT if source.startswith(T_ROOT) else S_ROOT
        virtual = "/" + root.rsplit("/", 1)[1] + source[len(root):]
        results.append(
            {
                "number": i,
                "source": source,
                "method": "minsync",
                "score": score,
                "metadata": {"method": "minsync", "virtualPath": virtual},
                "content": text,
            }
        )
        candidates.append(
            {"source": source, "score": score, "hits": 1, "preview": text[:180]}
        )
    return {
        "ok": True,
        "query": "q",
        "stale": stale,
        "candidateFiles": candidates,
        "results": results,
        "unsearched": [],
        "diagnostics": [],
    }


MIXED = _search_payload(
    (f"{T_ROOT}/30-Resources/AI/에이전트 설계.md", 0.95, "에이전트   설계\n본문 발췌"),
    (f"{S_ROOT}/문서/2026/예시.md", 0.90, "예시 원고"),
    (f"{T_ROOT}/Wiki/topics/에이전트.md", 0.85, "위키 요약"),
    (f"{T_ROOT}/Wiki/_maps/link-map.md", 0.80, "색인 덤프"),
    ("/somewhere/else/outside.md", 0.70, "볼트 밖"),
    (f"{T_ROOT}/10-Projects/회의록.md", 0.60, "회의록 발췌"),
)


class FakeAutorag:
    """client_factory 자리에 끼워 넣는 가짜. 부른 인자를 기록한다."""

    def __init__(self, payload=None, *, error=None, tool_error=None, delay=0.0,
                 fail_with_scope=False, empty_with_scope=False):
        self.payload = payload if payload is not None else MIXED
        self.error = error
        self.tool_error = tool_error
        self.delay = delay
        self.fail_with_scope = fail_with_scope
        self.empty_with_scope = empty_with_scope
        self.calls: list[dict] = []
        self.factory_args: list[tuple] = []

    def __call__(self, url, token, timeout):
        self.factory_args.append((url, token, timeout))
        return _FakeClient(self)


class _FakeClient:
    def __init__(self, owner: FakeAutorag):
        self.owner = owner

    async def __aenter__(self):
        if self.owner.error is not None:
            raise self.owner.error
        return self

    async def __aexit__(self, *exc):
        return False

    async def call_tool_mcp(self, name, args):
        self.owner.calls.append({"name": name, **args})
        if self.owner.delay:
            await asyncio.sleep(self.owner.delay)
        if self.owner.tool_error or (self.owner.fail_with_scope and "scope" in args):
            code = self.owner.tool_error or "search-failed"
            body = {"ok": False, "errorCode": code, "message": "invalid-retrieval-scope"}
            return SimpleNamespace(
                is_error=True,
                structuredContent=body,
                content=[SimpleNamespace(text=json.dumps(body))],
            )
        payload = self.owner.payload
        if self.owner.empty_with_scope and "scope" in args:
            # AutoRAG는 검색 루트 밖 절대 경로 scope를 오류 없이 받아 빈 결과를 낸다.
            payload = _search_payload()
        return SimpleNamespace(
            is_error=False,
            structuredContent=None,  # content의 JSON 글로도 읽어야 한다
            content=[SimpleNamespace(text=json.dumps(payload, ensure_ascii=False))],
        )


ROOTS = autorag.parse_vault_roots(ROOTS_ENV)


async def _run(fake, vault="main", include_wiki=False, limit=8, readable=None):
    return await autorag.run_search(
        url="http://127.0.0.1:18765/mcp",
        token=FAKE_TOKEN,
        roots=ROOTS,
        timeout=2,
        query="에이전트",
        limit=limit,
        vault=vault,
        include_wiki=include_wiki,
        main_readable=readable,
        client_factory=fake,
    )


# --- 설정 -------------------------------------------------------------------


def test_parse_vault_roots():
    roots = autorag.parse_vault_roots(ROOTS_ENV + ",")
    assert [(r.path, r.name) for r in roots] == [(T_ROOT, "main"), (S_ROOT, "archive")]
    assert roots[0].virtual_prefix == "/main-vault"
    assert autorag.parse_vault_roots("") == ()
    with pytest.raises(ValueError):
        autorag.parse_vault_roots("/x=other")
    with pytest.raises(ValueError):
        autorag.parse_vault_roots("relative/path=main")
    with pytest.raises(ValueError):
        autorag.parse_vault_roots("/no-name")


def test_config_defaults_and_validation(tmp_path):
    cfg = Config.from_env({"VAULT_PATH": str(tmp_path)})
    assert cfg.vault_search_engine == "qa"
    assert cfg.autorag_mcp_url is None
    assert cfg.autorag_vault_roots == ()
    assert cfg.autorag_timeout == 15.0

    cfg = Config.from_env(
        {
            "VAULT_PATH": str(tmp_path),
            "VAULT_SEARCH_ENGINE": "AutoRAG",
            "AUTORAG_MCP_URL": "http://127.0.0.1:18765/mcp",
            "AUTORAG_MCP_TOKEN": FAKE_TOKEN,
            "AUTORAG_VAULT_ROOTS": ROOTS_ENV,
            "AUTORAG_TIMEOUT": "7.5",
        }
    )
    assert cfg.vault_search_engine == "autorag"
    assert cfg.autorag_vault_roots == ROOTS
    assert cfg.autorag_timeout == 7.5

    for bad in ({"VAULT_SEARCH_ENGINE": "bm25"}, {"AUTORAG_VAULT_ROOTS": "/x=nope"},
                {"AUTORAG_TIMEOUT": "abc"}, {"AUTORAG_TIMEOUT": "0"}):
        with pytest.raises(RuntimeError):
            Config.from_env({"VAULT_PATH": str(tmp_path), **bad})


# --- 경로 매핑 ---------------------------------------------------------------


def test_map_source_physical_virtual_and_outside():
    assert autorag.map_source(f"{T_ROOT}/a/b.md", None, ROOTS) == ("main", "a/b.md")
    assert autorag.map_source(f"{S_ROOT}/s.md", None, ROOTS) == ("archive", "s.md")
    # 사본 폴더가 심볼릭 링크라 realpath가 다를 때: 가상 경로로 매핑
    assert autorag.map_source("/mnt/real/x.md", "/main-vault/x.md", ROOTS) == ("main", "x.md")
    assert autorag.map_source(f"file://{T_ROOT}/a%20b.md", None, ROOTS) == ("main", "a b.md")
    assert autorag.map_source("/somewhere/else.md", None, ROOTS) is None
    # 루트 자체, 이름만 같은 이웃 폴더, 빠져나가기는 거른다
    assert autorag.map_source(T_ROOT, None, ROOTS) is None
    assert autorag.map_source(T_ROOT + "-old/x.md", None, ROOTS) is None
    assert autorag.map_source(f"{T_ROOT}/../archive-vault/x.md", None, ROOTS) == ("archive", "x.md")


async def test_main_paths_are_vault_relative_and_archive_prefixed():
    out = await _run(FakeAutorag(), vault="all")
    lines = out.splitlines()
    assert lines[0] == "검색 엔진: AutoRAG (볼트: all)"
    assert "   경로: 30-Resources/AI/에이전트 설계.md" in lines
    assert any(
        l.startswith("   경로: archive:문서/2026/예시.md") and "읽기 미지원" in l for l in lines
    )
    assert "1. 에이전트 설계 (점수 0.950)" in lines
    # 발췌는 한 줄로 줄인다
    assert "   발췌: 에이전트 설계 본문 발췌" in lines
    # 볼트 밖 결과는 버린다
    assert "outside" not in out and "/somewhere" not in out
    # 절대 경로가 새지 않는다
    assert "/srv/autorag" not in out


# --- vault 필터 · scope --------------------------------------------------------


async def test_vault_main_filters_and_passes_scope():
    fake = FakeAutorag()
    out = await _run(fake, vault="main")
    assert "archive:" not in out
    assert "30-Resources/AI/에이전트 설계.md" in out
    assert "10-Projects/회의록.md" in out
    assert fake.calls[0]["name"] == "autorag.search"
    assert fake.calls[0]["scope"] == T_ROOT
    assert fake.calls[0]["query"] == "에이전트"
    assert fake.calls[0]["topK"] >= 8
    assert fake.factory_args[0] == ("http://127.0.0.1:18765/mcp", FAKE_TOKEN, 2)


async def test_vault_archive_only():
    fake = FakeAutorag()
    out = await _run(fake, vault="archive")
    assert fake.calls[0]["scope"] == S_ROOT
    assert "archive:문서/2026/예시.md" in out
    assert "30-Resources" not in out and "회의록" not in out


async def test_vault_all_sends_no_scope():
    fake = FakeAutorag()
    await _run(fake, vault="all")
    assert "scope" not in fake.calls[0]


async def test_scope_rejected_retries_without_scope_and_filters():
    fake = FakeAutorag(fail_with_scope=True)
    out = await _run(fake, vault="archive")
    assert len(fake.calls) == 2
    assert "scope" in fake.calls[0] and "scope" not in fake.calls[1]
    assert fake.calls[1]["topK"] == autorag.MAX_TOP_K
    assert "archive:문서/2026/예시.md" in out
    assert "30-Resources" not in out


async def test_scope_mismatch_empty_result_retries_without_scope():
    # AUTORAG_VAULT_ROOTS와 AutoRAG 검색 경로가 어긋나 scope 결과가 비면 scope 없이 다시 찾는다.
    fake = FakeAutorag(empty_with_scope=True)
    out = await _run(fake, vault="main")
    assert len(fake.calls) == 2
    assert "scope" in fake.calls[0] and "scope" not in fake.calls[1]
    assert fake.calls[1]["topK"] == autorag.MAX_TOP_K
    assert "30-Resources/AI/에이전트 설계.md" in out
    assert "archive:" not in out


async def test_all_vault_empty_result_does_not_retry():
    fake = FakeAutorag(payload=_search_payload())
    out = await _run(fake, vault="all")
    assert len(fake.calls) == 1
    assert "(결과 없음)" in out


async def test_limit_applies_after_filtering():
    out = await _run(FakeAutorag(), vault="main", limit=1)
    assert "1. 에이전트 설계" in out
    assert "2. " not in out


# --- Wiki 제외 · 읽기 막힌 경로 -------------------------------------------------


async def test_wiki_excluded_by_default_and_included_on_request():
    out = await _run(FakeAutorag(), vault="main")
    assert "Wiki/" not in out
    out = await _run(FakeAutorag(), vault="main", include_wiki=True)
    assert "Wiki/topics/에이전트.md" in out


async def test_unreadable_main_paths_are_dropped():
    def readable(rel):
        return not rel.startswith("Wiki/_maps/")

    out = await _run(FakeAutorag(), vault="main", include_wiki=True, readable=readable)
    assert "Wiki/topics/에이전트.md" in out
    assert "Wiki/_maps" not in out


async def test_results_only_payload_and_stale_flag():
    payload = _search_payload((f"{T_ROOT}/01-Inbox/메모.md", 0.5, "메모"), stale=True)
    payload.pop("candidateFiles")
    out = await _run(FakeAutorag(payload), vault="main")
    assert "01-Inbox/메모.md" in out
    assert "최신이 아닐 수" in out


async def test_empty_result_message():
    out = await _run(FakeAutorag(_search_payload()), vault="main")
    assert out.splitlines() == ["검색 엔진: AutoRAG (볼트: main)", "(결과 없음)"]


# --- 실패 사유 ---------------------------------------------------------------


async def test_failure_reasons():
    with pytest.raises(autorag.AutoragError, match="연결 실패"):
        await _run(FakeAutorag(error=ConnectionRefusedError("Connection refused")))
    with pytest.raises(autorag.AutoragError, match="401"):
        await _run(FakeAutorag(error=RuntimeError(f"HTTP 401 Unauthorized {FAKE_TOKEN}")))
    with pytest.raises(autorag.AutoragError, match="시간 초과"):
        await _run(FakeAutorag(delay=5))
    with pytest.raises(autorag.AutoragError, match="index-not-ready"):
        await _run(FakeAutorag(tool_error="index-not-ready"))
    # 토큰 원문은 이유에 남기지 않는다
    try:
        await _run(FakeAutorag(error=RuntimeError(f"HTTP 401 Unauthorized {FAKE_TOKEN}")))
    except autorag.AutoragError as e:
        assert FAKE_TOKEN not in str(e)


async def test_index_not_ready_does_not_retry_without_scope():
    fake = FakeAutorag(tool_error="index-not-ready")
    with pytest.raises(autorag.AutoragError):
        await _run(fake, vault="main")
    assert len(fake.calls) == 1


async def test_real_http_client_connection_refused_is_reported():
    """진짜 StreamableHttpTransport로, 아무도 듣지 않는 로컬 포트에 붙여 본다."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(autorag.AutoragError):
        await autorag.search(
            f"http://127.0.0.1:{port}/mcp", FAKE_TOKEN, "q", 8, None, timeout=5
        )


def test_make_client_sends_bearer_header():
    client = autorag.make_client("http://127.0.0.1:18765/mcp", FAKE_TOKEN, 3)
    assert client.transport.headers["Authorization"] == f"Bearer {FAKE_TOKEN}"


async def test_against_in_memory_fastmcp_autorag():
    """진짜 MCP 왕복(메모리 안): 도구 이름 autorag.search, structuredContent 해석."""
    fake_server = FastMCP("fake-autorag")
    seen = {}

    @fake_server.tool(name="autorag.search")
    def search(query: str, topK: int = 8, scope: str | None = None) -> dict:
        seen.update(query=query, topK=topK, scope=scope)
        return MIXED

    out = await _run(lambda url, token, timeout: Client(fake_server), vault="main")
    assert seen["scope"] == T_ROOT
    assert "30-Resources/AI/에이전트 설계.md" in out


# --- vault_search 도구 전체 ------------------------------------------------------


@pytest.fixture
def qa_calls(monkeypatch):
    calls = []

    def fake_run(argv, timeout=external.DEFAULT_TIMEOUT):
        calls.append(argv)
        return 0, "qa result", ""

    monkeypatch.setattr(external, "run", fake_run)
    return calls


def _server(tmp_path, **env):
    base = {"VAULT_PATH": str(tmp_path), "FAST_SEARCH_BIN": "/bin/fast"}
    return build_server(Config.from_env({**base, **env}))


AUTORAG_ENV = {
    "AUTORAG_MCP_URL": "http://127.0.0.1:18765/mcp",
    "AUTORAG_MCP_TOKEN": FAKE_TOKEN,
    "AUTORAG_VAULT_ROOTS": ROOTS_ENV,
    "AUTORAG_TIMEOUT": "2",
}


async def _call(server, **args):
    async with Client(server) as client:
        return _payload(await client.call_tool("vault_search", {"query": "q", **args}))


async def test_default_behaviour_unchanged(tmp_path, qa_calls):
    out = await _call(_server(tmp_path))
    assert out == "qa result"
    assert qa_calls == [["/bin/fast", "q", "-n", "8"]]
    out = await _call(_server(tmp_path), include_wiki=True, limit=3, engine="qa", vault="main")
    assert out == "qa result"
    assert qa_calls[-1] == ["/bin/fast", "q", "-n", "3", "--include-wiki"]


async def test_qa_engine_refuses_archive_and_notes_all(tmp_path, qa_calls):
    out = await _call(_server(tmp_path), vault="archive")
    assert "engine='autorag'" in out and "qa result" not in out
    assert qa_calls == []
    out = await _call(_server(tmp_path), vault="all")
    assert out.startswith("qa 엔진은 main 볼트만")
    assert out.endswith("qa result")


async def test_autorag_engine_via_tool(tmp_path, qa_calls, monkeypatch):
    fake = FakeAutorag()
    monkeypatch.setattr(autorag, "make_client", fake)
    out = await _call(_server(tmp_path, **AUTORAG_ENV), engine="autorag", vault="all")
    assert out.startswith("검색 엔진: AutoRAG (볼트: all)")
    assert "archive:문서/2026/예시.md" in out
    assert "Wiki/" not in out
    assert qa_calls == []


async def test_config_default_engine_autorag(tmp_path, qa_calls, monkeypatch):
    monkeypatch.setattr(autorag, "make_client", FakeAutorag())
    out = await _call(_server(tmp_path, VAULT_SEARCH_ENGINE="autorag", **AUTORAG_ENV))
    assert out.startswith("검색 엔진: AutoRAG (볼트: main)")
    # 도구 인자로 qa를 고르면 설정 기본값보다 우선
    out = await _call(
        _server(tmp_path, VAULT_SEARCH_ENGINE="autorag", **AUTORAG_ENV), engine="qa"
    )
    assert out == "qa result"


async def test_autorag_failure_falls_back_to_qa(tmp_path, qa_calls, monkeypatch):
    monkeypatch.setattr(
        autorag, "make_client", FakeAutorag(error=ConnectionRefusedError("refused"))
    )
    out = await _call(_server(tmp_path, **AUTORAG_ENV), engine="autorag")
    first, rest = out.split("\n", 1)
    assert first.startswith("AutoRAG를 쓰지 못해 기본 검색(qa)으로 찾았습니다: ")
    assert "연결 실패" in first
    assert rest == "qa result"
    assert qa_calls == [["/bin/fast", "q", "-n", "8"]]


async def test_autorag_timeout_falls_back_and_include_wiki_forwarded(tmp_path, qa_calls, monkeypatch):
    monkeypatch.setattr(autorag, "make_client", FakeAutorag(delay=5))
    out = await _call(
        _server(tmp_path, **{**AUTORAG_ENV, "AUTORAG_TIMEOUT": "0.2"}),
        engine="autorag",
        include_wiki=True,
    )
    assert out.startswith("AutoRAG를 쓰지 못해 기본 검색(qa)으로 찾았습니다: 시간 초과")
    assert qa_calls[-1][-1] == "--include-wiki"


async def test_autorag_unconfigured_falls_back(tmp_path, qa_calls):
    out = await _call(_server(tmp_path), engine="autorag")
    assert out.startswith("AutoRAG를 쓰지 못해 기본 검색(qa)으로 찾았습니다: AUTORAG_MCP_URL")
    assert out.endswith("qa result")


async def test_autorag_failure_all_and_archive(tmp_path, qa_calls, monkeypatch):
    monkeypatch.setattr(
        autorag, "make_client", FakeAutorag(error=RuntimeError("401 Unauthorized"))
    )
    server = _server(tmp_path, **AUTORAG_ENV)
    out = await _call(server, engine="autorag", vault="all")
    assert out.startswith("AutoRAG를 쓰지 못해 기본 검색(qa)으로 찾았습니다: 인증 실패(401)")
    assert "archive 볼트 결과는 빠졌습니다" in out
    assert out.endswith("qa result")
    calls_before = len(qa_calls)
    out = await _call(server, engine="autorag", vault="archive")
    assert "AutoRAG를 쓰지 못했습니다" in out and "qa result" not in out
    assert len(qa_calls) == calls_before


async def test_autorag_drops_paths_vault_read_would_block(tmp_path, qa_calls, monkeypatch):
    monkeypatch.setattr(autorag, "make_client", FakeAutorag())
    out = await _call(_server(tmp_path, **AUTORAG_ENV), engine="autorag", include_wiki=True)
    assert "Wiki/topics/에이전트.md" in out
    assert "Wiki/_maps/link-map.md" not in out


async def test_autorag_odd_path_is_dropped_not_crash(tmp_path, qa_calls, monkeypatch):
    # 널 바이트처럼 resolve가 GuardError 아닌 ValueError를 내는 경로도 버리기만 한다.
    payload = _search_payload(
        (f"{T_ROOT}/10-Projects/bad\x00name.md", 0.9, "이상한 경로"),
        (f"{T_ROOT}/10-Projects/회의록.md", 0.6, "회의록 발췌"),
    )
    monkeypatch.setattr(autorag, "make_client", FakeAutorag(payload))
    out = await _call(_server(tmp_path, **AUTORAG_ENV), engine="autorag")
    assert out.startswith("검색 엔진: AutoRAG")
    assert "10-Projects/회의록.md" in out
    assert "bad" not in out
    assert qa_calls == []


async def test_title_mode_unchanged_and_vault_guard(tmp_path, qa_calls):
    out = await _call(_server(tmp_path, WIKI_QUERY_BIN="/bin/wq"), mode="title")
    assert out == "qa result"
    assert qa_calls[-1] == ["/bin/wq", "alias", "q", "--limit", "8"]
    out = await _call(_server(tmp_path, WIKI_QUERY_BIN="/bin/wq"), mode="title", vault="archive")
    assert "main 볼트" in out


async def test_invalid_engine_or_vault_is_rejected(tmp_path, qa_calls):
    server = _server(tmp_path)
    async with Client(server) as client:
        for bad in ({"engine": "bm25"}, {"vault": "other"}):
            res = await client.call_tool(
                "vault_search", {"query": "q", **bad}, raise_on_error=False
            )
            assert res.is_error
    assert qa_calls == []
