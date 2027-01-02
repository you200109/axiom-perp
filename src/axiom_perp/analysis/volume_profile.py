"""Volume Profile and cumulative-delta approximations derived from OHLCV bars.

The engine only ever sees one OHLCV row per bar, so both tools are explicit
approximations of order-flow concepts:

* **Volume Profile** - each bar's volume is distributed uniformly across its
  high-low range (the classic OHLCV volume-at-price approximation). Over a
  rolling window of the last ``lookback`` bars the Point of Control (POC) is the
  centre of the highest-volume price bin and the Value Area (VAH/VAL) is grown
  greedily from the POC, each step adding whichever adjacent bin holds more
  volume, until ``value_area_pct`` of the window volume is enclosed.
* **Cumulative delta** - the close-location (tick-rule) proxy
  ``delta = volume * ((close - low) - (high - close)) / (high - low)``: bars that
  close near their high carry positive delta (buyers), bars that close near their
  low carry negative delta (sellers). Regular divergences compare consecutive
  swing highs/lows in price against the cumulative delta at the same pivots.

Both are causal: the snapshot at bar ``i`` reads only bars ``<= i``, and a
divergence is stamped with the bar at which its swing pivot was confirmed.
"""

from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .models import DeltaDivergence, VolumeProfile, VolumeProfileRow


def bar_delta(high: np.ndarray, low: np.ndarray, close: np.ndarray, volume: np.ndarray) -> np.ndarray:
    """Close-location delta proxy per bar, in volume units.

    ``close == high`` -> ``+volume``; ``close == low`` -> ``-volume``;
    ``close == (high + low) / 2`` -> ``0``; zero-range bars contribute ``0``.
    """
    high = np.asarray(high, dtype="float64")
    low = np.asarray(low, dtype="float64")
    close = np.asarray(close, dtype="float64")
    volume = np.asarray(volume, dtype="float64")
    span = high - low
    safe_span = np.where(span > 0, span, 1.0)
    position = np.where(span > 0, ((close - low) - (high - close)) / safe_span, 0.0)
    # A corrupt bar (NaN/inf in any field) contributes no delta instead of
    # poisoning the cumulative series and every later divergence comparison.
    finite = np.isfinite(high) & np.isfinite(low) & np.isfinite(close) & np.isfinite(volume)
    delta = volume * np.clip(position, -1.0, 1.0)
    return np.where(finite, delta, 0.0)


def cumulative_delta(deltas: np.ndarray) -> np.ndarray:
    """Running sum of bar deltas (anchored at the first bar of the series)."""
    return np.cumsum(np.asarray(deltas, dtype="float64"))


