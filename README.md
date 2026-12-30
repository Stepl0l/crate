<img src="source/icon.png" width="128" alt="Crate icon: a wooden crate of records">

# Crate

A small Windows app for finding new artists and building Spotify playlists. No Spotify Premium needed.

- Search by genre or by artists you like, and play 30-second previews
- Fill a mix, swap songs, then copy it and paste it into a Spotify playlist with Ctrl+V
- Get a new crate of 24 artists every week

![Crate showing 24 new nu metal artists next to a finished 25-song mix](source/screenshot.png)

Artist photos are blurred in this picture. The app shows them normally.

## Install

1. Download [Crate.exe](https://github.com/Stepl0l/crate/releases/latest/download/Crate.exe).
2. Put it in its own folder. Your artists and mixes are saved next to it, in `library.json`.
3. Double-click it.

The app isn't signed, so Windows may warn about an unknown publisher. If you're happy to run it, click **More info**, then **Run anyway**.

Windows only. It needs Microsoft's [WebView2](https://developer.microsoft.com/microsoft-edge/webview2/), which Windows 11 already has.

To update, close Crate and replace `Crate.exe` with the new one. Keep `library.json`.

## Build it yourself

Needs Windows and Python 3. First run `python -m pip install pywebview pyinstaller`, then run `source\build.bat`; it makes `Crate.exe`.

## Data

Artist info and previews come from Deezer. Spotify links come from ListenBrainz. For private, personal use.
