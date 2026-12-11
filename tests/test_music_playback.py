"""Offline tests for yt-dlp and Discord playback handoff."""
import asyncio
import shlex
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from cogs import music


class MusicOptionsTests(unittest.TestCase):
    def test_format_headers_are_preserved_and_safely_quoted(self):
        headers = {'User-Agent': 'agent "one"', 'Referer': 'https://example.org/',
                   'X-Example': "quoted 'value'", 'Bad\r\nName': 'no', 'Injected': 'a\r\nEvil: yes'}
        opts = music._ffmpeg_opts_for_info({'http_headers': headers})
        args = shlex.split(opts['before_options'])
        self.assertEqual(args[args.index('-headers') + 1],
                         'User-Agent: agent "one"\r\nReferer: https://example.org/\r\nX-Example: quoted \'value\'\r\n')
        self.assertEqual(args[args.index('-loglevel') + 1], 'quiet')

    def test_no_headers_does_not_invent_a_client(self):
        self.assertNotIn('-headers', shlex.split(music._ffmpeg_opts_for_info(None)['before_options']))

    def test_runtime_and_provider_survive_client_fallback(self):
        captured = {}
        class FakeYDL:
            def __init__(self, opts): captured.update(opts)
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def extract_info(self, url, download): return {'url': 'https://example.org/audio'}
        with patch.object(music.yt_dlp, 'YoutubeDL', FakeYDL), \
             patch.object(music, 'YOUTUBE_POT_PROVIDER_URL', 'http://provider:4416'):
            music._resolve_with_client('https://example.org/video', music.YDL_PLAYER_CLIENT_FALLBACKS[1])
        self.assertEqual(captured['js_runtimes'], {'deno': {}, 'node': {}})
        self.assertIn('youtubepot-bgutilhttp', captured['extractor_args'])
        self.assertEqual(captured['extractor_args']['youtube']['player_client'], ['visionos'])


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def test_callback_from_audio_thread_before_and_after_start(self):
        loop = asyncio.get_running_loop()
        calls = []
        finished, state, callback = music._playback_start_callback(loop, calls.append)
        await asyncio.to_thread(callback, RuntimeError('early'))
        self.assertEqual(str(await asyncio.wait_for(finished, 1)), 'early')
        self.assertEqual(calls, [])

        finished, state, callback = music._playback_start_callback(loop, calls.append)
        state['started'] = True
        await asyncio.to_thread(callback, None)
        await asyncio.sleep(0)
        self.assertEqual(calls, [None])
        self.assertFalse(finished.done())

    async def test_failed_client_falls_back_then_callback_advances_once(self):
        class Voice:
            def __init__(self): self.callbacks = []
            def is_connected(self): return True
            def play(self, source, after):
                self.callbacks.append(after)
                if len(self.callbacks) == 1:
                    after(None)
        voice = Voice()
        state = SimpleNamespace(voice_client=voice, volume_pct=100)
        song = music.SongInfo('song', '', 'https://example.org/video', 200, '', None)
        calls = []
        real_wait = asyncio.wait
        async def fast_wait(fs, timeout):
            return await real_wait(fs, timeout=0.01)
        with patch.object(music, 'YDL_PLAYER_CLIENT_FALLBACKS', [None, {}]), \
             patch.object(music, '_resolve_with_client', return_value=('https://example.org/audio', {})), \
             patch.object(music, '_create_audio_source', return_value=object()), \
             patch.object(music.asyncio, 'wait', side_effect=fast_wait):
            self.assertTrue(await music._play_song_robust(state, song, calls.append))
        self.assertEqual(len(voice.callbacks), 2)
        self.assertEqual(calls, [])
        await asyncio.to_thread(voice.callbacks[1], None)
        await asyncio.sleep(0)
        self.assertEqual(calls, [None])


if __name__ == '__main__':
    unittest.main()
