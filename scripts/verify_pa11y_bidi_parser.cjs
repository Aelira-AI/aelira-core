// Pa11y drives Chrome through Puppeteer over the Chrome DevTools Protocol.
// Puppeteer loads chromium-bidi only for WebDriver BiDi, which our Pa11y
// configuration does not select. chromium-bidi 157 is ESM-only and depends
// natively on zod ^4.6.5, so the runtime ships the patched zod line without
// an override (GHSA-mrhx-c7xc-m3w5); this check makes sure the BiDi protocol
// parser still loads and validates under that zod, in case BiDi ever becomes
// the path.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const runtime = process.argv[2] || '/opt/pa11y-runtime';
const resolve = (request) => require.resolve(request, { paths: [runtime] });

const zodVersion = require(resolve('zod/package.json')).version;
const [major, minor, patch] = zodVersion.split('.').map(Number);
assert.ok(major > 4 || (major === 4 && (minor > 6 || (minor === 6 && patch >= 6))),
  `zod ${zodVersion} is older than the patched 4.6.6`);

// chromium-bidi 157 publishes an ESM-only tree under out/Default/gen; the
// protocol parser moved from lib/cjs/protocol-parser with that layout.
const parserPath = path.join(path.dirname(resolve('chromium-bidi/package.json')),
  'out', 'Default', 'gen', 'src', 'protocol-parser', 'protocol-parser.js');
assert.ok(fs.existsSync(parserPath), `BiDi protocol parser missing at ${parserPath}`);
assert.ok(parserPath.startsWith(path.join(fs.realpathSync(runtime), 'node_modules')), `unexpected parser path ${parserPath}`);

const command = { context: 'context-1', url: 'https://example.com/', wait: 'complete' };
(async () => {
  const parser = await import(pathToFileURL(parserPath).href);
  assert.deepEqual(parser.BrowsingContext.parseNavigateParams(command), command);
  // Invalid input must still be rejected: parseObject runs safeParse and
  // throws the BiDi InvalidArgumentException on failure. Pa11y uses CDP and
  // never loads this module (see verify_pa11y_protocol.cjs), so only
  // rejection itself is asserted here.
  assert.throws(() => parser.BrowsingContext.parseNavigateParams({ context: 'context-1' }),
    'a navigate command without a url was accepted');
  console.log(`chromium-bidi protocol parser ok with zod ${zodVersion}`);
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
