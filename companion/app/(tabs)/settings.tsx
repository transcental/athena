import * as Application from 'expo-application';
import { useFocusEffect } from 'expo-router';
import { useCallback, useEffect, useState } from 'react';
import { Alert, Text } from 'react-native';

import { Body, Button, Card, ErrorText, Field, Screen, Title, useColours } from '../../components/ui';
import { ApiError, api, describeError } from '../../lib/api';
import { API_HOST } from '../../lib/config';
import { IMMICH_KEY_SCOPES, immichKeyIntro, immichKeyNote, showImmichKey, unpairMessage } from '../../lib/immichKey';
import {
  LINK_CODE_HELP,
  LINK_MESSAGES,
  displayCode,
  formatCountdown,
  joinConfirmMessage,
  joinWentThrough,
  joinedLateMessage,
  joinedMessage,
  linkCodeExpiry,
  meAfterJoin,
  secondsLeft,
} from '../../lib/linking';
import { RUNNING_UPDATE } from '../../lib/otaUpdates';
import { CODE_LENGTH, isValidCode, normaliseCode } from '../../lib/pairing';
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
    Alert.alert('Unpair this phone?', unpairMessage(me?.immichKey), [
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

      <LinkDevices
        me={me}
        onJoined={(fresh) => {
          setName(fresh.person?.name ?? '');
          setSaved(false);
        }}
      />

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
  const intro = immichKeyIntro(me.immichKey);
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
      {intro ? <Body muted>{intro}</Body> : null}
      {available ? <Body muted>{IMMICH_KEY_SCOPES}</Body> : null}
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

/** One person on several devices: show a code for another device to use, or use one from another device. */
function LinkDevices({ me, onJoined }: { me: Me | null; onJoined: (me: Me) => void }) {
  const c = useColours();
  const [shown, setShown] = useState<{ code: string; expiresAt: number } | null>(null);
  const [left, setLeft] = useState(0);
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState<'code' | 'join' | null>(null);
  const [error, setError] = useState('');
  const [note, setNote] = useState('');

  // Tick the countdown while a code is on screen
  useEffect(() => {
    if (!shown) return;
    const tick = () => setLeft(secondsLeft(shown.expiresAt, Date.now()));
    tick();
    const timer = setInterval(tick, 1000);
    return () => clearInterval(timer);
  }, [shown]);

  async function showCode() {
    setBusy('code');
    setError('');
    setNote('');
    try {
      const res = await api.linkCode();
      const expiresAt = linkCodeExpiry(Date.now(), res.expiresInS);
      // Set together so the first render doesn't show the code as already run out
      setShown({ code: res.code, expiresAt });
      setLeft(secondsLeft(expiresAt, Date.now()));
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(null);
    }
  }

  async function join() {
    setBusy('join');
    setError('');
    setNote('');
    try {
      const res = await api.join(code);
      // The person, admin rights and Immich key can all change, so read them back; the join response covers the person
      const fresh = await api.me().catch(() => meAfterJoin(me, res));
      await updateMe(fresh);
      onJoined(fresh);
      setCode('');
      setShown(null);
      setNote(joinedMessage(res));
    } catch (e) {
      // The join may have gone through with its answer lost on the way back: if this phone's person changed, it did
      if (e instanceof ApiError && e.status === 0) {
        const after = await api.me().catch(() => null);
        if (after && joinWentThrough(me, after)) {
          await updateMe(after);
          onJoined(after);
          setCode('');
          setShown(null);
          setNote(joinedLateMessage(after));
          return;
        }
      }
      setError(describeError(e, LINK_MESSAGES));
    } finally {
      setBusy(null);
    }
  }

  function confirmJoin() {
    Alert.alert('Join your other device?', joinConfirmMessage(me?.immichKey), [
      { text: 'Cancel', style: 'cancel' },
      { text: 'Join', onPress: () => void join() },
    ]);
  }

  const liveCode = shown && left > 0 ? shown.code : null;

  return (
    <Card>
      <Title>Your other devices</Title>
      <Body muted>Use athena on another phone or a browser as the same person, so your photos, calendars and feedback stay together.</Body>
      {liveCode ? (
        <>
          <Text
            selectable
            accessibilityLabel={`Link code ${liveCode.split('').join(' ')}`}
            style={{ color: c.text, fontSize: 34, fontWeight: '700', letterSpacing: 4, textAlign: 'center', fontVariant: ['tabular-nums'] }}
          >
            {displayCode(liveCode)}
          </Text>
          <Body muted style={{ textAlign: 'center' }}>
            Works once, for {formatCountdown(left)}
          </Body>
          <Body muted>{LINK_CODE_HELP}</Body>
        </>
      ) : shown ? (
        <Body muted>That code ran out. Get a new one when your other device is ready.</Body>
      ) : null}
      <Button
        title={shown ? 'Get a new code' : 'Link another device'}
        kind={liveCode ? 'plain' : 'primary'}
        onPress={showCode}
        busy={busy === 'code'}
        disabled={busy === 'join'}
      />
      <Field
        label="Join my other device"
        value={code}
        onChangeText={(t) => {
          setCode(normaliseCode(t).slice(0, CODE_LENGTH));
          setError('');
          setNote('');
        }}
        autoCapitalize="characters"
        autoCorrect={false}
        placeholder="Code from your other device"
        maxLength={CODE_LENGTH + 4}
      />
      <ErrorText>{error}</ErrorText>
      {note ? <Body muted>{note}</Body> : null}
      <Button title="Join" onPress={confirmJoin} busy={busy === 'join'} disabled={!isValidCode(code) || busy === 'code'} />
    </Card>
  );
}
