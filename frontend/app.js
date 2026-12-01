import {generate, getStatus, getVideo, listVideos, deleteVideo} from './api.js';

const $ = id => document.getElementById(id);
const CHAT_KEY = 'video-studio-demo-chats-v1';
const THEME_KEY = 'video-studio-demo-theme';
const desktop = matchMedia('(min-width: 900px)');
const color = matchMedia('(prefers-color-scheme: dark)');
const activeJobs = new Map();
let videos = new Map();
let chats = read(CHAT_KEY, [{id:'demo', title:'Утро у кирпичной пекарни',
  items:[{id:'demo-bakery', prompt:'Утро у кирпичной пекарни', seconds:5}]}]);
if (!Array.isArray(chats)) chats = [];
let chatId = null, attachment = null, pending = false, removalId = null;
let theme = read(THEME_KEY, 'system');
try { chatId = sessionStorage.getItem('video-studio-active-chat'); } catch {}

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
  if (event.key === 'Escape' && !document.querySelector('dialog[open]') && !desktop.matches && $('shell').classList.contains('menu-open')) {
    setMenu(false);
    $('menu-button').focus();
  }
});
$('settings-button').onclick = () => $('settings').showModal();

function currentChat() { return chats.find(chat => chat.id === chatId); }
function saveChats() { write(CHAT_KEY, chats); }
function showChat(id) {
  chatId = id;
  try {
    if (id) sessionStorage.setItem('video-studio-active-chat', id);
    else sessionStorage.removeItem('video-studio-active-chat');
  } catch {}
  if (!desktop.matches) setMenu(false);
  renderThread();
  renderChats();
  scrollTo({top:document.documentElement.scrollHeight, behavior:'instant'});
}
$('new-chat').onclick = () => {
  showChat(null);
  setAttachment(null);
  $('prompt').value = '';
  $('prompt').focus();
};
$('examples').onclick = event => {
  if (event.target.tagName !== 'BUTTON') return;
  $('prompt').value = event.target.textContent;
  $('prompt').focus();
};

function renderChats() {
  const list = $('chats');
  list.replaceChildren();
  if (!chats.length) list.append(node('li', 'empty', 'Пока нет чатов'));
  for (const chat of chats) {
    const row = node('li');
    const control = button(chat.title, () => showChat(chat.id), 'chat-item');
    control.setAttribute('aria-current', String(chat.id === chatId));
    row.append(control);
    list.append(row);
  }
}

function openMedia(video, image = false) {
  const content = $('viewer-content');
  const viewer = $('viewer');
  const item = node(image ? 'img' : 'video');
  if (image) { item.src = video.imageUrl; item.alt = 'Первый кадр'; }
  else {
    item.src = video.url;
    item.poster = video.poster;
    item.autoplay = true;
    item.controls = true;
    item.playsInline = true;
  }
  content.replaceChildren(item);
  viewer.showModal();
}
$('close-viewer').onclick = () => $('viewer').close();
$('viewer').onclose = () => $('viewer-content').replaceChildren();

function poster(video, image = false) {
  const preview = node('div', 'media');
  const thumb = node('img');
  thumb.src = image ? video.imageUrl : video.poster;
  thumb.alt = image ? 'Первый кадр пекарни' : 'Превью ролика';
  thumb.loading = 'lazy';
  const play = button('', () => openMedia(video, image), 'play');
  play.setAttribute('aria-label', image ? 'Открыть картинку на весь экран' : 'Воспроизвести на весь экран');
  if (!image) {
    const circle = node('span');
    circle.append(icon('play'));
    play.append(circle);
  }
  preview.append(thumb, play);
  return preview;
}
function download(video) {
  const link = node('a', '', 'Скачать');
  link.href = video.downloadUrl;
  link.download = 'video-studio-demo.mp4';
  return link;
}
function renderGallery() {
  const gallery = $('gallery');
  gallery.replaceChildren();
  if (!videos.size) gallery.append(node('p','empty','Готовых видео пока нет.'));
  for (const video of videos.values()) {
    const card = node('article');
    const title = node('p','gallery-title',video.prompt);
    title.title = video.prompt;
    const actions = node('div','video-actions');
    const remove = button('Удалить', () => {
      removalId = video.id;
      const confirmation = $('confirm-delete');
      confirmation.returnValue = 'cancel';
      confirmation.showModal();
    });
    remove.setAttribute('aria-label', 'Удалить видео «' + video.prompt + '»');
    actions.append(download(video), remove);
    card.append(poster(video), title, actions);
    gallery.append(card);
  }
}
async function refreshVideos() {
  videos = new Map((await listVideos()).map(video => [video.id, video]));
  renderGallery();
}

$('confirm-delete').onclose = async () => {
  const id = removalId;
  removalId = null;
  if ($('confirm-delete').returnValue !== 'delete' || !id) return;
  try {
    await deleteVideo(id);
    for (const chat of chats) chat.items = chat.items.filter(item => item.id !== id);
    chats = chats.filter(chat => chat.items.length);
    if (!currentChat()) chatId = null;
    saveChats();
    await refreshVideos();
    renderChats();
    renderThread();
    announce('Видео удалено.');
  } catch (error) { announce(error.message); }
};

