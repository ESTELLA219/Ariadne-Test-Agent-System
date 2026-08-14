import { defineConfig } from '@playwright/test';

const browserChannel = process.env.RUNNER_BROWSER_CHANNEL || undefined;
const slowMo = Number(process.env.RUNNER_SLOW_MO_MS || 0) || 0;
const testTimeout = Number(process.env.RUNNER_TEST_TIMEOUT_MS || 120_000) || 120_000;
const proxyServer =
  process.env.RUNNER_PROXY_SERVER ||
  process.env.HTTPS_PROXY ||
  process.env.HTTP_PROXY ||
  undefined;
const proxy = proxyServer
  ? {
      server: proxyServer,
      username: process.env.RUNNER_PROXY_USERNAME,
      password: process.env.RUNNER_PROXY_PASSWORD,
    }
  : undefined;

export default defineConfig({
  testDir: './tests',
  testMatch: 'auth.setup.ts',
  timeout: testTimeout,
  fullyParallel: false,
  workers: 1,
  use: {
    channel: browserChannel,
    launchOptions: slowMo > 0 ? { slowMo } : undefined,
    proxy,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
  },
});