class VolumeProfileCalculator:
    """Rolling OHLCV volume-at-price profile with a causal value area."""

    def __init__(
        self,
        *,
        lookback: int = 96,
        bins: int = 32,
        value_area_pct: float = 0.70,
        min_bars: int = 5,
    ) -> None:
        self.lookback = max(2, int(lookback))
        self.bins = max(4, int(bins))
        self.value_area_pct = float(min(0.95, max(0.20, value_area_pct)))
        self.min_bars = max(1, min(int(min_bars), self.lookback))

    def window_bounds(self, end_index: int) -> tuple[int, int]:
        """Inclusive ``(start, end)`` bar indices of the profile window."""
        return max(0, end_index - self.lookback + 1), end_index

    def snapshot(
        self,
        end_index: int,
        ts: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
        close: np.ndarray,
        volume: np.ndarray,
        *,
        with_rows: bool = True,
    ) -> VolumeProfile | None:
        """Volume profile as known at the close of bar ``end_index``.

        Only bars ``[end_index - lookback + 1, end_index]`` are read, so the
        result is identical when the series is truncated after ``end_index``.
        """
        total = int(len(close))
        if end_index < 0 or end_index >= total:
            return None
        start = max(0, end_index - self.lookback + 1)
        if end_index - start + 1 < self.min_bars:
            return None

        h = np.asarray(high[start : end_index + 1], dtype="float64")
        l = np.asarray(low[start : end_index + 1], dtype="float64")
        c = np.asarray(close[start : end_index + 1], dtype="float64")
        v = np.asarray(volume[start : end_index + 1], dtype="float64")
        finite = np.isfinite(h) & np.isfinite(l) & np.isfinite(c) & np.isfinite(v) & (v > 0)
        if not np.any(finite):
            return None
        h, l, c, v = h[finite], l[finite], c[finite], v[finite]

        window_low = float(np.min(l))
        window_high = float(np.max(h))
        total_volume = float(np.sum(v))
        if total_volume <= 0 or window_high < window_low:
            return None

        start_ts = int(ts[start])
        end_ts = int(ts[end_index])
        if window_high - window_low <= max(1e-12, abs(window_high) * 1e-12):
            # Degenerate flat window: one price level holds all of the volume.
            rows = (
                [
                    VolumeProfileRow(
                        low=window_low,
                        high=window_high,
                        mid=window_low,
                        volume=total_volume,
                        share=1.0,
                        in_value_area=True,
                        poc=True,
                    )
                ]
                if with_rows
                else []
            )
            return VolumeProfile(
                index=end_index,
                ts=end_ts,
                lookback=self.lookback,
                bins=self.bins,
                start_ts=start_ts,
                low=window_low,
                high=window_high,
                poc=window_low,
                vah=window_high,
                val=window_low,
                total_volume=total_volume,
                value_area_volume=total_volume,
                value_area_pct=self.value_area_pct,
                value_area_share=1.0,
                rows=rows,
            )

        edges = np.linspace(window_low, window_high, self.bins + 1)
        lower = edges[:-1]
        upper = edges[1:]
        # Overlap of every bar's range with every price bin, then normalise each
        # bar so its full volume is distributed across the bins it touches.
        overlap = np.minimum(h[:, None], upper[None, :]) - np.maximum(l[:, None], lower[None, :])
        np.clip(overlap, 0.0, None, out=overlap)
        zero_range = (h - l) <= 0
        if np.any(zero_range):
            overlap[zero_range, :] = 0.0
            flat_bins = np.clip(
                np.searchsorted(edges, c[zero_range], side="right") - 1, 0, self.bins - 1
            )
            overlap[zero_range, flat_bins] = 1.0
        span_sum = overlap.sum(axis=1)
        valid = span_sum > 0
        weights = np.zeros_like(overlap)
        weights[valid] = overlap[valid] / span_sum[valid, None]
        hist = (weights * v[:, None]).sum(axis=0)
        hist_total = float(hist.sum())
        if hist_total <= 0:
            return None

        poc_index = int(np.argmax(hist))
        target = hist_total * self.value_area_pct
        lo_index = hi_index = poc_index
        accumulated = float(hist[poc_index])
        while accumulated < target and (lo_index > 0 or hi_index < self.bins - 1):
            above = float(hist[hi_index + 1]) if hi_index < self.bins - 1 else -1.0
            below = float(hist[lo_index - 1]) if lo_index > 0 else -1.0
            if above >= below:
                hi_index += 1
                accumulated += above
            else:
                lo_index -= 1
                accumulated += below

        poc = float((edges[poc_index] + edges[poc_index + 1]) * 0.5)
        vah = float(edges[hi_index + 1])
        val = float(edges[lo_index])
        rows: list[VolumeProfileRow] = []
        if with_rows:
            rows = [
                VolumeProfileRow(
                    low=float(edges[k]),
                    high=float(edges[k + 1]),
                    mid=float((edges[k] + edges[k + 1]) * 0.5),
                    volume=float(hist[k]),
                    share=float(hist[k] / hist_total),
                    in_value_area=bool(lo_index <= k <= hi_index),
                    poc=bool(k == poc_index),
                )
                for k in range(self.bins)
            ]
        return VolumeProfile(
            index=end_index,
            ts=end_ts,
            lookback=self.lookback,
            bins=self.bins,
            start_ts=start_ts,
            low=window_low,
            high=window_high,
            poc=poc,
            vah=vah,
            val=val,
            total_volume=total_volume,
            value_area_volume=float(accumulated),
            value_area_pct=self.value_area_pct,
            value_area_share=float(accumulated / hist_total),
            rows=rows,
        )


    def series(
        self,
        ts: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
        close: np.ndarray,
        volume: np.ndarray,
        *,
        chunk: int = 32,
    ) -> list[VolumeProfile | None]:
        """All causal snapshots ``0..len(close)-1`` as a list (``with_rows=False``).

        Exactly equivalent to calling :meth:`snapshot` at every index (bitwise
        identical ``poc``/``vah``/``val``/``total_volume``): the per-bar
        histogram is computed in dense vectorised batches over sliding windows
        using the same ``min/max/subtract/clip/divide/multiply/sum`` order as
        the scalar path, so the floating-point results are unchanged.  Windows
        that contain a corrupt bar, a zero-range bar, or fewer than
        ``min_bars`` bars fall back to the scalar implementation.
        """
        h = np.asarray(high, dtype="float64")
        l = np.asarray(low, dtype="float64")
        c = np.asarray(close, dtype="float64")
        v = np.asarray(volume, dtype="float64")
        ts_arr = np.asarray(ts, dtype="int64")
        total = int(len(c))
        L = self.lookback
        B = self.bins
        pct = self.value_area_pct
        min_bars = self.min_bars
        out: list[VolumeProfile | None] = [None] * total
        if total == 0:
            return out

        finite = np.isfinite(h) & np.isfinite(l) & np.isfinite(c) & np.isfinite(v) & (v > 0)
        bad_bar = (~finite) | (finite & ((h - l) <= 0))
        pref_bad = np.concatenate(([0], np.cumsum(bad_bar.astype(np.int64))))
        arange = np.arange(total)
        starts = np.maximum(0, arange - L + 1)
        bad_count = pref_bad[arange + 1] - pref_bad[starts]
        fast_mask = (arange >= min_bars - 1) & (bad_count == 0)
        fast_idx = np.nonzero(fast_mask)[0]

        hist_all = np.zeros((total, B), dtype="float64")
        edges_all = np.zeros((total, B + 1), dtype="float64")
        wl_all = np.zeros(total, dtype="float64")
        wh_all = np.zeros(total, dtype="float64")
        tv_all = np.zeros(total, dtype="float64")

        pad = L - 1
        l_in = np.where(finite, l, np.inf)
        h_in = np.where(finite, h, -np.inf)
        v_in = np.where(finite, v, 0.0)
        win_l = sliding_window_view(np.concatenate((np.full(pad, np.inf), l_in)), L)
        win_h = sliding_window_view(np.concatenate((np.full(pad, -np.inf), h_in)), L)
        win_v = sliding_window_view(np.concatenate((np.zeros(pad), v_in)), L)
        hwin = sliding_window_view(
            np.concatenate((np.zeros(pad), np.where(finite, h, 0.0))), L
        )
        lwin = sliding_window_view(
            np.concatenate((np.zeros(pad), np.where(finite, l, 0.0))), L
        )
        vwin = sliding_window_view(np.concatenate((np.zeros(pad), v_in)), L)
        vmask = sliding_window_view(
            np.concatenate((np.zeros(pad, dtype=bool), finite)), L
        )

        k = np.arange(B + 1, dtype="float64")
        chunk = max(1, int(chunk))
        ov_all = np.empty((chunk, L, B), dtype="float64")
        tmp_all = np.empty((chunk, L, B), dtype="float64")
        sp_all = np.empty((chunk, L), dtype="float64")

        def run_chunk(cs: int, ce: int, early: bool) -> None:
            n = ce - cs
            wl = win_l[cs:ce].min(axis=1)
            wh = win_h[cs:ce].max(axis=1)
            tv = win_v[cs:ce].sum(axis=1)
            wl_all[cs:ce] = wl
            wh_all[cs:ce] = wh
            tv_all[cs:ce] = tv
            delta = wh - wl
            step = delta / B
            ed = edges_all[cs:ce]
            ed[:] = k[None, :] * step[:, None] + wl[:, None]
            ed[:, -1] = wh
            upper = ed[:, 1:]
            lower = ed[:, :-1]
            hw = hwin[cs:ce]
            lw = lwin[cs:ce]
            vw = vwin[cs:ce]
            ov = ov_all[:n]
            tp = tmp_all[:n]
            sp = sp_all[:n]
            np.minimum(hw[:, :, None], upper[:, None, :], out=ov)
            np.maximum(lw[:, :, None], lower[:, None, :], out=tp)
            np.subtract(ov, tp, out=ov)
            np.maximum(ov, 0.0, out=ov)
            all_fast = bool(fast_mask[cs:ce].all())
            if early or not all_fast:
                np.multiply(ov, vmask[cs:ce][:, :, None], out=ov)
            np.sum(ov, axis=2, out=sp)
            if early or not all_fast:
                safe = np.where(sp > 0, sp, 1.0)
                np.divide(ov, safe[:, :, None], out=ov)
            else:
                np.divide(ov, sp[:, :, None], out=ov)
            np.multiply(ov, vw[:, :, None], out=ov)
            np.sum(ov, axis=1, out=hist_all[cs:ce])

        early_lo = min_bars - 1
        early_hi = min(L - 1, total)
        if early_lo < early_hi:
            for cs in range(early_lo, early_hi, chunk):
                run_chunk(cs, min(early_hi, cs + chunk), True)
            # The padded prefix sum groups its zeros differently from np.sum on
            # the short window; recompute it exactly for the short windows.
            for i in range(early_lo, early_hi):
                if fast_mask[i]:
                    tv_all[i] = np.sum(v[: i + 1])
        start_main = max(L - 1, min_bars - 1)
        for cs in range(start_main, total, chunk):
            run_chunk(cs, min(total, cs + chunk), False)

        nf = int(len(fast_idx))
        if nf:
            hf = hist_all[fast_idx]
            hist_total = hf.sum(axis=1)
            poc_idx = np.argmax(hf, axis=1)
            target = hist_total * pct
            lo = poc_idx.copy()
            hi = poc_idx.copy()
            rows = np.arange(nf)
            acc = hf[rows, poc_idx].astype("float64", copy=True)
            for _ in range(B + 1):
                need = acc < target
                if not need.any():
                    break
                hi_next = np.minimum(hi + 1, B - 1)
                lo_prev = np.maximum(lo - 1, 0)
                above = np.where(hi < B - 1, hf[rows, hi_next], -1.0)
                below = np.where(lo > 0, hf[rows, lo_prev], -1.0)
                take = above >= below
                take_hi = need & take
                take_lo = need & ~take
                hi += take_hi.astype(np.int64)
                lo -= take_lo.astype(np.int64)
                acc += np.where(take_hi, above, 0.0)
                acc += np.where(take_lo, below, 0.0)
            edf = edges_all[fast_idx]
            pv = (edf[rows, poc_idx] + edf[rows, poc_idx + 1]) * 0.5
            vahv = edf[rows, hi + 1]
            valv = edf[rows, lo]
            share = acc / hist_total
            for r in range(nf):
                i = int(fast_idx[r])
                start_idx = i - L + 1
                if start_idx < 0:
                    start_idx = 0
                out[i] = VolumeProfile(
                    index=i,
                    ts=int(ts_arr[i]),
                    lookback=L,
                    bins=B,
                    start_ts=int(ts_arr[start_idx]),
                    low=float(wl_all[i]),
                    high=float(wh_all[i]),
                    poc=float(pv[r]),
                    vah=float(vahv[r]),
                    val=float(valv[r]),
                    total_volume=float(tv_all[i]),
                    value_area_volume=float(acc[r]),
                    value_area_pct=pct,
                    value_area_share=float(share[r]),
                    rows=[],
                )

        slow_idx = np.nonzero((arange >= min_bars - 1) & (~fast_mask))[0]
        for i in slow_idx:
            out[int(i)] = self.snapshot(int(i), ts_arr, h, l, c, v, with_rows=False)
        return out


