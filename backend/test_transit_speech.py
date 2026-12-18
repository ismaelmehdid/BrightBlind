import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
import httpx
from providers import Providers
from transit_speech import transit_speech

class TransitSpeechTests(unittest.TestCase):
    def test_future_departure_comes_from_returned_timestamp(self):
        route = {'line': '5', 'stop': 'Market Street', 'departure_time': '2026-11-14T22:05:01Z'}
        spoken = transit_speech(route, datetime(2026,11,14,22,0,tzinfo=timezone.utc))
        self.assertIn('6 minutes', spoken)
        self.assertIn('estimated', spoken)

    def test_expired_estimate_is_not_called_the_next_bus(self):
        spoken = transit_speech({'line': '5', 'stop': 'Market', 'departure_time': '2026-11-14T21:00:00Z'},
                                datetime(2026,11,14,22,0,tzinfo=timezone.utc))
        self.assertIn('already passed', spoken)

    def test_recently_elapsed_departure_is_already_past(self):
        route = {'line': '5', 'stop': 'Market', 'departure_time': '2026-11-14T21:59:59Z'}
        current = datetime(2026, 11, 14, 22, 0, tzinfo=timezone.utc)
        self.assertIn('already passed', transit_speech(route, current))

    def test_malformed_or_timezone_free_estimates_keep_line_and_stop(self):
        for value in (123, '2026-11-14T21:00:00', 'unavailable'):
            with self.subTest(value=value):
                route = {'line': '5', 'stop': 'Market', 'departure_time': value}
                spoken = transit_speech(route)
                self.assertIn('line 5 from Market', spoken)
                self.assertIn('could not read its departure time', spoken)


class ProviderConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def test_low_is_sent_to_gemini(self):
        def respond(request):
            data = json.loads(request.content)
            self.assertEqual(data['generationConfig']['thinkingConfig']['thinkingLevel'], 'LOW')
            return httpx.Response(200, json={'candidates':[{'content':{'parts':[{'text':'{"ok":true}'}]}}]})
        with patch.dict(os.environ, {'GEMINI_API_KEY':'fixture', 'GEMINI_THINKING_LEVEL':'LOW'}):
            provider = Providers()
            await provider.http.aclose()
            provider.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            try:
                self.assertTrue((await provider.gemini('test', {'type':'OBJECT'}))['ok'])
            finally: await provider.close()

    async def test_blocked_or_truncated_answers_raise_a_readable_error(self):
        responses = {
            'SAFETY': {'promptFeedback': {'blockReason': 'SAFETY'}},
            'MAX_TOKENS': {'candidates': [{'content': {'parts': [{'text': '{"ok":'}]}, 'finishReason': 'MAX_TOKENS'}]},
            'no content': {'candidates': []},
        }
        for reason, body in responses.items():
            with self.subTest(reason=reason), patch.dict(os.environ, {'GEMINI_API_KEY': 'fixture'}):
                provider = Providers()
                await provider.http.aclose()
                provider.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request, body=body: httpx.Response(200, json=body)))
                try:
                    with self.assertRaisesRegex(RuntimeError, reason):
                        await provider.gemini('test', {'type': 'OBJECT'})
                finally: await provider.close()

    async def test_one_transient_failure_is_retried_and_a_client_error_is_not(self):
        import providers as module
        cases = {'overloaded then answer': ([503, 200], True, 2), 'overloaded twice': ([503, 503], False, 2),
                 'bad request': ([400, 200], False, 1)}
        for name, (statuses, succeeds, calls) in cases.items():
            seen = []
            def respond(request, statuses=statuses, seen=seen):
                status = statuses[len(seen)]
                seen.append(status)
                body = {'candidates': [{'content': {'parts': [{'text': '{"ok":true}'}]}}]} if status == 200 else {}
                return httpx.Response(status, json=body, headers={'retry-after': '0'})
            with self.subTest(name), patch.dict(os.environ, {'GEMINI_API_KEY': 'fixture'}), patch.object(module, 'RETRY_DELAY', 0):
                provider = Providers()
                await provider.http.aclose()
                provider.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
                try:
                    if succeeds:
                        self.assertTrue((await provider.gemini('test', {'type': 'OBJECT'}))['ok'])
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'HTTP'):
                            await provider.gemini('test', {'type': 'OBJECT'})
                finally: await provider.close()
            self.assertEqual(len(seen), calls)

    async def test_bus_timing_and_food_requests_route_without_model_wait(self):
        provider = Providers()
        try:
            self.assertEqual((await provider.plan('When is the next bus coming?'))['scene'], 'bus_timing')
            self.assertEqual((await provider.plan('Where is the food in this room?'))['scene'], 'shelf')
        finally: await provider.close()

    async def test_existing_live_stream_is_not_restarted_for_followup(self):
        from coordinator import Coordinator
        class Socket:
            def __init__(self): self.messages=[]
            async def send_json(self, message): self.messages.append(message)
        class Voice:
            async def say(self, text): pass
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'BACKEND_DATA_DIR':directory, 'LIVE_ONLY':'0'}):
            provider = Providers()
            coordinator = Coordinator(provider)
            socket = Socket()
            coordinator.clients['glasses'] = socket
            coordinator.voice = Voice()
            coordinator.glasses_state = 'streaming'
            coordinator.streaming = True
            try:
                await coordinator.stream(coordinator.epoch, 30)
                self.assertFalse(any(message['type']=='stream' for message in socket.messages))
                self.assertTrue(coordinator.streaming)
            finally:
                await coordinator.close()
                await provider.close()

if __name__ == '__main__': unittest.main()
