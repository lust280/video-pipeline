import {generate, newRequestId, enhanceVideo, cancelJob, getStatus, getVideo, listVideos, deleteVideo, getMe, logout, startCheckout, listPayments, createPlan, directorStatus, requestDirectorStill, listAssets, saveAsset, deleteAsset, getWorkspace, saveWorkspace, migrateWorkspace, listAssistantTokens, createAssistantToken, revokeAssistantToken} from './api.js';

const $ = id => document.getElementById(id);
const CHAT_KEY = 'video-studio-chats';
const AUTONOMY_KEY = 'video-studio-autonomy';
const PLAN_TEMPLATES = [
  {id: 'room', label: 'Ремонт комнаты'},
  {id: 'facade', label: 'Фасад'},
  {id: 'yard', label: 'Двор'},
  {id: 'before-after', label: 'Было → стало'},
  {id: 'door', label: 'Пролёт через дверь'},
  {id: 'product', label: 'Реклама товара'},
];
const DRAFT_KEY = 'video-studio-draft';
const THEME_KEY = 'video-studio-demo-theme';
const DURATION_KEY = 'video-studio-duration';
const MODE_KEY = 'video-studio-mode';
const DURATIONS = [5, 10, 15, 30, 35, 60];
const PLACEHOLDER_VIDEO = 'Опиши видео, которое хочешь…';
const PLACEHOLDER_TRANSFORM = 'Например: пустая прихожая → новогодняя';
const PLACEHOLDER_REBUILD = 'Например: маленькое кафе или крошечная ванная';
const REBUILD_SECONDS = 25;
const REBUILD_STAGES = ['Было', 'Снос', 'Голые стены', 'Отделка', 'Мебель', 'Финал'];
const MODES = ['video', 'transform', 'rebuild'];
const GEN_STEPS = [
  {states: ['queued', 'scene'], label: 'Придумываю сцену'},
  {states: ['image'], label: 'Рисую первый кадр'},
  {states: ['video'], label: 'Оживляю видео'},
  {states: ['finishing'], label: 'Финальная обработка'},
];
const GEN_STEPS_ENHANCE = [
  {states: ['queued'], label: 'Жду очередь'},
  {states: ['running'], label: 'Улучшаю качество'},
  {states: ['finishing'], label: 'Сохраняю ролик'},
];
const GEN_STEPS_REBUILD = [
  {states: ['queued', 'scene'], label: 'Придумываю 6 этапов'},
  {states: ['image'], label: 'Рисую 6 кадров одной комнаты'},
  {states: ['video'], label: 'Оживляю 5 переходов'},
  {states: ['finishing'], label: 'Собираю ролик'},
];
const GEN_STEPS_TRANSFORM = [
  {states: ['queued', 'scene', 'image_before'], label: 'Рисую «было»'},
  {states: ['image', 'image_after'], label: 'Рисую «стало»'},
  {states: ['video', 'video_transform'], label: 'Собираю переход'},
  {states: ['finishing'], label: 'Финальная обработка'},
];
const desktop = matchMedia('(min-width: 900px)');

// App shell: the document never scrolls, only #feed does. Keep the shell exactly as tall as
// the *visual* viewport so the iOS keyboard / URL bar can't push the header off screen.
function scrollFeedToBottom() {
  const feed = document.getElementById('feed');
  if (feed) feed.scrollTop = feed.scrollHeight;
}
function syncViewport() {
  const vv = window.visualViewport;
  const root = document.documentElement;
  const height = vv ? vv.height : window.innerHeight;
  root.style.setProperty('--app-h', Math.round(height) + 'px');
  const shell = document.getElementById('shell');
  const offset = vv ? Math.round(vv.offsetTop) : 0;
  if (shell) shell.style.transform = offset > 0 ? 'translateY(' + offset + 'px)' : '';
  if (window.scrollX || window.scrollY) window.scrollTo(0, 0);
}
syncViewport();
window.addEventListener('resize', syncViewport);
window.addEventListener('scroll', syncViewport, {passive: true});
window.addEventListener('orientationchange', syncViewport);
if (window.visualViewport) {
  window.visualViewport.addEventListener('resize', syncViewport);
  window.visualViewport.addEventListener('scroll', syncViewport);
}
document.addEventListener('focusin', () => setTimeout(syncViewport, 50));
const color = matchMedia('(prefers-color-scheme: dark)');
const activeJobs = new Map();
// Counts a billed request that has not yet been stored in the chat. GPU wake can take
// minutes before track() records the job, and a reload in that window drops it.
let requestsInFlight = 0;
function generationBusy() {
  if (requestsInFlight > 0) return true;
  for (const status of activeJobs.values()) {
    if (status && status._tracking && !status.error && !status.canceled) return true;
  }
  return false;
}
let videos = new Map();
let chats = [];
if (!Array.isArray(chats)) chats = [];
let chatId = null, attachment = null, pending = false;
let theme = read(THEME_KEY, 'system');
let selectedSeconds = Number(read(DURATION_KEY, 5));
if (!DURATIONS.includes(selectedSeconds)) selectedSeconds = 5;
let selectedMode = read(MODE_KEY, 'video');
let session = {user: null, credits: 0, unlimited: false, packs: [], payments: []};
if (!MODES.includes(selectedMode)) selectedMode = 'video';

function read(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
}
function write(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch {}
}
function node(tag, name, text) {
  const item = document.createElement(tag);
  if (name) item.className = name;
  if (text) item.textContent = text;
  return item;
}
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const use = document.createElementNS(svg.namespaceURI, 'use');
  use.setAttribute('href', '#i-' + name);
  svg.setAttribute('aria-hidden', 'true');
  svg.append(use);
  return svg;
}
function button(label, fn, className = '') {
  const item = node('button', className, label);
  item.type = 'button';
  item.onclick = fn;
  return item;
}
function announce(text = '') {
  $('notice').textContent = text;
  $('notice').hidden = !text;
}
function applyTheme() {
  const dark = theme === 'dark' || theme === 'system' && color.matches;
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  document.querySelector('meta[name=theme-color]').content = dark ? '#151516' : '#fafafa';
  $('theme').value = theme;
}
$('theme').onchange = () => { theme = $('theme').value; write(THEME_KEY, theme); applyTheme(); };
color.addEventListener('change', applyTheme);
applyTheme();

function setMenu(open) {
  if ($('shell').classList.contains('guest')) open = false;
  $('shell').classList.toggle('menu-open', open);
  $('scrim').hidden = !open || desktop.matches;
  $('menu-button').setAttribute('aria-expanded', String(open));
  $('sidebar').inert = !open;
  document.querySelector('.main').inert = open && !desktop.matches;
}
setMenu(desktop.matches);
desktop.addEventListener('change', () => setMenu(desktop.matches));
$('menu-button').onclick = () => {
  const open = !$('shell').classList.contains('menu-open');
  setMenu(open);
  if (open && !desktop.matches) $('close-menu').focus();
};
$('scrim').onclick = $('close-menu').onclick = () => { setMenu(false); $('menu-button').focus(); };
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && document.querySelector('.sheet.is-open')) setSheet(null, false);
  if (event.key === 'Escape' && $('chat-menu') && !$('chat-menu').hidden) {
    closeChatMenu();
    return;
  }
  if (event.key === 'Escape' && !document.querySelector('dialog[open]') && !desktop.matches && $('shell').classList.contains('menu-open')) {
    setMenu(false);
    $('menu-button').focus();
  }
});
function openAccount() { $('settings').showModal(); }
$('settings-button').onclick = openAccount;
$('side-profile').onclick = openAccount;
$('clear-chats').onclick = () => {
  if (!chats.length) {
    announce('Чатов нет.');
    return;
  }
  $('settings').close();
  openConfirm({
    title: 'Удалить все чаты?',
    body: 'Все переписки исчезнут с этого устройства. Видео в «Мои видео» останутся.',
    kind: 'chats',
  });
};
$('chat-menu-delete').onclick = () => {
  const id = chatMenuId;
  closeChatMenu();
  if (!id) return;
  const chat = chats.find(row => row.id === id);
  openConfirm({
    title: 'Удалить чат?',
    body: 'Переписка «' + displayChatTitle(chat || {title: ''}) + '» исчезнет с этого устройства. Видео в «Мои видео» останутся.',
    kind: 'chat',
    id,
  });
};
document.addEventListener('pointerdown', event => {
  const menu = $('chat-menu');
  if (!menu || menu.hidden) return;
  if (event.target.closest('#chat-menu') || event.target.closest('.chat-more')) return;
  closeChatMenu();
});

function currentChat() { return chats.find(chat => chat.id === chatId); }
function userKey(key) {
  return key + ':' + session.user.id;
}
let drafts = {};
let workspaceReady = false;
let workspaceUpdatedAt = null;
let workspaceTimer = null;
function saveChats() {
  write(userKey(CHAT_KEY), chats);
  scheduleWorkspaceSave();
}
function draftKey(id) {
  return userKey(DRAFT_KEY) + (id ? ':chat:' + id : ':new');
}
function draftId() { return chatId || 'new'; }
function saveDraft() {
  if (!session.user) return;
  const text = $('prompt').value;
  const key = draftId();
  if (text) {
    drafts[key] = text;
    write(draftKey(chatId), text);
  } else {
    delete drafts[key];
    try { localStorage.removeItem(draftKey(chatId)); } catch {}
  }
  scheduleWorkspaceSave();
}
function loadDraft() {
  $('prompt').value = session.user ? (drafts[draftId()] || '') : '';
}
function scheduleWorkspaceSave() {
  if (!workspaceReady || !session.user) return;
  clearTimeout(workspaceTimer);
  workspaceTimer = setTimeout(() => { pushWorkspace().catch(() => {}); }, 400);
}
async function pushWorkspace() {
  if (!workspaceReady || !session.user) return;
  const result = await saveWorkspace({chats, drafts, updatedAt: workspaceUpdatedAt});
  if (result?.conflict) {
    const typing = $('prompt').value;
    const key = draftId();
    const localChats = chats;
    chats = mergeLiveChats(result.chats, localChats);
    drafts = result.drafts || {};
    if (typing) drafts[key] = typing;
    workspaceUpdatedAt = result.updatedAt;
    write(userKey(CHAT_KEY), chats);
    renderChats();
    renderThread();
    if (chats !== result.chats) scheduleWorkspaceSave();
    return;
  }
  workspaceUpdatedAt = result?.updatedAt || workspaceUpdatedAt;
}
function guestChats() {
  const rows = [];
  if (!read('video-studio-guest-imported', false)) {
    for (const key of ['video-studio-chats', 'video-studio-demo-chats-v1']) {
      const saved = read(key, []);
      if (Array.isArray(saved)) rows.push(...saved);
    }
  }
  const saved = read(userKey(CHAT_KEY), []);
  if (Array.isArray(saved)) rows.push(...saved);
  return rows;
}
function mergeChatCopies(serverChats, localChats) {
  const chats = (serverChats || []).map(chat => ({...chat, items: [...(chat.items || [])]}));
  const byId = new Map(chats.filter(chat => chat.id).map(chat => [chat.id, chat]));
  for (const chat of localChats || []) {
    if (!chat?.id) continue;
    const current = byId.get(chat.id);
    if (!current) {
      const copy = {...chat, items: [...(chat.items || [])]};
      chats.push(copy);
      byId.set(chat.id, copy);
      continue;
    }
    const have = new Set((current.items || []).map(item => item.id));
    for (const item of chat.items || []) {
      if (item?.id && !have.has(item.id)) {
        current.items.push(item);
        have.add(item.id);
      }
    }
    if (!current.title && chat.title) current.title = chat.title;
  }
  return chats;
}
function mergeLiveChats(serverChats, localChats) {
  const live = new Set();
  for (const [id, status] of activeJobs) {
    if (status && !status.error && !status.canceled) live.add(id);
  }
  if (!live.size) return serverChats;
  const chats = (serverChats || []).map(chat => ({...chat, items: [...(chat.items || [])]}));
  const known = new Set(chats.flatMap(chat => (chat.items || []).map(item => item.id)));
  let added = false;
  for (const chat of localChats || []) {
    const liveItems = (chat.items || []).filter(item => live.has(item.id) && !known.has(item.id));
    if (!liveItems.length) continue;
    const existing = chats.find(row => row.id === chat.id);
    if (existing) existing.items.push(...liveItems);
    else chats.unshift({id: chat.id, title: chat.title, items: liveItems});
    for (const item of liveItems) known.add(item.id);
    added = true;
  }
  return added ? chats : serverChats;
}
function localDrafts() {
  const saved = {};
  try {
    const prefix = userKey(DRAFT_KEY);
    for (let index = 0; index < localStorage.length; index++) {
      const key = localStorage.key(index);
      if (!key || !key.startsWith(prefix)) continue;
      const id = key.includes(':chat:') ? key.split(':chat:').pop() : 'new';
      const value = read(key, '');
      if (typeof value === 'string' && value) saved[id] = value;
    }
  } catch {}
  return saved;
}
async function loadWorkspace() {
  let remote = null;
  try { remote = await getWorkspace(); }
  catch { remote = null; }
  const synced = read(userKey('workspace-synced'), false);
  const mine = synced ? [] : guestChats();
  const deviceDrafts = synced ? {} : localDrafts();
  let imported = synced || !(mine.length || Object.keys(deviceDrafts).length);
  if (remote && !imported) {
    try {
      remote = await migrateWorkspace({chats: mine, drafts: deviceDrafts});
      imported = true;
    } catch {
      chats = mergeChatCopies(remote.chats, mine);
      drafts = {...(remote.drafts || {}), ...deviceDrafts};
      workspaceUpdatedAt = remote.updatedAt || null;
      write(userKey(CHAT_KEY), chats);
      workspaceReady = true;
      return;
    }
  }
  if (!remote) {
    chats = read(userKey(CHAT_KEY), []);
    drafts = deviceDrafts;
    workspaceReady = false;
    return;
  }
  chats = remote.chats;
  drafts = remote.drafts;
  workspaceUpdatedAt = remote.updatedAt || null;
  write(userKey(CHAT_KEY), chats);
  if (imported) {
    write(userKey('workspace-synced'), true);
    write('video-studio-guest-imported', true);
  }
  workspaceReady = true;
}
function adoptServerVideos(all) {
  const known = new Set(chats.flatMap(chat => (chat.items || []).map(item => item.id)));
  const settled = new Set(['done', 'failed', 'error', 'cancelled', 'canceled']);
  let added = false;
  for (const video of all) {
    if (!video?.id || known.has(video.id) || settled.has(video.state)) continue;
    chats.unshift({
      id: video.id,
      title: chatTitleFromPrompt(video.prompt),
      items: [{id: video.id, prompt: video.prompt || 'Видео', seconds: video.seconds, mode: video.mode || 'video'}],
    });
    known.add(video.id);
    added = true;
  }
  if (added) saveChats();
}
$('prompt').addEventListener('input', saveDraft);
function chatTitleFromPrompt(text) {
  const words = String(text || '').trim().split(/\s+/).filter(Boolean);
  if (!words.length) return 'Новый чат';
  return words.slice(0, 5).join(' ');
}
function displayChatTitle(chat) {
  return chat?.title || chatTitleFromPrompt(chat?.items?.[0]?.prompt || '');
}

