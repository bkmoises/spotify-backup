import json
import os
import unittest
from unittest.mock import Mock, patch

import requests

import spotify_backup_gist as backup


CONFIG = {name: name.lower() for name in backup.REQUIRED_ENVS}
CONFIG['USER_ID'] = 'user'
BASE = backup.SPOTIFY_API


def response(payload, status=200):
    result = Mock()
    result.status_code = status
    result.json.return_value = payload
    result.content = json.dumps(payload).encode('utf-8')
    if status >= 400:
        result.raise_for_status.side_effect = requests.HTTPError(response=result)
    return result


def page(items, total=None, next_url=None):
    return {'items': items, 'total': len(items) if total is None else total, 'next': next_url}


def track(name='Música', key='track'):
    return {key: {
        'id': name, 'name': name, 'artists': [{'name': 'Artista'}, {'name': 'Outro'}],
        'uri': f'spotify:track:{name}', 'type': 'track',
    }}


def playlist(playlist_id='p1', total=1):
    return {'id': playlist_id, 'name': playlist_id, 'items': {'total': total}}


def gist(playlists=None, saved=None):
    files = {}
    if playlists is not None:
        files[backup.PLAYLIST_FILE] = {'content': json.dumps(playlists)}
    if saved is not None:
        files[backup.SAVED_TRACKS_FILE] = {'content': json.dumps(saved)}
    return {'files': files}


