"""devtolid: keeps the cockpit running as separate local services and replaces them one at a time, blue/green.

The supervisor owns the listening socket for the cockpit's port and hands it to the gateway process (`uvicorn --fd`),
so the port is never closed; core, jobs and voice get their own localhost ports and are reached through the gateway.
`rollout <service>` starts a new instance, waits until it answers, points the gateway at it (state.json), then asks
the old one to drain (jobs/voice: no new runs, finish the ones in flight) and stops it when it is idle. Stdlib only:
it must keep working whatever happens to the services' dependencies.

    scripts/devtoli up [--foreground] [--watch]   status   rollout [service|all] [--kill] [--drain-timeout S]
    scripts/devtoli logs <service> [-f]   down   reload   launchd install|uninstall|status
"""
from __future__ import annotations

import argparse
import hashlib
import errno
import http.client
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .envfile import load_env
from .paths import PACKAGE, checkout, database, env_file, home, setting_dir
from .private import private_dir, private_file

HUB_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = HUB_DIR.parent
RUN_DIR = setting_dir("RUN_DIR", "run")
DEFAULT_PORT = int(os.environ.get("DEVTOLI_PORT") or 8080)
LAUNCHD_LABEL = "com.devtoli.supervisor"

# start order; the gateway comes last so it finds the others ready. `drain`: finish in-flight work before stopping.
SERVICES: dict[str, dict] = {
    "core": {"app": f"{PACKAGE}.main:app", "role": "core"},
    "jobs": {"app": f"{PACKAGE}.main:app", "role": "jobs", "drain": True},
    "voice": {"app": f"{PACKAGE}.main:app", "role": "voice", "drain": True},
    "gateway": {"app": f"{PACKAGE}.gateway:app", "socket": True},
}
# which service a changed file belongs to (`watch`); anything else rolls out every service but the gateway
WATCH_MAP = {
    "app/gateway.py": ["gateway"], "app/routes/common.py": ["gateway", "core", "jobs", "voice"],
    "app/voice.py": ["voice"], "app/routes/voice.py": ["voice"],
    "app/runner.py": ["jobs"], "app/claude_cli.py": ["jobs"], "app/workspace.py": ["jobs", "core"], "app/routes/jobs.py": ["jobs"],
    "app/routes/core.py": ["core"], "app/github.py": ["core", "jobs"], "app/tasks.py": ["jobs"], "app/demo.py": ["core", "jobs"],
    "app/supervisor.py": [],
}


