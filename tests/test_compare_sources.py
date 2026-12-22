"""Pure diff logic of scripts/compare_sources.py (the live run is manual)."""

from scripts.compare_sources import compare_films, recommendation_overlap


def _f(title, rating, **extra):
    return dict({'title': title, 'rating': rating, 'has_rating': rating > 0}, **extra)


def test_compare_films_buckets():
    scraped = [_f('Amelie', 4.0), _f('Only Scraped', 3.0), _f('Same', 5.0)]
    exported = [_f('Amélie', 3.5, year=2001), _f('Only Exported', 0.0, year=1999), _f('Same', 5.0, year=2000)]

    report = compare_films(scraped, exported)

    assert report['only_scrape'] == ['Only Scraped']
    assert report['only_export'] == ['Only Exported']
    assert report['rating_mismatches'] == [('Amelie', 4.0, 3.5)]
    assert report['matched'] == 2


def test_recommendation_overlap_uses_tmdb_id_and_top_n():
    a = [{'tmdb_id': i, 'title': str(i)} for i in (1, 2, 3, 4)]
    b = [{'tmdb_id': i, 'title': str(i)} for i in (3, 1, 9, 2)]

    overlap = recommendation_overlap(a, b, top=3)

    assert overlap == {'top': 3, 'shared': 2, 'jaccard': 0.5}
