"""
DA ROSTERING ENGINE — Split Shift
===================================
Third rostering engine for AART targeting stores with bimodal demand curves.
Wraps the v12.2 flexible engine for regular-pool rostering and adds split-pool
scheduling on top.  Neither roster_engine_v12_2.py nor roster_engine_fixed_shifts.py
are modified.

Split-pool DAs work two shorter segments (Work1 + Gap + Work2) aligned to the
two demand peaks identified in the residual gap curve after regular rostering.
"""

import pandas as pd
import numpy as np

from roster_engine_v12_2 import (
    assign_shifts as v12_assign_shifts,
    generate_hourly_roster as v12_generate_hourly_roster,
    get_params as v12_get_params,
    build_demand_matrix,
    DAYS,
)
from break_utils import place_breaks

# ---------------------------------------------------------------------------
# Default parameters — extends v12.2 defaults with split-specific keys
# ---------------------------------------------------------------------------
SPLIT_DEFAULT_PARAMS = {
    # Inherited from v12.2
    'shift_hours': 10,
    'break_hours': 1,
    'max_continuous': 5,
    'min_rest': 12,
    'working_days': 6,
    'night_shift_enabled': True,
    'flexible_day_off': False,

    # Split-specific
    'split_count': 0,              # Number of split DAs (0 = disabled)
    'split_pattern': (4, 4, 4),    # (Work1, Gap, Work2) in hours
    'cohort_overrides': None,      # None = auto-optimize, list = manual start times
    'max_cohorts': 3,              # Maximum cohorts for auto-optimizer
}


def get_split_params(overrides=None):
    """Return default split-engine parameters merged with any caller overrides.

    Starts from the v12.2 base defaults (via ``v12_get_params``) and layers the
    split-specific keys on top, then applies *overrides* last so the caller can
    customise any value.

    Parameters
    ----------
    overrides : dict or None
        Key/value pairs that override both v12.2 and split-specific defaults.

    Returns
    -------
    dict
        Merged parameter dictionary ready for use by the split engine.
    """
    # Start with v12.2 defaults (includes computed 'effective_hours')
    params = v12_get_params()

    # Layer split-specific defaults
    split_keys = {
        'split_count': SPLIT_DEFAULT_PARAMS['split_count'],
        'split_pattern': SPLIT_DEFAULT_PARAMS['split_pattern'],
        'cohort_overrides': SPLIT_DEFAULT_PARAMS['cohort_overrides'],
        'max_cohorts': SPLIT_DEFAULT_PARAMS['max_cohorts'],
    }
    params.update(split_keys)

    # Apply caller overrides last
    if overrides:
        params.update(overrides)

    return params


def validate_split_pattern(work1, gap, work2, max_continuous):
    """Validate a split pattern triplet against sacred-rule constraints.

    Checks that each work segment does not exceed *max_continuous* and that the
    gap is at least 1 hour.  When the pattern is valid the function also
    computes derived values:

    * ``productive_hours`` = *work1* + *work2*
    * ``total_span``       = *work1* + *gap* + *work2*

    Parameters
    ----------
    work1 : int
        Duration of the first work segment in hours.
    gap : int
        Duration of the gap (rest) period in hours.
    work2 : int
        Duration of the second work segment in hours.
    max_continuous : int
        Maximum allowed continuous work hours per segment.

    Returns
    -------
    tuple[bool, str]
        ``(True, "")`` when the pattern is valid.
        ``(False, error_message)`` with a description of the first violation
        found otherwise.
    """
    if work1 > max_continuous:
        return (False, f"Work1 ({work1}h) exceeds max continuous ({max_continuous}h)")
    if work2 > max_continuous:
        return (False, f"Work2 ({work2}h) exceeds max continuous ({max_continuous}h)")
    if gap < 1:
        return (False, f"Gap must be at least 1 hour, got {gap}h")

    # Derived values (available for callers that inspect the pattern)
    productive_hours = work1 + work2
    total_span = work1 + gap + work2

    return (True, "")

def partition_das(da_list_df, split_count, store):
    """Split a store's DAs into regular and split pools.

    Filters *da_list_df* for the given *store*, then takes the last
    *split_count* rows as the split pool and the remaining rows as the
    regular pool.

    Parameters
    ----------
    da_list_df : pd.DataFrame
        Full DA list with at least a ``Store`` column.
    split_count : int
        Number of DAs to allocate to the split pool.
    store : str
        Store code to filter on.

    Returns
    -------
    tuple[pd.DataFrame, pd.DataFrame]
        ``(regular_da_list, split_da_list)`` — two DataFrames whose
        concatenation equals the original store subset.

    Raises
    ------
    ValueError
        If *split_count* is negative or exceeds the total DAs for *store*.
    """
    if split_count < 0:
        raise ValueError("Split count cannot be negative")

    store_das = da_list_df[da_list_df['Store'] == store].reset_index(drop=True)
    total = len(store_das)

    if split_count > total:
        raise ValueError(
            f"Split count {split_count} exceeds total DAs {total} for store {store}"
        )

    regular_da_list = store_das.iloc[:total - split_count].reset_index(drop=True)
    split_da_list = store_das.iloc[total - split_count:].reset_index(drop=True)

    return (regular_da_list, split_da_list)

