// expo-sharing turns an Android share (ACTION_SEND / SEND_MULTIPLE) into athena://expo-sharing; send it to the
// share screen. Everything else (athena://pair?c=…) goes through as is.
export function redirectSystemPath({ path }: { path: string; initial: boolean }): string {
  try {
    return path.includes('expo-sharing') ? '/share' : path;
  } catch {
    return '/';
  }
}
