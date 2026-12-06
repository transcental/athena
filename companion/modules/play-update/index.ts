import { Platform } from 'react-native';
import { requireOptionalNativeModule } from 'expo';

export type PlayUpdateInfo = {
  availability: 'available' | 'inProgress' | 'none' | 'unknown';
  versionCode: number;
  immediateAllowed: boolean;
};

type PlayUpdateModule = {
  check(): Promise<PlayUpdateInfo>;
  startImmediate(): Promise<boolean>;
};

/** Null on iOS, and in builds without the native module (Expo Go). */
export const PlayUpdate: PlayUpdateModule | null =
  Platform.OS === 'android' ? requireOptionalNativeModule<PlayUpdateModule>('PlayUpdate') : null;