def own_dir(path: Path) -> Path:
    """A directory only this user can enter, for use in a place other users can write to (/tmp): created 0700, and
    refused when it already exists as a link or belongs to someone else (a name anyone could have taken first)."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise RuntimeError(f"{path} is not a directory of this user; remove it or set DEVTOLI_RUN_DIR to a shorter path")
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def ctl_socket(run_dir: Path) -> Path:
    """The control socket. Unix socket paths are limited to ~100 bytes, so a long run dir gets its socket in a private
    directory under XDG_RUNTIME_DIR or the temp dir instead."""
    p = Path(run_dir) / "ctl.sock"
    if len(str(p).encode()) > 96:
        base = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / f"devtoli-{os.getuid()}"
        p = own_dir(base) / f"{hashlib.sha1(str(run_dir).encode()).hexdigest()[:10]}.sock"
    return p


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(method: str, base: str, path: str, body: dict | None = None, timeout: float = 3.0, token: str | None = None) -> tuple[int, Any]:
    u = urlsplit(base)
    conn = http.client.HTTPConnection(u.hostname or "127.0.0.1", u.port or 80, timeout=timeout)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Devtoli-Token"] = token
    try:
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        r = conn.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw) if raw else None
        except ValueError:
            return r.status, raw.decode(errors="replace")
    finally:
        conn.close()


class Adopted:
    """A service process started by a previous supervisor: same pid (we re-executed in place), so waitpid still works."""

    def __init__(self, pid: int) -> None:
        self.pid, self.returncode = pid, None

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid == 0:
                return None
            self.returncode = os.waitstatus_to_exitcode(status)
        except ChildProcessError:  # not our child after all: alive if a signal can reach it
            try:
                os.kill(self.pid, 0)
                return None
            except OSError:
                self.returncode = 0
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        deadline = time.time() + (timeout or 3600)
        while self.poll() is None and time.time() < deadline:
            time.sleep(0.1)
        return self.returncode if self.returncode is not None else -1


class Instance:
    def __init__(self, service: str, gen: int, port: int, proc, log: Path, url: str | None) -> None:
        self.service, self.gen, self.port, self.proc, self.log, self.url = service, gen, port, proc, log, url
        self.id = f"{service}-{gen}"
        self.state = "starting"
        self.started = time.time()
        self.error: str | None = None

    def alive(self) -> bool:
        return self.proc.poll() is None

    def as_dict(self) -> dict:
        return {"id": self.id, "service": self.service, "generation": self.gen, "pid": self.proc.pid, "port": self.port, "url": self.url,
                "state": self.state, "started": self.started, "uptime": round(time.time() - self.started), "log": str(self.log), "error": self.error}


class Supervisor:
    def __init__(self, port: int = DEFAULT_PORT, run_dir: Path = RUN_DIR, python: str = sys.executable, env: dict | None = None,
                 services: dict[str, dict] | None = None, hub_dir: Path = HUB_DIR, ready_timeout: float = 60.0) -> None:
        self.port, self.run_dir, self.python, self.hub_dir = port, Path(run_dir), python, Path(hub_dir)
        self.env = dict(env if env is not None else os.environ)
        self.services = services or SERVICES
        self.ready_timeout = ready_timeout
        self.sock: socket.socket | None = None
        self.lock = threading.RLock()
        self.active: dict[str, Instance | None] = {s: None for s in self.services}
        self.instances: dict[str, list[Instance]] = {s: [] for s in self.services}
        self.gen: dict[str, int] = {s: 0 for s in self.services}
        self.crashes: dict[str, list[float]] = {s: [] for s in self.services}
        self.down: dict[str, str] = {}  # services given up on (a crash loop) until the next rollout
        self.running = False
        self.stopped = threading.Event()  # set once shutdown() has stopped every service: serve() waits for it before exiting
        self.watching = False
        self.started = time.time()
        self.events: list[dict] = []
        private_dir(self.run_dir)
        private_dir(self.run_dir / "logs")

    # ---------- state ----------
    @property
    def state_file(self) -> Path:
        return self.run_dir / "state.json"

    @property
    def ctl_path(self) -> Path:
        return ctl_socket(self.run_dir)

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} devtolid: {msg}"
        print(line, flush=True)
        try:
            with open(self.run_dir / "logs" / "devtolid.log", "a") as f:  # also when attached (`up --foreground`): `logs devtolid` works
                f.write(line + "\n")
        except OSError:
            pass
        self.events.append({"ts": time.time(), "msg": msg})
        del self.events[:-200]

    def status(self) -> dict:
        with self.lock:
            return {"ok": True, "pid": os.getpid(), "port": self.port, "url": f"http://127.0.0.1:{self.port}", "uptime": round(time.time() - self.started),
                    "run_dir": str(self.run_dir),
                    "services": {s: {"active": self.active[s].url if self.active[s] else None, "active_id": self.active[s].id if self.active[s] else None,
                                     "instances": [i.as_dict() for i in self.instances[s]]} for s in self.services},
                    "events": self.events[-20:]}

    def write_state(self) -> None:
        with self.lock:  # several rollouts may run at once: one writer at a time, and a temp file of its own
            state = {"supervisor": {"pid": os.getpid(), "port": self.port, "started": self.started, "python": self.python, "hub_dir": str(self.hub_dir),
                                    "listen_fd": self.sock.fileno() if self.sock else None, "watch": self.watching},
                     "generations": dict(self.gen),
                     "services": {s: {"active": self.active[s].url if self.active[s] else None, "active_id": self.active[s].id if self.active[s] else None,
                                      "error": self.down.get(s), "instances": [i.as_dict() for i in self.instances[s]]} for s in self.services}}
            tmp = self.state_file.with_name(f"state.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(state, indent=1))
            private_file(tmp)
            os.replace(tmp, self.state_file)

    # ---------- processes ----------
    def bind(self, wait: float = 30.0) -> None:
        """Take the port; a previous gateway may still be finishing its graceful shutdown (up to 15 s), so wait for it
        instead of failing an `up` that follows a `down`."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        deadline = time.time() + wait
        while True:
            try:
                s.bind(("127.0.0.1", self.port))
                break
            except OSError as e:
                if e.errno != errno.EADDRINUSE or time.time() > deadline:
                    raise
                time.sleep(0.5)
        s.listen(256)
        s.set_inheritable(True)
        self.sock = s

    def spawn(self, service: str) -> Instance:
        spec = self.services[service]
        with self.lock:
            self.gen[service] += 1
            gen = self.gen[service]
        env = {**self.env, "DEVTOLI_INSTANCE_ID": f"{service}-{gen}", "DEVTOLI_GENERATION": str(gen),
               "DEVTOLI_PORT": str(self.port), "DEVTOLI_RUN_DIR": str(self.run_dir), "PYTHONUNBUFFERED": "1"}
        if spec.get("role"):
            env["DEVTOLI_ROLE"] = spec["role"]
        pass_fds: tuple = ()
        if spec.get("socket"):
            assert self.sock is not None
            port, url, fd = self.port, None, self.sock.fileno()
            pass_fds = (fd,)
            argv = spec.get("argv") or [self.python, "-m", "uvicorn", spec["app"], "--fd", str(fd), "--timeout-graceful-shutdown", "15", "--no-access-log"]
            argv = [a.format(fd=fd, port=port) for a in argv]
        else:
            port = free_port()
            url = f"http://127.0.0.1:{port}"
            env["DEVTOLI_INSTANCE_URL"] = url
            if spec.get("role") == "voice":
                env["DEVTOLI_WHISPER_PORT"] = str(free_port())  # each voice instance warms its own whisper-server
            argv = spec.get("argv") or [self.python, "-m", "uvicorn", spec["app"], "--host", "127.0.0.1", "--port", str(port), "--timeout-graceful-shutdown", "15", "--no-access-log"]
            argv = [a.format(fd=-1, port=port) for a in argv]
        log = private_file(self.run_dir / "logs" / f"{service}-{gen}.log", create=True)
        with open(log, "ab") as out:
            out.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} start {service} generation {gen}: {' '.join(argv)}\n".encode())
            proc = subprocess.Popen(argv, cwd=str(self.hub_dir), env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True, pass_fds=pass_fds)
        inst = Instance(service, gen, port, proc, log, url)
        with self.lock:
            self.instances[service].append(inst)
        self.log(f"started {inst.id} (pid {proc.pid}{', port ' + str(port) if url else ', shared socket'})")
        return inst

    def probe(self, inst: Instance) -> dict | None:
        try:
            if inst.url:
                code, body = call("GET", inst.url, "/internal/status", timeout=2, token=self.env.get("DEVTOLI_TOKEN"))
            else:
                code, body = call("GET", f"http://127.0.0.1:{self.port}", "/api/gateway", timeout=2)
        except OSError:
            return None
        return body if code == 200 and isinstance(body, dict) else None

    def wait_ready(self, inst: Instance) -> bool:
        deadline = time.time() + self.ready_timeout
        while time.time() < deadline:
            if not inst.alive():
                inst.error = f"exited with {inst.proc.returncode} before it was ready; see {inst.log}"
                return False
            body = self.probe(inst)
            if body and (inst.url or body.get("instance") == inst.id):
                return True
            time.sleep(0.25)
        inst.error = f"not ready after {self.ready_timeout:.0f}s; see {inst.log}"
        return False

    def terminate(self, inst: Instance, grace: float = 20.0) -> None:
        inst.state = "stopping"
        if inst.alive():
            try:
                os.killpg(inst.proc.pid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.time() + grace
            while inst.alive() and time.time() < deadline:
                time.sleep(0.1)
            if inst.alive():
                try:
                    os.killpg(inst.proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                inst.proc.wait(timeout=5)
        inst.state = "dead"
        self.orphaned_runs(inst)
        with self.lock:
            if inst in self.instances[inst.service]:
                self.instances[inst.service].remove(inst)
            if self.active.get(inst.service) is inst:
                self.active[inst.service] = None
        self.write_state()
        self.log(f"stopped {inst.id}")

    def orphaned_runs(self, inst: Instance) -> None:
        """Runs this instance was executing are over now; say so in the store (only its own runs)."""
        if not inst.url or self.services[inst.service].get("role") != "jobs":
            return
        try:
            sys.path.insert(0, str(self.hub_dir))
            from app.store import Store  # noqa: PLC0415 - stdlib-only module otherwise; the store is sqlite3

            data = Path(self.env["DEVTOLI_DATA"]).expanduser() if self.env.get("DEVTOLI_DATA") else home() / "data"
            st = Store(database(data))
            try:
                stray = st.active_runs(owner=inst.url)
                n = st.mark_interrupted(owner=inst.url, include_unowned=False)
            finally:
                st.close()
            if n:
                from app.runner import kill_stray  # noqa: PLC0415

                self.log(f"{inst.id}: marked {n} run(s) interrupted, ended {kill_stray(stray)} stray process group(s)")
        except Exception as e:  # noqa: BLE001
            self.log(f"{inst.id}: could not mark its runs: {e}")

    # ---------- rollouts ----------
    def rollout(self, service: str, kill: bool = False, drain_timeout: float | None = None, wait: bool = False) -> dict:
        self.down.pop(service, None)
        if service not in self.services:
            return {"ok": False, "error": f"no service {service!r}; services: {', '.join(self.services)}"}
        new = self.spawn(service)
        if not self.wait_ready(new):
            self.log(f"{new.id} failed: {new.error}")
            self.terminate(new)
            return {"ok": False, "error": new.error, "service": service}
        with self.lock:
            old = [i for i in self.instances[service] if i is not new and i.state in ("active", "starting")]
            for i in old:
                i.state = "retiring"  # claimed here, so the reaper does not retire it a second time
            new.state = "active"
            self.active[service] = new
        self.write_state()
        self.log(f"{new.id} is active" + (f"; retiring {', '.join(i.id for i in old)}" if old else ""))
        for i in old:
            t = self._thread(self.retire, i, kill, drain_timeout)
            if wait:
                t.join()
        return {"ok": True, "service": service, "active": new.as_dict(), "retiring": [i.id for i in old]}

    def retire(self, inst: Instance, kill: bool = False, drain_timeout: float | None = None) -> None:
        spec = self.services[inst.service]
        if kill or not spec.get("drain"):
            time.sleep(1.0 if spec.get("socket") else 0.5)  # a moment for the gateway to follow state.json / both gateways to overlap
            self.terminate(inst)
            return
        inst.state = "draining"
        self.write_state()
        try:
            call("POST", inst.url or "", "/internal/drain", body={}, token=self.env.get("DEVTOLI_TOKEN"))
        except OSError as e:
            self.log(f"{inst.id}: drain request failed ({e}); stopping it")
            self.terminate(inst)
            return
        if drain_timeout is None:  # finish in-flight runs, but not forever: a hung run must not block the rollout
            drain_timeout = float(self.env.get("DEVTOLI_DRAIN_TIMEOUT") or os.environ.get("DEVTOLI_DRAIN_TIMEOUT") or 1800)
        deadline = time.time() + drain_timeout if drain_timeout > 0 else None
        while inst.alive():
            body = self.probe(inst)
            if body is None or body.get("active", 0) == 0:
                break
            if deadline and time.time() > deadline:
                self.log(f"{inst.id}: still {body.get('active')} active after {drain_timeout:.0f}s; stopping it anyway")
                break
            time.sleep(2)
        self.terminate(inst)

    def rollout_all(self, kill: bool = False, drain_timeout: float | None = None) -> dict:
        return {s: self.rollout(s, kill, drain_timeout) for s in self.services}

    # ---------- replacing the supervisor itself ----------
    def adopt(self, state: dict, listen_fd: int) -> int:
        """Take over a running cockpit from a previous supervisor (after `reload` re-executed it in place): the same
        listening socket, every service process, the generation counters."""
        self.sock = socket.socket(fileno=listen_fd)
        self.sock.set_inheritable(True)
        for service, g in (state.get("generations") or {}).items():
            if service in self.gen:
                self.gen[service] = max(self.gen[service], int(g))
        n = 0
        for service, svc in (state.get("services") or {}).items():
            if service not in self.services:
                continue
            for d in svc.get("instances") or []:
                inst = Instance(service, int(d["generation"]), int(d["port"]), Adopted(int(d["pid"])), Path(d["log"]), d.get("url"))
                inst.state, inst.started = d.get("state", "active"), float(d.get("started") or time.time())
                self.instances[service].append(inst)
                self.gen[service] = max(self.gen[service], inst.gen)
                if d["id"] == svc.get("active_id"):
                    self.active[service] = inst
                n += 1
        self.started = float((state.get("supervisor") or {}).get("started") or time.time())
        return n

    def reload(self) -> None:
        """Re-execute this process with the current code, keeping the pid, the socket and every service."""
        self.log("reloading the supervisor in place")
        self.write_state()
        env = {**os.environ, "DEVTOLI_ADOPT": "1", "DEVTOLI_LISTEN_FD": str(self.sock.fileno() if self.sock else -1)}
        self.running = False  # closes the control socket so the new process can bind it
        time.sleep(0.8)
        argv = [self.python, "-m", f"{PACKAGE}.supervisor", "serve", "--port", str(self.port)] + (["--watch"] if self.watching else [])
        try:
            os.chdir(self.hub_dir)
            os.execve(self.python, argv, env)
        except OSError as e:  # could not re-execute: keep supervising with the code already loaded
            self.log(f"reload failed ({e}); continuing with the running code")
            self.running = True
            threading.Thread(target=self.control, daemon=True).start()
            threading.Thread(target=self._keep_reaping, daemon=True).start()

    def _keep_reaping(self) -> None:
        while self.running:
            self.reap()
            time.sleep(1.0)

    # ---------- supervision ----------
    def _thread(self, fn, *args) -> threading.Thread:
        def body():
            try:
                fn(*args)
            except Exception as e:  # noqa: BLE001 - a dying thread must leave a trace, not a half-done rollout
                self.log(f"{fn.__name__}{args[:1]}: {type(e).__name__}: {e}")
        t = threading.Thread(target=body, daemon=True)
        t.start()
        return t

    def housekeeping(self, keep_days: int = 7, max_log_bytes: int = 10 * 1024 * 1024) -> None:
        """Once an hour: drop logs of generations that are gone and older than keep_days; rotate devtolid.log at 10 MB."""
        now_ = time.time()
        if now_ - getattr(self, "_swept", 0) < 3600:
            return
        self._swept = now_
        live = {str(i.log) for insts in self.instances.values() for i in insts}
        for p in (self.run_dir / "logs").glob("*-*.log"):
            try:
                if str(p) not in live and now_ - p.stat().st_mtime > keep_days * 86400:
                    p.unlink()
            except OSError:
                pass
        main_log = self.run_dir / "logs" / "devtolid.log"
        try:
            if main_log.exists() and main_log.stat().st_size > max_log_bytes:
                os.replace(main_log, main_log.with_suffix(".log.1"))
        except OSError:
            pass

    def reap(self) -> None:
        self.housekeeping()
        for service in list(self.services):
            for inst in list(self.instances[service]):
                if inst.alive() and inst.state == "active" and self.active.get(service) is not inst and self.active.get(service) is not None:
                    self.log(f"{inst.id} was left behind by a rollout; retiring it")
                    inst.state = "retiring"
                    self._thread(self.retire, inst, False, None)
                    continue
                if inst.alive() or inst.state in ("stopping", "dead"):
                    continue
                code = inst.proc.returncode
                was_active = self.active.get(service) is inst
                self.log(f"{inst.id} exited with {code} while {inst.state}")
                self.terminate(inst)
                if was_active and self.running:
                    now = time.time()
                    self.crashes[service] = [t for t in self.crashes[service] if now - t < 120] + [now]
                    if len(self.crashes[service]) > 5:
                        self.down[service] = f"crashed {len(self.crashes[service])} times in two minutes; not restarted"
                        self.log(f"{service}: {self.down[service]} (run `rollout {service}` when fixed)")
                        self.write_state()
                        continue
                    self._thread(self.rollout, service)

    def watch(self, interval: float = 1.0, debounce: float = 2.0) -> None:
        """Roll out the services whose files changed (static files need nothing: the gateway re-hashes them)."""
        root = self.hub_dir / "app"
        snap = {p: p.stat().st_mtime_ns for p in root.rglob("*.py")}
        pending: dict[str, float] = {}
        self.log("watching hub/app for changes")
        while self.running:
            time.sleep(interval)
            try:
                cur = {p: p.stat().st_mtime_ns for p in root.rglob("*.py")}
            except OSError:
                continue
            changed = [p for p in cur if snap.get(p) != cur[p]] + [p for p in snap if p not in cur]
            snap = cur
            for p in changed:
                rel = p.relative_to(self.hub_dir).as_posix()
                for svc in WATCH_MAP.get(rel, [s for s in self.services if not self.services[s].get("socket")]):
                    pending[svc] = time.time()
                if changed:
                    self.log(f"changed: {rel}")
            due = [s for s in self.services if s in pending and time.time() - pending[s] >= debounce]
            if due:
                for s in due:
                    pending.pop(s, None)
                self._thread(self.rollout_many, due)

    def rollout_many(self, names: list[str]) -> dict:
        return {s: self.rollout(s) for s in names}

    def control(self) -> None:
        if self.ctl_path.exists():
            self.ctl_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.ctl_path))
        private_file(self.ctl_path)  # only this user may tell the supervisor to roll out or stop
        srv.listen(8)
        srv.settimeout(0.5)
        while self.running:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()
        srv.close()
        if self.ctl_path.exists():
            self.ctl_path.unlink()

    def handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(600)
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            req = json.loads(data or b"{}")
            cmd = req.get("cmd")
            if cmd == "status":
                out = self.status()
            elif cmd == "rollout":
                svc, kill, dt = req.get("service") or "all", bool(req.get("kill")), req.get("drain_timeout")
                out = self.rollout_all(kill, dt) if svc == "all" else self.rollout(svc, kill, dt)
            elif cmd == "down":
                out = {"ok": True}
                threading.Thread(target=self.shutdown, daemon=True).start()
            elif cmd == "reload":
                out = {"ok": True, "pid": os.getpid()}
                threading.Thread(target=self.reload, daemon=True).start()
            else:
                out = {"ok": False, "error": f"unknown command {cmd!r}"}
            conn.sendall((json.dumps(out) + "\n").encode())
        except Exception as e:  # noqa: BLE001
            try:
                conn.sendall((json.dumps({"ok": False, "error": str(e)}) + "\n").encode())
            except OSError:
                pass
        finally:
            conn.close()

    def shutdown(self) -> None:
        if not self.running:
            return
        self.running = False
        self.log("stopping every service")
        try:
            for s in reversed(list(self.services)):
                for inst in list(self.instances[s]):
                    self.terminate(inst, grace=10)
            if self.sock:
                self.sock.close()
            for p in (self.state_file, self.ctl_path):
                try:
                    p.unlink()
                except OSError:
                    pass
        finally:
            self.stopped.set()

    def resume_retirements(self) -> int:
        """After adopting a running cockpit: an instance that is not its service's active one was being retired by a
        rollout when the supervisor re-executed; finish that."""
        n = 0
        for s in self.services:
            for inst in list(self.instances[s]):
                if inst is not self.active.get(s) and inst.state not in ("stopping", "dead"):
                    inst.state = "retiring"
                    self._thread(self.retire, inst, False, None)
                    n += 1
        return n

    def serve(self, watch: bool = False) -> None:
        self.watching = watch
        adopted = 0
        if os.environ.get("DEVTOLI_ADOPT") == "1" and self.state_file.exists() and int(os.environ.get("DEVTOLI_LISTEN_FD", "-1")) >= 0:
            try:
                adopted = self.adopt(json.loads(self.state_file.read_text()), int(os.environ["DEVTOLI_LISTEN_FD"]))
            except (OSError, ValueError, KeyError) as e:
                print(f"devtolid: could not adopt the running cockpit ({e}); starting fresh", flush=True)
                adopted = 0
        if not adopted:
            self.bind()
        self.running = True
        self.write_state()
        threading.Thread(target=self.control, daemon=True).start()
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=self.shutdown, daemon=True).start())
        signal.signal(signal.SIGINT, lambda *_: threading.Thread(target=self.shutdown, daemon=True).start())
        if adopted:
            self.log(f"supervisor reloaded in place: adopted {adopted} instance(s) on http://127.0.0.1:{self.port}")
            self.resume_retirements()
        else:
            self.log(f"cockpit at http://127.0.0.1:{self.port}; state in {self.run_dir}")
        for s in self.services:
            if self.active.get(s) is not None:
                continue
            r = self.rollout(s)
            if not r.get("ok"):
                self.log(f"{s} did not start: {r.get('error')}")
        if watch:
            threading.Thread(target=self.watch, daemon=True).start()
        while self.running:
            self.reap()
            time.sleep(1.0)
        # `running` was cleared by shutdown() or reload(), each on a thread of its own. Wait for it: leaving now would end
        # the process with services still up (shutdown) or before the re-exec happened (reload replaces this process).
        self.stopped.wait(timeout=180)