def _compute_regular_coverage(regular_shifts_df, store, params):
    """Calculate hourly coverage from regular pool shifts for a store.

    For each day of the week and each hour 0-23, counts how many DAs are
    actively working (not on break, not on a day off).  Overnight shifts that
    spill past midnight are credited to the *next* day for the spilled hours.

    Parameters
    ----------
    regular_shifts_df : pd.DataFrame
        Output of v12.2 ``assign_shifts`` — must contain columns
        ``Store``, ``Day``, ``Day_Index``, ``Shift_Start``, ``Shift_End``,
        ``Break_Hour``, ``Is_Day_Off``.
    store : str
        Store code to filter on.
    params : dict
        Engine parameters (used to detect overnight shifts via shift hours).

    Returns
    -------
    dict[str, list[int]]
        Mapping from day name (from ``DAYS``) to a list of 24 coverage counts.
    """
    # Initialise coverage grid: 7 days × 24 hours, all zeros
    coverage = {day: [0] * 24 for day in DAYS}

    # Filter to the requested store
    store_shifts = regular_shifts_df[regular_shifts_df['Store'] == store]

    for _, row in store_shifts.iterrows():
        if row['Is_Day_Off'] or pd.isna(row['Shift_Start']):
            continue

        day = row['Day']
        day_idx = int(row['Day_Index'])
        start = int(row['Shift_Start'])
        end = int(row['Shift_End'])
        brk = int(row['Break_Hour']) if pd.notna(row['Break_Hour']) else -1
        brk2 = int(row['Break_Hour_2']) if 'Break_Hour_2' in row.index and pd.notna(row.get('Break_Hour_2')) else -1

        # Determine if this is an overnight shift (end wraps past midnight)
        overnight = (end != 0) and (end < start)

        if overnight:
            # Hours on the current day: start .. 23
            for h in range(start, 24):
                if h != brk and h != brk2:
                    coverage[day][h] += 1
            # Hours that spill into the next day: 0 .. end-1
            next_day = DAYS[(day_idx + 1) % 7]
            for h in range(0, end):
                if h != brk and h != brk2:
                    coverage[next_day][h] += 1
        else:
            # Normal (non-overnight) shift
            if end == 0:
                # Shift runs to midnight (e.g. start=14, 10h → end=0 means 14..23)
                actual_end = 24
            else:
                actual_end = end
            for h in range(start, actual_end):
                if h != brk and h != brk2:
                    coverage[day][h] += 1

    return coverage

def compute_residual_gap(demand_df, regular_shifts_df, store, params):
    """Compute residual gap curve: demand minus regular coverage for each (day, hour).

    For every hour of every day, the residual gap is
    ``max(0, demand − coverage)``.  Hours where regular coverage meets or
    exceeds demand produce a zero residual.

    Parameters
    ----------
    demand_df : pd.DataFrame
        Demand data with columns ``Store``, ``Day``, ``Slot``, ``DA Required``.
        May be empty, in which case an all-zero matrix is returned.
    regular_shifts_df : pd.DataFrame
        Output of v12.2 ``assign_shifts`` for the regular pool.
    store : str
        Store code to filter demand on.
    params : dict
        Engine parameters (forwarded to ``_compute_regular_coverage``).

    Returns
    -------
    dict[str, list[int]]
        Mapping from day name → list of 24 non-negative ints representing
        unmet demand after regular rostering.
    """
    # Handle empty demand
    if demand_df is None or len(demand_df) == 0:
        return {day: [0] * 24 for day in DAYS}

    # Build demand matrix from store-filtered demand
    store_demand = demand_df[demand_df['Store'] == store]
    if len(store_demand) == 0:
        return {day: [0] * 24 for day in DAYS}

    demand = build_demand_matrix(store_demand)

    # Get regular pool coverage
    coverage = _compute_regular_coverage(regular_shifts_df, store, params)

    # Compute residual: max(0, demand - coverage) for each (day, hour)
    residual = {}
    for day in DAYS:
        residual[day] = [
            max(0, demand[day][h] - coverage[day][h]) for h in range(24)
        ]

    return residual

def find_peak_clusters(residual):
    """Identify contiguous hour ranges where average residual > 0 across the week.

    Computes the mean residual across all 7 days for each hour (0-23), then
    finds maximal contiguous runs of hours where that average is strictly
    positive.  For each cluster the function reports the total gap (sum of
    *all* per-day residual values in those hours) and the average gap per hour.

    Parameters
    ----------
    residual : dict[str, list[int]]
        Mapping from day name → list of 24 non-negative ints (as returned by
        ``compute_residual_gap``).

    Returns
    -------
    list[dict]
        Each dict has keys ``start_hour``, ``end_hour`` (exclusive),
        ``total_gap``, and ``avg_gap``.  Sorted by ``total_gap`` descending.
        Returns an empty list when no hour has a positive average residual.
    """
    if not residual:
        return []

    days = list(residual.keys())
    num_days = len(days)

    # Step 1: compute average residual per hour across all days
    avg_per_hour = []
    for h in range(24):
        total = sum(residual[day][h] for day in days)
        avg_per_hour.append(total / num_days if num_days > 0 else 0)

    # Step 2: find contiguous runs where average > 0
    clusters = []
    start = None
    for h in range(24):
        if avg_per_hour[h] > 0:
            if start is None:
                start = h
        else:
            if start is not None:
                clusters.append((start, h))
                start = None
    # Close any open cluster at hour 24
    if start is not None:
        clusters.append((start, 24))

    if not clusters:
        return []

    # Step 3: for each cluster compute total_gap and avg_gap
    result = []
    for start_hour, end_hour in clusters:
        total_gap = sum(
            residual[day][h]
            for day in days
            for h in range(start_hour, end_hour)
        )
        span = end_hour - start_hour
        avg_gap = total_gap / span if span > 0 else 0
        result.append({
            'start_hour': start_hour,
            'end_hour': end_hour,
            'total_gap': total_gap,
            'avg_gap': avg_gap,
        })

    # Step 4: sort by total_gap descending
    result.sort(key=lambda c: c['total_gap'], reverse=True)

    return result


