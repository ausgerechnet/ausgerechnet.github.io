#!/usr/bin/env python3
"""Build password-protected photo albums for the static website.

Originals live in ``_albums/private/<slug>/`` (git-ignored, never published).
The published album is written to ``albums/<slug>/``: an HTML page plus
AES-GCM encrypted image files. Decryption happens in the visitor's browser
after entering the password, so nothing readable ends up in the repository.

Commands
--------
new    create a new album (asks for title and password)
add    add images, folders or zip files (e.g. an immich export) and rebuild
build  (re)build the published album, only encrypting new pictures
remove remove pictures by file name and rebuild
list   list albums or the pictures of one album
date   set or shift picture dates
pages  refresh album pages after changing template.html
serve  preview locally at http://localhost:8000 (opening index.html as a file does not work)
"""

import argparse
import base64
import getpass
import hashlib
import io
import json
import os
import secrets
import shutil
import sys
import zipfile
import re
from datetime import datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from PIL import Image, ImageOps

TOOL_DIR = Path(__file__).resolve().parent
REPO = TOOL_DIR.parent
PRIVATE = TOOL_DIR / "private"
PUBLIC = REPO / "albums"
TEMPLATE = TOOL_DIR / "template.html"

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".gif", ".heic", ".heif"}
ITERATIONS = 600_000
CHECK_PLAINTEXT = b"album-password-ok"

try:  # optional HEIC support (iPhone pictures)
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass


# ---------------------------------------------------------------- crypto ----

def derive_key(password, salt, iterations=ITERATIONS):
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(password.encode("utf-8"))


def encrypt(key, data):
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(key).encrypt(nonce, data, None)


def decrypt(key, blob):
    return AESGCM(key).decrypt(blob[:12], blob[12:], None)


def b64(data):
    return base64.b64encode(data).decode("ascii")


# ---------------------------------------------------------------- config ----

def album_dir(slug):
    return PRIVATE / slug


def load_config(slug):
    path = album_dir(slug) / "album.json"
    if not path.exists():
        sys.exit(f"album '{slug}' does not exist (expected {path}); create it with: album.py new {slug}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_config(slug, config):
    path = album_dir(slug) / "album.json"
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def ask_password(confirm=False):
    password = os.environ.get("ALBUM_PASSWORD")
    if password:
        return password
    password = getpass.getpass("album password: ")
    if confirm:
        if len(password) < 10:
            print("warning: short passwords can be brute-forced offline; prefer 4+ random words.")
        if getpass.getpass("repeat password: ") != password:
            sys.exit("passwords do not match")
    return password


def unlock(config, password):
    salt = base64.b64decode(config["salt"])
    key = derive_key(password, salt, config.get("iterations", ITERATIONS))
    try:
        ok = decrypt(key, base64.b64decode(config["check"])) == CHECK_PLAINTEXT
    except Exception:
        ok = False
    if not ok:
        sys.exit("wrong password for this album")
    return key


def new_secrets(config, password):
    salt = secrets.token_bytes(16)
    key = derive_key(password, salt)
    config["salt"] = b64(salt)
    config["iterations"] = ITERATIONS
    config["check"] = b64(encrypt(key, CHECK_PLAINTEXT))
    return key


# ---------------------------------------------------------------- images ----

def exif_date(img):
    try:
        exif = img.getexif()
        value = exif.get_ifd(0x8769).get(36867) or exif.get(306)  # DateTimeOriginal / DateTime
        if value:
            return datetime.strptime(str(value).strip()[:19], "%Y:%m:%d %H:%M:%S").isoformat()
    except Exception:
        pass
    return None


def render(img, max_w, max_h, quality):
    """Downscale and encode as JPEG. EXIF (incl. GPS) is dropped."""
    copy = img.copy()
    copy.thumbnail((max_w, max_h), Image.LANCZOS)
    buffer = io.BytesIO()
    copy.save(buffer, "JPEG", quality=quality, optimize=True, progressive=True)
    return buffer.getvalue(), copy.size


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def originals(slug):
    folder = album_dir(slug) / "originals"
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_EXT)


