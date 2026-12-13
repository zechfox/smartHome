// Run with Playwright installed, a Chromium executable, and PYTHON pointing to
// the project's virtualenv. The server always uses fake devices.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const path = require("node:path");
const { chromium } = require("playwright");

async function main() {
  const root = path.resolve(__dirname, "../..");
  const server = spawn(process.env.PYTHON || "python3", [path.join(__dirname, "playground_server.py")], { cwd: root });
  let browser;
  let url = "";
  let log = "";
  try {
    await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error(`Test server failed to start: ${log}`)), 15000);
      server.stdout.on("data", (data) => {
        const address = data.toString().match(/http:\/\/127\.0\.0\.1:\d+/);
        if (address) url = address[0];
      });
      server.stderr.on("data", (data) => {
        log += data;
        if (log.includes("Application startup complete")) { clearTimeout(timeout); resolve(); }
      });
      server.on("error", (error) => { clearTimeout(timeout); reject(error); });
      server.on("exit", (code) => { clearTimeout(timeout); reject(new Error(`Server exited ${code}: ${log}`)); });
    });
    browser = await chromium.launch({ executablePath: process.env.CHROMIUM || "/usr/bin/chromium", headless: true });
    const context = await browser.newContext();
    await context.addInitScript(() => {
      localStorage.setItem("smart-home-token", "browser-test");
      localStorage.setItem("smart-home-tab", "playground");
    });
    const page = await context.newPage();
    const errors = [];
    const writes = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("request", (request) => {
      if (request.method() !== "GET") writes.push(new URL(request.url()).pathname);
    });
    await page.goto(url);
    await page.waitForSelector("#pg-0-value");
    assert.equal(await page.locator("#pg-0-value").inputValue(), "25");
    assert.equal(await page.locator("select#pg-0-entity").count(), 1);
    assert.deepEqual(await page.locator("#pg-0-entity option").allTextContents(), [
      "Choose a sensor", "Temperature (sensor.temperature)", "Ventilation mode (sensor.mode)",
    ]);
    assert.equal(await page.locator("#pg-action-0-entity").inputValue(), "switch.fan");
    assert.equal(await page.locator("#pg-action-0-state").inputValue(), "on");
    assert.equal(await page.locator("#pg-save").isDisabled(), true);

    async function evaluate(passes) {
      const response = page.waitForResponse((res) => res.url().endsWith("/api/playground/evaluate"));
      await page.locator("#pg-evaluate").click();
      const result = await response;
      assert.equal(result.status(), 200);
      await page.waitForSelector(`#pg-result .pg-verdict.${passes ? "pass" : "fail"}`);
      return result.json();
    }
    async function add(type) {
      await page.locator("#pg-add-type").selectOption(type);
      await page.locator("#pg-add").click();
    }
    const simulation = (entity) => page.locator(`[data-pg-entity="${entity}"]`);

    // Edit the rule itself, then combine an additional condition with AND/OR.
    await page.locator("#pg-0-value").fill("-1");
    await page.locator("#pg-0-entity").selectOption("sensor.mode");
    assert.equal(await simulation("sensor.mode").count(), 1);
    assert.equal(await simulation("sensor.temperature").count(), 0);
    assert.equal(await page.locator("#pg-0-operator").inputValue(), "equals");
    assert.deepEqual(await page.locator("#pg-0-value option").allTextContents(), [
      "Choose a value", "Standby (0)", "Boost (3)",
    ]);
    await page.locator("#pg-0-value").selectOption("0");
    assert.equal((await evaluate(true)).conditions[0].entity, "sensor.mode");
    await simulation("sensor.mode").selectOption("3");
    await evaluate(false);
    await page.locator("#pg-0-value").selectOption("3");
    await evaluate(true);
    await page.locator("#pg-0-value").focus();
    assert.equal(await page.evaluate(async () => {
      const field = document.activeElement;
      await refresh();
      return document.activeElement === field && field.value === "3";
    }), true);
    assert.equal(await simulation("sensor.mode").inputValue(), "3");
    await page.locator("#pg-0-operator").selectOption("above");
    assert.match(await page.locator("#pg-0-comparison").textContent(), /Standby \(0\).*Boost \(3\)/);
    await page.locator("#pg-0-entity").selectOption("sensor.temperature");
    await page.locator("#pg-0-value").fill("-1");
    await evaluate(true);
    assert.equal(await page.locator(".pg-action-preview .pg-badge").textContent(), "WOULD RUN");
    assert.equal(await page.locator("#pg-save").isDisabled(), false);
    await add("switch");
    assert.equal(await page.locator("#pg-save").isDisabled(), true);
    assert.deepEqual(await page.locator("#pg-1-entity option").allTextContents(), [
      "Choose a switch", "Fan (switch.fan)", "Lock (switch.lock)",
    ]);
    await page.locator("#pg-1-entity").selectOption("switch.lock");
    assert.equal(await simulation("switch.lock").count(), 1);
    await page.locator("#pg-1-entity").selectOption("switch.fan");
    assert.equal(await page.locator(".pg-join").textContent(), "AND");
    await evaluate(false);
    assert.equal(await page.locator(".pg-action-preview .pg-badge").textContent(), "SKIPPED");
    await page.locator("#pg-match").selectOption("any");
    assert.equal(await page.locator(".pg-join").textContent(), "OR");
    assert.equal(await page.locator("#pg-result .pg-verdict").count(), 0);
    assert.equal(await page.locator("#pg-save").isDisabled(), true);
    await evaluate(true);
    await page.locator("#pg-match").selectOption("all");
    await simulation("switch.fan").selectOption("on");
    await evaluate(true);

    // Actions can be retargeted, added, edited, and deleted; pulses use real defaults.
    await page.locator("#pg-action-0-entity").selectOption("switch.lock");
    assert.match(await page.locator("[data-pg-pulse]").textContent(), /default: turn off after 5 seconds/);
    assert.equal(await page.locator("#pg-result .pg-verdict").count(), 0);
    await evaluate(true);
    assert.match(await page.locator(".pg-action-preview .pg-detail").textContent(), /after 5 seconds \(switch default\)/);
    await page.locator("#pg-action-0-duration").fill("2.5");
    await page.locator("#pg-action-0-duration").focus();
    assert.equal(await page.evaluate(async () => {
      const field = document.activeElement;
      await refresh();
      await loadRules();
      return document.activeElement === field && field.value === "2.5";
    }), true);
    await page.locator("#pg-add-action").click();
    await page.locator("#pg-action-1-state").selectOption("off");
    assert.equal(await page.locator("#pg-action-1-duration").count(), 0);
    await evaluate(true);
    assert.deepEqual(await page.locator(".pg-action-preview .pg-detail").allTextContents(), [
      "Turn on, then turn off after 2.5 seconds", "Turn off",
    ]);
    await page.locator("#pg-action-0-duration").fill("0");
    await page.locator("#pg-evaluate").click();
    await page.waitForFunction(() => document.querySelector("#pg-error").textContent.includes("greater than 0"));
    await page.locator("#pg-action-0-state").selectOption("off");
    await page.locator("#pg-action-0-state").selectOption("on");
    assert.equal(await page.locator("#pg-action-0-duration").inputValue(), "");
    await page.locator("#pg-action-0-duration").fill("2.5");
    await page.locator("[data-pg-remove-action='1']").click();
    assert.equal(await page.locator("[data-pg-action-row]").count(), 1);

    // Polling preserves the actual control, partially typed number, and focus.
    await page.locator("#pg-0-value").fill("");
    await page.locator("#pg-0-value").pressSequentially("-");
    assert.equal(await page.evaluate(async () => {
      const field = document.activeElement;
      await refresh();
      await loadRules();
      return document.activeElement === field && field.validity.badInput;
    }), true);
    await page.locator("#pg-0-value").fill("-2");
    await page.locator("[data-tab='devices']").click();
    await page.locator("[data-tab='playground']").click();
    assert.equal(await page.locator("#pg-0-value").inputValue(), "-2");
    assert.equal(await simulation("switch.fan").inputValue(), "on");

    // Source changes keep drafts separate. Restore copies the source again.
    await page.locator("#pg-rule").selectOption("morning");
    assert.equal(await page.locator("#pg-0-at").inputValue(), "08:00");
    assert.equal(await page.locator("#pg-action-0-entity").inputValue(), "switch.fan");
    await page.locator("#pg-rule").selectOption("fan");
    assert.equal(await page.locator("#pg-0-value").inputValue(), "-2");
    assert.equal(await page.locator("#pg-action-0-entity").inputValue(), "switch.lock");
    assert.equal(await page.locator("#pg-action-0-duration").inputValue(), "2.5");
    await page.locator("#pg-restore").click();
    assert.equal(await page.locator("#pg-0-value").inputValue(), "25");
    assert.equal(await page.locator("[data-pg-row]").count(), 1);
    assert.equal(await page.locator("#pg-action-0-entity").inputValue(), "switch.fan");
    assert.equal(await page.locator("#pg-action-0-duration").inputValue(), "");

    // A new draft accepts all four condition types, with weather choices filtered.
    await page.locator("#pg-new").click();
    assert.equal(await page.locator("#pg-evaluate").isDisabled(), true);
    assert.equal(await page.locator("[data-pg-action-row]").count(), 0);
    await page.locator("#pg-add-action").click();
    await add("weather");
    assert.deepEqual(await page.locator("#pg-0-entity option").allTextContents(), [
      "Choose a weather entity", "Weather condition (sensor.weather_condition)",
    ]);
    await page.locator("#pg-0-entity").selectOption("sensor.weather_condition");
    assert.deepEqual(await page.locator("#pg-0-operator option").allTextContents(), ["Equals"]);
    assert.ok((await page.locator("#pg-0-value option").allTextContents()).includes("Moderate rain (moderate-rain)"));
    await page.locator("#pg-0-value").selectOption("rain");
    await simulation("sensor.weather_condition").selectOption("sunny");
    await evaluate(false);
    await simulation("sensor.weather_condition").selectOption("rain");
    await evaluate(true);
    await add("numeric");
    await page.locator("#pg-1-operator").selectOption("between");
    await page.locator("#pg-1-value").fill("10");
    await page.locator("#pg-1-upper").fill("30");
    await simulation("sensor.temperature").fill("20");
    await add("time");
    await page.locator("[data-pg-day='0']").check();
    await page.locator("#pg-now").fill("2026-12-14T08:00:00");
    await evaluate(true);
    assert.deepEqual(await page.locator("#pg-result .pg-cond:not(.pg-action-preview) .pg-type").allTextContents(), [
      "Condition 1 · weather", "Condition 2 · numeric", "Condition 3 · time",
    ]);
    assert.equal(await page.locator("#pg-add-type option[value='time']").isDisabled(), true);
    await page.locator("#pg-now").fill("2026-12-15T08:00:00");
    await evaluate(false);

    // Interval validation is shown inline. Switching type replaces its controls.
    await page.locator("#pg-2-mode").selectOption("every");
    await page.locator("#pg-2-every").fill("0s");
    await page.locator("#pg-evaluate").click();
    await page.waitForFunction(() => document.querySelector("#pg-error").textContent.includes("positive"));
    await page.locator("#pg-2-every").fill("90s");
    await page.locator("#pg-now").fill("2026-12-14T08:00:00");
    await evaluate(true);
    await page.locator("#pg-2-type").selectOption("switch");
    await page.locator("#pg-2-state").selectOption("off");
    assert.equal(await page.locator("#pg-now").count(), 0);
    await evaluate(true);
    await page.locator("#pg-reset-values").click();
    assert.equal(await simulation("sensor.temperature").inputValue(), "");
    assert.equal(await page.locator("#pg-1-value").inputValue(), "10");
    await evaluate(false);

    // A delayed response cannot overwrite an edited draft or another source's result.
    let release;
    const gate = new Promise((resolve) => { release = resolve; });
    let intercepted;
    const started = new Promise((resolve) => { intercepted = resolve; });
    await page.route("**/api/playground/evaluate", async (route) => {
      const response = await route.fetch();
      intercepted();
      await gate;
      await route.fulfill({ response });
    });
    await page.locator("#pg-evaluate").click();
    await started;
    await page.locator("#pg-rule").selectOption("fan");
    release();
    await page.waitForFunction(() => !document.querySelector("#pg-evaluate").disabled);
    assert.equal(await page.locator("#pg-result .pg-verdict").count(), 0);
    await page.unroute("**/api/playground/evaluate");

    // Delete every condition and start over. The editor also works with no configured rules.
    await page.locator("[data-pg-remove='0']").click();
    assert.equal(await page.locator("#pg-evaluate").isDisabled(), true);
    const isolation = await (await context.request.get(`${url}/test/isolation`)).json();
    assert.deepEqual(isolation, { writes: 0, config_unchanged: true, rules_fired: [false, false], pending_actions: false });
    await page.route("**/api/rules", (route) => route.fulfill({ json: [] }));
    await page.reload();
    await page.waitForSelector("#pg-add");
    assert.equal(await page.locator("#pg-rule").inputValue(), "");
    await add("numeric");
    await page.locator("#pg-0-value").fill("-1");
    await evaluate(true);
    assert.match(await page.locator("#pg-result").textContent(), /No actions configured/);
    assert.equal(await page.locator("#pg-save").isDisabled(), true);
    await page.locator("#pg-add-action").click();
    await page.locator("[data-pg-remove-action='0']").click();
    await evaluate(true);
    assert.equal(await page.locator(".pg-action-preview").count(), 0);
    await page.locator("#pg-add-action").click();
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await page.locator(".playground").evaluate((el) => el.scrollWidth <= el.clientWidth), true);

    // Missing choices remain explicit, and late entity updates keep selections and focus.
    await page.route("**/api/entities", async (route) => {
      const response = await route.fetch();
      const entities = (await response.json()).filter((entity) => !entity.entity_id.startsWith("sensor.weather_"));
      await route.fulfill({ json: entities });
    });
    await page.evaluate(() => refresh());
    await page.locator("#pg-new").click();
    await add("weather");
    assert.deepEqual(await page.locator("#pg-0-entity option").allTextContents(), ["No weather entity available"]);
    assert.equal(await page.locator("#pg-0-entity").evaluate((el) => el.checkValidity()), false);
    await page.unroute("**/api/rules");
    await page.evaluate(() => loadRules());
    await page.locator("#pg-rule").selectOption("morning");
    assert.equal(await page.locator("#pg-1-entity").inputValue(), "sensor.weather_condition");
    assert.match(await page.locator("#pg-1-entity option:checked").textContent(), /unavailable/);
    await page.locator("#pg-1-entity").focus();
    await page.unroute("**/api/entities");
    assert.equal(await page.evaluate(async () => {
      const select = document.activeElement;
      await refresh();
      return document.activeElement === select && select.value === "sensor.weather_condition";
    }), true);
    assert.equal(await page.locator("#pg-1-entity option:checked").textContent(), "Weather condition (sensor.weather_condition)");
    assert.equal(await page.locator("select#pg-1-value").inputValue(), "rain");
    assert.ok((await page.locator("#pg-1-value option").allTextContents()).includes("Sunny (sunny)"));

    // A saved value absent from the published options stays visible, without substituting another value.
    await page.route("**/api/rules", async (route) => {
      const response = await route.fetch();
      const rules = await response.json();
      rules.find((rule) => rule.id === "morning").weather[0].equals = "legacy-weather";
      await route.fulfill({ json: rules });
    });
    await page.reload();
    await page.waitForSelector("#pg-rule");
    await page.locator("#pg-rule").selectOption("morning");
    assert.equal(await page.locator("#pg-1-value").inputValue(), "legacy-weather");
    assert.match(await page.locator("#pg-1-value option:checked").textContent(), /not in the known values/);
    await page.locator("#pg-1-value").selectOption("sunny");
    assert.equal(await page.locator("#pg-1-value").inputValue(), "sunny");

    // Save a verified snapshot only; simulated readings/time stay in the Playground.
    await page.unroute("**/api/rules");
    await page.locator("#pg-new").click();
    await add("numeric");
    await page.locator("#pg-0-value").fill("25");
    await simulation("sensor.temperature").fill("30");
    await page.locator("#pg-add-action").click();
    await page.locator("#pg-save-name").fill("Warm room ventilation");
    assert.equal(await page.locator("#pg-save").isDisabled(), true);
    await evaluate(true);
    assert.equal(await page.locator("#pg-save").isDisabled(), false);
    await page.locator("#pg-0-value").fill("26");
    assert.equal(await page.locator("#pg-save").isDisabled(), true);
    await evaluate(true);
    await page.locator("#pg-action-0-state").selectOption("off");
    assert.equal(await page.locator("#pg-save").isDisabled(), true);
    await page.locator("#pg-action-0-state").selectOption("on");
    await evaluate(true);
    await page.locator("#pg-save-name").focus();
    assert.equal(await page.evaluate(async () => {
      const field = document.activeElement;
      await refresh();
      return document.activeElement === field && field.value === "Warm room ventilation";
    }), true);
    // An API failure keeps the name and verified draft ready for retry.
    await page.route("**/api/rules", (route) => route.request().method() === "POST"
      ? route.fulfill({ status: 500, json: { detail: "Could not save; try again." } })
      : route.continue());
    await page.locator("#pg-save").click();
    await page.waitForFunction(() => document.querySelector("#pg-save-error").textContent.includes("try again"));
    assert.equal(await page.locator("#pg-save").isDisabled(), false);
    assert.equal(await page.locator("#pg-save-name").inputValue(), "Warm room ventilation");
    await page.unroute("**/api/rules");
    const saveResponse = page.waitForResponse((res) => res.url().endsWith("/api/rules") && res.request().method() === "POST");
    await page.locator("#pg-save").click();
    const savedResponse = await saveResponse;
    assert.equal(savedResponse.status(), 200);
    const saved = await savedResponse.json();
    assert.equal(saved.enabled, false);
    assert.equal(saved.numeric[0].above, 26);
    assert.equal(saved.actions[0].entity, "switch.fan");
    await page.waitForFunction(() => document.querySelector("#pg-save-note").textContent.includes("Saved “Warm room ventilation”"));
    assert.equal(await page.locator("#pg-save").isDisabled(), true);
    assert.equal(await simulation("sensor.temperature").inputValue(), "30");
    const savedBody = savedResponse.request().postDataJSON();
    assert.equal("overrides" in savedBody, false);
    assert.equal("now" in savedBody, false);
    await page.locator("#pg-view-automations").click();
    const card = page.locator(`[data-rule-id="${saved.id}"]`);
    await card.waitFor({ state: "visible" });
    assert.match(await card.textContent(), /Warm room ventilation/);
    assert.equal(await card.locator(".rule-toggle").evaluate((node) => node.classList.contains("on")), false);
    const diskRules = await (await context.request.get(`${url}/test/saved-rules`)).json();
    const diskRule = diskRules.find((rule) => rule.id === saved.id);
    assert.equal(diskRule.enabled, false);
    assert.equal(diskRule.numeric[0].above, 26);
    assert.equal("overrides" in diskRule, false);
    const afterSave = await (await context.request.get(`${url}/test/isolation`)).json();
    assert.equal(afterSave.writes, 0);
    assert.equal(afterSave.pending_actions, false);
    assert.deepEqual(afterSave.rules_fired, [false, false, false]);
    await page.reload();
    await page.waitForSelector("#pg-rule");
    assert.ok((await page.locator("#pg-rule option").allTextContents()).includes("Copy of Warm room ventilation"));
    assert.deepEqual(errors, []);
    assert.ok(writes.length > 10);
    assert.ok(writes.every((pathname) => ["/api/playground/evaluate", "/api/rules"].includes(pathname)), writes.join(", "));
    console.log("Playground browser checks passed: editing and simulation, verified saves, persistence, failed-save retry, disabled automations, and no device writes or scheduled actions.");
  } finally {
    if (browser) await browser.close();
    server.kill("SIGTERM");
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
