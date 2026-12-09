"""Convert TIFF / TIF / PS / EPS / AI (and PDF, PNG, BMP, GIF, WEBP, JPG) to high-density JPG.

Raster files (TIFF ...) are resampled to the target density or just re-tagged; vector files (AI, PS, EPS,
PDF) are drawn directly at the target density, so every extra pixel is real detail, not interpolation.
"""
from __future__ import annotations

import io
import shutil
import subprocess
import tempfile
from pathlib import Path

import pymupdf
from PIL import Image, ImageCms, ImageOps, ImageSequence

Image.MAX_IMAGE_PIXELS = None  # big scans are the point of this tool
MAX_SIDE = 65500               # JPEG cannot be wider/taller than 65535
MAX_PIXELS = 600_000_000       # safety cap (about 1.8 GB of RGB in memory)
RASTER = {".tif", ".tiff", ".png", ".bmp", ".gif", ".webp", ".jpg", ".jpeg"}
VECTOR_PDF = {".ai", ".pdf"}
POSTSCRIPT = {".ps", ".eps"}
SUPPORTED = RASTER | VECTOR_PDF | POSTSCRIPT
_SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))


class ConvertError(Exception):
    pass


def ghostscript() -> str | None:
    return shutil.which("gs")


def _fit(w: int, h: int) -> tuple[float, bool]:
    """Scale (<= 1) that keeps an image inside the JPEG and memory limits."""
    k = min(1.0, MAX_SIDE / max(w, h), (MAX_PIXELS / (w * h)) ** 0.5)
    return k, k < 1.0


def _to_rgb(im: Image.Image) -> Image.Image:
    """Any Pillow mode -> 8-bit RGB (alpha on white, CMYK through its own profile, 16-bit scaled)."""
    im = ImageOps.exif_transpose(im)
    mode = im.mode
    if mode.startswith("I;16"):
        im = im.point(lambda v: v * (1 / 256)).convert("L")
    elif mode in ("I", "F"):
        import numpy as np
        a = np.asarray(im, dtype="float64")
        lo, hi = float(a.min()), float(a.max())
        im = Image.fromarray(((a - lo) / ((hi - lo) or 1) * 255).astype("uint8"), "L")
    elif mode in ("LA", "PA", "RGBA", "RGBa", "La"):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    elif mode == "P" and "transparency" in im.info:
        return _to_rgb(im.convert("RGBA"))
    if im.mode == "CMYK" and im.info.get("icc_profile"):
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(im.info["icc_profile"]))
            return ImageCms.profileToProfile(im, src, _SRGB, outputMode="RGB")
        except Exception:
            pass
    return im.convert("RGB")


def _density(im: Image.Image) -> float | None:
    d = im.info.get("dpi")
    if d and d[0] and d[0] > 1:
        return float(d[0])
    return None


def _raster_frames(path: Path, all_pages: bool):
    with Image.open(path) as src:
        frames = ImageSequence.Iterator(src) if all_pages and getattr(src, "n_frames", 1) > 1 else [src]
        for n, fr in enumerate(frames, 1):
            fr.load()
            yield n, fr.copy(), _density(fr) or _density(src)


def _vector_pdf(path: Path, dpi: int, all_pages: bool):
    try:
        doc = pymupdf.open(str(path), filetype="pdf")
    except Exception as e:
        raise ConvertError("This file is not PDF-compatible (older Illustrator or PostScript data). "
                           "Install Ghostscript, or re-save it from Illustrator with 'Create PDF Compatible File'.") from e
    pages = range(doc.page_count) if all_pages else range(min(1, doc.page_count))
    for n in pages:
        pg = doc[n]
        z = dpi / 72
        k, _ = _fit(round(pg.rect.width * z), round(pg.rect.height * z))
        pix = pg.get_pixmap(matrix=pymupdf.Matrix(z * k, z * k), alpha=False, colorspace=pymupdf.csRGB)
        yield n + 1, Image.frombytes("RGB", (pix.width, pix.height), pix.samples), dpi * k


def _postscript(path: Path, dpi: int, all_pages: bool):
    gs = ghostscript()
    if not gs:
        raise ConvertError("PS / EPS needs Ghostscript. Install it once with:  brew install ghostscript")
    with tempfile.TemporaryDirectory() as td:
        cmd = [gs, "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=png16m", f"-r{dpi}",
               "-dTextAlphaBits=4", "-dGraphicsAlphaBits=4", "-dEPSCrop",
               f"-sOutputFile={td}/p%04d.png"]
        if not all_pages:
            cmd += ["-dFirstPage=1", "-dLastPage=1"]
        r = subprocess.run(cmd + [str(path)], capture_output=True, text=True, timeout=900)
        outs = sorted(Path(td).glob("p*.png"))
        if not outs:
            raise ConvertError("Ghostscript could not read this file: " + (r.stderr or r.stdout).strip()[-200:])
        for n, f in enumerate(outs, 1):
            with Image.open(f) as im:
                im.load()
                yield n, im.copy(), float(dpi)


def convert(src: str | Path, out_dir: str | Path, dpi: int = 300, quality: int = 95,
            resample: bool = True, all_pages: bool = False, assume_dpi: int = 0) -> list[dict]:
    """Convert one file; returns one result dict per JPG written (several for a multi-page file)."""
    src, out_dir = Path(src), Path(out_dir)
    ext = src.suffix.lower()
    if ext not in SUPPORTED:
        raise ConvertError(f"Unsupported file type '{ext}'.")
    dpi, quality = max(1, min(int(dpi), 4800)), max(1, min(int(quality), 100))
    if ext in VECTOR_PDF:
        try:
            frames = list(_vector_pdf(src, dpi, all_pages))
        except ConvertError:
            if ext == ".ai" and ghostscript():
                frames = list(_postscript(src, dpi, all_pages))
            else:
                raise
    elif ext in POSTSCRIPT:
        frames = list(_postscript(src, dpi, all_pages))
    else:
        frames = list(_raster_frames(src, all_pages))
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for n, im, src_dpi in frames:
        notes = []
        if ext in RASTER and resample and not src_dpi and assume_dpi:
            src_dpi = float(assume_dpi)
            notes.append(f"no density stored, assumed {assume_dpi} dpi")
        im = _to_rgb(im)
        if ext in RASTER:
            if resample and src_dpi and dpi > src_dpi * 1.005:
                k = dpi / src_dpi
                kk, capped = _fit(round(im.width * k), round(im.height * k))
                k *= kk
                im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
                notes.append(f"resampled {src_dpi:.0f} to {dpi * kk:.0f} dpi" + (" (size limit reached)" if capped else ""))
            elif resample and not src_dpi:
                notes.append("source density unknown: pixels kept, density tag set")
        stem = src.stem if len(frames) == 1 else f"{src.stem}_p{n}"
        out = out_dir / f"{stem}.jpg"
        i = 1
        while out.exists():
            out = out_dir / f"{stem}_{i}.jpg"
            i += 1
        im.save(out, "JPEG", quality=quality, subsampling=0, optimize=True, dpi=(dpi, dpi),
                icc_profile=_SRGB.tobytes())
        results.append({"name": out.name, "width": im.width, "height": im.height, "dpi": dpi,
                        "bytes": out.stat().st_size, "note": "; ".join(notes)})
    return results
