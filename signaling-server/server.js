// Tiny WebRTC signaling server.
// Brokers the offer / answer / ICE handshake between a "host" (the Windows PC
// running the Python agent) and a "viewer" (a browser tab). Stateless beyond a
// small in-memory map of rooms; relay only, never inspects SDP.
//
//   npm install
//   node server.js            (listens on $PORT or 8080)
//
// The WebSocket server is attached to a plain HTTP server so hosts like Render
// and Railway get a 200 on their health-check probe (a bare WS server only
// answers Upgrade requests and would be marked unhealthy and cycled).

const http = require("http");
const fs = require("fs");
const path = require("path");
const { WebSocketServer } = require("ws");

const PORT = process.env.PORT || 8080;

// The viewer is a sibling folder in the repo; serving it here means one URL
// does everything (open it in a browser; it also satisfies the health check).
const VIEWER_DIR = path.join(__dirname, "..", "viewer");
const VIEWER = path.join(VIEWER_DIR, "index.html");
// The Wisp launcher page (also embedded in the viewer's "Wisp" tab).
const WISP_PAGE = path.join(VIEWER_DIR, "wisp.html");

const httpServer = http.createServer((req, res) => {
  const p = (req.url || "/").split("?")[0];
  const file = /^\/wisp(\.html)?\/?$/i.test(p) ? WISP_PAGE : VIEWER;
  fs.readFile(file, (err, data) => {
    if (err) {
      res.writeHead(200, { "Content-Type": "text/plain" });
      res.end("signaling server ok");
      return;
    }
    // Never cache the viewer, so a fresh visit always gets the newest version
    // (otherwise the browser serves a stale copy and you miss recent changes).
    res.writeHead(200, {
      "Content-Type": "text/html",
      "Cache-Control": "no-cache, no-store, must-revalidate",
      "Pragma": "no-cache",
      "Expires": "0",
    });
    res.end(data);
  });
});

const wss = new WebSocketServer({ server: httpServer });

// room id -> { host: ws|null, viewer: ws|null }
const rooms = new Map();
// Directory: a stable code -> the host's current (changing) tunnel URL. Lets a
// viewer find the host by a memorable code even though the trycloudflare URL
// changes on every restart.
const directory = new Map();

// ---- Wisp agent relay ------------------------------------------------------
// The always-on wisp-agent on the PC keeps ONE idle socket here, registered
// under a code. Launchers ("watchers") join that code and their commands are
// relayed to the agent; the agent's replies/logs are relayed back. The server
// never authenticates anything itself: the agent challenges every watcher with
// an HMAC of a shared key it never sends, so this relay can't be used to drive
// the agent without the key.
const agents = new Map();     // code -> agent ws
const watchers = new Map();   // code -> Map(watcherId -> ws)
let nextWatcherId = 1;
function watchersOf(code) {
  if (!watchers.has(code)) watchers.set(code, new Map());
  return watchers.get(code);
}

function send(ws, obj) {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj));
}

