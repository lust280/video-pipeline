const API_BASE = String(
  (typeof window !== 'undefined' && window.VIDEO_API_BASE) ||
  (typeof location !== 'undefined' && location.origin ? location.origin + '/api' : '')
).replace(/\/$/, '');

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function retryDelay(attempt) {
  return Math.min(8000, 500 * (2 ** attempt));
}

function isNetworkError(error) {
  const message = String((error && error.message) || error || '');
  return /failed to fetch|networkerror|load failed|err_network|err_connection|timeout|network request failed|aborted/i.test(message);
}

async function request(path, options = {}) {
  const retries = Number(options.retries || 0);
  const retryOn404 = Boolean(options.retryOn404);
  const {retries: _r, retryOn404: _r4, ...fetchOptions} = options;
  const headers = {...(fetchOptions.headers || {})};
  if (fetchOptions.body && !headers['Content-Type'] && !headers['content-type']) {
    headers['Content-Type'] = 'application/json';
  }
  let lastError = null;
  for (let attempt = 0; attempt <= retries; attempt++) {
    try {
      const response = await fetch(API_BASE + path, {...fetchOptions, headers, credentials: 'include'});
      if (response.status === 204) return null;
      const text = await response.text();
      let data = null;
      if (text) {
        try { data = JSON.parse(text); }
        catch { data = text; }
      }
      if (!response.ok) {
        const message = (data && (data.message || data.error)) || response.statusText || 'Ошибка запроса';
        const error = new Error(message);
        error.status = response.status;
        error.data = data;
        const retryable = response.status >= 500 || (response.status === 404 && retryOn404);
        if (retryable && attempt < retries) {
          await sleep(retryDelay(attempt));
          lastError = error;
          continue;
        }
        throw error;
      }
      return data;
    } catch (error) {
      lastError = error;
      const status = error && error.status;
      const retryable = (status && status >= 500) || (status === 404 && retryOn404) || (!status && isNetworkError(error));
      if (retryable && attempt < retries) {
        await sleep(retryDelay(attempt));
        continue;
      }
      throw error;
    }
  }
  throw lastError || new Error('Ошибка запроса');
}

export function newRequestId() {
  try { if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID(); } catch { /* fall through */ }
  return 'req-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
}

export async function generate(prompt, seconds = 5, image = null, options = {}) {
  const clean = String(prompt || '').trim();
  if (!clean && !image) throw new Error('Введи описание видео.');
  const duration = Math.max(5, Number(seconds) || 5);
  // One id per user action. request() below may resend the same body up to 4 times; the
  // server uses this id to hand back the same job instead of creating (and billing) another.
  const clientRequestId = options.clientRequestId || newRequestId();
  const body = {prompt: clean, seconds: duration, image: image || null, client_request_id: clientRequestId};
  const mode = options.mode || options.Mode;
  if (mode && mode !== 'video') body.mode = mode;
  if (options.before) body.before = options.before;
  if (options.after) body.after = options.after;
  if (options.secondsLocked) body.secondsLocked = true;
  // With GPU auto-sleep the backend answers 202 {state: 'waking'} and charges nothing
  // until the GPU server is up. Show the message and retry the same request.
  const deadline = Date.now() + 20 * 60 * 1000;
  let result = null;
  for (;;) {
    result = await request('/generate', {
      method: 'POST',
      body: JSON.stringify(body),
      retries: 4,
    });
    if (result?.state !== 'waking') break;
    if (typeof options.onWaking === 'function') options.onWaking(result.message || 'Запускаем сервер…', result.etaSeconds);
    if (Date.now() > deadline) throw new Error('Сервер генерации не запустился. Попробуй ещё раз.');
    await sleep(15000);
  }
  if (typeof options.onWaking === 'function') options.onWaking('', 0);
  if (!result?.id) throw new Error('Сервер не вернул идентификатор.');
  return {id: result.id, seconds: result.seconds, credits: result.credits, unlimited: result.unlimited};
}

export async function gpuStatus() {
  return request('/gpu/status', {retries: 0});
}

export async function getStatus(id, options = {}) {
  const status = await request('/status/' + encodeURIComponent(id), {
    retries: options.retries ?? 2,
    retryOn404: Boolean(options.retryOn404),
  });
  if (!status) throw new Error('Нет статуса задачи.');

  const urls = Array.isArray(status.partUrls) ? status.partUrls.filter(u => typeof u === 'string' && u) : [];
  return {
    state: status.state,
    message: status.message,
    // The pod reports 0-100, older builds 0-1; the UI works in 0-1.
    progress: status.progress == null || !Number.isFinite(Number(status.progress)) ? null
      : Number(status.progress) > 1 ? Math.min(1, Number(status.progress) / 100) : Number(status.progress),
    // Heartbeat (ISO string or epoch). Absent on pods that have not been restarted yet.
    updated_at: status.updated_at ?? status.updatedAt ?? null,
    eta_s: Number(status.eta_s) || 0,
    part: Number(status.part) || 0,
    parts: Number(status.parts) || 0,
    partUrls: urls,
    mode: ['transform', 'video', 'enhance', 'rebuild'].includes(status.mode) ? status.mode : undefined,
    stillUrls: Array.isArray(status.stillUrls) ? status.stillUrls.filter(u => typeof u === 'string' && u) : [],
  };
}

