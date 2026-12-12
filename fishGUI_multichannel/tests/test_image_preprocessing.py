from unittest.mock import patch

import cv2
import numpy as np
import pytest

from fishGUI_multichannel.utils import image_preprocessing as ip
from fishGUI_multichannel.utils.image_preprocessing import (
    BLOB_DISTANCE,
    DEFAULT_SETTINGS,
    EXTRA_BLUR_PX,
    WHITE_POINT_K,
    PreprocessingSettings,
    find_blobs,
    finish_cytoplasm_image,
    prepare_cytoplasm_image,
    preprocess_cytoplasm_channels,
    white_point,
)


@pytest.fixture
def background_stack():
    """Ten slices of an empty field of view: background at 150 with noise 10."""
    return np.random.default_rng(0).normal(150, 10, (10, 256, 256)).clip(0).astype(np.uint16)


def with_blob(stack, value=60000, center=(128, 128), radius=4):
    """The stack with one small, very bright blob in every slice."""
    stack = stack.copy()
    yy, xx = np.ogrid[:stack.shape[1], :stack.shape[2]]
    stack[:, (yy - center[0]) ** 2 + (xx - center[1]) ** 2 <= radius ** 2] = value
    return stack


def test_defaults_are_k3_white_point_no_extra_blur_and_cell_probability_minus_2():
    assert DEFAULT_SETTINGS.white_mode == "k"
    assert DEFAULT_SETTINGS.blur is False
    assert DEFAULT_SETTINGS.cellprob == -2.0


@pytest.mark.parametrize("changes", [{"white_mode": "auto"}, {"percentile": 69}, {"percentile": 101},
                                     {"cellprob": 0.5}, {"cellprob": -5.5}, {"blur": 4}, {"blur": "yes"}])
def test_settings_outside_the_allowed_ranges_are_refused(changes):
    with pytest.raises(ValueError):
        PreprocessingSettings(**changes)


def test_a_blob_is_marked_with_its_glow_border(background_stack):
    """The blob core plus BLOB_DISTANCE px around it is marked; far away nothing is"""
    blobs = find_blobs(with_blob(background_stack))

    assert blobs[128, 128]
    assert blobs[128, 128 + 4 + BLOB_DISTANCE - 2]
    assert not blobs[128, 128 + 4 + BLOB_DISTANCE + 5]
    assert not blobs[10, 10]


def test_an_empty_field_has_no_blobs(background_stack):
    assert not find_blobs(background_stack).any()


def test_white_point_k3_is_background_plus_3_noise():
    x = np.random.default_rng(1).normal(150, 10, (256, 256)).astype(np.float32)
    keep = np.ones(x.shape, bool)

    assert white_point(x, keep) == pytest.approx(150 + WHITE_POINT_K * 10, abs=1.5)


def test_white_point_percentile_is_that_percentile_of_the_non_blob_pixels():
    x = np.arange(100, dtype=np.float32).reshape(10, 10)
    keep = np.ones(x.shape, bool)
    keep[9] = False  # the brightest row is a blob: left out

    assert white_point(x, keep, PreprocessingSettings("percentile", 90)) == pytest.approx(np.percentile(np.arange(90), 90))


def test_a_blob_does_not_move_the_white_point(background_stack):
    """Blob pixels are left out, so the cells (here: background) decide what becomes white"""
    plain = finish_cytoplasm_image(prepare_cytoplasm_image(background_stack))
    blobbed = finish_cytoplasm_image(prepare_cytoplasm_image(with_blob(background_stack)))

    far_away = (slice(0, 40), slice(0, 40))
    assert np.median(blobbed[far_away]) == pytest.approx(np.median(plain[far_away]), abs=3)


def test_blob_pixels_are_kept_not_filled(background_stack):
    """The blob itself stays in the image (white), it is only left out of the measurements"""
    image = finish_cytoplasm_image(prepare_cytoplasm_image(with_blob(background_stack)))

    assert image[128, 128] == 255


def test_a_lower_percentile_gives_a_brighter_image(background_stack):
    prepared = prepare_cytoplasm_image(background_stack)

    p90 = finish_cytoplasm_image(prepared, PreprocessingSettings("percentile", 90))
    p70 = finish_cytoplasm_image(prepared, PreprocessingSettings("percentile", 70))

    assert p70.mean() > p90.mean()


def grain(image):
    """Pixel grain: mean brightness difference between neighbouring pixels."""
    return float(np.abs(np.diff(image.astype(np.float32), axis=1)).mean())


def test_the_extra_blur_is_off_by_default_and_evens_out_the_grain(background_stack):
    prepared = prepare_cytoplasm_image(background_stack)

    default = finish_cytoplasm_image(prepared)
    off = finish_cytoplasm_image(prepared, PreprocessingSettings(blur=False))
    on = finish_cytoplasm_image(prepared, PreprocessingSettings(blur=True))

    assert np.array_equal(off, default)
    assert on.dtype == np.uint8 and on.shape == default.shape
    assert grain(on) < grain(default) / 2


def test_the_extra_blur_comes_after_the_light_smoothing_and_before_clahe(background_stack):
    prepared = prepare_cytoplasm_image(background_stack)
    blurred = []
    real_blur = cv2.GaussianBlur

    def spy(img, *args, **kwargs):
        blurred.append(img.copy())
        return real_blur(img, *args, **kwargs)

    with patch.object(ip.cv2, "GaussianBlur", side_effect=spy), \
            patch.object(ip, "clahe", side_effect=ip.clahe) as clahe:
        finish_cytoplasm_image(prepared, PreprocessingSettings(blur=True))

    assert len(blurred) == 1 and blurred[0].dtype == np.uint8  # the 0-255 image after the bilateral filter
    assert grain(clahe.call_args.args[0]) < grain(blurred[0])   # CLAHE gets the blurred image


def test_the_settings_text_mentions_the_extra_blur_only_when_it_is_on():
    assert "blur" not in DEFAULT_SETTINGS.describe()
    assert f"extra blur {EXTRA_BLUR_PX} px" in PreprocessingSettings(blur=True).describe()


def test_prepare_keeps_raw_values_and_accepts_a_single_slice(background_stack):
    prepared = prepare_cytoplasm_image(background_stack[0])

    assert prepared["projection"].dtype == np.uint16
    assert prepared["projection"].shape == prepared["blobs"].shape == (256, 256)


def test_every_channel_reaches_cellpose_as_an_8_bit_image_with_the_same_steps(background_stack):
    """647, other known channels and unknown channel names are all processed the same way"""
    prepared = prepare_cytoplasm_image(background_stack)

    processed = preprocess_cytoplasm_channels({"647": prepared, "594": prepared, "999": prepared, "none": None})

    assert set(processed) == {"647", "594", "999"}
    for image in processed.values():
        assert image.dtype == np.uint8
        assert image.shape == (256, 256)
        assert np.array_equal(image, processed["647"])
