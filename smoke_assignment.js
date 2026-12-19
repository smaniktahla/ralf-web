// Run with Node and Playwright Chromium. All HTTP requests stay in the test.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const path = require("node:path");

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM });
  try {
    const page = await browser.newPage({ viewport: { width: 375, height: 667 } });
    const messages = [];
    await page.route("**/*", route => {
      const request = route.request();
      const url = new URL(request.url()).pathname;
      if (!url.startsWith("/api/")) {
        return route.fulfill({ path: path.join(__dirname, "dev_web_static", url === "/" ? "index.html" : url) });
      }
      if (url.endsWith("/messages")) messages.push(request.postDataJSON().message);
      return route.fulfill({ json: { conversations: [], id: "test", turns: [] } });
    });
    await page.goto("https://ralf.test/");
    const draft = page.locator("#message");
    for (const [input, expected] of [
      ["Inspect the diff\nReport findings", "/work Inspect the diff\nReport findings"],
      ["/work Check tests", "/work Check tests"],
      ["Any updates?", "Any updates?"],
    ]) {
      await draft.fill(input);
      if (expected.startsWith("/work")) await page.click("#assign");
      else await draft.press("Enter");
      await page.waitForFunction(() => !document.querySelector("#actions").disabled &&
        !document.querySelector("#message").value);
      assert.equal(messages.shift(), expected);
      assert.equal(messages.length, 0);
    }
    assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
  } finally {
    await browser.close();
  }
})();
