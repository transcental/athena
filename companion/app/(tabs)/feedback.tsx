import { File } from 'expo-file-system';
import * as ImagePicker from 'expo-image-picker';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';
import { Image, RefreshControl, View } from 'react-native';

import { Body, Button, Card, ErrorText, Field, Screen, Segmented, Title, useColours } from '../../components/ui';
import { api, describeError, type FeedbackItem, type FeedbackStatus } from '../../lib/api';

type Category = FeedbackItem['category'];
const MAX_SHOT_BYTES = 5 * 1024 * 1024;
const STATUS: Record<FeedbackStatus, string> = {
  received: 'Received',
  triaged: 'Looked at',
  building: 'Being built',
  shipped: 'Shipped',
  declined: 'Not planned',
};

export default function Feedback() {
  const c = useColours();
  const [category, setCategory] = useState<Category>('idea');
  const [text, setText] = useState('');
  const [shot, setShot] = useState<{ uri: string; mimeType: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [sent, setSent] = useState(false);
  const [items, setItems] = useState<FeedbackItem[] | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const load = useCallback(async () => {
    try {
      setItems((await api.myFeedback()).items);
    } catch {
      // The list is a nicety; the form still works
    }
  }, []);

  useFocusEffect(
    useCallback(() => {
      void load();
    }, [load]),
  );

  async function pickScreenshot() {
    const result = await ImagePicker.launchImageLibraryAsync({ mediaTypes: ['images'], quality: 0.8, exif: false });
    if (result.canceled || !result.assets[0]) return;
    const asset = result.assets[0];
    if ((new File(asset.uri).size ?? 0) > MAX_SHOT_BYTES) {
      setError('That screenshot is over 5 MB.');
      return;
    }
    setError('');
    setShot({ uri: asset.uri, mimeType: asset.mimeType ?? 'image/jpeg' });
  }

  async function send() {
    setBusy(true);
    setError('');
    try {
      const form = new FormData();
      form.append('text', text.trim());
      form.append('category', category);
      if (shot) {
        // Expo's fetch (the global one since SDK 52) rejects React Native's {uri, name, type} parts, which made
        // every feedback with a screenshot fail as a network error; an expo-file-system File is read as bytes
        form.append('screenshot', new File(shot.uri) as unknown as Blob, 'screenshot');
      }
      await api.sendFeedback(form);
      setText('');
      setShot(null);
      setSent(true);
      void load();
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Screen
      refreshControl={
        <RefreshControl
          refreshing={refreshing}
          onRefresh={async () => {
            setRefreshing(true);
            await load();
            setRefreshing(false);
          }}
        />
      }
    >
      <Card>
        <Title>Send feedback</Title>
        <Segmented<Category>
          value={category}
          options={[
            { value: 'idea', label: 'Idea' },
            { value: 'bug', label: 'Bug' },
            { value: 'other', label: 'Other' },
          ]}
          onChange={setCategory}
        />
        <Field
          label="What's on your mind?"
          value={text}
          onChangeText={(t) => {
            setText(t);
            setSent(false);
          }}
          multiline
          maxLength={4000}
          style={{ minHeight: 120, textAlignVertical: 'top' }}
        />
        {shot ? (
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12 }}>
            <Image source={{ uri: shot.uri }} style={{ width: 60, height: 100, borderRadius: 6, backgroundColor: c.border }} />
            <Button title="Remove screenshot" kind="plain" onPress={() => setShot(null)} />
          </View>
        ) : (
          <Button title="Add a screenshot" kind="plain" onPress={pickScreenshot} />
        )}
        <Body muted>Amber and an AI assistant (Claude, by Anthropic) read feedback. Don't include passwords or private info.</Body>
        <ErrorText>{error}</ErrorText>
        {sent ? <Body>Thanks! You can follow it below.</Body> : null}
        <Button title="Send" onPress={send} busy={busy} disabled={!text.trim()} />
      </Card>

      {items?.length ? (
        <Card>
          <Title>What you've sent</Title>
          {items.map((item) => (
            <View key={item.id} style={{ gap: 4, borderTopWidth: 1, borderTopColor: c.border, paddingTop: 10 }}>
              <Body muted>
                {STATUS[item.status] ?? item.status} · {item.category} · {new Date(item.receivedAt).toLocaleDateString()}
              </Body>
              <Body>{item.text.length > 200 ? `${item.text.slice(0, 200)}…` : item.text}</Body>
              {item.statusNote ? <Body muted>“{item.statusNote}”</Body> : null}
            </View>
          ))}
        </Card>
      ) : null}
    </Screen>
  );
}
