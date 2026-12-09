"""Shared candle cache in paper_bot: one HL fetch per coin per bar, served to every bot."""
import paper_bot as pb

BAR = 15 * 60 * 1000
CLOSE = 1_000 * BAR                       # a bar close


def _candles(start, end):
    return [{"t": t, "T": t + BAR - 1, "c": "1"} for t in range(start - start % BAR, end, BAR)]


def _fetcher(calls):
    def fetch(s, e):
        calls.append((s, e))
        return _candles(s, e)
    return fetch


def test_second_bot_after_the_close_reads_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "CANDLE_CACHE_DIR", str(tmp_path))
    now = CLOSE + 40_000
    monkeypatch.setattr(pb, "now_ms", lambda: now)
    calls = []
    a = pb.cached_candles("BTC", "15m", BAR, now - 30 * BAR, now, _fetcher(calls), now=now)
    b = pb.cached_candles("BTC", "15m", BAR, now - 30 * BAR, now, _fetcher(calls), now=now)
    assert len(calls) == 1 and a == b


def test_shorter_lookback_is_sliced_and_longer_refetches(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "CANDLE_CACHE_DIR", str(tmp_path))
    now = CLOSE + 40_000
    monkeypatch.setattr(pb, "now_ms", lambda: now)
    calls = []
    pb.cached_candles("BTC", "15m", BAR, now - 30 * BAR, now, _fetcher(calls), now=now)
    short = pb.cached_candles("BTC", "15m", BAR, now - 10 * BAR, now, _fetcher(calls), now=now)
    assert len(calls) == 1 and all(c["T"] >= now - 10 * BAR for c in short) and len(short) == 11
    pb.cached_candles("BTC", "15m", BAR, now - 50 * BAR, now, _fetcher(calls), now=now)
    assert len(calls) == 2


def test_cache_from_before_the_latest_close_is_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "CANDLE_CACHE_DIR", str(tmp_path))
    t1 = CLOSE + 40_000
    monkeypatch.setattr(pb, "now_ms", lambda: t1)
    calls = []
    pb.cached_candles("BTC", "15m", BAR, t1 - 30 * BAR, t1, _fetcher(calls), now=t1)
    t2 = CLOSE + BAR + 40_000                                      # next bar has closed
    monkeypatch.setattr(pb, "now_ms", lambda: t2)
    pb.cached_candles("BTC", "15m", BAR, t2 - 30 * BAR, t2, _fetcher(calls), now=t2)
    assert len(calls) == 2


def test_fetch_right_after_the_close_is_not_shared(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "CANDLE_CACHE_DIR", str(tmp_path))
    now = CLOSE + 5_000                                            # before the settle window
    monkeypatch.setattr(pb, "now_ms", lambda: now)
    calls = []
    pb.cached_candles("xyz:AAPL", "15m", BAR, now - 30 * BAR, now, _fetcher(calls), now=now)
    pb.cached_candles("xyz:AAPL", "15m", BAR, now - 30 * BAR, now, _fetcher(calls), now=now)
    assert len(calls) == 2
