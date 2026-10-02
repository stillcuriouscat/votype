// Midscene model configuration for the local Polishing endpoint (a finite Codex Plus quota).
//
// Import this module before @midscene/computer. It sets the MIDSCENE_* variables, turns off
// every retry, and wraps fetch so that each model call is counted, the run stops once the
// budget is spent, and the first 429 / usage_limit_reached aborts the run.
import { readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';

const BASE_URL = process.env.VOTYPE_GUI_MODEL_BASE_URL ?? 'http://127.0.0.1:8317/v1';
const MODEL = process.env.VOTYPE_GUI_MODEL ?? 'gpt-6-luna';
const KEY_FILE = join(homedir(), '.config/cli-proxy-api/client_api_key');
const BUDGET = Number(process.env.VOTYPE_GUI_MODEL_BUDGET ?? 20);

export class QuotaStop extends Error {}

Object.assign(process.env, {
  MIDSCENE_MODEL_BASE_URL: BASE_URL,
  MIDSCENE_MODEL_API_KEY: readFileSync(KEY_FILE, 'utf8').trim(),
  MIDSCENE_MODEL_NAME: MODEL,
  MIDSCENE_MODEL_FAMILY: 'gpt-6',
  MIDSCENE_MODEL_RETRY_COUNT: '0',
});

let calls = 0;
const realFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
  const url = typeof input === 'string' ? input : input.url ?? String(input);
  if (!url.startsWith(BASE_URL)) return realFetch(input, init);
  if (calls >= BUDGET) throw new QuotaStop(`model call budget of ${BUDGET} spent`);
  calls += 1;
  const response = await realFetch(input, init);
  if (response.status === 429) throw new QuotaStop('endpoint answered 429; stopping');
  if (!response.ok) {
    const body = await response.clone().text();
    if (body.includes('usage_limit_reached')) throw new QuotaStop('usage_limit_reached; stopping');
  }
  return response;
};

export const modelCalls = () => calls;
export const modelName = MODEL;
