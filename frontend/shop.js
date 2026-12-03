const $ = id => document.getElementById(id);
const money = cents => new Intl.NumberFormat('ru', {style: 'currency', currency: 'USD'}).format(cents / 100);
const signIn = '/auth/google?next=%2Fshop';
let account = null;

function element(tag, label) {
  const item = document.createElement(tag);
  if (label) item.textContent = label;
  return item;
}

function link(label, url, className = '') {
  const item = element('a', label);
  item.href = url;
  item.className = className;
  return item;
}

async function api(path, method = 'GET', body) {
  const response = await fetch('/api/shop' + path, {
    method,
    headers: body ? {'Content-Type': 'application/json'} : {},
    body: body ? JSON.stringify(body) : undefined,
    cache: 'no-store',
  });
  const result = await response.json();
  if (!response.ok) {
    throw Object.assign(new Error(result.message || 'Проверь поля и попробуй снова.'), {status: response.status});
  }
  return result;
}

function action(label, handler) {
  const button = element('button', label);
  button.type = 'button';
  button.onclick = async () => {
    button.disabled = true;
    try { await handler(); }
    catch (error) { notify(error.message); }
    finally { button.disabled = false; }
  };
  return button;
}

function notify(message) {
  $('status').textContent = message;
  $('status').scrollIntoView({block: 'nearest'});
}

function pay(kind, id, label) {
  if (!account) return link('Войти для покупки', signIn, 'secondary');
  if (!account.checkoutAvailable) return element('p', 'Оплата пока недоступна.');
  const button = action(label, async () => {
    const {url} = await api('/checkout/' + kind + '/' + encodeURIComponent(id), 'POST');
    location.assign(url);
  });
  button.className = 'primary';
  return button;
}

function download(kind, id) {
  return link('Скачать MP4', '/api/shop/download/' + kind + '/' + encodeURIComponent(id), 'secondary');
}

function renderCatalog(items) {
  $('products').replaceChildren();
  if (!items.length) $('products').append(element('p', 'Здесь появятся готовые ролики после публикации.'));
  for (const product of items) {
    const card = element('article');
    const preview = element('video');
    preview.src = product.preview;
    preview.controls = true;
    preview.playsInline = true;
    preview.preload = 'none';
    const bought = account?.purchases.some(item => item.id === product.id);
    card.append(preview, element('h3', product.title), element('p', product.description),
      element('p', product.license), bought ? download('product', product.id) : pay('product', product.id, 'Купить · ' + money(product.cents)));
    if (account?.owner) {
      card.append(action('Снять с витрины', async () => {
        await api('/owner/products/' + product.id, 'DELETE');
        await refresh();
      }));
    }
    $('products').append(card);
  }
}

function renderAccount() {
  $('login').hidden = Boolean(account);
  $('order-login').hidden = Boolean(account);
  for (const id of ['account-link', 'account', 'order-form']) $(id).hidden = !account;
  $('owner').hidden = !account?.owner;
  if (!account) return;
  $('purchases').replaceChildren(...account.purchases.map(item => {
    const card = element('article');
    card.append(element('h3', item.title), download('product', item.id));
    return card;
  }));
  if (!account.purchases.length) $('purchases').append(element('p', 'Покупок пока нет.'));
  $('orders').replaceChildren(...account.orders.map(order => {
    const card = element('article');
    card.append(element('p', order.brief));
    const status = order.ready ? 'Готов' : order.paid ? 'В работе' : order.cents ? 'Ждёт оплаты' : 'Ждёт оценки';
    card.append(element('strong', status));
    if (order.offer) card.append(element('p', order.offer));
    if (order.ready) card.append(download('order', order.id));
    else if (!order.paid && order.cents) card.append(pay('order', order.id, 'Оплатить · ' + money(order.cents)));
    return card;
  }));
  if (!account.orders.length) $('orders').append(element('p', 'Заказов пока нет.'));
}

function bindForm(form, handler) {
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button');
    button.disabled = true;
    try { await handler(Object.fromEntries(new FormData(form))); }
    catch (error) { notify(error.message); }
    finally { button.disabled = false; }
  };
}

function field(name, label, type = 'text') {
  const wrap = element('label', label);
  const input = element('input');
  input.name = name;
  input.type = type;
  input.required = true;
  if (type === 'number') { input.min = '1'; input.step = '.01'; }
  wrap.append(input);
  return wrap;
}

async function renderOwner() {
  const [orders, response] = await Promise.all([api('/owner/orders'), fetch('/api/videos')]);
  const videos = response.ok ? await response.json() : [];
  const ready = videos.filter(video => video.state === 'done' && video.url);
  $('video-choices').replaceChildren(...ready.map(video => new Option(video.prompt || video.id, video.id)));
  $('owner-orders').replaceChildren();
  if (!orders.length) $('owner-orders').append(element('p', 'Новых заявок пока нет.'));
  for (const order of orders) {
    const card = element('article');
    card.append(element('h3', order.email), element('p', order.brief));
    if (order.reference) card.append(link('Открыть пример', order.reference));
    if (order.offer) card.append(element('p', order.offer + ' · ' + money(order.cents)));
    if (!order.cents || (order.paid && !order.video_id)) {
      const form = element('form');
      const delivery = Boolean(order.paid);
      if (delivery) {
        const label = element('label', 'Готовый ролик');
        const choices = $('video-choices').cloneNode(true);
        choices.removeAttribute('id');
        label.append(choices);
        form.append(label);
      } else {
        form.append(field('price', 'Цена, USD', 'number'), field('offer', 'Срок и условия'));
      }
      form.append(element('button', delivery ? 'Передать покупателю' : 'Предложить цену'));
      bindForm(form, async data => {
        const body = delivery ? {video_id: data.video_id} : {cents: Math.round(Number(data.price) * 100), offer: data.offer};
        await api('/owner/orders/' + order.id + (delivery ? '/delivery' : '/offer'), 'PUT', body);
        await refresh();
      });
      card.append(form);
    } else card.append(element('p', order.video_id ? 'Видео передано' : 'Ожидает оплаты'));
    $('owner-orders').append(card);
  }
}

async function refresh() {
  const [products, current] = await Promise.all([api('/catalog'), api('/account').catch(error => {
    if (error.status !== 401) throw error;
    return null;
  })]);
  account = current;
  renderCatalog(products);
  renderAccount();
  if (account?.owner) await renderOwner();
}

bindForm($('order-form'), async data => {
  await api('/orders', 'POST', {brief: data.brief, reference: data.reference || null});
  $('order-form').reset();
  await refresh();
  notify('Заявка отправлена. Предложение появится в «Моих заказах».');
});

bindForm($('product-form'), async data => {
  const {price, ...product} = data;
  await api('/owner/products', 'POST', {...product, cents: Math.round(Number(price) * 100)});
  $('product-form').reset();
  await refresh();
  notify('Ролик опубликован.');
});

if (new URLSearchParams(location.search).get('payment') === 'returned') {
  $('status').textContent = 'Проверяем оплату. Ссылка появится в кабинете после подтверждения Stripe.';
}
refresh().catch(error => notify(error.message));
