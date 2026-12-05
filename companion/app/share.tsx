import { useRouter } from 'expo-router';
import { useIncomingShare } from 'expo-sharing';
import { useState } from 'react';
import { ActivityIndicator, Image, StyleSheet, View } from 'react-native';

import { Body, Button, Card, ProgressBar, Screen, Title, useColours } from '../components/ui';
import { describeError, ApiError } from '../lib/api';
import { enqueue, useQueue } from '../lib/uploads';

// Android share target. iOS shares never come here: the share extension uploads on its own.
export default function Share() {
  const c = useColours();
  const router = useRouter();
  const queue = useQueue();
  const { resolvedSharedPayloads, isResolving, error, clearSharedPayloads } = useIncomingShare();
  const [keys, setKeys] = useState<string[] | null>(null);
  const [busy, setBusy] = useState(false);

  const images = resolvedSharedPayloads.filter((p) => p.contentType === 'image' && p.contentUri);

  async function send() {
    setBusy(true);
    try {
      // enqueue moves the files out of expo-sharing's cache, so clearing afterwards is safe
      setKeys(await enqueue(images.map((p) => ({ uri: p.contentUri as string, mimeType: p.contentMimeType }))));
      clearSharedPayloads();
    } finally {
      setBusy(false);
    }
  }

  function close() {
    if (!keys) clearSharedPayloads();
    router.dismissTo('/');
  }

  if (keys) {
    const mine = queue.items.filter((i) => keys.includes(i.key));
    const total = keys.length;
    const done = total - mine.length;
    const sending = mine.find((i) => i.state === 'sending');
    const stuck = mine.find((i) => i.state !== 'sending' && i.error);
    const fraction = (done + (sending ? queue.progress[sending.key] ?? 0 : 0)) / total;
    return (
      <Screen>
        <Card>
          <Title>{done === total ? 'On the frame' : `Sending ${total === 1 ? '1 photo' : `${total} photos`}…`}</Title>
          <ProgressBar value={fraction} />
          <Body muted>
            {done === total
              ? total === 1
                ? 'Your photo was sent.'
                : `All ${total} photos were sent.`
              : stuck
                ? `${describeError(new ApiError(0, stuck.error ?? 'unknown'))} athena will keep trying.`
                : `${done} of ${total} sent. You can leave: they'll keep sending while athena is open.`}
          </Body>
          <Button title="Done" onPress={close} kind={done === total ? 'primary' : 'plain'} />
        </Card>
      </Screen>
    );
  }

  return (
    <Screen>
      {isResolving ? <ActivityIndicator color={c.accent} /> : null}
      {error ? <Body muted>Couldn't read what was shared.</Body> : null}
      {!isResolving && !images.length ? (
        <Card>
          <Title>Nothing to send</Title>
          <Body muted>Share photos to athena from your gallery or camera app.</Body>
          <Button title="Close" kind="plain" onPress={close} />
        </Card>
      ) : null}
      {images.length ? (
        <Card>
          <Title>{images.length === 1 ? 'Send this photo to the frame?' : `Send these ${images.length} photos to the frame?`}</Title>
          <View style={styles.grid}>
            {images.map((p) => (
              <Image key={p.contentUri} source={{ uri: p.contentUri as string }} style={[styles.thumb, { backgroundColor: c.border }]} />
            ))}
          </View>
          <Button title="Send to frame" onPress={send} busy={busy} />
          <Button title="Cancel" kind="plain" onPress={close} />
        </Card>
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  grid: { flexDirection: 'row', flexWrap: 'wrap', gap: 6 },
  thumb: { width: '23%', aspectRatio: 1, borderRadius: 6 },
});
