"""One wearer, two relays. Slow agents run independently of the voice transport."""
import asyncio
import base64
import binascii
import collections
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from loguru import logger
from transit_speech import parse_departure, transit_speech
from memory import Memory


# Wake word and what Deepgram turns it into in a noisy room (seen today: brightblinds, brother blind,
# broadblind, bradline, breadbread, budlind). First part sounds like "bright", second like "blind".
# "light" and "behind" only count after a "bright" sound: "Bud Light" or "my brother behind me" is not the name.
_BLIND = r"(?:blind|blinds|blinded|bline|blend|blond|blonde|bland|lind|line|lines|lined|bind|bread)"
WAKE_WORD = re.compile(
    r"\b(?:hey\s+|ok(?:ay)?\s+)?(?:"
    r"(?:bright|brite|bryte|brights)[\s-]*(?:" + _BLIND + r"|light|lights|behind)"
    r"|(?:bride|brat|brad|broad|bread|brought|brother|braid|bud|pride)[\s-]*" + _BLIND +
    r"|bright\s*(?:mind|wind|find)|right\s*(?:blind|blinds|bline)"
    r")\b", re.I)
EVENTS_KEPT = 300            # dashboard event rows kept in SQLite; the session JSONL file keeps everything
EVENTS_PRUNE_EVERY = 50
LATENCY_WINDOW = 200        # answered requests the latency percentiles cover
# Events that also go to the process log, so the host's log search shows failures. Their details are error
# messages and settings, never transcripts or what the camera saw.
OPERATOR_EVENTS = {'failed', 'send_failed', 'blocked', 'skipped', 'stale_result_discarded'}
# Short phrases that end camera work and speech at once, without a planner round trip.
STOP_PHRASES = {'stop', 'got it', 'stop looking', 'stop watching', 'hold on'}


def is_stop(text):
    """True for a stop phrase, ignoring case and the punctuation Deepgram or a typed request adds ("Stop.")."""
    return ' '.join(re.findall(r"[a-z']+", text.lower())) in STOP_PHRASES


def config_missing():
    """Provider keys the voice loop cannot answer without. Relays come and go; these are deployment settings."""
    required = ['DEEPGRAM_API_KEY', 'GEMINI_API_KEY']
    if os.getenv('VOICE_TTS_PROVIDER') == 'elevenlabs': required.append('ELEVENLABS_API_KEY')
    return [key for key in required if not os.getenv(key)]