let sourceItem = null;
const selectedVideos = new Set();

function videoItems(chat) {
  return (chat?.items || []).filter(item => item.kind !== 'plan');
}
function versionLabel(chat, item) {
  return 'Версия ' + (videoItems(chat).indexOf(item) + 1);
}

function activeSource() {
  const items = videoItems(currentChat());
  return sourceItem || items.at(-1);
}

function renderSource() {
  const item = sourceItem && videoItems(currentChat()).includes(sourceItem) ? sourceItem : null;
  if (!item) sourceItem = null;
  $('source-selection').hidden = !item;
  $('clear-source').hidden = !item;
  $('source-label').textContent = item ? 'На основе запроса · ' + versionLabel(currentChat(), item) : '';
}

function selectSource(item) {
  sourceItem = item;
  updateTunePill();
  renderSource();
}

$('clear-source').onclick = () => selectSource(null);

$('chat-menu-rename').onclick = () => {
  const chat = chats.find(row => row.id === chatMenuId);
  closeChatMenu();
  if (!chat) return;
  const title = window.prompt('Название ролика', displayChatTitle(chat))?.trim();
  if (!title) return;
  chat.title = title.slice(0, 100);
  saveChats();
  renderChats();
  renderThread();
};

let confirmAction = null;
const VIDEO_DELETE_COPY = {
  title: 'Удалить видео?',
  body: 'Файл исчезнет из библиотеки. Запрос и история версий сохранятся.',
};
function openConfirm({title, body, kind, id}) {
  confirmAction = {kind, id};
  $('delete-title').textContent = title;
  $('delete-body').textContent = body;
  const confirmation = $('confirm-delete');
  confirmation.returnValue = 'cancel';
  confirmation.showModal();
}

let chatMenuId = null;
function closeChatMenu() {
  const menu = $('chat-menu');
  if (!menu) return;
  menu.hidden = true;
  chatMenuId = null;
  for (const button of document.querySelectorAll('.chat-more[aria-expanded="true"]')) {
    button.setAttribute('aria-expanded', 'false');
  }
}
function openChatMenu(id, anchor) {
  const menu = $('chat-menu');
  const wasOpen = chatMenuId === id && !menu.hidden;
  closeChatMenu();
  if (wasOpen) return;
  chatMenuId = id;
  menu.hidden = false;
  const more = document.querySelector('.chat-more[data-id="' + CSS.escape(id) + '"]');
  if (more) more.setAttribute('aria-expanded', 'true');
  const rect = (anchor || more).getBoundingClientRect();
  const mw = Math.max(menu.offsetWidth || 180, 180);
  const mh = menu.offsetHeight || 52;
  let left = Math.min(rect.right - mw, window.innerWidth - mw - 8);
  left = Math.max(8, left);
  let top = rect.bottom + 4;
  if (top + mh > window.innerHeight - 8) top = Math.max(8, rect.top - mh - 4);
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';
}
function deleteChat(id) {
  closeChatMenu();
  const wasCurrent = chatId === id;
  try { localStorage.removeItem(draftKey(id)); } catch {}
  chats = chats.filter(chat => chat.id !== id);
  saveChats();
  if (wasCurrent) {
    chatId = null;
    sourceItem = null;
    loadDraft();
    try { sessionStorage.removeItem(userKey('video-studio-active-chat')); } catch {}
    renderThread();
  }
  renderChats();
  announce('Чат удалён.');
}
function deleteAllChats() {
  closeChatMenu();
  for (const chat of chats) {
    try { localStorage.removeItem(draftKey(chat.id)); } catch {}
  }
  chats = [];
  saveChats();
  chatId = null;
  sourceItem = null;
  loadDraft();
  try { sessionStorage.removeItem(userKey('video-studio-active-chat')); } catch {}
  renderThread();
  renderChats();
  announce('Все чаты удалены.');
}
function bindLongPress(el, fn) {
  let timer = 0, startX = 0, startY = 0, armed = false;
  const clear = () => { if (timer) { clearTimeout(timer); timer = 0; } };
  el.addEventListener('pointerdown', event => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    startX = event.clientX;
    startY = event.clientY;
    armed = false;
    clear();
    timer = setTimeout(() => { armed = true; timer = 0; fn(event); }, 500);
  });
  el.addEventListener('pointermove', event => {
    if (!timer) return;
    if (Math.hypot(event.clientX - startX, event.clientY - startY) > 10) clear();
  });
  el.addEventListener('pointerup', clear);
  el.addEventListener('pointercancel', clear);
  el.addEventListener('click', event => {
    if (armed) {
      event.preventDefault();
      event.stopPropagation();
      armed = false;
    }
  }, true);
  el.addEventListener('contextmenu', event => event.preventDefault());
}
function showChat(id) {
  if (chatId !== id) {
    saveDraft();
    sourceItem = null;
    setAttachment(null);
    chatId = id;
    loadDraft();
  }
  renderSource();
  try {
    if (id) sessionStorage.setItem(userKey('video-studio-active-chat'), id);
    else sessionStorage.removeItem(userKey('video-studio-active-chat'));
  } catch {}
  if (!desktop.matches) setMenu(false);
  renderThread();
  renderChats();
  scrollFeedToBottom();
}
$('new-chat').onclick = () => {
  showChat(null);
  setAttachment(null);
  $('prompt').focus({preventScroll: true});
};
const mascotGreeting = $('mascot-greeting');
let mascotGreetingTimer;
mascotGreeting.onclick = () => {
  $('mascot-greeting-text').textContent = 'Привет!';
  const mascot = mascotGreeting.querySelector('.mascot');
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
    for (const animation of mascot.getAnimations()) {
      if (animation.id === 'mascot-hop') animation.cancel();
    }
    mascot.animate([
      {transform: 'translateY(0) scale(1)'},
      {transform: 'translateY(1px) scale(1.13, .86)', offset: .19},
      {transform: 'translateY(-21px) rotate(-8deg) scale(.93, 1.10)', offset: .47},
      {transform: 'translateY(0) rotate(4deg) scale(1.12, .91)', offset: .77},
      {transform: 'translateY(0) scale(1)'},
    ], {id: 'mascot-hop', duration: 720, easing: 'ease-in-out'});
  }
  clearTimeout(mascotGreetingTimer);
  mascotGreetingTimer = setTimeout(() => { $('mascot-greeting-text').textContent = ''; }, 1800);
};

$('examples').onclick = event => {
  if (event.target.tagName !== 'BUTTON') return;
  $('prompt').value = event.target.textContent;
  saveDraft();
  $('prompt').focus({preventScroll: true});
};

function renderChats() {
  const list = $('chats');
  closeChatMenu();
  list.replaceChildren();
  if (!chats.length) list.append(node('li', 'empty', 'Пока нет чатов'));
  for (const chat of chats) {
    const row = node('li', 'chat-row');
    const title = displayChatTitle(chat);
    const control = button(title, () => showChat(chat.id), 'chat-item');
    control.title = title;
    control.setAttribute('aria-current', String(chat.id === chatId));
    const more = button('', event => {
      event.stopPropagation();
      openChatMenu(chat.id, event.currentTarget);
    }, 'chat-more');
    more.dataset.id = chat.id;
    more.setAttribute('aria-label', 'Действия чата «' + title + '»');
    more.setAttribute('aria-haspopup', 'menu');
    more.setAttribute('aria-expanded', 'false');
    more.append(icon('more'));
    bindLongPress(control, event => openChatMenu(chat.id, event.currentTarget || more));
    row.append(control, more);
    list.append(row);
  }
}

function openMedia(video, image = false, partial = false) {
  const content = $('viewer-content');
  const viewer = $('viewer');
  const item = node(image ? 'img' : 'video');
  if (image) { item.src = video.imageUrl; item.alt = 'Первый кадр'; }
  else {
    item.src = video.url;
    if (video.poster) item.poster = video.poster;
    item.autoplay = true;
    item.controls = true;
    item.playsInline = true;
  }
  content.replaceChildren(item);
  const download = $('viewer-download');
  const note = $('viewer-note');
  if (!image && (video.downloadUrl || video.url) && !partial) {
    download.hidden = false;
    download.href = video.downloadUrl || video.url;
    download.download = 'video-studio.mp4';
  } else {
    download.hidden = true;
    download.removeAttribute('href');
  }
  const improve = $('viewer-enhance');
  if (!image && video.url && !partial) {
    improve.hidden = false;
    improve.onclick = () => openEnhance(video);
  } else {
    improve.hidden = true;
    improve.onclick = null;
  }
  note.hidden = !partial;
  viewer.showModal();
}
$('close-viewer').onclick = () => $('viewer').close();
$('viewer').onclose = () => {
  $('viewer-content').replaceChildren();
  $('viewer-download').hidden = true;
  $('viewer-enhance').hidden = true;
  $('viewer-note').hidden = true;
};

