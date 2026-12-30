"""Deterministic Original-style browse ranks and calculated group metadata."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable


def sort_name(value: str) -> str:
    for article in ("the ", "an ", "a "):
        if value.casefold().startswith(article):
            return value[len(article) :]
    return value


def name_ranks(names: Iterable[str]) -> dict[str, int]:
    """Original non-album ordering: normalized keys, steps of 100, missing=100."""
    values = tuple(names)
    keys = sorted({sort_name(name).casefold() for name in values if name})
    ranks = {key: (index + 1) * 100 for index, key in enumerate(keys)}
    return {name: ranks.get(sort_name(name).casefold(), 100) for name in values}


@dataclass(slots=True)
class _Group:
    artists: set[int] = field(default_factory=set[int])
    albums: set[int] = field(default_factory=set[int])
    compilations: set[int] = field(default_factory=set[int])
    songs: bool = False
    music_videos: bool = False
    movies: bool = False
    non_compilation: bool = False
    sort_name: str = ""


def complete_browse_metadata(connection: sqlite3.Connection) -> None:
    """Aggregate once over items; do not scan the Library once per group."""
    groups: dict[str, dict[int, _Group]] = {
        table: defaultdict(_Group)
        for table in ("genre_map", "album", "artist", "track_artist", "composer")
    }
    for row in connection.execute(
        "SELECT genre_id,album_pid,artist_pid,track_artist_pid,composer_pid,"
        "is_song,is_music_video,is_movie,is_compilation,sort_album_artist,sort_artist,sort_composer FROM item"
    ):
        (
            genre,
            album,
            artist,
            track_artist,
            composer,
            song,
            video,
            movie,
            compilation,
            sort_aa,
            sort_artist,
            sort_composer,
        ) = row
        for table, identity, name in (
            ("genre_map", genre, ""),
            ("album", album, ""),
            ("artist", artist, sort_aa),
            ("track_artist", track_artist, sort_artist),
            ("composer", composer, sort_composer),
        ):
            group = groups[table][identity]
            group.artists.add(track_artist if table == "album" else artist)
            group.albums.add(album)
            if compilation:
                group.compilations.add(album)
            group.songs |= bool(song)
            group.music_videos |= bool(video)
            group.movies |= bool(movie)
            group.non_compilation |= not compilation
            if not group.sort_name:
                group.sort_name = name or ""
    genre_map_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(genre_map)")
    }
    artist_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(artist)")
    }
    for identity, group in groups["genre_map"].items():
        if "album_artist_count_calc" in genre_map_columns:
            connection.execute(
                "UPDATE genre_map SET has_music=?,artist_count_calc=?,album_count_calc=?,compilation_count_calc=?,album_artist_count_calc=? WHERE id=?",
                (
                    int(group.songs or group.music_videos),
                    len(group.artists),
                    len(group.albums),
                    len(group.compilations),
                    len(group.artists),
                    identity,
                ),
            )
        else:
            connection.execute(
                "UPDATE genre_map SET has_music=?,artist_count_calc=?,album_count_calc=?,compilation_count_calc=? WHERE id=?",
                (
                    int(group.songs or group.music_videos),
                    len(group.artists),
                    len(group.albums),
                    len(group.compilations),
                    identity,
                ),
            )
    for table in ("artist", "track_artist", "composer"):
        ranks = name_ranks(g.sort_name for g in groups[table].values())
        for identity, group in groups[table].items():
            connection.execute(
                f"UPDATE {table} SET name_order=?,sort_name=? WHERE pid=?",
                (ranks[group.sort_name], group.sort_name or None, identity),
            )
            if table == "composer":
                connection.execute(
                    "UPDATE composer SET has_music=? WHERE pid=?",
                    (int(group.songs or group.music_videos), identity),
                )
            else:
                connection.execute(
                    f"UPDATE {table} SET has_songs=?,has_music_videos=? WHERE pid=?",
                    (int(group.songs), int(group.music_videos), identity),
                )
                if table == "track_artist" or (
                    table == "artist"
                    and {"has_non_compilation_tracks", "album_count"} <= artist_columns
                ):
                    connection.execute(
                        f"UPDATE {table} SET has_non_compilation_tracks=?,album_count=? WHERE pid=?",
                        (int(group.non_compilation), len(group.albums), identity),
                    )
    artist_orders = dict(connection.execute("SELECT pid,name_order FROM artist"))
    artwork_albums: dict[int, int] = {}
    for pid, artist, artwork in connection.execute(
        "SELECT pid,artist_pid,artwork_status FROM album"
    ):
        group = groups["album"][pid]
        connection.execute(
            "UPDATE album SET has_songs=?,has_music_videos=?,has_movies=?,artist_count_calc=?,artist_order=? WHERE pid=?",
            (
                int(group.songs),
                int(group.music_videos),
                int(group.movies),
                len(group.artists),
                artist_orders.get(artist, 100),
                pid,
            ),
        )
        if artwork:
            artwork_albums.setdefault(artist, pid)
    for artist, album in artwork_albums.items():
        connection.execute(
            "UPDATE artist SET artwork_status=1,artwork_album_pid=? WHERE pid=?",
            (album, artist),
        )


def complete_retained_browse_metadata(connection: sqlite3.Connection) -> None:
    """Recompute firmware-specific calculated browse columns on a retained Library.itdb.

    Nano 7 adds ``artist.album_count``, ``artist.has_non_compilation_tracks``,
    and ``genre_map.album_artist_count_calc`` beyond the Nano 6 reference schema.
    Recomputing them from the merged ``item`` table prevents ``0`` ("Unknown")
    and stale retained counts on the device.
    """
    genre_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(genre_map)")
    }
    artist_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(artist)")
    }
    update_genre_aa = "album_artist_count_calc" in genre_columns
    update_artist_non_comp = "has_non_compilation_tracks" in artist_columns
    update_artist_albums = "album_count" in artist_columns
    if not (update_genre_aa or update_artist_non_comp or update_artist_albums):
        return

    genre_artists: dict[int, set[int]] = defaultdict(set)
    artist_albums: dict[int, set[int]] = defaultdict(set)
    artist_non_comp: dict[int, bool] = defaultdict(bool)
    for genre_id, album_pid, artist_pid, compilation in connection.execute(
        "SELECT genre_id,album_pid,artist_pid,is_compilation FROM item"
    ):
        genre_artists[genre_id].add(artist_pid)
        artist_albums[artist_pid].add(album_pid)
        artist_non_comp[artist_pid] |= not compilation

    if update_genre_aa:
        connection.execute("UPDATE genre_map SET album_artist_count_calc=0")
        connection.executemany(
            "UPDATE genre_map SET album_artist_count_calc=? WHERE id=?",
            ((len(artists), genre_id) for genre_id, artists in genre_artists.items()),
        )
    if update_artist_non_comp:
        connection.execute("UPDATE artist SET has_non_compilation_tracks=0")
        connection.executemany(
            "UPDATE artist SET has_non_compilation_tracks=? WHERE pid=?",
            (
                (int(non_comp), artist_pid)
                for artist_pid, non_comp in artist_non_comp.items()
            ),
        )
    if update_artist_albums:
        connection.execute("UPDATE artist SET album_count=0")
        connection.executemany(
            "UPDATE artist SET album_count=? WHERE pid=?",
            ((len(albums), artist_pid) for artist_pid, albums in artist_albums.items()),
        )
