const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'main/provision.html'), 'utf8');
const output = path.join(root, 'build-provisioning-test', 'ui-qa');
fs.mkdirSync(output, { recursive: true });

(async () => {
  const browser = await chromium.launch({ headless: true, executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe' });
  try {
    for (const [name, width, height] of [['mobile', 390, 844], ['small-mobile', 320, 640], ['desktop', 1280, 900]]) {
      const page = await browser.newPage({ viewport: { width, height } });
      let status = { state: 'provisioning', error: '', token: '0123456789abcdef0123456789abcdef', ip: '', session_open: true, busy: false, seconds_left: 590 };
      let submitted = null;
      let scans = 0;
      const errors = [];
      page.on('pageerror', err => errors.push(err.message));
      await page.route('http://192.168.4.1/**', async route => {
        const url = new URL(route.request().url());
        if (url.pathname === '/') return route.fulfill({ contentType: 'text/html; charset=utf-8', body: html });
        if (url.pathname === '/api/provision/status') return route.fulfill({ json: status });
        if (url.pathname === '/api/wifi/scan') {
          scans++;
          return route.fulfill({ json: { scanning: false, networks: [{ ssid: 'Home <network> & music', rssi: -42 }, { ssid: '家庭网络', rssi: -58 }] } });
        }
        if (url.pathname === '/api/provision/wifi') {
          assert.equal(route.request().headers()['x-provision-token'], status.token);
          submitted = route.request().postDataJSON();
          status = { ...status, state: 'validating', busy: true };
          return route.fulfill({ status: 202, json: { request_id: 1 } });
        }
        return route.fulfill({ status: 404 });
      });
      await page.goto('http://192.168.4.1/');
      await page.waitForFunction(() => document.getElementById('networks').options.length === 3);
      assert.equal(await page.locator('#networks option').nth(1).textContent(), 'Home <network> & music (-42 dBm)');
      await page.selectOption('#networks', 'Home <network> & music');
      await page.fill('#password', 'test-password');
      await page.check('#show');
      assert.equal(await page.locator('#password').getAttribute('type'), 'text');
      await page.screenshot({ path: path.join(output, `${name}.png`), fullPage: true });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      await page.click('#submit');
      await page.waitForFunction(() => document.getElementById('password').value === '');
      assert.deepEqual(submitted, { ssid: 'Home <network> & music', password: 'test-password' });
      status = { ...status, state: 'failed', error: 'connect_timeout', busy: false };
      await page.waitForFunction(() => document.getElementById('message').textContent.includes('连接超时'));
      assert.equal(await page.locator('#submit').isEnabled(), true);
      status = { ...status, state: 'saved', error: '', connected: true, ip: '192.168.1.123' };
      await page.waitForFunction(() => document.querySelector('#message a'));
      assert.equal(await page.locator('#message a').getAttribute('href'), 'http://192.168.1.123/');
      assert.equal(await page.locator('#submit').isDisabled(), true);
      await page.screenshot({ path: path.join(output, `${name}-saved.png`), fullPage: true });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
      assert.deepEqual(errors, []);
      assert.ok(scans > 0);
      await page.close();
    }
    console.log('Provisioning UI passed: 3 viewports, scan escaping, password toggle, token submission, failure retry and success.');
  } finally {
    await browser.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