// The finished video as one compact tile; opens the same viewer as the scene tiles.
function finalTile(video) {
  const tile = node('button', 'scene-tile final');
  tile.type = 'button';
  tile.dataset.state = 'ready';
  tile.setAttribute('aria-label', 'Смотреть готовое видео');
  const thumb = node('img');
  if (video.poster || video.imageUrl) thumb.src = video.poster || video.imageUrl;
  thumb.alt = '';
  const play = node('span', 'tile-play');
  play.append(icon('play'));
  if (thumb.hasAttribute('src')) tile.append(thumb);
  tile.append(play);
  tile.onclick = () => openMedia(video, false);
  return tile;
}
function poster(video, image = false) {
  const preview = node('div', 'media');
  const thumb = node('img');
  const source = image ? video.imageUrl : (video.poster || video.imageUrl);
  if (source) thumb.src = source;
  else preview.classList.add('media-no-preview');
  thumb.alt = image ? 'Первый кадр' : 'Превью ролика';
  thumb.loading = 'lazy';
  const play = button('', () => openMedia(video, image), 'play');
  play.setAttribute('aria-label', image ? 'Открыть картинку на весь экран' : 'Воспроизвести на весь экран');
  if (!image) {
    const circle = node('span');
    circle.append(icon('play'));
    play.append(circle);
  }
  if (thumb.hasAttribute('src')) preview.append(thumb);
  preview.append(play);
  return preview;
}
function download(video) {
  const link = node('a', '', 'Скачать');
  if (video.downloadUrl || video.url) link.href = video.downloadUrl || video.url;
  else link.hidden = true;
  link.download = 'video-studio.mp4';
  return link;
}
function renderGallery() {
  const gallery = $('gallery');
  gallery.replaceChildren();
  $('select-all-videos').hidden = !videos.size;
  $('select-all-videos').textContent = selectedVideos.size === videos.size ? 'Снять выбор' : 'Выбрать все';
  $('delete-selected-videos').hidden = !selectedVideos.size;
  $('delete-selected-videos').textContent = 'Удалить выбранные (' + selectedVideos.size + ')';
  if (!videos.size) gallery.append(node('p','empty','Готовых видео пока нет.'));
  for (const video of videos.values()) {
    const card = node('article');
    const title = node('p','gallery-title',video.prompt);
    title.title = video.prompt;
    const actions = node('div','video-actions');
    const improve = button('Улучшить качество', () => openEnhance(video));
    const remove = button('Удалить', () => {
      openConfirm({
        title: VIDEO_DELETE_COPY.title,
        body: VIDEO_DELETE_COPY.body,
        kind: 'video',
        id: video.id,
      });
    });
    remove.setAttribute('aria-label', 'Удалить видео «' + video.prompt + '»');
    actions.append(download(video), improve, remove);
    const select = node('input');
    select.type = 'checkbox';
    select.checked = selectedVideos.has(video.id);
    select.setAttribute('aria-label', 'Выбрать видео «' + video.prompt + '»');
    select.onchange = () => {
      if (select.checked) selectedVideos.add(video.id);
      else selectedVideos.delete(video.id);
      $('select-all-videos').textContent = selectedVideos.size === videos.size ? 'Снять выбор' : 'Выбрать все';
      $('delete-selected-videos').hidden = !selectedVideos.size;
      $('delete-selected-videos').textContent = 'Удалить выбранные (' + selectedVideos.size + ')';
    };
    card.append(select, poster(video));
    if (video.mode === 'enhance') card.append(node('p', 'enhance-badge', 'Улучшено'));
    card.append(title, actions);
    gallery.append(card);
  }
}
async function refreshVideos() {
  const all = await listVideos();
  const list = Array.isArray(all) ? all : [];
  videos = new Map(list.filter(video => video.state === 'done' && video.url).map(video => [video.id, video]));
  for (const id of selectedVideos) if (!videos.has(id)) selectedVideos.delete(id);
  renderGallery();
  return list;
}

$('select-all-videos').onclick = () => {
  if (selectedVideos.size === videos.size) selectedVideos.clear();
  else for (const id of videos.keys()) selectedVideos.add(id);
  renderGallery();
};

$('delete-selected-videos').onclick = () => openConfirm({
  title: 'Удалить выбранные видео (' + selectedVideos.size + ')?',
  body: VIDEO_DELETE_COPY.body,
  kind: 'videos',
  id: [...selectedVideos],
});

$('confirm-delete').onclose = async () => {
  const action = confirmAction;
  confirmAction = null;
  if ($('confirm-delete').returnValue !== 'delete' || !action) return;
  if (action.kind === 'chat' && action.id) {
    deleteChat(action.id);
    return;
  }
  if (action.kind === 'chats') {
    deleteAllChats();
    return;
  }
  const ids = action.kind === 'videos' ? action.id : action.kind === 'video' ? [action.id] : [];
  const failures = [];
  for (const id of ids) {
    try {
      await deleteVideo(id);
      for (const chat of chats) {
        const item = chat.items.find(row => row.id === id);
        if (item) item.deleted = true;
      }
      activeJobs.delete(id);
      videos.delete(id);
      selectedVideos.delete(id);
      saveChats();
    } catch (error) { failures.push(error.message); }
  }
  renderGallery();
  renderThread();
  if (failures.length) announce('Не удалось удалить файлов: ' + failures.length + '. ' + failures[0]);
};

function stepsFor(status, fallbackMode) {
  const mode = (status && status.mode) || fallbackMode || selectedMode || 'video';
  if (mode === 'enhance') return GEN_STEPS_ENHANCE;
  if (mode === 'rebuild') return GEN_STEPS_REBUILD;
  return mode === 'transform' ? GEN_STEPS_TRANSFORM : GEN_STEPS;
}
function stepIndex(state, steps) {
  const i = (steps || GEN_STEPS).findIndex(step => step.states.includes(state));
  return i;
}
function formatEta(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (!s) return '';
  if (s < 60) return 'Осталось около ' + s + ' с';
  const m = Math.max(1, Math.round(s / 60));
  return 'Осталось около ' + m + ' мин';
}
function fillGeneration(wrap, status) {
  const state = status?.state || 'queued';
  const mode = status?.mode || wrap.dataset.mode || 'video';
  const stepList = stepsFor(status, mode);
  const current = stepIndex(state, stepList);
  wrap.dataset.id = wrap.dataset.id || '';
  wrap.dataset.mode = mode;
  const steps = wrap.querySelector('.gen-steps') || wrap.appendChild(node('ol', 'gen-steps'));
  if (!steps.children.length || wrap.dataset.stepsMode !== mode) {
    steps.replaceChildren();
    wrap.dataset.stepsMode = mode;
    for (const step of stepList) {
      const row = node('li');
      const mark = node('span', 'gen-mark');
      row.append(mark, document.createTextNode(step.label));
      steps.append(row);
    }
  }
  const heading = wrap.querySelector('.gen-status-text');
  const description = status?.connectionMessage || status?.message
    || (state === 'connecting' ? 'Запрашиваю статус…' : stepList[current]?.label || 'Генерация продолжается');
  if (heading.textContent !== description) heading.textContent = description;
  steps.hidden = current < 0;
  [...steps.children].forEach((row, index) => {
    if (index === current) row.setAttribute('aria-current', 'step');
    else row.removeAttribute('aria-current');
    row.className = index < current ? 'done' : index === current ? 'current' : '';
    const mark = row.querySelector('.gen-mark');
    mark.replaceChildren();
    if (index < current) mark.append(icon('check'));
  });
  let bar = wrap.querySelector('.gen-bar');
  if (!bar) {
    bar = node('div', 'gen-bar');
    bar.setAttribute('role', 'progressbar');
    bar.append(node('i'));
    wrap.append(bar);
  }
  const pct = Number.isFinite(status?.progress)
    ? Math.round(Math.max(0, Math.min(1, status.progress)) * 100) : null;
  bar.setAttribute('aria-label', 'Прогресс генерации');
  if (pct === null) bar.removeAttribute('aria-valuenow');
  else bar.setAttribute('aria-valuenow', String(pct));
  bar.firstElementChild.style.width = (pct ?? 0) + '%';
  bar.hidden = pct === null;
  let eta = wrap.querySelector('.gen-eta');
  if (!eta) eta = wrap.appendChild(node('p', 'gen-eta'));
  eta.textContent = [pct === null ? '' : pct + '%', formatEta(status?.eta_s)].filter(Boolean).join(' · ');
  eta.hidden = !eta.textContent;
  const parts = Number(status?.parts) || 0;
  const urls = Array.isArray(status?.partUrls) ? status.partUrls : [];
  const n = Math.max(urls.length, Number(status?.part) || 0);
  let partLine = wrap.querySelector('.gen-part-line');
  if (n > 0 && (parts > 1 || urls.length)) {
    if (!partLine) partLine = wrap.appendChild(node('p', 'gen-part-line'));
    partLine.textContent = 'Часть ' + n + ' из ' + (parts || n);
  } else if (partLine) {
    partLine.remove();
  }
  renderStills(wrap, status);
  renderSceneTiles(wrap, status, urls);
  const stale = wrap.querySelector('.gen-stale') || wrap.appendChild(node('p', 'gen-stale'));
  stale.setAttribute('role', 'alert');
  stale.hidden = !status?.stale;
  stale.textContent = status?.stale
    ? 'Генератор не отвечает больше 10 минут. Продолжаю проверять — можно остановить и запустить заново.'
    : '';
  const stop = wrap.querySelector('.gen-stop');
  if (stop && !stop.dataset.busy) stop.hidden = state === 'done';
}

// «Разбор → Сборка»: the six stills of the same room, shown as soon as each one is drawn.
function renderStills(wrap, status) {
  const urls = Array.isArray(status?.stillUrls) ? status.stillUrls : [];
  let strip = wrap.querySelector('.still-strip');
  if ((status?.mode || wrap.dataset.mode) !== 'rebuild' || status?.state === 'done') { strip?.remove(); return; }
  if (!strip) {
    strip = node('div', 'still-strip');
    strip.setAttribute('role', 'list');
    strip.setAttribute('aria-label', 'Кадры по этапам');
    (wrap.querySelector('.gen-eta') || wrap.lastElementChild).after(strip);
    REBUILD_STAGES.forEach((label, index) => {
      const cell = node('figure', 'still-cell');
      cell.setAttribute('role', 'listitem');
      cell.append(node('span', 'still-ph'), node('figcaption', '', (index + 1) + '. ' + label));
      strip.append(cell);
    });
  }
  [...strip.children].forEach((cell, index) => {
    const url = urls[index];
    const img = cell.querySelector('img');
    if (url && (!img || img.dataset.src !== url)) {
      const pic = node('img');
      pic.alt = 'Этап ' + (index + 1) + ': ' + REBUILD_STAGES[index];
      pic.loading = 'lazy';
      pic.dataset.src = url;
      pic.src = url;
      pic.onclick = () => openMedia({imageUrl: url}, true, true);
      cell.querySelector('.still-ph')?.remove();
      img?.remove();
      cell.prepend(pic);
    }
    cell.classList.toggle('is-ready', Boolean(url));
  });
}