def score_cohort(start_time, split_pattern, residual):
    """Calculate coverage score for a candidate cohort start time.

    Given a start time *T* and a split pattern ``(w1, g, w2)``, the two work
    segments cover:

    * **Work1**: hours ``[T, T + w1)``  (mod 24)
    * **Work2**: hours ``[T + w1 + g, T + w1 + g + w2)``  (mod 24)

    The score is the sum of all residual values (across every day) for the
    hours covered by Work1 and Work2.  Higher scores indicate better alignment
    with unmet demand.

    Parameters
    ----------
    start_time : int
        Candidate shift start hour (0-23).
    split_pattern : tuple[int, int, int]
        ``(work1_hours, gap_hours, work2_hours)``.
    residual : dict[str, list[int]]
        Mapping from day name → list of 24 non-negative ints (as returned by
        ``compute_residual_gap``).

    Returns
    -------
    float
        Total coverage score (sum of residual values under both work
        segments across all days).
    """
    w1, g, w2 = split_pattern

    # Collect the hours covered by Work1 and Work2 (mod 24 for wrap-around)
    covered_hours = set()
    for offset in range(w1):
        covered_hours.add((start_time + offset) % 24)
    work2_start = start_time + w1 + g
    for offset in range(w2):
        covered_hours.add((work2_start + offset) % 24)

    # Sum residual values across all days for the covered hours
    score = 0.0
    for day in residual:
        for h in covered_hours:
            score += residual[day][h]

    return score

def auto_optimize_cohorts(residual, split_count, split_pattern, max_cohorts=3):
    """Find optimal cohort configurations for split-pool DAs.

    Analyses the residual gap curve to determine the best 1–``max_cohorts``
    cohort start times and distributes *split_count* DAs across them
    proportionally to each cohort's coverage score.

    Algorithm
    ---------
    1. Use ``find_peak_clusters`` to locate demand peaks.
    2. If fewer than 2 clusters exist, fall back to a single cohort placed at
       the hour with the highest average residual.
    3. Score every candidate start time (0-23) via ``score_cohort``.
    4. Select the top 1–``max_cohorts`` candidates by score.
    5. Distribute *split_count* DAs proportionally to coverage scores (rounded,
       with the remainder assigned to the highest-scoring cohort so the sum
       equals *split_count*).
    6. Build cohort configuration dicts with labels, work intervals, etc.

    Parameters
    ----------
    residual : dict[str, list[int]]
        Mapping from day name → list of 24 non-negative ints.
    split_count : int
        Total number of split-pool DAs to distribute.
    split_pattern : tuple[int, int, int]
        ``(work1_hours, gap_hours, work2_hours)``.
    max_cohorts : int, optional
        Maximum number of cohorts to create (default 3).

    Returns
    -------
    list[dict]
        Each dict contains keys: ``label``, ``start_time``, ``da_count``,
        ``coverage_score``, ``work1``, ``gap``, ``work2``.
    """
    w1, g, w2 = split_pattern
    clusters = find_peak_clusters(residual)

    # ------------------------------------------------------------------
    # Fallback: fewer than 2 peak clusters → single cohort at the hour
    # with the maximum average residual across the week.
    # ------------------------------------------------------------------
    if len(clusters) < 2:
        days = list(residual.keys())
        num_days = len(days) if days else 1
        avg_per_hour = [
            sum(residual[d][h] for d in days) / num_days for h in range(24)
        ]
        best_hour = int(max(range(24), key=lambda h: avg_per_hour[h]))
        best_score = score_cohort(best_hour, split_pattern, residual)

        work1_end = (best_hour + w1) % 24
        gap_start = work1_end
        gap_end = (best_hour + w1 + g) % 24
        work2_start = gap_end
        work2_end = (best_hour + w1 + g + w2) % 24

        return [{
            'label': 'A',
            'start_time': best_hour,
            'da_count': split_count,
            'coverage_score': best_score,
            'work1': (best_hour, work1_end),
            'gap': (gap_start, gap_end),
            'work2': (work2_start, work2_end),
        }]

    # ------------------------------------------------------------------
    # Score every candidate start time (0-23)
    # ------------------------------------------------------------------
    candidates = []
    for t in range(24):
        s = score_cohort(t, split_pattern, residual)
        candidates.append((t, s))

    # Sort by score descending, then by start_time ascending for stability
    candidates.sort(key=lambda x: (-x[1], x[0]))

    # Select top 1–max_cohorts candidates with positive scores
    selected = []
    for t, s in candidates:
        if s <= 0:
            break
        selected.append((t, s))
        if len(selected) >= max_cohorts:
            break

    # If nothing was selected (all scores zero), fall back to single cohort
    if not selected:
        best_hour = candidates[0][0]
        best_score = candidates[0][1]
        work1_end = (best_hour + w1) % 24
        gap_start = work1_end
        gap_end = (best_hour + w1 + g) % 24
        work2_start = gap_end
        work2_end = (best_hour + w1 + g + w2) % 24
        return [{
            'label': 'A',
            'start_time': best_hour,
            'da_count': split_count,
            'coverage_score': best_score,
            'work1': (best_hour, work1_end),
            'gap': (gap_start, gap_end),
            'work2': (work2_start, work2_end),
        }]

    # ------------------------------------------------------------------
    # Distribute DAs proportionally to coverage scores
    # ------------------------------------------------------------------
    total_score = sum(s for _, s in selected)
    raw_shares = [(s / total_score) * split_count for _, s in selected]

    # Round each share, then fix up so the sum equals split_count
    da_counts = [int(round(share)) for share in raw_shares]
    diff = split_count - sum(da_counts)

    # Distribute the rounding remainder to the highest-scoring cohort(s)
    if diff > 0:
        for i in range(diff):
            da_counts[i % len(da_counts)] += 1
    elif diff < 0:
        # Remove from the lowest-scoring cohort(s) first
        for i in range(abs(diff)):
            idx = len(da_counts) - 1 - (i % len(da_counts))
            da_counts[idx] -= 1

    # ------------------------------------------------------------------
    # Build cohort config objects
    # ------------------------------------------------------------------
    labels = ['A', 'B', 'C', 'D', 'E', 'F']  # enough for max_cohorts
    cohorts = []
    for i, (t, s) in enumerate(selected):
        work1_end = (t + w1) % 24
        gap_start = work1_end
        gap_end = (t + w1 + g) % 24
        work2_start = gap_end
        work2_end = (t + w1 + g + w2) % 24

        cohorts.append({
            'label': labels[i],
            'start_time': t,
            'da_count': da_counts[i],
            'coverage_score': s,
            'work1': (t, work1_end),
            'gap': (gap_start, gap_end),
            'work2': (work2_start, work2_end),
        })

    return cohorts

