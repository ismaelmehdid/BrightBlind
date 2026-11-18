import asyncio
import sqlite3
import unittest

from memory import SKIP_AFTER_FAILURES, Memory


class MemoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.memory = Memory(self.db, self, lambda *args, **kwargs: None)

    async def test_reset_invalidates_in_flight_distillation(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def gemini(*args):
            started.set()
            await release.wait()
            return {'memories': [
                {'line_id': 1, 'text': 'Old memory', 'kind': 'fact', 'people': [], 'importance': 2,
                 'context': 'still'}
            ]}

        self.gemini = gemini
        self.memory.keep('Old words', 'band', {})
        task = asyncio.create_task(self.memory.distill())
        await started.wait()
        self.memory.clear()
        self.memory.keep('New words', 'band', {})
        release.set()
        await task
        self.assertEqual(self.memory.snapshot(), {'lines': 1, 'memories': []})
        self.assertEqual(self.db.execute('SELECT distilled FROM lines').fetchone(), (0,))

    async def test_invalid_model_batch_does_not_persist_partial_memories(self):
        async def gemini(*args):
            valid = {'line_id': 1, 'text': 'Valid', 'kind': 'fact', 'people': [], 'importance': 2, 'context': ''}
            return {'memories': [valid, dict(valid, line_id=999)]}

        self.gemini = gemini
        self.memory.keep('Something worth keeping', 'band', {})
        await self.memory.distill()
        self.memory.keep('A later line', 'band', {})
        self.assertEqual(self.memory.snapshot(), {'lines': 2, 'memories': []})
        self.assertEqual(self.db.execute('SELECT SUM(distilled) FROM lines').fetchone(), (0,))

    async def test_batch_the_model_keeps_rejecting_does_not_block_later_lines(self):
        batches = []

        async def gemini(prompt, schema):
            batches.append(prompt)
            if 'Unparseable' in prompt:
                return {'memories': [{'line_id': 999}]}
            return {'memories': []}

        self.gemini = gemini
        self.memory.keep('Unparseable chatter', 'band', {})
        for _ in range(SKIP_AFTER_FAILURES - 1):
            await self.memory.distill()
        self.assertEqual(self.db.execute('SELECT SUM(distilled) FROM lines').fetchone(), (0,))
        await self.memory.distill()
        self.assertEqual(self.db.execute('SELECT SUM(distilled) FROM lines').fetchone(), (1,))
        self.memory.keep('A later line', 'band', {})
        await self.memory.distill()
        self.assertNotIn('Unparseable', batches[-1])
        self.assertIn('A later line', batches[-1])
        self.assertEqual(len(batches), SKIP_AFTER_FAILURES + 1)

    async def test_context_keeps_recent_memories_and_preserves_older_rows(self):
        self.db.executemany(
            'INSERT INTO memories(ts, kind, text) VALUES(?, ?, ?)',
            [(i, 'fact', f'Unique memory {i:03}') for i in range(140)],
        )
        self.assertIn('Unique memory 139', self.memory.context())
        self.assertNotIn('Unique memory 000', self.memory.context())
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM memories').fetchone(), (140,))
