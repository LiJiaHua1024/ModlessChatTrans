# Copyright (C) 2026 LiJiaHua1024
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""基于 lect 的本地语种识别与传统翻译源语言适配层。

职责边界：
- 懒探测与后台线程预加载 `lect`（不拖慢程序启动，未安装或未就绪时优雅降级）
- 剥离 Minecraft 格式化代码（`§.`），避免色码污染短句识别特征
- 在目标传统翻译服务商支持的语种闭集内做语种判定，并映射回合法源语言码
- 保留对同语种直返与无原生 `auto` 服务（Iflyrec 付费 API）的兜底逻辑
"""

from __future__ import annotations

import importlib.util
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal, Sequence

from modless_chat_trans.logger import logger

# 剥离 Minecraft 格式化代码（与 message_processor / message_classifier 保持一致）
_RE_FORMAT_CODE = re.compile(r"§.")

# 噪声 / 弃权特殊标签（加入 candidates 闭集以保留噪声弃权能力）
_NOISE_LABELS: tuple[str, ...] = ("zxx_Zxxx", "und_Zyyy")
_NOISE_LABEL_SET: frozenset[str] = frozenset(_NOISE_LABELS)

# 非标准 BCP-47 遗留码补充映射（Youdao/Sogou 的 zh-CHS/zh-CHT、Iflyrec 的 cn）
_EXTRA_CODE_TO_LABELS: dict[str, tuple[str, ...]] = {
    "zh-chs": ("zho_Hans",),
    "zh_chs": ("zho_Hans",),
    "zh-cht": ("zho_Hant",),
    "zh_cht": ("zho_Hant",),
    "cn": ("zho_Hans",),
}

# 判定阈值：
# - 闭集约束下已排除服务商不支持的语种，0.65 兼顾短句召回率与准确度
# - 传统翻译同语种直返与 Iflyrec 纯噪声直返采用 0.90 保守高阈值
# - 全局捕获流水线（含 LLM）同语种跳过采用 0.92 极保守阈值，宁可多翻也不误跳外语
# - 键盘乱敲丢弃仅认 zxx_Zxxx（绝不含 und_Zyyy），0.85 在 105 条 MC 聊天实测误杀率 0%
TRADITIONAL_AUTO_CONFIDENCE_THRESHOLD = 0.65
SAME_LANGUAGE_PASSTHROUGH_THRESHOLD = 0.90
NOISE_PASSTHROUGH_THRESHOLD = 0.90
GLOBAL_SAME_LANGUAGE_SKIP_THRESHOLD = 0.92
KEYBOARD_MASH_DISCARD_THRESHOLD = 0.85

# 文本形态预筛正则（纯 CPU，微秒级，用于区分 URL / 坐标数字 / 颜文字与符号）
_RE_LANG_NAME_SEP = re.compile(r"[\s()（）\[\]【】,/_\-–—·•]+")
_RE_URL_TOKEN = re.compile(
    r"^(?:https?://\S+|www\.[^\s.]+\.\S+|"
    r"(?:discord\.gg|youtu\.be|b23\.tv|t\.co|bit\.ly|github\.com|bilibili\.com|youtube\.com)/\S+)$",
    re.IGNORECASE,
)
_RE_CONTAINS_URL = re.compile(r"https?://\S+|www\.[^\s.]+\.\S+", re.IGNORECASE)
_RE_COORD_ALLOWED_EXTRA = frozenset(" \t+-.,/:()[]~%°'")

# 常见整条纯颜文字/表情符号（仅当整条消息完全等于该项时命中，避免误伤正文词汇）
_EXACT_EMOTICONS: frozenset[str] = frozenset({
    "qaq", "owo", "uwu", "qwq", "awa", "twt", "tat", "ovo", "orz", "otz",
    "o/", "o7", "xd", "t_t", "t.t", "q_q", "q.q", "^_^", "^-^", "^o^",
    "=_=", "-_-", ">_<", ">.<", "o_o", "o.o", "0_0", "@_@", "*_*", "+_+",
    ":)", ":(", ":d", ":p", ":o", ":3", ":/", ":\\", ":|", ":'(",
    ";)", ";p", ";d", ";-;", "d:", "x3", "<3", "</3", ">:)", ">:(",
})

# 全语种静态精确映射表（覆盖 lect 全部 ~95 语种的英文名、简/繁体中文名及常见自称）。
# 配合 LabelResolver（负责全部 ISO 639-1/3 与 BCP-47 码），严格整串匹配、不做子串启发式：
# 遇到「东北话」「文言文」「中英双语」等自由风格目标时故意不命中（fail-open 正常翻译）。
_LANGUAGE_NAME_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # 中文与粤语（严格区分简/繁/通用中文）
    (("zho_Hans",), (
        "simplified chinese", "chinese simplified", "zh hans", "zh cn", "zh sg", "zh chs",
        "简体中文", "简中", "簡體中文", "简体", "简体汉语", "中文简体", "普通话", "簡体字",
        "중국어 간체", "chino simplificado", "chinois simplifie", "chinois simplifié",
    )),
    (("zho_Hant",), (
        "traditional chinese", "chinese traditional", "zh hant", "zh tw", "zh hk", "zh cht",
        "繁体中文", "繁中", "繁體中文", "繁体", "繁體", "正体中文", "正體中文", "中文繁体", "中文繁體",
        "繁体汉语", "繁體漢語", "繁体字", "繁體字", "중국어 번체",
    )),
    (("zho_Hans", "zho_Hant"), (
        "chinese", "mandarin", "mandarin chinese",
        "中文", "汉语", "漢語", "华语", "華語", "国语", "國語", "中国语", "中国語", "중국어",
    )),
    (("yue_Hant",), ("cantonese", "粤语", "粵語", "广东话", "廣東話", "白话", "白話")),
    # 常见国际服主力语种
    (("eng_Latn",), (
        "english", "american english", "british english", "us english", "uk english",
        "英语", "英語", "英文", "美式英语", "英式英语", "美式英語", "英式英語", "英語", "영어",
    )),
    (("jpn_Jpan",), ("japanese", "日语", "日語", "日文", "日本语", "日本語", "にほんご", "일본어")),
    (("kor_Hang",), ("korean", "韩语", "韓語", "韩文", "韓文", "朝鲜语", "朝鮮語", "한국어", "조선말")),
    (("rus_Cyrl",), ("russian", "俄语", "俄語", "俄文", "俄罗斯语", "俄羅斯語", "русский", "русский язык")),
    (("fra_Latn",), ("french", "法语", "法語", "法文", "français", "francais")),
    (("deu_Latn",), ("german", "德语", "德語", "德文", "deutsch")),
    (("spa_Latn",), ("spanish", "castilian", "西班牙语", "西班牙語", "西语", "西語", "español", "espanol")),
    (("por_Latn",), (
        "portuguese", "brazilian portuguese", "european portuguese",
        "葡萄牙语", "葡萄牙語", "葡语", "葡語", "巴西葡萄牙语", "巴西葡萄牙語", "português", "portugues",
    )),
    (("ita_Latn",), ("italian", "意大利语", "義大利語", "意语", "italiano")),
    (("nld_Latn",), ("dutch", "flemish", "荷兰语", "荷蘭語", "nederlands")),
    (("pol_Latn",), ("polish", "波兰语", "波蘭語", "polski")),
    (("tur_Latn",), ("turkish", "土耳其语", "土耳其語", "türkçe", "turkce")),
    (("ara_Arab",), ("arabic", "阿拉伯语", "阿拉伯語", "العربية")),
    (("vie_Latn",), ("vietnamese", "越南语", "越南語", "tiếng việt", "tieng viet")),
    (("tha_Thai",), ("thai", "泰语", "泰語", "ไทย", "ภาษาไทย")),
    (("ind_Latn",), ("indonesian", "bahasa indonesia", "印尼语", "印尼語", "印度尼西亚语", "印度尼西亞語")),
    (("msa_Latn",), ("malay", "bahasa melayu", "马来语", "馬來語")),
    (("tgl_Latn",), ("tagalog", "filipino", "他加禄语", "他加祿語", "菲律宾语", "菲律賓語")),
    (("ukr_Cyrl",), ("ukrainian", "乌克兰语", "烏克蘭語", "українська")),
    (("ces_Latn",), ("czech", "捷克语", "捷克語", "čeština", "cestina")),
    (("slk_Latn",), ("slovak", "斯洛伐克语", "斯洛伐克語", "slovenčina", "slovencina")),
    (("hun_Latn",), ("hungarian", "匈牙利语", "匈牙利語", "magyar")),
    (("ron_Latn",), ("romanian", "罗马尼亚语", "羅馬尼亞語", "română", "romana")),
    (("bul_Cyrl",), ("bulgarian", "保加利亚语", "保加利亞語", "български")),
    (("ell_Grek",), ("greek", "希腊语", "希臘語", "ελληνικά")),
    (("heb_Hebr",), ("hebrew", "希伯来语", "希伯來語", "עברית")),
    (("fas_Arab",), ("persian", "farsi", "波斯语", "波斯語", "فارسی")),
    (("hin_Deva",), ("hindi", "印地语", "印地語", "हिन्दी")),
    (("urd_Arab",), ("urdu", "乌尔都语", "烏爾都語", "اردو")),
    (("ben_Beng",), ("bengali", "bangla", "孟加拉语", "孟加拉語", "বাংলা")),
    (("swe_Latn",), ("swedish", "瑞典语", "瑞典語", "svenska")),
    (("dan_Latn",), ("danish", "丹麦语", "丹麥語", "dansk")),
    (("fin_Latn",), ("finnish", "芬兰语", "芬蘭語", "suomi")),
    (("nob_Latn", "nno_Latn"), ("norwegian", "挪威语", "挪威語", "norsk")),
    (("nob_Latn",), ("norwegian bokmal", "norwegian bokmål", "bokmal", "bokmål", "书面挪威语", "書面挪威語")),
    (("nno_Latn",), ("norwegian nynorsk", "nynorsk", "新挪威语", "新挪威語")),
    (("srp_Cyrl", "srp_Latn"), ("serbian", "塞尔维亚语", "塞爾維亞語", "српски", "srpski")),
    (("hrv_Latn",), ("croatian", "克罗地亚语", "克羅埃西亞語", "hrvatski")),
    (("bos_Latn",), ("bosnian", "波斯尼亚语", "波士尼亞語", "bosanski")),
    (("slv_Latn",), ("slovenian", "slovene", "斯洛文尼亚语", "斯洛維尼亞語", "slovenščina")),
    (("cat_Latn",), ("catalan", "加泰罗尼亚语", "加泰隆尼亞語", "català")),
    (("lit_Latn",), ("lithuanian", "立陶宛语", "立陶宛語", "lietuvių")),
    (("lav_Latn",), ("latvian", "拉脱维亚语", "拉脫維亞語", "latviešu")),
    (("est_Latn",), ("estonian", "爱沙尼亚语", "愛沙尼亞語", "eesti")),
    (("isl_Latn",), ("icelandic", "冰岛语", "冰島語", "íslenska")),
    (("gle_Latn",), ("irish", "爱尔兰语", "愛爾蘭語", "gaeilge")),
    (("cym_Latn",), ("welsh", "威尔士语", "威爾斯語", "cymraeg")),
    (("eus_Latn",), ("basque", "巴斯克语", "巴斯克語", "euskara")),
    (("glg_Latn",), ("galician", "加利西亚语", "加利西亞語", "galego")),
    (("sqi_Latn",), ("albanian", "阿尔巴尼亚语", "阿爾巴尼亞語", "shqip")),
    (("mkd_Cyrl",), ("macedonian", "马其顿语", "馬其頓語", "македонски")),
    (("bel_Cyrl",), ("belarusian", "白俄罗斯语", "白俄羅斯語", "беларуская")),
    (("kaz_Cyrl",), ("kazakh", "哈萨克语", "哈薩克語", "қазақша")),
    (("aze_Latn",), ("azerbaijani", "azeri", "阿塞拜疆语", "亞塞拜然語", "azərbaycan")),
    (("uzb_Latn",), ("uzbek", "乌兹别克语", "烏茲別克語", "o'zbek")),
    (("kat_Geor",), ("georgian", "格鲁吉亚语", "喬治亞語", "ქართული")),
    (("hye_Armn",), ("armenian", "亚美尼亚语", "亞美尼亞語", "հայերեն")),
    (("mon_Cyrl",), ("mongolian", "蒙古语", "蒙古語", "монгол")),
    (("khm_Khmr",), ("khmer", "cambodian", "高棉语", "高棉語", "ភាសាខ្មែរ")),
    (("lao_Laoo",), ("lao", "老挝语", "寮語", "ລາວ")),
    (("mya_Mymr",), ("burmese", "myanmar", "缅甸语", "緬甸語", "မြန်မာ")),
    (("nep_Deva",), ("nepali", "尼泊尔语", "尼泊爾語", "नेपाली")),
    (("sin_Sinh",), ("sinhala", "sinhalese", "僧伽罗语", "僧伽羅語", "සිංහල")),
    (("tam_Taml",), ("tamil", "泰米尔语", "坦米爾語", "தமிழ்")),
    (("tel_Telu",), ("telugu", "泰卢固语", "泰盧固語", "తెలుగు")),
    (("kan_Knda",), ("kannada", "卡纳达语", "坎那達語", "ಕನ್ನಡ")),
    (("mal_Mlym",), ("malayalam", "马拉雅拉姆语", "馬拉雅拉姆語", "മലയാളം")),
    (("mar_Deva",), ("marathi", "马拉地语", "馬拉地語", "मराठी")),
    (("guj_Gujr",), ("gujarati", "古吉拉特语", "古吉拉特語", "ગુજરાતી")),
    (("pan_Guru",), ("punjabi", "旁遮普语", "旁遮普語", "ਪੰਜਾਬੀ")),
    (("ori_Orya",), ("odia", "oriya", "奥里亚语", "奧里亞語", "ଓଡ଼ିଆ")),
    (("asm_Beng",), ("assamese", "阿萨姆语", "阿薩姆語", "অসমীয়া")),
    (("afr_Latn",), ("afrikaans", "南非荷兰语", "南非荷蘭語")),
    (("swa_Latn",), ("swahili", "斯瓦希里语", "史瓦希里語", "kiswahili")),
    (("amh_Ethi",), ("amharic", "阿姆哈拉语", "阿姆哈拉語", "አማርኛ")),
    (("som_Latn",), ("somali", "索马里语", "索馬利語", "soomaali")),
    (("hau_Latn",), ("hausa", "豪萨语", "豪薩語")),
    (("yor_Latn",), ("yoruba", "约鲁巴语", "約魯巴語", "èdè yorùbá")),
    (("zul_Latn",), ("zulu", "祖鲁语", "祖魯語", "isizulu")),
    (("xho_Latn",), ("xhosa", "科萨语", "科薩語", "isixhosa")),
    (("sna_Latn",), ("shona", "修纳语", "修納語")),
    (("sot_Latn",), ("southern sotho", "sesotho", "南索托语", "南索托語")),
    (("tsn_Latn",), ("tswana", "茨瓦纳语", "茨瓦納語")),
    (("tso_Latn",), ("tsonga", "聪加语", "聰加語")),
    (("nya_Latn",), ("nyanja", "chichewa", "齐切瓦语", "齊切瓦語")),
    (("lug_Latn",), ("ganda", "luganda", "卢干达语", "盧干達語")),
    (("jav_Latn",), ("javanese", "爪哇语", "爪哇語", "basa jawa")),
    (("ceb_Latn",), ("cebuano", "宿务语", "宿霧語")),
    (("mri_Latn",), ("maori", "māori", "毛利语", "毛利語")),
    (("mlt_Latn",), ("maltese", "马耳他语", "馬爾他語", "malti")),
    (("kur_Arab", "kur_Latn"), ("kurdish", "库尔德语", "庫德語")),
    (("epo_Latn",), ("esperanto", "世界语", "世界語")),
    (("lat_Latn",), ("latin", "拉丁语", "拉丁語")),
)


def _normalize_language_name(name: str) -> str:
    return _RE_LANG_NAME_SEP.sub(" ", (name or "").strip().lower()).strip()


_LANGUAGE_NAME_TO_LABELS: dict[str, tuple[str, ...]] = {}
for _labels, _aliases in _LANGUAGE_NAME_GROUPS:
    for _alias in _aliases:
        _LANGUAGE_NAME_TO_LABELS[_normalize_language_name(_alias)] = _labels

# 供 LLM 源/目标语言输入框 QCompleter 使用的常用标准语言名建议
LLM_LANGUAGE_SUGGESTIONS: tuple[str, ...] = (
    "Simplified Chinese", "Traditional Chinese", "English", "Japanese", "Korean",
    "Russian", "French", "German", "Spanish", "Portuguese", "Italian", "Dutch",
    "Polish", "Turkish", "Arabic", "Vietnamese", "Thai", "Indonesian", "Malay",
    "Ukrainian", "Czech", "Hungarian", "Swedish", "Cantonese",
    "简体中文", "繁体中文", "英语", "日语", "韩语", "俄语", "法语", "德语",
    "西班牙语", "葡萄牙语", "意大利语", "荷兰语", "波兰语", "土耳其语",
    "阿拉伯语", "越南语", "泰语", "印尼语", "粤语",
)

# 后台初始化失败后的冷却重试间隔（秒）
_RETRY_COOLDOWN_SECONDS = 60.0


def _dependency_available(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except (ImportError, ValueError):
        return False


LECT_AVAILABLE: bool = _dependency_available("lect")

_state_lock = threading.Lock()
_ready_event = threading.Event()
_detector: Any = None
_load_in_progress: bool = False
_last_error: str | None = None
_last_failure_at: float = 0.0

# 服务商闭集映射缓存：(id(detector_labels), service_lower, tuple(supported_languages)) -> _ProviderLanguageMap
_provider_map_cache: dict[tuple[tuple[str, ...], str, tuple[str, ...]], "_ProviderLanguageMap"] = {}
_provider_map_lock = threading.Lock()


@dataclass(frozen=True)
class SourceLanguageResolution:
    """传统翻译 `auto` 源语言解析结果。"""

    source_language: str
    passthrough: bool = False
    detected_label: str = ""
    confidence: float = 0.0
    reason: str = ""


@dataclass(frozen=True)
class MessageFilterDecision:
    """捕获消息的翻译前置决策：正常翻译、跳过翻译原文透传、或直接丢弃。"""

    action: Literal["translate", "passthrough", "discard"]
    skip_tts: bool = False
    reason: str = ""
    detected_label: str = ""
    confidence: float = 0.0


@dataclass(frozen=True)
class _ProviderLanguageMap:
    candidates: tuple[str, ...]
    label_to_code: dict[str, str]


def strip_format_codes(text: str) -> str:
    """移除 Minecraft 格式化代码并清理首尾空白。"""
    if not text:
        return ""
    return _RE_FORMAT_CODE.sub("", text).strip()


def _source_code_rank(code: str) -> tuple[int, int, str]:
    """反向映射优先级：优先无区域后缀的基础码（如 en/pt/zh），其次按长度与字典序确定性排序。"""
    has_subtag = 1 if ("-" in code or "_" in code) else 0
    return (has_subtag, len(code), code.lower())


def _build_resolver(labels: Sequence[str]):
    """基于检测器支持的标签集合构造别名解析器。"""
    from lect.aliases import LabelResolver

    return LabelResolver(labels)


def _resolve_code_to_labels(code: str, resolver, supported_label_set: frozenset[str]) -> list[str]:
    cleaned = (code or "").strip()
    if not cleaned:
        return []
    low = cleaned.lower()
    if low in _EXTRA_CODE_TO_LABELS:
        return [lbl for lbl in _EXTRA_CODE_TO_LABELS[low] if lbl in supported_label_set]
    return list(resolver.resolve_one(cleaned))


def _get_provider_language_map(
    service: str,
    supported_languages: Sequence[str],
    detector: Any,
) -> _ProviderLanguageMap:
    """构造并缓存某传统服务商的 (闭集候选列表, lect 标签 -> 服务商源语言码) 映射。"""
    service_lower = (service or "").strip().lower()
    clean_langs = tuple(
        code.strip()
        for code in supported_languages
        if code and code.strip().lower() != "auto"
    )
    detector_labels = tuple(getattr(detector, "labels", ()) or ())
    cache_key = (detector_labels, service_lower, clean_langs)

    with _provider_map_lock:
        cached = _provider_map_cache.get(cache_key)
        if cached is not None:
            return cached

    resolver = getattr(detector, "_resolver", None)
    if resolver is None:
        resolver = _build_resolver(detector_labels)
    supported_label_set = frozenset(detector_labels)

    label_to_codes: dict[str, list[str]] = {}
    ordered_candidates: list[str] = []
    seen_candidates: set[str] = set()

    for code in clean_langs:
        resolved = _resolve_code_to_labels(code, resolver, supported_label_set)
        for lbl in resolved:
            label_to_codes.setdefault(lbl, []).append(code)
            if lbl not in seen_candidates:
                seen_candidates.add(lbl)
                ordered_candidates.append(lbl)

    # 显式追加噪声/弃权标签，使闭集模式下依然可以拒识纯数字、符号与乱码
    for noise_lbl in _NOISE_LABELS:
        if noise_lbl in supported_label_set and noise_lbl not in seen_candidates:
            seen_candidates.add(noise_lbl)
            ordered_candidates.append(noise_lbl)

    label_to_code = {
        lbl: min(codes, key=_source_code_rank)
        for lbl, codes in label_to_codes.items()
    }

    result = _ProviderLanguageMap(
        candidates=tuple(ordered_candidates),
        label_to_code=label_to_code,
    )
    with _provider_map_lock:
        _provider_map_cache[cache_key] = result
    return result


def _load_detector_worker() -> None:
    global _detector, _load_in_progress, _last_error, _last_failure_at
    started = time.monotonic()
    try:
        import lect

        instance = lect.Detector(variant="default", mode="auto", auto_download=True)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        with _state_lock:
            _detector = instance
            _last_error = None
            _load_in_progress = False
            _ready_event.set()
        logger.info(
            f"[LanguageDetector] lect {getattr(lect, '__version__', '?')} initialized "
            f"in {elapsed_ms:.0f}ms ({instance.model_path})"
        )
    except Exception as exc:
        with _state_lock:
            _last_error = f"{type(exc).__name__}: {exc}"
            _last_failure_at = time.monotonic()
            _load_in_progress = False
            _ready_event.set()
        logger.warning(f"[LanguageDetector] Failed to initialize lect detector: {exc}")


def preload_language_detector() -> bool:
    """异步在后台守护线程初始化 lect 检测器（幂等、非阻塞）。"""
    global _load_in_progress

    if not LECT_AVAILABLE:
        _ready_event.set()
        return False

    with _state_lock:
        if _detector is not None:
            return True
        if _load_in_progress:
            return True
        if _last_error is not None and (time.monotonic() - _last_failure_at) < _RETRY_COOLDOWN_SECONDS:
            return False
        _load_in_progress = True
        _ready_event.clear()

    threading.Thread(
        target=_load_detector_worker,
        daemon=True,
        name="lect-detector-preload",
    ).start()
    return True


def get_detector_if_ready() -> Any | None:
    """非阻塞获取已就绪的检测器；若尚未加载则触发后台预加载并立即返回 None。"""
    if _detector is not None:
        return _detector
    if LECT_AVAILABLE:
        preload_language_detector()
    return _detector


def wait_for_detector(timeout: float) -> Any | None:
    """在指定超时内等待后台初始化完成并返回检测器实例。"""
    if _detector is not None:
        return _detector
    if not LECT_AVAILABLE:
        return None
    preload_language_detector()
    _ready_event.wait(timeout=max(0.0, float(timeout)))
    return _detector


def get_last_detector_error() -> str | None:
    """返回最近一次初始化错误信息（若无则返回 None）。"""
    with _state_lock:
        return _last_error


def _reset_detector_state_for_tests() -> None:
    """仅供单元测试重置模块级状态。"""
    global _detector, _load_in_progress, _last_error, _last_failure_at
    with _state_lock:
        _detector = None
        _load_in_progress = False
        _last_error = None
        _last_failure_at = 0.0
        _ready_event.clear()
    with _provider_map_lock:
        _provider_map_cache.clear()


def _fallback_explicit_source(
    detection: Any,
    provider_map: _ProviderLanguageMap,
    target_labels: frozenset[str],
    supported_languages: Sequence[str],
) -> str:
    """为强制要求显式源语言的服务（Iflyrec 付费 API）在低置信时挑选最合理的源语言兜底。"""
    for cand in getattr(detection, "top_k", ()) or ():
        lbl = getattr(cand, "label", "")
        if not lbl or lbl in _NOISE_LABEL_SET or lbl in target_labels:
            continue
        mapped = provider_map.label_to_code.get(lbl)
        if mapped:
            return mapped

    # 若 top_k 全被噪声或目标语种占满，优先回退英文（非目标语种时）或首个可用非目标语种
    if "eng_Latn" not in target_labels and "eng_Latn" in provider_map.label_to_code:
        return provider_map.label_to_code["eng_Latn"]
    for lbl, code in provider_map.label_to_code.items():
        if lbl not in target_labels:
            return code
    for code in supported_languages:
        cleaned = (code or "").strip()
        if cleaned and cleaned.lower() != "auto":
            return cleaned
    return "en"


def resolve_traditional_source_language(
    text: str,
    service: str,
    target_language: str,
    supported_languages: Sequence[str],
    *,
    requires_explicit_source: bool = False,
    wait_timeout: float = 0.0,
    detector: Any | None = None,
) -> SourceLanguageResolution:
    """将传统翻译的 `auto` 源语言解析为服务商可接受的具体语言码（或直返 / 回退 `auto`）。

    :param text: 待翻译原始文本（可含 Minecraft 格式码）
    :param service: 传统翻译服务名（如 "Iflyrec"、"DeepL"、"Youdao"）
    :param target_language: 目标语言码
    :param supported_languages: 该服务商支持的语言码列表
    :param requires_explicit_source: True 表示该服务商不接受 "auto"（如 Iflyrec 付费 API）
    :param wait_timeout: 当 `requires_explicit_source=True` 且检测器正在初始化时最多等待的秒数
    :param detector: 可选显式注入的检测器实例（主要用于单元测试）
    """
    clean_text = strip_format_codes(text)
    if not clean_text:
        return SourceLanguageResolution(
            source_language="auto",
            passthrough=True,
            reason="empty_after_strip",
        )

    active_detector = detector
    if active_detector is None:
        if requires_explicit_source:
            active_detector = wait_for_detector(wait_timeout)
        else:
            active_detector = get_detector_if_ready()

    if active_detector is None:
        if requires_explicit_source:
            detail = get_last_detector_error()
            if not LECT_AVAILABLE:
                raise RuntimeError(
                    f"{service} paid API requires local language detection (`lect`) when source language is 'auto', "
                    "or set an explicit source language."
                )
            reason_hint = f" ({detail})" if detail else ""
            raise RuntimeError(
                f"{service} paid API could not auto-detect source language because `lect` is not ready{reason_hint}. "
                "Please wait for the language model download or specify a source language explicitly."
            )
        return SourceLanguageResolution(
            source_language="auto",
            reason="detector_not_ready",
        )

    provider_map = _get_provider_language_map(service, supported_languages, active_detector)
    if not provider_map.label_to_code:
        if requires_explicit_source:
            raise ValueError(f"No resolvable languages available for traditional service '{service}'")
        return SourceLanguageResolution(
            source_language="auto",
            reason="empty_provider_map",
        )

    detector_labels = tuple(getattr(active_detector, "labels", ()) or ())
    resolver = getattr(active_detector, "_resolver", None) or _build_resolver(detector_labels)
    target_labels = frozenset(
        _resolve_code_to_labels(target_language, resolver, frozenset(detector_labels))
    )

    try:
        detection = active_detector.detect(
            clean_text,
            mode="auto",
            top_k=5,
            candidates=list(provider_map.candidates),
        )
    except Exception as exc:
        logger.warning(f"[LanguageDetector] Detection failed for {service}: {exc}")
        if requires_explicit_source:
            raise RuntimeError(
                f"{service} paid API auto language detection failed: {exc}"
            ) from exc
        return SourceLanguageResolution(
            source_language="auto",
            reason="detect_error",
        )

    label = str(getattr(detection, "label", "") or "")
    prob = float(getattr(detection, "prob", 0.0) or 0.0)
    is_reliable = bool(getattr(detection, "is_reliable", False))
    is_noise = bool(getattr(detection, "is_noise", False)) or (label in _NOISE_LABEL_SET)
    is_romanized = bool(getattr(detection, "is_romanized", False))

    logger.debug(
        f"[LanguageDetector] {service}: label={label} prob={prob:.3f} "
        f"reliable={is_reliable} noise={is_noise} romanized={is_romanized}"
    )

    # 1. 高置信同语种（非罗马化）→ 直接原样透传，免除冗余请求并规避 from==to 报错
    if (
        not is_noise
        and not is_romanized
        and is_reliable
        and prob >= SAME_LANGUAGE_PASSTHROUGH_THRESHOLD
        and label in target_labels
    ):
        return SourceLanguageResolution(
            source_language=provider_map.label_to_code.get(label, "auto"),
            passthrough=True,
            detected_label=label,
            confidence=prob,
            reason="same_language",
        )

    # 2. 高置信有效语种 → 映射为服务商显式源语言码
    if (
        not is_noise
        and not is_romanized
        and is_reliable
        and prob >= TRADITIONAL_AUTO_CONFIDENCE_THRESHOLD
    ):
        mapped = provider_map.label_to_code.get(label)
        if mapped:
            return SourceLanguageResolution(
                source_language=mapped,
                passthrough=False,
                detected_label=label,
                confidence=prob,
                reason="detected",
            )

    # 3. 低置信 / 噪声 / 罗马化处理：
    #    - 支持原生 auto 的服务回退服务端 auto，不强塞不可靠猜测
    #    - Iflyrec 付费 API 无原生 auto：高置信噪声直返，其余从 top_k 取非目标语种兜底
    if not requires_explicit_source:
        return SourceLanguageResolution(
            source_language="auto",
            passthrough=False,
            detected_label=label,
            confidence=prob,
            reason="fallback_native_auto",
        )

    if label == "zxx_Zxxx" and prob >= NOISE_PASSTHROUGH_THRESHOLD:
        return SourceLanguageResolution(
            source_language="auto",
            passthrough=True,
            detected_label=label,
            confidence=prob,
            reason="high_confidence_noise",
        )

    fallback_code = _fallback_explicit_source(
        detection, provider_map, target_labels, supported_languages
    )
    logger.debug(
        f"[LanguageDetector] {service}: low-confidence/noise fallback source={fallback_code!r} "
        f"(raw label={label}, prob={prob:.3f})"
    )
    return SourceLanguageResolution(
        source_language=fallback_code,
        passthrough=False,
        detected_label=label,
        confidence=prob,
        reason="fallback_explicit_top_k",
    )


def resolve_target_language_labels(
    target_language: str,
    supported_labels: Sequence[str] | None = None,
) -> frozenset[str]:
    """将自由填写或标准码形式的目标语言精确解析为 lect 标签集合。

    严格整串匹配（fail-open）：无法明确归属单一语种（例如「东北话」「文言文」「中英双语」等
    自定义风格目标）时返回空集，自动放行正常翻译。
    """
    raw = (target_language or "").strip()
    if not raw or raw.lower() == "auto":
        return frozenset()

    supported_set = frozenset(supported_labels) if supported_labels else None

    def _filter(labels: Sequence[str]) -> frozenset[str]:
        if supported_set is None:
            return frozenset(labels)
        return frozenset(lbl for lbl in labels if lbl in supported_set)

    # 1. 优先查非标准遗留码（zh-CHS / zh-CHT / cn）
    raw_low = raw.lower()
    if raw_low in _EXTRA_CODE_TO_LABELS:
        return _filter(_EXTRA_CODE_TO_LABELS[raw_low])

    # 2. 查静态全语种规范名表（覆盖中/英/自称与常见地区变体）
    norm = _normalize_language_name(raw)
    if norm in _LANGUAGE_NAME_TO_LABELS:
        return _filter(_LANGUAGE_NAME_TO_LABELS[norm])

    # 3. 尝试标准 ISO 639-1/3 与 BCP-47 解析（仅在 lect 可用且有标签集时）
    if supported_labels:
        try:
            resolver = _build_resolver(supported_labels)
            resolved = resolver.resolve_one(raw)
            if resolved:
                return _filter(resolved)
        except Exception:
            pass

    return frozenset()


def _has_letter(text: str) -> bool:
    return any(unicodedata.category(ch).startswith("L") for ch in text)


def _is_pure_url(text: str) -> bool:
    tokens = text.split()
    return bool(tokens) and all(_RE_URL_TOKEN.match(tok) is not None for tok in tokens)


def _is_pure_numbers_or_coords(text: str) -> bool:
    has_digit = False
    for ch in text:
        cat = unicodedata.category(ch)
        if cat.startswith("L"):
            return False
        if ch.isdigit():
            has_digit = True
            continue
        if ch in _RE_COORD_ALLOWED_EXTRA:
            continue
        return False
    return has_digit


def _is_kaomoji_or_pure_symbols(text: str) -> bool:
    """判断整条消息是否为纯标点/符号、经典 ASCII 表情或高符号占比的 Unicode 颜文字。"""
    if text.lower() in _EXACT_EMOTICONS:
        return True

    non_ws = [ch for ch in text if not ch.isspace()]
    if not non_ws:
        return False

    letter_count = 0
    digit_count = 0
    symbol_count = 0
    for ch in non_ws:
        cat = unicodedata.category(ch)
        if cat.startswith("L"):
            letter_count += 1
        elif cat.startswith("N"):
            digit_count += 1
        elif cat[0] in ("P", "S", "M"):
            symbol_count += 1

    # 没有任何字母与数字（例如 ??? / ... / ^_^ / :) / >:) / (╯°□°）╯︵ ┻━┻）
    if letter_count == 0 and digit_count == 0:
        return True

    # 复合 Unicode 颜文字：含大量符号且夹杂极少数装饰性字符（如 ¯\_(ツ)_/¯、(´・ω・`)）
    total = len(non_ws)
    if (
        digit_count == 0
        and symbol_count >= 2
        and letter_count <= 4
        and (symbol_count / total) >= 0.65
    ):
        return True

    return False


def inspect_message_for_skip(
    text: str,
    target_language: str,
    *,
    skip_same_language: bool = True,
    filter_non_linguistic: bool = True,
    detector: Any | None = None,
) -> MessageFilterDecision:
    """在发起翻译请求前判定消息是否应跳过翻译或直接丢弃（纯本地、永不阻塞）。

    处置策略：
    - 纯 URL：跳过翻译，原文显示，不进 TTS
    - 纯坐标/纯数字：跳过翻译，原文显示，正常 TTS
    - 颜文字/纯符号：跳过翻译，原文显示，不进 TTS
    - 键盘乱敲（`zxx_Zxxx` 且 `prob >= 0.85`，含字母且非 URL）：直接丢弃
    - 同语种（非罗马化且 `prob >= 0.92` 命中目标语言）：跳过翻译，原文显示，正常 TTS
    - 其余情况（含未就绪/目标语言未识别）：fail-open 正常翻译
    """
    if not skip_same_language and not filter_non_linguistic:
        return MessageFilterDecision(action="translate", reason="disabled")

    clean = strip_format_codes(text)
    if not clean:
        return MessageFilterDecision(action="translate", reason="empty")

    # 1. 微秒级确定性形态预筛（不依赖 lect，模型未就绪时也可即时生效）
    if filter_non_linguistic:
        if _is_pure_url(clean):
            return MessageFilterDecision(
                action="passthrough", skip_tts=True, reason="pure_url"
            )
        if _is_pure_numbers_or_coords(clean):
            return MessageFilterDecision(
                action="passthrough", skip_tts=False, reason="pure_number_or_coord"
            )
        if _is_kaomoji_or_pure_symbols(clean):
            return MessageFilterDecision(
                action="passthrough", skip_tts=True, reason="kaomoji_or_symbols"
            )

    # 2. 需要语种或乱敲判定时，非阻塞获取 lect 实例（未就绪立即 fail-open）
    active_detector = detector if detector is not None else get_detector_if_ready()
    if active_detector is None:
        return MessageFilterDecision(action="translate", reason="detector_not_ready")

    try:
        detection = active_detector.detect(clean, mode="auto", top_k=3)
    except Exception as exc:
        logger.warning(f"[LanguageDetector] Pre-filter detection failed: {exc}")
        return MessageFilterDecision(action="translate", reason="detect_error")

    label = str(getattr(detection, "label", "") or "")
    prob = float(getattr(detection, "prob", 0.0) or 0.0)
    is_reliable = bool(getattr(detection, "is_reliable", False))
    is_noise = bool(getattr(detection, "is_noise", False)) or (label in _NOISE_LABEL_SET)
    is_romanized = bool(getattr(detection, "is_romanized", False))

    # 3. 键盘乱敲判定：严格限定 zxx_Zxxx（绝不含 und_Zyyy，避免误杀 gg/afk/thx/lol）
    if (
        filter_non_linguistic
        and label == "zxx_Zxxx"
        and prob >= KEYBOARD_MASH_DISCARD_THRESHOLD
        and _has_letter(clean)
        and _RE_CONTAINS_URL.search(clean) is None
    ):
        logger.debug(
            f"[LanguageDetector] Discarding keyboard mash: label={label} prob={prob:.3f} text={clean[:40]!r}"
        )
        return MessageFilterDecision(
            action="discard",
            skip_tts=True,
            reason="keyboard_mash",
            detected_label=label,
            confidence=prob,
        )

    # 4. 高置信同语种判定（fail-open：目标语言不在精确表中时自动放行翻译）
    if skip_same_language and not is_noise and not is_romanized and is_reliable and prob >= GLOBAL_SAME_LANGUAGE_SKIP_THRESHOLD:
        detector_labels = tuple(getattr(active_detector, "labels", ()) or ())
        target_labels = resolve_target_language_labels(target_language, detector_labels or None)
        if target_labels and label in target_labels:
            logger.debug(
                f"[LanguageDetector] Skipping same-language translation: "
                f"label={label} prob={prob:.3f} target={target_language!r}"
            )
            return MessageFilterDecision(
                action="passthrough",
                skip_tts=False,
                reason="same_language",
                detected_label=label,
                confidence=prob,
            )

    return MessageFilterDecision(
        action="translate",
        reason="translate",
        detected_label=label,
        confidence=prob,
    )
