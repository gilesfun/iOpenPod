from __future__ import annotations

import base64
import sqlite3
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import mutagen.mp4

from device_registry.data.catalog import DEFAULT_CATALOG
from iOpenPod.app.host_media_folders import create_host_media_folder
from iOpenPod.app.host_media_library import (
    HostMediaScanner,
    _build_library,  # pyright: ignore[reportPrivateUsage]
)
from iOpenPod.app.media.models import MediaInspection, MediaStream, StreamKind
from iOpenPod.app.media.transcoding import (
    PreparedTranscode,
    VideoEncoding,
    enrich_source_metadata,
)
from iOpenPod.app.sync_execution import (
    SyncExecutionRequest,
    _normalized_tracks,  # pyright: ignore[reportPrivateUsage]
    _song,  # pyright: ignore[reportPrivateUsage]
)
from iPodDB.device_time import CORE_DATA_EPOCH_UNIX_OFFSET, MAC_EPOCH_UNIX_OFFSET
from iPodDB.iTunesDB.cdb import decompress_iTunesCDB
from iPodDB.iTunesDB.parser.parse_iTunesDB import parse_iTunesDB
from iPodDB.iTunesDB.shared.chunk_defs.mhia import MhiaHeader
from iPodDB.iTunesDB.shared.chunk_defs.mhit import MhitHeader
from iPodDB.library import (
    IPodLibrary,
    LibrarySnapshot,
    MediaType,
    Track,
    TrackMetadata,
    WriteChecksum,
    WriteResources,
    WriteTarget,
    create_empty_library,
)
from iPodDB.SQLiteDB.database import build_sqlite_databases
from storage import FileFingerprint, HostPath

FIXTURE_M4V = (
    Path(__file__).resolve().parents[2] / "fixtures" / "media" / "multi-track.m4v.b64"
)
EXPECTED_RELEASE_DATE = 685_872_000  # 1991-09-26T08:00:00Z