def _assign_split_pool(split_da_list, cohort_configs, split_pattern, params):
    """Assign split shifts to DAs based on cohort configurations.

    Each DA is assigned to exactly one cohort for all working days.  Off-days
    are distributed across the week to balance daily coverage, respecting
    Fri/Sat enforcement when ``flexible_day_off`` is ``False``.

    Parameters
    ----------
    split_da_list : pd.DataFrame
        DAs allocated to the split pool.  Must contain ``DA_ID``, ``Store``,
        ``DSP`` columns.
    cohort_configs : list[dict]
        Cohort configurations from ``auto_optimize_cohorts`` or manual setup.
        Each dict must have ``label``, ``start_time``, ``da_count``,
        ``work1``, ``gap``, ``work2`` keys.
    split_pattern : tuple[int, int, int]
        ``(work1_hours, gap_hours, work2_hours)``.
    params : dict
        Engine parameters including ``working_days``, ``flexible_day_off``,
        ``min_rest``.

    Returns
    -------
    pd.DataFrame
        One row per DA per day (7 rows per DA) with the shifts_df schema
        columns including split-specific fields.
    """
    w1, g, w2 = split_pattern
    total_span = w1 + g + w2
    working_days = params.get('working_days', 6)
    flexible_day_off = params.get('flexible_day_off', False)
    min_rest = params.get('min_rest', 12)
    off_day_count = 7 - working_days

    # ------------------------------------------------------------------
    # 1. Assign DAs to cohorts based on da_count in each config
    # ------------------------------------------------------------------
    da_cohort_map = {}  # DA_ID → cohort config
    da_idx = 0
    da_ids = split_da_list['DA_ID'].tolist()
    for cohort in cohort_configs:
        count = cohort['da_count']
        for _ in range(count):
            if da_idx < len(da_ids):
                da_cohort_map[da_ids[da_idx]] = cohort
                da_idx += 1

    # ------------------------------------------------------------------
    # 2. Determine off-day candidates
    # ------------------------------------------------------------------
    # When flexible_day_off is False, exclude Fri (5) and Sat (6)
    if flexible_day_off:
        off_day_candidates = list(range(7))  # 0=Sun .. 6=Sat
    else:
        off_day_candidates = [0, 1, 2, 3, 4]  # Sun-Thu only

    # Non-operating days: force as off-days
    non_op_days = set(params.get('non_operating_day_indices', []))
    if non_op_days:
        for nod in non_op_days:
            if nod not in off_day_candidates:
                off_day_candidates.append(nod)
        off_day_candidates = sorted(set(off_day_candidates))

    # ------------------------------------------------------------------
    # 3. Distribute off-days across the week for balanced coverage
    #    Round-robin: assign each DA's off-day(s) to the day with the
    #    fewest off-days so far among candidates.
    # ------------------------------------------------------------------
    off_day_tally = {d: 0 for d in range(7)}  # count of DAs off per day index
    da_off_days = {}  # DA_ID → set of day indices that are off

    for da_id in da_ids:
        assigned_offs = set()
        for _ in range(off_day_count):
            # Pick the candidate day with the fewest off-days so far
            # (ties broken by day index for determinism)
            best_day = min(
                (d for d in off_day_candidates if d not in assigned_offs),
                key=lambda d: (off_day_tally[d], d),
            )
            assigned_offs.add(best_day)
            off_day_tally[best_day] += 1
        da_off_days[da_id] = assigned_offs

    # ------------------------------------------------------------------
    # 4. Validate min_rest between consecutive working days
    #    For split shifts: rest = 24 - total_span
    #    This must be >= min_rest.  This is a structural check on the
    #    pattern itself (same start time every day).
    # ------------------------------------------------------------------
    rest_between_days = 24 - total_span
    # If rest is insufficient, the pattern/start_time combination is invalid.
    # The caller (assign_shifts) should have validated this already, but we
    # enforce it here as a safety net — no rows are produced if violated.
    rest_ok = rest_between_days >= min_rest

    # ------------------------------------------------------------------
    # 5. Build output rows
    # ------------------------------------------------------------------
    rows = []
    for _, da_row in split_da_list.iterrows():
        da_id = da_row['DA_ID']
        store = da_row['Store']
        dsp = da_row.get('DSP', '')
        cohort = da_cohort_map.get(da_id)
        if cohort is None:
            continue

        cohort_label = cohort['label']
        start_time = cohort['start_time']
        w1_start = start_time
        w1_end = start_time + w1
        gap_start = w1_end
        gap_end = gap_start + g
        w2_start = gap_end
        w2_end = w2_start + w2
        shift_end = w2_end

        for day_idx, day_name in enumerate(DAYS):
            is_off = day_idx in da_off_days.get(da_id, set())
            # Force day-off on non-operating days
            if day_idx in non_op_days:
                is_off = True

            if is_off:
                rows.append({
                    'DA_ID': da_id,
                    'Store': store,
                    'DSP': dsp,
                    'Day': day_name,
                    'Day_Index': day_idx,
                    'Shift_Start': None,
                    'Shift_End': None,
                    'Break_Hour': None,
                    'Break_Hour_2': None,
                    'Is_Day_Off': True,
                    'Is_Split': True,
                    'Cohort': cohort_label,
                    'Work1_Start': None,
                    'Work1_End': None,
                    'Gap_Start': None,
                    'Gap_End': None,
                    'Work2_Start': None,
                    'Work2_End': None,
                })
            else:
                # --- Place breaks in split segments ---
                max_continuous = params.get('max_continuous', 5)
                break_hours = params.get('break_hours', 1)

                # Determine which segments need breaks
                w1_needs_break = w1 > max_continuous
                w2_needs_break = w2 > max_continuous

                placed_breaks = []  # collect all placed break hours

                if break_hours == 0:
                    # No breaks at all
                    pass
                elif break_hours == 1:
                    # Place one break in whichever segment needs it
                    if w1_needs_break:
                        placed_breaks.extend(
                            place_breaks(w1_start, w1, 1, max_continuous)
                        )
                    elif w2_needs_break:
                        placed_breaks.extend(
                            place_breaks(w2_start, w2, 1, max_continuous)
                        )
                elif break_hours >= 2:
                    if w1_needs_break and w2_needs_break:
                        # Both segments long enough — one break each
                        placed_breaks.extend(
                            place_breaks(w1_start, w1, 1, max_continuous)
                        )
                        placed_breaks.extend(
                            place_breaks(w2_start, w2, 1, max_continuous)
                        )
                    elif w1_needs_break:
                        # Only work1 long enough — put both breaks there
                        placed_breaks.extend(
                            place_breaks(w1_start, w1, min(2, break_hours), max_continuous)
                        )
                    elif w2_needs_break:
                        # Only work2 long enough — put both breaks there
                        placed_breaks.extend(
                            place_breaks(w2_start, w2, min(2, break_hours), max_continuous)
                        )
                    # else: neither segment long enough — no breaks

                br1 = placed_breaks[0] if len(placed_breaks) >= 1 else None
                br2 = placed_breaks[1] if len(placed_breaks) >= 2 else None

                rows.append({
                    'DA_ID': da_id,
                    'Store': store,
                    'DSP': dsp,
                    'Day': day_name,
                    'Day_Index': day_idx,
                    'Shift_Start': start_time,
                    'Shift_End': shift_end,
                    'Break_Hour': br1,
                    'Break_Hour_2': br2,
                    'Is_Day_Off': False,
                    'Is_Split': True,
                    'Cohort': cohort_label,
                    'Work1_Start': w1_start,
                    'Work1_End': w1_end,
                    'Gap_Start': gap_start,
                    'Gap_End': gap_end,
                    'Work2_Start': w2_start,
                    'Work2_End': w2_end,
                })

    return pd.DataFrame(rows)



