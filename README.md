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
| `vault_search` | `semantic` (hybrid vector search) or `title` (exact name/path lookup). `engine`(`qa`\|`autorag`)·`vault`(`main`\|`archive`\|`all`)로 검색 엔진과 볼트를 고른다 — [볼트 검색 엔진](#볼트-검색-엔진-qa--autorag) 참고. |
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
| `VAULT_SEARCH_ENGINE` |  | `qa` | `vault_search`에서 `engine`을 생략했을 때 쓸 엔진. `qa` \| `autorag`. |
| `AUTORAG_MCP_URL` |  | (none) | AutoRAG Lite HTTP MCP 주소(예: `http://127.0.0.1:18765/mcp`). 비어 있으면 `autorag` 엔진은 늘 `qa`로 넘어간다. |
| `AUTORAG_MCP_TOKEN` |  | (none) | AutoRAG HTTP MCP 소유자 토큰(`Authorization: Bearer`). |
| `AUTORAG_VAULT_ROOTS` |  | (none) | AutoRAG 쪽 볼트 사본 경로 → 볼트 이름. `경로=main,경로=archive` 꼴. |
| `AUTORAG_TIMEOUT` |  | `15` | AutoRAG 호출 전체 시간 제한(초). 넘으면 `qa`로 넘어간다. |

The search and URL-save tools shell out to optional companion CLIs. If you set
`JIKJI_BIN`, semantic search prefers Jikji's prebuilt local-discovery index for
the vault root and falls back to the older `FAST_SEARCH_BIN` / `QMD_BIN` path if
the Jikji index is not ready. If you don't install any helpers, those tools
simply report that they're disabled — read/write/taxonomy still work.

## 볼트 검색 엔진 (qa / autorag)

`vault_search mode=semantic`은 엔진 두 개 중 하나로 찾는다.

| 엔진 | 무엇 | 볼트 |
|---|---|---|
| `qa` (기본) | 지금까지의 경로 — `JIKJI_BIN` → `FAST_SEARCH_BIN`(qa-search 데몬) → `QMD_BIN` | main만 |
| `autorag` | [AutoRAG](https://github.com/Marker-Inc-Korea/AutoRAG) Lite(모델 없음)의 HTTP MCP `autorag.search` | main / archive / all |

- 인자: `engine`(`qa`\|`autorag`, 생략하면 `VAULT_SEARCH_ENGINE`), `vault`(`main` 기본 \| `archive` \| `all`).
  `engine=qa`·`vault=main`(둘 다 생략한 경우 포함)면 출력이 예전과 한 글자도 다르지 않다.
- `qa`에 `vault=archive`을 주면 찾지 않고 `engine='autorag'`를 쓰라는 안내만 돌려준다.
  `vault=all`이면 안내 한 줄 뒤에 main 결과를 붙인다.
- `mode=title`은 엔진과 상관없이 main Wiki 제목·별칭만 찾는다(`vault`가 main가 아니면 안내).

### autorag 엔진이 하는 일

1. `AUTORAG_MCP_URL`에 streamable HTTP로 붙어(`Authorization: Bearer <AUTORAG_MCP_TOKEN>`)
   `autorag.search`(`query`, `topK`, `scope`)를 부른다. 연결·호출 전체에 `AUTORAG_TIMEOUT`초 제한.
2. `vault=main|archive`이면 해당 사본 경로를 `scope`로 넘긴다(AutoRAG 문서: scope는 절대 경로·검색 루트 상대
   경로·가상 경로를 받는다). AutoRAG가 scope를 거절하거나, scope로 찾은 결과가 0개면(검색 루트 밖 절대 경로
   scope는 AutoRAG가 오류 없이 빈 결과를 낸다) scope 없이 100개를 받아 결과 경로로 거른다.
   어느 쪽이든 결과 경로로 한 번 더 거른다.
3. 결과의 `source`(사본의 실제 절대 경로)를 `AUTORAG_VAULT_ROOTS`로 볼트 기준 상대 경로로 바꾼다.
   사본 폴더가 심볼릭 링크라 경로가 어긋나면 `metadata.virtualPath`(`/<사본 폴더 이름>/…`)로 한 번 더 맞춘다.
   어느 볼트에도 속하지 않는 결과는 버린다.
   - main: `30-Resources/AI/note.md`처럼 `vault_read`에 그대로 넣을 수 있는 경로. `vault_read`가 막는
     경로(`Wiki/_maps/` 등)는 결과에서 뺀다.
   - archive: `archive:문서/…md`처럼 머리를 붙이고 "읽기 미지원"이라고 적는다(이 서버는 archive 볼트를 읽지 않는다).
4. `include_wiki=false`(기본)면 `Wiki/` 아래 결과를 뺀다.
5. 출력: 첫 줄 `검색 엔진: AutoRAG (볼트: …)`, 그다음 `순위. 제목 (점수)` / `경로:` / `발췌:`.

### 실패하면 qa로 넘어간다

연결 거부, 시간 초과, 401, AutoRAG 도구 오류(`index-not-ready` 등), 설정 누락 등 무엇이든 실패하면
`qa` 엔진으로 다시 찾고 맨 위에 한 줄을 붙인다.

```
AutoRAG를 쓰지 못해 기본 검색(qa)으로 찾았습니다: 연결 실패 — ConnectError: …
```

- `vault=all`이면 "archive 볼트 결과는 빠졌습니다" 한 줄이 더 붙는다.
- `vault=archive`은 qa가 찾을 수 없으므로 실패 이유만 돌려준다.
- 이유 글에 토큰 원문은 남기지 않는다.

### 범위 토큰과 검색

범위 토큰(`TOKENS_FILE`)은 지금 검색 결과를 거르지 않는다(위 "범위 토큰" 절: 읽기·검색·분류 도구는 그대로).
autorag 엔진도 같다 — 범위 토큰으로도 `vault=archive|all`을 찾을 수 있다.

### 운영 배치 예시

```
VAULT_SEARCH_ENGINE=qa
AUTORAG_MCP_URL=http://127.0.0.1:18765/mcp   # 다른 호스트면 SSH 터널 등으로 연결
AUTORAG_MCP_TOKEN=<AutoRAG 소유자 토큰>
AUTORAG_VAULT_ROOTS=/srv/autorag/vaults/main-vault=main,/srv/autorag/vaults/archive-vault=archive
AUTORAG_TIMEOUT=15
```

`AUTORAG_VAULT_ROOTS`의 경로는 **AutoRAG가 도는 호스트의 사본 경로**다(vault-mcp 서버의 원본 경로가 아니다).
AutoRAG 설정의 검색 경로(`searchPaths`)와 같게 적어야 `scope`가 그대로 통한다(다르면 매번 scope 없이 한 번 더 부르게 된다).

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
  {"name": "hq-local", "sha256": "<hex64>", "write_prefix": null, "exec": false, "save_url": false}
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
- `vault_exec`·`vault_save_url`은 `exec`·`save_url`이 `true`가 아니면 거절한다.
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
