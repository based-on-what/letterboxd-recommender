"""
scripts/compare_sources.py - parity check: profile scrape vs. data export.

Usage (from the repo root):
    venv\\Scripts\\python.exe scripts\\compare_sources.py <username> <export.zip> [--top 20]

Makes LIVE requests to Letterboxd (one profile scrape) and to TMDB (two full
pipeline runs). Both runs feed the same pipeline, so differences in the
recommendations come from the input films only. Note the export adds 'year',
which the TMDB lookup uses and the scrape lacks: some differences in matches,
and so in recommendations, come from that and not from the ratings.
"""

import argparse
import os
import sys
import unicodedata
from uuid import uuid4

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import normalize_title  # noqa: E402

_SAMPLE = 20


def compare_films(scraped: list, exported: list) -> dict:
    # The scrape has no year or film id, so normalized title is the only join key.
    # ponytail: remakes sharing a title collapse to one entry on each side.
    scrape_by = {normalize_title(f['title']): f for f in scraped}
    export_by = {normalize_title(f['title']): f for f in exported}
    shared = scrape_by.keys() & export_by.keys()
    return {
        'scrape_total': len(scraped),
        'export_total': len(exported),
        'matched': len(shared),
        'only_scrape': sorted(scrape_by[k]['title'] for k in scrape_by.keys() - shared),
        'only_export': sorted(export_by[k]['title'] for k in export_by.keys() - shared),
        'rating_mismatches': sorted(
            (scrape_by[k]['title'], scrape_by[k]['rating'], export_by[k]['rating'])
            for k in shared if scrape_by[k]['rating'] != export_by[k]['rating']
        ),
    }


def recommendation_overlap(recs_a: list, recs_b: list, top: int) -> dict:
    ids_a = {r.get('tmdb_id') for r in recs_a[:top]}
    ids_b = {r.get('tmdb_id') for r in recs_b[:top]}
    union = ids_a | ids_b
    return {
        'top': top,
        'shared': len(ids_a & ids_b),
        'jaccard': round(len(ids_a & ids_b) / len(union), 3) if union else 1.0,
    }


def _ascii(text) -> str:
    text = unicodedata.normalize('NFKD', str(text))
    return text.encode('ascii', 'ignore').decode('ascii')


def _print_list(label: str, items: list) -> None:
    print(f"{label}: {len(items)}")
    for item in items[:_SAMPLE]:
        print(f"  - {_ascii(item)}")
    if len(items) > _SAMPLE:
        print(f"  ... {len(items) - _SAMPLE} more")


def _run_pipeline(films: list) -> list:
    import routes
    from sse import _get_or_create_streams

    request_id = f"parity-{uuid4()}"
    _get_or_create_streams(request_id)
    payload, status, _ = routes._build_recommendation_result(
        None, {'include_streaming': False}, request_id, films=films)
    if status != 200:
        raise RuntimeError(f"pipeline returned {status}: {payload.get('error')}")
    return payload['recommendations']


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('username')
    parser.add_argument('export_zip')
    parser.add_argument('--top', type=int, default=20)
    args = parser.parse_args(argv)

    import main as app_main  # noqa: F401  loads .env and wires logging like the server
    from infra.letterboxd_export import films_from_zip
    from recommender import MovieRecommender

    with open(args.export_zip, 'rb') as fh:
        exported = films_from_zip(fh.read())
    scraped, pages = MovieRecommender().get_all_rated_films(args.username, include_unrated=True)
    if not scraped:
        print("Scrape returned no films (blocked, throttled or empty profile); nothing to compare.")
        return 1

    report = compare_films(scraped, exported)
    print(f"scrape: {report['scrape_total']} films ({pages} pages) | "
          f"export: {report['export_total']} films | matched by title: {report['matched']}")
    print(f"rated: scrape {sum(f['has_rating'] for f in scraped)} | "
          f"export {sum(f['has_rating'] for f in exported)}")
    _print_list("only in scrape", report['only_scrape'])
    _print_list("only in export", report['only_export'])
    _print_list("rating mismatches (title, scrape, export)", report['rating_mismatches'])

    recs_scrape = _run_pipeline(scraped)
    recs_export = _run_pipeline(exported)
    overlap = recommendation_overlap(recs_scrape, recs_export, args.top)
    # get_recommendations returns seeds in completion order (as_completed), so
    # the top-N depends on thread timing; the full set is the stable measure.
    full = recommendation_overlap(recs_scrape, recs_export, max(len(recs_scrape), len(recs_export)))
    print(f"top-{overlap['top']} recommendations (order-dependent): {overlap['shared']} shared, "
          f"jaccard {overlap['jaccard']}")
    print(f"all recommendations: {full['shared']} shared, jaccard {full['jaccard']} "
          f"(scrape {len(recs_scrape)} recs, export {len(recs_export)} recs)")
    return 0


if __name__ == '__main__':
    sys.exit(main())
