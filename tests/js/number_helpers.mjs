import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const SOURCE = path.resolve(process.cwd(), 'app/static/js/workspace.js');

/* The shared number helpers of workspace.js, for the stubs of the page controllers. */
export function numberHelpers() {
  const window = {};
  const document = { documentElement: { classList: { add() {} } }, cookie: '' };
  vm.runInNewContext(fs.readFileSync(SOURCE, 'utf8'), { window, document }, { filename: SOURCE });
  const { formatNumber, formatCredits } = window.Metadata;
  return { formatNumber, formatCredits };
}
