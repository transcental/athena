import AsyncStorage from '@react-native-async-storage/async-storage';
import { useCallback, useEffect, useRef, useState } from 'react';
import { AppState, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { decide, dueForCheck } from '../lib/updatePolicy';
import { PlayUpdate } from '../modules/play-update';
import { Body, Button, useColours } from './ui';

const AUTO_STARTED_KEY = 'athena.playUpdate.autoStarted';

/**
 * Android: when Play has a newer build for this phone, open Play's update screen once by itself and keep a
 * banner with an Update button until it's installed. Renders nothing on iOS (TestFlight updates the app) and
 * for installs that didn't come from Play.
 */
export function UpdateBanner() {
  const [show, setShow] = useState(false);
  const [busy, setBusy] = useState(false);
  const lastCheck = useRef<number | null>(null);
  const colours = useColours();
  const insets = useSafeAreaInsets();

  const start = useCallback(async () => {
    if (!PlayUpdate) return;
    setBusy(true);
    try {
      await PlayUpdate.startImmediate();
    } catch {
      // Play couldn't start; the banner stays so the user can try again
    } finally {
      setBusy(false);
    }
  }, []);

  const check = useCallback(async () => {
    if (!PlayUpdate || !dueForCheck(lastCheck.current, Date.now())) return;
    lastCheck.current = Date.now();
    try {
      const info = await PlayUpdate.check();
      const stored = await AsyncStorage.getItem(AUTO_STARTED_KEY).catch(() => null);
      const decision = decide(info, stored === null ? null : Number(stored));
      setShow(decision.showBanner);
      if (decision.autoStart) {
        await AsyncStorage.setItem(AUTO_STARTED_KEY, String(info.versionCode)).catch(() => {});
        await start();
      }
    } catch (e) {
      // Not installed from Play, no Play services, or offline: say nothing (logcat shows why)
      console.log(`play update check unavailable: ${e instanceof Error ? e.message : String(e)}`);
      setShow(false);
    }
  }, [start]);

  useEffect(() => {
    if (!PlayUpdate) return;
    void check();
    const sub = AppState.addEventListener('change', (s) => s === 'active' && void check());
    return () => sub.remove();
  }, [check]);

  if (!show) return null;
  return (
    <View style={[styles.banner, { paddingTop: insets.top + 8, backgroundColor: colours.card, borderColor: colours.border }]}>
      <Body style={styles.text}>A new version of athena is ready.</Body>
      <View style={styles.button}>
        <Button title="Update" onPress={start} busy={busy} />
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  banner: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 16, paddingBottom: 8, borderBottomWidth: StyleSheet.hairlineWidth },
  text: { flex: 1 },
  button: { minWidth: 110 },
});
