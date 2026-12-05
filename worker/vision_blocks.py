"""Multi-block subtitle recognition through a vision-capable chat model.

The bundled OCR engine can only read one language well and loses entire blocks
when recognition fails (common with Japanese kana).  This mode samples the video
and asks a vision model for *every* visible subtitle block with its position and
translation, so several people speaking at once keep separate cues.
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import numpy as np
from PIL import Image

from worker.core import Cancelled, frames, probe, file_fingerprint, check_cues
from worker.dynamic import write_dynamic_ass  # re-exported for callers

MODE = 'dynamic'
VERSION = 'vision-blocks-v1'
DEFAULT_INTERVAL = 1.0
MAX_WIDTH = 1600

PROMPT = (
    '找出画面中所有字幕文本块。可能有多个人同时说话、字幕出现在不同位置。'
    '对每个文本块给出归一化坐标（0-1，相对整幅画面，x/y 为左上角，w/h 为宽高）与译文。'
    '只返回 JSON：{"blocks":[{"box":[x,y,w,h],"text":"原文","chinese":"简体中文译文"}]}。'
    '忽略装饰性文字、水印、按钮、界面标签；没有字幕就返回空数组。'
)


def _config(project):
    return {**{'baseUrl': '', 'model': '', 'glossary': ''}, **project.data.get('translation', {})}


def request_blocks(image, config, key, timeout=90, prompt=None, single=False):
    base = (config.get('baseUrl') or '').rstrip('/')
    model = (config.get('model') or '').strip()
    parsed = urlparse(base)
    if not base or not model or parsed.scheme not in ('http', 'https'):
        raise ValueError('视觉多块识别需要已配置的兼容图像 API 与模型名称。')
    if not key and parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('视觉多块识别需要 API 密钥，请在翻译设置中配置。')

    picture = Image.fromarray(image).convert('RGB')
    if picture.width > MAX_WIDTH:
        picture = picture.resize((MAX_WIDTH, round(picture.height * MAX_WIDTH / picture.width)), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    picture.save(buffer, format='JPEG', quality=90)

    payload = {'model': model, 'messages': [
        {'role': 'system', 'content': '你是字幕识别与翻译器，只输出 JSON。'},
        {'role': 'user', 'content': [
            {'type': 'text', 'text': prompt or PROMPT},
            {'type': 'image_url', 'image_url': {
                'url': 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode(),
                'detail': 'high'}}]}],
        'stream': False, 'response_format': {'type': 'json_object'}}
    if parsed.hostname == 'api.deepseek.com' and model.startswith('deepseek-'):
        payload['thinking'] = {'type': 'disabled'}
    headers = {'Content-Type': 'application/json'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    request = urllib.request.Request(base + '/chat/completions', data=json.dumps(payload).encode(), headers=headers)
    opening = urllib.request.build_opener(urllib.request.ProxyHandler({})) if parsed.hostname in ('localhost', '127.0.0.1', '::1') else urllib.request.build_opener()
    try:
        with opening.open(request, timeout=timeout) as response:
            body = json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'视觉模型返回 HTTP {exc.code}，请检查模型与权限。') from None
    except (urllib.error.URLError, TimeoutError):
        raise RuntimeError('无法连接视觉模型或响应超时。') from None
    content = body['choices'][0]['message']['content']
    value = json.loads(re.sub(r'^```(?:json)?\s*|\s*```$', '', content.strip()))
    if isinstance(value, list):
        value = {'blocks': value}
    if not value.get('blocks') and value.get('text'):
        # Single-crop prompt: the model answers with one {"text","chinese"} pair.
        value = {'blocks': [{'box': [0., 0., 1., 1.], 'text': value.get('text'),
                             'chinese': value.get('chinese')}]}
    blocks = []
    for block in value.get('blocks') or []:
        if not isinstance(block, dict):
            continue
        box = block.get('box')
        text = str(block.get('text') or '').strip()
        chinese = str(block.get('chinese') or '').strip()
        if not isinstance(box, list) or len(box) != 4 or not text or not chinese:
            continue
        try:
            x, y, w, h = (float(v) for v in box)
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (x, y, w, h)):
            continue
        x = min(max(x, 0.), .99); y = min(max(y, 0.), .99)
        w = min(max(w, .01), 1. - x); h = min(max(h, .01), 1. - y)
        blocks.append({'box': [x, y, w, h], 'text': text, 'chinese': chinese})
    return blocks


SINGLE_PROMPT = (
    '这是一条字幕的截图。转录其中的原文，并翻译成简体中文。'
    '只返回 JSON：{"text":"原文","chinese":"简体中文译文"}。看不清时两项都返回空字符串。'
)


def request_block(image, config, key, timeout=90):
    """Read one subtitle crop; cheaper and more accurate than a full frame."""
    for _ in range(2):
        blocks = request_blocks(image, config, key, timeout=timeout, prompt=SINGLE_PROMPT, single=True)
        if blocks:
            block = max(blocks, key=lambda item: len(item['text']))
            if block['text']:
                return block['text'], block['chinese']
    return '', ''


def _iou(a, b):
    ax0, ay0, ax1, ay1 = a[0], a[1], a[0] + a[2], a[1] + a[3]
    bx0, by0, bx1, by1 = b[0], b[1], b[0] + b[2], b[1] + b[3]
    inter = max(0., min(ax1, bx1) - max(ax0, bx0)) * max(0., min(ay1, by1) - max(ay0, by0))
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.


def _similar(a, b):
    from difflib import SequenceMatcher
    a, b = ' '.join(a.split()).casefold(), ' '.join(b.split()).casefold()
    if not a or not b:
        return 0.
    if a == b or a in b or b in a:
        return .95
    return SequenceMatcher(None, a, b).ratio()


class BlockTracker:
    """Keeps one event per visible text block across samples."""

    def __init__(self, interval, gap_factor=1.6):
        self.interval = interval
        self.gap = interval * gap_factor
        self.active = []
        self.closed = []

    def observe(self, at, blocks):
        used = set()
        for event in self.active:
            best, score = None, 0.
            for index, block in enumerate(blocks):
                if index in used:
                    continue
                overlap = _iou(event['box'], block['box'])
                text = _similar(event['text'], block['text'])
                # A different sentence must not hijack an existing event just
                # because the boxes overlap; require text agreement, or a very
                # close box with at least partial text agreement.
                if not ((text >= .6 and overlap >= .1) or (overlap >= .5 and text >= .35)):
                    continue
                value = overlap * .4 + text * .6
                if value > score:
                    best, score = index, value
            if best is None:
                continue
            used.add(best)
            block = blocks[best]
            event['box'] = block['box']
            event['text'] = block['text']
            event['chinese'] = block['chinese']
            event['last'] = at
            event['hits'] += 1
        for index, block in enumerate(blocks):
            if index in used:
                continue
            if any(_iou(event['box'], block['box']) > .55 for event in self.active if event['last'] >= at - self.gap):
                continue
            self.active.append({'box': block['box'], 'text': block['text'], 'chinese': block['chinese'],
                                'start': at, 'last': at, 'hits': 1})
        self._expire(at)

    def _expire(self, at):
        keep = []
        for event in self.active:
            if at - event['last'] > self.gap:
                self.closed.append(event)
            else:
                keep.append(event)
        self.active = keep

    def finish(self, end):
        self.closed.extend(self.active)
        self.active = []
        return self.closed


def _cue(event, end, interval):
    start = max(0., event['start'] - interval * .35)
    stop = min(end, event['last'] + interval * .6)
    if stop - start < .5:
        stop = start + .5
    box = event['box']
    pad_x, pad_y = .014, .012
    # The model's box is tight around the glyphs; grow it to at least one
    # comfortable line height per reported line so the cover hides every line.
    lines = max(1, len([line for line in event['text'].splitlines() if line.strip()]))
    centre_y = box[1] + box[3] / 2
    height = max(box[3] * 1.3, .056 * lines)
    y = min(max(0., centre_y - height / 2), 1. - height)
    x = min(max(0., box[0] - pad_x), 1.)
    w = min(1. - x, box[2] + pad_x * 2); h = min(1. - y, height)
    return {'id': str(uuid.uuid4()), 'start': round(start, 3), 'end': round(min(stop, end), 3),
            'source': event['text'], 'translation': event['chinese'],
            'confidence': 1., 'box': [x, y, w, h], 'screenshot': '',
            'issues': [], 'translation_status': 'translated', 'translation_source': 'vision',
            'recognition_mode': MODE, 'recognition_issue': '', 'evidence': {},
            'first_seen': round(start, 3), 'disappeared_at': round(min(stop, end), 3),
            'visible_intervals': [[round(start, 3), round(min(stop, end), 3)]],
            'cover_intervals': [[round(start, 3), round(min(stop, end), 3)]],
            'dynamic_verified': True, 'ignored': False, 'manual': False}


def scan_vision(project, emit=lambda value: None, cancel=None, start=0., end=None, key=''):
    data = project.data
    meta = probe(data['meta']['path'])
    fingerprint = file_fingerprint(meta['path'])
    if data.get('fingerprint_version') == 1 and fingerprint != data['fingerprint']:
        raise ValueError('原视频内容已经变化，请创建新项目。')
    end = min(meta['duration'], end if end is not None else meta['duration'])
    if not 0 <= start < end:
        raise ValueError('试处理区间无效。')
    config = _config(project)
    interval = float((data.get('dynamic') or {}).get('interval') or DEFAULT_INTERVAL)
    interval = max(.4, min(3., interval))
    cancel = cancel or threading.Event()

    overlaps = lambda cue: cue.get('first_seen', cue['start']) < end and cue.get('disappeared_at', cue['end']) > start
    if any(cue.get('manual') and overlaps(cue) for cue in data['cues']):
        raise ValueError('该时间段含人工校对事件，请缩小范围或创建新项目。')

    key_hash = __import__('hashlib').sha256(json.dumps([fingerprint, config.get('baseUrl'), config.get('model'),
                                                        VERSION, interval, start, end], sort_keys=True).encode()).hexdigest()
    checkpoint = data.get('scan') or {}
    if checkpoint.get('key') == key_hash and checkpoint.get('status') == 'complete' and key:
        emit({'stage': 'scan', 'status': 'cached', 'time': end, 'total': end,
              'message': '视觉多块识别结果已缓存。'})
        return project.snapshot()

    data['cues'] = [cue for cue in data['cues'] if not overlaps(cue)]
    checkpoint = {'key': key_hash, 'status': 'running', 'cursor': start, 'calls': 0,
                  'mode': MODE, 'version': VERSION, 'interval': interval}
    data['scan'] = checkpoint
    project.save(history=True)

    tracker = BlockTracker(interval)
    started = saved = time.monotonic()
    workers = max(1, min(8, int(os.environ.get('STUDIO_VISION_WORKERS') or 4)))
    pending = deque()
    pool = ThreadPoolExecutor(max_workers=workers)

    def consume(at, blocks):
        checkpoint['calls'] += 1
        tracker.observe(at, blocks)
        checkpoint['cursor'] = at
        if time.monotonic() - saved >= 1.2:
            project.save()
            emit({'stage': 'scan', 'status': 'running', 'time': at, 'total': end,
                  'count': len(tracker.closed) + len(tracker.active),
                  'message': f'视觉多块识别：已找到 {len(tracker.closed) + len(tracker.active)} 条字幕'})
            return True
        return False

    try:
        for at, image in frames(meta['path'], start, end, interval, meta):
            if cancel.is_set():
                raise Cancelled()
            pending.append((at, pool.submit(request_blocks, image, config, key)))
            while len(pending) > workers:
                done_at, future = pending.popleft()
                if consume(done_at, future.result()):
                    saved = time.monotonic()
        while pending:
            done_at, future = pending.popleft()
            if consume(done_at, future.result()):
                saved = time.monotonic()
        events = tracker.finish(end)
        cues = [_cue(event, end, interval) for event in events]
        cues.sort(key=lambda cue: (cue['start'], cue['box'][1], cue['box'][0]))
        check_cues(cues, data['style'], config.get('glossary', ''))
        data['cues'] = sorted(data['cues'] + cues, key=lambda cue: (cue['start'], cue['box'][1], cue['box'][0]))
        checkpoint.update(status='complete', cursor=end, elapsed=time.monotonic() - started)
        project.save()
        return project.snapshot()
    except Cancelled:
        checkpoint['status'] = 'cancelled'
        project.save()
        raise
    except Exception:
        checkpoint['status'] = 'failed'
        project.save()
        raise
