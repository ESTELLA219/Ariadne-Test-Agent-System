import { defineConfig } from '@playwright/test';
import { existsSync } from 'node:fs';
import { resolve } from 'node:path';

const browserChannel = process.env.RUNNER_BROWSER_CHANNEL || undefined;
const slowMo = Number(process.env.RUNNER_SLOW_MO_MS || 0) || 0;
const printMode = (process.env.RUNNER_PRINT_MODE || '').trim().toLowerCase();
const kioskPrintingEnabled =
  printMode === 'real' || (printMode === '' && process.env.RUNNER_KIOSK_PRINTING === 'true');
const launchArgs = [
  ...(kioskPrintingEnabled ? ['--kiosk-printing'] : []),
  ...(process.env.RUNNER_DISABLE_PRINT_PREVIEW === 'true' ? ['--disable-print-preview'] : []),
];
const launchOptions =
  slowMo > 0 || launchArgs.length > 0
    ? {
        ...(slowMo > 0 ? { slowMo } : {}),
        ...(launchArgs.length > 0 ? { args: launchArgs } : {}),
      }
    : undefined;
const testTimeout = Number(process.env.RUNNER_TEST_TIMEOUT_MS || 120_000) || 120_000;
const testDir = process.env.RUNNER_TEST_DIR || './tests/generated';
const defaultStorageState = resolve(__dirname, 'playwright/.auth/user.json');
const requestedStorageState = process.env.RUNNER_STORAGE_STATE || defaultStorageState;
const storageState =
  process.env.RUNNER_USE_STORAGE_STATE === 'true' && existsSync(requestedStorageState)
    ? requestedStorageState
    : undefined;
const proxyDisabled = process.env.RUNNER_DISABLE_PROXY === 'true';
const proxyServer = proxyDisabled
  ? undefined
  : process.env.RUNNER_PROXY_SERVER ||
    process.env.HTTPS_PROXY ||
    process.env.HTTP_PROXY ||
    undefined;
const proxyBypass = process.env.RUNNER_PROXY_BYPASS || process.env.NO_PROXY || undefined;
const proxy = proxyServer
  ? {
      server: proxyServer,
      bypass: proxyBypass,
      username: process.env.RUNNER_PROXY_USERNAME,
      password: process.env.RUNNER_PROXY_PASSWORD,
    }
  : undefined;

export default defineConfig({
  testDir,
  testMatch: '**/*.spec.ts',
  timeout: testTimeout,
  fullyParallel: false,
  workers: 1,
  use: {
    channel: browserChannel,
    launchOptions,
    proxy,
    storageState,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
  },
});
