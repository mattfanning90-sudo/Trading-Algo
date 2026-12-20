"""Region registry integrity."""
from trading_algo import config
from trading_algo.regions import REGIONS, all_region_keys, get_region


def test_registered_regions():
    assert set(REGIONS) == {"ASX", "US", "FTSE", "TSX"}


def test_region_fields_populated():
    for key, r in REGIONS.items():
        assert r.key == key
        assert r.currency in {"AUD", "USD", "GBP", "CAD"}
        assert r.universe, f"{key} has empty universe"
        assert r.index_ticker
        assert r.market_open < r.market_close
        assert r.commission_bps >= 0 and r.min_commission >= 0


def test_no_duplicate_tickers_within_region():
    for r in REGIONS.values():
        assert len(r.universe) == len(set(r.universe))


def test_universe_larger_than_top_n():
    for r in REGIONS.values():
        assert len(r.universe) > r.params.top_n


def test_all_tickers_includes_index():
    r = get_region("US")
    assert r.index_ticker in r.all_tickers
    assert len(r.all_tickers) == len(r.universe) + 1


def test_ftse_quirks():
    ftse = get_region("FTSE")
    assert ftse.price_scale == 0.01          # pence -> pounds
    assert ftse.stamp_duty_bps > 0           # UK SDRT modelled
    assert all(t.endswith(".L") for t in ftse.universe)


def test_us_has_etfs():
    us = get_region("US")
    assert "SPY" in us.universe and "QQQ" in us.universe
    assert us.stamp_duty_bps == 0


def test_tsx_scaffold():
    tsx = get_region("TSX")
    assert tsx.currency == "CAD"
    assert tsx.index_ticker == "^GSPTSE"
    assert tsx.price_scale == 1.0 and tsx.stamp_duty_bps == 0
    assert all(t.endswith(".TO") for t in tsx.universe)


def test_ftse_usd_quoted_names_carry_their_own_scale():
    """Yahoo reports CPG.L and IHG.L in USD, every other FTSE name in GBp.

    A blanket price_scale of 0.01 divided those two by 100 — which is how the
    `full` book came to buy 593 IHG.L at "£1.63" against a real price near £120.
    """
    from trading_algo.regions import scale_for
    ftse = get_region("FTSE")
    assert ftse.price_scale == 0.01                  # the region DEFAULT is pence
    assert scale_for(ftse, "HSBA.L") == 0.01         # ...and applies to GBp names
    assert scale_for(ftse, "CPG.L") == 1.0           # already a major unit (USD)
    assert scale_for(ftse, "IHG.L") == 1.0
    assert scale_for(get_region("US"), "AAPL") == 1.0
    assert set(ftse.quote_overrides) == {"CPG.L", "IHG.L"}


def test_every_funded_region_is_registered():
    """The funding gate's DURABLE half.

    TSX used to be the worked example of "registered but unfunded". It was funded
    on 2026-09-19 and is now the worked example of something else: the gate it
    "cleared" used the most generous of three Sharpe conventions, and under an
    accurate one (excess returns, idle cash credited) NO sleeve passes a
    standalone DSR >= 0.95. It stays funded on its measured portfolio
    contribution (+0.064 Sharpe, P(delta>0)=0.885) instead — see
    docs/SHARPE_RESEARCH.md §9b and the note in config.ALLOCATIONS. Either way,
    pinning "TSX not in ALLOCATIONS" would pin a moment rather than a rule.

    The rule that must always hold: capital can only be allocated to a region
    that actually exists, and the split must be a complete one. The registry may
    legitimately hold regions with no allocation — that is the gate working.
    """
    assert "TSX" in all_region_keys()
    assert "TSX" in config.ALLOCATIONS
    for key in config.ALLOCATIONS:
        assert key in all_region_keys(), f"{key} is funded but not registered"
    assert abs(sum(config.ALLOCATIONS.values()) - 1.0) < 1e-9


def test_share_codes_that_no_longer_trade_are_gone():
    """Renamed, or no longer listed in London (docs/DATA_FEEDS.md has each reason).
    Yahoo returns nothing for them, or one stray day for FLTR.L."""
    us, ftse = get_region("US").universe, get_region("FTSE").universe
    assert "MMC" not in us and "MRSH" in us
    for dead in ("AHT.L", "BDEV.L", "PHNX.L", "FLTR.L"):
        assert dead not in ftse, dead
    assert "BTRW.L" in ftse and "SDLF.L" in ftse
