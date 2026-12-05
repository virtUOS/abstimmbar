/** LaTeX formulas (#350): question text and option labels are typeset with
 *  KaTeX (lazily loaded) on the beamer and the results page, while
 *  participant-generated text (free-text answers) always stays literal, and a
 *  question without formulas never downloads KaTeX.
 *
 *  Seeds its own "E2E Math …" rooms through the API and deletes them. */
import type { Page } from '@playwright/test';
import { test, expect, API_BASE_URL, csrfToken } from './fixtures';
import { apiClient, control, joinParticipants, startRun } from './helpers/seed';

test.use({ locale: 'de-DE', viewport: { width: 1280, height: 800 } });

test.beforeEach(async ({ page }) => {
  await page.route(/\/api\/whoami\/(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    const response = await route.fetch();
    const json = await response.json();
    if (json.username) Object.assign(json, { onboarding_tour_seen: true });
    await route.fulfill({ response, json });
  });
  await page.goto(`${API_BASE_URL}/oidc/authenticate/`);
  await page.getByRole('textbox', { name: /Username or email|Benutzername/ }).fill('demo');
  await page.getByRole('textbox', { name: /Password|Passwort/ }).fill('demo');
  await page.getByRole('button', { name: /Sign In|Anmelden/ }).click();
  await page.waitForURL(`${process.env.E2E_BASE_URL ?? 'http://localhost:5174'}/**`);
});

const T = (de: string) => ({ de, en: '' });
const FORMULA_TEXT =
  '<p>Berechnen Sie \\(\\frac{1}{2}+\\frac{1}{4}\\)</p><p>$$\\sum_{i=1}^{3} i$$</p>';

type Seed = {
  roomId: number;
  code: string;
  setId: number;
  choice: { id: number; options: number[] };
  free: { id: number };
  plain: { id: number };
  ordering: { id: number };
};

async function seed(page: Page, trackRoom: (id: number) => void): Promise<Seed> {
  const api = apiClient(page.request);
  const unique = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
  const room = await api.post('/api/rooms/', { title: T(`E2E Math ${unique}`) });
  trackRoom(room.id);
  const set = await api.post('/api/question-sets/', { room: room.id, title: T('E2E Math Set') });
  const choice = await api.post('/api/questions/', {
    question_set: set.id,
    kind: 'single_choice',
    text: T(FORMULA_TEXT),
    options: [
      { text: T('\\(\\frac{3}{4}\\)'), is_correct: true },
      { text: T('5 $'), is_correct: false },
    ],
  });
  const free = await api.post('/api/questions/', {
    question_set: set.id,
    kind: 'open_text',
    text: T('<p>Freitext</p>'),
  });
  const ordering = await api.post('/api/questions/', {
    question_set: set.id,
    kind: 'ordering',
    text: T('<p>Ordnen Sie</p>'),
    options: [
      { text: T('Erstens') },
      { text: T('\\(\\frac{1}{2}\\) Zweitens') },
      { text: T('Drittens') },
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
  return {
    roomId: room.id,
    code: room.code,
    setId: set.id,
    choice: { id: choice.id, options: choice.options.map((o: { id: number }) => o.id) },
    free: { id: free.id },
    plain: { id: plain.id },
    ordering: { id: ordering.id },
  };
}

test('formulas are typeset on the beamer and results; participant text stays literal', async ({
  page,
  trackRoom,
}) => {
  const s = await seed(page, trackRoom);
  const api = apiClient(page.request);
  const runId = await startRun(api, s.setId);

  const katexRequests: string[] = [];
  page.on('request', (r) => {
    if (/katex/i.test(r.url())) katexRequests.push(r.url());
  });

  // A free-text answer that looks like a formula is a participant's literal text.
  await control(api, runId, 'open', s.free.id);
  const [token] = await joinParticipants(page.request, s.code, 1);
  const csrf = await csrfToken(page.request);
  const voted = await page.request.post(`${API_BASE_URL}/api/live/rooms/${s.code}/vote/`, {
    data: { token, question: s.free.id, text: '$$x$$' },
    headers: csrf ? { 'X-CSRFToken': csrf } : undefined,
  });
  expect(voted.ok(), await voted.text()).toBeTruthy();

  await page.goto(`/sets/${s.setId}/present`);
  await control(api, runId, 'results', s.free.id);
  await expect(page.getByText('$$x$$', { exact: true })).toBeVisible();
  await expect(page.locator('.katex')).toHaveCount(0);

  // The formula-free free-text question has not loaded KaTeX.
  expect(katexRequests).toEqual([]);

  // Question with formulas on the beamer.
  await control(api, runId, 'open', s.choice.id);
  const main = page.locator('main');
  await expect(main.locator('.katex')).toHaveCount(3, { timeout: 15_000 }); // 2 in text + option A
  await expect(main.locator('.katex-display')).toHaveCount(1);
  const options = page.locator('ol > li');
  await expect(options.nth(0).locator('.katex')).toHaveCount(1);
  await expect(options.nth(1)).toContainText('5 $');
  await expect(options.nth(1).locator('.katex')).toHaveCount(0);

  // The question text still fits the visible area.
  const textBox = await main.locator('.katex-display').first().boundingBox();
  const vp = page.viewportSize()!;
  expect(textBox).not.toBeNull();
  expect(textBox!.y).toBeGreaterThanOrEqual(0);
  expect(textBox!.y + textBox!.height).toBeLessThanOrEqual(vp.height);
  const lastOpt = await options.nth(1).boundingBox();
  expect(lastOpt!.y + lastOpt!.height).toBeLessThanOrEqual(vp.height);

  // Results page.
  const participants = await joinParticipants(page.request, s.code, 1);
  const vote2 = await page.request.post(`${API_BASE_URL}/api/live/rooms/${s.code}/vote/`, {
    data: { token: participants[0], question: s.choice.id, options: [s.choice.options[0]] },
    headers: csrf ? { 'X-CSRFToken': csrf } : undefined,
  });
  expect(vote2.ok(), await vote2.text()).toBeTruthy();
  await control(api, runId, 'results', s.choice.id);
  await page.goto(`/sets/${s.setId}/results`);
  await expect(page.locator('.katex').first()).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText('5 $').first()).toBeVisible();
});

test('ordering results typeset formula items on the beamer', async ({ page, trackRoom }) => {
  const s = await seed(page, trackRoom);
  const api = apiClient(page.request);
  const runId = await startRun(api, s.setId);
  await control(api, runId, 'open', s.ordering.id);
  await page.goto(`/sets/${s.setId}/present`);
  await control(api, runId, 'results', s.ordering.id);
  await expect(page.getByText('Zweitens')).toBeVisible({ timeout: 15_000 });
  await expect(page.locator('main .katex').first()).toBeVisible({ timeout: 15_000 });
});

test('a question without formulas never requests KaTeX', async ({ page, trackRoom }) => {
  const s = await seed(page, trackRoom);
  const api = apiClient(page.request);
  const runId = await startRun(api, s.setId);
  const katexRequests: string[] = [];
  page.on('request', (r) => {
    if (/katex/i.test(r.url())) katexRequests.push(r.url());
  });
  await control(api, runId, 'open', s.plain.id);
  await page.goto(`/sets/${s.setId}/present`);
  await expect(page.getByText('Ganz ohne Formel')).toBeVisible();
  await expect(page.getByText('Nein', { exact: true })).toBeVisible();
  await page.waitForTimeout(1000);
  expect(katexRequests).toEqual([]);
  await expect(page.locator('.katex')).toHaveCount(0);
});
