#!/usr/bin/env python3
"""Trim the avatars in a deploy copy of the site, in place.

Steam avatars are downloaded at 184x184 (about 11 kB each, 0.8 GiB for the
77,000 on disk), for every account the scraper has looked at. The site only
shows a listed account's avatar and never larger than 72 px, so the deploy
copy keeps the listed accounts' avatars (the "players" list in
site/src/data/ids.json) and carries them at 96 px: 30,000 files and 75 MiB.
The originals in site/public/assets/avatars are not touched.

Usage: python3 tools/shrink_avatars.py site/dist-deploy/assets/avatars site/src/data/ids.json
"""
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor

from PIL import Image

SIDE = 96
QUALITY = 80


def shrink(path: str) -> tuple[int, int]:
    before = os.path.getsize(path)
    try:
        with Image.open(path) as im:
            if max(im.size) <= SIDE:
                return before, before
            im = im.convert("RGB")
            im.thumbnail((SIDE, SIDE), Image.LANCZOS)
            tmp = path + ".tmp"
            im.save(tmp, "JPEG", quality=QUALITY, optimize=True)
        os.replace(tmp, path)
    except OSError:
        # not an image Pillow can read: ship it as it is
        return before, before
    return before, os.path.getsize(path)


def main() -> int:
    if len(sys.argv) != 3 or not os.path.isdir(sys.argv[1]) or not os.path.isfile(sys.argv[2]):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    folder = sys.argv[1]
    with open(sys.argv[2]) as f:
        listed = {str(entry[0]) for entry in json.load(f)["players"]}
    paths, dropped = [], 0
    for name in os.listdir(folder):
        stem, ext = os.path.splitext(name)
        if ext.lower() not in (".jpg", ".jpeg"):
            continue
        # numbered files are accounts; anything else (default.jpg) stays
        if stem.isdigit() and stem not in listed:
            os.remove(os.path.join(folder, name))
            dropped += 1
        else:
            paths.append(os.path.join(folder, name))
    print(f"avatars: dropped {dropped} for accounts the site does not show")
    before = after = 0
    with ProcessPoolExecutor() as pool:
        for b, a in pool.map(shrink, paths, chunksize=500):
            before += b
            after += a
    print(f"avatars: {len(paths)} files, {before // 1048576} MiB -> {after // 1048576} MiB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
