import threading
import logging
import csv
import pathlib
import time
from concurrent.futures import ThreadPoolExecutor

from ..services.bundle_data import bundle
from ..services.apply_channel_mask import apply_channel_mask_to_frames
from ..services.segmentation import describe_failed_frames
from ..services.worker_limits import box_generation_worker_limit, segmentation_worker_limit
from ..gui.abstract import abstract


logger = logging.getLogger('fishcore')


class SessionManager:
    """Coordinates pool-wide state changes for every loaded frame."""

    __pool = []
    __buffer = None
    __importPath = None
    __segmentation_timing_rows = []
    __segmentation_timing_lock = threading.Lock()
    __bbox_generation_jobs = 0
    __bbox_generation_lock = threading.Lock()
    # --- Pool Management ---
    @classmethod
    def addToPool(cls, abstract_object):
        """
        Called when a new frame is loaded. 
        Adds this new abstract object to the current pool.
        """
        cls.__pool.append(abstract_object)

    @classmethod
    def getPool(cls):
        """
        Returns the list of all abstract objects currently managed in the session.
        """
        return cls.__pool

    @classmethod
    def setBuffer(cls, abstract_object: abstract):
        """
        Set one frame (abstract object) to focus
        """
        cls.__buffer = abstract_object

    @classmethod
    def getBuffer(cls):
        """
        Get focused frame        
        """
        return cls.__buffer

    # --- Selection/Focus Management ---
    @classmethod
    def selectAll(cls):
        """
        Marks all objects in the pool as selected.
        Used when the user turns the "select" mode on.
        """
        for abstract_object in cls.getPool():
            abstract_object.selected = True

    @classmethod
    def removeUnselected(cls):
        """
        Removes unselected frame from pool
        Resets the thumbnail for all objects and deletes the thumbnail
        for unselected ones. Then refocuses.
        """
        new_pool = []
        for abstract_object in list(cls.getPool()):
            if not isinstance(abstract_object, abstract):
                logger.debug(f"Object {abstract_object} is not an instance of abstract. Skipping.")
                continue
            if abstract_object.selected:
                abstract_object.update_thumbnail()
                new_pool.append(abstract_object)
            else:
                try:
                    del abstract_object.thumbnail  # hides from UI
                except Exception as e:
                    logger.debug(f"Failed to delete thumbnail for {abstract_object.sample_id}: {e}")
        cls.__pool = new_pool
        cls.__buffer = None
        cls.sendFirst()

    @classmethod
    def sendFirst(cls):
        """
        Focuses the first selected object in the pool
        """
        for abstract_object in cls.getPool():
            if not isinstance(abstract_object, abstract):
                logger.debug(f"Object {abstract_object} is not an instance of abstract. Skipping.")
                return
            if abstract_object.selected:
                abstract_object.on_click(None)
                return
            
    @classmethod
    def remove_segmentation_selection(cls):
        """
        Deselects all frames for segmentation in the pool.
        Ensures a clean state for new operations
        """
        for abstract_object in cls.getPool():
            if not isinstance(abstract_object, abstract):
                logger.debug(f"Object {abstract_object} is not an instance of abstract. Skipping.")
                continue 
            abstract_object.selected_for_segmentation = False  

    # --- Save/Segment/Batch Operations ---
    @classmethod
    def setImportDirectory(cls, folder):
        cls.__importPath = folder
    
    @classmethod
    def getImportDirectory(cls):
        return cls.__importPath

    @classmethod
    def generate_bboxes(cls, gui, frames=None):
        """Start background nucleus center generation for the given frames, or every loaded frame."""
        abstracts = cls.getPool() if frames is None else list(frames)
        if not abstracts:
            return

        with cls.__bbox_generation_lock:
            cls.__bbox_generation_jobs += 1

        def job():
            start = time.perf_counter()
            try:
                max_workers = box_generation_worker_limit(len(abstracts))
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    for abs_obj in abstracts:
                        executor.submit(cls._generate_one_bbox, gui, abs_obj)
                logger.info(
                    "Prepared nucleus bbox and centers for %s frames in %.2f seconds",
                    len(abstracts),
                    time.perf_counter() - start,
                )
            finally:
                with cls.__bbox_generation_lock:
                    cls.__bbox_generation_jobs -= 1

        threading.Thread(target=job, daemon=True).start()

    @classmethod
    def isGeneratingBboxes(cls) -> bool:
        """Return True while background nucleus box generation is still running."""
        with cls.__bbox_generation_lock:
            return cls.__bbox_generation_jobs > 0

    @classmethod
    def _generate_one_bbox(cls, gui, abs_obj):
        """Prepare nucleus centers and masks for one frame in the background."""
        try:
            _ = abs_obj.bbox
        except Exception:
            # The worker pool would otherwise hide this error and the frame would silently stay without boxes
            logger.exception("Nucleus box generation failed for sample %s", abs_obj.sample_id)
            return
        cls._refresh_if_loaded(gui, abs_obj)

    @classmethod
    def _refresh_if_loaded(cls, gui, abs_obj):
        loaded = gui.getStove().getLoaded()
        if loaded is not abs_obj:
            return
        gui.getRoot().after(0, lambda a=abs_obj: gui.getStove().cook(a))

    @classmethod
    def grabPool(cls) -> list['bundle']:
        """
        Overview: 
            Collects all selected frames and packages their data using the bundle class in services/bundle_data.
            Iterates over all abstract objects in the pool, and for each selected frame,
            creates a bundle object containing nucleus path, cytoplasm paths, revised bounding boxes,
            and revised segmentation masks. This is useful for saving session state and loading data.

        Returns:
            list[bundle]: A list of bundle objects, one for each selected frame.
        """
        result = []
        for abstract_object in cls.getPool():
            if not isinstance(abstract_object, abstract):
                logger.debug(f"Object {abstract_object} is not an instance of abstract. Skipping.")
                continue 
            if abstract_object.selected:
                seg_dict = {}
                for ch in abstract_object.available_channels:
                    seg_dict[ch] = [s._segment__data.T for s in abstract_object.get_segments(ch)]
                bundled_info_for_save = bundle(
                    abstract_object.sample_id,
                    nucleus_path=abstract_object.getNucleusPath(),
                    cyto_paths=list(abstract_object.getCytoplasmPaths()),
                    bbox=abstract_object.boundingBoxRevised,
                    segment=seg_dict,
                    nucleus_segment=[s._segment__data.T for s in abstract_object.get_nucleus_segments()],
                    selected_channel=abstract_object.selected_channel,
                )
                result.append(bundled_info_for_save)
        return result

    @classmethod
    def get_all_available_channels(cls):
        """
        Returns a sorted list of all unique channels present in the current pool.
        """
        channels = set()
        for abs_obj in cls.getPool():
            # No hasattr needed, all abstract objects have available_channels
            channels.update(abs_obj.available_channels)
        return sorted(channels)
    
    @classmethod
    def apply_channel_mask_to_frames(cls, source_channel, selected_frames, target_channels, on_done=None):
        apply_channel_mask_to_frames(cls, source_channel, selected_frames, target_channels, on_done=on_done)


    @classmethod
    def segment_selected(cls, gui, frames_to_resegment=()):
        """
        Runs segmentation on all frames that the user has marked as "selected for segmentation".
        Frames in frames_to_resegment replace their stored masks; other frames only fill in missing channels.
        """
        with cls.__segmentation_timing_lock:
            cls.__segmentation_timing_rows = []

        selected_frames = cls._get_selected_frames()
        if not selected_frames:
            return

        gui.popBox("i", "Segmentation", f"Started segmentation for {len(selected_frames)} images.")

        def monitor_threads():
            failed_frames = []
            try:
                max_workers = segmentation_worker_limit(gui.getCytoplasmBackend(), len(selected_frames))
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [
                        (abs_obj, executor.submit(cls._segment_each, abs_obj, gui, abs_obj in frames_to_resegment))
                        for abs_obj in selected_frames
                    ]
                    for abs_obj, future in futures:
                        try:
                            future.result()
                        except Exception as error:
                            # One failed frame must not stop the others or leave the button stuck in "running"
                            logger.exception("Cytoplasm segmentation failed for sample %s", abs_obj.sample_id)
                            failed_frames.append(f"{abs_obj.sample_id}: {error}")
                cls._export_segmentation_timing_csv()
            finally:
                # Tk variables and widgets must only be changed on the main thread
                gui.getRoot().after(0, lambda: gui.getFuncButton().toggle["SEGMENTATION_SELECTION"].set(0))
                gui.getRoot().after(0, lambda: gui.getFuncButton()._set_cytoplasm_segment_running(False))
            if failed_frames:
                failure_message = describe_failed_frames("Cytoplasm segmentation", failed_frames)
                gui.getRoot().after(0, lambda: gui.popBox("e", "Cytoplasm Segmentation Error", failure_message))

        threading.Thread(target=monitor_threads, daemon=True).start()


    @classmethod
    def frames_with_masks(cls, channels) -> list:
        """Imported frames that already have cytoplasm masks in at least one of these channels."""
        return [
            abs_obj for abs_obj in cls.getPool()
            if isinstance(abs_obj, abstract) and any(abs_obj.get_segments(ch) for ch in channels)
        ]

    @classmethod
    def resegment_channels(cls, gui, channels, frames=None, on_done=None) -> int:
        """
        Segment these channels again in these frames (None = every imported frame that is not crossed out), replacing
        their masks; a frame without masks gets new ones. Each frame redoes only the channels it has; nucleus masks and
        the other channels are not touched. Runs in the background; on_done runs on the main thread.
        Returns the number of frames that will be resegmented.
        """
        if frames is None:
            frames = [abs_obj for abs_obj in cls.getPool() if isinstance(abs_obj, abstract) and abs_obj.selected]
        work = [(abs_obj, [ch for ch in channels if ch in abs_obj.available_channels]) for abs_obj in frames]
        work = [(abs_obj, frame_channels) for abs_obj, frame_channels in work if frame_channels]
        if not work:
            if on_done:
                on_done()
            return 0

        def job():
            failed_frames = []
            try:
                gui.getRoot().after(0, lambda: gui.getFuncButton()._set_cytoplasm_segment_running(True))
                max_workers = segmentation_worker_limit(gui.getCytoplasmBackend(), len(work))
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [
                        (abs_obj, executor.submit(cls._segment_each, abs_obj, gui, True, frame_channels))
                        for abs_obj, frame_channels in work
                    ]
                    for abs_obj, future in futures:
                        try:
                            future.result()
                        except Exception as error:
                            logger.exception("Cytoplasm resegmentation failed for sample %s", abs_obj.sample_id)
                            failed_frames.append(f"{abs_obj.sample_id}: {error}")
            finally:
                gui.getRoot().after(0, lambda: gui.getFuncButton()._set_cytoplasm_segment_running(False))
                if on_done:
                    gui.getRoot().after(0, on_done)
            if failed_frames:
                message = describe_failed_frames("Cytoplasm resegmentation", failed_frames)
                gui.getRoot().after(0, lambda: gui.popBox("e", "Cytoplasm Segmentation Error", message))

        threading.Thread(target=job, daemon=True).start()
        return len(work)

    @classmethod
    def _get_selected_frames(cls):
        """
        Returns frames that are selected for segmentation
        """
        selected_frames = [
            abstract_object for abstract_object in cls.getPool()
            if isinstance(abstract_object, abstract) and abstract_object.selected_for_segmentation
        ]
        logger.debug(
            f"Segmenting {len(selected_frames)} images: "
            f"{[str(abstract_object.getNucleusPath().name) for abstract_object in selected_frames]}"
        )
        return selected_frames

    @classmethod
    def _ui_show_segmented(cls, a, gui):
        a.thumbnail = "segmented" # refresh thumbnail so the right-side status stack is rebuilt
        a.selected_for_segmentation = False
        if a is cls.getBuffer() and gui.getFuncButton().displayMaskButtonPressed():
            a.drawSegmentation = True


    @classmethod
    def _segment_each(cls, abs_obj: abstract, gui, resegment: bool = False, channels=None):
        """
        Run segmentation for every available channel in one frame without asking the user.
        channels: only these channels (None = every available channel).
        """
        thread_name = threading.current_thread().name
        logger.debug(f"Thread {thread_name} STARTED for sample {abs_obj.sample_id}")
        start = time.perf_counter()

        # segment_channel takes the channel directly, so selected_channel (owned by the UI) is never changed here
        channels_to_segment = [ch for ch in abs_obj.available_channels if channels is None or ch in channels]
        for ch in channels_to_segment:
            if abs_obj.get_segments(ch) and not resegment:
                continue
            abs_obj.segment_channel(ch, use_stored_masks=False)
        abs_obj.segment_generated = abs_obj.has_all_channel_segments()

        elapsed = time.perf_counter() - start
        num_masks = len(abs_obj.get_segments(abs_obj.selected_channel))
        frame_number = f"s{str(abs_obj.sample_id).zfill(3)}"
        with cls.__segmentation_timing_lock:
            cls.__segmentation_timing_rows.append({
                "frame_number": frame_number,
                "segmentation_seconds": round(elapsed, 3),
                "num_masks_predicted": num_masks,
            })

        gui.getRoot().after(0, lambda a=abs_obj: cls._ui_show_segmented(a, gui))
        logger.debug(f"Thread {thread_name} FINISHED for sample {abs_obj.sample_id} in {elapsed:.2f}s")



    @classmethod
    def _export_segmentation_timing_csv(cls):
        import_dir = cls.getImportDirectory()
        if import_dir is None:
            logger.warning("No import directory set; skipping segmentation timing export.")
            return

        if not cls.__segmentation_timing_rows:
            logger.warning("No segmentation timing rows to export.")
            return

        import_dir = pathlib.Path(import_dir)
        out_path = import_dir / f"{import_dir.name}_segmentation_timing.csv"

        rows = sorted(cls.__segmentation_timing_rows, key=lambda r: r["frame_number"])

        with open(out_path, "w", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=["frame_number", "segmentation_seconds", "num_masks_predicted"],
            )
            writer.writeheader()
            writer.writerows(rows)

        logger.info("Saved segmentation timing table to %s", out_path)
