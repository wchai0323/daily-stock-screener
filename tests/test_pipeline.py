"""합성 XBRL 데이터로 분기화·지표·필터·점수 로직을 검증한다 (네트워크 불필요)."""
import datetime as dt

import pytest

from screener import facts, metrics, screen, report, sec, store, prices


def _qdates(n, last_end=dt.date(2026, 6, 30)):
    """회계연도 = 달력연도. 최근 분기말부터 거꾸로 n개의 (start, end)."""
    ends = []
    y, m = last_end.year, last_end.month
    for _ in range(n):
        ends.append(dt.date(y, m, 30 if m in (6, 9) else 31))
        m -= 3
        if m <= 0:
            m += 12
            y -= 1
    ends.reverse()
    out = []
    for e in ends:
        sm = e.month - 2
        out.append((dt.date(e.year, sm, 1), e))
    return out


def make_facts(rev_q, gpm=0.6, opm_q=None, shares_q=None, cash=500e6, assets_q=None,
               ocf_ratio=0.15, capex_ratio=0.03, debt=0.0):
    """분기 매출 목록으로 10-Q(1~3분기 직접값, 현금흐름은 누적값)·10-K(연간값) 형식의 companyfacts를 만든다."""
    n = len(rev_q)
    periods = _qdates(n)
    opm_q = opm_q or [0.1] * n
    shares_q = shares_q or [100e6] * n
    assets_q = assets_q or [1000e6 + 20e6 * i for i in range(n)]
    tags = {k: [] for k in ["Revenues", "CostOfRevenue", "OperatingIncomeLoss",
                            "NetCashProvidedByUsedInOperatingActivities",
                            "PaymentsToAcquirePropertyPlantAndEquipment", "DepreciationDepletionAndAmortization",
                            "WeightedAverageNumberOfDilutedSharesOutstanding", "Assets",
                            "CashAndCashEquivalentsAtCarryingValue", "LongTermDebt", "NetIncomeLoss"]}

    def add(tag, start, end, val, form):
        rec = {"end": end.isoformat(), "val": val, "form": form, "filed": (end + dt.timedelta(days=35)).isoformat(),
               "accn": f"acc-{end}"}
        if start is not None:
            rec["start"] = start.isoformat()
        tags[tag].append(rec)

    by_year = {}
    for i, (s, e) in enumerate(periods):
        by_year.setdefault(e.year, []).append(i)
    for year, idxs in by_year.items():
        fy_start = dt.date(year, 1, 1)
        ytd = {"ocf": 0, "capex": 0, "da": 0}
        for i in idxs:
            s, e = periods[i]
            q_in_year = (e.month) // 3
            r = rev_q[i]
            ytd["ocf"] += r * ocf_ratio
            ytd["capex"] += r * capex_ratio
            ytd["da"] += r * 0.02
            form = "10-K" if q_in_year == 4 else "10-Q"
            if q_in_year < 4:   # 손익 분기값은 10-Q에만
                add("Revenues", s, e, r, form)
                add("CostOfRevenue", s, e, r * (1 - gpm), form)
                add("OperatingIncomeLoss", s, e, r * opm_q[i], form)
                add("NetIncomeLoss", s, e, r * opm_q[i] * 0.75, form)
                add("WeightedAverageNumberOfDilutedSharesOutstanding", s, e, shares_q[i], form)
            # 현금흐름은 연초부터 누적값
            add("NetCashProvidedByUsedInOperatingActivities", fy_start, e, ytd["ocf"], form)
            add("PaymentsToAcquirePropertyPlantAndEquipment", fy_start, e, ytd["capex"], form)
            add("DepreciationDepletionAndAmortization", fy_start, e, ytd["da"], form)
            add("Assets", None, e, assets_q[i], form)
            add("CashAndCashEquivalentsAtCarryingValue", None, e, cash, form)
            add("LongTermDebt", None, e, debt, form)
            if q_in_year == 4:  # 10-K 연간값
                full = [j for j in idxs]
                if len(full) == 4:
                    add("Revenues", fy_start, e, sum(rev_q[j] for j in full), form)
                    add("CostOfRevenue", fy_start, e, sum(rev_q[j] * (1 - gpm) for j in full), form)
                    add("OperatingIncomeLoss", fy_start, e, sum(rev_q[j] * opm_q[j] for j in full), form)
                    add("NetIncomeLoss", fy_start, e, sum(rev_q[j] * opm_q[j] * 0.75 for j in full), form)
                    add("WeightedAverageNumberOfDilutedSharesOutstanding", fy_start, e, shares_q[i], form)
    units = lambda tag: "shares" if "Shares" in tag else "USD"
    gaap = {t: {"units": {units(t): rows}} for t, rows in tags.items() if rows}
    dei = {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
        {"end": periods[-1][1].isoformat(), "val": shares_q[-1], "filed": "2026-08-05", "accn": "acc-last", "form": "10-Q"}]}}}
    return {"entityName": "TEST CO", "facts": {"us-gaap": gaap, "dei": dei}}


