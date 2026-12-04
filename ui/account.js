import {api} from '/assets/request.js';
import {esc,fmt,humanPhase,shortDate} from '/assets/dossiers.js';

const tokenKey = 'medradar:account-token';
const legacyTokenKey = 'kochradar:account-token';
const token = () => localStorage.getItem(tokenKey) || localStorage.getItem(legacyTokenKey);
const authorization = value => ({Authorization:`Bearer ${value}`});
const jsonHeaders = {'Content-Type':'application/json'};
const loginPanel = document.getElementById('accountLogin');
const workspace = document.getElementById('accountWorkspace');
const sessionStatus = document.getElementById('accountSessionStatus');
const badge = document.getElementById('notificationBadge');
const monitorList = document.getElementById('monitorList');
const notificationList = document.getElementById('notificationList');
const modal = document.getElementById('monitorModal');
const monitorForm = document.getElementById('monitorForm');
const monitorGeographies = {RU:'Россия',US:'США',CN:'Китай',JP:'Япония',EU:'Европа',OTHER:'Другие'};
let accountRequest;
let monitors = [];

function toast(message, kind = 'info') {
  const region = document.getElementById('toastRegion');
  const item = document.createElement('div');
  item.className = `toast toast-${kind}`;
  item.textContent = message;
  region.append(item);
  requestAnimationFrame(() => item.classList.add('is-visible'));
  setTimeout(() => {
    item.classList.remove('is-visible');
    setTimeout(() => item.remove(),180);
  },3200);
}

function showSessionStatus(message = '', kind = '', retry = false) {
  sessionStatus.hidden = !message;
  sessionStatus.classList.toggle('error',kind === 'error');
  sessionStatus.textContent = message;
  if (retry) {
    const button = document.createElement('button');
    button.className = 'btn';
    button.type = 'button';
    button.textContent = 'Повторить';
    button.addEventListener('click',loadAccount);
    sessionStatus.append(button);
  }
}

function showSignedOut(message = '') {
  if (modal.open) modal.close();
  monitors = [];
  badge.hidden = true;
  loginPanel.hidden = false;
  workspace.hidden = true;
  monitorList.replaceChildren();
  notificationList.replaceChildren();
  document.getElementById('matchSection').hidden = true;
  document.getElementById('matchList').replaceChildren();
  showSessionStatus(message);
}

function renderMonitors(items) {
  monitors = items;
  document.getElementById('monitorCount').textContent = `${items.length} / 5`;
  monitorList.innerHTML = items.length ? items.map(monitor => `
    <article class="monitor-card">
      <div><p class="eyebrow">${monitor.active ? 'Активен' : 'Пауза'}</p><h3>${esc(monitor.name)}</h3>
        <p>${esc(monitor.molecule_query || 'Все молекулы')} · ${esc(monitor.phases.map(humanPhase).join(', '))}
          · ${esc(monitor.geographies.map(code => monitorGeographies[code] || code).join(', '))}</p>
        <p class="muted">Цена: ${fmt(monitor.price_rub)} ₽ · найдено: ${fmt(monitor.match_count)} · новых: ${fmt(monitor.new_count)}</p></div>
      <div class="monitor-actions">
        <button class="btn" type="button" data-monitor-action="edit" data-monitor-id="${esc(monitor.id)}">Изменить</button>
        <button class="btn primary" type="button" data-monitor-action="run" data-monitor-id="${esc(monitor.id)}">Проверить сейчас</button>
        <button class="btn" type="button" data-monitor-action="matches" data-monitor-id="${esc(monitor.id)}">Результаты</button>
        <button class="btn" type="button" data-monitor-action="delete" data-monitor-id="${esc(monitor.id)}">Удалить</button>
      </div>
    </article>`).join('') : '<p class="empty">Мониторингов пока нет. Добавьте первый запрос.</p>';
}

function renderNotifications(items) {
  const unread = items.filter(item => item.unread).length;
  badge.hidden = !unread;
  badge.textContent = unread;
  notificationList.innerHTML = items.length ? items.map(item =>
    `<article class="notification-card ${item.unread ? 'is-unread' : ''}"><b>${esc(item.title)}</b><p>${esc(item.body)}</p><small>${shortDate(item.created_at)}</small></article>`
  ).join('') : '<p class="empty">Новых уведомлений пока нет.</p>';
}

function handleExpired(error, value) {
  if (error.status !== 401 || token() !== value) return false;
  localStorage.removeItem(tokenKey);
  showSignedOut('Войдите снова, чтобы открыть личный кабинет.');
  return true;
}

