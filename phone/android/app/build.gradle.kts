plugins {
    id("com.android.application")
    // The Flutter Gradle Plugin must be applied after the Android and Kotlin Gradle plugins.
    id("dev.flutter.flutter-gradle-plugin")
}

android {
    namespace = "com.nebula.phone"
    compileSdk = flutter.compileSdkVersion
    ndkVersion = flutter.ndkVersion

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    defaultConfig {
        applicationId = "com.nebula.phone"
        // You can update the following values to match your application needs.
        // For more information, see: https://flutter.dev/to/review-gradle-config.
        // Declared explicitly rather than inherited, and set to what the build ACTUALLY
        // produces. The documented floor was 23, but a dependency requires 24 and the
        // merged manifest comes out at 24 regardless of what is written here — verified
        // with `aapt2 dump badging` on the release APK. Leaving 23 would be a promise the
        // artifact does not keep; inheriting `flutter.minSdkVersion` would make the floor
        // whatever the SDK happens to default to next, which is not a promise at all.
        minSdk = 24
        targetSdk = flutter.targetSdkVersion
        versionCode = flutter.versionCode
        versionName = flutter.versionName
    }

    buildTypes {
        release {
            // Signed with the debug keys: this is a sideloaded personal tool, not a Play
            // release (root CLAUDE.md §2 — one phone, one laptop, no accounts). Replace
            // this with a real keystore before distributing to anyone else.
            signingConfig = signingConfigs.getByName("debug")

            // R8 on, with keep rules. Shrinking is what makes the release APK worth
            // building; the keep rules are what stops it removing code that is only ever
            // reached reflectively — which is exactly the class of bug a debug build
            // cannot show you (phone/CLAUDE.md: "don't test only debug builds").
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro",
            )
        }
    }
}

kotlin {
    compilerOptions {
        jvmTarget = org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17
    }
}

flutter {
    source = "../.."
}
