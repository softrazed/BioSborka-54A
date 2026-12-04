// Records a loopback MedRadar instance backed by a disposable database.
// Requires Node.js, Playwright 1.65+, Chromium and FFmpeg on PATH.
// RADAR_DEMO_URL=http://127.0.0.1:7000 node scripts/record-demo.mjs
import assert from 'node:assert/strict';
import { copyFile, mkdir, mkdtemp, readdir, rm } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { randomUUID } from 'node:crypto';
import { join } from 'node:path';
const { chromium } = createRequire(import.meta.url)('playwright');

const baseUrl = new URL(process.env.RADAR_DEMO_URL || 'http://127.0.0.1:7000');
assert(baseUrl.protocol === 'http:' && baseUrl.hostname === '127.0.0.1', 'Run against a loopback server and a disposable database.');
const base = baseUrl.origin;
const output = fileURLToPath(new URL('../report/', import.meta.url));
execFileSync('ffmpeg', ['-version'], {stdio: 'ignore'});
const work = await mkdtemp(join(tmpdir(), 'medradar-demo-'));
const viewport = { width: 1600, height: 900 };
const study = 'NCT03840200';
const sceneNames = ['release', 'search', 'dossier', 'economics', 'monitoring', 'methodology'];
const durations = [4.1, 5, 5, 6.3, 5.1, 4.5];
await mkdir(join(work, 'shots'), { recursive: true });
await mkdir(join(work, 'clips'), { recursive: true });

const browser = await chromium.launch({ headless: true });
const context = await browser.newContext({ viewport, locale: 'ru-RU' });
await context.route('**/*', route => {
  const url = new URL(route.request().url());
  return url.origin === base || url.protocol === 'data:' ? route.continue() : route.abort();
});
const page = await context.newPage();
page.setDefaultTimeout(7500);
page.on('pageerror', error => console.error('Page error:', error.message));

const snap = async name => {
  await page.evaluate(() => document.getElementById('medradar-demo-caption')?.classList.add('hide'));
  await page.screencast.hideActions();
  try {
    await page.screenshot({path: join(work, 'shots', name + '.png'), animations: 'disabled', timeout: 8000});
  } finally {
    await page.evaluate(() => document.getElementById('medradar-demo-caption')?.classList.remove('hide'));
  }
};

