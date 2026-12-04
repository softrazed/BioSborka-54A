import {esc,fmt,humanPhase,humanStatus,sourceLabel} from '/assets/dossiers.js';
import {api} from '/assets/request.js';

const form = document.getElementById('candidateSearch');
const results = document.getElementById('searchResults');
const featured = document.getElementById('featuredWorkspace');
const pageSize = 20;
let debounce;
let currentRequest;
let lastResult;

function cancelRequest() {
  clearTimeout(debounce);
  currentRequest?.controller.abort();
  currentRequest = null;
  results.setAttribute('aria-busy','false');
}

function resetSearch() {
  cancelRequest();
  lastResult = null;
  results.hidden = true;
  results.replaceChildren();
  featured.hidden = false;
}

function showSearch(content) {
  featured.hidden = true;
  results.hidden = false;
  results.innerHTML = content;
}

function searchFormValues() {
  return [...new FormData(form)]
    .map(([key,value]) => [key,value.trim()])
    .filter(([,value]) => value);
}

function renderResults(data, query, offset) {
  if (!data.results.length) {
    const action = offset ? '<button class="btn" type="button" data-search-page="0">К первой странице</button>' : '';
    return `<div class="empty search-empty"><p>Исследований по этому запросу не найдено.</p><p class="muted">Уточните название или измените фильтры.</p>${action}</div>`;
  }
  const end = offset + data.results.length;
  const title = query ? `Результаты по запросу «${esc(query)}»` : 'Результаты по фильтрам';
  return `<div class="section-head"><div><h2>${title}</h2><p class="muted">Исследования ${fmt(offset+1)}–${fmt(end)} из ${fmt(data.total)}</p></div></div>
    <ol class="study-results" start="${offset+1}">${data.results.map(row => {
      const id = row.registry_id || row.nct_id;
      return `<li class="study-result">
        <div><p class="study-source">${esc(sourceLabel(row.source_name))} · ${esc(id)}</p>
        <h3>${esc(row.title || 'Название исследования не указано')}</h3>
        ${row.drug_interventions ? `<p class="study-description">${esc(row.drug_interventions)}</p>` : ''}
        <div class="dossier-meta"><span class="tag tag-blue">${esc(humanPhase(row.phase))}</span><span class="tag tag-teal">${esc(humanStatus(row.status))}</span></div></div>
        <a class="btn" href="/report/${encodeURIComponent(row.nct_id)}" target="_blank" rel="noopener" aria-label="Открыть досье ${esc(id)}">Открыть досье ↗</a>
      </li>`;
    }).join('')}</ol>
    <nav class="search-pagination" aria-label="Страницы поиска">
      <button class="btn" type="button" data-search-page="${Math.max(0,offset-pageSize)}" ${offset ? '' : 'disabled'}>Назад</button>
      <span>Страница ${fmt(1+Math.floor(offset/pageSize))} из ${fmt(Math.ceil(data.total/pageSize))}</span>
      <button class="btn" type="button" data-search-page="${offset+pageSize}" ${end < data.total ? '' : 'disabled'}>Далее</button>
    </nav>`;
}

async function loadSearch(offset = 0, force = false) {
  clearTimeout(debounce);
  if (!form.checkValidity()) return;
  const filters = new URLSearchParams(searchFormValues());
  const from = filters.get('start_year');
  const to = filters.get('end_year');
  if (from && to && Number(from) > Number(to)) {
    cancelRequest();
    showSearch('<div class="empty error" role="alert">Конечный год должен быть не раньше начального.</div>');
    return;
  }
  filters.set('limit',String(pageSize));
  filters.set('offset',String(offset));
  filters.set('diagnostics','false');
  const key = filters.toString();
  if (currentRequest?.key === key) return;
  cancelRequest();
  if (!force && lastResult?.key === key && Date.now() - lastResult.savedAt < 30000) {
    showSearch(lastResult.html);
    return;
  }
  const controller = new AbortController();
  currentRequest = {key,controller};
  results.setAttribute('aria-busy','true');
  showSearch('<div class="loading-state" role="status"><span class="spinner" aria-hidden="true"></span>Ищем исследования</div>');
  try {
    const data = await api('/search?' + key,{signal:controller.signal});
    if (controller.signal.aborted) return;
    const html = renderResults(data,filters.get('q'),offset);
    lastResult = {key,html,savedAt:Date.now()};
    showSearch(html);
  } catch (error) {
    if (controller.signal.aborted) return;
    showSearch(`<div class="empty error" role="alert"><p>${esc(error.message)}</p><button class="btn" type="button" data-search-page="${offset}">Повторить поиск</button></div>`);
  } finally {
    if (currentRequest?.controller === controller) {
      currentRequest = null;
      results.setAttribute('aria-busy','false');
    }
  }
}

form.addEventListener('submit',event => {
  event.preventDefault();
  loadSearch();
});
form.elements.q.addEventListener('input',event => {
  if (event.isComposing) return;
  cancelRequest();
  if (!searchFormValues().length) resetSearch();
  else debounce = setTimeout(loadSearch,300);
});
form.addEventListener('change',event => {
  if (event.target === form.elements.q) return;
  if (!searchFormValues().length) resetSearch();
  else loadSearch();
});
form.addEventListener('reset',resetSearch);
results.addEventListener('click',event => {
  const button = event.target.closest('[data-search-page]');
  if (button) loadSearch(Number(button.dataset.searchPage),true);
});