async function loadAccountList(path, target, render, value) {
  target.setAttribute('aria-busy','true');
  try {
    const items = await api('/account' + path,{headers:authorization(value)});
    if (token() === value) render(items);
  } catch (error) {
    if (token() !== value || handleExpired(error,value)) return;
    target.innerHTML = `<div class="empty error" role="alert"><p>${esc(error.message)}</p><button class="btn" type="button">Повторить загрузку</button></div>`;
    target.querySelector('button').addEventListener('click',() => loadAccountList(path,target,render,value));
  } finally {
    target.setAttribute('aria-busy','false');
  }
}

function refreshAccountData(value) {
  return Promise.all([
    loadAccountList('/monitors',monitorList,renderMonitors,value),
    loadAccountList('/notifications',notificationList,renderNotifications,value)
  ]);
}

export async function loadAccount() {
  const value = token();
  if (!value) {
    showSignedOut();
    return;
  }
  if (accountRequest?.token === value) return accountRequest.promise;
  loginPanel.hidden = true;
  showSessionStatus('Загружаем личный кабинет');
  const promise = (async () => {
    try {
      const user = await api('/account',{headers:authorization(value)});
      if (token() !== value) return;
      document.getElementById('accountName').textContent = user.name;
      document.getElementById('accountLoginName').textContent = `Логин: ${user.login}`;
      document.getElementById('accountEmail').textContent = user.email || '';
      workspace.hidden = false;
      showSessionStatus();
      await refreshAccountData(value);
    } catch (error) {
      if (token() !== value || handleExpired(error,value)) return;
      showSessionStatus(error.message,'error',true);
    } finally {
      if (accountRequest?.token === value) accountRequest = null;
    }
  })();
  accountRequest = {token:value,promise};
  return promise;
}

document.querySelector('.auth-switch').addEventListener('click',event => {
  const selected = event.target.closest('[data-auth-mode]');
  if (!selected) return;
  document.querySelectorAll('.auth-switch button').forEach(button => {
    const active = selected === button;
    button.classList.toggle('is-active',active);
    button.setAttribute('aria-pressed',String(active));
    document.getElementById(button.getAttribute('aria-controls')).hidden = !active;
  });
});

for (const [id,path] of [['loginForm','/account/login'],['accountForm','/account']]) {
  document.getElementById(id).addEventListener('submit',async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const status = form.querySelector('.form-status');
    const buttons = [...loginPanel.querySelectorAll('button')];
    const payload = Object.fromEntries(new FormData(form));
    for (const key of ['name','login','email']) {
      if (key in payload) payload[key] = payload[key].trim();
    }
    if (!payload.email) delete payload.email;
    buttons.forEach(button => { button.disabled = true; });
    status.classList.remove('error');
    status.textContent = 'Отправляем данные';
    try {
      const result = await api(path,{method:'POST',headers:jsonHeaders,body:JSON.stringify(payload)});
      localStorage.setItem(tokenKey,result.access_token);
      status.textContent = '';
      form.reset();
      await loadAccount();
      if (!workspace.hidden) document.getElementById('accountName').focus();
    } catch (error) {
      status.classList.add('error');
      status.textContent = error.message;
    } finally {
      buttons.forEach(button => { button.disabled = false; });
    }
  });
}

document.getElementById('accountLogout').addEventListener('click',async event => {
  const button = event.currentTarget;
  const value = token();
  button.disabled = true;
  showSessionStatus('Завершаем сеанс');
  try {
    await api('/account/logout',{method:'POST',headers:authorization(value)});
    if (token() === value) localStorage.removeItem(tokenKey);
    showSignedOut('Вы вышли из личного кабинета.');
    document.querySelector('.auth-switch button.is-active').focus();
  } catch (error) {
    if (!handleExpired(error,value)) showSessionStatus(error.message,'error');
  } finally {
    button.disabled = false;
  }
});

function openMonitorModal(monitor) {
  monitorForm.reset();
  monitorForm.elements.id.value = '';
  monitorForm.querySelector('.form-status').textContent = '';
  monitorForm.querySelector('.form-status').classList.remove('error');
  document.getElementById('monitorModalTitle').textContent = monitor ? 'Изменить мониторинг' : 'Новый мониторинг';
  if (monitor) {
    for (const box of monitorForm.querySelectorAll('[name="phases"],[name="geographies"]')) {
      box.checked = monitor[box.name].includes(box.value);
    }
    for (const key of ['id','name','molecule_query','start_year','end_year','price_rub','cohort_size']) {
      monitorForm.elements[key].value = monitor[key] ?? '';
    }
    monitorForm.elements.access_share.value = monitor.access_share * 100;
    monitorForm.elements.prescription_share.value = monitor.prescription_share * 100;
  }
  modal.showModal();
  monitorForm.elements.name.focus();
}

