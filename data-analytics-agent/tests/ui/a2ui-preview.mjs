/** Exercise the metadata-only layout preview over the real API and saved dashboard. */
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const require = createRequire(path.join(root, 'frontend/package.json'));
const { chromium, expect } = require('@playwright/test');
const args = process.argv.slice(2);
const arg = (name, fallback) => args.includes(name) ? args[args.indexOf(name) + 1] : fallback;
const output = path.resolve(arg('--output', path.join(root, 'frontend/test-results/a2ui-preview')));
const frontend = path.resolve(arg('--frontend-root', path.join(root, 'frontend')));
const storage = path.join(output, 'storage');
const port = Number(arg('--api-port', '8802'));
const base = `http://127.0.0.1:${port}`;
fs.mkdirSync(output, { recursive: true });

async function json(endpoint, body) {
  const options = body ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  } : {};
  const response = await fetch(base + endpoint, options);
  if (!response.ok) throw new Error(`${response.status}: ${await response.text()}`);
  return response.json();
}

async function waitReady(child) {
  const deadline = Date.now() + 45_000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) throw new Error(`Fixture API exited (${child.exitCode}).`);
    try { if ((await fetch(base + '/health')).ok) return; } catch {}
    await new Promise(resolve => setTimeout(resolve, 150));
  }
  throw new Error('Fixture API did not become ready.');
}

async function evidence(scope) {
  const plots = scope.locator('.widget-chart .js-plotly-plot');
  await expect(plots).toHaveCount(2);
  await expect.poll(() => plots.evaluateAll(elements =>
    elements.every(element => Boolean(element.data?.length))
  )).toBe(true);
  const traces = await plots.evaluateAll(elements =>
    elements.map(element => element.data.map(({ name, x, y }) => ({ name, x, y })))
  );
  return {
    metrics: (await scope.locator('.widget-metric > .metric-value').allTextContents()).sort(),
    table: await scope.locator('.widget-table').getByRole('row').allTextContents(),
    traces,
  };
}

