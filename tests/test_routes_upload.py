"""POST /api/recommend/upload: export upload feeding the async pipeline."""

import io
import logging
import time
import zipfile
from io import BytesIO
from unittest.mock import patch

import main
import routes

RATINGS = "Date,Name,Year,Letterboxd URI,Rating\r\n2022-02-01,Secret Title,2014,https://boxd.it/780m,4\r\n"
WATCHED = "Date,Name,Year,Letterboxd URI\r\n2022-02-01,Seen Only,1999,https://boxd.it/s\r\n"
NO_PREFS = {'genres': [], 'directors': [], 'decades': []}


def _zip_bytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def _post(client, files: dict, **form):
    data = {k: (BytesIO(v), name) for k, (v, name) in files.items()}
    data.update(form)
    return client.post('/api/recommend/upload', data=data, content_type='multipart/form-data')


def _wait_result(client, rid):
    for _ in range(100):
        result = client.get(f'/api/result?request_id={rid}')
        if result.status_code != 202:
            return result
        time.sleep(0.05)
    raise AssertionError('job never finished')


def _run_upload(files, **form):
    """Upload through the real pipeline with TMDB and recommendation mocked."""
    client = main.app.test_client()
    seen = {}

    def fake_recs(self, enriched, **kwargs):
        seen['enriched'] = enriched
        return []

    with patch.object(main.MovieRecommender, 'get_all_rated_films') as scrape, \
         patch.object(main.MovieRecommender, 'analyze_preferences', return_value=NO_PREFS), \
         patch.object(main.MovieRecommender, 'get_recommendations', new=fake_recs), \
         patch.object(routes, 'enrich_film_task', side_effect=lambda _rs, film: dict(film, user_rating=film['rating'])):
        resp = _post(client, files, **form)
        assert resp.status_code == 202, resp.get_json()
        body = resp.get_json()
        result = _wait_result(client, body['request_id'])
        assert not scrape.called
    return body, result, seen


def test_zip_upload_returns_202_and_feeds_the_pipeline():
    body, result, seen = _run_upload({'export': (_zip_bytes({'ratings.csv': RATINGS, 'watched.csv': WATCHED}), 'export.zip')})
    assert body['status'] == 'accepted'
    assert result.status_code == 200
    assert result.get_json()['source'] == 'export'
    titles = {f['title']: f for f in seen['enriched']}
    assert titles['Secret Title']['rating'] == 4.0 and titles['Secret Title']['year'] == 2014
    assert titles['Seen Only']['has_rating'] is False


def test_loose_csv_upload_with_and_without_watched():
    _, _, seen = _run_upload({'ratings': (RATINGS.encode(), 'ratings.csv'), 'watched': (WATCHED.encode(), 'watched.csv')})
    assert len(seen['enriched']) == 2
    _, _, seen = _run_upload({'ratings': (RATINGS.encode(), 'ratings.csv')})
    assert [f['title'] for f in seen['enriched']] == ['Secret Title']


def test_client_request_id_is_kept():
    body, _, _ = _run_upload({'export': (_zip_bytes({'ratings.csv': RATINGS}), 'export.zip')}, request_id='rid-123')
    assert body['request_id'] == 'rid-123'


def test_request_id_outside_the_results_url_format_is_400():
    resp = _post(main.app.test_client(), {'export': (_zip_bytes({'ratings.csv': RATINGS}), 'export.zip')},
                 request_id='../x')
    assert resp.status_code == 400


def test_no_file_is_400():
    resp = main.app.test_client().post('/api/recommend/upload', data={}, content_type='multipart/form-data')
    assert resp.status_code == 400


def test_wrong_file_type_is_400():
    client = main.app.test_client()
    assert _post(client, {'export': (b'%PDF-1.4', 'export.pdf')}).status_code == 400
    assert _post(client, {'ratings': (RATINGS.encode(), 'ratings.txt')}).status_code == 400
    assert _post(client, {'export': (b'not a zip', 'export.zip')}).status_code == 400


def test_bad_export_content_is_400_with_safe_message():
    resp = _post(main.app.test_client(), {'ratings': (b'Date,Name\r\n2022-02-01,Secret Title\r\n', 'ratings.csv')})
    assert resp.status_code == 400
    assert 'Secret Title' not in resp.get_json()['error']


def test_export_with_no_films_is_400():
    header_only = "Date,Name,Year,Letterboxd URI,Rating\r\n"
    assert _post(main.app.test_client(), {'ratings': (header_only.encode(), 'ratings.csv')}).status_code == 400


def test_request_over_max_content_length_is_413_json():
    big = b'x' * (main.app.config['MAX_CONTENT_LENGTH'] + 1)
    resp = _post(main.app.test_client(), {'export': (big, 'export.zip')})
    assert resp.status_code == 413
    assert 'error' in resp.get_json()


def test_zip_bomb_is_400():
    bomb = _zip_bytes({'ratings.csv': 'A' * (routes.MAX_UNCOMPRESSED_BYTES + 1)})
    assert len(bomb) < main.app.config['MAX_CONTENT_LENGTH']
    assert _post(main.app.test_client(), {'export': (bomb, 'export.zip')}).status_code == 400


def test_upload_is_rate_limited_like_recommend():
    client = main.app.test_client()
    codes = [_post(client, {'export': (b'x', 'export.pdf')}).status_code for _ in range(6)]
    assert codes[:5] == [400] * 5
    assert codes[5] == 429


def test_upload_and_recommend_share_one_rate_limit_budget():
    client = main.app.test_client()
    codes = [client.post('/api/recommend', json={'username': 'not valid!'}).status_code for _ in range(3)]
    codes += [_post(client, {'export': (b'x', 'export.pdf')}).status_code for _ in range(2)]
    assert codes == [400] * 5
    assert client.post('/api/recommend', json={'username': 'not valid!'}).status_code == 429
    assert _post(client, {'export': (b'x', 'export.pdf')}).status_code == 429


def test_uploads_are_buffered_in_memory_not_spooled_to_disk():
    # Werkzeug's default spools bodies over 500 KB to a temp file.
    with main.app.test_request_context():
        from flask import request
        stream = request._get_file_stream(10 * 1024 * 1024, 'application/zip', 'export.zip')
    assert isinstance(stream, BytesIO)


def test_export_results_page_is_served_by_request_id():
    client = main.app.test_client()
    page = client.get('/export/550e8400-e29b-41d4-a716-446655440000')
    assert page.status_code == 200
    assert page.data == client.get('/users/someone').data
    assert client.get('/export/not.valid').status_code == 404


def test_file_contents_never_reach_the_log(caplog):
    caplog.set_level(logging.DEBUG)
    _run_upload({'export': (_zip_bytes({'ratings.csv': RATINGS}), 'export.zip')})
    _post(main.app.test_client(), {'ratings': (b'Date,Name\r\n2022-02-01,Secret Title\r\n', 'ratings.csv')})
    assert 'boxd.it' not in caplog.text
    assert 'Date,Name' not in caplog.text
