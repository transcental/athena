// Release builds without R8. Expo's template turns on android.enableMinifyInReleaseBuilds, and its keep rules
// missed the constructor WorkManager's Room database is created through by reflection, so the first Play build
// crashed at startup (NoSuchMethodException: androidx.work.impl.WorkDatabase_Impl.<init>). This app leans on many
// reflection-loaded native modules, and such crashes only show up in release builds, so a few MB of size is the
// better trade than chasing keep rules.
const { withGradleProperties } = require('expo/config-plugins');

const OFF = {
  'android.enableMinifyInReleaseBuilds': 'false',
  'android.enableShrinkResourcesInReleaseBuilds': 'false',
};

module.exports = function withNoMinify(config) {
  return withGradleProperties(config, (config) => {
    const props = config.modResults.filter((p) => !(p.type === 'property' && p.key in OFF));
    for (const [key, value] of Object.entries(OFF)) props.push({ type: 'property', key, value });
    config.modResults = props;
    return config;
  });
};
