import { spawn } from 'node:child_process'
import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { setTimeout as delay } from 'node:timers/promises'

function detectChrome() {
  const list = [
    process.env.CHROME_BIN, '/usr/bin/chromium', '/usr/bin/chromium-browser',
    '/usr/bin/google-chrome-stable', '/usr/bin/google-chrome',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ].filter(Boolean)
  return list.find((p) => existsSync(p)) ?? list.at(-1)
}

function parseArgs(argv) {
  const opts = { mode: argv[0] ?? 'smoke', url: 'http://127.0.0.1:8080/miniapp/', port: 9333, seconds: 60, tab: 0, closed: false, out: null, after: 0, chrome: detectChrome(), init: null }
  const nums = new Set(['port', 'seconds', 'tab', 'after'])
  for (let i = 1; i < argv.length; i += 1) {
    const flag = argv[i]
    if (flag === '--closed') { opts.closed = true; continue }
    const key = flag.startsWith('--') ? flag.slice(2) : ''
    if (key in opts) opts[key] = nums.has(key) ? Number(argv[++i]) : argv[++i]
  }
  if (!opts.init) throw new Error('--init <signed Telegram stub file> is required')
  return opts
}

const options = parseArgs(process.argv.slice(2))
const NOISE = 'Обновить|обновите|Проверить состояние|требует проверки|Нет связи|Данные устарели|Снимок устарел|Проверка прав устарела'
const PULL_GAP = `(() => {
  const sh = document.querySelector('.shell').getBoundingClientRect(), sp = document.querySelector('.pull-refresh-spinner')?.getBoundingClientRect()
  const ct = document.querySelector('.shell-content').getBoundingClientRect(), rw = document.querySelector('.shell-content .screen > *')?.getBoundingClientRect()
  return { shift: Math.round(ct.top - sh.top), spinnerTop: sp ? Math.round(sp.top - sh.top) : null, spinnerSize: sp ? Math.round(sp.height) : null, firstRowTop: rw ? Math.round(rw.top - sh.top) : null, coversContent: Boolean(sp && rw && sp.bottom > rw.top) }
})()`

const WS_PATCH = `window.__ws = { opened: 0, closed: 0, live: 0 };
const OrigWS = window.WebSocket;
window.WebSocket = function (...args) {
  const s = new OrigWS(...args); window.__ws.opened += 1; window.__ws.live += 1;
  const markClosed = () => { if (s.__counted) return; s.__counted = true; window.__ws.live -= 1; window.__ws.closed += 1 };
  const origClose = s.close.bind(s);
  s.close = (...a) => { if (s.readyState !== 3) markClosed(); return origClose(...a) };
  s.addEventListener('close', markClosed); return s;
}; window.WebSocket.prototype = OrigWS.prototype;`

async function browserEndpoint(port) {
  for (let i = 0; i < 60; i += 1) {
    try { const r = await fetch(`http://127.0.0.1:${port}/json/version`); if (r.ok) return (await r.json()).webSocketDebuggerUrl } catch {}
    await delay(250)
  }
  throw new Error('Chrome did not expose a debugging endpoint')
}

