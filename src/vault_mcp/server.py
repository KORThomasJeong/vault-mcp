"""FastMCP server exposing search / read / write / save-url over Streamable HTTP.

The server holds no LLM. It is a deterministic set of tools; the connecting
model (claude.ai, Claude Code, ...) is the brain that decides what to write and
which folder it belongs in (via the `vault_taxonomy` tool).
"""

from __future__ import annotations

import glob
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
from fastmcp import FastMCP
from pydantic import Field

from . import autorag, external, webhook
from .config import Config
from .guards import GuardError, VaultGuard
from .notes import read_note, write_note
from .scoped import (
    NO_REINDEX_NOTE,
    NO_WRITE_ERROR,
    SECRET_ERROR,
    ScopedTokenVerifier,
    contains_secret,
    current_scope,
)
from .taxonomy import build_taxonomy

# --- vault_exec: allowlisted command execution on the vault host ----------
#
# Hardened 2026-12-14: the command is NEVER handed to a shell. It is split with
# shlex into argv and run with shell=False, so chaining / pipes / redirects /
# substitution / $VAR expansion cannot happen. On top of that:
#   1) argv[0] must be one of VAULT_EXEC_ALLOWED_COMMANDS (exact name),
#   2) shell metacharacters (; | & ` $( > < newline) are refused outright,
#      because without a shell they would silently mean something else,
#   3) every path argument of find/ls/rm/mv/cp/mkdir/cat must resolve inside
#      the vault root (globs are expanded here, like a shell would, and every
#      match is checked); `find` loses its exec/write/delete actions,
#   4) `python3` / `bash` may only run a script under ~/.hermes/ / ~/.claude/
#      (no -c, no interpreter flags),
#   5) 15s timeout, cwd = vault root, stdin = /dev/null.

VAULT_EXEC_ALLOWED_COMMANDS: tuple[str, ...] = (
    "find",
    "ls",
    "rm",
    "mv",
    "cp",
    "mkdir",
    "cat",
    "echo",
    "hermes",
    "python3",
    "bash",
)
# Backwards-compatible name (callers/tests may still import it).
VAULT_EXEC_ALLOWED_PREFIXES = VAULT_EXEC_ALLOWED_COMMANDS

_PATH_CONFINED_COMMANDS = frozenset({"find", "ls", "rm", "mv", "cp", "mkdir", "cat"})
_SHELL_METACHARS: tuple[str, ...] = (";", "|", "&", "`", "$(", ">", "<", "\n", "\r")
# find actions that execute, delete, write files, read start points from a
# file, follow symlinks out of the vault, or shift argument parsing (-D/-O).
_FIND_FORBIDDEN = frozenset(
    {
        "-exec", "-execdir", "-ok", "-okdir", "-delete",
        "-fprint", "-fprint0", "-fprintf", "-fls", "-files0-from",
        "-L", "-follow", "-D",
    }
)
_FIND_EXPR_START = ("(", ")", "!", ",")
_SCRIPT_ROOTS = {"python3": "~/.hermes", "bash": "~/.claude"}
_GLOB_CHARS = frozenset("*?[")
_SHORT_OPTS_RE = re.compile(r"-[A-Za-z0-9]+")


class _Rejected(Exception):
    def __init__(self, payload: dict) -> None:
        super().__init__(payload.get("error", "rejected"))
        self.payload = payload


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _resolve_against(arg: str, base: Path) -> Path:
    p = Path(arg)
    if not p.is_absolute():
        p = base / p
    return p.resolve()


def _confine(arg: str, vault_root: Path, cmd: str) -> Path:
    """Resolve `arg` (relative to the vault root) and require it inside it."""
    try:
        resolved = _resolve_against(arg, vault_root)
    except (OSError, RuntimeError, ValueError):
        raise _Rejected({"ok": False, "error": f"Bad path: {arg}"})
    if not _is_within(resolved, vault_root):
        raise _Rejected(
            {
                "ok": False,
                "error": f"{cmd} is confined to the vault root: {vault_root}",
                "offending_path": arg,
            }
        )
    return resolved


