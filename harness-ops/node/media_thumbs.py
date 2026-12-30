"""Small copies of pictures for previews: about 480 px on the long side, made once and kept on disk.

A copy is named by the original's content hash, so a job output and an attachment with the same bytes share
one, and a changed original gets a new one. The original download is never touched."""
import io
import os
import uuid

from artifact_io import SafeRoot, describe_file

SIDE = 480
FOLDER = "_thumbs"
KINDS = ((".jpg", "image/jpeg"), (".png", "image/png"))


def small(data_root, blob, info, sha_cache=None, cache_lock=None):
    """Open the small copy of `blob` (described by `info`), making it on first use, as (file, info, mime).

    None means show the original: Pillow is not installed, the bytes are not a PNG, JPEG or WebP picture,
    the picture is already small and lightweight, or the copy could not be written."""
    try:
        from PIL import Image
    except ImportError:
        return None
    root = SafeRoot(data_root)
    try:
        base = f"{FOLDER}/{info['sha256']}-{SIDE}"
        for extension, mime in KINDS:
            try:
                return _opened(root, base + extension, mime, sha_cache=sha_cache, cache_lock=cache_lock)
            except FileNotFoundError:
                pass
        made = _shrink(Image, blob, info["size"])
        if made is None:
            return None
        data, (extension, mime) = made
        try:
            root.mkdir(FOLDER)
            temporary = f"{FOLDER}/.{uuid.uuid4().hex}.tmp"
            with root.create_file(temporary) as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            root.replace(temporary, base + extension)
        except OSError:
            return None
        return _opened(root, base + extension, mime, sha_cache=sha_cache, cache_lock=cache_lock)
    finally:
        root.close()


def _opened(root, rel, mime, sha_cache=None, cache_lock=None):
    stream = root.open_file(rel)
    try:
        meta = describe_file(stream, sha_cache, cache_lock) if (sha_cache is not None and cache_lock is not None) else describe_file(stream)
        return stream, {"kind": "file", "path": rel.rsplit("/", 1)[-1], **meta}, mime
    except BaseException:
        stream.close()
        raise


def _has_transparency(picture):
    if picture.mode in ("RGBA", "LA"):
        lo, _hi = picture.getchannel("A").getextrema()
        return lo < 255
    if picture.mode == "PA" or "transparency" in picture.info:
        lo, _hi = picture.convert("RGBA").getchannel("A").getextrema()
        return lo < 255
    return False


def _shrink(Image, blob, length):
    blob.seek(0)
    try:
        with Image.open(blob) as picture:
            if picture.format not in ("PNG", "JPEG", "WEBP"):
                return None
            # Detail crops can be smaller than SIDE but still cost 180 KB as PNG.
            # Preserve tiny originals, already compressed formats and transparency.
            crop = max(picture.size) <= SIDE
            if crop:
                if picture.format != "PNG" or length <= 24 * 1024:
                    return None
            else:
                picture.thumbnail((SIDE, SIDE))
            clear = _has_transparency(picture)
            if crop and clear:
                return None
            out = io.BytesIO()
            if clear:
                picture.convert("RGBA").save(out, "PNG", optimize=True)
            else:
                picture.convert("RGB").save(out, "JPEG", quality=82, optimize=True)
            if crop and out.tell() >= length:
                return None
            return out.getvalue(), KINDS[1] if clear else KINDS[0]
    except Exception:  # noqa: BLE001 — anything Pillow cannot read is shown as the original
        return None
    finally:
        blob.seek(0)
