const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

test('concurrent 401s share one login prompt; cancelling settles every request', async () => {
  const elements = new Map();
  let prompts = 0;
  const document = {
    addEventListener() {},
    createElement() {
      return {
        style: {}, remove() {},
        querySelector(selector) {
          if (!elements.has(selector)) elements.set(selector, { focus() {} });
          return elements.get(selector);
        },
      };
    },
    body: { appendChild() { prompts++; } },
  };
  const window = { addEventListener() {} };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../web/assets/app.js'), 'utf8'), {
    window, document, fetch: async () => ({ status: 401 }),
  });
  const requests = [window.fetchWithLogin('/a'), window.fetchWithLogin('/b')];
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(prompts, 1);
  elements.get('#authCancel').onclick();
  assert.deepEqual((await Promise.all(requests)).map(r => r.status), [401, 401]);
});
