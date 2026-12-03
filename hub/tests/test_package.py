"""The installable package (#84): the wheel ships hub/app as `devtoli`, with templates and scripts inside it."""
import tomllib
from pathlib import Path

import pytest

from app import cli, paths, supervisor

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_a_checkout_uses_its_own_files(monkeypatch):
    monkeypatch.delenv("DEVTOLI_TEMPLATES", raising=False)
    monkeypatch.delenv("DEVTOLI_ENV_FILE", raising=False)
    assert paths.checkout() == ROOT
    assert paths.templates_dir() == ROOT / "templates" / "repo"
    assert paths.scripts_dir() == ROOT / "scripts" == paths.bin_dir()
    assert paths.env_file() == ROOT / ".env"


def test_an_installed_package_uses_the_bundled_files(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "checkout", lambda: None)
    monkeypatch.setenv("DEVTOLI_HOME", str(tmp_path))
    monkeypatch.delenv("DEVTOLI_TEMPLATES", raising=False)
    monkeypatch.delenv("DEVTOLI_ENV_FILE", raising=False)
    bundle = Path(paths.__file__).resolve().parent / "_bundle"
    assert paths.templates_dir() == bundle / "templates" / "repo"
    assert paths.scripts_dir() == bundle / "scripts"
    assert paths.bin_dir() == Path(__import__("sys").executable).parent  # where pip puts `devtolictl`
    assert paths.env_file() == tmp_path / ".env"


def test_explicit_settings_win_over_both(monkeypatch, tmp_path):
    monkeypatch.setenv("DEVTOLI_TEMPLATES", str(tmp_path / "t"))
    monkeypatch.setenv("DEVTOLI_ENV_FILE", str(tmp_path / "e"))
    assert paths.templates_dir() == tmp_path / "t"
    assert paths.env_file() == tmp_path / "e"


def test_services_start_under_the_package_name():
    assert paths.PACKAGE == "app"  # a checkout; the wheel renames the package, and these strings follow it
    assert {s["app"] for s in supervisor.SERVICES.values()} == {"app.main:app", "app.gateway:app"}


def test_the_wheel_ships_what_the_package_looks_for():
    wheel = PYPROJECT["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["sources"] == {"hub/app": "devtoli"}
    included = wheel["force-include"]
    assert included["templates/repo"] == "devtoli/_bundle/templates/repo"
    for source, target in included.items():
        assert (ROOT / source).exists(), source
        assert target.startswith("devtoli/_bundle/"), target
    for needed in ("agent.sh", "oh_bridge.py"):
        assert f"scripts/{needed}" in included
    assert PYPROJECT["project"]["scripts"] == {"devtoli": "devtoli.cli:main", "devtolictl": "devtoli.cli:ctl_main"}


def test_dependencies_match_the_requirements_file():
    wanted = {line.strip() for line in (ROOT / "hub" / "requirements.txt").read_text().splitlines() if line.strip() and not line.startswith("#")}
    assert set(PYPROJECT["project"]["dependencies"]) == wanted


def test_the_version_has_a_changelog_entry():
    version = PYPROJECT["project"]["version"]
    assert f"## [{version}]" in (ROOT / "CHANGELOG.md").read_text()
    assert cli.version() == version


@pytest.mark.parametrize("argv, passed", [
    (["--demo"], ["up", "--foreground"]),
    (["--demo", "--port", "8097"], ["up", "--foreground", "--port", "8097"]),
    (["up", "--demo", "--port", "8097"], ["up", "--port", "8097"]),
    (["status"], ["status"]),
])
def test_the_command_hands_over_to_the_supervisor(monkeypatch, tmp_path, argv, passed):
    seen = []
    monkeypatch.setattr(cli, "supervisor_main", lambda args: seen.append(args) or 0)
    monkeypatch.setattr(cli, "prepare_env", lambda: "demo")
    monkeypatch.delenv("DEVTOLI_DEMO", raising=False)
    assert cli.main(argv) == 0
    assert seen == [passed]
    assert ("--demo" in argv) == (cli.os.environ.get("DEVTOLI_DEMO") == "1")
    monkeypatch.delenv("DEVTOLI_DEMO", raising=False)


def test_version_flag(capsys):
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.startswith("devtoli ")


def test_prepare_env_reads_the_file_and_falls_back_to_the_gh_login(monkeypatch, tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("DEVTOLI_ASSISTANT_NAME=Ada\n")
    monkeypatch.setenv("DEVTOLI_ENV_FILE", str(env_path))
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv[:3])
        return type("R", (), {"returncode": 0, "stdout": "gho_fromcli\n"})()

    env = {}
    assert cli.prepare_env(env, run=fake_run) == "live"
    assert env["DEVTOLI_ASSISTANT_NAME"] == "Ada" and env["GITHUB_TOKEN"] == "gho_fromcli"
    assert calls == [["gh", "auth", "token"]]
    assert oct(env_path.stat().st_mode & 0o777) == "0o600"

    demo = {"DEVTOLI_DEMO": "1"}
    calls.clear()
    assert cli.prepare_env(demo, run=fake_run) == "demo"
    assert calls == [] and "GITHUB_TOKEN" not in demo  # demo mode never asks gh for a token
