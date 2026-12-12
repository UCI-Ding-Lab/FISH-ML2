import tkinter as tk
from dataclasses import replace

import numpy as np
from PIL import Image, ImageTk

from ..utils.image_preprocessing import (
    CELLPROB_RANGE,
    DEFAULT_SETTINGS,
    EXTRA_BLUR_PX,
    WHITE_POINT_K,
    PreprocessingSettings,
    finish_cytoplasm_image,
)

PREVIEW_SIZE = 320
FALLBACK_CHANNELS = ("488", "594", "647")  # shown before any frame is imported


def open_preprocessing_window(gui):
    """
    Show the Image Preprocessing window. Each cytoplasm channel has its own optional extra blur (off by default) and
    cell probability (0 to -5), with a preview of that channel; the white point is always k = 3. Apply stores the
    settings (the changed channels are reprocessed); Apply & Resegment also redoes those channels' masks.
    """
    root = gui.getRoot()
    channels = _cytoplasm_channels() or list(FALLBACK_CHANNELS)
    saved = {ch: gui.getPreprocessingSettings(ch) for ch in channels}
    draft = dict(saved)  # what the user has set so far, per channel

    popup = tk.Toplevel(root)
    popup.title("Image Preprocessing")
    popup.resizable(False, False)

    first = _preview_channel(channels)
    channel = tk.StringVar(master=popup, value=first)
    cellprob = tk.DoubleVar(master=popup, value=draft[first].cellprob)
    blur = tk.BooleanVar(master=popup, value=draft[first].blur)

    tk.Label(popup, text=f"Each channel has its own settings. White point:\n"
                         f"k = {WHITE_POINT_K:g} (background + {WHITE_POINT_K:g} x noise), bright blobs left out.",
             fg="gray", justify=tk.LEFT).pack(anchor="w", padx=12, pady=(10, 4))

    channel_row = tk.Frame(popup)
    channel_row.pack(fill=tk.X, padx=12, pady=4)
    tk.Label(channel_row, text="Channel:").pack(side=tk.LEFT)
    tk.OptionMenu(channel_row, channel, *channels).pack(side=tk.LEFT, padx=6)
    changed_label = tk.Label(channel_row, fg="#b35900")
    changed_label.pack(side=tk.LEFT, padx=6)

    blur_box = tk.LabelFrame(popup, text="Extra smoothing (optional)")
    blur_box.pack(fill=tk.X, padx=12, pady=4)
    tk.Checkbutton(blur_box, text=f"Blur {EXTRA_BLUR_PX:g} px before the contrast boost",
                   variable=blur).pack(anchor="w", padx=8)
    tk.Label(blur_box, text="Try this if the masks resemble the nucleus.", fg="gray").pack(anchor="w", padx=8, pady=(0, 6))

    cellprob_box = tk.LabelFrame(popup, text="Cell probability")
    cellprob_box.pack(fill=tk.X, padx=12, pady=4)
    tk.Scale(cellprob_box, variable=cellprob, from_=CELLPROB_RANGE[1], to=CELLPROB_RANGE[0], resolution=0.5,
             orient=tk.HORIZONTAL, length=300, command=lambda _: store()).pack(anchor="w", padx=8)
    tk.Label(cellprob_box, text="More negative = also keeps pixels with a lower cell probability, so masks get bigger.\n"
                                f"Try it if the masks are undersegmented (too small). Default {DEFAULT_SETTINGS.cellprob:g}.",
             fg="gray", justify=tk.LEFT).pack(anchor="w", padx=8, pady=(0, 6))

    preview_box = tk.LabelFrame(popup, text="Preview")
    preview_box.pack(padx=12, pady=4)
    preview_caption = tk.Label(preview_box, fg="gray")
    preview_caption.pack()
    preview_label = tk.Label(preview_box)
    preview_label.pack(padx=6, pady=6)

    loading = [False]  # True while the widgets are being filled from a channel's settings

    def read_settings() -> PreprocessingSettings:
        """The shown channel's settings with the window's blur and cell probability (the white point is not changed here)."""
        return replace(draft[channel.get()], cellprob=float(cellprob.get()), blur=bool(blur.get()))

    def store():
        """Keep the widget values as the shown channel's settings."""
        if loading[0]:
            return
        draft[channel.get()] = read_settings()
        changed = changed_channels(saved, draft)
        changed_label.config(text=f"changed: {', '.join(changed)}" if changed else "")

    def refresh(*_):
        """Redraw the preview of the shown channel."""
        if loading[0]:
            return
        store()
        frame, prepared = _preview_source(channel.get())
        if prepared is None:
            preview_caption.config(text=f"No imported image for channel {channel.get()} yet.\n"
                                        "Import frames to preview it here.")
            preview_label.config(image="")
            return
        image = finish_cytoplasm_image(prepared, draft[channel.get()])
        thumbnail = Image.fromarray(image).resize((PREVIEW_SIZE, PREVIEW_SIZE), Image.BILINEAR)
        preview_label.image = ImageTk.PhotoImage(thumbnail, master=popup)  # keep a reference so Tk shows it
        preview_label.config(image=preview_label.image)
        preview_caption.config(text=f"{frame.sample_id} · channel {channel.get()}")

    def show_channel(*_):
        """Fill the widgets with the chosen channel's settings."""
        settings = draft[channel.get()]
        loading[0] = True
        cellprob.set(settings.cellprob)
        blur.set(settings.blur)
        loading[0] = False
        refresh()

    def reset():
        draft[channel.get()] = DEFAULT_SETTINGS
        show_channel()

    def apply(resegment: bool):
        store()
        changed = changed_channels(saved, draft)
        if not resegment:
            popup.destroy()
            if changed:
                gui.setPreprocessingSettings(changed)
            return
        frame, _ = _preview_source(channel.get())
        scope = ask_resegment_scope(popup, channel.get(), None if frame is None else str(frame.sample_id))
        if scope is None:
            return
        popup.destroy()
        resegment_channels, resegment_frames = resegment_targets(scope, channel.get(), channels, frame)
        gui.setPreprocessingSettings(changed, resegment_channels=resegment_channels, resegment_frames=resegment_frames)

    channel.trace_add("write", show_channel)
    blur.trace_add("write", refresh)

    button_row = tk.Frame(popup)
    button_row.pack(pady=10)
    tk.Button(button_row, text="Reset this channel", command=reset).pack(side=tk.LEFT, padx=5)
    tk.Button(button_row, text="Apply", command=lambda: apply(False)).pack(side=tk.LEFT, padx=5)
    tk.Button(button_row, text="Apply & Resegment", command=lambda: apply(True)).pack(side=tk.LEFT, padx=5)
    tk.Button(button_row, text="Cancel", command=popup.destroy).pack(side=tk.LEFT, padx=5)

    refresh()
    popup.transient(root)
    popup.grab_set()
    return popup