def _check_option(tok: str, vault_root: Path, cmd: str) -> None:
    """Options of path-confined commands: `--name[=value]` (value confined like
    a path, so e.g. `--target-directory=/etc` is refused) or a plain cluster of
    short letters/digits (`-la`, `-rf`)."""
    if tok.startswith("--"):
        _name, eq, value = tok.partition("=")
        if eq:
            _confine(value, vault_root, cmd)
        return
    if not _SHORT_OPTS_RE.fullmatch(tok):
        raise _Rejected({"ok": False, "error": f"Unsupported option syntax: {tok}"})


def _expand_path_arg(tok: str, vault_root: Path) -> list[str]:
    """Do what a shell would do for a path word: `~` and glob expansion."""
    expanded = os.path.expanduser(tok)
    if _GLOB_CHARS & set(expanded):
        if os.path.isabs(expanded):
            matches = glob.glob(expanded)
        else:
            matches = glob.glob(expanded, root_dir=str(vault_root))
        if matches:
            return sorted(matches)
    return [expanded]


def _build_find_argv(argv: list[str], vault_root: Path) -> list[str]:
    for tok in argv[1:]:
        if tok in _FIND_FORBIDDEN or tok.startswith("-O"):
            raise _Rejected(
                {
                    "ok": False,
                    "error": f"find option not allowed: {tok} "
                    "(exec/delete/write/symlink-follow actions are disabled)",
                }
            )
    out = [argv[0]]
    i = 1
    while i < len(argv) and argv[i] in ("-H", "-P"):
        out.append(argv[i])
        i += 1
    # Starting points: everything before the first expression token.
    while i < len(argv) and not (
        argv[i].startswith("-") or argv[i] in _FIND_EXPR_START
    ):
        path = os.path.expanduser(argv[i])
        _confine(path, vault_root, "find")
        out.append(path)
        i += 1
    out.extend(argv[i:])  # expression (patterns are left for find itself)
    return out


def _build_confined_argv(argv: list[str], vault_root: Path) -> list[str]:
    cmd = argv[0]
    out = [cmd]
    end_of_opts = False
    for tok in argv[1:]:
        if not end_of_opts and tok == "--":
            end_of_opts = True
            out.append(tok)
            continue
        if not end_of_opts and tok.startswith("-") and tok != "-":
            _check_option(tok, vault_root, cmd)
            out.append(tok)
            continue
        for path in _expand_path_arg(tok, vault_root):
            resolved = _confine(path, vault_root, cmd)
            if cmd == "rm" and resolved == vault_root:
                raise _Rejected(
                    {
                        "ok": False,
                        "error": "rm refuses to remove the vault root itself",
                        "offending_path": tok,
                    }
                )
            out.append(path)
    return out


def _build_script_argv(argv: list[str]) -> list[str]:
    cmd = argv[0]
    root_spec = _SCRIPT_ROOTS[cmd]
    if len(argv) < 2 or argv[1].startswith("-"):
        raise _Rejected(
            {
                "ok": False,
                "error": f"{cmd} only runs a script under {root_spec}/ "
                f"(no -c or interpreter flags): {cmd} {root_spec}/<script> [args...]",
            }
        )
    root = Path(os.path.expanduser(root_spec)).resolve()
    script = os.path.expanduser(argv[1])
    try:
        resolved = Path(script).resolve() if os.path.isabs(script) else None
    except (OSError, RuntimeError, ValueError):
        resolved = None
    if resolved is None or resolved == root or root not in resolved.parents:
        raise _Rejected(
            {
                "ok": False,
                "error": f"{cmd} scripts must live under {root_spec}/",
                "offending_path": argv[1],
            }
        )
    return [cmd, script, *argv[2:]]


