import threading
import time
import pathlib
import numpy as np
import tifffile
import tkinter
from PIL import Image, ImageTk, ImageDraw
import logging
from .canvas.box import box
from .canvas.segment import segment
from ..services.segmentation import run_cytoplasm_segmentation, run_nucleus_segmentation
from ..services.pairing import build_pairing_result, clone_pairing_result, make_empty_pairing_result
from ..utils.image_preprocessing import (
    normalize_to_uint8,
    grayscale_to_rgb,
    preprocess_nucleus_stack,
    prepare_cytoplasm_image,
    preprocess_cytoplasm_channels,
    PreprocessingSettings,
    DEFAULT_SETTINGS,
)
from ..utils.sample_channels import get_cytoplasm_paths_and_names

logger = logging.getLogger('fishcore')

# GroundingDINO box finding runs one frame at a time across the whole app
_NUCLEUS_BOX_LOCK = threading.Lock()

class abstract():
    """
    The abstract class represent one frame's state 

    This class handles:
    1) Initialization
    - Which paths to store for this frame
    - Loading and preprocessing nucleus and cytoplasm images
    - Tracking which cytoplasmic channels are available

    2) Maintaining various states of this frame
    - Which channel is currently selected
    - Managing selection state for filtering out bad frames
    - Managing selection state for segmentation batch selection
    - Computing and storing nucleus center coordinates
    - Keeping segmentation masks for each cytoplasmic channel
    - Providing the mask list for the selected channel

    3) Frame Specific UI Updates
    - Managing the thumbnail’s state in the gallery (blue, green, orange overlays)
    - Handling all frame-specific interactions with the main GUI
    """

    CENTER_COMPUTED_DOT = (49, 5, 59, 15)
    NUCLEUS_SEGMENTED_DOT = (49, 20, 59, 30)
    CYTOPLASM_SEGMENTED_DOT = (49, 35, 59, 45)
    CENTER_COMPUTED_COLOR = (168, 85, 247)
    NUCLEUS_SEGMENTED_COLOR = (0, 102, 255)
    CYTOPLASM_SEGMENTED_COLOR = (255, 140, 0)
    
    def __init__(
        self,
        sample_id, 
        nucleus_path: pathlib.Path,
        channels: dict[str, pathlib.Path],
        gallery_frame,
        gui
    ):
        """
        Create one gallery frame that stores image paths, loaded images, masks, and UI state.
        """
        # --- DECLARE INSTANCE VARIABLES ---
        self.sample_id = sample_id 
        self.__nucleus_path = nucleus_path
        cyto_paths, cyto_channels = get_cytoplasm_paths_and_names(channels)
        self.__cyto_paths = cyto_paths
        self.__cyto_channels = list(cyto_channels)
        self.__channels_and_paths = dict(channels)
        self.gui = gui

        # Thumbnail states
        self.__img_tk_thumbnail_bbox = None 
        self.__img_tk_thumbnail_select = None
        self.__img_tk_thumbnail_crossout = None
        self.__img_tk_thumbnail_segmented = None
        self.__img_tk_thumbnail_mask_generated = None
        self.__img_tk_thumbnail_segmentation_selected = None  
        self.__img_tk_thumbnail_selected_and_segmented = None 

        self.__thumbnail_state: str = None

        # Selection states
        self.__selected: bool = True 
        self.__selected_for_segmentation: bool = False 
        self.__highlighted: str = None
        self.nucleus_centers: list[tuple] = []

        # Boundary boxes
        self.__bbox = []
        self.__bbox_generated: bool = False
        self.__drawBbox: bool = False
        
        # Segmentation masks
        self.__nucleus_segments = []
        self.__channel_segments = {ch: [] for ch in self.__cyto_channels}
        self.__channel_pairings = {ch: make_empty_pairing_result() for ch in self.__cyto_channels}
        self.__segment_generated: bool = False
        self.__drawSeg: bool = False
        self.__channel_rgb_cache = {}

        # --- MAIN INITIALIZATION LOGIC ---
        # Load images
        self.__img_np_nucleus_native, self.__img_np_nucleus_normalized = self._load_nucleus_images(nucleus_path) 
        self.__img_np_cyto = self._load_cytoplasms(self.__channels_and_paths)

        # Get available channels and set default channel
        self.available_channels = list(self.__cyto_channels)
        self.__current_channel = self.available_channels[0] if self.available_channels else None
        if self.__current_channel is None:
            logger.warning(f"No available cytoplasm channels for sample {self.sample_id} at {nucleus_path}")

        # Build thumbnail gallery
        thumbnail_img = self._initialize_thumbnail_img()
        self.__img_np_rgb = grayscale_to_rgb(thumbnail_img) # NOTE Many display libraries, including Tkinter, PIL, and matplotlib, expect images to be in RGB format
        self.__img_pil_thumbnail, self.__img_tk_thumbnail = self._create_pil_and_tkinter_thumbnail(self.__img_np_rgb) # Convert image to display on tkinter thumbnail & main canvas
        self.__label = self._create_gallery_thumbnail(gallery_frame, self.__img_tk_thumbnail)
        self._setup_gallery_thumbnail_label_bindings(self.__label)

        from ..services.session_manager import SessionManager
        SessionManager.addToPool(self)

    # --- Helper for Initialization ---
    def _load_nucleus_images(self, nucleus_path: pathlib.Path) -> tuple[np.ndarray, np.ndarray]:
        """
        Load one native nucleus image and one normalized copy for display.
        """
        nucleus_array = tifffile.imread(nucleus_path)
        if nucleus_array.ndim == 3 and nucleus_array.shape[0] > 1:
            nucleus_native_img = preprocess_nucleus_stack(nucleus_array)
            return nucleus_native_img, nucleus_native_img
        nucleus_native_img = np.squeeze(nucleus_array)
        nucleus_normalized_img = normalize_to_uint8(nucleus_native_img)
        return nucleus_native_img, nucleus_normalized_img
    

    def _load_cytoplasms(self, channels: dict[str, pathlib.Path]) -> dict[str, np.ndarray]:
        """
        Load and preprocess every cytoplasm channel for this sample.
        The slow part (blobs + projection) is kept, so new settings only redo the fast part.
        """
        self.__prepared_cyto = self._load_cytoplasm_channel_images(channels)
        settings = {channel: self._preprocessing_settings(channel) for channel in self.__prepared_cyto}
        return preprocess_cytoplasm_channels(self.__prepared_cyto, settings)

    def _preprocessing_settings(self, channel: str) -> PreprocessingSettings:
        """The settings chosen for one channel in the Image Preprocessing window (defaults when the GUI has none)."""
        getter = getattr(self.gui, "getPreprocessingSettings", None)
        settings = getter(channel) if callable(getter) else None
        return settings if isinstance(settings, PreprocessingSettings) else DEFAULT_SETTINGS

    def reprocess_cytoplasm(self, changed: dict):
        """
        Redo the fast preprocessing steps for the changed channels only ({channel: settings}) and refresh the
        thumbnail. Other channels and all masks are kept.
        """
        prepared = {ch: self.__prepared_cyto.get(ch) for ch in changed}
        images = dict(self.__img_np_cyto)  # a new dict, so a segmentation running now never sees a half-updated one
        images.update(preprocess_cytoplasm_channels(prepared, changed))
        self.__img_np_cyto = images
        self.__channel_rgb_cache = {}
        self.update_thumbnail()

    def getPreparedCytoplasm(self, channel: str):
        """The slow-part result (projection + blob mask) of one channel, for previews."""
        return self.__prepared_cyto.get(channel)

    def _load_cytoplasm_channel_images(self, channels: dict[str, pathlib.Path]) -> dict[str, np.ndarray]:
        """Read each non-DAPI channel image before preprocessing."""
        channel_images = {}
        for channel, path in channels.items():
            if channel == "DAPI":
                continue
            channel_images[channel] = self._load_single_cytoplasm_image(path)
        return channel_images

    def _load_single_cytoplasm_image(self, cyto_path: pathlib.Path) -> dict:
        """Read one cytoplasm image, find its blobs and z-project it (the slow, settings-free part)."""
        return prepare_cytoplasm_image(np.squeeze(tifffile.imread(cyto_path)))
        
        
    def _initialize_thumbnail_img(self):
        """
        Returns the image to use for the thumbnail
        """
        for ch in self.available_channels:
            if ch in self.__img_np_cyto:
                return self.__img_np_cyto[ch]
        return self.__img_np_nucleus_normalized


    def _create_pil_and_tkinter_thumbnail(self, img_np_rgb, size=(64, 64)):
        """
        # Convert numpy image to display on tkinter thumbnail & main canvas
        Returns (pil_image, tk_image)
        """
        pil = Image.fromarray(img_np_rgb).resize(size) # used for image processing, drawing or saving
        tk_img = ImageTk.PhotoImage(pil) # image that will be displayed on gui
        return pil, tk_img


    def _create_gallery_thumbnail(self, gallery_frame, tk_img, size=(64, 64)):
        """
        Creates and configures a Tkinter Label widget for the gallery thumbnail.
        Returns the label widget.
        """
        label = tkinter.Label(
            gallery_frame,
            image=tk_img,
            width=size[0], height=size[1],
            relief=tkinter.FLAT, borderwidth=0
        )
        label.pack(side=tkinter.LEFT, padx=2, pady=2)
        label.config(width=size[0], height=size[1])
        return label
       

    # --- Frame Selection States --- 
    @property
    def selected(self) -> bool:
        """Return True when this frame is included in downstream analysis."""
        return self.__selected
    @selected.setter
    def selected(self, value: bool):
        """
        Manages the selection state of a frame. If the user determines that a frame 
        is unsuitable for downstream analysis (e.g. lacking clear cells), they can 
        exclude it from further processing.
        """
        if value:
            self.thumbnail = "selected"
            self.__selected = True
        else:
            self.thumbnail = "crossout"
            self.__selected = False

    @property
    def selected_for_segmentation(self):
        """Return True when this frame is selected for batch segmentation."""
        return self.__selected_for_segmentation
    @selected_for_segmentation.setter
    def selected_for_segmentation(self, value):
        """
        Manages the seleciton state of the frame to be segmented for all channels. 
        """
        self.__selected_for_segmentation = value
        self.update_thumbnail()


    # --- Selected Channel ---
    @property
    def selected_channel(self):
        """Return the channel currently shown in the main viewer."""
        return self.__current_channel
    @selected_channel.setter
    def selected_channel(self, new_channel):
        """
        Based on the newly selected channel, update the current mask
        and update the thumbnail 
        """
        if new_channel == self.__current_channel:
            return
        self.__current_channel = new_channel
        self.__img_np_rgb = self._get_rgb_for_display_channel(new_channel)
        self.update_thumbnail()


    # --- Boundary Boxes / Nucleus Center Generation ---
    def _compute_nucleus_centers_from_boxes(self, nucleus_boxes: list[tuple]) -> list[tuple]:
        """Return one `(x, y)` center for each nucleus box."""
        return [((x0 + x1) / 2, (y0 + y1) / 2) for x0, y0, x1, y1 in nucleus_boxes]

    def _build_editable_bbox_objects(self, nucleus_boxes: list[tuple]) -> list[box]:
        """Build editable bbox objects from one list of raw nucleus box coordinates."""
        bbox_objects = []
        for nucleus_box in nucleus_boxes:
            bbox_objects.append(box(list(nucleus_box), self.gui))
        return bbox_objects

    def _log_bbox_generation(self, elapsed: float) -> None:
        """Log bbox generation time when the gdino nucleus backend is active."""
        if self.gui.getNucleusBackendMode() != "gdino_sam":
            return
        logger.info("Bbox generated for sample %s in %.2f seconds", self.sample_id, elapsed)

    def _log_total_nucleus_preparation(self, elapsed: float) -> None:
        """Log the full nucleus bbox and center preparation time for one sample."""
        logger.info(
            "Prepared nucleus bbox and centers for sample %s in %.2f seconds",
            self.sample_id,
            elapsed,
        )

    def _has_any_right_status_indicator(self) -> bool:
        """Return True when one right-side status dot should be visible."""
        return (
            self.bbox_generated
            or self.has_nucleus_segments()
            or self.has_all_channel_segments()
        )

    def _get_mode_thumbnail_state(self) -> str:
        """Return the thumbnail state that matches the current mode indicators."""
        if self.selected_for_segmentation and self._has_any_right_status_indicator():
            return "segmentation_selected"
        if self.selected_for_segmentation:
            return "selected"
        if self._has_any_right_status_indicator():
            return "bbox"
        return "default"

    @property
    def bbox(self):
        """
        Compute nucleus centers once for this frame.
        """
        if self.bbox_generated:
            return self.__bbox
        with _NUCLEUS_BOX_LOCK:
            # Another thread may have finished this frame's boxes while we waited
            if self.bbox_generated:
                return self.__bbox
            total_start = time.perf_counter()
            bbox_start = time.perf_counter()
            nucleus_backend = self.gui.getNucleusBackend()
            nucleus_boxes = nucleus_backend.generate_bboxes(self.__img_np_nucleus_native)
            self._log_bbox_generation(time.perf_counter() - bbox_start)
            self.nucleus_centers = self._compute_nucleus_centers_from_boxes(nucleus_boxes)
            self.__bbox = self._build_editable_bbox_objects(nucleus_boxes)
            self._log_total_nucleus_preparation(time.perf_counter() - total_start)
            self.bbox_generated = True
            return self.__bbox
        

    # --- Segmentation Logic ---
    @property
    def segment(self) -> list[segment]:
        """
        Run segmentation for the currently selected view.

        DAPI uses the selected nucleus backend.
        Cytoplasm channels use the fixed Cellpose-SAM backend.
        """
        return self.segment_channel(self.selected_channel)

    def get_nucleus_segments(self) -> list[segment]:
        """
        Return the stored DAPI nucleus masks for this frame.
        """
        return self.__nucleus_segments

    def set_nucleus_segments(self, seg_objs) -> None:
        """
        Store DAPI nucleus masks for this frame.
        """
        self.__nucleus_segments = seg_objs if seg_objs is not None else []
        self.update_thumbnail()

    def has_nucleus_segments(self) -> bool:
        """
        Return True when this frame already has DAPI nucleus masks.
        """
        return bool(self.__nucleus_segments)

    def _get_nucleus_segmentation_input(self) -> np.ndarray:
        """
        Return the nucleus image that best matches the active backend.
        """
        return self.__img_np_nucleus_native

    def segment_nucleus(self, use_stored_masks: bool | None = None) -> list[segment]:
        """
        Run DAPI nucleus segmentation once and store the resulting masks.
        use_stored_masks: True keeps stored masks, False re-segments, None asks the user.
        """
        if self.has_nucleus_segments():
            if use_stored_masks is None:
                use_stored_masks = self.gui.ask_use_stored_masks(
                    "Stored Nucleus Masks",
                    "This image already has stored nucleus masks. Use the stored masks instead of resegmenting?",
                )
            if use_stored_masks:
                return self.get_nucleus_segments()
        self.set_nucleus_segments(self.compute_nucleus_segments())
        return self.get_nucleus_segments()

    def compute_nucleus_segments(self) -> list[segment]:
        """
        Run nucleus segmentation and return the masks without storing them.
        Safe to call from a worker thread because it does not touch the thumbnail.
        """
        return run_nucleus_segmentation(
            self._get_nucleus_segmentation_input(),
            self.gui,
            self.sample_id,
            bbox_list=self.boundingBoxRevised,
        )

    def _is_dapi_channel(self, channel) -> bool:
        """Returns True when the requested channel is the DAPI display channel."""
        return channel == "DAPI"

    def get_segments(self, channel=None) -> list[segment]:
        """Returns masks for one channel, including DAPI nucleus masks."""
        target_channel = self.__current_channel if channel is None else channel
        if target_channel is None:
            return []
        if self._is_dapi_channel(target_channel):
            return self.get_nucleus_segments()
        return self._get_seg_list_for_channel(target_channel)

    def set_segments(self, channel, seg_objs) -> None:
        """Store segment objects for one channel and refresh completion state."""
        target_channel = self.__current_channel if channel is None else channel
        if target_channel is None:
            return
        if self._is_dapi_channel(target_channel):
            self.set_nucleus_segments(seg_objs)
            return
        self._set_seg_list_for_channel(target_channel, seg_objs)
        self.segment_generated = self.has_all_channel_segments()

    def has_segments(self, channel=None) -> bool:
        """Return True when the chosen channel already has segmentation masks."""
        return bool(self.get_segments(channel))

    def _get_channels_requiring_segments(self) -> list[str]:
        """Return the channels that must be segmented before the frame is complete."""
        try:
            channels = list(self.available_channels)
        except AttributeError:
            channels = []
        if channels:
            return channels
        if self.__current_channel is None:
            return []
        return [self.__current_channel]

    def has_all_channel_segments(self) -> bool:
        """Return True only when every available channel has segmentation masks."""
        channels = self._get_channels_requiring_segments()
        if not channels:
            return False
        for channel in channels:
            if not self.get_segments(channel):
                return False
        return True

    def segment_channel(self, channel=None, use_stored_masks: bool | None = None) -> list[segment]:
        """
        Run nucleus segmentation for DAPI or cytoplasm segmentation for one channel.
        use_stored_masks: True keeps stored masks, False re-segments, None asks the user.
        """
        target_channel = self.__current_channel if channel is None else channel
        if target_channel is None:
            return []
        if self._is_dapi_channel(target_channel):
            if self.has_nucleus_segments():
                return self.get_nucleus_segments()
            return self.segment_nucleus()
        if self.get_segments(target_channel):
            if use_stored_masks is None:
                use_stored_masks = self.gui.ask_use_stored_masks(
                    "Stored Cytoplasm Masks",
                    f"Channel {target_channel} already has stored masks. Use the stored masks instead of resegmenting?",
                )
            if use_stored_masks:
                return self.get_segments(target_channel)

        nucleus_img = self.__img_np_nucleus_native
        seg_dict = run_cytoplasm_segmentation(nucleus_img, self.__img_np_cyto, self.gui, target_channel)
        seg_list = seg_dict.get(target_channel, [])
        self.set_segments(target_channel, seg_list)
        return self.get_segments(target_channel)


    def _set_seg_list_for_channel(self, ch, seg_objs):
        """Store the mask objects that belong to one channel."""
        if ch is None:
            return
        seg_list = seg_objs if seg_objs is not None else []
        self.__channel_segments[ch] = seg_list

    def _get_seg_list_for_channel(self, ch):
        """Return the mask objects saved for one channel."""
        if ch is None:
            return []
        return self.__channel_segments.get(ch, [])

    def _get_mask_list_for_display_channel(self, channel) -> list[segment]:
        """
        Return the visible mask list for the requested display channel.
        """
        if channel == "DAPI":
            return self.get_nucleus_segments()
        return self._get_seg_list_for_channel(channel)

    def _get_rgb_for_channel(self, ch):
        """Return the RGB display image for one cytoplasm channel."""
        if ch not in self.__channel_rgb_cache:
            base_img = self.__img_np_cyto.get(ch, self.__img_np_nucleus_normalized)
            self.__channel_rgb_cache[ch] = grayscale_to_rgb(base_img)
        return self.__channel_rgb_cache[ch]

    def _get_rgb_for_display_channel(self, channel):
        """
        Return the RGB image used when the requested display channel is active.
        """
        if channel == "DAPI":
            return grayscale_to_rgb(self.__img_np_nucleus_normalized)
        return self._get_rgb_for_channel(channel)

    def getImgNumpyRGBForChannel(self, channel):
        """Return the RGB display image for DAPI or one cytoplasm channel."""
        return self._get_rgb_for_display_channel(channel)

    def getCompositeChannelImages(self) -> dict[str, np.ndarray]:
        """Return the grayscale display image of DAPI and each loaded cytoplasm channel."""
        images = {"DAPI": self.__img_np_nucleus_normalized}
        for ch in self.available_channels:
            if ch in self.__img_np_cyto:
                images[ch] = self.__img_np_cyto[ch]
        return images

    @property
    def current_channel_mask(self):
        """Returns the mask list that belongs to the currently shown channel."""
        return self._get_mask_list_for_display_channel(self.__current_channel)

    @current_channel_mask.setter
    def current_channel_mask(self, value):
        """Stores masks on the channel that is currently being shown."""
        self.set_segments(self.__current_channel, value)

    def get_visible_masks(self) -> list[segment]:
        """Returns the masks that should be shown for the current channel."""
        return list(self.current_channel_mask or [])


    def set_mask_for_all_channels(self, mask_list):
        """
        Sets the same mask list for all available channels in this frame.
        Used by Apply Channel Mask.
        """
        for ch in self.available_channels:
            self.set_segments(ch, mask_list)

    def get_pairings(self, channel) -> dict:
        """
        Return the stored nucleus-to-cytoplasm pairing for one channel.
        """
        if channel is None:
            return make_empty_pairing_result()
        return self.__channel_pairings.get(channel, make_empty_pairing_result())

    def set_pairings(self, channel, pairing_result: dict) -> None:
        """
        Store the nucleus-to-cytoplasm pairing result for one channel.
        """
        if channel is None:
            return
        self.__channel_pairings[channel] = pairing_result if pairing_result is not None else make_empty_pairing_result()

    def copy_pairings(self, source_channel, target_channels: list[str]) -> None:
        """
        Copy one channel's pairing result to other cytoplasm channels.
        """
        source_pairing = self.get_pairings(source_channel)
        for channel in target_channels:
            self.set_pairings(channel, clone_pairing_result(source_pairing))

    def update_pairings_for_channel(self, channel) -> dict:
        """
        Rebuild the pairing result for one cytoplasm channel.
        """
        segs = self.get_segments(channel)
        pairing_result = build_pairing_result(self.get_nucleus_segments(), segs)
        self.set_pairings(channel, pairing_result)
        return pairing_result

    @bbox.setter
    def bbox(self, value: list[box]):
        """Store editable nucleus prompt boxes for this frame."""
        self.__bbox = value
        self.bbox_generated = True if value else False
    
    @property
    def boundingBoxRevised(self):
        """Return finalized nucleus prompt coordinates for export or saving."""
        if self.noBbox():
            return []
        return [b.final for b in self.bbox]
    
    @property
    def bbox_generated(self) -> bool:
        """Return True when nucleus prompt boxes are ready."""
        return self.__bbox_generated
    
    @bbox_generated.setter
    def bbox_generated(self, value: bool):
        """Store whether nucleus prompt boxes are ready and refresh the thumbnail."""
        self.__bbox_generated = value
        # Box generation runs on worker threads; the select-mode check reads a Tk variable
        if not self._is_main_thread():
            self.gui.getRoot().after(0, self._update_thumbnail_unless_select_mode)
            return
        self._update_thumbnail_unless_select_mode()

    def _update_thumbnail_unless_select_mode(self):
        """Refresh the thumbnail unless frame-select mode is on."""
        if not self.gui.getFuncButton().selectButtonPressed():
            self.update_thumbnail()
    @segment.setter
    def segment(self, value):
        """Store masks on the currently selected channel."""
        self.set_segments(self.__current_channel, value)

    @segment.deleter
    def segment(self):
        """Clear masks from the currently selected channel."""
        self.set_segments(self.__current_channel, [])

    @property
    def segment_generated(self) -> bool:
        """Return True when cytoplasm masks have been generated."""
        return self.__segment_generated

    @segment_generated.setter
    def segment_generated(self, value: bool):
        """Store whether cytoplasm masks exist and refresh the thumbnail."""
        self.__segment_generated = value
        self.update_thumbnail()

    def on_click(self, event):
        """
        Handles what happens to the GUI depending on which mode
        they are in when the user clicks on the thumbnail and sets
        it to focus
        """
        self.gui.getSeasoning().update_channel_selector_for_image(self)
        self.gui.getStove().dump()
        from ..services.session_manager import SessionManager
        prev_thumbnail = SessionManager.getBuffer()
        if prev_thumbnail: del prev_thumbnail.highlighted
        self.highlighted = "red"

        func_btn = self.gui.getFuncButton()
        bbox_on = func_btn.bboxButtonPressed()
        seg_on = func_btn.displayMaskButtonPressed()

        # --- Select Mode ---
        if func_btn.selectButtonPressed():
            self.selected = not self.selected # calls the selected setter, which then updates the thumbnail_state to "crossout"
        # --- Both BBOX and SEGMENT Mode ---
        elif bbox_on and seg_on:
            if prev_thumbnail:
                prev_thumbnail.drawBbox = False
                prev_thumbnail.drawSegmentation = False
            self.drawBbox = True
            self.drawSegmentation = True
        # --- BBOX Mode ---
        elif bbox_on:
            buffer = box.getBuffer()
            if buffer: buffer.selected = False
            if prev_thumbnail: prev_thumbnail.drawBbox = False
            self.drawBbox = True
        # --- Segment Mode ---
        elif seg_on:
            if prev_thumbnail: prev_thumbnail.drawSegmentation = False
            self.drawSegmentation = True
            
        SessionManager.setBuffer(self)
        self.gui.getStove().cook(self)
    
    def on_multi_toggle(self, event):
        """
        Toggle one frame for cytoplasm segmentation without changing focus.

        Args:
        - event : thumbnail click while cytoplasm frame-selection mode is on
        """
        if self.gui.getFuncButton().frameSegButtonPressed():
            self.__selected_for_segmentation = not self.__selected_for_segmentation
            self.update_thumbnail()
            return "break"


    
    # --- Updating Thumbnail --- 
    @property
    def thumbnail(self) -> str:
        """Return the current thumbnail display state."""
        return self.__thumbnail_state
    @thumbnail.setter
    def thumbnail(self, value: str): 
        """
        Whenever self.thumbnail_state is assigned a value, this method is called to 
        update the image overlawy
        """
        self.__thumbnail_state = value
        self.getLabel().config(image=self._get_thumbnail_image_for_state(value))

    @thumbnail.deleter
    def thumbnail(self):
        """Remove this thumbnail from the gallery view."""
        self.getLabel().pack_forget()

    def update_thumbnail(self):
        """
        Rebuild the thumbnail image for the currently displayed channel.
        Calls from worker threads are moved to the Tk main thread, because Tk images and widgets are not thread-safe.
        """
        if not self._is_main_thread():
            self.gui.getRoot().after(0, self.update_thumbnail)
            return
        self.__img_np_rgb = self._get_rgb_for_display_channel(self.__current_channel)
        self.__img_pil_thumbnail = Image.fromarray(self.__img_np_rgb).resize((64, 64))
        self.__img_tk_thumbnail = ImageTk.PhotoImage(self.__img_pil_thumbnail)

        # Clear cached overlays so they are rebuilt for the new channel
        self.__img_tk_thumbnail_bbox = None
        self.__img_tk_thumbnail_select = None
        self.__img_tk_thumbnail_crossout = None
        self.__img_tk_thumbnail_segmented = None
        self.__img_tk_thumbnail_mask_generated = None
        self.__img_tk_thumbnail_segmentation_selected = None
        self.__img_tk_thumbnail_selected_and_segmented = None

        if not self.selected:
            self.thumbnail = "crossout"
            return
        self.thumbnail = self._get_mode_thumbnail_state()

    @staticmethod
    def _is_main_thread() -> bool:
        """Return True when running on the Tk main thread."""
        return threading.current_thread() is threading.main_thread()

    def _get_thumbnail_image_for_state(self, state: str):
        """
        Return the Tk image that matches the current thumbnail state.
        """
        if state == "default":
            return self.__img_tk_thumbnail
        cached = self._get_cached_thumbnail_image(state)
        if cached is not None:
            return cached
        return self._build_and_cache_thumbnail_image(state)

    def _get_cached_thumbnail_image(self, state: str):
        """
        Return a cached thumbnail image for one state when it already exists.
        """
        if state == "bbox":
            return self.__img_tk_thumbnail_bbox
        if state == "selected":
            return self.__img_tk_thumbnail_select
        if state == "crossout":
            return self.__img_tk_thumbnail_crossout
        if state == "mask_generated":
            return self.__img_tk_thumbnail_mask_generated
        if state == "segmentation_selected":
            return self.__img_tk_thumbnail_segmentation_selected
        if state == "segmented":
            return self.__img_tk_thumbnail_segmented
        if state == "segmentation_selected_and_segmented":
            return self.__img_tk_thumbnail_selected_and_segmented
        return self.__img_tk_thumbnail

    def _build_and_cache_thumbnail_image(self, state: str):
        """
        Build one state image from the current base thumbnail and cache it.
        """
        thumbnail_pil = self._build_thumbnail_pil_for_state(state)
        thumbnail_tk = ImageTk.PhotoImage(thumbnail_pil)
        self._set_cached_thumbnail_image(state, thumbnail_pil, thumbnail_tk)
        return thumbnail_tk

    def _build_thumbnail_pil_for_state(self, state: str):
        """
        Build one thumbnail overlay image directly from the current base thumbnail.
        """
        thumbnail_pil = self.__img_pil_thumbnail.copy()
        drawer = ImageDraw.Draw(thumbnail_pil)
        if state == "bbox":
            self._draw_right_status_dots(drawer)
        elif state == "selected":
            self._draw_thumbnail_dot(drawer, (5, 5, 15, 15), (0, 255, 0))
        elif state == "crossout":
            self._draw_thumbnail_crossout(drawer)
        elif state == "mask_generated":
            self._draw_right_status_dots(drawer)
        elif state == "segmentation_selected":
            self._draw_thumbnail_dot(drawer, (5, 5, 15, 15), (0, 255, 0))
            self._draw_right_status_dots(drawer)
        elif state == "segmented":
            self._draw_right_status_dots(drawer)
        elif state == "segmentation_selected_and_segmented":
            self._draw_right_status_dots(drawer)
        return thumbnail_pil

    def _draw_right_status_dots(self, drawer) -> None:
        """Draw the ordered right-side status dots for one thumbnail."""
        if self.bbox_generated:
            self._draw_thumbnail_dot(
                drawer,
                self.CENTER_COMPUTED_DOT,
                self.CENTER_COMPUTED_COLOR,
            )
        if self.has_nucleus_segments():
            self._draw_thumbnail_dot(
                drawer,
                self.NUCLEUS_SEGMENTED_DOT,
                self.NUCLEUS_SEGMENTED_COLOR,
            )
        if self.has_all_channel_segments():
            self._draw_thumbnail_dot(
                drawer,
                self.CYTOPLASM_SEGMENTED_DOT,
                self.CYTOPLASM_SEGMENTED_COLOR,
            )

    def _set_cached_thumbnail_image(self, state: str, thumbnail_pil, thumbnail_tk) -> None:
        """
        Store one rendered thumbnail image in the cache for later reuse.
        """
        if state == "bbox":
            self.__img_tk_thumbnail_bbox = thumbnail_tk
        elif state == "selected":
            self.__img_tk_thumbnail_select = thumbnail_tk
        elif state == "crossout":
            self.__img_tk_thumbnail_crossout = thumbnail_tk
        elif state == "mask_generated":
            self.__img_tk_thumbnail_mask_generated = thumbnail_tk
        elif state == "segmentation_selected":
            self.__img_tk_thumbnail_segmentation_selected = thumbnail_tk
        elif state == "segmented":
            self.__img_tk_thumbnail_segmented = thumbnail_tk
        elif state == "segmentation_selected_and_segmented":
            self.__img_tk_thumbnail_selected_and_segmented = thumbnail_tk

    def _draw_thumbnail_dot(self, drawer, bounds: tuple[int, int, int, int], color: tuple[int, int, int]) -> None:
        """
        Draw one colored state dot on a thumbnail image.
        """
        drawer.ellipse(bounds, fill=color)

    def _draw_thumbnail_crossout(self, drawer) -> None:
        """
        Draw the red crossout marker on a thumbnail image.
        """
        drawer.line((5, 5, 15, 15), fill=(255, 0, 0), width=2)
        drawer.line((5, 15, 15, 5), fill=(255, 0, 0), width=2)


    def _setup_gallery_thumbnail_label_bindings(self, label):
        """
        Connect mouse clicks on the thumbnail to this frame's selection handlers.
        """
        # Back reference and bring to front
        label._abs = self
        label.lift()

        # Rebuild bindtags so widget tag comes first
        wname = str(label)
        tags = [t for t in label.bindtags() if t != wname]
        tags.insert(0, wname)
        label.bindtags(tuple(tags))

        # Main bindings, add="+" so we don’t overwrite each other
        label.bind("<Button-1>", self.on_multi_toggle, add="+")
        label.bind("<Button-1>", self.on_click, add="+")
        label.bind("<Button-2>", self.on_click, add="+")
        label.bind("<Button-3>", self.on_click, add="+")
        label.bind("<Control-Button-1>", self.on_multi_toggle, add="+")
        label.bind("<Control-Button-3>", self.on_multi_toggle, add="+")

    # --- Helper functions ---
    @property
    def highlighted(self) -> str:
        """Return the highlight color used for the focused frame."""
        return self.__highlighted

    @highlighted.setter
    def highlighted(self, color: str):
        """Mark this frame as focused using a colored border."""
        self.__highlighted = color
        self.getLabel().config(borderwidth=2, background=color)

    @highlighted.deleter
    def highlighted(self):
        """Remove the focus border from this frame."""
        self.__highlighted = None
        self.getLabel().config(borderwidth=0, background="black")

    @property
    def drawBbox(self) -> bool:
        """Return True when nucleus prompt boxes should be visible."""
        return self.__drawBbox

    @drawBbox.setter
    def drawBbox(self, value: bool):
        """Show or hide editable nucleus prompt boxes on the canvas."""
        if not self.bbox_generated:
            self.gui.popBox("w", "No Nucleus Prompts", "No nucleus prompts are available for this image")
            self.__drawBbox = False
            return
        else:
            try:
                for b in self.bbox:
                    try:
                        b.draw = value
                        if not value:
                            box.clearBufferAndDeselect()
                    except Exception:
                        logger.warning("Error setting drawBbox for sample %s", self.sample_id, exc_info=True)
                        continue
            except Exception:
                logger.warning("Error in drawBbox setter for sample %s", self.sample_id, exc_info=True)
        
        try:
            self.gui.getStove().canvas.draw()
        except Exception:
            logger.warning("Error drawing canvas in drawBbox for sample %s", self.sample_id, exc_info=True)
        
        self.__drawBbox = value

    @property
    def drawSegmentation(self) -> bool:
        """Return True when segmentation masks should be visible."""
        return self.__drawSeg
    @drawSegmentation.setter
    def drawSegmentation(self, value: bool):
        """Shows or hides the masks for the channel the user is viewing."""
        segs = self.get_visible_masks()
        stove = self.gui.getStove()
        stove._batch_segment_draw = True
        try:
            for s in segs:
                s.draw = bool(value)
        finally:
            stove._batch_segment_draw = False
        try:
            stove.canvas.draw_idle()
        except Exception:
            pass
        self.__drawSeg = bool(value)

    def findBoxFromPoint(self, x: float, y: float) -> box:
        """
        Determines which bbox object contains the clicked point. 
        Used during editing bbox
        """
        for b in self.bbox:
            if b.contains(x, y):
                return b
        return None
    def findSegFromPoint(self, x: float, y: float) -> segment:
        """
        Determines which segment object contains the clicked point. 
        Used during editing segment
        """
        for s in self.current_channel_mask:
            if s.contains(x, y):
                return s
        return None
    def getImgNumpyRGB(self) -> np.ndarray:
        """
        Used in stove.py and tools_pannel.py
        """
        return self.__img_np_rgb
    def getLabel(self) -> tkinter.Label:
        """
        Provide access to label so that other methods in the class can update the thumbnail
        """
        return self.__label
    def getNucleusPath(self) -> pathlib.Path:
        """Return the saved DAPI image path for this frame."""
        return self.__nucleus_path

    def getCytoplasmChannelsAndPaths(self) -> dict[str, pathlib.Path]:
        """Return cytoplasm channel paths keyed by channel name."""
        return {
            ch: self.__channels_and_paths[ch]
            for ch in self.__cyto_channels
            if ch in self.__channels_and_paths
        }

    def getCytoplasmPaths(self) -> tuple[pathlib.Path, ...]:
        """Return the saved cytoplasm image paths for this frame."""
        return tuple(self.__cyto_paths)
    #---Remove when refactoring---
    def noBbox(self) -> bool:
        """Return True when this frame does not have editable bbox objects."""
        return not len(self.__bbox)
    def getNucleusCenters(self) -> list[tuple]:
        """Return the computed nucleus center points for this frame."""
        return self.nucleus_centers
