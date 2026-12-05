// iOS share extension. It uploads by itself with a background URLSession, so the app is never opened
// (handing off to the host app from an extension isn't supported by Apple). See ShareViewController.swift.
/** @type {import('@bacons/apple-targets/app.plugin').ConfigFunction} */
module.exports = (config) => ({
  type: 'share',
  name: 'ShareExtension',
  displayName: 'athena',
  bundleIdentifier: '.ShareExtension',
  deploymentTarget: '16.4',
  frameworks: ['SwiftUI', 'UniformTypeIdentifiers'],
  entitlements: {
    // Same groups as the app (app.config.ts): the App Group holds the outbox, the keychain group the token
    'com.apple.security.application-groups': config.ios.entitlements['com.apple.security.application-groups'],
    'keychain-access-groups': config.ios.entitlements['keychain-access-groups'],
  },
});
