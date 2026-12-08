"""F3 음성 인식(STT) 대체 엔진 — Cohere Transcribe 2.0 (transformers).

선택 엔진(cfg.stt_engine == "cohere")일 때 runner 가 faster-whisper 대신 호출한다.
산출 계약은 transcribe.transcribe 와 같다: ``(list[Segment], language)``.
차이: Cohere 는 단어 타임스탬프를 직접 내므로 Segment.words 가 **이미 채워진 채** 나온다.
align 단계는 words 가 빈 세그먼트만 wav2vec2 로 정렬한다(align.py 참조).

실측(2026-12-08, RTX 4060 8GB, 한국어 회의): 14분 17초·2h32m 279초(Whisper 대비 약 5배),
최대 VRAM 5.1GB, 같은 pyannote 결과로 화자 배정 시 Whisper 경로와 96.7% 일치.

장시간 처리 설계:
- 오디오를 약 5분 창으로 나눠 처리(창 안에서 모델이 35초 청크로 다시 나눔). 창 경계는
  고정 시각이 아니라 경계 직전 20초 안의 **가장 조용한 지점**에서 자른다(단어 잘림 방지).
- 창 단위 단어 정렬이 실패하거나 일부 단어가 정렬되지 않으면(실측: 2h32m 중 5분 창 2개가
  통째로 실패, 재실행 시 정상 → 비결정적), 그 창만 30초 하위 창으로 다시 인식한다.
  하위 창도 정렬에 실패하면 텍스트만 가진 세그먼트(words=[])로 남겨 wav2vec2 가 정렬한다.
  → 어떤 경우에도 **인식된 텍스트는 버리지 않는다**.

주의:
- transformers 정식 릴리스 전 모델이라 git 커밋 고정판이 필요하다(requirements.txt).
- transformers 의 허브 커널(liger 등)은 Windows 에 없는 triton 을 요구 → use_kernels=False.
- 언어 자동 감지 시 감지 결과를 돌려주지 않으므로, 회의 언어는 지정(기본 ko)을 권장.

무거운 import(``transformers``·``torch``·``soundfile``)는 함수 내부 lazy import.
"""

from __future__ import annotations

import logging
import os
import re

from ..config import AppConfig
from ..schemas import JobStage, Segment, Word

# Hugging Face 허브 텔레메트리 차단(MeetScribe '외부 전송 0' 원칙, diarize.py 와 같은 취지).
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

logger = logging.getLogger(__name__)

MODEL_ID = "CohereLabs/cohere-transcribe-2.0"
SUPPORTED_LANGUAGES = frozenset(
    {"ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"}
)

_SR = 16000
_WINDOW_SEC = 300.0  # 주 창 길이(약 5분)
_FALLBACK_WINDOW_SEC = 30.0  # 정렬 실패 창 재처리용 하위 창(모델 청크 35초 이하)
_CUT_SEARCH_SEC = 20.0  # 경계 직전 이 범위에서 가장 조용한 지점을 찾음
_CUT_SEARCH_SEC_SMALL = 5.0  # 하위 창용 탐색 범위

# 세그먼트 묶기 규칙(자막·회의록 가독성 기준)
_GAP_BREAK_SEC = 0.8  # 단어 사이 쉼이 이 이상이면 끊음
_SENTENCE_MIN_SEC = 2.0  # 문장부호로 끝나고 이 길이 이상이면 끊음
_MAX_SEG_SEC = 20.0  # 한 세그먼트 최대 길이
_SENTENCE_END = re.compile(r"[.?!。？！]$")


