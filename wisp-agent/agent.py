"""
Wisp agent - a tiny always-on background process that starts a Wisp proxy
(for Eaglercraft -> Java servers with a Microsoft account) only when you ask.

While idle it does nothing but hold ONE quiet WebSocket to your signaling
server (the same Render server the remote desktop uses), so it costs ~0% CPU
and ~15 MB RAM. When a launcher (viewer/wisp.html, or the "Wisp" tab in the
viewer) presses Start, it spawns:

  node wisp-server.mjs          the Wisp proxy, on 127.0.0.1:WISP_PORT
  cloudflared tunnel --url ...  a public wss://xxxx.trycloudflare.com address

and reports the address, live logs and client counts back to the launcher.
Stop (or the idle timer) kills both, back to ~0%.

Security: the launcher must prove it knows KEY (an HMAC of a one-time
challenge); the key itself never goes over the network. The Wisp proxy only
allows Minecraft (25565-25575) and HTTPS (443) ports, and never your home
network or this PC.

  pythonw agent.py          (no window; install-autostart.bat does this at logon)
  python  agent.py          (with a console, for testing)

Settings live in config.json next to this file (created on first run).
"""

import asyncio
import collections
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

import websockets

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
LOG_PATH = os.path.join(HERE, "agent.log")
VERSION = "1.0"

DEFAULT_CONFIG = {
    # The launcher finds this PC by this code (like the remote-desktop room code).
    "code": "frankfurt-pc",
    # Shared secret: type it into the launcher once. Generated on first run.
    "key": "",
    # Where the agent waits for the launcher. Best: your Cloudflare relay
    # (wisp-relay/deploy.bat sets this), e.g. "wss://wisp-relay.you.workers.dev".
    # The Render server works too, but then it never gets to sleep.
    "signaling_url": "wss://remote-desktop-signaling.onrender.com",
    "wisp_port": 6001,
    # Destination ports the proxy allows. "*" = any (not recommended).
    "allowed_ports": "25565-25575,443",
    # Optional secret URL path, e.g. "x7k2" -> wss://xxxx.trycloudflare.com/x7k2/
    "secret_path": "",
    # Stop the proxy after this many minutes with nobody connected (0 = never).
    "idle_stop_minutes": 30,
    # Start the proxy as soon as the agent starts (normally off: start on demand).
    "start_on_boot": False,
    "tunnel": True,
    "cloudflared": r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    "node": "node",
    "tunnel_metrics_port": 20481,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    changed = not os.path.exists(CONFIG_PATH)
    if not cfg.get("key"):
        cfg["key"] = secrets.token_urlsafe(12)
        changed = True
    if changed:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    return cfg


CFG = load_config()
WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if WIN else 0          # CREATE_NO_WINDOW: no console pops up


def lower_priority():
    """Idle priority while idle: we never compete with games."""
    if not WIN:
        try:
            os.nice(10)
        except Exception:
            pass
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000)   # BELOW_NORMAL
    except Exception:
        pass


# ----------------------------------------------------------------------------
# Log ring buffer (also mirrored to agent.log, trimmed so it never grows big)
# ----------------------------------------------------------------------------
LOG = collections.deque(maxlen=600)
_log_listeners = []          # callables(line_dict)
_logfile_lines = 0


def log(text, src="agent", level="info"):
    global _logfile_lines
    entry = {"t": time.time(), "src": src, "lvl": level, "msg": str(text).rstrip()}
    LOG.append(entry)
    line = time.strftime("%H:%M:%S") + f" [{src}] {entry['msg']}"
    if sys.stdout and not sys.executable.lower().endswith("pythonw.exe"):
        try:
            print(line, flush=True)
        except Exception:
            pass
    try:
        if _logfile_lines > 5000:                 # keep agent.log small
            os.replace(LOG_PATH, LOG_PATH + ".old")
            _logfile_lines = 0
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        _logfile_lines += 1
    except Exception:
        pass
    for fn in list(_log_listeners):
        try:
            fn(entry)
        except Exception:
            pass


