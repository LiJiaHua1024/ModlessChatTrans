import os
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import modless_chat_trans.language_detector as ld
from modless_chat_trans.translator import TRADITIONAL_LANGUAGE_FALLBACKS


@dataclass
class FakeCandidate:
    label: str
    prob: float


@dataclass
class FakeDetection:
    label: str
    prob: float
    is_reliable: bool = True
    is_noise: bool = False
    is_romanized: bool = False
    top_k: tuple[FakeCandidate, ...] = ()


FAKE_LABELS = (
    "ara_Arab", "aze_Latn", "bel_Cyrl", "bul_Cyrl", "cat_Latn", "ces_Latn",
    "dan_Latn", "deu_Latn", "ell_Grek", "eng_Latn", "est_Latn", "fin_Latn",
    "fra_Latn", "heb_Hebr", "hin_Deva", "hun_Latn", "ind_Latn", "ita_Latn",
    "jpn_Jpan", "kaz_Cyrl", "kor_Hang", "lit_Latn", "lav_Latn", "mkd_Cyrl",
    "nld_Latn", "nno_Latn", "nob_Latn", "pol_Latn", "por_Latn", "ron_Latn",
    "rus_Cyrl", "rus_Latn", "slk_Latn", "slv_Latn", "sqi_Latn", "srp_Cyrl",
    "srp_Latn", "swa_Latn", "swe_Latn", "tha_Thai", "tur_Latn", "ukr_Cyrl",
    "und_Zyyy", "vie_Latn", "yue_Hant", "zho_Hans", "zho_Hant", "zho_Latn",
    "zxx_Zxxx",
)


class FakeDetector:
    def __init__(self, response: FakeDetection, labels=FAKE_LABELS):
        self.labels = tuple(labels)
        self._response = response
        self.calls: list[dict] = []

    def detect(self, text: str, *, mode: str = "auto", top_k: int = 5, candidates=None, priors=None):
        self.calls.append({
            "text": text,
            "mode": mode,
            "top_k": top_k,
            "candidates": list(candidates) if candidates is not None else None,
        })
        return self._response