# 10분기: 2024Q1 ~ 2026Q2, 분기 매출이 꾸준히 성장
REV = [100, 108, 117, 126, 136, 147, 160, 175, 192, 212]
REV = [r * 1e6 for r in REV]


def test_quarterize_derives_q4_and_cashflow():
    comp = facts.compact(make_facts(REV))
    s = facts.build_series(comp)
    assert len(s["end"]) == 10
    # 4분기 매출 = 연간 - 1~3분기 합 (2024Q4 = 126)
    assert s["revenue"][3] == pytest.approx(126e6)
    # 현금흐름 분기값 = 누적값 차감 (2025Q3 OCF = 160 * 0.15)
    assert s["ocf"][6] == pytest.approx(160e6 * 0.15)
    assert s["gross_profit"][-1] == pytest.approx(212e6 * 0.6)
    assert facts.shares_outstanding(comp) == 100e6


def test_metrics_values():
    comp = facts.compact(make_facts(REV))
    m = metrics.compute(facts.build_series(comp))
    ttm, prev = sum(REV[-4:]), sum(REV[-8:-4])
    assert m["revenue_ttm"] == pytest.approx(ttm)
    assert m["rev_growth"] == pytest.approx(ttm / prev - 1)
    assert m["gpm"] == pytest.approx(0.6)
    assert m["q_yoy"] == pytest.approx(212 / 147 - 1)
    yoy = [212 / 147 - 1, 192 / 136 - 1, 175 / 126 - 1]
    assert m["accel"] == pytest.approx(yoy[0] - (yoy[1] + yoy[2]) / 2)
    assert m["dilution"] == pytest.approx(0.0)
    assert m["fcf_ttm"] == pytest.approx(ttm * 0.12)
    assert m["profitable"] is True


def test_metrics_needs_8_quarters():
    comp = facts.compact(make_facts(REV[:6]))
    assert metrics.compute(facts.build_series(comp)) is None


def _company(ticker, fj, cap=2e9, sic=7372, **extra):
    comp = facts.compact(fj)
    c = {"ticker": ticker, "cik": hash(ticker) % 10**6, "name": ticker, "exchange": "Nasdaq",
         "sic": sic, "country": "CA", "shares_out": facts.shares_outstanding(comp),
         "price": 20.0, "adv20": 20e6, "mkt_cap": cap, "hi52": 25, "lo52": 10, "ma200": 18}
    c.update(metrics.compute(facts.build_series(comp)))
    c.update(extra)
    return c


def _peers(n=10):
    """같은 업종 비교군: 매출총이익률 40%, 저성장."""
    flat = [100e6 * (1.01 ** i) for i in range(10)]
    return [_company(f"P{i}", make_facts(flat, gpm=0.40), cap=1.5e9) for i in range(n)]


def test_g_lane_pass_and_scoring():
    good = _company("GOOD", make_facts(REV, gpm=0.6))
    rows = [good] + _peers()
    screen.run(rows)
    assert good["pass"], good["fail"]
    assert good["lane"] == "G"
    screen.score([good])
    assert 0 < good["auto_score"] <= 71
    assert good["scores"]["S8"] == 5   # 희석 0%
    assert good["scores"]["S13"] == 2   # 시총 $2B: 3/2/1/0 구간
    assert "S19" not in good["scores"]


def test_r_lane_for_rebounds():
    """1층 통과 + 연매출 감소 이력(10%+) → R 차선. 점수는 그대로, 원래 차선은 base_lane에."""
    kw = dict(rev_growth_vs_peak=0.05, opm_change_vs_peak=0.01)
    rows = [_company(f"C{i}", make_facts(REV, gpm=0.6), rev_max_decline=d, **kw)
            for i, d in enumerate([0.05, 0.26])] + _peers()
    screen.run(rows)
    small, big = rows[:2]
    assert small["pass"] and big["pass"]
    assert small["lane"] == "G" and big["lane"] == "R" and big["base_lane"] == "G"
    screen.score([small, big])
    # 감점 없음, 따로 순위만. 단 R 차선 밸류(S12)는 직전 고점 대비 성장률(+5%)로 계산 (2026-12-04)
    assert {k: v for k, v in big["scores"].items() if k != "S12"} == {k: v for k, v in small["scores"].items() if k != "S12"}
    assert "고점 기준 성장" in big["val_basis"]
    assert not any(t.startswith("연매출 감소 이력") for t in screen.entry_tags(small))
    tags = screen.entry_tags(big)
    assert "연매출 감소 이력 (최대 -26%)" in tags
    assert "직전 고점 대비 매출 연 +5%, 영업이익률 +1.0%p" in tags
    html = report.render("2026-11-16", None, [small, big], None, None, set(), rows,
                         {"universe": len(rows), "refreshed": 0})
    assert "R 차선 (사이클 반등) 상위 1 / 1" in html and "G 1 · C 0" in html
    assert "R = Rebound(사이클 반등)" in html and "G = Growth(고성장)" in html


