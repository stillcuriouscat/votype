// One model call on a screenshot of the dialog: checks the endpoint before a full run.
import { modelCalls, modelName } from './model.mjs';
import { agentForComputer } from '@midscene/computer';
import { makeRoot, openDialog } from './votype.mjs';

const dialog = await openDialog(makeRoot());
try {
  const agent = await agentForComputer({ headless: false, generateReport: true });
  const title = await agent.aiQuery('string, the text of the label in the top-left of the dialog');
  console.log(`probe ok: ${modelName} read label ${JSON.stringify(title)}`);
  await agent.destroy();
} finally {
  dialog.kill();
  console.log(`model calls: ${modelCalls()}`);
}
