"""shuriken: one front door for every local model, whatever serves it.

Listens on 127.0.0.1:8030 (OpenAI API). Each request is routed by its "model" to whichever
back-end has it. Back-ends are listed in settings.json ("backends"), each with a type:
  ds4     antirez's ds4-server, which shuriken starts on first use and stops when idle (~90 GB)
  omlx    an oMLX server that's already running; shuriken loads/unloads through its API and key
  openai  any other OpenAI-compatible server (LM Studio, Ollama, llama-server, another Mac):
          its models are listed and requests forwarded; it manages its own memory
Every type offers the same few things (models, prepare, unload, restart, where to forward), so the
menu and the rules below never look at what kind of back-end a model is on. Before a model
loads, shuriken unloads other back-ends' models if they wouldn't fit in RAM together, and it
unloads any model nobody has used for idle_min minutes (unless it's kept loaded).

Started (and supervised) by Shuriken.app, never by launchd directly: ds4 lives in ~/Documents,
which macOS only lets the app read, and children inherit that permission.

The public port only serves POST /v1/... and GET /v1/models, only for a loopback Host, and refuses
cross-site browser requests, so a web page can't make a model load. Setting "api_key" in
settings.json also requires it as a bearer token or x-api-key.

Control API on 127.0.0.1:8031, every request needs the X-Token header (token file in the state
dir, mode 600):
  GET  /status
  POST /load {"model": id}   /unload {"model": id}   /restart {"backend": name}
  POST /settings {"idle_min": int, "pin": {"model": id, "on": bool}}
"""
import asyncio
import collections
import json
import os
import re
import secrets
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus

DS4_DIR = os.environ.get("DS4_DIR", os.path.expanduser("~/Documents/code-work/ds4"))
STATE = os.path.expanduser("~/.local/share/shuriken")
OMLX_SETTINGS = os.path.expanduser("~/.omlx/settings.json")
# the menu app talks to CONTROL_PORT, so only change the base for tests
BASE_PORT = int(os.environ.get("SHURIKEN_BASE_PORT", "8030"))
LISTEN_PORT, CONTROL_PORT, DS4_PORT = BASE_PORT, BASE_PORT + 1, BASE_PORT + 2
LOCK_FILE = "/tmp/ds4.lock"  # noqa: S108 - ds4's own one-process-at-a-time lock; only ever read
DEFAULTS = {
    "idle_min": 15, "pinned": [], "names": {}, "api_key": "", "route_contains": {},
    # browser origins allowed on the public port, e.g. "chrome-extension://<id>"; every other one is refused
    "allowed_origins": [],
    # clients that ask for current_alias get the model ticked as current in the menu
    "current": "", "current_alias": "shuriken",
    # first back-end wins when two offer the same model id
    "backends": [
        # launchd_label: the LaunchAgent that runs oMLX, for Back-ends ▸ Restart (unset: no restart)
        {"name": "oMLX", "type": "omlx", "url": "http://127.0.0.1:8129", "launchd_label": ""},
        {"name": "ds4", "type": "ds4", "model": "", "aliases": {}, "models": {}},
    ],
}
SKIP_GGUF = re.compile(r"encoder|dspark|\.part$", re.I)
SPEED_RE = re.compile(r" (prefill|decoding) .*avg=([\d.]+) t/s")
# tables ds4 reads straight from the file and never maps, so they don't count toward RAM
DISK_ONLY = {"qwen3.8-flash-next": int(95.37 * (1 << 30))}
# control characters other than tab, and a CR or LF that isn't part of a line ending: a request
# head with one could smuggle a second request or header past the gate to a back-end
BAD_HEAD = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\r(?!\n)|(?<!\r)\n")
LOOPBACK = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$", re.I)
GIB = 1 << 30  # sizes are shown in binary GB, as Activity Monitor and Apple's specs count RAM
MAX_CONTROL_BODY = 64 << 10
MAX_BODY = 512 << 20
# headers shuriken sets itself when forwarding to oMLX
# accept-encoding too: replies must come back uncompressed so they can be measured
REWRITTEN = {"host", "connection", "authorization", "x-api-key", "keep-alive", "proxy-connection", "content-length",
             "accept-encoding"}
NAME_RE = re.compile(r"^[\w .()+-]{1,40}$")
LIST_TTL = 30  # seconds an added server's model list is reused before asking it again
USAGE_RE = {k: re.compile(rb'"%s"\s*:\s*(\d+)' % k.encode()) for k in ("prompt_tokens", "completion_tokens")}
# a streamed piece of reply (answer or thinking) with some text in it
PIECE_RE = re.compile(rb'"(?:content|reasoning_content|reasoning)"\s*:\s*"(?!")')
RECENT = 10


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def open_state_dir():
    """The state dir as a descriptor (ours, private, not a symlink); all its files go through it."""
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    try:
        fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        sys.exit("can't open %s safely: %s" % (STATE, e))
    if os.fstat(fd).st_uid != os.getuid():
        sys.exit(STATE + " belongs to another user")
    os.fchmod(fd, 0o700)
    return fd


