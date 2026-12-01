const KEY = 'video-chat-mock-v1';
const DEMO = new URL('./assets/demo.mp4', import.meta.url).href;
const POSTER = new URL('./assets/bakery.jpg', import.meta.url).href;
const PICTURE = new URL('./assets/interior.jpg', import.meta.url).href;
const STAGES = ['Придумываю сцену', 'Рисую первый кадр', 'Оживляю видео'];
const STAGE_TIME = 1250;
let memory;

function read() {
  try {
    const saved = JSON.parse(localStorage.getItem(KEY));
    if (Array.isArray(saved)) return saved;
  } catch {}
  return memory ?? [{id:'demo-bakery', prompt:'Утро у кирпичной пекарни', seconds:5, created:0, demo:true}];
}

function write(rows) {
  memory = rows;
  try { localStorage.setItem(KEY, JSON.stringify(rows)); } catch {}
}

export async function generate(prompt, seconds = 5, image = null) {
  const clean = String(prompt || '').trim();
  if (!clean) throw new Error('Введи описание видео.');
  const id = globalThis.crypto?.randomUUID?.() || Date.now().toString(36) + Math.random().toString(36).slice(2);
  const duration = Math.max(3, Math.min(20, Number(seconds) || 5));
  write([{id, prompt:clean, seconds:duration, image, created:Date.now()}, ...read()]);
  return {id};
}

export async function getStatus(id) {
  const job = read().find(row => row.id === id);
  if (!job) throw new Error('Это видео удалено.');
  const age = Date.now() - job.created;
  const index = Math.max(0, Math.floor(age / STAGE_TIME));
  const done = job.demo || index >= STAGES.length;
  return {state:done ? 'done' : 'running', message:done ? 'Видео готово' : STAGES[index],
    progress:done ? 1 : Math.max(0, age / (STAGE_TIME * STAGES.length))};
}

export async function getVideo(id) {
  const job = read().find(row => row.id === id);
  if (!job) throw new Error('Это видео удалено.');
  if ((await getStatus(id)).state !== 'done') return null;
  return {...job, url:DEMO, downloadUrl:DEMO, poster:POSTER, imageUrl:PICTURE};
}

export async function listVideos() {
  const videos = await Promise.all(read().map(job => getVideo(job.id)));
  return videos.filter(Boolean);
}

export async function deleteVideo(id) {
  write(read().filter(row => row.id !== id));
}