// Compact 9:16 tiles, one per scene, inside the chat message (never full screen).
// Generating -> blinking dots + thin progress bar; ready -> first frame of the part; tap -> viewer.
function renderSceneTiles(wrap, status, urls) {
  const state = status?.state || 'queued';
  const parts = Number(status?.parts) || 0;
  // One tile per planned scene from the very first poll: the pod's real part count once it
  // reports it, until then seconds / 5 (what the card was started with).
  const planned = Math.max(0, Math.min(24, Number(status?.planned) || 0));
  const total = status?.mode === 'enhance' ? 0
    : parts > 1 ? Math.max(parts, urls.length)
    : Math.max(planned, urls.length, Number(status?.part) || 0, 1);
  let grid = wrap.querySelector('.scene-tiles');
  if (!total) { grid?.remove(); wrap.querySelector('.gen-wait')?.remove(); return; }
  if (!grid) {
    grid = node('div', 'scene-tiles');
    grid.setAttribute('role', 'list');
    wrap.querySelector('.gen-eta').after(grid);
  }
  const finishing = state === 'finishing' || state === 'assembling';
  const active = finishing ? -1 : urls.length;
  const pct = Number.isFinite(status?.progress) ? Math.max(0, Math.min(1, status.progress)) : null;
  while (grid.children.length > total) grid.lastElementChild.remove();
  while (grid.children.length < total) {
    const index = grid.children.length;
    const tile = node('button', 'scene-tile');
    tile.type = 'button';
    tile.setAttribute('role', 'listitem');
    const dots = node('span', 'tile-dots');
    dots.setAttribute('aria-hidden', 'true');
    for (let i = 0; i < 9; i++) dots.append(node('i'));
    const num = node('span', 'tile-num', String(index + 1));
    const play = node('span', 'tile-play');
    play.append(icon('play'));
    const bar = node('span', 'tile-bar');
    bar.append(node('i'));
    tile.append(dots, num, play, bar);
    tile.onclick = () => {
      if (tile.dataset.state !== 'ready') return;
      openMedia({url: tile.dataset.url, downloadUrl: tile.dataset.url}, false, !tile.dataset.final);
    };
    grid.append(tile);
  }
  [...grid.children].forEach((tile, index) => {
    const url = urls[index];
    const next = url ? 'ready' : index === active ? 'active' : 'pending';
    tile.dataset.state = next;
    tile.disabled = next !== 'ready';
    tile.setAttribute('aria-label', next === 'ready' ? 'Смотреть сцену ' + (index + 1)
      : next === 'active' ? 'Сцена ' + (index + 1) + ' снимается' : 'Сцена ' + (index + 1) + ' ждёт очереди');
    if (url && tile.dataset.url !== url) {
      tile.dataset.url = url;
      tile.querySelector('video')?.remove();
      const thumb = node('video');
      thumb.muted = true;
      thumb.playsInline = true;
      thumb.preload = 'metadata';
      thumb.setAttribute('aria-hidden', 'true');
      thumb.src = url + (url.includes('#') ? '' : '#t=0.1');
      tile.prepend(thumb);
    }
    const bar = tile.querySelector('.tile-bar > i');
    if (next === 'active') {
      const frac = pct === null ? null : Math.max(0.04, Math.min(1, pct * total - urls.length));
      bar.style.width = frac === null ? '100%' : Math.round(frac * 100) + '%';
      tile.classList.toggle('indeterminate', frac === null);
    } else {
      bar.style.width = next === 'ready' ? '100%' : '0%';
      tile.classList.remove('indeterminate');
    }
  });
  let wait = wrap.querySelector('.gen-wait');
  if (urls.length) {
    if (!wait) wait = wrap.appendChild(node('p', 'gen-wait'));
    wait.textContent = 'Нажми на готовую сцену, чтобы посмотреть. Весь ролик ещё не готов.';
  } else wait?.remove();
}
async function stopJob(id, stop) {
  if (stop.dataset.busy) return;
  stop.dataset.busy = '1';
  stop.disabled = true;
  stop.textContent = 'Останавливаю…';
  const restore = () => { delete stop.dataset.busy; stop.disabled = false; stop.textContent = 'Остановить'; };
  try {
    const result = await cancelJob(id);
    if (result.unsupported) {
      restore();
      announce('Остановка пока недоступна на сервере. Генерация продолжается.');
      return;
    }
    if (result.conflict) {
      restore();
      stop.hidden = true;
      announce('Ролик уже готов, остановить нельзя.');
      return;
    }
    announce();
    activeJobs.set(id, {error: 'Генерация остановлена.', canceled: true});
    renderThread();
  } catch (error) {
    restore();
    announce(error.message || 'Не удалось остановить.');
  }
}
function generationCard(status, id) {
  const wrap = node('div', 'generation-card');
  wrap.dataset.id = id;
  const header = node('div', 'gen-status');
  const mascot = node('img', 'mascot');
  mascot.src = 'assets/mascot.svg';
  mascot.width = mascot.height = 32;
  mascot.alt = '';
  const label = node('p', 'gen-status-text');
  label.setAttribute('role', 'status');
  const stop = button('Остановить', () => stopJob(id, stop), 'gen-stop');
  stop.setAttribute('aria-label', 'Остановить генерацию');
  header.append(mascot, label, stop);
  wrap.append(header);
  fillGeneration(wrap, status);
  return wrap;
}

function plannedScenes(item) {
  const seconds = Number(item?.seconds) || 0;
  return seconds > 5 ? Math.min(24, Math.ceil(seconds / 5)) : 1;
}
function creditsForSeconds(seconds) {
  const value = Math.max(5, Number(seconds) || 5);
  return Math.max(1, Math.ceil(value / 5));
}
function planCostLine(plan) {
  if (plan.pipeline === 'director' && plan.film) {
    const film = plan.film;
    return 'Фильм · ' + film.stills + ' кадров · ' + film.clips + ' переходов по 5 с · ' + creditsLabel(film.credits) + ' до генерации · переходы ≈ $' + film.estimatedClipUsd;
  }
  const clips = plan.clips || creditsForSeconds(plan.seconds);
  const credits = plan.credits ?? clips;
  return plan.seconds + ' с · ' + clips + ' × 5 с · ' + creditsLabel(credits) + ' до генерации';
}
function forgetDraft(id) {
  try { localStorage.removeItem(draftKey(id)); } catch {}
}
async function insertPlan(idea, templateId) {
  const body = {idea: (idea || '').slice(0, 4000)};
  if (templateId) body.template = templateId;
  else {
    body.seconds = selectedSeconds;
    if (selectedMode === 'transform') body.mode = 'transform';
  }
  if (filmMode === 'director') body.pipeline = 'director';
  if (selectedAsset) {
    body.scene = {
      assetId: selectedAsset.id,
      character: selectedAsset.kind === 'character' ? selectedAsset.name : '',
      room: selectedAsset.kind === 'character' ? '' : selectedAsset.name,
    };
  }
  const originId = chatId;
  const photo = attachment?.url || null;
  let chat = chats.find(row => row.id === originId);
  const created = !chat;
  if (!chat) chat = {id: 'chat-' + Date.now().toString(36), title: (idea || 'План').slice(0, 80), items: []};
  const plan = await createPlan(body);
  if (!created && !chats.includes(chat)) return null;
  if (!videoItems(chat).length) chat.title = plan.title;
  const item = {
    id: 'plan-' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6),
    kind: 'plan',
    prompt: idea || plan.title,
    ...(photo && {image: photo}),
    plan,
  };
  chat.items.push(item);
  if (created) chats.unshift(chat);
  if (created && chatId === originId) {
    chatId = chat.id;
    try { sessionStorage.setItem(userKey('video-studio-active-chat'), chat.id); } catch {}
  }
  if (!templateId) {
    const key = originId || 'new';
    if ((drafts[key] || '').trim() === (idea || '')) {
      delete drafts[key];
      forgetDraft(originId);
    }
    if (chatId === chat.id && $('prompt').value.trim() === (idea || '')) $('prompt').value = '';
  }
  saveChats();
  renderChats();
  if (chatId === chat.id) renderThread();
  return item;
}
const runningPlans = new Set();
async function runPlan(item) {
  const plan = item?.plan;
  if (!plan?.prompt || runningPlans.has(item.id) || item.done) return;
  runningPlans.add(item.id);
  if (plan.pipeline !== 'director' && !item.requestId) item.requestId = newRequestId();
  saveChats();
  renderThread();
  try {
    const targetId = chats.find(row => row.items.includes(item))?.id || chatId;
    if (plan.pipeline === 'director') {
      const status = await directorStatus();
      if (!status.available) {
        throw Object.assign(new Error(status.deploy || 'Режим режиссёра выключен.'), {status: 503});
      }
      const seed = plan.seed || Math.floor(Math.random() * 1e9);
      plan.seed = seed;
      item.stills ||= [];
      let previousUrl = null;
      const count = plan.stills || (plan.film && plan.film.stills) || 4;
      for (let index = 0; index < count; index++) {
        if (!item.stills[index]) {
          const result = await requestDirectorStill({plan, seed, index, previousUrl});
          if (!result?.pod?.url) throw new Error('Сервер не вернул кадр ' + (index + 1) + '.');
          item.stills[index] = result.pod.url;
          saveChats();
          renderThread();
        }
        previousUrl = item.stills[index];
      }
      item.done = true;
      return;
    }
    let image = (chatId === targetId ? attachment?.url : null) || item.image || null;
    if (!image && plan.scene?.assetId) {
      const file = await fetch('/api/assets/' + encodeURIComponent(plan.scene.assetId), {credentials: 'include'});
      if (file.ok) {
        const blob = await file.blob();
        image = await new Promise(resolve => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ''));
          reader.readAsDataURL(blob);
        });
      }
    }
    let prompt = plan.prompt;
    if (plan.scene?.character) prompt += '\nПерсонаж: ' + plan.scene.character;
    if (plan.scene?.room) prompt += '\nКомната: ' + plan.scene.room;
    await send(prompt, plan.seconds, image, targetId, plan.mode === 'transform' ? 'transform' : 'video', null, {secondsLocked: true, clientRequestId: item.requestId});
    item.done = true;
  } catch (error) {
    throw error;
  } finally {
    runningPlans.delete(item.id);
    saveChats();
    renderThread();
  }
}
function renderPlanMessage(item) {
  const plan = item.plan || {};
  const user = node('article', 'message user');
  user.append(node('p', '', item.prompt || plan.title || 'План'));
  const answer = node('article', 'message assistant');
  answer.append(node('p', 'version-label', 'План'));
  if (item.editing) {
    const title = document.createElement('input');
    title.value = plan.title || '';
    title.maxLength = 80;
    title.setAttribute('aria-label', 'Название плана');
    const prompt = document.createElement('textarea');
    prompt.value = plan.prompt || '';
    prompt.rows = 4;
    prompt.maxLength = 4000;
    prompt.setAttribute('aria-label', 'Промпт ролика');
    const seconds = node('div', 'video-actions');
    for (const value of [5, 10, 15, 30, 35, 60]) {
      const chip = button(value + ' с', () => {
        plan.seconds = value;
        plan.clips = plan.credits = creditsForSeconds(value);
        plan.title = title.value.trim() || plan.title;
        plan.prompt = prompt.value.trim() || plan.prompt;
        saveChats();
        renderThread();
      });
      if (Number(plan.seconds) === value) chip.setAttribute('aria-current', 'true');
      seconds.append(chip);
    }
    const done = button('Готово', () => {
      plan.title = title.value.trim() || plan.title;
      plan.prompt = prompt.value.trim() || plan.prompt;
      item.editing = false;
      saveChats();
      renderThread();
    });
    answer.append(title, prompt, seconds, node('p', '', planCostLine(plan)), done);
  } else {
    answer.append(node('p', '', plan.title || 'План'));
    answer.append(node('p', '', planCostLine(plan)));
    for (const stage of plan.stages || []) answer.append(node('p', '', '· ' + stage));
    if (plan.frames?.before) answer.append(node('p', '', 'Было: ' + plan.frames.before));
    if (plan.frames?.after) answer.append(node('p', '', 'Стало: ' + plan.frames.after));
    for (const url of item.stills || []) {
      if (!url) continue;
      const still = node('img');
      still.src = url;
      still.alt = 'Кадр фильма';
      answer.append(still);
    }
    if (assets.length) {
      answer.append(node('p', '', 'Референс'));
      const refs = node('div', 'video-actions');
      for (const asset of assets) {
        const chip = button(asset.name, () => {
          const selected = plan.scene?.assetId === asset.id;
          plan.scene = selected ? {} : {
            assetId: asset.id,
            character: asset.kind === 'character' ? asset.name : '',
            room: asset.kind === 'character' ? '' : asset.name,
          };
          saveChats();
          renderThread();
        });
        chip.setAttribute('aria-pressed', String(plan.scene?.assetId === asset.id));
        refs.append(chip);
      }
      answer.append(refs);
    }
    const actions = node('div', 'video-actions');
    const go = button(runningPlans.has(item.id) ? 'Запускаю…' : item.done ? (plan.pipeline === 'director' ? 'Кадры готовы' : 'Запущено') : plan.pipeline === 'director' ? 'Создать кадры' : 'Создать видео', () => runPlan(item).catch(showGenerationError));
    go.disabled = Boolean(runningPlans.has(item.id) || item.done);
    const edit = button('Изменить план', () => {
      item.editing = true;
      renderThread();
    });
    edit.disabled = Boolean(runningPlans.has(item.id) || item.done);
    actions.append(go, edit);
    answer.append(actions);
    if (item.done && plan.pipeline === 'director') answer.append(node('p', '', 'Кадры готовы. Сборка MP4 в этом режиме пока недоступна.'));
  }
  return [user, answer];
}
let autonomy = read(AUTONOMY_KEY, 'now') === 'now' ? 'now' : 'plan';
let filmMode = read('video-studio-film', 'clip') === 'director' ? 'director' : 'clip';
let selectedAsset = null;
let assets = [];
function setFilmMode(next) {
  filmMode = next === 'director' ? 'director' : 'clip';
  write('video-studio-film', filmMode);
  const on = filmMode === 'director';
  $('menu-director')?.setAttribute('aria-checked', String(on));
  $('burger-director')?.setAttribute('aria-pressed', String(on));
  updateTunePill();
}
function setAutonomy(next) {
  autonomy = next === 'now' ? 'now' : 'plan';
  write(AUTONOMY_KEY, autonomy);
  $('autonomy-plan')?.setAttribute('aria-pressed', String(autonomy === 'plan'));
  $('autonomy-now')?.setAttribute('aria-pressed', String(autonomy === 'now'));
  updateTunePill();
}
function updateTunePill() {
  const pill = $('tune-pill');
  if (!pill) return;
  if (selectedMode === 'rebuild' && !sourceItem) {
    pill.textContent = '~24 с';
    $('send').textContent = 'Создать';
    $('send').setAttribute('aria-label', 'Создать ролик «Разбор → Сборка»');
    $('composer-price').textContent = session.unlimited ? 'Разбор → Сборка · без списания кредитов'
      : 'Разбор → Сборка · ' + creditsLabel(creditsForSeconds(REBUILD_SECONDS));
    return;
  }
  const showPlan = !sourceItem && (autonomy === 'plan' || filmMode === 'director');
  pill.textContent = selectedSeconds + ' с';
  $('send').textContent = showPlan ? 'План' : 'Создать';
  $('send').setAttribute('aria-label', showPlan ? 'Составить план' : 'Создать видео');
  $('composer-price').textContent = filmMode === 'director' && !sourceItem
    ? 'Цена после плана'
    : session.unlimited ? 'Без списания кредитов'
    : (showPlan ? 'План бесплатно · Видео от ' : 'Видео · ') + creditsLabel(creditsForSeconds(selectedSeconds));
}
function mountPlanTemplates(container) {
  if (!container) return;
  container.replaceChildren();
  for (const template of PLAN_TEMPLATES) {
    container.append(button(template.label, () => {
      setPlusMenu(false);
      setMenu(false);
      insertPlan($('prompt').value.trim(), template.id).catch(error => announce(error.message));
    }));
  }
}
function renderThread() {
  const thread = $('thread');
  const chat = session.user ? currentChat() : null;
  renderSource();
  $('welcome').hidden = !session.user || Boolean(chat?.items.length);
  thread.replaceChildren();
  if (chat) {
    const overview = node('nav', 'project-overview');
    overview.setAttribute('aria-label', 'Версии ролика');
    overview.append(node('h1', '', displayChatTitle(chat)));
    const links = node('div', 'video-actions');
    for (const item of videoItems(chat)) {
      const link = node('a', '', versionLabel(chat, item));
      link.href = '#result-' + encodeURIComponent(item.id);
      links.append(link);
    }
    overview.append(links);
    thread.append(overview);
  }
  for (const item of chat?.items || []) {
    if (item.kind === 'plan') {
      thread.append(...renderPlanMessage(item));
      continue;
    }
    const user = node('article','message user');
    user.append(node('p','',item.prompt));
    if (item.image) {
      const photo = node('img');
      photo.src = item.image;
      photo.alt = 'Прикреплённое фото';
      user.append(photo);
    }
    const answer = node('article','message assistant');
    answer.id = 'result-' + item.id;
    answer.append(node('p', 'version-label', versionLabel(chat, item)));
    const video = videos.get(item.id);
    const status = activeJobs.get(item.id);
    if (item.deleted) {
      answer.append(node('p', '', 'Видеофайл удалён.'));
    } else if (video) {
      const actions = node('div','video-actions');
      actions.append(download(video), button('Улучшить качество', () => openEnhance(video)), button('Новая версия', () => {
        selectSource(item);
        $('prompt').focus({preventScroll: true});
      }));
      const ready = node('p', '');
      ready.textContent = 'Видео готово';
      if (item.mode === 'enhance' || video.mode === 'enhance') ready.append(node('span', 'enhance-badge', 'Улучшено'));
      answer.append(ready, finalTile(video), actions);
      if (video.imageUrl) {
        const still = node('details');
        still.append(node('summary','','Первый кадр'), poster(video, true));
        answer.append(still);
      }
    } else if (status?.error) {
      answer.append(node('p','',status.error));
      const retry = button('Повторить', () => {
        if (retry.disabled) return;
        retry.disabled = true;
        retryItem(item).catch(error => { retry.disabled = false; showGenerationError(error); });
      }, 'gen-retry');
      retry.type = 'button';
      answer.append(retry);
    } else {
      answer.append(generationCard(status || {state:'connecting', mode: item.mode, planned: plannedScenes(item)}, item.id));
    }
    thread.append(user,answer);
  }
  document.body.classList.toggle('generating', [...activeJobs.values()].some(status => !status.error));
}
function statusFingerprint(status) {
  return [
    status.state, status.message, status.progress, status.eta_s,
    status.part, status.parts, (status.partUrls || []).join('|'), (status.stillUrls || []).join('|'), status.updated_at,
  ].join('\0');
}
// Only a heartbeat that has not moved for this long counts as a problem worth showing.
const STALL_LIMIT_MS = 10 * 60 * 1000;
// After the pod says 'done', keep asking for the file this many times (about 3 min) before giving up.
const DONE_FETCH_LIMIT = 45;

