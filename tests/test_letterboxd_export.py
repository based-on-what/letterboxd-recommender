"""Parser for the Letterboxd data export (ratings.csv / watched.csv / ZIP)."""

import io
import zipfile

import pytest

from infra.letterboxd_export import ExportError, films_from_csv, films_from_zip

RATINGS_HEADER = "Date,Name,Year,Letterboxd URI,Rating\r\n"
WATCHED_HEADER = "Date,Name,Year,Letterboxd URI\r\n"


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def _by_title(films):
    return {f['title']: f for f in films}


def test_rated_film_has_scraper_shape_with_year():
    films = films_from_csv(RATINGS_HEADER + "2022-02-01,Nightcrawler,2014,https://boxd.it/780m,4\r\n")
    assert films == [{'title': 'Nightcrawler', 'rating': 4.0, 'has_rating': True, 'year': 2014}]


def test_half_star_ratings_keep_the_scraper_scale():
    films = films_from_csv(
        RATINGS_HEADER
        + "2022-02-01,A,2000,https://boxd.it/a,0.5\r\n"
        + "2022-02-01,B,2000,https://boxd.it/b,3.5\r\n"
        + "2022-02-01,C,2000,https://boxd.it/c,5\r\n"
    )
    assert [f['rating'] for f in films] == [0.5, 3.5, 5.0]


@pytest.mark.parametrize('bad', ['0', '5.5', '3.3', 'abc', '-1'])
def test_rating_off_the_half_star_scale_is_rejected(bad):
    with pytest.raises(ExportError):
        films_from_csv(RATINGS_HEADER + f"2022-02-01,A,2000,https://boxd.it/a,{bad}\r\n")


def test_quoted_title_with_comma_and_quote():
    films = films_from_csv(
        RATINGS_HEADER + '2022-02-01,"Crouching Tiger, Hidden ""Dragon""",2000,https://boxd.it/x,4.5\r\n'
    )
    assert films[0]['title'] == 'Crouching Tiger, Hidden "Dragon"'


def test_utf8_bom_is_stripped_from_the_header():
    films = films_from_csv('\ufeff' + RATINGS_HEADER + "2022-02-01,Amelie,2001,https://boxd.it/am,4\r\n")
    assert films[0]['title'] == 'Amelie'


def test_watched_only_films_are_unrated():
    films = films_from_csv(
        RATINGS_HEADER + "2022-02-01,Rated,2000,https://boxd.it/r,4\r\n",
        WATCHED_HEADER + "2022-02-01,Rated,2000,https://boxd.it/r\r\n"
        + "2022-02-01,Seen,1999,https://boxd.it/s\r\n",
    )
    by = _by_title(films)
    assert by['Rated'] == {'title': 'Rated', 'rating': 4.0, 'has_rating': True, 'year': 2000}
    assert by['Seen'] == {'title': 'Seen', 'rating': 0.0, 'has_rating': False, 'year': 1999}
    assert len(films) == 2


def test_duplicate_rows_collapse_to_one_film_last_rating_wins():
    films = films_from_csv(
        RATINGS_HEADER
        + "2022-02-01,Dup,2000,https://boxd.it/d,2\r\n"
        + "2023-05-01,Dup,2000,https://boxd.it/d,4\r\n"
    )
    assert films == [{'title': 'Dup', 'rating': 4.0, 'has_rating': True, 'year': 2000}]


def test_same_title_different_film_is_not_a_duplicate():
    films = films_from_csv(
        RATINGS_HEADER
        + "2022-02-01,Dune,1984,https://boxd.it/d84,2\r\n"
        + "2022-02-01,Dune,2021,https://boxd.it/d21,4\r\n"
    )
    assert sorted(f['year'] for f in films) == [1984, 2021]


def test_missing_year_omits_the_key():
    films = films_from_csv(RATINGS_HEADER + "2022-02-01,Untitled,,https://boxd.it/u,3\r\n")
    assert films == [{'title': 'Untitled', 'rating': 3.0, 'has_rating': True}]


def test_missing_required_column_is_rejected():
    with pytest.raises(ExportError):
        films_from_csv("Date,Name,Year\r\n2022-02-01,A,2000\r\n")


def test_non_utf8_csv_is_rejected():
    with pytest.raises(ExportError):
        films_from_csv((RATINGS_HEADER + "2022-02-01,Am\xe9lie,2001,u,4\r\n").encode('latin-1'))


def test_zip_with_ratings_and_watched():
    data = _zip({
        'ratings.csv': RATINGS_HEADER + "2022-02-01,Rated,2000,https://boxd.it/r,4\r\n",
        'watched.csv': WATCHED_HEADER + "2022-02-01,Seen,1999,https://boxd.it/s\r\n",
        'likes/films.csv': "Date,Name,Year,Letterboxd URI\r\n",
    })
    assert set(_by_title(films_from_zip(data))) == {'Rated', 'Seen'}


def test_zip_without_watched_csv():
    data = _zip({'ratings.csv': RATINGS_HEADER + "2022-02-01,Rated,2000,https://boxd.it/r,4\r\n"})
    assert [f['title'] for f in films_from_zip(data)] == ['Rated']


def test_zip_without_ratings_csv_is_rejected():
    with pytest.raises(ExportError):
        films_from_zip(_zip({'watched.csv': WATCHED_HEADER}))


def test_ratings_csv_in_a_subfolder_is_ignored():
    with pytest.raises(ExportError):
        films_from_zip(_zip({'deleted/ratings.csv': RATINGS_HEADER}))


def test_not_a_zip_is_rejected():
    with pytest.raises(ExportError):
        films_from_zip(b'definitely not a zip')


def test_zip_bomb_is_rejected_before_full_decompression():
    big = RATINGS_HEADER + ("2022-02-01,A,2000,https://boxd.it/a,4\r\n" * 2000)
    with pytest.raises(ExportError):
        films_from_zip(_zip({'ratings.csv': big}), max_uncompressed=1024)


def test_zip_bomb_with_a_lying_size_header_is_rejected():
    big = RATINGS_HEADER + ("2022-02-01,A,2000,https://boxd.it/a,4\r\n" * 2000)
    data = bytearray(_zip({'ratings.csv': big}))
    # Rewrite the uncompressed size in the central directory to 10 bytes.
    cd = data.rfind(b'PK\x01\x02')
    data[cd + 24:cd + 28] = (10).to_bytes(4, 'little')
    with pytest.raises(ExportError):
        films_from_zip(bytes(data), max_uncompressed=1024)
