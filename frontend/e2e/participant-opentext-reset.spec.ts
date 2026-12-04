/** Free text (#277): the participant page shares one textarea between all
 *  open_text questions. Moving on to the next free-text question must clear
 *  it — before, the previous answer stayed in the field and was submitted
 *  mixed into the next one.
 *
 *  Runs as `demo` (API seeding only); the participant is anonymous. Seeds
 *  its own "E2E Freetext …" room and deletes it. No AI calls. */
import { test, expect, API_BASE_URL, csrfToken } from './fixtures';
import { apiClient, control, createRoomWithQuestions, startRun } from './helpers/seed';

test.use({ locale: 'en-US', viewport: { width: 1280, height: 800 } });

test.beforeEach(async ({ page }) => {
  await page.goto(`${API_BASE_URL}/oidc/authenticate/`);
  await page.getByRole('textbox', { name: /Username or email|Benutzername/ }).fill('demo');
  await page.getByRole('textbox', { name: /Password|Passwort/ }).fill('demo');
  await page.getByRole('button', { name: /Sign In|Anmelden/ }).click();
  await page.waitForURL(`${process.env.E2E_BASE_URL ?? 'http://localhost:5174'}/**`);
});

test('the next free-text question starts with an empty field', async ({ page, browser, trackRoom }) => {
  const seed = await createRoomWithQuestions(
    page.request, ['open_text', 'open_text'], 'Reset', trackRoom, 'E2E Freetext',
  );
  const api = apiClient(page.request);
  const runId = await startRun(api, seed.setId);
  const [first, second] = seed.questions;

  const ctx = await browser.newContext({ locale: 'en-US' });
  const p = await ctx.newPage();
  try {
    await p.goto(`${API_BASE_URL}/p/${seed.code}/`);
    await control(api, runId, 'open', first.id);
    const field = p.locator('#opentext-input');
    await expect(field).toBeVisible();
    await field.fill('Antwort auf Frage A');
    await p.locator('#opentext button[type="submit"], #opentext button').first().click();
    await expect(p.locator('#done')).toBeVisible();

    await control(api, runId, 'open', second.id);
    await expect(field).toBeVisible();
    await expect(field).toHaveValue('');

    // Typing in the second question survives background re-renders
    // (another participant's vote broadcast) — only a question change clears.
    await field.fill('Zwischenstand');
    await control(api, runId, 'open', second.id);
    await expect(field).toHaveValue('Zwischenstand');
  } finally {
    await ctx.close();
  }
});

test('a multi-line free-text answer keeps its line breaks (#294)', async ({ page, browser, trackRoom }) => {
  const seed = await createRoomWithQuestions(
    page.request, ['open_text'], 'Lines', trackRoom, 'E2E Freetext',
  );
  const api = apiClient(page.request);
  const runId = await startRun(api, seed.setId);
  const ctx = await browser.newContext({ locale: 'en-US' });
  const p = await ctx.newPage();
  try {
    await p.goto(`${API_BASE_URL}/p/${seed.code}/`);
    await control(api, runId, 'open', seed.questions[0].id);
    await p.locator('#opentext-input').fill('Erstens\nZweitens');
    await p.locator('#opentext button[type="submit"], #opentext button').first().click();
    const own = p.locator('#done-answer strong');
    await expect(own).toBeVisible();
    expect(await own.innerText()).toBe('Erstens\nZweitens');
  } finally {
    await ctx.close();
  }
});

// How the presenter moves on: straight "open", or (default) preview → open,
// optionally after closing / showing results of the first question.
const FLOWS: Record<string, string[]> = {
  open: ['open'],
  'preview, open': ['preview', 'open'],
  'closed, preview, open': ['closed@1', 'preview', 'open'],
  'results, preview, open': ['results@1', 'preview', 'open'],
};

for (const [flow, steps] of Object.entries(FLOWS)) {
  test(`an unsent draft does not carry over to the next free-text question (${flow})`, async ({ page, browser, trackRoom }) => {
    const seed = await createRoomWithQuestions(
      page.request, ['open_text', 'open_text'], 'Draft', trackRoom, 'E2E Freetext',
    );
    const api = apiClient(page.request);
    const runId = await startRun(api, seed.setId);
    const [first, second] = seed.questions;

    const ctx = await browser.newContext({ locale: 'de-DE' });
    const p = await ctx.newPage();
    try {
      await p.goto(`${API_BASE_URL}/p/${seed.code}/`);
      await control(api, runId, 'open', first.id);
      const field = p.locator('#opentext-input');
      await expect(field).toBeVisible();
      await field.fill('Nicht abgeschickt');
      // The lecturer moves on without the participant submitting.
      for (const step of steps) {
        const [phase, which] = step.split('@');
        await control(api, runId, phase, which === '1' ? first.id : second.id);
        await p.waitForTimeout(400);
      }
      await expect(field).toBeVisible();
      await expect(field).toHaveValue('');
    } finally {
      await ctx.close();
    }
  });
}

