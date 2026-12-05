// Stateless CQL sidecar: POST /evaluate {libraries, main, patientBundle, parameters}
// -> {results: {expressionName: value}}. Binds to loopback by default; holds no credentials.
'use strict';
const http = require('node:http');
const { Worker } = require('node:worker_threads');
const path = require('node:path');

const HOST = process.env.CQL_HOST || '127.0.0.1';
const PORT = Number(process.env.CQL_PORT || 8090);
const TIMEOUT_MS = Number(process.env.CQL_TIMEOUT_MS || 10000);
const MAX_BODY = 5 * 1024 * 1024;

function evaluate(input) {
  return new Promise((resolve) => {
    const w = new Worker(path.join(__dirname, 'evaluate.js'), {
      workerData: input, resourceLimits: { maxOldGenerationSizeMb: 128 },
    });
    // A runaway library is a property of the payer's logic, not of this service: report it as 422 (not
    // retryable) so the caller falls back instead of retrying the same library forever.
    const timer = setTimeout(() => { w.terminate(); resolve({ ok: false, error: `evaluation exceeded ${TIMEOUT_MS} ms` }); }, TIMEOUT_MS);
    w.once('message', (m) => { clearTimeout(timer); w.terminate(); resolve(m); });
    w.once('error', (e) => { clearTimeout(timer); resolve({ ok: false, error: String(e.message || e) }); });
  });
}

function send(res, status, body) {
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(JSON.stringify(body));
}

const server = http.createServer((req, res) => {
  if (req.method === 'GET' && req.url === '/healthz') return send(res, 200, { status: 'ok' });
  if (req.method !== 'POST' || req.url !== '/evaluate') return send(res, 404, { error: 'not found' });
  let size = 0; const chunks = [];
  req.on('data', (c) => {
    size += c.length;
    if (size > MAX_BODY) { send(res, 413, { error: 'body too large' }); req.destroy(); return; }
    chunks.push(c);
  });
  req.on('end', async () => {
    if (res.writableEnded) return;
    let input;
    try { input = JSON.parse(Buffer.concat(chunks).toString('utf8')); } catch { return send(res, 400, { error: 'invalid json' }); }
    if (!Array.isArray(input.libraries) || !input.main || !input.patientBundle) {
      return send(res, 400, { error: 'libraries[], main and patientBundle are required' });
    }
    const r = await evaluate(input);
    if (r.ok) return send(res, 200, { results: r.results });
    return send(res, r.status || 422, { error: r.error });
  });
});

server.listen(PORT, HOST, () => console.log(`cql-sidecar listening on ${HOST}:${PORT}`));
