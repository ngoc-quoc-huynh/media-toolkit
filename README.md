# Media Toolkit

[![Build](https://github.com/ngoc-quoc-huynh/media-toolkit/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/ngoc-quoc-huynh/media-toolkit/actions/workflows/checks.yml)
[![Version](https://img.shields.io/github/v/release/ngoc-quoc-huynh/media-toolkit?sort=semver&label=version)](https://github.com/ngoc-quoc-huynh/media-toolkit/releases/latest)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fngoc-quoc-huynh%2Fmedia-toolkit%2Fmain%2Fpyproject.toml)](pyproject.toml)
[![License](https://img.shields.io/github/license/ngoc-quoc-huynh/media-toolkit)](LICENSE)

`media` is a command-line tool for your photos and videos. Use it to:

- show and edit dates, GPS coordinates and tags
- rotate photos without losing quality
- make videos smaller
- find files with missing GPS or a wrong file extension

It checks every result and stops if anything you did not ask for would change.

It works with JPEG, PNG, WebP and HEIC photos, and with MP4, MOV and M4V videos.

## Install

The downloads include everything `media` needs. You can also
[run it from source](CONTRIBUTING.md#run-from-source).

### Windows (x64)

1. Download `media-toolkit-windows-x64-setup.exe` from [Releases][releases] and run it. It needs no
   administrator rights. The file is not signed, so Windows may show a warning. Continue only if you
   downloaded it from that page.
2. Open a **new** PowerShell window and check the version.

   ```powershell
   media --version
   ```

### macOS (Apple Silicon)

Requires macOS 13 or newer.

1. Download `media-toolkit-macos-arm64.tar.gz` from [Releases][releases] and extract it into a
   **new folder**. Apple has not checked this build, so macOS blocks it. The last command removes that
   block, so only use it for an archive you downloaded from that page.

   ```sh
   mkdir -p ~/Applications
   mkdir ~/Applications/"Media Toolkit" &&
     tar -xf ~/Downloads/media-toolkit-macos-arm64.tar.gz -C ~/Applications/"Media Toolkit" &&
     xattr -dr com.apple.quarantine ~/Applications/"Media Toolkit"
   ```

   If your browser already unpacked the archive, use `.tar` instead of `.tar.gz`.
2. Let your terminal find the `media` command. Run this once.

   ```sh
   echo 'export PATH="$HOME/Applications/Media Toolkit:$PATH"' >> ~/.zshrc
   ```

3. Open a **new** Terminal window and check the version.

   ```sh
   media --version
   ```

[releases]: https://github.com/ngoc-quoc-huynh/media-toolkit/releases

## Try it

1. Put a **copy** of a JPEG photo in an empty folder, name it `photo.jpg` and open a terminal there.
2. Show its details.

   ```sh
   media photo.jpg
   ```

3. Add a tag.

   ```sh
   media photo.jpg -t holiday
   ```

4. Run `media photo.jpg` again. Look for your new tag under `Tags`.
5. To undo the edit, move `backup/photo.jpg` over `photo.jpg`.

## Edit photos and videos

| Task | Command |
| --- | --- |
| Show the main details | `media photo.jpg` |
| Show all details | `media inspect photo.jpg --all` |
| Show the GPS coordinates | `media gps photo.jpg` |
| Set the GPS coordinates | `media photo.jpg -g "51.5,12.25"` |
| Set the date and time | `media photo.jpg -d "2026-08-19 14:05"` |
| Add a tag | `media photo.jpg -t holiday` |
| Remove a tag | `media photo.jpg -x holiday` |
| Replace all digiKam tags | `media photo.jpg -T beach -T summer` |
| Remove all digiKam tags | `media photo.jpg -C` |
| Rotate a photo | `media photo.jpg -r -90` |
| Copy details to another file | `media -c source.jpg target.jpg` |

You can combine GPS, date and tag in one command. Run `media --help` to see all options.

> [!WARNING]
> Without a file name, an edit changes **every** photo and video in the current folder.
> For example, `media -t holiday` tags them all. Subfolders are not touched.

- **GPS** is latitude, then longitude. South and west are negative. If a file has no
  coordinates, `media gps` says so.
- **Dates** without a time are set to 12:00. For videos, enter the time in UTC. `media` then shows it
  in your local time.
- **Rotation** sets a fixed angle and does not add to the current one. Use `-90` for clockwise,
  `90` for counterclockwise, `180` for upside down and `0` for no rotation.
  To rotate a video, use `media remux video.mp4 -r -90`.
- **Tags** are saved so that digiKam, a photo manager, can read them. You can add and remove tags in
  one command, but `-T` and `-C` do not combine with other tag options.

### Undo an edit

When `media` first changes a file, it saves the original in a `backup` folder beside it.
To undo all edits, move that copy over the edited file.

- Later edits never replace the backup.
- Backups go by file name. Before you reuse a name for a different file, move the old backup away.
- Add `--no-backup` to an edit to skip the backup.

## Convert videos

| You want to | Command | What happens |
| --- | --- | --- |
| Make a video smaller | `media hevc video.mp4` | Encodes it again as HEVC (H.265). This is slow and loses a little quality. |
| Make it smaller and limit it to 1080p | `media hevc video.mp4 -r 1080p` | The same, and larger videos are scaled down. |
| Let a video start before it is fully loaded | `media remux video.mp4` | Rearranges the file ("faststart"). This is fast and keeps the quality. |

Your original stays as it is. The new video gets the same name in a `hevc` or `remux` folder beside
it. To choose the name yourself, add it at the end: `media remux video.mp4 new.mp4`. If that file
exists, add `--force` to replace it. Both commands also accept the GPS, date and tag options.

**Convert a whole folder:** use a folder instead of a file, such as `media hevc ./videos`. This leaves
out subfolders, symbolic links and names ending in `_hevc` or `_remux`. It also skips videos that need
no work.

If an output already exists, `media` stops before converting any videos unless you use `--force`.
If one conversion fails, `media` continues with the other videos. **Check the summary at the end.**

```text
Summary: 12 created | 3 skipped | 1 failed
```

`media hevc` refuses a video when:

- the result would not be smaller
- it is already HEVC, unless `-r 1080p` scales it down
- it is HDR, Dolby Vision, interlaced or partly transparent
- it has more than one video track, or converting would reduce its color detail

## Check your files

> [!WARNING]
> Without `--no-move-failed`, `media validate` **moves** files that fail into a `failed` folder.
> On Windows, always add it, because moving is not supported there.

1. List the problems without changing anything.

   ```sh
   media validate ./photos --no-move-failed
   ```

   A file fails if its GPS coordinates are missing or broken, if a photo has the wrong extension,
   or if a video is not faststart (it cannot start before it is fully loaded).
   For scripts: the exit code is 1 if any file fails.

2. Preview the fix for wrong photo extensions. To rename the files, run it again without `--dry-run`.

   ```sh
   media fix ./photos --dry-run
   ```

3. For a video that is not faststart, run `media remux`.

`media hevc` and `media remux` already compare the new video with the original. To compare them again
later, run `media verify video.mp4 remux/video.mp4`. If you converted with `-r 1080p`, add it here too.
GPS, dates or tags that you changed while converting show up as differences.

## What stays the same

- **Edits** keep the picture, the sound and all other details. If you copy details to another photo,
  its size, orientation and colors stay the same.
- **Converted videos** keep their audio, chapters, timing, colors, timecode, and track language and
  volume. Xiaomi, other Android and GoPro camera data stays too.
- **Your files are replaced only after the check passes.** If saving several files fails partway,
  `media` restores the files it already changed.

## Troubleshooting

- **`media` is not found:** open a new terminal window. On a Mac, also check that you did
  [step 2](#macos-apple-silicon).
- **An error about hard links:** the drive is probably an SD card or USB stick formatted as
  exFAT or FAT32. Copy the files to your computer and run `media` there.
- **Something else is wrong:** [report a problem](https://github.com/ngoc-quoc-huynh/media-toolkit/issues/new/choose).
  Reports are public, so remove GPS coordinates and other private details first.

## Update or remove

`media` checks GitHub for updates once a day and asks before installing.
Set `MEDIA_NO_UPDATE_CHECK=1` to turn off the daily check. To check now, run `media --update`.

To remove `media`:

- **Windows:** uninstall **Media Toolkit** in **Settings → Apps**.
- **macOS:** move `~/Applications/Media Toolkit` to the Trash and delete its line from `~/.zshrc`.
- **Source:** run `uv tool uninstall media`.
