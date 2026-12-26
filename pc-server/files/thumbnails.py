"""Miniature di foto e video per la cartella privata. Restano SOLO in memoria: una miniatura salvata su disco
sarebbe una copia leggibile dei file privati fuori dalla cartella scelta."""
import io
import threading
from collections import OrderedDict

IMAGES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
VIDEOS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".3gp", ".m4v"}
SIZES = (256, 1024)
CACHE_LIMIT = 32 * 1024 * 1024

_cache = OrderedDict()
_cache_bytes = 0
_lock = threading.Lock()
_workers = threading.Semaphore(2)     # una cartella piena di video non deve occupare tutto il PC


def _encode(image, size):
    image.thumbnail((size, size))
    if image.mode != "RGB":
        image = image.convert("RGB")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=80)
    return out.getvalue()


def _from_image(path, size):
    from PIL import Image, ImageOps
    with Image.open(path) as image:
        if image.width * image.height > (Image.MAX_IMAGE_PIXELS or 10 ** 8):
            return None
        image.draft("RGB", (size, size))          # i JPEG grandi si decodificano gia' ridotti
        return _encode(ImageOps.exif_transpose(image), size)


def _from_video(path, size):
    import av
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        if container.duration and container.duration > 2 * av.time_base:
            container.seek(av.time_base)          # il primo fotogramma spesso e' nero
        for frame in container.decode(stream):
            return _encode(frame.to_image(), size)
    return None


def thumbnail(path, size=256):
    """JPEG della miniatura, o None se il file non ha un'anteprima (tipo diverso o file rovinato)."""
    global _cache_bytes
    size = size if size in SIZES else SIZES[0]
    suffix = path.suffix.lower()
    make = _from_image if suffix in IMAGES else _from_video if suffix in VIDEOS else None
    if make is None:
        return None
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size, size)
        with _lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        with _workers:
            data = make(path, size)
    except Exception:
        return None
    if data:
        with _lock:
            if key not in _cache:
                _cache[key] = data
                _cache_bytes += len(data)
                while _cache_bytes > CACHE_LIMIT:
                    _cache_bytes -= len(_cache.popitem(last=False)[1])
    return data
