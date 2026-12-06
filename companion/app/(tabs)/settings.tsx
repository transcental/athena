import * as Application from 'expo-application';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';
import { Alert } from 'react-native';

import { Body, Button, Card, ErrorText, Field, Screen, Title } from '../../components/ui';
import { ApiError, api, describeError } from '../../lib/api';
import { API_HOST } from '../../lib/config';
import { RUNNING_UPDATE } from '../../lib/otaUpdates';
import { signOut, updateMe, useSession } from '../../lib/session';

export default function Settings() {
  const session = useSession();
  const me = session.status === 'paired' ? session.me : null;
  const [name, setName] = useState(me?.person?.name ?? '');
  const [device, setDevice] = useState(me?.deviceName ?? '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);

  // Pick up a rename made from another device or the dashboard
  useFocusEffect(
    useCallback(() => {
      api
        .me()
        .then(async (fresh) => {
          await updateMe(fresh);
          setName(fresh.person?.name ?? '');
          setDevice(fresh.deviceName ?? '');
        })
        .catch(() => {});
    }, []),
  );

  async function save() {
    setBusy(true);
    setError('');
    setSaved(false);
    try {
      const fresh = await api.updateMe({ personName: name.trim() || undefined, deviceName: device.trim() || undefined });
      await updateMe(fresh);
      setSaved(true);
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
  }

  function confirmUnpair() {
    Alert.alert('Unpair this phone?', "It stops sending photos and calendars. Photos you've already sent stay on the frame.", [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Unpair',
        style: 'destructive',
        onPress: async () => {
          try {
            await api.unpair();
          } catch (e) {
            // Offline: still forget the token here, but say so; it can be revoked from the dashboard
            if (!(e instanceof ApiError && e.status === 401)) {
              Alert.alert("Couldn't reach the server", 'This phone forgot its pairing. Ask Amber to revoke it in the dashboard.');
            }
          }
          await signOut();
        },
      },
    ]);
  }

  const dirty = name.trim() !== (me?.person?.name ?? '') || device.trim() !== (me?.deviceName ?? '');

  return (
    <Screen>
      <Card>
        <Title>You</Title>
        <Field
          label="Your name"
          value={name}
          onChangeText={(t) => {
            setName(t);
            setSaved(false);
          }}
          maxLength={40}
        />
        <Field
          label="This phone"
          value={device}
          onChangeText={(t) => {
            setDevice(t);
            setSaved(false);
          }}
          maxLength={60}
        />
        <ErrorText>{error}</ErrorText>
        {saved ? <Body muted>Saved.</Body> : null}
        <Button title="Save" onPress={save} busy={busy} disabled={!dirty || !name.trim() || !device.trim()} />
      </Card>

      <Card>
        <Title>Pairing</Title>
        <Body muted>Paired with {API_HOST}.</Body>
        <Button title="Unpair this phone" kind="danger" onPress={confirmUnpair} />
      </Card>

      <Body muted style={{ textAlign: 'center' }}>
        athena {Application.nativeApplicationVersion ?? '?'} ({Application.nativeBuildVersion ?? '?'}) · {RUNNING_UPDATE}
      </Body>
    </Screen>
  );
}
