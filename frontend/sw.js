const CACHE = 'video-studio-v22';
const FILES = ['./', './index.html', './style.css', './app.js', './api.js', './manifest.webmanifest', './manifest.json',
  './assets/mascot.svg', './assets/icon-192.png', './assets/icon-512.png',
  './assets/bakery.jpg', './assets/interior.jpg', './assets/demo.mp4'];
const API_HOSTS = new Set([
  '4x64rlqm554zsm-19123.proxy.runpod.net',
]);

function isApiOrMedia(url) {
  if (API_HOSTS.has(url.host)) return true;
  if (url.origin === self.location.origin && /^\/(api|auth|owner)(\/|$)/.test(url.pathname)) return true;
  return /\/(generate|status|videos?|media|health)(\/|$)/.test(url.pathname) &&
    url.origin !== self.location.origin;
}

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(FILES)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys
      .filter(key => key !== CACHE && (key.startsWith('video-studio-') || key.startsWith('video-studio-mock-')))
      .map(key => caches.delete(key)));
    await self.clients.claim();
  })());
});
self.addEventListener('fetch', event => {
  const {request} = event;
  const url = new URL(request.url);
  // Network-only for the video API and its media — never cache jobs or mp4s.
  if (isApiOrMedia(url)) return;
  if (request.method !== 'GET' || url.origin !== self.location.origin) return;
  event.respondWith((async () => {
    const saved = await caches.match(request, {ignoreSearch:request.mode === 'navigate'});
    const range = request.headers.get('range');
    if (!saved) return fetch(request);
    if (!range) return saved;
    const match = /^bytes=(\d+)-(\d*)$/.exec(range);
    if (!match) return fetch(request);
    const video = await saved.blob();
    const start = Number(match[1]);
    const end = match[2] ? Math.min(Number(match[2]), video.size - 1) : video.size - 1;
    if (start >= video.size || end < start) {
      return new Response(null, {status:416, headers:{'Content-Range':'bytes */' + video.size}});
    }
    const chunk = video.slice(start, end + 1);
    return new Response(chunk, {status:206, headers:{
      'Content-Type':video.type, 'Content-Length':String(chunk.size), 'Accept-Ranges':'bytes',
      'Content-Range':`bytes ${start}-${end}/${video.size}`,
    }});
  })());
});
