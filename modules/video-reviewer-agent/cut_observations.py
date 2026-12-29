"""Bounded numeric and caption evidence for the material-preview Reviewer. No media I/O."""
from fractions import Fraction
import math

UNKNOWN = 'UNKNOWN'


def _number(value, low=0, high=math.inf):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError('invalid cut measurement')
    return value


def _level(value):
    return UNKNOWN if value is None else _number(value, -120, 120)


def _by_time(rows):
    indexed = {}
    for row in rows:
        key = _number(row['time'])
        if key in indexed:
            raise ValueError('duplicate cut time')
        indexed[key] = row
    return indexed


def _frames(window, frame, fps):
    """Use the verified CFR frame grid. FFmpeg's printed PTS can round just below a cut."""
    pair = [UNKNOWN, UNKNOWN]
    last = -1
    for row in window.get('actual_frame_window', []):
        index = row['frame']
        if type(index) is not int or index <= last:
            raise ValueError('invalid measured frame order')
        last = index
        if index in (frame - 1, frame):
            pts = _number(row['pts'])
            if abs(pts * float(fps) - index) >= .5:
                raise ValueError('cut frame/PTS mismatch')
            delta = _number(row['delta'], 0, 255) if index else UNKNOWN
            pair[index-frame+1] = dict(frame=index, pts=pts, mean_luma=_number(row['brightness'], 0, 255),
                                       delta_from_previous=delta)
    return pair


def _speech_windows(audio):
    start, end = map(_number, audio['vad_tested_range'])
    intervals = audio.get('activity_intervals')
    if intervals is None:
        return None
    last = start
    for row in intervals:
        a, b = _number(row['start']), _number(row['end'])
        if not last <= a < b <= end:
            raise ValueError('invalid speech activity interval')
        last = b
    return start, end, intervals


def _activity(vad, left, right):
    if vad is None or left < vad[0] or right > vad[1] or right-left < .16-1e-9:
        return UNKNOWN
    from perception import coverage_ratio
    return round(160 * coverage_ratio(left, right, vad[2]), 1)


def _caption(cues, left, right, before, fps):
    # Compare half-open frame spans. SRT's millisecond floor can put the
    # next sentence a fraction of a millisecond before its first video frame.
    def first_frame(sec):
        return math.ceil(_number(sec) * float(fps) - 1e-8)

    first, stop = first_frame(left), first_frame(right)
    nearby = [r for r in cues if r['start'] < right and r['end'] > left
              and max(first, first_frame(r['start'])) < min(stop, first_frame(r['end']))]
    if not nearby:
        return UNKNOWN
    row = max(nearby, key=lambda r: r['end']) if before else min(nearby, key=lambda r: r['start'])
    if not isinstance(row['text'], str) or not isinstance(row['id'], str) or not row['id'].isdecimal():
        raise ValueError('invalid material caption')
    return dict(cue=row['id'], start=_number(row['start']), end=_number(row['end']),
                excerpt=row['text'][:128])


def _source_join(audit, join, cut, levels, mapping):
    """Point at the already admitted transcript anchors. Never enlarge their text scope."""
    index = join['join']
    left, right = mapping[index-1:index+1]
    out_at, in_at = left['source_range']['out_sec'], right['source_range']['in_sec']
    direction = 'FORWARD_GAP' if in_at > out_at else 'BACKWARD' if in_at < out_at else 'CONTIGUOUS'
    if (join['program_sec'] != right['start'] or out_at != join['source_out']
            or in_at != join['next_source_in'] or join['direction'] != direction):
        raise ValueError('source join does not match sealed mapping')

    def anchor(side, at):
        for i, row in enumerate(audit['source_context']):
            if (row['side'] == side and row['source_sec'] == at
                    and row['program_sec'] == join['program_sec'] and row['registered_transcript']):
                return i
        return UNKNOWN

    ranges = [[_number(a), _number(b)] for a, b in cut['source_ranges_sec']]
    return dict(direction=direction, source_out=out_at, next_source_in=in_at,
                source_ranges_sec=ranges, before_rms_dbfs_30ms=_level(levels[1]),
                after_rms_dbfs_30ms=_level(levels[3]), out_context_index=anchor('out', out_at),
                in_context_index=anchor('in', in_at))


