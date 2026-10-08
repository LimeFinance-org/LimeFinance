// SPDX-License-Identifier: AGPL-3.0-only
// This document MUST be embedded with sandbox="allow-scripts" (no allow-same-origin).
(() => {
  let worker;
  let objectURL;
  const stop = () => { worker?.terminate(); worker = null; if (objectURL) URL.revokeObjectURL(objectURL); };
  window.addEventListener('message', event => {
    if (event.source !== parent) return;
    const message = event.data;
    if (message?.type === 'cancel') { stop(); return; }
    if (message?.type !== 'run' || typeof message.bundle !== 'string') return;
    stop();
    // CSP denies network connections; the opaque sandbox origin denies cookies/storage.
    objectURL = URL.createObjectURL(new Blob([message.bundle], { type: 'text/javascript' }));
    worker = new Worker(objectURL);
    worker.onmessage = result => { parent.postMessage({ type: 'pine-result', id: message.id, result: result.data }, '*'); stop(); };
    worker.onerror = error => { parent.postMessage({ type: 'pine-result', id: message.id, result: { error: error.message } }, '*'); stop(); };
    worker.postMessage({ source: message.source, candles: message.candles, interval: message.interval, symbol: message.symbol });
  });
  parent.postMessage({ type: 'pine-ready' }, '*');
})();
