/** Presenter word cloud viewport (#368): the cloud fits its box (never above
 *  scale 1, never under the question heading), zooms with the right-edge zoom
 *  handle, keys and the wheel, keeps a manual zoom when votes arrive, refits
 *  on resize, and a merge drag still drops onto the word under the cursor
 *  while zoomed. "All terms" (#367) is a view of the right-edge drawer.
 *
 *  Runs as `demo` with whoami stubbed to expert mode (moderation handles);
 *  seeds its own "E2E Wordcloud …" rooms and deletes them. No AI calls. */
import type { Page } from '@playwright/test';
import { test, expect, API_BASE_URL, csrfToken } from './fixtures';
import {
  LONG_WORD,
  apiClient,
  control,
  createRoomWithQuestions,
  joinParticipants,
  startRun,
} from './helpers/seed';

test.use({ locale: 'de-DE', viewport: { width: 1280, height: 800 } });

/** Expert mode (moderation) unless a test switches to easy mode first. */
let easyMode = false;
test.beforeEach(async ({ page }) => {
  easyMode = false;
  await page.route(/\/api\/whoami\/(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    const response = await route.fetch();
    const json = await response.json();
    if (json.username) Object.assign(json, { onboarding_tour_seen: true, easy_mode: easyMode });
    await route.fulfill({ response, json });
  });
  await page.goto(`${API_BASE_URL}/oidc/authenticate/`);
  await page.getByRole('textbox', { name: /Username or email|Benutzername/ }).fill('demo');
  await page.getByRole('textbox', { name: /Password|Passwort/ }).fill('demo');
  await page.getByRole('button', { name: /Sign In|Anmelden/ }).click();
  await page.waitForURL(`${process.env.E2E_BASE_URL ?? 'http://localhost:5174'}/**`);
});

const TERMS = [
  'Kaffee', 'Tee', 'Wasser', LONG_WORD, 'Apfel', 'Birne', 'Kirsche', 'Pflaume',
  'Banane', 'Mango', 'Ananas', 'Melone', 'Zitrone', 'Orange', 'Traube', 'Feige',
  'Dattel', 'Kiwi', 'Papaya', 'Quitte', 'Brot', 'Butter', 'Käse', 'Honig',
  'Marmelade', 'Müsli', 'Joghurt', 'Quark', 'Sahne', 'Milch', 'Kakao', 'Saft',
  'Limonade', 'Brezel', 'Croissant', 'Waffel', 'Kuchen', 'Torte', 'Keks', 'Pudding',
  'Nudeln', 'Reis', 'Kartoffel', 'Tomate', 'Gurke',
];

async function vote(page: Page, code: string, questionId: number, texts: string[]) {
  const tokens = await joinParticipants(page.request, code, texts.length);
  const token = await csrfToken(page.request);
  for (let i = 0; i < texts.length; i++) {
    const r = await page.request.post(`${API_BASE_URL}/api/live/rooms/${code}/vote/`, {
      data: { token: tokens[i], question: questionId, text: texts[i] },
      headers: token ? { 'X-CSRFToken': token } : undefined,
    });
    expect(r.ok(), `vote ${texts[i]}: ${await r.text()}`).toBeTruthy();
  }
}

async function seedCloud(page: Page, trackRoom: (id: number) => void, texts: string[]) {
  const seed = await createRoomWithQuestions(
    page.request, ['word_cloud'], 'Zoom', trackRoom, 'E2E Wordcloud',
  );
  const api = apiClient(page.request);
  const runId = await startRun(api, seed.setId);
  const q = seed.questions[0];
  await control(api, runId, 'open', q.id);
  await vote(page, seed.code, q.id, texts);
  await page.goto(`/sets/${seed.setId}/present`);
  await expect(world(page).locator('span').first()).toBeVisible();
  return { ...seed, q };
}

/** All 45 terms; the first three several times so the sizes differ. */
const MANY = [...TERMS, 'Kaffee', 'Kaffee', 'Kaffee', 'Kaffee', 'Tee', 'Tee', 'Tee', 'Wasser', 'Wasser'];

const world = (page: Page) => page.getByTestId('wc-world');
const viewport = (page: Page) => page.getByTestId('wc-viewport');
const scaleOf = async (page: Page) => Number(await world(page).getAttribute('data-scale'));
const word = (page: Page, text: string) => world(page).getByText(text, { exact: true });
/** Opens the right-edge zoom handle (− + fit). */
async function openZoom(page: Page) {
  await page.getByRole('button', { name: 'Zoomen', exact: true }).click();
}
/** Waits until the world's rendered transform holds still (fit/zoom transition done). */
async function settle(page: Page) {
  let prev = '';
  await expect
    .poll(
      async () => {
        const cur = await world(page).evaluate((el) => getComputedStyle(el).transform);
        const same = cur === prev;
        prev = cur;
        return same;
      },
      { intervals: [120] },
    )
    .toBe(true);
}