def transcribe(
    wav_path: str,
    cfg: AppConfig,
    progress=None,
    should_cancel=None,
) -> tuple[list[Segment], str]:
    """WAV 를 Cohere 로 인식해 (세그먼트 목록, 언어) 를 반환한다.

    Returns:
        (segments, language). 정렬 성공 구간의 세그먼트는 words 가 채워져 있고,
        정렬 실패 구간은 words=[] (align 단계가 wav2vec2 로 보완).
    """
    from .runner import PipelineCancelled  # lazy: 순환 import 회피

    language = (cfg.language or "").strip() or None
    if language is not None and language not in SUPPORTED_LANGUAGES:
        raise RuntimeError(
            f"Cohere 엔진은 '{language}' 언어를 지원하지 않습니다"
            f"(지원: {', '.join(sorted(SUPPORTED_LANGUAGES))}). Whisper 엔진을 사용하세요."
        )

    if progress:
        progress(JobStage.TRANSCRIBE, 0.0, "음성 인식 시작(Cohere)")

    audio = _load_wav(wav_path)
    total_sec = len(audio) / _SR
    model, processor = _load_model(cfg)
    try:
        segments: list[Segment] = []
        windows = _split_windows(audio, _WINDOW_SEC, _CUT_SEARCH_SEC)
        for wi, (a, b) in enumerate(windows):
            if should_cancel is not None and should_cancel():
                raise PipelineCancelled("사용자 취소")
            segments.extend(
                _transcribe_window(model, processor, audio, a, b, language, should_cancel)
            )
            if progress and total_sec > 0:
                done = b / _SR
                progress(
                    JobStage.TRANSCRIBE,
                    min(0.99, done / total_sec),
                    f"인식 중 {done:.0f}s / {total_sec:.0f}s",
                )
    finally:
        # 참조 해제(실제 cuda 캐시 비우기는 runner 가 단계 종료 후 일괄 수행).
        del model

    n_text_only = sum(1 for s in segments if not s.words)
    if n_text_only:
        logger.info("Cohere 단어 정렬 실패 세그먼트 %d개 → wav2vec2 정렬로 보완 예정", n_text_only)
    if progress:
        progress(JobStage.TRANSCRIBE, 1.0, f"음성 인식 완료({len(segments)}개 세그먼트)")
    # 언어 자동 감지 시 Cohere 는 감지 결과를 주지 않는다 → 정렬 단계용으로 ko 를 기본값으로 둔다.
    return segments, language or "ko"


# ─────────────────────────────────────────────────────────────
# 내부
# ─────────────────────────────────────────────────────────────
def _load_wav(wav_path: str):
    """16kHz mono WAV(preprocess 산출)를 float32 numpy 배열로 읽는다."""
    import numpy as np
    import soundfile as sf

    data, sr = sf.read(wav_path, dtype="float32", always_2d=False)
    if getattr(data, "ndim", 1) > 1:
        data = data.mean(axis=1)
    if sr != _SR:
        # preprocess 가 항상 16k 로 만들지만 방어적으로 확인.
        raise RuntimeError(f"Cohere 입력은 16kHz 여야 합니다(현재 {sr}Hz)")
    return np.ascontiguousarray(data, dtype=np.float32)


def _load_model(cfg: AppConfig):
    """Cohere 모델·프로세서를 로드한다(가중치는 cfg.cache_dir 에 캐시)."""
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    device = cfg.torch_device
    dtype = torch.bfloat16 if device == "cuda" else torch.float32
    logger.info("Cohere 모델 로드: %s device=%s dtype=%s", MODEL_ID, device, dtype)
    processor = AutoProcessor.from_pretrained(MODEL_ID, cache_dir=str(cfg.cache_dir))
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        MODEL_ID,
        cache_dir=str(cfg.cache_dir),
        dtype=dtype,
        use_kernels=False,  # 허브 커널은 triton 필요(Windows 미지원)
    )
    # device_map 은 accelerate 의존성을 요구하므로 쓰지 않고 직접 옮긴다.
    model.to(device)
    model.eval()
    return model, processor


