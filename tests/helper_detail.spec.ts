import { test, expect } from '@playwright/test';
import { returnFromDetail } from './helpers';

test('returnFromDetail closes a visible dialog', async ({ page }) => {
  await page.setContent(`
    <main>List page</main>
    <div role="dialog" aria-modal="true">
      <h2>Details</h2>
      <button onclick="this.closest('[role=dialog]').remove()">Close</button>
    </div>
  `);

  const activePage = await returnFromDetail(page, { title: 'Details', timeout: 5000 });

  expect(activePage).toBe(page);
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(page.getByText('List page')).toBeVisible();
});

test('returnFromDetail uses a visible return control for a full detail page', async ({ page }) => {
  await page.setContent(`
    <nav aria-label="Breadcrumb">Home / Details</nav>
    <div role="tabpanel">Application content</div>
    <button onclick="document.body.innerHTML='<main>List restored</main>'">Back</button>
  `);

  const activePage = await returnFromDetail(page, { timeout: 5000 });

  expect(activePage).toBe(page);
  await expect(page.getByText('List restored')).toBeVisible();
});

test('returnFromDetail closes an application modal before closing its opener-backed page', async ({ page }) => {
  await page.setContent('<button id="open-app">Open app</button>');
  const popupPromise = page.waitForEvent('popup');
  await page.locator('#open-app').evaluate((button) => {
    button.addEventListener('click', () => {
      const popup = window.open('about:blank', '_blank');
      if (popup) {
        popup.document.write(`
          <main>Business application list</main>
          <div role="dialog" aria-modal="true">
            <h2>查 看</h2>
            <button aria-label="el.dialog.close" onclick="this.closest('[role=dialog]').remove()"></button>
          </div>
        `);
      }
    }, { once: true });
  });
  await page.locator('#open-app').click();
  const appPage = await popupPromise;
  await appPage.waitForLoadState('domcontentloaded');

  const activePage = await returnFromDetail(appPage, { title: '查看', timeout: 5000 });

  expect(activePage).toBe(appPage);
  expect(appPage.isClosed()).toBe(false);
  await expect(appPage.getByText('Business application list')).toBeVisible();
  await expect(appPage.getByRole('dialog')).toHaveCount(0);
});

test('returnFromDetail refuses to close an ambiguous opener-backed application page', async ({ page }) => {
  await page.setContent('<button id="open-app">Open app</button>');
  const popupPromise = page.waitForEvent('popup');
  await page.locator('#open-app').evaluate((button) => {
    button.addEventListener('click', () => {
      const popup = window.open('about:blank', '_blank');
      if (popup) {
        popup.document.title = 'Business application';
        popup.document.write('<h1>Application list</h1><table><tr><td>Record 7</td></tr></table>');
      }
    }, { once: true });
  });
  await page.locator('#open-app').click();
  const appPage = await popupPromise;

  await expect(returnFromDetail(appPage, { title: 'Details', timeout: 1000 })).rejects.toThrow(
    /refusing to close the business application page/,
  );
  expect(appPage.isClosed()).toBe(false);
  await expect(appPage.getByText('Application list')).toBeVisible();
});

test('returnFromDetail closes a proven standalone detail popup', async ({ page }) => {
  await page.setContent('<button id="open-detail">Open detail</button>');
  const popupPromise = page.waitForEvent('popup');
  await page.locator('#open-detail').evaluate((button) => {
    button.addEventListener('click', () => {
      const popup = window.open('about:blank', '_blank');
      if (popup) {
        popup.document.title = 'Record Details';
        popup.document.write('<h1>Record Details</h1><p>Record 7</p>');
      }
    }, { once: true });
  });
  await page.locator('#open-detail').click();
  const detailPage = await popupPromise;

  const activePage = await returnFromDetail(detailPage, { title: 'Record Details', timeout: 2000 });

  expect(detailPage.isClosed()).toBe(true);
  expect(activePage).toBe(page);
  await expect(page.getByText('Open detail')).toBeVisible();
});
