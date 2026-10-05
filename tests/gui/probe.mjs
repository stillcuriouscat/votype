// One model call on a screenshot of the settings page: checks the endpoint before a full run.
// The root is empty (no Setup needed): the page shows its empty form.
import { modelCalls, modelName } from './model.mjs';
import { agentForComputer } from '@midscene/computer';
import { makeRoot, openPage, startDaemon } from './votype.mjs';

const daemon = await startDaemon(makeRoot());
let browser;
try {
  browser = await openPage(daemon.url);
  const agent = await agentForComputer({ headless: false, generateReport: true });
  const title = await agent.aiQuery('string, the main heading at the top of the page');
  console.log(`probe ok: ${modelName} read heading ${JSON.stringify(title)}`);
  await agent.destroy();
} finally {
  browser?.kill();
  daemon.kill();
  console.log(`model calls: ${modelCalls()}`);
}
