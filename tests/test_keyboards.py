"""Offline tests with synthetic keyboard content only."""

from copy import deepcopy
from unittest import TestCase

from astrbot_plugin_groupchat.core.keyboards import check_keyboard


def button(kind=2, data='/帮助'):
    return {'render_data': {'label': '帮助'}, 'action': {'type': kind, 'data': data}}


def keyboard(*buttons):
    return {'rows': [{'buttons': list(buttons)}]}


class KeyboardTests(TestCase):
    def test_mixed_and_isolated(self):
        link = button(0, 'https://docs.example.org:443/a?lang=zh#help')
        link.update(id='docs', render_data={'label': '文档', 'style': 4, 'visited_label': '已查看'})
        cmd = button()
        cmd['action'].update(permission={'type': 2}, enter=False)
        source = keyboard(link, cmd)
        before = deepcopy(source)
        result = check_keyboard(source)
        self.assertEqual(source, before)
        self.assertEqual(check_keyboard(result), result)
        first, second = result['rows'][0]['buttons']
        self.assertEqual(first['render_data'], link['render_data'])
        self.assertNotIn('enter', first['action'])
        self.assertIs(second['action']['enter'], False)
        self.assertEqual(second['action']['permission'], {'type': 2})
        cmd['action']['permission']['type'] = 0
        self.assertEqual(second['action']['permission'], {'type': 2})

    def test_layout(self):
        rows = [keyboard(*[button() for _ in range(5)])['rows'][0] for _ in range(5)]
        result = check_keyboard({'rows': rows})
        self.assertEqual(len({b['id'] for r in result['rows'] for b in r['buttons']}), 25)
        for data in (None, [], {}, {'rows': []}, {'rows': 'x'}, {'rows': rows * 2},
                     {'rows': [None]}, {'rows': [{'buttons': {}}]}, keyboard(),
                     keyboard(None), keyboard(*[button()] * 6),
                     keyboard(dict(button(), id='x'), dict(button(), id='x'))):
            with self.subTest(data=data), self.assertRaises(ValueError):
                check_keyboard(data)

    def test_extra_fields(self):
        for level in range(6):
            b = button()
            b['action']['permission'] = {'type': 2}
            k = keyboard(b)
            levels = [k, k['rows'][0], b, b['render_data'], b['action'], b['action']['permission']]
            levels[level]['raw'] = {}
            with self.subTest(level=level), self.assertRaises(ValueError):
                check_keyboard(k)

    def test_action(self):
        for patch in ({'type': 1}, {'type': False}, {'type': 2.0}, {'type': '2'},
                      {'enter': True}, {'enter': 0}, {'reply': False}, {'anchor': 1},
                      {'modal': {}}, {'permission': {'type': 1}}, {'permission': None},
                      {'data': ''}, {'data': '/a\n/b'}, {'data': '<tag>'}, {'data': 'a' * 257}):
            b = button()
            b['action'].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                check_keyboard(keyboard(b))

    def test_display(self):
        for patch in ({'style': True}, {'style': 2}, {'label': '字' * 11}, {'label': None},
                      {'label': ' '}, {'label': 'a\u202eb'}, {'visited_label': []}):
            b = button()
            b['render_data'].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                check_keyboard(keyboard(b))

    def test_link(self):
        for url in ('http://example.org', 'javascript:void(0)', '//example.org', 'https://',
                    'https://localhost', 'https://127.0.0.1', 'https://[::1]', 'https://a.local',
                    'https://user@example.org', 'https://example.org:80', 'https://a..org',
                    'https://example.org\\x', 'https://example.org/ x', 'https://example.org/%0d',
                    'https://example.org/\n', 'https://example.org/' + 'x' * 2048):
            with self.subTest(url=url), self.assertRaises(ValueError):
                check_keyboard(keyboard(button(0, url)))
