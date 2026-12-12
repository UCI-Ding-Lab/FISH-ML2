from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from fishGUI_multichannel.gui.abstract import abstract
from fishGUI_multichannel.gui.preprocessing_window import changed_channels, resegment_targets, settings_change_images
from fishGUI_multichannel.services.segmentation import run_cytoplasm_segmentation
from fishGUI_multichannel.services.session_manager import SessionManager
from fishGUI_multichannel.tests.test_segmentation_errors import RunNowExecutor, RunNowThread
from fishGUI_multichannel.utils.image_preprocessing import (
    DEFAULT_SETTINGS,
    PreprocessingSettings,
    preprocess_cytoplasm_channels,
    settings_for_channel,
)


def segment_with(gui, channels, selected="488"):
    gui.getCytoplasmBackend.return_value.predict_cytoplasm.return_value = np.zeros((4, 4), np.uint16)
    run_cytoplasm_segmentation(np.full((4, 4), 7.0), channels, gui, selected)
    return gui.getCytoplasmBackend.return_value.predict_cytoplasm.call_args


def test_cellpose_gets_dapi_the_channel_and_the_helper_channel():
    """The third input is the highest-contrast other channel (the helper)"""
    gui = MagicMock()
    gui.getPreprocessingSettings.return_value = DEFAULT_SETTINGS
    helper = np.tile(np.array([0.0, 9.0]), (4, 2))  # has contrast
    channels = {"488": np.full((4, 4), 1.0), "647": helper, "594": np.full((4, 4), 3.0)}

    model_input = segment_with(gui, channels).args[0]

    assert np.all(model_input[..., 0] == 7)
    assert np.all(model_input[..., 1] == 1)
    assert np.array_equal(model_input[..., 2], helper)


def test_a_frame_with_one_cytoplasm_channel_gets_a_blank_third_input():
    gui = MagicMock()
    gui.getPreprocessingSettings.return_value = DEFAULT_SETTINGS

    model_input = segment_with(gui, {"488": np.full((4, 4), 1.0)}).args[0]

    assert np.all(model_input[..., 2] == 0)


def test_each_channel_is_segmented_with_its_own_cell_probability():
    gui = MagicMock()
    per_channel = {"488": PreprocessingSettings(cellprob=-1), "647": PreprocessingSettings(cellprob=-3.5)}
    gui.getPreprocessingSettings.side_effect = lambda ch: per_channel[ch]
    channels = {"488": np.ones((4, 4)), "647": np.ones((4, 4))}

    assert segment_with(gui, channels, "647").kwargs["cellprob_threshold"] == -3.5
    assert segment_with(gui, channels, "488").kwargs["cellprob_threshold"] == -1


def test_the_default_cell_probability_is_used_when_the_gui_has_no_settings():
    gui = MagicMock()
    gui.getPreprocessingSettings.return_value = None

    call = segment_with(gui, {"488": np.ones((4, 4))})

    assert call.kwargs["cellprob_threshold"] == DEFAULT_SETTINGS.cellprob


@pytest.mark.parametrize("old, new, changed", [
    (PreprocessingSettings(), PreprocessingSettings(cellprob=-4), False),                       # cell probability only
    (PreprocessingSettings(), PreprocessingSettings(percentile=80), False),                     # percentile unused in k mode
    (PreprocessingSettings(), PreprocessingSettings("percentile", 90), True),
    (PreprocessingSettings("percentile", 90), PreprocessingSettings("percentile", 85), True),
    (PreprocessingSettings("percentile", 90), PreprocessingSettings("percentile", 90, -1), False),
    (PreprocessingSettings(), PreprocessingSettings(blur=True), True),                         # extra blur on
    (PreprocessingSettings("percentile", 90, blur=True), PreprocessingSettings("percentile", 90), True),  # and off
    (PreprocessingSettings(blur=True), PreprocessingSettings(cellprob=-4, blur=True), False),
])
def test_only_white_point_and_blur_changes_reprocess_the_images(old, new, changed):
    assert settings_change_images(old, new) is changed


def test_settings_for_a_channel_fall_back_to_the_defaults():
    p90 = PreprocessingSettings("percentile", 90)

    assert settings_for_channel({"594": p90}, "594") == p90
    assert settings_for_channel({"594": p90}, "647") == DEFAULT_SETTINGS
    assert settings_for_channel(p90, "647") == p90  # one settings object = every channel


