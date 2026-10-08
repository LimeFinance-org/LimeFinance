// SPDX-License-Identifier: AGPL-3.0-only
let bundlePromise;
const bundle = () => bundlePromise ||= Promise.all([
  fetch(new URL('./vendor/pinets-0.9.33.js', import.meta.url)).then(r => { if (!r.ok) throw new Error('Pine 引擎加载失败'); return r.text(); }),
  fetch(new URL('./compute.js?v=20260910-legacy-pine', import.meta.url)).then(r => { if (!r.ok) throw new Error('Pine 计算器加载失败'); return r.text(); }),
]).then(parts => parts.join('\n')).catch(error => { bundlePromise = null; throw error; });

export async function executePine(source, candles, symbol, interval, signal) {
  const code = await bundle();
  if (signal?.aborted) throw new DOMException('已取消', 'AbortError');
  return new Promise((resolve, reject) => {
    const frame = document.createElement('iframe');
    frame.hidden = true;
    frame.sandbox = 'allow-scripts';
    frame.src = new URL('./runner.html', import.meta.url);
    const id = crypto.randomUUID();
    const cleanup = () => {
      clearTimeout(timer); window.removeEventListener('message', onMessage);
      signal?.removeEventListener('abort', cancel);
      frame.contentWindow?.postMessage({ type: 'cancel' }, '*'); frame.remove();
    };
    const cancel = () => { cleanup(); reject(new DOMException('已取消', 'AbortError')); };
    const timer = setTimeout(() => { cleanup(); reject(new Error('脚本运行超时（10 秒），已停止；请减少循环或加载的 K 线')); }, 10000);
    const onMessage = event => {
      if (event.source !== frame.contentWindow || event.origin !== 'null') return;
      if (event.data?.type === 'pine-ready') frame.contentWindow.postMessage({ type: 'run', id, bundle: code, source, candles, symbol, interval }, '*');
      if (event.data?.type !== 'pine-result' || event.data.id !== id) return;
      cleanup();
      if (event.data.result?.error) reject(new Error(event.data.result.error));
      else resolve(event.data.result);
    };
    window.addEventListener('message', onMessage);
    signal?.addEventListener('abort', cancel, { once: true });
    document.body.append(frame);
  });
}