def run_vault_exec(command: str, vault_root: Path) -> dict:
    """Validate and run an allowlisted command WITHOUT a shell (argv only)."""
    cmd = command.strip()
    if not cmd:
        return {"ok": False, "error": "Empty command"}

    bad = [m for m in _SHELL_METACHARS if m in cmd]
    if bad:
        return {
            "ok": False,
            "error": "Shell syntax is not supported: vault_exec runs a single "
            "command without a shell, so pipes, redirects, chaining, "
            "substitution and newlines are refused "
            f"(found: {' '.join(repr(b) for b in bad)}). "
            "Run one command per call; to create or change a note use vault_write.",
        }

    try:
        argv = shlex.split(cmd)
    except ValueError:
        return {"ok": False, "error": "Unparseable command"}
    if not argv:
        return {"ok": False, "error": "Empty command"}

    if argv[0] not in VAULT_EXEC_ALLOWED_COMMANDS:
        return {
            "ok": False,
            "error": "Command not in allowlist",
            "allowed_prefixes": list(VAULT_EXEC_ALLOWED_COMMANDS),
        }

    try:
        if argv[0] == "find":
            argv = _build_find_argv(argv, vault_root)
        elif argv[0] in _PATH_CONFINED_COMMANDS:
            argv = _build_confined_argv(argv, vault_root)
        elif argv[0] in _SCRIPT_ROOTS:
            argv = _build_script_argv(argv)
        # echo / hermes: plain argv, nothing to confine.
    except _Rejected as r:
        return r.payload

    try:
        result = subprocess.run(
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            cwd=str(vault_root),
        )
        return {
            "ok": result.returncode == 0,
            "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip(),
            "exit_code": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Timeout (15s)"}
    except Exception as e:  # noqa: BLE001 - surface any failure to the caller
        return {"ok": False, "error": str(e)}


def build_server(config: Config) -> FastMCP:
    guard = VaultGuard(config.vault_path)

    auth = None
    allowlist_mw = None
    # Scoped tokens (hash-only token file) are accepted IN ADDITION to the owner
    # token / GitHub OAuth whenever auth is on. The verifier is always present —
    # the file may appear later and is re-read when it changes.
    scoped_verifier = ScopedTokenVerifier(config.tokens_file)
    if config.auth_mode == "token" and config.auth_token:
        from fastmcp.server.auth import MultiAuth, StaticTokenVerifier

        auth = MultiAuth(
            verifiers=[
                StaticTokenVerifier(
                    tokens={config.auth_token: {"sub": "owner", "client_id": "vault-mcp"}}
                ),
                scoped_verifier,
            ]
        )
    elif config.auth_mode == "github":
        from fastmcp.server.auth import MultiAuth
        from fastmcp.server.auth.providers.github import GitHubProvider

        from .auth import AllowlistMiddleware

        github = GitHubProvider(
            client_id=config.github_client_id,
            client_secret=config.github_client_secret,
            base_url=config.base_url,
        )
        # Accept GitHub OAuth (Claude Desktop / claude.ai) AND, as extra
        # verification paths, the owner static token (Claude Code / automation)
        # and scoped tokens. OAuth owns the discovery routes. Static and scoped
        # tokens are marked "trusted" so the allowlist middleware lets them
        # through — holding the secret already authorizes them; scoped tokens'
        # limits are enforced per tool.
        verifiers = []
        if config.auth_token:
            from fastmcp.server.auth import StaticTokenVerifier

            verifiers.append(
                StaticTokenVerifier(
                    tokens={
                        config.auth_token: {
                            "sub": "static-token",
                            "client_id": "vault-mcp",
                            "trusted": True,
                            # Match the scope the OAuth resource requires so the
                            # token isn't rejected with insufficient_scope.
                            "scopes": ["user"],
                        }
                    }
                )
            )
        verifiers.append(scoped_verifier)
        auth = MultiAuth(server=github, verifiers=verifiers)
        allowlist_mw = AllowlistMiddleware(config.github_allowed_users)

    mcp = FastMCP("Vault MCP", auth=auth)
    if allowlist_mw is not None:
        mcp.add_middleware(allowlist_mw)

    @mcp.tool
    def vault_taxonomy() -> dict:
        """Return the vault's folder tree, PARA policy, and subcategory
        whitelists. Call this FIRST when deciding where to save a note, then pass
        the chosen folder to `vault_write`."""
        return build_taxonomy(config.vault_path, config.taxonomy_cmd)

    def _main_readable(rel: str) -> bool:
        # vault_read가 막는 경로(색인·로그·옛 덤프, 볼트 밖)는 결과에서도 뺀다.
        # 원격(AutoRAG) 결과 경로라 이상한 글자(널 바이트 등)로 resolve가 GuardError 아닌
        # ValueError/OSError를 낼 수 있다 — 도구가 터지지 않고 그 결과만 버린다.
        try:
            guard.check_readable(rel)
        except (ValueError, OSError):  # GuardError는 ValueError의 하위 클래스
            return False
        return True

    def _qa_search(query: str, limit: int, include_wiki: bool) -> str:
        return external.semantic_search(
            config.jikji_bin,
            config.vault_path,
            config.fast_search_bin,
            config.qmd_bin,
            query,
            "obsidian",
            limit,
            include_wiki,
            config.jikji_auto_prepare,
        )

    @mcp.tool
    async def vault_search(
        query: Annotated[str, Field(description="Search query.")],
        mode: Annotated[
            str,
            Field(
                description="'semantic' (hybrid vector search over all notes) or "
                "'title' (Wiki alias/headword lookup). NOTE: 'title' searches ONLY "
                "the Wiki/ synthesis layer's titles and aliases — it does not match "
                "source-note filenames. To find a source note (01-Inbox, 10-Projects, "
                "30-Resources, …), use 'semantic'."
            ),
        ] = "semantic",
        limit: Annotated[int, Field(ge=1, le=50, description="Max results.")] = 8,
        include_wiki: Annotated[
            bool,
            Field(
                description="Include auto-generated Wiki/ synthesis nodes "
                "(topic/entity/concept seeds). Default false: results are real "
                "content notes, not second-order summaries. Set true to also "
                "search the Wiki synthesis layer (e.g. 'Compiled Truth' entries)."
            ),
        ] = False,
        engine: Annotated[
            Literal["qa", "autorag"] | None,
            Field(
                description="Semantic search engine. 'qa' (the default qa-search "
                "daemon, main vault only) or 'autorag' (AutoRAG Lite, can also "
                "search the archive vault). Omit to use the server default "
                "(VAULT_SEARCH_ENGINE). If AutoRAG is unavailable the search falls "
                "back to 'qa' and says so on the first line."
            ),
        ] = None,
        vault: Annotated[
            Literal["main", "archive", "all"],
            Field(
                description="Which vault to search: 'main' (default; paths can be "
                "passed to vault_read), 'archive' (paths are prefixed 'archive:' and "
                "cannot be read with vault_read) or 'all'. 'archive'/'all' need "
                "engine='autorag'."
            ),
        ] = "main",
    ) -> str:
        """Search the vault.

        'semantic' — meaning-based discovery across all notes. This is the
        general-purpose mode; use it to find source notes by topic OR by name.
        By default auto-generated Wiki/ index nodes are excluded; pass
        include_wiki=true to include them. `engine` picks the backend ('qa' or
        'autorag'); `vault` picks main / archive / all (archive and all need
        engine='autorag').

        'title' — exact lookup against Wiki/ page titles and their frontmatter
        aliases. Returns nothing for source notes, which have no alias entry;
        that is expected, not a failure. Use it when you know a Wiki headword
        (e.g. '1인1Agent') and want its canonical page. Main vault only."""
        if mode == "title":
            if vault != "main":
                return (
                    "title 검색은 main 볼트의 Wiki 제목·별칭만 찾습니다. "
                    "archive·all 볼트는 mode='semantic', engine='autorag'로 찾으세요."
                )
            return await anyio.to_thread.run_sync(
                external.title_search, config.wiki_query_bin, query, limit
            )

        chosen = engine or config.vault_search_engine
        if chosen == "autorag":
            try:
                return await autorag.run_search(
                    url=config.autorag_mcp_url,
                    token=config.autorag_mcp_token,
                    roots=config.autorag_vault_roots,
                    timeout=config.autorag_timeout,
                    query=query,
                    limit=limit,
                    vault=vault,
                    include_wiki=include_wiki,
                    main_readable=_main_readable,
                )
            except autorag.AutoragError as e:
                reason = str(e)
            if vault == "archive":
                return (
                    f"AutoRAG를 쓰지 못했습니다: {reason}\n"
                    "archive 볼트는 기본 검색(qa)이 지원하지 않아 찾지 못했습니다. "
                    "잠시 뒤 다시 시도하세요."
                )
            notice = f"AutoRAG를 쓰지 못해 기본 검색(qa)으로 찾았습니다: {reason}"
            if vault == "all":
                notice += "\n(qa는 main 볼트만 찾습니다 — archive 볼트 결과는 빠졌습니다.)"
            result = await anyio.to_thread.run_sync(
                _qa_search, query, limit, include_wiki
            )
            return f"{notice}\n{result}"

        # engine == "qa"
        if vault == "archive":
            return (
                "qa 엔진은 main 볼트만 찾습니다. archive 볼트는 "
                "engine='autorag'로 찾으세요."
            )
        result = await anyio.to_thread.run_sync(_qa_search, query, limit, include_wiki)
        if vault == "all":
            return (
                "qa 엔진은 main 볼트만 찾습니다(archive 볼트는 빠짐). "
                "두 볼트를 함께 찾으려면 engine='autorag'를 쓰세요.\n" + result
            )
        return result

    @mcp.tool
    def vault_read(
        path: Annotated[str, Field(description="Vault-relative path, e.g. '30-Resources/AI/note.md'.")],
    ) -> dict:
        """Read a note's full content. Machine-generated index/log files and the
        legacy wiki dump are blocked."""
        try:
            return read_note(guard, path)
        except GuardError as e:
            return {"error": str(e)}

    @mcp.tool
    def vault_write(
        folder: Annotated[str, Field(description="Destination folder, vault-relative (from vault_taxonomy).")],
        filename: Annotated[str, Field(description="File name; '.md' added if missing.")],
        content: Annotated[str, Field(description="Markdown body (without frontmatter).")],
        mode: Annotated[
            str, Field(description="'create' (fail if exists), 'overwrite', or 'append'.")
        ] = "create",
        frontmatter: Annotated[
            dict[str, Any] | None, Field(description="Optional YAML frontmatter to merge.")
        ] = None,
        rebuild_index: Annotated[
            bool, Field(description="Rebuild the wiki index after writing (default off).")
        ] = False,
    ) -> dict:
        """Create, overwrite, or append to a note. The caller chooses `folder`
        (see vault_taxonomy). Writes are restricted to the PARA source buckets."""
        scope = current_scope()
        scope_prefix = None
        if scope is not None:
            if scope.write_prefix is None:
                return {"error": NO_WRITE_ERROR}
            if contains_secret(folder, filename, content, frontmatter):
                return {"error": SECRET_ERROR}
            scope_prefix = scope.write_prefix
        try:
            result = write_note(
                guard, folder, filename, content, mode, frontmatter,
                scope_prefix=scope_prefix,
            )
        except GuardError as e:
            return {"error": str(e)}
        if rebuild_index:
            # Scoped tokens never trigger the (heavy) index rebuild.
            result["index"] = (
                NO_REINDEX_NOTE
                if scope is not None
                else external.rebuild_index(config.index_rebuild_cmd)
            )
        return result

    @mcp.tool
    def vault_save_url(
        url: Annotated[str, Field(description="URL to fetch, extract, and save as a source note.")],
        folder: Annotated[
            str | None, Field(description="Optional destination folder; defaults to the helper's own default.")
        ] = None,
        rebuild_index: Annotated[
            bool, Field(description="Rebuild the wiki index after saving (default off).")
        ] = False,
    ) -> dict:
        """Fetch a URL, extract clean text, and save it as a note. Returns a
        small preview so you can write an executive summary back with vault_write."""
        scope = current_scope()
        if scope is not None and not scope.save_url:
            return {"error": "이 토큰은 vault_save_url을 쓸 수 없습니다"}
        result = external.save_url(config.save_link_bin, url, folder)
        if rebuild_index:
            result["index"] = (
                NO_REINDEX_NOTE
                if scope is not None
                else external.rebuild_index(config.index_rebuild_cmd)
            )
        return result

    @mcp.tool
    def vault_exec(
        command: Annotated[
            str,
            Field(
                description="One allowlisted command to run on the vault host "
                "(cwd = vault root), e.g. `ls 01-Inbox` or "
                "`find . -iname '*keyword*' -not -path '*/.*'`. No shell: pipes, "
                "redirects, `;`/`&&` chaining and `$(...)` are refused (use "
                "vault_write to write files). Allowed: find, ls, rm, mv, cp, "
                "mkdir, cat, echo (paths must stay inside the vault root), "
                "hermes, python3 ~/.hermes/<script>, bash ~/.claude/<script>."
            ),
        ],
    ) -> dict:
        """Run one allowlisted command (no shell) on the vault host and return
        its stdout/stderr/exit code. Shell syntax (pipes, redirects, chaining,
        substitution) is refused, file paths stay inside the vault root, and
        python3/bash may only run scripts under ~/.hermes/ and ~/.claude/."""
        scope = current_scope()
        if scope is not None and not scope.exec:
            return {"ok": False, "error": "이 토큰은 vault_exec를 쓸 수 없습니다"}
        return run_vault_exec(command, config.vault_path)

    # --- transcript-done webhook (STT-web → auto MOM) ---------------------
    #
    # A separate HTTP door on the same FastMCP process. Mounted ONLY when a
    # shared secret is configured — no secret means no unauthenticated path to
    # fire a headless `claude -p`.
    if config.transcript_hook_secret:
        from starlette.requests import Request
        from starlette.responses import JSONResponse

        @mcp.custom_route("/hooks/transcript-done", methods=["POST"])
        async def transcript_done(request: Request) -> JSONResponse:
            body = await request.body()

            if not webhook.verify_signature(
                config.transcript_hook_secret,
                body,
                request.headers.get("X-Transcript-Signature"),
            ):
                return JSONResponse({"error": "invalid signature"}, status_code=401)

            try:
                payload = webhook.parse_payload(
                    body, config.transcript_root, config.vault_path
                )
            except webhook.HookError as e:
                return JSONResponse({"error": str(e)}, status_code=400)

            # The path is validated to sit under the transcript root; resolve it
            # through the guard so symlink/traversal tricks can't escape either.
            try:
                raw_abs = guard.check_readable(payload.path)
            except GuardError as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            if not raw_abs.is_file():
                return JSONResponse(
                    {"error": f"transcript not found: {payload.path}"}, status_code=404
                )

            # Mark processing synchronously so STT-web (and any dashboard) sees
            # the state flip before we return, then dispatch and 202 immediately.
            try:
                webhook.set_status(raw_abs, "processing", {"hook_at": webhook._utcstamp()})
            except OSError as e:
                return JSONResponse({"error": str(e)}, status_code=500)

            webhook.spawn(
                webhook.process_transcript(
                    raw_abs=raw_abs,
                    raw_rel=payload.path,
                    payload=payload,
                    claude_bin=config.claude_bin,
                    allowed_tools=config.transcript_allowed_tools,
                    mcp_config=config.transcript_mcp_config,
                    prompt_guide=config.transcript_prompt_guide,
                    timeout=config.transcript_hook_timeout,
                    cwd=config.vault_path,
                )
            )
            return JSONResponse(
                {"status": "accepted", "path": payload.path}, status_code=202
            )

    return mcp


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    config = Config.from_env()
    mcp = build_server(config)
    mcp.run(
        transport="http",
        host=config.host,
        port=config.port,
        path=config.path,
    )


if __name__ == "__main__":
    main()
