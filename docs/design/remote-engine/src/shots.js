// node shots.js [scale] : one still per layout and state, into ../screenshots
const { chromium } = require('playwright'); const path = require('path');
(async () => {
  const out = process.argv[3] || path.join(__dirname, '../screenshots'), b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1040, height: 760 }, deviceScaleFactor: +(process.argv[2] || 2) });
  p.on('pageerror', (e) => console.log('ERR', e.message));
  await p.goto('file://' + path.join(__dirname, '../prototype.html'));
  await p.evaluate(() => document.body.classList.add('bare'));
  const names = { a: 'routing-board', b: 'computers', c: 'tidy-list', d: 'patch-bay' };
  for (const o of 'abcd') for (const v of ['find', 'pair', 'client', 'host']) {
    if ((v === 'find' || v === 'pair') && 'cd'.includes(o)) continue;
    await p.evaluate(([o, v]) => { S.hold = 1; location.hash = `${o}-${v}`; }, [o, v]);
    await p.waitForTimeout(1500);
    const over = await p.evaluate(() => { const e = document.querySelector('.bodyx'), d = document.querySelector('.det'); return [e.scrollHeight - e.clientHeight, e.scrollWidth - e.clientWidth, d ? d.scrollHeight - d.clientHeight : 0]; });
    await p.screenshot({ path: path.join(out, `${o}-${names[o]}-${v}.png`) }); console.log(o, v, 'overflow', over);
  }
  await b.close();
})();
