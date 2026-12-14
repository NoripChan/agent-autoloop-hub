// Node's HTTP server and nothing more: each request becomes a web Request for the kernel, each answer goes back out.
import { createServer } from "node:http";
import { Readable } from "node:stream";
import { makeHandler } from "./server.ts";

export function serve(port: number, host = "127.0.0.1", { commit = "dev" }: { commit?: string } = {}) {
  const runtime = makeHandler(commit);
  const server = createServer(async (req, res) => {
    const gone = new AbortController();
    res.on("close", () => gone.abort());
    try {
      const body = !["GET", "HEAD"].includes(req.method!) && {
        body: Readable.toWeb(req) as ReadableStream,
        duplex: "half",
      };
      const headers = req.headers as HeadersInit;
      const request = new Request(`http://${req.headers.host}${req.url}`, {
        method: req.method,
        headers,
        signal: gone.signal,
        ...body,
      });
      const answer = await runtime.handle(request);
      // The rest of an unread body would be taken for the next request on this connection.
      if (!req.complete) res.setHeader("connection", "close");
      res.writeHead(answer.status, Object.fromEntries(answer.headers));
      if (!answer.body) return void res.end();
      Readable.fromWeb(answer.body as any)
        .on("error", () => res.destroy())
        .pipe(res);
    } catch (error) {
      console.error(error);
      if (res.headersSent) return void res.end();
      res.writeHead(500, { "content-type": "application/json" }).end(JSON.stringify({ error: "中台出错了" }));
    }
  });
  // Keep-alive: the worker and Caddy reuse pooled connections that sit idle
  // ~10s between a long-poll answer and the next POST; the 5s default
  // destroys those sockets, and a request landing mid-destroy is reset
  // instead of answered (ECONNRESET / "fetch failed" on the first hand-in
  // of each cycle). 60s covers the reuse gap plus a multi-second
  // event-loop stall; headersTimeout stays above it.
  server.keepAliveTimeout = 60_000;
  server.headersTimeout = 65_000;
  server.on("close", runtime.close);
  server.listen({ port, host, backlog: 2048 });
  return server;
}