const steps = [];
const pageErrors = [];
const consoleErrors = [];
let api, browser;
try {
  const log = fs.openSync(path.join(output, 'api.log'), 'w');
  try {
    api = spawn(path.join(root, '.venv/bin/python'), [
      '-m', 'tests.ui.server', '--storage', storage, '--port', String(port), '--frontend-root', frontend,
      '--layout-fixtures',
    ], { cwd: root, stdio: ['ignore', log, log] });
  } finally {
    fs.closeSync(log);
  }
  await waitReady(api);
  const manifest = JSON.parse(fs.readFileSync(path.join(storage, 'ui-manifest.json'), 'utf8'));
  const conversation = `/api/conversations/${manifest.thread_id}`;
  const board = await json(`${conversation}/dashboards`, {
    run_id: manifest.run_id, request_id: 'a2ui-preview-fixture',
    spec: {
      title: 'Saved sales dashboard',
      components: [
        { id: 'sales', type: 'metric', metric: {
          label: 'Observed sales', result_id: manifest.result_id, column: 'sales',
          number_format: '.2f', suffix: ' source units',
        } },
        { id: 'followup-sales', type: 'metric', metric: {
          label: 'Next month sales', result_id: manifest.result_id, column: 'sales', row_index: 2,
          number_format: '.2f', suffix: ' source units',
        } },
        { id: 'trend', type: 'chart', chart_id: manifest.chart_id },
        { id: 'reference-trend', type: 'chart', chart_id: manifest.chart_id, span: 3 },
        { id: 'detail', type: 'table', title: 'Monthly sales rows', result_id: manifest.result_id },
        { id: 'notes', type: 'text', title: 'Scope note', body: 'Source completeness is unknown.' },
      ],
    },
  });
  const secondBoard = await json(`${conversation}/dashboards`, {
    run_id: manifest.empty_run_id, request_id: 'a2ui-empty-preview-fixture',
    spec: {
      title: 'Empty sales dashboard',
      components: [
        { id: 'empty-note', type: 'text', title: 'Empty selection note', body: 'This saved snapshot has no monthly sales rows.' },
        { id: 'empty-chart', type: 'chart', title: 'Empty monthly sales', empty_result_id: manifest.empty_result_id },
      ],
    },
  });
  const dashboardId = board.revision.dashboard_id;
  const dashboardApi = `${conversation}/dashboards/${dashboardId}`;
  const previewApi = `${dashboardApi}/surface`;
  const secondDashboardApi = `${conversation}/dashboards/${secondBoard.revision.dashboard_id}`;
  const dashboardUrl = `${base}/workspace/?thread=${manifest.thread_id}&dashboard=${dashboardId}`;
  const runsBefore = (await json(conversation)).run_ids;
  const chrome = process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
  browser = await chromium.launch({ headless: true, executablePath: fs.existsSync(chrome) ? chrome : undefined });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  page.on('pageerror', error => pageErrors.push(error.message));
  page.on('console', event => { if (event.type() === 'error') consoleErrors.push(event.text()); });
  const requests = [];
  page.on('request', request => {
    if (request.url().startsWith(`${base}/api/`)) requests.push(request);
  });
  await page.goto(dashboardUrl);
  const open = page.getByRole('button', { name: 'Preview layout', exact: true });
  const back = page.getByRole('button', { name: 'Back to dashboard', exact: true });
  const input = page.getByRole('textbox', { name: 'Layout instructions', exact: true });
  const generate = page.getByRole('button', { name: 'Generate preview', exact: true });
  const preview = page.getByRole('region', { name: 'Dashboard layout preview', exact: true });
  const originalEvidence = await evidence(page);
  expect(originalEvidence.metrics).toEqual(['100.00 source units', '120.00 source units']);
  const beforeOpen = requests.length;
  await open.press('Enter');
  await expect(page.getByRole('heading', { name: 'Preview dashboard layout', exact: true })).toBeFocused();
  expect(requests.slice(beforeOpen)).toHaveLength(0);
  await input.fill('Lead with the scope and table.');
  await input.press('Tab');
  await expect(generate).toBeFocused();
  const generated = page.waitForResponse(response => response.url() === base + previewApi);
  await generate.press('Enter');
  const response = await generated;
  expect(response.status()).toBe(200);
  expect(response.request().postDataJSON()).toEqual({
    expected_revision: board.revision.revision_id, instruction: 'Lead with the scope and table.',
  });
  await expect(preview).toBeVisible();
  await expect(preview.locator('.dashboard-widget h3')).toHaveText([
    'Scope note', 'Monthly sales rows', 'Monthly sales by region', 'Monthly sales by region', 'Next month sales', 'Observed sales',
  ]);
  await expect(preview.locator('.widget-table.span-1')).toBeVisible();
  expect(await evidence(preview)).toEqual(originalEvidence);
  await expect(preview.getByText('Source completeness is unknown.', { exact: true })).toBeVisible();
  expect(requests.slice(beforeOpen).map(request => [request.method(), request.url()])).toEqual([
    ['POST', base + previewApi],
  ]);
  steps.push('Keyboard flow and multiple charts, metrics, table and note parity');

  await input.fill('Lead with metrics and widen the table.');
  const regenerated = page.waitForResponse(result => result.url() === base + previewApi);
  await generate.click();
  const updated = await regenerated;
  expect(updated.status()).toBe(200);
  expect(updated.request().postDataJSON().expected_revision).toBe(board.revision.revision_id);
  await expect(preview.locator('.dashboard-widget h3')).toHaveText([
    'Observed sales', 'Next month sales', 'Monthly sales by region', 'Monthly sales by region', 'Monthly sales rows', 'Scope note',
  ]);
  await expect(preview.locator('.widget-table.span-3')).toBeVisible();
  expect(await evidence(preview)).toEqual(originalEvidence);
  steps.push('Two successful layouts change order and width on the same revision');

  await page.setViewportSize({ width: 375, height: 812 });
  await expect(preview).toBeVisible();
  const bounds = await preview.locator('.dashboard-widget').evaluateAll(cards => cards.map(card => card.getBoundingClientRect().toJSON()));
  expect(bounds.every(card => card.left >= 0 && card.right <= 376)).toBe(true);
  expect(bounds.map(card => Math.round(card.left))).toEqual(Array(bounds.length).fill(Math.round(bounds[0].left)));
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(376);
  await page.screenshot({ path: path.join(output, 'phone-preview.png'), fullPage: true });
  await back.press('Enter');
  await expect(open).toBeFocused();
  await expect(preview).toHaveCount(0);
  steps.push('Phone reflow and focus restoration');
  await page.setViewportSize({ width: 1440, height: 1000 });

  const pattern = base + previewApi;
  await page.route(pattern, async route => {
    const upstream = await route.fetch();
    await route.fulfill({ response: upstream, json: { ...await upstream.json(), revision_id: 'another-revision' } });
  });
  await open.click();
  await input.fill('Try a second layout.');
  await generate.click();
  await expect(page.getByRole('alert')).toContainText('could not be verified');
  await expect(preview).toHaveCount(0);
  await expect(open).toBeFocused();
  await page.unroute(pattern);
  steps.push('Mismatched response cannot render');

  let releaseResponse, finishResponse, upstreamStatus;
  const responseHeld = new Promise(resolve => { releaseResponse = resolve; });
  const responseFinished = new Promise(resolve => { finishResponse = resolve; });
  await page.route(pattern, async route => {
    try {
      const upstream = await route.fetch();
      upstreamStatus = upstream.status();
      await responseHeld;
      // Switching dashboards cancels the old preview request in the browser.
      await route.fulfill({ response: upstream }).catch(() => {});
    } finally {
      finishResponse();
    }
  });
  try {
    await open.click();
    await input.fill('Show the table first.');
    await generate.click();
    await expect(page.getByText('Generating dashboard layout…', { exact: true })).toBeVisible();
    await expect.poll(() => upstreamStatus).toBe(200);
    await page.getByLabel('Saved dashboard', { exact: true }).selectOption(secondBoard.revision.dashboard_id);
    await expect(page.getByRole('heading', { name: 'Empty sales dashboard', exact: true })).toBeVisible();
    await expect(preview).toHaveCount(0);
    await open.click();
    await input.fill('Show the empty chart first.');
    const secondGenerated = page.waitForResponse(result => result.url() === `${base}${secondDashboardApi}/surface`);
    await generate.click();
    const secondResponse = await secondGenerated;
    expect(secondResponse.status()).toBe(200);
    expect(secondResponse.request().postDataJSON().expected_revision).toBe(secondBoard.revision.revision_id);
    await expect(preview.locator('.dashboard-widget h3')).toHaveText(['Empty monthly sales', 'Empty selection note']);
  } finally {
    releaseResponse();
  }
  await responseFinished;
  await page.unroute(pattern);
  await expect(preview.locator('.widget-chart')).toContainText('No rows match the applied filters.');
  await expect(preview.locator('.js-plotly-plot')).toHaveCount(0);
  await expect(preview.getByText('This saved snapshot has no monthly sales rows.', { exact: true })).toBeVisible();
  await back.click();
  await page.getByLabel('Saved dashboard', { exact: true }).selectOption(dashboardId);
  await expect(page.getByRole('heading', { name: 'Saved sales dashboard', exact: true })).toBeVisible();
  expect(await evidence(page)).toEqual(originalEvidence);
  expect((await json(conversation)).run_ids).toEqual(runsBefore);
  expect(await json(dashboardApi)).toEqual(board);
  expect(await json(secondDashboardApi)).toEqual(secondBoard);
  steps.push('Latest preview survives dashboard switching and renders an empty saved chart');
} catch (error) {
  process.stderr.write(`${error.stack || error}\n`);
  process.exitCode = 1;
} finally {
  await browser?.close();
  api?.kill('SIGTERM');
  if (pageErrors.length || consoleErrors.length) process.exitCode = 1;
  const receipt = { status: process.exitCode ? 'fail' : 'pass', steps, page_errors: pageErrors, console_errors: consoleErrors };
  fs.writeFileSync(path.join(output, 'receipt.json'), JSON.stringify(receipt, null, 2));
  process.stdout.write(`${JSON.stringify(receipt)}\n`);
}