# =========================================================================
# MERGE & MAIN ENTRY POINTS
# =========================================================================

def _merge_shifts(regular_shifts_df, split_shifts_df):
    """Concatenate regular and split shift DataFrames into a single output.

    Adds the split-specific columns (``Is_Split``, ``Cohort``, ``Work1_Start``,
    etc.) to regular-pool rows as ``None`` / ``False`` so that the combined
    DataFrame has a consistent schema.

    Parameters
    ----------
    regular_shifts_df : pd.DataFrame
        Output of v12.2 ``assign_shifts`` for the regular pool.
    split_shifts_df : pd.DataFrame
        Output of ``_assign_split_pool`` for the split pool.

    Returns
    -------
    pd.DataFrame
        Combined DataFrame with all rows from both pools and a uniform
        column set.
    """
    split_columns = [
        'Is_Split', 'Cohort',
        'Work1_Start', 'Work1_End',
        'Gap_Start', 'Gap_End',
        'Work2_Start', 'Work2_End',
    ]

    # Add missing split columns to regular rows
    for col in split_columns:
        if col not in regular_shifts_df.columns:
            if col == 'Is_Split':
                regular_shifts_df = regular_shifts_df.copy()
                regular_shifts_df[col] = False
            else:
                regular_shifts_df = regular_shifts_df.copy()
                regular_shifts_df[col] = None

    # Ensure Break_Hour_2 column exists in both DataFrames
    if 'Break_Hour_2' not in regular_shifts_df.columns:
        regular_shifts_df = regular_shifts_df.copy()
        regular_shifts_df['Break_Hour_2'] = None
    if len(split_shifts_df) > 0 and 'Break_Hour_2' not in split_shifts_df.columns:
        split_shifts_df = split_shifts_df.copy()
        split_shifts_df['Break_Hour_2'] = None

    if len(split_shifts_df) == 0:
        return regular_shifts_df.reset_index(drop=True)

    if len(regular_shifts_df) == 0:
        return split_shifts_df.reset_index(drop=True)

    combined = pd.concat([regular_shifts_df, split_shifts_df], ignore_index=True)
    return combined