wss.on("connection", (ws) => {
  ws.role = null;
  ws.room = null;

  ws.on("message", (data, isBinary) => {
    // Binary messages are video frames (WebSocket streaming mode) or other raw
    // payloads — relay them straight to the other peer without parsing.
    if (isBinary) {
      const room = rooms.get(ws.room);
      if (!room) return;
      const target = ws.role === "host" ? room.viewer : room.host;
      if (target && target.readyState === 1) target.send(data, { binary: true });
      return;
    }

    // Plain-text keepalive from the Wisp agent / launcher.
    if (data.length === 4 && data.toString() === "ping") { ws.send("pong"); return; }

    let msg;
    try {
      msg = JSON.parse(data);
    } catch {
      return;
    }

    // Directory: host publishes its current tunnel URL under a code.
    if (msg.type === "publish-url" && msg.code && msg.url) {
      directory.set(String(msg.code).toLowerCase(), { url: msg.url, lan: msg.lan || null, ts: Date.now() });
      console.log(`directory: ${msg.code} -> ${msg.url}`);
      return;
    }
    // Viewer looks up a code and gets the current URL(s) back.
    if (msg.type === "lookup" && msg.code) {
      const e = directory.get(String(msg.code).toLowerCase());
      const fresh = e && Date.now() - e.ts < 24 * 3600 * 1000;   // ignore stale entries
      send(ws, { type: "url", code: msg.code, url: fresh ? e.url : null, lan: fresh ? e.lan : null });
      return;
    }

    // ---- Wisp agent relay ----
    if (msg.type === "agent-register" && msg.code) {
      const code = String(msg.code).toLowerCase();
      const old = agents.get(code);
      if (old && old !== ws) { send(old, { type: "replaced" }); try { old.close(); } catch {} }
      ws.agentCode = code;
      agents.set(code, ws);
      console.log(`agent online: ${code}`);
      // Tell it about launchers that were already waiting.
      for (const [id] of watchersOf(code)) send(ws, { type: "watcher-joined", id });
      for (const [, w] of watchersOf(code)) send(w, { type: "agent-online" });
      return;
    }
    if (msg.type === "agent-watch" && msg.code) {
      const code = String(msg.code).toLowerCase();
      if (ws.watchCode && ws.watchCode !== code) watchersOf(ws.watchCode).delete(ws.watchId);
      ws.watchCode = code;
      ws.watchId = ws.watchId || nextWatcherId++;
      watchersOf(code).set(ws.watchId, ws);
      const agent = agents.get(code);
      if (agent) { send(ws, { type: "agent-online" }); send(agent, { type: "watcher-joined", id: ws.watchId }); }
      else send(ws, { type: "agent-offline" });
      return;
    }
    if (msg.type === "agent-cmd" && ws.watchCode) {
      const agent = agents.get(ws.watchCode);
      if (!agent) { send(ws, { type: "agent-offline" }); return; }
      // "from" is set here, never trusted from the client.
      send(agent, { type: "cmd", from: ws.watchId, cmd: msg.cmd, args: msg.args || null, mac: msg.mac || null });
      return;
    }
    if (msg.type === "agent-out" && ws.agentCode && agents.get(ws.agentCode) === ws) {
      const ws_ = watchersOf(ws.agentCode);
      const ids = msg.to === "all" ? [...ws_.keys()] : [].concat(msg.to || []);
      for (const id of ids) send(ws_.get(id), msg.msg);
      return;
    }
    if (msg.type === "ping") { send(ws, { type: "pong" }); return; }

    // First message must register the peer's role + room.
    if (msg.type === "register") {
      const id = msg.room || "default";
      ws.room = id;
      ws.role = msg.role === "host" ? "host" : "viewer";

      const room = rooms.get(id) || { host: null, viewer: null };
      // Kick a stale peer of the same role if one is lingering.
      if (room[ws.role] && room[ws.role] !== ws) {
        send(room[ws.role], { type: "replaced" });
        try { room[ws.role].close(); } catch {}
      }
      room[ws.role] = ws;
      rooms.set(id, room);
      console.log(`[${id}] ${ws.role} registered`);

      // Let the host know a viewer is waiting so it can create the offer.
      if (ws.role === "viewer" && room.host) send(room.host, { type: "viewer-joined" });
      if (ws.role === "host" && room.viewer) send(room.viewer, { type: "host-ready" });
      return;
    }

    // Everything else (offer / answer / ice) is relayed to the other peer.
    const room = rooms.get(ws.room);
    if (!room) return;
    const target = ws.role === "host" ? room.viewer : room.host;
    send(target, msg);
  });

  ws.on("close", () => {
    if (ws.agentCode && agents.get(ws.agentCode) === ws) {
      agents.delete(ws.agentCode);
      console.log(`agent offline: ${ws.agentCode}`);
      for (const [, w] of watchersOf(ws.agentCode)) send(w, { type: "agent-offline" });
    }
    if (ws.watchCode) {
      watchersOf(ws.watchCode).delete(ws.watchId);
      send(agents.get(ws.watchCode), { type: "watcher-left", id: ws.watchId });
    }
    const room = rooms.get(ws.room);
    if (!room) return;
    if (room[ws.role] === ws) room[ws.role] = null;
    const other = ws.role === "host" ? room.viewer : room.host;
    send(other, { type: "peer-left" });
    if (!room.host && !room.viewer) rooms.delete(ws.room);
    console.log(`[${ws.room}] ${ws.role} disconnected`);
  });
});

httpServer.listen(PORT, () => {
  console.log(`Signaling server listening on :${PORT} (HTTP health + WS)`);
});
