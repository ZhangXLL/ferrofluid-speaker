"""I3 final-answer rendering. No model, TTS, network or credential lookup."""
from dataclasses import dataclass
import hashlib
import re
import unicodedata
from .agent_adapter import AgentError, Event


class SpeechError(AgentError):
    def __init__(self, code):
        super().__init__(code, 'speech')


@dataclass(frozen=True)
class Span:
    source_start: int
    source_end: int
    speech_start: int
    speech_end: int
    kind: str


@dataclass(frozen=True)
class Segment:
    index: int
    text: str
    speech_start: int
    speech_end: int
    source_start: int
    source_end: int


@dataclass(frozen=True)
class Answer:
    run_id: str
    original: str
    spoken: str
    spans: tuple
    segments: tuple
    source_sha256: str
    spoken_sha256: str
    authoritative_result: bool = False


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


# Only committed public final text enters here. Recognizers are extra guards,
# not a claim to detect every possible secret in arbitrary prose.
_SPECIAL = re.compile(
    r'(?P<reasoning><(?:think|analysis)>[\s\S]*?</(?:think|analysis)>)'
    r'|(?P<code>(?:^|\n)[ \t]*~~~[\s\S]*?(?:\n[ \t]*~~~[^\n]*|\Z))'
    r'|(?P<backtick_code>(?:^|\n)[ \t]*\x60{3}[\s\S]*?(?:\n[ \t]*\x60{3}[^\n]*|\Z))'
    r'|(?P<url>https?://[^\s<>\u3002\uff0c\uff01\uff1f]+)'
    r'|(?P<inline>\x60[^\x60\n]+\x60)'
    r'|(?P<stack>Traceback \(most recent call last\):[^\n]*(?:\n[^\n]+)*)'
    r'|(?P<markup>^[ \t]*(?:#{1,6}[ \t]+|[-*+][ \t]+|\d+[.)][ \t]+)|\*\*|__)', re.M)
_SECRET = re.compile(r'(?i)\bBearer\s+\S+|\bsk-[A-Za-z0-9_-]{8,}|\b(?:api[_ -]?key|api[_ -]?secret|password|token)\s*[:=]\s*\S+')


def _clusters(text):
    """Keep combining marks, variation selectors and ZWJ sequences together."""
    at = 0
    regional=0
    for i, char in enumerate(text):
        is_regional=0x1f1e6 <= ord(char) <= 0x1f1ff
        paired=is_regional and regional%2==1
        if i and not (unicodedata.combining(char) or unicodedata.category(char) in ('Mc','Me')
                      or char in ('\ufe0f', '\ufe0e', '\u200d')
                      or text[i-1] == '\u200d' or 0x1f3fb <= ord(char) <= 0x1f3ff or paired):
            yield at, i
            at = i
        regional=regional+1 if is_regional else 0
    if text:
        yield at, len(text)


