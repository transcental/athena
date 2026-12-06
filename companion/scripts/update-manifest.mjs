// The pure half of publish-update.mjs: asset entries, the Expo Updates v1 manifest and its signature. No I/O, so
// the tests (tests/publish-update.test.ts) can call it directly.
import { createHash, sign } from 'node:crypto';

// By file extension, as metro reports it (no dot). Anything else is served as application/octet-stream.
const CONTENT_TYPES = {
  bmp: 'image/bmp',
  gif: 'image/gif',
  jpeg: 'image/jpeg',
  jpg: 'image/jpeg',
  png: 'image/png',
  svg: 'image/svg+xml',
  webp: 'image/webp',
  otf: 'font/otf',
  ttf: 'font/ttf',
  woff: 'font/woff',
  woff2: 'font/woff2',
  json: 'application/json',
  js: 'application/javascript',
  html: 'text/html',
  txt: 'text/plain',
  mp3: 'audio/mpeg',
  wav: 'audio/wav',
  mp4: 'video/mp4',
};

export function contentType(ext) {
  return CONTENT_TYPES[String(ext).toLowerCase()] ?? 'application/octet-stream';
}

/**
 * One manifest entry for a file. `hash` (base64url SHA-256, no padding) is what the app checks the download
 * against; `key` (hex SHA-256) names the file on the hub, so the same file is stored and downloaded once.
 */
export function assetEntry(bytes, { hub, contentType, fileExtension }) {
  const digest = createHash('sha256').update(bytes).digest();
  const key = digest.toString('hex');
  return {
    hash: digest.toString('base64url'),
    key,
    contentType,
    fileExtension,
    url: `${hub}/v1/updates/assets/${key}`,
  };
}

/**
 * The manifest as the exact string that gets signed and served. `expoClient` is the public app config
 * (`expo config --type public`): the app reads Constants.expoConfig, hub URL included, from there when it runs an
 * update, so leaving it out would give an update with no server.
 */
export function buildManifest({ id, createdAt, runtimeVersion, launchAsset, assets, expoClient }) {
  const seen = new Set([launchAsset.key]);
  const unique = assets.filter((a) => !seen.has(a.key) && seen.add(a.key));
  return JSON.stringify({
    id,
    createdAt,
    runtimeVersion,
    launchAsset,
    assets: unique,
    metadata: {},
    extra: { expoClient },
  });
}

/** The `expo-signature` header value: RSA PKCS#1 v1.5 with SHA-256 over the manifest's bytes. */
export function signatureHeader(manifest, privateKey) {
  const sig = sign('sha256', Buffer.from(manifest, 'utf8'), privateKey).toString('base64');
  return `sig="${sig}", keyid="main", alg="rsa-v1_5-sha256"`;
}
