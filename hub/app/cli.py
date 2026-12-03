"""The `devtoli` command of an installed package (pipx, uv tool, uvx): what scripts/devtoli does for a checkout.

    devtoli --demo                    the cockpit on demo data, in the foreground (no GitHub token, no Claude login)
    devtoli up [--port N] [--watch]   start it as background services      devtoli status | logs | rollout | down
    devtoli --version

It loads the settings file, applies the same two conveniences as the launcher script (the Claude token from a shell
file, the GitHub CLI's login) and hands over to the supervisor. Standard library only."""
from __future__ import annotations

import os
import subprocess
import sys

from .envfile import load_env
from .paths import checkout, env_file
from .private import private_file
from .supervisor import main as supervisor_main


def prepare_env(environ: dict | None = None, run=subprocess.run) -> str:
    """Fill `environ` the way the launcher script does and return which data the cockpit will show."""
    env = os.environ if environ is None else environ
    path = env_file()
    if path.is_file():
        private_file(path)  # it holds credentials: only its owner may read it
        load_env(path, env)
    rc = env.get("DEVTOLI_SHELL_RC")
    if not env.get("CLAUDE_CODE_OAUTH_TOKEN") and rc and os.path.isfile(os.path.expanduser(rc)):
        # people who keep the token in a shell file: read just that variable from it
        out = run([env.get("SHELL") or "/bin/sh", "-c", 'source "$1" >/dev/null 2>&1; printf %s "${CLAUDE_CODE_OAUTH_TOKEN:-}"',
                   "_", os.path.expanduser(rc)], capture_output=True, text=True, timeout=20)
        if out.returncode == 0 and out.stdout.strip():
            env["CLAUDE_CODE_OAUTH_TOKEN"] = out.stdout.strip()
    if env.get("DEVTOLI_DEMO") == "1":
        return "demo"
    if not env.get("GITHUB_TOKEN"):  # no token anywhere: the GitHub CLI's login, when there is one
        try:
            out = run(["gh", "auth", "token"], capture_output=True, text=True, timeout=20)
            if out.returncode == 0 and out.stdout.strip():
                env["GITHUB_TOKEN"] = out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return "live" if env.get("GITHUB_TOKEN") else "none"


def version() -> str:
    """The installed package's version, or the one pyproject.toml declares when running from a checkout."""
    from importlib import metadata

    try:
        return metadata.version("devtoli")
    except metadata.PackageNotFoundError:
        import tomllib

        root = checkout()
        return tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"] if root else "unknown"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] in (["--version"], ["-V"]):
        print(f"devtoli {version()}")
        return 0
    if "--demo" in args:
        args.remove("--demo")
        os.environ["DEVTOLI_DEMO"] = "1"
        if not args or args[0].startswith("-"):  # `devtoli --demo [--port N]`: in the foreground until Ctrl-C
            args = ["up", "--foreground", *args]
    data = prepare_env()
    if args[:1] in (["up"], ["serve"]):
        print({"demo": "cockpit: demo data (DEVTOLI_DEMO=1); nothing touches GitHub or spends tokens",
               "live": "cockpit: live GitHub data",
               "none": f"cockpit: no GitHub token found ({env_file()}, environment or gh login), starting on demo data"}[data],
              file=sys.stderr, flush=True)
    return supervisor_main(args)


def ctl_main() -> int:
    """The `devtolictl` command (the assistant's and the operator's command line to a running cockpit)."""
    from .ctl import main as run

    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
