"""Installs made under the project's former name (DevHub) keep working after the rename to devtoli."""
import os
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from app import paths
from app.envfile import load_env

ROOT = Path(__file__).resolve().parents[2]


def test_settings_written_for_the_former_name_still_apply():
    env = {"DEVHUB_TOKEN": "t0k", "DEVHUB_DATA": "/old", "DEVTOLI_DATA": "/new", "OTHER": "x"}
    paths.mirror_env(env)
    assert env["DEVTOLI_TOKEN"] == "t0k" and env["DEVTOLI_DATA"] == "/new" and "DEVTOLI_OTHER" not in env
    # an empty new name is "not set" (docker compose passes `DEVTOLI_TOKEN=${DEVTOLI_TOKEN:-}`): the dashboard token an
    # older DEVHUB_TOKEN sets must not be switched off by it
    env = {"DEVHUB_TOKEN": "t0k", "DEVTOLI_TOKEN": ""}
    paths.mirror_env(env)
    assert env["DEVTOLI_TOKEN"] == "t0k"


def test_env_file_written_for_the_former_name_still_applies(tmp_path):
    f = tmp_path / ".env"
    f.write_text("DEVHUB_AGENT_PERMISSIONS=god\nDEVTOLI_MAX_PARALLEL_RUNS=5\n")
    env: dict = {}
    load_env(f, env)
    assert env["DEVTOLI_AGENT_PERMISSIONS"] == "god" and env["DEVTOLI_MAX_PARALLEL_RUNS"] == "5"


