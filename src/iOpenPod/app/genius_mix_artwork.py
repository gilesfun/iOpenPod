"""Cover intent and a byte-only rendering seam for qualified native Mix artwork."""

from collections.abc import Callable, Mapping, Sequence

from PIL import Image

from device_registry import DeviceProfile, FeatureSupport
from iOpenPod.app.genius_mixes import MixState
from iPodDB.library import (
    ArtworkPixels,
    CoverFormat,
    CoverPixelFormat,
    GeniusMixArtwork,
)

type MixCoverRenderer = Callable[[str, int], ArtworkPixels]


def mix_artwork_format(profile: DeviceProfile) -> CoverFormat | None:
    if (
        profile.capabilities.genius.mix_artwork is not FeatureSupport.SUPPORTED
        or profile.capabilities.genius.mixes is not FeatureSupport.SUPPORTED
    ):
        return None
    if profile.family == "iPod Classic":
        return CoverFormat(1069, 142, 142, 284, CoverPixelFormat.RGB565_LE)
    if profile.family == "iPod Nano" and profile.generation == "7th Gen":
        return CoverFormat(1010, 240, 240, 480, CoverPixelFormat.RGB565_LE)
    return None


def _square_tile(pixels: ArtworkPixels, width: int, height: int) -> Image.Image:
    image = Image.frombytes("RGB", (pixels.width, pixels.height), pixels.rgb888)
    if image.width != image.height:
        side = min(image.width, image.height)
        left = (image.width - side) // 2
        top = (image.height - side) // 2
        image = image.crop((left, top, left + side, top + side))
    return image.resize((width, height), Image.Resampling.LANCZOS)


def compose_mix_collage(
    tiles: Sequence[ArtworkPixels],
    size: int,
) -> ArtworkPixels:
    """Compose up to four album covers into a 2x2 quadrant grid for Mix artwork.

    Nano 7 splits the 240x240 Mix cover into four 120x120 quadrants during its
    selection animation; placing one complete album cover in each quadrant
    matches native iTunes Mix artwork.
    """
    if not tiles:
        raise ValueError("A Mix collage requires at least one artwork tile")
    if size < 2:
        raise ValueError("Mix collage size must be at least 2 pixels")
    chosen = tuple(tiles[:4])
    if len(chosen) == 4:
        slots = (chosen[0], chosen[1], chosen[2], chosen[3])
    elif len(chosen) == 3:
        slots = (chosen[0], chosen[1], chosen[2], chosen[0])
    elif len(chosen) == 2:
        slots = (chosen[0], chosen[1], chosen[1], chosen[0])
    else:
        slots = (chosen[0], chosen[0], chosen[0], chosen[0])

    left_w = size // 2
    right_w = size - left_w
    top_h = size // 2
    bottom_h = size - top_h
    quadrants = (
        (0, 0, left_w, top_h),
        (left_w, 0, right_w, top_h),
        (0, top_h, left_w, bottom_h),
        (left_w, top_h, right_w, bottom_h),
    )
    canvas = Image.new("RGB", (size, size))
    for tile, (x, y, w, h) in zip(slots, quadrants, strict=True):
        canvas.paste(_square_tile(tile, w, h), (x, y))
    return ArtworkPixels(size, size, canvas.tobytes())


def mix_artwork_updates(
    before: MixState,
    after: MixState,
    *,
    render_cover: MixCoverRenderer | None,
    size: int = 142,
    collage_tiles: Mapping[int, Sequence[ArtworkPixels]] | None = None,
) -> tuple[GeniusMixArtwork, ...]:
    """Refresh/backfill owned covers and retire only our removed Mix links."""
    retained = {entry.container_id for entry in after.entries}
    updates: list[GeniusMixArtwork] = []
    for entry in after.entries:
        tiles = collage_tiles.get(entry.container_id, ()) if collage_tiles else ()
        if tiles:
            updates.append(
                GeniusMixArtwork(entry.container_id, compose_mix_collage(tiles, size))
            )
            continue
        if render_cover is None:
            raise RuntimeError("Mix cover rendering was not configured")
        updates.append(
            GeniusMixArtwork(
                entry.container_id, render_cover(entry.definition_key, size)
            )
        )
    updates.extend(
        GeniusMixArtwork(entry.container_id, None)
        for entry in before.entries
        if entry.container_id not in retained
    )
    return tuple(updates)
