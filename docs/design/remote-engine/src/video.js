// node video.js <a|b|c|d> <frames dir> : steps the prototype frame by frame through a scripted walkthrough.
const { chromium } = require('playwright'); const path = require('path'); const fs = require('fs');
const FPS = 24, BAR = 52, [, , opt, out] = process.argv;
const seg = (k, i) => `[data-seg=${k}] button[data-i="${i}"]`;
const FLOW = {
  a: ['find', 'Computers sharing their engine show up by themselves', ['wait', 1.7], ['click', '.btn.p[data-go=pair]'], ['say', 'Check that both screens show the same number'], ['wait', 3.9],
    ['say', 'Paired. Each job has one switch: here, or there'], ['wait', 1.6], ['click', seg('mai', 1)], ['wait', .7], ['click', seg('rec', 1)], ['wait', .7], ['click', seg('rec', 2)], ['wait', .7], ['click', seg('dict', 0)], ['wait', .8], ['click', '[data-all]'], ['wait', 1],
    ['click', '[data-menu=host]'], ['wait', 1], ['click', seg('role', 1)], ['say', 'The other side: this computer is the host'], ['wait', 1.5], ['click', '[data-add]'], ['say', 'One button covers codes, invite links and QR'], ['wait', 1.7], ['click', '[data-add]'], ['wait', .4], ['click', '#sw-p-fast'], ['wait', 1.4]],
  b: ['find', 'Every computer is in one list, with no tabs', ['wait', 1.4], ['click', '.btn.p[data-go=pair]'], ['say', 'Codes are compared right beside the list'], ['wait', 3.9], ['say', 'Pick a computer to see what it does for you'], ['wait', 1], ['click', '#sw-r-mai'], ['wait', .7], ['click', seg('rec', 1)], ['wait', .9], ['click', '[data-sel=this]'], ['say', 'Sharing this computer lives in the same list'], ['wait', 1.7],
    ['go', 'host'], ['say', 'On the host, the list shows who can use it'], ['wait', 1.4], ['click', '#sw-p-fast'], ['wait', .6], ['click', '[data-sel=dana]'], ['wait', 1.6], ['click', '[data-sel=imac]'], ['wait', 1.6]],
  c: ['client', "Today's tiles, cut to one line per setting", ['wait', 1.8], ['click', '#sw-r-mai'], ['wait', .7], ['click', '#sw-r-meet'], ['wait', .7], ['click', seg('rec', 1)], ['wait', .8], ['click', '[data-acc=no]'], ['say', "What the host doesn't offer is folded away"], ['wait', 1.7], ['click', seg('role', 1)], ['say', 'The host page: 14 cards become 5'], ['wait', 1.8], ['click', '[data-acc=ai]'], ['wait', .8], ['click', '#sw-p-fast'], ['wait', .8], ['click', '[data-acc=ai]'], ['wait', .5], ['click', '[data-acc=conn]'], ['wait', 1.8]],
  d: ['client', 'Jobs are plugs, computers are sockets', ['wait', 1.8], ['drag', '[data-job=mai]', '[data-to="1"]'], ['say', 'Drag a cable to move a job'], ['wait', 1.2], ['drag', '[data-job=dict]', '[data-to="0"]'], ['wait', 1.2], ['click', '[data-job=dict]'], ['say', 'Or click the job'], ['wait', 1], ['click', '[data-job=rec]'], ['wait', .9], ['click', '[data-job=rec]'], ['wait', 1.2], ['click', seg('role', 1)], ['say', 'On the host, cables show who is connected'], ['wait', 1.6], ['click', '#sw-p-fast'], ['wait', .7], ['click', '[data-add]'], ['wait', 1.8]],
};
(async () => {
  fs.mkdirSync(out, { recursive: true });
  const b = await chromium.launch(), p = await b.newPage({ viewport: { width: 1040, height: 760 + BAR }, deviceScaleFactor: 1.5 });
  p.on('pageerror', (e) => { console.log('ERR', e.message); process.exitCode = 1; });
  await p.clock.install({ time: new Date('2026-12-27T12:00:00') });
  await p.goto('file://' + path.join(__dirname, '../prototype.html'));
  const [view, first, ...steps] = FLOW[opt];
  await p.evaluate(([o, v, first, BAR]) => {
    document.body.classList.add('bare'); document.querySelector('#fit').style.paddingTop = BAR + 'px';
    S.o = o; if (o === 'c') S.r.mai = 0; location.hash = `${o}-${v}`;
    document.body.insertAdjacentHTML('beforeend', `<div id="cap" style="position:fixed;top:0;left:0;right:0;height:${BAR}px;display:flex;align-items:center;gap:14px;padding:0 20px;background:#000;font-size:18px"><b>${document.querySelector(`[data-o=${o}]`).textContent}</b><span style="color:#c7c7cc"></span></div>
<svg id="cur" width="26" height="26" viewBox="0 0 24 24" style="position:fixed;left:0;top:0;z-index:99;pointer-events:none;filter:drop-shadow(0 2px 3px #000a)"><path d="M4 2v17l4.600-4.200 3 6.700 3-1.300-3-6.600H18z" fill="#fff" stroke="#111" stroke-width="1.200"/></svg>`);
    window.say = (t) => { document.querySelector('#cap span').textContent = t; }; say(first);
    window.cur = (x, y) => { document.querySelector('#cur').style.transform = `translate(${x - 4}px,${y - 2}px)`; };
    const born = new Map(); let now = 0;
    window.tick = (dt) => { now += dt; for (const a of document.getAnimations()) { if (!born.has(a)) { a.pause(); born.set(a, now); } const t = now - born.get(a); if (t >= a.effect.getComputedTiming().endTime) a.finish(); else a.currentTime = t; } };
  }, [opt, view, first, BAR]);
  let f = 0, x = 700, y = 600;
  const frame = async () => {
    await p.clock.runFor(1000 / FPS); await p.evaluate((d) => tick(d), 1000 / FPS);
    await p.screenshot({ path: path.join(out, `f_${String(++f).padStart(4, '0')}.jpg`), type: 'jpeg', quality: 93 });
  };
  const move = async (tx, ty, n = 15) => { const sx = x, sy = y; for (let i = 1; i <= n; i++) { const k = i / n, e = k < .5 ? 2 * k * k : 1 - (2 - 2 * k) ** 2 / 2; x = sx + (tx - sx) * e; y = sy + (ty - sy) * e; await p.mouse.move(x, y); await p.evaluate(([x, y]) => cur(x, y), [x, y]); await frame(); } };
  const at = async (s, fx = .5) => { const r = await p.locator(s).first().boundingBox(); return [r.x + r.width * fx, r.y + r.height / 2]; };
  await p.evaluate(([x, y]) => cur(x, y), [x, y]);
  for (const [op, v, w] of steps) {
    if (op === 'wait') for (let i = 0; i < v * FPS; i++) await frame();
    if (op === 'say') await p.evaluate((t) => say(t), v);
    if (op === 'go') await p.evaluate((h) => { location.hash = h; }, `${opt}-${v}`), await p.waitForTimeout(50);
    if (op === 'click') { await move(...await at(v)); await p.mouse.down(); await p.mouse.up(); await frame(); }
    if (op === 'drag') { await move(...await at(v, .985)); await p.mouse.down(); await move(...await at(w, .3), 26); await p.mouse.up(); await frame(); }
  }
  await b.close(); console.log(opt, f, 'frames', (f / FPS).toFixed(1), 's');
})();
