import { Stack } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useEffect } from 'react';
import { AppState, Platform, View } from 'react-native';

import { BelowBanner, UpdateBanner, useStoreUpdate } from '../components/UpdateBanner';
import { Body, Screen, Title } from '../components/ui';
import { syncCalendars } from '../lib/calendar';
import { API_BASE } from '../lib/config';
import { useOtaUpdates } from '../lib/otaUpdates';
import { cleanShareOutbox } from '../lib/outbox';
import { loadSession, useSession } from '../lib/session';
import { processQueue } from '../lib/uploads';

/** Work that runs whenever the app comes to the front. All of it is best effort. */
function onForeground() {
  void processQueue();
  syncCalendars().catch(() => {});
  if (Platform.OS === 'ios') cleanShareOutbox();
}

export default function RootLayout() {
  const session = useSession();
  const paired = session.status === 'paired';
  const update = useStoreUpdate();
  // Before pairing too: an update can fix pairing itself
  useOtaUpdates();

  useEffect(() => {
    void loadSession();
  }, []);

  useEffect(() => {
    if (!paired) return;
    onForeground();
    const sub = AppState.addEventListener('change', (s) => s === 'active' && onForeground());
    return () => sub.remove();
  }, [paired]);

  if (!API_BASE) {
    return (
      <Screen>
        <Title>This build has no server</Title>
        <Body muted>Set EXPO_PUBLIC_ATHENA_API when building the app (see companion/README.md).</Body>
      </Screen>
    );
  }
  if (session.status === 'loading') return <View style={{ flex: 1 }} />;

  return (
    <View style={{ flex: 1 }}>
      <StatusBar style="auto" />
      {update.available && <UpdateBanner busy={update.busy} onUpdate={update.start} />}
      <BelowBanner banner={update.available}>
      <Stack>
        <Stack.Protected guard={paired}>
          <Stack.Screen name="(tabs)" options={{ headerShown: false }} />
          <Stack.Screen name="share" options={{ title: 'Send to frame', presentation: 'modal' }} />
        </Stack.Protected>
        <Stack.Protected guard={!paired}>
          <Stack.Screen name="pair" options={{ headerShown: false }} />
        </Stack.Protected>
      </Stack>
      </BelowBanner>
    </View>
  );
}
