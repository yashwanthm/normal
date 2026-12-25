"""Isolated checks for untrusted feed text, deduplication and safe failed syncs."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError

spec = importlib.util.spec_from_file_location('sync', Path(__file__).parents[1] / 'scripts/sync_youtube_sets.py')
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)
PLAYLIST = 'PLtest'


def feed(title='A &amp; B &lt;script&gt;', video='abcdefghijk', playlist=PLAYLIST):
    return f'''<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
<yt:playlistId>{playlist}</yt:playlistId><entry><yt:videoId>{video}</yt:videoId><title>{title}</title><published>2026-12-06T07:00:00Z</published></entry></feed>'''.encode()


def page():
    return '''<main>keep unrelated content<div class="set-selector">
<!-- youtube-set-buttons:start --><!-- youtube-set-buttons:end -->
<button aria-controls="manual">Manual set</button></div><div>
<!-- youtube-set-panels:start --><!-- youtube-set-panels:end -->
<section id="manual" hidden><iframe data-player-src="https://www.youtube.com/embed/-qdqNh4SNrI?rel=0"></iframe></section></div></main>'''


class SyncTests(unittest.TestCase):
    @patch.object(sync.time, 'sleep')
    @patch.object(sync.urllib.request, 'urlopen')
    def test_youtube_503_retries_with_backoff_and_reads_recovered_feed(self, open_url, sleep):
        unavailable = HTTPError('https://www.youtube.com', 503, 'Service Unavailable', None, None)
        response = open_url.return_value
        response.__enter__.return_value.read.return_value = feed()
        open_url.side_effect = [unavailable, unavailable, unavailable, response]

        self.assertEqual(sync.fetch_feed(PLAYLIST), feed())
        self.assertEqual(open_url.call_count, 4)
        self.assertEqual(sleep.call_args_list, [call(15), call(45), call(120)])

    @patch.object(sync.time, 'sleep')
    @patch.object(sync.urllib.request, 'urlopen')
    def test_persistent_youtube_503_fails_after_retries(self, open_url, sleep):
        open_url.side_effect = HTTPError('https://www.youtube.com', 503, 'Service Unavailable', None, None)

        with self.assertRaises(HTTPError):
            sync.fetch_feed(PLAYLIST)

        self.assertEqual(open_url.call_count, 4)
        self.assertEqual(sleep.call_count, 3)

    @patch.object(sync.time, 'sleep')
    @patch.object(sync.urllib.request, 'urlopen')
    def test_youtube_404_fails_without_retrying(self, open_url, sleep):
        open_url.side_effect = HTTPError('https://www.youtube.com', 404, 'Not Found', None, None)

        with self.assertRaises(HTTPError):
            sync.fetch_feed(PLAYLIST)

        open_url.assert_called_once()
        sleep.assert_not_called()

    def test_feed_text_is_escaped_and_manual_content_preserved(self):
        config = {'videos': sync.parse_feed(feed(), PLAYLIST)}
        result = sync.render(page(), config)
        self.assertIn('A &amp; B &lt;script&gt;', result)
        self.assertNotIn('<script>', result)
        self.assertIn('keep unrelated content', result)
        self.assertIn('<button aria-controls="manual">Manual set</button>', result)
        self.assertIn('aria-pressed="true"', result)
        self.assertEqual(sync.render(result, config), result)

    def test_existing_video_does_not_create_a_duplicate_entry(self):
        config = {'videos': sync.parse_feed(feed(), PLAYLIST) + sync.parse_feed(feed(video='-qdqNh4SNrI'), PLAYLIST)}
        result = sync.render(page(), config)
        self.assertNotIn('data-youtube-video="-qdqNh4SNrI"', result)
        self.assertIn('data-youtube-video="abcdefghijk"', result)

    def test_addition_precedes_retained_history_without_duplicates(self):
        old = {'id': 'abcdefghijk', 'title': 'old', 'published': '2026-01-01T00:00:00Z'}
        new = {'id': 'lmnopqrstuv', 'title': 'new', 'published': '2026-12-06T00:00:00Z'}
        self.assertEqual(sync.merge_videos([new, old], [old]), [new, old])
        self.assertEqual(sync.merge_videos([new], [old]), [new, old])

    def test_pinned_set_stays_first_when_the_feed_adds_a_video(self):
        pinned = sync.parse_feed(feed(video='abcdefghijk'), PLAYLIST)[0]
        current = sync.parse_feed(feed(video='lmnopqrstuv'), PLAYLIST)
        config = {
            'pinned_video_id': pinned['id'],
            'videos': sync.merge_videos(current, [pinned]),
        }
        result = sync.render(page(), config)
        self.assertIn('aria-pressed="true" aria-controls="set-yt-abcdefghijk"', result)
        self.assertIn('aria-pressed="false" aria-controls="set-yt-lmnopqrstuv"', result)
        self.assertLess(result.index('aria-controls="set-yt-abcdefghijk"'),
                        result.index('aria-controls="set-yt-lmnopqrstuv"'))

    def test_wrong_or_empty_feed_preserves_live_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            index, data, xml = root/'index.html', root/'data.json', root/'feed.xml'
            index.write_text(page())
            data.write_text(json.dumps({'playlist_id': PLAYLIST, 'videos': []}))
            before = index.read_bytes(), data.read_bytes()
            for body in [feed(playlist='PLwrong'), b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015"><yt:playlistId>PLtest</yt:playlistId></feed>']:
                xml.write_bytes(body)
                with self.assertRaises(ValueError):
                    sync.sync(index, data, xml)
                self.assertEqual(before, (index.read_bytes(), data.read_bytes()))

    def test_sync_is_idempotent_and_preserves_approved_title(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            index, data, xml = root/'index.html', root/'data.json', root/'feed.xml'
            index.write_text(page())
            data.write_text(json.dumps({'playlist_id': PLAYLIST, 'overrides': {'abcdefghijk': {'title': 'Approved title'}}, 'videos': []}))
            xml.write_bytes(feed())
            self.assertTrue(sync.sync(index, data, xml))
            self.assertIn('Approved title', index.read_text())
            self.assertFalse(sync.sync(index, data, xml))


if __name__ == '__main__':
    unittest.main()
