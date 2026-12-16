// On-demand Wisp server for Eaglercraft (Java servers + Microsoft login).
// Started and stopped by agent.py - it only runs while you've pressed Start.
//
//   node wisp-server.mjs            (config comes from env vars set by agent.py)
//
// Prints normal log lines plus "STAT {json}" lines the agent parses for the
// launcher's live client / stream counters.

import http from "node:http";
import { server as wisp, logging } from "@mercuryworkshop/wisp-js/server";

const PORT = parseInt(process.env.WISP_PORT || "6001", 10);
const HOST = process.env.WISP_HOST || "127.0.0.1";
// Optional secret path: only wss://host/<secret>/ is accepted.
const SECRET = (process.env.WISP_SECRET || "").replace(/^\/+|\/+$/g, "");

// Destination ports clients may reach. Default: Minecraft Java (25565-25575)
// and HTTPS (443, needed for the Microsoft / Xbox login). "*" = any port.
function parsePorts(s) {
  s = (s || "").trim();
  if (!s || s === "*") return null;
  return s.split(",").map((p) => p.trim()).filter(Boolean).map((p) => {
    const [a, b] = p.split("-").map((n) => parseInt(n, 10));
    return b ? [a, b] : a;
  });
}
wisp.options.port_whitelist = parsePorts(process.env.WISP_PORTS ?? "25565-25575,443");
// Never let a remote client reach your home network or this PC itself.
wisp.options.allow_private_ips = false;
wisp.options.allow_loopback_ips = false;
wisp.options.allow_udp_streams = process.env.WISP_UDP === "1";
wisp.options.stream_limit_total = parseInt(process.env.WISP_STREAM_LIMIT || "64", 10);
logging.set_level(logging.INFO);

let clients = 0, streams = 0, total = 0;
const stat = () => console.log("STAT " + JSON.stringify({ clients, streams, total }));

// Track stream opens/closes from wisp-js's own log lines.
const origInfo = console.info;
console.info = (...a) => {
  const line = a.join(" ");
  if (line.includes("opening new")) streams++;
  else if (line.includes("closing stream")) streams = Math.max(0, streams - 1);
  origInfo(...a);
  if (line.includes("opening new") || line.includes("closing stream")) stat();
};

const server = http.createServer((req, res) => {
  res.writeHead(200, { "Content-Type": "text/plain" });
  res.end("wisp server ok");
});

server.on("upgrade", (req, socket, head) => {
  const p = (req.url || "/").split("?")[0];
  if (SECRET) {
    if (!p.startsWith("/" + SECRET + "/")) { socket.destroy(); return; }
    req.url = p.slice(SECRET.length + 1) || "/";
  }
  clients++; total++; stat();
  socket.once("close", () => { clients = Math.max(0, clients - 1); if (!clients) streams = 0; stat(); });
  wisp.routeRequest(req, socket, head);
});

server.on("error", (e) => { console.error("FATAL " + e.message); process.exit(2); });
server.listen(PORT, HOST, () => {
  console.log(`READY wisp listening on ${HOST}:${PORT}` +
              ` (ports: ${process.env.WISP_PORTS ?? "25565-25575,443"}${SECRET ? ", secret path on" : ""})`);
  stat();
});

// Exit when the agent goes away (stdin closes), so we never linger.
process.stdin.on("end", () => process.exit(0));
process.stdin.resume();