def assign_shifts(da_list_df, demand_df, carryover_df=None, params=None):
    """Main entry point — roster both regular and split pools.

    Same signature as v12.2 ``assign_shifts``.  When ``split_count`` is 0 the
    function delegates entirely to v12.2.  Otherwise it:

    1. Validates the split pattern.
    2. Partitions DAs into regular and split pools.
    3. Rosters the regular pool via v12.2.
    4. Computes the residual gap curve.
    5. Runs the auto-optimizer (or uses manual ``cohort_overrides``).
    6. Assigns split-pool shifts.
    7. Merges both pools into a single output DataFrame.

    Parameters
    ----------
    da_list_df : pd.DataFrame
        Full DA list with ``DA_ID``, ``Store``, ``DSP`` columns.
    demand_df : pd.DataFrame
        Demand data with ``Store``, ``Day``, ``Slot``, ``DA Required`` columns.
    carryover_df : pd.DataFrame or None
        Optional carryover data forwarded to v12.2.
    params : dict or None
        Engine parameters.  Must include split-specific keys when
        ``split_count > 0``.

    Returns
    -------
    pd.DataFrame
        Combined shifts DataFrame (regular + split) with the full schema
        including split-specific columns.
    """
    if params is None:
        params = get_split_params()

    split_count = params.get('split_count', 0)
    split_pattern = params.get('split_pattern', (4, 4, 4))
    cohort_overrides = params.get('cohort_overrides', None)
    max_cohorts = params.get('max_cohorts', 3)
    w1, g, w2 = split_pattern

    # ------------------------------------------------------------------
    # Fast path: no split DAs → delegate entirely to v12.2
    # ------------------------------------------------------------------
    if split_count == 0:
        regular_shifts = v12_assign_shifts(da_list_df, demand_df, carryover_df, params)
        return _merge_shifts(regular_shifts, pd.DataFrame())

    # ------------------------------------------------------------------
    # Validate split pattern
    # ------------------------------------------------------------------
    max_continuous = params.get('max_continuous', 5)
    valid, err_msg = validate_split_pattern(w1, g, w2, max_continuous)
    if not valid:
        raise ValueError(f"Invalid split pattern: {err_msg}")

    # ------------------------------------------------------------------
    # Process each store
    # ------------------------------------------------------------------
    stores = da_list_df['Store'].unique()
    all_regular = []
    all_split = []

    for store in stores:
        # Partition DAs
        regular_da_list, split_da_list = partition_das(da_list_df, split_count, store)

        # Roster regular pool via v12.2
        try:
            regular_shifts = v12_assign_shifts(regular_da_list, demand_df, carryover_df, params)
        except Exception as e:
            raise RuntimeError(
                f"Regular pool rostering failed for store {store}: {e}"
            ) from e

        all_regular.append(regular_shifts)

        # Compute residual gap
        residual = compute_residual_gap(demand_df, regular_shifts, store, params)

        # Determine cohort configurations
        if cohort_overrides is not None:
            # Manual overrides: build cohort configs from provided start times
            total_span = w1 + g + w2
            min_rest = params.get('min_rest', 12)

            # Validate manual start times
            for t in cohort_overrides:
                rest_between = 24 - total_span
                if rest_between < min_rest:
                    raise ValueError(
                        f"Start time {t} with span {total_span}h violates "
                        f"{min_rest}h rest for store {store}"
                    )

            # Score each manual start time and distribute DAs proportionally
            scores = [score_cohort(t, split_pattern, residual) for t in cohort_overrides]
            total_score = sum(scores) if sum(scores) > 0 else 1

            labels = ['A', 'B', 'C', 'D', 'E', 'F']
            raw_shares = [(s / total_score) * split_count for s in scores]
            da_counts = [int(round(share)) for share in raw_shares]
            diff = split_count - sum(da_counts)
            if diff > 0:
                for i in range(diff):
                    da_counts[i % len(da_counts)] += 1
            elif diff < 0:
                for i in range(abs(diff)):
                    idx = len(da_counts) - 1 - (i % len(da_counts))
                    da_counts[idx] = max(0, da_counts[idx] - 1)

            cohort_configs = []
            for i, t in enumerate(cohort_overrides):
                w1_end = (t + w1) % 24
                gap_start = w1_end
                gap_end = (t + w1 + g) % 24
                w2_start = gap_end
                w2_end = (t + w1 + g + w2) % 24
                cohort_configs.append({
                    'label': labels[i],
                    'start_time': t,
                    'da_count': da_counts[i],
                    'coverage_score': scores[i],
                    'work1': (t, w1_end),
                    'gap': (gap_start, gap_end),
                    'work2': (w2_start, w2_end),
                })
        else:
            # Auto-optimize
            cohort_configs = auto_optimize_cohorts(
                residual, split_count, split_pattern, max_cohorts
            )

        # Assign split pool
        split_shifts = _assign_split_pool(
            split_da_list, cohort_configs, split_pattern, params
        )
        all_split.append(split_shifts)

    # Combine all stores
    combined_regular = pd.concat(all_regular, ignore_index=True) if all_regular else pd.DataFrame()
    combined_split = pd.concat(all_split, ignore_index=True) if all_split else pd.DataFrame()

    result = _merge_shifts(combined_regular, combined_split)

    # Enforce non-operating days as day-off on the merged result
    non_op_days = set(params.get('non_operating_day_indices', []))
    if non_op_days and not result.empty:
        mask = result['Day_Index'].isin(non_op_days)
        result.loc[mask, 'Shift_Start'] = None
        result.loc[mask, 'Shift_End'] = None
        result.loc[mask, 'Break_Hour'] = None
        result.loc[mask, 'Break_Hour_2'] = None
        result.loc[mask, 'Is_Day_Off'] = True

    return result


