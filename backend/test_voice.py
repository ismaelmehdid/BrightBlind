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


def opus_packets(count):
    """Encode `count` 20 ms packets of a 440 Hz tone, the way the band relay sends opus_b64."""
    import av
    import numpy as np
    encoder = av.CodecContext.create('libopus', 'w')
    encoder.sample_rate, encoder.layout, encoder.format = 16000, 'mono', 's16'
    tone = (3000 * np.sin(2 * np.pi * 440 * np.arange(PACKET_SAMPLES * count) / 16000)).astype('<i2')
    packets = []
    for index in range(count):
        frame = av.AudioFrame.from_ndarray(tone[index * PACKET_SAMPLES:(index + 1) * PACKET_SAMPLES].reshape(1, -1),
                                           format='s16', layout='mono')
        frame.sample_rate, frame.pts = 16000, index * PACKET_SAMPLES
        packets += [bytes(encoded) for encoded in encoder.encode(frame)]
    return packets


class PyAVTests(unittest.IsolatedAsyncioTestCase):
    """The PyAV paths: Opus band audio, and MP3 output on machines without the ffmpeg command."""

    def test_mp3_fallback_encodes_pcm(self):
        from voice import mp3_with_pyav
        pcm = struct.pack('<%dh' % 24000, *[1000 if i % 50 < 25 else -1000 for i in range(24000)])
        audio = mp3_with_pyav(pcm, 24000)
        self.assertGreater(len(audio), 1000)
        self.assertTrue(audio.startswith(b'ID3') or audio[0] == 0xFF)

    async def test_opus_packets_are_decoded_to_16_khz_pcm(self):
        with patch.dict(os.environ, {'DEEPGRAM_API_KEY': ''}):
            voice = Voice(Coordinator())
        voice.audio_ready = True
        voice.worker = Worker()
        for seq, data in enumerate(opus_packets(10), 1):
            await voice.feed({'seq': seq, 'opus_b64': base64.b64encode(data).decode()})
        await voice.feed({'seq': 11, 'opus_b64': base64.b64encode(b'not opus').decode()})
        audio = b''.join(voice.worker.frames) + bytes(voice.buffer)
        self.assertGreater(len(audio), 6 * PACKET_SAMPLES * 2)        # most of the 200 ms arrive as PCM
        self.assertGreater(max(abs(sample) for sample in struct.unpack('<%dh' % (len(audio) // 2), audio)), 1000)
        self.assertEqual(voice.dropped_packets, 1)                    # a corrupt packet is skipped, not fatal
        self.assertEqual(voice.last_seq, 11)


class ClipTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name) / 'audio'

    def test_oldest_clips_beyond_the_limit_are_deleted(self):
        from voice import save_clip
        self.folder.mkdir()
        for index in range(5):                          # older clips, including one from before dated names
            clip = self.folder / (f'2026-11-1{index}_10-00-00_000_old.mp3' if index else '23-59-59_000_undated.mp3')
            clip.write_bytes(b'ID3')
            os.utime(clip, (1_700_000_000 + index, 1_700_000_000 + index))
        name = save_clip(self.folder, 'Exit to your left.', b'ID3new', keep=3)
        self.assertRegex(name, r'^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_\d{3}_exit-to-your-left\.mp3$')
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()),
                         sorted(['2026-11-13_10-00-00_000_old.mp3', '2026-11-14_10-00-00_000_old.mp3', name]))

    def test_zero_keeps_no_clips_and_a_bad_setting_falls_back(self):
        from voice import save_clip
        self.assertIsNone(save_clip(self.folder, 'Hello', b'ID3', keep=0))
        self.assertFalse(self.folder.exists())
        with patch.dict(os.environ, {'AUDIO_CLIPS_KEEP': 'lots'}):
            self.assertIsNotNone(save_clip(self.folder, 'Hello', b'ID3'))


if __name__ == '__main__': unittest.main()
