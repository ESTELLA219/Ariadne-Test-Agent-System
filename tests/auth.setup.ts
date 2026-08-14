import { mkdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { test as setup } from '@playwright/test';
import {
  dismissObstructiveOverlays,
  loginWithFields,
  observePageWarnings,
  takeEvidenceScreenshot,
} from './helpers';

const authFile = process.env.RUNNER_STORAGE_STATE || resolve(__dirname, '../playwright/.auth/user.json');

setup('authenticate', async ({ page }) => {
  const baseURL = process.env.TEST_BASE_URL;
  if (!baseURL) {
    throw new Error('TEST_BASE_URL is required for auth setup.');
  }

  await page.goto(baseURL);
  await observePageWarnings(page);

  await dismissObstructiveOverlays(page);
  await takeEvidenceScreenshot(page, 'auth-login-page.png');
  await loginWithFields(page, {
    username: process.env.TEST_USERNAME || '',
    password: process.env.TEST_PASSWORD || '',
    captcha: process.env.TEST_CAPTCHA,
  });
  await dismissObstructiveOverlays(page);
  await observePageWarnings(page);
  await takeEvidenceScreenshot(page, 'auth-after-login.png');

  mkdirSync(dirname(authFile), { recursive: true });
  await page.context().storageState({ path: authFile });
});
