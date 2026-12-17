"""Make an image as small as what it is for allows — one door for all of them.

Every place that stores or embeds a photo runs the same steps: open it
(HEIC from an iPhone included), stand it up from its EXIF orientation,
deal with transparency, scale it to a long edge, encode it. What differs
is only what the image is for, so a caller names that — a Profile — and
never passes numbers of its own:

  WEB       product, blog and review photos: AVIF, light enough for a
            storefront page.
  DOCUMENT  cargo receipts and files hung off CRM records: JPEG, which
            every browser and mail client opens, sized so small print
            stays legible, and turned so its text reads the right way up
            (see _text_turn).
  PRINT     photos embedded in the catalog PDF: print resolution for the
            largest frame in the layout.

A new place that takes images picks one of these, or adds a profile
here — not a copy of the steps. A PDF's photos are made for a profile
by erp.pdf_optimizer.optimize_pdf.

    from erp.image_optimizer import DOCUMENT, optimize_image
    stored = optimize_image(upload, DOCUMENT) or upload

The answer is one of three things:

  an OptimizedImage  store this instead: smaller, upright (by EXIF, and
                     by its text for a profile that reads it), in the
                     profile's format, named <stem>.<ext>.
  the input itself   it already is that, as light as the profile asks;
                     it is rewound and handed back untouched.
  None               nothing this profile can make of it — not an image
                     Pillow reads (a PDF, a damaged file), an animated
                     one a still format would cut to its first frame,
                     or the encoder is missing. The input is rewound;
                     keep it as it came, or refuse it.
"""
import io
import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Profile:
    name: str
    format: str            # Pillow format: "AVIF" or "JPEG"
    max_edge: int          # longest side, in pixels
    quality: int           # first encode
    # An original already in `format`, within `max_edge`, upright and no
    # heavier than this is kept as it came. An encode heavier than this
    # steps the quality down by 10 until it fits or reaches `min_quality`.
    target_kb: int | None = None
    min_quality: int | None = None
    # What happens to an image with an alpha channel:
    #   "keep"   encoded with it (AVIF holds alpha)
    #   "white"  laid onto white, as it would print
    #   "png"    saved as a PNG instead, so the cut-out survives
    transparency: str = "white"
    # Turn the photo so its text reads the right way up. For paper photos
    # whose EXIF tag was lost or never matched how the phone was held.
    upright_text: bool = False


# 2000 px: the storefront's hover zoom shows the photo at 2.5x, which a
# 1500 px file renders soft. 350 KB is what a 2000 px photo needs
# (STOREFRONT_IMAGE_RULES.md: 150-350 KB).
WEB = Profile("web", "AVIF", max_edge=2000, quality=80,
              target_kb=350, min_quality=40, transparency="keep")
DOCUMENT = Profile("document", "JPEG", max_edge=2400, quality=82,
                   target_kb=700, upright_text=True)
# The largest frame in the catalog is 62 mm wide: ~730 px at 300 dpi, so
# 1200 leaves headroom for bigger frames without bloating the PDF.
PRINT = Profile("print", "JPEG", max_edge=1200, quality=85,
                transparency="png")
# A line's photo on a printed order is under 1 cm square: 240 px is
# sharp at 300 dpi and a few KB, so a long order stays a light PDF.
PRINT_THUMB = Profile("print_thumb", "JPEG", max_edge=240, quality=82)

EXTENSIONS = {"AVIF": ".avif", "JPEG": ".jpg", "PNG": ".png"}
CONTENT_TYPES = {"AVIF": "image/avif", "JPEG": "image/jpeg", "PNG": "image/png"}


class OptimizedImage(io.BytesIO):
    """The encoded image, standing in for the uploaded file."""

    def __init__(self, data, name, fmt):
        super().__init__(data)
        self.name = name
        self.content_type = CONTENT_TYPES[fmt]
        self.size = len(data)


_codecs_registered = False


def _register_codecs():
    """HEIC and AVIF in Pillow — each plugin registers itself on import."""
    global _codecs_registered
    if _codecs_registered:
        return
    _codecs_registered = True
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        logger.warning("[image_optimizer] pillow-heif missing; HEIC photos stay as uploaded")
    try:
        import pillow_avif  # noqa: F401 — not needed on Pillow >= 11.3
    except ImportError:
        pass


