/** "Duplicate question" (#359): the copy lands right below the original in the
 *  same set and opens in the editor — from the set page menu and from the
 *  question editor menu. Seeds an "E2E Duplicate" room per test. */
import type { Page } from '@playwright/test';
import { test, expect, API_BASE_URL } from './fixtures';
import { apiClient, createRoomWithQuestions } from './helpers/seed';

test.use({ locale: 'de-DE', viewport: { width: 1280, height: 900 } });

async function login(page: Page) {
  await page.addInitScript(() => {
    try {
      localStorage.setItem('abstimmbar_lang', 'de');
    } catch {
      /* ignore */
    }
  });
  await page.route(/\/api\/whoami\/(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    const response = await route.fetch();
    const json = await response.json();
    if (json.username) Object.assign(json, { onboarding_tour_seen: true, easy_mode: false });
    await route.fulfill({ response, json });
  });
  await page.goto(`${API_BASE_URL}/oidc/authenticate/`);
  await page.getByRole('textbox', { name: /Username or email|Benutzername/ }).fill('demo');
  await page.getByRole('textbox', { name: /Password|Passwort/ }).fill('demo');
  await page.getByRole('button', { name: /Sign In|Anmelden/ }).click();
  await page.waitForURL(`${test.info().project.use.baseURL}/**`);
}

async function seed(page: Page, trackRoom: (id: number) => void) {
  await login(page);
  const room = await createRoomWithQuestions(page.request, [], 'Duplicate', trackRoom, 'E2E Duplicate');
  const api = apiClient(page.request);
  const ids: number[] = [];
  for (const title of ['Erste', 'Zweite']) {
    const q = await api.post('/api/questions/', {
      question_set: room.setId,
      kind: 'single_choice',
      text: { de: `<p>${title}</p>`, en: '' },
      options: [
        { text: { de: 'Ja', en: '' }, is_correct: true },
        { text: { de: 'Nein', en: '' }, is_correct: false },
      ],
    });
    ids.push(q.id);
  }
  return { ...room, ids };
}

/** Question titles on the set page, top to bottom. */
async function titleOrder(page: Page): Promise<string[]> {
  await expect(page.getByText('Zweite', { exact: true })).toBeVisible();
  const found: { title: string; y: number }[] = [];
  for (const title of ['Erste', 'Zweite']) {
    const items = page.getByText(title, { exact: true });
    for (let i = 0; i < (await items.count()); i++) {
      const box = await items.nth(i).boundingBox();
      if (box) found.push({ title, y: box.y });
    }
  }
  return found.sort((a, b) => a.y - b.y).map((f) => f.title);
}

test('duplicate from the set page menu', async ({ page, trackRoom }) => {
  const { setId, ids } = await seed(page, trackRoom);
  await page.goto(`/sets/${setId}`);
  await expect(page.getByText('Erste', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Fragen-Aktionen' }).first().click();
  await page.getByRole('menuitem', { name: 'Frage duplizieren' }).click();

  await expect(page).toHaveURL(new RegExp(`/sets/${setId}/questions/\\d+$`));
  const copyId = Number(page.url().match(/questions\/(\d+)$/)![1]);
  expect(copyId).not.toBe(ids[0]);
  expect(ids).not.toContain(copyId);
  await expect(page.getByText('Erste', { exact: true }).first()).toBeVisible();

  await page.goto(`/sets/${setId}`);
  expect(await titleOrder(page)).toEqual(['Erste', 'Erste', 'Zweite']);
});

test('duplicate from the question editor menu', async ({ page, trackRoom }) => {
  const { setId, ids } = await seed(page, trackRoom);
  await page.goto(`/sets/${setId}/questions/${ids[0]}`);
  await expect(page.getByText('Erste', { exact: true }).first()).toBeVisible();
  await page.getByRole('button', { name: 'Fragen-Aktionen' }).click();
  await page.getByRole('menuitem', { name: 'Frage duplizieren' }).click();

  await expect(page).toHaveURL(new RegExp(`/sets/${setId}/questions/(?!${ids[0]}$)\\d+$`));
  await expect(page.getByText('Erste', { exact: true }).first()).toBeVisible();

  await page.goto(`/sets/${setId}`);
  expect(await titleOrder(page)).toEqual(['Erste', 'Erste', 'Zweite']);
});

/** Type extra text into the question text editor (makes the editor dirty). */
async function editText(page: Page, extra: string) {
  const editor = page.locator('.ProseMirror').first();
  await expect(editor).toContainText('Erste');
  await editor.click();
  await page.keyboard.press('ControlOrMeta+End');
  await page.keyboard.type(extra);
}

test('dirty editor + Cancel creates no copy', async ({ page, trackRoom }) => {
  const { setId, ids } = await seed(page, trackRoom);
  await page.goto(`/sets/${setId}/questions/${ids[0]}`);
  await editText(page, ' geändert');
  await page.getByRole('button', { name: 'Fragen-Aktionen' }).click();
  await page.getByRole('menuitem', { name: 'Frage duplizieren' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('ungespeicherte Änderungen');
  await dialog.getByRole('button', { name: 'Abbrechen' }).click();
  await expect(dialog).toBeHidden();
  await expect(page).toHaveURL(new RegExp(`/questions/${ids[0]}$`));

  const list = await apiClient(page.request).get(`/api/questions/?question_set=${setId}`);
  const items = Array.isArray(list) ? list : list.results;
  expect(items).toHaveLength(2);
});

test('dirty editor + Save & continue copies the saved edits', async ({ page, trackRoom }) => {
  const { setId, ids } = await seed(page, trackRoom);
  await page.goto(`/sets/${setId}/questions/${ids[0]}`);
  await editText(page, ' geändert');
  await page.getByRole('button', { name: 'Fragen-Aktionen' }).click();
  await page.getByRole('menuitem', { name: 'Frage duplizieren' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Speichern & weiter' }).click();

  await expect(page).toHaveURL(new RegExp(`/sets/${setId}/questions/(?!${ids[0]}$)\\d+$`));
  await expect(page.locator('.ProseMirror').first()).toContainText('Erste geändert');

  await page.goto(`/sets/${setId}/questions/${ids[0]}`);
  await expect(page.locator('.ProseMirror').first()).toContainText('Erste geändert');
});
