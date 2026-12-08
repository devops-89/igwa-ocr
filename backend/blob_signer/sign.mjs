import { createInterface } from 'node:readline';
import { issueSignedToken, presignUrl } from '@vercel/blob';

async function signBatch({ keys, ttl, cached, credential }) {
  const signal = AbortSignal.timeout(900);
  const links = {};
  const issued = {};
  const pending = keys.values();

  async function signObjects() {
    for (const pathname of pending) {
      if (signal.aborted) return;
      try {
        const token = cached[pathname] ?? await issueSignedToken({
          pathname,
          operations: ['get'],
          validUntil: Date.now() + (ttl + 120) * 1000,
          abortSignal: signal,
          token: credential,
        });
        const validUntil = Math.min(token.validUntil, Date.now() + ttl * 1000);
        const { presignedUrl } = await presignUrl(token, {
          pathname, access: 'private', operation: 'get', validUntil,
        });
        links[pathname] = [presignedUrl, validUntil];
        if (!cached[pathname]) issued[pathname] = token;
      } catch {
        // A credential, provider or signing error only affects PDF availability.
      }
    }
  }

  await Promise.all(Array.from({ length: Math.min(keys.length, 8) }, signObjects));
  return { links, issued };
}

for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  const result = await signBatch(JSON.parse(line));
  process.stdout.write(JSON.stringify(result) + '\n');
}