def _split_windows(audio, window_sec: float, search_sec: float) -> list[tuple[int, int]]:
    """오디오를 약 window_sec 길이 창으로 나눈다. 경계는 직전 search_sec 안의 가장 조용한 지점."""
    import numpy as np

    n = len(audio)
    win = int(window_sec * _SR)
    search = int(search_sec * _SR)
    frame = int(0.1 * _SR)  # 0.1초 프레임 RMS
    out: list[tuple[int, int]] = []
    start = 0
    while start < n:
        target = start + win
        if target >= n:
            out.append((start, n))
            break
        lo = max(start + win // 2, target - search)
        seg = audio[lo:target]
        k = len(seg) // frame
        if k >= 1:
            rms = np.sqrt((seg[: k * frame].reshape(k, frame) ** 2).mean(axis=1))
            cut = lo + int(rms.argmin()) * frame + frame // 2
        else:
            cut = target
        out.append((start, cut))
        start = cut
    return out


def _run_model(model, processor, chunk, language):
    """창 1개 인식 + 단어 정렬. (텍스트, 단어목록[창 기준 초] 또는 None) 반환.

    단어목록이 None 이면 정렬 실패(또는 일부 단어 미정렬) — 호출자가 폴백 처리.
    """
    import torch

    inputs = processor.apply_transcription_request(chunk, language=language).to(
        model.device, dtype=model.dtype
    )
    with torch.inference_mode():
        out = model.generate(**inputs, return_alignment_logits=True)
    texts = processor.decode(
        out.sequences, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"]
    )
    text = (texts[0] if texts else "").strip()
    if not text:
        return "", []
    try:
        ts = processor.align_word_timestamps(
            texts,
            out.alignment_logits,
            inputs["attention_mask"],
            language=language or "ko",
            audio_chunk_index=inputs["audio_chunk_index"],
        )[0]
    except Exception as exc:  # noqa: BLE001 — 정렬 실패는 폴백으로 처리
        logger.warning("Cohere 단어 정렬 예외: %s", exc)
        return text, None
    if ts.get("unaligned_words") or ts.get("alignment_error"):
        # 미정렬 단어는 chunks 에서 빠지므로 그대로 쓰면 텍스트가 사라진다 → 폴백.
        return text, None
    words = [
        (str(w["text"]), float(w["timestamp"][0]), float(w["timestamp"][1]))
        for w in ts.get("chunks", [])
        if w.get("timestamp") and w["timestamp"][0] is not None
    ]
    return text, words


def _transcribe_window(model, processor, audio, a: int, b: int, language, should_cancel):
    """주 창 처리. 정렬 실패 시 30초 하위 창으로 재처리한다."""
    from .runner import PipelineCancelled

    text, words = _run_model(model, processor, audio[a:b], language)
    off = a / _SR
    if words is not None:
        return _words_to_segments(words, off)

    logger.info("Cohere 창 %.0f~%.0fs 정렬 실패 → 30초 하위 창으로 재처리", off, b / _SR)
    segs: list[Segment] = []
    for sa, sb in _split_windows(audio[a:b], _FALLBACK_WINDOW_SEC, _CUT_SEARCH_SEC_SMALL):
        if should_cancel is not None and should_cancel():
            raise PipelineCancelled("사용자 취소")
        sub_off = (a + sa) / _SR
        stext, swords = _run_model(model, processor, audio[a + sa : a + sb], language)
        if swords is not None:
            segs.extend(_words_to_segments(swords, sub_off))
        elif stext:
            # 하위 창도 실패 → 텍스트만 보존(정렬은 wav2vec2 가 보완).
            segs.append(
                Segment(start=sub_off, end=(a + sb) / _SR, text=stext, speaker=None, words=[])
            )
    return segs


def _words_to_segments(words, offset: float) -> list[Segment]:
    """(단어, 시작, 끝) 목록을 쉼·문장부호·최대길이 기준으로 세그먼트로 묶는다."""
    segs: list[Segment] = []
    cur: list[Word] = []

    def flush():
        if cur:
            segs.append(
                Segment(
                    start=cur[0].start,
                    end=cur[-1].end,
                    text=" ".join(w.word for w in cur),
                    speaker=None,
                    words=list(cur),
                )
            )

    for text, s, e in words:
        w = Word(word=text, start=round(s + offset, 3), end=round(e + offset, 3))
        if cur:
            gap = w.start - cur[-1].end
            dur = cur[-1].end - cur[0].start
            if (
                gap >= _GAP_BREAK_SEC
                or (_SENTENCE_END.search(cur[-1].word) and dur >= _SENTENCE_MIN_SEC)
                or (w.end - cur[0].start) > _MAX_SEG_SEC
            ):
                flush()
                cur = []
        cur.append(w)
    flush()
    return segs
