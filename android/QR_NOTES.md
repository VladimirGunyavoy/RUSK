# QR setup (v1.7): notes for whoever finishes it

## Done
- App: "Сканировать QR" on the import screen (zxing-android-embedded 4.3.0, no Play services), confirmation of
  `user@host:port` before saving, strict payload check (`QrPayload.kt`), contents never logged. File import is kept.
- Camera permission is now declared, so the 📎 "take a photo" option asks for it too (`MainActivity.showFileChooser`).
- `phone_qr.py`: new key, restricted `authorized_keys` line, QR in the terminal only (alternate screen).
- APK `release/rusk-mobile-v1.7.apk`, signed with the same release key as 1.6.

## Checked
- Script against a temporary HOME with a fake token and host key: the drawn code decodes back to the same data
  (zxing-cpp and Java ZXing), the key matches the `authorized_keys` line, refuses without a tty / in an agent session /
  in a too small terminal without changing anything.
- App payload parser: temporary JVM unit tests (accept and reject cases), not committed. APK signature and version.

## Not checked (no phone or emulator)
- Installing over 1.6, the camera permission prompt, scanning a ~85-module code off a real screen, connecting afterwards,
  the 📎 photo option.

## If scanning struggles
Make the terminal font larger or the window full screen and raise screen brightness; the decoder settings are in
`ImportActivity.kt` (`ScanOptions`), the QR rendering in `phone_qr.py` (`render`).

## Build
See [README.md](README.md). Your own keystore gives a different signature: uninstall the published APK before installing
your build. Bump `versionCode`/`versionName`, rename the APK in `release/`, update the link and SHA-256 in the root README.
