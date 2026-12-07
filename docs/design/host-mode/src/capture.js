// node capture.js <options dir> <screenshots dir> <frames dir> [fps] [seconds]
// Screenshots each option at 2x once its staged events have landed, then steps every
// CSS animation frame by frame so the videos are smooth and repeatable.
const { chromium } = require('playwright');
const path = require('path');
const fs = require('fs');

(async () => {
  const [optionsDir, shotsDir, framesDir, fps = '24', seconds = '9'] = process.argv.slice(2);
  const files = fs.readdirSync(optionsDir).filter((f) => f.endsWith('.html')).sort().map((f) => path.join(optionsDir, f));
  const browser = await chromium.launch();
  const sharp = await browser.newContext({ viewport: { width: 1180, height: 780 }, deviceScaleFactor: 2 });
  const plain = await browser.newContext({ viewport: { width: 1180, height: 780 }, deviceScaleFactor: 1 });
  const setTime = (t) => document.getAnimations().forEach((a) => { a.pause(); a.currentTime = t; });
  const total = Math.round(Number(fps) * Number(seconds));
  const queue = files.slice();
  const worker = async () => {
    for (let file; (file = queue.shift());) {
      const name = path.basename(file, '.html');
      const still = await sharp.newPage();
      await still.goto('file://' + path.resolve(file));
      await still.waitForTimeout(300);
      await still.evaluate(setTime, 6600);
      await still.screenshot({ path: path.join(shotsDir, name + '.png') });
      await still.close();
      const dir = path.join(framesDir, name);
      fs.mkdirSync(dir, { recursive: true });
      const page = await plain.newPage();
      await page.goto('file://' + path.resolve(file));
      await page.waitForTimeout(300);
      for (let i = 0; i < total; i++) {
        await page.evaluate(setTime, (i * 1000) / Number(fps));
        await page.screenshot({ path: path.join(dir, 'f_' + String(i + 1).padStart(4, '0') + '.jpg'), type: 'jpeg', quality: 95 });
      }
      await page.close();
      console.log(name);
    }
  };
  await Promise.all([worker(), worker(), worker(), worker(), worker()]);
  await browser.close();
})();
