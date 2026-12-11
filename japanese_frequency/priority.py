import csv
import math
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import config
from japanese_frequency.database import _database_error
from japanese_frequency.errors import (
    FrequencySourceMissingError,
    InvalidInputError,
    MigakuSnapshotMissingError,
    SourceFormatError,
)
from japanese_frequency.normalization import normalize_word
from japanese_frequency.source_files import snapshot_source, validated_source_path


_INPUT_TABLE = "input_words"
_SOURCES = ("jpdb", "bccwj_luw")
_CSV_FIELDS = (
    "priority",
    "word",
    "priority_score",
    "input_count",
    "jpdb_rank",
    "bccwj_rank",
    "jpdb_commonness",
    "bccwj_commonness",
    "corpus_absent",
)


def prioritize_unknown_word_file(path, *, limit=None, db_path=None) -> dict:
    """Rank unknown spellings using locally imported corpus data."""
    _validate_limit(limit)
    input_path, counts = _read_input(path)
    try:
        with closing(_get_readonly_connection(db_path)) as connection:
            connection.execute("BEGIN")
            analysis = _analyze_input(connection, input_path, counts, limit=limit)
            connection.commit()
    except sqlite3.Error as error:
        raise _database_error(error) from error
    return analysis


def _get_readonly_connection(db_path=None):
    connection = None
    try:
        path = Path(db_path or config.DEFAULT_DATABASE_PATH).resolve()
        uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"
        connection = sqlite3.connect(
            uri,
            uri=True,
            timeout=config.SQLITE_BUSY_TIMEOUT_MS / 1000,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {config.SQLITE_BUSY_TIMEOUT_MS}")
        return connection
    except (OSError, sqlite3.Error) as error:
        if connection is not None:
            connection.close()
        raise _database_error(error) from error


def _validate_limit(limit):
    if limit is not None and (
        not isinstance(limit, int) or isinstance(limit, bool) or limit < 0
    ):
        raise InvalidInputError("limit must be a nonnegative integer or null")


def _read_input(path):
    input_path = validated_source_path(path)
    counts = {}
    source_rows = 0
    try:
        with snapshot_source(input_path) as (snapshot, _):
            with snapshot.open("r", encoding="utf-8-sig") as source_file:
                for line in source_file:
                    record = line.rstrip("\r\n")
                    if not record.strip():
                        continue
                    word = normalize_word(record)
                    counts[word] = counts.get(word, 0) + 1
                    source_rows += 1
    except (OSError, UnicodeError) as error:
        raise SourceFormatError(
            f"priority word source could not be parsed: {error}"
        ) from error
    return input_path, {"source_rows": source_rows, "counts": counts}


def _analyze_input(connection, input_path, input_data, *, limit):
    _require_migaku_snapshot(connection)
    maxima = {
        source: _source_max_rank(connection, source) for source in _SOURCES
    }
    if maxima["jpdb"] is None:
        raise FrequencySourceMissingError(
            "jpdb frequency source is missing; import a local JPDB source "
            "before running mine-file"
        )
    available = {source: maxima[source] is not None for source in _SOURCES}
    effective_weights = _effective_weights(available)
    counts = input_data["counts"]
    active_sources = tuple(source for source in _SOURCES if available[source])

    connection.execute(
        f"CREATE TEMP TABLE {_INPUT_TABLE} "
        "(word TEXT PRIMARY KEY, input_count INTEGER NOT NULL)"
    )
    connection.executemany(
        f"INSERT INTO {_INPUT_TABLE}(word, input_count) VALUES (?, ?)",
        counts.items(),
    )
    source_placeholders = ", ".join("?" for _ in active_sources)
    rows = connection.execute(
        f"""
        SELECT input_words.word,
               input_words.input_count,
               MIN(CASE WHEN frequency.source = 'jpdb' THEN frequency.rank END)
                   AS jpdb_rank,
               MIN(CASE WHEN frequency.source = 'bccwj_luw' THEN frequency.rank END)
                   AS bccwj_rank
        FROM {_INPUT_TABLE} AS input_words
        LEFT JOIN frequency
          ON frequency.word = input_words.word
         AND frequency.source IN ({source_placeholders})
        WHERE NOT EXISTS (
            SELECT 1
            FROM known_spellings
            WHERE known_spellings.word = input_words.word
              AND known_spellings.source = 'migaku'
        )
        GROUP BY input_words.word, input_words.input_count
        """,
        active_sources,
    ).fetchall()

    all_candidates = [
        _candidate_from_row(row, maxima, effective_weights) for row in rows
    ]
    all_candidates.sort(key=_priority_sort_key)
    available_candidates = len(all_candidates)
    candidates = all_candidates
    if limit is not None:
        candidates = candidates[:limit]
    for candidate in candidates:
        candidate.pop("_priority_value", None)
    summary = {
        "source_rows": input_data["source_rows"],
        "unique_words": len(counts),
        "migaku_known_filtered": len(counts) - available_candidates,
        "unknown_candidates": available_candidates,
        "returned_candidates": len(candidates),
        "corpus_absent": sum(
            1 for candidate in all_candidates if candidate["corpus_absent"]
        ),
        "jpdb_available": available["jpdb"],
        "bccwj_available": available["bccwj_luw"],
    }
    return {
        "source": {"filename": input_path.name},
        "summary": summary,
        "candidates": candidates,
    }


def _require_migaku_snapshot(connection):
    row = connection.execute(
        "SELECT 1 FROM personal_source_metadata WHERE source='migaku'"
    ).fetchone()
    if row is None:
        raise MigakuSnapshotMissingError(
            "Migaku known-word snapshot is missing; run "
            "python -m japanese_frequency import-known PATH first"
        )


def _source_max_rank(connection, source):
    metadata = connection.execute(
        "SELECT 1 FROM source_metadata WHERE source = ?", (source,)
    ).fetchone()
    if metadata is None:
        return None
    return connection.execute(
        "SELECT MAX(rank) FROM frequency WHERE source = ? AND rank IS NOT NULL",
        (source,),
    ).fetchone()[0]


def _effective_weights(available):
    configured = config.CORPUS_PRIORITY_WEIGHTS
    active = {
        source: float(configured.get(source, 0))
        for source in _SOURCES
        if available[source]
    }
    total = sum(active.values())
    if total <= 0:
        raise FrequencySourceMissingError("corpus priority weights must include jpdb")
    return {source: weight / total for source, weight in active.items()}


def _normalized_commonness(rank, maximum):
    if rank is None or maximum is None:
        return 0.0
    if maximum <= 1:
        return 1.0 if rank == 1 else 0.0
    if rank <= 1:
        return 1.0
    return max(0.0, min(1.0, 1.0 - math.log(rank) / math.log(maximum)))


def _candidate_from_row(row, maxima, effective_weights):
    jpdb_rank = row["jpdb_rank"]
    bccwj_rank = row["bccwj_rank"]
    jpdb_commonness = _normalized_commonness(jpdb_rank, maxima["jpdb"])
    bccwj_commonness = _normalized_commonness(
        bccwj_rank, maxima["bccwj_luw"]
    )
    priority = (
        effective_weights["jpdb"] * jpdb_commonness
        + effective_weights.get("bccwj_luw", 0.0) * bccwj_commonness
    )
    return {
        "word": row["word"],
        "input_count": row["input_count"],
        "priority_score": round(priority * 100, 2),
        "jpdb_rank": jpdb_rank,
        "bccwj_rank": bccwj_rank,
        "jpdb_commonness": round(jpdb_commonness, 6),
        "bccwj_commonness": round(bccwj_commonness, 6),
        "corpus_absent": jpdb_rank is None and bccwj_rank is None,
        "_priority_value": priority,
    }


def _priority_sort_key(candidate):
    return (
        -candidate["_priority_value"],
        candidate["jpdb_rank"] is None,
        candidate["jpdb_rank"] if candidate["jpdb_rank"] is not None else 0,
        candidate["bccwj_rank"] is None,
        candidate["bccwj_rank"] if candidate["bccwj_rank"] is not None else 0,
        candidate["word"],
    )


def export_priority_words_txt(analysis, output_path, *, overwrite=False) -> dict:
    destination = _validated_output_path(output_path)
    words = [candidate["word"] for candidate in analysis["candidates"]]

    def write_words(output):
        if words:
            output.write("\n".join(words) + "\n")

    _atomic_write(destination, write_words, overwrite=overwrite)
    return {"output_path": str(destination), "word_count": len(words)}


def export_priority_words_csv(analysis, output_path, *, overwrite=False) -> dict:
    destination = _validated_output_path(output_path)
    candidates = analysis["candidates"]

    def write_report(output):
        writer = csv.DictWriter(output, fieldnames=_CSV_FIELDS)
        writer.writeheader()
        for priority, candidate in enumerate(candidates, start=1):
            writer.writerow(
                {
                    "priority": priority,
                    **candidate,
                }
            )

    _atomic_write(
        destination,
        write_report,
        overwrite=overwrite,
        encoding="utf-8-sig",
        newline="",
    )
    return {"output_path": str(destination), "row_count": len(candidates)}


def _validated_output_path(path):
    if not isinstance(path, (str, os.PathLike)):
        raise InvalidInputError("output_path must be a string or path-like object")
    try:
        value = os.fspath(path)
    except TypeError as error:
        raise InvalidInputError(
            "output_path must be a string or path-like object"
        ) from error
    if not isinstance(value, str):
        raise InvalidInputError("output_path must be a string or path-like object")
    return Path(value)


def _atomic_write(
    destination, writer, *, overwrite, encoding="utf-8", newline="\n"
):
    if destination.exists() and not overwrite:
        raise SourceFormatError(
            f"output file already exists: {destination}; pass overwrite=True"
        )
    if destination.exists() and destination.is_dir():
        raise SourceFormatError(f"output path is a directory: {destination}")
    part = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline=newline,
            dir=destination.parent,
            prefix=f"{destination.name}.",
            suffix=".part",
            delete=False,
        ) as output:
            part = Path(output.name)
            writer(output)
            output.flush()
        if destination.exists() and not overwrite:
            raise SourceFormatError(
                f"output file already exists: {destination}; pass overwrite=True"
            )
        if overwrite:
            os.replace(part, destination)
        else:
            try:
                os.link(part, destination)
            except FileExistsError as error:
                raise SourceFormatError(
                    f"output file already exists: {destination}; pass overwrite=True"
                ) from error
            os.unlink(part)
    except SourceFormatError:
        if part is not None:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    except (OSError, UnicodeError, csv.Error) as error:
        if part is not None:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
        raise SourceFormatError(
            f"priority output could not be written: {error}"
        ) from error