# ----------------------------------------------------------------------------
# The proxy: wisp-server.mjs + cloudflared, only while started
# ----------------------------------------------------------------------------
class Proxy:
    def __init__(self, loop, on_change):
        self.loop = loop
        self.on_change = on_change        # called (no args) whenever state changes
        self.state = "stopped"            # stopped | starting | running | stopping | error
        self.error = None
        self.wisp = None
        self.tunnel = None
        self.url = None
        self.local_url = None
        self.started_at = None
        self.stats = {"clients": 0, "streams": 0, "total": 0}
        self.idle_since = None
        self._lock = asyncio.Lock()
        self._watch_task = None

    def info(self):
        return {
            "state": self.state, "error": self.error, "url": self.url,
            "local_url": self.local_url, "started_at": self.started_at,
            "stats": self.stats, "idle_stop_minutes": CFG["idle_stop_minutes"],
            "idle_since": self.idle_since, "allowed_ports": CFG["allowed_ports"],
            "tunnel": CFG["tunnel"], "version": VERSION,
        }

    def _set(self, state, error=None):
        self.state, self.error = state, error
        self.on_change()

    def _pump(self, proc, src, ready_evt=None):
        """Read a child's output on a thread and feed it to the log."""
        def run():
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                self.loop.call_soon_threadsafe(self._on_line, src, line, ready_evt)
        threading.Thread(target=run, daemon=True).start()

    def _on_line(self, src, line, ready_evt):
        if src == "wisp" and line.startswith("STAT "):
            try:
                self.stats = json.loads(line[5:])
            except Exception:
                return
            self.idle_since = None if self.stats.get("clients") else (self.idle_since or time.time())
            self.on_change()
            return
        if src == "wisp" and line.startswith("READY") and ready_evt:
            ready_evt.set()
        if src == "tunnel":
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and "api.trycloudflare.com" not in m.group(0) and not self.url:
                self.url = "wss://" + m.group(0)[8:] + "/" + (CFG["secret_path"].strip("/") + "/" if CFG["secret_path"] else "")
                if ready_evt:
                    ready_evt.set()
            # cloudflared is chatty; keep only the useful lines
            if not re.search(r"ERR|WRN|trycloudflare|Registered tunnel|429|1015", line):
                return
        tag = re.search(r"\] (debug|info|log|warn|error):", line)    # wisp-js's own level
        if tag:
            lvl = {"warn": "warn", "error": "error"}.get(tag.group(1), "info")
        else:
            lvl = "error" if re.search(r"\bERR\b|FATAL|\berror\b", line) else \
                  "warn" if re.search(r"\bWRN\b|\bwarn", line, re.I) else "info"
        log(line, src, lvl)

    def _spawn(self, args, env=None):
        return subprocess.Popen(
            args, cwd=HERE, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=NO_WINDOW)

    async def start(self):
        async with self._lock:
            if self.state in ("running", "starting"):
                return
            self._set("starting")
            self.url = None
            self.stats = {"clients": 0, "streams": 0, "total": 0}
            try:
                await self._start_wisp()
                if CFG["tunnel"]:
                    await self._start_tunnel()
            except Exception as e:
                log(f"start failed: {e}", level="error")
                await self._kill_all()
                self._set("error", str(e))
                return
            self.started_at = time.time()
            self.idle_since = time.time()
            log(f"proxy RUNNING - Wisp URL: {self.url or self.local_url}")
            self._set("running")
            self._watch_task = asyncio.ensure_future(self._watch())

    async def _start_wisp(self):
        node = shutil.which(CFG["node"]) or CFG["node"]
        if not os.path.isdir(os.path.join(HERE, "node_modules", "@mercuryworkshop")):
            raise RuntimeError("wisp-js isn't installed - run install-autostart.bat (or 'npm install' in wisp-agent)")
        env = dict(os.environ, WISP_PORT=str(CFG["wisp_port"]), WISP_PORTS=str(CFG["allowed_ports"]),
                   WISP_SECRET=CFG["secret_path"] or "")
        log(f"starting Wisp server on 127.0.0.1:{CFG['wisp_port']} ...")
        ready = asyncio.Event()
        try:
            self.wisp = self._spawn([node, "wisp-server.mjs"], env)
        except FileNotFoundError:
            raise RuntimeError(f"Node.js not found ({CFG['node']}) - install it from nodejs.org")
        self._pump(self.wisp, "wisp", ready)
        try:
            await asyncio.wait_for(ready.wait(), 15)
        except asyncio.TimeoutError:
            raise RuntimeError("Wisp server didn't start (see log)")
        self.local_url = f"ws://localhost:{CFG['wisp_port']}/" + \
            (CFG["secret_path"].strip("/") + "/" if CFG["secret_path"] else "")

    def _kill_stale_tunnel(self):
        """A cloudflared left behind by a crashed/killed agent still holds our
        metrics port. Find it via netstat (Windows) and end it."""
        if not WIN:
            return
        try:
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                                 timeout=10, creationflags=NO_WINDOW).stdout
        except Exception:
            return
        for line in out.splitlines():
            parts = line.split()
            if (len(parts) >= 5 and parts[1].endswith(f":{CFG['tunnel_metrics_port']}")
                    and parts[3].upper() == "LISTENING"):
                log(f"ending a leftover cloudflared (pid {parts[4]})", level="warn")
                subprocess.run(["taskkill", "/F", "/PID", parts[4]], capture_output=True,
                               creationflags=NO_WINDOW)

    async def _start_tunnel(self):
        await self.loop.run_in_executor(None, self._kill_stale_tunnel)
        exe = CFG["cloudflared"]
        if not os.path.exists(exe):
            exe = shutil.which("cloudflared") or exe
        log("starting Cloudflare tunnel ...")
        ready = asyncio.Event()
        try:
            self.tunnel = self._spawn([exe, "tunnel", "--no-autoupdate",
                                       "--metrics", f"127.0.0.1:{CFG['tunnel_metrics_port']}",
                                       "--url", f"http://localhost:{CFG['wisp_port']}"])
        except FileNotFoundError:
            raise RuntimeError(f"cloudflared not found at {CFG['cloudflared']}")
        self._pump(self.tunnel, "tunnel", ready)
        try:
            await asyncio.wait_for(ready.wait(), 45)
        except asyncio.TimeoutError:
            raise RuntimeError("Cloudflare didn't hand out a tunnel URL in 45 s (offline or rate-limited?)")
        # The URL appears before the edge connection is ready; wait for it so the
        # first client doesn't hit a 1033/530 error.
        for _ in range(20):
            if await self.loop.run_in_executor(None, self._tunnel_ready):
                break
            await asyncio.sleep(1)

    def _tunnel_ready(self):
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{CFG['tunnel_metrics_port']}/ready", timeout=3) as r:
                return int(json.loads(r.read()).get("readyConnections", 0)) > 0
        except Exception:
            return False

    async def _watch(self):
        """Notice crashed children and the idle timeout. Wakes every 15 s only."""
        while self.state == "running":
            await asyncio.sleep(15)
            if self.state != "running":
                return
            if self.wisp and self.wisp.poll() is not None:
                log("Wisp server exited unexpectedly", level="error")
                await self._stop_locked("crashed", error="Wisp server exited")
                return
            if self.tunnel and self.tunnel.poll() is not None:
                log("Cloudflare tunnel exited - restarting it", level="warn")
                self.url = None
                try:
                    await self._start_tunnel()
                    self.on_change()
                except Exception as e:
                    log(f"tunnel restart failed: {e}", level="error")
            mins = CFG["idle_stop_minutes"]
            if mins and self.idle_since and time.time() - self.idle_since > mins * 60:
                log(f"nobody connected for {mins} min - stopping to save resources")
                await self._stop_locked("idle")
                return

    async def stop(self, why="requested"):
        async with self._lock:
            await self._stop_locked(why)

    async def _stop_locked(self, why, error=None):
        if self.state == "stopped":
            return
        self._set("stopping")
        await self._kill_all()
        self.url = self.local_url = self.started_at = self.idle_since = None
        self.stats = {"clients": 0, "streams": 0, "total": 0}
        log(f"proxy stopped ({why})")
        self._set("error" if error else "stopped", error)

    async def _kill_all(self):
        for name in ("tunnel", "wisp"):
            p = getattr(self, name)
            setattr(self, name, None)
            if not p or p.poll() is not None:
                continue
            try:
                p.stdin.close()            # wisp-server exits on stdin EOF
            except Exception:
                pass
            p.terminate()
            try:
                await asyncio.wait_for(self.loop.run_in_executor(None, p.wait), 5)
            except asyncio.TimeoutError:
                p.kill()


