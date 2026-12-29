// Verify a Meterwork webhook in Node with no dependencies (Standard Webhooks, HMAC-SHA256).
// Pass the raw request body exactly as received, not re-serialized JSON.
import { createHmac, timingSafeEqual } from 'node:crypto';

export function verifyMeterwork(secret, headers, rawBody, now = Date.now() / 1000, tolerance = 300) {
  const get = name => headers[name] ?? headers[name.toLowerCase()] ?? headers.get?.(name);
  const id = get('webhook-id'), stamp = get('webhook-timestamp'), signatures = get('webhook-signature');
  if (!id || !stamp || !signatures) throw new Error('Missing webhook-id, webhook-timestamp or webhook-signature');
  if (!/^\d+$/.test(stamp)) throw new Error('webhook-timestamp is not whole seconds');
  if (Math.abs(now - Number(stamp)) > tolerance) throw new Error('webhook-timestamp is outside the allowed window');
  if (!secret.startsWith('whsec_')) throw new Error('Webhook secrets start with whsec_');
  const expected = createHmac('sha256', Buffer.from(secret.slice(6), 'base64')).update(`${id}.${stamp}.${rawBody}`).digest();
  const matches = signatures.split(' ').some(candidate => {
    const [version, value] = candidate.split(',');
    if (version !== 'v1' || !value) return false;
    const given = Buffer.from(value, 'base64');
    return given.length === expected.length && timingSafeEqual(given, expected);
  });
  if (!matches) throw new Error('No signature matches this secret and body');
  return JSON.parse(rawBody); // then drop it if you have already processed this webhook-id
}