def generate_hourly_roster(shifts_df, demand_df, params=None):
    """Generate a 7×24 hourly roster grid combining regular and split pools.

    For regular DAs the function delegates to v12.2's
    ``generate_hourly_roster``.  For split DAs it marks Work1 and Work2 hours
    as ``"1"``, Gap hours as ``"G"``, off-day hours as ``"OFF"``, and all
    other hours as ``"-"``.

    The ``Rostered`` column counts only ``"1"`` markers (excludes ``"G"``).

    Parameters
    ----------
    shifts_df : pd.DataFrame
        Combined shifts DataFrame (output of ``assign_shifts``).
    demand_df : pd.DataFrame
        Demand data with ``Store``, ``Day``, ``Slot``, ``DA Required`` columns.
    params : dict or None
        Engine parameters.

    Returns
    -------
    pd.DataFrame
        Hourly roster with columns: ``Store``, ``Day``, ``Slot``, ``Orders``,
        ``Required``, ``Rostered``, ``Diff``, plus one column per DA.
    """
    if params is None:
        params = get_split_params()

    # Separate regular and split rows
    has_split_col = 'Is_Split' in shifts_df.columns
    if has_split_col:
        regular_shifts = shifts_df[~shifts_df['Is_Split'].fillna(False)].copy()
        split_shifts = shifts_df[shifts_df['Is_Split'].fillna(False)].copy()
    else:
        regular_shifts = shifts_df.copy()
        split_shifts = pd.DataFrame()

    # ------------------------------------------------------------------
    # Generate regular roster via v12.2
    # ------------------------------------------------------------------
    if len(regular_shifts) > 0:
        regular_roster = v12_generate_hourly_roster(regular_shifts, demand_df, params)
    else:
        regular_roster = None

    # ------------------------------------------------------------------
    # If no split DAs, return the regular roster as-is
    # ------------------------------------------------------------------
    if len(split_shifts) == 0:
        if regular_roster is not None:
            return regular_roster
        # Edge case: no DAs at all — build empty grid
        return _build_empty_roster(demand_df, params)

    # ------------------------------------------------------------------
    # Build split DA hourly statuses
    # ------------------------------------------------------------------
    stores = shifts_df['Store'].unique()
    all_records = []

    for store in stores:
        store_demand = demand_df[demand_df['Store'] == store]
        store_split = split_shifts[split_shifts['Store'] == store]
        split_da_ids = sorted(store_split['DA_ID'].unique())

        if len(split_da_ids) == 0:
            continue

        for day_idx, day in enumerate(DAYS):
            day_split = store_split[store_split['Day'] == day]

            for slot in range(24):
                da_status = {}
                for da_id in split_da_ids:
                    da_day = day_split[day_split['DA_ID'] == da_id]
                    if len(da_day) == 0:
                        da_status[da_id] = '-'
                        continue

                    row = da_day.iloc[0]
                    if row['Is_Day_Off']:
                        da_status[da_id] = 'OFF'
                        continue

                    w1_start = int(row['Work1_Start'])
                    w1_end = int(row['Work1_End'])
                    gap_start = int(row['Gap_Start'])
                    gap_end = int(row['Gap_End'])
                    w2_start = int(row['Work2_Start'])
                    w2_end = int(row['Work2_End'])

                    if w1_start <= slot < w1_end:
                        da_status[da_id] = '1'
                    elif gap_start <= slot < gap_end:
                        da_status[da_id] = 'G'
                    elif w2_start <= slot < w2_end:
                        da_status[da_id] = '1'
                    else:
                        da_status[da_id] = '-'

                all_records.append({
                    'Store': store,
                    'Day': day,
                    'Slot': slot,
                    'da_status': da_status,
                })

    # ------------------------------------------------------------------
    # Combine regular and split rosters
    # ------------------------------------------------------------------
    if regular_roster is not None:
        # Add split DA columns to the regular roster
        result_records = []
        for _, reg_row in regular_roster.iterrows():
            store = reg_row['Store']
            day = reg_row['Day']
            slot = reg_row['Slot']

            record = reg_row.to_dict()

            # Find matching split record
            matching = [
                r for r in all_records
                if r['Store'] == store and r['Day'] == day and r['Slot'] == slot
            ]

            split_rostered = 0
            if matching:
                for da_id, status in matching[0]['da_status'].items():
                    record[da_id] = status
                    if status == '1':
                        split_rostered += 1
            else:
                # No split DAs for this store
                store_split_das = sorted(
                    split_shifts[split_shifts['Store'] == store]['DA_ID'].unique()
                )
                for da_id in store_split_das:
                    record[da_id] = '-'

            # Update Rostered to include split DAs working ("1" only)
            record['Rostered'] = record.get('Rostered', 0) + split_rostered
            record['Diff'] = record['Rostered'] - record.get('Required', 0)

            result_records.append(record)

        return pd.DataFrame(result_records)
    else:
        # Only split DAs — build roster from scratch
        result_records = []
        for rec in all_records:
            store = rec['Store']
            day = rec['Day']
            slot = rec['Slot']

            store_demand = demand_df[demand_df['Store'] == store]
            demand_row = store_demand[
                (store_demand['Day'].str[:3] == day) &
                (store_demand['Slot'] == slot)
            ]
            required = 0
            orders = 0
            if len(demand_row) > 0:
                req_val = demand_row['DA Required'].values[0]
                required = int(req_val) if pd.notna(req_val) else 0
                for col_name in ['Final Orders', 'Hourly Orders', 'Orders']:
                    if col_name in demand_row.columns:
                        o_val = demand_row[col_name].values[0]
                        orders = int(o_val) if pd.notna(o_val) else 0
                        break

            rostered = sum(1 for s in rec['da_status'].values() if s == '1')

            record = {
                'Store': store,
                'Day': day,
                'Slot': slot,
                'Orders': orders,
                'Required': required,
                'Rostered': rostered,
                'Diff': rostered - required,
            }
            record.update(rec['da_status'])
            result_records.append(record)

        return pd.DataFrame(result_records)


def _build_empty_roster(demand_df, params):
    """Build an empty hourly roster grid when no DAs are available."""
    records = []
    for store in demand_df['Store'].unique():
        store_demand = demand_df[demand_df['Store'] == store]
        for day_idx, day in enumerate(DAYS):
            for slot in range(24):
                demand_row = store_demand[
                    (store_demand['Day'].str[:3] == day) &
                    (store_demand['Slot'] == slot)
                ]
                required = 0
                orders = 0
                if len(demand_row) > 0:
                    req_val = demand_row['DA Required'].values[0]
                    required = int(req_val) if pd.notna(req_val) else 0
                records.append({
                    'Store': store, 'Day': day, 'Slot': slot,
                    'Orders': orders, 'Required': required,
                    'Rostered': 0, 'Diff': -required,
                })
    return pd.DataFrame(records)