class Coordinator:
    def __init__(self, providers):
        self.providers = providers
        directory = Path(os.getenv('BACKEND_DATA_DIR', '.data'))
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / 'backend.sqlite')
        # WAL with NORMAL sync: every event and transcript commits, and a full fsync each time was most of the cost
        # of a log line. A crash can lose the last few events, not corrupt the store.
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=NORMAL')
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, data TEXT)')
        # Full session logs: one JSONL file per session, kept for SESSION_LOG_DAYS (default forever; the events table
        # keeps about EVENTS_KEPT).
        # A session starts when the server starts and again whenever a relay connects after both were away.
        self.log_dir = directory / 'sessions'
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.session_file = None
        self.new_session('server start')
        self.clients = {}
        self.tasks = set()
        self.voice = None
        self.epoch = 0
        self.plan_version = 0
        self.route_version = 0
        self.scene = 'scene'
        self.target = ''
        self.streaming = False
        self.pending = {}
        self.bus = None
        self.activity = {}
        self.frame_busy = False
        self.last_frame = 0
        self.last_summary = ''
        self.last_key = None
        self.fresh_frame = None
        self.want_frame = None
        self.find_step = 0; self.find_wait_until = 0; self.find_closer = 0
        self.trace = None
        self.quiet_replies = False     # True while the current request came from the band: no "I didn't catch that" chatter
        self.warm_until = 0            # keep the glasses stream on until then: a still from a live stream takes ~2 s, a cold photo 3-6 s
        self.last_said = 0
        self.latest_image = None
        self.listen_until = 0
        self.glasses_state = 'disconnected'
        self.started_at = time.time()
        self.latencies = collections.deque(maxlen=LATENCY_WINDOW)   # heard-to-speech ms of recent answered requests
        self.failures = collections.Counter()                       # failed events per agent since start
        self.providers.audit = self.log
        self.memory = Memory(self.db, providers, self.log)     # Recall: the wearer's long-term memory

    def live_missing(self, require_band=True):
        roles = ('band', 'glasses') if require_band else ('glasses',)
        missing = [role + ' relay' for role in roles if role not in self.clients]
        if self.glasses_state not in ('connected', 'streaming'): missing.append('Meta camera connection')
        return missing + config_missing()

    def prune_sessions(self):
        """Delete session logs older than SESSION_LOG_DAYS (unset or 0 keeps every log, as before). Session logs
        hold full transcripts, so a deployment that serves real wearers should set a retention period."""
        try: days = float(os.getenv('SESSION_LOG_DAYS', '0'))
        except ValueError: days = 0
        if days <= 0: return 0
        cutoff = time.time() - days * 86400
        removed = 0
        for path in self.log_dir.glob('*.jsonl'):
            if path != self.session_file and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def new_session(self, why):
        name = datetime.now().strftime('%Y-%m-%d_%H-%M-%S') + '.jsonl'
        self.session_file = self.log_dir / name
        self.prune_sessions()
        with open(self.session_file, 'a') as f:
            f.write(json.dumps({'ts': round(time.time() * 1000), 'agent': 'Session', 'event': 'started', 'detail': why}) + '\n')

    def erase(self):
        """Delete everything stored about the wearer: memories and heard lines, dashboard events, session logs,
        spoken-answer clips, the last frame and the saved route. A fresh session log starts afterwards."""
        counts = self.memory.clear()
        counts['events'] = self.db.execute('DELETE FROM events').rowcount
        self.db.commit()
        counts['sessions'] = 0
        for path in self.log_dir.glob('*.jsonl'):
            path.unlink(missing_ok=True)
            counts['sessions'] += 1
        counts['clips'] = 0
        audio = self.log_dir.parent / 'audio'
        for path in audio.glob('*.mp3') if audio.is_dir() else ():
            path.unlink(missing_ok=True)
            counts['clips'] += 1
        self.latest_image = self.fresh_frame = None
        self.bus = None
        self.new_session('data erased')
        self.log('Coordinator', 'erased', 'All stored data was deleted on request.', **counts)
        return counts

    def timing(self):
        """Close the current request's trace: one line with how long each step took."""
        t, self.trace = self.trace, None
        ms = lambda a, b: round((t[b] - t[a]) * 1000) if a in t and b in t else None
        steps = {'1_heard_to_plan': ms('heard', 'planned'), '2_plan_to_frame': ms('planned', 'frame'),
                 '3_frame_to_answer_gemini': ms('frame', 'answer'), '4_answer_to_speech_sent_tts': ms('answer', 'spoken'),
                 'ack_okay_after': ms('heard', 'ack'), 'total_heard_to_speech_sent': ms('heard', 'spoken')}
        known = {k: v for k, v in steps.items() if v is not None and k[0].isdigit()}
        slowest = max(known, key=known.get) if known else None
        if steps['total_heard_to_speech_sent'] is not None:
            self.latencies.append(steps['total_heard_to_speech_sent'])
        self.log('Timing', 'request', t.get('text', ''), scene=t.get('scene'), frame_age_ms=t.get('frame_age_ms'), slowest=slowest, **steps)

    def metrics(self):
        """Service-level numbers since start: answered requests, heard-to-speech latency over the last
        LATENCY_WINDOW answers (nearest-rank percentiles, ms) and failures per agent."""
        ordered = sorted(self.latencies)
        def percentile(share):
            return ordered[max(0, -(-len(ordered) * share // 100) - 1)] if ordered else None
        return {'uptime_s': round(time.time() - self.started_at),
                'answered': len(ordered), 'latency_ms': {'p50': percentile(50), 'p95': percentile(95),
                                                         'max': ordered[-1] if ordered else None},
                'failures': dict(self.failures)}

    def log(self, agent, event, detail, **extra):
        row = {'ts': round(time.time() * 1000), 'agent': agent, 'event': event, 'detail': detail, **extra}
        if event == 'failed':
            self.failures[agent] += 1
        if event in OPERATOR_EVENTS:
            logger.bind(agent=agent, event=event).warning('{} {}: {}', agent, event, detail)
        if event == 'audio_sent' and getattr(self, 'trace', None):
            if 'answer' in self.trace:
                self.trace['spoken'] = time.monotonic()
                self.timing()
            elif 'ack' not in self.trace:
                self.trace['ack'] = time.monotonic()
        if agent == 'Transport' and event == 'connected' and len(self.clients) <= 1 \
                and self.session_file and self.session_file.stat().st_size > 400:
            self.new_session(f'{detail} relay connected')
        try:
            with open(self.session_file, 'a') as f: f.write(json.dumps(row, default=str) + '\n')
        except OSError: pass
        row_id = self.db.execute('INSERT INTO events(data) VALUES(?)', (json.dumps(row),)).lastrowid
        if row_id % EVENTS_PRUNE_EVERY == 0:
            # Trim in batches: the table holds between EVENTS_KEPT and EVENTS_KEPT + EVENTS_PRUNE_EVERY rows.
            self.db.execute('DELETE FROM events WHERE id <= ?', (row_id - EVENTS_KEPT,))
        self.db.commit()

    def snapshot(self, known_frame=None):
        image = self.latest_image
        if image is not None and image['id'] == known_frame:
            image = {key: image[key] for key in ('id', 'ts', 'scene')}
        return {'clients': list(self.clients), 'scene': self.scene, 'target': self.target,
                'live_only': os.getenv('LIVE_ONLY', '1') == '1', 'live_missing': self.live_missing(),
                'streaming': self.streaming, 'activity': self.activity, 'transit': self.bus,
                'image': image, 'providers': {
                    'deepgram': bool(os.getenv('DEEPGRAM_API_KEY')),
                    **({'elevenlabs': bool(os.getenv('ELEVENLABS_API_KEY'))} if os.getenv('VOICE_TTS_PROVIDER') == 'elevenlabs' else {}),
                    'gemini': bool(os.getenv('GEMINI_API_KEY')), 'maps': bool(os.getenv('GOOGLE_MAPS_API_KEY')),
                    'recall': True},
                'memory': self.memory.snapshot(), 'metrics': self.metrics(),
                'events': [json.loads(row[0]) for row in self.db.execute('SELECT data FROM events ORDER BY id DESC LIMIT 80')]}

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def send(self, role, message):
        socket = self.clients.get(role)
        if not socket: return False
        try:
            await asyncio.wait_for(socket.send_json({'ts': round(time.time() * 1000), **message}), 3)
            return True
        except Exception:
            self.log('Transport', 'send_failed', role)
            return False

    async def say(self, text):
        text = str(text)[:700]
        self.log('Coordinator', 'reply', text)
        await self.voice.say(text)

    async def acknowledge_view(self):
        self.log('Coordinator', 'acknowledgement', 'Camera request sent; visual analysis is pending.')

    def reset_camera_connection(self):
        self.epoch += 1
        self.streaming = False
        self.glasses_state = 'disconnected'
        self.pending.clear()
        self.fresh_frame = None
        self.want_frame = None
        self.latest_image = None
        self.last_frame = 0
        self.warm_until = 0

    async def stop(self):
        self.epoch += 1
        self.plan_version += 1
        self.route_version += 1
        self.streaming = False
        self.pending.clear()
        if time.monotonic() >= self.warm_until:
            await self.send('glasses', {'type': 'stream', 'on': False, 'fps': 1})
        else:
            self.spawn(self.cooldown())
        await self.send('glasses', {'type': 'stop_speaking'})
        await self.send('band', {'type': 'led', 'color': '#2266ff'})
        self.log('Coordinator', 'stopped', 'Camera tasks invalidated; late results will be discarded.')

    async def stop_now(self):
        self.warm_until = 0
        self.listen_until = 0
        self.fresh_frame = None
        self.want_frame = None
        await self.stop()
        await self.voice.interrupt()

    async def submit(self, text, source='typed', speaker='unknown'):
        text = text.strip()[:1000]
        if not text: return
        self.log('Deepgram' if source == 'band' else 'Dashboard', 'transcript', text)
        if source == 'band':
            # Recall: everything the band hears is remembered, also talk the planner ignores (wake word).
            tag = {'wearer': 'close voice, probably the wearer', 'nearby': 'farther voice, probably someone else'}.get(speaker, 'unknown voice')
            self.memory.keep(f'[{tag}] {text}', 'band', self.activity)
        woke = list(WAKE_WORD.finditer(text))
        # "BrightBlind, stop." is a stop too, not the name followed by one word. Stop works even when the
        # live workflow is incomplete, so it is checked before the readiness gate below.
        if is_stop(text) or (woke and is_stop(text[woke[-1].end():])):
            await self.stop_now()
            return
        missing = self.live_missing(require_band=source == 'band')
        if os.getenv('LIVE_ONLY', '1') == '1' and missing:
            self.log('Coordinator', 'blocked', 'Live workflow missing: ' + ', '.join(missing))
            return
        if source == 'band':
            # Wake word, anywhere in the sentence: "BrightBlind, what am I holding".
            # Deepgram hears it as bright blind / bright line / bright blinds, so those count too.
            addressed = bool(woke)
            if woke:
                rest = text[woke[-1].end():].strip(' ,.:;!?-')
                if len(rest.split()) < 2:
                    # The name alone: listen to the next sentence.
                    self.listen_until = time.monotonic() + 10
                    self.log('Coordinator', 'wake_word', 'Heard the name; listening for one sentence.')
                    self.spawn(self.voice.say('Yes?'))
                    return
                text = rest
            if addressed:
                pass
            elif time.monotonic() <= self.listen_until:
                self.listen_until = 0                    # a double tap (or the name alone) admits one sentence
            elif os.getenv('REQUIRE_WAKE_WORD', '0') == '1':
                # Strict: without the name the sentence is only remembered. No "Okay", no camera, no reply.
                self.log('Coordinator', 'ignored', 'No wake word: remembered, not acted on.')
                return
        await self.accept(text, quiet=source == 'band')

    async def accept(self, text, quiet=False):
        self.quiet_replies = quiet
        self.trace = {'text': text[:80], 'heard': time.monotonic()}      # one timing line per request (see log())
        # Tell the wearer at once that the request was heard; the answer follows.
        if os.getenv('WARM_STREAM', '0') == '1': self.warm_until = max(self.warm_until, time.monotonic() + 300)
        self.plan_version += 1
        version = self.plan_version
        self.spawn(self.voice.say('Okay.'))
        await self.send('band', {'type': 'led', 'color': '#00bb66'})
        if version == self.plan_version:
            self.spawn(self.plan(text, version))

    async def plan(self, text, version):
        try:
            started = time.monotonic()
            plan = await self.providers.plan(text)
            if version != self.plan_version: return
            scene = plan.get('scene')
            if self.trace: self.trace.update(planned=time.monotonic(), scene=scene)
            self.log('Planner · '+plan.get('source', 'Gemini'), 'decision', scene, reason=plan.get('reply', ''), ms=round((time.monotonic()-started)*1000))
            if scene == 'stop': await self.stop_now(); return
            if scene == 'reply':
                if self.quiet_replies:
                    self.log('Coordinator', 'no_reply', 'Planner found no request in this sentence; staying silent.')
                else:
                    await self.say(plan.get('reply') or 'Please ask me to read a view or plan a route.')
                return
            if scene == 'memory':
                self.log('Researcher · Recall', 'started', text)
                try:
                    answer = await self.memory.answer(text)      # in-process (memory.py)
                except Exception:
                    if not os.getenv('RECALL_WS_URL'): raise
                    answer = await self.providers.recall(text)   # fallback: a separate Recall server
                if version == self.plan_version:
                    self.log('Researcher · Recall', 'evidence', answer)
                    if self.trace: self.trace['answer'] = time.monotonic()
                    await self.say(answer)
                return
            if scene == 'bus_timing':
                if not self.bus:
                    await self.say('First tell me your starting address and destination so I can find the bus and its departure stop.')
                    return
                await self.say('Checking the latest Maps departure estimate.')
                self.route_version += 1
                self.spawn(self.transit(self.bus['origin'], self.bus['destination'], self.route_version))
                return
            if scene == 'transit':
                if not plan.get('origin') or not plan.get('destination'):
                    await self.say('Tell me the starting address and destination so I can find the bus route.'); return
                await self.say('I’m checking Google Maps for the bus route.')
                self.route_version += 1
                self.spawn(self.transit(plan['origin'], plan['destination'], self.route_version)); return
            if scene not in ('fridge', 'label', 'bus', 'shelf', 'scene', 'exit', 'match', 'find'): raise RuntimeError('Planner returned an unsupported action.')
            self.epoch += 1
            self.pending.clear()
            if self.streaming and scene in ('fridge', 'label', 'match'):
                self.streaming = False          # frames stop being analysed; the stream itself stays warm
            self.scene, self.target = scene, str(plan.get('target', ''))[:250]
            if scene == 'bus' and self.bus:
                self.target = self.bus['line'] + ' toward ' + self.bus.get('headsign', '')
            if scene in ('fridge', 'label', 'match'):
                await self.capture(self.epoch)
            else:
                # The agent ends the session itself (answer given, goal reached, "stop"); this is only a safety cap.
                self.last_summary, self.last_key, self.last_said = '', None, 0
                self.find_step, self.find_wait_until, self.find_closer = 0, 0, 0
                await self.stream(self.epoch, 180)
        except Exception as error:
            self.log('Planner', 'failed', str(error) if isinstance(error, RuntimeError) else type(error).__name__)
            if version == self.plan_version: await self.say('I could not complete that request. Check the provider status on the dashboard.')

    async def cooldown(self):
        """Turn the warm stream off once no request has come for a while."""
        while time.monotonic() < self.warm_until: await asyncio.sleep(5)
        if not self.streaming and 'glasses' in self.clients:
            await self.send('glasses', {'type': 'stream', 'on': False, 'fps': 1})
            self.log('Vision', 'stream_cooled', 'No request for two minutes: camera off.')

    async def capture(self, epoch=None):
        if os.getenv('LIVE_ONLY', '1') == '1' and self.live_missing(require_band=False):
            self.log('Vision', 'blocked', 'Live capture missing: ' + ', '.join(self.live_missing(require_band=False)))
            return
        epoch = self.epoch if epoch is None else epoch
        if self.fresh_frame and time.monotonic() - self.fresh_frame[0] < 1.6 and not self.frame_busy:
            message = self.fresh_frame[1]
            self.frame_busy = True
            self.last_frame = time.monotonic()
            self.latest_image = {'id': uuid.uuid4().hex, 'jpeg_b64': message['jpeg_b64'],
                                 'ts': message['ts'], 'scene': self.scene}
            self.log('Vision', 'frame_from_live_stream', self.scene, age_ms=round((time.monotonic() - self.fresh_frame[0]) * 1000))
            self.spawn(self.analyze(message['jpeg_b64'], message['ts'], epoch, self.scene, self.target))
            return
        if self.glasses_state == 'streaming' and not self.frame_busy:
            # Stream is running but the newest frame is old: take the next one (they come every second).
            self.want_frame = (epoch, time.monotonic())
            self.log('Vision', 'waiting_for_stream_frame', self.scene)
            return
        req_id = str(uuid.uuid4())
        self.pending = {req_id: {'epoch': epoch, 'at': time.monotonic(), 'scene': self.scene, 'target': self.target}}
        if not await self.send('glasses', {'type': 'capture', 'req_id': req_id, 'quality': 'medium'}):
            self.pending.clear(); await self.say('The glasses relay is disconnected.'); return
        await self.send('band', {'type': 'led', 'color': '#00bb66'})
        self.log('Vision', 'capture_requested', self.scene, req_id=req_id)
        await self.acknowledge_view()

    async def stream(self, epoch, duration):
        if epoch != self.epoch: return
        if os.getenv('LIVE_ONLY', '1') == '1' and self.live_missing(require_band=False):
            self.log('Vision', 'blocked', 'Live stream missing: ' + ', '.join(self.live_missing(require_band=False)))
            return
        socket = self.clients.get('glasses')
        if not socket: await self.say('Connect the glasses relay before starting a camera session.'); return
        reuse = self.streaming and self.glasses_state == 'streaming'
        self.streaming = True
        if not reuse and not await self.send('glasses', {'type': 'stream', 'on': True, 'fps': 1}):
            self.streaming = False
            return
        await self.send('band', {'type': 'led', 'color': '#00bb66'})
        self.log('Vision', 'stream_reused' if reuse else 'stream_requested', f'{self.scene}: 1 fps requested, at most one model call at a time.')
        await self.acknowledge_view()
        async def expire():
            await asyncio.sleep(duration)
            if epoch == self.epoch and self.streaming:
                await self.stop()
                await self.say('Camera off.')
        self.spawn(expire())

    async def transit(self, origin, destination, version):
        try:
            self.log('Transit · Google Maps', 'started', origin + ' → ' + destination)
            route = await self.providers.transit(origin, destination)
            if version != self.route_version: return
            self.bus = route
            value = route.get('departure_time')
            departure = parse_departure(value)
            self.log('Transit · Google Maps', 'route_ready', f"Line {route['line']}, stop {route['stop']}", departure=value)
            await self.say(transit_speech(route))
            if departure is None or version != self.route_version:
                return
            timestamp = departure.timestamp()
            remaining = timestamp - time.time()
            if not 0 < remaining <= 1860:
                return
            self.log('Coordinator', 'bus_watch_scheduled', 'Start camera one minute before the estimated departure.')

            async def watch():
                await asyncio.sleep(max(0, timestamp - time.time() - 60))
                if version == self.route_version and time.time() < timestamp:
                    self.epoch += 1
                    self.scene = 'bus'
                    self.target = (route['line'] + ' ' + (route.get('headsign') or '')).strip()
                    await self.stream(self.epoch, 90)

            self.spawn(watch())
        except Exception as error:
            self.log('Transit · Google Maps', 'failed', str(error) if isinstance(error, RuntimeError) else type(error).__name__)
            if version == self.route_version: await self.say('Google Maps could not provide that route. Check the addresses and Maps credentials.')

    async def image(self, message):
        now = time.time()*1000
        if not isinstance(message.get('ts'), (int, float)) or not -5000 <= now-message['ts'] <= 5000:
            self.log('Vision', 'frame_rejected', 'Missing or stale timestamp'); return
        photo = message['type'] == 'photo'
        request_id = message.get('req_id')
        if photo:
            request = self.pending.get(request_id) if isinstance(request_id, str) else None
            if not request or request['epoch'] != self.epoch or time.monotonic() - request['at'] > 20:
                self.log('Vision', 'photo_rejected', 'No matching current capture request')
                return

        value = message.get('jpeg_b64')
        if not isinstance(value, str) or len(value) > 4_000_000:
            return
        try:
            data = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error):
            return
        if not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
            return

        if photo:
            self.pending.pop(request_id, None)
            self.log('Vision', 'photo_received', message.get('source', '?'), ms=round((time.monotonic() - request['at']) * 1000))
            if self.glasses_state != 'streaming' and time.monotonic() < self.warm_until:
                await self.send('glasses', {'type': 'stream', 'on': True, 'fps': 1})
                self.spawn(self.cooldown())
            if request['epoch'] != self.epoch:
                return
        else:
            self.fresh_frame = (time.monotonic(), {'jpeg_b64': value, 'ts': message['ts']})
            waiting = (self.want_frame and self.want_frame[0] == self.epoch
                       and time.monotonic() - self.want_frame[1] < 6)
            if waiting and not self.frame_busy:
                self.want_frame = None
                self.log('Vision', 'frame_from_live_stream', self.scene, age_ms=0)
            elif not self.streaming or self.frame_busy or time.monotonic() - self.last_frame < 2:
                return
        if self.frame_busy: return
        self.frame_busy = True
        self.last_frame = time.monotonic()
        epoch, scene, target = self.epoch, self.scene, self.target
        self.latest_image = {'id': uuid.uuid4().hex, 'jpeg_b64': value, 'ts': message['ts'], 'scene': scene}
        self.spawn(self.analyze(value, message['ts'], epoch, scene, target))

    async def analyze(self, image, captured_at, epoch, scene, target):
        started = time.monotonic()
        if self.trace and 'frame' not in self.trace:
            self.trace.update(frame=started, frame_age_ms=round(time.time() * 1000 - captured_at))
        try:
            if scene == 'find':
                if time.monotonic() < self.find_wait_until: return        # the wearer is still moving their head
                result = await self.providers.find(image, target, self.memory.context())
            elif scene == 'match':
                result = await self.providers.match(image, target, self.memory.context())     # eyes + memory, one call
            else:
                result = await self.providers.vision(scene, image, target)
            if epoch != self.epoch: return
            age_ms = round(time.time()*1000 - captured_at)
            if scene == 'exit' and age_ms > 8000: return      # wearer is turning: an old frame is just dropped
            if scene in ('scene', 'bus', 'shelf') and age_ms > 8000:
                self.log('Vision · Gemini', 'stale_result_discarded', 'Analysis arrived too late for a current scene description.', age_ms=age_ms)
                await self.say('This view took too long to process and is no longer current. Please pause for a fresh view.')
                return
            self.log('Vision · Gemini', 'observation', result['description'], visible=result['visible'],
                     hazards=result['hazards'], captured_at=captured_at, ms=round((time.monotonic()-started)*1000))
            seen = ', '.join(result['visible']) if scene == 'shelf' and result['visible'] else result['description']
            self.memory.keep(f'Seen through the glasses ({scene}): {seen}', 'glasses', self.activity)
            summary = result['description']
            if scene == 'shelf' and result.get('found'):
                # Guide: the target is reached; end the camera session after saying so.
                self.log('Guide · Gemini', 'goal_reached', target)
                await self.stop()
                await self.say(summary)
                return
            if scene == 'bus' and self.bus:
                # A number match is evidence, never permission to board or cross.
                matched = any(re.search(r'(?<!\w)' + re.escape(self.bus['line']) + r'(?!\w)', item, re.I) for item in result['visible']) if self.bus['line'] else False
                summary += ' The visible number matches the planned line; confirm the direction and boarding with the driver.' if matched else ' I have not confirmed a match to your planned bus.'
            if self.trace and 'answer' not in self.trace: self.trace['answer'] = time.monotonic()
            if scene == 'find':
                # The agent keeps watching the stream and steers the head until it finds the item or has looked
                # in front, to the right and to the left.
                status = result['status']
                if status == 'found':
                    self.log('Guide · Gemini', 'goal_reached', summary)
                    await self.stop(); await self.say(summary); return
                if status == 'closer' and self.find_closer < 2:
                    self.find_closer += 1
                    self.find_wait_until = time.monotonic() + 3.5
                    await self.say("I can't read the labels. Move your head closer."); return
                self.find_closer = 0
                self.find_step += 1
                self.find_wait_until = time.monotonic() + 4
                wanted = result['wanted']
                if self.find_step == 1: await self.say(f"The {wanted} is not in front of you. Turn your head to the right, I'll check.")
                elif self.find_step == 2: await self.say("Not there. Turn your head to the left, maybe it's over there.")
                else:
                    await self.stop(); await self.say(f"I looked in front, right and left. I don't see the {wanted}.")
                return
            if scene == 'match':
                self.log('Researcher · Recall', 'evidence', summary, item=', '.join(result['visible']))
                await self.say(summary)
                return
            if scene == 'exit':
                if result.get('found'):
                    self.log('Guide · Gemini', 'goal_reached', 'exit ' + str(result.get('position')))
                    await self.stop()                      # the agent closes the camera once it has the answer
                    await self.say(summary)
                elif time.monotonic() - self.last_said > 7 or summary != self.last_summary:
                    self.last_summary, self.last_said = summary, time.monotonic()
                    await self.say(summary)
                return
            if scene == 'scene':
                # "What is in front of me" is one question: answer once and close the camera.
                await self.stop()
                await self.say(summary)
                return
            # Same content in a different word order is still a repeat.
            key = frozenset(re.findall(r'[a-z0-9]+', summary.lower()))
            if key != self.last_key:
                self.last_key, self.last_summary = key, summary
                await self.say(summary)
        except Exception as error:
            self.log('Vision · Gemini', 'failed', str(error) if isinstance(error, RuntimeError) else type(error).__name__)
            if epoch == self.epoch: await self.say('I could not read this view reliably. Please pause and try a clearer view.')
        finally:
            self.frame_busy = False

    async def close(self, stopped=False):
        """stopped=True when the caller already ran stop() (server shutdown does, before closing the voice)."""
        if not stopped: await self.stop()
        for task in list(self.tasks): task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.memory.close()
        self.db.close()
