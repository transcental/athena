import assert from 'node:assert/strict';
import { execFile, execFileSync } from 'node:child_process';
import { createHash, createPublicKey, generateKeyPairSync, verify, type KeyObject } from 'node:crypto';
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, type IncomingMessage, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { assetEntry, buildManifest, contentType, signatureHeader } from '../scripts/update-manifest.mjs';

// scripts/publish-update.mjs run end to end against a fake dist folder, a fake `npx` and a fake hub

const SCRIPT = fileURLToPath(new URL('../scripts/publish-update.mjs', import.meta.url));
const TOKEN = 'test-publisher-token';

const sha256 = (data: Buffer | string) => createHash('sha256').update(data);
const { privateKey, publicKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
const PRIVATE_PEM = privateKey.export({ type: 'pkcs8', format: 'pem' }).toString();

function sigOf(header: string): Buffer {
  const m = header.match(/^sig="([A-Za-z0-9+/=]+)", keyid="main", alg="rsa-v1_5-sha256"$/);
  assert.ok(m, `signature header shape: ${header}`);
  return Buffer.from(m[1]!, 'base64');
}

const verifies = (manifest: string, header: string, key: KeyObject) =>
  verify('sha256', Buffer.from(manifest, 'utf8'), key, sigOf(header));

test('content types by extension', () => {
  assert.equal(contentType('png'), 'image/png');
  assert.equal(contentType('JPG'), 'image/jpeg');
  assert.equal(contentType('ttf'), 'font/ttf');
  assert.equal(contentType('otf'), 'font/otf');
  assert.equal(contentType('json'), 'application/json');
  assert.equal(contentType('weird'), 'application/octet-stream');
});

test('an asset entry is content-addressed', () => {
  const data = Buffer.from('hello');
  const e = assetEntry(data, { hub: 'https://hub.test', contentType: 'image/png', fileExtension: '.png' });
  const key = sha256(data).digest('hex');
  assert.deepEqual(e, {
    hash: sha256(data).digest('base64url'),
    key,
    contentType: 'image/png',
    fileExtension: '.png',
    url: `https://hub.test/v1/updates/assets/${key}`,
  });
  assert.match(e.hash, /^[A-Za-z0-9_-]{43}$/, 'base64url without padding');
  assert.match(e.key, /^[0-9a-f]{64}$/);
});

test('the manifest carries the public app config and no duplicate assets', () => {
  const entry = (s: string) => assetEntry(Buffer.from(s), { hub: 'https://hub.test', contentType: 'image/png', fileExtension: '.png' });
  const launchAsset = { ...entry('js'), contentType: 'application/javascript', fileExtension: '.bundle' };
  const manifest = buildManifest({
    id: '6f1c2b8e-3d4a-4b5c-9d6e-7f8091a2b3c4',
    createdAt: '2026-12-05T10:00:00.000Z',
    runtimeVersion: 'abc',
    launchAsset,
    assets: [entry('a'), entry('b'), entry('a')],
    expoClient: { name: 'athena', extra: { apiBase: 'https://hub.test' } },
  });
  const parsed = JSON.parse(manifest);
  assert.deepEqual(Object.keys(parsed), ['id', 'createdAt', 'runtimeVersion', 'launchAsset', 'assets', 'metadata', 'extra']);
  assert.equal(parsed.assets.length, 2);
  assert.deepEqual(parsed.metadata, {});
  assert.equal(parsed.extra.expoClient.extra.apiBase, 'https://hub.test');
});

test('the signature covers the manifest bytes', () => {
  const manifest = '{"id":"x"}';
  const header = signatureHeader(manifest, privateKey);
  assert.ok(verifies(manifest, header, publicKey));
  assert.ok(!verifies('{"id":"y"}', header, publicKey));
});

// --- end to end ---

type Published = { platform: string; runtimeVersion: string; manifest: string; signature: string };

let work: string;
let server: Server;
let hubUrl: string;
const stored = new Map<string, { type: string; body: Buffer }>();
const puts: string[] = [];
const published: Published[] = [];
let postStatus = 201;
let badAuth = 0;
let heads = 0;

const files = {
  'bundles/android-entry.hbc': Buffer.from('android bytecode'),
  'bundles/ios-entry.hbc': Buffer.from('ios bytecode'),
  'assets/aaa': Buffer.from('a png'),
  'assets/bbb': Buffer.from('a font'),
  'assets/ccc': Buffer.from('something else'),
};

const metadata = {
  version: 0,
  bundler: 'metro',
  fileMetadata: {
    android: {
      bundle: 'bundles/android-entry.hbc',
      assets: [
        { path: 'assets/aaa', ext: 'png' },
        { path: 'assets/bbb', ext: 'ttf' },
        { path: 'assets/ccc', ext: 'xyz' },
      ],
    },
    ios: { bundle: 'bundles/ios-entry.hbc', assets: [{ path: 'assets/aaa', ext: 'png' }] },
  },
};

// Stands in for `npx expo-updates runtimeversion:resolve` and `npx expo config` (which, like app.config.ts, drops
// the hub URL's trailing slash); prints a log line first, as real CLIs sometimes do
const FAKE_NPX = `#!/bin/sh
echo "some log line"
if [ "$1" = expo-updates ] && [ "$2" = runtimeversion:resolve ]; then
  echo "{\\"runtimeVersion\\":\\"rv-$4\\",\\"fingerprintSources\\":[]}"
elif [ "$1" = expo ] && [ "$2" = config ]; then
  echo "{\\"name\\":\\"athena\\",\\"extra\\":{\\"apiBase\\":\\"\${FAKE_API_BASE-\${EXPO_PUBLIC_ATHENA_API%/}}\\",\\"team\\":\\"\${APPLE_TEAM_ID:-none}\\"}}"
else
  echo "unexpected npx $*" >&2; exit 1
fi
`;

async function body(req: IncomingMessage): Promise<Buffer> {
  const chunks: Buffer[] = [];
  for await (const c of req) chunks.push(c as Buffer);
  return Buffer.concat(chunks);
}

before(async () => {
  work = mkdtempSync(join(tmpdir(), 'athena-publish-'));
  for (const [path, data] of Object.entries(files)) {
    mkdirSync(join(work, 'dist', path, '..'), { recursive: true });
    writeFileSync(join(work, 'dist', path), data);
  }
  writeFileSync(join(work, 'dist', 'metadata.json'), JSON.stringify(metadata));
  mkdirSync(join(work, 'bin'));
  writeFileSync(join(work, 'bin', 'npx'), FAKE_NPX);
  chmodSync(join(work, 'bin', 'npx'), 0o755);

  server = createServer(async (req, res) => {
    const data = await body(req);
    if (req.method === 'HEAD') {
      // Like the real hub (FastAPI doesn't answer HEAD on GET routes)
      heads++;
      res.writeHead(405).end();
      return;
    }
    if (req.headers.authorization !== `Bearer ${TOKEN}`) {
      badAuth++;
      res.writeHead(401).end();
      return;
    }
    const asset = req.url?.match(/^\/v1\/updates\/assets\/([0-9a-f]{64})$/);
    if (asset && req.method === 'PUT') {
      const key = asset[1]!;
      puts.push(key);
      if (sha256(data).digest('hex') !== key) {
        res.writeHead(400, { 'content-type': 'application/json' }).end('{"detail":"hash_mismatch"}');
        return;
      }
      const existed = stored.has(key);
      stored.set(key, { type: String(req.headers['content-type']), body: data });
      res.writeHead(existed ? 200 : 201).end();
    } else if (req.url === '/v1/updates' && req.method === 'POST') {
      if (postStatus !== 201) {
        res.writeHead(postStatus, { 'content-type': 'application/json' }).end('{"detail":"nope"}');
        return;
      }
      const p = JSON.parse(data.toString('utf8')) as Published;
      published.push(p);
      res.writeHead(201, { 'content-type': 'application/json' }).end(JSON.stringify({ id: JSON.parse(p.manifest).id }));
    } else {
      res.writeHead(404).end();
    }
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  hubUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});

after(() => {
  server?.close();
  if (work) rmSync(work, { recursive: true, force: true });
});

function publish(args: string[], extraEnv: Record<string, string | undefined> = {}, cwd?: string) {
  const env: Record<string, string | undefined> = {
    PATH: `${join(work, 'bin')}:${process.env.PATH}`,
    EXPO_PUBLIC_ATHENA_API: `${hubUrl}/`,
    ATHENA_UPDATES_TOKEN: TOKEN,
    ATHENA_UPDATES_PRIVATE_KEY: PRIVATE_PEM,
    ...extraEnv,
  };
  for (const k of Object.keys(env)) if (env[k] === undefined) delete env[k];
  return new Promise<{ code: number; stdout: string; stderr: string }>((resolve) => {
    execFile(process.execPath, [SCRIPT, ...args], { cwd: cwd ?? work, env: env as NodeJS.ProcessEnv }, (err, stdout, stderr) =>
      resolve({ code: err ? ((err as { code?: number }).code ?? 1) : 0, stdout, stderr }),
    );
  });
}

function reset() {
  stored.clear();
  puts.length = 0;
  published.length = 0;
  postStatus = 201;
  badAuth = 0;
  heads = 0;
}

test('publishes both platforms: files once, then a signed manifest each', async () => {
  reset();
  // Already on the hub from an earlier update: the hub says 200 and it isn't counted as uploaded
  const fontKey = sha256(files['assets/bbb']).digest('hex');
  stored.set(fontKey, { type: 'font/ttf', body: files['assets/bbb'] });

  const run = await publish([], { APPLE_TEAM_ID: 'TEAM123' });
  assert.equal(run.code, 0, run.stderr);
  assert.equal(badAuth, 0);
  assert.match(run.stdout, /android: published update [0-9a-f-]{36} for runtime rv-android \(4 files, 3 uploaded\)/);
  assert.match(run.stdout, /ios: published update [0-9a-f-]{36} for runtime rv-ios \(2 files, 1 uploaded\)/);
  assert.equal(heads, 0, 'no HEAD requests');
  assert.equal(stored.get(fontKey)?.type, 'font/ttf', 'the stored copy is unchanged');

  assert.deepEqual(published.map((p) => p.platform), ['android', 'ios']);
  const ids = new Set<string>();
  for (const p of published) {
    assert.ok(verifies(p.manifest, p.signature, createPublicKey(PRIVATE_PEM)), `${p.platform} signature verifies`);
    const m = JSON.parse(p.manifest);
    ids.add(m.id);
    assert.match(m.id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    assert.ok(!Number.isNaN(Date.parse(m.createdAt)) && m.createdAt.endsWith('Z'));
    assert.equal(m.runtimeVersion, p.runtimeVersion);
    assert.equal(m.runtimeVersion, `rv-${p.platform}`);
    assert.deepEqual(m.metadata, {});
    assert.deepEqual(m.extra.expoClient, { name: 'athena', extra: { apiBase: hubUrl, team: 'TEAM123' } });

    const bundle = files[`bundles/${p.platform}-entry.hbc` as keyof typeof files];
    assert.deepEqual(m.launchAsset, {
      hash: sha256(bundle).digest('base64url'),
      key: sha256(bundle).digest('hex'),
      contentType: 'application/javascript',
      fileExtension: '.bundle',
      url: `${hubUrl}/v1/updates/assets/${sha256(bundle).digest('hex')}`,
    });
    // Every file the manifest names is on the hub, byte for byte, with its content type
    for (const a of [m.launchAsset, ...m.assets]) {
      const s = stored.get(a.key);
      assert.ok(s, `${a.key} is on the hub`);
      assert.equal(sha256(s.body).digest('base64url'), a.hash);
      assert.equal(s.type, a.contentType);
      assert.equal(a.url, `${hubUrl}/v1/updates/assets/${a.key}`, 'absolute URL without a double slash');
    }
  }
  assert.equal(ids.size, 2);

  const android = JSON.parse(published[0]!.manifest);
  assert.deepEqual(
    android.assets.map((a: { contentType: string; fileExtension: string }) => [a.contentType, a.fileExtension]),
    [
      ['image/png', '.png'],
      ['font/ttf', '.ttf'],
      ['application/octet-stream', '.xyz'],
    ],
  );
});

test('one platform at a time', async () => {
  reset();
  const run = await publish(['--platform', 'android']);
  assert.equal(run.code, 0, run.stderr);
  assert.deepEqual(published.map((p) => p.platform), ['android']);
  assert.equal(JSON.parse(published[0]!.manifest).extra.expoClient.extra.team, 'none');
});

test('missing secrets stop it before anything is sent', async () => {
  for (const name of ['ATHENA_UPDATES_TOKEN', 'ATHENA_UPDATES_PRIVATE_KEY', 'EXPO_PUBLIC_ATHENA_API']) {
    reset();
    const run = await publish([], { [name]: undefined });
    assert.notEqual(run.code, 0, `${name} missing`);
    assert.match(run.stderr, new RegExp(`${name} is not set`));
    assert.equal(puts.length + published.length, 0);
  }
});

test('an app config without the hub URL is never published', async () => {
  reset();
  const run = await publish(['--platform', 'android'], { FAKE_API_BASE: '' });
  assert.notEqual(run.code, 0);
  assert.match(run.stderr, /different hub URL \(or none\)/);
  assert.equal(puts.length + published.length, 0);
});

test('a rejected manifest fails the run', async () => {
  reset();
  postStatus = 409;
  const run = await publish(['--platform', 'ios']);
  assert.notEqual(run.code, 0);
  assert.match(run.stderr, /POST update -> 409/);
});

test('a hub that cannot be reached fails without naming it', async () => {
  reset();
  // A port nothing listens on any more
  const closed = createServer();
  await new Promise<void>((resolve) => closed.listen(0, '127.0.0.1', resolve));
  const gone = `http://127.0.0.1:${(closed.address() as AddressInfo).port}`;
  await new Promise((resolve) => closed.close(resolve));
  const run = await publish(['--platform', 'ios'], { EXPO_PUBLIC_ATHENA_API: gone });
  assert.notEqual(run.code, 0);
  assert.match(run.stderr, /failed: ECONNREFUSED/);
  assert.ok(!run.stderr.includes(gone), 'the hub URL stays out of the log');
});

// The real certificate comes from `expo-updates codesigning:generate`; openssl makes an equivalent one here
const hasOpenssl = (() => {
  try {
    execFileSync('openssl', ['version'], { stdio: 'ignore' });
    return true;
  } catch {
    return false;
  }
})();

function certificateFor(dir: string, keyPem?: string): void {
  mkdirSync(join(dir, 'certs'), { recursive: true });
  const keyFile = join(dir, 'cert-key.pem');
  if (keyPem) writeFileSync(keyFile, keyPem);
  else execFileSync('openssl', ['genrsa', '-out', keyFile, '2048'], { stdio: 'ignore' });
  execFileSync('openssl', ['req', '-x509', '-new', '-key', keyFile, '-subj', '/CN=athena', '-days', '1', '-out', join(dir, 'certs', 'updates.pem')], {
    stdio: 'ignore',
  });
}

test('with certs/updates.pem, the key must match it', { skip: !hasOpenssl && 'no openssl' }, async () => {
  const good = mkdtempSync(join(work, 'good-'));
  certificateFor(good, PRIVATE_PEM);
  reset();
  let run = await publish(['--platform', 'android', '--dist', join(work, 'dist')], {}, good);
  assert.equal(run.code, 0, run.stderr);
  assert.ok(!run.stdout.includes('is missing'));
  assert.equal(published.length, 1);

  const bad = mkdtempSync(join(work, 'bad-'));
  certificateFor(bad);
  reset();
  run = await publish(['--platform', 'android', '--dist', join(work, 'dist')], {}, bad);
  assert.notEqual(run.code, 0);
  assert.match(run.stderr, /doesn't belong to certs\/updates\.pem/);
  assert.equal(puts.length + published.length, 0, 'nothing sent with a key the apps would reject');
  assert.ok(readFileSync(join(bad, 'certs', 'updates.pem'), 'utf8').includes('BEGIN CERTIFICATE'));
});
