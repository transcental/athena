package dev.transcental.athena.playupdate

import com.google.android.play.core.appupdate.AppUpdateInfo
import com.google.android.play.core.appupdate.AppUpdateManager
import com.google.android.play.core.appupdate.AppUpdateManagerFactory
import com.google.android.play.core.appupdate.AppUpdateOptions
import com.google.android.play.core.install.model.AppUpdateType
import com.google.android.play.core.install.model.UpdateAvailability
import expo.modules.kotlin.Promise
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition

/**
 * Google Play In-App Updates: asks Play whether a newer build of this app is available to this user (testing
 * tracks included) and starts Play's update screen, which downloads, installs and restarts the app. Only
 * works for installs that came from Play; elsewhere check() rejects and the app shows nothing.
 */
class PlayUpdateModule : Module() {
  private var manager: AppUpdateManager? = null

  private fun manager(): AppUpdateManager {
    val context = appContext.reactContext ?: throw IllegalStateException("no React context")
    return manager ?: AppUpdateManagerFactory.create(context).also { manager = it }
  }

  private fun describe(info: AppUpdateInfo): Map<String, Any> = mapOf(
    "availability" to when (info.updateAvailability()) {
      UpdateAvailability.UPDATE_AVAILABLE -> "available"
      UpdateAvailability.DEVELOPER_TRIGGERED_UPDATE_IN_PROGRESS -> "inProgress"
      UpdateAvailability.UPDATE_NOT_AVAILABLE -> "none"
      else -> "unknown"
    },
    "versionCode" to info.availableVersionCode(),
    "immediateAllowed" to info.isUpdateTypeAllowed(AppUpdateType.IMMEDIATE),
  )

  override fun definition() = ModuleDefinition {
    Name("PlayUpdate")

    AsyncFunction("check") { promise: Promise ->
      try {
        manager().appUpdateInfo
          .addOnSuccessListener { promise.resolve(describe(it)) }
          .addOnFailureListener { promise.reject("ERR_PLAY_UPDATE_CHECK", it.message ?: "check failed", it) }
      } catch (e: Exception) {
        promise.reject("ERR_PLAY_UPDATE_CHECK", e.message ?: "check failed", e)
      }
    }

    // Resolves true once Play's update screen is showing, false if there is nothing to update to
    AsyncFunction("startImmediate") { promise: Promise ->
      val activity = appContext.currentActivity
      if (activity == null) {
        promise.reject("ERR_PLAY_UPDATE_NO_ACTIVITY", "no activity", null)
        return@AsyncFunction
      }
      try {
        val updates = manager()
        updates.appUpdateInfo
          .addOnSuccessListener { info ->
            val pending = info.updateAvailability() == UpdateAvailability.UPDATE_AVAILABLE ||
              info.updateAvailability() == UpdateAvailability.DEVELOPER_TRIGGERED_UPDATE_IN_PROGRESS
            if (!pending || !info.isUpdateTypeAllowed(AppUpdateType.IMMEDIATE)) {
              promise.resolve(false)
              return@addOnSuccessListener
            }
            try {
              @Suppress("DEPRECATION")
              val started = updates.startUpdateFlowForResult(
                info, activity, AppUpdateOptions.newBuilder(AppUpdateType.IMMEDIATE).build(), REQUEST_CODE,
              )
              promise.resolve(started)
            } catch (e: Exception) {
              promise.reject("ERR_PLAY_UPDATE_START", e.message ?: "could not start the update", e)
            }
          }
          .addOnFailureListener { promise.reject("ERR_PLAY_UPDATE_START", it.message ?: "check failed", it) }
      } catch (e: Exception) {
        promise.reject("ERR_PLAY_UPDATE_START", e.message ?: "could not start the update", e)
      }
    }
  }

  companion object {
    private const val REQUEST_CODE = 4711
  }
}
