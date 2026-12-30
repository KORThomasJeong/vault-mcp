"""Scoped static tokens: limited bearer tokens for other services (e.g. 본부).

The token file holds only sha256 hex digests, never the raw tokens:

    {"tokens": [
      {"name": "hq-teams", "sha256": "<hex64>", "write_prefix": "20-Areas/본부/",
       "exec": false, "save_url": false, "exec_allow": ["ls 01-Inbox"]},
      {"name": "hq-local", "sha256": "<hex64>", "write_prefix": null,
       "exec": false, "save_url": false}
    ]}

* A missing file means no scoped tokens. The file is re-read on the next request
  whenever its mtime/size changes, so adding or removing a token needs no restart.
  A broken file fails closed (no scoped tokens) until it is fixed.
* A scoped token is accepted *in addition to* the owner token / GitHub OAuth. It is
  marked ``trusted`` (the allowlist middleware lets it through) and carries its
  limits in the ``vault_scope`` claim, which the tools enforce:
    - vault_write: the final path (after `..`, absolute paths and symlinks are
      resolved; NFC) must sit under ``write_prefix``; ``null`` denies all writes;
      the body / frontmatter must not look like it contains a secret.
      With ``append_outside: true`` (and a non-null prefix) mode='append' may
      also add to an *existing* note elsewhere; create/overwrite stay limited.
    - vault_exec / vault_save_url: refused unless the matching flag is true.
    - vault_exec with ``exec`` false still runs a command that is literally equal
      to one of the optional ``exec_allow`` strings (no trimming, patterns or
      Unicode normalisation).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fastmcp.server.auth import AccessToken, TokenVerifier

from .guards import GuardError

logger = logging.getLogger(__name__)

SCOPE_CLAIM = "vault_scope"
SECRET_ERROR = "비밀값으로 보이는 글이 있어 쓰지 않았습니다"
NO_REINDEX_NOTE = "범위 토큰은 색인을 다시 만들 수 없습니다"
SCOPED_SUB_PREFIX = "scoped:"
NO_WRITE_ERROR = "이 토큰은 쓰기 권한이 없습니다"

_HEX64 = re.compile(r"[0-9a-f]{64}")


class ScopeError(GuardError):
    """A scoped token tried something outside its scope."""


@dataclass(frozen=True)
class TokenScope:
    name: str
    write_prefix: str | None
    exec: bool
    save_url: bool
    exec_allow: tuple[str, ...] = ()
    append_outside: bool = False

    def write_limits(self, mode: str) -> dict:
        """write_note keyword arguments. With ``append_outside`` an append may
        leave ``write_prefix`` (write_note only appends to existing notes)."""
        if self.write_prefix is None:
            raise ScopeError(NO_WRITE_ERROR)
        if self.append_outside and mode == "append":
            return {}
        return {"scope_prefix": self.write_prefix}

    @classmethod
    def from_claims(cls, claims: dict[str, Any] | None) -> "TokenScope | None":
        raw = (claims or {}).get(SCOPE_CLAIM)
        if not isinstance(raw, dict):
            return None
        prefix = raw.get("write_prefix")
        try:
            exec_allow = parse_exec_allow(raw.get("exec_allow"))
        except ValueError:
            exec_allow = ()
        return cls(
            name=str(raw.get("name") or ""),
            write_prefix=prefix if isinstance(prefix, str) and prefix else None,
            exec=raw.get("exec") is True,
            save_url=raw.get("save_url") is True,
            exec_allow=exec_allow,
            append_outside=raw.get("append_outside") is True,
        )


def parse_exec_allow(raw: Any) -> tuple[str, ...]:
    """The exact commands as written (never normalised); None means none."""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or not all(
        isinstance(c, str) and c.strip() for c in raw
    ):
        raise ValueError("exec_allow must be a list of non-empty strings")
    return tuple(raw)


def scope_error_message(prefix: str) -> str:
    return f"이 토큰은 {prefix} 아래에만 쓸 수 있습니다"


def normalize_prefix(raw: str) -> str:
    """NFC, forward slashes only, relative, no `.`/`..`, trailing `/`."""
    if not isinstance(raw, str):
        raise ValueError("write_prefix must be a string or null")
    p = unicodedata.normalize("NFC", raw.strip())
    if not p or "\\" in p or p.startswith(("/", "~")) or ":" in p:
        raise ValueError(f"invalid write_prefix: {raw!r}")
    parts = [s for s in p.split("/") if s]
    if not parts or any(s in (".", "..") for s in parts):
        raise ValueError(f"invalid write_prefix: {raw!r}")
    return "/".join(parts) + "/"


def ensure_under_prefix(vault_root: Path, target: Path, prefix: str) -> None:
    """Raise ScopeError unless `target`, fully resolved, is inside `prefix`.

    `target` is resolved again here (symlinks followed), made vault-relative and
    compared case-sensitively. The resolved path must start with the NFC prefix
    both as stored on disk and after NFC normalisation, so an NFD look-alike
    directory (a different directory on Linux) never counts as the prefix.
    """
    pfx = normalize_prefix(prefix)
    msg = scope_error_message(pfx)
    root = vault_root.resolve()
    try:
        resolved = target.resolve()
        rel = resolved.relative_to(root).as_posix()
    except (OSError, RuntimeError, ValueError):
        raise ScopeError(msg) from None
    if not (rel.startswith(pfx) and unicodedata.normalize("NFC", rel).startswith(pfx)):
        raise ScopeError(msg)


def ensure_input_under_prefix(rel: str, prefix: str) -> None:
    """Lexical check on the caller's (folder/filename) before touching disk:
    no backslashes, no absolute path, no `.`/`..` segments, and it must
    literally start with the prefix (case- and normalisation-sensitive)."""
    pfx = normalize_prefix(prefix)
    msg = scope_error_message(pfx)
    if "\\" in rel or rel.startswith(("/", "~")):
        raise ScopeError(msg)
    if any(seg in (".", "..") for seg in rel.split("/")):
        raise ScopeError(msg)
    if not rel.startswith(pfx):
        raise ScopeError(msg)


# --- secret-looking text ----------------------------------------------------

# Distinctive vendor prefixes match anywhere (so `my_ghp_…` or `key=AKIA…` is
# still caught). Only the generic `sk-` keeps a guard against a preceding
# letter/digit, so prose such as "risk-…" / "task-…" isn't mistaken for a key.
_SECRET_PATTERNS = re.compile(
    "|".join(
        [
            r"(?<![A-Za-z0-9])sk-(?:ant-)?[A-Za-z0-9_\-]{16,}",
            r"[sr]k_live_[A-Za-z0-9]{16,}",
            r"gh[pousr]_[A-Za-z0-9]{20,}",
            r"github_pat_[A-Za-z0-9_]{20,}",
            r"xox[bp]-[A-Za-z0-9\-]{10,}",
            r"AKIA[0-9A-Z]{16}",
            r"AIza[0-9A-Za-z_\-]{30,}",
            r"hq[bmtcv]_[A-Za-z0-9_\-]{16,}",
            r"bsmcp_[A-Za-z0-9_\-]{16,}",
            r"musemcp_[A-Za-z0-9_\-]{16,}",
            r"eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.",
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----",
        ]
    )
)


def contains_secret(*values: Any) -> bool:
    """True if any value (strings, or nested dict/list data) looks like a secret."""
    for v in values:
        if v is None:
            continue
        text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
        if _SECRET_PATTERNS.search(text):
            return True
    return False


# --- token file + verifier --------------------------------------------------


def _parse_tokens(data: Any) -> dict[str, TokenScope]:
    if not isinstance(data, dict) or not isinstance(data.get("tokens"), list):
        raise ValueError('token file must be {"tokens": [...]}')
    out: dict[str, TokenScope] = {}
    duplicates: dict[str, list[str]] = {}
    for i, entry in enumerate(data["tokens"]):
        try:
            if not isinstance(entry, dict):
                raise ValueError("entry is not an object")
            name = entry.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("missing name")
            digest = str(entry.get("sha256", "")).strip().lower()
            if not _HEX64.fullmatch(digest):
                raise ValueError("sha256 must be 64 hex chars")
            prefix = entry.get("write_prefix")
            prefix = None if prefix is None else normalize_prefix(prefix)
            exec_allow = parse_exec_allow(entry.get("exec_allow"))
            if digest in duplicates:
                duplicates[digest].append(name.strip())
                continue
            if digest in out:
                duplicates[digest] = [out.pop(digest).name, name.strip()]
                continue
            out[digest] = TokenScope(
                name=name.strip(),
                write_prefix=prefix,
                exec=entry.get("exec") is True,
                save_url=entry.get("save_url") is True,
                exec_allow=exec_allow,
                append_outside=entry.get("append_outside") is True,
            )
        except ValueError as e:
            # Never log the entry itself; the name is enough to find it.
            label = entry.get("name") if isinstance(entry, dict) else None
            logger.warning("tokens file: skipping entry #%d (%s): %s", i, label, e)
    for names in duplicates.values():
        # Same hash listed twice: which scope applies is ambiguous, so neither.
        logger.warning(
            "tokens file: duplicate sha256 for entries %s; dropping all of them",
            ", ".join(repr(n) for n in names),
        )
    return out


class ScopedTokenVerifier(TokenVerifier):
    """Accept bearer tokens whose sha256 is listed in the token file."""

    def __init__(self, tokens_file: Path, scopes: list[str] | None = None):
        super().__init__()
        self.tokens_file = Path(tokens_file)
        # OAuth scopes granted to every scoped token. "user" matches what the
        # GitHub resource requires, so the token isn't refused with
        # insufficient_scope; the *vault* limits live in SCOPE_CLAIM.
        self._scopes_claim = list(scopes or ["user"])
        self._lock = threading.Lock()
        self._stamp: tuple[int, ...] | None = None
        self._tokens: dict[str, TokenScope] = {}

    def _current(self) -> dict[str, TokenScope]:
        try:
            st = self.tokens_file.stat()
        except FileNotFoundError:
            with self._lock:
                self._stamp, self._tokens = None, {}
            return {}
        except OSError as e:
            logger.warning("tokens file unreadable (%s); no scoped tokens", e)
            return {}
        # mtime alone can miss a same-size rewrite within the clock tick, or a
        # file swapped in by rename with its mtime preserved; inode/ctime catch it.
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)
        with self._lock:
            if stamp == self._stamp:
                return self._tokens
            try:
                data = json.loads(self.tokens_file.read_text(encoding="utf-8"))
                tokens = _parse_tokens(data)
            except (OSError, ValueError) as e:
                logger.warning("tokens file invalid (%s); no scoped tokens", type(e).__name__)
                tokens = {}
            self._stamp, self._tokens = stamp, tokens
            return tokens

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        scope = self._current().get(digest)
        if scope is None:
            return None
        claims = {
            "sub": f"{SCOPED_SUB_PREFIX}{scope.name}",
            "client_id": f"vault-mcp-scoped:{scope.name}",
            # Holding a registered token is the authorization (like the owner
            # token); the limits travel in SCOPE_CLAIM and the tools enforce them.
            "trusted": True,
            "scopes": self._scopes_claim,
            SCOPE_CLAIM: asdict(scope),
        }
        if not scope.exec_allow:
            del claims[SCOPE_CLAIM]["exec_allow"]
        if not scope.append_outside:
            del claims[SCOPE_CLAIM]["append_outside"]
        return AccessToken(
            # The raw token stays out of the claims; the hash is enough to trace.
            token=digest,
            client_id=claims["client_id"],
            scopes=self._scopes_claim,
            expires_at=None,
            subject=claims["sub"],
            claims=claims,
        )


def current_scope() -> TokenScope | None:
    """The scope of the current request's token, or None (owner / OAuth / no auth).

    Fails closed: a token that is plainly a scoped one (``sub`` starts with
    ``scoped:``) but whose scope claim is missing or malformed gets a scope that
    allows no writes, no exec and no save_url."""
    from fastmcp.server.dependencies import get_access_token

    token = get_access_token()
    if token is None:
        return None
    claims = getattr(token, "claims", None) or {}
    scope = TokenScope.from_claims(claims)
    if scope is None and str(claims.get("sub") or "").startswith(SCOPED_SUB_PREFIX):
        return TokenScope(
            name=str(claims["sub"])[len(SCOPED_SUB_PREFIX):],
            write_prefix=None,
            exec=False,
            save_url=False,
        )
    return scope
