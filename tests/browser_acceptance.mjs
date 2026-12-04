import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import {mkdir} from 'node:fs/promises';
import {createRequire} from 'node:module';
import {join} from 'node:path';

const {chromium} = createRequire(import.meta.url)('playwright-core');
const base = process.env.RADAR_TEST_BASE_URL;
assert(base && new URL(base).hostname === '127.0.0.1', 'Set RADAR_TEST_BASE_URL to a loopback server backed by a test database');
const capture = process.env.RADAR_SCREENSHOTS;
if (capture) await mkdir(capture, {recursive:true});

const browser = await chromium.launch({
  executablePath:process.env.RADAR_BROWSER_EXECUTABLE,
  headless:true,
});
const context = await browser.newContext({viewport:{width:1440,height:960}});
const page = await context.newPage();
const exceptions = [];
page.on('pageerror',error => exceptions.push(String(error)));
const dossierId = 'NCT03337087';
const searchInput = page.locator('#dSearch');

try {
  await page.goto(base);
  await page.locator('#eventsWrap tbody tr').first().waitFor();
  assert.equal(await page.locator('#releaseStats').evaluate(details => details.open),false);
  await page.getByRole('link',{name:'Источники Японии и Китая'}).click();
  await page.locator('#official-sources').waitFor();
  await page.waitForFunction(() => !document.querySelector('[data-source-status="umin"]').textContent.includes('Загружаем'));
  assert(new URL(page.url()).hash === '#official-sources');
  assert.equal(await page.getByRole('link',{name:'Документация API ↗'}).getAttribute('href'),'/docs');
  assert((await page.request.get(base + '/docs')).ok());
  console.log('Выпуск, переход к официальным источникам и /docs');

  await page.getByRole('button',{name:'Досье кандидатов'}).click();
  await page.waitForFunction(() => document.querySelectorAll('#candidateRail button[data-candidate-id]').length === 10);
  const featured = page.locator('#candidateRail button[data-candidate-id]').nth(1);
  const selected = await featured.getAttribute('data-candidate-id');
  await featured.click();
  await page.locator(`#featuredWrap [data-dossier-id="${selected}"]`).waitFor();
  let requests = 0;
  let duplicateDossiers = 0;
  const countSearch = request => {
    if (new URL(request.url()).pathname === '/api/search') requests++;
    if (request.url().endsWith(`/api/studies/${selected}/full-dossier`)) duplicateDossiers++;
  };
  page.on('request',countSearch);
  await page.getByRole('button',{name:'Проверяемость'}).click();
  await page.getByRole('button',{name:'Досье кандидатов'}).click();
  await featured.click();
  await searchInput.pressSequentially(dossierId,{delay:30});
  await page.locator('#searchResults .study-result').waitFor();
  assert.equal(await page.locator('#searchResults .study-result').count(),1);
  assert.equal(requests,1);
  assert.equal(duplicateDossiers,0);
  page.off('request',countSearch);
  if (capture) {
    await page.locator('#tab-dossiers').screenshot({path:join(capture,'search.png')});
  }
  const reportPromise = context.waitForEvent('page');
  await page.locator('#searchResults').getByRole('link',{name:`Открыть досье ${dossierId}`}).click();
  const report = await reportPromise;
  await report.setViewportSize({width:1140,height:600});
  await report.locator(`[data-dossier-id="${dossierId}"]`).waitFor();
  const source = report.getByRole('link',{name:/Открыть первоисточник/}).first();
  const officialUrl = await source.getAttribute('href');
  assert.equal(officialUrl,`https://clinicaltrials.gov/study/${dossierId}`);
  const citation = report.locator('.source-mark').first();
  await citation.click();
  await report.waitForFunction(() => !!document.querySelector('.source-mark[aria-expanded="true"]'));
  if (capture) {
    await report.evaluate(() => window.scrollTo({top:0,behavior:'instant'}));
    await report.screenshot({path:join(capture,'dossier.png')});
  }
  const calculation = report.locator('[data-section="rf_demand"]');
  await calculation.getByRole('spinbutton',{name:'Доступ к терапии, %'}).fill('0');
  await calculation.getByRole('button',{name:'Пересчитать'}).click();
  await calculation.locator('.calc-metrics strong').nth(1).getByText('0 млн ₽',{exact:true}).waitFor();
  const sourcePromise = context.waitForEvent('page');
  await source.click();
  const official = await sourcePromise;
  try {
    await official.waitForURL(officialUrl,{timeout:15000});
    const response = await context.request.get(officialUrl,{timeout:15000});
    console.log(`Первоисточник ClinicalTrials.gov открылся, HTTP ${response.status()}`);
    assert(response.ok(),`Official source returned HTTP ${response.status()}`);
  } finally {
    await official.close();
  }
  await report.close();
  console.log('Топ-10, быстрый поиск по ID, цитата, переход к досье и расчёт с нулевым доступом');

  await searchInput.fill('oncology cancer');
  await page.locator('#candidateSearch select[name="phase"]').selectOption('PHASE2');
  await page.locator('#candidateSearch select[name="geography"]').selectOption('US');
  await page.locator('#searchResults .study-result').first().waitFor();
  await page.getByRole('button',{name:'Далее',exact:true}).click();
  await page.getByText('Страница 2 из',{exact:false}).waitFor();
  await searchInput.fill('noresult' + randomUUID().replaceAll('-',''));
  await page.getByText('Исследований по этому запросу не найдено.').waitFor();
  await page.route('**/api/search?**',route => route.fulfill({status:503,contentType:'application/json',body:'{}'}));
  await searchInput.fill('temporary outage');
  await page.getByRole('button',{name:'Повторить поиск'}).waitFor();
  await page.unroute('**/api/search?**');
  await searchInput.fill(dossierId);
  await page.locator('#searchResults .study-result').waitFor();
  console.log('Фильтры и пагинация, пустая выдача, ошибка поиска и восстановление');

  const states = await context.newPage();
  const featuredRoute = '**/api/featured-candidates?**';
  const dossierRoute = /\/api\/studies\/[^/]+\/full-dossier$/;
  const unavailable = route => route.fulfill({status:503,contentType:'application/json',body:'{}'});
  await states.route(featuredRoute,unavailable);
  await states.goto(base + '/?tab=dossiers');
  const retryTop = states.locator('#candidateRail').getByRole('button',{name:'Повторить',exact:true});
  await retryTop.waitFor();
  await states.unroute(featuredRoute);
  await states.route(dossierRoute,unavailable);
  await retryTop.click();
  const retryDossier = states.locator('#featuredWrap').getByRole('button',{name:'Повторить загрузку'});
  await retryDossier.waitFor();
  await states.unroute(dossierRoute);
  await retryDossier.click();
  await states.locator('#featuredWrap .dossier-card').waitFor();
  await states.route(featuredRoute,route => route.fulfill({json:[]}));
  await states.reload();
  await states.getByText('Пока нет подходящих кандидатов.').waitFor();
  await states.goto(base + '/report/NCT00000000');
  await states.locator('#reportRoot [role="alert"]').waitFor();
  await states.close();
  console.log('Ошибки и повторная загрузка топ-10 и досье, пустой рейтинг и отсутствующая карточка');

  await page.getByRole('button',{name:'Личный кабинет'}).click();
  const denied = await page.request.get(base + '/api/account/monitors');
  assert.equal(denied.status(),401);
  await page.getByRole('button',{name:'Регистрация',exact:true}).click();
  const accountForm = page.locator('#accountForm');
  const login = 'радаp.test-' + randomUUID().slice(0,8);
  const password = 'Test-' + randomUUID();
  await accountForm.getByLabel('Имя',{exact:true}).fill('Проверка кабинета');
  await accountForm.getByLabel('Логин',{exact:true}).fill(login);
  await accountForm.getByLabel('Пароль',{exact:true}).fill(password);
  await accountForm.getByRole('button',{name:'Создать кабинет'}).click();
  await page.locator('#accountWorkspace').waitFor();
  await page.reload();
  await page.locator('#accountWorkspace').waitFor();
  assert.equal(await page.locator('#accountName').textContent(),'Проверка кабинета');
  await page.getByRole('button',{name:'Добавить вручную'}).click();
  const monitor = page.locator('#monitorForm');
  await monitor.getByLabel('Название мониторинга').fill('Ночной тест');
  await monitor.getByLabel('Молекула или показание').fill('rucaparib');
  await monitor.getByRole('button',{name:'Сохранить'}).click();
  await page.locator('#monitorList').getByText('Ночной тест').waitFor({timeout:20000});
  const oldToken = await page.evaluate(() => localStorage.getItem('kochradar:account-token'));
  await page.locator('#accountLogout').click();
  await page.locator('#accountLogin').waitFor();
  const revoked = await page.request.get(base + '/api/account',{headers:{Authorization:`Bearer ${oldToken}`}});
  assert.equal(revoked.status(),401);
  await page.locator('[data-auth-mode="login"]').click();
  const loginForm = page.locator('#loginForm');
  await loginForm.getByLabel('Логин',{exact:true}).fill(login);
  await loginForm.getByLabel('Пароль',{exact:true}).fill(password);
  await loginForm.getByRole('button',{name:'Войти',exact:true}).click();
  await page.locator('#monitorList').getByText('Ночной тест').waitFor({timeout:20000});
  console.log('Регистрация, сохранение сеанса, мониторинг, отзыв токена и повторный вход');

  await page.getByRole('button',{name:'Генератор',exact:true}).click();
  await page.getByLabel('NCT ID').fill(dossierId);
  await page.getByRole('button',{name:'Сгенерировать'}).click();
  await page.locator(`#genResult [data-dossier-id="${dossierId}"]`).waitFor({timeout:30000});
  console.log('Генератор строит досье при недоступности модели');

  for (const width of [390,1440]) {
    await page.setViewportSize({width,height:900});
    for (const tab of ['release','dossiers','methodology','generator','account']) {
      await page.locator(`[data-tab="${tab}"]`).click();
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `Page overflow: ${tab} at ${width}px`);
    }
  }
  assert.deepEqual(exceptions,[]);
  console.log('390 и 1440 px, без прокрутки всей страницы и необработанных ошибок JavaScript');
} finally {
  await browser.close();
}
