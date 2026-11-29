// 手机页的 service worker。作用域只有 /pwa/（文件放在这个目录下就是这个作用域），
// 不碰站点上的其他页面。两件事：收推送弹通知；断网时用上次存下来的内容顶上。
'use strict';

const CACHE = 'pwa-v1';     // 换缓存策略时改这个名字，activate 会清掉旧的
const SHELL = ['./', 'app.js', 'manifest.json', 'icons/icon-192.png'];
const SCOPE = new URL(self.registration.scope);
const NETWORK_TIMEOUT_MS = 8000;

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    try {
      const cache = await caches.open(CACHE);
      await cache.addAll(SHELL);
    } catch (e) { /* 预存失败不挡安装：第一次联网打开时会再存 */ }
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith('pwa-') && key !== CACHE) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});

// 只接管两类 GET：页面自己的文件，和几个只读的数据接口。其余（登录、推送设置、
// 站点上别的页面的接口）原样放行，不缓存。
function cacheable(url) {
  if (url.origin !== SCOPE.origin) return false;
  if (url.pathname.startsWith(SCOPE.pathname)) return true;
  return url.pathname === '/api/feed/reports' || url.pathname === '/api/feed/events'
    || url.pathname.startsWith('/api/feed/report/') || url.pathname.startsWith('/api/feed/flash')
    || url.pathname === '/api/feed/portfolio';
}

async function networkFirst(request) {
  const cache = await caches.open(CACHE);
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), NETWORK_TIMEOUT_MS);
  try {
    const fresh = await fetch(request, { signal: ctl.signal });
    // 只存 200：401（要登录）和 5xx 存下来的话，断网时会把错误页当内容拿出来
    if (fresh.status === 200) await cache.put(request, fresh.clone());
    return fresh;
  } catch (e) {
    const hit = await cache.match(request)
      || (request.mode === 'navigate' ? await cache.match('./') : null);
    if (!hit) throw e;
    const headers = new Headers(hit.headers);
    headers.set('X-From-Cache', '1');     // 页面据此显示「下面是存下来的内容」
    return new Response(await hit.blob(), { status: hit.status, statusText: hit.statusText, headers });
  } finally {
    clearTimeout(timer);
  }
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET' || !cacheable(new URL(request.url))) return;
  event.respondWith(networkFirst(request));
});

self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    data = { body: event.data ? event.data.text() : '' };
  }
  // iOS 要求每条推送都弹出通知，否则几次之后会收回这个网站的推送权限
  event.waitUntil(self.registration.showNotification(data.title || 'Watchlist', {
    body: data.body || '',
    tag: data.tag || undefined,
    icon: 'icons/icon-192.png',
    data: { url: data.url || SCOPE.pathname },
  }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  let target = new URL((event.notification.data && event.notification.data.url) || SCOPE.pathname,
    SCOPE.href);
  // 通知里的地址只允许指回这个页面
  if (target.origin !== SCOPE.origin || !target.pathname.startsWith(SCOPE.pathname)) target = SCOPE;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const open = windows.find((c) => c.url.startsWith(SCOPE.href));
    if (open) {
      await open.focus();
      open.postMessage({ type: 'open', hash: target.hash || '#today' });
      return;
    }
    await self.clients.openWindow(target.href);
  })());
});
