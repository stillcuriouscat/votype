// Run votype against a throwaway config root (never the user's): from the source checkout, or the
// installed launcher named by VOTYPE_GUI_VOTYPE (the pre-deploy gate tests the installed Candidate).
import { execFileSync, spawn } from 'node:child_process';
import { mkdtempSync } from 'node:fs';
import { createServer } from 'node:net';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const WINDOW_TIMEOUT_MS = 15_000;
const FETCH_SETTLE_MS = 3_000; // the dialog fetches its model lists on a worker thread
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const LAUNCHER = process.env.VOTYPE_GUI_VOTYPE;

/** [command, args] that run votype with these arguments. */
function votypeCommand(args) {
  return LAUNCHER ? [LAUNCHER, args] : ['python3', ['-m', 'votype', ...args]];
}

export function makeRoot() {
  const work = process.env.VOTYPE_GUI_WORK;
  if (!work) throw new Error('run through run.sh (VOTYPE_GUI_WORK is not set)');
  return mkdtempSync(join(work, 'root-'));
}

export function cli(root, ...args) {
  const [command, argv] = votypeCommand(['--root', root, ...args]);
  return execFileSync(command, argv, { cwd: REPO, encoding: 'utf8' });
}

/** `votype settings show` as an object: { polish: 'on', 'single-asr': 'primary-asr', ... } */
export function settingsShow(root) {
  const entries = cli(root, 'settings', 'show').trim().split('\n').map((line) => {
    const [key, value] = line.split(' = ');
    return [key, value.replace(/ \(default\)$/, '')];
  });
  return Object.fromEntries(entries);
}

export async function unusedPortUrl() {
  const server = createServer();
  await new Promise((done) => server.listen(0, '127.0.0.1', done));
  const { port } = server.address();
  await new Promise((done) => server.close(done));
  return `http://127.0.0.1:${port}/v1`;
}

/** Start `votype settings dialog` and wait until its window is mapped and the lists are fetched. */
export async function openDialog(root) {
  const [command, argv] = votypeCommand(['--root', root, 'settings', 'dialog']);
  const child = spawn(command, argv, { cwd: REPO, stdio: ['ignore', 'inherit', 'inherit'] });
  const exited = new Promise((done) => child.once('exit', done));
  const deadline = Date.now() + WINDOW_TIMEOUT_MS;
  while (!windowShown()) {
    if (child.exitCode !== null || Date.now() > deadline) {
      child.kill('SIGTERM');
      throw new Error('the settings dialog window did not appear');
    }
    await sleep(200);
  }
  await sleep(FETCH_SETTLE_MS);
  return {
    pid: child.pid,
    /** Resolves when the dialog process has exited (e.g. after its Close button). */
    async waitClosed(timeoutMs = 5_000) {
      const timer = sleep(timeoutMs).then(() => 'timeout');
      return (await Promise.race([exited.then(() => 'closed'), timer])) === 'closed';
    },
    kill() {
      if (child.exitCode === null) child.kill('SIGTERM');
    },
  };
}

function windowShown() {
  try {
    return execFileSync('xdotool', ['search', '--onlyvisible', '--name', 'Settings'], { encoding: 'utf8' }).trim() !== '';
  } catch {
    return false; // xdotool exits 1 when nothing matches
  }
}
