"""Runtime configuration, read once from the environment.

Everything that is machine- or user-specific (the vault location, the auth
token, helper binary names) lives here so the rest of the code stays generic and
the public repository never hard-codes a personal path or secret.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .autorag import ENGINE_CHOICES, VaultRoot, parse_vault_roots


def _env_flag(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    vault_path: Path
    # auth
    auth_mode: str            # "token" | "github" | "none"
    auth_token: str | None
    base_url: str | None
    github_client_id: str | None
    github_client_secret: str | None
    github_allowed_users: frozenset[str]
    # scoped static tokens (sha256 only); re-read when the file changes
    tokens_file: Path
    # transport
    host: str
    port: int
    path: str
    # helper binaries
    jikji_bin: str | None
    jikji_auto_prepare: bool
    fast_search_bin: str | None
    qmd_bin: str | None
    wiki_query_bin: str | None
    save_link_bin: str | None
    index_rebuild_cmd: str | None
    # command printing the vault taxonomy as JSON (sole reader of the whitelists)
    taxonomy_cmd: str | None
    # transcript-done webhook (STT-web → auto MOM). The route is only mounted
    # when transcript_hook_secret is set — no secret, no unauthenticated way to
    # fire a headless `claude -p`.
    transcript_hook_secret: str | None
    claude_bin: str
    transcript_hook_timeout: int
    transcript_allowed_tools: str
    transcript_mcp_config: str | None
    transcript_prompt_guide: str
    transcript_root: str
    # vault_search 엔진 선택(qa = 기존 qa-search 경로, autorag = AutoRAG Lite HTTP MCP)
    vault_search_engine: str = "qa"
    autorag_mcp_url: str | None = None
    autorag_mcp_token: str | None = None
    autorag_vault_roots: tuple[VaultRoot, ...] = ()
    autorag_timeout: float = 15.0

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "Config":
        env = os.environ if environ is None else environ

        raw_vault = env.get("VAULT_PATH", "").strip()
        if not raw_vault:
            raise RuntimeError(
                "VAULT_PATH is required. Set it to the absolute path of your vault."
            )
        vault_path = Path(raw_vault).expanduser().resolve()
        if not vault_path.is_dir():
            raise RuntimeError(f"VAULT_PATH does not point to a directory: {vault_path}")

        def opt(name: str) -> str | None:
            value = env.get(name, "").strip()
            return value or None

        auth_token = opt("MCP_AUTH_TOKEN")
        github_client_id = opt("GITHUB_CLIENT_ID")
        # Default mode preserves backwards compatibility: explicit AUTH_MODE wins,
        # otherwise infer from which credentials are present.
        auth_mode = (opt("AUTH_MODE") or "").lower()
        if not auth_mode:
            if github_client_id:
                auth_mode = "github"
            elif auth_token:
                auth_mode = "token"
            else:
                auth_mode = "none"
        if auth_mode not in ("token", "github", "none"):
            raise RuntimeError(f"AUTH_MODE must be token|github|none, got {auth_mode!r}")

        allowed = frozenset(
            u.strip().lower()
            for u in (env.get("GITHUB_ALLOWED_USERS", "") or "").split(",")
            if u.strip()
        )

        if auth_mode == "github":
            # Fail closed: never start an internet-facing OAuth server that lets
            # *any* authenticated GitHub user in.
            missing = [
                name
                for name, val in (
                    ("GITHUB_CLIENT_ID", github_client_id),
                    ("GITHUB_CLIENT_SECRET", opt("GITHUB_CLIENT_SECRET")),
                    ("BASE_URL", opt("BASE_URL")),
                )
                if not val
            ]
            if missing:
                raise RuntimeError(
                    "AUTH_MODE=github requires: " + ", ".join(missing)
                )
            if not allowed:
                raise RuntimeError(
                    "AUTH_MODE=github requires GITHUB_ALLOWED_USERS (comma-separated "
                    "GitHub logins) so only you can connect."
                )

        engine = (opt("VAULT_SEARCH_ENGINE") or "qa").lower()
        if engine not in ENGINE_CHOICES:
            raise RuntimeError(
                f"VAULT_SEARCH_ENGINE은 {'|'.join(ENGINE_CHOICES)} 중 하나여야 합니다: {engine!r}"
            )
        try:
            autorag_roots = parse_vault_roots(env.get("AUTORAG_VAULT_ROOTS"))
        except ValueError as e:
            raise RuntimeError(str(e)) from None
        raw_timeout = opt("AUTORAG_TIMEOUT") or "15"
        try:
            autorag_timeout = float(raw_timeout)
        except ValueError:
            raise RuntimeError(f"AUTORAG_TIMEOUT은 초 단위 숫자여야 합니다: {raw_timeout!r}") from None
        if autorag_timeout <= 0:
            raise RuntimeError(f"AUTORAG_TIMEOUT은 0보다 커야 합니다: {raw_timeout!r}")

        return cls(
            vault_path=vault_path,
            auth_mode=auth_mode,
            auth_token=auth_token,
            base_url=opt("BASE_URL"),
            github_client_id=github_client_id,
            github_client_secret=opt("GITHUB_CLIENT_SECRET"),
            github_allowed_users=allowed,
            tokens_file=Path(
                opt("TOKENS_FILE") or "~/.config/vault-mcp/tokens.json"
            ).expanduser(),
            host=env.get("MCP_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=int(env.get("MCP_PORT", "8848").strip() or "8848"),
            path=env.get("MCP_PATH", "/mcp").strip() or "/mcp",
            jikji_bin=opt("JIKJI_BIN"),
            jikji_auto_prepare=_env_flag(env, "JIKJI_AUTO_PREPARE", default=False),
            fast_search_bin=opt("FAST_SEARCH_BIN"),
            qmd_bin=opt("QMD_BIN"),
            wiki_query_bin=opt("WIKI_QUERY_BIN"),
            save_link_bin=opt("SAVE_LINK_BIN"),
            index_rebuild_cmd=opt("INDEX_REBUILD_CMD"),
            taxonomy_cmd=opt("TAXONOMY_CMD"),
            transcript_hook_secret=opt("TRANSCRIPT_HOOK_SECRET"),
            claude_bin=opt("CLAUDE_BIN") or "claude",
            transcript_hook_timeout=int(
                env.get("TRANSCRIPT_HOOK_TIMEOUT", "1800").strip() or "1800"
            ),
            transcript_allowed_tools=(
                opt("TRANSCRIPT_ALLOWED_TOOLS")
                # The vault MCP is registered with Claude as the claude.ai
                # connector "Thomas", so its tools are namespaced
                # `mcp__claude_ai_Thomas__*` — NOT `mcp__thomas__*`. A mismatch
                # here silently denies vault_write and the headless run exits 0
                # having written nothing.
                or "mcp__claude_ai_Thomas__vault_read,"
                "mcp__claude_ai_Thomas__vault_write,"
                "mcp__claude_ai_Thomas__vault_taxonomy,"
                "mcp__claude_ai_Thomas__vault_search"
            ),
            transcript_mcp_config=opt("TRANSCRIPT_MCP_CONFIG"),
            transcript_prompt_guide=(
                opt("TRANSCRIPT_PROMPT_GUIDE")
                or "10-Projects/SK에코플랜트 AI Transformation/Operating-Model/"
                "화자분리 전사본 기반 회의록 정리 프롬프트.md"
            ),
            transcript_root=(
                opt("TRANSCRIPT_ROOT")
                or "10-Projects/SK에코플랜트 AI Transformation/Transcripts"
            ),
            vault_search_engine=engine,
            autorag_mcp_url=opt("AUTORAG_MCP_URL"),
            autorag_mcp_token=opt("AUTORAG_MCP_TOKEN"),
            autorag_vault_roots=autorag_roots,
            autorag_timeout=autorag_timeout,
        )
