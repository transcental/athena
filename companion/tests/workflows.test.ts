import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

// The repo is public: a build with the real hub URL (secrets.ATHENA_API_URL) or the upload key must never be
// published as an artifact, and real builds and over-the-air updates happen only on main or by hand. Text checks,
// since there's no YAML parser here; actionlint covers the syntax.

function read(name: string): string {
  return readFileSync(new URL(`../../.github/workflows/${name}`, import.meta.url), 'utf8');
}

/** Each job's text, keyed by job id. */
function jobs(yml: string): Map<string, string> {
  const body = yml.slice(yml.indexOf('\njobs:') + '\njobs:'.length);
  const out = new Map<string, string>();
  for (const block of body.split(/\n(?=  [\w-]+:\n)/)) {
    const id = block.match(/^ {2}([\w-]+):/)?.[1];
    if (id) out.set(id, block);
  }
  return out;
}

/** Job-level env of a job (default `build`), and its steps as text blocks. */
function parse(yml: string, job = 'build'): { jobEnv: string; steps: string[] } {
  const build = jobs(yml).get(job) ?? '';
  const stepsAt = build.indexOf('\n    steps:');
  const envAt = build.indexOf('\n    env:');
  const jobEnv = envAt >= 0 && envAt < stepsAt ? build.slice(envAt, stepsAt) : '';
  const body = build.slice(stepsAt);
  const steps = body.split(/\n {6}- /).slice(1);
  return { jobEnv, steps };
}

const REAL = /secrets\.(ATHENA_API_URL|ANDROID_UPLOAD_KEY\w*|PLAY_SERVICE_ACCOUNT_JSON|ASC_KEY_P8)\b(?!\s*!=\s*'')/;
const GATED = /steps\.mode\.outputs\.release == 'true'/;

for (const name of ['companion-android.yml', 'companion-ios.yml']) {
  test(`${name}: the real hub URL and keys are used only by release steps`, () => {
    const { jobEnv, steps } = parse(read(name));
    assert.ok(steps.length > 5, 'found the steps');
    assert.ok(!/secrets\.ATHENA_API_URL/.test(jobEnv), 'job-level env must not carry the real hub URL');
    for (const step of steps) {
      if (!REAL.test(step)) continue;
      const first = step.split('\n')[0];
      assert.ok(GATED.test(step), `step "${first}" uses a release secret without checking steps.mode.outputs.release`);
    }
  });

  test(`${name}: other jobs touch release secrets only after a release build`, () => {
    for (const [id, job] of jobs(read(name))) {
      if (id === 'build' || !REAL.test(job)) continue;
      assert.match(job, /\n {4}needs: build\n/, `job "${id}" uses a release secret but doesn't depend on build`);
      assert.match(job, /\n {4}if: needs\.build\.outputs\.release == 'true'\n/, `job "${id}" uses a release secret without checking the build's release output`);
    }
  });

  test(`${name}: release builds only on main or a manual run`, () => {
    const mode = parse(read(name)).steps.find((s) => s.includes('id: mode'));
    assert.ok(mode, 'has a "Decide what to build" step');
    assert.match(mode, /github\.event_name == 'workflow_dispatch' \|\| \(github\.event_name == 'push' && github\.ref == 'refs\/heads\/main'\)/);
  });

  test(`${name}: artifacts only from test builds`, () => {
    const yml = read(name);
    assert.ok(!yml.includes('actions/download-artifact'), 'no job should need a real build passed as an artifact');
    for (const step of parse(yml).steps.filter((s) => s.includes('actions/upload-artifact'))) {
      assert.match(step, /if: steps\.mode\.outputs\.release != 'true'/);
    }
  });
}

test('companion-android.yml: Play gets the bundle straight from the build output', () => {
  const steps = parse(read('companion-android.yml')).steps;
  const play = steps.find((s) => s.includes('r0adkll/upload-google-play'));
  assert.ok(play, 'has the Play upload step in the build job');
  assert.match(play, GATED);
  assert.match(play, /releaseFiles: companion\/android\/app\/build\/outputs\/bundle\/release\/\*\.aab/);
});

// companion-ota.yml signs and publishes updates: one job, and every step that sees a secret is gated
const OTA_SECRETS = /secrets\.(ATHENA_API_URL|ATHENA_UPDATES_\w+|APPLE_TEAM_ID)\b(?!\s*!=\s*'')/;
const PUBLISH = /\n {8}if: steps\.mode\.outputs\.publish == 'true'/;

