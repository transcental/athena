#!/usr/bin/env node
// Publishes an over-the-air update to athena-hub (README, "Over-the-air updates"): reads what
// `npx expo export --output-dir dist` wrote, builds and signs an Expo Updates v1 manifest for each platform,
// uploads the files the hub doesn't have yet, then the manifest. The hub never signs anything; the app checks
// the signature against certs/updates.pem.
//
// Run from companion/ with the same env as the store build for that platform (EXPO_PUBLIC_ATHENA_API, and
// APPLE_TEAM_ID for iOS only), or the runtime version (a fingerprint of the native code and the public app
// config) won't match the installed apps and no phone will ask for the update.
//
// Usage: node scripts/publish-update.mjs [--platform android|ios]... [--dist dist]   (default: both platforms)
// Env: EXPO_PUBLIC_ATHENA_API (the hub), ATHENA_UPDATES_TOKEN (a publisher client's token),
// ATHENA_UPDATES_PRIVATE_KEY (PEM).
import { execFile } from 'node:child_process';
import { X509Certificate, createPrivateKey, randomUUID, verify } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { parseArgs, promisify } from 'node:util';

import { assetEntry, buildManifest, contentType, signatureHeader } from './update-manifest.mjs';

const CERT = 'certs/updates.pem';
const MAX_ASSET_BYTES = 50 * 1024 * 1024; // the hub's limit

const env = (name) => {
  const value = (process.env[name] || '').trim();
  if (!value) throw new Error(`${name} is not set`);
  return value;
};

const { values } = parseArgs({
  options: { platform: { type: 'string', multiple: true }, dist: { type: 'string', default: 'dist' } },
});
const platforms = values.platform ?? ['android', 'ios'];
for (const p of platforms) if (p !== 'android' && p !== 'ios') throw new Error(`unknown platform ${p}`);

const HUB = env('EXPO_PUBLIC_ATHENA_API').replace(/\/+$/, '');
try {
  new URL(HUB);
} catch {
  // Not the URL itself: it's a secret, and only the exact secret value is masked in CI logs
  throw new Error('EXPO_PUBLIC_ATHENA_API is not a URL');
}
const TOKEN = env('ATHENA_UPDATES_TOKEN');
// A secret pasted with literal \n still works
const KEY = createPrivateKey(env('ATHENA_UPDATES_PRIVATE_KEY').replace(/\\n/g, '\n'));
const certificate = existsSync(CERT) ? new X509Certificate(readFileSync(CERT)) : null;
if (!certificate) console.log(`::warning::${CERT} is missing: apps built from this commit take no updates`);

const run = promisify(execFile);

/** Runs an npx command that prints JSON (possibly after other output) and returns the parsed JSON. */
async function npxJson(args) {
  const { stdout } = await run('npx', args, { encoding: 'utf8', maxBuffer: 256 * 1024 * 1024, env: process.env });
  const start = stdout.indexOf('{');
  if (start < 0) throw new Error(`npx ${args.join(' ')} printed no JSON`);
  return JSON.parse(stdout.slice(start, stdout.lastIndexOf('}') + 1));
}

async function hub(method, path, init = {}) {
  let res;
  try {
    res = await fetch(`${HUB}${path}`, { method, ...init, headers: { Authorization: `Bearer ${TOKEN}`, ...init.headers } });
  } catch (e) {
    // fetch's own message names the host; keep it out of the log
    throw new Error(`${method} ${path} failed: ${e.cause?.code ?? e.cause?.errors?.[0]?.code ?? 'network error'}`);
  }
  const text = await res.text();
  return { status: res.status, text };
}

async function publish(platform) {
  const metadata = JSON.parse(readFileSync(join(values.dist, 'metadata.json'), 'utf8'));
  const files = metadata.fileMetadata?.[platform];
  if (!files?.bundle) throw new Error(`${values.dist}/metadata.json has no ${platform} bundle; run expo export for it`);

  const { runtimeVersion } = await npxJson(['expo-updates', 'runtimeversion:resolve', '--platform', platform]);
  if (typeof runtimeVersion !== 'string' || !runtimeVersion) throw new Error(`no runtime version for ${platform}`);
  const expoClient = await npxJson(['expo', 'config', '--type', 'public', '--json']);
  // The app takes its hub from here when running an update; without it every phone would say "no server"
  if (expoClient.extra?.apiBase !== HUB) throw new Error('the public app config has a different hub URL (or none)');

  // Bytes by key, for the uploads
  const bytes = new Map();
  const entry = (path, type, fileExtension) => {
    const data = readFileSync(join(values.dist, path));
    if (data.length > MAX_ASSET_BYTES) throw new Error(`${path} is over the hub's 50 MB limit`);
    const e = assetEntry(data, { hub: HUB, contentType: type, fileExtension });
    bytes.set(e.key, { data, type });
    return e;
  };
  const launchAsset = entry(files.bundle, 'application/javascript', '.bundle');
  const assets = (files.assets ?? []).map((a) => entry(a.path, contentType(a.ext), `.${a.ext}`));

  const manifest = buildManifest({
    id: randomUUID(),
    createdAt: new Date().toISOString(),
    runtimeVersion,
    launchAsset,
    assets,
    expoClient,
  });
  const signature = signatureHeader(manifest, KEY);
  if (certificate) {
    const sig = Buffer.from(signature.match(/^sig="([^"]+)"/)[1], 'base64');
    if (!verify('sha256', Buffer.from(manifest, 'utf8'), certificate.publicKey, sig)) {
      throw new Error(`ATHENA_UPDATES_PRIVATE_KEY doesn't belong to ${CERT}: the apps would reject this update`);
    }
  }

  let uploaded = 0;
  for (const [key, { data, type }] of bytes) {
    const path = `/v1/updates/assets/${key}`;
    // The hub answers 200 for a file it already has (content-addressed) and 201 for a new one
    const res = await hub('PUT', path, { headers: { 'Content-Type': type }, body: data });
    if (res.status !== 200 && res.status !== 201) throw new Error(`PUT asset ${key} -> ${res.status} ${res.text}`);
    if (res.status === 201) uploaded++;
  }

  const res = await hub('POST', '/v1/updates', {
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ platform, runtimeVersion, manifest, signature }),
  });
  if (res.status !== 201) throw new Error(`POST update -> ${res.status} ${res.text}`);
  const { id } = JSON.parse(manifest);
  console.log(`${platform}: published update ${id} for runtime ${runtimeVersion} (${bytes.size} files, ${uploaded} uploaded)`);
}

for (const platform of platforms) await publish(platform);
