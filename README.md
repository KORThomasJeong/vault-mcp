# vault-mcp

A small **remote MCP server** that lets an LLM (claude.ai, Claude Code, mobile)
**search, read, and write** an [Obsidian](https://obsidian.md) vault organised
with the [PARA](https://fortelabs.com/blog/para/) method — and **save URLs** as
notes.

The server holds **no LLM of its own**. It is a deterministic set of tools; the
connecting model is the brain. When you ask it to "save this to my vault", the
model calls `vault_taxonomy` to see your folder structure, picks the right
folder itself, and calls `vault_write`.

```
Claude Desktop / claude.ai / Claude Code
        │  HTTPS + GitHub OAuth (or Bearer token)
        ▼
 reverse proxy / TLS  ──►  vault-mcp (this server)  ──►  ~/Obsidian/YourVault
```

> **Docs:** [Architecture](docs/ARCHITECTURE.md) ·
> [Authentication](docs/AUTHENTICATION.md) ·
> [Deployment](docs/DEPLOYMENT.md) · [Changelog](docs/CHANGELOG.md)

## Tools

| Tool | What it does |
|---|---|
| `vault_taxonomy` | Returns the folder tree, PARA policy, and subcategory whitelists so the model can choose a destination folder. |
| `vault_search` | `semantic` (hybrid vector search) or `title` (exact name/path lookup). |
| `vault_read` | Returns a note's content. Machine-generated index/log files and legacy dumps are blocked. |
| `vault_write` | Create / overwrite / append a note. The caller supplies the folder. Writes are restricted to PARA buckets; the vault root is never written. |
| `vault_save_url` | Fetch a URL, extract clean text, save it as a note, and return a small preview. |

## Safety

- Every path is resolved and confined to the vault root — no `..` traversal, no absolute paths, no symlink escapes.
- Writes are allowed only under `01-Inbox/`, `10-Projects/`, `20-Areas/`, `30-Resources/`, `docs/`.
- Reads of regenerable index/map/log artifacts and legacy wiki backups are refused (they are huge and waste tokens).
- Auth is required: a static **Bearer token** or **GitHub OAuth** with a user allowlist (see [Authentication](#authentication)).

## Install

```bash
git clone https://github.com/KORThomasJeong/vault-mcp.git
cd vault-mcp
cp .env.example .env        # then edit .env
uv sync
```

Generate an auth token:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

## Configure

All config is via environment (see `.env.example`):

| Var | Required | Default | Notes |
|---|---|---|---|
| `VAULT_PATH` | ✅ | — | Absolute path to the vault root. |
| `AUTH_MODE` |  | inferred | `token` \| `github` \| `none`. See [Authentication](#authentication). |
| `MCP_AUTH_TOKEN` |  | (none) | Bearer token (token mode). |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` |  | (none) | GitHub OAuth app credentials (github mode). |
| `BASE_URL` |  | (none) | Public HTTPS URL of the server (github mode). |
| `GITHUB_ALLOWED_USERS` |  | (none) | Comma-separated GitHub logins allowed to connect. **Required in github mode.** |
| `MCP_HOST` |  | `127.0.0.1` | Use `0.0.0.0` when the proxy reaches it over the LAN (e.g. NPM in Docker), else 502. |
| `MCP_PORT` |  | `8848` | |
| `MCP_PATH` |  | `/mcp` | |
| `JIKJI_BIN` |  | (none) | Optional `jikji` executable. When set, `vault_search` semantic mode prefers `jikji find <VAULT_PATH> ... --json` for bounded local file discovery. |
| `JIKJI_AUTO_PREPARE` |  | `false` | If `true`, add `--auto-prepare` when calling `jikji find`. Default is non-surprising: search existing Jikji indexes only. |
| `FAST_SEARCH_BIN` |  | (none) | Warm semantic-search front-end, called `<bin> "<query>" -n <limit>`. Preferred over `QMD_BIN`. |
| `QMD_BIN` |  | `qmd` | Fallback semantic search helper. Blank + no `FAST_SEARCH_BIN` → that mode is disabled. |
| `WIKI_QUERY_BIN` |  | `wiki-query` | Title/path search helper. Blank → disabled. |
| `SAVE_LINK_BIN` |  | `obsidian-save-link` | URL→note helper. Blank → disabled. |
| `INDEX_REBUILD_CMD` |  | (none) | Command run when a tool is called with `rebuild_index=true`. |

The search and URL-save tools shell out to optional companion CLIs. If you set
`JIKJI_BIN`, semantic search prefers Jikji's prebuilt local-discovery index for
the vault root and falls back to the older `FAST_SEARCH_BIN` / `QMD_BIN` path if
the Jikji index is not ready. If you don't install any helpers, those tools
simply report that they're disabled — read/write/taxonomy still work.

## Run

```bash
uv run vault-mcp
# serves Streamable HTTP at http://127.0.0.1:8848/mcp
```

Expose it through your existing reverse proxy (nginx / Nginx Proxy Manager /
Caddy / Cloudflare) so that `https://your-host/mcp` forwards to `127.0.0.1:8848`.
Enable WebSocket/streaming pass-through and disable response buffering so SSE
works (for nginx: `proxy_buffering off;`, a long `proxy_read_timeout`).

## Authentication

| Mode | How clients authenticate | Works with |
|---|---|---|
| `token` | `Authorization: Bearer <token>` header | Claude Code (`--header`). **Not** the Claude Desktop / claude.ai custom-connector UI (no header field). |
| `github` | GitHub OAuth (browser), restricted to `GITHUB_ALLOWED_USERS` | Claude Desktop / claude.ai remote connectors, Claude Code. |
| `none` | nothing | trusted/private networks only. |
| `github` + token | both at once (MultiAuth) | Desktop via OAuth **and** CLI/automation via token, one server. |

> **OAuth authenticates, the allowlist authorizes.** In `github` mode the server
> refuses to start unless `GITHUB_ALLOWED_USERS` is set — otherwise *any* GitHub
> account could connect, which is more open than a token.

> **Both at once:** set `MCP_AUTH_TOKEN` alongside `github` mode and the server
> accepts GitHub OAuth *and* the static token simultaneously (MultiAuth). Details
> in [docs/AUTHENTICATION.md](docs/AUTHENTICATION.md).

### 범위 토큰 (다른 서비스용 제한 토큰)

본부 같은 다른 서비스에 볼트를 열어 줄 때 쓰는 제한된 Bearer 토큰이다. 주인 토큰·GitHub
로그인에 **더해** 받으며(`token`·`github` 모드 모두), 그 둘의 동작은 바뀌지 않는다.
`none` 모드에서는 인증이 없으므로 범위도 적용되지 않는다.

토큰 파일(`TOKENS_FILE`, 기본 `~/.config/vault-mcp/tokens.json`, 권한 0600 권장)에는
토큰 원문이 아니라 **sha256 hex**만 둔다.

```json
{"tokens": [
  {"name": "hq-teams", "sha256": "<hex64>", "write_prefix": "20-Areas/본부/", "exec": false, "save_url": false},
  {"name": "hq-local", "sha256": "<hex64>", "write_prefix": null, "exec": false, "save_url": false},
  {"name": "folder-lister", "sha256": "<hex64>", "write_prefix": null, "exec": false, "save_url": false,
   "exec_allow": ["ls 01-Inbox"]}
]}
```

- 해시 만들기(토큰은 표준입력으로 받는다 — 명령줄 인자로 넘기면 셸 기록·`ps`에 남는다):
  `python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.readline().rstrip("\r\n").encode()).hexdigest())'`
  을 실행하고 토큰을 붙여 넣은 뒤 Enter.
- 파일이 없으면 범위 토큰도 없다. 파일이 바뀌면(mtime·크기) 다음 요청에서 다시 읽으므로 재시작이
  필요 없다 — 새 토큰은 바로 통하고 지운 토큰은 바로 401. 파일이 깨지면 범위 토큰을 모두 막는다.
- 읽기·검색·분류 도구는 그대로 쓸 수 있다.
- `vault_write`: 최종 경로(`..`·절대경로·심볼릭 링크를 풀고, NFC 기준)가 `write_prefix` 아래가
  아니면 `{"error":"이 토큰은 20-Areas/본부/ 아래에만 쓸 수 있습니다"}`. 대소문자가 다르거나 NFD로
  쓴 접두어, 백슬래시도 거절한다. `write_prefix: null`이면 쓰기는 전부 거절.
- 본문·frontmatter에 비밀값 꼴(`sk-`, `ghp_`, `github_pat_`, `xoxb-`, `AKIA`, `AIza`, `hqt_`·`hqv_`·`hqc_`,
  JWT, `PRIVATE KEY` 등)이 있으면 `{"error":"비밀값으로 보이는 글이 있어 쓰지 않았습니다"}`.
- `vault_exec`·`vault_save_url`은 `exec`·`save_url`이 `true`가 아니면 거절한다. 단, 아래
  `exec_allow`에 적힌 명령은 `exec`가 `false`여도 실행한다.
- `append_outside`(선택, 참/거짓): 참이면 `write_prefix` 밖의 **이미 있는** 노트에도 `mode: append`로 덧붙일 수 있다. 새로 만들기·덮어쓰기는 그대로 접두사 안에서만.
- `exec_allow`(선택, 문자열 목록): 정해진 명령 몇 개만 열어 주는 최소 권한. `exec: true`는
  `vault_exec` 전체(`rm`·`mv`·`cp`·`hermes`·스크립트 실행 포함)를 열므로, 폴더 목록 하나만
  필요하면 이쪽을 쓴다.
  - 보낸 `command`가 목록의 한 줄과 **글자 그대로 같을 때만** 실행한다. 부분 일치·패턴·공백
    정리·따옴표 해석은 하지 않는다(뒤에 공백 하나만 붙어도 거절).
  - 유니코드 정규화도 하지 않는다. 한글 경로는 디스크에 있는 형태(보통 NFC)로 적고, 호출하는
    쪽도 같은 형태로 보내야 한다. NFC와 NFD는 서로 다른 명령으로 본다.
  - 일치해도 `vault_exec`의 기존 검사(허용 명령, 셸 문법 금지, 볼트 안 경로)를 그대로 거친다.
    적어 둔 명령은 `rm`이어도 실행되니 필요한 것만 적는다.
  - 칸이 없거나 `null`·빈 목록이면 없는 것과 같다. 목록이 아니거나 빈 문자열·문자열이 아닌 값이
    섞이면 그 토큰 항목 전체를 뺀다(401).
- `rebuild_index=true`는 무시하고 `"index":"범위 토큰은 색인을 다시 만들 수 없습니다"`를 돌려준다(쓰기는 한다).
- 같은 sha256이 두 번 이상 있으면 경고(이름만)를 남기고 그 항목들을 모두 뺀다.

### Set up GitHub OAuth (github mode)

1. Register an OAuth App at <https://github.com/settings/developers> → **New OAuth App**:
   - **Homepage URL**: `https://your-host`
   - **Authorization callback URL**: `https://your-host/auth/callback`
2. Copy the **Client ID**, generate a **Client secret**, and put them plus
   `BASE_URL=https://your-host`, `AUTH_MODE=github`, and
   `GITHUB_ALLOWED_USERS=<your-login>` in `.env`.
3. Restart the server.

### Connect from Claude Code

```bash
# token mode
claude mcp add --transport http vault https://your-host/mcp \
  --header "Authorization: Bearer <your-token>"

# github mode (OAuth — opens a browser)
claude mcp add --transport http vault https://your-host/mcp
```

### Connect from Claude Desktop / claude.ai

Settings → Connectors → add a custom connector pointing at `https://your-host/mcp`.
Use **github mode** — the desktop/web connector UI authenticates via OAuth and
has no field for a static Bearer token.

## Develop

```bash
uv run --extra dev pytest
```

## License

MIT
