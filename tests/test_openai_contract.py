"""Exercise the real SDK over an in-memory HTTP transport, never the API."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import OpenAI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import translate


def response(finish='stop'):
    value = {'title': 'Test', 'body': 'Text', 'tags': [], 'slug': 'test',
             'fields': {k: '' for k in translate.VISIBLE_FIELDS}}
    return httpx.Response(200, json={
        'id': 'offline-response', 'object': 'chat.completion', 'created': 0, 'model': 'gpt-4o',
        'choices': [{'index': 0, 'finish_reason': finish,
                     'message': {'role': 'assistant', 'content': json.dumps(value)}}],
    })


class OpenAIContractTests(unittest.TestCase):
    def client(self, handler):
        client = OpenAI(api_key='offline-test-only', max_retries=0,
                        http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        self.addCleanup(client.close)
        return client

    def test_each_language_uses_structured_output_and_the_chinese_source(self):
        requests = []
        def handle(request):
            requests.append(json.loads(request.content))
            return response()
        client = self.client(handle)
        for lang in translate.TARGET_LANGUAGES:
            result = translate.call_openai(client, '中文标题', [], '中文正文', lang=lang,
                                           metadata={'summary': '中文简介'})
            self.assertEqual(result['body'], 'Text')
        self.assertEqual(len(requests), 4)
        for payload in requests:
            self.assertEqual(payload['model'], translate.OPENAI_MODEL)
            fmt = payload['response_format']
            self.assertEqual(fmt['type'], 'json_schema')
            self.assertTrue(fmt['json_schema']['strict'])
            self.assertIn('fields', fmt['json_schema']['schema']['required'])
            self.assertIn('中文正文', payload['messages'][1]['content'])
            self.assertIn('中文简介', payload['messages'][1]['content'])

    def test_truncated_model_response_is_rejected(self):
        client = self.client(lambda request: response('length'))
        with self.assertRaises(translate.TruncatedResponseError):
            translate.call_openai(client, '中文标题', [], '中文正文')

    def test_rate_limit_retries_are_bounded_by_the_existing_limit(self):
        requests = []
        def handle(request):
            requests.append(request)
            if len(requests) < translate.OPENAI_MAX_ATTEMPTS:
                return httpx.Response(429, json={'error': {'message': 'offline rate limit', 'type': 'rate_limit'}})
            return response()
        client = self.client(handle)
        with patch.object(translate.time, 'sleep'):
            self.assertEqual(translate.call_openai(client, '中文标题', [], '中文正文')['body'], 'Text')
        self.assertEqual(len(requests), translate.OPENAI_MAX_ATTEMPTS)


if __name__ == '__main__':
    unittest.main()
