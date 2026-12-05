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
import { CODE_LENGTH, codeFromScan, isValidCode, normaliseCode } from '../lib/pairing';
import { savePairing, useSession } from '../lib/session';

function deviceName(): string {
  return (Device.deviceName || Device.modelName || (Platform.OS === 'ios' ? 'iPhone' : 'Android phone')).slice(0, 60);
}

export default function Pair() {
  const c = useColours();
  const params = useLocalSearchParams<{ c?: string }>();
  const [code, setCode] = useState(() => (params.c ? normaliseCode(params.c).slice(0, CODE_LENGTH) : ''));
  const [name, setName] = useState('');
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
    try {
      const res = await api.pair({
        code,
        personName: name.trim(),
        deviceName: deviceName(),
        platform: Platform.OS === 'ios' ? 'ios' : 'android',
        appVersion: (Application.nativeApplicationVersion ?? '').slice(0, 20),
      });
      await savePairing(res.token, { clientId: res.clientId, person: res.person, deviceName: deviceName() });
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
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
      </Screen>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  overlay: { position: 'absolute', left: 0, right: 0, bottom: 0, padding: 24, gap: 12, backgroundColor: 'rgba(0,0,0,0.6)' },
  hint: { color: '#fff', textAlign: 'center' },
});
