import AsyncStorage from '@react-native-async-storage/async-storage';
import * as BackgroundTask from 'expo-background-task';
import * as Calendar from 'expo-calendar';
import * as TaskManager from 'expo-task-manager';
import { Platform } from 'react-native';

import { api } from './api';
import { getSession, loadSession, onSignOut } from './session';
import { buildSnapshot, snapshotHash, syncWindow, type DeviceCalendar, type Selection } from './snapshot';

const SELECTION = 'athena.calendars.selection';
const LAST = 'athena.calendars.last';
const TASK = 'athena-calendar-sync';
// Re-send an unchanged snapshot this often, as a heartbeat (the frame drops people silent for a week)
const HEARTBEAT_MS = 6 * 3600_000;

export type SyncResult = 'sent' | 'unchanged' | 'stopped' | 'nothing' | 'no_permission' | 'unpaired';

export async function getSelection(): Promise<Selection> {
  const raw = await AsyncStorage.getItem(SELECTION);
  return raw ? (JSON.parse(raw) as Selection) : {};
}

export async function saveSelection(selection: Selection): Promise<void> {
  await AsyncStorage.setItem(SELECTION, JSON.stringify(selection));
  await (Object.keys(selection).length ? registerBackgroundSync() : unregisterBackgroundSync());
}

export async function lastSync(): Promise<{ hash: string; at: number } | null> {
  const raw = await AsyncStorage.getItem(LAST);
  return raw ? (JSON.parse(raw) as { hash: string; at: number }) : null;
}

export async function hasPermission(): Promise<boolean> {
  return (await Calendar.getCalendarPermissions()).granted;
}

/** canAskAgain false means the system won't show its dialog any more; only Settings can change it. */
export async function requestPermission(): Promise<{ granted: boolean; canAskAgain: boolean }> {
  // Full access: iOS 17's write-only access can't read events
  const result = await Calendar.requestCalendarPermissions(false);
  return { granted: result.granted, canAskAgain: result.canAskAgain };
}

export async function deviceCalendars(): Promise<(DeviceCalendar & { source: string })[]> {
  const cals = await Calendar.getCalendars(Calendar.EntityTypes.EVENT);
  return cals.map((c) => ({ id: c.id, title: c.title, color: c.color ?? null, source: c.source?.name ?? '' }));
}

/**
 * Sends the next seven days of the chosen calendars. Skips the PUT when nothing changed and the last one is
 * recent. With nothing chosen any more, removes what the hub has.
 */
export async function syncCalendars(force = false): Promise<SyncResult> {
  if ((await loadSession()).status !== 'paired') return 'unpaired';
  const selection = await getSelection();
  const last = await lastSync();
  if (!Object.keys(selection).length) {
    if (!last) return 'nothing';
    await api.deleteSnapshot();
    await AsyncStorage.removeItem(LAST);
    return 'stopped';
  }
  if (!(await hasPermission())) return 'no_permission';
  const calendars = (await deviceCalendars()).filter((c) => selection[c.id]);
  const window = syncWindow(new Date());
  const events = calendars.length ? await Calendar.listEvents(calendars.map((c) => c.id), window.start, window.end) : [];
  const snapshot = buildSnapshot(
    calendars,
    events.map((e) => ({
      calendarId: e.calendarId,
      title: e.title,
      startDate: e.startDate,
      endDate: e.endDate,
      allDay: e.allDay,
      status: e.status,
    })),
    selection,
    window,
    Platform.OS === 'android',
  );
  const hash = snapshotHash(snapshot);
  if (!force && last && last.hash === hash && Date.now() - last.at < HEARTBEAT_MS) return 'unchanged';
  await api.putSnapshot(snapshot);
  await AsyncStorage.setItem(LAST, JSON.stringify({ hash, at: Date.now() }));
  return 'sent';
}

/** Turns sharing off: forgets the selection and removes the snapshot from the hub. */
export async function stopSharing(): Promise<void> {
  await saveSelection({});
  if (getSession().status === 'paired') await api.deleteSnapshot();
  await AsyncStorage.removeItem(LAST);
}

// Best effort: the OS decides when (often overnight), and may not run it at all
TaskManager.defineTask(TASK, async () => {
  try {
    await syncCalendars();
    return BackgroundTask.BackgroundTaskResult.Success;
  } catch {
    return BackgroundTask.BackgroundTaskResult.Failed;
  }
});

async function registerBackgroundSync() {
  if ((await BackgroundTask.getStatusAsync()) !== BackgroundTask.BackgroundTaskStatus.Available) return;
  if (!(await TaskManager.isTaskRegisteredAsync(TASK))) await BackgroundTask.registerTaskAsync(TASK, { minimumInterval: 6 * 60 });
}

async function unregisterBackgroundSync() {
  if (await TaskManager.isTaskRegisteredAsync(TASK)) await BackgroundTask.unregisterTaskAsync(TASK);
}

onSignOut(async () => {
  await AsyncStorage.multiRemove([SELECTION, LAST]);
  await unregisterBackgroundSync();
});