def changed_channels(saved: dict, draft: dict) -> dict:
    """The channels whose settings in the window differ from the stored ones: {channel: new settings}."""
    return {ch: s for ch, s in draft.items() if s != saved.get(ch)}


THIS, ALL = "this", "all"  # the choices in the Resegment window


def ask_resegment_scope(parent, channel: str, frame_name: str | None):
    """
    Ask which masks Apply & Resegment redoes: (channels, frames), each THIS or ALL, or None when cancelled.
    frame_name: the frame in the preview (None = no imported frame, so "This frame only" is greyed out).
    """
    dialog = tk.Toplevel(parent)
    dialog.title("Resegment")
    dialog.resizable(False, False)
    which_channels = tk.StringVar(master=dialog, value=THIS)
    which_frames = tk.StringVar(master=dialog, value=ALL)
    chosen = {"scope": None}

    choices = tk.Frame(dialog)
    choices.pack(anchor="w", padx=14, pady=(12, 4))
    tk.Label(choices, text="Channels:").grid(row=0, column=0, sticky="w", padx=(0, 6))
    tk.Radiobutton(choices, text=f"{channel} only", variable=which_channels, value=THIS).grid(row=0, column=1, sticky="w")
    tk.Radiobutton(choices, text="All channels", variable=which_channels, value=ALL).grid(row=0, column=2, sticky="w")
    tk.Label(choices, text="Frames:").grid(row=1, column=0, sticky="w", padx=(0, 6))
    tk.Radiobutton(choices, text="All frames", variable=which_frames, value=ALL).grid(row=1, column=1, sticky="w")
    tk.Radiobutton(choices, text=f"This frame only ({frame_name})" if frame_name else "This frame only",
                   variable=which_frames, value=THIS,
                   state=tk.NORMAL if frame_name else tk.DISABLED).grid(row=2, column=1, columnspan=2, sticky="w")
    tk.Label(dialog, text="Masks are replaced, including hand edits.\nNucleus masks are kept.",
             fg="gray", justify=tk.LEFT).pack(anchor="w", padx=14, pady=(4, 8))

    def choose():
        chosen["scope"] = (which_channels.get(), which_frames.get())
        dialog.destroy()

    button_row = tk.Frame(dialog)
    button_row.pack(pady=(0, 12))
    tk.Button(button_row, text="Resegment", command=choose).pack(side=tk.LEFT, padx=5)
    tk.Button(button_row, text="Cancel", command=dialog.destroy).pack(side=tk.LEFT, padx=5)

    dialog.transient(parent)
    dialog.grab_set()
    parent.wait_window(dialog)
    return chosen["scope"]


def resegment_targets(scope, shown_channel: str, all_channels: list, frame):
    """
    The channels and frames to resegment for a choice in the Resegment window.
    Returns (channels, frames); frames None = every imported frame that is not crossed out.
    """
    which_channels, which_frames = scope
    channels = [shown_channel] if which_channels == THIS else list(all_channels)
    frames = [frame] if which_frames == THIS else None
    return channels, frames


def _cytoplasm_channels() -> list:
    """Every cytoplasm channel of the imported frames, sorted."""
    from ..services.session_manager import SessionManager

    found = set()
    for frame in SessionManager.getPool() or []:
        found.update(ch for ch in frame.available_channels if frame.getPreparedCytoplasm(ch) is not None)
    return sorted(found)


def _preview_channel(channels: list) -> str:
    """The channel shown on the canvas when it is a cytoplasm channel, else the first one."""
    from ..services.session_manager import SessionManager

    shown = getattr(SessionManager.getBuffer(), "selected_channel", None)
    return shown if shown in channels else channels[0]


def _preview_source(channel: str):
    """A frame to preview this channel from (the focused one if it has the channel) and its prepared image."""
    from ..services.session_manager import SessionManager

    focused = SessionManager.getBuffer()
    frames = ([focused] if focused is not None else []) + list(SessionManager.getPool() or [])
    for frame in frames:
        prepared = frame.getPreparedCytoplasm(channel)
        if prepared is not None:
            return frame, prepared
    return None, None


def settings_change_images(old: PreprocessingSettings, new: PreprocessingSettings) -> bool:
    """True when the new settings give different cytoplasm images (the cell probability alone does not)."""
    if old.white_mode != new.white_mode or old.blur != new.blur:
        return True
    return new.white_mode == "percentile" and not np.isclose(old.percentile, new.percentile)