async function caption(label, title, scene) {
  await page.evaluate(({label, title, scene}) => {
    document.getElementById('medradar-demo-caption')?.remove();
    const card = document.createElement('div');
    card.id = 'medradar-demo-caption';
    const style = document.createElement('style');
    style.textContent = [
      '#medradar-demo-caption{position:fixed;left:28px;bottom:24px;z-index:2147483645;display:flex;align-items:center;gap:15px;pointer-events:none;color:#fff4ec;background:#391226;border-radius:17px;padding:13px 22px 14px 14px;border:1px solid #a85874;box-shadow:0 12px 30px #33112245;font-family:Arial,sans-serif;animation:radar-in .28s ease-out both}',
      '#medradar-demo-caption img{width:44px;height:44px;display:block}',
      '#medradar-demo-caption small{display:block;color:#f3b4ca;font-size:12px;line-height:16px;font-weight:700;letter-spacing:1.55px}',
      '#medradar-demo-caption strong{display:block;font-size:24px;line-height:29px;font-weight:700;margin:3px 0 0}',
      '#medradar-demo-caption.hide{display:none}',
      '#medradar-demo-caption .bars{display:flex;gap:4px;margin-left:10px;align-self:end;margin-bottom:4px}',
      '#medradar-demo-caption .bars i{width:10px;height:3px;border-radius:2px;background:#754a60}',
      '#medradar-demo-caption .bars i.active{background:#ffcc9a}',
      '@keyframes radar-in{from{transform:translateY(12px);opacity:0}to{transform:translateY(0);opacity:1}}',
    ].join('');
    const icon = document.createElement('img');
    icon.src = '/assets/logo.svg';
    icon.alt = '';
    const words = document.createElement('div');
    const overline = document.createElement('small');
    overline.textContent = label;
    const headline = document.createElement('strong');
    headline.textContent = title;
    words.append(overline, headline);
    const bars = document.createElement('div');
    bars.className = 'bars';
    for (let i=0; i<6; i++) {
      const dash = document.createElement('i');
      if (i <= scene) dash.className = 'active';
      bars.append(dash);
    }
    card.append(style, icon, words, bars);
    document.body.append(card);
  }, {label, title, scene});
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const go = async route => {
  assert((await page.goto(base + route, {waitUntil:'domcontentloaded'})).ok());
};
const scrollTo = async (target, offset = 120, smooth = false) => {
  await target.evaluate((el, {offset, smooth}) =>
    window.scrollTo({top: Math.max(0, window.scrollY + el.getBoundingClientRect().top - offset), behavior: smooth ? 'smooth' : 'instant'}),
  {offset,smooth});
};
const report = async () => {
  await go('/report/' + study);
  await page.locator('#reportRoot [data-dossier-id="' + study + '"]').waitFor();
};
const makeRecording = async (name, label, title, prepare, perform) => {
  const scene = sceneNames.indexOf(name);
  await prepare();
  await caption(label, title, scene);
  const target = join(work, 'clips', name + '.webm');
  await page.screencast.start({path: target, size: viewport, fps: 30, quality: 92});
  const started = Date.now();
  await page.screencast.showActions({
    duration: 630,
    cursor: 'pointer',
    style: {
      point: 'width: 23px; height:23px; border-radius:50%; border:3px solid #a4174b; background:#ffd7a170;',
      highlight: 'outline: 2px solid #a4174b; border-radius: 6px;',
      title: 'display:none',
    },
  });
  try {
    await perform();
    await sleep(Math.max(250, durations[scene] * 1000 - (Date.now() - started) + 60));
  } finally {
    await page.screencast.stop();
    await page.screencast.hideActions();
  }
  console.log('Recorded', name, Date.now() - started);
};

try {
  const health = await context.request.get(base + '/api/health');
  assert(health.ok(), 'health endpoint');
  const healthData = await health.json();
  console.log('Health:', JSON.stringify(healthData));
  const dossierResponse = await context.request.get(base + '/api/studies/' + study + '/full-dossier');
  assert(dossierResponse.ok(), 'selected dossier API');
  const dossier = await dossierResponse.json();
  console.log('Dossier:', dossier.nct_id, dossier.phase, dossier.status);
  await makeRecording('release', 'МЕДРАДАР · БИОСБОРКА 2026', 'От событий в реестрах к карточкам кандидатов',
    async () => {
      await go('/');
      await page.locator('#releaseCards').getByText(/досье/i).first().waitFor();
      await snap('01-release');
    }, async () => {
      await sleep(1100);
      await page.locator('#releaseCards').evaluate(el => window.scrollTo({top: Math.max(0, el.getBoundingClientRect().top - 92), behavior: 'smooth'}));
      await sleep(950);
    });

  await makeRecording('search', 'ДОСЬЕ КАНДИДАТОВ', 'Поиск по молекуле, показанию или ID исследования',
    async () => {
      await go('/?tab=dossiers');
      await page.locator('#dSearch').waitFor();
      await page.locator('#candidateRail button[data-candidate-id]').first().waitFor();
      await snap('02-candidate-ranking');
    }, async () => {
      const input = page.locator('#dSearch');
      await sleep(280);
      await input.click();
      await input.pressSequentially(study, {delay:80});
      await page.locator('#searchResults .study-result').first().waitFor();
      await page.locator('#searchResults').getByRole('link', {name:'Открыть досье ' + study}).waitFor();
      await sleep(750);
    });
  await snap('03-study-search');

  await makeRecording('dossier', 'ДОСЬЕ · ' + study, 'У каждого факта есть цитата и первоисточник',
    async () => {
      await report();
      await snap('04-dossier');
    }, async () => {
      const mark = page.locator('#reportRoot .source-mark').first();
      await scrollTo(mark, 480, true);
      await sleep(950);
      await mark.click();
      await page.locator('#reportRoot .source-mark[aria-expanded="true"]').waitFor();
      await sleep(500);
    });
  await snap('05-source-citation');

  const calc = page.locator('#reportRoot [data-section="rf_demand"]');
  const firstYear = calc.locator('.calc-metrics strong').nth(1);
  let before;
  await makeRecording('economics', 'РАСЧЁТ ДЛЯ РОССИИ · УЧЕБНЫЙ СЦЕНАРИЙ', 'Меняем долю назначений и пересчитываем выручку',
    async () => {
      await report();
      await firstYear.waitFor();
      await scrollTo(calc.locator('[data-calc-form]'), 100);
      before = await firstYear.innerText();
      console.log('Initial revenue:', before);
    }, async () => {
      const input = calc.getByRole('spinbutton',{name:'Доля назначений, %'});
      await sleep(380);
      await input.click();
      const priorShare = await input.inputValue();
      await input.fill(priorShare === '10' ? '20' : '10');
      await sleep(400);
      await calc.getByRole('button',{name:'Пересчитать', exact:true}).click();
      await page.waitForFunction(value => document.querySelectorAll('#reportRoot .calc-metrics strong')[1]?.textContent.trim() !== value, before);
      const after = await firstYear.innerText();
      assert.notEqual(after, before);
      console.log('Recalculated revenue:', before, '→', after);
      await scrollTo(calc.locator('.calc-metrics'), 286, true);
      await sleep(650);
    });
  await scrollTo(calc.locator('.calc-metrics'), 110);
  await snap('06-russia-market-scenarios');

  await makeRecording('monitoring', 'ЛИЧНЫЙ КАБИНЕТ', 'Мониторинг по молекуле, фазе и географии',
    async () => {
      await go('/?tab=account');
      const registration = await page.request.post(base + '/api/account', {data:{
        name: 'Демо МедРадара',
        login: 'demo-medradar-' + randomUUID().slice(0, 7),
        password: randomUUID(),
      }});
      assert(registration.ok(), 'demo account');
      const {access_token} = await registration.json();
      const create = await page.request.post(base + '/api/account/monitors', {
        headers:{Authorization:'Bearer ' + access_token},
        data:{
          name: 'Новые исследования рукапариба',
          molecule_query: 'rucaparib',
          phases:['PHASE1','PHASE2','PHASE3'],
          geographies:['US','RU','OTHER','EU'],
        },
      });
      assert(create.ok(), 'demo monitor');
      await page.evaluate(value => localStorage.setItem('medradar:account-token', value), access_token);
      await page.reload({waitUntil:'domcontentloaded'});
      if (!(await page.locator('#tab-account').isVisible()))
        await page.locator('[data-tab="account"]').click();
      await page.locator('#monitorList').getByText('Новые исследования рукапариба', {exact:true}).waitFor();
    }, async () => {
      const run = page.getByRole('button', {name:'Проверить сейчас', exact:true}).first();
      await sleep(470);
      await run.click();
      const matches = page.locator('#matchSection');
      if (await matches.isVisible()) await scrollTo(matches, 235, true);
      await sleep(650);
    });
  await page.locator('#accountWorkspace').evaluate(() => window.scrollTo(0, 0));
  await snap('07-monitoring');

  await makeRecording('methodology', 'ПРОВЕРЯЕМОСТЬ', 'Понятные правила отбора и открытые источники',
    async () => {
      await go('/?tab=methodology');
      if (!(await page.locator('#tab-methodology').isVisible())) await page.locator('[data-tab="methodology"]').click();
      await page.locator('#tab-methodology h1').waitFor();
      await snap('08-scoring-methodology');
    }, async () => {
      await sleep(1050);
      await scrollTo(page.locator('#official-sources'), 110, true);
      await sleep(1250);
    });
  await snap('09-registry-sources');

  const media = join(work, 'medradar-demo.mp4');
  const inputs = sceneNames.flatMap(name => ['-i', join(work, 'clips', name + '.webm')]);
  const trims = durations.map((duration, index) => {
    const frames = Math.round(duration * 30);
    return '[' + index + ':v]fps=30,setsar=1,format=yuv420p,tpad=stop_mode=clone:stop_duration=10,trim=end_frame=' +
      frames + ',setpts=PTS-STARTPTS[v' + index + ']';
  });
  const sequence = sceneNames.map((_, index) => '[v' + index + ']').join('') +
    'concat=n=' + sceneNames.length + ':v=1:a=0[v]';
  execFileSync('ffmpeg', [
    '-hide_banner', '-loglevel', 'error', '-y', ...inputs,
    '-filter_complex_threads', '2', '-filter_complex', [...trims, sequence].join(';'),
    '-map', '[v]', '-an', '-c:v', 'libx264', '-preset', 'fast', '-crf', '17',
    '-movflags', '+faststart', media,
  ], {stdio: 'inherit'});
  const screenshots = join(output, 'demo-screenshots');
  await mkdir(screenshots, {recursive: true});
  await copyFile(media, join(output, 'medradar-demo.mp4'));
  for (const name of await readdir(join(work, 'shots'))) {
    await copyFile(join(work, 'shots', name), join(screenshots, name));
  }
  await rm(work, {recursive: true, force: true});
  console.log('Saved report/medradar-demo.mp4 and report/demo-screenshots.');
} catch (error) {
  console.error('Intermediate recordings:', work);
  throw error;
} finally {
  await browser.close();
}
