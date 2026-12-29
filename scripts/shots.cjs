/* The browser part of `scripts/check.py shots`. Usage: node scripts/shots.cjs <config.json> */
'use strict';

const { execFile } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const SIGNED_OUT = ['/login', '/register', '/forgot-password', '/reset-password', '/privacy', '/terms'];
// The paths that show nothing for a brand-new account.
const EMPTY_PATHS = ['/history', '/connections'];
const VIEWPORTS = { desktop: { width: 1366, height: 860 }, phone: { width: 390, height: 844 } };
const THEMES = ['dark', 'light'];
const MAX_OFFENDERS = 5;
// The detector's rules that measure. Its rules of taste are left out: DESIGN.md decides those.
const MEASURED = [
  'low-contrast', 'gray-on-color', 'text-overflow', 'clipped-overflow-container', 'text-occlusion',
  'first-viewport-column-overflow', 'content-hidden-at-rest', 'broken-image',
  'script-error', 'skipped-heading', 'tiny-text', 'undersized-ui-text', 'cramped-padding',
];
const DETECTOR = path.join(__dirname, '..', '.claude', 'skills', 'impeccable', 'scripts', 'impeccable');

function pageName(target) {
  return target.replace(/^\/+|\/+$/g, '').replace(/[^a-zA-Z0-9-]+/g, '-') || 'workspace';
}

/* Runs in the page: the outermost visible elements that stick out of the viewport on the right. */
function overflowing() {
  const limit = document.documentElement.clientWidth;
  const root = [document.body, document.documentElement];
  // Inside a box that scrolls or clips sideways, nothing sticks out of the page.
  const boxed = (el) => {
    for (let p = el.parentElement; p && !root.includes(p); p = p.parentElement) {
      if (getComputedStyle(p).overflowX !== 'visible') return true;
    }
    return false;
  };
  const found = [];
  for (const el of document.body.querySelectorAll('*')) {
    const box = el.getBoundingClientRect();
    if (box.width === 0 || box.right <= limit + 1 || found.some((f) => f.el.contains(el))) continue;
    if (!el.checkVisibility({ opacityProperty: true, visibilityProperty: true }) || boxed(el)) continue;
    found.push({ el, over: Math.round(box.right - limit) });
  }
  return found.map(({ el, over }) => {
    const classes = (el.getAttribute('class') || '').trim().split(/\s+/).slice(0, 3).join('.');
    const text = (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 30);
    return `${el.tagName.toLowerCase()}${classes ? '.' + classes : ''} +${over}px "${text}"`;
  });
}

async function newContext(browser, config, options) {
  return browser.newContext({ baseURL: config.baseUrl, reducedMotion: 'reduce', ...options });
}

async function signIn(browser, config, identifier) {
  const context = await newContext(browser, config, {});
  const response = await context.request.post('/api/v1/auth/login', {
    data: { identifier, password: config.password },
  });
  if (!response.ok()) throw new Error(`sign-in answered ${response.status()}`);
  const state = await context.storageState();
  await context.close();
  return state;
}

/* What Impeccable's detector measures in the page as it is shown, signed in. It picks the page by its title. */
async function detect(port, page, title) {
  await page.evaluate((text) => { document.title = text; }, title);
  const args = ['detect', '--cdp', String(port), '--target', title, '--json', '--no-config'];
  return new Promise((resolve, reject) => {
    execFile(DETECTOR, args, { maxBuffer: 1 << 24 }, (error, stdout, stderr) => {
      try {
        resolve(JSON.parse(stdout).filter((f) => MEASURED.includes(f.antipattern))
          .map((f) => `${f.antipattern}: ${f.snippet}`));
      } catch {
        reject(new Error(`detector: ${(stderr || error?.message || 'no output').trim().split('\n')[0]}`));
      }
    });
  });
}

async function shoot(context, target, file, debugPort) {
  const page = await context.newPage();
  const problems = [];
  let measured = [];
  page.on('pageerror', (error) => problems.push(`page error: ${error.message}`));
  page.on('console', (message) => {
    if (message.type() === 'error') problems.push(`console: ${message.text()} ${message.location().url}`.trim());
  });
  try {
    const response = await page.goto(target, { waitUntil: 'networkidle' });
    if (!response.ok()) problems.push(`answered ${response.status()}`);
    const landed = new URL(page.url()).pathname;
    if (landed !== new URL(target, page.url()).pathname) problems.push(`redirected to ${landed}`);
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({ path: file, animations: 'disabled' });
    const offenders = await page.evaluate(overflowing);
    problems.push(...offenders.slice(0, MAX_OFFENDERS).map((o) => `overflow: ${o}`));
    if (offenders.length > MAX_OFFENDERS) problems.push(`overflow: ${offenders.length - MAX_OFFENDERS} more`);
    if (debugPort) measured = await detect(debugPort, page, path.basename(file));
  } catch (error) {
    problems.push(error.message.split('\n')[0]);
  } finally {
    await page.close();
  }
  return { problems, measured };
}

async function main() {
  const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  const debugPort = config.debugPort;
  const browser = await chromium.launch({ args: debugPort ? [`--remote-debugging-port=${debugPort}`] : [] });
  try {
    const signedIn = await signIn(browser, config, config.admin);
    const jobs = config.paths.map((target) => ({
      target,
      name: pageName(target),
      state: SIGNED_OUT.includes(target.split('?')[0]) ? undefined : signedIn,
    }));
    const emptyPaths = config.paths.filter((target) => EMPTY_PATHS.includes(target));
    if (config.empty && emptyPaths.length) {
      const state = await signIn(browser, config, config.empty);
      jobs.push(...emptyPaths.map((target) => ({ target, name: `${pageName(target)}-empty`, state })));
    }

    const combos = Object.keys(VIEWPORTS).flatMap((size) => THEMES.map((theme) => ({ size, theme })));
    const results = await Promise.all(combos.map(async ({ size, theme }) => {
      const contexts = new Map();
      const images = [];
      for (const job of jobs) {
        if (!contexts.has(job.state)) {
          contexts.set(job.state, await newContext(browser, config, {
            viewport: VIEWPORTS[size], colorScheme: theme, storageState: job.state,
          }));
        }
        const image = `${job.name}-${size}-${theme}.png`;
        const file = path.join(config.outDir, image);
        images.push({ image, ...await shoot(contexts.get(job.state), job.target, file, debugPort) });
      }
      return images;
    }));

    const images = results.flat();
    const bad = images.filter((i) => i.problems.length).sort((a, b) => a.image.localeCompare(b.image));
    for (const { image, problems } of bad) {
      console.log(image);
      for (const problem of problems) console.log(`  ${problem}`);
    }
    // The same finding shows on many images, so each is printed once. It is for a person to judge: no failure.
    const seen = new Map();
    for (const { image, measured } of images) {
      for (const finding of new Set(measured)) seen.set(finding, [...(seen.get(finding) || []), image]);
    }
    for (const [finding, on] of seen) console.log(`measured ${finding} (${on.length} images, first ${on[0]})`);
    console.log(`${images.length} images, ${bad.length} with problems`);
    process.exitCode = bad.length ? 1 : 0;
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.log(error.message.split('\n')[0]);
  process.exitCode = 1;
});
