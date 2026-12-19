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
      if (url === "/api/screenshot") {
        assert(request.postDataJSON().jpeg.startsWith("/9j/"));
        return route.fulfill({json:{description:"Status: inactive"}});
      }
      if (url.endsWith("/messages")) messages.push(request.postDataJSON().message);
      return route.fulfill({ json: { conversations: [], id: "test", turns: [] } });
    });
    await page.goto("https://ralf.test/");
    const draft = page.locator("#message");
    for (const [input, expected] of [
      ["Inspect the diff\nReport findings", "Inspect the diff\nReport findings"],
      ["/work Check tests", "/work Check tests"],
      ["Any updates?", "Any updates?"],
    ]) {
      await draft.fill(input);
      if (input.includes("Inspect")) await page.click("#send");
      else await draft.press("Enter");
      await page.waitForFunction(() => !document.querySelector("#send").disabled &&
        !document.querySelector("#message").value);
      assert.equal(messages.shift(), expected);
      assert.equal(messages.length, 0);
    }
    const paste = () => page.evaluate(async () => {
      const canvas = document.createElement("canvas");
      const blob = await new Promise(resolve => canvas.toBlob(resolve));
      const data = new DataTransfer();
      data.items.add(new File([blob], "screen.png", {type: "image/png"}));
      document.querySelector("#message").dispatchEvent(new ClipboardEvent("paste",
        {clipboardData: data, bubbles:true, cancelable:true}));
    });
    await paste();
    await page.click("#remove-shot");
    assert(await page.isHidden("#preview"));
    await paste();
    await page.waitForSelector("#preview");
    await page.click("#send");
    await page.waitForSelector("#preview", {state:"hidden"});
    await page.waitForFunction(() => !document.querySelector("#send").disabled);
    assert.equal(messages.shift(), "\n\n[Screenshot evidence]\nStatus: inactive");
    assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
  } finally {
    await browser.close();
  }
})();
