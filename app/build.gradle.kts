plugins {
    id("com.android.application")
}

android {
    namespace = "dev.transcental.athena"
    compileSdk = 37

    defaultConfig {
        applicationId = "dev.transcental.athena"
        // The frame runs Android 6.0.1
        minSdk = 23
        targetSdk = 23
        versionCode = 3
        versionName = "0.3.0"
        // Lets the app tell a real clock from the 1969 one the frame boots with
        buildConfigField("long", "BUILD_TIME", "${System.currentTimeMillis()}L")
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
