"""OCR-triggered vision scanning: pay only when the subtitle layout changes.

Sampling with the vision model on every tick is accurate but expensive.  The
local OCR already sees *where* text is, even when it cannot read it, so it can
answer the cheap question "did the subtitle layout change?".  The vision model
is then asked only at those moments, on the full frame, so multi-speaker frames
get every block with correct boxes and translations.

A one minute clip with six subtitle changes costs six calls instead of sixty,
while the accuracy stays the same as full-frame vision sampling.
"""
from __future__ import annotations

import hashlib
import threading
import time

from worker.core import Cancelled, VisionOCR, check_cues, file_fingerprint, frames, probe
from worker.vision_blocks import _cue, _similar, request_blocks

MODE = 'dynamic'
VERSION = 'hybrid-trigger-v1'
DEFAULT_INTERVAL = .5

MIN_CALL_GAP = 1.0     # never spend two calls closer together than this
MAX_CALL_GAP = 4.0     # back off this far when a call finds nothing new


def _units(box, aspect):
    x, y, w, h = box
    return x * aspect, y, w * aspect, h


def _same_row(a, b, aspect):
    ax, ay, aw, ah = _units(a, aspect)
    bx, by, bw, bh = _units(b, aspect)
    height = max(ah, bh)
    if abs((ay + ah / 2) - (by + bh / 2)) > .55 * height:
        return False
    return max(bx - (ax + aw), ax - (bx + bw), 0.) <= .9 * height


def _same_paragraph(a, b, aspect):
    ax, ay, aw, ah = _units(a, aspect)
    bx, by, bw, bh = _units(b, aspect)
    height = max(ah, bh)
    if max(by - (ay + ah), ay - (by + bh), 0.) > .7 * height:
        return False
    overlap = max(0., min(ax + aw, bx + bw) - max(ax, bx)) / max(1e-9, min(aw, bw))
    return overlap >= .5