function isUnknownJobError(error) {
  const status = error && error.status;
  const message = String((error && error.message) || '');
  return status === 404 || /неизвестн/i.test(message);
}

async function retryItem(item, target = chatId) {
  if (!item) return;
  if (item.mode === 'enhance' && !item.previousId) throw new Error('Не найден исходный ролик для улучшения.');
  requestsInFlight += 1;
  try {
  announce('Отправляю ещё раз…');
  const previous = item.id;
  const result = item.mode === 'enhance'
    ? await enhanceVideo(item.previousId, {
        upscale: item.upscale !== false,
        interpolate: item.interpolate !== false,
        onWaking: text => announce(text),
      })
    : await generate(item.generationPrompt || item.prompt, item.seconds, item.image, {mode: item.mode || 'video', secondsLocked: Boolean(item.secondsLocked), onWaking: text => announce(text)});
  if (!result?.id) throw new Error('Сервер не вернул идентификатор.');
  if (Number.isFinite(result.credits)) {
    session.credits = result.credits;
    renderAccount();
  }
  item.id = result.id;
  saveChats();
  if (previous) activeJobs.delete(previous);
  renderThread();
  track(result.id);
  } finally {
    requestsInFlight -= 1;
  }
}

// Poll loops sleep through this so a tab that comes back (or the network returning) reconnects at once
// instead of waiting out a long back-off. Server restarts (every deploy) are short; keep trying quietly.
const pollWakers = new Set();
function pollSleep(ms) {
  return new Promise(resolve => {
    const done = () => { clearTimeout(timer); pollWakers.delete(done); resolve(); };
    const timer = setTimeout(done, ms);
    pollWakers.add(done);
  });
}
function wakePolling() { [...pollWakers].forEach(wake => wake()); }
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') wakePolling(); });
window.addEventListener('online', wakePolling);
window.addEventListener('pageshow', wakePolling);
const RECONNECT_QUIET_MS = 90 * 1000;

async function track(id) {
  if (activeJobs.has(id) && activeJobs.get(id)._tracking) return;
  const item = chats.flatMap(chat => chat.items).find(row => row.id === id);
  const started = Date.now();
  let lastBeat = started;
  let lastStamp = null;
  let last = '';
  let doneMisses = 0;
  let failedSince = 0;
  let status = {state: 'connecting', mode: item?.mode, planned: plannedScenes(item), _tracking: true};
  activeJobs.set(id, status);
  renderThread();
  const live = () => Boolean(activeJobs.get(id)?._tracking);
  function update(patch) {
    if (!live()) return;
    if (Object.entries(patch).every(([key, value]) => status[key] === value)) return;
    status = {...status, ...patch, _tracking: true};
    activeJobs.set(id, status);
    const card = document.querySelector('.generation-card[data-id="' + CSS.escape(id) + '"]');
    if (card) fillGeneration(card, status);
  }
  try {
    while (live()) {
      try {
        const age = Date.now() - started;
        const next = await getStatus(id, {retries: age < 20000 ? 3 : 1, retryOn404: age < 15000});
        if (!live()) return;
        if (next.state === 'error' || next.state === 'failed' || next.state === 'cancelled' || next.state === 'canceled') {
          throw Object.assign(new Error(next.state.startsWith('cancel') ? 'Генерация остановлена.' : (next.message || 'Генерация завершилась без видео.')), {terminal: true});
        }
        if (next.state === 'done') {
          update({connectionMessage: 'Загружаю готовое видео…'});
          let video;
          try {
            video = await getVideo(id);
          } catch (error) {
            if (error.status === 401 || isUnknownJobError(error)) throw error;
            doneMisses += 1;
            if (doneMisses >= DONE_FETCH_LIMIT) {
              throw Object.assign(new Error(error.message || 'Готовое видео пока недоступно.'), {terminal: true});
            }
            await pollSleep(4000);
            continue;
          }
          if (!live()) return;
          if (!video?.url) {
            doneMisses += 1;
            if (doneMisses >= DONE_FETCH_LIMIT) throw Object.assign(new Error('Готовое видео пока недоступно.'), {terminal: true});
            update({connectionMessage: 'Готовое видео ещё не появилось. Проверяю снова…'});
            await new Promise(resolve => setTimeout(resolve, 4000));
            continue;
          }
          videos.set(id, {...video, id});
          activeJobs.delete(id);
          renderGallery();
          renderThread();
          return;
        }
        const mark = statusFingerprint(next);
        const changed = mark !== last;
        if (changed) last = mark;
        // Heartbeat: the pod's updated_at when it sends one (compared to itself, so clock skew
        // between pod and phone doesn't matter); otherwise any change in the status counts.
        const stamp = next.updated_at == null ? null : String(next.updated_at);
        if (stamp !== null ? stamp !== lastStamp : changed) lastBeat = Date.now();
        lastStamp = stamp;
        const stale = Date.now() - lastBeat > STALL_LIMIT_MS;
        if (changed) update({...next, mode: next.mode || item?.mode, connectionMessage: '', stale});
        else update({connectionMessage: '', stale});
      } catch (error) {
        if (!live()) return;
        if (error.terminal || error.status === 401 || isUnknownJobError(error)) throw error;
        // The server restarts for about a minute on every update. Stay quiet for the first 90 s of
        // failed polls, then say what is going on without alarming wording.
        failedSince = failedSince || Date.now();
        if (Date.now() - failedSince > RECONNECT_QUIET_MS) update({connectionMessage: 'Подключаюсь к серверу… Генерация идёт, ничего нажимать не нужно.'});
        await pollSleep(failedSince && Date.now() - failedSince < RECONNECT_QUIET_MS ? 2000 : 5000);
        continue;
      }
      failedSince = 0;
      await pollSleep(1200);
    }
  } catch (error) {
    if (!live()) return;
    activeJobs.set(id, {error: error.message || 'Ошибка генерации.'});
    renderThread();
  }
}