def _has_alpha(img):
    return (img.mode in ("RGBA", "LA", "PA")
            or (img.mode == "P" and "transparency" in img.info))


def _size_of(file):
    size = getattr(file, "size", None)
    if size is None:
        pos = file.tell()
        file.seek(0, os.SEEK_END)
        size = file.tell()
        file.seek(pos)
    return size or 0


# Reading the text at each quarter turn: a turn wins only when it reads at
# least this many words, and more than twice the words the photo reads as
# it stands. On real cargo receipts a sideways slip read 30-56 words turned
# and at most 4 as it stood; an upright one never let another turn read
# more than 11 against its own 75. Too little text (a handwritten slip, a
# label) reads nothing either way, and the photo stays as it came.
_TEXT_MIN_WORDS = 8
_TEXT_MARGIN = 2
# A photo that reads this many words as it stands is upright: the other
# turns are not read. Sideways and upside-down slips read 0-4 words as
# they stood; most printed receipts read 30+.
_TEXT_CLEARLY_UPRIGHT = 20
# Long edge the text is read at. Smaller is faster but loses small print:
# at 1200 px and below a sideways S.K. Cargo slip was no longer found.
_TEXT_READ_EDGE = 1600
_tesseract_missing_logged = False


def _readable_words(img):
    """How many words Tesseract reads with confidence in `img` (mode "L"),
    or None when it cannot read at all (not installed, failed, timed out)."""
    global _tesseract_missing_logged
    import shutil
    import subprocess

    binary = shutil.which("tesseract")
    if not binary:
        if not _tesseract_missing_logged:
            _tesseract_missing_logged = True
            logger.warning("[image_optimizer] tesseract missing; document photos are not turned by their text")
        return None
    # Raw greyscale (PGM): nothing encoded, so a photo kept as it came is
    # still never encoded at all.
    pgm = b"P5\n%d %d\n255\n" % img.size + img.tobytes()
    try:
        # --psm 11: scattered text, as on a slip photographed on a table.
        run = subprocess.run([binary, "stdin", "stdout", "--psm", "11", "--dpi", "300", "tsv"],
                             input=pgm, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("[image_optimizer] tesseract failed: %s", exc)
        return None
    if run.returncode:
        return None
    words = 0
    for line in run.stdout.decode("utf-8", "replace").splitlines()[1:]:
        cells = line.split("\t")
        if len(cells) != 12:
            continue
        try:
            confidence = float(cells[10])
        except ValueError:
            continue
        # Three letters or digits: a stray mark read as "l" or "." is not a word.
        if confidence >= 70 and sum(c.isalnum() for c in cells[11]) >= 3:
            words += 1
    return words


def _text_turn(img):
    """The quarter turn (degrees counter-clockwise, as Image.rotate takes
    it) that makes the text in `img` read the right way up; 0 when it
    already does, or when there is too little text to tell."""
    from concurrent.futures import ThreadPoolExecutor
    from PIL import Image

    sample = img.convert("L")
    sample.thumbnail((_TEXT_READ_EDGE, _TEXT_READ_EDGE), Image.LANCZOS)
    as_it_stands = _words_after_turn(sample, 0)
    if as_it_stands is None or as_it_stands >= _TEXT_CLEARLY_UPRIGHT:
        return 0
    # The three other turns at once: each read is its own tesseract process.
    turns = (90, 180, 270)
    with ThreadPoolExecutor(len(turns)) as pool:
        read = dict(zip(turns, pool.map(lambda t: _words_after_turn(sample, t), turns)))
    if None in read.values():
        return 0
    best_turn = max(turns, key=lambda t: (read[t], -t))
    best_words = read[best_turn]
    if best_words < _TEXT_MIN_WORDS or best_words <= _TEXT_MARGIN * as_it_stands:
        return 0
    return best_turn


def _words_after_turn(sample, turn):
    """_readable_words of `sample` turned `turn` degrees counter-clockwise."""
    return _readable_words(sample.rotate(turn, expand=True) if turn else sample)


def optimize_image(file, profile, crop=None):
    """`file` (an upload, a file object or bytes) made for `profile`.

    `crop` is the part of the photo to keep, as (left, top, width, height)
    in fractions of the upright photo — the square a person picked on the
    product page (see parse_crop). It is cut from the original in this one
    encode, so the photo isn't compressed twice.

    See the module docstring for the three possible answers.
    """
    source = io.BytesIO(file) if isinstance(file, (bytes, bytearray)) else file
    original_size = _size_of(source)
    try:
        from PIL import Image, ImageOps
        _register_codecs()

        source.seek(0)
        img = Image.open(source)
        if getattr(img, "is_animated", False):
            return None
        original_format = img.format
        alpha = _has_alpha(img)
        fmt = "PNG" if alpha and profile.transparency == "png" else profile.format

        lying = img.getexif().get(0x0112, 1) != 1  # EXIF says it is on its side
        turn = 0
        if profile.upright_text and not crop:
            img = ImageOps.exif_transpose(img)
            turn = _text_turn(img)

        if (not crop and not turn and profile.target_kb and original_format == fmt
                and img.mode in ("RGB", "RGBA")
                and max(img.size) <= profile.max_edge
                and original_size <= profile.target_kb * 1024
                and not lying):
            return file

        img = ImageOps.exif_transpose(img)  # a no-op if already stood up above
        if turn:
            img = img.rotate(turn, expand=True)
        if crop:
            w, h = img.size
            left, top, cw, ch = crop
            img = img.crop((round(left * w), round(top * h),
                            round((left + cw) * w), round((top + ch) * h)))
        if alpha and profile.transparency == "white":
            img = img.convert("RGBA")
            flat = Image.new("RGB", img.size, "white")
            flat.paste(img, mask=img.getchannel("A"))
            img = flat
        elif alpha:
            img = img.convert("RGBA")
        else:
            img = img.convert("RGB")
        if max(img.size) > profile.max_edge:
            img.thumbnail((profile.max_edge, profile.max_edge), Image.LANCZOS)

        quality = profile.quality
        while True:
            out = io.BytesIO()
            if fmt == "PNG":
                img.save(out, format="PNG", optimize=True)
            elif fmt == "JPEG":
                img.save(out, format="JPEG", quality=quality,
                         optimize=True, progressive=True)
            else:
                img.save(out, format=fmt, quality=quality)
            data = out.getvalue()
            if (fmt == "PNG" or not profile.target_kb or not profile.min_quality
                    or len(data) <= profile.target_kb * 1024
                    or quality - 10 < profile.min_quality):
                break
            quality -= 10
    except Exception as exc:
        logger.info("[image_optimizer] %s left as it came (%s): %s",
                    getattr(file, "name", "image"), profile.name, exc)
        return None
    finally:
        try:
            source.seek(0)
        except Exception:
            pass

    # Re-encoding something already in this format that comes out no
    # smaller only loses detail (unless it was cut or turned: then it is a
    # new photo).
    if not crop and not turn and original_format == fmt and len(data) >= original_size:
        return file

    stem = os.path.splitext(os.path.basename(getattr(file, "name", "") or "image"))[0]
    logger.info("[image_optimizer] %s → %s%s (%s, %d KB → %d KB, quality %s)",
                getattr(file, "name", "image"), stem, EXTENSIONS[fmt], profile.name,
                original_size // 1024, len(data) // 1024, quality)
    return OptimizedImage(data, f"{stem}{EXTENSIONS[fmt]}", fmt)


def parse_crop(text):
    """The part of a photo to keep, from "left,top,width,height" in
    fractions (what the product page's crop window sends), or None when
    there is none or it makes no sense."""
    try:
        left, top, width, height = (float(v) for v in (text or "").split(","))
    except ValueError:
        return None
    eps = 1e-6
    if (width <= 0 or height <= 0 or left < -eps or top < -eps
            or left + width > 1 + eps or top + height > 1 + eps):
        return None
    clamp = lambda v: min(max(v, 0.0), 1.0)
    return clamp(left), clamp(top), clamp(width), clamp(height)
