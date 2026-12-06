"""Sync archived Volyn outage graphs and compute dashboard analytics & forecasts."""

import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import math
from statistics import median
from threading import Lock
import time

import bot

HISTORY_VERSION = 1
DEFAULT_QUEUE = '3.1'
DEFAULT_RANGE_DAYS = 30
FORECAST_DAYS = 7
FORECAST_HALF_LIFE = 10.0

_SYNC_LOCK = Lock()
_LAST_MANUAL_SYNC = None


def history_path():
    return bot.STATE.with_name('history.json')


def empty_history():
    return {'version': HISTORY_VERSION, 'synced_at': None, 'days': {}}


def load_history():
    path = history_path()
    if not path.exists():
        return empty_history()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return empty_history()
    if not isinstance(data, dict) or not isinstance(data.get('days'), dict):
        return empty_history()
    return {
        'version': data.get('version', HISTORY_VERSION),
        'synced_at': data.get('synced_at'),
        'days': data['days'],
    }


def save_history(store):
    path = history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.tmp')
    pending.write_text(json.dumps(store, ensure_ascii=False), encoding='utf-8')
    pending.replace(path)


def _utc_iso(value):
    return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_day(day_str):
    return date.fromisoformat(day_str)


def _normalize_spans(spans):
    clean = []
    for item in spans or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        start, end = int(item[0]), int(item[1])
        if 0 <= start < end <= 1440:
            clean.append([start, end])
    clean.sort()
    return clean