# ---------- the command line ----------
def ctl(cmd: dict, run_dir: Path = RUN_DIR, timeout: float = 600) -> dict:
    path = ctl_socket(run_dir)
    if not path.exists():
        raise ConnectionError(f"the supervisor is not running (no {path}); start it with `scripts/devtoli up`")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
    except OSError as e:
        raise ConnectionError(f"the supervisor is not answering on {path}: {e}; `scripts/devtoli down` then `up`") from None
    try:
        s.sendall((json.dumps(cmd) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        s.close()
    return json.loads(data or b"{}")


def render_status(st: dict) -> str:
    lines = [f"devtolid pid {st['pid']} · {st['url']} · up {st['uptime']}s"]
    for name, svc in st["services"].items():
        act = svc.get("active_id") or "-"
        lines.append(f"  {name:8} active {act:12} {svc.get('active') or 'shared socket'}")
        for i in svc["instances"]:
            if i["id"] != svc.get("active_id"):
                lines.append(f"           {i['id']:12} {i['state']} pid {i['pid']}" + (f" · {i['error']}" if i.get("error") else ""))
    return "\n".join(lines)


def latest_log(run_dir: Path, service: str) -> Path | None:
    logs = sorted((run_dir / "logs").glob(f"{service}-*.log"), key=lambda p: (int(p.stem.rsplit('-', 1)[-1]) if p.stem.rsplit('-', 1)[-1].isdigit() else 0))
    if service == "devtolid":
        p = run_dir / "logs" / "devtolid.log"
        return p if p.exists() else None
    return logs[-1] if logs else None


def update_checkout(root: Path = REPO_ROOT, log=print) -> dict:
    """Bring the operator's checkout up to date with origin (fast-forward only, never over local changes); the
    supervisor's watch mode then rolls the services out, or `rollout all` does."""
    def git(*args: str, check: bool = True) -> str:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=300)
        if check and r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout.strip()
    git("fetch", "-q", "origin")
    head = git("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", check=False) or "origin/main"
    ahead = int(git("rev-list", "--count", f"HEAD..{head}") or 0)
    if not ahead:
        log("already up to date")
        return {"ahead": 0, "updated": False}
    if git("status", "--porcelain", "--untracked-files=no"):
        log(f"{ahead} new commit(s) on {head}, but the checkout has local changes; commit or stash them first")
        return {"ahead": ahead, "updated": False, "dirty": True}
    git("merge", "--ff-only", head)
    log(f"fast-forwarded {ahead} commit(s) from {head}: {git('log', '-1', '--format=%h %s')}")
    return {"ahead": ahead, "updated": True}


def follow_log(path: Path) -> int:
    """Print what gets appended to `path` until interrupted (tail -f)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        try:
            while True:
                chunk = fh.read()
                if chunk:
                    sys.stdout.write(chunk.decode(errors="replace"))
                    sys.stdout.flush()
                else:
                    time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    return 0


def launchd_plist(port: int, shell_rc: str | None = None, path: str | None = None) -> str:
    """A per-user LaunchAgent that keeps the supervisor running. `shell_rc` (DEVTOLI_SHELL_RC at install time) is a shell
    file the launcher reads CLAUDE_CODE_OAUTH_TOKEN from, for people who keep it there instead of in .env. `path` is the
    PATH of the shell that installs it: launchd starts agents with /usr/bin:/bin only, where claude, gh and a Homebrew
    git are not found."""
    from xml.sax.saxutils import escape

    def s(value: str) -> str:
        return f"<string>{escape(value)}</string>"

    pairs = [(k, v) for k, v in (("PATH", path), ("DEVTOLI_SHELL_RC", shell_rc)) if v]
    env = ("\n  <key>EnvironmentVariables</key><dict>" + "".join(f"<key>{k}</key>{s(v)}" for k, v in pairs) + "</dict>") if pairs else ""
    # a checkout starts through its launcher script; an installed package through its own interpreter
    launcher = (str(REPO_ROOT / "scripts" / "devtoli"),) if checkout() else (sys.executable, "-m", f"{PACKAGE}.cli")
    workdir = REPO_ROOT if checkout() else home()
    args = "".join(s(a) for a in (*launcher, "up", "--foreground", "--port", str(port)))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key>{s(LAUNCHD_LABEL)}
  <key>ProgramArguments</key><array>{args}</array>
  <key>WorkingDirectory</key>{s(str(workdir))}{env}
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key>{s(str(RUN_DIR / "logs" / "launchd.log"))}
  <key>StandardErrorPath</key>{s(str(RUN_DIR / "logs" / "launchd.log"))}
</dict></plist>
"""


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="devtoli", description="run the devtoli cockpit as local services, no restarts")
    sub = p.add_subparsers(dest="cmd", required=True)
    up = sub.add_parser("up", help="start the supervisor and every service (idempotent)")
    up.add_argument("--port", type=int, default=DEFAULT_PORT)
    up.add_argument("--foreground", action="store_true", help="stay attached (logs to stdout)")
    up.add_argument("--watch", action="store_true", help="roll out services whose files change (development)")
    sv = sub.add_parser("serve", help=argparse.SUPPRESS)
    sv.add_argument("--port", type=int, default=DEFAULT_PORT)
    sv.add_argument("--watch", action="store_true")
    st = sub.add_parser("status", help="what is running")
    sub.add_parser("update", help="fast-forward this checkout from origin and roll the services out")
    st.add_argument("--json", action="store_true")
    ro = sub.add_parser("rollout", help="replace a service with a fresh instance, blue/green")
    ro.add_argument("service", nargs="?", default="all")
    ro.add_argument("--kill", action="store_true", help="do not wait for the old instance to finish its runs")
    ro.add_argument("--drain-timeout", type=float, default=None, help="seconds to wait for in-flight runs (default: as long as it takes)")
    ro.add_argument("--json", action="store_true")
    lg = sub.add_parser("logs", help="tail a service's log")
    lg.add_argument("service", nargs="?", default="devtolid")
    lg.add_argument("-n", type=int, default=60)
    lg.add_argument("-f", action="store_true")
    sub.add_parser("down", help="stop everything")
    sub.add_parser("reload", help="replace the supervisor itself with the current code, in place (nothing else restarts)")
    ld = sub.add_parser("launchd", help="keep the supervisor alive across logins (macOS)")
    ld.add_argument("action", choices=["install", "uninstall", "status"])
    ld.add_argument("--port", type=int, default=DEFAULT_PORT)
    a = p.parse_args(argv)
    # the same .env the services load: the supervisor needs DEVTOLI_TOKEN to ask them for their status, and DEVTOLI_PORT
    load_env(env_file())

    if a.cmd == "serve":
        Supervisor(port=a.port).serve(watch=a.watch)
        return 0
    if a.cmd == "up":
        try:
            st_ = ctl({"cmd": "status"}, timeout=5)
        except (ConnectionError, OSError):
            st_ = None
        if st_ is not None:
            print("already running\n" + render_status(st_), flush=True)
            if not a.foreground:
                return 0
            # a launcher (the app's dev-server panel, launchd) wants a process that lives as long as the cockpit does:
            # stay attached to the running supervisor and follow its log; Ctrl-C only detaches
            if st_.get("port") and int(st_["port"]) != int(a.port):
                print(f"note: it listens on port {st_['port']}, not {a.port}", flush=True)
            print("attached (Ctrl-C detaches; `scripts/devtoli down` stops it)", flush=True)
            return follow_log(RUN_DIR / "logs" / "devtolid.log")
        if a.foreground:
            Supervisor(port=a.port).serve(watch=a.watch)
            return 0
        private_dir(RUN_DIR)
        private_dir(RUN_DIR / "logs")
        with open(RUN_DIR / "logs" / "devtolid.log", "ab") as out:
            subprocess.Popen([sys.executable, "-m", f"{PACKAGE}.supervisor", "serve", "--port", str(a.port)] + (["--watch"] if a.watch else []),
                             cwd=str(HUB_DIR), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.time() + 90
        while time.time() < deadline:
            try:
                st_ = ctl({"cmd": "status"}, timeout=5)
                if all(v.get("active_id") for v in st_["services"].values()):
                    print(render_status(st_))
                    return 0
            except (ConnectionError, OSError, KeyError):
                pass
            time.sleep(0.5)
        print(f"the supervisor did not come up in 90s; see {RUN_DIR / 'logs' / 'devtolid.log'}", file=sys.stderr)
        return 1
    if a.cmd == "update" and not checkout():
        print("installed as a package: upgrade it with `uv tool upgrade devtoli` or `pipx upgrade devtoli`, then `devtoli rollout all`", file=sys.stderr)
        return 1
    if a.cmd == "update":
        try:
            out = update_checkout()
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            print(str(e), file=sys.stderr)
            return 1
        if out.get("updated"):
            try:
                st_ = ctl({"cmd": "status"}, timeout=5)
                if (st_.get("supervisor") or st_).get("watch"):
                    print("watch mode rolls the changed services out")
                else:
                    print("rolling every service out")
                    ctl({"cmd": "rollout", "service": "all"}, timeout=900)
            except (ConnectionError, OSError):
                print("the cockpit is not running; start it with scripts/devtoli up")
        return 1 if out.get("dirty") else 0
    if a.cmd == "status":
        try:
            st_ = ctl({"cmd": "status"}, timeout=5)
        except ConnectionError as e:
            print(str(e), file=sys.stderr)
            return 1
        print(json.dumps(st_, indent=1) if a.json else render_status(st_))
        return 0
    if a.cmd == "rollout":
        try:
            out = ctl({"cmd": "rollout", "service": a.service, "kill": a.kill, "drain_timeout": a.drain_timeout})
        except ConnectionError as e:
            print(str(e), file=sys.stderr)
            return 1
        results = out if a.service == "all" else {a.service: out}
        if a.json:
            print(json.dumps(results, indent=1))
        else:
            for name, r in results.items():
                print(f"{name}: " + (f"{r['active']['id']} active" + (f", draining {', '.join(r['retiring'])}" if r.get("retiring") else "") if r.get("ok") else f"FAILED: {r.get('error')}"))
        return 0 if all(r.get("ok") for r in results.values()) else 1
    if a.cmd == "logs":
        f = latest_log(RUN_DIR, a.service)
        if not f:
            print(f"no log for {a.service} under {RUN_DIR / 'logs'}", file=sys.stderr)
            return 1
        print(f"== {f}")
        lines = f.read_text(errors="replace").splitlines()
        print("\n".join(lines[-a.n:]))
        if a.f:
            return follow_log(f)
        return 0
    if a.cmd == "reload":
        try:
            out = ctl({"cmd": "reload"}, timeout=5)
        except ConnectionError as e:
            print(str(e), file=sys.stderr)
            return 1
        deadline = time.time() + 60
        time.sleep(2)
        while time.time() < deadline:
            try:
                st_ = ctl({"cmd": "status"}, timeout=5)
                if st_.get("pid") == out.get("pid") and any("reloaded in place" in e["msg"] for e in st_.get("events", [])):
                    print(render_status(st_))
                    return 0
            except (ConnectionError, OSError):
                pass
            time.sleep(0.5)
        print("the supervisor did not come back after the reload; check `scripts/devtoli logs devtolid`", file=sys.stderr)
        return 1
    if a.cmd == "down":
        try:
            ctl({"cmd": "down"}, timeout=5)
        except ConnectionError as e:
            state = RUN_DIR / "state.json"
            if not state.exists():
                print(str(e), file=sys.stderr)
                return 1
            pids = [i["pid"] for svc in json.loads(state.read_text()).get("services", {}).values() for i in svc.get("instances", [])]
            pids.append(json.loads(state.read_text()).get("supervisor", {}).get("pid"))
            for pid in [p for p in pids if p]:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except OSError:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
            state.unlink(missing_ok=True)
            print(f"no supervisor answered; signalled {len(pids)} process(es) listed in state.json")
            return 0
        deadline = time.time() + 60
        while time.time() < deadline and ctl_socket(RUN_DIR).exists():
            time.sleep(0.3)
        print("stopped")
        return 0
    if a.cmd == "launchd":
        plist = Path("~/Library/LaunchAgents").expanduser() / f"{LAUNCHD_LABEL}.plist"
        uid = os.getuid()
        if a.action == "install":
            plist.parent.mkdir(parents=True, exist_ok=True)
            plist.write_text(launchd_plist(a.port, os.environ.get("DEVTOLI_SHELL_RC"), os.environ.get("PATH")))
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist)], capture_output=True)
            r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, text=True)
            print(f"installed {plist}" + (f"\n{r.stderr.strip()}" if r.returncode else " and started; it restarts the supervisor whenever it exits"))
            return r.returncode
        if a.action == "uninstall":
            r = subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist)], capture_output=True, text=True)
            if plist.exists():
                plist.unlink()
            legacy = plist.with_name("com.devhub.supervisor.plist")  # installed before the rename
            if legacy.exists():
                subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(legacy)], capture_output=True)
                legacy.unlink()
            print(f"removed {plist}" + (f" ({r.stderr.strip()})" if r.returncode else ""))
            return 0
        r = subprocess.run(["launchctl", "print", f"gui/{uid}/{LAUNCHD_LABEL}"], capture_output=True, text=True)
        print("installed and loaded" if r.returncode == 0 else f"not loaded ({plist}{' exists' if plist.exists() else ' missing'})")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
