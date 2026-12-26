"""AutoRAG(Lite) HTTP MCP를 검색 엔진으로 쓰는 부분.

vault_search engine='autorag'일 때만 쓰인다. AutoRAG는 다른 호스트에서
볼트 사본(~/autorag/vaults/<볼트>)을 색인하므로, 결과 경로는 그 사본 기준
절대 경로다. AUTORAG_VAULT_ROOTS로 "사본 경로 → 볼트 이름"을 매핑해 볼트 기준
상대 경로로 바꾼다.

autorag.search 응답 모양(AutoRAG src/mcp/server.ts, src/mcp/mirror-tools.ts,
src/minsync/method.ts 기준):

    {"ok": true, "query": ..., "stale": bool,
     "candidateFiles": [{"source", "score", "hits", "pages"?, "sections"?, "preview"}],
     "results": [{"number", "source", "method", "score", "metadata", "content"}],
     "unsearched": [...], "diagnostics": [...]}

- ``source``는 원본 파일의 realpath(물리 절대 경로)다.
- ``metadata.virtualPath``는 "/<루트 폴더 이름>/<상대 경로>" 꼴이다.
- 실패하면 ``isError: true``와 ``{"ok": false, "errorCode", "message"}``.

확인하지 못한 경우(다른 판의 응답 모양, 경로가 file:// 꼴 등)에 대비해 두 꼴을
모두 받아들이고, 볼트 밖으로 매핑되지 않는 결과는 버린다.
"""

from __future__ import annotations

import asyncio
import json
import posixpath
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable

VAULT_NAMES: tuple[str, ...] = ("main", "archive")
VAULT_CHOICES: tuple[str, ...] = ("main", "archive", "all")
ENGINE_CHOICES: tuple[str, ...] = ("qa", "autorag")

# 볼트 필터·Wiki 제외로 결과가 줄어드니 넉넉히 받아 온다(autorag.search topK 상한 100).
MAX_TOP_K = 100
SNIPPET_CHARS = 200

# 이 오류는 scope 없이 다시 불러도 소용없다(색인 자체 문제).
_NO_RETRY_CODES = frozenset({"index-not-ready", "stale-index", "invalid-time-window"})


class AutoragError(Exception):
    """AutoRAG를 쓰지 못한 이유(사람이 읽는 한국어 한 줄)."""


@dataclass(frozen=True)
class VaultRoot:
    path: str  # 사본의 절대 경로(POSIX), 끝 '/' 없음
    name: str  # main | archive

    @property
    def virtual_prefix(self) -> str:
        # AutoRAG planSourceRoots: 가상 경로 머리는 "/<루트 폴더 이름>"
        return "/" + posixpath.basename(self.path)


@dataclass(frozen=True)
class Hit:
    vault: str
    rel: str
    score: float | None
    snippet: str
    section: str | None


def parse_vault_roots(raw: str | None) -> tuple[VaultRoot, ...]:
    """"/경로/main-vault=main,/경로/archive-vault=archive" 을 읽는다.

    잘못된 항목이 있으면 ValueError(설정 오류는 시작할 때 드러나야 한다)."""
    if not raw or not raw.strip():
        return ()
    roots: list[VaultRoot] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        path, sep, name = item.rpartition("=")
        path, name = path.strip(), name.strip().lower()
        if not sep or not path or not name:
            raise ValueError(f"AUTORAG_VAULT_ROOTS 항목 꼴이 틀렸습니다(경로=볼트이름): {item!r}")
        if name not in VAULT_NAMES:
            raise ValueError(
                f"AUTORAG_VAULT_ROOTS의 볼트 이름은 {'|'.join(VAULT_NAMES)} 중 하나여야 합니다: {name!r}"
            )
        norm = posixpath.normpath(path.replace("\\", "/"))
        if not norm.startswith("/"):
            raise ValueError(f"AUTORAG_VAULT_ROOTS 경로는 절대 경로여야 합니다: {path!r}")
        roots.append(VaultRoot(path=norm.rstrip("/") or "/", name=name))
    return tuple(roots)


# --- 경로 매핑 ---------------------------------------------------------------