test('companion-ota.yml: the hub URL and update keys are used only by publishing steps', () => {
  const yml = read('companion-ota.yml');
  assert.deepEqual([...jobs(yml).keys()], ['ota']);
  assert.ok(!OTA_SECRETS.test(yml.slice(0, yml.indexOf('\njobs:'))), 'no secrets in workflow-level env');
  const { jobEnv, steps } = parse(yml, 'ota');
  assert.ok(steps.length >= 5, 'found the steps');
  assert.ok(!OTA_SECRETS.test(jobEnv), 'job-level env must not carry secrets');
  for (const step of steps) {
    if (!OTA_SECRETS.test(step)) continue;
    assert.match(step, PUBLISH, `step "${step.split('\n')[0]}" uses a secret without checking steps.mode.outputs.publish`);
  }
});

test('companion-ota.yml: publishes only on main or a manual run, never for pull requests', () => {
  const yml = read('companion-ota.yml');
  assert.ok(!/\n {2}pull_request/.test(yml.slice(0, yml.indexOf('\njobs:'))), 'no pull_request trigger');
  const mode = parse(yml, 'ota').steps.find((s) => s.includes('id: mode'));
  assert.ok(mode, 'has a "Decide whether to publish" step');
  assert.match(mode, /github\.event_name == 'workflow_dispatch' \|\| \(github\.event_name == 'push' && github\.ref == 'refs\/heads\/main'\)/);
});

test('companion-ota.yml: no artifacts', () => {
  assert.ok(!/actions\/(upload|download)-artifact/.test(read('companion-ota.yml')));
});

test('companion-ota.yml: only the iOS publish gets the Apple team ID (it is part of the fingerprint)', () => {
  const steps = parse(read('companion-ota.yml'), 'ota').steps.filter((s) => /secrets\.APPLE_TEAM_ID\b(?!\s*!=)/.test(s));
  assert.equal(steps.length, 1);
  assert.match(steps[0]!, /--platform ios/);
});

// frame-release.yml signs the frame app and publishes it to the hub: one job, every step that sees a secret is
// gated on a real build, and nothing is uploaded as an artifact, not even test builds
const FRAME_SECRETS = /secrets\.(ATHENA_API_URL|ATHENA_UPDATES_\w+|FRAME_KEYSTORE_\w+)\b(?!\s*!=\s*'')/;

test('frame-release.yml: the hub URL, token and release key are used only by release steps', () => {
  const yml = read('frame-release.yml');
  assert.deepEqual([...jobs(yml).keys()], ['build']);
  assert.ok(!FRAME_SECRETS.test(yml.slice(0, yml.indexOf('\njobs:'))), 'no secrets in workflow-level env');
  const { jobEnv, steps } = parse(yml);
  assert.ok(steps.length >= 5, 'found the steps');
  assert.ok(!FRAME_SECRETS.test(jobEnv), 'job-level env must not carry secrets');
  for (const step of steps) {
    if (!FRAME_SECRETS.test(step)) continue;
    assert.match(step, GATED, `step "${step.split('\n')[0]}" uses a secret without checking steps.mode.outputs.release`);
  }
});

test('frame-release.yml: releases only from main (pushes or manual runs there)', () => {
  const mode = parse(read('frame-release.yml')).steps.find((s) => s.includes('id: mode'));
  assert.ok(mode, 'has a "Decide what to build" step');
  assert.match(mode, /WANTED: \$\{\{ github\.ref == 'refs\/heads\/main' && \(github\.event_name == 'workflow_dispatch' \|\| github\.event_name == 'push'\) \}\}/);
});

test('frame-release.yml: no artifacts', () => {
  assert.ok(!/actions\/(upload|download)-artifact/.test(read('frame-release.yml')));
});

test('frame-release.yml: publishes the APK straight from the build output, after checking its signature', () => {
  const steps = parse(read('frame-release.yml')).steps;
  const at = (text: string) => steps.findIndex((s) => s.includes(text));
  const publish = steps[at('publish-frame-release.py')];
  assert.ok(publish, 'has the publish step');
  assert.match(publish, /\n {8}if: steps\.mode\.outputs\.release == 'true'/);
  assert.match(publish, /app\/build\/outputs\/apk\/release\/app-release\.apk/);
  assert.ok(at('apksigner') >= 0 && at('apksigner') < at('publish-frame-release.py'), 'checks the signature first');
});
