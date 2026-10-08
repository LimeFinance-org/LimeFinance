"use strict";

const { readFile } = require("node:fs/promises");
const path = require("node:path");

const websiteRoot = path.resolve(__dirname, "../..");
const publicFiles = new Map([
  ["/", ["index.html", "text/html"]],
  ["/index.html", ["index.html", "text/html"]],
  ["/app.js", ["app.js", "text/javascript"]],
  ["/styles.css", ["styles.css", "text/css"]],
  ["/Lime.png", ["Lime.png", "image/png"]],
  ["/data", ["data/index.html", "text/html"]],
  ["/data/", ["data/index.html", "text/html"]],
  ["/data/index.html", ["data/index.html", "text/html"]],
  ["/data/app.js", ["data/app.js", "text/javascript"]],
  ["/data/account.js", ["data/account.js", "text/javascript"]],
  ["/data/account.css", ["data/account.css", "text/css"]],
  ["/data/styles.css", ["data/styles.css", "text/css"]],
  ["/data/Lime透明.png", ["data/Lime透明.png", "image/png"]],
]);

// Serve /data without redirecting so tests catch assets accidentally resolving
// to the homepage's app.js/styles.css on clean-URL static hosts.
async function serveSite(request, response) {
  let pathname;
  try {
    pathname = decodeURIComponent(new URL(request.url, "http://localhost").pathname);
  } catch (_) {
    response.writeHead(400); response.end(); return;
  }
  const file = publicFiles.get(pathname);
  if (!file) { response.writeHead(404); response.end(); return; }
  try {
    const body = await readFile(path.join(websiteRoot, file[0]));
    response.writeHead(200, { "Content-Type": file[1], "Cache-Control": "no-store" });
    response.end(body);
  } catch (error) {
    response.writeHead(500); response.end(String(error));
  }
}

module.exports = { serveSite };
