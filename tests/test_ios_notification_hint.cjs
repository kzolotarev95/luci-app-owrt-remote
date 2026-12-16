// Клиентская подмена подсказок Web Push для IPA (WKWebView не даёт
// Service Worker / PushManager / Notification). Скрипт берётся из исходника
// Swift (единственный источник правды) и проверяется на минимальном DOM-стабе
// без браузера; реальная HTML-проверка Playwright выполняется, если playwright
// установлен (qa-build).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// 1. Извлекаем инжектируемый скрипт из HubWebView.swift.
const swiftPath = path.resolve('ios/OWRTHub/HubWebView.swift');
const swift = fs.readFileSync(swiftPath, 'utf8');
const marker = 'static let notificationHintFixScript = WKUserScript(';
const start = swift.indexOf(marker);
assert.notEqual(start, -1, 'notificationHintFixScript объявлен в HubWebView.swift');
const tail = swift.slice(start + marker.length);
const match = tail.match(/source:\s*"""([\s\S]*?)"""\s*,\s*injectionTime/);
assert(match, 'source-литерал notificationHintFixScript извлечён');
const script = match[1];

// 2. Синтаксис валиден.
assert.doesNotThrow(() => new vm.Script(script), 'инжектируемый JS без синтаксических ошибок');

// 3. Логика на минимальном DOM-стабе с рабочим MutationObserver.
function buildStub() {
  const elements = {};
  const observers = [];
  class MutationObserver {
    constructor(callback) { this.callback = callback; }
    observe() { observers.push(this.callback); }
    disconnect() {}
  }
  function fire() { for (const callback of [...observers]) callback(); }
  function makeElement(id) {
    return {
      id,
      _text: '',
      get textContent() { return this._text; },
      set textContent(value) { this._text = String(value); fire(); },
    };
  }
  const document = {
    documentElement: makeElement('html'),
    getElementById(id) {
      if (!elements[id]) elements[id] = makeElement(id);
      return elements[id];
    },
    addEventListener() {},
  };
  const window = { MutationObserver };
  const context = vm.createContext({ document, window, MutationObserver });
  new vm.Script(script).runInContext(context);
  return { document, window };
}

const { document } = buildStub();

function setText(id, text) { document.getElementById(id).textContent = text; }
function textOf(id) { return document.getElementById(id).textContent; }
function assertCleared(id, replacement) {
  assert.ok(!/домой|home screen|не дал push api/i.test(textOf(id)),
    `${id} без упоминания экрана «Домой»: ${textOf(id)}`);
  assert.equal(textOf(id), replacement, `${id} заменён понятным статусом IPA`);
}

// Статичная подсказка #notifyHint (два серверных варианта).
setText('notifyHint', 'Web Push для входов в панель, смены IP и запуска VPS/Hub. На iOS включай из приложения Hub с экрана Домой.');
assertCleared('notifyHint', 'В IPA push-уведомления недоступны: WKWebView на iPhone не даёт Service Worker и Push API. События Hub видны в списке ниже.');
setText('notifyHint', 'Web Push для входов в панель, смены IP и запуска VPS/Hub. На iPhone включай из приложения Hub с экрана Домой.');
assertCleared('notifyHint', 'В IPA push-уведомления недоступны: WKWebView на iPhone не даёт Service Worker и Push API. События Hub видны в списке ниже.');

// Тост #routerMsg (то, что сервер показывает при нажатии «Включить Push»).
setText('routerMsg', 'Этот iOS-браузер не дал Push API. Проверь iOS 16.4+, разрешения уведомлений для веб-приложений и открой Hub именно с экрана Домой.');
assertCleared('routerMsg', 'В IPA push недоступен: WKWebView не даёт Service Worker, PushManager и Notification. События Hub доступны в списке ниже (раздел «Уведомления»).');

// #notifyStatus: понятный статус + сохраняем диагностику «Текущее состояние».
setText('notifyStatus', 'Push недоступен: Этот iOS-браузер не дал Push API. Проверь iOS 16.4+ и открой Hub именно с экрана Домой. Текущее состояние: ver=1, perm=none, secure=yes, sw=no, push=no, notify=no, standalone=yes, reason=pushManager');
assert.ok(!/домой|не дал push api/i.test(textOf('notifyStatus')), 'notifyStatus без «Домой»');
assert.ok(textOf('notifyStatus').startsWith('Push недоступен в IPA:'), 'notifyStatus начинается с понятного статуса');
assert.ok(textOf('notifyStatus').includes('Текущее состояние: ver=1'), 'диагностика сохранена');