class LanguageDetectorTests(unittest.TestCase):
    def setUp(self):
        ld._reset_detector_state_for_tests()

    def tearDown(self):
        ld._reset_detector_state_for_tests()

    def test_strip_format_codes(self):
        self.assertEqual(ld.strip_format_codes("  §6[MVP§c+§6] §fhello world  "), "[MVP+] hello world")
        self.assertEqual(ld.strip_format_codes("§a§l   "), "")

    def test_all_nine_providers_map_cleanly_with_noise_candidates(self):
        detector = FakeDetector(FakeDetection("eng_Latn", 0.95))
        for service, langs in TRADITIONAL_LANGUAGE_FALLBACKS.items():
            pmap = ld._get_provider_language_map(service, langs, detector)
            self.assertIn("zxx_Zxxx", pmap.candidates, f"{service} missing zxx_Zxxx")
            self.assertIn("und_Zyyy", pmap.candidates, f"{service} missing und_Zyyy")
            self.assertIn("eng_Latn", pmap.label_to_code, f"{service} missing eng_Latn")
            self.assertEqual(pmap.label_to_code["eng_Latn"], "en", f"{service} should prefer base 'en'")

        # DeepL must prefer base codes without regional suffixes for source_lang
        deepl_map = ld._get_provider_language_map("deepl", TRADITIONAL_LANGUAGE_FALLBACKS["deepl"], detector)
        self.assertEqual(deepl_map.label_to_code["eng_Latn"], "en")
        self.assertEqual(deepl_map.label_to_code["por_Latn"], "pt")
        self.assertEqual(deepl_map.label_to_code["zho_Hans"], "zh")
        self.assertEqual(deepl_map.label_to_code["zho_Hant"], "zh")

        # Bing has no bare 'zh' and distinguishes script codes
        bing_map = ld._get_provider_language_map("bing", TRADITIONAL_LANGUAGE_FALLBACKS["bing"], detector)
        self.assertEqual(bing_map.label_to_code["zho_Hans"], "zh-Hans")
        self.assertEqual(bing_map.label_to_code["zho_Hant"], "zh-Hant")
        self.assertEqual(bing_map.label_to_code["srp_Cyrl"], "sr-Cyrl")
        self.assertEqual(bing_map.label_to_code["srp_Latn"], "sr-Latn")
        self.assertEqual(bing_map.label_to_code["fra_Latn"], "fr")

        # Youdao & Sogou legacy zh-CHS / zh-CHT and Cantonese yue
        youdao_map = ld._get_provider_language_map("youdao", TRADITIONAL_LANGUAGE_FALLBACKS["youdao"], detector)
        self.assertEqual(youdao_map.label_to_code["zho_Hans"], "zh-CHS")
        self.assertEqual(youdao_map.label_to_code["zho_Hant"], "zh-CHT")
        self.assertEqual(youdao_map.label_to_code["yue_Hant"], "yue")

        sogou_map = ld._get_provider_language_map("sogou", TRADITIONAL_LANGUAGE_FALLBACKS["sogou"], detector)
        self.assertEqual(sogou_map.label_to_code["zho_Hans"], "zh-CHS")
        self.assertEqual(sogou_map.label_to_code["zho_Hant"], "zh-CHT")

        # Iflyrec maps Simplified Chinese to 'zh' (later normalized to 'cn' by _translate_iflyrec)
        ifly_map = ld._get_provider_language_map("iflyrec", TRADITIONAL_LANGUAGE_FALLBACKS["iflyrec"], detector)
        self.assertEqual(ifly_map.label_to_code["zho_Hans"], "zh")
        self.assertEqual(ifly_map.label_to_code["yue_Hant"], "yue")

    def test_high_confidence_detection_returns_explicit_provider_code(self):
        detector = FakeDetector(FakeDetection("jpn_Jpan", 0.96, is_reliable=True))
        res = ld.resolve_traditional_source_language(
            "§aこんにちは世界",
            service="Iflyrec",
            target_language="zh",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["iflyrec"],
            requires_explicit_source=True,
            detector=detector,
        )
        self.assertFalse(res.passthrough)
        self.assertEqual(res.source_language, "ja")
        self.assertEqual(res.reason, "detected")
        self.assertEqual(detector.calls[0]["text"], "こんにちは世界")

    def test_same_language_high_confidence_passes_through(self):
        detector = FakeDetector(FakeDetection("zho_Hans", 0.97, is_reliable=True))
        res = ld.resolve_traditional_source_language(
            "你好世界",
            service="Youdao",
            target_language="zh-CHS",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["youdao"],
            detector=detector,
        )
        self.assertTrue(res.passthrough)
        self.assertEqual(res.reason, "same_language")

    def test_traditional_chinese_to_simplified_chinese_is_not_skipped(self):
        detector = FakeDetector(FakeDetection("zho_Hant", 0.97, is_reliable=True))
        res = ld.resolve_traditional_source_language(
            "繁體中文測試",
            service="Bing",
            target_language="zh-Hans",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["bing"],
            detector=detector,
        )
        self.assertFalse(res.passthrough)
        self.assertEqual(res.source_language, "zh-Hant")

    def test_romanized_text_never_triggers_same_language_passthrough(self):
        detector = FakeDetector(
            FakeDetection(
                "zho_Latn", 0.99, is_reliable=True, is_romanized=True,
                top_k=(FakeCandidate("zho_Latn", 0.99), FakeCandidate("eng_Latn", 0.01)),
            )
        )
        res_native = ld.resolve_traditional_source_language(
            "ni hao",
            service="Google",
            target_language="zh",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["google"],
            requires_explicit_source=False,
            detector=detector,
        )
        self.assertFalse(res_native.passthrough)
        self.assertEqual(res_native.source_language, "auto")

        res_ifly = ld.resolve_traditional_source_language(
            "ni hao",
            service="Iflyrec",
            target_language="zh",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["iflyrec"],
            requires_explicit_source=True,
            detector=detector,
        )
        self.assertFalse(res_ifly.passthrough)
        self.assertEqual(res_ifly.source_language, "en")

    def test_low_confidence_and_noise_fallback_behavior(self):
        low_det = FakeDetector(
            FakeDetection(
                "fra_Latn", 0.42, is_reliable=False,
                top_k=(FakeCandidate("fra_Latn", 0.42), FakeCandidate("eng_Latn", 0.35)),
            )
        )
        # Native-auto service falls back to "auto"
        res_google = ld.resolve_traditional_source_language(
            "bonjour?",
            service="Google",
            target_language="zh",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["google"],
            requires_explicit_source=False,
            detector=low_det,
        )
        self.assertFalse(res_google.passthrough)
        self.assertEqual(res_google.source_language, "auto")
        self.assertEqual(res_google.reason, "fallback_native_auto")

        # Iflyrec picks top non-noise non-target candidate
        res_ifly = ld.resolve_traditional_source_language(
            "bonjour?",
            service="Iflyrec",
            target_language="zh",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["iflyrec"],
            requires_explicit_source=True,
            detector=low_det,
        )
        self.assertFalse(res_ifly.passthrough)
        self.assertEqual(res_ifly.source_language, "fr")
        self.assertEqual(res_ifly.reason, "fallback_explicit_top_k")

        # High-confidence noise on Iflyrec passes through instead of failing or wasting API call
        noise_det = FakeDetector(
            FakeDetection("zxx_Zxxx", 0.99, is_reliable=False, is_noise=True)
        )
        res_noise = ld.resolve_traditional_source_language(
            "asdfghjkl",
            service="Iflyrec",
            target_language="zh",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["iflyrec"],
            requires_explicit_source=True,
            detector=noise_det,
        )
        self.assertTrue(res_noise.passthrough)
        self.assertEqual(res_noise.reason, "high_confidence_noise")

    def test_empty_after_stripping_format_codes_passes_through(self):
        res = ld.resolve_traditional_source_language(
            "§a§l  ",
            service="Iflyrec",
            target_language="zh",
            supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["iflyrec"],
            requires_explicit_source=True,
            detector=FakeDetector(FakeDetection("eng_Latn", 0.99)),
        )
        self.assertTrue(res.passthrough)
        self.assertEqual(res.reason, "empty_after_strip")

    def test_unavailable_detector_gracefully_degrades_or_raises_for_iflyrec(self):
        with mock.patch.object(ld, "LECT_AVAILABLE", False):
            res_google = ld.resolve_traditional_source_language(
                "hello",
                service="Google",
                target_language="zh",
                supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["google"],
                requires_explicit_source=False,
            )
            self.assertFalse(res_google.passthrough)
            self.assertEqual(res_google.source_language, "auto")
            self.assertEqual(res_google.reason, "detector_not_ready")

            with self.assertRaisesRegex(RuntimeError, "lect"):
                ld.resolve_traditional_source_language(
                    "hello",
                    service="Iflyrec",
                    target_language="zh",
                    supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS["iflyrec"],
                    requires_explicit_source=True,
                )

    def test_real_lect_end_to_end_when_bundle_available(self):
        if not ld.LECT_AVAILABLE:
            self.skipTest("lect package not installed")
        import lect

        # Avoid network access in unit tests: only run when a local model bundle is present.
        model_path = None
        env_path = os.environ.get("LECT_MODEL_PATH")
        candidates = [
            Path(env_path) if env_path else None,
            lect.cache_dir() / "lect_v05.lect",
        ]
        for cand in candidates:
            if cand and cand.is_file():
                model_path = cand
                break
        if model_path is None:
            self.skipTest("local lect_v05.lect bundle not found (skipping offline)")

        real_detector = lect.Detector(model_path=model_path, auto_download=False)

        cases = [
            ("Iflyrec", "Hello everyone, nice game!", "zh", True, "en", False),
            ("Iflyrec", "こんにちは、よろしくお願いします", "zh", True, "ja", False),
            ("Iflyrec", "Привет, кто говорит по-русски?", "zh", True, "ru", False),
            ("Iflyrec", "你好，大家一起玩吧", "zh", True, "zh", True),
            ("Iflyrec", "asdfghjkl", "zh", True, "auto", True),
            ("DeepL", "Hello world, how are you?", "zh-Hans", False, "en", False),
            ("DeepL", "Nie mam bloków na moście", "zh-Hans", False, "pl", False),
            ("Youdao", "你好世界，今天天气真好", "en", False, "zh-CHS", False),
            ("Bing", "こんにちは、元気ですか", "zh-Hans", False, "ja", False),
        ]
        for service, text, target, explicit, expected_src, expected_pt in cases:
            res = ld.resolve_traditional_source_language(
                text,
                service=service,
                target_language=target,
                supported_languages=TRADITIONAL_LANGUAGE_FALLBACKS[service.lower()],
                requires_explicit_source=explicit,
                detector=real_detector,
            )
            self.assertEqual(res.passthrough, expected_pt, f"{service} {text!r} -> {res}")
            if not expected_pt:
                self.assertEqual(res.source_language, expected_src, f"{service} {text!r} -> {res}")

        # Real lect end-to-end check on inspect_message_for_skip:
        # 1) Keyboard mashing -> discard; 2) MC acronyms (und_Zyyy) -> never discarded;
        # 3) Same-language Chinese -> passthrough with TTS enabled; 4) Stylized target -> fail-open.
        self.assertEqual(
            ld.inspect_message_for_skip("asdfghjkl", "Simplified Chinese", detector=real_detector).action,
            "discard",
        )
        for legit in ("gg", "wp", "afk", "brb", "idk", "thx", "wtf", "lol", "2v1", "1hp", "nehter", "bridghe [ls"):
            dec = ld.inspect_message_for_skip(legit, "Simplified Chinese", detector=real_detector)
            self.assertNotEqual(dec.action, "discard", f"Legitimate MC chat {legit!r} was discarded: {dec}")

        cn_dec = ld.inspect_message_for_skip("你好，大家一起玩吧", "简体中文", detector=real_detector)
        self.assertEqual(cn_dec.action, "passthrough")
        self.assertFalse(cn_dec.skip_tts)
        self.assertEqual(cn_dec.reason, "same_language")

        stylized_dec = ld.inspect_message_for_skip("你好，大家一起玩吧", "东北话", detector=real_detector)
        self.assertEqual(stylized_dec.action, "translate")

    def test_resolve_target_language_labels_exact_and_fail_open(self):
        self.assertEqual(ld.resolve_target_language_labels("Simplified Chinese", FAKE_LABELS), frozenset({"zho_Hans"}))
        self.assertEqual(ld.resolve_target_language_labels("Chinese (Simplified)", FAKE_LABELS), frozenset({"zho_Hans"}))
        self.assertEqual(ld.resolve_target_language_labels("简体中文", FAKE_LABELS), frozenset({"zho_Hans"}))
        self.assertEqual(ld.resolve_target_language_labels("zh-CHS", FAKE_LABELS), frozenset({"zho_Hans"}))
        self.assertEqual(ld.resolve_target_language_labels("Traditional Chinese", FAKE_LABELS), frozenset({"zho_Hant"}))
        self.assertEqual(ld.resolve_target_language_labels("繁体中文", FAKE_LABELS), frozenset({"zho_Hant"}))
        self.assertEqual(ld.resolve_target_language_labels("中文", FAKE_LABELS), frozenset({"zho_Hans", "zho_Hant"}))
        self.assertEqual(ld.resolve_target_language_labels("English", FAKE_LABELS), frozenset({"eng_Latn"}))
        self.assertEqual(ld.resolve_target_language_labels("美式英语", FAKE_LABELS), frozenset({"eng_Latn"}))
        self.assertEqual(ld.resolve_target_language_labels("日本語", FAKE_LABELS), frozenset({"jpn_Jpan"}))
        self.assertEqual(ld.resolve_target_language_labels("한국어", FAKE_LABELS), frozenset({"kor_Hang"}))
        self.assertEqual(ld.resolve_target_language_labels("Русский", FAKE_LABELS), frozenset({"rus_Cyrl"}))

        # Stylized / bilingual / free-form instructions must fail-open (empty set)
        for freeform in ("东北话", "文言文", "中英双语", "简体中文（保留英文术语）", "", "auto"):
            self.assertEqual(
                ld.resolve_target_language_labels(freeform, FAKE_LABELS),
                frozenset(),
                f"Expected fail-open empty set for {freeform!r}",
            )

    def test_inspect_message_for_skip_dispositions(self):
        # Pure URL -> passthrough, skip_tts=True (does not even invoke detector)
        fake_det = FakeDetector(FakeDetection("eng_Latn", 0.99))
        for url in ("https://discord.gg/abc123", "www.example.com/test", "discord.gg/mc"):
            dec = ld.inspect_message_for_skip(url, "Simplified Chinese", detector=fake_det)
            self.assertEqual(dec.action, "passthrough", url)
            self.assertTrue(dec.skip_tts, url)
            self.assertEqual(dec.reason, "pure_url")
        self.assertEqual(len(fake_det.calls), 0)

        # Pure coordinates / numbers -> passthrough, skip_tts=False (normal TTS)
        for coord in ("123 -64 456", "-1024 72 305", "666", "0, 64, 0"):
            dec = ld.inspect_message_for_skip(coord, "Simplified Chinese", detector=fake_det)
            self.assertEqual(dec.action, "passthrough", coord)
            self.assertFalse(dec.skip_tts, coord)
            self.assertEqual(dec.reason, "pure_number_or_coord")
        self.assertEqual(len(fake_det.calls), 0)

        # Kaomoji & pure symbols -> passthrough, skip_tts=True
        for kaomoji in ("(╯°□°）╯︵ ┻━┻", "¯\\_(ツ)_/¯", "(´・ω・`)", "QAQ", "OwO", "^_^", ":)", "???", "<3", "o7"):
            dec = ld.inspect_message_for_skip(kaomoji, "Simplified Chinese", detector=fake_det)
            self.assertEqual(dec.action, "passthrough", kaomoji)
            self.assertTrue(dec.skip_tts, kaomoji)
            self.assertEqual(dec.reason, "kaomoji_or_symbols")
        self.assertEqual(len(fake_det.calls), 0)

        # Keyboard mash (zxx_Zxxx >= 0.85, has letters, non-URL) -> discard
        mash_det = FakeDetector(FakeDetection("zxx_Zxxx", 0.96, is_reliable=False, is_noise=True))
        dec_mash = ld.inspect_message_for_skip("asdfghjkl", "Simplified Chinese", detector=mash_det)
        self.assertEqual(dec_mash.action, "discard")
        self.assertTrue(dec_mash.skip_tts)
        self.assertEqual(dec_mash.reason, "keyboard_mash")

        # und_Zyyy acronym (gg / afk) -> MUST translate, never discard
        und_det = FakeDetector(FakeDetection("und_Zyyy", 0.99, is_reliable=False, is_noise=True))
        dec_und = ld.inspect_message_for_skip("afk", "Simplified Chinese", detector=und_det)
        self.assertEqual(dec_und.action, "translate")

        # Same-language high confidence -> passthrough, skip_tts=False
        same_det = FakeDetector(FakeDetection("zho_Hans", 0.98, is_reliable=True))
        dec_same = ld.inspect_message_for_skip("你好世界", "Simplified Chinese", detector=same_det)
        self.assertEqual(dec_same.action, "passthrough")
        self.assertFalse(dec_same.skip_tts)
        self.assertEqual(dec_same.reason, "same_language")

        # Romanized Chinese -> NOT skipped
        rom_det = FakeDetector(FakeDetection("zho_Latn", 0.99, is_reliable=True, is_romanized=True))
        dec_rom = ld.inspect_message_for_skip("ni bie da wo", "Simplified Chinese", detector=rom_det)
        self.assertEqual(dec_rom.action, "translate")

        # Disabled switches -> never invoke detector, always translate
        dec_off = ld.inspect_message_for_skip(
            "https://discord.gg/abc", "Simplified Chinese",
            skip_same_language=False, filter_non_linguistic=False, detector=fake_det,
        )
        self.assertEqual(dec_off.action, "translate")
        self.assertEqual(len(fake_det.calls), 0)


if __name__ == "__main__":
    unittest.main()
