// Check real CSS on a built dashboard in both browser color schemes.
const assert = require("node:assert/strict");
const {chromium} = require(process.env.OBS_PLAYWRIGHT_PATH);

async function checkColors(page, theme) {
  const dark = await page.evaluate(() => matchMedia("(prefers-color-scheme: dark)").matches);
  assert.equal(dark, theme === "dark");
  const colors = {
    codex: "rgb(75, 153, 215)",
    agy: "rgb(67, 148, 88)",
    unrecognised: dark ? "rgb(154, 153, 147)" : "rgb(107, 107, 102)",
  };

  for (const filter of ["", "codex", "agy", "unrecognised", ""]) {
    const plots = await page.evaluate((filter) => {
      history.replaceState(null, "", "#harness=" + filter);
      dispatchEvent(new Event("hashchange"));
      const select = (selector, property, harness, pseudo = null) =>
        [...document.querySelectorAll(selector)].map(node =>
          [harness(node), getComputedStyle(node, pseudo)[property]]);
      const attr = node => node.getAttribute("data-harness");
      const label = node => node.textContent.split(" ")[0];
      const bar = node => node.textContent.split(" ")[1].replace(/:$/, "");
      return {
        bars: select("#spend .chart rect", "fill", bar),
        spendKey: select("#spend .key", "backgroundColor", label, "::before"),
        lines: select(".trend-chart path", "stroke", attr),
        dots: select(".trend-chart circle", "fill", attr),
        trendKey: select("#usage_trend .key", "backgroundColor", label, "::before"),
      };
    }, filter);
    for (const [plot, points] of Object.entries(plots)) {
      const context = `${theme}, ${filter || "all"}, ${plot}`;
      const expected = filter ? [filter] : Object.keys(colors);
      const entries = points.filter(([harness]) => Object.hasOwn(colors, harness));
      assert.deepEqual(new Set(entries.map(([harness]) => harness)), new Set(expected), context);
      if (filter) assert(points.every(([harness]) => harness === filter), context);
      for (const [harness, color] of entries) {
        assert.equal(color, colors[harness], `${context}: ${harness}`);
      }
    }
  }
}

async function main() {
  const browser = await chromium.launch({headless: true});
  try {
    for (const theme of ["light", "dark"]) {
      const page = await browser.newPage({colorScheme: theme});
      await page.goto(process.argv[2]);
      await checkColors(page, theme);
      await page.close();
    }
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