def test_vs_peak_metrics():
    s = facts.build_series(facts.compact(make_facts(REV)))   # 마지막 분기 2026-06-30, TTM = 사분기 합
    s["annual_revenue"] = s["annual_revenue_long"] = [("2024-12-31", 600e6), ("2025-12-31", 400e6)]
    s["annual_op_income"] = s["annual_op_income_long"] = [("2024-12-31", 90e6), ("2025-12-31", 10e6)]
    m = metrics.compute(s)
    years = (dt.date(2026, 6, 30) - dt.date(2024, 12, 31)).days / 365.25
    assert m["rev_growth_vs_peak"] == pytest.approx((sum(REV[-4:]) / 600e6) ** (1 / years) - 1)
    assert m["opm_change_vs_peak"] == pytest.approx(m["opm"] - 0.15)


def _restated_facts():
    """2026-02 10-K에서 사업 매각으로 FY2024·FY2025 연간 매출을 70%로 재작성, 2025년 분기는 2026년 10-Q에서 재작성.
    2024년 1~3분기 값은 재작성되지 않음 (실제 HLIT 사례와 같은 구조)."""
    fj = make_facts(REV)
    rows = fj["facts"]["us-gaap"]["Revenues"]["units"]["USD"]
    for r in rows:
        if r["start"] == "2025-01-01" and r["end"] == "2025-12-31":
            r["val"] *= 0.7
    rows.append({"start": "2024-01-01", "end": "2024-12-31", "val": sum(REV[:4]) * 0.7,
                 "form": "10-K", "filed": "2026-02-04", "accn": "acc-2025-12-31"})
    for (s, e), v, f in [(("2025-01-01", "2025-03-31"), REV[4], "2026-05-05"),
                         (("2025-04-01", "2025-06-30"), REV[5], "2026-08-04")]:
        rows.append({"start": s, "end": e, "val": v * 0.7, "form": "10-Q", "filed": f, "accn": f"acc-{f}"})
    return fj


def test_restated_annual_does_not_fabricate_q4():
    c = facts.compact(_restated_facts())
    s = facts.build_series(c)
    i24, i25 = s["end"].index("2024-12-31"), s["end"].index("2025-12-31")
    # 재작성된 FY2024 연간 - 재작성 안 된 1~3분기 → 만들지 않는다 (예전에는 70%*4 - 3 = 엉뚱한 값)
    assert s["revenue"][i24] is None
    assert s["op_income"][i24] is None
    # 같은 기준(재작성 후)끼리는 정상 계산: FY2025 연간(70%) - 재작성된 1·2분기 - 3분기
    assert s["revenue"][i25] == pytest.approx(sum(REV[4:8]) * 0.7 - REV[4] * 0.7 - REV[5] * 0.7 - REV[6])
    # 태그만 같고 값이 안 바뀐 일반 공시는 영향 없음
    assert facts.build_series(facts.compact(make_facts(REV)))["revenue"][3] == pytest.approx(REV[3])


def test_metrics_three_quarter_fallback():
    """8분기 창 안에 기준 불일치 분기(None)가 있으면 최근 3분기 vs 전년 같은 3분기로 계산하고 금액은 연환산."""
    s = facts.build_series(facts.compact(make_facts(REV)))
    s["revenue"][len(s["end"]) - 8] = None
    m = metrics.compute(s)
    assert m["ttm_basis_quarters"] == 3
    assert m["rev_growth"] == pytest.approx(sum(REV[-3:]) / sum(REV[-7:-4]) - 1)
    assert m["revenue_ttm"] == pytest.approx(sum(REV[-3:]) * 4 / 3)
    assert metrics.compute(facts.build_series(facts.compact(make_facts(REV))))["ttm_basis_quarters"] == 4


def test_rev_max_decline():
    s = facts.build_series(facts.compact(make_facts(REV)))
    s["annual_revenue"] = [("2023-12-31", 388e6), ("2024-12-31", 488e6), ("2025-12-31", 361e6)]
    assert metrics.compute(s)["rev_max_decline"] == pytest.approx(1 - 361 / 488)
    s["annual_revenue"] = [("2024-12-31", 100e6), ("2025-12-31", 120e6)]
    assert metrics.compute(s)["rev_max_decline"] == 0.0