# ----------------------------------------------------------------------------
# Control channel: one idle WebSocket to the signaling server
# ----------------------------------------------------------------------------
class Agent:
    def __init__(self):
        self.loop = asyncio.get_event_loop()
        self.ws = None
        self.proxy = Proxy(self.loop, self.broadcast_state)
        self.challenges = {}       # watcher id -> nonce
        self.authed = set()        # watcher ids that proved the key
        self.fails = collections.deque(maxlen=20)
        self.last_rx = time.time()
        _log_listeners.append(self._on_log)

    # -- sending --
    def _out(self, to, msg):
        if self.ws is None:
            return
        data = json.dumps({"type": "agent-out", "to": to, "msg": msg})
        asyncio.ensure_future(self._safe_send(data))

    async def _safe_send(self, data):
        try:
            await self.ws.send(data)
        except Exception:
            pass

    def broadcast_state(self):
        if self.authed:
            self._out(sorted(self.authed), {"type": "state", **self.proxy.info()})

    def _on_log(self, entry):
        if self.authed:
            self._out(sorted(self.authed), {"type": "log", "entries": [entry]})

    # -- auth --
    def challenge(self, wid):
        nonce = secrets.token_hex(16)
        self.challenges[wid] = nonce
        self._out(wid, {"type": "challenge", "nonce": nonce, "version": VERSION})

    def check_auth(self, wid, mac):
        nonce = self.challenges.pop(wid, None)
        now = time.time()
        if sum(1 for t in self.fails if now - t < 60) >= 8:     # brute-force brake
            self._out(wid, {"type": "auth-fail", "reason": "too many wrong keys - wait a minute"})
            return
        good = nonce and mac and hmac.compare_digest(
            hmac.new(CFG["key"].encode(), nonce.encode(), hashlib.sha256).hexdigest(), str(mac))
        if not good:
            self.fails.append(now)
            log(f"launcher #{wid}: wrong key", level="warn")
            self._out(wid, {"type": "auth-fail", "reason": "wrong key"})
            self.challenge(wid)
            return
        self.authed.add(wid)
        log(f"launcher #{wid} connected")
        self._out(wid, {"type": "auth-ok"})
        self._out(wid, {"type": "state", **self.proxy.info()})
        self._out(wid, {"type": "log", "entries": list(LOG), "reset": True})

    # -- commands --
    async def handle(self, m):
        t = m.get("type")
        if t == "watcher-joined":
            self.challenge(m["id"])
        elif t == "watcher-left":
            self.authed.discard(m.get("id"))
            self.challenges.pop(m.get("id"), None)
        elif t == "cmd":
            wid, cmd = m.get("from"), m.get("cmd")
            if cmd == "auth":
                self.check_auth(wid, m.get("mac"))
                return
            if cmd == "hello":                   # launcher (re)asks for a challenge
                self.challenge(wid)
                return
            if wid not in self.authed:
                self._out(wid, {"type": "auth-fail", "reason": "not signed in"})
                return
            if cmd == "start":
                log(f"start requested by launcher #{wid}")
                asyncio.ensure_future(self.proxy.start())
            elif cmd == "stop":
                log(f"stop requested by launcher #{wid}")
                asyncio.ensure_future(self.proxy.stop())
            elif cmd == "restart":
                log(f"restart requested by launcher #{wid}")
                asyncio.ensure_future(self._restart())
            elif cmd == "clearlogs":
                LOG.clear()
                self._out(sorted(self.authed), {"type": "log", "entries": [], "reset": True})
            elif cmd == "set-idle":
                try:
                    CFG["idle_stop_minutes"] = max(0, int((m.get("args") or {}).get("minutes", 0)))
                    self._save_cfg()
                    log(f"auto-stop when idle: {CFG['idle_stop_minutes'] or 'never'} min")
                except Exception:
                    pass
                self.broadcast_state()
            elif cmd == "status":
                self._out(wid, {"type": "state", **self.proxy.info()})

    async def _restart(self):
        await self.proxy.stop("restart")
        await self.proxy.start()

    def _save_cfg(self):
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(CFG, f, indent=2)
        except Exception as e:
            log(f"couldn't save config: {e}", level="warn")

    async def _keepalive(self, ws):
        """A 4-byte "ping" text frame every 45 s. The Cloudflare relay answers it
        at the edge without waking its Durable Object (so idle costs nothing);
        the Render server answers it too. No answer for 2 min = dead socket."""
        while True:
            await asyncio.sleep(45)
            if time.time() - self.last_rx > 120:
                log("relay stopped answering - reconnecting", level="warn")
                await ws.close()
                return
            try:
                await ws.send("ping")
            except Exception:
                return

    def _relay_url(self):
        url = CFG["signaling_url"].rstrip("/")
        sep = "&" if "?" in url else "?"
        # The Cloudflare relay routes by ?code= (one Durable Object per PC code).
        return f"{url}{sep}code={urllib.parse.quote(CFG['code'].lower())}"

    async def run(self):
        delay = 5
        while True:
            ka = None
            try:
                # No protocol-level pings: Cloudflare would wake the Durable Object
                # for them. _keepalive sends edge-answered "ping" text instead.
                async with websockets.connect(self._relay_url(), open_timeout=90,
                                              ping_interval=None, max_size=2 ** 20) as ws:
                    self.ws = ws
                    self.last_rx = time.time()
                    await ws.send(json.dumps({"type": "agent-register", "code": CFG["code"]}))
                    log(f"online as '{CFG['code']}' via {CFG['signaling_url']}")
                    delay = 5
                    ka = asyncio.ensure_future(self._keepalive(ws))
                    async for raw in ws:
                        self.last_rx = time.time()
                        if raw == "pong":
                            continue
                        try:
                            m = json.loads(raw)
                        except Exception:
                            continue
                        if m.get("type") == "replaced":
                            log("another agent registered the same code - this one is now unreachable",
                                level="warn")
                        await self.handle(m)
            except Exception as e:
                log(f"signaling connection lost ({type(e).__name__}: {e}); retrying in {delay}s",
                    level="warn")
            finally:
                if ka:
                    ka.cancel()
                self.ws = None
                self.authed.clear()
                self.challenges.clear()
            await asyncio.sleep(delay)
            delay = min(120, delay * 2)