function renderThread() {
  const thread = $('thread');
  const chat = currentChat();
  $('welcome').hidden = Boolean(chat?.items.length);
  thread.replaceChildren();
  for (const item of chat?.items || []) {
    const user = node('article','message user');
    user.append(node('p','',item.prompt));
    if (item.image) {
      const photo = node('img');
      photo.src = item.image;
      photo.alt = 'Прикреплённое фото';
      user.append(photo);
    }
    const answer = node('article','message assistant');
    const video = videos.get(item.id);
    const status = activeJobs.get(item.id);
    if (video) {
      const actions = node('div','video-actions');
      actions.append(download(video), button('Переделать', () => remake(item)), button('Удлинить', () => remake(item, 5)));
      if (item.seconds >= 20) actions.lastElementChild.disabled = true;
      answer.append(node('p','','Видео готово · демо'), poster(video), actions);
      const still = node('details');
      still.append(node('summary','','Первый кадр'), poster(video, true));
      answer.append(still);
    } else if (status?.error) {
      answer.append(node('p','',status.error));
    } else {
      const waiting = node('div','generation');
      const mascot = node('img','mascot');
      mascot.src = 'assets/mascot.svg'; mascot.alt = ''; mascot.width = mascot.height = 37;
      waiting.append(mascot, node('p','',status?.message || 'Придумываю сцену'));
      answer.append(waiting);
    }
    thread.append(user,answer);
  }
  document.body.classList.toggle('generating', [...activeJobs.values()].some(status => !status.error));
}
async function track(id) {
  if (activeJobs.has(id)) return;
  activeJobs.set(id, {message:'Придумываю сцену'});
  renderThread();
  try {
    for (;;) {
      const status = await getStatus(id);
      if (status.state === 'done') {
        const video = await getVideo(id);
        if (!video) throw new Error('Видео пока недоступно.');
        activeJobs.delete(id);
        await refreshVideos();
        renderThread();
        return;
      }
      if (activeJobs.get(id)?.message !== status.message) {
        activeJobs.set(id, status);
        renderThread();
      }
      await new Promise(resolve => setTimeout(resolve, 300));
    }
  } catch (error) {
    activeJobs.set(id, {error:error.message});
    renderThread();
  }
}
async function send(prompt, seconds, image, target = chatId) {
  const result = await generate(prompt, seconds, image);
  let chat = chats.find(row => row.id === target);
  if (!chat) {
    chat = {id:result.id,title:prompt,items:[]};
    chats.unshift(chat);
  }
  chat.items.push({id:result.id,prompt,seconds,image});
  saveChats();
  if (chatId === target) showChat(chat.id);
  else renderChats();
  track(result.id);
}
function remake(item, extra = 0) {
  const seconds = Math.min(20, item.seconds + extra);
  announce(extra ? 'Запрошена длительность ' + seconds + ' с. В демо используется образец.' : '');
  send(item.prompt, seconds, item.image).catch(error => announce(error.message));
}
$('composer').onsubmit = async event => {
  event.preventDefault();
  const prompt = $('prompt').value.trim();
  if (pending || !prompt) return;
  pending = true;
  $('send').disabled = true;
  announce();
  try {
    await send(prompt, 5, attachment?.url || null);
    if ($('prompt').value.trim() === prompt) $('prompt').value = '';
    setAttachment(null);
  } catch (error) { announce(error.message); }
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
$('attach').onclick = () => $('photo').click();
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
let speech;
if (Speech) {
  speech = new Speech();
  speech.lang = 'ru-RU';
  speech.onstart = () => { $('mic').setAttribute('aria-pressed','true'); announce('Слушаю…'); };
  speech.onend = () => {
    $('mic').setAttribute('aria-pressed','false');
    if ($('notice').textContent === 'Слушаю…') announce();
  };
  speech.onerror = () => announce('Голосовой ввод недоступен. Проверь разрешение на микрофон.');
  speech.onresult = event => {
    const prompt = $('prompt');
    const text = event.results[event.resultIndex][0].transcript;
    prompt.value = [prompt.value.trim(), text].filter(Boolean).join(' ').slice(0,4000);
    prompt.focus();
  };
}
$('mic').onclick = () => {
  if (!speech) { announce('Этот браузер не поддерживает голосовой ввод.'); return; }
  try {
    if ($('mic').getAttribute('aria-pressed') === 'true') speech.stop();
    else speech.start();
  } catch { announce('Не удалось запустить микрофон.'); }
};

async function initialize() {
  await refreshVideos();
  renderChats();
  renderThread();
  for (const item of chats.flatMap(chat => chat.items)) {
    if (!videos.has(item.id)) track(item.id);
  }
}
initialize().catch(error => announce(error.message));
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('./sw.js').catch(() => {});
}