def test_dilution_and_low_margin_fail():
    diluter = _company("DIL", make_facts(REV, shares_q=[100e6 * (1.03 ** i) for i in range(10)]))
    # 업종 중앙값(40%) 미만 → G 탈락. 현금흐름이 좋으면 C 차선으로는 통과
    low_gpm_cash = _company("LOWC", make_facts(REV, gpm=0.30))
    # 같은 조건에 현금흐름까지 약하면 두 차선 모두 탈락
    low_gpm_weak = _company("LOWW", make_facts(REV, gpm=0.30, ocf_ratio=0.0))
    rows = [diluter, low_gpm_cash, low_gpm_weak] + _peers()
    screen.run(rows)
    assert not diluter["pass"] and any(r.startswith("H1") for r in diluter["fail"])
    assert low_gpm_cash["pass"] and low_gpm_cash["lane"] == "C"
    assert not low_gpm_weak["pass"]
    assert any("매출총이익률" in r for r in low_gpm_weak["fail"])


def test_hardware_peer_group_allows_low_absolute_margin():
    """업종 중앙값이 25%인 하드웨어 업종에서는 매출총이익률 30%도 G 차선을 통과한다."""
    hw_flat = [100e6 * (1.01 ** i) for i in range(10)]
    peers = [_company(f"H{i}", make_facts(hw_flat, gpm=0.25), sic=3572) for i in range(10)]
    hw = _company("HWG", make_facts(REV, gpm=0.30), sic=3572)
    screen.run([hw] + peers)
    assert hw["pass"], hw["fail"]


def test_unprofitable_without_margin_improvement_fails_h5():
    loss = _company("LOSS", make_facts(REV, opm_q=[-0.2] * 10))
    screen.run([loss] + _peers())
    assert any(r.startswith("H5") for r in loss["fail"])


def test_universe_exclusions():
    bank = _company("BANK", make_facts(REV), sic=6022)
    china = _company("CHN", make_facts(REV), country="F4")
    big = _company("BIG", make_facts(REV), cap=50e9)
    screen.run([bank, china, big] + _peers())
    assert "금융·REIT·SPAC 업종" in bank["fail"]
    assert any(r.startswith("H7") for r in china["fail"])
    assert any("시가총액" in r and "초과" in r for r in big["fail"])


def test_diff_and_render():
    good = _company("GOOD", make_facts(REV))
    rows = [good] + _peers()
    screen.run(rows)
    passed = [c for c in rows if c["pass"]]
    for c in passed:
        c["entry_tags"] = screen.entry_tags(c)
    screen.score(passed)
    import pandas as pd
    prev = pd.DataFrame({"ticker": ["OLD", "GOOD"]})
    new, exits = report.diff(passed, prev, rows)
    assert new == [] and exits[0]["ticker"] == "OLD"
    html = report.render(dt.date(2026, 10, 19), "2026-10-16", passed, new, exits, {"OLD"}, rows,
                         {"universe": len(rows), "refreshed": 3})
    assert "GOOD" in html and "이탈 (1)" in html


def test_parse_form_index():
    text = """Description:           Daily Index of EDGAR Dissemination Feed by Form Type
Form Type   Company Name                                                  CIK         Date Filed  File Name
---------------------------------------------------------------------------------------------------------------------------------------------
10-K/A      SOME CORP                                                     1234567     20261016    edgar/data/1234567/0001234567-26-000010.txt
10-Q        APPLE INC                                                     320193      20261016    edgar/data/320193/0000320193-26-000073.txt
8-K         OTHER CO INC                                                  99999       20261016    edgar/data/99999/0000099999-26-000001.txt
"""
    rows = sec.parse_form_index(text)
    assert [(r["form"], r["cik"]) for r in rows] == [("10-K/A", 1234567), ("10-Q", 320193), ("8-K", 99999)]


def test_no_gross_margin_disclosed_uses_operating_margin():
    """매출원가 미공시 기업: 매출총이익률 조건을 건너뛰고 영업이익률 추세로 G 차선 판정."""
    nogp = _company("NOGP", make_facts(REV, gpm=0.6), gpm=None, gpm_prev=None, gp_growth=None)
    worse = _company("WRS", make_facts(REV, gpm=0.6), gpm=None, gpm_prev=None, gp_growth=None,
                     opm_change=-0.03)
    screen.run([nogp, worse] + _peers())
    assert nogp["pass"] and nogp["lane"] == "G", nogp["fail"]
    # 영업이익률이 악화되면 G 차선은 탈락 (현금흐름이 좋으면 C 차선으로는 통과 가능)
    assert worse["lane"] != "G"