def read_private(dir_fd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as f:
        return f.read()


def write_private(dir_fd, name, data):
    """Atomically replace name with data (mode 600). The temp file gets a fresh random name and
    O_EXCL | O_NOFOLLOW, so a planted symlink can't redirect the write somewhere else."""
    tmp = ".%s.%s" % (name, secrets.token_hex(8))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def merged(defaults, saved):
    out = dict(defaults)
    for k, v in saved.items():
        out[k] = merged(defaults[k], v) if isinstance(defaults.get(k), dict) and isinstance(v, dict) else v
    return out


def parse_head(head):
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    hdrs = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
    return parts[0], parts[1] if len(parts) > 1 else "", hdrs


def http_reply(code, out):
    data = json.dumps(out).encode()
    return (b"HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nConnection: close\r\n"
            b"Content-Length: %d\r\n\r\n" % (code, HTTPStatus(code).phrase.encode(), len(data)) + data)


async def send_json(writer, code, out):
    writer.write(http_reply(code, out))
    try:
        await writer.drain()
    except OSError:
        pass
    writer.close()


def api_error(code, message):
    kind = HTTPStatus(code).phrase.lower().replace(" ", "_")
    return code, {"error": {"type": kind, "message": "shuriken: " + message}}


def ram_bytes():
    return int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout)


def available_bytes():
    """Free + reclaimable pages; close enough to 'what a new model can get'."""
    out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True).stdout
    page = int(re.search(r"page size of (\d+)", out).group(1))
    n = {k: int(v) for k, v in re.findall(r"Pages (\w+):\s+(\d+)", out)}
    return page * sum(n.get(k, 0) for k in ("free", "inactive", "speculative", "purgeable"))


_TLS = None


def tls_context():
    """Certificate checks for https back-ends. The Python shipped with Xcode has no CA bundle of
    its own, so fall back to the Mac's system roots (exported once, read from memory)."""
    global _TLS
    if _TLS is None:
        ctx = ssl.create_default_context()
        if not ctx.get_ca_certs():
            roots = subprocess.run(["/usr/bin/security", "find-certificate", "-a", "-p",
                                    "/System/Library/Keychains/SystemRootCertificates.keychain"],
                                   capture_output=True, text=True).stdout
            if roots:
                ctx.load_verify_locations(cadata=roots)
        _TLS = ctx
    return _TLS


def pid_command(pid):
    out = subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
    return out.strip()



class Backend:
    """What every back-end offers. A model is a dict: id, backend (name), bytes, state
    (idle | loading | ready | stopping | external), match (ids it answers to), plus extras."""

    kind = "?"
    # can shuriken load/unload its models? (if not, the back-end manages its own memory)
    managed = True

    def __init__(self, hub, cfg):
        self.hub, self.cfg, self.name = hub, cfg, cfg["name"]
        self.error = ""

    async def refresh(self, force=False):
        pass

    def models(self):
        return []

    def loaded_bytes(self):
        return sum(m["bytes"] for m in self.models() if m["state"] in ("ready", "loading"))

    async def prepare(self, m, force=False):
        """Make m ready to answer a request (or confident the back-end will load it itself)."""
        return ""

    async def load(self, m):
        """Load m now, from the menu."""
        return await self.prepare(m, force=True)

    async def unload(self, m, why):
        pass

    async def restart(self):
        return "%s can't be restarted from here" % self.name

    async def shutdown(self):
        pass

    def target(self):
        """Where to forward: {"host", "port", "host_header", "headers": [extra lines], "tls"}."""
        raise NotImplementedError

    def map_path(self, path):
        """The back-end's path for a client's /v1/... path."""
        return path

    def status(self):
        return {"kind": self.kind, "up": not self.error, "error": self.error, "managed": self.managed}


