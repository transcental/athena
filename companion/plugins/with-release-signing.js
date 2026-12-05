// Signs Android release builds with the upload key when CI provides one (see README, "Android secrets").
// Without ATHENA_UPLOAD_KEYSTORE the release build keeps Expo's default debug signing, which is fine for a
// local test build but not for Play.
const { withAppBuildGradle } = require('expo/config-plugins');

const MARKER = 'ATHENA_UPLOAD_KEYSTORE';

const RELEASE_CONFIG = `signingConfigs {
        release {
            if (System.getenv('ATHENA_UPLOAD_KEYSTORE')) {
                storeFile file(System.getenv('ATHENA_UPLOAD_KEYSTORE'))
                storePassword System.getenv('ATHENA_UPLOAD_KEYSTORE_PASSWORD')
                keyAlias System.getenv('ATHENA_UPLOAD_KEY_ALIAS')
                keyPassword System.getenv('ATHENA_UPLOAD_KEY_PASSWORD')
            }
        }`;

module.exports = function withReleaseSigning(config) {
  return withAppBuildGradle(config, (config) => {
    const gradle = config.modResults.contents;
    if (gradle.includes(MARKER)) return config;
    const withConfig = gradle.replace(/signingConfigs\s*\{/, RELEASE_CONFIG);
    // The release build type is the only block that reaches `signingConfig signingConfigs.debug` without a `}`
    const withBuildType = withConfig.replace(
      /(buildTypes\s*\{[\s\S]*?release\s*\{[^}]*?)signingConfig signingConfigs\.debug/,
      "$1signingConfig System.getenv('ATHENA_UPLOAD_KEYSTORE') ? signingConfigs.release : signingConfigs.debug",
    );
    if (withConfig === gradle || withBuildType === withConfig) {
      throw new Error('with-release-signing: app/build.gradle no longer looks as expected; update the plugin');
    }
    config.modResults.contents = withBuildType;
    return config;
  });
};
