#!/usr/bin/env node
// Hands a freshly uploaded build to the external TestFlight group: waits for App Store Connect to finish
// processing it, sets the "What to test" text, adds it to the group and submits it for Beta App Review.
// After the first build of a version is approved, later builds of the same version are normally approved
// within minutes, so keep the version (package.json) unchanged for routine updates.
//
// Env: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_P8 (the .p8 contents), BUILD_NUMBER (CFBundleVersion, or `latest`
// for the newest processed build: the scheduled catch-up in testflight-catchup.yml), BUNDLE_ID (default
// dev.transcental.athena), TESTFLIGHT_GROUP (default Household), WHATS_NEW (optional). Safe to re-run for the
// same build.
import { sign } from 'node:crypto';

const env = (name, fallback) => {
  const value = process.env[name] || fallback;
  if (!value) throw new Error(`${name} is not set`);
  return value;
};
const KEY_ID = env('ASC_KEY_ID');
const ISSUER = env('ASC_ISSUER_ID');
const KEY = env('ASC_KEY_P8');
const BUILD_NUMBER = env('BUILD_NUMBER');
const BUNDLE_ID = env('BUNDLE_ID', 'dev.transcental.athena');
const GROUP = env('TESTFLIGHT_GROUP', 'Household');
const WHATS_NEW = (process.env.WHATS_NEW || '').trim().slice(0, 4000);
const PROCESSING_TIMEOUT_MS = 45 * 60_000;

const b64url = (data) => Buffer.from(data).toString('base64url');

function token() {
  const now = Math.floor(Date.now() / 1000);
  const head = b64url(JSON.stringify({ alg: 'ES256', kid: KEY_ID, typ: 'JWT' }));
  const body = b64url(JSON.stringify({ iss: ISSUER, iat: now, exp: now + 1200, aud: 'appstoreconnect-v1' }));
  const sig = sign('sha256', Buffer.from(`${head}.${body}`), { key: KEY, dsaEncoding: 'ieee-p1363' });
  return `${head}.${body}.${b64url(sig)}`;
}

async function api(method, path, body) {
  const res = await fetch(`https://api.appstoreconnect.apple.com${path}`, {
    method,
    headers: { Authorization: `Bearer ${token()}`, 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  return { status: res.status, json: text ? JSON.parse(text) : null };
}

async function must(method, path, body) {
  const res = await api(method, path, body);
  if (res.status >= 300) throw new Error(`${method} ${path} -> ${res.status} ${JSON.stringify(res.json?.errors ?? res.json)}`);
  return res.json;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const apps = await must('GET', `/v1/apps?filter[bundleId]=${encodeURIComponent(BUNDLE_ID)}`);
const app = apps.data.find((a) => a.attributes.bundleId === BUNDLE_ID);
if (!app) throw new Error(`no App Store Connect app for ${BUNDLE_ID}`);

const groups = await must('GET', `/v1/betaGroups?filter[app]=${app.id}&filter[name]=${encodeURIComponent(GROUP)}`);
const group = groups.data.find((g) => g.attributes.name === GROUP && !g.attributes.isInternalGroup);
if (!group) throw new Error(`no external TestFlight group named ${GROUP}`);

// The upload returns before App Store Connect has even listed the build
let build;
const deadline = Date.now() + PROCESSING_TIMEOUT_MS;
if (BUILD_NUMBER === 'latest') {
  const newest = await must('GET', `/v1/builds?filter[app]=${app.id}&filter[preReleaseVersion.platform]=IOS&filter[processingState]=VALID&filter[expired]=false&sort=-uploadedDate&limit=1`);
  build = newest.data[0];
  if (!build) {
    console.log('no processed, unexpired build');
    process.exit(0);
  }
}
while (BUILD_NUMBER !== 'latest') {
  const found = await must('GET', `/v1/builds?filter[app]=${app.id}&filter[version]=${encodeURIComponent(BUILD_NUMBER)}&filter[preReleaseVersion.platform]=IOS&limit=1`);
  build = found.data[0];
  const state = build?.attributes.processingState ?? 'NOT_LISTED_YET';
  if (state === 'VALID') break;
  if (state === 'FAILED' || state === 'INVALID') throw new Error(`build ${BUILD_NUMBER} is ${state}`);
  if (Date.now() > deadline) throw new Error(`build ${BUILD_NUMBER} still ${state} after ${PROCESSING_TIMEOUT_MS / 60_000} minutes`);
  console.log(`build ${BUILD_NUMBER}: ${state}, waiting`);
  await sleep(30_000);
}
console.log(`build ${build.attributes.version} (${build.id}) processed`);

// Normally answered by ITSAppUsesNonExemptEncryption in the app config; without it the build can't be tested
if (build.attributes.usesNonExemptEncryption == null) {
  await must('PATCH', `/v1/builds/${build.id}`, { data: { type: 'builds', id: build.id, attributes: { usesNonExemptEncryption: false } } });
}

if (WHATS_NEW) {
  const locs = await must('GET', `/v1/builds/${build.id}/betaBuildLocalizations`);
  const existing = locs.data.find((l) => l.attributes.locale === 'en-GB');
  if (existing) {
    await must('PATCH', `/v1/betaBuildLocalizations/${existing.id}`, { data: { type: 'betaBuildLocalizations', id: existing.id, attributes: { whatsNew: WHATS_NEW } } });
  } else {
    await must('POST', '/v1/betaBuildLocalizations', { data: { type: 'betaBuildLocalizations', attributes: { locale: 'en-GB', whatsNew: WHATS_NEW }, relationships: { build: { data: { type: 'builds', id: build.id } } } } });
  }
}

await must('POST', `/v1/betaGroups/${group.id}/relationships/builds`, { data: [{ type: 'builds', id: build.id }] });
console.log(`added to ${GROUP}`);

const detail = await must('GET', `/v1/builds/${build.id}/buildBetaDetail`);
if (detail.data.attributes.externalBuildState === 'READY_FOR_BETA_SUBMISSION') {
  const sub = await api('POST', '/v1/betaAppReviewSubmissions', { data: { type: 'betaAppReviewSubmissions', relationships: { build: { data: { type: 'builds', id: build.id } } } } });
  // Only one build per version can wait for review; testflight-catchup.yml submits the newest build afterwards
  if (sub.json?.errors?.some((e) => e.code === 'ENTITY_UNPROCESSABLE.ANOTHER_BUILD_IN_REVIEW')) {
    console.log(`::warning::build ${build.attributes.version} is in ${GROUP} but not submitted yet: another build of this version is still in Beta App Review. The testflight-catchup workflow submits it once that review is decided.`);
  } else if (sub.status >= 300) {
    throw new Error(`POST /v1/betaAppReviewSubmissions -> ${sub.status} ${JSON.stringify(sub.json?.errors ?? sub.json)}`);
  }
}
const after = await must('GET', `/v1/builds/${build.id}/buildBetaDetail`);
console.log(`external state: ${after.data.attributes.externalBuildState}`);
