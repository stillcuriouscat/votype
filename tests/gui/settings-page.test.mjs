// Drive the settings web page in a real browser with Midscene (vision model) and check the stored
// settings with `votype settings show`. The same flow as settings-dialog.test.mjs (the GTK dialog the
// page replaces). Pass/fail comes only from aiAssert and the CLI state checks.
//
// Needs the local ASR services (8040, 8050) and the Polishing endpoint (8317, model list only).
// Run through run.sh (private Xvfb display and D-Bus session): `./run.sh settings-page.test.mjs`.
import assert from 'node:assert/strict';
import { modelCalls, modelName, QuotaStop } from './model.mjs';
import { agentForComputer } from '@midscene/computer';
import { makeRoot, openPage, settingsShow, setUp, startDaemon, unusedPortUrl } from './votype.mjs';

const SETTLE_MS = 1500; // let the page react (a dropdown opens, a model list loads) before the next screenshot
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

const root = makeRoot();
const results = [];
let agent;
let daemon;
let browser;

async function step(name, body) {
  const started = Date.now();
  try {
    await body();
    results.push({ name, ok: true, ms: Date.now() - started });
  } catch (error) {
    results.push({ name, ok: false, ms: Date.now() - started, error: error.message.replace(/\s+/g, ' ').slice(0, 300) });
    throw error;
  }
}

async function tap(target, options = {}) {
  await agent.aiTap(target, options);
  await sleep(SETTLE_MS);
}

// Dropdown entries are narrow and stacked: deepLocate crops around the first guess and locates again.
const tapListEntry = (target) => tap(target, { deepLocate: true });

async function reopen() {
  browser?.kill();
  await sleep(SETTLE_MS);
  browser = await openPage(daemon.url);
}

async function run() {
  setUp(root);
  daemon = await startDaemon(root);
  browser = await openPage(daemon.url);
  agent = await agentForComputer({ headless: false, generateReport: true });

  await step('page shows the Polishing endpoint switch on, a selected model and the service URLs', () => agent.aiAssert(
    'The page "Votype (dev) Settings" has a row "Polishing endpoint" with a ticked checkbox; a "Polishing model" ' +
    'dropdown whose shown value is a model name starting with "gpt-", not empty; and rows "Primary ASR service", ' +
    '"Secondary ASR service" and "Polishing endpoint" that each show a URL starting with "http://"'));

  await step('turn the Polishing endpoint off', () => tap('the checkbox at the start of the "Polishing endpoint" row'));

  await step('Polish off: Polishing model dropdown disabled, ASR dropdown enabled', () => agent.aiAssert(
    'The "Polishing endpoint" checkbox is not ticked; the "Polishing model" dropdown is greyed out (disabled); the ' +
    '"ASR when Polish is off" dropdown is not greyed out (enabled); the text "Unsaved changes" is shown'));

  await step('pick the secondary-asr entry', async () => {
    await tap('the dropdown in the "ASR when Polish is off" row');
    await tapListEntry('the entry containing "(secondary-asr)" in the open dropdown list');
  });

  await step('Save, then settings show: polish=off, single-asr=secondary-asr', async () => {
    await tap('the "Save" button');
    await sleep(SETTLE_MS * 2); // the services are checked before saving
    const state = settingsShow(root);
    assert.equal(state.polish, 'off');
    assert.equal(state['single-asr'], 'secondary-asr');
  });

  await reopen();
  await step('reopened: Polish off and the secondary-asr service', () => agent.aiAssert(
    'The "Polishing endpoint" checkbox is not ticked and the "ASR when Polish is off" dropdown shows an entry ' +
    'containing "(secondary-asr)"'));

  await step('turn the Polishing endpoint on and choose gpt-5.6-luna', async () => {
    await tap('the checkbox at the start of the "Polishing endpoint" row');
    await tap('the dropdown in the "Polishing model" row');
    await tapListEntry('the entry "gpt-5.6-luna" in the open dropdown list');
  });

  await step('Save, then settings show: polish=on, polishing-model=gpt-5.6-luna', async () => {
    await tap('the "Save" button');
    await sleep(SETTLE_MS * 2);
    const state = settingsShow(root);
    assert.equal(state.polish, 'on');
    assert.equal(state['polishing-model'], 'gpt-5.6-luna');
  });

  const unusedUrl = await unusedPortUrl();
  await step('unreachable Polishing endpoint: error shown and Save disabled', async () => {
    await tap('the URL text box in the "Polishing endpoint" row');
    await agent.aiInput(unusedUrl, 'the URL text box in the "Polishing endpoint" row', { mode: 'replace' });
    await tap('the "Load models" button');
    await agent.aiAssert('The page shows a message starting with "Error:" about the Polishing endpoint, and the ' +
      '"Save" button is greyed out (disabled)');
    assert.equal(settingsShow(root)['polishing-model'], 'gpt-5.6-luna');
  });
}

const started = Date.now();
let failure;
try {
  await run();
} catch (error) {
  failure = error;
} finally {
  browser?.kill();
  daemon?.kill();
  await agent?.destroy();
}

for (const { name, ok, ms, error } of results) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}  (${(ms / 1000).toFixed(1)}s)${error ? `\n      ${error}` : ''}`);
}
if (failure && !results.some((result) => !result.ok)) console.log(`FAIL  setup: ${failure.message}`);
if (failure instanceof QuotaStop) console.log('stopped: model quota guard');
console.log(`model: ${modelName}, model calls: ${modelCalls()}, runtime: ${((Date.now() - started) / 1000).toFixed(1)}s`);
console.log(failure ? 'RESULT: FAIL' : 'RESULT: PASS');
process.exitCode = failure ? 1 : 0;
