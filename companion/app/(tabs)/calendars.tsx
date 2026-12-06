import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';
import { Linking, Switch, View } from 'react-native';

import { Body, Button, Card, ErrorText, Screen, Segmented, Title, useColours } from '../../components/ui';
import { describeError } from '../../lib/api';
import {
  deviceCalendars,
  getSelection,
  hasPermission,
  lastSync,
  requestPermission,
  saveSelection,
  stopSharing,
  syncCalendars,
} from '../../lib/calendar';
import { MAX_CALENDARS, type CalendarMode, type DeviceCalendar, type Selection } from '../../lib/snapshot';

type Cal = DeviceCalendar & { source: string };

export default function Calendars() {
  const c = useColours();
  const [permission, setPermission] = useState<boolean | null>(null);
  const [calendars, setCalendars] = useState<Cal[]>([]);
  const [selection, setSelection] = useState<Selection>({});
  const [last, setLast] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    const granted = await hasPermission();
    setPermission(granted);
    setSelection(await getSelection());
    setLast((await lastSync())?.at ?? null);
    if (granted) setCalendars(await deviceCalendars());
  }, []);

  useFocusEffect(
    useCallback(() => {
      void load();
    }, [load]),
  );

  async function allow() {
    const { granted, canAskAgain } = await requestPermission();
    if (!granted) {
      // Refused for good (or "don't ask again"): only Settings can change it now
      if (!canAskAgain) await Linking.openSettings();
      return;
    }
    await load();
  }

  async function change(next: Selection) {
    setSelection(next);
    setError('');
    await saveSelection(next);
    await sync(true);
  }

  async function sync(force: boolean) {
    setBusy(true);
    setError('');
    try {
      await syncCalendars(force);
      setLast((await lastSync())?.at ?? null);
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
  }

  async function stop() {
    setBusy(true);
    try {
      await stopSharing();
      setSelection({});
      setLast(null);
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
  }

  const chosen = Object.keys(selection).length;
  const groups = new Map<string, Cal[]>();
  for (const cal of calendars) groups.set(cal.source, [...(groups.get(cal.source) ?? []), cal]);

  return (
    <Screen>
      <Card>
        <Title>Share your calendars</Title>
        <Body muted>
          The frame shows the next few days for everyone who shares. "Busy only" sends just the times. "Titles" also sends event names.
          Locations, notes and guests are never sent.
        </Body>
        {last ? <Body muted>Last sent {new Date(last).toLocaleString()}.</Body> : null}
        <ErrorText>{error}</ErrorText>
        {chosen ? <Button title="Send now" kind="plain" onPress={() => void sync(true)} busy={busy} /> : null}
      </Card>

      {permission === false ? (
        <Card>
          <Body>athena needs to read your calendars to share them. It only sends the ones you pick below.</Body>
          <Button title="Allow calendar access" onPress={allow} />
        </Card>
      ) : null}

      {[...groups.entries()].map(([source, cals]) => (
        <Card key={source}>
          <Body muted>{source || 'Calendars'}</Body>
          {cals.map((cal) => {
            const mode = selection[cal.id];
            return (
              <View key={cal.id} style={{ gap: 8 }}>
                <View style={{ flexDirection: 'row', alignItems: 'center', gap: 10 }}>
                  <View style={{ width: 12, height: 12, borderRadius: 6, backgroundColor: cal.color ?? c.muted }} />
                  <Body style={{ flex: 1 }}>{cal.title}</Body>
                  <Switch
                    accessibilityLabel={`Share ${cal.title}`}
                    value={!!mode}
                    disabled={!mode && chosen >= MAX_CALENDARS}
                    onValueChange={(on) => {
                      const next = { ...selection };
                      if (on) next[cal.id] = 'busy';
                      else delete next[cal.id];
                      void change(next);
                    }}
                  />
                </View>
                {mode ? (
                  <Segmented<CalendarMode>
                    value={mode}
                    options={[
                      { value: 'busy', label: 'Busy only' },
                      { value: 'titles', label: 'Titles' },
                    ]}
                    onChange={(m) => void change({ ...selection, [cal.id]: m })}
                  />
                ) : null}
              </View>
            );
          })}
        </Card>
      ))}

      {chosen ? (
        <Card>
          <Body muted>Stop sharing removes your calendars from the frame straight away.</Body>
          <Button title="Stop sharing" kind="danger" onPress={stop} busy={busy} />
        </Card>
      ) : null}
    </Screen>
  );
}