class DS4(Backend):
    """ds4-server, started on demand on a private port; one model file at a time."""

    kind = "ds4"

    def __init__(self, hub, cfg):
        super().__init__(hub, cfg)
        for k, v in (("model", ""), ("aliases", {}), ("models", {})):
            cfg.setdefault(k, v)
        self.proc = None
        self.state = "idle"  # idle | loading | ready | stopping
        self.loaded_at = 0.0
        self.speeds = {}
        self.lock = asyncio.Lock()
        if not cfg["model"] or cfg["model"] not in self.files():
            cfg["model"] = self.default_file()

    def files(self):
        """{gguf file name: bytes it needs in RAM}"""
        d = os.path.join(DS4_DIR, "gguf")
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".gguf") and not SKIP_GGUF.search(n))
        except OSError:
            return {}
        out = {}
        for n in names:
            skip = next((b for k, b in DISK_ONLY.items() if k in n.lower()), 0)
            out[n] = max(os.path.getsize(os.path.join(d, n)) - skip, 1)
        return out

    def default_file(self):
        link = os.path.join(DS4_DIR, "ds4flash.gguf")
        target = os.path.basename(os.path.realpath(link)) if os.path.exists(link) else ""
        files = self.files()
        return target if target in files else next(iter(files), "")

    def model_id(self, file):
        return self.cfg["aliases"].get(file) or file[:-5].lower()

    def streaming(self, size):
        return size > 0.8 * self.hub.ram

    def models(self):
        out = []
        for f, size in self.files().items():
            current = f == self.cfg["model"]
            out.append({"id": self.model_id(f), "file": f, "backend": self.name, "bytes": size,
                        "state": self.state if current else "idle", "streaming": self.streaming(size),
                        "last_access": self.loaded_at if current else 0,
                        "match": {self.model_id(f), f.lower(), f[:-5].lower()}})
        return out

    def server_args(self):
        name = self.cfg["model"]
        size = self.files().get(name, 0)
        over = self.cfg["models"].get(name, {})
        # SSD streaming models start with a small context, as ds4's docs suggest
        ctx = over.get("ctx", 32768 if self.streaming(size) else 100000)
        args = ["./ds4-server", "-m", os.path.join("gguf", name), "--host", "127.0.0.1",
                "--port", str(DS4_PORT), "--ctx", str(ctx),
                "--kv-disk-dir", os.path.expanduser("~/.ds4/server-kv"), "--kv-disk-space-mb", "16384"]
        if self.streaming(size):
            args.append("--ssd-streaming")
        return args + over.get("args", [])

    def other_ds4(self):
        """Another ds4 process (e.g. ds4-agent or ds4-menu's server) holding ds4's lock."""
        try:
            with open(LOCK_FILE) as f:
                pid = int(f.read().strip() or 0)
        except (OSError, ValueError):
            return None
        if not pid or (self.proc and pid == self.proc.pid):
            return None
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        cmd = pid_command(pid)
        return {"pid": pid, "command": cmd} if "ds4" in cmd else None

    async def prepare(self, m, force=False):
        """Loads m's file (switching from another one if needed). Returns "" when ready, else why not."""
        file = m["file"]
        async with self.lock:
            if file != self.cfg["model"]:
                if self.hub.busy_on(self):
                    return "busy with %s for another request, retry when it's done" % self.model_id(self.cfg["model"])
                await self.stop("switching to " + file)
                self.cfg["model"] = file
                self.hub.save()
            if self.state == "ready" and self.proc and self.proc.returncode is None:
                return ""
            other = self.other_ds4()
            if other:
                self.error = "another ds4 is running: " + other["command"][:120]
                return self.error
            size = self.files().get(file)
            if not size:
                self.error = "no model found in " + os.path.join(DS4_DIR, "gguf")
                return self.error
            need = (self.hub.ram // 8) if self.streaming(size) else size
            err = await self.hub.wait_for_ram(need, file, force)
            if err:
                self.error = err
                return err
            self.state, self.error, self.speeds = "loading", "", {}
            self.loaded_at = time.time()
            log("ds4: starting", " ".join(self.server_args()))
            self.proc = await asyncio.create_subprocess_exec(
                *self.server_args(), cwd=DS4_DIR, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            asyncio.ensure_future(self.pump_output(self.proc))
            while self.proc and self.proc.returncode is None:
                if await self.up():
                    self.state = "ready"
                    log("ds4: ready in %.1fs" % (time.time() - self.loaded_at))
                    self.loaded_at = time.time()
                    return ""
                await asyncio.sleep(0.5)
            self.state = "idle"
            self.error = "ds4-server exited during load, see the log"
            return self.error

    async def up(self):
        try:
            r, w = await asyncio.open_connection("127.0.0.1", DS4_PORT)
        except OSError:
            return False
        w.write(b"GET /v1/models HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
        try:
            line = await asyncio.wait_for(r.readline(), 5)
        except asyncio.TimeoutError:
            line = b""
        w.close()
        return b" 200 " in line

    async def pump_output(self, proc):
        buf = b""
        while True:
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            *lines, buf = re.split(rb"[\r\n]", buf)
            for raw in lines:
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                m = SPEED_RE.search(line)
                if m:  # progress lines arrive many times a second; keep only the numbers
                    self.speeds["prefill" if m.group(1) == "prefill" else "gen"] = float(m.group(2))
                else:
                    print("[ds4]", line, flush=True)
        code = await proc.wait()
        log("ds4: server exited", code)
        if self.proc is proc:
            self.proc, self.state = None, "idle"

    async def stop(self, why):
        p = self.proc
        if not p or p.returncode is not None:
            self.proc, self.state = None, "idle"
            return
        log("ds4: stopping,", why)
        self.state = "stopping"
        p.terminate()
        try:
            await asyncio.wait_for(p.wait(), 30)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
        self.proc, self.state = None, "idle"

    async def unload(self, m, why):
        await self.stop(why)

    async def restart(self):
        if self.hub.busy_on(self):
            return "ds4 is answering a request"
        was = self.state in ("ready", "loading")
        await self.stop("restart asked from the menu")
        if was:
            current = next(m for m in self.models() if m["file"] == self.cfg["model"])
            asyncio.ensure_future(self.prepare(current, force=True))
        return ""

    async def shutdown(self):
        await self.stop("shutting down")

    def target(self):
        return {"host": "127.0.0.1", "port": DS4_PORT, "host_header": "127.0.0.1:%d" % DS4_PORT,
                "headers": [], "tls": False}

    def status(self):
        return dict(super().status(), speeds=self.speeds, other=self.other_ds4(),
                    pid=self.proc.pid if self.proc else None,
                    loading_for=int(time.time() - self.loaded_at) if self.state == "loading" else 0)


class OpenAICompat(Backend):
    """Any OpenAI-compatible server that runs on its own; shuriken lists its models and forwards."""

    kind = "openai"
    managed = False

    def __init__(self, hub, cfg):
        super().__init__(hub, cfg)
        parts = urllib.parse.urlsplit(str(cfg.get("url", "")).strip().rstrip("/"))
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
            raise ValueError("the URL must look like http://host:port or https://host/path (got %r)" % cfg.get("url"))
        self.tls = parts.scheme == "https"
        self.host, self.port = parts.hostname, parts.port or (443 if self.tls else 80)
        self.netloc = parts.netloc
        # the API root, e.g. "/v1" or "/api/v1"; a bare host means "/v1"
        path = parts.path.rstrip("/")
        self.base = path if path.endswith("/v1") else path + "/v1"
        self.url = "%s://%s%s" % (parts.scheme, parts.netloc, self.base)
        self.only = [str(x).strip().lower() for x in cfg.get("only") or [] if str(x).strip()]
        self.cache = []
        self.fetched = 0.0

    def key(self):
        return self.cfg.get("api_key", "")

    def map_path(self, path):
        return self.base + path[len("/v1"):] if path.startswith("/v1") else path

    def call(self, method, path, timeout=10):
        # the URL is always http(s)://host[:port]/path (checked in __init__)
        req = urllib.request.Request("%s://%s%s" % ("https" if self.tls else "http", self.netloc,  # noqa: S310
                                                     self.map_path(path)), method=method)
        if self.key():
            req.add_header("Authorization", "Bearer " + self.key())
        if method == "POST":
            req.data = b""
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=tls_context()) as r:  # noqa: S310
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read() or b"{}")
            except ValueError:
                body = {}
            return e.code, body if isinstance(body, dict) else {}
        except (OSError, ValueError) as e:
            return 0, {"detail": str(e)}

    async def acall(self, method, path, timeout=10):
        return await asyncio.get_running_loop().run_in_executor(None, self.call, method, path, timeout)

    async def refresh(self, force=False):
        # a server shuriken doesn't manage only needs its model list now and then
        if not force and time.time() - self.fetched < LIST_TTL:
            return
        self.fetched = time.time()
        code, body = await self.acall("GET", "/v1/models", 5)
        if code != 200:
            err = body.get("error")
            why = body.get("detail") or (err.get("message") if isinstance(err, dict) else err) or ""
            why = ("HTTP %d%s" % (code, ": %s" % why if why else "")) if code else str(why or "no answer")
            self.error = "%s at %s isn't answering (%s)" % (self.name, self.url, why)
            self.cache = []
            return
        self.error = ""
        ids = [m["id"] for m in body.get("data", []) if isinstance(m, dict) and isinstance(m.get("id"), str)]
        if self.only:
            ids = [i for i in ids if i.lower() in self.only]
        self.cache = [{"id": i, "backend": self.name, "bytes": 0, "state": "external", "match": {i.lower()}}
                      for i in ids]

    def models(self):
        return self.cache

    async def load(self, m):
        return "%s loads its models itself on the first request" % self.name

    def target(self):
        return {"host": self.host, "port": self.port, "host_header": self.netloc, "tls": self.tls,
                "headers": ["Authorization: Bearer " + self.key()] if self.key() else []}

    def status(self):
        return dict(super().status(), url=self.url, only=self.only)


class OMLX(OpenAICompat):
    """An oMLX server someone else runs; shuriken loads and unloads through its API, with its key."""

    kind = "omlx"
    managed = True

    def __init__(self, hub, cfg):
        super().__init__(hub, cfg)
        self.unloading = set()

    def key(self):
        """oMLX's own API key, read fresh each time (it can be changed in oMLX's settings)."""
        if self.cfg.get("api_key"):
            return self.cfg["api_key"]
        try:
            with open(OMLX_SETTINGS) as f:
                return json.load(f).get("auth", {}).get("api_key") or ""
        except (OSError, ValueError):
            return ""

    async def refresh(self, force=False):
        code, body = await self.acall("GET", "/v1/models/status", 5)
        if code != 200:
            self.error = "oMLX at %s isn't answering (%s)" % (self.url, body.get("detail") or code)
            self.cache = []
            return
        self.error = ""
        out = []
        for m in body.get("models", []):
            if m.get("is_helper") or m.get("is_hidden") or m.get("model_type") not in ("llm", "vlm"):
                continue
            mid = m.get("model_alias") or m["id"]
            state = "loading" if m.get("is_loading") else "ready" if m.get("loaded") else "idle"
            if m["id"] in self.unloading and state == "ready":
                state = "stopping"
            out.append({"id": mid, "omlx_id": m["id"], "backend": self.name,
                        "bytes": m.get("actual_size") or m.get("estimated_size") or 0, "state": state,
                        "last_access": m.get("last_access") or 0, "match": {mid.lower(), m["id"].lower()}})
        self.cache = out

    def path(self, m, action):
        return "/v1/models/%s/%s" % (urllib.parse.quote(m["omlx_id"], safe=""), action)

    async def unload(self, m, why):
        if m["state"] not in ("ready", "stopping"):
            return
        log("%s: unloading %s, %s" % (self.name, m["id"], why))
        self.unloading.add(m["omlx_id"])
        try:
            code, body = await self.acall("POST", self.path(m, "unload"), 60)
            if code not in (200, 202, 400):
                log("%s: unload failed: %s %s" % (self.name, code, body))
        finally:
            self.unloading.discard(m["omlx_id"])
            await self.refresh()

    async def load(self, m):
        log("%s: loading %s" % (self.name, m["id"]))
        code, body = await self.acall("POST", self.path(m, "load"), 1800)
        await self.refresh()
        return "" if code == 200 else "oMLX couldn't load %s: %s" % (m["id"], body.get("detail") or code)

    async def restart(self):
        label = self.cfg.get("launchd_label", "")
        if not re.fullmatch(r"[\w.-]+", label):
            return "no launchd_label set for %s in settings.json" % self.name
        r = subprocess.run(["/bin/launchctl", "kickstart", "-k", "gui/%d/%s" % (os.getuid(), label)],
                           capture_output=True, text=True)
        if r.returncode:
            return "launchctl kickstart %s failed: %s" % (label, (r.stderr or r.stdout).strip())
        log("%s: restarted %s" % (self.name, label))
        return ""


class Meter:
    """Watches a reply go by on its way to the client and measures it: time to the first
    token, prompt and reply tokens (from the usage the back-end reports, else a count of
    streamed pieces), and speeds."""

    def __init__(self, model_id, cold):
        # cold: the model was loading when the request went out, so the wait includes the load
        self.model, self.cold, self.start = model_id, cold, time.time()
        self.first = None
        self.pieces = 0
        self.usage = {}
        self.status = b""
        self.buf = b""

    def feed(self, data):
        if not self.status:
            self.status = data[:16]
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        for ln in lines:
            self.line(ln)
        if len(self.buf) > 4 << 20:  # a huge non-streamed reply: its usage is at the end
            self.buf = self.buf[-(64 << 10):]

    def line(self, ln):
        if b'"usage"' in ln:
            for k, rx in USAGE_RE.items():
                m = rx.search(ln)
                if m:
                    self.usage[k] = int(m.group(1))
        if ln.startswith(b"data:") and PIECE_RE.search(ln):
            self.pieces += 1
            if self.first is None:
                self.first = time.time()

    def finish(self):
        """The measurement, or None for a failed or empty reply."""
        self.line(self.buf)
        end = time.time()
        out = self.usage.get("completion_tokens") or self.pieces
        if b" 200 " not in self.status or not out:
            return None
        ttft = self.first - self.start if self.first else None
        gen_time = end - self.first if self.first and end - self.first > 0.2 else end - self.start
        prompt = self.usage.get("prompt_tokens")
        return {"model": self.model, "at": int(self.start), "seconds": round(end - self.start, 1),
                "ttft": round(ttft, 2) if ttft is not None else None,
                "prompt_tokens": prompt, "completion_tokens": out,
                "estimated": "completion_tokens" not in self.usage,
                "gen_tps": round(out / max(gen_time, 1e-3), 1),
                "prefill_tps": round(prompt / ttft, 0) if prompt and ttft and not self.cold else None,
                "cold": self.cold}


KINDS = {"ds4": DS4, "omlx": OMLX, "openai": OpenAICompat}


class Hub:
    def __init__(self):
        self.dir_fd = open_state_dir()
        try:
            saved = json.loads(read_private(self.dir_fd, "settings.json"))
        except (OSError, ValueError):
            saved = {}
        self.settings = merged(DEFAULTS, saved if isinstance(saved, dict) else {})
        self.ram = ram_bytes()
        self.conns = {}  # open request id -> model id
        self.last_used = {}  # model id -> time of its last request through us
        self.last_reply = {}  # model id -> its last Meter measurement
        self.recent = collections.deque(maxlen=RECENT)
        self.route_lock = asyncio.Lock()
        self.backends = []
        for cfg in self.settings["backends"]:
            try:
                self.backends.append(KINDS[cfg["type"]](self, cfg))
            except (KeyError, ValueError) as e:
                log("skipping back-end %r: %s" % (cfg.get("name"), e))

    def save(self):
        write_private(self.dir_fd, "settings.json", json.dumps(self.settings, indent=2).encode())

    # -- models -------------------------------------------------------------------

    def models(self):
        return [m for b in self.backends for m in b.models()]

    def find(self, name):
        """The model a request names: an exact id, else the first route_contains entry whose
        text is in the name (for clients that send their own names, e.g. "deepseek-chat")."""
        name = name.lower() if isinstance(name, str) else ""
        if name and name == self.settings["current_alias"].lower():
            return self.current()
        exact = next((m for m in self.models() if name in m["match"]), None)
        if exact or not name:
            return exact
        for part, target in self.settings["route_contains"].items():
            if part.lower() in name:
                return next((m for m in self.models() if target.lower() in m["match"]), None)
        return None

    def current(self):
        """The model ticked as current (the first one until one is picked)."""
        want = self.settings["current"].lower()
        models = self.models()
        return next((m for m in models if want and want in m["match"]), models[0] if models else None)

    def backend(self, m):
        return next(b for b in self.backends if b.name == m["backend"])

    def touch(self, model_id):
        self.last_used[model_id] = time.time()

    def busy_on(self, backend, model_id=None):
        """A request is in flight while its connection is open: shuriken sends one request per
        back-end connection and closes it with the reply, so this covers silent prefills and
        long streamed replies alike."""
        ids = {m["id"] for m in backend.models()} if model_id is None else {model_id}
        return any(mid in ids for mid in self.conns.values())

    def idle_for(self, m):
        return time.time() - max(self.last_used.get(m["id"], 0), m.get("last_access", 0))

    async def refresh(self):
        await asyncio.gather(*(b.refresh() for b in self.backends))

    async def add_backend(self, req):
        """Adds an OpenAI-compatible server from the menu, once it has answered with its models."""
        name = str(req.get("name", "")).strip()
        if not NAME_RE.match(name):
            return "give it a short name (letters, digits, spaces, . ( ) + -; up to 40)"
        if any(b.name.lower() == name.lower() for b in self.backends):
            return "there's already a back-end called " + name
        only = req.get("only") or []
        if isinstance(only, str):
            only = [x for x in re.split(r"[,\s]+", only) if x]
        cfg = {"name": name, "type": "openai", "url": str(req.get("url", "")).strip(),
               "api_key": str(req.get("api_key", "")).strip(), "only": only}
        try:
            b = OpenAICompat(self, cfg)
        except ValueError as e:
            return str(e)
        await b.refresh(force=True)
        if b.error:
            return b.error
        if not b.models():
            return "%s answered, but listed no models%s" % (name, " matching your list" if only else "")
        self.backends.append(b)
        self.settings["backends"].append(cfg)
        self.save()
        log("added back-end %s (%s): %s" % (name, b.url, ", ".join(m["id"] for m in b.models())))
        return ""

    def remove_backend(self, name):
        b = next((b for b in self.backends if b.name == name), None)
        if not b:
            return "no back-end called %s" % name
        if b.kind != "openai":
            return "%s is built in; only servers added from the menu can be removed" % name
        if self.busy_on(b):
            return "%s is answering a request" % name
        self.backends.remove(b)
        self.settings["backends"] = [c for c in self.settings["backends"] if c.get("name") != name]
        self.save()
        log("removed back-end", name)
        return ""

    # -- memory ---------------------------------------------------------------------

    async def make_room(self, m):
        """Unloads other back-ends' models when they and m wouldn't fit together. Returns "" or why not."""
        budget = 0.8 * self.ram
        others = [b for b in self.backends if b.name != m["backend"] and b.managed and b.loaded_bytes()]
        if sum(b.loaded_bytes() for b in others) + m["bytes"] <= budget:
            return ""
        for other in others:
            if self.busy_on(other):
                return "%s is busy with another request; %s won't fit next to it" % (other.name, m["id"])
        for other in others:
            for o in other.models():
                if o["state"] in ("ready", "loading"):
                    await other.unload(o, "making room for " + m["id"])
        return ""

    async def wait_for_ram(self, need, name, force):
        # macOS hands an unloaded model's RAM back over a few seconds, so give it time
        for _ in range(20):
            if force or available_bytes() + (4 << 30) >= need:
                return ""
            await asyncio.sleep(1)
        return ("not enough free RAM to load %s (%.0f GB needed, %.0f GB free). Use Load in the menu to force it."
                % (name, need / GIB, available_bytes() / GIB))

    async def watchdog(self):
        while True:
            await asyncio.sleep(10)
            if os.getppid() == 1:  # the menu app went away without telling us
                await self.shutdown()
                os._exit(0)
            await self.refresh()
            limit = self.settings["idle_min"] * 60
            for m in self.models():
                b = self.backend(m)
                if (m["state"] == "ready" and b.managed and m["id"] not in self.settings["pinned"]
                        and not self.busy_on(b, m["id"]) and self.idle_for(m) > limit):
                    await b.unload(m, "idle for %d min" % self.settings["idle_min"])

    async def shutdown(self):
        for b in self.backends:
            await b.shutdown()

    # -- the public port --------------------------------------------------------------

    def refuse(self, method, path, hdrs):
        """Why a request on the public port mustn't reach (or load) a model, as (code, message)."""
        if not LOOPBACK.match(hdrs.get("host", "")):
            return 421, "the Host header must be 127.0.0.1 or localhost"  # DNS rebinding
        origin = hdrs.get("origin")
        allowed = origin is not None and origin.rstrip("/").lower() in (
            str(o).rstrip("/").lower() for o in self.settings.get("allowed_origins") or [])
        if origin is not None and not allowed:
            try:
                local = bool(LOOPBACK.match(urllib.parse.urlsplit(origin).netloc))
            except ValueError:  # unparseable is as good as foreign
                local = False
            if not local:
                # the origin is named so it can be copied into allowed_origins from the log
                return 403, "cross-origin browser requests aren't allowed (origin %r isn't in allowed_origins)" % (
                    origin[:120],)
        if not allowed and hdrs.get("sec-fetch-site", "none") not in ("none", "same-origin", "same-site"):
            return 403, "cross-site browser requests aren't allowed"
        route = path.split("?")[0]
        served = route.startswith("/v1/") if method == "POST" else method == "GET" and route.startswith("/v1/models")
        if not served:
            return 404, "only POST /v1/... and GET /v1/models are served here"
        key = self.settings.get("api_key")
        if key:
            given = hdrs.get("x-api-key") or re.sub(r"^bearer\s+", "", hdrs.get("authorization", ""), flags=re.I)
            if not secrets.compare_digest(given.encode(), str(key).encode()):
                return 401, "missing or wrong API key"
        return None

    def model_info(self, m, now):
        return {"id": m["id"], "object": "model", "created": now, "owned_by": "shuriken/" + m["backend"]}

    async def client(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            writer.close()
            return
        if BAD_HEAD.search(head[:-4]):
            log("refused a request head with control characters")
            await send_json(writer, *api_error(400, "control characters in the request head"))
            return
        method, path, hdrs = parse_head(head)
        refused = self.refuse(method, path, hdrs)
        if refused:
            log("refused %s %s: %s" % (method, path[:80], refused[1]))
            await send_json(writer, *api_error(*refused))
            return
        await self.refresh()
        now = int(time.time())
        if method == "GET":
            route = path.split("?")[0].rstrip("/")
            if route == "/v1/models":
                data = [self.model_info(m, now) for m in self.models()]
                cur = self.current()
                if cur:
                    data.insert(0, {"id": self.settings["current_alias"], "object": "model", "created": now,
                                    "owned_by": "shuriken/current: " + cur["id"]})
                await send_json(writer, 200, {"object": "list", "data": data})
                return
            m = self.find(urllib.parse.unquote(route[len("/v1/models/"):]))
            await send_json(writer, *((200, self.model_info(m, now)) if m else api_error(404, "no such model")))
            return
        if "transfer-encoding" in hdrs:
            await send_json(writer, *api_error(411, "send a Content-Length body"))
            return
        try:
            length = int(hdrs.get("content-length", "0") or 0)
            if not 0 <= length <= MAX_BODY:
                raise ValueError("body too large")
            body = await asyncio.wait_for(reader.readexactly(length), 120)
            req = json.loads(body or b"{}")
            want = req.get("model", "")
        except (ValueError, AttributeError, asyncio.TimeoutError, asyncio.IncompleteReadError, OSError) as e:
            await send_json(writer, *api_error(400, "couldn't read the request: %s" % e))
            return
        m = self.find(want)
        if not m:
            names = ", ".join(x["id"] for x in self.models())
            await send_json(writer, *api_error(404, "no model %r here; there's %s" % (want, names)))
            return
        # the back-end gets the real model name (the client may have asked for the current alias), and
        # streamed replies are asked to end with token counts, so every reply can be measured
        changed = req.get("model") != m["id"]
        req["model"] = m["id"]
        if req.get("stream") and not isinstance(req.get("stream_options"), dict):
            req["stream_options"], changed = {"include_usage": True}, True
        if changed:
            body = json.dumps(req).encode()
        async with self.route_lock:  # two requests for a cold model load it once
            err = await self.make_room(m) or await self.backend(m).prepare(m)
        if err:
            await send_json(writer, *api_error(503, err))
            return
        await self.forward(m, method, path, hdrs, body, reader, writer)

    async def forward(self, m, method, path, hdrs, body, reader, writer):
        b = self.backend(m)
        t = b.target()
        try:
            if t["tls"]:
                br, bw = await asyncio.wait_for(asyncio.open_connection(
                    t["host"], t["port"], ssl=tls_context(), server_hostname=t["host"]), 30)
            else:
                br, bw = await asyncio.open_connection(t["host"], t["port"])
        except (OSError, asyncio.TimeoutError) as e:
            await send_json(writer, *api_error(502, "%s isn't reachable: %s" % (m["backend"], e)))
            return
        # one request per connection, so every request gets routed (and the back-end closes after it)
        lines = ["%s %s HTTP/1.1" % (method, b.map_path(path)), "Host: " + t["host_header"], "Connection: close",
                 "Content-Length: %d" % len(body)] + t["headers"]
        lines += ["%s: %s" % (k, v) for k, v in hdrs.items() if k not in REWRITTEN]
        cid = id(writer)
        self.conns[cid] = m["id"]
        self.touch(m["id"])
        bw.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)

        now_m = next((x for x in self.backend(m).models() if x["id"] == m["id"]), m)
        meter = Meter(m["id"], now_m["state"] != "ready")

        async def pipe(src, dst, watch):
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    watch.feed(data)
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                try:
                    dst.close()
                except Exception:  # noqa: S110 - the peer is already gone; nothing to report
                    pass

        async def until_client_leaves():
            # nothing the client sends after its body is forwarded: a second request on the same
            # connection would otherwise reach the back-end without passing the gate. A client that
            # hangs up early still closes the back-end connection, which cancels its reply.
            try:
                while await reader.read(65536):
                    pass
            except (ConnectionError, OSError):
                pass
            finally:
                bw.close()

        try:
            await asyncio.gather(until_client_leaves(), pipe(br, writer, meter))
        finally:
            self.conns.pop(cid, None)
            self.touch(m["id"])
            reply = meter.finish()
            if reply:
                self.last_reply[m["id"]] = reply
                self.recent.appendleft(reply)

    # -- control API ----------------------------------------------------------------

    def status(self):
        limit = self.settings["idle_min"] * 60
        models = []
        for m in self.models():
            b = self.backend(m)
            pinned = m["id"] in self.settings["pinned"]
            busy = self.busy_on(b, m["id"])
            left = None
            if m["state"] == "ready" and b.managed and not pinned and not busy:
                left = int(max(0, limit - self.idle_for(m)))
            models.append({"id": m["id"], "name": self.settings["names"].get(m["id"], m["id"]),
                           "backend": m["backend"], "bytes": m["bytes"], "state": m["state"],
                           "pinned": pinned, "busy": busy, "unload_in": left, "managed": b.managed,
                           "streaming": m.get("streaming", False), "last": self.last_reply.get(m["id"])})
        cur = self.current()
        backends = [dict(b.status(), name=b.name, removable=b.kind == "openai",
                         restartable=type(b).restart is not Backend.restart) for b in self.backends]
        return {"models": models, "backends": backends,
                "current": cur["id"] if cur else None, "current_alias": self.settings["current_alias"],
                "recent": [dict(r, name=self.settings["names"].get(r["model"], r["model"])) for r in self.recent],
                "idle_min": self.settings["idle_min"], "free_bytes": available_bytes(), "ram_bytes": self.ram,
                "endpoint": "http://127.0.0.1:%d/v1" % LISTEN_PORT, "connections": len(self.conns)}

    async def control(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            method, path, hdrs = parse_head(head)
            length = int(hdrs.get("content-length", 0) or 0)
            # authenticate on the head alone; only then read a small body, with a deadline
            if not secrets.compare_digest(hdrs.get("x-token", "").encode(), self.token.encode()):
                code, out = 403, {"error": "bad token"}
            elif not 0 <= length <= MAX_CONTROL_BODY:
                code, out = 413, {"error": "body too large"}
            else:
                body = await asyncio.wait_for(reader.readexactly(length), 10)
                code, out = await self.control_route(method, path, json.loads(body or b"{}"))
        except Exception as e:  # malformed request; nothing to keep alive for
            code, out = 400, {"error": str(e)}
        await send_json(writer, code, out)

    async def control_route(self, method, path, req):
        await self.refresh()
        if (method, path) == ("GET", "/status"):
            return 200, self.status()
        if method != "POST":
            return 404, {"error": "not found"}
        if path in ("/load", "/unload"):
            m = self.find(req.get("model"))
            if not m:
                return 404, {"error": "no such model"}
            b = self.backend(m)
            if path == "/unload":
                await b.unload(m, "asked from the menu")
                return 200, self.status()
            async with self.route_lock:
                err = await self.make_room(m) or await b.load(m)
            self.touch(m["id"])
            return (500, {"error": err}) if err else (200, self.status())
        if path == "/backends/add":
            err = await self.add_backend(req)
            return (400, {"error": err}) if err else (200, self.status())
        if path == "/backends/remove":
            err = self.remove_backend(req.get("name"))
            return (400, {"error": err}) if err else (200, self.status())
        if path == "/restart":
            b = next((b for b in self.backends if b.name == req.get("backend")), None)
            if not b:
                return 404, {"error": "no such back-end"}
            err = await b.restart()
            return (500, {"error": err}) if err else (200, self.status())
        if path == "/settings":
            if "idle_min" in req:
                self.settings["idle_min"] = max(1, min(24 * 60, int(req["idle_min"])))
            if "current" in req:
                m = self.find(req["current"])
                if not m:
                    return 404, {"error": "no such model"}
                self.settings["current"] = m["id"]
                log("current model:", m["id"])
            pin = req.get("pin")
            m = self.find(pin.get("model")) if isinstance(pin, dict) else None
            if m:
                pinned = [p for p in self.settings["pinned"] if p != m["id"]]
                self.settings["pinned"] = pinned + [m["id"]] if pin.get("on") else pinned
                self.touch(m["id"])
            self.save()
            return 200, self.status()
        return 404, {"error": "not found"}

    async def main(self):
        # a blocked-signal mask is inherited by every child: if whatever started us blocked SIGTERM,
        # ds4-server would ignore stop requests until the 30 s kill
        signal.pthread_sigmask(signal.SIG_SETMASK, [])
        self.token = secrets.token_hex(16)
        write_private(self.dir_fd, "token", self.token.encode())
        self.save()
        await self.refresh()
        public = await asyncio.start_server(self.client, "127.0.0.1", LISTEN_PORT, limit=1 << 20)
        ctl = await asyncio.start_server(self.control, "127.0.0.1", CONTROL_PORT)
        log("listening on 127.0.0.1:%d (control :%d); back-ends %s; %d models: %s" % (
            LISTEN_PORT, CONTROL_PORT, ", ".join(b.name for b in self.backends), len(self.models()),
            ", ".join(m["id"] for m in self.models())))
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        for s in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(s, done.set)
        wd = asyncio.ensure_future(self.watchdog())
        await done.wait()
        wd.cancel()
        public.close()
        ctl.close()
        await self.shutdown()  # servers shuriken started itself (ds4); oMLX etc. keep running


if __name__ == "__main__":
    async def run():
        # built inside the loop: on Python 3.9 asyncio locks bind to the loop that exists when made
        await Hub().main()

    asyncio.run(run())
