import * as ImagePicker from 'expo-image-picker';
import { useFocusEffect, usePathname, useRouter } from 'expo-router';
import * as Sharing from 'expo-sharing';
import { useCallback, useEffect, useState } from 'react';
import { Alert, Image, Platform, Pressable, RefreshControl, StyleSheet, View } from 'react-native';

import { Body, Button, Card, ErrorText, ProgressBar, Screen, Title, useColours } from '../../components/ui';
import { api, authHeader, describeError, ApiError, type MyPhoto } from '../../lib/api';
import { API_BASE } from '../../lib/config';
import { useSession } from '../../lib/session';
import { enqueue, queueUri, remove, retryAll, useQueue, type QueueItem } from '../../lib/uploads';

const IMMICH: Record<MyPhoto['immich'], string> = { pending: 'Saving to the album', uploaded: 'In the album', failed: "Couldn't save to the album" };

export default function Photos() {
  const c = useColours();
  const router = useRouter();
  const pathname = usePathname();
  const session = useSession();
  const queue = useQueue();
  const [photos, setPhotos] = useState<MyPhoto[] | null>(null);
  const [loadError, setLoadError] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const [picking, setPicking] = useState(false);
  const name = session.status === 'paired' ? session.me?.person?.name : undefined;

  const refresh = useCallback(async () => {
    try {
      setPhotos((await api.myPhotos(50)).items);
      setLoadError('');
    } catch (e) {
      setLoadError(describeError(e));
    }
  }, []);

  useFocusEffect(
    useCallback(() => {
      void refresh();
    }, [refresh]),
  );

  // A finished upload shows up in the list straight away
  useEffect(() => {
    if (queue.sent > 0) void refresh();
  }, [queue.sent, refresh]);

  // Photos shared before pairing are still waiting in expo-sharing (unless the share screen is already open)
  useEffect(() => {
    if (Platform.OS !== 'android' || pathname === '/share') return;
    if (Sharing.getSharedPayloads().some((p) => p.shareType === 'image')) router.push('/share');
    // Only on first mount: afterwards shares arrive through +native-intent
  }, []);

  async function pick() {
    setPicking(true);
    try {
      const result = await ImagePicker.launchImageLibraryAsync({
        mediaTypes: ['images'],
        allowsMultipleSelection: true,
        selectionLimit: 20,
        quality: 1,
        exif: false,
        // Keep HEIC as HEIC: the hub converts, and Immich gets the original
        preferredAssetRepresentationMode: ImagePicker.UIImagePickerPreferredAssetRepresentationMode.Current,
      });
      if (!result.canceled && result.assets.length) await enqueue(result.assets.map((a) => ({ uri: a.uri, mimeType: a.mimeType })));
    } catch {
      Alert.alert("Couldn't open your photos");
    } finally {
      setPicking(false);
    }
  }

  function confirmHide(photo: MyPhoto) {
    Alert.alert('Hide from the frame?', 'It stops showing on the frame. It stays in the album.', [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Hide',
        style: 'destructive',
        onPress: async () => {
          try {
            await api.hidePhoto(photo.id);
            setPhotos((list) => list?.map((p) => (p.id === photo.id ? { ...p, hidden: true } : p)) ?? null);
          } catch (e) {
            Alert.alert(describeError(e));
          }
        },
      },
    ]);
  }

  const waiting = queue.items.filter((i) => i.state !== 'sending' && (i.error || i.state === 'failed'));

  return (
    <Screen
      refreshControl={
        <RefreshControl
          refreshing={refreshing}
          onRefresh={async () => {
            setRefreshing(true);
            await Promise.all([refresh(), retryAll()]);
            setRefreshing(false);
          }}
        />
      }
    >
      <Card>
        <Title>{name ? `Hi ${name}` : 'Send photos'}</Title>
        <Body muted>Photos appear on the frame within seconds and are saved to the shared album.</Body>
        <Button title="Send photos" onPress={pick} busy={picking} />
        {queue.sent > 0 && !queue.items.length ? <Body muted>{queue.sent === 1 ? '1 photo sent.' : `${queue.sent} photos sent.`}</Body> : null}
      </Card>

      {queue.items.length ? (
        <Card>
          <Title>Sending</Title>
          {queue.items.map((item) => (
            <QueueRow key={item.key} item={item} progress={queue.progress[item.key]} />
          ))}
          {waiting.length ? <Button title="Try again now" kind="plain" onPress={() => void retryAll()} disabled={queue.running} /> : null}
        </Card>
      ) : null}

      <Card>
        <Title>Your recent photos</Title>
        <ErrorText>{loadError}</ErrorText>
        {photos && !photos.length ? <Body muted>Nothing yet. Photos you send from any of your devices show up here.</Body> : null}
        <View style={styles.grid}>
          {photos?.map((p) => (
            <Pressable
              key={p.id}
              onLongPress={() => !p.hidden && confirmHide(p)}
              accessibilityLabel={`Photo from ${new Date(p.receivedAt).toLocaleString()}. ${p.hidden ? 'Hidden.' : IMMICH[p.immich]}`}
              accessibilityHint={p.hidden ? undefined : 'Long-press to hide it from the frame'}
              style={styles.tile}
            >
              <Image source={{ uri: API_BASE + p.thumbUrl, headers: authHeader() }} style={[styles.thumb, { backgroundColor: c.border, opacity: p.hidden ? 0.35 : 1 }]} />
              <Body muted style={styles.caption}>
                {p.hidden ? 'Hidden' : IMMICH[p.immich]}
              </Body>
            </Pressable>
          ))}
        </View>
        {photos?.length ? <Body muted>Long-press a photo to hide it from the frame.</Body> : null}
      </Card>
    </Screen>
  );
}

function QueueRow({ item, progress }: { item: QueueItem; progress?: number }) {
  const status =
    item.state === 'sending'
      ? 'Sending…'
      : item.state === 'failed'
        ? describeError(new ApiError(0, item.error ?? 'unknown'))
        : item.error
          ? `Waiting: ${describeError(new ApiError(0, item.error))}`
          : 'Waiting';
  return (
    <View style={styles.row}>
      <Image source={{ uri: queueUri(item) }} style={styles.small} />
      <View style={{ flex: 1, gap: 6 }}>
        <Body muted>{status}</Body>
        {item.state === 'sending' ? <ProgressBar value={progress ?? 0} /> : null}
      </View>
      {item.state === 'failed' ? <Button title="Remove" kind="plain" onPress={() => void remove(item.key)} /> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  grid: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  tile: { width: '31%', gap: 4 },
  thumb: { width: '100%', aspectRatio: 1, borderRadius: 8 },
  caption: { fontSize: 11, lineHeight: 14 },
  row: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  small: { width: 48, height: 48, borderRadius: 6 },
});
