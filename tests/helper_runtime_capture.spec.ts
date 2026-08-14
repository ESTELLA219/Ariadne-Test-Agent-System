import { expect, test, type Page, type Route } from '@playwright/test';
import {
  beginRunContextEvidenceWindow,
  captureOrderNumber,
  createRunContext,
  requireRunContextValue,
  STRUCTURED_FAILURE_PREFIX,
} from './helpers';

const runtimeContract = {
  label: '业务对象标识',
  contextKey: 'createdOrderNumber' as const,
  sourceType: 'network-response' as const,
  sourceRef: 'runtime-observed:current-run-create-response',
  evidenceRef: 'runtime-observed:response-body-order-field',
};

async function serveRuntimePage(page: Page, body: unknown): Promise<void> {
  await page.route('**/*', async (route: Route) => {
    const request = route.request();
    if (request.url().endsWith('/api/orders')) {
      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        headers: { 'access-control-allow-origin': '*' },
        body: JSON.stringify(body),
      });
      return;
    }
    if (request.resourceType() === 'document') {
      await route.fulfill({
        status: 200,
        contentType: 'text/html',
        body: '<button id="create" type="button">提交</button>',
      });
      return;
    }
    await route.continue();
  });
  await page.goto('https://runtime-capture.test/');
}

test('runtime capture uses the unique current-run mutation response and preserves its evidence boundary', async ({ page }) => {
  await serveRuntimePage(page, { data: { reservationCode: 'RESERVATION-42' } });
  await page.locator('#create').evaluate((button) => {
    button.addEventListener('click', () => {
      void fetch('/api/orders', { method: 'POST', body: '{}' });
    });
  });

  const runContext = createRunContext(page);
  beginRunContextEvidenceWindow(runContext);
  const responsePromise = page.waitForResponse((response) => response.url().endsWith('/api/orders'));
  await page.locator('#create').click();
  await responsePromise;

  const captured = await captureOrderNumber(page, runContext, runtimeContract);

  expect(captured).toBe('RESERVATION-42');
  expect(requireRunContextValue(runContext, 'createdOrderNumber')).toBe('RESERVATION-42');
});

test('runtime capture ignores mutation evidence observed before the current-run window', async ({ page }) => {
  await serveRuntimePage(page, { data: { id: 'OLD-OBJECT' } });
  await page.locator('#create').evaluate((button) => {
    button.addEventListener('click', () => {
      void fetch('/api/orders', { method: 'POST', body: '{}' });
    });
  });
  const runContext = createRunContext(page);
  const oldResponse = page.waitForResponse((response) => response.url().endsWith('/api/orders'));
  await page.locator('#create').click();
  await oldResponse;

  beginRunContextEvidenceWindow(runContext);
  const error = await captureOrderNumber(page, runContext, runtimeContract).catch((reason: Error) => reason);

  expect(String(error)).toContain(STRUCTURED_FAILURE_PREFIX);
  expect(String(error)).toContain('BUSINESS_CONTEXT_MISSING');
  expect(runContext.createdOrderNumber).toBeNull();
});

test('runtime capture refuses to guess when one response contains multiple stable identifiers', async ({ page }) => {
  await serveRuntimePage(page, { data: { reservationCode: 'RESERVATION-A', reservationId: 'RESERVATION-B' } });
  await page.locator('#create').evaluate((button) => {
    button.addEventListener('click', () => {
      void fetch('/api/orders', { method: 'POST', body: '{}' });
    });
  });
  const runContext = createRunContext(page);
  beginRunContextEvidenceWindow(runContext);
  const responsePromise = page.waitForResponse((response) => response.url().endsWith('/api/orders'));
  await page.locator('#create').click();
  await responsePromise;

  const error = await captureOrderNumber(page, runContext, runtimeContract).catch((reason: Error) => reason);

  expect(String(error)).toContain(STRUCTURED_FAILURE_PREFIX);
  expect(String(error)).toContain('LOCATOR_AMBIGUOUS');
  expect(String(error)).toContain('RESERVATION-A');
  expect(String(error)).toContain('RESERVATION-B');
});
