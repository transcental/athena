import assert from 'node:assert/strict';
import { test } from 'node:test';

import { codeFromScan, isValidCode, normaliseCode } from './pairing.ts';

const HUB = 'athena.example.com';

test('normalises typed codes like the hub', () => {
  assert.equal(normaliseCode('k7q4-mxra'), 'K7Q4MXRA');
  assert.equal(normaliseCode(' abcd efgh '), 'ABCDEFGH');
  // 0, 1, I, L and O aren't in the alphabet
  assert.equal(normaliseCode('O1IL2345'), '2345');
  assert.ok(isValidCode('K7Q4MXRA'));
  assert.ok(!isValidCode('K7Q4MXR'));
});

test('reads the frame QR for this hub only', () => {
  assert.equal(codeFromScan(`https://${HUB}/p#K7Q4MXRA`, HUB), 'K7Q4MXRA');
  assert.equal(codeFromScan(`https://${HUB}/p/#K7Q4MXRA`, HUB), 'K7Q4MXRA');
  assert.equal(codeFromScan('https://evil.example/p#K7Q4MXRA', HUB), null);
  assert.equal(codeFromScan(`http://${HUB}/p#K7Q4MXRA`, HUB), null);
  assert.equal(codeFromScan(`https://${HUB}/other#K7Q4MXRA`, HUB), null);
  assert.equal(codeFromScan(`https://${HUB}/p#K7Q4MXRA`, null), null);
});

test('reads app links', () => {
  assert.equal(codeFromScan('athena://pair?c=k7q4mxra', HUB), 'K7Q4MXRA');
  assert.equal(codeFromScan('athena://pair?c=K7Q4MXRA&u=https://evil.example', HUB), 'K7Q4MXRA');
  assert.equal(codeFromScan('athena://other?c=K7Q4MXRA', HUB), null);
});

test('rejects codes that only fit after dropping characters', () => {
  assert.equal(codeFromScan(`https://${HUB}/p#K7Q4MXRA0`, HUB), null);
  assert.equal(codeFromScan(`https://${HUB}/p#K7Q4`, HUB), null);
  assert.equal(codeFromScan('not a url', HUB), null);
});
