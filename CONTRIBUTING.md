# Contributing to devtoli

Thanks for your interest in devtoli. Bug reports, fixes, tests, documentation and ideas are all welcome. This page explains how to set up, how the project is organised and what a pull request needs.

By taking part you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Ways to help

- Report a bug with the bug form. Say how you started devtoli and which permission mode was on.
- Propose a feature with the feature form. Describe the problem before the solution.
- Improve the docs: the README, `docs/ARCHITECTURE.md`, or the comments in `.env.example`.
- Add tests for behaviour that has none.
- Try devtoli on Linux and report what breaks.
- Answer questions in [Discussions](https://github.com/alphacrack/devtoli/discussions).

Found a security problem? Do not open an issue. Follow [SECURITY.md](SECURITY.md).

## Development setup

You need Python 3.11 or newer and git. Node.js is only needed to syntax-check JavaScript. devtoli runs on macOS and Linux. Text-to-speech is macOS-only. Windows is not supported.

```bash
git clone https://github.com/alphacrack/devtoli.git
cd devtoli
python3 -m venv hub/.venv
hub/.venv/bin/pip install -r hub/requirements-dev.txt
```

You do not need a GitHub token, a Claude login or network access to run the tests or the demo.

## Demo mode

Demo mode runs the whole cockpit on fake data: a fake GitHub, a fake agent runner and a fake workspace. Every button works. Nothing touches GitHub and nothing spends tokens.

```bash
DEVTOLI_DEMO=1 scripts/devtoli up
```

Then open http://127.0.0.1:8080.

Useful commands while it runs:

```bash
scripts/devtoli status            # what is running
scripts/devtoli logs <service>    # gateway, core, jobs or voice
scripts/devtoli rollout <service> # replace one service without downtime
scripts/devtoli reload            # reload the supervisor in place
scripts/devtoli down              # stop everything
```

Settings are environment variables with the `DEVTOLI_` prefix. `.env.example` lists them. Data lives under `~/devtoli` by default.

## Tests and lint

```bash
cd hub && .venv/bin/python -m pytest -q
cd hub && .venv/bin/python -m ruff check app tests
```

The JavaScript has no build step and no bundler, so a missing import only fails in the browser. Run a syntax check on every JS file you change:

```bash
node --check hub/app/static/app.js
node --test hub/tests/format.test.mjs
```

Then load the page in demo mode and exercise what you changed.

## Project layout

```
hub/app/            the services: main.py builds the FastAPI app, routes/ holds the routers (core, jobs, voice, internal)
hub/app/*.py        gateway and supervisor, the agent runner, front desk and workers, workspace, GitHub client, store, memory, voice
hub/app/static/     the dashboard: vanilla JS modules served as they are; vendor/three is the 3D library
hub/tests/          the pytest suite, with fake CLIs and fake services
templates/repo/     what every onboarded repository receives: workflows, prompts, scripts/agent.sh, .claude/settings.json
scripts/            the CLIs: devtoli (supervisor), devtolictl (control), plus setup helpers
docs/               ARCHITECTURE.md and design notes
openspec/           specs and approved change proposals
.github/            this repository's own workflows, issue forms and labels
```

`templates/repo/` is the product that other repositories receive. The workflows, prompts and scripts at the root of this repository are this project's own pipeline. Change the one you mean, and do not assume they mirror each other.

## Conventions

- **Issues first.** Every change starts from an issue. The backlog uses the labels `story`, `p1` to `p3` and `area:*`. For anything larger than a small fix, agree on the approach in the issue before you write code.
- **Branches.** `feat/<issue>-<slug>`, for example `feat/42-inbox-filter`.
- **Commits.** The message ends with the issue number in parentheses: `fix(inbox): show blocked runs first (#42)`.
- **Pull requests.** The description says `Closes #<issue>`.
- **Docs and tests.** Every change updates both. If behaviour changes, the README or `docs/` changes in the same pull request, and `CHANGELOG.md` gets a line.
- **Scope.** One issue per pull request. Leave unrelated cleanups for their own issue.

## Adding a test

- Tests live in `hub/tests/test_<area>.py`. Add to the file that matches the module you changed.
- `async def` tests run as they are. `hub/pytest.ini` sets the asyncio mode and a 120 second timeout per test.
- Tests never use the network, GitHub or a real Claude login. External programs are replaced by small fake executables that a fixture writes into `tmp_path`. See the `fake_claude` fixture in `hub/tests/test_runner.py` and the fake `gh` in `hub/tests/test_workspace.py`.
- Fixtures use `tmp_path`. A test must never read or write `~/devtoli` or any other real data directory. Pass a temporary path to the object under test:

```python
from app.memory import FileMemory


def test_recall_finds_a_saved_note(tmp_path):
    memory = FileMemory(tmp_path / "memory")
    memory.add("assistant", "The operator prefers squash merges.")
    assert memory.search("assistant", "squash")
```

- Set environment variables with `monkeypatch.setenv`, not `os.environ`, so one test cannot leak into the next.

## Pull request checklist

- [ ] The pull request links its issue with `Closes #<issue>`.
- [ ] Tests are added or updated, and `pytest` passes.
- [ ] `ruff check` passes.
- [ ] `node --check` passes on every changed JS file.
- [ ] Docs are updated where behaviour changed.
- [ ] No secrets, tokens or personal paths appear in code, tests, logs or screenshots.
- [ ] The AI assistance line in the pull request template is filled in.

## AI-assisted contributions

AI-assisted contributions are welcome. devtoli is a tool for working with coding agents, and using them here is fine.

The condition is that you own the change:

- You have read every line of it.
- You have run it, and the tests.
- You understand it well enough to explain and maintain it.
- You say in the pull request that AI assistance was used.

Unreviewed generated pull requests will be closed. That includes changes the author has not run and descriptions that do not match the diff.

## Questions

Ask in [GitHub Discussions](https://github.com/alphacrack/devtoli/discussions). Issues are for bugs and concrete feature requests.

## Versions and releases

devtoli follows [Semantic Versioning](https://semver.org). While it is 0.x, a minor version may change behaviour; a patch never does.

- Every pull request that changes behaviour adds a line to the top, unreleased section of [CHANGELOG.md](CHANGELOG.md).
- The version lives in one place, `pyproject.toml`. A test checks that it has a changelog entry and that its dependencies match `hub/requirements.txt`.
- A release is a pull request that sets the version and the date in the changelog, then a tag `vX.Y.Z` on `main` and a GitHub release with that changelog section as its notes. Maintainers cut releases.
- `uv build` makes the wheel; try it with `uvx --from dist/devtoli-X.Y.Z-py3-none-any.whl devtoli --demo --port 8097` before tagging.

## License

devtoli is released under the [MIT License](LICENSE). By contributing, you agree that your contribution is licensed under the same MIT License.
