"""Offline QQ snapshot tests. Load rich.py without starting AstrBot."""

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "groupchat_rich", Path(__file__).resolve().parents[1] / "core" / "rich.py"
)
rich = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rich)

HOST = "https://multimedia.nt.qq.com.cn/"
IMAGE = {"content_type": "image/jpeg", "url": HOST + "a.jpg"}
VOICE = {
    "content_type": "voice",
    "url": HOST + "a.silk",
    "voice_wav_url": HOST + "a.wav",
    "asr_refer_text": "到家了",
}


def values(rows):
    return [r.get("text", r.get("url", r["type"])) for r in rows]


class TestNested(unittest.TestCase):
    def test_parallel_overlap_keeps_sibling_occurrences(self):
        raw = {
            "message_type": "101",
            "content": "前后",
            "attachments": [IMAGE, IMAGE],
            "msg_elements": [
                {"content": "前", "attachments": [IMAGE]},
                {"content": "后"},
                {"attachments": [IMAGE]},
            ],
        }
        chain = ["前后", {"type": "image", "url": IMAGE["url"]}]
        rows = rich.snapshot(chain, SimpleNamespace(raw_data=raw))
        self.assertEqual(values(rows), ["前", IMAGE["url"], "后", IMAGE["url"]])

    def test_history_title_before_first_child(self):
        raw = {
            "message_type": 102,
            "content": "周末计划",
            "attachments": [IMAGE],
            "msg_elements": [{"content": "集合地点", "attachments": [IMAGE]}],
        }
        self.assertEqual(
            values(rich.snapshot([], raw)),
            ["[聊天记录]", "周末计划", "集合地点", IMAGE["url"]],
        )

    def test_history_aggregate_excludes_names(self):
        raw = {
            "message_type": 102,
            "content": "出发\n到了",
            "msg_elements": [
                {"author": {"username": "甲"}, "content": "出发"},
                {"author": {"username": "乙"}, "content": "到了"},
            ],
        }
        self.assertEqual(
            values(rich.snapshot([], raw)),
            ["[聊天记录]", "【甲】", "出发", "【乙】", "到了"],
        )

    def test_history_and_unknown(self):
        repeated = {
            "author": {"username": "乙"},
            "message_type": 999,
            "content": "收到",
        }
        raw = {
            "message_type": 102,
            "msg_elements": [
                {
                    "author": {"member_nickname": "甲"},
                    "message_type": 101,
                    "msg_elements": [{"content": "看这里"}, {"attachments": [IMAGE]}],
                },
                repeated,
                repeated,
                {"attachments": [{"content_type": "video/mp4"}, {"filename": "a.txt"}]},
            ],
        }
        rows = rich.snapshot([], raw)
        self.assertEqual(
            values(rows),
            [
                "[聊天记录]",
                "【甲】",
                "看这里",
                IMAGE["url"],
                "【乙】",
                "收到",
                "【乙】",
                "收到",
                "video",
                "file",
            ],
        )
        for row in rows:
            self.assertLessEqual(row.keys(), {"type", "text", "name", "url"})
            self.assertTrue(all(type(v) is str for v in row.values()))

    def test_quote_mixed_with_reply(self):
        raw = {
            "message_type": "103",
            "content": "回复",
            "msg_elements": [
                {"message_type": 103, "content": "原文", "attachments": [IMAGE]},
                {"content": "补充"},
            ],
        }
        rows = rich.snapshot([{"type": "reply", "text": "原文"}, "回复"], raw)
        self.assertEqual([r["type"] for r in rows], ["quote", "image", "quote", "text"])
        self.assertEqual(values(rows), ["原文", IMAGE["url"], "补充", "回复"])

    def test_quote_image_only_and_mirrored_adapter_image(self):
        raw = {
            "message_type": 103,
            "content": "收到",
            "msg_elements": [{"attachments": [IMAGE]}],
        }
        rows = rich.snapshot([{"type": "image", "url": IMAGE["url"]}], raw)
        self.assertEqual([r["type"] for r in rows], ["quote", "image", "text"])
        self.assertEqual(values(rows)[1:], [IMAGE["url"], "收到"])

    def test_card_allowlist_and_summary(self):
        card = {
            "message_type": 3,
            "content": "[卡片消息] 小程序\n摘要: 每日打卡",
            "ark_data": {
                "ark_name": "小程序",
                "prompt": "每日打卡",
                "fields": {
                    "title": "学习",
                    "desc": "坚持",
                    "source": "助手",
                    "jump_url": "https://other.invalid/private",
                    "preview": "file:///private",
                    "extra": {"private": 3},
                },
            },
            "message_scene": {"ext": ["auth_token=private"]},
            "id": "private",
        }
        for raw in (card, {"message_type": 101, "msg_elements": [card]}):
            rows = rich.snapshot([], raw)
            text = "".join(values(rows))
            for word in ("学习", "坚持", "助手", "每日打卡"):
                self.assertEqual(text.count(word), 1)
            self.assertNotIn("private", str(rows))

    def test_voice_match_and_transcript_position(self):
        for source in (VOICE["url"], VOICE["voice_wav_url"], "/unavailable.wav"):
            parts = ["前", {"type": "record", "file": source}, "后"]
            raw = {"raw_data": {"attachments": [VOICE]}}
            rows = rich.snapshot(parts, raw)
            self.assertEqual(
                values(rows), ["前", HOST + "a.wav", "[语音转写] 到家了", "后"]
            )
            self.assertEqual(set(rows[1]), {"type", "name", "url"})

    def test_nested_voice_fallback_and_missing_transcript(self):
        voice = dict(
            VOICE,
            voice_wav_url="https://multimedia.nt.qq.com.cn.invalid/a.wav",
            asr_refer_text="  ",
        )
        raw = {
            "message_type": 101,
            "msg_elements": [{"attachments": [voice, VOICE]}, {"content": "后"}],
        }
        self.assertEqual(
            values(rich.snapshot([], raw)),
            [VOICE["url"], HOST + "a.wav", "[语音转写] 到家了", "后"],
        )

    def test_untrusted_sources_stay_offline(self):
        class Attachment:
            content_type = "voice"
            voice_wav_url = "file:///private.wav"

            @property
            def url(self):
                raise AssertionError("property executed")

        raw = {
            "message_type": 102,
            "msg_elements": [
                {
                    "attachments": [
                        Attachment(),
                        {
                            "content_type": "image/png",
                            "url": "https://bad.invalid/private.png",
                            "file": "/private.png",
                        },
                    ]
                }
            ],
        }
        with (
            patch.object(rich, "_read_local", side_effect=AssertionError),
            patch("socket.socket", side_effect=AssertionError),
        ):
            rows = rich.snapshot([], raw)
            self.assertEqual(values(rows), ["[聊天记录]", "audio", "image"])
            self.assertNotIn("private", str(rows))
            self.assertEqual(
                rich.snapshot(["发出"], raw, outgoing=True),
                [{"type": "text", "text": "发出"}],
            )

    def test_limits_and_cycles(self):
        node = {"message_type": 102, "content": "一"}
        node["msg_elements"] = [node]
        self.assertLess(len(rich.snapshot([], node)), 20)
        raw = {
            "message_type": 101,
            "msg_elements": [{"content": "字" * 50000, "attachments": [IMAGE]}] * 10000,
        }
        rows = rich.snapshot([], raw)
        self.assertLessEqual(len(rows), 128)
        self.assertLessEqual(sum(len(r.get("text", "")) for r in rows), 32768)
        self.assertLessEqual(sum(r["type"] == "image" for r in rows), 32)

    def test_ordinary_chain(self):
        parts = [{"type": "at", "qq": "qq_official"}, "原文", {"type": "image"}]
        self.assertEqual(
            values(rich.snapshot(parts, {"content": " 原文 ", "attachments": [IMAGE]})),
            [" 原文 ", IMAGE["url"]],
        )
        self.assertEqual(
            values(
                rich.snapshot(
                    [{"type": "at", "qq": "all"}, "好"], {"content": "<@all>好"}
                )
            ),
            ["@全体成员", "好"],
        )


if __name__ == "__main__":
    unittest.main()