def test_c_lane_excludes_commodities_and_large_caps():
    """C 차선: 원자재 업종(SIC 1311 석유가스 채굴)과 시총 100억 달러 초과는 제외."""
    energy = _company("OIL", make_facts(REV, gpm=0.30), sic=1311)
    flat = [100e6 * (1.01 ** i) for i in range(10)]
    energy_peers = [_company(f"E{i}", make_facts(flat, gpm=0.40), sic=1311) for i in range(10)]
    large = _company("LRG", make_facts(REV, gpm=0.30), cap=12e9)
    ok = _company("OKC", make_facts(REV, gpm=0.30))
    screen.run([energy, large, ok] + _peers() + energy_peers)
    assert ok["pass"] and ok["lane"] == "C", ok["fail"]
    assert not energy["pass"] and any("원자재" in r for r in energy["fail"])
    assert not large["pass"] and any("시총 $10.0B 초과" in r for r in large["fail"])


def test_tiny_base_revenue_growth_rejected():
    """1년 전 매출이 2,500만 달러 미만이면 성장률을 믿지 않는다 (기저 효과)."""
    tiny = [1e6] * 6 + [3e6, 8e6, 15e6, 30e6]   # 1년 전 TTM 400만 → 현재 5,600만 달러
    c = _company("TINY", make_facts(tiny, gpm=0.8))
    screen.run([c] + _peers())
    assert not c["pass"] and any("기저 매출" in r for r in c["fail"]), c["fail"]


def test_cyclical_tag_in_g_lane():
    ship = _company("SHIP", make_facts(REV, gpm=0.6), sic=4412)
    assert "경기 민감 업종" in screen.entry_tags(ship)


def test_parse_info_and_valuation_cell():
    from screener import prices, report
    v = prices.parse_info({"trailingPE": None, "forwardPE": "Infinity", "pegRatio": 2.3, "sector": ""})
    assert v["pe_ttm"] is None and v["pe_fwd"] is None and v["peg"] == 2.3 and v["sector"] is None
    cell = report._valuation({"pe_ttm": None, "pe_fwd": 40.0, "peg": None, "psr": 6.25, "opm": -0.1})
    assert "PER 적자 / 40.0" in cell and "PSR 6.2" in cell


def test_parse_yahoo_raw_responses():
    from screener import prices
    qs = {"quoteSummary": {"result": [{
        "assetProfile": {"sector": "Technology", "industry": "Semiconductors"},
        "summaryDetail": {"trailingPE": {"raw": 31.2, "fmt": "31.20"}, "forwardPE": {"raw": 20.5}},
        "defaultKeyStatistics": {"pegRatio": {"raw": 1.3}, "shortPercentOfFloat": {"raw": 0.04},
                                 "sharesOutstanding": {"raw": 1.5e8}}}]}}
    v = prices.parse_info(prices.parse_quote_summary(qs))
    assert v == {"short_pct_float": 0.04, "pe_ttm": 31.2, "pe_fwd": 20.5, "peg": 1.3,
                 "sector": "Technology", "industry": "Semiconductors", "shares_out_yahoo": 1.5e8}
    batch = {"quoteResponse": {"result": [{"symbol": "AAA", "trailingPE": 15.0, "forwardPE": 12.0}]}}
    assert prices.parse_info(prices.parse_quote_batch(batch)["AAA"])["pe_fwd"] == 12.0


def test_net_income_ttm_and_sectors():
    from screener import sectors
    m = metrics.compute(facts.build_series(facts.compact(make_facts(REV))))
    # 최근 4분기 매출 739M × 영업이익률 10% × 0.75
    assert abs(m["net_income_ttm"] - sum(REV[-4:]) * 0.1 * 0.75) < 1
    assert sectors.sector_of(3674) == "반도체·전자부품"
    assert sectors.sector_of(7372) == "소프트웨어·IT서비스"
    assert sectors.sector_of(3812) == "항공·방산"
    assert sectors.industry_of("SEMICONDUCTORS & RELATED DEVICES") == "Semiconductors & Related Devices"


def test_market_cap_shares_uses_larger_count():
    # 표지에 한 종류만 나온 다중 클래스 회사: 희석 주식 수가 더 크면 그것을 쓴다
    assert screen.market_cap_shares(28e6, 139e6) == 139e6
    assert screen.market_cap_shares(100e6, 98e6) == 100e6
    assert screen.market_cap_shares(None, 50e6) == 50e6
    assert screen.market_cap_shares(None, None) is None


def test_split_factor_after_filing():
    # SEC 주식 수는 10-30 공시 기준, 11-20에 8:1 분할 → 주식 수 8배
    assert screen.split_factor([("2026-11-20", 8.0)], "2026-10-30") == 8.0
    # 공시 전 분할은 SEC 주식 수에 이미 반영됨
    assert screen.split_factor([("2026-03-02", 4.0)], "2026-10-30") == 1.0
    assert screen.split_factor([("2026-11-20", 0.1)], "2026-10-30") == 0.1   # 1:10 병합
    assert screen.split_factor([], "2026-10-30") == 1.0
    assert screen.split_factor(None, None) == 1.0