def _stream(
    index: int,
    kind: StreamKind,
    codec: str,
    codec_tag: str,
    *,
    bitrate_bps: int,
    sample_rate_hz: int | None = None,
    channels: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> MediaStream:
    return MediaStream(
        index=index,
        kind=kind,
        codec=codec,
        codec_tag=codec_tag,
        profile="",
        level=None,
        start_seconds=None,
        time_base=None,
        duration_seconds=Fraction(1380),
        duration_ticks=None,
        bitrate_bps=bitrate_bps,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        channel_layout="",
        bits_per_sample=None,
        bits_per_raw_sample=None,
        width=width,
        height=height,
        pixel_format="",
        frame_rate=None,
        nominal_frame_rate=None,
        sample_aspect_ratio=None,
        attached_picture=False,
        default=True,
        dispositions=(),
        tags=(),
    )


def test_tv_show_m4v_round_trips_release_date_season_and_episode_to_nano_7g(
    tmp_path: Path,
) -> None:
    episode_path = tmp_path / "The Simpsons - S03E01 - Mr. Lisa Goes to Washington.m4v"
    episode_path.write_bytes(base64.b64decode(FIXTURE_M4V.read_text(encoding="ascii")))

    mp4 = cast("Any", mutagen.mp4).MP4(episode_path)
    mp4["stik"] = [10]
    mp4["tvsh"] = ["The Simpsons"]
    mp4["tvsn"] = [3]
    mp4["tves"] = [1]
    mp4["tven"] = ["S03E01"]
    mp4["\xa9day"] = ["1991-09-26T08:00:00Z"]
    mp4["\xa9nam"] = ["Mr. Lisa Goes to Washington"]
    mp4["\xa9ART"] = ["The Simpsons"]
    mp4["\xa9alb"] = ["The Simpsons, Season 3"]
    mp4.save()

    pending = HostMediaScanner().scan(
        (create_host_media_folder(tmp_path),), checkpoint=lambda: None
    )
    host_library = _build_library(pending.records, pending.issues, pending.cache)
    scanned = host_library.snapshot.tracks[0]
    assert scanned.media_types == (MediaType.TV_SHOW,)
    assert scanned.show == "The Simpsons"
    assert scanned.season_number == 3
    assert scanned.episode_number == 1
    assert scanned.episode == "S03E01"
    assert scanned.year == 1991
    assert scanned.metadata.release_date == EXPECTED_RELEASE_DATE

    stat = episode_path.stat()
    fingerprint = FileFingerprint(
        stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino, "0" * 64
    )
    observed = MediaInspection(
        source=HostPath(episode_path),
        fingerprint=fingerprint,
        containers=("mov", "mp4", "m4a", "3gp", "3g2", "mj2"),
        start_seconds=None,
        duration_seconds=Fraction(1380),
        bitrate_bps=1_500_000,
        streams=(
            _stream(
                0,
                StreamKind.VIDEO,
                "h264",
                "avc1",
                bitrate_bps=1_350_000,
                width=640,
                height=480,
            ),
            _stream(
                1,
                StreamKind.AUDIO,
                "aac",
                "mp4a",
                bitrate_bps=128_000,
                sample_rate_hz=48_000,
                channels=2,
            ),
        ),
        tags=(),
        chapters=(),
    )
    enriched = enrich_source_metadata(scanned, observed)
    assert enriched.metadata.release_date == EXPECTED_RELEASE_DATE
    assert (enriched.season_number, enriched.episode_number) == (3, 1)

    profile = next(
        p
        for p in DEFAULT_CATALOG.profiles
        if p.family == "iPod Nano" and p.generation == "7th Gen"
    )
    db_cap = profile.capabilities.database
    target = WriteTarget(
        database_version=db_cap.binary_version,
        checksum=WriteChecksum.NONE,
        compressed_database=db_cap.supports_compressed_database,
        sqlite_database=db_cap.uses_sqlite_database,
        sqlite_checksum=WriteChecksum.NONE,
    )
    empty = create_empty_library("Nano 7G", target, supports_podcasts=True)
    assert empty.prepared is not None
    ipod_library = IPodLibrary.parse(empty.prepared.itunes)

    request = cast(
        "SyncExecutionRequest",
        SimpleNamespace(
            source=SimpleNamespace(profile=profile),
            options=SimpleNamespace(compute_sound_check=False, normalize_tags=True),
            include_lyrics=True,
        ),
    )
    prepared_transcode = PreparedTranscode(
        HostPath(episode_path),
        observed,
        VideoEncoding.MP4,
        fingerprint,
        False,
        (),
        None,
        False,
        observed,
        enriched,
    )
    song = _song(request, scanned, prepared_transcode)
    assert song.track.metadata.release_date == EXPECTED_RELEASE_DATE
    assert (song.track.season_number, song.track.episode_number) == (3, 1)

    normalized = _normalized_tracks(request, (replace(song.track, track_id=-1),))[0]
    assert normalized.metadata.release_date == EXPECTED_RELEASE_DATE
    assert (normalized.season_number, normalized.episode_number) == (3, 1)

    draft = ipod_library.begin_draft(
        replace(ipod_library.snapshot, tracks=(normalized,)),
        regenerate_sqlite=True,
    )
    plan = ipod_library.analyze(draft, target)
    result = ipod_library.prepare(
        plan,
        WriteResources(
            media=(replace(song.source.media, track_id=-1),),
            file_inventory=(),
            pending_playback_sidecars=False,
        ),
    )
    assert result.prepared is not None, result.issues

    reloaded = IPodLibrary.parse(result.prepared.itunes)
    reloaded_track = reloaded.snapshot.tracks[0]
    assert reloaded_track.metadata.release_date == EXPECTED_RELEASE_DATE
    assert (reloaded_track.season_number, reloaded_track.episode_number) == (3, 1)

    document = parse_iTunesDB(
        decompress_iTunesCDB(result.prepared.itunes).logical_bytes
    )
    mhit = document.find_chunks(MhitHeader)[0].chunk.header
    assert mhit.date_released == EXPECTED_RELEASE_DATE + MAC_EPOCH_UNIX_OFFSET
    assert (mhit.season_number, mhit.episode_number) == (3, 1)
    mhia = document.find_chunks(MhiaHeader)[0].chunk.header
    assert (mhia.content_type_flag, mhia.season_number) == (4, 3)

    assert result.prepared.sqlite is not None
    connection = sqlite3.connect(":memory:")
    connection.deserialize(result.prepared.sqlite.library)
    item_rows = connection.execute(
        "SELECT is_tv_show, year, date_released FROM item"
    ).fetchall()
    assert item_rows == [(1, 1991, EXPECTED_RELEASE_DATE - CORE_DATA_EPOCH_UNIX_OFFSET)]
    video_rows = connection.execute(
        "SELECT season_number, series_name, episode_id, episode_sort_id FROM video_info"
    ).fetchall()
    assert video_rows == [(3, "The Simpsons", "S03E01", 1)]
    album_rows = connection.execute(
        "SELECT kind, name, season_number, sort_name, item_count FROM album"
    ).fetchall()
    assert album_rows == [(4, "The Simpsons", 3, "Simpsons", 1)]
    store_rows = connection.execute(
        "SELECT store_kind, date_purchased, date_released, store_item_id FROM store_info"
    ).fetchall()
    assert store_rows == [
        (10, 0, EXPECTED_RELEASE_DATE - CORE_DATA_EPOCH_UNIX_OFFSET, 0)
    ]
    connection.close()


def test_sqlite_album_groups_tv_shows_by_show_and_season_with_kind_four() -> None:
    season_1_a = Track(
        track_id=1,
        title="Simpsons Roasting on an Open Fire",
        artist="The Simpsons",
        album="The Simpsons, Season 1",
        length_ms=1_380_000,
        media_types=(MediaType.TV_SHOW,),
        show="The Simpsons",
        episode="1",
        season_number=1,
        episode_number=1,
        metadata=TrackMetadata(
            location="iPod_Control/Music/F00/AAA1.m4v",
            file_format="MPEG-4 video file",
            sample_rate_hz=48_000,
            release_date=629_884_800,
        ),
    )
    season_1_b = Track(
        track_id=2,
        title="Bart the General",
        artist="The Simpsons",
        album="The Simpsons",
        length_ms=1_380_000,
        media_types=(MediaType.TV_SHOW,),
        show="The Simpsons",
        episode="5",
        season_number=1,
        episode_number=5,
        metadata=TrackMetadata(
            location="iPod_Control/Music/F00/AAA2.m4v",
            file_format="MPEG-4 video file",
            sample_rate_hz=48_000,
            release_date=634_118_400,
        ),
    )
    season_3 = Track(
        track_id=3,
        title="Mr. Lisa Goes to Washington",
        artist="The Simpsons",
        album="",
        length_ms=1_380_000,
        media_types=(MediaType.TV_SHOW,),
        show="The Simpsons",
        episode="37",
        season_number=3,
        episode_number=1,
        metadata=TrackMetadata(
            location="iPod_Control/Music/F00/AAA3.m4v",
            file_format="MPEG-4 video file",
            sample_rate_hz=48_000,
            release_date=EXPECTED_RELEASE_DATE,
        ),
    )
    databases = build_sqlite_databases(
        LibrarySnapshot(tracks=(season_1_a, season_1_b, season_3), playlists=()),
        database_id=42,
        checksum=WriteChecksum.NONE,
    )
    connection = sqlite3.connect(":memory:")
    connection.deserialize(databases.library)
    albums = connection.execute(
        "SELECT kind, name, season_number, item_count FROM album ORDER BY season_number"
    ).fetchall()
    assert albums == [
        (4, "The Simpsons", 1, 2),
        (4, "The Simpsons", 3, 1),
    ]
    store_rows = connection.execute(
        "SELECT store_kind, date_released FROM store_info ORDER BY date_released"
    ).fetchall()
    assert store_rows == [
        (10, 629_884_800 - CORE_DATA_EPOCH_UNIX_OFFSET),
        (10, 634_118_400 - CORE_DATA_EPOCH_UNIX_OFFSET),
        (10, EXPECTED_RELEASE_DATE - CORE_DATA_EPOCH_UNIX_OFFSET),
    ]
    connection.close()
