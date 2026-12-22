"""
infra/letterboxd_export.py - parser for the user's Letterboxd data export.

Turns ratings.csv (and optionally watched.csv), loose or inside the export ZIP,
into the same film list LetterboxdClient.get_all_rated_films returns, plus a
'year' key that the TMDB enricher already uses to disambiguate titles.
Works on bytes in memory only; nothing touches disk.
"""

import csv
import io
import zipfile

# Real exports are a few dozen KB per CSV; 20 MB leaves room for huge profiles.
MAX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024

_RATINGS_COLUMNS = {'Name', 'Year', 'Letterboxd URI', 'Rating'}
_WATCHED_COLUMNS = {'Name', 'Year', 'Letterboxd URI'}


class ExportError(ValueError):
    """The upload is not a usable Letterboxd export; message is safe to show."""


def films_from_zip(data: bytes, max_uncompressed: int = MAX_UNCOMPRESSED_BYTES) -> list:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
            if 'ratings.csv' not in names:
                raise ExportError('ratings.csv not found at the top level of the ZIP')
            wanted = [n for n in ('ratings.csv', 'watched.csv') if n in names]
            if sum(zf.getinfo(n).file_size for n in wanted) > max_uncompressed:
                raise ExportError('export is too large')
            budget = max_uncompressed
            texts = {}
            for name in wanted:
                # Declared sizes can lie: cap the bytes actually inflated too.
                with zf.open(name) as fh:
                    raw = fh.read(budget + 1)
                if len(raw) > budget:
                    raise ExportError('export is too large')
                budget -= len(raw)
                texts[name] = raw
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError) as exc:
        raise ExportError('not a valid ZIP file') from exc
    except NotImplementedError as exc:
        raise ExportError('unsupported ZIP compression') from exc
    return films_from_csv(texts['ratings.csv'], texts.get('watched.csv'))


def films_from_csv(ratings, watched=None) -> list:
    films = {}
    for row in _rows(ratings, _RATINGS_COLUMNS, 'ratings.csv'):
        films[_film_key(row)] = _film(row, _parse_rating(row['Rating']))
    if watched is not None:
        for row in _rows(watched, _WATCHED_COLUMNS, 'watched.csv'):
            films.setdefault(_film_key(row), _film(row, 0.0))
    return list(films.values())


def _rows(content, required: set, label: str):
    if isinstance(content, bytes):
        try:
            content = content.decode('utf-8-sig')
        except UnicodeDecodeError as exc:
            raise ExportError(f'{label} is not UTF-8 text') from exc
    else:
        content = content.lstrip('\ufeff')
    try:
        reader = csv.DictReader(io.StringIO(content, newline=''))
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ExportError(f'{label} is missing columns: {", ".join(sorted(missing))}')
        rows = list(reader)
    except csv.Error as exc:
        raise ExportError(f'{label} is not a valid CSV file') from exc
    for row in rows:
        if not (row.get('Name') or '').strip():
            raise ExportError(f'{label} has a row without a film name')
    return rows


def _film_key(row: dict):
    # The URI is Letterboxd's own film id; the title alone collides on remakes.
    return (row.get('Letterboxd URI') or '').strip() or (row['Name'].strip(), (row.get('Year') or '').strip())


def _film(row: dict, rating: float) -> dict:
    film = {'title': row['Name'].strip(), 'rating': rating, 'has_rating': rating > 0}
    year = (row.get('Year') or '').strip()
    if year.isdigit():
        film['year'] = int(year)
    return film


def _parse_rating(value) -> float:
    try:
        rating = float(value)
    except (TypeError, ValueError) as exc:
        raise ExportError('ratings.csv has a non-numeric rating') from exc
    # Same scale as the scraper's rating_map: rated-1..rated-10 -> 0.5..5.0.
    if not (rating * 2).is_integer() or not 0.5 <= rating <= 5:
        raise ExportError('ratings.csv has a rating outside 0.5-5 in half stars')
    return rating