def cluster_boxes(boxes, aspect):
    """Union boxes that visually belong to one subtitle block."""
    parent = list(range(len(boxes)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            if _same_row(boxes[i], boxes[j], aspect) or _same_paragraph(boxes[i], boxes[j], aspect):
                root_a, root_b = find(i), find(j)
                if root_a != root_b:
                    parent[root_b] = root_a
    groups = {}
    for index, box in enumerate(boxes):
        groups.setdefault(find(index), []).append(box)
    merged = []
    for group in groups.values():
        x0 = min(b[0] for b in group); y0 = min(b[1] for b in group)
        x1 = max(b[0] + b[2] for b in group); y1 = max(b[1] + b[3] for b in group)
        merged.append([x0, y0, x1 - x0, y1 - y0])
    return merged


def layout_changed(previous, current, tolerance=.02):
    """True when a block appears, disappears, or clearly moves.

    Consecutive OCR passes wobble by a pixel or two, so boxes are matched with a
    tolerance instead of being compared exactly.
    """
    if previous is None:
        return True
    if len(previous) != len(current):
        return True
    remaining = list(current)
    for old in previous:
        best, distance = None, 9e9
        for index, new in enumerate(remaining):
            delta = max(abs(old[k] - new[k]) for k in range(4))
            if delta < distance:
                best, distance = index, delta
        if best is None or distance > tolerance:
            return True
        remaining.pop(best)
    return False


def _union(a, b):
    x0 = min(a[0], b[0]); y0 = min(a[1], b[1])
    x1 = max(a[0] + a[2], b[0] + b[2]); y1 = max(a[1] + a[3], b[1] + b[3])
    return [x0, y0, x1 - x0, y1 - y0]


def _union_all(boxes):
    result = list(boxes[0])
    for box in boxes[1:]:
        result = _union(result, box)
    return result



def _iou(a, b):
    ax1, ay1 = a[0] + a[2], a[1] + a[3]
    bx1, by1 = b[0] + b[2], b[1] + b[3]
    inter = max(0., min(ax1, bx1) - max(a[0], b[0])) * max(0., min(ay1, by1) - max(a[1], b[1]))
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.


def scan_hybrid(project, emit=lambda value: None, cancel=None, start=0., end=None, key=''):
    data = project.data
    meta = probe(data['meta']['path'])
    fingerprint = file_fingerprint(meta['path'])
    if data.get('fingerprint_version') == 1 and fingerprint != data['fingerprint']:
        raise ValueError('原视频内容已经变化，请创建新项目。')
    end = min(meta['duration'], end if end is not None else meta['duration'])
    if not 0 <= start < end:
        raise ValueError('试处理区间无效。')
    config = {**{'baseUrl': '', 'model': '', 'glossary': ''}, **data.get('translation', {})}
    interval = float((data.get('dynamic') or {}).get('interval') or DEFAULT_INTERVAL)
    interval = max(.3, min(3., interval))
    cancel = cancel or threading.Event()
    aspect = meta['width'] / max(1, meta['height'])

    def overlaps(cue):
        return cue.get('first_seen', cue['start']) < end and cue.get('disappeared_at', cue['end']) > start

    if any(cue.get('manual') and overlaps(cue) for cue in data['cues']):
        raise ValueError('该时间段含人工校对事件，请缩小范围或创建新项目。')

    data['cues'] = [cue for cue in data['cues'] if not overlaps(cue)]
    checkpoint = {'key': hashlib.sha256(f'{fingerprint}:{config.get("model")}:{VERSION}:{interval}:{start}:{end}:{time.time()}'.encode()).hexdigest(),
                  'status': 'running', 'cursor': start, 'calls': 0, 'vision_calls': 0, 'mode': MODE,
                  'version': VERSION, 'interval': interval}
    data['scan'] = checkpoint
    project.save(history=True)

    ocr = VisionOCR()
    active = []
    finished = []
    previous = None
    last_call = -1e9
    call_gap = MIN_CALL_GAP
    started = saved = time.monotonic()
    try:
        for at, image in frames(meta['path'], start, end, interval, meta):
            if cancel.is_set():
                raise Cancelled()
            result = ocr.recognize(image, 'en-US')
            boxes = [item['box'] for item in result.get('items', [])]
            boxes.extend(result.get('unreadable_boxes', []))
            clusters = cluster_boxes(boxes, aspect) if boxes else []
            checkpoint['calls'] += 1
            checkpoint['cursor'] = at

            changed = layout_changed(previous, clusters)
            # A block that appears is the strongest signal there is; never let a
            # back-off window swallow a new line of dialogue.
            appeared = previous is not None and len(clusters) > len(previous)
            previous = clusters
            # A block the OCR sees but no event owns means the model missed it.
            orphan = any(not any(_iou(event['box'], cluster) > .2 for event in active) for cluster in clusters)
            due = at - last_call >= (MIN_CALL_GAP if appeared else call_gap)
            if (changed or appeared or orphan) and due and config.get('baseUrl'):
                try:
                    blocks = request_blocks(image, config, key)
                    if not blocks and clusters:
                        blocks = request_blocks(image, config, key)
                except Exception:
                    blocks = []
                checkpoint['vision_calls'] += 1
                last_call = at
                fresh = 0
                used = set()
                for block in blocks:
                    best, best_score = None, 0.
                    for index, event in enumerate(active):
                        if index in used:
                            continue
                        overlap = _iou(event['box'], block['box'])
                        text = _similar(event['source'], block['text'])
                        if not ((text >= .6 and overlap >= .1) or (overlap >= .5 and text >= .35)):
                            continue
                        value = overlap * .4 + text * .6
                        if value > best_score:
                            best, best_score = index, value
                    if best is None:
                        active.append({'box': block['box'], 'source': block['text'], 'translation': block['chinese'],
                                       'start': at, 'last': at, 'hits': 1})
                        fresh += 1
                    else:
                        used.add(best)
                        event = active[best]
                        event.update(box=block['box'], source=block['text'], translation=block['chinese'],
                                     last=at, hits=event['hits'] + 1)
                # Escalate quickly when the scene really changes, back off when it does not.
                call_gap = MIN_CALL_GAP if fresh else min(call_gap * 1.6, MAX_CALL_GAP)

            # extend every block the OCR still sees, expire the ones it lost
            keep = []
            for event in active:
                seen = [cluster for cluster in clusters if _iou(event['box'], cluster) > .2]
                if seen:
                    event['last'] = max(event['last'], at)
                    # Grow the cover with the local text box: animations finish
                    # drawing after the call that created the event.
                    event['cover'] = _union(event.get('cover', event['box']), _union_all(seen))
                if at - event['last'] > interval * 1.6:
                    finished.append(event)
                else:
                    keep.append(event)
            active = keep

            if time.monotonic() - saved >= 1.2:
                project.save()
                emit({'stage': 'scan', 'status': 'running', 'time': at, 'total': end,
                      'count': len(finished) + len(active),
                      'message': f'混合识别：{len(finished) + len(active)} 条字幕，视觉调用 {checkpoint["vision_calls"]} 次'})
                saved = time.monotonic()
    finally:
        ocr.close()

    finished.extend(active)
    cues = []
    for event in finished:
        if not event['source']:
            continue
        cue = _cue({'box': event.get('cover', event['box']), 'text': event['source'], 'chinese': event['translation'],
                    'start': event['start'], 'last': event['last'], 'hits': event['hits']}, end, interval)
        cue['confidence'] = 1.
        cue['translation_status'] = 'translated'
        cue['translation_source'] = 'vision'
        cues.append(cue)
    cues.sort(key=lambda cue: (cue['start'], cue['box'][1], cue['box'][0]))
    check_cues(cues, data['style'], config.get('glossary', ''))
    data['cues'] = sorted(data['cues'] + cues, key=lambda cue: (cue['start'], cue['box'][1], cue['box'][0]))
    checkpoint.update(status='complete', cursor=end, elapsed=time.monotonic() - started,
                      cues=len(cues), events=len(finished))
    project.save()
    emit({'stage': 'scan', 'status': 'running', 'time': end, 'total': end, 'count': len(cues),
          'message': f'混合识别完成：{len(cues)} 条字幕，视觉模型调用 {checkpoint["vision_calls"]} 次'})
    return project.snapshot()