# ---------------------------------------------------------------- build -----

def write_page(slug, config):
    """Write albums/<slug>/index.html from the template (needs no password)."""
    params = {"salt": config["salt"], "iterations": config.get("iterations", ITERATIONS), "slug": slug}
    html = TEMPLATE.read_text(encoding="utf-8").replace("/*__PARAMS__*/null", json.dumps(params))
    (PUBLIC / slug).mkdir(parents=True, exist_ok=True)
    (PUBLIC / slug / "index.html").write_text(html, encoding="utf-8")


def build(slug, password, rekey=False, new_password=None, redate=None):
    """redate: optional (file names, function(old iso date) -> new iso date) for new pictures"""
    config = load_config(slug)
    key = unlock(config, password)
    out = PUBLIC / slug
    data_dir = out / "d"
    data_dir.mkdir(parents=True, exist_ok=True)

    photos = config.setdefault("photos", {})   # sha256 -> metadata
    if rekey:
        key = new_secrets(config, new_password or password)
        for meta in photos.values():
            meta.pop("id", None)
        for f in data_dir.iterdir():
            f.unlink()

    sizes = config["sizes"]
    present = set()
    for path in originals(slug):
        digest = sha256_file(path)
        present.add(digest)
        meta = photos.get(digest, {})
        meta["file"] = path.name
        meta.setdefault("caption", "")
        if meta.get("id") and (data_dir / f"{meta['id']}.t").exists() and (data_dir / f"{meta['id']}.f").exists():
            photos[digest] = meta
            continue
        try:
            with Image.open(path) as raw:
                date = exif_date(raw)
                img = ImageOps.exif_transpose(raw).convert("RGB")
        except Exception as e:
            print(f"  skipping {path.name}: {e}")
            continue
        thumb, _ = render(img, sizes["thumb_max_width"], sizes["thumb_height"], 80)
        full, (w, h) = render(img, sizes["full"], sizes["full"], sizes["quality"])
        meta["id"] = meta.get("id") or secrets.token_hex(8)
        meta.update(w=w, h=h, date=meta.get("date") or date or datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"))
        if redate and path.name in redate[0]:
            meta["date"] = redate[1](meta["date"])
        (data_dir / f"{meta['id']}.t").write_bytes(encrypt(key, thumb))
        (data_dir / f"{meta['id']}.f").write_bytes(encrypt(key, full))
        photos[digest] = meta
        print(f"  encrypted {path.name} ({len(full) // 1024} KiB)")

    # forget pictures whose original was removed
    for digest in list(photos):
        if digest not in present:
            meta = photos.pop(digest)
            for ext in ("t", "f"):
                (data_dir / f"{meta.get('id')}.{ext}").unlink(missing_ok=True)
            print(f"  removed {meta.get('file')}")
    valid = {f"{m['id']}.{e}" for m in photos.values() for e in ("t", "f")}
    for f in data_dir.iterdir():
        if f.name not in valid:
            f.unlink()

    items = sorted(photos.values(), key=lambda m: (m["date"], m["file"]))
    if config.get("order") == "newest":
        items.reverse()
    manifest = {
        "title": config["title"],
        "subtitle": config.get("subtitle", ""),
        "photos": [
            {"id": m["id"], "w": m["w"], "h": m["h"], "date": m["date"],
             "caption": m.get("caption", ""), "name": Path(m["file"]).stem + ".jpg"}
            for m in items
        ],
    }
    (out / "manifest.bin").write_bytes(encrypt(key, json.dumps(manifest, ensure_ascii=False).encode("utf-8")))

    write_page(slug, config)
    save_config(slug, config)
    print(f"album '{slug}': {len(items)} pictures -> {out.relative_to(REPO)}/index.html")


# ---------------------------------------------------------------- commands --

def import_files(slug, sources):
    target = album_dir(slug) / "originals"
    known = {sha256_file(p) for p in originals(slug)}
    added = []

    def store(name, data):
        digest = hashlib.sha256(data).hexdigest()
        if digest in known:
            return
        dest = target / Path(name).name
        while dest.exists():
            dest = dest.with_name(f"{dest.stem}_{secrets.token_hex(2)}{dest.suffix}")
        dest.write_bytes(data)
        known.add(digest)
        added.append(dest.name)

    for src in map(Path, sources):
        if src.suffix.lower() == ".zip":
            with zipfile.ZipFile(src) as z:
                for info in z.infolist():
                    if info.is_dir():
                        continue
                    if Path(info.filename).suffix.lower() in IMAGE_EXT:
                        store(info.filename, z.read(info))
                    else:
                        print(f"  ignoring {info.filename} (not a picture)")
        elif src.is_dir():
            for p in sorted(src.rglob("*")):
                if p.suffix.lower() in IMAGE_EXT:
                    store(p.name, p.read_bytes())
        elif src.suffix.lower() in IMAGE_EXT:
            store(src.name, src.read_bytes())
        else:
            print(f"  ignoring {src} (not a picture, folder or zip)")
    print(f"  {len(added)} new picture(s) added to {slug}")
    return added


def cmd_new(args):
    folder = album_dir(args.slug)
    if folder.exists():
        sys.exit(f"album '{args.slug}' already exists")
    title = args.title or input("title: ")
    password = ask_password(confirm=True)
    (folder / "originals").mkdir(parents=True)
    config = {"title": title, "subtitle": args.subtitle or "", "order": "oldest",
              "sizes": {"full": 2560, "quality": 85, "thumb_height": 440, "thumb_max_width": 1200}}
    new_secrets(config, password)
    config["photos"] = {}
    save_config(args.slug, config)
    added = import_files(args.slug, args.sources) if args.sources else []
    build(args.slug, password, redate=import_redate(args, added))


def cmd_add(args):
    load_config(args.slug)
    password = ask_password()
    unlock(load_config(args.slug), password)  # fail early on a wrong password
    redate = import_redate(args, [])           # fail early on a bad --date / --shift
    added = import_files(args.slug, args.sources)
    build(args.slug, password, redate=import_redate(args, added) if redate else None)


def cmd_build(args):
    password = ask_password()
    new_password = None
    if args.rekey:
        print("choose the NEW password:")
        os.environ.pop("ALBUM_PASSWORD", None)
        new_password = ask_password(confirm=True)
    build(args.slug, password, rekey=args.rekey, new_password=new_password)


def cmd_remove(args):
    password = ask_password()
    unlock(load_config(args.slug), password)
    trash = album_dir(args.slug) / "removed"
    trash.mkdir(exist_ok=True)
    for name in args.files:
        src = album_dir(args.slug) / "originals" / name
        if src.exists():
            shutil.move(src, trash / name)
            print(f"  moved {name} to {trash.relative_to(REPO)}")
        else:
            print(f"  not found: {name}")
    build(args.slug, password)


def cmd_list(args):
    if not args.slug:
        for folder in sorted(PRIVATE.glob("*/album.json")):
            config = json.loads(folder.read_text(encoding="utf-8"))
            print(f"{folder.parent.name}\t{len(config.get('photos', {}))} pictures\t{config['title']}")
        return
    for meta in sorted(load_config(args.slug)["photos"].values(), key=lambda m: m["date"]):
        print(f"{meta['date']}\t{meta['file']}\t{meta.get('caption', '')}")


def parse_shift(text):
    """'+1d2h', '-30m', '+1y' (365 days) -> timedelta"""
    m = re.fullmatch(r"([+-])((?:\d+[ydhms])+)", text.replace(" ", ""))
    if not m:
        sys.exit(f"cannot parse shift '{text}' (examples: +2h, +1d3h30m, --shift=-1d)")
    units = {"y": 365 * 86400, "d": 86400, "h": 3600, "m": 60, "s": 1}
    seconds = sum(int(n) * units[u] for n, u in re.findall(r"(\d+)([ydhms])", m.group(2)))
    return timedelta(seconds=seconds) * (-1 if m.group(1) == "-" else 1)


def parse_date(text):
    try:
        return datetime.fromisoformat(text.strip().replace(" ", "T")).isoformat(timespec="seconds")
    except ValueError:
        sys.exit(f"cannot parse date '{text}' (examples: 2026-12-07, '2026-12-07 14:30')")


def date_function(set_to=None, shift=None):
    """function(old iso date) -> new iso date, or None if neither option is given"""
    if set_to and shift:
        sys.exit("give only one of --date/--set or --shift")
    if set_to:
        new = parse_date(set_to)
        if len(set_to.strip()) == 10:   # day only: keep each picture's time of day (and thus the order)
            return lambda old: new[:10] + old[10:]
        return lambda old: new
    if shift:
        delta = parse_shift(shift)
        return lambda old: (datetime.fromisoformat(old) + delta).isoformat(timespec="seconds")
    return None


def import_redate(args, added):
    fn = date_function(args.date, args.shift)
    return (set(added), fn) if fn else None


def cmd_date(args):
    fn = date_function(args.set, args.shift)
    if fn is None:
        sys.exit("give --set or --shift")
    config = load_config(args.slug)
    password = ask_password()
    unlock(config, password)
    photos = config["photos"].values()
    chosen = [m for m in photos if not args.files or m["file"] in args.files]
    missing = set(args.files) - {m["file"] for m in chosen}
    if missing:
        sys.exit(f"not in album: {', '.join(sorted(missing))} (see: album.py list {args.slug})")
    for meta in chosen:
        old = meta["date"]
        meta["date"] = fn(old)
        print(f"  {meta['file']}: {old} -> {meta['date']}")
    save_config(args.slug, config)
    build(args.slug, password)


def cmd_pages(args):
    for path in sorted(PRIVATE.glob("*/album.json")):
        write_page(path.parent.name, json.loads(path.read_text(encoding="utf-8")))
        print(f"  refreshed albums/{path.parent.name}/index.html")


def cmd_serve(args):
    import functools
    import http.server
    cmd_pages(args)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(REPO))
    with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler) as httpd:
        for path in sorted(PUBLIC.glob("*/index.html")):
            print(f"  http://localhost:{args.port}/albums/{path.parent.name}/")
        print("press Ctrl+C to stop")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