async def main():
    lower_priority()
    log(f"wisp agent {VERSION} starting (code '{CFG['code']}')")
    if not sys.executable.lower().endswith("pythonw.exe"):
        print(f"\n  Launcher code: {CFG['code']}\n  Launcher key:  {CFG['key']}\n"
              f"  (both are in {CONFIG_PATH})\n", flush=True)
    agent = Agent()
    if CFG.get("start_on_boot"):
        asyncio.ensure_future(agent.proxy.start())
    try:
        await agent.run()
    finally:
        await agent.proxy.stop("agent exiting")


if __name__ == "__main__":
    if "--set-relay" in sys.argv:     # used by wisp-relay/deploy.bat
        arg = sys.argv[sys.argv.index("--set-relay") + 1] if len(sys.argv) > sys.argv.index("--set-relay") + 1 else ""
        if os.path.isfile(arg):           # a wrangler deploy log: find the workers.dev URL in it
            with open(arg, encoding="utf-8", errors="replace") as f:
                m = re.search(r"https://[\w.-]+\.workers\.dev", f.read())
            arg = m.group(0) if m else ""
        arg = arg.strip().rstrip("/")
        if not re.match(r"^(https|wss)://[\w.-]+(:\d+)?$", arg):
            print("  Couldn't find the relay URL.")
            sys.exit(1)
        CFG["signaling_url"] = "wss://" + arg.split("://", 1)[1]
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(CFG, f, indent=2)
        print(f"  Agent now uses the relay: {CFG['signaling_url']}")
        sys.exit(0)
    if "--init" in sys.argv:          # just create config.json and show code + key
        print(f"  Launcher CODE: {CFG['code']}\n  Launcher KEY:  {CFG['key']}")
        sys.exit(0)
    # Only one agent per PC: a second copy would fight over the code.
    import socket
    _single = socket.socket()
    try:
        _single.bind(("127.0.0.1", 47613))
    except OSError:
        sys.exit(0)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
