import subprocess

import pytest
from fastmcp import Client

from vault_mcp import server as server_mod
from vault_mcp.config import Config
from vault_mcp.server import build_server, run_vault_exec


@pytest.fixture
def config(tmp_path):
    vault = tmp_path / "vault"
    (vault / "01-Inbox").mkdir(parents=True)
    (vault / "01-Inbox" / "note.md").write_text("# hi", encoding="utf-8")
    (vault / "01-Inbox" / "other.md").write_text("# other", encoding="utf-8")
    env = {"VAULT_PATH": str(vault)}
    return Config.from_env(env)


@pytest.fixture
def server(config):
    return build_server(config)


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("Host secret\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    return home


def _payload(result):
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return result.content[0].text


async def _exec(server, command):
    async with Client(server) as client:
        res = await client.call_tool("vault_exec", {"command": command})
    return _payload(res)


def _assert_refused(out):
    assert out["ok"] is False
    assert "exit_code" not in out  # never ran


# --- allowed -----------------------------------------------------------


async def test_allowed_echo_runs(server):
    out = await _exec(server, "echo 'vault_exec works'")
    assert out["ok"] is True
    assert out["stdout"] == "vault_exec works"
    assert out["exit_code"] == 0


async def test_allowed_bare_ls(server):
    out = await _exec(server, "ls")
    assert out["ok"] is True
    assert "01-Inbox" in out["stdout"]


async def test_allowed_ls_runs_in_vault_cwd(server):
    out = await _exec(server, "ls -la 01-Inbox")
    assert out["ok"] is True
    assert "note.md" in out["stdout"]


async def test_allowed_glob_is_expanded_inside_vault(server):
    out = await _exec(server, "ls 01-Inbox/*.md")
    assert out["ok"] is True
    assert "note.md" in out["stdout"] and "other.md" in out["stdout"]


async def test_allowed_cat_note(server):
    out = await _exec(server, "cat 01-Inbox/note.md")
    assert out["ok"] is True
    assert out["stdout"] == "# hi"


async def test_allowed_find_with_patterns(server):
    # The documented filename-search pattern must keep working.
    out = await _exec(server, "find . -iname '*note*' -not -path '*/.*'")
    assert out["ok"] is True
    assert "note.md" in out["stdout"]


async def test_allowed_find_without_start_point_defaults_to_vault(server):
    out = await _exec(server, "find -name 'note.md'")
    assert out["ok"] is True
    assert "note.md" in out["stdout"]


async def test_mv_inside_vault(server, config):
    out = await _exec(server, "mv 01-Inbox/note.md 01-Inbox/renamed.md")
    assert out["ok"] is True
    assert (config.vault_path / "01-Inbox" / "renamed.md").exists()
    assert not (config.vault_path / "01-Inbox" / "note.md").exists()


async def test_mkdir_and_cp_inside_vault(server, config):
    out = await _exec(server, "mkdir -p 02-Todo/sub")
    assert out["ok"] is True
    out = await _exec(server, "cp 01-Inbox/note.md 02-Todo/sub/")
    assert out["ok"] is True
    assert (config.vault_path / "02-Todo" / "sub" / "note.md").exists()


async def test_rm_inside_vault_allowed_to_run(server, config):
    target = config.vault_path / "01-Inbox" / "note.md"
    out = await _exec(server, f"rm {target}")
    assert "exit_code" in out  # guard let it run
    assert not target.exists()


async def test_hermes_argv_passed_without_shell(server, config, monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="usage\n", stderr="")

    monkeypatch.setattr(server_mod.subprocess, "run", fake_run)
    out = await _exec(server, "hermes --help 'two words'")
    assert out["ok"] is True and out["stdout"] == "usage"
    argv, kwargs = calls[0]
    assert argv == ["hermes", "--help", "two words"]
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == str(config.vault_path)
    assert kwargs["timeout"] == 15


async def test_python3_script_under_hermes_runs(server, fake_home):
    script = fake_home / ".hermes" / "hello.py"
    script.write_text("import sys\nprint('hi', *sys.argv[1:])\n", encoding="utf-8")
    out = await _exec(server, "python3 ~/.hermes/hello.py a b")
    assert out["ok"] is True
    assert out["stdout"] == "hi a b"


async def test_bash_script_under_claude_runs(server, fake_home):
    script = fake_home / ".claude" / "hello.sh"
    script.write_text("echo claude-hook \"$1\"\n", encoding="utf-8")
    out = await _exec(server, "bash ~/.claude/hello.sh x")
    assert out["ok"] is True
    assert out["stdout"] == "claude-hook x"


# --- refused: shell syntax -----------------------------------------------


async def test_command_not_in_allowlist_rejected(server):
    out = await _exec(server, "curl http://evil")
    _assert_refused(out)
    assert "allowlist" in out["error"]
    assert "ls" in out["allowed_prefixes"]


async def test_absolute_binary_path_not_allowlisted(server):
    out = await _exec(server, "/bin/ls")
    _assert_refused(out)
    assert "allowlist" in out["error"]


@pytest.mark.parametrize(
    "command",
    [
        "ls; id",
        "ls && id",
        "ls || id",
        "ls & id",
        "find 01-Inbox -name '*.md' | head -5",
        "echo hello | cat",
        "echo x > f",
        "echo x >> ~/.ssh/authorized_keys",
        "cat < /etc/passwd",
        "echo $(id)",
        "echo `id`",
        "ls\nid",
        "echo 'a;b'",  # even quoted: refuse rather than surprise the caller
    ],
)
async def test_shell_syntax_refused(server, config, command):
    out = await _exec(server, command)
    _assert_refused(out)
    assert "vault_write" in out["error"]
    assert not (config.vault_path / "f").exists()


async def test_dollar_var_not_expanded(server):
    # No shell → no env expansion (previously `echo $SECRET` leaked env vars).
    out = await _exec(server, "echo $HOME")
    assert out["ok"] is True
    assert out["stdout"] == "$HOME"


# --- refused: path confinement ------------------------------------------


async def test_rm_outside_vault_rejected(server):
    out = await _exec(server, "rm /etc/hosts")
    _assert_refused(out)
    assert "confined to the vault root" in out["error"]


async def test_rm_vault_root_itself_rejected(server, config):
    for cmd in ("rm -rf .", f"rm -rf {config.vault_path}", "rm -rf 01-Inbox/.."):
        out = await _exec(server, cmd)
        _assert_refused(out)
    assert (config.vault_path / "01-Inbox" / "note.md").exists()


async def test_rm_dotdot_escape_rejected(server):
    out = await _exec(server, "rm -rf ../")
    _assert_refused(out)


async def test_cat_outside_vault_rejected(server, fake_home):
    out = await _exec(server, "cat ~/.ssh/config")
    _assert_refused(out)
    assert "confined to the vault root" in out["error"]


async def test_cat_etc_rejected(server):
    out = await _exec(server, "cat /etc/passwd")
    _assert_refused(out)


async def test_ls_outside_vault_rejected(server, fake_home):
    out = await _exec(server, "ls -la ~")
    _assert_refused(out)


async def test_glob_matching_outside_vault_rejected(server, fake_home):
    # fake_home gives the vault an outside sibling (../home) for the glob to hit.
    out = await _exec(server, "cat ../*")
    _assert_refused(out)


async def test_symlink_escape_rejected(server, config, fake_home):
    (config.vault_path / "link").symlink_to(fake_home / ".ssh")
    out = await _exec(server, "cat link/config")
    _assert_refused(out)


async def test_mv_out_of_vault_rejected(server, config, tmp_path):
    out = await _exec(server, f"mv 01-Inbox/note.md {tmp_path}/stolen.md")
    _assert_refused(out)
    assert (config.vault_path / "01-Inbox" / "note.md").exists()


async def test_cp_target_directory_option_outside_rejected(server, tmp_path):
    out = await _exec(server, f"cp --target-directory={tmp_path} 01-Inbox/note.md")
    _assert_refused(out)
    out = await _exec(server, f"cp -t {tmp_path} 01-Inbox/note.md")
    _assert_refused(out)


async def test_odd_short_option_rejected(server):
    out = await _exec(server, "cp -t/tmp 01-Inbox/note.md")
    _assert_refused(out)


async def test_mkdir_outside_vault_rejected(server, tmp_path):
    out = await _exec(server, f"mkdir {tmp_path}/evil")
    _assert_refused(out)
    assert not (tmp_path / "evil").exists()


# --- refused: find actions ----------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "find . -exec id {} +",
        "find . -execdir id {} +",
        "find . -ok id {} +",
        "find . -okdir id {} +",
        "find . -name '*.md' -delete",
        "find . -fprint out.txt",
        "find . -fprintf out.txt %p",
        "find . -fls out.txt",
        "find . -files0-from list",
        "find -L .",
        "find -D tree /etc",
    ],
)
async def test_find_dangerous_actions_rejected(server, config, command):
    out = await _exec(server, command)
    _assert_refused(out)
    assert (config.vault_path / "01-Inbox" / "note.md").exists()


