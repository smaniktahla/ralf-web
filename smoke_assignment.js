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
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    await draft.focus();
    await page.evaluate(async () => {
      const canvas = document.createElement("canvas");
      canvas.getContext("2d").fillText("Snipping Tool test", 10, 30);
      const png = await new Promise(resolve => canvas.toBlob(resolve));
      await navigator.clipboard.write([new ClipboardItem({"image/png": png})]);
    });
    await page.keyboard.press("Control+v");
    await page.waitForSelector(".shot canvas", {timeout: 4000});
    await page.click(".shot button");
    for (const [input, expected] of [
      ["Inspect the diff\nReport findings", "Inspect the diff\nReport findings"],
      ["/work Check tests", "/work Check tests"],
      ["Any updates?", "Any updates?"],
    ]) {
      await draft.fill(input);
      if (input.includes("Inspect")) await page.click("#send");
      else await draft.press("Enter");
      await page.waitForFunction(() => !document.querySelector("#send").disabled &&
        !document.querySelector("#message").textContent);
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
    await page.click(".shot button");
    assert(await page.isHidden("#preview"));
    await paste();
    await page.waitForSelector("#preview canvas");
    await page.click("#send");
    await page.waitForSelector("#preview", {state:"hidden"});
    await page.waitForFunction(() => !document.querySelector("#send").disabled);
    assert.equal(messages.shift(), "\n\n[Screenshot evidence]\nStatus: inactive");
    await draft.fill("Compare");
    await draft.press("Control+End");
    await draft.press("Shift+Enter");
    await page.keyboard.type("these");
    await paste();
    await paste();
    await paste();
    await page.waitForSelector(".shot:nth-child(3) canvas");
    await page.locator(".shot button").nth(1).click();
    assert.equal(await page.locator(".shot canvas").count(), 2);
    await draft.press("Enter");
    await page.waitForFunction(() => !document.querySelector("#send").disabled);
    assert.equal(messages.shift(), "Compare\nthese\n\n[Screenshot evidence]\nStatus: inactive\n\n---\n\nStatus: inactive");
    assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
  } finally {
    await browser.close();
  }
})();