def render(run_id, text, *, segment_bytes=192, source_bytes=16384, rendered_bytes=24576):
    if (not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', run_id)
            or type(segment_bytes) is not int or not 32 <= segment_bytes <= 192
            or not isinstance(text, str) or not text.strip()):
        raise SpeechError('speech_input_invalid')
    try:
        size = len(text.encode('utf-8'))
    except UnicodeError:
        raise SpeechError('speech_utf8_invalid') from None
    if size > source_bytes:
        raise SpeechError('speech_source_limit_full_answer_retained_upstream')
    if any(ord(c) < 32 and c not in '\n\r\t' or unicodedata.category(c)=='Cf' and c!='\u200d' for c in text):
        raise SpeechError('speech_control_character')
    parts, spans, spoken_at = [], [], 0

    def add(start, end, value, kind):
        nonlocal spoken_at
        value = value.replace('\r', ' ').replace('\n', '。').replace('\t', ' ')
        if _SECRET.search(value):
            raise SpeechError('speech_sensitive_content_refused')
        parts.append(value)
        spans.append(Span(start, end, spoken_at, spoken_at+len(value), kind))
        spoken_at += len(value)

    at = 0
    for match in _SPECIAL.finditer(text):
        if match.start() > at:
            add(at, match.start(), text[at:match.start()], 'text')
        kind = match.lastgroup
        value = {'reasoning': '', 'code': '代码内容已保留在文字答案中。',
                 'backtick_code': '代码内容已保留在文字答案中。',
                 'url': '链接已保留在文字答案中。', 'inline': '代码已保留在文字答案中。',
                 'stack': '诊断详情保留在文字记录中。', 'markup': ''}[kind]
        add(match.start(), match.end(), value, kind)
        at = match.end()
    if at < len(text):
        add(at, len(text), text[at:], 'text')
    spoken = ''.join(parts)
    if re.search(r'<(?:think|analysis)>',spoken,re.I):
        raise SpeechError('speech_unclosed_private_block')
    if not spoken.strip():
        raise SpeechError('speech_no_public_text')
    if len(spoken.encode()) > rendered_bytes:
        raise SpeechError('speech_render_limit_no_truncation')
    bounds = list(_clusters(spoken))
    segments, position, cursor = [], 0, 0
    while position < len(spoken):
        end, byte_count, preferred = position, 0, None
        j = cursor
        while j < len(bounds):
            start, stop = bounds[j]
            width = len(spoken[start:stop].encode())
            if byte_count + width > segment_bytes:
                break
            byte_count += width
            end = stop
            char = spoken[stop-1]
            decimal = char == '.' and stop > 1 and stop < len(spoken) and spoken[stop-2].isdigit() and spoken[stop].isdigit()
            if char in '。！？!?；;，, \t' or char == '.' and not decimal:
                preferred = stop
            j += 1
        if end == position:
            raise SpeechError('speech_unicode_cluster_too_large')
        if end < len(spoken) and preferred and preferred > position:
            end = preferred
        touched = [s for s in spans if s.speech_end > position and s.speech_start < end]
        # Plain text keeps one-codepoint offsets; replacements map to their
        # complete original range. Offsets are Unicode codepoints, not bytes.
        def source_range(span):
            if span.kind=='text' and span.source_end-span.source_start==span.speech_end-span.speech_start:
                return (span.source_start+max(position,span.speech_start)-span.speech_start,
                        span.source_start+min(end,span.speech_end)-span.speech_start)
            return span.source_start,span.source_end
        ranges=[source_range(s) for s in touched]
        segments.append(Segment(len(segments), spoken[position:end], position, end,
                                min(s[0] for s in ranges), max(s[1] for s in ranges)))
        position = end
        while cursor < len(bounds) and bounds[cursor][1] <= position:
            cursor += 1
    return Answer(run_id, text, spoken, tuple(spans), tuple(segments), digest(text), digest(spoken))


def from_completed(event):
    """Public committed final only. Device facts use authoritative templates."""
    if (not isinstance(event, Event) or event.kind != 'completed'
            or event.data.get('truncated') is not False):
        raise SpeechError('speech_committed_final_required')
    results = event.data.get('device_results', [])
    if not isinstance(results, list) or any(not isinstance(r, dict) for r in results):
        raise SpeechError('speech_result_contract_invalid')
    device = [r for r in results if r.get('status') != 'ok']
    answer = render(event.run_id, event.data.get('text'))
    if not device:
        return answer
    if len(device) != 1:
        raise SpeechError('speech_multiple_device_results_refused')
    result = device[0]
    if result.get('physical_state') != 'unknown' or result.get('retryable') is not False:
        raise SpeechError('speech_result_contract_invalid')
    status = result.get('status')
    if status == 'acknowledged':
        public = '已发送一次切换指令，请确认设备状态。' if result.get('action') == 'toggle' else '音乐命令已获执行端确认，实际播放状态请观察。'
    elif status == 'unknown':
        public = '执行结果未知，请先核对设备，不会自动重发。'
    elif status == 'awaiting_confirmation':
        public = '设备只能切换，不能保证开或关。是否发送一次切换指令？请说确认或取消。'
    elif status == 'dry_run':
        public = '本次只是设备操作提议，未发送指令。'
    elif status in ('clarify', 'rejected'):
        public = '请明确一个设备和一个操作，本次未获执行确认。'
    else:
        raise SpeechError('speech_result_contract_invalid')
    safe = render(event.run_id, public)
    return Answer(event.run_id, answer.original, safe.spoken,
                  (Span(0, len(answer.original), 0, len(safe.spoken), 'authoritative_device_result'),),
                  tuple(Segment(s.index,s.text,s.speech_start,s.speech_end,0,len(answer.original)) for s in safe.segments),
                  answer.source_sha256, safe.spoken_sha256, True)
