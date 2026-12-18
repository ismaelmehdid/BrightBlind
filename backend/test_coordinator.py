"""Coordinator speech handling: stop phrases and the wake word, with fixture providers and voice."""
import os
import tempfile
import unittest
from unittest.mock import patch

from coordinator import WAKE_WORD, Coordinator


class WakeWordTests(unittest.TestCase):
    def test_sound_alikes_seen_in_transcripts_still_wake(self):
        for heard in ('BrightBlind, what am I holding', 'hey bright blind', 'brightblinds', 'brother blind',
                      'broadblind', 'bradline', 'breadbread', 'budlind', 'bright light', 'right blind'):
            with self.subTest(heard=heard):
                self.assertIsNotNone(WAKE_WORD.search(heard))

    def test_everyday_phrases_do_not_wake(self):
        for heard in ('Do they have Bud Light?', 'my brother behind me', 'right behind you',
                      'look on the bright side', 'the bride lights the candles'):
            with self.subTest(heard=heard):
                self.assertIsNone(WAKE_WORD.search(heard))


class Planner:
    def __init__(self): self.planned = []
    async def plan(self, text):
        self.planned.append(text)
        return {'scene': 'reply', 'reply': 'Fixture reply.'}


class Voice:
    def __init__(self): self.said = []
    async def say(self, text): self.said.append(text)
    async def interrupt(self): pass


class SpeechTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {'BACKEND_DATA_DIR': directory.name, 'LIVE_ONLY': '0', 'REQUIRE_WAKE_WORD': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.planner = Planner()
        self.coordinator = Coordinator(self.planner)
        self.addCleanup(self.coordinator.db.close)
        self.coordinator.voice = Voice()
        self.stops = 0

        async def stop_now():
            self.stops += 1
        self.coordinator.stop_now = stop_now

    async def test_stop_phrases_ignore_case_and_punctuation(self):
        for phrase in ('stop', 'Stop.', 'Got it!', 'Hold on.', 'stop looking'):
            with self.subTest(phrase=phrase):
                before = self.stops
                await self.coordinator.submit(phrase, 'band')
                self.assertEqual(self.stops, before + 1)
        self.assertEqual(self.coordinator.voice.said, [])

    async def test_wake_word_followed_by_stop_stops_instead_of_listening(self):
        await self.coordinator.submit('BrightBlind, stop.', 'band')
        self.assertEqual(self.stops, 1)
        self.assertNotIn('Yes?', self.coordinator.voice.said)

    async def test_stop_works_while_live_workflow_is_incomplete(self):
        with patch.dict(os.environ, {'LIVE_ONLY': '1'}):
            await self.coordinator.submit('BrightBlind, stop', 'band')
        self.assertEqual(self.stops, 1)

    async def test_sentence_that_only_contains_stop_is_not_a_stop(self):
        await self.coordinator.submit("Don't stop the music", 'typed')
        self.assertEqual(self.stops, 0)


class OperatorLogTests(unittest.TestCase):
    def test_failures_reach_the_process_log_and_transcripts_do_not(self):
        from loguru import logger
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'BACKEND_DATA_DIR': directory}):
            coordinator = Coordinator(Planner())
            self.addCleanup(coordinator.db.close)
            lines = []
            sink = logger.add(lines.append, level='WARNING', format='{message}')
            try:
                coordinator.log('Deepgram', 'transcript', 'my private sentence')
                coordinator.log('Vision · Gemini', 'failed', 'Gemini returned HTTP 503.')
            finally:
                logger.remove(sink)
        self.assertEqual([line.strip() for line in lines], ['Vision · Gemini failed: Gemini returned HTTP 503.'])


class EventStoreTests(unittest.TestCase):
    def test_event_table_stays_bounded_and_keeps_the_newest(self):
        from coordinator import EVENTS_KEPT, EVENTS_PRUNE_EVERY
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'BACKEND_DATA_DIR': directory}):
            coordinator = Coordinator(Planner())
            self.addCleanup(coordinator.db.close)
            for index in range(1000):
                coordinator.log('Test', 'tick', f'event {index}')
            count = coordinator.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
            self.assertGreaterEqual(count, EVENTS_KEPT)
            self.assertLessEqual(count, EVENTS_KEPT + EVENTS_PRUNE_EVERY)
            self.assertEqual(coordinator.snapshot()['events'][0]['detail'], 'event 999')
            self.assertEqual(coordinator.db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')


if __name__ == '__main__': unittest.main()
