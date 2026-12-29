import assert from 'node:assert/strict';
import test from 'node:test';
import { verifyMeterwork } from '../examples/verify-webhook.mjs';

// Vector produced by webhooks.sign in Python and, independently, by the standardwebhooks npm library 1.4.2.
const secret = 'whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw';
const headers = { 'webhook-id': 'msg_x', 'webhook-timestamp': '1767000000', 'webhook-signature': 'v1,J0+ochz1qNF8eyhl/ow6SGR2AHHYnnpMVKA+bF93HN4=' };
const body = '{"a":1}';

test('accepts the cross-checked vector', () => {
  assert.deepEqual(verifyMeterwork(secret, headers, body, 1767000000), { a: 1 });
});

test('rejects a changed body, another secret, a stale timestamp and other versions', () => {
  assert.throws(() => verifyMeterwork(secret, headers, '{"a":2}', 1767000000), /No signature/);
  assert.throws(() => verifyMeterwork('whsec_' + Buffer.alloc(32, 7).toString('base64'), headers, body, 1767000000), /No signature/);
  assert.throws(() => verifyMeterwork(secret, headers, body, 1767000000 + 301), /window/);
  const v2 = { ...headers, 'webhook-signature': headers['webhook-signature'].replace('v1,', 'v2,') };
  assert.throws(() => verifyMeterwork(secret, v2, body, 1767000000), /No signature/);
});

test('accepts any listed signature during secret rotation', () => {
  const rotated = { ...headers, 'webhook-signature': `v1,AAAA ${headers['webhook-signature']}` };
  assert.deepEqual(verifyMeterwork(secret, rotated, body, 1767000000), { a: 1 });
});
