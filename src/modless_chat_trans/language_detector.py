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
from dataclasses import dataclass
from typing import Any, Sequence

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
# - 同语种直返与高置信噪声透传采用 0.90 保守高阈值，宁可多翻一条也不误跳外语
TRADITIONAL_AUTO_CONFIDENCE_THRESHOLD = 0.65
SAME_LANGUAGE_PASSTHROUGH_THRESHOLD = 0.90
NOISE_PASSTHROUGH_THRESHOLD = 0.90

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

    if is_noise and prob >= NOISE_PASSTHROUGH_THRESHOLD:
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