async def test_find_start_point_outside_vault_rejected(server):
    out = await _exec(server, "find / -name passwd")
    _assert_refused(out)
    assert "confined to the vault root" in out["error"]


# --- refused: interpreters ----------------------------------------------


async def test_python3_dash_c_rejected(server, fake_home):
    out = await _exec(server, "python3 -c 'import os'")
    _assert_refused(out)


async def test_python3_flag_before_script_rejected(server, fake_home):
    (fake_home / ".hermes" / "hello.py").write_text("print(1)\n", encoding="utf-8")
    out = await _exec(server, "python3 -I ~/.hermes/hello.py")
    _assert_refused(out)


async def test_python3_script_outside_hermes_rejected(server, fake_home, tmp_path):
    evil = tmp_path / "evil.py"
    evil.write_text("print('pwned')\n", encoding="utf-8")
    out = await _exec(server, f"python3 {evil}")
    _assert_refused(out)
    out = await _exec(server, "python3 ~/.hermes/../evil.py")
    _assert_refused(out)


async def test_python3_bare_rejected(server, fake_home):
    out = await _exec(server, "python3")
    _assert_refused(out)


async def test_bash_dash_c_rejected(server, fake_home):
    out = await _exec(server, "bash -c id")
    _assert_refused(out)


async def test_bash_script_outside_claude_rejected(server, fake_home):
    (fake_home / ".hermes" / "x.sh").write_text("echo x\n", encoding="utf-8")
    out = await _exec(server, "bash ~/.hermes/x.sh")
    _assert_refused(out)


def test_run_vault_exec_never_uses_shell(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(server_mod.subprocess, "run", fake_run)
    out = run_vault_exec("echo 'a b' c", tmp_path.resolve())
    assert out["ok"] is True
    assert seen["argv"] == ["echo", "a b", "c"]
    assert seen["kwargs"]["shell"] is False