def test_summarize_reads_splits():
    import pandas as pd
    from screener import prices
    idx = pd.date_range("2026-10-23", periods=25, freq="B")
    df = pd.DataFrame({"Close": [800.0] * 19 + [100.0] * 6, "High": 1.0, "Low": 1.0, "Volume": 1e6,
                       "Stock Splits": [0.0] * 19 + [8.0] + [0.0] * 5}, index=idx)
    assert prices.summarize(df)["splits"] == [(str(idx[19].date()), 8.0)]
    assert prices.summarize(df.drop(columns="Stock Splits"))["splits"] == []


def test_change_cause_classification():
    """신규·이탈 원인: 실적 반영 / 재무 수정 / 가격 변동 / 기준 변경."""
    from screener import report
    good = _company("GOOD", make_facts(REV, gpm=0.6))
    peers = _peers()
    screen.run([good] + peers)
    assert good["pass"]
    base = {k: good.get(k) for k in ("period_end", "revenue_ttm", "rev_growth", "gpm", "opm", "dilution",
                                      "op_asset_growth", "mkt_cap", "price", "adv20", "fcf_yield", "fcf_yield_pct", "ev")}
    # 어제는 시총 250억 달러라 유니버스 밖 → 오늘 주가 하락으로 진입 = 가격 변동
    assert report.change_cause(good, dict(base, mkt_cap=25e9)).startswith("가격 변동")
    # 어제는 직전 분기 재무 → 새 분기 반영
    assert report.change_cause(good, dict(base, period_end="2026-03-31")).startswith("실적 반영")
    # 같은 분기인데 매출 성장률이 달랐음 → 정정 공시
    assert report.change_cause(good, dict(base, rev_growth=0.10)) == "재무 수정 공시"
    # 재무·가격이 같은데 결과가 다름 → 기준 변경
    assert report.change_cause(good, dict(base)) == "기준 변경"
    assert report.change_cause(good, None) == "유니버스 편입·이탈"


def test_normalized_pe_sec_and_compute():
    from screener import normalized
    comp = {"concepts": {"NetIncomeLoss": [
        [f"{y}-01-01", f"{y}-12-31", 100.0 * (y - 2014), f"{y + 1}-02-20", "a"] for y in range(2015, 2026)
    ] + [["2025-07-01", "2025-09-30", 999.0, "2025-11-01", "q"],          # 분기값은 무시
         ["2024-01-01", "2024-12-31", 1000.0, "2026-02-20", "restated"]]}}  # 재작성값이 우선
    annual = normalized.annual_net_income_sec(comp)
    assert len(annual) == 11 and annual["2024-12-31"] == 1000.0
    pe, n, avg = normalized.compute(10_000.0, annual)
    vals = [100.0 * (y - 2014) for y in range(2016, 2026)]
    vals[vals.index(1000.0)] = 1000.0
    assert n == 10 and abs(avg - sum(vals) / 10) < 1e-9 and abs(pe - 10_000.0 / avg) < 1e-9
    assert normalized.compute(1e4, {"2024": 1, "2025": 2})[0] is None          # 5년 미만
    assert normalized.compute(1e4, {str(y): -5 for y in range(2019, 2026)})[0] is None   # 평균 적자


def test_normalized_pe_cell():
    from screener import report
    assert "8년" in report._valuation({"pe_ttm": 10.0, "pe_norm": 14.2, "pe_norm_years": 8})
    assert "평균적자" in report._valuation({"pe_ttm": 10.0, "pe_norm": None, "pe_norm_years": 7, "ni_norm_avg": -3})


def test_valuation_extreme_fails_g_lane_and_tags():
    """성장 대비 밸류: 극단 고평가는 G 차선 탈락, 통과 종목에는 저평가·고평가 태그와 S12 절대 점수."""
    base = _company("BASE", make_facts(REV, gpm=0.6))
    rg, gp = base["rev_growth"], base["gross_profit_ttm"]
    pct = min(rg, screen.M.VAL_GROWTH_CAP) * 100

    def at(ticker, ratio):
        # 원하는 'EV/매출총이익 ÷ 성장률' 값이 나오도록 시총을 맞춘다 (순부채 0 가정)
        return _company(ticker, make_facts(REV, gpm=0.6), cap=ratio * pct * gp, net_debt=0)

    cheap, rich, extreme = at("CHEAP", 0.08), at("RICH", 0.6), at("XTRM", 1.1)
    rows = [cheap, rich, extreme] + _peers()
    screen.run(rows)
    assert cheap["pass"] and rich["pass"], (cheap["fail"], rich["fail"])
    assert not extreme["pass"]
    assert any("극단 고평가" in r for r in extreme["fail"])
    passed = [c for c in rows if c["pass"]]
    screen.score(passed)
    assert cheap["val_tag"] == "성장 대비 저평가" and cheap["scores"]["S12"] == 10
    assert rich["val_tag"] == "성장 대비 고평가" and rich["scores"]["S12"] == 0
    assert cheap["val_basis"] == "EV/매출총이익"