async function send(prompt, seconds, image, target = chatId, mode = selectedMode, source = null, options = {}) {
  if (!session.user) throw new Error('Войди через Google, чтобы создать видео.');
  requestsInFlight += 1;
  try {
  let chat = chats.find(row => row.id === target);
  let generationPrompt = prompt;
  if (source && chat) {
    const original = chat.items[0].prompt;
    const context = source === chat.items[0] ? original : original + '\nPrevious version request: ' + source.prompt;
    generationPrompt = 'Requested change: ' + prompt + '\nVideo context: ' + context;
  }
  const result = await generate(generationPrompt, seconds, image, {mode, secondsLocked: Boolean(options.secondsLocked), clientRequestId: options.clientRequestId, onWaking: text => announce(text)});
  if (Number.isFinite(result.credits)) {
    session.credits = result.credits;
    renderAccount();
  }
  if (!chat) {
    chat = {id:result.id,title:chatTitleFromPrompt(prompt),items:[]};
    chats.unshift(chat);
  }
  const billedSeconds = Number.isFinite(Number(result.seconds)) ? Number(result.seconds) : seconds;
  if (!chat.items.some(item => item.id === result.id)) {
    chat.items.push({id:result.id,prompt,seconds:billedSeconds,image,mode, ...(options.secondsLocked && {secondsLocked: true}), ...(source && {generationPrompt, previousId:source.id})});
  }
  saveChats();
  const sentDraft = read(draftKey(target), '');
  if (sentDraft.trim() === prompt) {
    try { localStorage.removeItem(draftKey(target)); } catch {}
    if (chatId === target && $('prompt').value.trim() === prompt) $('prompt').value = '';
  }
  if (chatId === target) { setAttachment(null); showChat(chat.id); }
  else renderChats();
  track(result.id);
  } finally {
    requestsInFlight -= 1;
  }
}
function showGenerationError(error) {
  if (error.status !== 402 || !session.user) {
    announce(error.message);
    return;
  }
  announce();
  const {credits, requiredCredits} = error.data || {};
  if (Number.isFinite(credits)) {
    session.credits = credits;
    renderAccount();
  }
  const missing = Math.max(1, (requiredCredits || 1) - session.credits);
  const packs = session.packs.filter(pack => pack.credits >= missing).sort((a, b) => a.amount - b.amount);
  const availablePack = packs.find(pack => pack.available);
  const pack = availablePack || packs[0];
  const buy = $('low-credits-buy');
  const status = $('low-credits-status');
  const offer = $('low-credits-pack');
  $('low-credits-message').textContent = error.message;
  offer.hidden = !pack;
  offer.textContent = pack ? pack.name + ' · ' + (pack.amount / 100).toFixed(2) + ' ' + pack.currency.toUpperCase() : '';
  buy.hidden = !availablePack;
  buy.disabled = false;
  status.hidden = Boolean(availablePack);
  status.textContent = pack ? 'Оплата этого пакета сейчас недоступна.' : 'Нет доступного пакета на нужное количество кредитов.';
  buy.onclick = availablePack ? async () => {
    buy.disabled = true;
    status.hidden = true;
    try {
      const url = await startCheckout(availablePack.id);
      saveDraft();
      const checkoutState = {chatId};
      if (attachment) checkoutState.attachment = attachment;
      if (sourceItem?.id) checkoutState.sourceId = sourceItem.id;
      if (checkoutState.attachment || checkoutState.sourceId) {
        try {
          sessionStorage.setItem(userKey('video-studio-checkout-photo'), JSON.stringify(checkoutState));
        } catch { /* The current page still holds the attachment if storage is full. */ }
      }
      location.assign(url);
    } catch (error) {
      status.textContent = error.message;
      status.hidden = false;
      buy.disabled = false;
    }
  } : null;
  if (!$('low-credits').open) $('low-credits').showModal();
}

$('composer').onsubmit = async event => {
  event.preventDefault();
  stopRecording();
  const prompt = $('prompt').value.trim();
  if (pending || !prompt) return;
  const quotedCredits = creditsForSeconds(selectedSeconds);
  const autoStart = autonomy === 'now' && filmMode !== 'director';
  saveDraft();
  pending = true;
  $('send').disabled = true;
  announce();
  try {
    if (selectedMode === 'rebuild' && !sourceItem) {
      // Fixed format: no plan step. One line in, six stills and five transitions out.
      await send(prompt, REBUILD_SECONDS, attachment?.url || null, chatId, 'rebuild', null, {secondsLocked: true});
    } else if (sourceItem) {
      await send(prompt, selectedSeconds, attachment?.url || sourceItem.image || null, chatId, selectedMode === 'rebuild' ? 'video' : selectedMode, sourceItem, {secondsLocked: true});
      selectSource(null);
    } else {
      const item = await insertPlan(prompt);
      if (item && autoStart && item.plan.pipeline !== 'director') {
        if (creditsForSeconds(item.plan.seconds) <= quotedCredits || session.unlimited) await runPlan(item);
        else announce('План длиннее выбранной длительности. Проверь цену перед запуском.');
      }
    }

  } catch (error) { showGenerationError(error); }
  finally { pending = false; $('send').disabled = false; }
};
$('prompt').onkeydown = event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && desktop.matches) {
    event.preventDefault();
    $('composer').requestSubmit();
  }
};

function setAttachment(value) {
  attachment = value;
  $('attachment').hidden = !value;
  if (value) {
    $('attachment-thumb').src = value.url;
    $('attachment-name').textContent = value.name;
  } else {
    $('photo').value = '';
    $('attachment-thumb').removeAttribute('src');
  }
}
function plusOpen() { return $('plus-menu')?.classList.contains('is-open'); }
function finishSheet(sheet) {
  if (!sheet.classList.contains('is-open')) sheet.hidden = true;
}
function setSheet(id, open) {
  const scrim = $('sheet-scrim');
  const sheets = [...document.querySelectorAll('.sheet')];
  if (!open) {
    sheets.forEach(sheet => {
      sheet.classList.remove('is-open');
      sheet.addEventListener('transitionend', () => finishSheet(sheet), {once: true});
      setTimeout(() => finishSheet(sheet), 320);
    });
    scrim?.classList.remove('is-open');
    if (scrim) setTimeout(() => { if (!scrim.classList.contains('is-open')) scrim.hidden = true; }, 320);
    $('attach')?.setAttribute('aria-expanded', 'false');
    $('tune-pill')?.setAttribute('aria-expanded', 'false');
    return;
  }
  sheets.forEach(sheet => {
    const on = sheet.id === id;
    if (!on) {
      sheet.classList.remove('is-open');
      sheet.hidden = true;
      return;
    }
    sheet.hidden = false;
    requestAnimationFrame(() => sheet.classList.add('is-open'));
  });
  if (scrim) {
    scrim.hidden = false;
    requestAnimationFrame(() => scrim.classList.add('is-open'));
  }
  $('attach')?.setAttribute('aria-expanded', String(id === 'plus-menu'));
  $('tune-pill')?.setAttribute('aria-expanded', String(id === 'tune-sheet'));
}
function setPlusMenu(open) { setSheet('plus-menu', open); }
function setTuneSheet(open) { setSheet('tune-sheet', open); }
function setDuration(seconds) {
  if (!DURATIONS.includes(seconds)) seconds = 5;
  selectedSeconds = seconds;
  write(DURATION_KEY, seconds);
  updateTunePill();
  for (const option of document.querySelectorAll('.duration-options [data-seconds]')) {
    option.setAttribute('aria-checked', String(Number(option.dataset.seconds) === seconds));
  }
}
function setMode(mode) {
  selectedMode = MODES.includes(mode) ? mode : 'video';
  write(MODE_KEY, selectedMode);
  for (const option of document.querySelectorAll('.mode-options [data-mode]')) {
    option.setAttribute('aria-checked', String(option.dataset.mode === selectedMode));
  }
  const input = $('prompt');
  if (input) {
    input.placeholder = selectedMode === 'transform' ? PLACEHOLDER_TRANSFORM
      : selectedMode === 'rebuild' ? PLACEHOLDER_REBUILD : PLACEHOLDER_VIDEO;
    input.setAttribute('aria-label', selectedMode === 'transform' ? 'Описание превращения: было → стало'
      : selectedMode === 'rebuild' ? 'Какую комнату разобрать и собрать' : 'Описание видео');
  }
  updateTunePill();
}
$('attach').onclick = event => {
  event.stopPropagation();
  setPlusMenu(!plusOpen());
};
$('attach-photo').onclick = () => $('photo').click();
$('menu-photo').onclick = () => {
  setPlusMenu(false);
  $('photo').click();
};
$('tune-pill').onclick = event => {
  event.stopPropagation();
  setTuneSheet(!$('tune-sheet').classList.contains('is-open'));
};
document.querySelector('.duration-options').onclick = event => {
  const option = event.target.closest('[data-seconds]');
  if (!option) return;
  setDuration(Number(option.dataset.seconds));
  setTuneSheet(false);
};
document.querySelector('.mode-options').onclick = event => {
  const option = event.target.closest('[data-mode]');
  if (!option) return;
  setMode(option.dataset.mode);
  setPlusMenu(false);
};
$('sheet-scrim').onclick = () => setSheet(null, false);
document.addEventListener('click', event => {
  if (!document.querySelector('.sheet.is-open')) return;
  if (event.target.closest('.sheet') || event.target.closest('#attach') || event.target.closest('#tune-pill') || event.target.closest('#viewer-enhance')) return;
  setSheet(null, false);
});
function creditCost(seconds) {
  const value = Math.max(5, Number(seconds) || 5);
  return Math.max(1, Math.ceil(value / 5));
}
let enhanceTarget = null;
let enhanceBusy = false;
function openEnhance(video) {
  if (!video?.id) return;
  enhanceTarget = video;
  $('enhance-upscale').setAttribute('aria-pressed', 'true');
  $('enhance-smooth').setAttribute('aria-pressed', 'true');
  $('enhance-price').textContent = 'Спишется ' + creditsLabel(creditCost(video.seconds), false);
  if ($('viewer').open) $('viewer').close();
  setSheet('enhance-sheet', true);
}
function enhancePressed(id) {
  return $(id).getAttribute('aria-pressed') === 'true';
}
for (const id of ['enhance-upscale', 'enhance-smooth']) {
  $(id).onclick = () => $(id).setAttribute('aria-pressed', String(!enhancePressed(id)));
}
$('enhance-confirm').onclick = () => {
  if (enhanceBusy) return;
  const video = enhanceTarget;
  if (!video) return;
  const upscale = enhancePressed('enhance-upscale');
  const smooth = enhancePressed('enhance-smooth');
  if (!upscale && !smooth) {
    announce('Выбери чёткость или плавность.');
    return;
  }
  enhanceBusy = true;
  $('enhance-confirm').disabled = true;
  setSheet(null, false);
  startEnhance(video, upscale, smooth)
    .catch(error => showGenerationError(error))
    .finally(() => {
      enhanceBusy = false;
      $('enhance-confirm').disabled = false;
    });
};
async function startEnhance(video, upscale, smooth) {
  requestsInFlight += 1;
  try {
  const result = await enhanceVideo(video.id, {upscale, interpolate: smooth, onWaking: text => announce(text)});
  if (Number.isFinite(result.credits)) {
    session.credits = result.credits;
    renderAccount();
  }
  let chat = chats.find(row => row.items.some(item => item.id === video.id));
  if (!chat) {
    chat = {id: result.id, title: chatTitleFromPrompt(video.prompt || 'Улучшено'), items: []};
    chats.unshift(chat);
  }
  chat.items.push({
    id: result.id,
    prompt: 'Улучшить качество',
    seconds: video.seconds,
    mode: 'enhance',
    previousId: video.id,
    upscale,
    interpolate: smooth,
  });
  saveChats();
  showChat(chat.id);
  track(result.id);
  } finally {
    requestsInFlight -= 1;
  }
}
$('remove-attachment').onclick = () => setAttachment(null);
$('photo').onchange = async () => {
  const file = $('photo').files[0];
  if (!file) return;
  if (!file.type.startsWith('image/') || file.size > 15 * 1024 * 1024) {
    announce('Выбери изображение до 15 МБ.');
    return;
  }
  try {
    const picture = await createImageBitmap(file);
    const scale = Math.min(1, 720 / Math.max(picture.width, picture.height));
    const canvas = node('canvas');
    canvas.width = Math.max(1, Math.round(picture.width * scale));
    canvas.height = Math.max(1, Math.round(picture.height * scale));
    canvas.getContext('2d').drawImage(picture,0,0,canvas.width,canvas.height);
    picture.close();
    setAttachment({name:file.name,url:canvas.toDataURL('image/jpeg',.78)});
    announce();
  } catch { announce('Не удалось открыть фото.'); }
};

