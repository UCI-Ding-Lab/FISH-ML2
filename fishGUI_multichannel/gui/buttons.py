"""Defines the main workflow buttons for the FishGUI interface."""

import logging
import pathlib
import threading
import time
import tkinter
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog

from ..services.export_cell_data import frame_has_any_masks
from ..services.export_modes import available_export_modes, export_mode_note, guess_export_mode
from ..services.mat_export import export_session_to_mat
from ..services.segmentation import describe_failed_frames
from ..services.session_manager import SessionManager
from ..services.worker_limits import segmentation_worker_limit
from .export_mode_popup import ask_export_mode
from .stored_masks_popup import choose_frames_to_resegment
from .composite_window import compositeWindow
from .preprocessing_window import open_preprocessing_window


logger = logging.getLogger("fishcore")


class HoverTooltip:
    """Show a short help message when the mouse stays over one widget."""

    def __init__(self, widget, text: str, delay_ms: int = 2000):
        """Store the widget, tooltip text, and hover delay."""
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self.tip_window = None
        self.after_id = None
        self._bind_events()

    def _bind_events(self) -> None:
        """Connect hover events that show and hide the tooltip."""
        self.widget.bind("<Enter>", self._schedule_show, add="+")
        self.widget.bind("<Leave>", self._hide_tooltip, add="+")
        self.widget.bind("<ButtonPress>", self._hide_tooltip, add="+")

    def _schedule_show(self, _event=None) -> None:
        """Start the timer that shows the tooltip after a short delay."""
        self._cancel_scheduled_show()
        self.after_id = self.widget.after(self.delay_ms, self._show_tooltip)

    def _cancel_scheduled_show(self) -> None:
        """Stop one pending tooltip timer if it exists."""
        if self.after_id is None:
            return
        self.widget.after_cancel(self.after_id)
        self.after_id = None

    def _show_tooltip(self) -> None:
        """Create the tooltip window beside the hovered widget."""
        if self.tip_window is not None:
            return
        self.tip_window = tkinter.Toplevel(self.widget)
        self.tip_window.wm_overrideredirect(True)
        label = self._build_label()
        label.pack()
        self.tip_window.update_idletasks()
        tooltip_width = self.tip_window.winfo_width()
        tooltip_height = self.tip_window.winfo_height()
        widget_center_x = self.widget.winfo_rootx() + (self.widget.winfo_width() // 2)
        x = widget_center_x - (tooltip_width // 2)
        y = self.widget.winfo_rooty() - tooltip_height - 8
        self.tip_window.wm_geometry(f"+{x}+{y}")

    def _build_label(self):
        """Build the visible label shown inside the tooltip window."""
        return tkinter.Label(self.tip_window, text=self.text, justify="left", wraplength=160, background="#FFF7CC", relief="solid", borderwidth=1, padx=8, pady=6)

    def _hide_tooltip(self, _event=None) -> None:
        """Hide the tooltip and clear any delayed show request."""
        self._cancel_scheduled_show()
        if self.tip_window is None:
            return
        self.tip_window.destroy()
        self.tip_window = None


class funcButton:
    """Builds the main workflow buttons for the multichannel GUI."""

    def __init__(self, gui):
        """Creates the workflow buttons and stores the shared GUI object."""
        self.gui = gui
        self.container = gui.getLowerFrame().getFrameC()
        self.mode_header = self._build_mode_header()
        self.mode_label = self._build_mode_label()
        self.toggle = self._build_toggle_state()
        self._build_buttons()

    def _build_mode_header(self):
        """Creates the top area that will hold the workflow mode label."""
        return tkinter.Frame(self.container)

    def _build_mode_label(self):
        """Creates the text label that will show the current workflow mode."""
        return tkinter.Label(self.mode_header, text="Main Mode", fg="grey")

    def _build_toggle_state(self):
        """Creates the Tk state values used by the checkbutton controls."""
        return {
            "SELECT": tkinter.IntVar(value=0),
            "BBOX": tkinter.IntVar(value=0),
            "SEGMENTATION_SELECTION": tkinter.IntVar(value=0),
            "DISPLAY_MASKS": tkinter.IntVar(value=0),
            "APPLY_CHANNEL_MASK": tkinter.IntVar(value=0),
            "EXPORT": tkinter.IntVar(value=0),
        }

    def _build_buttons(self):
        """Creates every button shown in the main workflow row."""
        self.PREPROCESS = tkinter.Button(
            self.container,
            text="Image Preprocessing",
            height=2,
            relief=tkinter.RAISED,
            command=self.PREPROCESS_call,
        )
        self.preprocess_tooltip = HoverTooltip(
            self.PREPROCESS,
            "Choose how cytoplasm images are prepared before segmentation:\n"
            "an optional 4 px blur (off by default; try it if the masks resemble the nucleus)\n"
            "and the cell probability (0 to -5; more negative helps if masks are undersegmented).\n"
            "Can be set before or after Import; a preview shows the clicked frame.",
        )
        self.IMPORT = tkinter.Button(
            self.container,
            text="Import",
            height=2,
            relief=tkinter.RAISED,
            command=self.IMPORT_call,
        )
        self.SELECT = tkinter.Checkbutton(
            self.container,
            text="Select Frames",
            height=2,
            variable=self.toggle["SELECT"],
            onvalue=1,
            offvalue=0,
            indicatoron=False,
            command=self.SELECT_call,
        )
        self.BBOX = tkinter.Checkbutton(
            self.container,
            text="BBOX",
            height=2,
            variable=self.toggle["BBOX"],
            onvalue=1,
            offvalue=0,
            indicatoron=False,
            command=self.BBOX_call,
        )
        self.SEGMENT_NUCLEUS = tkinter.Button(
            self.container,
            text="Segment Nucleus",
            height=2,
            relief=tkinter.RAISED,
            command=self.SEGMENT_NUCLEUS_call,
        )
        self.SEGMENTATION_SELECTION = tkinter.Checkbutton(
            self.container,
            text="Select Cytoplasm Frames",
            height=2,
            variable=self.toggle["SEGMENTATION_SELECTION"],
            onvalue=1,
            offvalue=0,
            indicatoron=False,
            command=self.SEGMENT_SELECTION_call,
        )
        self.segment_selection_tooltip = HoverTooltip(
            self.SEGMENTATION_SELECTION,
            "Choose which frames to include when testing cytoplasm segmentation.\n"
            "Turn this on, then Shift+Click thumbnails to mark or unmark frames.\n"
            "Only the marked frames will be used by \"Segment All Channels for Selected Frames\".\n"
            "Use this step to compare cytoplasm results across frames and see which channel gives the best mask.\n"
            "After you find the best channel, use \"Copy Best Channel Mask to All Frames\" to reuse that mask on the other cytoplasm channels.",
        )
        self.SEGMENT = tkinter.Button(
            self.container,
            text="Segment All Channels for Selected Frames",
            height=2,
            relief=tkinter.RAISED,
            command=self.SEGMENT_call,
        )
        self.DISPLAY_MASKS = tkinter.Checkbutton(
            self.container,
            text="Display/Edit",
            height=2,
            variable=self.toggle["DISPLAY_MASKS"],
            onvalue=1,
            offvalue=0,
            indicatoron=False,
            command=self.DISPLAY_MASKS_call,
        )
        self.VIEW_COMPOSITE = tkinter.Button(
            self.container,
            text="View Composite",
            height=2,
            relief=tkinter.RAISED,
            command=self.VIEW_COMPOSITE_call,
        )
        self.composite_window = None
        self.APPLY_CHANNEL_MASK = tkinter.Button(
            self.container,
            text="Copy Best Channel Mask to All Frames",
            height=2,
            relief=tkinter.RAISED,
            command=self.APPLY_CHANNEL_MASK_call,
        )
        self.EXPORT = tkinter.Checkbutton(
            self.container,
            text="Export",
            height=2,
            variable=self.toggle["EXPORT"],
            onvalue=1,
            offvalue=0,
            indicatoron=False,
            command=self.EXPORT_call,
        )
        self.DONE = tkinter.Button(
            self.container,
            text="<- Back to Main Mode",
            height=2,
            relief=tkinter.RAISED,
            command=self.DONE_call,
        )

    def pack(self):
        """Places the buttons that belong to the current workflow mode."""
        self.refresh_toolbar()

    def refresh_toolbar(self):
        """Rebuild the workflow toolbar so it matches the current GUI mode."""
        self._clear_toolbar()
        self._render_toolbar_for_mode()

    def _clear_toolbar(self):
        """Hide every workflow button before packing the current mode layout."""
        buttons = [
            self.PREPROCESS,
            self.IMPORT,
            self.SELECT,
            self.BBOX,
            self.SEGMENT_NUCLEUS,
            self.SEGMENTATION_SELECTION,
            self.SEGMENT,
            self.DISPLAY_MASKS,
            self.VIEW_COMPOSITE,
            self.APPLY_CHANNEL_MASK,
            self.EXPORT,
            self.DONE,
        ]
        for button in buttons:
            button.pack_forget()

    def _render_toolbar_for_mode(self):
        """Show only the buttons that belong to the active workflow mode."""
        mode = self.gui.getWorkflowMode()
        if mode == "neutral":
            self._pack_neutral_toolbar()
            return
        if mode == "nucleus_gdino":
            self._pack_nucleus_gdino_toolbar()
            return
        if mode == "nucleus_cellpose":
            self._pack_nucleus_cellpose_toolbar()
            return
        self._pack_cytoplasm_toolbar()

    def _pack_toolbar_buttons(self, buttons):
        """Pack one ordered group of workflow buttons into the main row."""
        for button in buttons:
            button.pack(side=tkinter.LEFT, expand=True, fill=tkinter.X)

    def _pack_neutral_toolbar(self):
        """Show the top-level workflow buttons."""
        self.SEGMENT_NUCLEUS.config(text="Segment Nucleus")
        self.SEGMENT.config(text="Segment Cytoplasm")
        self._pack_toolbar_buttons(
            [
                self.IMPORT,
                self.PREPROCESS,
                self.SELECT,
                self.SEGMENT_NUCLEUS,
                self.SEGMENT,
                self.DISPLAY_MASKS,
                self.VIEW_COMPOSITE,
                self.EXPORT,
            ]
        )

    def _pack_nucleus_gdino_toolbar(self):
        """Show the nucleus toolbar for GroundingDINO and SAM workflow."""
        self.SEGMENT_NUCLEUS.config(text="Segment")
        self._pack_toolbar_buttons([self.BBOX, self.SEGMENT_NUCLEUS, self.DISPLAY_MASKS, self.VIEW_COMPOSITE, self.DONE])

    def _pack_nucleus_cellpose_toolbar(self):
        """Show the nucleus toolbar for Cellpose-SAM workflow."""
        self.SEGMENT_NUCLEUS.config(text="Segment")
        self._pack_toolbar_buttons([self.SEGMENT_NUCLEUS, self.DISPLAY_MASKS, self.VIEW_COMPOSITE, self.DONE])

    def _pack_cytoplasm_toolbar(self):
        """Show the cytoplasm toolbar for segmentation and mask copying."""
        self.SEGMENT.config(text="Segment All Channels for Selected Frames")
        self._pack_toolbar_buttons(
            [
                self.SEGMENTATION_SELECTION,
                self.SEGMENT,
                self.APPLY_CHANNEL_MASK,
                self.DISPLAY_MASKS,
                self.VIEW_COMPOSITE,
                self.DONE,
            ]
        )

    def selectButtonPressed(self) -> bool:
        """Returns True when frame-selection mode is on."""
        return self.toggle["SELECT"].get()

    def bboxButtonPressed(self) -> bool:
        """Returns True when nucleus prompt review mode is active."""
        return self.toggle["BBOX"].get()

    def nucleusPromptModeActive(self) -> bool:
        """Return True when the temporary gdino nucleus prompt mode is active."""
        return self.bboxButtonPressed()

    def frameSegButtonPressed(self) -> bool:
        """Returns True when frame-picking-for-segmentation mode is on."""
        return self.toggle["SEGMENTATION_SELECTION"].get()

    def displayMaskButtonPressed(self) -> bool:
        """Returns True when mask-display mode is on."""
        return self.toggle["DISPLAY_MASKS"].get()

    def _set_nucleus_segment_running(self, running: bool) -> None:
        """Show whether the nucleus segment batch is still running."""
        relief = tkinter.SUNKEN if running else tkinter.RAISED
        state = tkinter.DISABLED if running else tkinter.NORMAL
        self.SEGMENT_NUCLEUS.config(relief=relief, state=state)

    def _set_cytoplasm_segment_running(self, running: bool) -> None:
        """Show whether the cytoplasm segment batch is still running."""
        relief = tkinter.SUNKEN if running else tkinter.RAISED
        state = tkinter.DISABLED if running else tkinter.NORMAL
        self.SEGMENT.config(relief=relief, state=state)

    def _clear_edit_subtools(self) -> None:
        """Turn off brush, eraser, and one-stroke mask creation."""
        tools_var = self.gui.getSeasoning().tools_var
        tools_var["brush"].set(0)
        tools_var["eraser"].set(0)
        tools_var["add_mask"].set(0)

    def _turn_off_display_masks(self, focused=None) -> None:
        """Turn off mask display and clear mask editing tools."""
        if focused is None:
            focused = SessionManager.getBuffer()
        self.toggle["DISPLAY_MASKS"].set(0)
        self._clear_edit_subtools()
        if focused is not None:
            focused.drawSegmentation = False

    def _turn_off_bbox_mode(self, focused=None) -> None:
        """Turn off nucleus prompt display for the focused frame."""
        if focused is None:
            focused = SessionManager.getBuffer()
        self.toggle["BBOX"].set(0)
        if focused is not None:
            focused.drawBbox = False

    def PREPROCESS_call(self):
        """Opens the Image Preprocessing window (optional extra blur and cell probability)."""
        open_preprocessing_window(self.gui)

    def IMPORT_call(self):
        """Imports TIFF files and starts background nucleus-center generation."""
        folder_path = filedialog.askdirectory()
        logger.debug("IMPORT_call -> user picked folder: %r", folder_path)
        if not folder_path:
            logger.debug("IMPORT_call -> no folder selected, exiting.")
            return
        folder = pathlib.Path(folder_path)
        tif_files = [file.resolve() for file in folder.glob("*.tif")]
        logger.debug("IMPORT_call -> found %s .tif files", len(tif_files))
        try:
            self.gui.getTifSequence().addToGallery(tif_files)
        except Exception as error:
            logger.exception("IMPORT_call -> addToGallery raised exception")
            self.gui.popBox("e", "Import Error", str(error))
            return
        SessionManager.setImportDirectory(folder)
        if not SessionManager.getPool():
            self.gui.popBox("w", "No Image", "No image is available")
            return
        SessionManager.generate_bboxes(self.gui)

    def SELECT_call(self):
        """Toggles frame-pruning mode for the current gallery pool."""
        if self.selectButtonPressed():
            SessionManager.selectAll()
            return
        SessionManager.removeUnselected()
        self.gui.getTifSequence().resetPosition()
        for abs_obj in SessionManager.getPool():
            self._restore_thumbnail_state(abs_obj)
        SessionManager.sendFirst()

    def BBOX_call(self):
        """Shows or hides nucleus-center overlays for the focused frame."""
        if not self.gui.getStove().isLoaded():
            self.gui.popBox("w", "Image Not Loaded", "Please select an image first")
            self.toggle["BBOX"].set(0)
            return
        focused = SessionManager.getBuffer()
        if focused is None:
            self.gui.popBox("w", "No Image Selected", "Please select an image first")
            self.toggle["BBOX"].set(0)
            return
        if self.bboxButtonPressed() and self.displayMaskButtonPressed():
            self._turn_off_display_masks(focused)
        if not self.bboxButtonPressed():
            focused.drawBbox = False
            return
        if not focused.bbox_generated:
            self.gui.popBox("w", "Centers Not Ready", "Nucleus centers are not ready yet.")
            self.toggle["BBOX"].set(0)
            return
        focused.drawBbox = True

    def _enter_nucleus_prompt_mode(self, focused):
        """Show editable nucleus prompt boxes for one gdino nucleus run."""
        self.toggle["BBOX"].set(1)
        focused.drawBbox = True
        self.gui.getStove().cook(focused)

    def _exit_nucleus_prompt_mode(self):
        """Hide nucleus prompt editing and restore the normal button label."""
        self._turn_off_bbox_mode()

    def _show_nucleus_centers(self, focused):
        """Show nucleus centers when the user enters nucleus workflow mode."""
        if not focused.bbox_generated:
            _ = focused.bbox
        focused.drawBbox = True
        self.gui.getStove().cook(focused)

    def _switch_all_frames_to_dapi(self):
        """Switch every loaded frame to the DAPI channel for nucleus workflow."""
        for frame in SessionManager.getPool():
            frame.selected_channel = "DAPI"

    def _switch_all_frames_to_first_cytoplasm_channel(self):
        """Switch every loaded frame to its first cytoplasm channel for cytoplasm workflow."""
        for frame in SessionManager.getPool():
            if not frame.available_channels:
                continue
            frame.selected_channel = frame.available_channels[0]

    def _enter_nucleus_mode(self, focused):
        """Switch the UI into the nucleus workflow mode for the chosen backend."""
        backend_mode = self.gui.prompt_nucleus_backend_mode()
        self.gui.set_nucleus_backend_mode(backend_mode)
        self.gui.setWorkflowMode(self.gui.getNucleusWorkflowMode())
        self._switch_all_frames_to_dapi()
        self.gui.getSeasoning().update_channel_selector_for_image(focused)
        self.refresh_toolbar()
        if backend_mode == "gdino_sam":
            self._show_nucleus_centers(focused)
            self._enter_nucleus_prompt_mode(focused)
            return
        focused.drawBbox = False
        self.gui.getStove().cook(focused)

    def _gdino_nucleus_boxes_ready(self, frame_pool) -> bool:
        """
        Return True when GroundingDINO + SAM can segment every frame.
        Frames without boxes either wait for the purple dot or offer a retry when box finding failed.
        """
        if self.gui.getWorkflowMode() != "nucleus_gdino":
            return True
        missing = [frame for frame in frame_pool if not frame.bbox_generated]
        if not missing:
            return True
        names = ", ".join(str(frame.sample_id) for frame in missing[:10])
        if len(missing) > 10:
            names += f", ... and {len(missing) - 10} more"
        if SessionManager.isGeneratingBboxes():
            self.gui.popBox(
                "i",
                "Nucleus Boxes Not Ready",
                f"Nucleus boxes are still being prepared for {len(missing)} frame(s) ({names}).\n\n"
                "Wait until every frame shows a purple dot, then click Segment again.",
            )
            return False
        retry = tkinter.messagebox.askretrycancel(
            "Nucleus Boxes Missing",
            f"Nucleus boxes could not be made for {len(missing)} frame(s) ({names}).\n\n"
            "Retry to make them again in the background, then click Segment once every frame shows a purple dot.",
            parent=self.gui.getRoot(),
        )
        if retry:
            SessionManager.generate_bboxes(self.gui, missing)
        return False

    def _run_nucleus_segmentation(self, focused):
        """Run nucleus segmentation for every loaded frame and refresh the focused view."""
        frame_pool = SessionManager.getPool()
        if not self._gdino_nucleus_boxes_ready(frame_pool):
            return
        frames_with_masks = [frame for frame in frame_pool if frame.has_nucleus_segments()]
        frames_to_resegment = choose_frames_to_resegment(
            self.gui.getRoot(), "Stored Nucleus Masks", frame_pool, frames_with_masks, "nucleus masks"
        )
        if frames_to_resegment is None:
            return
        frames_to_segment = [
            frame for frame in frame_pool
            if not frame.has_nucleus_segments() or frame in frames_to_resegment
        ]
        if not frames_to_segment:
            self.gui.getStove().cook(focused)
            return
        self._set_nucleus_segment_running(True)
        self.gui.indicateWait("Nucleus segmentation")

        def job():
            total_start = time.perf_counter()
            try:
                failed_frames = self._segment_nuclei_in_parallel(frames_to_segment)
                total_seconds = time.perf_counter() - total_start
                logger.info(
                    "Completed nucleus segmentation for %s frames in %.2f seconds",
                    len(frames_to_segment),
                    total_seconds,
                )
                self.gui.getRoot().after(0, lambda: self.gui.getStove().cook(focused))
                self.gui.getRoot().after(0, self.gui._refresh_workflow_thumbnails)
                if failed_frames:
                    failure_message = describe_failed_frames("Nucleus segmentation", failed_frames)
                    self.gui.getRoot().after(
                        0,
                        lambda: self.gui.popBox("e", "Nucleus Segmentation Error", failure_message),
                    )
            except Exception as error:
                # Keep the message: Python deletes `error` when this block ends, before the popup runs
                error_message = str(error)
                self.gui.getRoot().after(
                    0,
                    lambda: self.gui.popBox("e", "Nucleus Segmentation Error", error_message),
                )
            finally:
                self.gui.getRoot().after(0, lambda: self._set_nucleus_segment_running(False))
                self.gui.getRoot().after(0, self.gui.dismissWait)

        threading.Thread(target=job, daemon=True).start()

    def _segment_nuclei_in_parallel(self, frames) -> list[str]:
        """
        Segment nuclei for several frames at once and store each result on the main thread.
        Return one "sample: error" line for every frame that failed; the other frames still finish.
        """
        max_workers = segmentation_worker_limit(self.gui.getNucleusBackend(), len(frames))
        failed_frames = []
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [(frame, executor.submit(frame.compute_nucleus_segments)) for frame in frames]
            for frame, future in futures:
                try:
                    segments = future.result()
                except Exception as error:
                    logger.exception("Nucleus segmentation failed for sample %s", frame.sample_id)
                    failed_frames.append(f"{frame.sample_id}: {error}")
                    continue
                self.gui.getRoot().after(0, lambda f=frame, s=segments: f.set_nucleus_segments(s))
        return failed_frames

    def SEGMENT_SELECTION_call(self):
        """Toggles which frames will be used by the Segment action."""
        if self.frameSegButtonPressed():
            self._start_cytoplasm_frame_selection()
            return
        self._stop_cytoplasm_frame_selection()

    def _start_cytoplasm_frame_selection(self):
        """Turn on thumbnail picking for cytoplasm segmentation."""
        self._exit_nucleus_prompt_mode()

    def _stop_cytoplasm_frame_selection(self):
        """Turn off thumbnail picking and clear chosen cytoplasm frames."""
        for abs_obj in SessionManager.getPool():
            abs_obj.selected_for_segmentation = False
            self._restore_thumbnail_state(abs_obj)
        self.gui.popBox("i", "Select Cytoplasm Frames", "Stopped selecting cytoplasm frames.")

    def _prepare_cytoplasm_source_channel(self, focused):
        """Switch the focused frame to one cytoplasm channel before cytoplasm mode starts."""
        if not focused.available_channels:
            self.gui.popBox("w", "No Cytoplasm Channel", "This frame has no cytoplasm channel.")
            return False
        focused.selected_channel = focused.available_channels[0]
        return True

    def _hide_focused_masks_before_mode_switch(self, focused):
        """Hide the visible masks and clear the display toggle before changing workflow modes."""
        self._turn_off_display_masks(focused)

    def SEGMENT_call(self):
        """Enter cytoplasm mode or run the active cytoplasm segmentation action."""
        focused = SessionManager.getBuffer()
        if focused is None:
            self.gui.popBox("w", "No Image Selected", "Please select an image first")
            return
        if self.gui.getWorkflowMode() == "neutral":
            self._hide_focused_masks_before_mode_switch(focused)
            if not self._prepare_cytoplasm_source_channel(focused):
                return
            self._exit_nucleus_prompt_mode()
            self.gui.setWorkflowMode("cytoplasm")
            self._switch_all_frames_to_first_cytoplasm_channel()
            self.gui.getSeasoning().update_channel_selector_for_image(focused)
            self.refresh_toolbar()
            self.gui.getStove().cook(focused)
            return
        self._run_cytoplasm_segmentation()

    def _run_cytoplasm_segmentation(self):
        """Run cytoplasm segmentation for the focused frame and selected source channel."""
        focused = SessionManager.getBuffer()
        if focused is None:
            self.gui.popBox("w", "No Image Selected", "Please select an image first")
            return
        if not self._prepare_cytoplasm_source_channel(focused):
            return
        if self._run_selected_cytoplasm_segmentation():
            return
        try:
            _ = focused.segment
        except Exception as error:
            logger.exception("Cytoplasm segmentation failed for sample %s", focused.sample_id)
            self.gui.popBox(
                "e", "Cytoplasm Segmentation Error", describe_failed_frames("Cytoplasm segmentation", [f"{focused.sample_id}: {error}"])
            )
            return
        self.gui.getStove().cook(focused)

    def _run_selected_cytoplasm_segmentation(self):
        """Run cytoplasm segmentation for the frames chosen in selection mode."""
        selected_frames = self._get_selected_frames_for_segmentation()
        if not selected_frames:
            return False
        frames_with_masks = [
            frame for frame in selected_frames
            if any(frame.get_segments(channel) for channel in frame.available_channels)
        ]
        frames_to_resegment = choose_frames_to_resegment(
            self.gui.getRoot(), "Stored Cytoplasm Masks", selected_frames, frames_with_masks, "cytoplasm masks"
        )
        if frames_to_resegment is None:
            return True
        self._set_cytoplasm_segment_running(True)
        self.toggle["SEGMENTATION_SELECTION"].set(0)
        SessionManager.segment_selected(self.gui, frames_to_resegment)
        return True

    def SEGMENT_NUCLEUS_call(self):
        """Enter nucleus mode or run the active nucleus segmentation action."""
        focused = SessionManager.getBuffer()
        if focused is None:
            self.gui.popBox("w", "No Image Selected", "Please select an image first")
            return
        if self.displayMaskButtonPressed():
            self._turn_off_display_masks(focused)
        if self.bboxButtonPressed() and self.gui.getWorkflowMode() != "nucleus_gdino":
            self._turn_off_bbox_mode(focused)

        if self.gui.getWorkflowMode() == "neutral":
            self._enter_nucleus_mode(focused)
            return

        if self.gui.getWorkflowMode() == "nucleus_gdino":
            if self.nucleusPromptModeActive():
                self._exit_nucleus_prompt_mode()
            self._run_nucleus_segmentation(focused)
            return

        self._run_nucleus_segmentation(focused)

    def DISPLAY_MASKS_call(self):
        """Shows or hides masks for the focused frame without running segmentation."""
        focused = SessionManager.getBuffer()
        if focused is None:
            self.toggle["DISPLAY_MASKS"].set(0)
            self.gui.popBox("w", "No Image Selected", "Please select an image first")
            return
        if self.displayMaskButtonPressed() and self.bboxButtonPressed():
            self._turn_off_bbox_mode(focused)
        if self.displayMaskButtonPressed():
            self._exit_nucleus_prompt_mode()
            focused.drawSegmentation = True
            return
        self._clear_edit_subtools()
        for abs_obj in SessionManager.getPool():
            abs_obj.drawSegmentation = False

    def VIEW_COMPOSITE_call(self):
        """Opens the composite window, or brings it to the front when it is already open."""
        if self.composite_window is not None and self.composite_window.is_open():
            self.composite_window.lift()
            return
        self.composite_window = compositeWindow(self.gui)

    def APPLY_CHANNEL_MASK_call(self):
        """Copies one channel mask to chosen frames and channels."""
        self._reset_modes_before_copy()
        channels = get_apply_channel_source_choices()
        if not channels:
            self.gui.popBox("w", "No Channels", "No cytoplasm channels found in any frame.")
            return
        callback = lambda channel: on_channel_selected(self, channel)
        ChannelSelectPopup(self.gui.getRoot(), channels, callback)

    def _reset_main_mode_toggles_before_export(self):
        """Turn off active Main Mode toggles before export starts."""
        focused = SessionManager.getBuffer()
        self._turn_off_display_masks(focused)
        self._turn_off_bbox_mode(focused)
        if self.selectButtonPressed():
            self.toggle["SELECT"].set(0)
            SessionManager.removeUnselected()
            self.gui.getTifSequence().resetPosition()
            for abs_obj in SessionManager.getPool():
                self._restore_thumbnail_state(abs_obj)
            SessionManager.sendFirst()

    def EXPORT_call(self):
        """Exports the current session after editing modes are turned off."""
        if not self.gui.getStove().isLoaded():
            tkinter.messagebox.showwarning("Image Not Loaded", "Please select an image first")
            self.toggle["EXPORT"].set(0)
            return
        export_mode = self._ask_export_mode()
        if export_mode is None:
            self.toggle["EXPORT"].set(0)
            return
        self._reset_main_mode_toggles_before_export()
        self.gui.indicateWait("Dataset conversion")

        def job():
            """Runs export work off the main Tk thread."""
            export_session_to_mat(self.gui, export_mode)
            self.gui.getRoot().after(0, self._finish_export)

        threading.Thread(target=job, daemon=True).start()

    def _ask_export_mode(self):
        """Ask which masks to export, starting on the last choice or a guess; None means cancel."""
        frames = SessionManager.getPool()
        if not any(frame.selected for frame in frames):
            tkinter.messagebox.showwarning("No Frames to Export", "No frames are selected for export.\nSelect at least one frame and try again.")
            return None
        if not any(frame_has_any_masks(frame) for frame in frames if frame.selected):
            tkinter.messagebox.showwarning("Nothing Segmented", "None of the selected frames have nucleus or whole-cell masks yet.\nSegment at least one frame before exporting.")
            return None
        available_modes = available_export_modes(frames)
        initial_mode = guess_export_mode(frames, self.gui.getLastExportMode())
        note = export_mode_note(frames)
        export_mode = ask_export_mode(self.gui.getRoot(), initial_mode, available_modes, note)
        if export_mode is not None:
            self.gui.setLastExportMode(export_mode)
        return export_mode

    def _finish_export(self):
        """Clear the export button and close the waiting popup."""
        self.toggle["EXPORT"].set(0)
        self.gui.dismissWait()

    def DONE_call(self):
        """Return the workflow toolbar to neutral mode and clear edit toggles."""
        self._reset_modes_before_copy()
        self.gui.setWorkflowMode("neutral")
        focused = SessionManager.getBuffer()
        if focused is not None:
            focused.drawBbox = False
        self.refresh_toolbar()

    def _get_selected_frames_for_segmentation(self):
        """Returns the frames that the user marked for segmentation."""
        pool = SessionManager.getPool()
        return [frame for frame in pool if frame.selected_for_segmentation]

    def _restore_thumbnail_state(self, abs_obj):
        """Restores one frame thumbnail after a temporary selection state ends."""
        abs_obj.update_thumbnail()

    def _reset_modes_before_copy(self):
        """Turns off other view modes before mask-copy workflow starts."""
        focused = SessionManager.getBuffer()
        self._hide_focused_masks_before_mode_switch(focused)
        self._exit_nucleus_prompt_mode()
        self.toggle["SEGMENTATION_SELECTION"].set(0)


def start_apply_channel_mask(buttons, selected_channel, frames):
    """Starts the background mask-copy workflow for the chosen frames."""
    buttons.toggle["APPLY_CHANNEL_MASK"].set(1)
    buttons.APPLY_CHANNEL_MASK.config(
        state="disabled",
        relief=tk.SUNKEN,
        text=f"Applying... {selected_channel}",
    )
    buttons.gui.indicateWait(f"Copying channel {selected_channel} mask")

    def on_done():
        """Restores button state after mask-copy workflow finishes."""
        focused = SessionManager.getBuffer()
        if _focused_frame_has_visible_masks(focused):
            buttons.toggle["DISPLAY_MASKS"].set(1)
            focused.drawSegmentation = True
        buttons.gui.dismissWait()
        buttons.toggle["APPLY_CHANNEL_MASK"].set(0)
        buttons.APPLY_CHANNEL_MASK.config(
            state="normal",
            relief=tk.RAISED,
            text="Copy Best Channel Mask to All Frames",
        )

    SessionManager.apply_channel_mask_to_frames(
        source_channel=selected_channel,
        selected_frames=frames,
        target_channels="all_channels",
        on_done=on_done,
    )


def _focused_frame_has_visible_masks(focused):
    """Returns True when the focused frame should show masks after copying."""
    if focused is None:
        return False
    if not focused.bbox_generated:
        return False
    return focused.segment_generated or bool(focused.get_segments(focused.selected_channel))


def on_frames_selected(buttons, selected_channel, selection):
    """Validates the chosen target frames before copying masks."""
    frames = get_selected_frames(selection)
    missing = frames_missing_channel(frames, selected_channel)
    if missing:
        show_channel_missing_popup(buttons, selected_channel, missing)
        return
    start_apply_channel_mask(buttons, selected_channel, frames)


def on_channel_selected(buttons, selected_channel):
    """Starts copying to all frames after the source channel is chosen."""
    if not buffer_has_channel(selected_channel):
        buffer_frame = SessionManager.getBuffer()
        sample_id = buffer_frame.sample_id if buffer_frame is not None else "?"
        buttons.gui.popBox(
            "w",
            "Channel Not Available",
            f"Current frame {sample_id} has no channel {selected_channel}.",
        )
        return
    on_frames_selected(buttons, selected_channel, "all")


def buffer_has_channel(channel):
    """Returns True when the focused frame contains the chosen channel."""
    buffer_frame = SessionManager.getBuffer()
    if buffer_frame is None:
        return False
    return channel in buffer_frame.available_channels


def get_apply_channel_source_choices():
    """Returns the channels that are valid sources for copied masks."""
    channels = SessionManager.get_all_available_channels()
    return [channel for channel in channels if channel != "DAPI"]


def get_selected_frames(selection):
    """Maps one frame-selection shortcut to the chosen frame objects."""
    pool = SessionManager.getPool()
    if isinstance(selection, list):
        return selection
    if selection == "all":
        return pool
    if selection == "next5":
        buffer_frame = SessionManager.getBuffer()
        start = pool.index(buffer_frame) if buffer_frame in pool else 0
        return pool[start : start + 5]
    return pool


def frames_missing_channel(frames, channel):
    """Returns frame IDs that do not contain the chosen source channel."""
    return [frame.sample_id for frame in frames if channel not in frame.available_channels]


def show_channel_missing_popup(buttons, channel, missing):
    """Shows a short warning when target frames are missing the source channel."""
    preview = ", ".join(missing[:5])
    if len(missing) > 5:
        preview = f"{preview}..."
    buttons.gui.popBox("w", "Channel Not Available", f"Channel {channel} is missing for: {preview}")
    buttons.toggle["DISPLAY_MASKS"].set(0)


class ChannelSelectPopup(tk.Toplevel):
    """Lets the user choose which existing channel mask to copy from."""

    def __init__(self, parent, available_channels, callback):
        """Builds the popup that asks for the source mask channel."""
        super().__init__(parent)
        self.title("Copy Cytoplasm Mask")
        self.callback = callback
        self.selected_channel = tk.StringVar(value=available_channels[0])
        self._build_label()
        self._build_channel_options(available_channels)
        tk.Button(self, text="Next", command=self.on_next).pack(pady=10)

    def _build_label(self):
        """Creates the short instructions shown at the top of the popup."""
        text = (
            "Choose which cytoplasm channel mask to copy from the current frame.\n"
            "That mask will be reused across the cytoplasm frames you pick next."
        )
        tk.Label(self, text=text).pack(pady=10)

    def _build_channel_options(self, available_channels):
        """Creates one radio button for each source channel option."""
        frame = tk.Frame(self)
        frame.pack(pady=10)
        for channel in available_channels:
            label = f"Cytoplasm channel {channel}"
            tk.Radiobutton(frame, text=label, variable=self.selected_channel, value=channel).pack(
                side=tk.LEFT,
                padx=20,
            )

    def on_next(self):
        """Sends the chosen source channel back to the caller."""
        self.callback(self.selected_channel.get())
        self.destroy()
