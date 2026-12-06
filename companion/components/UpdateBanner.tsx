import AsyncStorage from '@react-native-async-storage/async-storage';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { AppState, StyleSheet, View } from 'react-native';
import { SafeAreaInsetsContext, useSafeAreaInsets } from 'react-native-safe-area-context';

import { decide } from '../lib/updatePolicy';
import { PlayUpdate } from '../modules/play-update';
import { Body, Button, useColours } from './ui';

const AUTO_STARTED_KEY = 'athena.playUpdate.autoStarted';

/**
 * Android: asks Play on launch and every time the app comes to the front whether a newer build is available
 * (cheap, answered locally by Play). A new build opens Play's update screen once by itself; an interrupted
 * update is resumed each time, as Play asks. Does nothing on iOS (TestFlight updates the app) and for installs
 * that didn't come from Play.
 */
export function useStoreUpdate() {
  const [available, setAvailable] = useState(false);
  const [busy, setBusy] = useState(false);
  const checking = useRef(false);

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
    if (!PlayUpdate || checking.current) return;
    checking.current = true;
    try {
      const info = await PlayUpdate.check();
      const stored = await AsyncStorage.getItem(AUTO_STARTED_KEY).catch(() => null);
      const decision = decide(info, stored === null ? null : Number(stored));
      setAvailable(decision.showBanner);
      if (decision.autoStart) {
        await AsyncStorage.setItem(AUTO_STARTED_KEY, String(info.versionCode)).catch(() => {});
        await start();
      }
    } catch (e) {
      // Not installed from Play, no Play services, or offline: say nothing (logcat shows why)
      console.log(`play update check unavailable: ${e instanceof Error ? e.message : String(e)}`);
      setAvailable(false);
    } finally {
      checking.current = false;
    }
  }, [start]);

  useEffect(() => {
    if (!PlayUpdate) return;
    void check();
    const sub = AppState.addEventListener('change', (s) => s === 'active' && void check());
    return () => sub.remove();
  }, [check]);

  return { available, busy, start };
}

/** The banner pads itself for the status bar, so what's below it gets no top inset while it shows. */
export function BelowBanner({ banner, children }: { banner: boolean; children: ReactNode }) {
  const insets = useSafeAreaInsets();
  if (!banner) return <>{children}</>;
  return <SafeAreaInsetsContext.Provider value={{ ...insets, top: 0 }}>{children}</SafeAreaInsetsContext.Provider>;
}

export function UpdateBanner({ busy, onUpdate }: { busy: boolean; onUpdate: () => void }) {
  const colours = useColours();
  const insets = useSafeAreaInsets();
  return (
    <View style={[styles.banner, { paddingTop: insets.top + 8, backgroundColor: colours.card, borderColor: colours.border }]}>
      <Body style={styles.text}>A new version of athena is ready.</Body>
      <View style={styles.button}>
        <Button title="Update" onPress={onUpdate} busy={busy} />
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  banner: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 16, paddingBottom: 8, borderBottomWidth: StyleSheet.hairlineWidth },
  text: { flex: 1 },
  button: { minWidth: 110 },
});