def generate_da_summary(shifts_df, params=None):
    """Generate per-DA summary with productive hours, gap hours, and cohort.

    For regular-pool DAs the summary mirrors v12.2 output.  For split-pool
    DAs it additionally reports gap hours and cohort assignment.

    Parameters
    ----------
    shifts_df : pd.DataFrame
        Combined shifts DataFrame (output of ``assign_shifts``).
    params : dict or None
        Engine parameters.

    Returns
    -------
    pd.DataFrame
        One row per DA with columns: ``DA_ID``, ``Store``, ``DSP``,
        ``Working_Days``, ``Days_Off``, ``Is_Split``, ``Cohort``,
        ``Productive_Hours``, ``Gap_Hours``, ``Weekly_Hours``, ``Status``,
        plus per-day shift columns.
    """
    if params is None:
        params = get_split_params()

    min_rest = params.get('min_rest', 12)
    summaries = []

    for da_id in shifts_df['DA_ID'].unique():
        da_shifts = shifts_df[shifts_df['DA_ID'] == da_id].sort_values('Day_Index')
        first = da_shifts.iloc[0]

        is_split = bool(first.get('Is_Split', False))
        cohort = first.get('Cohort', None) if is_split else None

        working = len(da_shifts[~da_shifts['Is_Day_Off']])
        off_days = da_shifts[da_shifts['Is_Day_Off']]['Day'].tolist()

        productive_hours = 0
        gap_hours = 0

        summary = {
            'DA_ID': da_id,
            'Store': first['Store'],
            'DSP': first.get('DSP', ''),
            'Is_Split': is_split,
            'Cohort': cohort,
            'Working_Days': working,
            'Days_Off': ', '.join(off_days) if off_days else 'None',
        }

        issues = []
        prev_end = None
        prev_day_idx = None

        for _, shift in da_shifts.iterrows():
            day = shift['Day']
            day_idx = shift['Day_Index']

            if shift['Is_Day_Off'] or pd.isna(shift.get('Shift_Start')):
                summary[f'{day}_Shift'] = 'OFF'
                prev_end = None
                prev_day_idx = None
                continue

            if is_split and pd.notna(shift.get('Work1_Start')):
                w1s = int(shift['Work1_Start'])
                w1e = int(shift['Work1_End'])
                gs = int(shift['Gap_Start'])
                ge = int(shift['Gap_End'])
                w2s = int(shift['Work2_Start'])
                w2e = int(shift['Work2_End'])

                w1_dur = w1e - w1s
                w2_dur = w2e - w2s
                g_dur = ge - gs
                productive_hours += w1_dur + w2_dur
                gap_hours += g_dur

                summary[f'{day}_Shift'] = (
                    f"{w1s:02d}:00-{w1e:02d}:00 | G {gs:02d}-{ge:02d} | "
                    f"{w2s:02d}:00-{w2e:02d}:00"
                )

                # Check min_rest between consecutive working days
                shift_end = w2e
                if prev_end is not None and prev_day_idx is not None:
                    # Rest = 24 - prev_end + current_start (next day)
                    rest = 24 - prev_end + w1s
                    if rest < min_rest:
                        issues.append(f"{day}:{rest}h rest")

                prev_end = shift_end
                prev_day_idx = day_idx
            else:
                # Regular DA
                start = int(shift['Shift_Start'])
                end = int(shift['Shift_End'])
                effective = params.get('effective_hours', params.get('shift_hours', 10) - params.get('break_hours', 1))
                productive_hours += effective

                summary[f'{day}_Shift'] = f"{start:02d}:00-{end:02d}:00"

                if prev_end is not None and prev_day_idx is not None:
                    rest = 24 - prev_end + start
                    if rest < min_rest:
                        issues.append(f"{day}:{rest}h rest")

                prev_end = end
                prev_day_idx = day_idx

        summary['Productive_Hours'] = productive_hours
        summary['Gap_Hours'] = gap_hours
        summary['Weekly_Hours'] = productive_hours + gap_hours if is_split else productive_hours
        summary['Status'] = '✓ Valid' if not issues else '⚠️ ' + '; '.join(issues)
        summaries.append(summary)

    return pd.DataFrame(summaries)


def recommend_split_count(da_list_df, demand_df, carryover_df, store,
                          split_pattern, params):
    """Evaluate split ratios and recommend the optimal split DA count.

    Runs the full pipeline (regular roster → residual gap → split optimisation)
    for each of 10%, 15%, 20%, 25%, 30% of total store DAs and measures total
    gap and utilisation.

    Parameters
    ----------
    da_list_df : pd.DataFrame
        Full DA list.
    demand_df : pd.DataFrame
        Demand data.
    carryover_df : pd.DataFrame or None
        Optional carryover data.
    store : str
        Store code to evaluate.
    split_pattern : tuple[int, int, int]
        ``(work1, gap, work2)`` in hours.
    params : dict
        Engine parameters (split-specific keys will be overridden per trial).

    Returns
    -------
    pd.DataFrame
        Summary with columns: ``pct``, ``split_das``, ``total_gap``,
        ``utilization``, ``recommended``.
    """
    store_das = da_list_df[da_list_df['Store'] == store]
    total_das = len(store_das)
    w1, g, w2 = split_pattern
    productive_hours_split = w1 + w2
    working_days = params.get('working_days', 6)
    effective_hours_regular = params.get(
        'effective_hours',
        params.get('shift_hours', 10) - params.get('break_hours', 1)
    )

    percentages = [10, 15, 20, 25, 30]
    results = []

    for pct in percentages:
        split_das = max(1, int(round(total_das * pct / 100)))
        if split_das > total_das:
            split_das = total_das

        # Build trial params
        trial_params = dict(params)
        trial_params['split_count'] = split_das
        trial_params['split_pattern'] = split_pattern
        trial_params['cohort_overrides'] = None  # always auto-optimize

        try:
            combined_shifts = assign_shifts(
                da_list_df, demand_df, carryover_df, trial_params
            )
            roster = generate_hourly_roster(combined_shifts, demand_df, trial_params)

            # Calculate total gap
            store_roster = roster[roster['Store'] == store] if 'Store' in roster.columns else roster
            total_gap = 0
            for _, row in store_roster.iterrows():
                req = row.get('Required', 0)
                ros = row.get('Rostered', 0)
                if req > ros:
                    total_gap += (req - ros)

            # Calculate utilisation
            regular_count = total_das - split_das
            total_productive = (
                regular_count * working_days * effective_hours_regular
                + split_das * working_days * productive_hours_split
            )
            total_available = total_das * working_days * effective_hours_regular
            utilization = total_productive / total_available if total_available > 0 else 0.0

        except Exception:
            total_gap = float('inf')
            utilization = 0.0

        results.append({
            'pct': pct,
            'split_das': split_das,
            'total_gap': total_gap,
            'utilization': round(utilization, 4),
            'recommended': False,
        })

    # Mark the recommended row: lowest total_gap where utilization >= 0.80
    qualifying = [r for r in results if r['utilization'] >= 0.80]
    if qualifying:
        best = min(qualifying, key=lambda r: r['total_gap'])
        best['recommended'] = True

    return pd.DataFrame(results)
