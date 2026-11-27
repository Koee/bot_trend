import {createRequire} from "node:module";

const require = createRequire(import.meta.url);
const {chromium} = require("playwright");
const url = process.argv[2];
const assets = new Set(JSON.parse(process.argv[3] || "[]"));
const selector = process.argv[4] || "body";
const browser = await chromium.launch({headless:true,channel:"msedge"});
try {
  const context = await browser.newContext({ serviceWorkers:"block", acceptDownloads:false,
    userAgent:"BotTrendResearch" });
  const page = await context.newPage();
  await context.route("**/*", route => {
    const request = route.request();
    if (request.method() === "GET" && (request.url() === url && request.resourceType() === "document" ||
        assets.has(request.url()) && ["script","stylesheet","fetch","xhr"].includes(request.resourceType())))
      return route.continue();
    return route.abort();
  });
  const response = await page.goto(url,{timeout:15000,waitUntil:"domcontentloaded"});
  if (!response?.ok() || page.url() !== url || !response.headers()["content-type"]?.startsWith("text/html"))
    throw new Error("SOURCE_NAVIGATION_BLOCKED");
  await page.locator(selector).first().waitFor({state:"attached",timeout:5000});
  const markup = await page.content();
  if (Buffer.byteLength(markup)>12000000) throw new Error("DOCUMENT_SIZE_INVALID");
  process.stdout.write(markup);
} finally {
  await browser.close();
}