// Stop a running job. Feature-detected: pods that predate /cancel answer 404/405/501.
export async function cancelJob(id) {
  try {
    const data = await request('/cancel/' + encodeURIComponent(id), {method: 'POST', retries: 0});
    return {ok: true, state: data?.state || 'canceled', data};
  } catch (error) {
    if (error.status === 409) return {ok: false, conflict: true};
    if ([404, 405, 501].includes(error.status) && (error.data?.supported === false || /not found|method not allowed|не поддерж/i.test(error.message))) {
      return {ok: false, unsupported: true};
    }
    throw error;
  }
}

export async function getVideo(id) {
  const video = await request('/video/' + encodeURIComponent(id));
  return video || null;
}

export async function getWorkspace() {
  const data = await request('/workspace', {retries: 1});
  return {
    chats: Array.isArray(data?.chats) ? data.chats : [],
    drafts: data?.drafts && typeof data.drafts === 'object' ? data.drafts : {},
    updatedAt: data?.updatedAt || null,
    conflict: Boolean(data?.conflict),
  };
}

export async function saveWorkspace(body) {
  return request('/workspace', {method: 'PUT', body: JSON.stringify(body), retries: 1});
}

export async function migrateWorkspace(body) {
  const data = await request('/workspace/migrate', {method: 'POST', body: JSON.stringify(body), retries: 1});
  return {
    chats: Array.isArray(data?.chats) ? data.chats : [],
    drafts: data?.drafts && typeof data.drafts === 'object' ? data.drafts : {},
    updatedAt: data?.updatedAt || null,
  };
}

export async function listVideos() {
  const videos = await request('/videos');
  return Array.isArray(videos) ? videos : [];
}

export async function deleteVideo(id) {
  await request('/videos/' + encodeURIComponent(id), {method: 'DELETE'});
}

export async function listAssistantTokens() {
  const data = await request('/tokens', {retries: 0});
  return {mcpUrl: data?.mcpUrl || '', tokens: Array.isArray(data?.tokens) ? data.tokens : []};
}

export async function createAssistantToken(name) {
  return request('/tokens', {method: 'POST', body: JSON.stringify({name: name || 'Ассистент'}), retries: 0});
}

export async function revokeAssistantToken(id) {
  return request('/tokens/' + encodeURIComponent(id), {method: 'DELETE', retries: 0});
}

export async function listPayments() {
  const data = await request('/payments');
  return Array.isArray(data?.payments) ? data.payments : [];
}

export async function listAssets() {
  const data = await request('/assets', {retries: 0});
  return Array.isArray(data?.assets) ? data.assets : [];
}

export async function deleteAsset(id) {
  await request('/assets/' + encodeURIComponent(id), {method: 'DELETE', retries: 0});
}

export async function saveAsset(body) {
  const data = await request('/assets', {method: 'POST', body: JSON.stringify(body), retries: 0});
  if (!data?.id) throw new Error('Не удалось сохранить материал.');
  return data;
}

export async function enhanceVideo(id, options = {}) {
  const clientRequestId = options.clientRequestId || newRequestId();
  const body = {
    upscale: options.upscale !== false,
    interpolate: options.interpolate !== false,
    client_request_id: clientRequestId,
  };
  const deadline = Date.now() + 20 * 60 * 1000;
  let result = null;
  for (;;) {
    result = await request('/videos/' + encodeURIComponent(id) + '/enhance', {
      method: 'POST',
      body: JSON.stringify(body),
      retries: 4,
    });
    if (result?.state !== 'waking') break;
    if (typeof options.onWaking === 'function') options.onWaking(result.message || 'Запускаем сервер…', result.etaSeconds);
    if (Date.now() > deadline) throw new Error('Сервер генерации не запустился. Попробуй ещё раз.');
    await sleep(15000);
  }
  if (typeof options.onWaking === 'function') options.onWaking('', 0);
  if (!result?.id) throw new Error('Сервер не вернул идентификатор.');
  return result;
}

export async function requestDirectorStill(body) {
  return request('/director/stills', {method: 'POST', body: JSON.stringify(body), retries: 0});
}

export async function directorStatus() {
  const data = await request('/director', {retries: 0});
  return data || {available: false, deploy: 'Режим режиссёра выключен.'};
}

export async function createPlan(body) {
  const data = await request('/plan', {
    method: 'POST',
    body: JSON.stringify(body),
    retries: 0,
  });
  if (!data?.plan?.prompt) throw new Error('Не удалось составить план.');
  return data.plan;
}

export async function getMe() {
  const data = await request('/me');
  return data || {user: null, credits: 0, packs: []};
}

export async function logout() {
  const response = await fetch('/auth/logout', {method: 'POST', credentials: 'include'});
  if (!response.ok) throw new Error('Не удалось выйти.');
}

export async function startCheckout(pack) {
  const result = await request('/credits/checkout', {
    method: 'POST',
    body: JSON.stringify({pack}),
  });
  if (!result?.url) throw new Error('Нет ссылки на оплату.');
  return result.url;
}
