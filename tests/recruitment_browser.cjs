// Run via python -m tests.recruitment_browser on a disposable local database.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const assert = require("node:assert/strict");
const { createInterface } = require("node:readline");
const [origin, phase] = process.argv.slice(2);
assert.match(origin, /^https:\/\/127\.0\.0\.1:\d+$/);
const input = createInterface({input: process.stdin})[Symbol.asyncIterator]();

async function check() {
  const browser = await chromium.launch({headless:true});
  const errors = [];
  try {
    const page = await browser.newPage({ignoreHTTPSErrors:true, viewport:{width:390, height:844}});
    page.setDefaultTimeout(10000);
    page.on("pageerror", err=>errors.push(err.name));
    await page.route("**/*", route => new URL(route.request().url()).origin === origin ?
      route.continue() : route.abort());
    const field = name=>page.locator('[name="'+name+'"]');
    const button = name=>page.getByRole("button",{name, exact:true});
    const fit = async ()=>assert(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth+1));
    if (phase === "apply") {
      await page.setViewportSize({width:1366,height:900});
      await page.goto(origin+"/careers/alpha");
      await page.getByRole("searchbox").fill("absent");
      await page.getByText("No openings match this search.").waitFor();
      await field("search").fill("QA");
      await fit();
      const link = page.getByRole("link",{name:"QA Engineer"});
      await link.waitFor();
      await page.setViewportSize({width:390,height:844});
      await fit();
      await link.focus();
      await page.keyboard.press("Enter");
      await page.getByRole("heading",{name:"Apply for QA Engineer"}).waitFor();
      await page.reload();
      await field("name").focus();
      await page.keyboard.press("Tab");
      assert(await field("email").evaluate(element=>document.activeElement===element));
      await field("name").fill("Test Candidate");
      await field("email").fill("test@example.invalid");
      await field("mobile").fill("9876543210");
      await field("resume").setInputFiles({name:"resume.pdf", mimeType:"application/pdf",buffer:Buffer.from("%PDF-1.5 synthetic")});
      await field("consent").check();
      await fit();
      await button("Send application").click();
      await page.getByText(/Your application was received\. Reference/).waitFor();
    } else {
      const token = (await input.next()).value;
      assert(/^[a-zA-Z0-9_-]+$/.test(token));
      await page.goto(origin+"/prejoin#"+token);
      await button("Send verification code").click();
      await field("code").waitFor();
      assert(!new URL(page.url()).hash);
      console.log("OTP");
      await field("code").fill((await input.next()).value);
      await button("Verify and continue").click();
      await field("first_name").fill("Browser draft");
      await fit();
      const saved = page.waitForResponse(r=>r.url().endsWith("/prejoin/me") && r.request().method()==="PUT");
      await button("Save draft").click();
      assert.equal((await saved).status(),200);
      await button("Sign out").click();
      await button("Send verification code").waitFor();
      assert.equal(await field("first_name").count(),0);
    }
    assert.deepEqual(errors,[]);
    console.log("OK");
  } finally {
    await browser.close();
    process.stdin.destroy();
  }
}
check().catch(err=>{ console.error(err.name, err.message.split("\n")[0].replace(/#\S+/g,"")); process.exitCode=1; });
