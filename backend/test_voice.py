"""Band audio handling in Voice, without a Deepgram connection: the worker is a recording fixture."""
import base64
import os
import struct
import unittest
from unittest.mock import patch

with patch.dict(os.environ, {'DEEPGRAM_API_KEY': ''}):
    from voice import Voice

PACKET_SAMPLES = 320        # 20 ms at 16 kHz


class Coordinator:
    def log(self, *args, **kwargs): pass


class Worker:
    def __init__(self): self.frames = []
    async def queue_frame(self, frame): self.frames.append(frame.audio)


def packet(level):
    return base64.b64encode(struct.pack('<%dh' % PACKET_SAMPLES, *[level] * PACKET_SAMPLES)).decode()


class NoiseGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, {'DEEPGRAM_API_KEY': '', 'BAND_NOISE_GATE': '1000'}):
            self.voice = Voice(Coordinator())
        self.voice.audio_ready = True          # the gate runs before Deepgram; no key is needed to test it
        self.voice.worker = Worker()
        self.seq = 0

    async def feed(self, level, count):
        for _ in range(count):
            self.seq += 1
            await self.voice.feed({'seq': self.seq, 'pcm_b64': packet(level)})

    def delivered(self):
        audio = b''.join(self.voice.worker.frames) + bytes(self.voice.buffer)
        return struct.unpack('<%dh' % (len(audio) // 2), audio)

    async def test_lead_in_before_a_loud_packet_reaches_speech_recognition(self):
        await self.feed(500, 10)               # soft start of a word, under the gate
        await self.feed(5000, 4)               # the word itself
        samples = self.delivered()
        self.assertEqual(len(samples), 14 * PACKET_SAMPLES)            # nothing lost or duplicated
        self.assertEqual(samples.count(500), 4 * PACKET_SAMPLES)       # the ~80 ms lead-in is replayed
        self.assertEqual(samples[:6 * PACKET_SAMPLES], (0,) * 6 * PACKET_SAMPLES)  # older quiet audio is silence
        self.assertEqual(samples[-4 * PACKET_SAMPLES:], (5000,) * 4 * PACKET_SAMPLES)

    async def test_quiet_audio_alone_is_sent_as_silence(self):
        await self.feed(500, 12)
        samples = self.delivered()
        self.assertEqual(len(samples), 8 * PACKET_SAMPLES)             # four packets still held back
        self.assertEqual(set(samples), {0})

    async def test_held_audio_is_silenced_while_the_glasses_speak(self):
        await self.feed(500, 4)
        self.voice.muted_until = float('inf')
        await self.feed(5000, 1)
        self.assertEqual(set(self.delivered()), {0})


if __name__ == '__main__': unittest.main()
