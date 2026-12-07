import * as Application from 'expo-application';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';
import { Alert } from 'react-native';

import { Body, Button, Card, ErrorText, Field, Screen, Title } from '../../components/ui';
import { ApiError, api, describeError } from '../../lib/api';
import { API_HOST } from '../../lib/config';
import { immichKeyNote, showImmichKey } from '../../lib/immichKey';
import { RUNNING_UPDATE } from '../../lib/otaUpdates';
import { signOut, updateMe, useSession, type Me } from '../../lib/session';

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

      {me && showImmichKey(me.immichKey) ? <ImmichKey me={me} /> : null}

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

/** Your own Immich API key, so photos you send land in your Immich account. The hub never sends the key back. */
function ImmichKey({ me }: { me: Me }) {
  const isSet = me.immichKey?.set ?? false;
  const available = me.immichKey?.available ?? false;
  const status = immichKeyNote(me.immichKey);
  const [key, setKey] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [note, setNote] = useState('');

  async function save() {
    setBusy(true);
    setError('');
    setNote('');
    try {
      const { immichKey } = await api.setImmichKey(key.trim());
      await updateMe({ ...me, immichKey });
      setKey('');
      setNote('Saved. Photos you send now go to your Immich account.');
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
  }

  function confirmRemove() {
    Alert.alert('Remove your Immich key?', "Photos you send are then saved with the household's Immich account.", [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Remove',
        style: 'destructive',
        onPress: async () => {
          setError('');
          setNote('');
          try {
            await api.removeImmichKey();
            await updateMe({ ...me, immichKey: { available, set: false, status: 'ok' } });
            setNote('Key removed.');
          } catch (e) {
            setError(describeError(e));
          }
        },
      },
    ]);
  }

  return (
    <Card>
      <Title>Immich</Title>
      <Body muted>
        Add your own Immich API key and the photos you send go to your Immich account, and still to the household album. The
        household album has to be shared with your Immich account first.
      </Body>
      {status.problem ? <ErrorText>{status.text}</ErrorText> : <Body>{status.text}</Body>}
      {available ? (
        <Field
          label={isSet ? 'Replace your Immich API key' : 'Your Immich API key'}
          value={key}
          onChangeText={(t) => {
            setKey(t);
            setNote('');
          }}
          secureTextEntry
          autoCapitalize="none"
          autoCorrect={false}
          autoComplete="off"
          textContentType="none"
          maxLength={200}
        />
      ) : null}
      <ErrorText>{error}</ErrorText>
      {note ? <Body muted>{note}</Body> : null}
      {available ? <Button title="Save key" onPress={save} busy={busy} disabled={!key.trim()} /> : null}
      {isSet ? <Button title="Remove key" kind="danger" onPress={confirmRemove} disabled={busy} /> : null}
    </Card>
  );
}