class DeltaDivergenceTracker:
    """Regular cumulative-delta divergences detected at confirmed swing pivots."""

    def __init__(self, *, min_strength: float = 0.05) -> None:
        self.min_strength = float(max(0.0, min(1.0, min_strength)))
        self.divergences: list[DeltaDivergence] = []
        self._last_high: tuple[int, float, float] | None = None
        self._last_low: tuple[int, float, float] | None = None

    def add_swing(
        self,
        *,
        kind: str,
        pivot_index: int,
        confirmed_index: int,
        price: float,
        ts: int,
        cvd: np.ndarray,
    ) -> DeltaDivergence | None:
        """Register a confirmed pivot; return a divergence if it completes one.

        ``cvd`` is the cumulative-delta series. Only values at or before
        ``pivot_index`` are read, so the divergence is knowable at
        ``confirmed_index`` (stamped on the result as ``index``).

        * bearish: price prints a higher high while cumulative delta at the new
          pivot is lower than at the previous pivot.
        * bullish: price prints a lower low while cumulative delta at the new
          pivot is higher than at the previous pivot.

        ``strength`` normalises the delta gap by the cumulative absolute delta
        traded between the two pivots (0 = no gap, 1 = the whole leg's delta was
        reversed). Gaps weaker than ``min_strength`` are ignored.
        """
        if kind not in {"high", "low"}:
            return None
        total = int(len(cvd))
        if pivot_index < 0 or pivot_index >= total:
            return None
        value = float(cvd[pivot_index])
        reference = self._last_high if kind == "high" else self._last_low
        if kind == "high":
            self._last_high = (pivot_index, float(price), value)
        else:
            self._last_low = (pivot_index, float(price), value)
        if reference is None:
            return None

        prev_index, prev_price, prev_value = reference
        if pivot_index <= prev_index:
            return None
        leg_abs = float(np.abs(np.diff(np.asarray(cvd[prev_index : pivot_index + 1], dtype="float64"))).sum())
        if leg_abs <= 0:
            return None
        if kind == "high":
            if price <= prev_price:
                return None
            strength = (prev_value - value) / leg_abs
            side = "bearish"
        else:
            if price >= prev_price:
                return None
            strength = (value - prev_value) / leg_abs
            side = "bullish"
        if not (np.isfinite(strength) and strength > 0 and strength >= self.min_strength):
            return None
        divergence = DeltaDivergence(
            index=int(confirmed_index),
            ts=int(ts),
            side=side,
            price=float(price),
            prev_price=float(prev_price),
            pivot_index=int(pivot_index),
            prev_pivot_index=int(prev_index),
            cvd=value,
            prev_cvd=prev_value,
            strength=float(min(1.0, strength)),
        )
        self.divergences.append(divergence)
        return divergence