const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
let speech, recBase = '', recording = false, stoppingRec = false;
const wave = {raf:0, ctx:null, analyser:null, stream:null, audio:null, observer:null};
function micIcon(name) {
  const use = $('mic')?.querySelector('use');
  if (use) use.setAttribute('href', '#i-' + name);
}
function setRecordingUI(on) {
  $('composer')?.classList.toggle('is-recording', on);
  const mic = $('mic');
  if (!mic) return;
  mic.setAttribute('aria-pressed', String(on));
  mic.setAttribute('aria-label', on ? 'Остановить запись' : 'Голосовой ввод');
  mic.title = on ? 'Остановить запись' : 'Голосовой ввод';
  micIcon(on ? 'stop' : 'mic');
}
function resizeWaveform() {
  const canvas = $('waveform-canvas');
  const box = $('waveform');
  if (!canvas || !box || box.hidden) return;
  const dpr = Math.max(1, window.devicePixelRatio || 1);
  const cssW = box.clientWidth;
  const cssH = box.clientHeight || 40;
  if (cssW < 1) return;
  const nextW = Math.max(1, Math.round(cssW * dpr));
  const nextH = Math.max(1, Math.round(cssH * dpr));
  if (canvas.width !== nextW) canvas.width = nextW;
  if (canvas.height !== nextH) canvas.height = nextH;
  canvas.style.width = '100%';
  canvas.style.height = cssH + 'px';
}
function observeWaveform() {
  const box = $('waveform');
  if (!box) return;
  if (wave.observer) wave.observer.disconnect();
  wave.observer = new ResizeObserver(() => resizeWaveform());
  wave.observer.observe(box);
  window.addEventListener('resize', resizeWaveform);
  resizeWaveform();
}
function drawWaveform() {
  const canvas = $('waveform-canvas');
  const analyser = wave.analyser;
  if (!canvas || !analyser) return;
  const ctx = canvas.getContext('2d');
  const data = new Uint8Array(analyser.frequencyBinCount);
  const tick = () => {
    wave.raf = requestAnimationFrame(tick);
    if (!wave.analyser) return;
    resizeWaveform();
    wave.analyser.getByteFrequencyData(data);
    const {width, height} = canvas;
    ctx.clearRect(0, 0, width, height);
    const bars = Math.max(12, Math.min(32, Math.round(width / (10 * (window.devicePixelRatio || 1)))));
    const gap = Math.max(2, width * 0.012);
    const barW = Math.max(2, (width - gap * (bars - 1)) / bars);
    const color = getComputedStyle(document.documentElement).getPropertyValue('--accent') || '#7c5cbf';
    ctx.fillStyle = color.trim() || '#7c5cbf';
    for (let i = 0; i < bars; i++) {
      const sample = data[Math.floor(i * data.length / bars)] / 255;
      const h = Math.max(height * 0.12, sample * height * 0.92);
      const x = i * (barW + gap);
      const y = (height - h) / 2;
      const r = Math.min(barW / 2, 4 * (window.devicePixelRatio || 1));
      ctx.beginPath();
      if (ctx.roundRect) ctx.roundRect(x, y, barW, h, r);
      else ctx.rect(x, y, barW, h);
      ctx.fill();
    }
  };
  tick();
}
async function startWaveform() {
  const box = $('waveform');
  if (box) box.hidden = false;
  observeWaveform();
  await new Promise(resolve => requestAnimationFrame(resolve));
  resizeWaveform();
  try {
    if (wave.stream) wave.stream.getTracks().forEach(track => track.stop());
    wave.stream = await navigator.mediaDevices.getUserMedia({audio: true, video: false});
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (wave.audio) { try { await wave.audio.close(); } catch {} }
    wave.audio = new AudioCtx();
    if (wave.audio.state === 'suspended') await wave.audio.resume();
    wave.analyser = wave.audio.createAnalyser();
    wave.analyser.fftSize = 128;
    wave.analyser.smoothingTimeConstant = 0.7;
    wave.audio.createMediaStreamSource(wave.stream).connect(wave.analyser);
    if (wave.raf) cancelAnimationFrame(wave.raf);
    drawWaveform();
  } catch {
    // Layout still shows an empty bar if the audio graph is blocked.
  }
}
function stopWaveform() {
  cancelAnimationFrame(wave.raf);
  wave.raf = 0;
  if (wave.observer) { try { wave.observer.disconnect(); } catch {} wave.observer = null; }
  window.removeEventListener('resize', resizeWaveform);
  try { wave.stream?.getTracks().forEach(track => track.stop()); } catch {}
  try { wave.audio?.close(); } catch {}
  wave.stream = null;
  wave.audio = null;
  wave.analyser = null;
  const box = $('waveform');
  if (box) box.hidden = true;
  const canvas = $('waveform-canvas');
  if (canvas) {
    const ctx = canvas.getContext('2d');
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
  }
}
async function startRecording() {
  if (recording) return;
  recording = true;
  stoppingRec = false;
  recBase = $('prompt').value.trim();
  setRecordingUI(true);
  announce('Слушаю…');
  await startWaveform();
  if (speech) {
    try { speech.start(); } catch (error) {
      // Already started, or the engine rejected a second start — keep the waveform.
    }
  }
}
function stopRecording() {
  if (!recording && !wave.stream && !wave.audio && $('waveform')?.hidden !== false) {
    setRecordingUI(false);
    return;
  }
  stoppingRec = true;
  recording = false;
  try { speech?.stop(); } catch {}
  try { speech?.abort(); } catch {}
  stopWaveform();
  setRecordingUI(false);
  if ($('notice').textContent === 'Слушаю…') announce();
  stoppingRec = false;
}
if (Speech) {
  speech = new Speech();
  speech.lang = 'ru-RU';
  speech.interimResults = true;
  speech.continuous = true;
  speech.onstart = () => {
    if (!recording) {
      recording = true;
      recBase = recBase || $('prompt').value.trim();
      setRecordingUI(true);
    }
  };
  speech.onend = () => {
    if (stoppingRec) return;
    if (recording) stopRecording();
  };
  speech.onerror = event => {
    if (stoppingRec || event?.error === 'aborted' || event?.error === 'no-speech') return;
    if (recording) stopRecording();
    announce('Голосовой ввод недоступен. Проверь разрешение на микрофон.');
  };
  speech.onresult = event => {
    let finals = '', interim = '';
    for (let i = 0; i < event.results.length; i++) {
      const text = event.results[i][0].transcript;
      if (event.results[i].isFinal) finals += (finals ? ' ' : '') + text;
      else interim += (interim ? ' ' : '') + text;
    }
    $('prompt').value = [recBase, finals, interim].filter(Boolean).join(' ').slice(0, 4000);
    saveDraft();
    $('prompt').focus({preventScroll: true});
  };
}
$('mic').onclick = event => {
  event.preventDefault();
  event.stopPropagation();
  if (recording || $('mic').getAttribute('aria-pressed') === 'true') {
    stopRecording();
    return;
  }
  startRecording().catch(() => {
    stopRecording();
    announce('Не удалось запустить микрофон.');
  });
};

function setDurationChip() { setDuration(selectedSeconds); }


function creditsLabel(count, unlimited) {
  if (unlimited) return 'безлимит';
  const value = Number(count) || 0;
  const abs = Math.abs(value) % 100;
  const last = abs % 10;
  let word = 'кредитов';
  if (abs > 10 && abs < 20) word = 'кредитов';
  else if (last === 1) word = 'кредит';
  else if (last >= 2 && last <= 4) word = 'кредита';
  return value + ' ' + word;
}
function renderSideProfile() {
  const name = $('side-name');
  const balance = $('side-balance');
  const avatar = $('side-avatar');
  if (!name || !balance || !avatar) return;
  const user = session.user;
  if (!user) {
    avatar.textContent = 'Г';
    name.textContent = 'Гость';
    balance.textContent = 'Баланс · —';
    return;
  }
  const label = user.name || user.email || 'Аккаунт';
  avatar.textContent = (label.trim().charAt(0) || 'А').toUpperCase();
  name.textContent = label;
  balance.textContent = session.unlimited ? 'Баланс · Безлимит' : 'Баланс · ' + creditsLabel(session.credits, false);
}
function renderAccount() {
  updateTunePill();
  const user = session.user;
  renderSideProfile();
  $('sign-in').hidden = Boolean(user);
  $('composer-wrap').hidden = !user;
  $('menu-button').hidden = !user;
  const wasGuest = $('shell').classList.contains('guest');
  $('shell').classList.toggle('guest', !user);
  if (!user) setMenu(false);
  else if (wasGuest && desktop.matches) setMenu(true);
  $('login-button').hidden = Boolean(user);
  $('account-user').hidden = !user;
  if (user) {
    $('credits').textContent = creditsLabel(session.credits, session.unlimited);
    const avatar = $('account-avatar');
    avatar.src = user.picture || 'assets/icon-192.png';
    avatar.alt = user.name || user.email || 'Аккаунт';
  }
  const status = $('account-status');
  const packs = $('credit-packs');
  const logoutButton = $('logout-button');
  const settingsLogin = $('settings-login');
  const registerLink = $('settings-register');
  const switchAccount = $('switch-account');
  if (user) {
    status.textContent = (user.name || user.email || 'Аккаунт') + ' · ' + creditsLabel(session.credits, session.unlimited) + (session.unlimited ? '. Генерация без списания кредитов.' : '. 1 кредит = 5 секунд (10 с = 2, 30 с = 6, минута = 12). Режим «было → стало» по той же цене.');
    settingsLogin.hidden = true;
    if (registerLink) registerLink.hidden = true;
    if (switchAccount) switchAccount.hidden = false;
    logoutButton.hidden = false;
    const ownerLink = $('owner-costs-link');
    if (ownerLink) ownerLink.hidden = !Boolean(session.unlimited || (user && user.owner));
    packs.hidden = Boolean(session.unlimited);
    packs.replaceChildren();
    if (!session.unlimited) for (const pack of session.packs || []) {
      const label = pack.name + ' — ' + (pack.amount / 100).toFixed(2) + ' ' + String(pack.currency || 'usd').toUpperCase();
      const button = node('button', 'plain', label);
      button.type = 'button';
      button.disabled = !pack.available;
      button.onclick = async () => {
        button.disabled = true;
        try {
          const url = await startCheckout(pack.id);
          location.href = url;
        } catch (error) {
          $('account-status').textContent = error.message;
          button.disabled = false;
        }
      };
      packs.append(button);
    }
  } else {
    status.textContent = 'Чтобы создавать видео, войди через Google.';
    settingsLogin.hidden = false;
    if (registerLink) registerLink.hidden = false;
    if (switchAccount) switchAccount.hidden = true;
    logoutButton.hidden = true;
    packs.hidden = true;
    packs.replaceChildren();
    const ownerLink = $('owner-costs-link');
    if (ownerLink) ownerLink.hidden = true;
  }
  renderPayments();
  renderAssistant();
}
let assistantUrl = '';
let assistantToken = '';
let assistantTokenId = '';
let assistantTokenPromise = null;
let assistantKind = '';
let assistantShow = 0;
function mcpUrl() {
  return assistantUrl || (location.origin + '/mcp');
}
function bearerSnippet(url, token) {
  return 'Add a remote MCP server named klarraum-video-studio with URL ' + url + ' and header Authorization: Bearer ' + token;
}
function jsonSnippet(url, token) {
  return JSON.stringify({mcpServers: {'klarraum-video-studio': {url, headers: {Authorization: 'Bearer ' + token}}}}, null, 2);
}
function copyButton(label, text) {
  const button = node('button', 'plain', label);
  button.type = 'button';
  button.onclick = async () => {
    const value = typeof text === 'function' ? text() : text;
    try {
      if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(value);
      else throw new Error('clipboard');
    } catch {
      const area = document.createElement('textarea');
      area.value = value;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.append(area);
      area.focus();
      area.select();
      try { document.execCommand('copy'); } catch { /* The snippet stays on screen so it can be selected. */ }
      area.remove();
    }
    const previous = button.textContent;
    button.textContent = 'Скопировано';
    setTimeout(() => { button.textContent = previous; }, 1400);
  };
  return button;
}
function snippetBlock(text) {
  const pre = node('pre', 'snippet');
  pre.textContent = text;
  return pre;
}
async function ensureAssistantToken(name) {
  if (assistantToken) return {token: assistantToken, id: assistantTokenId};
  if (!assistantTokenPromise) {
    assistantTokenPromise = createAssistantToken(name).then(created => {
      assistantToken = created.token || '';
      assistantTokenId = created.id || '';
      return {token: assistantToken, id: assistantTokenId};
    }).finally(() => { assistantTokenPromise = null; });
  }
  const created = await assistantTokenPromise;
  await loadAssistantTokens();
  return created;
}
function oauthSteps(kind) {
  const url = mcpUrl();
  const note = node('p', '', 'Вставка в чат сама по себе ничего не подключит. Сервер добавляется в настройках. Токен не нужен: вход через Google.');
  const steps = kind === 'claude' ? [
    'Открой Customize → Connectors. На плане Team или Enterprise владелец добавляет коннектор в Organization settings → Connectors.',
    'Нажми Add. Наведи на Custom и выбери Web.',
    'Имя: Klarraum Video Studio. Вставь адрес сервера и нажми Continue.',
    'Проверь определённую авторизацию и нажми Continue.',
    'Authentication: Sign in now или Sign in when needed.',
    'OAuth client: Register automatically или Use Claude’s published identity (Recommended).',
    'Нажми Add. Войди через Google и нажми «Разрешить».',
  ] : [
    'Открой Plugins в ChatGPT на сайте.',
    'Нажми плюс, затем Add custom MCP server.',
    'Имя: Klarraum Video Studio. В Connection вставь адрес сервера.',
    'Authentication: OAuth.',
    'Подтверди предупреждение: I understand and want to continue.',
    'Нажми Create as a plugin и установи плагин.',
    'В чате набери @ и выбери плагин. Откроется Klarraum: войди через Google и нажми «Разрешить».',
  ];
  const list = document.createElement('ol');
  for (const step of steps) list.append(node('li', '', step));
  return [note, snippetBlock(url), copyButton('Копировать адрес', url), list];
}
function tokenPanels(url, token, lead) {
  const chat = bearerSnippet(url, token);
  const config = jsonSnippet(url, token);
  return [
    node('p', '', lead),
    node('p', '', 'Токен показан один раз. Если закроешь окно, создай подключение заново.'),
    snippetBlock(chat),
    copyButton('Копировать текст', chat),
    node('p', '', 'Или просто передай адрес и войди через Google:'),
    snippetBlock(url),
    copyButton('Копировать адрес', url),
    node('p', '', 'JSON для Cursor и других клиентов:'),
    snippetBlock(config),
    copyButton('Копировать JSON', config),
  ];
}
function forgetAssistantToken() {
  assistantToken = '';
  assistantTokenId = '';
}
async function showAssistant(kind) {
  const ticket = ++assistantShow;
  assistantKind = kind;
  const panel = $('assistant-panel');
  for (const button of document.querySelectorAll('.assistant-picks button')) {
    button.setAttribute('aria-pressed', String(button.dataset.assistant === kind));
  }
  panel.hidden = false;
  const still = () => ticket === assistantShow && assistantKind === kind;
  if (kind === 'chatgpt' || kind === 'claude') {
    panel.replaceChildren(...oauthSteps(kind));
    return;
  }
  panel.replaceChildren(node('p', '', 'Готовлю…'));
  try {
    const created = await ensureAssistantToken(kind === 'grok' ? 'Grok Bot' : 'Other');
    if (!still()) return;
    const url = mcpUrl();
    const lead = kind === 'grok'
      ? 'Скопируй текст и вставь его в чат Grok Bot.'
      : 'Скопируй текст в чат своего бота или вставь JSON в конфиг MCP.';
    panel.replaceChildren(...tokenPanels(url, created.token, lead));
  } catch (error) {
    if (!still()) return;
    panel.replaceChildren(node('p', '', error.message || 'Не удалось создать токен.'));
  }
}
function renderAssistant() {
  const box = $('assistant-connect');
  if (!box) return;
  if (!session.user) {
    box.hidden = true;
    forgetAssistantToken();
    assistantKind = '';
    assistantShow += 1;
    return;
  }
  box.hidden = false;
  if (!box.dataset.ready) {
    box.dataset.ready = '1';
    for (const button of box.querySelectorAll('.assistant-picks button')) {
      button.onclick = () => showAssistant(button.dataset.assistant);
    }
  }
  loadAssistantTokens().catch(() => {});
}
async function loadAssistantTokens() {
  const list = $('mcp-token-list');
  if (!list || !session.user) return;
  const data = await listAssistantTokens();
  if (data.mcpUrl) assistantUrl = data.mcpUrl;
  list.replaceChildren();
  if (!data.tokens.length) {
    list.append(node('p', '', 'Активных токенов нет'));
    return;
  }
  for (const token of data.tokens) {
    const when = token.createdAt ? new Date(token.createdAt) : null;
    const stamp = when && !Number.isNaN(when.getTime()) ? when.toLocaleDateString('ru-RU') : '';
    const row = node('div', 'token-row');
    row.append(node('span', '', (token.name || 'Токен') + (stamp ? ' · ' + stamp : '')));
    const button = node('button', 'plain', 'Отозвать');
    button.type = 'button';
    button.onclick = async () => {
      try {
        await revokeAssistantToken(token.id);
        if (token.id && token.id === assistantTokenId) {
          forgetAssistantToken();
          assistantShow += 1;
          if (assistantKind === 'grok' || assistantKind === 'other') {
            const panel = $('assistant-panel');
            if (panel) panel.replaceChildren(node('p', '', 'Токен отозван. Нажми кнопку ещё раз, чтобы создать новый.'));
          }
        }
        await loadAssistantTokens();
      } catch (error) { announce(error.message); }
    };
    row.append(button);
    list.append(row);
  }
}
function renderPayments() {
  const box = $('payment-history');
  const list = $('payment-list');
  if (!box || !list) return;
  if (!session.user) {
    box.hidden = true;
    list.replaceChildren();
    return;
  }
  box.hidden = false;
  list.replaceChildren();
  const payments = session.payments || [];
  if (!payments.length) {
    list.append(node('p', '', 'Платежей пока нет'));
    return;
  }
  for (const payment of payments) {
    const when = payment.date ? new Date(payment.date) : null;
    const stamp = when && !Number.isNaN(when.getTime())
      ? when.toLocaleString('ru-RU', {timeZone: 'Europe/Berlin', dateStyle: 'short', timeStyle: 'short'})
      : '';
    const amount = (Number(payment.amount) / 100).toFixed(2) + ' ' + String(payment.currency || 'usd').toUpperCase();
    const suffix = payment.sessionSuffix ? ' · ' + payment.sessionSuffix : '';
    const text = (payment.pack || 'Пакет') + ' — ' + creditsLabel(payment.credits) + ' — ' + amount + (stamp ? ' · ' + stamp : '') + suffix;
    list.append(node('p', '', text));
  }
}
async function refreshSession() {
  try {
    const data = await getMe();
    session = {user: data.user || null, credits: data.credits || 0, unlimited: Boolean(data.unlimited || (data.user && data.user.unlimited)), packs: data.packs || [], payments: []};
    if (session.user) {
      try { session.payments = await listPayments(); }
      catch { session.payments = []; }
    }
  } catch {
    session = {user: null, credits: 0, unlimited: false, packs: [], payments: []};
  }
  renderAccount();
}
$('logout-button').onclick = async () => {
  try {
    await logout();
    session = {user: null, credits: 0, unlimited: false, packs: session.packs || [], payments: []};
    renderAccount();
    location.assign('/');
  } catch (error) { announce(error.message); }
};
$('account-user').onclick = openAccount;