test('cloud fits below the heading', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await expect(word(page, LONG_WORD)).toBeVisible();
  await settle(page);
  const box = (await viewport(page).boundingBox())!;
  const heading = (await page.locator('p', { hasText: 'Nennen Sie einen Begriff' }).first().boundingBox())!;
  const spans = await world(page).locator(':scope > span').all();
  expect(spans.length).toBeGreaterThan(30);
  for (const s of spans) {
    const b = (await s.boundingBox())!;
    expect(b.x).toBeGreaterThanOrEqual(box.x - 1);
    expect(b.x + b.width).toBeLessThanOrEqual(box.x + box.width + 1);
    expect(b.y).toBeGreaterThanOrEqual(box.y - 1);
    expect(b.y + b.height).toBeLessThanOrEqual(box.y + box.height + 1);
    expect(b.y).toBeGreaterThanOrEqual(heading.y + heading.height);
  }
  expect(await scaleOf(page)).toBeLessThanOrEqual(1);
});

test('zoom buttons and keys', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  const fit = await scaleOf(page);
  await openZoom(page);
  await page.getByRole('button', { name: 'Vergrößern (+)' }).click();
  await expect.poll(() => scaleOf(page)).toBeGreaterThan(fit);
  const zoomed = await scaleOf(page);
  await page.keyboard.press('-');
  await expect.poll(() => scaleOf(page)).toBeLessThan(zoomed);
  await page.keyboard.press('0');
  await expect.poll(() => scaleOf(page)).toBe(fit);
  // The help overlay labels the zoom group and lists its keys.
  await page.keyboard.press('?');
  const card = page.locator('[data-testid="help-card"][data-help-for~="handle.wc-zoom"]');
  await expect(card).toBeVisible();
  await expect(page.getByTestId('help-keys')).toContainText('+ − 0');
  // The card sits clear of the key list (not hidden behind it).
  await page.waitForTimeout(500);
  const c = (await card.boundingBox())!;
  const k = (await page.getByTestId('help-keys').boundingBox())!;
  const apart = c.x + c.width <= k.x || k.x + k.width <= c.x || c.y + c.height <= k.y || k.y + k.height <= c.y;
  expect(apart, `card ${JSON.stringify(c)} vs keys ${JSON.stringify(k)}`).toBeTruthy();
});

test('wheel zooms around the cursor', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  const fit = await scaleOf(page);
  const box = (await viewport(page).boundingBox())!;
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.wheel(0, -300);
  await expect.poll(() => scaleOf(page)).toBeGreaterThan(fit);
});

test('new votes keep a manual zoom', async ({ page, trackRoom }) => {
  const seed = await seedCloud(page, trackRoom, MANY);
  await openZoom(page);
  const zoomIn = page.getByRole('button', { name: 'Vergrößern (+)' });
  await zoomIn.click();
  await zoomIn.click();
  await settle(page);
  const scale = await world(page).getAttribute('data-scale');
  const transform = await world(page).evaluate((el) => (el as HTMLElement).style.transform);
  await vote(page, seed.code, seed.q.id, ['Neuterm', 'Neuterm', 'Neuterm']);
  await expect(word(page, 'Neuterm')).toBeAttached();
  await settle(page);
  expect(await world(page).getAttribute('data-scale')).toBe(scale);
  expect(await world(page).evaluate((el) => (el as HTMLElement).style.transform)).toBe(transform);
});

test('refits on resize', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await expect(word(page, LONG_WORD)).toBeVisible();
  const fit = await scaleOf(page);
  await page.setViewportSize({ width: 900, height: 600 });
  await expect.poll(() => scaleOf(page)).toBeLessThan(fit);
});

test('single term stays at scale 1', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, ['Kaffee']);
  await expect(world(page)).toHaveAttribute('data-scale', '1.000');
});

