# R8/ProGuard keep rules for Nebula's release build.
#
# Every rule here exists because the code it protects is reached REFLECTIVELY, which R8
# cannot see. A debug build never exercises any of this — it does not shrink — so a
# missing rule shows up only in a release APK, usually as a plugin that silently does
# nothing. That is why phone/CLAUDE.md insists on testing the release build.

# --- Flutter's own embedding ------------------------------------------------------
# The engine instantiates these by name from the manifest and from generated code.
-keep class io.flutter.app.** { *; }
-keep class io.flutter.plugin.** { *; }
-keep class io.flutter.embedding.** { *; }
-keep class io.flutter.plugins.** { *; }
-dontwarn io.flutter.embedding.**

# --- flutter_foreground_task ------------------------------------------------------
# The service and its receivers are named in the manifest and started by the system, and
# the Dart entry point is looked up by name at runtime. Without these the service starts
# and immediately dies, which reads as "background persistence just doesn't work".
-keep class com.pravera.flutter_foreground_task.** { *; }
-keepclassmembers class * extends android.app.Service { *; }
-keepclassmembers class * extends android.content.BroadcastReceiver { *; }

# --- mobile_scanner / CameraX -----------------------------------------------------
# CameraX resolves implementations reflectively; ML Kit's barcode models are loaded by
# name. Losing either turns QR pairing — the only way in — into a black screen.
-keep class androidx.camera.** { *; }
-keep class com.google.mlkit.** { *; }
-keep class com.google.android.gms.internal.mlkit_vision_barcode.** { *; }
-dontwarn com.google.mlkit.**

# --- record (microphone capture) --------------------------------------------------
-keep class com.llfbandit.record.** { *; }

# --- flutter_tts ------------------------------------------------------------------
-keep class com.tundralabs.fluttertts.** { *; }
-keep class android.speech.tts.** { *; }

# --- permission_handler / shared_preferences --------------------------------------
-keep class com.baseflow.permissionhandler.** { *; }
-keep class io.flutter.plugins.sharedpreferences.** { *; }

# --- Kotlin coroutines ------------------------------------------------------------
# Several plugins use them; the internal service loader is reflective.
-keepnames class kotlinx.coroutines.internal.MainDispatcherFactory {}
-keepnames class kotlinx.coroutines.CoroutineExceptionHandler {}
-dontwarn kotlinx.coroutines.**

# Keep annotations and signatures R8 would otherwise strip, which the above rules and
# the plugins' own runtime checks depend on.
-keepattributes *Annotation*, Signature, InnerClasses, EnclosingMethod
