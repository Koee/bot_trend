import {createRequire} from "node:module";
import {mkdir} from "node:fs/promises";

const require = createRequire(import.meta.url);
const {chromium} = require("playwright");
const test = require("./dashboard.spec.cjs");
const output = "reports/private";
const url = "http://127.0.0.1:"+(process.argv[2] || "8766");
await mkdir(output,{recursive:true});
const browser=await chromium.launch({headless:true,channel:"msedge"});
try {
  const page=await browser.newPage();
  console.log(await test(page,url,output));
} finally {
  await browser.close();
}