test('merge drop hits the right word when zoomed', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await settle(page);
  const box = (await viewport(page).boundingBox())!;
  // Pan off-centre by dragging empty space (top-left corner of the box) …
  const fitTransform = await world(page).evaluate((el) => (el as HTMLElement).style.transform);
  await page.mouse.move(box.x + 6, box.y + 6);
  await page.mouse.down();
  await page.mouse.move(box.x + 126, box.y + 46, { steps: 8 });
  await page.mouse.up();
  expect(await world(page).evaluate((el) => (el as HTMLElement).style.transform)).not.toBe(fitTransform);
  // … then wheel-zoom around an off-centre point.
  await page.mouse.move(box.x + box.width * 0.3, box.y + box.height * 0.35);
  await page.mouse.wheel(0, -200);
  await expect.poll(() => scaleOf(page)).toBeGreaterThan(1);
  // Source: the visible word nearest the box centre; target: the visible
  // word farthest from it (outer ring), both fully inside the box.
  const visible = await world(page).evaluate((el, b) => {
    return Array.from(el.querySelectorAll<HTMLElement>(':scope > span'))
      .map((s) => {
        const r = s.getBoundingClientRect();
        return { text: s.textContent ?? '', x: r.x, y: r.y, w: r.width, h: r.height };
      })
      .filter((r) => r.x >= b.x && r.y >= b.y && r.x + r.w <= b.x + b.width && r.y + r.h <= b.y + b.height);
  }, box);
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  const dist = (r: { x: number; y: number; w: number; h: number }, px: number, py: number) =>
    Math.hypot(r.x + r.w / 2 - px, r.y + r.h / 2 - py);
  const source = [...visible].sort((p, q) => dist(p, cx, cy) - dist(q, cx, cy))[0];
  const target = [...visible]
    .filter((r) => r !== source)
    .sort((p, q) => dist(q, cx, cy) - dist(p, cx, cy))[0];
  expect(source && target, `visible: ${visible.length}`).toBeTruthy();
  const merged = page.waitForRequest(
    (r) => r.method() === 'POST' && /\/wordcloud\/\d+\/moderation/.test(r.url()),
  );
  await page.mouse.move(source.x + source.w * 0.3, source.y + source.h / 2);
  await page.mouse.down();
  await page.mouse.move(target.x + target.w * 0.4, target.y + target.h / 2, { steps: 12 });
  await page.mouse.up();
  const body = (await merged).postDataJSON();
  expect(body.op).toBe('merge');
  expect(body.label).toBe(target.text);
  expect(body.keys.length).toBeGreaterThanOrEqual(2);
});

// --- Term list (#367) -------------------------------------------------------

/** The right-edge drawer: "Moderieren" in expert mode, "Alle Begriffe" alone otherwise. */
const drawer = (page: Page, name = 'Moderieren') => page.getByRole('dialog', { name, exact: true });
const termList = (page: Page) => drawer(page).getByRole('list');
const listTerms = (page: Page) =>
  termList(page).getByRole('listitem').evaluateAll((els) => els.map((e) => e.getAttribute('data-term') ?? ''));
/** Pencil → "Alle Begriffe (n)" view of the drawer. */
async function openTerms(page: Page, count: number) {
  await page.getByRole('button', { name: 'Moderieren', exact: true }).click();
  await drawer(page).getByRole('button', { name: `Alle Begriffe (${count})` }).click();
  await expect(termList(page)).toBeVisible();
}

test('overflow link opens the drawer on the full list', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await page.getByRole('button', { name: '+5 weitere Begriffe' }).click();
  await expect(drawer(page).getByRole('button', { name: 'Alle Begriffe (45)' })).toHaveAttribute('aria-pressed', 'true');
  await expect(termList(page).getByRole('listitem')).toHaveCount(45);
  const inCloud = new Set(
    await world(page).locator(':scope > span').evaluateAll((els) => els.map((e) => e.textContent ?? '')),
  );
  const rows = await termList(page).getByRole('listitem').all();
  let outside = 0;
  for (const row of rows) {
    const term = (await row.getAttribute('data-term'))!;
    const marked = await row.getByText('Nicht in der Wolke').count();
    if (inCloud.has(term)) expect(marked, term).toBe(0);
    else {
      expect(marked, term).toBe(1);
      outside++;
    }
  }
  expect(outside).toBe(5);
});

test('nothing below the cloud without overflow; list in the drawer', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, ['Kaffee', 'Tee', 'Wasser']);
  await expect(page.getByRole('button', { name: /weitere Begriffe/ })).toHaveCount(0);
  await expect(page.getByTestId('wc-toolbar')).toHaveCount(0);
  await openTerms(page, 3);
  await expect(termList(page).getByRole('listitem')).toHaveCount(3);
  // Back to the moderation view.
  await drawer(page).getByRole('button', { name: 'Moderieren', exact: true }).click();
  await expect(termList(page)).toHaveCount(0);
});

