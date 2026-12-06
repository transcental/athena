import type { ConfigContext, ExpoConfig } from 'expo/config';

import pkg from './package.json';

// Everything here is public. The hub URL and Apple team come from the build environment, never the repo.
const API = (process.env.EXPO_PUBLIC_ATHENA_API ?? '').trim().replace(/\/+$/, '');
const TEAM_ID = process.env.APPLE_TEAM_ID || undefined;
const BUILD = Number(process.env.ATHENA_BUILD_NUMBER ?? '1');

// Placeholders: register the App Group and keychain group in the Apple developer account before building
// for a device (see README). The share extension derives the App Group as `group.<app bundle id>`,
// so change both together.
const BUNDLE_ID = process.env.ATHENA_BUNDLE_ID ?? 'dev.transcental.athena';
const APP_GROUP = `group.${BUNDLE_ID}`;
const KEYCHAIN_GROUP = `${BUNDLE_ID}.shared`;

function apiHost(url: string): string | null {
  if (!url) return null;
  try {
    return new URL(url).host;
  } catch {
    throw new Error('EXPO_PUBLIC_ATHENA_API is not a URL');
  }
}

export default ({ config }: ConfigContext): ExpoConfig => ({
  ...config,
  name: 'athena',
  slug: 'athena-companion',
  scheme: 'athena',
  platforms: ['ios', 'android'],
  version: pkg.version,
  orientation: 'portrait',
  icon: './assets/icon.png',
  userInterfaceStyle: 'automatic',
  ios: {
    bundleIdentifier: BUNDLE_ID,
    buildNumber: String(BUILD),
    appleTeamId: TEAM_ID,
    supportsTablet: false,
    entitlements: {
      'com.apple.security.application-groups': [APP_GROUP],
      // First (and only) entry, so it is also the default group for new keychain items
      'keychain-access-groups': [`$(AppIdentifierPrefix)${KEYCHAIN_GROUP}`],
    },
    infoPlist: { ITSAppUsesNonExemptEncryption: false },
  },
  android: {
    package: BUNDLE_ID,
    versionCode: BUILD,
    // A restored backup would carry a token whose Keystore key didn't come along
    allowBackup: false,
    adaptiveIcon: {
      backgroundColor: '#E6F4FE',
      foregroundImage: './assets/android-icon-foreground.png',
      backgroundImage: './assets/android-icon-background.png',
      monochromeImage: './assets/android-icon-monochrome.png',
    },
    // WRITE_CALENDAR stays: expo-calendar asks for read and write together and checks both on every call, so
    // blocking it made Android deny the request without a dialog (the app never writes events)
    blockedPermissions: ['android.permission.RECORD_AUDIO'],
    predictiveBackGestureEnabled: false,
  },
  plugins: [
    'expo-router',
    [
      'expo-sharing',
      {
        // iOS shares go through the native extension in targets/share instead
        ios: { enabled: false },
        android: { enabled: true, singleShareMimeTypes: ['image/*'], multipleShareMimeTypes: ['image/*'] },
      },
    ],
    [
      'expo-camera',
      {
        cameraPermission: 'athena uses the camera to scan the pairing code shown on the frame.',
        microphonePermission: false,
        recordAudioAndroid: false,
      },
    ],
    [
      'expo-image-picker',
      {
        photosPermission: 'athena opens your photos so you can choose which ones to send to the frame.',
        // No `cameraPermission: false` here: on Android it would block the CAMERA permission expo-camera needs
        microphonePermission: false,
      },
    ],
    [
      'expo-calendar',
      {
        calendarPermission: 'athena reads the calendars you choose so the frame can show them.',
        remindersPermission: false,
      },
    ],
    ['expo-secure-store', { faceIDPermission: false, configureAndroidBackup: false }],
    'expo-background-task',
    '@bacons/apple-targets',
    './plugins/with-release-signing',
    './plugins/with-no-minify',
  ],
  experiments: { typedRoutes: false },
  extra: {
    apiBase: API,
    apiHost: apiHost(API),
    appGroup: APP_GROUP,
    // With the team prefix the group can be named explicitly; without it the entitlement's default applies
    keychainGroup: TEAM_ID ? `${TEAM_ID}.${KEYCHAIN_GROUP}` : null,
  },
});
