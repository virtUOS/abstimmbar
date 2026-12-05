/** LaTeX formulas (#350) on the framework-free participant page and in the
 *  editor preview (which renders the same template): text and option labels
 *  are typeset with the vendored KaTeX, re-typeset after every live rebuild
 *  (SSE), an unknown command shows red inside the formula (an unclosed one stays plain source) without a page error, and a
 *  question without formulas never requests KaTeX.
 *
 *  Seeds its own "E2E Math …" rooms through the API and deletes them. */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { test, expect, API_BASE_URL } from './fixtures';
import { apiClient, control, startRun } from './helpers/seed';

test.use({ locale: 'de-DE', viewport: { width: 1280, height: 800 } });

test.beforeEach(async ({ page }) => {
  await page.goto(`${API_BASE_URL}/oidc/authenticate/`);
  await page.getByRole('textbox', { name: /Username or email|Benutzername/ }).fill('demo');
  await page.getByRole('textbox', { name: /Password|Passwort/ }).fill('demo');
  await page.getByRole('button', { name: /Sign In|Anmelden/ }).click();
  await page.waitForURL(`${process.env.E2E_BASE_URL ?? 'http://localhost:5174'}/**`);
});

const T = (de: string) => ({ de, en: '' });
const HERE = path.dirname(fileURLToPath(import.meta.url));

async function seed(page: import('@playwright/test').Page, trackRoom: (id: number) => void) {
  const api = apiClient(page.request);
  const unique = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
  const room = await api.post('/api/rooms/', { title: T(`E2E Math ${unique}`) });
  trackRoom(room.id);
  const set = await api.post('/api/question-sets/', { room: room.id, title: T('E2E Math Set') });
  const q1 = await api.post('/api/questions/', {
    question_set: set.id,
    kind: 'single_choice',
    text: T('<p>Berechnen Sie \\(\\frac{1}{2}+\\frac{1}{4}\\)</p><p>$$\\sum_{i=1}^{3} i$$</p>'),
    options: [
      { text: T('\\(\\frac{3}{4}\\)'), is_correct: true },
      { text: T('5 $'), is_correct: false },
    ],
  });
  const q2 = await api.post('/api/questions/', {
    question_set: set.id,
    kind: 'single_choice',
    text: T('<p>Zweite: \\(x^{2}\\) und kaputt \\(\\notacommand{x}\\)</p>'),
    options: [
      { text: T('\\(\\sqrt{2}\\)'), is_correct: true },
      { text: T('Ohne Formel'), is_correct: false },
    ],
  });
  const plain = await api.post('/api/questions/', {
    question_set: set.id,
    kind: 'single_choice',
    text: T('<p>Ganz ohne Formel</p>'),
    options: [
      { text: T('Ja'), is_correct: true },
      { text: T('Nein'), is_correct: false },
    ],
  });
  return { api, code: room.code as string, setId: set.id as number, q1, q2, plain };
}

test('formulas render on the participant page and after a live rebuild', async ({
  page,
  browser,
  trackRoom,
}) => {
  const s = await seed(page, trackRoom);
  const runId = await startRun(s.api, s.setId);
  const ctx = await browser.newContext({ locale: 'de-DE' });
  const p = await ctx.newPage();
  const errors: string[] = [];
  p.on('pageerror', (e) => errors.push(String(e)));
  try {
    await p.goto(`${API_BASE_URL}/p/${s.code}/`);
    await control(s.api, runId, 'open', s.q1.id);
    await expect(p.locator('#question-text .katex')).toHaveCount(2, { timeout: 15_000 });
    await expect(p.locator('#question-text .katex-display')).toHaveCount(1);
    const opts = p.locator('#options button');
    await expect(opts.nth(0).locator('.katex')).toHaveCount(1);
    await expect(opts.nth(1)).toContainText('5 $');
    await expect(opts.nth(1).locator('.katex')).toHaveCount(0);

    // Teacher advances: the SSE rebuild typesets the second question again.
    await control(s.api, runId, 'open', s.q2.id);
    await expect(p.locator('#question-text')).toContainText('Zweite');
    await expect(p.locator('#question-text .katex').first()).toBeVisible({ timeout: 15_000 });
    await expect(p.locator('#options button').nth(0).locator('.katex')).toHaveCount(1);
    await expect(p.locator('#options button').nth(1)).toContainText('Ohne Formel');
    // An unknown command is shown as red source inside its formula (KaTeX,
    // throwOnError off); the page keeps working.
    await expect(p.locator('#question-text .katex')).toHaveCount(2);
    await expect(p.locator('#question-text .katex').last()).toContainText('\\notacommand');
    expect(errors).toEqual([]);
  } finally {
    await ctx.close();
  }
});

test('a question without formulas never requests KaTeX', async ({ page, browser, trackRoom }) => {
  const s = await seed(page, trackRoom);
  const runId = await startRun(s.api, s.setId);
  const ctx = await browser.newContext({ locale: 'de-DE' });
  const p = await ctx.newPage();
  const katexRequests: string[] = [];
  p.on('request', (r) => {
    if (/katex/i.test(r.url())) katexRequests.push(r.url());
  });
  try {
    await control(s.api, runId, 'open', s.plain.id);
    await p.goto(`${API_BASE_URL}/p/${s.code}/`);
    await expect(p.locator('#question-text')).toContainText('Ganz ohne Formel');
    await expect(p.locator('#options button').nth(1)).toContainText('Nein');
    await p.waitForTimeout(1000);
    expect(katexRequests).toEqual([]);
    await expect(p.locator('.katex')).toHaveCount(0);
  } finally {
    await ctx.close();
  }
});

test('an unclosed formula stays literal text without a page error', async ({
  page,
  browser,
  trackRoom,
}) => {
  const s = await seed(page, trackRoom);
  const q = await s.api.post('/api/questions/', {
    question_set: s.setId,
    kind: 'single_choice',
    text: T('<p>Kaputt \\(\\frac{1}{\\) hier</p>'),
    options: [
      { text: T('Ja'), is_correct: true },
      { text: T('Nein'), is_correct: false },
    ],
  });
  const runId = await startRun(s.api, s.setId);
  const ctx = await browser.newContext({ locale: 'de-DE' });
  const p = await ctx.newPage();
  const errors: string[] = [];
  p.on('pageerror', (e) => errors.push(String(e)));
  try {
    await control(s.api, runId, 'open', q.id);
    await p.goto(`${API_BASE_URL}/p/${s.code}/`);
    await expect(p.locator('#question-text')).toContainText('\\(\\frac{1}{\\)');
    await p.waitForTimeout(1000);
    await expect(p.locator('.katex')).toHaveCount(0);
    expect(errors).toEqual([]);
  } finally {
    await ctx.close();
  }
});

test('the editor preview typesets formulas', async ({ page, trackRoom }) => {
  const s = await seed(page, trackRoom);
  await page.goto(`${API_BASE_URL}/question-preview/${s.q1.id}/`);
  await expect(page.locator('#question-text .katex').first()).toBeVisible({ timeout: 15_000 });
  await expect(page.locator('#options button').first().locator('.katex')).toHaveCount(1);
});

test('the vendored KaTeX matches the npm version', () => {
  const lock = JSON.parse(fs.readFileSync(path.join(HERE, '../package-lock.json'), 'utf8'));
  const npmVersion = lock.packages['node_modules/katex'].version;
  const vendored = fs
    .readFileSync(path.join(HERE, '../../backend/common/static/vendor/katex/VERSION'), 'utf8')
    .trim();
  expect(vendored).toBe(npmVersion);
});