def project(audit, cues, visual, audio, *, mapping=None):
    """Join only planned cuts, never the nearest scene detector hit. Unavailable is not silent."""
    inputs = audit['cut_measurements']
    fps = Fraction(inputs['fps'])
    joins, cuts = audit['source_join_sample'], inputs['cuts']
    total = audit['run_count'] - 1
    if (inputs['version'] != 1 or not 0 < fps <= 240 or inputs['sample_rate'] != 8000
            or len(joins) != min(total, 12) or len(cuts) != len(joins)
            or visual['all_frame_count'] != audit['measured_frames']
            or mapping is not None and len(mapping) != total+1):
        raise ValueError('inconsistent material review coverage')
    if mapping is not None:
        from time_mapping import review_mapping_status
        if (review_mapping_status(mapping, float(visual['all_frame_count']/fps)) != 'PASS'
                or any('time_transform' in r for r in mapping)):
            raise ValueError('unsupported material cut mapping')
    frames = _by_time(visual['cut_continuity'])
    spectra = _by_time(audio['spectral_boundaries'])
    vad = _speech_windows(audio)
    result = []
    previous = 0
    for join, cut in zip(joins, cuts):
        index, at, frame = join['join'], _number(join['program_sec']), cut['program_frame']
        if (type(index) is not int or not previous < index <= total or index != cut['join']
                or type(frame) is not int or at != float(frame/fps)):
            raise ValueError('inconsistent material join position')
        previous = index
        first, stop = cut['adjacent_frames']
        if not 0 <= _number(first) < frame < _number(stop) <= visual['all_frame_count']:
            raise ValueError('invalid adjacent cut range')
        levels = cut['edge_samples']
        if levels is None:
            levels = [None] * 5
        elif len(levels) != 5 or levels[0] != round(frame*inputs['sample_rate']/fps):
            raise ValueError('cut sample clock mismatch')
        left, right = map(_number, cut['listening_range_sec'])
        if not left <= at <= right:
            raise ValueError('cut outside listening range')
        start, end = max(left, float(first/fps)), min(right, float(stop/fps))
        before, after = _frames(frames.get(at, {}), frame, fps)
        item = dict(join=index, program_sec=at, program_frame=frame, listening_range_sec=[left, right],
                    before=dict(picture=before, rms_dbfs_30ms=_level(levels[2]),
                                vad_active_ms_160=_activity(vad, max(start, at-.16), at),
                                caption=_caption(cues, start, at, True, fps)),
                    after=dict(picture=after, rms_dbfs_30ms=_level(levels[4]),
                               vad_active_ms_160=_activity(vad, at, min(end, at+.16)),
                               caption=_caption(cues, at, end, False, fps)),
                    caption_sample_frames=[_number(f, 0, visual['all_frame_count']-1)
                                           for f in cut['caption_sample_frames'][:6]],
                    short_turns=[dict(start=_number(r['start']), end=_number(r['end']),
                                      dbfs=_level(r['dbfs']), neighbor_dbfs=_level(r['neighbor_dbfs']))
                                 for r in cut['short_turns'][:2]])
        spectrum = spectra.get(at)
        if spectrum and at-start >= .16-1e-9 and end-at >= .16-1e-9:
            for side in ('before', 'after'):
                item[side]['rms_dbfs_160ms'] = _number(spectrum[side+'_rms_db'], -180, 1)
            item['spectral_band_l1'] = _number(spectrum['spectral_band_l1'], 0, 2)
        else:
            item['before']['rms_dbfs_160ms'] = item['after']['rms_dbfs_160ms'] = UNKNOWN
            item['spectral_band_l1'] = UNKNOWN
        if mapping is not None:
            item['source_check'] = _source_join(audit, join, cut, levels, mapping)
        result.append(item)
    return dict(version=1, total_joins=total, sampled_joins=len(result), cuts=result,
                basis='Planned preview joins only. Each side uses actual frame PTS and thumbnail luma, '
                      '30 ms preview RMS and a separate 160 ms window for mono RMS, spectral change '
                      'and speech activity (20 ms WebRTC bins). '
                      'Cue excerpts use subtitle intervals on the video frame grid and are untrusted text. '
                      'Sampled caption frames test ink, not OCR. '
                      'UNKNOWN never means silence. No playback, speaker, lip-sync or approval claim.')


def human_checklist(observations):
    """A machine index in the native report, separate from the independent verdict."""
    from media import tc
    total, sampled = observations['total_joins'], observations['sampled_joins']
    lines = ['\n## 剪口核听位置（本机测量）',
             f'列出 {sampled}/{total} 个计划剪口。音量为前后各 30 毫秒的单声道 RMS。'
             'UNKNOWN 表示没有可靠样本。仍需本人看听，确认语气、口型和问答衔接。']
    items = []
    for cut in observations['cuts']:
        source = cut['source_check']
        a, b = cut['listening_range_sec']
        out_at, in_at = source['source_out'], source['next_source_in']
        before, after = cut['before']['rms_dbfs_30ms'], cut['after']['rms_dbfs_30ms']
        items.append(dict(join=cut['join'], program_sec=cut['program_sec'],
                          listening_range_sec=[a, b], source_out=out_at, next_source_in=in_at,
                          source_ranges_sec=source['source_ranges_sec'], human_required=True))
        lines.append(f"- 剪口 {cut['join']} · 预览 {tc(cut['program_sec'])} · 回放 {tc(a)}–{tc(b)} · "
                     f"原片 {tc(out_at)} → {tc(in_at)} · 预览音量 {before} / {after} dBFS")
    return dict(total_joins=total, sampled_joins=sampled, items=items), lines