def test_one_channels_settings_do_not_change_another_channels_image():
    rng = np.random.default_rng(0)
    prepared = {"projection": rng.normal(150, 10, (64, 64)).clip(0).astype(np.uint16), "blobs": np.zeros((64, 64), bool)}

    default = preprocess_cytoplasm_channels({"594": prepared, "647": prepared})
    mixed = preprocess_cytoplasm_channels({"594": prepared, "647": prepared},
                                          {"594": PreprocessingSettings("percentile", 70)})

    assert np.array_equal(mixed["647"], default["647"])
    assert not np.array_equal(mixed["594"], default["594"])


def test_the_window_reports_only_the_channels_the_user_changed():
    saved = {"488": DEFAULT_SETTINGS, "594": DEFAULT_SETTINGS, "647": DEFAULT_SETTINGS}
    draft = dict(saved, **{"594": PreprocessingSettings("percentile", 90)})

    assert changed_channels(saved, draft) == {"594": PreprocessingSettings("percentile", 90)}


def test_reprocessing_redoes_only_the_changed_channels():
    frame = abstract.__new__(abstract)
    frame._abstract__prepared_cyto = {"594": "prepared 594", "647": "prepared 647"}
    frame._abstract__img_np_cyto = {"594": "old 594", "647": "old 647"}
    frame.update_thumbnail = MagicMock()
    p90 = PreprocessingSettings("percentile", 90)

    with patch("fishGUI_multichannel.gui.abstract.preprocess_cytoplasm_channels",
               return_value={"594": "new 594"}) as finish:
        frame.reprocess_cytoplasm({"594": p90})

    finish.assert_called_once_with({"594": "prepared 594"}, {"594": p90})
    assert frame._abstract__img_np_cyto == {"594": "new 594", "647": "old 647"}


def _frame_with_masks(masked_channels, available=("488", "594", "647"), crossed_out=False):
    frame = MagicMock(spec=abstract)
    frame.available_channels = list(available)
    frame.get_segments.side_effect = lambda ch: ["mask"] if ch in masked_channels else []
    frame.sample_id = 1
    frame.selected_channel = available[0]
    frame.selected = not crossed_out  # False = crossed out with Select Frames
    return frame


def _resegment(gui, pool, channels, frames=None):
    """Run SessionManager.resegment_channels at once; returns ({frame: channels}, frame count, the calls)."""
    gui.getRoot.return_value.after.side_effect = lambda _delay, callback: callback()
    with patch.object(SessionManager, "getPool", return_value=pool), \
         patch("fishGUI_multichannel.services.session_manager.ThreadPoolExecutor", RunNowExecutor), \
         patch("fishGUI_multichannel.services.session_manager.threading.Thread", RunNowThread), \
         patch.object(SessionManager, "_segment_each") as segment_each:
        count = SessionManager.resegment_channels(gui, channels, frames)
    return {call.args[0]: call.args[3] for call in segment_each.call_args_list}, count, segment_each.call_args_list


def test_resegmenting_redoes_the_chosen_channels_in_the_given_frames_even_without_masks():
    both = _frame_with_masks({"594", "647", "488"})
    no_masks = _frame_with_masks(set())
    only_488 = _frame_with_masks(set(), available=("488",))
    not_given = _frame_with_masks({"594"})

    calls, count, raw = _resegment(MagicMock(), [both, no_masks, only_488, not_given], ["594", "647"],
                                   [both, no_masks, only_488])

    assert calls == {both: ["594", "647"], no_masks: ["594", "647"]}  # only_488 has neither channel
    assert count == 2
    assert all(call.args[2] is True for call in raw)  # replace the stored masks


def test_all_frames_means_every_imported_frame_that_is_not_crossed_out():
    kept = _frame_with_masks({"594"})
    kept_without_masks = _frame_with_masks(set())
    crossed_out = _frame_with_masks({"594"}, crossed_out=True)

    calls, count, _ = _resegment(MagicMock(), [kept, kept_without_masks, crossed_out], ["594"])

    assert calls == {kept: ["594"], kept_without_masks: ["594"]}
    assert count == 2


@pytest.mark.parametrize("scope, channels, frames", [
    (("this", "this"), ["594"], ["s002"]),                    # 1. that channel, one frame
    (("all", "this"), ["488", "594", "647"], ["s002"]),       # 2. all channels, one frame
    (("this", "all"), ["594"], None),                         # 3. that channel, all frames
    (("all", "all"), ["488", "594", "647"], None),            # 4. all channels, all frames
])
def test_the_resegment_window_covers_the_four_cases(scope, channels, frames):
    assert resegment_targets(scope, "594", ["488", "594", "647"], "s002") == (channels, frames)


def test_segment_each_with_channels_skips_the_other_channels():
    gui = MagicMock()
    frame = _frame_with_masks({"488", "594", "647"})

    SessionManager._segment_each(frame, gui, True, ["647"])

    frame.segment_channel.assert_called_once_with("647", use_stored_masks=False)
