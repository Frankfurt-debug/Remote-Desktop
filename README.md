# Browser Remote Desktop

Stream a Windows PC's screen to a browser tab on another network with full
keyboard/mouse control, including Pointer Lock for gaming. Parsec-lite.

```
remote-desktop/
├─ signaling-server/   Node.js WebSocket broker (offer/answer relay)
├─ host-agent/         Python agent: screen capture + input injection + WebRTC
└─ viewer/             Single-file browser viewer (WebRTC video + input)
```

## How it works

```
 Browser viewer  <──WebSocket──>  Signaling server  <──WebSocket──>  Host agent
        │                                                                 │
        └──────────────── WebRTC (video + data channel) ─────────────────┘
                              (peer-to-peer once connected)
```

The signaling server only brokers the handshake. Once the WebRTC connection is
up, video (host → browser) and input (browser → host) flow peer-to-peer.

## 1. Signaling server

Deploy on a VPS or free host (Render/Railway/Fly). It needs a public, ideally
`wss://` (TLS) URL — browsers block `ws://` from an `https://` page.

```bash
cd signaling-server
npm install
node server.js          # listens on $PORT or 8080
```

## 2. Host agent (the Windows PC you want to control)

Requires **Python 3.10+** (not currently installed on this machine — grab it
from python.org and tick "Add to PATH").

```bash
cd host-agent
pip install -r requirements.txt
set SIGNALING_URL=wss://your-server.example.com
set ROOM=default
python host.py
```

Other env vars: `MONITOR` (mss monitor index, default 1), `FPS` (default 30),
and `TURN_URL` / `TURN_USER` / `TURN_PASS` (see NAT note below).

## 3. Browser viewer

Open `viewer/index.html` — host it anywhere static (the signaling server can
serve it too, GitHub Pages, etc.). Enter the signaling URL + room and click
**Connect**, or pass them in the URL:

```
index.html?server=wss://your-server.example.com&room=default&autoconnect=1
```

Click the video to capture the mouse (Pointer Lock); press **Esc** to release.

## Networking / NAT

ICE is **non-trickle**: both sides gather all candidates and embed them in the
SDP, so only offer/answer cross the signaling server.

Google STUN is configured by default and works for most home networks. If both
peers are behind **symmetric NAT** (some mobile/carrier networks), STUN fails
and you need a **TURN** relay:

* Host: set `TURN_URL` / `TURN_USER` / `TURN_PASS`.
* Viewer: add the matching entry to the `ICE` array in `index.html`.

A free option for testing is a self-hosted [coturn](https://github.com/coturn/coturn).

## Caveats

* **Windows display scaling:** input maps via normalised coordinates, so it's
  resolution-independent, but if absolute clicks land slightly off, set the
  display to 100% scaling.
* **Anti-cheat:** injected input (`SendInput`) may be flagged by kernel-level
  anti-cheat in some online games. Fine for single-player and the desktop.
* **Security:** there is no authentication. Anyone who knows the signaling URL
  and room name can connect. Use a hard-to-guess room name and put the signaling
  server behind TLS at minimum; add real auth before exposing this broadly.

## Wisp proxy for Eaglercraft (on-demand)

`wisp-agent/` lets you start a [Wisp](https://github.com/MercuryWorkshop/wisp-protocol)
proxy on this PC from anywhere, so an Eaglercraft client can sign in with a
Microsoft account and join Java servers through your home connection.

```
 Launcher (relay URL, viewer "Wisp" tab)  ──►  Cloudflare relay (Worker +  ◄── agent.py (always on, idle)
                                               hibernating Durable Object)        │ on Start
                                                         node wisp-server.mjs ◄──┤
                     Eaglercraft ──wss://xxxx.trycloudflare.com/──► cloudflared ◄──┘
```

* **Idle cost:** `agent.py` runs windowless at below-normal priority and only
  holds one WebSocket to the relay (~25–30 MB RAM, ~0% CPU), sending a 4-byte
  "ping" every 45 s. Nothing else runs until you press **Start**.
* **Relay (`wisp-relay/`):** a Cloudflare Worker on the free plan. It never
  sleeps, so the launcher answers instantly (no 50 s Render wake-up). While
  nothing happens its Durable Object hibernates: the sockets stay open for free,
  and the pings are answered at Cloudflare's edge without waking it. That frees
  the Render server to sleep. (The agent still works with the Render server as
  the relay, but then Render never sleeps.)
* **Start** spawns the Wisp server (Node) and a Cloudflare quick tunnel, then
  shows the `wss://…trycloudflare.com/` address in the launcher. **Stop** (or
  auto-stop after N idle minutes, default 30) kills both.
* **Launcher:** the viewer's **Wisp** tab / 🌐 toolbar button, or the standalone
  page `viewer/wisp.html` (served at `/wisp`). Start / stop / restart, copy the
  address, live player/stream counters, uptime, auto-stop setting, and live logs
  with filters, save and clear.

### Setup (once, on the PC)

1. Needs Node.js, Python and cloudflared (all already used by the remote desktop).
2. Double-click `wisp-agent\install-autostart.bat`. It runs `npm install`, adds
   a hidden Startup shortcut, starts the agent and prints your **code** and **key**.
3. Make a free Cloudflare account, then double-click `wisp-relay\deploy.bat`.
   It logs in to Cloudflare (browser, first time only), deploys the relay,
   points the agent at it and restarts the agent.
4. Open the relay's address (`https://wisp-relay.<you>.workers.dev`): that page
   is the launcher. Enter the code + key once (remembered), **Connect**, **Start**.
   For the viewer's Wisp tab, put the relay address in `RELAY_URL` at the top of
   `viewer/wisp.html`.
5. Paste the Wisp address into your Eaglercraft client's Wisp server setting.

Other scripts: `stop-agent.bat`, `restart-agent.bat` (after editing
`config.json`), `run-agent-console.bat` (with a window, for testing),
`uninstall-autostart.bat`.

### config.json (created on first run)

| key | default | |
|---|---|---|
| `code` | `frankfurt-pc` | what the launcher looks the PC up by |
| `key` | random | shared secret; the launcher proves it with an HMAC, it's never sent |
| `signaling_url` | Render server | the relay; `deploy.bat` sets it to your Cloudflare Worker |
| `allowed_ports` | `25565-25575,443` | destination ports (443 is for the Microsoft login); `*` = any |
| `secret_path` | empty | e.g. `x7k2` → address becomes `wss://…/x7k2/`; others are refused |
| `idle_stop_minutes` | `30` | 0 = never |
| `start_on_boot` | `false` | start the proxy immediately instead of on demand |
| `tunnel` | `true` | `false` = local only (`ws://localhost:6001/`) |

### Security

* Without the key nobody can start it; 8 wrong keys in a minute locks out for a minute.
* The proxy never connects to your home network or the PC itself (private and
  loopback IPs blocked), only to the allowed ports.
* While it runs, anyone who has the tunnel address can use it — the address is
  random and new each start; set `secret_path` for an extra layer.
* The relay only forwards messages and checks nothing; the agent checks the key.
  Anyone could open sockets on your relay and use some of the free quota, but
  they can't control the PC.
