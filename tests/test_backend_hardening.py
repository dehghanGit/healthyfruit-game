import concurrent.futures
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


class BackendHardeningTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.original_db = server.DB_PATH
        self.original_password = server.ADMIN_PASS
        server.DB_PATH = str(Path(self.directory.name) / 'test.db')
        server.ADMIN_PASS = 'integration-test-password'
        self.app = server.create_app()
        self.client = self.app.test_client()

    def tearDown(self):
        server.close_db_pool()
        server.DB_PATH = self.original_db
        server.ADMIN_PASS = self.original_password
        self.directory.cleanup()

    def register(self, client=None, name='Test player'):
        return (client or self.client).post('/api/register', json={
            'name': name, 'category': 'other', 'is_anonymous': False})

    def login(self, client=None):
        response = (client or self.client).post('/api/admin/login', json={
            'username': server.ADMIN_USER, 'password': server.ADMIN_PASS})
        self.assertEqual(response.status_code, 200)

    def test_health_check_and_persistent_database_reopen(self):
        self.assertEqual(self.client.get('/healthz').json, {'status': 'ok'})
        self.assertEqual(self.register().status_code, 200)
        server.close_db_pool()
        restarted = server.create_app().test_client()
        self.assertEqual(restarted.get('/healthz').status_code, 200)
        conn = sqlite3.connect(server.DB_PATH)
        try:
            self.assertEqual(conn.execute('SELECT count(*) FROM players').fetchone()[0], 1)
        finally:
            conn.close()

    def test_private_files_and_traversal_are_not_public(self):
        for path in ['/health_battle.db', '/server.py', '/tests/', '/assets/source/',
                     '/requirements.txt', '/css/../server.py', '/js/%2e%2e/server.py',
                     '/assets/images/food-sources.json', '/.env']:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
                self.assertEqual(self.client.head(path).status_code, 404)
        for path in ['/', '/admin', '/css/style.css', '/js/game-app.js', '/assets/images/apple.png']:
            with self.client.get(path) as response:
                self.assertEqual(response.status_code, 200)

    def test_invalid_json_and_types_return_400(self):
        for value in [None, [], 'string', 3]:
            response = self.client.post('/api/register', data=__import__('json').dumps(value),
                                        content_type='application/json')
            self.assertEqual(response.status_code, 400)
        for payload in [{'name': []}, {'name': 1}, {'name': 'x' * 121},
                        {'name': 'x', 'is_anonymous': 'false'},
                        {'name': 'x', 'category': 'anonymous'},
                        {'name': 'x', 'school': {}}, {'name': 'x', 'category': '<script>'}]:
            self.assertEqual(self.client.post('/api/register', json=payload).status_code, 400)
        self.assertEqual(self.client.post('/api/register', data='{broken',
                                         content_type='application/json').status_code, 400)

    def test_request_size_and_unknown_endpoint(self):
        self.assertEqual(self.client.post('/api/register', data='x' * (server.MAX_BODY + 1),
                                         content_type='application/json').status_code, 413)
        self.assertEqual(self.client.post('/api/missing', json={}).status_code, 404)

    def test_score_validation_has_no_partial_writes(self):
        self.register()
        for key in ['score', 'healthy_cuts', 'bonus_years']:
            self.app.extensions['rate_limiter'].buckets.clear()
            for bad in [-1, True, 1.5, '20', None, [], 2**80]:
                payload = {'score': 10, 'healthy_cuts': 0, 'bonus_years': 0, key: bad}
                self.assertEqual(self.client.post('/api/score', json=payload).status_code, 400)
        self.assertEqual(self.client.post('/api/score', json={'score': 999}).status_code, 400)
        with server.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM game_records').fetchone()[0], 0)

    def test_concurrent_scores_preserve_maximum_and_all_rounds(self):
        self.register()
        token = self.client.get_cookie('player_token').value
        scores = [200, 10, 90, 20, 40, 50, 60, 80, 70, 100, 30, 120, 110, 130, 140, 150]
        def submit(score):
            with self.app.test_client() as client:
                client.set_cookie('player_token', token)
                return client.post('/api/score', json={
                    'score': score, 'healthy_cuts': score, 'bonus_years': 0}).status_code
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            self.assertEqual(list(pool.map(submit, scores)), [200] * len(scores))
        with server.get_db() as conn:
            row = conn.execute('SELECT best_score, games_count FROM players').fetchone()
            self.assertEqual(tuple(row), (max(scores), len(scores)))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM game_records').fetchone()[0], len(scores))
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_wal_foreign_keys_and_pool_release(self):
        with server.get_db() as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)
        self.assertEqual(server._db_pool.active, 0)
        self.assertEqual(server._db_pool.idle.qsize(), 8)
        self.assertFalse(conn.in_transaction)
        server.close_db_pool()
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute('SELECT 1')
        self.register()
        self.client.post('/api/score', json={'score': 10})
        with server.get_db() as conn:
            conn.execute('DELETE FROM players')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM game_records').fetchone()[0], 0)

    def test_failed_transaction_rolls_back_and_releases_connection(self):
        with self.assertRaises(RuntimeError):
            with server.get_db() as conn:
                conn.execute("INSERT INTO players(token, name, category) VALUES ('rollback', 'Name', 'other')")
                raise RuntimeError('abort transaction')
        self.assertEqual(server._db_pool.active, 0)
        with server.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM players').fetchone()[0], 0)

    def test_rank_ties_match_top_ten_and_anonymous_has_no_rank(self):
        clients = [self.app.test_client() for _ in range(3)]
        for index, client in enumerate(clients):
            self.register(client, name=f'Player {index}')
            client.post('/api/score', json={'score': 10})
        with server.get_db() as conn:
            conn.execute("UPDATE players SET last_active = '2026-01-01 00:00:00'")
        board = clients[2].get('/api/leaderboard').get_json()
        self.assertEqual(board['user_rank']['rank'], 3)
        self.assertEqual([p['rank'] for p in board['top_players']], [1, 2, 3])
        self.assertEqual(clients[2].get('/api/me').get_json()['player']['rank_category'], 3)
        self.assertIsNone(clients[2].get('/api/me').get_json()['player']['rank_overall'])
        anonymous = self.app.test_client()
        result = anonymous.post('/api/score', json={'score': 10}).get_json()
        self.assertIsNone(result['rank_overall'])
        self.assertIsNone(anonymous.get('/api/me').get_json()['player']['rank_category'])

    def test_leaderboard_is_restricted_to_authenticated_players_own_group(self):
        self.assertEqual(self.client.get('/api/leaderboard').status_code, 401)
        self.client.post('/api/score', json={'score': 10})
        self.assertEqual(self.client.get('/api/leaderboard?category=other').status_code, 401)
        clients = {}
        for category in ['primary_first', 'primary_second', 'other']:
            client = self.app.test_client()
            result = client.post('/api/register', json={
                'name': category, 'category': category, 'school': 'School', 'grade_class': '6'
            })
            self.assertEqual(result.status_code, 200)
            player = result.get_json()['player']
            if category == 'other':
                self.assertEqual(player['school'], '')
                self.assertEqual(player['grade_class'], '')
            client.post('/api/score', json={'score': 10})
            clients[category] = client
        for category, client in clients.items():
            for path in ['/api/leaderboard', '/api/leaderboard?category=' + category]:
                board = client.get(path).get_json()
                self.assertEqual(board['category'], category)
                self.assertEqual(board['total_players'], 1)
                self.assertEqual([p['category'] for p in board['top_players']], [category])
                self.assertEqual(board['user_rank']['rank'], 1)
            for forbidden in ['all', 'invalid'] + [c for c in clients if c != category]:
                denied = client.get('/api/leaderboard?category=' + forbidden)
                self.assertEqual(denied.status_code, 403)
                self.assertNotIn('top_players', denied.get_json())
            self.assertEqual(client.get('/api/leaderboard?category=' + category + '&category=all').status_code, 403)
        zero = self.app.test_client()
        self.register(zero, name='No games yet')
        board = zero.get('/api/leaderboard').get_json()
        self.assertEqual(board['total_players'], 1)
        self.assertIsNone(board['user_rank']['rank'])

    def test_legacy_players_reselect_group_without_losing_records(self):
        categories = [('elementary', 'primary_first'), ('middle', 'primary_second'), ('high', 'other')]
        with server.get_db() as conn:
            for old, new in categories:
                cursor = conn.execute("INSERT INTO players(token, name, category, school, grade_class, best_score, games_count) VALUES (?, ?, ?, 'School', '6', 141, 1)", (old, old, old))
                conn.execute('INSERT INTO game_records(player_id, score) VALUES (?, 141)', (cursor.lastrowid,))
        self.login()
        self.assertEqual(self.client.get('/api/admin/stats').get_json()['category_counts']['unassigned'], 3)
        for old, new in categories:
            client = self.app.test_client()
            client.set_cookie('player_token', old)
            previous = client.get('/api/me').get_json()['player']
            self.assertTrue(previous['requires_group_selection'])
            self.assertEqual(previous['best_score'], 141)
            self.assertEqual(client.get('/api/leaderboard').status_code, 401)
            updated = client.post('/api/register', json={
                'name': old, 'category': new, 'school': 'School', 'grade_class': '3' if new == 'primary_first' else '6'
            }).get_json()['player']
            self.assertEqual(updated['id'], previous['id'])
            self.assertEqual(updated['best_score'], 141)
            self.assertEqual(updated['games_count'], 1)
            self.assertEqual(updated['category'], new)
            self.assertFalse(updated['requires_group_selection'])
            self.assertEqual(client.get('/api/leaderboard').get_json()['category'], new)
        with server.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM game_records WHERE score = 141').fetchone()[0], 3)
        for old, new in categories:
            self.assertEqual(self.app.test_client().post('/api/register', json={
                'name': 'New player', 'category': old, 'school': 'School', 'grade_class': '3'
            }).status_code, 400)

    def test_both_primary_groups_require_school_and_class(self):
        for category in ['primary_first', 'primary_second']:
            for missing in ['school', 'grade_class']:
                payload = {'name': 'Player', 'category': category, 'school': 'School', 'grade_class': '3'}
                payload.pop(missing)
                self.assertEqual(self.app.test_client().post('/api/register', json=payload).status_code, 400)

    def test_admin_auth_expiry_logout_and_rate_limit(self):
        self.assertEqual(self.client.get('/api/admin/players').status_code, 401)
        self.login()
        self.assertEqual(self.client.get('/api/admin/stats').status_code, 200)
        with server.get_db() as conn:
            conn.execute("UPDATE admin_sessions SET created_at = datetime('now', '-2 days')")
        self.assertEqual(self.client.get('/api/admin/stats').status_code, 401)
        self.login()
        self.client.post('/api/admin/logout', json={})
        self.assertEqual(self.client.get('/api/admin/stats').status_code, 401)
        for _ in range(8):
            self.client.post('/api/admin/login', json={'username': 'admin', 'password': 'wrong'})
        response = self.client.post('/api/admin/login', json={'username': 'admin', 'password': 'wrong'})
        self.assertEqual(response.status_code, 429)
        self.assertIn('Retry-After', response.headers)

    def test_cross_origin_posts_rejected_and_cookies_httponly(self):
        response = self.register()
        self.assertIn('HttpOnly', response.headers['Set-Cookie'])
        for headers in [{'Origin': 'https://evil.example'}, {'Sec-Fetch-Site': 'cross-site'}]:
            self.assertEqual(self.client.post('/api/score', json={'score': 10}, headers=headers).status_code, 403)
        response = self.client.get('/api/me')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertNotIn('Access-Control-Allow-Origin', response.headers)

    def test_admin_pagination_token_secrecy_and_csv_safety(self):
        with server.get_db() as conn:
            conn.executemany("INSERT INTO players(token, name, category) VALUES (?, ?, 'other')",
                             [(f'token-{i}', '=1+1' if i == 0 else f'Name {i}') for i in range(205)])
        self.login()
        first = self.client.get('/api/admin/players').get_json()
        third = self.client.get('/api/admin/players?page=3').get_json()
        self.assertEqual(first['total'], 205)
        self.assertEqual(len(first['players']), 100)
        self.assertEqual(len(third['players']), 5)
        self.assertNotIn('token', first['players'][0])
        response = self.client.get('/api/admin/export')
        self.assertIn("'=1+1", response.data.decode('utf-8-sig'))
        self.assertEqual(self.client.get('/api/admin/players?page=oops').status_code, 400)

    def test_limiter_memory_is_bounded(self):
        limiter = server.RateLimiter(capacity=10)
        for i in range(1000):
            limiter.allow(str(i), 1, 60)
        self.assertEqual(len(limiter.buckets), 10)

    def test_admin_password_rotation_revokes_sessions(self):
        self.login()
        server.ADMIN_PASS = 'changed-integration-test-password'
        self.assertEqual(self.client.get('/api/admin/stats').status_code, 401)

    def test_large_page_and_admin_invalid_numbers_are_rejected(self):
        self.login()
        for page in ['-1', '0', '99999999999999999999999999']:
            self.assertEqual(self.client.get('/api/admin/players?page=' + page).status_code, 400)
        self.assertEqual(self.client.post('/api/admin/players/update', json={
            'player_id': 1, 'name': 'Name', 'best_score': 'bad'}).status_code, 400)


if __name__ == '__main__':
    unittest.main()
