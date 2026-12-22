# Files: the NAS from the phone

Read only: browse, search, preview, play and download. Nothing is deleted, renamed or uploaded.

```toml
[plugins.files]
# roots = ["/mnt/media", "/mnt/download"]  # empty (default): every network share mounted here
# thumbnails = true
```

With no `roots`, Linux shows the CIFS/NFS mounts of `/proc/mounts`, including systemd automounts
declared in `/etc/fstab`. On macOS there is no detection: list the folders (e.g.
`/Volumes/Multimedia`). `/`, the home folder, system folders and the hub's own folder are refused.

Whoever can open the app can read these folders, so set a web password if others share the Wi-Fi.

## What plays where

- In the browser: MP4/M4V/MOV video (if the codec is one the phone knows), MP3, M4A, AAC, FLAC,
  WAV, pictures, PDF and text (subtitles, NFO, logs).
- MKV, AVI and the rest: download, then open with VLC or Infuse.

## Limits

- A search stops after 10 s or 200 results, "recently added" after 10 s, "space used" after 20 s
  per request ("Measure the rest" continues where it stopped).
- Pictures over 800 KB get a thumbnail only if `ffmpeg` is installed; they are cached in
  `data/cache/files-thumbs`.
- When the NAS does not answer, the page says so after a few seconds and recovers by itself.

On a Raspberry Pi 3 B+ with a QNAP over SMB (about 5500 files): a folder of 85 entries lists in
under 0.1 s, a search over a whole share takes 1 to 7 s, the folder sizes 4 to 6 s, streaming
reads about 29 MB/s, one large-picture thumbnail about 3 s.
