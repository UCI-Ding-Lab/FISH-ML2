import logging
from dataclasses import dataclass

import cv2
import numpy as np
from skimage.restoration import estimate_sigma

logger = logging.getLogger('fishcore')

# TODO - grayscale to rgb is good for display/inference; helper__hdr2Rgb is good for finetuning ml models - look more into it
def grayscale_to_rgb(grayscale_img) -> np.ndarray:
    img_normalized = cv2.normalize(grayscale_img, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
    img_rgb = cv2.cvtColor(img_normalized, cv2.COLOR_GRAY2RGB)
    brightness_factor = 1
    return np.clip(img_rgb * brightness_factor, 0, 255).astype(np.uint8)

def normalize_to_uint8(img):
    return cv2.normalize(img, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)

def preprocess_nucleus_stack(stack: np.ndarray) -> np.ndarray:
    stack = stack[np.any(stack > 0, axis=(1, 2))]
    zprojected = np.max(stack, axis=0)
    return normalize_to_uint8(zprojected)

def clahe(img, clip_limit=4.0, tile_size=(8, 8)):
    c = cv2.createCLAHE(clipLimit=clip_limit, tileGridSize=tile_size)
    return c.apply(img)

def remove_outliers(img, k=18.0, use_median=False, verbose=False, max_clip_frac=1e-2):
    """
    Clip values that are more than k std-dev (or MAD units) above center.
    Args:
        img: 16-bit numpy array
        k: threshold (e.g. 3σ)
        use_median: if True use median+MAD, else mean+std
    Returns:
        clipped float32 image in [0,1]
    """

    x = img.astype(np.float32)

    if use_median:
        med = np.median(x)
        mad = np.median(np.abs(x - med)) + 1e-6
        sigma = 1.4826 * mad  # robust std estimate
        thresh = med + k * sigma
    else:
        mean = np.mean(x)
        std = np.std(x)
        thresh = mean + k * std

    # ---- Compute how many pixels would be clipped ----
    mask = x > thresh
    clip_frac = mask.mean()  # between 0 and 1

    if verbose:
        logger.debug(
            f"Threshold={thresh:.3f}, "
            f"clip_frac={clip_frac*100:.5f}% (max allowed={max_clip_frac*100:.5f}%)"
        )

    # ---- Decide whether to actually clip ----
    if (clip_frac == 0) or (clip_frac > max_clip_frac):
        # Either nothing to clip, or "too many" pixels above thresh
        # -> treat as no extreme outliers and skip clipping
        if verbose:
            if clip_frac == 0:
                logger.debug("No pixels above threshold — skipping outlier clipping.")
            else:
                logger.debug("Too many pixels above threshold — likely real signal, skipping clipping.")
        x_clipped = x
    else:
        # safe to treat as extreme outliers
        x_clipped = np.minimum(x, thresh)

    # ---- Normalize after clipping (to 0..1) ----
    x_min = x_clipped.min()
    x_max = x_clipped.max()
    x_norm = (x_clipped - x_min) / (x_max - x_min + 1e-6)
    return x_norm

# ---------------------------------------------------------------- cytoplasm preprocessing
# The same steps for every channel (preprocessing experiments 16-20):
#   1. blobs: pixels far brighter than their own slice (cores), plus BLOB_DISTANCE px around them for their glow.
#      Blob pixels are never changed, only left out when the background and the white point are measured.
#   2. the TOP_N sharpest slices (scored outside the blobs), brightest value of each pixel over them.
#   3. background = median of the non-blob pixels, subtracted.
#   4. white point from the non-blob pixels: k = 3 (median + 3 x noise). The GUI always uses k = 3; a percentile
#      white point is kept for the experiment notebooks (experiments 17 and 23-25 compare it with k = 3).
#   5. darkest -> 0, white point -> 255 (brighter pixels, e.g. blobs, stay white), light smoothing, the optional
#      extra blur (off by default; evens out pixel grain so a faint cell body shows as one area), CLAHE.
# Steps 1-2 are slow and done once per image (prepare_cytoplasm_image); steps 3-5 are fast and redone whenever the
# user changes the settings (finish_cytoplasm_image).
BLOB_CORE_K = 50.0        # a core pixel is brighter than its slice's median + this x robust spread
BLOB_DISTANCE = 60        # px around each core that also counts as blob
TOP_N = 8                 # sharpest slices kept for the projection
FOCUS_SMOOTH_SIGMA = 2    # px of smoothing before the focus score, so pixel grain does not count
WHITE_POINT_K = 3.0       # default white point: median + k x noise of the non-blob pixels
EXTRA_BLUR_PX = 4         # Gaussian sigma (px) of the optional extra blur (experiments 23-24: whole-cell masks for 594/647)
PERCENTILE_RANGE = (70.0, 100.0)
CELLPROB_RANGE = (-5.0, 0.0)


@dataclass(frozen=True)
class PreprocessingSettings:
    """Cytoplasm image settings. The Image Preprocessing window changes only `blur` and `cellprob`."""
    white_mode: str = "k"          # "k" = default (k = 3), "percentile" = use `percentile` (experiment notebooks only)
    percentile: float = 90.0       # 70-100, used when white_mode == "percentile"
    cellprob: float = -2.0         # Cellpose cell probability threshold for cytoplasm, 0 to -5
    blur: bool = False             # True = extra EXTRA_BLUR_PX px blur before CLAHE

    def __post_init__(self):
        if self.white_mode not in ("k", "percentile"):
            raise ValueError(f"unknown white point mode {self.white_mode!r}")
        if not isinstance(self.blur, (bool, np.bool_)):
            raise ValueError(f"blur must be True or False, not {self.blur!r}")
        if not PERCENTILE_RANGE[0] <= self.percentile <= PERCENTILE_RANGE[1]:
            raise ValueError(f"percentile must be within {PERCENTILE_RANGE}")
        if not CELLPROB_RANGE[0] <= self.cellprob <= CELLPROB_RANGE[1]:
            raise ValueError(f"cell probability must be within {CELLPROB_RANGE}")

    def describe(self) -> str:
        white = f"k = {WHITE_POINT_K:g} (default)" if self.white_mode == "k" else f"{self.percentile:g}th percentile"
        blur = f", extra blur {EXTRA_BLUR_PX:g} px" if self.blur else ""
        return f"white point {white}{blur}, cell probability {self.cellprob:g}"


DEFAULT_SETTINGS = PreprocessingSettings()


def _nonempty_slices(stack: np.ndarray) -> np.ndarray:
    """The image as a stack of slices, without all-zero slices."""
    stack = np.asarray(stack)
    if stack.ndim == 2:
        return stack[None]
    kept = stack[np.any(stack > 0, axis=(1, 2))]
    return kept if len(kept) else stack[:1]


def find_blobs(stack: np.ndarray, k: float = BLOB_CORE_K, distance: int = BLOB_DISTANCE) -> np.ndarray:
    """Blob cores found in every single slice (where blobs are small and sharp), grown by `distance` px."""
    core = np.zeros(stack.shape[1:], bool)
    for z in stack:
        x = z.astype(np.float32)
        median = float(np.median(x))
        spread = 1.4826 * float(np.median(np.abs(x - median)))
        core |= x > median + k * spread
    if distance > 0 and core.any():
        far = cv2.distanceTransform((~core).astype(np.uint8), cv2.DIST_L2, 5)
        return far <= distance
    return core


def focus_score(img: np.ndarray, keep: np.ndarray = None) -> float:
    """How sharp one slice is over the pixels in `keep`: Laplacian variance of the lightly smoothed slice, divided by
    the slice's mean brightness squared so brighter slices do not win just for being brighter."""
    x = img.astype(np.float64)
    lap = cv2.Laplacian(cv2.GaussianBlur(x, (0, 0), FOCUS_SMOOTH_SIGMA), cv2.CV_64F)
    values, pixels = (lap, x) if keep is None else (lap[keep], x[keep])
    return float(values.var() / max(float(pixels.mean()), 1e-6) ** 2)


def prepare_cytoplasm_image(image: np.ndarray, top_n: int = TOP_N) -> dict:
    """The slow part, once per image: blob mask and the projection of the sharpest slices.
    Returns {"projection": raw values, "blobs": bool mask}."""
    stack = _nonempty_slices(image)
    blobs = find_blobs(stack)
    if len(stack) == 1:
        return {"projection": stack[0], "blobs": blobs}
    keep = ~blobs if blobs.any() and not blobs.all() else None
    scores = np.array([focus_score(s, keep) for s in stack])
    chosen = np.sort(np.argsort(scores)[-top_n:])
    return {"projection": np.max(stack[chosen], axis=0), "blobs": blobs}


def white_point(x: np.ndarray, keep: np.ndarray, settings: PreprocessingSettings = DEFAULT_SETTINGS) -> float:
    """White point from the non-blob pixels: median + k x noise (default) or the chosen percentile."""
    ref = x[keep] if keep.any() else x.ravel()
    if settings.white_mode == "percentile":
        return float(np.percentile(ref, settings.percentile))
    median = float(np.median(ref))
    noise = (float(np.percentile(ref, 75)) - median) / 0.6745
    return median + WHITE_POINT_K * noise


def finish_cytoplasm_image(prepared: dict, settings: PreprocessingSettings = DEFAULT_SETTINGS) -> np.ndarray:
    """The fast part: background -> white point -> 0..255 -> smoothing (+ the optional extra blur) -> CLAHE.
    Returns the uint8 image for Cellpose."""
    keep = ~prepared["blobs"]
    x = prepared["projection"].astype(np.float32)
    x = np.maximum(x - float(np.median(x[keep] if keep.any() else x)), 0)
    white = white_point(x, keep, settings)
    low = float(x.min())
    img = normalize_to_uint8(np.clip((x - low) / (white - low + 1e-6), 0, 1))
    sigma = estimate_sigma(img) + 3.0
    img = cv2.bilateralFilter(img, d=9, sigmaColor=sigma, sigmaSpace=15, borderType=cv2.BORDER_REFLECT_101)
    if settings.blur:
        img = cv2.GaussianBlur(img, (0, 0), EXTRA_BLUR_PX)
    return clahe(img, clip_limit=4.0, tile_size=(8, 8))


def settings_for_channel(settings, channel: str) -> PreprocessingSettings:
    """One channel's settings from either one PreprocessingSettings (all channels) or {channel: settings}."""
    if isinstance(settings, PreprocessingSettings):
        return settings
    chosen = (settings or {}).get(channel)
    return chosen if isinstance(chosen, PreprocessingSettings) else DEFAULT_SETTINGS


def preprocess_cytoplasm_channels(prepared_channels: dict, settings=DEFAULT_SETTINGS) -> dict:
    """
    Finish every prepared channel. {channel: prepared} -> {channel: uint8 image}.
    settings: one PreprocessingSettings for all channels, or {channel: settings} (missing channels use the defaults).
    """
    return {ch: finish_cytoplasm_image(p, settings_for_channel(settings, ch))
            for ch, p in prepared_channels.items() if p is not None}

def compute_contrast(img: np.ndarray) -> float:
    """
    Compute a robust contrast metric: 99th - 50th percentile of the image.
    Returns -1 if img is None.
    """
    if img is None:
        return -1.0
    img = np.asarray(img)
    return float(np.percentile(img, 99) - np.percentile(img, 50))
