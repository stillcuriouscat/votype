// Drive `votype settings dialog` with Midscene (vision model) and check the stored settings
// with `votype settings show`. Pass/fail comes only from aiAssert and the CLI state checks.
//
// Run through run.sh (private Xvfb display and D-Bus session): `bun run test`.
import assert from 'node:assert/strict';
import { modelCalls, modelName, QuotaStop } from './model.mjs';
import { agentForComputer } from '@midscene/computer';
import { cli, makeRoot, openDialog, settingsShow, unusedPortUrl } from './votype.mjs';

const SETTLE_MS = 1000; // let GTK repaint (and settle a popup menu) after a click before the next screenshot
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

const root = makeRoot();
const results = [];
let agent;
let dialog;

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

// Dropdown entries are narrow and stacked: a one-pass locate once hit the neighbouring model.
// deepLocate crops around the first guess and locates again (one more model call).
const tapListEntry = (target) => tap(target, { deepLocate: true });

async function closeWithButton() {
  await tap('the "Close" button at the bottom of the dialog');
  assert.ok(await dialog.waitClosed(), 'the dialog did not exit after Close');
}

async function run() {
  dialog = await openDialog(root);
  agent = await agentForComputer({ headless: false, generateReport: true });

  await step('dialog shows Polish switch, a selected Polishing model and the 3 service URLs', () => agent.aiAssert(
    'The dialog has a row "Polish" with an on/off switch; a row "Polishing model" with a dropdown whose shown ' +
    'value is a model name (such as one starting with "gpt-"), not empty; and three rows labelled ' +
    '"primary-asr", "secondary-asr" and "polishing-endpoint" that each show a URL starting with "http://"'));

  await step('turn Polish off', () => tap('the on/off switch in the "Polish" row'));

  await step('Polish off: Polishing model dropdown disabled, ASR dropdown enabled', () => agent.aiAssert(
    'The "Polish" switch is off; the "Polishing model" dropdown is greyed out (disabled); the ' +
    '"ASR when Polish is off" dropdown is not greyed out (enabled)'));

  await step('pick the Whisper (secondary-asr) entry', async () => {
    await tap('the dropdown in the "ASR when Polish is off" row');
    await tapListEntry('the entry ending in "(secondary-asr)" in the open dropdown list');
  });

  await step('Save, then settings show: polish=off, single-asr=secondary-asr', async () => {
    await tap('the "Save" button at the bottom of the dialog');
    const state = settingsShow(root);
    assert.equal(state.polish, 'off');
    assert.equal(state['single-asr'], 'secondary-asr');
  });

  await step('Close the dialog', closeWithButton);

  dialog = await openDialog(root);
  await step('reopened: shows Polish off and the secondary-asr (Whisper) service', () => agent.aiAssert(
    'The "Polish" switch is off and the "ASR when Polish is off" dropdown shows an entry ending in "(secondary-asr)"'));

  await step('turn Polish on and choose gpt-5.6-luna', async () => {
    await tap('the on/off switch in the "Polish" row');
    await tap('the dropdown in the "Polishing model" row');
    await tapListEntry('the entry "gpt-5.6-luna" in the open dropdown list');
  });

  await step('Save, then settings show: polish=on, polishing-model=gpt-5.6-luna', async () => {
    await tap('the "Save" button at the bottom of the dialog');
    const state = settingsShow(root);
    assert.equal(state.polish, 'on');
    assert.equal(state['polishing-model'], 'gpt-5.6-luna');
  });

  await step('Close the dialog again', closeWithButton);

  const unusedUrl = await unusedPortUrl();
  cli(root, 'settings', 'set', 'polishing-endpoint', unusedUrl);
  assert.equal(settingsShow(root)['polishing-endpoint'], unusedUrl);
  dialog = await openDialog(root);
  await step('unreachable Polishing endpoint: error shown and Save disabled', () => agent.aiAssert(
    'The dialog shows a message starting with "Error:" about the Polishing endpoint, and the "Save" button ' +
    'is greyed out (disabled)'));
}

const started = Date.now();
let failure;
try {
  await run();
} catch (error) {
  failure = error;
} finally {
  dialog?.kill();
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