def test_valuation_fallbacks():
    """매출총이익 미공시면 EV/영업이익, C 차선은 EV/FCF, 계산 불가면 중립 점수."""
    c = {"ev": 1000.0, "rev_growth": 0.25, "revenue_ttm": 500.0, "gpm": None, "opm": 0.2, "fcf_ttm": 100.0}
    v, basis = screen.valuation(c, "G")
    assert basis == "EV/영업이익" and v == pytest.approx(1000 / 100 / 25)
    v, basis = screen.valuation(c, "C")
    assert basis == "EV/FCF" and v == pytest.approx(1000 / 100 / 25)
    # 성장률 100% 상한
    v, _ = screen.valuation(dict(c, rev_growth=3.0), "C")
    assert v == pytest.approx(1000 / 100 / 100)
    assert screen.valuation(dict(c, opm=-0.1), "G") == (None, None)


def test_t_lane_hardware_growth():
    """T 차선: G/C 탈락(희석·저마진)이지만 하드웨어 업종 성장주는 T로 통과, 업종이 다르면 탈락."""
    shares = [100e6 * (1.0 + 0.025 * i) for i in range(len(REV))]   # 1년 희석 약 10% → G/C의 H1 탈락
    hw = _company("HW", make_facts(REV, gpm=0.25, shares_q=shares), sic=3674)
    sw = _company("SW", make_facts(REV, gpm=0.25, shares_q=shares), sic=7372)
    big = _company("BIG", make_facts([r * 3 for r in REV], gpm=0.6), sic=3674, cap=30e9)   # G/C 시총 초과, T 시총 이내
    rows = [hw, sw, big] + _peers()
    screen.run(rows)
    assert hw["pass"] and hw["lane"] == "T", hw["fail"]
    assert not sw["pass"]
    assert big["pass"] and big["lane"] == "T", big["fail"]
    passed = [c for c in rows if c["pass"]]
    screen.score(passed)
    assert hw["scores"]["S12"] in (0, 3, 6, 8, 10)


def test_t_lane_rules():
    base = {"sic": 3674, "rev_growth": 0.30, "revenue_ttm": 500e6, "q_yoy": 0.20, "opm_change": 0.01,
            "gpm": 0.30, "dilution": 0.10, "profitable": True, "net_debt": -1e8, "net_debt_ebitda": None,
            "ev": 2e9, "gross_profit_ttm": 150e6}
    assert screen.t_lane_reasons(base) == []
    assert any("희석" in r for r in screen.t_lane_reasons(dict(base, dilution=0.40)))
    assert any("분기" in r for r in screen.t_lane_reasons(dict(base, q_yoy=0.05)))
    assert any("악화" in r for r in screen.t_lane_reasons(dict(base, opm_change=-0.05)))
    assert any("순부채" in r for r in screen.t_lane_reasons(dict(base, net_debt=5e8, net_debt_ebitda=3.5)))
    assert screen.t_lane_reasons(dict(base, net_debt=5e8, net_debt_ebitda=2.6)) == []
    assert screen.t_lane_reasons(dict(base, sic=3845)) != []          # 의료기기 제외
    assert screen.t_lane_reasons(dict(base, sic=1623)) == []          # 전문건설 포함
    c = dict(base, lane="T", dilution=0.20, net_debt=5e8, net_debt_ebitda=2.6)
    tags = screen.entry_tags(c)
    assert "희석 주의" in tags and "부채 주의" in tags


def test_market_date_and_duplicate_guard(tmp_path, monkeypatch):
    import datetime as dt
    import importlib
    import json
    monkeypatch.setenv("SCREENER_DATA_DIR", str(tmp_path))
    import screener.store as store
    importlib.reload(store)
    # 한국 목요일 00:30 실행(지연) → 수요일 장 기준, 토요일 실행 → 금요일
    assert store.market_date(dt.datetime(2026, 11, 12, 0, 30), 9) == dt.date(2026, 11, 11)
    assert store.market_date(dt.datetime(2026, 11, 12, 16, 0), 9) == dt.date(2026, 11, 12)
    assert store.market_date(dt.datetime(2026, 11, 14, 10, 0), 9) == dt.date(2026, 11, 13)
    assert store.market_date(dt.datetime(2026, 11, 16, 3, 0), 9) == dt.date(2026, 11, 13)
    (tmp_path / "last_run.json").write_text(json.dumps({"date": "2026-11-11", "mail": "sent"}))
    assert store.already_sent(dt.date(2026, 11, 11)) and not store.already_sent(dt.date(2026, 11, 12))


