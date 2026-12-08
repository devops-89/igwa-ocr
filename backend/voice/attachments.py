"""Validate small still images before sending them to the Live provider."""

from base64 import b64decode
from binascii import Error
from io import BytesIO

from PIL import Image


def jpeg_bytes(encoded: str) -> bytes:
    try:
        raw = b64decode(encoded, validate=True)
        if len(raw) > 40 * 1024:
            raise ValueError
        with Image.open(BytesIO(raw), formats=["JPEG"]) as image:
            if max(image.size) > 1024:
                raise ValueError
            pixels = image.convert("RGB")
            pixels.info.clear()
            output = BytesIO()
            pixels.save(output, format="JPEG", quality=78)
            if output.tell() <= 128 * 1024:
                return output.getvalue()
    except (Error, OSError, ValueError, Image.DecompressionBombError):
        pass
    raise ValueError("Expected a JPEG of at most 40 KiB and 1024 pixels per side")
