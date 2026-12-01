// Retire the offline demo so installed copies reopen at the sign-in link.
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith('video-studio-')) await caches.delete(key);
    }
    await self.clients.claim();
    for (const client of await self.clients.matchAll({type: 'window'})) {
      await client.navigate(self.registration.scope);
    }
    await self.registration.unregister();
  })());
});
