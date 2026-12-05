"""Vision multi-block recognition: block tracking and cover geometry."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from worker.vision_blocks import BlockTracker, _cue


def blocks(*boxes):
    return [{'box': list(box), 'text': f't{index}', 'chinese': f'c{index}'} for index, box in enumerate(boxes)]


def test_two_disjoint_blocks_stay_separate():
    tracker = BlockTracker(1.0)
    tracker.observe(0., blocks([.10, .30, .20, .08], [.70, .20, .20, .08]))
    tracker.observe(1., blocks([.10, .30, .20, .08], [.70, .20, .20, .08]))
    tracker.observe(2., blocks([.10, .30, .20, .08], [.70, .20, .20, .08]))
    events = tracker.finish(3.)
    assert len(events) == 2
    assert all(event['hits'] == 3 for event in events)
    assert sorted(round(event['box'][0], 2) for event in events) == [.10, .70]


def test_block_that_moves_keeps_one_event():
    tracker = BlockTracker(1.0)
    tracker.observe(0., blocks([.10, .30, .20, .08]))
    tracker.observe(1., blocks([.11, .31, .20, .08]))
    tracker.observe(2., blocks([.12, .32, .20, .08]))
    events = tracker.finish(3.)
    assert len(events) == 1
    assert round(events[0]['box'][0], 2) == .12


def test_disappeared_block_is_closed_then_reopened():
    tracker = BlockTracker(1.0)
    tracker.observe(0., blocks([.10, .30, .20, .08]))
    tracker.observe(1., blocks([.10, .30, .20, .08]))
    tracker.observe(4., [])
    tracker.observe(6., blocks([.10, .30, .20, .08]))
    events = tracker.finish(7.)
    assert len(events) == 2
    assert events[0]['last'] <= 2.5 < events[1]['start']


def test_cue_box_grows_to_cover_reported_lines():
    event = {'box': [.70, .20, .20, .05], 'text': 'one\ntwo\nthree', 'chinese': '一\n二\n三',
             'start': 4., 'last': 6., 'hits': 3}
    cue = _cue(event, 10., 1.)
    x, y, w, h = cue['box']
    assert h >= .054 * 3 - 1e-6
    assert abs((y + h / 2) - (.20 + .05 / 2)) < .02
    assert cue['start'] <= 4. and cue['end'] >= 6.
    assert cue['translation'] == '一\n二\n三'
    assert cue['dynamic_verified'] is True
    assert cue['visible_intervals'][0][1] == cue['end']


def test_cue_box_stays_inside_frame():
    event = {'box': [.92, .95, .08, .04], 'text': 'x', 'chinese': '中', 'start': 1., 'last': 1.5, 'hits': 1}
    x, y, w, h = _cue(event, 5., 1.)['box']
    assert x + w <= 1. + 1e-9 and y + h <= 1. + 1e-9


def test_cluster_keeps_two_bubbles_apart():
    from worker.hybrid_blocks import cluster_boxes
    boxes = [[.10, .30, .20, .06], [.12, .37, .18, .06], [.70, .20, .20, .06]]
    merged = cluster_boxes(boxes, 16 / 9)
    assert len(merged) == 2
    left = min(merged, key=lambda box: box[0])
    assert abs(left[0] - .10) < 1e-6 and abs(left[3] - .13) < 1e-6


def test_cluster_joins_a_wrapped_line():
    from worker.hybrid_blocks import cluster_boxes
    boxes = [[.30, .40, .30, .05], [.32, .46, .26, .05]]
    merged = cluster_boxes(boxes, 16 / 9)
    assert len(merged) == 1


def test_layout_signature_ignores_jitter_and_flags_change():
    from worker.hybrid_blocks import layout_changed
    base = [[.10, .30, .20, .06], [.70, .20, .20, .06]]
    jitter = [[.101, .302, .199, .061], [.699, .201, .201, .059]]
    moved = [[.10, .30, .20, .06], [.70, .20, .20, .06], [.10, .60, .20, .06]]
    assert layout_changed(base, base) is False
    assert layout_changed(base, jitter) is False
    assert layout_changed(base, moved) is True