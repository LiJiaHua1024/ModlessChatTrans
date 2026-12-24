import unittest
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from modless_chat_trans import message_processor as processor
from modless_chat_trans.config import load_default_v3_config
from modless_chat_trans.language_detector import MessageFilterDecision
from modless_chat_trans.log_monitor import OrderedProcessor
from modless_chat_trans.translator import MessageType


class MessageFilteringTests(unittest.TestCase):
    def setUp(self):
        self.cache = {}
        self.translator = Mock()
        self.translator.translate_with_context.return_value = {"result": "translated", "usage": None}
        self.translator.translate_with_profanity.return_value = {"result": "rage-translated", "usage": None}

        self.orig_skip_same = processor.skip_same_language
        self.orig_filter_non_ling = processor.filter_non_linguistic
        processor.skip_same_language = True
        processor.filter_non_linguistic = True

        self.patchers = [
            patch.object(processor, "cache", self.cache),
            patch.object(processor, "match_and_translate", return_value=None),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        processor.skip_same_language = self.orig_skip_same
        processor.filter_non_linguistic = self.orig_filter_non_ling

    def test_default_config_enables_both_capture_filters(self):
        cfg = load_default_v3_config()
        self.assertTrue(cfg.message_capture.skip_same_language)
        self.assertTrue(cfg.message_capture.filter_non_linguistic)

    def test_glossary_match_takes_precedence_over_skip_filter(self):
        msg = processor.PreparedMessage("Steve", "o7", MessageType.PLAYER, core_name="Steve")
        with (
            patch.object(processor, "match_and_translate", return_value="致敬"),
            patch.object(processor, "inspect_message_for_skip") as mock_inspect,
        ):
            name, translated, info = processor.translate_prepared(
                msg, self.translator, "", "Simplified Chinese"
            )
        self.assertEqual((name, translated), ("Steve", "致敬"))
        self.assertTrue(info.get("glossary_match"))
        mock_inspect.assert_not_called()

    def test_send_and_rage_messages_bypass_capture_filters(self):
        send_msg = processor.PreparedMessage("", "https://example.com", MessageType.SEND)
        with patch.object(processor, "inspect_message_for_skip") as mock_inspect:
            processor.translate_prepared(send_msg, self.translator, "", "English")
            processor.translate_prepared(send_msg, self.translator, "", "English", rage_mode=True)
        mock_inspect.assert_not_called()

    def test_same_language_and_non_linguistic_decisions_in_translate_prepared(self):
        msg = processor.PreparedMessage("Steve", "你好世界", MessageType.PLAYER, core_name="Steve")

        # Same-language passthrough: no API call, no cache write, TTS allowed
        with patch.object(
            processor,
            "inspect_message_for_skip",
            return_value=MessageFilterDecision("passthrough", skip_tts=False, reason="same_language"),
        ):
            name, translated, info = processor.translate_prepared(
                msg, self.translator, "", "Simplified Chinese"
            )
        self.assertEqual((name, translated), ("Steve", "你好世界"))
        self.assertTrue(info.get("skipped_translation"))
        self.assertFalse(info.get("skip_tts", False))
        self.translator.translate_with_context.assert_not_called()
        self.assertEqual(len(self.cache), 0)

        # Keyboard mash discard: empty output, discarded flag set, no API call
        with patch.object(
            processor,
            "inspect_message_for_skip",
            return_value=MessageFilterDecision("discard", skip_tts=True, reason="keyboard_mash"),
        ):
            name, translated, info = processor.translate_prepared(
                msg, self.translator, "", "Simplified Chinese"
            )
        self.assertEqual((name, translated), ("", ""))
        self.assertTrue(info.get("discarded"))
        self.translator.translate_with_context.assert_not_called()

    def test_ordered_processor_honors_discard_and_skip_tts(self):
        tts = Mock()
        tts.enabled = True
        op = OrderedProcessor(
            Queue(),
            translator=self.translator,
            source_language="",
            target_language="Simplified Chinese",
            tts_engine=tts,
        )
        prepared = processor.PreparedMessage("Steve", "test", MessageType.PLAYER, core_name="Steve")

        # 1) Discarded keyboard mash -> clear slot, no TTS
        with (
            patch("modless_chat_trans.web_display.fill_slot") as mock_fill,
            patch(
                "modless_chat_trans.message_processor.translate_prepared",
                return_value=("", "", {"discarded": True, "filter_reason": "keyboard_mash", "skip_tts": True}),
            ),
        ):
            op._translate_and_fill(prepared, 1, "")
        mock_fill.assert_called_once()
        self.assertEqual(mock_fill.call_args.args[:3], (1, "", ""))
        tts.enqueue.assert_not_called()

        # 2) Pure URL / kaomoji -> display original, NO TTS
        with (
            patch("modless_chat_trans.web_display.fill_slot") as mock_fill,
            patch(
                "modless_chat_trans.message_processor.translate_prepared",
                return_value=("Steve", "https://discord.gg/x", {"skipped_translation": True, "skip_tts": True}),
            ),
        ):
            op._translate_and_fill(prepared, 2, "")
        mock_fill.assert_called_once()
        self.assertEqual(mock_fill.call_args.args[:3], (2, "Steve", "https://discord.gg/x"))
        tts.enqueue.assert_not_called()

        # 3) Pure coordinates / same-language -> display original AND enqueue TTS
        with (
            patch("modless_chat_trans.web_display.fill_slot") as mock_fill,
            patch(
                "modless_chat_trans.message_processor.translate_prepared",
                return_value=("Steve", "123 -64 456", {"skipped_translation": True, "filter_reason": "pure_number_or_coord"}),
            ),
        ):
            op._translate_and_fill(prepared, 3, "")
        mock_fill.assert_called_once()
        self.assertEqual(mock_fill.call_args.args[:3], (3, "Steve", "123 -64 456"))
        tts.enqueue.assert_called_once_with("Steve", "123 -64 456", "Simplified Chinese")


if __name__ == "__main__":
    unittest.main()