async function main() {
  const chrome = spawn(options.chrome, [
    '--headless=new', `--remote-debugging-port=${options.port}`,
    // Per-PID profile dir avoids Chrome exiting immediately on stale SIGKILL locks.
    `--user-data-dir=/tmp/chrome-miniapp-audit-${options.port}-${process.pid}`,
    '--no-first-run', '--no-default-browser-check', '--disable-gpu', 'about:blank',
  ], { stdio: 'ignore' })

  const socket = new WebSocket(await browserEndpoint(options.port))
  await new Promise((res, rej) => { socket.addEventListener('open', res, { once: true }); socket.addEventListener('error', rej, { once: true }) })

  let nextId = 1
  const pending = new Map(), events = []
  socket.addEventListener('message', ({ data }) => {
    const msg = JSON.parse(data)
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id); pending.delete(msg.id)
      if (msg.error) reject(new Error(msg.error.message)); else resolve(msg.result)
    } else if (msg.method) events.push(msg)
  })

  const send = (method, params = {}, sid) => {
    const id = nextId++
    socket.send(JSON.stringify(sid ? { id, method, params, sessionId: sid } : { id, method, params }))
    return new Promise((resolve, reject) => pending.set(id, { resolve, reject }))
  }
  const waitEvent = async (method, sid, ms = 20_000) => {
    const t0 = Date.now()
    for (;;) {
      const hit = events.find((e) => e.method === method && (!sid || e.sessionId === sid))
      if (hit) return hit
      if (Date.now() - t0 > ms) throw new Error(`timeout waiting for ${method}`)
      await delay(50)
    }
  }

  const { targetId } = await send('Target.createTarget', { url: 'about:blank' })
  const { sessionId: sid } = await send('Target.attachToTarget', { targetId, flatten: true })
  for (const m of ['Page.enable', 'Runtime.enable', 'Network.enable']) await send(m, {}, sid)
  // Block telegram-web-app.js so outside Telegram it cannot overwrite the signed initData stub.
  await send('Network.setBlockedURLs', { urls: ['https://telegram.org/*'] }, sid)
  await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 780, deviceScaleFactor: 2, mobile: true }, sid)
  await send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 1 }, sid)
  await send('Page.addScriptToEvaluateOnNewDocument', { source: readFileSync(options.init, 'utf8') }, sid)
  await send('Page.addScriptToEvaluateOnNewDocument', { source: WS_PATCH }, sid)

  const evalJs = async (expression, ms = 15_000) => {
    const out = await Promise.race([
      send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true }, sid).then((r) => ({ r })),
      delay(ms).then(() => ({ timedOut: true })),
    ])
    if (out.timedOut) throw new Error(`evaluate stalled for ${ms} ms: ${expression.slice(0, 90)}`)
    if (out.r.exceptionDetails) throw new Error(JSON.stringify(out.r.exceptionDetails).slice(0, 400))
    return out.r.result.value
  }
  const waitFor = (expr) => evalJs(`new Promise((done) => { const t = setInterval(() => { if (${expr}) { clearInterval(t); done(true) } }, 200); setTimeout(() => { clearInterval(t); done(false) }, 20000) })`, 25_000)
  const touch = (type, pts) => send('Input.dispatchTouchEvent', { type, touchPoints: pts }, sid)
  const pull = async (x, y, steps) => { await touch('touchStart', [{ x, y }]); for (const s of steps) { await touch('touchMove', [{ x, y: y + s }]); await delay(60) } }
  const posts = () => events.filter((e) => e.method === 'Network.requestWillBeSent' && e.params.request.url.includes('/miniapp/api/'))
    .map((e) => `${e.params.request.method} ${e.params.request.url.split('/miniapp/api/')[1]} ${e.params.request.postData || ''}`)
  const shot = async (path) => writeFileSync(path, Buffer.from((await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false }, sid)).data, 'base64'))
  const clickTab = async (i, ms = 1200) => { await evalJs(`([...document.querySelectorAll('.nav-item')][${i}].click(), true)`); if (ms) await delay(ms) }
  const clickMatch = async (sel, needle, ms = 0) => {
    await evalJs(`(() => { const el = [...document.querySelectorAll(${JSON.stringify(sel)})].find((n) => n.innerText.includes(${JSON.stringify(needle)})); if (!el) throw new Error('missing ' + ${JSON.stringify(needle)}); el.click(); return true })()`)
    if (ms) await delay(ms)
  }
  const captureView = (len = 700, extra = '') => evalJs(`({ text: document.body.innerText.replace(/\\n{2,}/g, '\\n').slice(0, ${len}), noise: (document.body.innerText.match(new RegExp(${JSON.stringify(NOISE)}, 'gi')) || []), ${extra} })`)
  const out = (v) => console.log(JSON.stringify(v, null, 1))

  await send('Page.navigate', { url: options.url }, sid)
  await waitEvent('Page.loadEventFired', sid); await delay(4000)
  if (!await waitFor("document.querySelector('.shell-content')")) throw new Error('Mini App shell never mounted (session rejected?)')
  if (await evalJs("document.body.innerText.includes('Откройте из бота')")) throw new Error('Mini App rejected the signed session: re-mint init stub before auditing')
  if (options.tab) await clickTab(options.tab, 2500)
  if (options.closed) await clickMatch('[role=tab]', 'Закрытые', 3000)

  const modes = {
    async smoke() {
      const st = await evalJs(`({ text: document.body.innerText.slice(0, 700), initLen: (window.Telegram?.WebApp?.initData || '').length, railVisible: !!document.querySelector('.live-status'), demands: (document.body.innerText.match(new RegExp(${JSON.stringify(NOISE)}, 'gi')) || []), updateButtons: [...document.querySelectorAll('button')].map((b) => b.innerText.trim()).filter((t) => /обнов|повтор/i.test(t)) })`)
      out({ ...st, posts: posts().slice(-8) })
    },
    async swipe() {
      const box = await evalJs(`(() => { const r = document.querySelector('.shell-content').getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + 6 } })()`)
      const before = posts().length
      await pull(box.x, box.y, [12, 26, 44, 62, 80, 96])
      const mid = await evalJs(`({ phase: document.querySelector('.pull-refresh').dataset.phase, distance: document.querySelector('.shell').style.getPropertyValue('--pull-distance'), label: document.querySelector('.pull-refresh').innerText.trim(), gap: ${PULL_GAP}, swipes: window.__audit.swipes.map((s) => s[0]) })`)
      if (options.out) await shot(`${options.out}.pulling.png`)
      await touch('touchEnd', []); await delay(300)
      const released = await evalJs(`({ phase: document.querySelector('.pull-refresh').dataset.phase, label: document.querySelector('.pull-refresh').innerText.trim(), gap: ${PULL_GAP}, swipes: window.__audit.swipes.map((s) => s[0]), haptics: window.__audit.haptics.map((h) => h[0] + ':' + h[1]) })`)
      if (options.out) await shot(`${options.out}.refreshing.png`)
      await delay(4000)
      out({ mid, released, settled: await evalJs(`({ phase: document.querySelector('.pull-refresh').dataset.phase })`), requests: posts().slice(before) })

      await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 360, deviceScaleFactor: 2, mobile: true }, sid); await delay(400)
      const scrolled = await evalJs(`(() => { const el = document.querySelector('.shell-content'); el.scrollTop = 200; return { scrollTop: el.scrollTop, scrollHeight: el.scrollHeight, clientHeight: el.clientHeight } })()`)
      const sb = posts().length
      await pull(box.x, 20, [20, 45, 70])
      const duringScroll = await evalJs(`({ phase: document.querySelector('.pull-refresh').dataset.phase, scrollTop: document.querySelector('.shell-content').scrollTop })`)
      await touch('touchEnd', []); await delay(2500)
      out({ scrolledContext: scrolled, duringScroll, requestsWhileScrolled: posts().slice(sb), swipes: await evalJs(`window.__audit.swipes.map((s) => s[0])`) })
    },
    async series() {
      const report = {}
      for (const [i, lbl] of ['Главная', 'Позиции', 'Активность', 'Настройки'].entries()) {
        await clickTab(i, 2500); report[lbl] = await captureView(700, "rail: (document.querySelector('.live-status') || {}).innerText || null")
      }
      out(report)
    },
    async nested() {
      const report = {}, specs = [
        [0, 'Статус системы', () => evalJs("document.querySelector('.summary-status').click()"), 900, true],
        [0, 'Риск на Stop', () => clickMatch('.summary-row', 'Риск на сделку'), 900, true],
        [0, 'Account Builder', () => evalJs("document.querySelector('.wallet-chip').click()"), 900, true],
        [3, 'Экран уведомлений', () => clickMatch('.row, button', 'Уведомления в Telegram'), 700, false],
        [1, 'Закрытые сделки', () => clickMatch('[role=tab]', 'Закрытые'), 900, false],
        [3, 'Безопасность', () => clickMatch('.row, button', 'Безопасность'), 500, false],
        [3, 'Помощь', () => clickMatch('.row, button', 'Как работает копирование'), 500, false],
      ]
      for (const [tab, lbl, open, len, det] of specs) {
        await clickTab(0); if (tab) await clickTab(tab, tab === 1 ? 2000 : 1400)
        await open(); await delay(2600)
        report[lbl] = await captureView(len, det ? "heading: (document.querySelector('.screen h1') || {}).innerText || null, buttons: [...document.querySelectorAll('button')].map((b) => b.innerText.trim()).filter(Boolean).slice(0, 14)" : '')
      }
      out(report)
    },
    async jitter() {
      await waitFor("document.querySelector('.freshness')?.innerText.trim()"); await delay(2000)
      await evalJs(`(() => {
        window.__mutations = [];
        const where = (n) => { const el = n.nodeType === 3 ? n.parentElement : n; return el ? (el.closest('.live-status,.summary-status,.freshness,.position-warning,.stale-note,.info-box,.error-box,.pull-refresh') || el).className || el.tagName : null };
        new MutationObserver((recs) => { for (const r of recs) { const at = Date.now();
          if (r.type === 'characterData') window.__mutations.push({ at, kind: 'text', where: where(r.target), value: String(r.target.data).slice(0, 60) });
          else if (r.type === 'childList') { const added = [...r.addedNodes].map((n) => (n.textContent || '').trim().slice(0, 60)).filter(Boolean), removed = [...r.removedNodes].map((n) => (n.textContent || '').trim().slice(0, 60)).filter(Boolean); if (added.length || removed.length) window.__mutations.push({ at, kind: 'nodes', where: where(r.target), added, removed }); }
          else if (r.type === 'attributes') window.__mutations.push({ at, kind: 'attr', where: where(r.target), name: r.attributeName, value: String(r.target.getAttribute(r.attributeName)).slice(0, 60) });
        } }).observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['class', 'data-phase', 'style'] });
        return true;
      })()`)
      console.log(`recording ${options.seconds}s of DOM mutations on the visible surface...`)
      await delay(options.seconds * 1000)
      const log = await evalJs('window.__mutations')
      const warnings = log.filter((x) => !/^\s*·?\s*обновлено \d{2}:\d{2}\s*$/.test(x.value ?? '') && /обнов|требует проверки|Нет связи|устарел|Восстанавлива|Подключаем/i.test(JSON.stringify(x)))
      out({ total: log.length, userVisibleWarnings: warnings, kinds: log.reduce((a, x) => ({ ...a, [x.kind]: (a[x.kind] ?? 0) + 1 }), {}), sample: log.slice(0, 25) })
    },
    async churn() {
      const before = await evalJs('window.__ws')
      for (let i = 0; i < 50; i += 1) await clickTab(i % 4, 120)
      await delay(2500)
      const after = await evalJs('window.__ws')
      for (const step of [
        () => evalJs("document.querySelector('.summary-status').click()"), () => clickTab(0, 0),
        () => clickMatch('.summary-row', 'Риск на сделку'), () => clickTab(0, 0),
        () => evalJs("document.querySelector('.wallet-chip').click()"), () => clickTab(0, 0),
      ]) { await step(); await delay(400) }
      await delay(1500)
      out({ tabs: 4, switches: 50, before, after, final: await evalJs('window.__ws'), liveSockets: posts().filter((p) => p.includes('live-ticket')).length, requests: posts().length })
    },
    async status() {
      if (options.after) await delay(options.after * 1000)
      await evalJs("document.querySelector('.summary-status').click()")
      const samples = []
      for (let i = 0; i <= 15; i += 1) {
        await delay(2000)
        samples.push(await evalJs(`({ overall: (document.querySelector('.status-text') || {}).innerText || null, rows: [...document.querySelectorAll('.row')].map((r) => r.innerText.replace(/\\n/g, ': ')) })`))
      }
      out(samples)
    },
    async shot() {
      const path = options.out ?? `/tmp/miniapp-${options.tab}-${Date.now()}.png`
      await shot(path)
      out({ path, text: await evalJs('document.body.innerText.replace(/\\n{2,}/g, "\\n")') })
    },
  }

  if (modes[options.mode]) await modes[options.mode]()
  socket.close(); chrome.kill('SIGKILL')
}

const budgetMs = (options.mode === 'jitter' ? options.seconds * 1000 : 0) + options.after * 1000 + 120_000
let watchdog
try {
  await Promise.race([main(), new Promise((_, rej) => { watchdog = setTimeout(() => rej(new Error(`audit did not finish within ${budgetMs} ms`)), budgetMs) })])
} finally { clearTimeout(watchdog) }
