# RUSK Mobile (Android)

A thin Android shell around the RUSK deck web panel. It keeps an SSH tunnel to the machine that runs the deck
(`127.0.0.1:8765` there, forwarded to `127.0.0.1:<local_port>` on the phone), shows the panel in a WebView, and adds what a
WebView can't do: file upload (📎, camera), file download to `Downloads/AgentDeck`, microphone access for the panel's dictation,
"Share to RUSK". In the app the panel switches to a phone layout (dialogs in a side drawer, grouped by project; Grafana
buttons at the top of the drawer) — see `agentdeck/static/app-mobile.js`; the desktop panel is untouched.

Nothing secret is in the APK. On first start the app scans a setup QR code drawn by `phone_qr.py` on the hub (the same
fields as `deck.json` plus `"rusk":1` and `"key"`), or, as a fallback, asks for two files (Storage Access Framework):
- `deck.json` — `{"ssh_host","ssh_port","ssh_user","host_key_sha256":"SHA256:…","remote_host":"127.0.0.1","remote_port":8765,"local_port":8765,"token":"…"}`
- an OpenSSH private key (`id_ed25519`), ideally a dedicated one restricted on the server with
  `restrict,port-forwarding,permitopen="127.0.0.1:8765",permitlisten="localhost:1",command="/bin/false"` in `authorized_keys`.
  Ready APK and step-by-step setup: "Phone app (Android)" in the [root README](../README.md).

Both are stored encrypted (AES-GCM, key in Android Keystore). The server host key is pinned by `host_key_sha256`;
there is no "accept anyway".

## Build
JDK 17+, Android SDK (platform 35, build-tools 35), then `./gradlew assembleRelease`.
Release signing reads `signing/keystore.properties` (`storeFile`, `storePassword`, `keyAlias`, `keyPassword`) — create your own
keystore; it is git-ignored. Bump `versionCode`/`versionName` in `app/build.gradle.kts` for every build and put the version in the
APK file name (`rusk-mobile-v<version>.apk`).
