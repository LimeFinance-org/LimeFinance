import { account } from './server/account.mjs';
import { liveAPI } from './server/live.mjs';

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path.startsWith('/api/account/')) return account(request, env);
    if (/^\/(server|migrations)(\/|$)/.test(path) || path === '/github.config.json') {
      return new Response('Not found', { status: 404 });
    }
    // Keep the Business deep link on /b while serving the unified app shell.
    if (path === '/b' || path === '/b/') {
      url.pathname = '/index.html';
      return env.ASSETS.fetch(new Request(url, request));
    }
    if (path === '/live' || path.startsWith('/live/')) {
      const livePath = path.slice('/live'.length) || '/';
      if (livePath.startsWith('/api/')) {
        return liveAPI(new Request(new URL(livePath + url.search, url.origin), request), env);
      }
      const assetUrl = new URL(request.url);
      assetUrl.pathname = livePath === '/' ? '/Live/vercel/static/index.html' : `/Live/vercel/static${livePath}`;
      return env.ASSETS.fetch(new Request(assetUrl, request));
    }
    return env.ASSETS.fetch(request);
  },
};
