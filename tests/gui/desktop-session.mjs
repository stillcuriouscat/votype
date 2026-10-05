// Midscene checks of the installed Candidate on the gate container's virtual GNOME session
// (tests/gate/desktop_gate.py starts this with DISPLAY and the session bus already set).
// One check per run:
//
//   node desktop-session.mjs tray-page      # top-bar icon -> menu -> Settings... -> settings page in a browser
//   node desktop-session.mjs notification   # GNOME Shell shows the primary-ASR failure notification
//
// Env: VOTYPE_GUI_MODEL_BUDGET (model calls allowed), VOTYPE_GATE_SHOTS (directory for PNGs).
// Prints "model calls: N" and "RESULT: PASS|FAIL".
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { join } from 'node:path';
import { modelCalls, modelName, QuotaStop } from './model.mjs';
import { agentForComputer } from '@midscene/computer';

const WINDOW_TIMEOUT_MS = 15_000;
const LIST_FETCH_MS = 3_000; // the page loads its model list and ASR entries after it opens
const SETTLE_MS = 800;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

function screenshot(name) {
  const dir = process.env.VOTYPE_GATE_SHOTS;
  if (dir) execFileSync('import', ['-window', 'root', join(dir, `${name}.png`)]);
}

async function waitFor(predicate, what) {
  const deadline = Date.now() + WINDOW_TIMEOUT_MS;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await sleep(200);
  }
}

// The tray item opens the daemon's settings web page in the default browser.
async function trayPage(agent) {
  await agent.aiTap('the microphone status icon in the top bar, near the top-right corner, '
    + 'left of the power icon');
  await sleep(SETTLE_MS);
  await agent.aiTap('the "Settings..." item in the open menu');
  await waitFor(() => windowsNamed('Votype Settings').length > 0, 'a browser window "Votype Settings"');
  await sleep(LIST_FETCH_MS);
  screenshot('tray-settings-page');
  await agent.aiAssert('A browser window shows the page "Votype Settings" with the rows "Primary ASR service", '
    + '"Secondary ASR service", "Polishing endpoint" and "Phoneme service", and a "Save" button');
}

function windowsNamed(title) {
  try {
    return execFileSync('xdotool', ['search', '--onlyvisible', '--name', title], { encoding: 'utf8' })
      .trim().split('\n');
  } catch {
    return []; // xdotool exits 1 when nothing matches
  }
}

async function notification(agent) {
  screenshot('notification');
  await agent.aiAssert('A desktop notification from "Votype" is visible, and its text says that the primary ASR '
    + 'service failed');
}

const checks = { 'tray-page': trayPage, notification };
const name = process.argv[2];
assert.ok(checks[name], `usage: node desktop-session.mjs ${Object.keys(checks).join('|')}`);

let agent;
let failure;
try {
  agent = await agentForComputer({ headless: false, generateReport: true });
  await checks[name](agent);
} catch (error) {
  failure = error;
  screenshot(`${name}-failure`);
  console.log(`FAIL  ${name}: ${error.message.split('\n')[0]}`);
} finally {
  await agent?.destroy();
}
if (failure instanceof QuotaStop) console.log('stopped: model quota guard');
console.log(`model: ${modelName}, model calls: ${modelCalls()}`);
console.log(failure ? 'RESULT: FAIL' : 'RESULT: PASS');
process.exitCode = failure ? 1 : 0;
