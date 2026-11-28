from app.envfile import load_env


def test_load_env_sets_missing_keys_only(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# comment\n\nGITHUB_TOKEN=abc   # inline comment\nGITHUB_REPOS=\"me/a,me/b\"\nDEVTOLI_TOKEN='t'\nexport PHOENIX_ENDPOINT=http://x:6006\nBROKEN LINE\nEMPTY=\n")
    env = {"DEVTOLI_TOKEN": "already"}
    loaded = load_env(f, env)
    assert env["GITHUB_TOKEN"] == "abc" and env["GITHUB_REPOS"] == "me/a,me/b" and env["PHOENIX_ENDPOINT"] == "http://x:6006"
    assert env["DEVTOLI_TOKEN"] == "already"  # the real environment wins
    assert "EMPTY" not in env  # empty values are not exported
    assert loaded == ["GITHUB_TOKEN", "GITHUB_REPOS", "PHOENIX_ENDPOINT"]


def test_load_env_missing_file(tmp_path):
    assert load_env(tmp_path / "nope") == []


def test_an_empty_value_followed_by_a_comment_is_empty(tmp_path):
    """.env.example documents every setting as `KEY=   # hint`; copying it to .env must not turn the hints into values."""
    from app.envfile import load_env
    f = tmp_path / ".env"
    f.write_text("GITHUB_TOKEN=                # fine-grained PAT\nDEVTOLI_TOKEN=   # optional\nDEVTOLI_SAY_RATE=#190\n"
                 "DEVTOLI_MAX_PARALLEL_RUNS=3   # at once\nURL=http://x/#frag\nQUOTED='# kept'\n")
    env: dict = {}
    assert sorted(load_env(f, env)) == ["DEVTOLI_MAX_PARALLEL_RUNS", "QUOTED", "URL"]
    assert env == {"DEVTOLI_MAX_PARALLEL_RUNS": "3", "URL": "http://x/#frag", "QUOTED": "# kept"}


def test_the_shipped_env_example_sets_nothing_harmful(tmp_path):
    """A fresh `cp .env.example .env` must leave tokens unset (demo mode) and every number parseable."""
    from pathlib import Path
    from app.envfile import load_env
    import pytest
    example = Path(__file__).resolve().parents[2] / ".env.example"
    if not example.is_file() or example.stat().st_size == 0:
        # the build agent's sandbox masks .env* files (deny rule Read(./.env.*)); CI, outside it, runs this test
        pytest.skip(".env.example is masked here (the agent's sandbox)")
    env: dict = {}
    load_env(example, env)
    for key in ("GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "DEVTOLI_TOKEN", "AGENT_GH_PAT", "LLM_API_KEY", "DEVTOLI_DEMO"):
        assert key not in env, key
    assert all("#" not in v for v in env.values()), {k: v for k, v in env.items() if "#" in v}
    assert env["DEVTOLI_AGENT_PERMISSIONS"] == "guarded"
    for key in ("DEVTOLI_MAX_PARALLEL_RUNS", "DEVTOLI_RUN_TIMEOUT", "DEVTOLI_KEEP_DAYS", "DEVTOLI_PORT", "DEVTOLI_WHISPER_THREADS"):
        assert env[key].isdigit(), (key, env[key])

