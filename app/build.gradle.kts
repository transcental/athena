plugins {
    id("com.android.application")
}

// CI release builds (.github/workflows/frame-release.yml) set these: the build number becomes the versionCode, and
// the keystore signs the release APK with the frame release key (its key password is the store password). Without
// them a build is numbered and signed as always: debug builds with the local debug key, release builds unsigned.
fun env(name: String): String? = providers.environmentVariable(name).orNull?.takeIf { it.isNotBlank() }
val frameBuildNumber = env("FRAME_BUILD_NUMBER")?.toInt()
val frameKeystore = env("FRAME_KEYSTORE")
val ciRun = env("GITHUB_RUN_NUMBER")

android {
    namespace = "dev.transcental.athena"
    compileSdk = 37

    defaultConfig {
        applicationId = "dev.transcental.athena"
        // The frame runs Android 6.0.1
        minSdk = 23
        targetSdk = 23
        // The frame updates itself to any release whose versionCode is higher than its own; CI numbers from 100
        versionCode = frameBuildNumber ?: 3
        versionName = "0.3.0" + if (frameBuildNumber != null && ciRun != null) "-ci.$ciRun" else ""
        // Lets the app tell a real clock from the 1969 one the frame boots with
        buildConfigField("long", "BUILD_TIME", "${System.currentTimeMillis()}L")
    }

    signingConfigs {
        if (frameKeystore != null) {
            create("frame") {
                storeFile = file(frameKeystore)
                storePassword = env("FRAME_KEYSTORE_PASSWORD") ?: error("FRAME_KEYSTORE is set but FRAME_KEYSTORE_PASSWORD isn't")
                keyAlias = env("FRAME_KEY_ALIAS") ?: "frame"
                keyPassword = storePassword
            }
        }
    }

    buildTypes {
        getByName("release") {
            // Not minified: the APK is small, and R8 would gain little for the risk of stripping something used reflectively
            isMinifyEnabled = false
            if (frameKeystore != null) signingConfig = signingConfigs.getByName("frame")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
        // java.time on API 23
        isCoreLibraryDesugaringEnabled = true
    }

    lint {
        disable += "ExpiredTargetSdkVersion"
    }
}

dependencies {
    // Pinned: newer releases of most Android libraries no longer support API 23
    implementation("com.squareup.okhttp3:okhttp:5.5.1")
    implementation("com.squareup.okhttp3:okhttp-tls:5.5.1")
    // QR codes for pairing (pure Java)
    implementation("com.google.zxing:core:3.5.4")
    coreLibraryDesugaring("com.android.tools:desugar_jdk_libs:2.1.5")

    testImplementation("junit:junit:4.13.2")
    // android.jar's org.json is stubs on the JVM; the settings and calendar parsing need the real one
    testImplementation("org.json:json:20250517")
}