// Grace (#366): moving on while a typed answer is unsent offers to send it.
async function graceSetup(page: any, browser: any, trackRoom: any) {
  const seed = await createRoomWithQuestions(
    page.request, ['open_text', 'open_text'], 'Grace', trackRoom, 'E2E Freetext',
  );
  const api = apiClient(page.request);
  const runId = await startRun(api, seed.setId);
  const ctx = await browser.newContext({ locale: 'de-DE' });
  const p = await ctx.newPage();
  await p.goto(`${API_BASE_URL}/p/${seed.code}/`);
  await control(api, runId, 'open', seed.questions[0].id);
  await expect(p.locator('#opentext-input')).toBeVisible();
  return { seed, api, runId, ctx, p };
}

test('grace card sends an unsent answer', async ({ page, browser, trackRoom }) => {
  const { seed, api, runId, ctx, p } = await graceSetup(page, browser, trackRoom);
  try {
    await p.locator('#opentext-input').fill('spät eingereicht');
    await control(api, runId, 'open', seed.questions[1].id);
    await expect(p.locator('#grace')).toBeVisible();
    await expect(p.locator('#grace')).toContainText('Die Frage wurde beendet');
    await expect(p.locator('#grace-title')).toContainText('Freitext: Was nehmen Sie mit?');
    await p.locator('#grace-send').click();
    await expect(p.locator('#grace')).toContainText('Ihre Antwort wurde übermittelt.');
    await expect(p.locator('#grace')).toBeHidden({ timeout: 5000 });
    const results = await api.get(`/api/question-sets/${seed.setId}/results/`);
    expect(JSON.stringify(results)).toContain('spät eingereicht');
  } finally {
    await ctx.close();
  }
});

test('no grace card after submitting', async ({ page, browser, trackRoom }) => {
  const { seed, api, runId, ctx, p } = await graceSetup(page, browser, trackRoom);
  try {
    await p.locator('#opentext-input').fill('abgeschickt');
    await p.locator('#opentext button[type="submit"], #opentext button').first().click();
    await expect(p.locator('#done')).toBeVisible();
    await control(api, runId, 'open', seed.questions[1].id);
    await p.waitForTimeout(600);
    await expect(p.locator('#grace')).toBeHidden();
  } finally {
    await ctx.close();
  }
});

test('grace card expires', async ({ page, browser, trackRoom }) => {
  const { seed, api, runId, ctx, p } = await graceSetup(page, browser, trackRoom);
  try {
    await p.locator('#opentext-input').fill('zu spät');
    await control(api, runId, 'open', seed.questions[1].id);
    await expect(p.locator('#grace')).toBeVisible();
    await expect(p.locator('#grace')).toBeHidden({ timeout: 13000 });
  } finally {
    await ctx.close();
  }
});

test('grace card double click shows success', async ({ page, browser, trackRoom }) => {
  const { seed, api, runId, ctx, p } = await graceSetup(page, browser, trackRoom);
  try {
    await p.locator('#opentext-input').fill('doppelt geklickt');
    await control(api, runId, 'open', seed.questions[1].id);
    await expect(p.locator('#grace')).toBeVisible();
    await p.locator('#grace-send').dblclick();
    await expect(p.locator('#grace')).toContainText('Ihre Antwort wurde übermittelt.');
    await p.waitForTimeout(500);
    await expect(p.locator('#grace')).not.toContainText('Die Frist ist abgelaufen.');
  } finally {
    await ctx.close();
  }
});

test('no grace card after the timer ran out', async ({ page, browser, trackRoom }) => {
  const seed = await createRoomWithQuestions(
    page.request, ['open_text', 'open_text'], 'Timer', trackRoom, 'E2E Freetext',
  );
  const csrf = await csrfToken(page.request);
  const patched = await page.request.fetch(`${API_BASE_URL}/api/questions/${seed.questions[0].id}/`, {
    method: 'PATCH',
    headers: csrf ? { 'X-CSRFToken': csrf } : undefined,
    data: { time_limit: 2 },
  });
  expect(patched.ok(), await patched.text()).toBeTruthy();
  const api = apiClient(page.request);
  const runId = await startRun(api, seed.setId);
  const ctx = await browser.newContext({ locale: 'de-DE' });
  const p = await ctx.newPage();
  try {
    await p.goto(`${API_BASE_URL}/p/${seed.code}/`);
    await control(api, runId, 'open', seed.questions[0].id);
    await p.locator('#opentext-input').fill('zu langsam');
    await expect(p.locator('#closed')).toBeVisible({ timeout: 8000 });
    await control(api, runId, 'open', seed.questions[1].id);
    await p.waitForTimeout(800);
    await expect(p.locator('#grace')).toBeHidden();
  } finally {
    await ctx.close();
  }
});