test('easy mode: list handle opens "All terms" only, without hiding', async ({ page, trackRoom }) => {
  easyMode = true;
  await seedCloud(page, trackRoom, ['Kaffee', 'Tee', 'Wasser']);
  await expect(page.getByRole('button', { name: 'Moderieren', exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: 'Alle Begriffe', exact: true }).click();
  const list = drawer(page, 'Alle Begriffe').getByRole('list');
  await expect(list.getByRole('listitem')).toHaveCount(3);
  await expect(list.getByRole('button', { name: /ausblenden/ })).toHaveCount(0);
  // Zoom is a right-edge handle in easy mode, too.
  await openZoom(page);
  await expect(page.getByRole('button', { name: 'Vergrößern (+)' })).toBeVisible();
});

test('sort toggle', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await openTerms(page, 45);
  await expect(drawer(page).getByRole('button', { name: 'Häufigkeit' })).toHaveAttribute('aria-pressed', 'true');
  const byCount = await listTerms(page);
  expect(byCount.slice(0, 3)).toEqual(['Kaffee', 'Tee', 'Wasser']);
  await drawer(page).getByRole('button', { name: 'A–Z' }).click();
  await expect(drawer(page).getByRole('button', { name: 'A–Z' })).toHaveAttribute('aria-pressed', 'true');
  const az = await listTerms(page);
  const expected = [...az].sort((a, b) => a.localeCompare(b, 'de', { sensitivity: 'base' }));
  expect(az).toEqual(expected);
  expect(az).not.toEqual(byCount);
  // Equal counts (every term after the first three has one vote) → alphabetical.
  const ties = byCount.slice(3);
  expect(ties).toEqual([...ties].sort((a, b) => a.localeCompare(b, 'de', { sensitivity: 'base' })));
});

test('hide from the list', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await expect(word(page, 'Tee')).toBeVisible();
  await openTerms(page, 45);
  await termList(page).getByRole('button', { name: 'Tee ausblenden' }).click();
  await expect(termList(page).locator('[data-term="Tee"]')).toHaveCount(0);
  await expect(word(page, 'Tee')).toHaveCount(0);
});

test('Esc closes the drawer, not the presentation', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await openTerms(page, 45);
  await page.keyboard.press('Escape');
  await expect(drawer(page)).toBeHidden();
  await page.waitForTimeout(300);
  // Still presenting: same page, cloud and footer shown. (`present.join` from
  // the brief only exists in the lobby phase, not during an open question.)
  await expect(page).toHaveURL(/\/sets\/\d+\/present/);
  await expect(word(page, 'Kaffee')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Präsentation verlassen' })).toBeVisible();
});

test('Enter after closing the drawer advances once and does not reopen it', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await openTerms(page, 45);
  await page.keyboard.press('Escape');
  await expect(drawer(page)).toBeHidden();
  // Focus is not left on a toolbar button outside the drawers.
  expect(await page.evaluate(() => document.activeElement?.closest('[data-testid="wc-toolbar"]') != null)).toBe(false);
  // Enter is the presenter's clicker "advance" key (here: stop the vote). It
  // must act only as that — not also re-press the list button.
  await expect(page.getByRole('button', { name: 'Stoppen' })).toBeVisible();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('button', { name: 'Starten' })).toBeVisible();
  await page.waitForTimeout(300); // negative check: the drawer must not reopen
  await expect(drawer(page)).toBeHidden();
});

test('help overlay: one card per visible control, list Esc yields to the help', async ({ page, trackRoom }) => {
  await seedCloud(page, trackRoom, MANY);
  await expect(page.getByRole('button', { name: '+5 weitere Begriffe' })).toBeVisible();
  await page.keyboard.press('?');
  await expect(page.locator('[data-help-overlay]')).toBeVisible();
  await page.waitForTimeout(500); // handles fade; the overlay re-collects
  const result = await page.evaluate(() => {
    const shown = (el: HTMLElement) => {
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) return false;
      if (r.right <= 0 || r.bottom <= 0 || r.left >= innerWidth || r.top >= innerHeight) return false;
      for (let e: HTMLElement | null = el; e; e = e.parentElement) {
        const cs = getComputedStyle(e);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
      }
      return true;
    };
    const visible = Array.from(document.querySelectorAll<HTMLElement>('[data-help]'))
      .filter((el) => !el.closest('[data-help-overlay]') && shown(el))
      .map((el) => el.dataset.help ?? '');
    const cards = Array.from(document.querySelectorAll<HTMLElement>('[data-testid="help-card"]'));
    return { visible, covered: cards.flatMap((c) => (c.dataset.helpFor ?? '').split(' ')) };
  });
  expect(result.visible).toContain('handle.moderate');
  expect(result.visible).toContain('handle.wc-zoom');
  expect(result.visible).not.toContain('wc.terms');
  expect([...new Set(result.covered)].sort()).toEqual([...new Set(result.visible)].sort());
  expect(result.covered.length).toBe(new Set(result.covered).size);
  // Close the help, open the list, open the help over it: Esc closes the help first.
  await page.keyboard.press('Escape');
  await expect(page.locator('[data-help-overlay]')).toHaveCount(0);
  await openTerms(page, 45);
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  await page.keyboard.press('?');
  await expect(page.locator('[data-help-overlay]')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.locator('[data-help-overlay]')).toHaveCount(0);
  await expect(termList(page)).toBeVisible();
});
