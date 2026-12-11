#!/usr/bin/env python3
"""Shrink the avatars in a deploy copy of the site, in place.

Steam avatars are downloaded at 184x184 (about 11 kB each, 0.8 GiB for the
77,000 on disk). The site never shows one larger than 72 px, so the deploy copy
carries them at 96 px, which is about a quarter of the bytes. The originals in
site/public/assets/avatars are not touched.

Usage: python3 tools/shrink_avatars.py site/dist-deploy/assets/avatars
"""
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
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    folder = sys.argv[1]
    paths = [os.path.join(folder, f) for f in os.listdir(folder) if f.lower().endswith((".jpg", ".jpeg"))]
    before = after = 0
    with ProcessPoolExecutor() as pool:
        for b, a in pool.map(shrink, paths, chunksize=500):
            before += b
            after += a
    print(f"avatars: {len(paths)} files, {before // 1048576} MiB -> {after // 1048576} MiB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
