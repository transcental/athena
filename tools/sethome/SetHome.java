import android.content.ComponentName;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.ResolveInfo;
import android.os.IBinder;

import java.lang.reflect.Method;
import java.util.List;

/**
 * Makes an activity the preferred Home app on Android 6, where `cmd package set-home-activity`
 * doesn't exist yet. Does what Settings > Home does: IPackageManager.replacePreferredActivity
 * for MAIN+HOME+DEFAULT over every installed Home activity. Must run as root via app_process:
 *
 *   CLASSPATH=/data/local/tmp/sethome.dex app_process /system/bin SetHome dev.transcental.athena/.HomeActivity
 *
 * Without an argument it lists the Home activities.
 */
public class SetHome {
    public static void main(String[] args) throws Exception {
        Class<?> serviceManager = Class.forName("android.os.ServiceManager");
        IBinder binder = (IBinder) serviceManager.getMethod("getService", String.class).invoke(null, "package");
        Object pm = Class.forName("android.content.pm.IPackageManager$Stub")
                .getMethod("asInterface", IBinder.class).invoke(null, binder);

        Intent home = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME);
        Method query = pm.getClass().getMethod("queryIntentActivities", Intent.class, String.class, int.class, int.class);
        @SuppressWarnings("unchecked")
        List<ResolveInfo> found = (List<ResolveInfo>) query.invoke(pm, home, null, 0, 0);
        ComponentName[] set = new ComponentName[found.size()];
        for (int i = 0; i < found.size(); i++) {
            set[i] = new ComponentName(found.get(i).activityInfo.packageName, found.get(i).activityInfo.name);
            System.out.println("home activity: " + set[i].flattenToShortString());
        }
        if (args.length == 0) return;

        ComponentName target = ComponentName.unflattenFromString(args[0]);
        boolean known = false;
        for (ComponentName c : set) known |= c.equals(target);
        if (!known) {
            System.err.println("not an installed Home activity: " + args[0]);
            System.exit(1);
        }

        IntentFilter filter = new IntentFilter(Intent.ACTION_MAIN);
        filter.addCategory(Intent.CATEGORY_HOME);
        filter.addCategory(Intent.CATEGORY_DEFAULT);
        pm.getClass().getMethod("replacePreferredActivity",
                IntentFilter.class, int.class, ComponentName[].class, ComponentName.class, int.class)
                .invoke(pm, filter, IntentFilter.MATCH_CATEGORY_EMPTY, set, target, 0);
        System.out.println("preferred home: " + target.flattenToShortString());
    }
}
