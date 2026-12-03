/** Room page "Teilen" (#352): dialog with the participant link, the QR code
 *  and PNG/SVG download links; copy feedback (success and failure), Esc +
 *  focus return, and no horizontal scroll at 324 px in light and dark. Seeds
 *  an "E2E Share" room per test and deletes it. */
import type { Page } from '@playwright/test';
import { test, expect, API_BASE_URL } from './fixtures';
import { createRoomWithQuestions } from './helpers/seed';

const SHOTS = process.env.SHARE_SHOTS;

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
  // The project's baseURL (the frontend origin), not a hard-coded host.
  await page.waitForURL(`${test.info().project.use.baseURL}/**`);
}

/** Make navigator.clipboard.writeText resolve (recording the text) or reject;
 *  Firefox has no clipboard permission to grant. */
async function stubClipboard(page: Page, mode: 'ok' | 'fail') {
  await page.addInitScript((m) => {
    (window as unknown as { __copied: string[] }).__copied = [];
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: (text: string) => {
          if (m === 'fail') return Promise.reject(new Error('denied'));
          (window as unknown as { __copied: string[] }).__copied.push(text);
          return Promise.resolve();
        },
      },
    });
  }, mode);
}

async function openRoom(page: Page, trackRoom: (id: number) => void) {
  const room = await createRoomWithQuestions(page.request, [], 'Teilen', trackRoom, 'E2E Share');
  await page.goto(`/rooms/${room.roomId}`);
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  return room;
}

async function openDialog(page: Page) {
  await page.getByRole('button', { name: 'Teilen' }).click();
  const dialog = page.getByRole('dialog', { name: 'Raum teilen' });
  await expect(dialog).toBeVisible();
  return dialog;
}

test('share dialog shows link and QR', async ({ page, trackRoom }) => {
  await login(page);
  const room = await openRoom(page, trackRoom);
  await expect(page.getByRole('button', { name: 'Teilen' })).toHaveAttribute('aria-haspopup', 'dialog');
  const dialog = await openDialog(page);
  await expect(dialog).toHaveAttribute('aria-modal', 'true');

  const link = dialog.getByRole('textbox', { name: 'Teilnahme-Link' });
  await expect(link).toHaveValue(new RegExp(`^https?://[^/]+/p/${room.code}/$`));
  const img = dialog.getByRole('img', { name: /^QR-Code für / });
  // One card image (wordmark, QR, link): taller than wide, served inline so
  // right-click "copy image" copies the whole card.
  await expect(img).toHaveAttribute('src', new RegExp(`/p/${room.code}/qr\\.png\\?card=1$`));
  await expect.poll(() => img.evaluate((el: HTMLImageElement) => el.naturalWidth)).toBeGreaterThan(0);
  const size = await img.evaluate((el: HTMLImageElement) => [el.naturalWidth, el.naturalHeight]);
  expect(size[1]).toBeGreaterThan(size[0]);
  const inline = await page.request.get((await img.getAttribute('src'))!);
  expect(inline.headers()['content-disposition']).toBeUndefined();

  for (const [name, ext] of [['PNG herunterladen', 'png'], ['SVG herunterladen', 'svg']]) {
    const a = dialog.getByRole('link', { name });
    await expect(a).toHaveAttribute('href', new RegExp(`/p/${room.code}/qr\\.${ext}\\?download=1$`));
    const response = await page.request.get((await a.getAttribute('href'))!);
    expect(response.ok()).toBe(true);
    expect(response.headers()['content-disposition']).toContain(`abstimmbar-${room.code}.${ext}`);
  }
  await expect(dialog.getByText('Der Link funktioniert auch, wenn gerade keine Abstimmung läuft.')).toBeVisible();

  // Close button and backdrop click both close.
  await dialog.getByRole('button', { name: 'Schließen' }).click();
  await expect(dialog).toBeHidden();
  await openDialog(page);
  await page.mouse.click(5, 5);
  await expect(dialog).toBeHidden();
});

test('copy writes link to clipboard', async ({ page, trackRoom }) => {
  await stubClipboard(page, 'ok');
  await login(page);
  const room = await openRoom(page, trackRoom);
  const dialog = await openDialog(page);
  await dialog.getByRole('button', { name: 'Kopieren' }).click();
  await expect(dialog.getByRole('button', { name: 'Kopiert' })).toBeVisible();
  // Announced to screen readers via the status line.
  await expect(dialog.getByRole('status')).toHaveText('Kopiert');
  const copied = await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied);
  expect(copied).toHaveLength(1);
  expect(copied[0]).toMatch(new RegExp(`/p/${room.code}/$`));
  // Back to "Kopieren" after 2 s.
  await expect(dialog.getByRole('button', { name: 'Kopieren' })).toBeVisible({ timeout: 4000 });
});

test('copy failure shows manual hint', async ({ page, trackRoom }) => {
  await stubClipboard(page, 'fail');
  await login(page);
  await openRoom(page, trackRoom);
  const dialog = await openDialog(page);
  await dialog.getByRole('button', { name: 'Kopieren' }).click();
  await expect(dialog.getByText('Bitte kopieren Sie den Link manuell.')).toBeVisible();
  const link = dialog.getByRole('textbox', { name: 'Teilnahme-Link' });
  await expect(link).toBeFocused();
  const selected = await link.evaluate(
    (el: HTMLInputElement) => el.selectionEnd! - el.selectionStart! === el.value.length,
  );
  expect(selected).toBe(true);
});

test('Escape closes and returns focus', async ({ page, trackRoom }) => {
  await login(page);
  await openRoom(page, trackRoom);
  const button = page.getByRole('button', { name: 'Teilen' });
  // Like Safari, a click that does not focus the button: dispatchEvent leaves
  // focus on <body>, so returning focus must not rely on activeElement.
  await button.dispatchEvent('click');
  const dialog = page.getByRole('dialog', { name: 'Raum teilen' });
  await expect(dialog).toBeVisible();
  const focusInside = await dialog.evaluate((el) => el.contains(document.activeElement));
  expect(focusInside).toBe(true);
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(button).toBeFocused();

  // The close button returns focus as well.
  await button.dispatchEvent('click');
  await dialog.getByRole('button', { name: 'Schließen' }).click();
  await expect(dialog).toBeHidden();
  await expect(button).toBeFocused();
});

for (const colorScheme of ['light', 'dark'] as const) {
  test.describe(`mobile 324x756 ${colorScheme}`, () => {
    test.use({ viewport: { width: 324, height: 756 }, colorScheme });

    test(`mobile 324x756 no horizontal scroll (${colorScheme})`, async ({ page, trackRoom }) => {
      await login(page);
      await openRoom(page, trackRoom);
      const scrollWidth = () => page.evaluate(() => document.documentElement.scrollWidth);
      expect(await scrollWidth()).toBeLessThanOrEqual(324);
      const dialog = await openDialog(page);
      const img = dialog.getByRole('img', { name: /^QR-Code für / });
      await expect.poll(() => img.evaluate((el: HTMLImageElement) => el.naturalWidth)).toBeGreaterThan(0);
      expect(await scrollWidth()).toBeLessThanOrEqual(324);
      // Dialog panel itself stays inside the viewport.
      const box = await dialog.locator(':scope > div').boundingBox();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(324);
      if (SHOTS) await page.screenshot({ path: `${SHOTS}/room-share-324-${colorScheme}.png` });
    });
  });
}