async function initialize() {
  setDurationChip();
  setMode(selectedMode);
  await refreshSession();
  if (session.user) refreshAssets().catch(() => {});
  if (!session.user) {
    renderThread();
    return;
  }
  await loadWorkspace();
  try { chatId = sessionStorage.getItem(userKey('video-studio-active-chat')); } catch {}
  if (!currentChat()) chatId = null;
  loadDraft();
  if (['success', 'cancel'].includes(new URLSearchParams(location.search).get('credits'))) {
    try {
      const key = userKey('video-studio-checkout-photo');
      const saved = JSON.parse(sessionStorage.getItem(key));
      sessionStorage.removeItem(key);
      if (saved?.chatId === chatId) {
        if (saved.attachment) setAttachment(saved.attachment);
        if (saved.sourceId) {
          const item = currentChat()?.items?.find(row => row.id === saved.sourceId);
          if (item) selectSource(item);
        }
      }
    } catch { /* The browser may have cleared checkout state. */ }
  }
  if (new URLSearchParams(location.search).get('credits') === 'success') announce('Вернулись из Stripe. Баланс обновится после подтверждения платежа.');
  if (new URLSearchParams(location.search).get('credits') === 'cancel') announce('Оплата отменена.');
  try {
    const allVideos = await refreshVideos();
    adoptServerVideos(allVideos || []);
    const migrationKey = userKey('video-studio-history-migrated');
    if (!read(migrationKey, false)) {
      const knownIds = new Set(chats.flatMap(chat => chat.items.map(item => item.id)));
      for (const oldChat of read('video-studio-demo-chats-v1', [])) {
        const items = oldChat.items.filter(item => videos.has(item.id) && !knownIds.has(item.id));
        if (items.length) chats.push({id: items[0].id, title: chatTitleFromPrompt(items[0].prompt), items});
      }
      saveChats();
      write(migrationKey, true);
    }
  } catch (error) { announce(error.message); }
  renderGallery();
  renderChats();
  renderThread();
  for (const item of chats.flatMap(chat => chat.items)) {
    if (item.kind === 'plan' || item.deleted || videos.has(item.id)) continue;
    track(item.id);
  }
}
setAutonomy(autonomy);
setFilmMode(filmMode);
$('autonomy-plan').onclick = () => { setAutonomy('plan'); setTuneSheet(false); };
$('autonomy-now').onclick = () => { setAutonomy('now'); setTuneSheet(false); };
$('menu-director').onclick = () => {
  setFilmMode(filmMode === 'director' ? 'clip' : 'director');
  setPlusMenu(false);
};
$('burger-director').onclick = () => setFilmMode(filmMode === 'director' ? 'clip' : 'director');
$('burger-templates-toggle').onclick = () => {
  const box = $('burger-templates');
  const open = box.hidden;
  box.hidden = !open;
  $('burger-templates-toggle').setAttribute('aria-expanded', String(open));
};
mountPlanTemplates($('plus-templates'));
mountPlanTemplates($('burger-templates'));
async function refreshAssets() {
  const list = $('asset-list');
  if (!list || !session.user) return;
  try { assets = await listAssets(); }
  catch { assets = []; }
  list.replaceChildren();
  for (const asset of assets) {
    const chip = button(asset.name, () => {
      selectedAsset = selectedAsset?.id === asset.id ? null : asset;
      refreshAssetSelection();
    });
    chip.dataset.id = String(asset.id);
    const remove = button('Удалить', async () => {
      try {
        await deleteAsset(asset.id);
        if (selectedAsset?.id === asset.id) selectedAsset = null;
        await refreshAssets();
      } catch (error) { announce(error.message); }
    });
    const row = node('div', 'video-actions');
    row.append(chip, remove);
    list.append(row);
  }
  if (!assets.length) list.append(node('p', '', 'Материалов пока нет'));
  refreshAssetSelection();
  renderThread();
}
function refreshAssetSelection() {
  for (const chip of document.querySelectorAll('#asset-list button')) {
    chip.setAttribute('aria-pressed', String(selectedAsset && chip.dataset.id === String(selectedAsset.id)));
  }
}
$('asset-add').onclick = () => $('asset-file').click();
$('asset-file').onchange = async () => {
  const file = $('asset-file').files && $('asset-file').files[0];
  $('asset-file').value = '';
  if (!file) return;
  const dataUrl = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error('Не удалось прочитать файл.'));
    reader.readAsDataURL(file);
  });
  try {
    const kind = file.name.toLowerCase().includes('logo') ? 'logo' : 'photo';
    await saveAsset({name: file.name.replace(/\.[^.]+$/, '').slice(0, 80) || 'Фото', kind, dataUrl});
    await refreshAssets();
  } catch (error) { announce(error.message); }
};
initialize().catch(error => announce(error.message));
// Keep an open tab / home-screen app from running yesterday's code: re-check the service worker
// and the server's build id whenever the app comes back to the foreground. A new build reloads
// the page at once, unless a video is being made right now - then a notice with a button waits.
const BUILD = new URL(import.meta.url).searchParams.get('v') || '';
let updateNoticed = false;
function applyUpdate() {
  if (updateNoticed) return;
  if (generationBusy()) {
    updateNoticed = true;
    const bar = node('div', 'update-bar');
    bar.setAttribute('role', 'status');
    bar.append(node('span', '', 'Вышла новая версия приложения.'), button('Обновить', () => location.reload(), 'update-reload'));
    document.body.append(bar);
    return;
  }
  updateNoticed = true;
  location.reload();
}
async function checkBuild(registration) {
  try { await registration?.update(); } catch {}
  if (!BUILD || document.visibilityState === 'hidden') return;
  try {
    const res = await fetch('/api/health', {cache: 'no-store'});
    const info = res.ok ? await res.json() : null;
    if (info?.build && info.build !== BUILD) applyUpdate();
  } catch {}
}
if ('serviceWorker' in navigator) {
  const hadController = Boolean(navigator.serviceWorker.controller);
  navigator.serviceWorker.register('./sw.js?v=' + encodeURIComponent(BUILD || 'dev'), {updateViaCache: 'none'}).then(registration => {
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') checkBuild(registration);
    });
    setInterval(() => checkBuild(registration), 5 * 60 * 1000);
    checkBuild(registration);
  }).catch(() => {});
  navigator.serviceWorker.addEventListener('controllerchange', () => { if (hadController) applyUpdate(); });
}