def _clean_rel(rel: str) -> str | None:
    rel = rel.replace("\\", "/").lstrip("/")
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") for p in parts):
        return None
    return rel


def _strip_file_url(source: str) -> str:
    if source.startswith("file://"):
        from urllib.parse import unquote, urlparse

        return unquote(urlparse(source).path)
    return source


def map_source(
    source: str | None, virtual_path: str | None, roots: Iterable[VaultRoot]
) -> tuple[str, str] | None:
    """결과 하나를 (볼트 이름, 볼트 기준 상대 경로)로. 볼트 밖이면 None."""
    roots = sorted(roots, key=lambda r: len(r.path), reverse=True)
    if isinstance(source, str) and source:
        src = posixpath.normpath(_strip_file_url(source).replace("\\", "/"))
        for root in roots:
            if src.startswith(root.path + "/"):
                rel = _clean_rel(src[len(root.path) + 1:])
                if rel:
                    return root.name, rel
    # 사본 폴더가 심볼릭 링크라 realpath가 달라진 경우 등: 가상 경로로 한 번 더.
    for cand in (virtual_path, source):
        if not isinstance(cand, str) or not cand.startswith("/"):
            continue
        for root in sorted(roots, key=lambda r: len(r.virtual_prefix), reverse=True):
            pfx = root.virtual_prefix
            if cand.startswith(pfx + "/"):
                rel = _clean_rel(cand[len(pfx) + 1:])
                if rel:
                    return root.name, rel
    return None


# --- 응답 해석 ---------------------------------------------------------------


def _compact(text: Any, limit: int = SNIPPET_CHARS) -> str:
    if not isinstance(text, str):
        return ""
    one = re.sub(r"\s+", " ", text).strip()
    if len(one) <= limit:
        return one
    return one[: limit - 1].rstrip() + "…"


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def extract_hits(payload: dict, roots: Iterable[VaultRoot]) -> list[Hit]:
    """파일 단위로 겹치지 않게, 순위대로. candidateFiles가 있으면 그것을 쓴다."""
    roots = tuple(roots)
    results = payload.get("results") if isinstance(payload.get("results"), list) else []
    # source → 첫 결과(가상 경로·발췌·섹션을 얻으려고)
    first_result: dict[str, dict] = {}
    for r in results:
        if isinstance(r, dict) and isinstance(r.get("source"), str):
            first_result.setdefault(r["source"], r)

    ordered: list[tuple[str, float | None, str, str | None, str | None]] = []
    candidates = payload.get("candidateFiles")
    if isinstance(candidates, list) and candidates:
        for c in candidates:
            if not isinstance(c, dict) or not isinstance(c.get("source"), str):
                continue
            r = first_result.get(c["source"], {})
            meta = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
            sections = c.get("sections") if isinstance(c.get("sections"), list) else []
            section = next((s for s in sections if isinstance(s, str) and s.strip()), None)
            ordered.append(
                (
                    c["source"],
                    _num(c.get("score")),
                    c.get("preview") if isinstance(c.get("preview"), str) else r.get("content", ""),
                    section or (meta.get("section") if isinstance(meta.get("section"), str) else None),
                    meta.get("virtualPath") if isinstance(meta.get("virtualPath"), str) else None,
                )
            )
    else:
        for r in results:
            if not isinstance(r, dict) or not isinstance(r.get("source"), str):
                continue
            meta = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
            ordered.append(
                (
                    r["source"],
                    _num(r.get("score")),
                    r.get("content", ""),
                    meta.get("section") if isinstance(meta.get("section"), str) else None,
                    meta.get("virtualPath") if isinstance(meta.get("virtualPath"), str) else None,
                )
            )

    hits: list[Hit] = []
    seen: set[tuple[str, str]] = set()
    for source, score, snippet, section, virtual in ordered:
        mapped = map_source(source, virtual, roots)
        if mapped is None or mapped in seen:
            continue
        seen.add(mapped)
        hits.append(Hit(mapped[0], mapped[1], score, _compact(snippet), section))
    return hits


