"""Scoped static tokens: hashed in a token file, reloaded on change, enforced
per tool (vault_write prefix, vault_exec / vault_save_url flags, secret reject).

End-to-end tests run the real HTTP app in-process (auth middleware included)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import unicodedata
from pathlib import Path

import pytest
from fastmcp.utilities.tests import asgi_server

from vault_mcp.config import Config
from vault_mcp.guards import VaultGuard
from vault_mcp.notes import write_note
from vault_mcp.scoped import (
    ScopeError,
    ScopedTokenVerifier,
    _parse_tokens,
    contains_secret,
    ensure_under_prefix,
)
from vault_mcp.server import build_server

OWNER = "owner-secret-token-0123456789"
TEAM = "team-raw-token-abcdefghijklmnop"
LOCAL = "local-raw-token-qrstuvwxyz012345"
PREFIX = "20-Areas/본부/"
SCOPE_ERR = "이 토큰은 20-Areas/본부/ 아래에만 쓸 수 있습니다"
SECRET_ERR = "비밀값으로 보이는 글이 있어 쓰지 않았습니다"


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _write_tokens(path: Path, entries: list[dict]) -> None:
    path.write_text(json.dumps({"tokens": entries}, ensure_ascii=False), encoding="utf-8")
    # Make sure the mtime visibly moves even on coarse-resolution filesystems.
    st = path.stat()
    bump = getattr(_write_tokens, "_n", 0) + 1
    _write_tokens._n = bump
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 1_000_000_000))


def _team_entry(raw: str = TEAM, **over) -> dict:
    entry = {
        "name": "hq-teams",
        "sha256": _sha(raw),
        "write_prefix": PREFIX,
        "exec": False,
        "save_url": False,
    }
    entry.update(over)
    return entry


def _local_entry() -> dict:
    return {
        "name": "hq-local",
        "sha256": _sha(LOCAL),
        "write_prefix": None,
        "exec": False,
        "save_url": False,
    }


@pytest.fixture
def vault(tmp_path):
    v = tmp_path / "vault"
    (v / "20-Areas" / "본부").mkdir(parents=True)
    (v / "10-Projects").mkdir(parents=True)
    (v / "01-Inbox").mkdir()
    return v


@pytest.fixture
def tokens_file(tmp_path):
    f = tmp_path / "tokens.json"
    _write_tokens(f, [_team_entry(), _local_entry()])
    return f


def _cfg(vault: Path, tokens_file: Path, **extra) -> Config:
    env = {
        "VAULT_PATH": str(vault),
        "MCP_AUTH_TOKEN": OWNER,
        "TOKENS_FILE": str(tokens_file),
    }
    env.update(extra)
    return Config.from_env(env)


def _payload(result):
    sc = result.structured_content
    if sc is not None:
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return result.content[0].text


async def _call(running, token: str, tool: str, args: dict):
    async with running.client(auth=token) as client:
        res = await client.call_tool(tool, args, raise_on_error=False)
    return _payload(res)


@pytest.fixture
async def running(vault, tokens_file):
    async with asgi_server(build_server(_cfg(vault, tokens_file))) as srv:
        yield srv


# --- config ---------------------------------------------------------------


def test_tokens_file_default(tmp_path):
    cfg = Config.from_env({"VAULT_PATH": str(tmp_path)})
    assert cfg.tokens_file == Path("~/.config/vault-mcp/tokens.json").expanduser()


def test_tokens_file_override(tmp_path):
    cfg = Config.from_env({"VAULT_PATH": str(tmp_path), "TOKENS_FILE": str(tmp_path / "t.json")})
    assert cfg.tokens_file == tmp_path / "t.json"


# --- verifier -------------------------------------------------------------


async def test_verifier_hashes_and_reloads(tmp_path):
    f = tmp_path / "tokens.json"
    v = ScopedTokenVerifier(f)
    assert await v.verify_token(TEAM) is None  # no file → no scoped tokens

    _write_tokens(f, [_team_entry()])
    tok = await v.verify_token(TEAM)
    assert tok is not None
    assert tok.claims["trusted"] is True
    assert tok.claims["vault_scope"] == {
        "name": "hq-teams",
        "write_prefix": PREFIX,
        "exec": False,
        "save_url": False,
    }
    # the raw token never lands in the claims
    assert TEAM not in json.dumps(tok.claims, ensure_ascii=False)
    # the hash itself is not a valid bearer
    assert await v.verify_token(_sha(TEAM)) is None

    _write_tokens(f, [_team_entry(raw="other-raw-token-zzzzzzzzzzzzzz")])
    assert await v.verify_token(TEAM) is None
    assert await v.verify_token("other-raw-token-zzzzzzzzzzzzzz") is not None


async def test_verifier_broken_file_fails_closed(tmp_path):
    f = tmp_path / "tokens.json"
    _write_tokens(f, [_team_entry()])
    v = ScopedTokenVerifier(f)
    assert await v.verify_token(TEAM) is not None
    f.write_text("{not json", encoding="utf-8")
    os.utime(f, ns=(0, f.stat().st_mtime_ns + 5_000_000_000))
    assert await v.verify_token(TEAM) is None


async def test_verifier_skips_invalid_entries(tmp_path):
    f = tmp_path / "tokens.json"
    _write_tokens(
        f,
        [
            {"name": "bad-hash", "sha256": "xyz", "write_prefix": PREFIX},
            {"name": "bad-prefix", "sha256": _sha("p1-raw-token-aaaaaaaaaaaa"), "write_prefix": "../x/"},
            {"name": "abs-prefix", "sha256": _sha("p2-raw-token-aaaaaaaaaaaa"), "write_prefix": "/etc/"},
            _team_entry(),
        ],
    )
    v = ScopedTokenVerifier(f)
    assert await v.verify_token("p1-raw-token-aaaaaaaaaaaa") is None
    assert await v.verify_token("p2-raw-token-aaaaaaaaaaaa") is None
    assert await v.verify_token(TEAM) is not None


async def test_verifier_prefix_normalised(tmp_path):
    f = tmp_path / "tokens.json"
    nfd = unicodedata.normalize("NFD", "20-Areas/본부")  # no trailing slash, NFD
    _write_tokens(f, [_team_entry(write_prefix=nfd)])
    tok = await ScopedTokenVerifier(f).verify_token(TEAM)
    assert tok.claims["vault_scope"]["write_prefix"] == PREFIX


# --- path check (pure) ----------------------------------------------------


def test_ensure_under_prefix_accepts_inside(vault):
    ensure_under_prefix(vault, vault / "20-Areas" / "본부" / "a.md", PREFIX)
    ensure_under_prefix(vault, vault / "20-Areas" / "본부" / "sub" / "a.md", PREFIX)


@pytest.mark.parametrize(
    "parts",
    [
        ("10-Projects", "x.md"),
        ("20-Areas", "본부x", "a.md"),  # sibling sharing the prefix string
        ("20-Areas", "a.md"),
        ("20-Areas", unicodedata.normalize("NFD", "본부"), "a.md"),  # NFD
    ],
)
def test_ensure_under_prefix_rejects(vault, parts):
    with pytest.raises(ScopeError) as ei:
        ensure_under_prefix(vault, vault.joinpath(*parts), PREFIX)
    assert str(ei.value) == SCOPE_ERR


def test_ensure_under_prefix_case(vault):
    target = vault / "20-areas" / "본부" / "a.md"
    if (vault / "20-areas").exists():
        # Case-insensitive FS (Windows/macOS): resolve() yields the real
        # "20-Areas" directory — genuinely the same place, so it is allowed.
        # vault_write still refuses such input lexically (see e2e test).
        ensure_under_prefix(vault, target, PREFIX)
    else:
        with pytest.raises(ScopeError):
            ensure_under_prefix(vault, target, PREFIX)


def test_ensure_under_prefix_rejects_outside_vault(vault, tmp_path):
    # What a symlink pointing out of the vault resolves to.
    with pytest.raises(ScopeError):
        ensure_under_prefix(vault, tmp_path / "elsewhere" / "a.md", PREFIX)


def test_ensure_under_prefix_resolves_symlinks(vault):
    link = vault / "20-Areas" / "본부" / "escape"
    try:
        os.symlink(vault / "10-Projects", link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privilege on this platform")
    with pytest.raises(ScopeError):
        ensure_under_prefix(vault, link / "x.md", PREFIX)


# --- secrets --------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "key sk-abcdefghijklmnopqrstuvwxyz123456",
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
        "xoxb-1234567890-abcdefghijkl",
        "xoxp-1234567890-abcdefghijkl",
        "AKIAABCDEFGHIJKLMNOP",
        "AIzaSyA1234567890abcdefghijklmnopqrstu",
        "hqt_0123456789abcdef0123456789abcdef",
        "hqb_0123456789abcdef0123456789abcdef",
        "hqm_0123456789abcdef0123456789abcdef",
        "bsmcp_0123456789abcdef0123456789",
        "musemcp_0123456789abcdef0123456789",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.sig",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabc",
        "-----BEGIN PRIVATE KEY-----",
    ],
)
def test_contains_secret_hits(text):
    assert contains_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "risk-free task-list desk-top",
        "본부 회의 요약: 다음 할 일 3가지",
        "ask-me-anything",
        "-----BEGIN PUBLIC KEY-----",
    ],
)
def test_contains_secret_ignores_prose(text):
    assert not contains_secret(text)


# --- end to end: scoped token ---------------------------------------------


async def test_scoped_write_inside_prefix_ok(running, vault):
    out = await _call(
        running, TEAM, "vault_write",
        {"folder": "20-Areas/본부", "filename": "요약", "content": "# 요약"},
    )
    assert out.get("path") == "20-Areas/본부/요약.md", out
    assert (vault / "20-Areas" / "본부" / "요약.md").is_file()


async def test_scoped_append_inside_prefix_ok(running, vault):
    (vault / "20-Areas" / "본부" / "log.md").write_text("a\n", encoding="utf-8")
    out = await _call(
        running, TEAM, "vault_write",
        {"folder": "20-Areas/본부/", "filename": "log.md", "content": "b", "mode": "append"},
    )
    assert out.get("mode") == "append", out


@pytest.mark.parametrize(
    "folder",
    [
        "20-Areas/본부/../../10-Projects",  # traversal
        "20-Areas/본부/..",
        "10-Projects",  # plainly outside
        "20-areas/본부",  # case
        unicodedata.normalize("NFD", "20-Areas/본부"),  # NFD look-alike
        "/20-Areas/본부",  # absolute
        "20-Areas\\본부\\..\\..\\10-Projects",  # backslashes
    ],
)
async def test_scoped_write_outside_prefix_rejected(running, vault, folder):
    out = await _call(
        running, TEAM, "vault_write",
        {"folder": folder, "filename": "x", "content": "x"},
    )
    assert out == {"error": SCOPE_ERR}
    assert not (vault / "10-Projects" / "x.md").exists()
    assert not list(vault.rglob("x.md"))


async def test_scoped_write_via_symlink_rejected(running, vault):
    link = vault / "20-Areas" / "본부" / "escape"
    try:
        os.symlink(vault / "10-Projects", link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privilege on this platform")
    out = await _call(
        running, TEAM, "vault_write",
        {"folder": "20-Areas/본부/escape", "filename": "x", "content": "x"},
    )
    assert out == {"error": SCOPE_ERR}
    assert not (vault / "10-Projects" / "x.md").exists()


async def test_scoped_write_via_file_symlink_rejected(running, vault):
    target = vault / "10-Projects" / "victim.md"
    target.write_text("orig\n", encoding="utf-8")
    link = vault / "20-Areas" / "본부" / "victim.md"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privilege on this platform")
    out = await _call(
        running, TEAM, "vault_write",
        {"folder": "20-Areas/본부", "filename": "victim.md", "content": "pwn", "mode": "overwrite"},
    )
    assert out == {"error": SCOPE_ERR}
    assert target.read_text(encoding="utf-8") == "orig\n"


async def test_null_prefix_denies_all_writes(running, vault):
    out = await _call(
        running, LOCAL, "vault_write",
        {"folder": "20-Areas/본부", "filename": "x", "content": "x"},
    )
    assert "error" in out and "path" not in out
    assert not list(vault.rglob("x.md"))


async def test_scoped_token_can_read(running, vault):
    (vault / "10-Projects" / "r.md").write_text("hello\n", encoding="utf-8")
    for tok in (TEAM, LOCAL):
        out = await _call(running, tok, "vault_read", {"path": "10-Projects/r.md"})
        assert out["content"] == "hello\n"


async def test_scoped_exec_rejected(running):
    out = await _call(running, TEAM, "vault_exec", {"command": "echo hi"})
    assert out["ok"] is False and "vault_exec" in out["error"]
    assert "stdout" not in out


async def test_scoped_save_url_rejected(running):
    out = await _call(running, TEAM, "vault_save_url", {"url": "https://example.com"})
    assert "vault_save_url" in out["error"]


async def test_scoped_exec_allowed_when_flagged(vault, tmp_path):
    f = tmp_path / "tokens.json"
    _write_tokens(f, [_team_entry(exec=True)])
    async with asgi_server(build_server(_cfg(vault, f))) as srv:
        out = await _call(srv, TEAM, "vault_exec", {"command": "echo hi"})
    assert "vault_exec" not in out.get("error", "")


async def test_scoped_secret_in_content_rejected(running, vault):
    out = await _call(
        running, TEAM, "vault_write",
        {"folder": "20-Areas/본부", "filename": "s", "content": "키: ghp_abcdefghijklmnopqrstuvwxyz0123456789"},
    )
    assert out == {"error": SECRET_ERR}
    assert not (vault / "20-Areas" / "본부" / "s.md").exists()


async def test_scoped_secret_in_frontmatter_rejected(running, vault):
    out = await _call(
        running, TEAM, "vault_write",
        {
            "folder": "20-Areas/본부",
            "filename": "s",
            "content": "ok",
            "frontmatter": {"topics": ["a"], "meta": {"k": "hqt_0123456789abcdef0123456789abcdef"}},
        },
    )
    assert out == {"error": SECRET_ERR}
    assert not (vault / "20-Areas" / "본부" / "s.md").exists()


# --- owner token unchanged ------------------------------------------------


async def test_owner_token_unrestricted(running, vault):
    out = await _call(
        running, OWNER, "vault_write",
        {"folder": "10-Projects", "filename": "o", "content": "ghp_abcdefghijklmnopqrstuvwxyz0123456789"},
    )
    assert out.get("path") == "10-Projects/o.md", out
    out = await _call(running, OWNER, "vault_exec", {"command": "echo hi"})
    assert "vault_exec" not in out.get("error", "")
    out = await _call(running, OWNER, "vault_save_url", {"url": "https://example.com"})
    assert "vault_save_url" not in out.get("error", "")


async def test_unknown_token_rejected(running):
    async with running.http_client(headers={"Authorization": "Bearer nope"}) as http:
        r = await http.post("/mcp", json={})
    assert r.status_code == 401


async def test_token_file_change_takes_effect(vault, tokens_file):
    async with asgi_server(build_server(_cfg(vault, tokens_file))) as srv:
        new_raw = "brand-new-raw-token-0123456789ab"
        async with srv.http_client(headers={"Authorization": f"Bearer {new_raw}"}) as http:
            assert (await http.post("/mcp", json={})).status_code == 401

        _write_tokens(tokens_file, [_team_entry(raw=new_raw)])  # TEAM removed
        out = await _call(
            srv, new_raw, "vault_write",
            {"folder": "20-Areas/본부", "filename": "n", "content": "n"},
        )
        assert out.get("path") == "20-Areas/본부/n.md", out

        async with srv.http_client(headers={"Authorization": f"Bearer {TEAM}"}) as http:
            assert (await http.post("/mcp", json={})).status_code == 401


# --- github mode: scoped tokens ride along MultiAuth + allowlist ------------


async def test_github_mode_scoped_and_owner(vault, tokens_file):
    cfg = _cfg(
        vault,
        tokens_file,
        AUTH_MODE="github",
        GITHUB_CLIENT_ID="cid",
        GITHUB_CLIENT_SECRET="sec",
        BASE_URL="http://127.0.0.1",
        GITHUB_ALLOWED_USERS="alice",
    )
    async with asgi_server(build_server(cfg)) as srv:
        ok = await _call(
            srv, TEAM, "vault_write",
            {"folder": "20-Areas/본부", "filename": "g", "content": "g"},
        )
        assert ok.get("path") == "20-Areas/본부/g.md", ok
        bad = await _call(
            srv, TEAM, "vault_write",
            {"folder": "10-Projects", "filename": "g", "content": "g"},
        )
        assert bad == {"error": SCOPE_ERR}
        owner = await _call(
            srv, OWNER, "vault_write",
            {"folder": "10-Projects", "filename": "g", "content": "g"},
        )
        assert owner.get("path") == "10-Projects/g.md", owner


# --- fix round 1 ------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "my_ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "x=AKIAABCDEFGHIJKLMNOP",
        "gho_abcdefghijklmnopqrstuvwxyz0123456789",
        "ghs_abcdefghijklmnopqrstuvwxyz0123456789",
        "ghu_abcdefghijklmnopqrstuvwxyz0123456789",
        "ghr_abcdefghijklmnopqrstuvwxyz0123456789",
        "sk_live_abcdefghijklmnop1234",
        "rk_live_abcdefghijklmnop1234",
        "-----BEGIN PGP PRIVATE KEY BLOCK-----",
        "token_hqt_0123456789abcdef0123456789abcdef",
        "hqv_0123456789abcdef0123456789abcdef",
        "hqc_0123456789abcdef0123456789abcdef",
    ],
)
def test_contains_secret_hits_more(text):
    assert contains_secret(text)


def _rebuild_cmd(marker: Path) -> str:
    script = marker.parent / "rebuild.py"
    script.write_text(
        f"from pathlib import Path\nPath({marker.as_posix()!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    return f"{Path(sys.executable).as_posix()} {script.as_posix()}"


async def test_scoped_write_ignores_rebuild_index(vault, tokens_file, tmp_path):
    marker = tmp_path / "rebuilt.txt"
    cfg = _cfg(vault, tokens_file, INDEX_REBUILD_CMD=_rebuild_cmd(marker))
    async with asgi_server(build_server(cfg)) as srv:
        out = await _call(
            srv, TEAM, "vault_write",
            {"folder": "20-Areas/본부", "filename": "ri", "content": "x", "rebuild_index": True},
        )
        assert out.get("path") == "20-Areas/본부/ri.md", out
        assert out["index"] == "범위 토큰은 색인을 다시 만들 수 없습니다"
        assert not marker.exists()
        # owner still rebuilds
        out = await _call(
            srv, OWNER, "vault_write",
            {"folder": "10-Projects", "filename": "ri", "content": "x", "rebuild_index": True},
        )
        assert out["index"] == "Index rebuilt.", out
        assert marker.exists()


async def test_scoped_save_url_ignores_rebuild_index(vault, tmp_path):
    f = tmp_path / "tokens.json"
    _write_tokens(f, [_team_entry(save_url=True)])
    marker = tmp_path / "rebuilt.txt"
    cfg = _cfg(vault, f, INDEX_REBUILD_CMD=_rebuild_cmd(marker))
    async with asgi_server(build_server(cfg)) as srv:
        out = await _call(
            srv, TEAM, "vault_save_url",
            {"url": "https://example.com", "rebuild_index": True},
        )
    assert out["index"] == "범위 토큰은 색인을 다시 만들 수 없습니다"
    assert not marker.exists()


async def test_verifier_detects_same_size_same_mtime_swap(tmp_path):
    f = tmp_path / "tokens.json"
    raw_a = "swap-raw-token-aaaaaaaaaaaaaaaa"
    raw_b = "swap-raw-token-bbbbbbbbbbbbbbbb"
    _write_tokens(f, [_team_entry(raw=raw_a)])
    v = ScopedTokenVerifier(f)
    assert await v.verify_token(raw_a) is not None
    old = f.stat()

    # Same size, same mtime, swapped in by rename (new inode).
    tmp = tmp_path / "tokens.json.new"
    tmp.write_text(f.read_text(encoding="utf-8").replace(_sha(raw_a), _sha(raw_b)), encoding="utf-8")
    os.utime(tmp, ns=(old.st_atime_ns, old.st_mtime_ns))
    os.replace(tmp, f)
    new = f.stat()
    assert (new.st_size, new.st_mtime_ns) == (old.st_size, old.st_mtime_ns)
    if (new.st_ino, new.st_ctime_ns) == (old.st_ino, old.st_ctime_ns):
        pytest.skip("filesystem reports no inode/ctime change on rename")
    assert await v.verify_token(raw_a) is None
    assert await v.verify_token(raw_b) is not None


async def test_verifier_drops_duplicate_hashes(tmp_path, caplog):
    f = tmp_path / "tokens.json"
    _write_tokens(
        f,
        [
            _team_entry(),
            _team_entry(name="hq-dup", write_prefix="10-Projects/"),
            _local_entry(),
        ],
    )
    v = ScopedTokenVerifier(f)
    with caplog.at_level("WARNING"):
        assert await v.verify_token(TEAM) is None
        assert await v.verify_token(LOCAL) is not None
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "hq-teams" in msgs and "hq-dup" in msgs
    assert _sha(TEAM) not in msgs


def test_current_scope_fails_closed_without_claim(monkeypatch):
    import fastmcp.server.dependencies as deps
    from fastmcp.server.auth import AccessToken

    from vault_mcp.scoped import current_scope

    def fake(claims):
        return AccessToken(token="t", client_id="c", scopes=[], claims=claims)

    monkeypatch.setattr(deps, "get_access_token", lambda: fake({"sub": "scoped:hq-teams"}))
    scope = current_scope()
    assert scope is not None
    assert (scope.write_prefix, scope.exec, scope.save_url) == (None, False, False)

    monkeypatch.setattr(
        deps, "get_access_token",
        lambda: fake({"sub": "scoped:x", "vault_scope": "garbage"}),
    )
    assert current_scope().write_prefix is None

    # owner / OAuth tokens stay unrestricted
    monkeypatch.setattr(deps, "get_access_token", lambda: fake({"sub": "owner"}))
    assert current_scope() is None
    monkeypatch.setattr(deps, "get_access_token", lambda: fake({"login": "alice"}))
    assert current_scope() is None


# --- exec_allow: exact commands without exec -------------------------------

ALLOWED = "ls 10-Projects"
EXEC_DENIED = {"ok": False, "error": "이 토큰은 vault_exec를 쓸 수 없습니다"}


@pytest.fixture
async def allow_running(vault, tmp_path):
    (vault / "10-Projects" / "keep.md").write_text("keep\n", encoding="utf-8")
    f = tmp_path / "allow-tokens.json"
    _write_tokens(f, [_team_entry(exec_allow=[ALLOWED, "cat ../outside.txt"])])
    async with asgi_server(build_server(_cfg(vault, f))) as srv:
        yield srv


async def test_exec_allow_exact_command_runs(allow_running):
    out = await _call(allow_running, TEAM, "vault_exec", {"command": ALLOWED})
    assert out["ok"] is True, out
    assert out["stdout"] == "keep.md"


@pytest.mark.parametrize(
    "command",
    [
        "ls 10-Projects -a",
        "ls 10-Projects 01-Inbox",
        "ls 10-Projects ",
        " ls 10-Projects",
        "ls  10-Projects",
        "ls 10-Projects\n",
        "ls '10-Projects'",
        "ls 10-Projects/",
        "ls",
        "LS 10-Projects",
        "rm 10-Projects/keep.md",
        "ls 10-Projects; rm 10-Projects/keep.md",
        "echo hi",
    ],
)
async def test_exec_allow_anything_else_rejected(allow_running, vault, command):
    out = await _call(allow_running, TEAM, "vault_exec", {"command": command})
    assert out == EXEC_DENIED
    assert (vault / "10-Projects" / "keep.md").exists()


async def test_exec_allow_still_goes_through_exec_checks(allow_running, vault):
    (vault.parent / "outside.txt").write_text("secret\n", encoding="utf-8")
    out = await _call(allow_running, TEAM, "vault_exec", {"command": "cat ../outside.txt"})
    assert out["ok"] is False and "confined to the vault root" in out["error"]


async def test_exec_allow_does_not_widen_writes(allow_running, vault):
    out = await _call(
        allow_running, TEAM, "vault_write",
        {"folder": "10-Projects", "filename": "x", "content": "x"},
    )
    assert out == {"error": SCOPE_ERR}
    out = await _call(allow_running, TEAM, "vault_save_url", {"url": "https://example.com"})
    assert "vault_save_url" in out["error"]


@pytest.mark.parametrize("form", ["NFC", "NFD"])
async def test_exec_allow_does_not_normalise_unicode(vault, tmp_path, form):
    other = "NFD" if form == "NFC" else "NFC"
    f = tmp_path / "tokens.json"
    _write_tokens(f, [_team_entry(exec_allow=[unicodedata.normalize(form, "echo 본부")])])
    async with asgi_server(build_server(_cfg(vault, f))) as srv:
        same = await _call(
            srv, TEAM, "vault_exec", {"command": unicodedata.normalize(form, "echo 본부")}
        )
        differs = await _call(
            srv, TEAM, "vault_exec", {"command": unicodedata.normalize(other, "echo 본부")}
        )
    assert same["ok"] is True, same
    assert differs == EXEC_DENIED


@pytest.mark.parametrize(
    "bad",
    [ALLOWED, {ALLOWED: True}, True, 1, [ALLOWED, 1], [None], [""], ["  "], [[ALLOWED]]],
)
async def test_verifier_malformed_exec_allow_fails_closed(tmp_path, bad):
    f = tmp_path / "tokens.json"
    _write_tokens(f, [_team_entry(exec_allow=bad), _local_entry()])
    v = ScopedTokenVerifier(f)
    assert await v.verify_token(TEAM) is None
    assert await v.verify_token(LOCAL) is not None


def test_exec_allow_survives_claims_round_trip():
    from vault_mcp.scoped import SCOPE_CLAIM, TokenScope

    def restore(value):
        return TokenScope.from_claims({SCOPE_CLAIM: {"name": "n", "exec_allow": value}})

    assert restore([ALLOWED]).exec_allow == (ALLOWED,)
    assert restore((ALLOWED,)).exec_allow == (ALLOWED,)
    # anything malformed allows nothing (never a substring match on a string)
    for bad in (ALLOWED, [ALLOWED, 1], {ALLOWED: True}, True, None):
        assert restore(bad).exec_allow == ()


# --- append_outside: 접두사 밖 기존 노트에는 덧붙이기만 ----------------------


@pytest.mark.parametrize("entry_extra,mode,allowed", [
    ({"append_outside": True}, "append", True),
    ({"append_outside": True}, "overwrite", False),
    ({"append_outside": True}, "create", False),
    ({}, "append", False),
    ({"append_outside": "yes"}, "append", False),
])
def test_append_outside_write_prefix(vault, tmp_path, entry_extra, mode, allowed):
    note = vault / "10-Projects" / "a.md"
    note.write_text("원래 글\n", encoding="utf-8")
    scope = _parse_tokens({"tokens": [_team_entry(**entry_extra)]})[_sha(TEAM)]
    guard = VaultGuard(vault)
    filename = "new.md" if mode == "create" else "a.md"
    args = (guard, "10-Projects", filename, "결과", mode)
    kwargs = scope.write_limits(mode)
    if allowed:
        write_note(*args, **kwargs)
        assert note.read_text(encoding="utf-8") == "원래 글\n\n결과\n"
    else:
        with pytest.raises(ScopeError):
            write_note(*args, **kwargs)
        assert note.read_text(encoding="utf-8") == "원래 글\n"
        assert not (vault / "10-Projects" / "new.md").exists()