def _spans_to_slots(spans):
    slots = [False] * 48
    for start, end in spans:
        a = max(0, start // 30)
        b = min(48, (end + 29) // 30)
        for i in range(a, b):
            slots[i] = True
    return slots


def _spans_hours(spans):
    return round(sum(end - start for start, end in spans) / 60.0, 2)


def _record_timestamp(record):
    image = record.get('imageUrl') or {}
    return image.get('uploadTimestamp') or record.get('dateCreate')


def _load_state_calendar():
    if not bot.STATE.exists():
        return {}
    try:
        state = json.loads(bot.STATE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    cal = state.get('calendar')
    if not isinstance(cal, dict) or not isinstance(cal.get('days'), dict):
        return {}
    return cal.get('days', {})


def merge_verified_schedules(current, now=None):
    """Merge live verified schedules (today/tomorrow) into history without network calls."""
    if not current:
        return 0
    now = now or datetime.now(bot.TZ)
    updated = 0
    with _SYNC_LOCK:
        store = load_history()
        days = store['days']
        for item in current:
            day = item.get('date')
            if not day:
                continue
            spans = _normalize_spans(item.get('spans'))
            entry = days.get(day)
            if not isinstance(entry, dict):
                entry = {
                    'record_id': item.get('record_id'),
                    'published_at': item.get('published_at') or _utc_iso(now),
                    'revisions': item.get('revisions', 1),
                    'url': item.get('url'),
                    'queues': {},
                }
                days[day] = entry
            queues = entry.setdefault('queues', {})
            if isinstance(item.get('queues'), dict):
                for q, q_spans in item['queues'].items():
                    if q in bot.QUEUES:
                        queues[q] = _normalize_spans(q_spans)
                updated += 1
            elif queues.get(DEFAULT_QUEUE) != spans:
                queues[DEFAULT_QUEUE] = spans
                updated += 1
            if item.get('url'):
                entry['url'] = item['url']
            if item.get('record_id') is not None:
                entry['record_id'] = item['record_id']
        if updated:
            save_history(store)
    return updated


def sync_history(now=None, max_pages=10, lookback_days=120, full=False):
    """Incrementally sync archived Volyn GPV graphs into .state/history.json."""
    now = now or datetime.now(bot.TZ)
    cutoff = (now.date() - timedelta(days=lookback_days)).isoformat() if lookback_days else None

    with _SYNC_LOCK:
        store = load_history()
        existing_days = store['days']
        if not full and len(existing_days) >= 14 and max_pages > 3:
            # Incremental refresh: scan recent pages once initial archive is cached.
            effective_pages = 3
        else:
            effective_pages = max_pages

        latest_by_day = {}
        revisions_by_day = defaultdict(int)
        boundary_days = set()
        pages_fetched = 0

        for page in range(1, effective_pages + 1):
            records = bot.api(f'archive_gpv_graphs?page={page}')
            pages_fetched += 1
            if not records:
                break
            page_dates = []
            for rec in records:
                day = (rec.get('dateGraph') or '')[:10]
                if len(day) != 10:
                    continue
                if cutoff and day < cutoff:
                    continue
                page_dates.append(day)
                revisions_by_day[day] += 1
                rec_id = rec.get('id', 0)
                prev = latest_by_day.get(day)
                if prev is None or rec_id > prev.get('id', 0):
                    latest_by_day[day] = rec

            if page == effective_pages and page_dates:
                boundary_days.add(min(page_dates))
            if cutoff and records:
                last_day = (records[-1].get('dateGraph') or '')[:10]
                if len(last_day) == 10 and last_day < cutoff:
                    break

        downloaded = 0
        skipped = 0
        for day, rec in sorted(latest_by_day.items(), reverse=True):
            path = (rec.get('imageUrl') or {}).get('contentUrl')
            if not path:
                skipped += 1
                continue
            rec_id = rec.get('id')
            prev_entry = existing_days.get(day)
            rev_count = revisions_by_day[day]
            if prev_entry and day in boundary_days:
                rev_count = max(rev_count, int(prev_entry.get('revisions', 0)))

            if (
                prev_entry
                and prev_entry.get('record_id') == rec_id
                and isinstance(prev_entry.get('queues'), dict)
                and len(prev_entry['queues']) == len(bot.QUEUES)
            ):
                prev_entry['revisions'] = max(rev_count, int(prev_entry.get('revisions', 0)))
                continue

            try:
                url = bot.media_url(path)
                queues = bot.parse_all_queues(bot.get(url))
            except Exception:
                skipped += 1
                continue

            existing_days[day] = {
                'record_id': rec_id,
                'published_at': _record_timestamp(rec),
                'revisions': rev_count,
                'url': url,
                'queues': queues,
            }
            downloaded += 1

        store['synced_at'] = _utc_iso(now)
        save_history(store)
        return {
            'pages_fetched': pages_fetched,
            'downloaded': downloaded,
            'skipped': skipped,
            'total_days': len(existing_days),
            'synced_at': store['synced_at'],
        }


def sync_history_rate_limited(min_interval_seconds=60, **kwargs):
    global _LAST_MANUAL_SYNC
    now_mono = time.monotonic()
    if _LAST_MANUAL_SYNC is not None and now_mono - _LAST_MANUAL_SYNC < min_interval_seconds:
        store = load_history()
        return {
            'rate_limited': True,
            'retry_after': int(math.ceil(min_interval_seconds - (now_mono - _LAST_MANUAL_SYNC))),
            'total_days': len(store['days']),
            'synced_at': store.get('synced_at'),
        }
    _LAST_MANUAL_SYNC = now_mono
    result = sync_history(**kwargs)
    result['rate_limited'] = False
    return result


def _entry_spans(entry, queue):
    if not entry:
        return []
    queues = entry.get('queues') or {}
    return _normalize_spans(queues.get(queue))


def _entry_regional_avg_hours(entry):
    if not entry:
        return 0.0
    queues = entry.get('queues') or {}
    if not queues:
        return 0.0
    totals = [_spans_hours(_normalize_spans(spans)) for spans in queues.values()]
    return round(sum(totals) / len(totals), 2)


def _extract_outage_events(day_records):
    """Extract chronological outage blocks, merging spans that cross midnight."""
    events = []
    for item in day_records:
        day_dt = datetime.fromisoformat(item['date']).replace(tzinfo=bot.TZ)
        for start, end in item['spans']:
            start_dt = day_dt + timedelta(minutes=start)
            end_dt = day_dt + timedelta(minutes=end)
            if events and events[-1]['end_dt'] == start_dt:
                events[-1]['end_dt'] = end_dt
                events[-1]['duration_hours'] = round(
                    (events[-1]['end_dt'] - events[-1]['start_dt']).total_seconds() / 3600.0, 2
                )
            else:
                events.append({
                    'date': item['date'],
                    'start': start,
                    'end': end,
                    'start_dt': start_dt,
                    'end_dt': end_dt,
                    'duration_hours': round((end - start) / 60.0, 2),
                })
    return events


def _weighted_quantile(values, weights, q):
    if not values:
        return 0.0
    paired = sorted(zip(values, weights), key=lambda pair: pair[0])
    total = sum(w for _, w in paired)
    if total <= 0:
        return paired[0][0]
    target = q * total
    acc = 0.0
    for val, w in paired:
        acc += w
        if acc >= target:
            return val
    return paired[-1][0]


def _smooth_slot_probs(raw_probs):
    smoothed = []
    for i in range(48):
        val = (
            0.15 * raw_probs[(i - 1) % 48]
            + 0.70 * raw_probs[i]
            + 0.15 * raw_probs[(i + 1) % 48]
        )
        smoothed.append(val)
    return smoothed


def _find_contiguous_windows(slot_probs, expected_hours, max_windows=2):
    """Pick top 1-2 contiguous high-probability outage windows matching expected duration."""
    if expected_hours < 0.45:
        return []
    total_slots = max(1, min(24, int(round(expected_hours * 2))))

    def best_block(probs, length, forbidden):
        best_score = -1.0
        best_start = None
        for start in range(0, 48 - length + 1):
            if any(i in forbidden for i in range(start, start + length)):
                continue
            score = sum(probs[start:start + length]) / length
            if score > best_score:
                best_score = score
                best_start = start
        return best_start, best_score

    # Decide between 1 block vs 2 blocks if expected_hours >= 4.0 and there are two clear peaks.
    if total_slots >= 8 and max_windows >= 2:
        half_a = total_slots // 2
        half_b = total_slots - half_a
        start1, score1 = best_block(slot_probs, half_a, set())
        if start1 is not None:
            forb = set(range(max(0, start1 - 2), min(48, start1 + half_a + 2)))
            start2, score2 = best_block(slot_probs, half_b, forb)
            single_start, single_score = best_block(slot_probs, total_slots, set())
            if start2 is not None and (score1 + score2) / 2 > single_score * 1.15:
                windows = sorted([
                    [start1 * 30, (start1 + half_a) * 30],
                    [start2 * 30, (start2 + half_b) * 30],
                ])
                return windows

    start, score = best_block(slot_probs, total_slots, set())
    if start is None or score <= 0.01:
        return []
    return [[start * 30, (start + total_slots) * 30]]


def _extract_risk_windows(slot_values, high=True, min_slots=3, max_windows=3, slot_range=(0, 48)):
    """Summarize highest-risk or safest contiguous time windows from 48-slot percentages."""
    lo, hi = slot_range
    if not slot_values or hi - lo < min_slots:
        return []
    used = set()
    windows = []
    for _ in range(max_windows):
        best = None
        for length in range(min_slots, min(8, hi - lo) + 1):
            for start in range(lo, hi - length + 1):
                if any(i in used for i in range(start, start + length)):
                    continue
                avg = sum(slot_values[start:start + length]) / length
                # Slight preference for longer cohesive windows when scores tie.
                score = avg + (0.001 * length if high else -0.001 * length)
                if best is None or (high and score > best[0]) or (not high and score < best[0]):
                    best = (score, avg, start, start + length)
        if best is None:
            break
        _, avg, start, end = best
        if high and avg < 5.0:
            break
        windows.append({
            'start': start * 30,
            'end': end * 30,
            'label': f'{bot.clock(start * 30)}–{bot.clock(end * 30)}',
            'avg_pct': round(avg, 1),
        })
        for i in range(max(lo, start - 1), min(hi, end + 1)):
            used.add(i)
    windows.sort(key=lambda w: w['start'])
    return windows


def _compute_forecast(all_days_map, queue, today, now, events):
    """Build a recency-weighted 7-day statistical forecast + next outage estimate."""
    # Build up to 45 completed historical days ending at yesterday (plus today if already published).
    lookback = 45
    hist_start = today - timedelta(days=lookback)
    cal_days = []
    cursor = hist_start
    while cursor <= today:
        d_str = cursor.isoformat()
        entry = all_days_map.get(d_str)
        spans = _entry_spans(entry, queue)
        cal_days.append({
            'date': d_str,
            'day_obj': cursor,
            'weekday': cursor.weekday(),
            'published': entry is not None,
            'spans': spans,
            'hours': _spans_hours(spans),
            'slots': _spans_to_slots(spans),
            'age': (today - cursor).days,
        })
        cursor += timedelta(days=1)

    # Use completed days up to yesterday for daily-total calibration (today may still be revised).
    # If yesterday has no data at all but today does, include today.
    completed = [d for d in cal_days if d['day_obj'] < today]
    if not any(d['published'] for d in completed):
        completed = cal_days

    # Detect active wave: how many of the last 14 days had any published GPV graph.
    recent_14 = [d for d in cal_days if 1 <= d['age'] <= 14]
    active_wave_days = sum(1 for d in recent_14 if d['published'])

    # If we are in an active wave (e.g. >= 5 published days in last 14 days), focus training
    # mainly on the active wave + recent window so silent summer/autumn months don't dilute risk.
    if active_wave_days >= 5:
        # Walk backwards from yesterday to find start of current active period (allow <= 2 silent gap days).
        wave = []
        silent_run = 0
        for d in reversed(completed):
            if d['published']:
                silent_run = 0
                wave.append(d)
            else:
                silent_run += 1
                if silent_run <= 2:
                    wave.append(d)
                else:
                    break
        training = list(reversed(wave)) if len(wave) >= 7 else completed[-30:]
    else:
        training = completed[-30:] if len(completed) >= 7 else completed

    if not training:
        training = cal_days

    decay = math.log(2.0) / FORECAST_HALF_LIFE
    weights = [math.exp(-decay * max(0, d['age'] - 1)) for d in training]
    total_w = sum(weights) or 1.0

    hours_list = [d['hours'] for d in training]
    base_hours = sum(h * w for h, w in zip(hours_list, weights)) / total_w
    base_prob = sum((1.0 if d['hours'] > 0 else 0.0) * w for d, w in zip(training, weights)) / total_w

    # Determine regime classification.
    if base_hours >= 2.0 or base_prob >= 0.65:
        regime = 'active'
    elif base_hours >= 0.4 or base_prob >= 0.25:
        regime = 'light'
    else:
        regime = 'quiet'

    # Weekday vs weekend factor (Empirical Bayes shrunk toward 1.0).
    wd_items = [(d['hours'], w) for d, w in zip(training, weights) if d['weekday'] < 5]
    we_items = [(d['hours'], w) for d, w in zip(training, weights) if d['weekday'] >= 5]

    def group_factor(items):
        if not items or base_hours <= 0.05:
            return 1.0
        gw = sum(w for _, w in items)
        gmean = sum(h * w for h, w in items) / gw
        raw = gmean / base_hours
        shrink = gw / (gw + 10.0)
        return max(0.75, min(1.25, 1.0 + shrink * (raw - 1.0)))

    wd_factor = group_factor(wd_items)
    we_factor = group_factor(we_items)

    # Gentle damped trend comparing last 7 completed days vs prior 7 completed days.
    last_7 = [d['hours'] for d in completed[-7:]]
    prev_7 = [d['hours'] for d in completed[-14:-7]]
    trend_ratio = 1.0
    if len(last_7) >= 4 and len(prev_7) >= 4:
        avg_last = sum(last_7) / len(last_7)
        avg_prev = sum(prev_7) / len(prev_7)
        if avg_prev > 0.25:
            raw_ratio = avg_last / avg_prev
            trend_ratio = max(0.7, min(1.3, 1.0 + 0.35 * (raw_ratio - 1.0)))

    # Weighted empirical 48-slot probabilities (recency-weighted + smoothed),
    # with gentle weekday vs weekend hourly profile blending when sample size allows.
    def _slot_profile(items):
        w_sum = sum(w for _, w in items)
        if w_sum <= 0:
            return [0.0] * 48
        raw = [
            sum((1.0 if d['slots'][slot] else 0.0) * w for d, w in items) / w_sum
            for slot in range(48)
        ]
        return _smooth_slot_probs(raw)

    all_paired = list(zip(training, weights))
    smoothed_all = _slot_profile(all_paired)
    wd_paired = [(d, w) for d, w in all_paired if d['weekday'] < 5]
    we_paired = [(d, w) for d, w in all_paired if d['weekday'] >= 5]

    def _blended_profile(sub_paired):
        if len(sub_paired) < 3:
            return smoothed_all
        sub_prof = _slot_profile(sub_paired)
        alpha = min(0.35, len(sub_paired) / (len(sub_paired) + 12.0))
        return [(1.0 - alpha) * a + alpha * b for a, b in zip(smoothed_all, sub_prof)]

    wd_slot_profile = _blended_profile(wd_paired)
    we_slot_profile = _blended_profile(we_paired)

    q15 = _weighted_quantile(hours_list, weights, 0.15)
    q85 = _weighted_quantile(hours_list, weights, 0.85)

    forecast_days = []
    for offset in range(1, FORECAST_DAYS + 1):
        target = today + timedelta(days=offset)
        d_str = target.isoformat()
        official_entry = all_days_map.get(d_str)
        if official_entry is not None:
            spans = _entry_spans(official_entry, queue)
            hrs = _spans_hours(spans)
            slots = [1.0 if on else 0.0 for on in _spans_to_slots(spans)]
            forecast_days.append({
                'date': d_str,
                'weekday': target.weekday(),
                'source': 'official',
                'expected_hours': hrs,
                'low_hours': hrs,
                'high_hours': hrs,
                'outage_probability': 1.0 if hrs > 0 else 0.0,
                'likely_windows': spans,
                'risk_windows': [
                    {'start': a, 'end': b, 'label': f'{bot.clock(a)}–{bot.clock(b)}', 'avg_pct': 100.0}
                    for a, b in spans
                ],
                'slot_probabilities': slots,
            })
            continue

        day_factor = we_factor if target.weekday() >= 5 else wd_factor
        profile = we_slot_profile if target.weekday() >= 5 else wd_slot_profile
        slot_sum_hours = sum(profile) * 0.5
        # Damp trend smoothly back to 1.0 over horizon 1..7.
        horizon_trend = 1.0 + (trend_ratio - 1.0) * (0.75 ** (offset - 1))
        expected = max(0.0, min(24.0, base_hours * day_factor * horizon_trend))
        uncertainty_expand = 1.0 + 0.04 * (offset - 1)
        low_h = max(0.0, round(min(expected, q15 * day_factor / uncertainty_expand), 1))
        high_h = min(24.0, round(max(expected, q85 * day_factor * uncertainty_expand), 1))
        if expected > 0.2 and high_h == low_h:
            high_h = min(24.0, round(expected + 1.0, 1))

        prob = max(0.02, min(0.98, base_prob * day_factor * (0.5 + 0.5 * horizon_trend)))
        if base_hours == 0.0:
            prob = 0.05

        scale = (expected / slot_sum_hours) if slot_sum_hours > 0.05 else 0.0
        day_slots = [round(min(0.95, max(0.0, p * scale)), 3) for p in profile]
        windows = _find_contiguous_windows(day_slots, expected)
        risk_windows = _extract_risk_windows([p * 100.0 for p in day_slots], high=True, min_slots=3, max_windows=2)

        forecast_days.append({
            'date': d_str,
            'weekday': target.weekday(),
            'source': 'forecast',
            'expected_hours': round(expected, 1),
            'low_hours': low_h,
            'high_hours': high_h,
            'outage_probability': round(prob, 2),
            'likely_windows': windows,
            'risk_windows': risk_windows,
            'slot_probabilities': day_slots,
        })

    # Estimate next outage window from periodicity + upcoming slot probabilities.
    next_estimate = None
    # Check official upcoming outage first (today remaining or tomorrow official).
    for check_day in (today, today + timedelta(days=1)):
        entry = all_days_map.get(check_day.isoformat())
        if not entry:
            continue
        day_dt = datetime(check_day.year, check_day.month, check_day.day, tzinfo=bot.TZ)
        for start, end in _entry_spans(entry, queue):
            start_dt = day_dt + timedelta(minutes=start)
            if start_dt > now:
                next_estimate = {
                    'source': 'official',
                    'date': check_day.isoformat(),
                    'start': start,
                    'end': end,
                    'label': f'{bot.clock(start)}–{bot.clock(end)}',
                    'in_hours': round((start_dt - now).total_seconds() / 3600.0, 1),
                    'confidence': 'verified',
                }
                break
        if next_estimate:
            break

    if next_estimate is None:
        # Use inter-outage gap periodicity + forecasted highest-probability window.
        past_events = [e for e in events if e['end_dt'] <= now]
        gaps = [
            (past_events[i]['start_dt'] - past_events[i - 1]['end_dt']).total_seconds() / 3600.0
            for i in range(1, len(past_events))
            if (past_events[i]['start_dt'] - past_events[i - 1]['end_dt']).total_seconds() > 0
        ]
        recent_gaps = [g for g in gaps[-15:] if g <= 168]  # within 7 days
        med_gap = round(median(recent_gaps), 1) if recent_gaps else None

        # Pick first forecasted day with a likely window.
        best_fc = next((d for d in forecast_days if d['likely_windows']), None)
        if best_fc:
            w_start, w_end = best_fc['likely_windows'][0]
            target_dt = datetime.fromisoformat(best_fc['date']).replace(tzinfo=bot.TZ) + timedelta(minutes=w_start)
            in_h = max(0.5, round((target_dt - now).total_seconds() / 3600.0, 1))
            confidence = 'medium' if len(training) >= 10 and regime == 'active' else 'low'
            next_estimate = {
                'source': 'forecast',
                'date': best_fc['date'],
                'start': w_start,
                'end': w_end,
                'label': f'{bot.clock(w_start)}–{bot.clock(w_end)}',
                'in_hours': in_h,
                'probability': best_fc['outage_probability'],
                'basis_median_gap_hours': med_gap,
                'confidence': confidence,
            }

    return {
        'model': 'weighted_regime_v1',
        'sample_days': len(training),
        'active_wave_days': active_wave_days,
        'half_life_days': FORECAST_HALF_LIFE,
        'regime': regime,
        'weekday_factor': round(wd_factor, 2),
        'weekend_factor': round(we_factor, 2),
        'next_outage_estimate': next_estimate,
        'days': forecast_days,
    }


def build_dashboard_payload(queue=DEFAULT_QUEUE, range_days=DEFAULT_RANGE_DAYS, now=None):
    """Build complete JSON payload for the VolynBot analytics & forecast dashboard."""
    if queue not in bot.QUEUES:
        raise ValueError('Invalid queue')
    now = now or datetime.now(bot.TZ)
    today = now.date()
    tomorrow = today + timedelta(days=1)

    store = load_history()
    all_days = dict(store['days'])

    # Merge any verified calendar snapshot from state.json if not already present.
    for day_str, spans in _load_state_calendar().items():
        if day_str not in all_days:
            all_days[day_str] = {
                'record_id': None,
                'published_at': None,
                'revisions': 1,
                'url': None,
                'queues': {DEFAULT_QUEUE: _normalize_spans(spans)},
            }
        elif DEFAULT_QUEUE not in (all_days[day_str].get('queues') or {}):
            all_days[day_str].setdefault('queues', {})[DEFAULT_QUEUE] = _normalize_spans(spans)

    archived_dates = sorted(all_days.keys())

    # Determine window start date.
    if range_days is None:
        start_date = _parse_day(archived_dates[0]) if archived_dates else today - timedelta(days=29)
    else:
        clamped = max(7, min(365, int(range_days)))
        start_date = today - timedelta(days=clamped - 1)

    # Build contiguous daily series from start_date through today (plus tomorrow if published).
    end_date = tomorrow if tomorrow.isoformat() in all_days else today
    daily = []
    cursor = start_date
    while cursor <= end_date:
        d_str = cursor.isoformat()
        entry = all_days.get(d_str)
        spans = _entry_spans(entry, queue)
        daily.append({
            'date': d_str,
            'weekday': cursor.weekday(),
            'published': entry is not None,
            'is_today': cursor == today,
            'is_tomorrow': cursor == tomorrow,
            'spans': spans,
            'hours': _spans_hours(spans),
            'regional_avg_hours': _entry_regional_avg_hours(entry),
            'revisions': int(entry.get('revisions', 0)) if entry else 0,
            'url': entry.get('url') if entry else None,
        })
        cursor += timedelta(days=1)

    # Trailing 7-day rolling average for daily chart.
    for idx, item in enumerate(daily):
        win = daily[max(0, idx - 6):idx + 1]
        item['rolling_7d_hours'] = round(sum(x['hours'] for x in win) / len(win), 2)

    # Window records exclude tomorrow (which is future) for historical KPIs.
    hist_daily = [d for d in daily if not d['is_tomorrow']]
    window_days = len(hist_daily)
    published_days = sum(1 for d in hist_daily if d['published'])
    outage_days = sum(1 for d in hist_daily if d['hours'] > 0)
    total_hours = round(sum(d['hours'] for d in hist_daily), 2)
    avg_hours_per_day = round(total_hours / window_days, 2) if window_days else 0.0
    avg_hours_per_outage_day = round(total_hours / outage_days, 2) if outage_days else 0.0
    uptime_pct = round(100.0 * (1.0 - total_hours / (window_days * 24.0)), 2) if window_days else 100.0

    # Extract merged outage blocks for duration & periodicity metrics.
    events = _extract_outage_events(hist_daily)
    block_durations = [e['duration_hours'] for e in events]
    gaps_hours = []
    periods_hours = []
    for i in range(1, len(events)):
        gap = (events[i]['start_dt'] - events[i - 1]['end_dt']).total_seconds() / 3600.0
        period = (events[i]['start_dt'] - events[i - 1]['start_dt']).total_seconds() / 3600.0
        if gap > 0:
            gaps_hours.append(round(gap, 2))
        if period > 0:
            periods_hours.append(round(period, 2))

    # Streaks (days with outages vs clear days).
    max_out_streak = 0
    max_clear_streak = 0
    cur_out = 0
    cur_clear = 0
    for d in hist_daily:
        if d['hours'] > 0:
            cur_out += 1
            cur_clear = 0
            max_out_streak = max(max_out_streak, cur_out)
        else:
            cur_clear += 1
            cur_out = 0
            max_clear_streak = max(max_clear_streak, cur_clear)
    current_streak = (
        {'type': 'outage', 'days': cur_out}
        if cur_out > 0
        else {'type': 'clear', 'days': cur_clear}
    )

    # Regional comparison across all 12 queues in the exact same window.
    queue_totals = {q: 0.0 for q in bot.QUEUES}
    queue_outage_days = {q: 0 for q in bot.QUEUES}
    for d in hist_daily:
        entry = all_days.get(d['date'])
        if not entry:
            continue
        for q in bot.QUEUES:
            h = _spans_hours(_entry_spans(entry, q))
            queue_totals[q] += h
            if h > 0:
                queue_outage_days[q] += 1

    regional_avg_total = sum(queue_totals.values()) / len(bot.QUEUES) if bot.QUEUES else 0.0
    regional_avg_per_day = round(regional_avg_total / window_days, 2) if window_days else 0.0
    vs_regional_delta = round(avg_hours_per_day - regional_avg_per_day, 2)
    vs_regional_pct = (
        round(100.0 * vs_regional_delta / regional_avg_per_day, 1)
        if regional_avg_per_day > 0.01
        else None
    )

    queue_comparison = [
        {
            'queue': q,
            'total_hours': round(queue_totals[q], 1),
            'avg_hours_per_day': round(queue_totals[q] / window_days, 2) if window_days else 0.0,
            'outage_days': queue_outage_days[q],
            'is_selected': q == queue,
        }
        for q in bot.QUEUES
    ]

    # 7-day trend (last 7 days up to yesterday vs previous 7 days).
    def _hours_on(day_obj):
        return _spans_hours(_entry_spans(all_days.get(day_obj.isoformat()), queue))

    recent_7_vals = [_hours_on(today - timedelta(days=i)) for i in range(1, 8)]
    prev_7_vals = [_hours_on(today - timedelta(days=i)) for i in range(8, 15)]
    recent_7_avg = round(sum(recent_7_vals) / 7.0, 2)
    prev_7_avg = round(sum(prev_7_vals) / 7.0, 2)
    trend_delta = round(recent_7_avg - prev_7_avg, 2)
    trend_pct = round(100.0 * trend_delta / prev_7_avg, 1) if prev_7_avg > 0.05 else None
    if abs(trend_delta) < 0.15:
        trend_dir = 'flat'
    elif trend_delta > 0:
        trend_dir = 'up'
    else:
        trend_dir = 'down'

    revisions_sum = sum(d['revisions'] for d in hist_daily if d['published'])
    avg_revisions = round(revisions_sum / published_days, 1) if published_days else 0.0

    # Hourly profile (48 half-hour slots) across selected window.
    decay = math.log(2.0) / FORECAST_HALF_LIFE
    slot_counts = [0] * 48
    slot_w_hits = [0.0] * 48
    slot_w_total = 0.0
    reg_slot_hits = [0.0] * 48
    for d in hist_daily:
        age = (today - _parse_day(d['date'])).days
        w = math.exp(-decay * age)
        slot_w_total += w
        slots = _spans_to_slots(d['spans'])
        entry = all_days.get(d['date'])
        for i in range(48):
            if slots[i]:
                slot_counts[i] += 1
                slot_w_hits[i] += w
        if entry:
            q_map = entry.get('queues') or {}
            if q_map:
                inv = 1.0 / len(q_map)
                for q_spans in q_map.values():
                    q_slots = _spans_to_slots(_normalize_spans(q_spans))
                    for i in range(48):
                        if q_slots[i]:
                            reg_slot_hits[i] += inv

    hourly_slots = []
    for i in range(48):
        emp_pct = round(100.0 * slot_counts[i] / window_days, 1) if window_days else 0.0
        w_pct = round(100.0 * slot_w_hits[i] / slot_w_total, 1) if slot_w_total else 0.0
        reg_pct = round(100.0 * reg_slot_hits[i] / window_days, 1) if window_days else 0.0
        hourly_slots.append({
            'slot': i,
            'time': bot.clock(i * 30),
            'empirical_pct': emp_pct,
            'weighted_pct': w_pct,
            'regional_pct': reg_pct,
        })

    w_pct_series = [s['weighted_pct'] for s in hourly_slots]
    peak_windows = _extract_risk_windows(w_pct_series, high=True, min_slots=3, max_windows=3, slot_range=(0, 48))
    safest_daytime_windows = _extract_risk_windows(w_pct_series, high=False, min_slots=4, max_windows=2, slot_range=(14, 46))

    # Distributions: block durations, inter-outage gaps, weekdays.
    dur_buckets = [
        ('0.5–1', 0.0, 1.01),
        ('1.5–2', 1.01, 2.01),
        ('2.5–3', 2.01, 3.01),
        ('3.5–4', 3.01, 4.01),
        ('4.5+', 4.01, 999.0),
    ]
    durations_dist = [
        {'label': label, 'count': sum(1 for h in block_durations if lo < h <= hi)}
        for label, lo, hi in dur_buckets
    ]

    gap_buckets = [
        ('<12', 0.0, 12.0),
        ('12–24', 12.0, 24.0),
        ('24–36', 24.0, 36.0),
        ('36–48', 36.0, 48.0),
        ('48+', 48.0, 99999.0),
    ]
    gaps_dist = [
        {'label': label, 'count': sum(1 for g in gaps_hours if lo <= g < hi)}
        for label, lo, hi in gap_buckets
    ]

    weekdays_dist = []
    for wd in range(7):
        wd_days = [d for d in hist_daily if d['weekday'] == wd]
        cnt = len(wd_days)
        avg_h = round(sum(d['hours'] for d in wd_days) / cnt, 2) if cnt else 0.0
        out_pct = round(100.0 * sum(1 for d in wd_days if d['hours'] > 0) / cnt, 1) if cnt else 0.0
        weekdays_dist.append({'weekday': wd, 'avg_hours': avg_h, 'outage_pct': out_pct, 'days': cnt})

    # Live status ("Now") + today/tomorrow official schedules.
    today_entry = all_days.get(today.isoformat())
    tomorrow_entry = all_days.get(tomorrow.isoformat())
    today_spans = _entry_spans(today_entry, queue)
    tomorrow_spans = _entry_spans(tomorrow_entry, queue)
    now_minutes = now.hour * 60 + now.minute

    current_span = None
    next_official = None
    if today_entry is None:
        live_status = 'unknown'
    else:
        live_status = 'on'
        for start, end in today_spans:
            if start <= now_minutes < end:
                live_status = 'off'
                current_span = {
                    'start': start,
                    'end': end,
                    'label': f'{bot.clock(start)}–{bot.clock(end)}',
                    'remaining_minutes': end - now_minutes,
                }
                break
            if start > now_minutes and next_official is None:
                next_official = {
                    'date': today.isoformat(),
                    'start': start,
                    'end': end,
                    'label': f'{bot.clock(start)}–{bot.clock(end)}',
                    'in_minutes': start - now_minutes,
                }
        if next_official is None and tomorrow_spans:
            start, end = tomorrow_spans[0]
            next_official = {
                'date': tomorrow.isoformat(),
                'start': start,
                'end': end,
                'label': f'{bot.clock(start)}–{bot.clock(end)}',
                'in_minutes': (1440 - now_minutes) + start,
            }

    # Build full-archive events (last 60 days) for accurate "last outage" & forecast periodicity.
    recent_60_records = []
    for i in range(60, -1, -1):
        d_str = (today - timedelta(days=i)).isoformat()
        recent_60_records.append({'date': d_str, 'spans': _entry_spans(all_days.get(d_str), queue)})
    recent_events = _extract_outage_events(recent_60_records)
    past_events = [e for e in recent_events if e['end_dt'] <= now]
    last_outage = None
    if past_events:
        last_ev = past_events[-1]
        last_outage = {
            'date': last_ev['date'],
            'label': f'{bot.clock(last_ev["start"])}–{bot.clock(last_ev["end"])}',
            'duration_hours': last_ev['duration_hours'],
            'hours_ago': round((now - last_ev['end_dt']).total_seconds() / 3600.0, 1),
        }

    forecast = _compute_forecast(all_days, queue, today, now, recent_events)

    return {
        'meta': {
            'queue': queue,
            'queues': list(bot.QUEUES),
            'range_days': range_days,
            'generated_at': _utc_iso(now),
            'now_kyiv': now.strftime('%Y-%m-%d %H:%M'),
            'now_minutes': now_minutes,
            'today': today.isoformat(),
            'tomorrow': tomorrow.isoformat(),
            'synced_at': store.get('synced_at'),
            'archived_days_count': len(all_days),
            'calendar_url': '/volyn-3-1.ics' if queue == DEFAULT_QUEUE else None,
            'source_url': bot.SOURCE,
        },
        'live': {
            'status': live_status,
            'today_published': today_entry is not None,
            'today_spans': today_spans,
            'today_hours': _spans_hours(today_spans),
            'today_revisions': int(today_entry.get('revisions', 0)) if today_entry else 0,
            'today_url': today_entry.get('url') if today_entry else None,
            'tomorrow_published': tomorrow_entry is not None,
            'tomorrow_spans': tomorrow_spans,
            'tomorrow_hours': _spans_hours(tomorrow_spans),
            'tomorrow_revisions': int(tomorrow_entry.get('revisions', 0)) if tomorrow_entry else 0,
            'tomorrow_url': tomorrow_entry.get('url') if tomorrow_entry else None,
            'current_span': current_span,
            'next_official_outage': next_official,
            'last_outage': last_outage,
        },
        'summary': {
            'window_days': window_days,
            'published_days': published_days,
            'outage_days': outage_days,
            'outage_day_ratio': round(outage_days / window_days, 3) if window_days else 0.0,
            'total_hours': total_hours,
            'uptime_pct': uptime_pct,
            'avg_hours_per_day': avg_hours_per_day,
            'avg_hours_per_outage_day': avg_hours_per_outage_day,
            'total_outages': len(events),
            'avg_block_hours': round(sum(block_durations) / len(block_durations), 2) if block_durations else 0.0,
            'median_block_hours': round(median(block_durations), 2) if block_durations else 0.0,
            'min_block_hours': min(block_durations) if block_durations else 0.0,
            'max_block_hours': max(block_durations) if block_durations else 0.0,
            'avg_gap_hours': round(sum(gaps_hours) / len(gaps_hours), 1) if gaps_hours else None,
            'median_gap_hours': round(median(gaps_hours), 1) if gaps_hours else None,
            'avg_period_hours': round(sum(periods_hours) / len(periods_hours), 1) if periods_hours else None,
            'longest_outage_streak_days': max_out_streak,
            'longest_clear_streak_days': max_clear_streak,
            'current_streak': current_streak,
            'regional_avg_hours_per_day': regional_avg_per_day,
            'vs_regional_delta_hours_per_day': vs_regional_delta,
            'vs_regional_pct': vs_regional_pct,
            'trend_7d': {
                'recent_avg': recent_7_avg,
                'prev_avg': prev_7_avg,
                'delta_hours': trend_delta,
                'delta_pct': trend_pct,
                'direction': trend_dir,
            },
            'avg_revisions_per_published_day': avg_revisions,
        },
        'daily': daily,
        'hourly_profile': {
            'slots': hourly_slots,
            'peak_windows': peak_windows,
            'safest_daytime_windows': safest_daytime_windows,
        },
        'distributions': {
            'durations': durations_dist,
            'gaps': gaps_dist,
            'weekdays': weekdays_dist,
        },
        'queue_comparison': queue_comparison,
        'forecast': forecast,
    }


def main():
    parser = argparse.ArgumentParser(description='Sync Volyn outage archive and inspect dashboard stats.')
    parser.add_argument('--sync', action='store_true', help='Sync archived graphs into .state/history.json')
    parser.add_argument('--full', action='store_true', help='Force full archive scan up to max-pages')
    parser.add_argument('--max-pages', type=int, default=10)
    parser.add_argument('--queue', default=DEFAULT_QUEUE)
    parser.add_argument('--days', type=int, default=DEFAULT_RANGE_DAYS)
    parser.add_argument('--dump', action='store_true', help='Print JSON dashboard payload')
    args = parser.parse_args()
    if args.sync:
        print(json.dumps(sync_history(max_pages=args.max_pages, full=args.full), ensure_ascii=False, indent=2))
    if args.dump:
        print(json.dumps(build_dashboard_payload(queue=args.queue, range_days=args.days), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
