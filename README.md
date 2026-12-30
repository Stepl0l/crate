# Crate

A small Windows app for finding new artists and building Spotify playlists. No Spotify Premium needed.

- Search by genre or by artists you like, and play 30-second previews
- Fill a mix, swap songs, then copy it and paste it into a Spotify playlist with Ctrl+V
- Get a new crate of 24 artists every week

## Build

Needs Windows and Python 3. First run `python -m pip install pywebview pyinstaller`, then run `source\build.bat`; it makes `Crate.exe`.

Your artists and mixes are saved in `library.json` next to the app. That file is not part of this repo.

## Data

Artist info and previews come from Deezer. Spotify links come from ListenBrainz. For private, personal use.