def filter_hits(
    hits: Iterable[Hit],
    vault: str,
    include_wiki: bool,
    main_readable: Callable[[str], bool] | None = None,
) -> list[Hit]:
    out: list[Hit] = []
    for h in hits:
        if vault != "all" and h.vault != vault:
            continue
        if not include_wiki and (h.rel == "Wiki" or h.rel.startswith("Wiki/")):
            continue
        if h.vault == "main" and main_readable is not None and not main_readable(h.rel):
            continue
        out.append(h)
    return out


def display_path(hit: Hit) -> str:
    return hit.rel if hit.vault == "main" else f"{hit.vault}:{hit.rel}"


def _title(rel: str) -> str:
    name = posixpath.basename(rel)
    stem, ext = posixpath.splitext(name)
    return stem if ext.lower() == ".md" and stem else name


def format_hits(hits: list[Hit], vault: str, stale: bool = False) -> str:
    lines = [f"검색 엔진: AutoRAG (볼트: {vault})"]
    if stale:
        lines.append("주의: AutoRAG 색인이 최신이 아닐 수 있습니다(갱신 대기 중).")
    if not hits:
        lines.append("(결과 없음)")
        return "\n".join(lines)
    for i, h in enumerate(hits, start=1):
        title = _title(h.rel)
        if h.section and h.section != title:
            title = f"{title} › {h.section}"
        score = f" (점수 {h.score:.3f})" if h.score is not None else ""
        lines.append(f"{i}. {title}{score}")
        if h.vault == "main":
            lines.append(f"   경로: {display_path(h)}")
        else:
            lines.append(f"   경로: {display_path(h)} (읽기 미지원: vault_read로 열 수 없습니다)")
        if h.snippet:
            lines.append(f"   발췌: {h.snippet}")
    return "\n".join(lines)


# --- MCP 호출 ----------------------------------------------------------------


def make_client(url: str, token: str | None, timeout: float):
    """AutoRAG HTTP MCP 클라이언트(streamable HTTP, Bearer 토큰)."""
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    transport = StreamableHttpTransport(url, headers=headers)
    return Client(transport, timeout=timeout)


def _payload_from_result(result: Any) -> dict:
    # MCP SDK v2는 snake_case(structured_content), 그 전 판은 camelCase.
    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return data
    raise AutoragError("AutoRAG 응답을 해석하지 못했습니다(JSON 아님)")


def _tool_error(payload: dict) -> tuple[str, str]:
    code = str(payload.get("errorCode") or "error")
    msg = str(payload.get("message") or "알 수 없는 오류")
    return code, msg


class _ToolFailed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


async def _call_once(client, query: str, top_k: int, scope: str | None) -> dict:
    args: dict[str, Any] = {"query": query, "topK": top_k}
    if scope:
        args["scope"] = scope
    result = await client.call_tool_mcp("autorag.search", args)
    payload = _payload_from_result(result)
    if hasattr(result, "is_error"):
        is_error = bool(result.is_error)
    else:
        is_error = bool(getattr(result, "isError", False))
    if is_error or payload.get("ok") is False:
        code, msg = _tool_error(payload)
        raise _ToolFailed(code, msg)
    return payload


def _has_results(payload: dict) -> bool:
    for key in ("candidateFiles", "results"):
        value = payload.get(key)
        if isinstance(value, list) and value:
            return True
    return False


ClientFactory = Callable[[str, "str | None", float], Any]


