"""HTTP layer: health, validation, sync/async recommend, result polling."""

import time
from unittest.mock import patch

import main


def test_routes_health_get_pages_recommend():
    client = main.app.test_client()
    assert client.get('/_health').status_code == 200
    assert client.get('/api/status-stream').status_code == 400
    with patch.object(main.MovieRecommender, 'get_page_count', return_value=2):
        assert client.post('/api/get_pages', json={'username': 'u'}).get_json()['pages'] == 2
    with patch.object(main.MovieRecommender, 'get_all_rated_films', return_value=([{'title': 'A', 'rating': 4}], 1)), \
         patch.object(main.MovieRecommender, 'analyze_preferences', return_value={'genres': [], 'directors': [], 'decades': []}), \
         patch.object(main.MovieRecommender, 'get_recommendations', return_value=[]), \
         patch.object(main, 'enrich_film_task', return_value={'title': 'A', 'user_rating': 4}):
        body = client.post('/api/recommend', json={'username': 'u', 'sync': True}).get_json()
    assert 'request_id' in body


def test_legal_page_and_namespaced_user_results():
    client = main.app.test_client()
    legal = client.get('/legal')
    assert legal.status_code == 200
    assert b'Terms of use' in legal.data
    assert b'href="/legal"' in client.get('/').data

    # A user named "legal" still reaches a results page under /users/.
    results = client.get('/users/legal')
    assert results.status_code == 200
    assert b'Terms of use' not in results.data
    assert client.get('/karsten').data == results.data  # legacy links keep working
    assert client.get('/users/not.valid').status_code == 404


def test_tmdb_attribution_uses_required_notice_and_logo():
    # TMDB API terms s.3: exact notice wording plus the TMDB logo.
    notice = b'uses TMDB and the TMDB APIs but is not endorsed, certified, or otherwise approved by TMDB'
    client = main.app.test_client()
    for path in ('/users/someone', '/legal'):
        page = client.get(path).data
        assert notice in page
        assert b'class="tmdb-logo"' in page
    assert notice in client.get('/').data


def test_frontend_requests_enable_early_stop():
    # Without count the server processes every 4+ star seed film (~5 min).
    client = main.app.test_client()
    home = client.get('/').data
    assert b'count: RECOMMENDATION_COUNT' in home
    assert b"form.append('count', RECOMMENDATION_COUNT)" in home
    assert b'count: 100,' in client.get('/users/someone').data


def test_no_cors_headers_for_cross_origin_requests():
    # The frontend is same-origin; no route should hand out CORS headers.
    client = main.app.test_client()
    resp = client.get('/_health', headers={'Origin': 'https://evil.example'})
    assert resp.status_code == 200
    assert 'Access-Control-Allow-Origin' not in resp.headers


def test_health_includes_incident_snapshot():
    client = main.app.test_client()
    resp = client.get('/_health')
    body = resp.get_json()

    assert resp.status_code == 200
    assert body['status'] == 'ok'
    assert 'incident' in body


def test_recommend_response_marks_stale_cache_usage():
    client = main.app.test_client()

    def fake_get_all(self, *_, **__):
        self.used_stale_profile_cache = True
        return ([{'title': 'A', 'rating': 4}], 1)

    with patch.object(main.MovieRecommender, 'get_all_rated_films', new=fake_get_all), \
         patch.object(main.MovieRecommender, 'analyze_preferences', return_value={'genres': [], 'directors': [], 'decades': []}), \
         patch.object(main.MovieRecommender, 'get_recommendations', return_value=[]), \
         patch.object(main, 'enrich_film_task', return_value={'title': 'A', 'user_rating': 4}):
        body = client.post('/api/recommend', json={'username': 'u', 'sync': True}).get_json()

    assert body['data_freshness'] == 'stale_cache'


def test_recommend_503_exposes_incident_payload():
    client = main.app.test_client()

    with patch.object(main.MovieRecommender, 'get_all_rated_films', return_value=([], 0)):
        resp = client.post('/api/recommend', json={'username': 'u', 'sync': True})

    body = resp.get_json()
    assert resp.status_code in (404, 503)
    if resp.status_code == 503:
        assert 'incident' in body


def test_recommend_async_returns_202_then_result():
    client = main.app.test_client()

    with patch.object(main.MovieRecommender, 'get_all_rated_films', return_value=([{'title': 'A', 'rating': 4}], 1)), \
         patch.object(main.MovieRecommender, 'analyze_preferences', return_value={'genres': [], 'directors': [], 'decades': []}), \
         patch.object(main.MovieRecommender, 'get_recommendations', return_value=[]), \
         patch.object(main, 'enrich_film_task', return_value={'title': 'A', 'user_rating': 4}):
        resp = client.post('/api/recommend', json={'username': 'u'})
        assert resp.status_code == 202
        rid = resp.get_json()['request_id']

        result = None
        for _ in range(100):
            result = client.get(f'/api/result?request_id={rid}')
            if result.status_code != 202:
                break
            time.sleep(0.1)

    assert result.status_code == 200
    assert result.get_json()['username'] == 'u'
    assert client.get('/api/result?request_id=nope').status_code == 404


def test_concurrent_pipelines_fully_mocked():
    client = main.app.test_client()

    with patch.object(main.MovieRecommender, 'get_all_rated_films', return_value=([{'title': 'A', 'rating': 4}], 1)), \
         patch.object(main.MovieRecommender, 'analyze_preferences', return_value={'genres': [], 'directors': [], 'decades': []}), \
         patch.object(main.MovieRecommender, 'get_recommendations', return_value=[]), \
         patch.object(main, 'enrich_film_task', return_value={'title': 'A', 'user_rating': 4}):
        rids = []
        for i in range(4):
            resp = client.post('/api/recommend', json={'username': f'user{i}'})
            assert resp.status_code == 202
            rids.append(resp.get_json()['request_id'])

        pending = set(rids)
        deadline = time.time() + 15
        while pending and time.time() < deadline:
            for rid in list(pending):
                res = client.get(f'/api/result?request_id={rid}')
                if res.status_code == 200:
                    pending.discard(rid)
            time.sleep(0.1)

    assert not pending  # every concurrent pipeline completed