def add_import_date_args(p):
    p.add_argument("--date", help="give all imported pictures this date (day only keeps the time of day), e.g. 2026-12-07 or '2026-12-07 14:30'")
    p.add_argument("--shift", help="move the dates of the imported pictures, e.g. +2h or --shift=-1d")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("new", help="create a new album")
    p.add_argument("slug", help="folder name, becomes the URL: albums/<slug>/")
    p.add_argument("sources", nargs="*", help="pictures, folders or zip files to start with")
    p.add_argument("--title", help="album title (shown after unlocking)")
    p.add_argument("--subtitle", help="optional line under the title")
    add_import_date_args(p)
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("add", help="add pictures, folders or zip files and rebuild")
    p.add_argument("slug")
    p.add_argument("sources", nargs="+")
    add_import_date_args(p)
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("build", help="rebuild after editing album.json (titles, captions, order)")
    p.add_argument("slug")
    p.add_argument("--rekey", action="store_true", help="change the password (re-encrypts everything)")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("remove", help="remove pictures (by original file name) and rebuild")
    p.add_argument("slug")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("list", help="list albums, or the pictures of one album")
    p.add_argument("slug", nargs="?")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("date", help="set or shift the date of pictures (all, or the files given) and rebuild")
    p.add_argument("slug")
    p.add_argument("files", nargs="*", help="original file names (default: all pictures)")
    p.add_argument("--set", help="new date (day only keeps the time of day), e.g. 2026-12-07 or '2026-12-07 14:30'")
    p.add_argument("--shift", help="move by an offset, e.g. +2h, +1d3h30m or --shift=-1d (write = for negative values; fixes a wrong camera clock)")
    p.set_defaults(func=cmd_date)

    p = sub.add_parser("pages", help="refresh all album pages after changing template.html (no password needed)")
    p.set_defaults(func=cmd_pages)

    p = sub.add_parser("serve", help="preview the albums locally (opening index.html as a file does not work)")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=cmd_serve)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