// Кнопка: запасной случай, если лейбл вдруг предлагает добавить на экран.
setText('notifyEnable', 'iOS: добавь на экран');
assert.equal(textOf('notifyEnable'), 'Push недоступен', 'лейбл кнопки исправлен');

// Непрошенные сообщения routerMsg (не про push) не трогаем.
setText('routerMsg', 'Роутер перезагружен');
assert.equal(textOf('routerMsg'), 'Роутер перезагружен', 'сторонние сообщения не меняются');

console.log('IOS_NOTIFICATION_HINT_OK swift_script_and_dom_stub');

// 4. (Опционально) реальная HTML-проверка через Playwright, если установлен.
let playwright;
try { playwright = require('playwright'); } catch { playwright = null; }
if (!playwright) {
  console.log('IOS_NOTIFICATION_HINT_SKIP_PLAYWRIGHT playwright not installed');
  process.exit(0);
}

(async () => {
  const { execFileSync } = require('node:child_process');
  const out = path.resolve('.test-output/ios-notification-hint');
  fs.mkdirSync(out, { recursive: true });
  const now = Math.floor(Date.now() / 1000);
  execFileSync(process.env.TEST_PYTHON || 'python', ['-c', String.raw`
import importlib.util, os, sys, tempfile, json
from pathlib import Path
from unittest import mock
with tempfile.TemporaryDirectory() as state:
 os.environ['OWRT_REMOTE_STATE_DIR'] = state
 spec = importlib.util.spec_from_file_location('ios_notification_hub', 'vps/owrt-remote-hub.py')
 h = importlib.util.module_from_spec(spec); sys.modules[spec.name] = h; spec.loader.exec_module(h)
 with mock.patch.object(h, 'load_auth', return_value={'username': 'owner', 'captcha': {'mode': 'digits'}}), \
      mock.patch.object(h, 'web_push_backend_status', return_value={'ready': False}):
  html = h.dashboard_html([], 'owner', auth_bootstrap={'username': 'owner', 'is_owner': True})
 Path('.test-output/ios-notification-hint/actual.html').write_text(html, encoding='utf-8')
`]);
  const html = fs.readFileSync(path.join(out, 'actual.html'), 'utf8');
  const iosUA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1';

  for (const engine of [playwright.webkit, playwright.chromium]) {
    let browser;
    try { browser = await engine.launch({ headless: true, ...(engine === playwright.chromium ? { channel: 'chrome' } : {}) }); }
    catch (error) { console.log('IOS_NOTIFICATION_HINT_SKIP_ENGINE', engine.name(), error.message.split('\n')[0]); continue; }
    try {
      const context = await browser.newContext({ viewport: { width: 390, height: 844 }, userAgent: iosUA, isMobile: true, hasTouch: true });
      await context.addInitScript(() => Object.defineProperty(navigator, 'standalone', { value: true }));
      await context.addInitScript(script);
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', (error) => errors.push(error.message));
      await page.route('**/*', (route) => {
        const u = new URL(route.request().url());
        if (u.pathname === '/') return route.fulfill({ contentType: 'text/html; charset=utf-8', body: html });
        if (u.pathname === '/api/auth/meta') return route.fulfill({ json: { auth: { username: 'owner', is_owner: true } } });
         if (u.pathname.endsWith('.js')) return route.fulfill({ contentType: 'text/javascript; charset=utf-8', body: '' });
        return route.fulfill({ json: { ok: true, routers: [], groups: [], sessions: [], notifications: [] } });
      });
      await page.goto('https://hub.test/');
      await page.waitForFunction(() => document.querySelector('.notifyHint') && !/домой/i.test(document.querySelector('.notifyHint').textContent));
      assert.ok((await page.locator('.notifyHint').textContent()).includes('WKWebView'), 'notifyHint заменён в реальном HTML');
      await page.evaluate(() => showRouterMsg('Этот iOS-браузер не дал Push API. Проверь iOS 16.4+ и открой Hub именно с экрана Домой.', false));
      await page.waitForFunction(() => !/домой/i.test(document.getElementById('routerMsg').textContent));
      assert.ok((await page.locator('#routerMsg').textContent()).includes('раздел «Уведомления»'), 'routerMsg заменён после showRouterMsg');
      assert.deepEqual(errors, [], 'нет ошибок скрипта');
      console.log('IOS_NOTIFICATION_HINT_OK', engine.name());
    } finally { await browser.close(); }
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
