# Mobile companions

Two independent Android applications, with placeholder screens only. Neither app
connects to the backend, PC, or Ollama; displayed status does not indicate
whether any service is running.

## Project structure

- `app/`: phone application, ID `com.example.personalaihomelab`, using
  Jetpack Compose and Material 3. The dashboard adapts to narrow and wide
  windows; Settings is a placeholder. It does not detect a fold or hinge.
- `homelabwatch/`: standalone Wear OS application, ID
  `com.ronak.homelab.wear`, using Compose for Wear OS. Refresh updates a local
  placeholder only.
- `gradle/`, `settings.gradle.kts`: shared build configuration and wrapper.
  There is no shared application module or dependency between the apps.

## Prerequisites

Install Android Studio and, in SDK Manager, Android SDK Platform 37, build
tools, platform tools, and the Android Emulator if using virtual devices. The
current project uses AGP 9.5.3, Gradle 9.6.0 and Java 25; select a compatible
JDK for Gradle in Android Studio. This setup was built using Android Studio
2026.2 and its bundled JDK 25. On the first build Gradle downloads dependencies.
Keep `local.properties` machine-local; Android Studio generates its SDK path.

For emulators, use Device Manager to install a phone system image and create a
phone AVD, or install a Wear OS system image and create a round Wear OS AVD.
The phone requires API 26 or newer; the watch requires API 30 or newer. A
Galaxy Watch 6 runs Wear OS and meets the watch minimum. Select system images
compatible with your computer's architecture.

## Open, build and run

Open the **mobile** folder, not the repository root, in Android Studio. Let
Gradle sync, select the `app` or `homelabwatch` run configuration and a suitable
phone or Wear OS device, then press Run. Each app runs independently.

From `mobile/`, build debug APKs:

```sh
# macOS / Linux
./gradlew :app:assembleDebug
./gradlew :homelabwatch:assembleDebug
```

```bat
rem Windows Command Prompt
gradlew.bat :app:assembleDebug
gradlew.bat :homelabwatch:assembleDebug
```

In PowerShell use `.\gradlew.bat` instead. Set `JAVA_HOME` to a compatible JDK
if needed. Debug APKs are generated at:

- `app/build/outputs/apk/debug/app-debug.apk`
- `homelabwatch/build/outputs/apk/debug/homelabwatch-debug.apk`

Run local unit checks with
`./gradlew :app:testDebugUnitTest :homelabwatch:testDebugUnitTest` (use
`gradlew.bat` on Windows). With a phone emulator or phone connected,
`./gradlew :app:connectedDebugAndroidTest` also runs the phone UI test. The
watch currently has no unit-test sources.

## Install on physical devices

Install Android SDK Platform Tools and enable developer options and debugging on
the target device. On a Fold, enable USB debugging, connect by USB, and approve
the device's debugging prompt. From `mobile/`, find the serial and install:

```sh
adb devices
adb -s PHONE_SERIAL install -r app/build/outputs/apk/debug/app-debug.apk
```

On a Galaxy Watch 6, enable developer options and wireless debugging. Pair
using the watch's pairing address and code, then connect to its debugging
address (pairing and connection ports can differ). Confirm the watch serial
with `adb devices` and install the watch APK:

```sh
adb pair WATCH_IP:PAIRING_PORT
adb connect WATCH_IP:DEBUG_PORT
adb devices
adb -s WATCH_IP:DEBUG_PORT install -r homelabwatch/build/outputs/apk/debug/homelabwatch-debug.apk
```

These `adb` commands work in macOS Terminal, Windows Command
Prompt, and PowerShell when platform tools are on `PATH`. Target the correct
serial when more than one device is connected. Debugging should be enabled only
when needed, on a trusted network; disable it after installation.
