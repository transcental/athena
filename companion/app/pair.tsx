import * as Application from 'expo-application';
import { CameraView, useCameraPermissions, type BarcodeScanningResult } from 'expo-camera';
import * as Device from 'expo-device';
import { useLocalSearchParams } from 'expo-router';
import { useRef, useState } from 'react';
import { Platform, StyleSheet, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { Body, Button, Card, ErrorText, Field, Screen, Title, useColours } from '../components/ui';
import { api, describeError } from '../lib/api';
import { API_HOST } from '../lib/config';
import { LINK_MESSAGES } from '../lib/linking';
import { CODE_LENGTH, codeFromScan, isValidCode, normaliseCode } from '../lib/pairing';
import { savePairing, useSession } from '../lib/session';

function deviceName(): string {
  return (Device.deviceName || Device.modelName || (Platform.OS === 'ios' ? 'iPhone' : 'Android phone')).slice(0, 60);
}

function deviceInfo() {
  return {
    deviceName: deviceName(),
    platform: Platform.OS === 'ios' ? ('ios' as const) : ('android' as const),
    appVersion: (Application.nativeApplicationVersion ?? '').slice(0, 20),
  };
}

export default function Pair() {
  const c = useColours();
  const params = useLocalSearchParams<{ c?: string }>();
  const [code, setCode] = useState(() => (params.c ? normaliseCode(params.c).slice(0, CODE_LENGTH) : ''));
  const [name, setName] = useState('');
  // 'link': a code from the person's other device (POST /v1/link), so no name: the person already has one
  const [mode, setMode] = useState<'pair' | 'link'>('pair');
  const [scanning, setScanning] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [permission, requestPermission] = useCameraPermissions();
  const handled = useRef(false);
  const session = useSession();
  const revoked = session.status === 'unpaired' && session.reason === 'revoked';

  async function startScan() {
    setError('');
    const granted = permission?.granted || (await requestPermission()).granted;
    if (!granted) {
      setError('Camera access is off. Type the code from the frame instead, or allow the camera in Settings.');
      return;
    }
    handled.current = false;
    setScanning(true);
  }

  function onScan({ data }: BarcodeScanningResult) {
    if (handled.current) return;
    const found = codeFromScan(data, API_HOST);
    if (!found) {
      setError("That QR code isn't from this frame.");
      return;
    }
    handled.current = true;
    setCode(found);
    setScanning(false);
    setError('');
  }

  async function pair() {
    setBusy(true);
    setError('');
    const info = deviceInfo();
    try {
      const res = mode === 'link' ? await api.link({ code, ...info }) : await api.pair({ code, personName: name.trim(), ...info });
      await savePairing(res.token, { clientId: res.clientId, person: res.person, deviceName: info.deviceName, isAdmin: res.isAdmin });
    } catch (e) {
      setError(describeError(e, mode === 'link' ? LINK_MESSAGES : undefined));
    } finally {
      setBusy(false);
    }
  }

  function switchMode(next: 'pair' | 'link') {
    setMode(next);
    setError('');
  }

  if (scanning) {
    return (
      <View style={{ flex: 1, backgroundColor: '#000' }}>
        <CameraView style={StyleSheet.absoluteFill} facing="back" barcodeScannerSettings={{ barcodeTypes: ['qr'] }} onBarcodeScanned={onScan} />
        <SafeAreaView style={styles.overlay}>
          <Body style={styles.hint}>Point the camera at the QR code on the frame.</Body>
          <ErrorText>{error}</ErrorText>
          <Button title="Type the code instead" kind="plain" onPress={() => setScanning(false)} />
        </SafeAreaView>
      </View>
    );
  }

  if (mode === 'link') {
    return (
      <SafeAreaView style={{ flex: 1, backgroundColor: c.bg }}>
        <Screen>
          <Title>Link to your other device</Title>
          <Body muted>
            On a phone that's already paired, open athena and go to Settings → Link another device. On the website, it's under the You
            tab. It shows an 8-character code for 10 minutes.
          </Body>
          <Card>
            <Field
              label="Link code"
              value={code}
              onChangeText={(t) => setCode(normaliseCode(t).slice(0, CODE_LENGTH))}
              autoCapitalize="characters"
              autoCorrect={false}
              placeholder="K7Q4MXRA"
              maxLength={CODE_LENGTH + 4}
              style={{ letterSpacing: 4, fontSize: 20 }}
            />
            <ErrorText>{error}</ErrorText>
            <Button title="Link" onPress={pair} busy={busy} disabled={!isValidCode(code)} />
          </Card>
          <Button title="Pair with the frame instead" kind="plain" onPress={() => switchMode('pair')} disabled={busy} />
        </Screen>
      </SafeAreaView>
    );
  }

  return (
    <SafeAreaView style={{ flex: 1, backgroundColor: c.bg }}>
      <Screen>
        <Title>Pair with the frame</Title>
        <Body muted>Tap the frame's screen and open the pairing page. It shows a QR code and an 8-character code for 10 minutes.</Body>
        {revoked ? <Body muted>This phone was unpaired. Pair again to keep sending photos.</Body> : null}
        <Card>
          <Button title="Scan the QR code" onPress={startScan} />
          <Field
            label="Or type the code"
            value={code}
            onChangeText={(t) => setCode(normaliseCode(t).slice(0, CODE_LENGTH))}
            autoCapitalize="characters"
            autoCorrect={false}
            placeholder="K7Q4MXRA"
            maxLength={CODE_LENGTH + 4}
            style={{ letterSpacing: 4, fontSize: 20 }}
          />
          <Field
            label="Your name"
            value={name}
            onChangeText={setName}
            placeholder="Shown on the frame next to your photos"
            maxLength={40}
            autoComplete="name"
            textContentType="givenName"
          />
          <ErrorText>{error}</ErrorText>
          <Button title="Pair" onPress={pair} busy={busy} disabled={!isValidCode(code) || !name.trim()} />
        </Card>
        <Button title="I have a link code from my other device" kind="plain" onPress={() => switchMode('link')} disabled={busy} />
      </Screen>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  overlay: { position: 'absolute', left: 0, right: 0, bottom: 0, padding: 24, gap: 12, backgroundColor: 'rgba(0,0,0,0.6)' },
  hint: { color: '#fff', textAlign: 'center' },
});
