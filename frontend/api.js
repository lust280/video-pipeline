const API_BASE = String(
  (typeof window !== 'undefined' && window.VIDEO_API_BASE) ||
  'https://4x64rlqm554zsm-19123.proxy.runpod.net'
).replace(/\/$/, '');

async function request(path, options = {}) {
  const headers = {...options.headers};
  if (options.body && !headers['Content-Type'] && !headers['content-type']) {
    headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(API_BASE + path, {...options, headers});
  if (response.status === 204) return null;
  const text = await response.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); }
    catch { data = text; }
  }
  if (!response.ok) {
    const message = (data && (data.message || data.error)) || response.statusText || 'Ошибка запроса';
    throw new Error(message);
  }
  return data;
}

export async function generate(prompt, seconds = 5, image = null, options = {}) {
  const clean = String(prompt || '').trim();
  if (!clean && !image) throw new Error('Введи описание видео.');
  const duration = Math.max(5, Number(seconds) || 5);
  const body = {prompt: clean, seconds: duration, image: image || null};
  const mode = options.mode || options.Mode;
  if (mode && mode !== 'video') body.mode = mode;
  if (options.before) body.before = options.before;
  if (options.after) body.after = options.after;
  const result = await request('/generate', {
    method: 'POST',
    body: JSON.stringify(body),
  });
  if (!result?.id) throw new Error('Сервер не вернул идентификатор.');
  return {id: result.id};
}

export async function getStatus(id) {
  const status = await request('/status/' + encodeURIComponent(id));
  if (!status) throw new Error('Нет статуса задачи.');
  if (status.state === 'error') throw new Error(status.message || 'Ошибка генерации.');
  const urls = Array.isArray(status.partUrls) ? status.partUrls.filter(u => typeof u === 'string' && u) : [];
  return {
    state: status.state,
    message: status.message,
    progress: Number(status.progress) || 0,
    eta_s: Number(status.eta_s) || 0,
    part: Number(status.part) || 0,
    parts: Number(status.parts) || 0,
    partUrls: urls,
    mode: status.mode === 'transform' ? 'transform' : 'video',
  };
}

export async function getVideo(id) {
  const video = await request('/video/' + encodeURIComponent(id));
  return video || null;
}

export async function listVideos() {
  const videos = await request('/videos');
  return Array.isArray(videos) ? videos : [];
}

export async function deleteVideo(id) {
  await request('/videos/' + encodeURIComponent(id), {method: 'DELETE'});
}
