# Lyrix

Synced lyrics for the song that's playing on your PC or phone. The current line is highlighted, and when the lyrics
have word timing the words light up as they're sung.

It picks up whatever shows in the system media controls (Spotify, YouTube Music, Telegram, VLC, a browser tab...).
No account, no ads, no tracking.

## Download

Get the files from [Releases](https://github.com/theNuvex/Lyrix/releases):

- `Lyrix-<version>-windows.exe` for Windows 10 and 11. One file, no installer.
- `Lyrix-<version>-android.apk` for Android 7.0 and up (64-bit phones).

## Using it

Start playing something, open Lyrix. Tap a line to jump there, tap the cover to pause. The rest is in Settings: fonts,
layout, background, timing, translation. On a PC, `?` shows the keyboard shortcuts.

Lyrics come from [LRCLIB](https://lrclib.net). Word timing comes from LyricsPlus when it has the song, otherwise the
line is filled at an estimated pace. Translation is off until you turn it on (button at the top). It uses free services
(Google, Edge, Lingva, LibreTranslate, MyMemory, Yandex) or your own OpenAI-compatible server, which usually gives the
best result. The search button finds a song on YouTube or SoundCloud and plays it in the page, for when nothing else is
playing. [yt-dlp](https://github.com/yt-dlp/yt-dlp) does that part.

### Windows

Run the exe. It opens in an app window if Edge or Chrome is installed, or pass `--browser` to get a normal tab.
SmartScreen will probably say "unknown publisher" the first time because the exe isn't code signed. More info, then Run
anyway.

Other options: `--proxy http://127.0.0.1:10809` (for YouTube and SoundCloud), `--cookies-from-browser firefox` (if
YouTube asks you to sign in), `--port 8765`. Settings, cache and downloads are in `%LOCALAPPDATA%\Lyrix`.

### Android

Install the APK, open it and give it notification access when it asks. That's the only way Android lets an app see what
is playing. On Android 13 and newer the switch can be greyed out for apps that didn't come from the Play Store: open App
info, tap the three dots, choose "Allow restricted settings", then go back.

Some phones (Xiaomi's Security app, Samsung) warn on install that the app "can read your messages". That is how Android
describes notification access in general. Lyrix doesn't read notifications, there is no code for it (see
`MediaWatcher.java`), and the only permission in its manifest is `INTERNET`.

If the phone kills the app in the background, set its battery use to unrestricted (on Xiaomi also allow autostart).
If the lyrics run ahead on Bluetooth headphones, raise Settings, Motion, "Delay lyrics by". "Hide status bar" is under
Settings, Player.

## How it's put together

`core/` has the server and the page, and both apps run the same code. Windows reads the playing song with
[winsdk](https://github.com/pywinrt/python-winsdk) and is packed with PyInstaller. Android reads the media sessions from
Java and runs the server inside the app with [Chaquopy](https://chaquo.com/chaquopy/), with the page in a WebView.

```
core/       server, translation, the page and fonts
windows/    PyInstaller spec, build.bat, run.bat
android/    Gradle project, the Java side, android_main.py
```

## Building

Windows needs Python 3.12, winsdk has no wheels for newer versions. In `windows/`, `build.bat` makes `dist\Lyrix.exe`
and `run.bat` runs it from source.

Android needs JDK 17, the Android SDK (platform 35) and Python 3.12 on the PATH. In `android/`, run
`gradle assembleRelease`. Or just push to GitHub and let the workflow do it.

## Releasing

`.github/workflows/build.yml` builds both apps on every push to main. If `core/version.py` has a version that has no
release yet, it publishes `vX.Y.Z` with the exe and the apk attached, using the matching section of `CHANGELOG.md` as
the notes. So a release is: bump the version, add a section to the changelog, push.

To sign the APK with your own key, run `android/tools/make-keystore.bat` (or `.sh`) once and add the three secrets it
prints (`LYRIX_KEYSTORE_B64`, `LYRIX_KEYSTORE_PASSWORD`, `LYRIX_KEY_ALIAS`) under Settings, Secrets and variables,
Actions. Without them the APK gets a throwaway key: it installs fine, but a later build can't be installed over it
and people have to uninstall first. Keep the keystore file somewhere safe, losing it means the same thing.

## Privacy

Everything runs on your device. Requests go to LRCLIB and the LyricsPlus mirrors (lyrics), iTunes and Deezer (larger
covers), YouTube and SoundCloud (search and playback) and, once you turn translation on, the translation services,
which get the lyrics text. Settings, cache and downloads stay on the device.

## License

GPL-3.0, see [LICENSE](LICENSE). The fonts have their own licenses, see
[core/static/fonts/LICENSES.txt](core/static/fonts/LICENSES.txt).