document.getElementById('newMonitorButton').addEventListener('click',() => openMonitorModal());
for (const id of ['closeMonitorModal','cancelMonitorEdit']) {
  document.getElementById(id).addEventListener('click',() => modal.close());
}

monitorForm.addEventListener('submit',async event => {
  event.preventDefault();
  const value = token();
  const data = Object.fromEntries(new FormData(monitorForm));
  for (const key of ['phases','geographies']) {
    data[key] = [...monitorForm.querySelectorAll(`[name="${key}"]:checked`)].map(box => box.value);
  }
  for (const key of ['start_year','end_year','price_rub','cohort_size']) data[key] = data[key] ? Number(data[key]) : null;
  data.access_share = Number(data.access_share)/100;
  data.prescription_share = Number(data.prescription_share)/100;
  const id = data.id;
  delete data.id;
  const status = monitorForm.querySelector('.form-status');
  const button = monitorForm.querySelector('[type="submit"]');
  button.disabled = true;
  status.classList.remove('error');
  status.textContent = 'Сохраняем';
  try {
    await api(id ? `/account/monitors/${encodeURIComponent(id)}` : '/account/monitors',{
      method:id ? 'PUT' : 'POST',
      headers:{...authorization(value),...jsonHeaders},
      body:JSON.stringify(data)
    });
    modal.close();
    toast('Мониторинг сохранён','success');
    await refreshAccountData(value);
  } catch (error) {
    if (!handleExpired(error,value)) {
      status.textContent = error.message;
      status.classList.add('error');
    }
  } finally {
    button.disabled = false;
  }
});

document.getElementById('textMonitorForm').addEventListener('submit',async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector('button');
  const value = token();
  button.disabled = true;
  toast('Анализируем запрос');
  try {
    await api('/account/monitors/from-text',{
      method:'POST',headers:{...authorization(value),...jsonHeaders},timeout:60000,
      body:JSON.stringify({text:form.elements.text.value})
    });
    form.reset();
    toast('Мониторинг создан','success');
    await refreshAccountData(value);
  } catch (error) {
    if (!handleExpired(error,value)) toast(error.message,'error');
  } finally {
    button.disabled = false;
  }
});

document.getElementById('readNotifications').addEventListener('click',async event => {
  const button = event.currentTarget;
  const value = token();
  button.disabled = true;
  try {
    await api('/account/notifications/read',{method:'POST',headers:authorization(value)});
    await loadAccountList('/notifications',notificationList,renderNotifications,value);
  } catch (error) {
    if (!handleExpired(error,value)) toast(error.message,'error');
  } finally {
    button.disabled = false;
  }
});

monitorList.addEventListener('click',async event => {
  const button = event.target.closest('[data-monitor-action]');
  if (!button) return;
  const {monitorAction:action,monitorId:id} = button.dataset;
  if (action === 'edit') {
    openMonitorModal(monitors.find(monitor => monitor.id === id));
    return;
  }
  if (action === 'delete' && !window.confirm('Удалить мониторинг вместе с его совпадениями и уведомлениями?')) return;
  const value = token();
  const headers = authorization(value);
  const path = `/account/monitors/${encodeURIComponent(id)}`;
  button.disabled = true;
  try {
    if (action === 'run') {
      toast('Проверяем базу');
      const result = await api(path + '/run',{method:'POST',headers,timeout:60000});
      toast(`Проверка завершена. Найдено: ${result.matched ?? result.new}. Новых: ${result.new}`,'success');
    }
    if (action === 'matches') {
      const rows = await api(path + '/matches',{headers});
      if (token() !== value) return;
      const section = document.getElementById('matchSection');
      section.hidden = false;
      document.getElementById('matchList').innerHTML = rows.length ? rows.map(row =>
        `<article class="match-card"><div><b>${esc(row.drug_interventions || row.nct_id)}</b><p>${esc(row.title)}</p><small>${esc(humanPhase(row.phase))} · индекс ${fmt(row.score)}</small></div><a class="btn" href="/report/${encodeURIComponent(row.nct_id)}" target="_blank" rel="noopener">Досье ↗</a></article>`
      ).join('') : '<p class="empty">Совпадений пока нет.</p>';
      section.scrollIntoView();
      return;
    }
    if (action === 'delete') {
      await api(path,{method:'DELETE',headers});
      document.getElementById('matchSection').hidden = true;
      toast('Мониторинг удалён','success');
    }
    if (token() === value) await refreshAccountData(value);
  } catch (error) {
    if (!handleExpired(error,value)) toast(error.message,'error');
  } finally {
    button.disabled = false;
  }
});