def test_long_history_decline_moves_to_r_and_withholds_valuation():
    """최근 10-K 3개 연도엔 감소가 작아도(KLIC FY24 -5%·FY25 -7%) 7년 이력에 25%+ 감소(FY23 -51%)가 있으면 R 차선.
    직전 고점을 회복하지 못했으면 성장 대비 밸류를 보류하고 S12는 S12_MISSING (2026-12-04)."""
    s = facts.build_series(facts.compact(make_facts(REV)))
    s["annual_revenue"] = [("2023-12-31", 706e6), ("2024-12-31", 654e6), ("2025-12-31", 1183e6)]
    s["annual_revenue_long"] = [("2020-12-31", 1518e6), ("2021-12-31", 1504e6), ("2022-12-31", 742e6)] + s["annual_revenue"]
    s["annual_op_income_long"] = [("2020-12-31", 400e6)]
    m = metrics.compute(s)
    assert m["rev_max_decline"] == pytest.approx(1 - 654 / 706)
    assert m["rev_max_decline_long"] == pytest.approx(1 - 742 / 1504)
    assert m["rev_growth_vs_peak"] < 0   # TTM(REV 최근 4분기)이 2020 고점 $1.518B보다 작음
    c = _company("CYC", make_facts(REV, gpm=0.6))
    c.update({k: m[k] for k in ("rev_max_decline", "rev_max_decline_long", "rev_growth_vs_peak", "opm_change_vs_peak")})
    plain = _company("PLN", make_facts(REV, gpm=0.6))
    rows = [c, plain] + _peers()
    screen.run(rows)
    assert c["lane"] == "R" and c["base_lane"] == "G" and plain["lane"] == "G"
    screen.score([c, plain])
    tags = screen.entry_tags(c)
    assert c["val_ratio"] is None and c["val_basis"] == "직전 고점 미회복"
    assert c["scores"]["S12"] == screen.M.S12_MISSING
    assert "연매출 감소 이력 (최대 -51%)" in tags and "직전 고점 미회복 (성장 대비 밸류 보류)" in tags


def test_cash_conversion_penalty():
    rows = [_company(f"Q{i}", make_facts(REV, gpm=0.6), cash_conversion=cc) for i, cc in enumerate([0.39, 0.6, 0.9, None])]
    screen.run(rows + _peers())
    screen.score(rows)
    assert [r["scores"]["SQ"] for r in rows] == [-4, -2, 0, 0]
    assert rows[0]["auto_score"] == rows[2]["auto_score"] - 4
    assert "현금전환 부족 (영업현금흐름/순이익 0.39)" in screen.entry_tags(rows[0])
    assert not any(t.startswith("현금전환") for t in screen.entry_tags(rows[2]))


def test_china_manual_list_us():
    assert "KLIC" in store.load_holdings("china_linked_us.txt")
    c = _company("KLIC", make_facts(REV, gpm=0.6), china_manual=True)
    assert "H7 중국 연관(수동 목록)" in screen.universe_reasons(c)


def test_yahoo_share_ratio_catches_missed_split():
    """분할 이력을 못 받아 SEC 주식 수가 분할 전 값으로 남은 경우 Yahoo 발행주식수로 잡는다 (SNDK 8:1)."""
    sndk = {"price": 101.12, "mkt_cap": 101.12 * 154e6, "shares_out_yahoo": 154e6 * 8}
    assert screen.yahoo_share_ratio(sndk) == pytest.approx(8.0)
    normal = {"price": 50.0, "mkt_cap": 50.0 * 100e6, "shares_out_yahoo": 97e6}   # 자사주 매입 등 소폭 차이
    assert screen.yahoo_share_ratio(normal) is None
    assert screen.yahoo_share_ratio({"price": 50.0, "mkt_cap": 5e9}) is None
    assert prices.parse_info({"sharesOutstanding": 1.23e9})["shares_out_yahoo"] == 1.23e9


def test_cap_fix_moves_large_cap_out_of_g_lane():
    c = _company("BIG", make_facts(REV, gpm=0.6), cap=13e9)
    rows = [c] + _peers()
    screen.run(rows)
    assert c["pass"] and c["lane"] == "G"
    c["price"], c["shares_out_yahoo"] = 20.0, 13e9 / 20.0 * 8
    r = screen.yahoo_share_ratio(c)
    c["mkt_cap"], c["cap_fix"] = c["price"] * c["shares_out_yahoo"], r
    screen.run(rows)
    assert not c["pass"]   # $104B: G·C 상한 $20B, T 상한 $50B 모두 초과
