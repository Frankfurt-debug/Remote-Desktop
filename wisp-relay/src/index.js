// Wisp relay: a Cloudflare Worker + one Durable Object per PC code.
//
// The always-on agent (wisp-agent/agent.py) keeps one WebSocket here; launchers
// (viewer/wisp.html) connect too, and messages are relayed between them. Same
// message format as the Render signaling server's agent relay:
//   agent  -> {type:"agent-register", code}     launcher -> {type:"agent-watch", code}
//   launcher -> {type:"agent-cmd", cmd, args, mac}  => agent gets {type:"cmd", from, ...}
//   agent  -> {type:"agent-out", to, msg}        => launcher(s) get msg
//   relay  -> watcher-joined / watcher-left / agent-online / agent-offline
//
// Uses the WebSocket Hibernation API: while nobody sends anything the object is
// evicted from memory and the sockets stay open for free. Keepalive "ping"
// text frames are answered by Cloudflare's edge ("pong") WITHOUT waking it.
//
// The relay authenticates nothing itself: the agent challenges every launcher
// with an HMAC of a key it never sends.

import { DurableObject } from "cloudflare:workers";
import launcherHtml from "../../viewer/wisp.html";

const CODE_RE = /^[a-z0-9][a-z0-9._-]{0,63}$/;
const MAX_MSG = 256 * 1024;

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.headers.get("Upgrade") === "websocket") {
      const code = (url.searchParams.get("code") || "").toLowerCase();
      if (!CODE_RE.test(code)) return new Response("missing or bad ?code=", { status: 400 });
      return env.RELAY.get(env.RELAY.idFromName(code)).fetch(req);
    }
    if (url.pathname === "/" || /^\/wisp(\.html)?\/?$/.test(url.pathname)) {
      // Served from here, the launcher's default server is this relay.
      const html = launcherHtml.replace('const RELAY_URL = "";',
        `const RELAY_URL = "${url.protocol === "https:" ? "wss" : "ws"}://${url.host}";`);
      return new Response(html, { headers: { "Content-Type": "text/html; charset=utf-8",
                                             "Cache-Control": "no-cache" } });
    }
    if (url.pathname === "/health") return new Response("ok");
    return new Response("not found", { status: 404 });
  },
};

export class Relay extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    // Answered at the edge without waking (or billing) this object.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  async fetch(req) {
    const pair = new WebSocketPair();
    this.ctx.acceptWebSocket(pair[1]);
    pair[1].serializeAttachment({ role: null });
    return new Response(null, { status: 101, webSocket: pair[0] });
  }

  // ---- helpers (state lives in socket attachments, so it survives hibernation)
  role(ws) { return (ws.deserializeAttachment() || {}).role; }
  agent(except) {
    return this.ctx.getWebSockets().find((w) => w !== except && this.role(w) === "agent") || null;
  }
  watchers(except) {
    return this.ctx.getWebSockets().filter((w) => w !== except && this.role(w) === "watcher");
  }
  send(ws, obj) { try { ws && ws.send(JSON.stringify(obj)); } catch {} }

  async webSocketMessage(ws, data) {
    if (typeof data !== "string" || data.length > MAX_MSG) return;
    if (data === "ping") { ws.send("pong"); return; }
    let msg;
    try { msg = JSON.parse(data); } catch { return; }
    const me = ws.deserializeAttachment() || {};

    switch (msg.type) {
      case "agent-register": {
        const old = this.agent(ws);
        if (old) { this.send(old, { type: "replaced" }); try { old.close(4000, "replaced"); } catch {} }
        ws.serializeAttachment({ role: "agent" });
        for (const w of this.watchers()) {
          this.send(ws, { type: "watcher-joined", id: w.deserializeAttachment().id });
          this.send(w, { type: "agent-online" });
        }
        return;
      }
      case "agent-watch": {
        const id = me.id || crypto.getRandomValues(new Uint32Array(1))[0] & 0x7fffffff;
        ws.serializeAttachment({ role: "watcher", id });
        const agent = this.agent();
        if (agent) { this.send(ws, { type: "agent-online" }); this.send(agent, { type: "watcher-joined", id }); }
        else this.send(ws, { type: "agent-offline" });
        return;
      }
      case "agent-cmd": {
        if (me.role !== "watcher") return;
        const agent = this.agent();
        if (!agent) { this.send(ws, { type: "agent-offline" }); return; }
        // "from" is set here, never trusted from the launcher.
        this.send(agent, { type: "cmd", from: me.id, cmd: msg.cmd, args: msg.args || null, mac: msg.mac || null });
        return;
      }
      case "agent-out": {
        if (me.role !== "agent") return;
        const ids = msg.to === "all" ? null : new Set([].concat(msg.to || []));
        const out = JSON.stringify(msg.msg);
        for (const w of this.watchers()) {
          if (!ids || ids.has(w.deserializeAttachment().id)) { try { w.send(out); } catch {} }
        }
        return;
      }
      case "ping":
        this.send(ws, { type: "pong" });
        return;
    }
  }

  async webSocketClose(ws, code) {
    this.gone(ws);
    try { ws.close(code === 1005 ? 1000 : code, "bye"); } catch {}
  }
  async webSocketError(ws) { this.gone(ws); }

  gone(ws) {
    const me = ws.deserializeAttachment() || {};
    ws.serializeAttachment({ role: null });          // so lookups skip it from now on
    if (me.role === "agent") {
      if (!this.agent(ws)) for (const w of this.watchers(ws)) this.send(w, { type: "agent-offline" });
    } else if (me.role === "watcher") {
      this.send(this.agent(ws), { type: "watcher-left", id: me.id });
    }
  }
}