def valid_responses():
    return [
        response({'access_token': 'token'}),
        response({'id': 'user'}),
        response(page([playlist()])),
        response(page([track(key='item')])),
        response(page([track('Curtida')])),
        response(gist()),
        response({'id': 'gist'}),
    ]


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.session.__enter__ = Mock(return_value=self.session)
        self.session.__exit__ = Mock(return_value=False)

    def run_main(self, responses):
        self.session.request.side_effect = responses
        with patch.dict(os.environ, CONFIG, clear=True), \
                patch.object(backup, 'load_dotenv'), \
                patch.object(backup, 'create_session', return_value=self.session):
            return backup.main()

    def assert_no_write(self):
        self.assertNotIn('PATCH', [call.args[0] for call in self.session.request.call_args_list])

    def test_success_collects_everything_before_single_write(self):
        self.assertEqual(self.run_main(valid_responses()), 0)
        calls = self.session.request.call_args_list
        self.assertEqual([call.args[0] for call in calls], ['POST', 'GET', 'GET', 'GET', 'GET', 'GET', 'PATCH'])
        payload = calls[-1].kwargs['json']['files']
        playlists = json.loads(payload[backup.PLAYLIST_FILE]['content'])
        liked = json.loads(payload[backup.SAVED_TRACKS_FILE]['content'])
        self.assertEqual(playlists[0]['tracks'][0]['artists'], ['Artista', 'Outro'])
        self.assertEqual(liked[0]['name'], 'Curtida')
        for call in calls:
            self.assertEqual(call.kwargs['timeout'], backup.TIMEOUT)

    def test_all_playlist_track_and_library_pages_are_collected(self):
        next_playlists = f'{BASE}/me/playlists?offset=1'
        next_tracks = f'{BASE}/playlists/p1/items?offset=1'
        next_saved = f'{BASE}/me/tracks?offset=1'
        responses = [
            response({'access_token': 'token'}), response({'id': 'user'}),
            response(page([playlist('p1', 2)], 2, next_playlists)),
            response(page([playlist('p2', 0)], 2)),
            response(page([track('primeira')], 2, next_tracks)),
            response(page([track('segunda')], 2)), response(page([])),
            response(page([track('curtida1')], 2, next_saved)),
            response(page([track('curtida2')], 2)), response(gist()), response({}),
        ]
        self.assertEqual(self.run_main(responses), 0)
        files = self.session.request.call_args.kwargs['json']['files']
        playlists = json.loads(files[backup.PLAYLIST_FILE]['content'])
        self.assertEqual([p['id'] for p in playlists], ['p1', 'p2'])
        self.assertEqual([t['name'] for t in playlists[0]['tracks']], ['primeira', 'segunda'])
        self.assertEqual(len(json.loads(files[backup.SAVED_TRACKS_FILE]['content'])), 2)

    def test_http_errors_at_each_read_stage_never_write(self):
        for index in range(6):
            for status in (401, 403, 429, 500):
                with self.subTest(index=index, status=status):
                    self.session.reset_mock()
                    responses = valid_responses()
                    responses[index] = response({'error': {'status': status}}, status)
                    self.assertEqual(self.run_main(responses), 1)
                    self.assert_no_write()

    def test_error_object_with_success_status_never_writes(self):
        responses = valid_responses()
        responses[3] = response({'error': {'status': 403}})
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_invalid_json_network_failure_and_timeout_never_write(self):
        for error in (ValueError('invalid json'), requests.Timeout(), requests.ConnectionError()):
            with self.subTest(error=type(error).__name__):
                self.session.reset_mock()
                responses = valid_responses()
                responses[3] = error
                self.assertEqual(self.run_main(responses), 1)
                self.assert_no_write()

    def test_failure_on_later_track_page_never_writes(self):
        responses = valid_responses()
        responses[2] = response(page([playlist(total=2)]))
        responses[3:4] = [
            response(page([track()], 2, f'{BASE}/playlists/p1/items?offset=1')),
            response({'error': {}}, 500),
        ]
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_invalid_pages_never_write(self):
        cases = [
            {}, {'items': [], 'next': None}, {'items': None, 'next': None, 'total': 0},
            {'items': [], 'total': 0}, page([], 1), page([track()], 0),
            page([], 1, f'{BASE}/next'), page([track()], 2, False),
            page([track()], 2, 'https://example.com/steal-token'),
            page([track()], 2, f'{BASE}/playlists/p1/items'),
            [], {'items': [], 'next': None, 'total': True},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                self.session.reset_mock()
                responses = valid_responses()
                responses[3] = response(payload)
                self.assertEqual(self.run_main(responses), 1)
                self.assert_no_write()

    def test_changed_total_during_pagination_never_writes(self):
        responses = valid_responses()
        responses[3:4] = [
            response(page([track()], 2, f'{BASE}/playlists/p1/items?offset=1')),
            response(page([track()], 3)),
        ]
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_playlist_summary_mismatch_never_writes(self):
        responses = valid_responses()
        responses[2] = response(page([playlist(total=2)]))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_playlist_snapshot_changes_never_write_even_with_same_track_count(self):
        responses = valid_responses()
        metadata = playlist()
        metadata['snapshot_id'] = 'original'
        responses[2] = response(page([metadata]))
        responses.insert(4, response({'snapshot_id': 'changed'}))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_unchanged_playlist_snapshot_is_published(self):
        responses = valid_responses()
        metadata = playlist()
        metadata['snapshot_id'] = 'original'
        responses[2] = response(page([metadata]))
        responses.insert(4, response({'snapshot_id': 'original'}))
        self.assertEqual(self.run_main(responses), 0)

    def test_duplicate_or_invalid_playlists_never_write(self):
        for playlists in ([playlist(), playlist()], [None], [{'id': 'p1'}]):
            with self.subTest(playlists=playlists):
                self.session.reset_mock()
                responses = valid_responses()
                responses[2] = response(page(playlists))
                self.assertEqual(self.run_main(responses), 1)
                self.assert_no_write()

    def test_empty_backup_never_writes_even_on_first_run(self):
        responses = valid_responses()[:3]
        responses[2] = response(page([]))
        responses.append(response(page([])))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_new_empty_playlist_is_allowed(self):
        responses = valid_responses()
        responses[2] = response(page([playlist(total=0)]))
        responses[3] = response(page([]))
        self.assertEqual(self.run_main(responses), 0)

    def test_only_empty_playlists_and_empty_library_never_write(self):
        responses = valid_responses()
        responses[2] = response(page([playlist(total=0)]))
        responses[3] = response(page([]))
        responses[4] = response(page([]))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_previously_nonempty_playlist_cannot_be_emptied(self):
        responses = valid_responses()
        responses[2] = response(page([playlist(total=0)]))
        responses[3] = response(page([]))
        responses[5] = response(gist([{'id': 'p1', 'tracks': [track()]}]))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_previously_nonempty_collections_cannot_be_emptied(self):
        responses = valid_responses()
        responses[4] = response(page([]))
        responses[5] = response(gist(saved=[track()]))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()
        self.session.reset_mock()
        responses = valid_responses()
        responses[2:4] = [response(page([]))]
        responses[4] = response(gist([{'id': 'p1', 'tracks': [track()]}]))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_unavailable_local_and_episode_items_preserve_positions(self):
        local = {'item': {'id': None, 'name': 'Local', 'uri': 'spotify:local:a', 'is_local': True}}
        episode = {'item': {'id': 'episode', 'name': 'Podcast', 'type': 'episode'}}
        responses = valid_responses()
        responses[2] = response(page([playlist(total=4)]))
        responses[3] = response(page([{'item': None}, local, episode, track()]))
        self.assertEqual(self.run_main(responses), 0)
        files = self.session.request.call_args.kwargs['json']['files']
        tracks = json.loads(files[backup.PLAYLIST_FILE]['content'])[0]['tracks']
        self.assertEqual(len(tracks), 4)
        self.assertTrue(tracks[0]['unavailable'])
        self.assertTrue(tracks[1]['is_local'])
        self.assertEqual(tracks[2]['type'], 'episode')

    def test_malformed_tracks_never_write(self):
        for entry in ({}, None, {'item': {}}, {'track': {'name': 'x', 'artists': [None]}}):
            with self.subTest(entry=entry):
                self.session.reset_mock()
                responses = valid_responses()
                responses[3] = response(page([entry]))
                self.assertEqual(self.run_main(responses), 1)
                self.assert_no_write()

    def test_bad_previous_backup_never_writes(self):
        for previous in ({}, {'files': None}, {'files': {backup.PLAYLIST_FILE: {'content': ''}}},
                         {'files': {backup.PLAYLIST_FILE: {'content': '{}'}}}, gist([None])):
            with self.subTest(previous=previous):
                self.session.reset_mock()
                responses = valid_responses()
                responses[5] = response(previous)
                self.assertEqual(self.run_main(responses), 1)
                self.assert_no_write()

    def test_truncated_gist_is_downloaded_before_comparison(self):
        previous = [{'id': 'p1', 'tracks': [track()]}]
        raw_url = 'https://gist.githubusercontent.com/user/gist/raw/revision/spotify-backup.json'
        responses = valid_responses()
        responses[5] = response({'files': {backup.PLAYLIST_FILE: {
            'content': '[', 'truncated': True, 'raw_url': raw_url,
        }}})
        responses.insert(6, response(previous))
        self.assertEqual(self.run_main(responses), 0)
        self.assertEqual(self.session.request.call_args_list[-2].args, ('GET', raw_url))

    def test_unreadable_truncated_backup_never_writes(self):
        responses = valid_responses()
        responses[5] = response({'files': {backup.PLAYLIST_FILE: {
            'truncated': True, 'raw_url': 'https://gist.githubusercontent.com/u/g/raw/file',
        }}})
        responses.insert(6, response({}, 404))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_incomplete_raw_download_never_writes(self):
        responses = valid_responses()
        responses[5] = response({'files': {backup.PLAYLIST_FILE: {
            'truncated': True, 'size': 1000,
            'raw_url': 'https://gist.githubusercontent.com/u/g/raw/file',
        }}})
        responses.insert(6, response([]))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_invalid_truncated_backup_url_never_receives_credentials(self):
        for raw_url in ('https://example.com/file', 'http://gist.githubusercontent.com/file', None):
            with self.subTest(raw_url=raw_url):
                self.session.reset_mock()
                responses = valid_responses()
                responses[5] = response({'files': {backup.PLAYLIST_FILE: {
                    'truncated': True, 'raw_url': raw_url,
                }}})
                self.assertEqual(self.run_main(responses), 1)
                self.assertEqual(self.session.request.call_count, 6)
                self.assert_no_write()

    def test_wrong_user_and_missing_token_never_write(self):
        for index, payload in ((0, {}), (1, {'id': 'someone-else'})):
            with self.subTest(index=index):
                self.session.reset_mock()
                responses = valid_responses()
                responses[index] = response(payload)
                self.assertEqual(self.run_main(responses), 1)
                self.assert_no_write()

    def test_token_without_library_scope_updates_only_playlists(self):
        responses = valid_responses()
        responses[0] = response({'access_token': 'token', 'scope': 'playlist-read-private'})
        responses[4:6] = [response(gist(playlists=[{'id': 'p1', 'tracks': [track()]}], saved=[track()]))]
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(self.run_main(responses), 0)
        self.assertIn('user-library-read', '\n'.join(logs.output))
        self.assertNotIn(f'{BASE}/me/tracks', [call.args[1] for call in self.session.request.call_args_list])
        write = self.session.request.call_args
        self.assertEqual(write.args[0], 'PATCH')
        self.assertEqual(set(write.kwargs['json']['files']), {backup.PLAYLIST_FILE})

    def test_limited_playlist_scopes_cannot_drop_previously_backed_up_playlists(self):
        responses = valid_responses()
        responses[0] = response({'access_token': 'token', 'scope': 'playlist-read-private user-library-read'})
        responses[5] = response(gist(playlists=[{'id': 'hidden', 'tracks': [track()]}]))
        self.assertEqual(self.run_main(responses), 1)
        self.assert_no_write()

    def test_reported_complete_scopes_allow_backup(self):
        responses = valid_responses()
        responses[0] = response({
            'access_token': 'token',
            'scope': 'playlist-read-private playlist-read-collaborative user-library-read',
        })
        self.assertEqual(self.run_main(responses), 0)

    def test_missing_environment_fails_without_network(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(backup, 'load_dotenv'):
            self.assertEqual(backup.main(), 1)
        self.session.request.assert_not_called()

    def test_failed_gist_update_returns_failure_without_logging_secrets(self):
        responses = valid_responses()
        responses[-1] = response({'message': 'private secret data'}, 403)
        with self.assertLogs(level='ERROR') as logs:
            self.assertEqual(self.run_main(responses), 1)
        self.assertNotIn('private secret data', '\n'.join(logs.output))
        self.assertEqual(sum(c.args[0] == 'PATCH' for c in self.session.request.call_args_list), 1)


class RetryTests(unittest.TestCase):
    def test_retry_policy_only_retries_reads_and_token_refresh(self):
        with backup.create_session() as session:
            policy = session.get_adapter('https://').max_retries
            self.assertEqual(policy.total, 3)
            self.assertTrue(policy.is_retry('GET', 429, has_retry_after=True))
            self.assertTrue(policy.is_retry('GET', 503))
            self.assertTrue(policy.is_retry('POST', 502))
            self.assertFalse(policy.is_retry('GET', 403))
            self.assertFalse(policy.is_retry('PATCH', 503))
            self.assertTrue(policy.respect_retry_after_header)


if __name__ == '__main__':
    unittest.main()