async def search(
    url: str,
    token: str | None,
    query: str,
    top_k: int,
    scope: str | None,
    timeout: float,
    client_factory: ClientFactory | None = None,
) -> dict:
    """autorag.search를 한 번(scope가 거절되면 scope 없이 한 번 더) 부른다.

    무엇이든 실패하면 AutoragError(이유 한 줄)."""
    factory = client_factory or make_client

    async def _run() -> dict:
        client = factory(url, token, timeout)
        async with client:
            try:
                payload = await _call_once(client, query, top_k, scope)
            except _ToolFailed as e:
                if scope is None or e.code in _NO_RETRY_CODES:
                    raise
                # scope 경로를 AutoRAG가 받지 않으면(설정의 검색 경로와 다름 등)
                # scope 없이 더 많이 받아 와서 결과 경로로 거른다.
                return await _call_once(client, query, MAX_TOP_K, None)
            if scope is not None and not _has_results(payload):
                # AutoRAG(resolveSearchScope)는 검색 루트 밖의 절대 경로 scope를
                # 오류 없이 그대로 넘겨 결과가 0개가 된다. AUTORAG_VAULT_ROOTS와
                # AutoRAG 설정의 검색 경로가 어긋났을 때 조용히 빈 결과를 내지 않도록
                # scope 없이 한 번 더 받아 결과 경로로 거른다.
                return await _call_once(client, query, MAX_TOP_K, None)
            return payload

    try:
        return await asyncio.wait_for(_run(), timeout=timeout)
    except AutoragError:
        raise
    except _ToolFailed as e:
        raise AutoragError(f"AutoRAG 도구 오류 {e.code}: {_redact(e.message, token)}") from None
    except (asyncio.TimeoutError, TimeoutError):
        raise AutoragError(f"시간 초과({timeout:g}초)") from None
    except Exception as e:  # noqa: BLE001 - 연결 거부·401 등 모두 넘어가기 사유
        raise AutoragError(_describe_exception(e, token)) from None


def _describe_exception(exc: BaseException, token: str | None) -> str:
    # ExceptionGroup(anyio TaskGroup)이면 안쪽 첫 오류를 꺼낸다.
    inner = exc
    for _ in range(5):
        subs = getattr(inner, "exceptions", None)
        if subs:
            inner = subs[0]
        else:
            break
    text = f"{type(inner).__name__}: {inner}".strip()
    low = text.lower()
    if "401" in low or "unauthorized" in low:
        prefix = "인증 실패(401)"
    elif "403" in low or "forbidden" in low:
        prefix = "접근 거부(403)"
    elif "connect" in low or "refused" in low:
        prefix = "연결 실패"
    elif "timeout" in low or "timed out" in low:
        prefix = "시간 초과"
    else:
        prefix = "호출 실패"
    return _redact(f"{prefix} — {text}", token)[:300]


def _redact(text: str, token: str | None) -> str:
    if token:
        text = text.replace(token, "<토큰>")
    return text


async def run_search(
    *,
    url: str | None,
    token: str | None,
    roots: tuple[VaultRoot, ...],
    timeout: float,
    query: str,
    limit: int,
    vault: str,
    include_wiki: bool,
    main_readable: Callable[[str], bool] | None = None,
    client_factory: ClientFactory | None = None,
) -> str:
    """AutoRAG로 찾아서 형식 맞춘 글을 돌려준다. 실패하면 AutoragError."""
    if not url:
        raise AutoragError("AUTORAG_MCP_URL이 설정되지 않았습니다")
    if not roots:
        raise AutoragError("AUTORAG_VAULT_ROOTS가 비어 있어 결과 경로를 볼트 경로로 바꿀 수 없습니다")
    scope: str | None = None
    if vault != "all":
        mine = [r for r in roots if r.name == vault]
        if not mine:
            raise AutoragError(f"AUTORAG_VAULT_ROOTS에 {vault} 볼트 경로가 없습니다")
        # 같은 이름의 루트가 여럿이면 scope 하나로 좁힐 수 없으니 경로 필터에만 맡긴다.
        scope = mine[0].path if len(mine) == 1 else None
    top_k = min(MAX_TOP_K, max(limit * 3, limit + 10))
    if vault != "all" and scope is None:
        top_k = MAX_TOP_K
    payload = await search(url, token, query, top_k, scope, timeout, client_factory)
    hits = filter_hits(extract_hits(payload, roots), vault, include_wiki, main_readable)
    return format_hits(hits[:limit], vault, stale=payload.get("stale") is True)


__all__ = [
    "AutoragError",
    "ENGINE_CHOICES",
    "Hit",
    "VAULT_CHOICES",
    "VaultRoot",
    "extract_hits",
    "filter_hits",
    "format_hits",
    "make_client",
    "map_source",
    "parse_vault_roots",
    "run_search",
    "search",
]
