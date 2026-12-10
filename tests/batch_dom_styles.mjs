// Read the computed style of every verdict chip in a real browser.
// The page has no JavaScript; this script is the observer, not the page.
//   AVAIL_PAGE_URL=http://127.0.0.1:8000/?name=x node tests/batch_dom_styles.mjs
const url = process.env.AVAIL_PAGE_URL;
const playwrightModule = process.env.AVAIL_PLAYWRIGHT || "playwright";
if (!url) {
  console.error("AVAIL_PAGE_URL is not set");
  process.exit(2);
}

const mod = await import(playwrightModule);
const chromium = mod.chromium || (mod.default && mod.default.chromium);

const browser = await chromium.launch({ args: ["--no-sandbox", "--disable-gpu"] });
const page = await browser.newPage();
await page.goto(url, { waitUntil: "load", timeout: 60000 });
await page.waitForSelector("table.verdicts tbody tr, .banner", { timeout: 30000 });

const chips = await page.evaluate(() =>
  Array.from(document.querySelectorAll("tr[data-state]")).map((tr) => {
    const chip = tr.querySelector(".state");
    if (!chip) return { state: tr.dataset.state, chip: null };
    const style = getComputedStyle(chip);
    return {
      state: tr.dataset.state,
      chip: chip.textContent.trim(),
      cls: chip.className,
      background: style.backgroundColor,
      color: style.color,
      border: `${style.borderTopStyle} ${style.borderTopWidth} ${style.borderTopColor}`,
      fontFamily: style.fontFamily,
    };
  })
);

const summary = await page.evaluate(() => {
  const node = document.querySelector(".summary");
  return node ? node.textContent.trim() : null;
});

const banner = await page.evaluate(() => {
  const node = document.querySelector(".banner");
  return node ? node.textContent.trim() : null;
});

await browser.close();
console.log(JSON.stringify({ url, summary, banner, chips }));
