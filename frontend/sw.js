const CACHE = 'video-studio-mock-v1';
const FILES = ['./', './index.html', './style.css', './app.js', './api.js', './manifest.webmanifest',
  './assets/mascot.svg', './assets/icon-192.png', './assets/icon-512.png',
  './assets/bakery.jpg', './assets/interior.jpg', './assets/demo.mp4'];

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(FILES)));
});
self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys
    .filter(key => key.startsWith('video-studio-mock-') && key !== CACHE)
    .map(key => caches.delete(key)))));
});
self.addEventListener('fetch', event => {
  const {request} = event;
  if (request.method !== 'GET' || new URL(request.url).origin !== self.location.origin) return;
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