def test_an_existing_home_directory_and_database_are_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DEVTOLI_HOME", raising=False)
    monkeypatch.delenv("DEVTOLI_DATA", raising=False)
    assert paths.home() == tmp_path / "devtoli"                      # a fresh install
    (tmp_path / "devhub" / "data").mkdir(parents=True)
    assert paths.home() == tmp_path / "devhub"                       # installed before the rename
    assert paths.setting_dir("DATA", "data") == tmp_path / "devhub" / "data"
    assert paths.database(tmp_path / "devhub" / "data").name == "devtoli.db"
    (tmp_path / "devhub" / "data" / "devhub.db").touch()
    assert paths.database(tmp_path / "devhub" / "data").name == "devhub.db"
    (tmp_path / "devtoli").mkdir()
    assert paths.home() == tmp_path / "devtoli"                      # the operator moved over
    monkeypatch.setenv("DEVTOLI_HOME", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("DEVTOLI_DATA", "~/custom")
    assert paths.home() == tmp_path / "elsewhere" and paths.setting_dir("DATA", "data") == tmp_path / "custom"


def test_a_checkout_cloned_to_the_home_folder_is_not_the_data_folder(tmp_path, monkeypatch):
    """`git clone …/devtoli` in ~ makes ~/devtoli the source tree; data and onboarded clones go to ~/.devtoli instead."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DEVTOLI_HOME", raising=False)
    (tmp_path / "devtoli" / "hub" / "app").mkdir(parents=True)
    (tmp_path / "devtoli" / "hub" / "app" / "paths.py").touch()
    assert paths.home() == tmp_path / ".devtoli"
    (tmp_path / "devhub").mkdir()
    assert paths.home() == tmp_path / "devhub"                       # an install from before the rename still wins
    (tmp_path / ".devtoli").mkdir()
    assert paths.home() == tmp_path / ".devtoli"
    # the shell scripts repeat the rule: they must agree with paths.home() in every case
    for script in ("set-agent-secrets.sh", "setup-voice.sh", "setup-openhands.sh"):
        line = next(l for l in (ROOT / "scripts" / script).read_text().splitlines() if l.startswith('DEVTOLI_HOME="'))
        for case in ("checkout", "checkout+devhub", "plain", "plain+devhub"):
            h = tmp_path / script / case
            (h / "devtoli").mkdir(parents=True)
            if case.startswith("checkout"):
                (h / "devtoli" / "hub" / "app").mkdir(parents=True)
                (h / "devtoli" / "hub" / "app" / "paths.py").touch()
            if case.endswith("+devhub"):
                (h / "devhub").mkdir()
            if case == "plain+devhub":
                (h / "devtoli").rmdir()
            monkeypatch.setenv("HOME", str(h))
            out = subprocess.run(["bash", "-c", line + '\necho "$DEVTOLI_HOME"'], capture_output=True, text=True,
                                 env={"HOME": str(h), "PATH": os.environ["PATH"]})
            assert out.stdout.strip() == str(paths.home()), (script, case)
    # git never sees the runtime folders, whatever DEVTOLI_HOME points at
    ignored = (ROOT / ".gitignore").read_text().split()
    assert {"/data/", "/run/", "/repos/"} <= set(ignored)


def test_the_former_token_header_is_still_accepted(monkeypatch, tmp_path):
    from app import main
    from app.claude_cli import ChatThreads
    from app.demo import DemoGitHub, DemoRunner, DemoWorkspace
    from app.memory import FileMemory
    from app.store import Store
    from app.voice import Voice
    monkeypatch.setenv("DEVTOLI_TOKEN", "t0k")
    monkeypatch.setenv("DEVTOLI_ALLOWED_HOSTS", "testserver")
    s = main.app.state
    s.gh, s.demo, s.store = DemoGitHub(), True, Store(tmp_path / "db.sqlite")
    s.ws, s.runner = DemoWorkspace(root=tmp_path / "repos", delay=0), DemoRunner(s.store, delay=0)
    s.memory = FileMemory(tmp_path / "memory")
    s.chat = ChatThreads(s.store, s.runner, repos=["me/app"], workdir=tmp_path / "wd", memory=s.memory)
    s.voice = Voice(None, None)
    try:
        with TestClient(main.app) as c:
            assert c.get("/api/runs").status_code == 401
            assert c.get("/api/runs", headers={"X-Devtoli-Token": "t0k"}).status_code == 200
            assert c.get("/api/runs", headers={"X-DevHub-Token": "t0k"}).status_code == 200
            assert c.get("/api/runs", headers={"X-DevHub-Token": "wrong"}).status_code == 401
    finally:
        for k in ("gh", "demo", "chat", "store", "ws", "runner", "voice", "memory"):
            delattr(s, k)


def test_the_former_command_names_still_exist():
    assert "devtoli" in (ROOT / "scripts" / "devhub").read_text() and os.access(ROOT / "scripts" / "devhub", os.X_OK)
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "devhubctl"), "--help"], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "inbox" in out.stdout
    from app.claude_cli import ChatThreads
    assert "Bash(devtolictl *)" in ChatThreads.TOOLS and "Bash(devhubctl *)" in ChatThreads.TOOLS


def _bash(script: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script], env={"PATH": os.environ["PATH"], **env}, capture_output=True, text=True, timeout=30)


def test_the_launcher_reads_single_settings_from_the_env_file(tmp_path):
    """scripts/devtoli looks into the env file for two things before the hub loads it (is there a GitHub token, which
    shell file holds the Claude token); it must read values the way the hub's loader does."""
    import re
    launcher = (ROOT / "scripts" / "devtoli").read_text()
    fn = re.search(r"^env_file_value\(\) \{.*?^\}$", launcher, re.S | re.M).group(0)
    f = tmp_path / "custom.env"
    f.write_text("GITHUB_TOKEN=                # fine-grained PAT\nA=\"quoted value\"  \nB=plain # note\nexport C='single'\n"
                 "DEVTOLI_SHELL_RC=~/.zshrc   # where the token lives\n#D=commented\nE=first\nE=last\n")
    out = _bash(fn + '\nfor n in GITHUB_TOKEN A B C DEVTOLI_SHELL_RC D E MISSING; do printf "%s=[%s]\\n" "$n" "$(env_file_value "$n")"; done', ENV_FILE=str(f))
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == ["GITHUB_TOKEN=[]", "A=[quoted value]", "B=[plain]", "C=[single]", "DEVTOLI_SHELL_RC=[~/.zshrc]", "D=[]", "E=[last]", "MISSING=[]"]
    assert _bash(fn + '\nenv_file_value A; echo "rc=$?"', ENV_FILE=str(tmp_path / "none")).stdout == "rc=0\n"
    # the file DEVTOLI_ENV_FILE names is the one consulted, and it is made owner-only
    assert 'ENV_FILE="${DEVTOLI_ENV_FILE:-$ROOT/.env}"' in launcher and 'chmod go-rwx "$ENV_FILE"' in launcher
    assert '"$ROOT/.env"' not in launcher.replace('ENV_FILE="${DEVTOLI_ENV_FILE:-$ROOT/.env}"', "")


def test_set_agent_secrets_skips_public_repos_unless_asked(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "gh").write_text("""#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1 $2" in
  "auth status") exit 0 ;;
  "repo view") case "$3" in me/open) echo PUBLIC ;; me/closed) echo PRIVATE ;; *) exit 1 ;; esac ;;
  "secret list") exit 0 ;;
  "secret set") cat > /dev/null ;;
esac
""")
    (fake / "gh").chmod(0o755)
    log = tmp_path / "gh.log"
    script = str(ROOT / "scripts" / "set-agent-secrets.sh")

    def run(*args, **env):
        log.write_text("")
        e = {"PATH": f"{fake}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path), "FAKE_LOG": str(log), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-not-real-000000000000", **env}
        return subprocess.run(["bash", script, *args], env=e, capture_output=True, text=True, timeout=30)

    out = run("me/open", "me/closed", "me/gone")
    assert out.returncode == 0, out.stderr
    assert "me/open: skipped, the repo is public" in out.stderr and "me/gone: skipped, the repo is of unknown visibility" in out.stderr
    assert "me/closed: CLAUDE_CODE_OAUTH_TOKEN new" in out.stdout
    sets = [l for l in log.read_text().splitlines() if l.startswith("secret set")]
    assert sets == ["secret set CLAUDE_CODE_OAUTH_TOKEN --repo me/closed"]
    assert "sk-ant-oat01" not in out.stdout + out.stderr + log.read_text()      # never printed, never on a command line
    assert "secret set CLAUDE_CODE_OAUTH_TOKEN --repo me/open" in (run("--public", "me/open"), log.read_text())[1]
    assert "secret set CLAUDE_CODE_OAUTH_TOKEN --repo me/open" in (run("me/open", DEVTOLI_ONBOARD_SECRETS="public"), log.read_text())[1]

    # an API key instead of the subscription token works the same way
    out = run("me/closed", CLAUDE_CODE_OAUTH_TOKEN="", ANTHROPIC_API_KEY="sk-ant-api03-not-real-0000")
    assert out.returncode == 0, out.stderr
    assert [l for l in log.read_text().splitlines() if l.startswith("secret set")] == ["secret set ANTHROPIC_API_KEY --repo me/closed"]
    assert "me/closed: ANTHROPIC_API_KEY new" in out.stdout and "sk-ant-api03" not in out.stdout + out.stderr + log.read_text()
    # neither: a clear stop, nothing written
    out = run("me/closed", CLAUDE_CODE_OAUTH_TOKEN="")
    assert out.returncode == 1 and "No Claude credential found" in out.stderr and "secret set" not in log.read_text()
