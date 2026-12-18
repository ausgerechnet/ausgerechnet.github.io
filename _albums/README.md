# Private photo albums

Password-protected galleries for friends and family, hosted on GitHub Pages.

- `album.py` – the build tool, `template.html` – the gallery page.
  Jekyll does not publish folders starting with `_`, so neither is served.
- `_albums/private/<slug>/`: **git-ignored**. Holds the originals and `album.json` (title, captions, salt).
- `albums/<slug>/`: the published, **encrypted** album. Commit this.
  Pictures are resized (max 2560 px), stripped of EXIF/GPS data and encrypted
  (AES-256-GCM, key derived from the password with PBKDF2-SHA256 at 600k iterations).
  Visitors decrypt in their browser; titles, captions and dates are encrypted too.

Requirements: `python3` with `Pillow` and `cryptography` (optionally `pillow-heif` for iPhone HEIC files).

## New album

```bash
python3 _albums/album.py new wohnung-2026 ~/Downloads/immich-export.zip --title "Die neue Wohnung"
git add albums/wohnung-2026 && git commit -m "add album" && git push
```

You will be asked for the password twice. Share `https://<your-site>/albums/wohnung-2026/` plus the password.

Sources can be zip files (e.g. immich downloads), folders or single pictures; mix as you like.
Choose an unguessable-ish slug if you don't want people to stumble on the page (the content is
encrypted either way).

## Add pictures to an existing album

```bash
python3 _albums/album.py add wohnung-2026 ~/Downloads/immich-more.zip
git add albums/wohnung-2026 && git commit -m "update album" && git push
```

Duplicates are skipped and only new pictures get encrypted, so existing files don't change in git.

Wrong or missing dates? Set them while importing (works with `new` and `add`, affects only the newly imported pictures):

```bash
python3 _albums/album.py add wohnung-2026 scans.zip --date 2026-12-07           # keeps each picture's time of day
python3 _albums/album.py add wohnung-2026 old.zip --date "2026-12-07 14:30"     # exact date and time
python3 _albums/album.py add wohnung-2026 camera.zip --shift=-1d                # camera clock was off (use = for negative values)
```

## Other things

| task | how |
|---|---|
| list albums / pictures | `python3 _albums/album.py list [slug]` |
| captions, title, subtitle, order (`oldest`/`newest`) | edit `_albums/private/<slug>/album.json`, then `album.py build <slug>` |
| change dates later | `album.py date <slug> --shift +2h` (all pictures), `album.py date <slug> IMG_1.jpg IMG_2.jpg --set "2026-12-07 14:30"` |
| remove a picture | `album.py remove <slug> 20261207_130324.jpg` (original goes to `private/<slug>/removed/`) |
| change the password | `album.py build <slug> --rekey` (re-encrypts everything) |
| preview locally | `album.py serve`, open `http://localhost:8000/albums/<slug>/` (double-clicking `index.html` does **not** work) |
| refresh pages after editing `template.html` | `album.py pages` (no password needed) |
| delete an album | `git rm -r albums/<slug>` (and delete `_albums/private/<slug>` if you like) |

Set `ALBUM_PASSWORD` in the environment to skip the password prompt.

## Caveats

- Security rests entirely on the password: the encrypted files are public, so a weak password
  can be guessed offline. Use several random words.
- Anything ever pushed stays in git history. Changing the password does not protect old
  versions from people who knew the old one. To really take an album down, rewrite history.
- Visitors can tick "remember on this device"; the *Lock* button forgets it again.
- Only pictures are supported; videos in zip files are ignored.
- Back up `_albums/private/`: it is the only copy of the originals and the salt outside your
  photo library (losing it only means you have to rebuild the album with a new `new`).
