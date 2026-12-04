"""일일 실행 진입점: python -m screener.main

환경변수
  SEC_USER_AGENT   (필수) SEC 요청용 연락처. 예: 'Daily Stock Screener you@example.com'
  SMTP_HOST/PORT/USER/PASSWORD, MAIL_TO, MAIL_FROM  메일 발송 (없으면 발송 생략)
  MAX_COMPANIES    시험 실행용 기업 수 제한 (예: 300)
  SKIP_MAIL=1      메일 발송 생략
"""
import datetime as dt
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from . import normalized, config as C
from . import facts, metrics, prices, report, screen, sectors, store
from .sec import SecClient


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def pick_tickers(rows):
    """CIK당 대표 티커 하나 (클래스 구분 기호가 없는 짧은 티커 우선)."""
    by_cik = {}
    for r in rows:
        if r.get("exchange") not in C.EXCHANGES or not r.get("ticker"):
            continue
        rank = lambda t: (("-" in t) or ("." in t), len(t))
        cur = by_cik.get(r["cik"])
        if cur is None or rank(r["ticker"]) < rank(cur["ticker"]):
            by_cik[r["cik"]] = r
    return by_cik


def recent_filers(client, state, today):
    last = state.get("last_index_date")
    start = (dt.date.fromisoformat(last) if last else today) - dt.timedelta(days=C.INDEX_LOOKBACK_DAYS)
    ciks, d = set(), start
    while d <= today:
        if d.weekday() < 5:
            for f in client.daily_index(d):
                if f["form"] in C.FILING_FORMS:
                    ciks.add(f["cik"])
        d += dt.timedelta(days=1)
    return ciks


def refresh_company(client, cik, existing, today):
    fj = client.companyfacts(cik)
    comp = facts.compact(fj) if fj else {"name": None, "concepts": {}, "shares_out": []}
    obj = existing or {}
    obj["compact"] = comp
    obj["fetched"] = today.isoformat()
    # 기업 메타(SIC·주소)는 매출 기준을 넘는 기업만, 90일마다 갱신 (요청 수 절약)
    need_meta = not obj.get("meta") or (
        today - dt.date.fromisoformat(obj.get("meta_fetched", "2000-01-01"))).days > 90
    if need_meta:
        series = facts.build_series(comp)
        rev = series["revenue"][-4:]
        known = [v for v in rev if v is not None]   # 기준 불일치 분기(None)는 빼고 연환산
        if len(rev) == 4 and known and sum(known) * 4 / len(known) >= C.REVENUE_TTM_MIN:
            sub = client.submissions(cik)
            if sub:
                addr = (sub.get("addresses") or {}).get("business") or {}
                obj["meta"] = {
                    "sic": int(sub["sic"]) if str(sub.get("sic") or "").isdigit() else None,
                    "sic_desc": sub.get("sicDescription"),
                    "country": addr.get("stateOrCountry"),
                    "state_inc": sub.get("stateOfIncorporation"),
                    "name": sub.get("name"),
                }
                obj["meta_fetched"] = today.isoformat()
    return obj


def main():
    now_local = dt.datetime.now(ZoneInfo("America/New_York"))
    today = store.market_date(now_local, 9)
    log(f"실행 시각(미국 동부) {now_local:%Y-%m-%d %H:%M} → 기준일 {today}")
    if store.already_sent(today) and not os.environ.get("FORCE"):
        log("이 날짜 메일은 이미 발송됨 — 중복 실행이라 종료합니다 (다시 보내려면 force)")
        return 0
    client = SecClient()
    state = store.load_state()
    fetched = state.get("fetched", {})

    # 1) 종목 목록
    tick = pick_tickers(client.tickers())
    targets = sorted(tick)
    limit = int(os.environ.get("MAX_COMPANIES", "0") or 0)
    if limit:
        targets = targets[:limit]
    log(f"대상 기업 {len(targets):,}개")

    # 2) 재무 갱신 대상: 캐시 없음 + 최근 공시 + 오래된 캐시
    cached = store.cached_ciks()
    recent = recent_filers(client, state, today)
    missing = [c for c in targets if c not in cached]
    filed = [c for c in targets if c in cached and c in recent]
    stale = sorted((c for c in targets if c in cached and c not in recent),
                   key=lambda c: fetched.get(str(c), "2000-01-01"))
    stale = [c for c in stale if (today - dt.date.fromisoformat(fetched.get(str(c), "2000-01-01"))).days
             > C.FACTS_MAX_AGE_DAYS][:C.STALE_REFRESH_PER_RUN]
    to_refresh = missing + filed + stale
    log(f"재무 갱신: 신규 {len(missing)} · 최근 공시 {len(filed)} · 오래된 캐시 {len(stale)}")
    for i, cik in enumerate(to_refresh, 1):
        try:
            obj = refresh_company(client, cik, store.load_company(cik), today)
            store.save_company(cik, obj)
            fetched[str(cik)] = today.isoformat()
        except Exception as e:  # noqa: BLE001 - 한 기업 오류로 전체가 멈추지 않게
            log(f"  CIK {cik} 갱신 실패: {e}")
        if i % 250 == 0:
            log(f"  {i}/{len(to_refresh)} (SEC 요청 {client.request_count:,}건)")
            state["fetched"] = fetched
            store.save_state(state)

    # 3) 지표 계산
    # 본사 주소로 안 잡히는 중국 연관 종목(중국 매출·고객·생산 의존): 수동 목록 (2026-12-04)
    china_us = {t.upper() for t in store.load_holdings("china_linked_us.txt")}
    companies = []
    for cik in targets:
        obj = store.load_company(cik)
        if not obj:
            continue
        comp = obj["compact"]
        series = facts.build_series(comp)
        m = metrics.compute(series) or {"quarters": len(series["end"])}
        meta = obj.get("meta") or {}
        c = {"cik": cik, "ticker": tick[cik]["ticker"], "exchange": tick[cik]["exchange"],
             "name": meta.get("name") or comp.get("name") or tick[cik].get("name"),
             "sic": meta.get("sic"), "country": meta.get("country"),
             "sector": sectors.sector_of(meta.get("sic")), "industry": sectors.industry_of(meta.get("sic_desc")),
             "shares_out": facts.shares_outstanding(comp), "latest_filed": facts.latest_filed(comp),
             "china_manual": tick[cik]["ticker"].upper() in china_us}
        c.update(m)
        companies.append(c)
    log(f"지표 계산 완료 {len(companies):,}개")

    # 4) 주가: 재무 기준(매출·분기·업종·국가)을 먼저 통과한 종목만 다운로드
    pre = [c for c in companies if c.get("quarters", 0) >= C.MIN_QUARTERS
           and (c.get("revenue_ttm") or 0) >= C.REVENUE_TTM_MIN
           and not screen._excluded_sic(c.get("sic")) and c.get("country") not in C.CHINA_LOCATION_CODES]
    log(f"주가 다운로드 {len(pre):,}개")
    px = prices.fetch_prices([c["ticker"] for c in pre])
    price_splits = list(prices.LAST_DIAG.get("with_splits") or [])
    for c in companies:
        p = px.get(c["ticker"])
        if p:
            c.update(p)
            shares = screen.market_cap_shares(c.get("shares_out"), c.get("diluted_shares_last"))
            if shares:
                c["split_factor"] = screen.split_factor(c.get("splits"), c.get("latest_filed"))
                shares *= c["split_factor"]
            c["mkt_cap"] = c["price"] * shares if shares else None
    log(f"주가 수신 {len(px):,}개")

    # 5) 0단계·1층
    universe = screen.run(companies)
    passed = [c for c in universe if c["pass"]]
    log(f"유니버스 {len(universe):,} → 1층 통과 {len(passed)}")

    # 6) 밸류에이션
    # 순이익 태그가 없던 옛 캐시(v1)는 통과 종목만 이번에 다시 받는다 (나머지는 45일 주기 갱신 때 자연 교체)
    upgraded = 0

    def enrich(rows):
        nonlocal upgraded
        for c in rows:
            obj = store.load_company(c["cik"])
            if obj and (obj["compact"].get("version") or 1) < facts.COMPACT_VERSION:
                try:
                    obj = refresh_company(client, c["cik"], obj, today)
                    store.save_company(c["cik"], obj)
                    fetched[str(c["cik"])] = today.isoformat()
                    upgraded += 1
                except Exception as e:  # noqa: BLE001
                    log(f"  CIK {c['cik']} 순이익 보강 실패: {e}")
            m2 = metrics.compute(facts.build_series(obj["compact"])) if obj else None
            c["net_income_ttm"] = (m2 or {}).get("net_income_ttm")
            annual = normalized.annual_net_income_sec(obj["compact"]) if obj else {}
            c["pe_norm"], c["pe_norm_years"], c["ni_norm_avg"] = normalized.compute(c.get("mkt_cap"), annual)

    enrich(passed)
    if upgraded:
        log(f"순이익 보강 {upgraded}개")

    # TTM PER·PSR은 SEC 재무로 직접 계산 (항상 채워짐). Forward PER·PEG·공매도는 Yahoo (막히면 빈칸)
    qi, yahoo_diag = prices.fetch_quote_info([c["ticker"] for c in passed])
    log(f"Yahoo 조회: {yahoo_diag}")

    # 시총 교차검증 (2026-12-04): 분할 이력을 못 받아 SEC 주식 수가 분할 전 값이면 Yahoo 주식 수로 시총을 다시 잡고
    # 1층을 다시 돌린다 (SNDK: 11/20 8:1 분할 뒤 시총 $12~16B로 계산돼 G 차선 2위, 실제 $100B+)
    cap_fixes = []
    for c in passed:
        y = qi.get(c["ticker"]) or {}
        c["shares_out_yahoo"] = y.get("shares_out_yahoo")
        r = screen.yahoo_share_ratio(c)
        if r:
            old = c["mkt_cap"]
            c["mkt_cap"] = c["price"] * c["shares_out_yahoo"]
            c["cap_fix"] = r
            cap_fixes.append(f"{c['ticker']} {screen.M.fmt_money(old)}→{screen.M.fmt_money(c['mkt_cap'])} (×{r:.2f})")
    if cap_fixes:
        log(f"시총 교차검증 보정 {len(cap_fixes)}개: {cap_fixes}")
        print(f"::warning title=시총 교차검증 보정::{'; '.join(cap_fixes)}", flush=True)
        universe = screen.run(companies)
        new_passed = [c for c in universe if c["pass"]]
        enrich([c for c in new_passed if "pe_norm" not in c])
        for c in new_passed:
            if c.get("ni_norm_avg") and c["ni_norm_avg"] > 0 and c.get("mkt_cap"):
                c["pe_norm"] = c["mkt_cap"] / c["ni_norm_avg"]
        log(f"시총 보정 후 1층 통과 {len(passed)} → {len(new_passed)}")
        passed = new_passed
    for c in passed:
        y = qi.get(c["ticker"]) or prices.parse_info({})
        for k in ("pe_fwd", "peg", "short_pct_float"):
            c[k] = y.get(k)
        cap, rev, ni = c.get("mkt_cap"), c.get("revenue_ttm"), c.get("net_income_ttm")
        c["psr"] = cap / rev if (cap and rev and rev > 0) else None
        c["pe_ttm"] = cap / ni if (cap and ni and ni > 0) else None
        c["entry_tags"] = screen.entry_tags(c)
    screen.score(passed)

    # 7) 저장·비교
    res_df = report.to_frame(sorted(passed, key=lambda c: -c["auto_score"]), report.RESULT_COLS)
    res_df.insert(0, "date", today.isoformat())
    prev_day, prev_df = store.previous_results(today)
    res_path = store.save_results(today, res_df)
    snap = report.to_frame(universe, report.SNAPSHOT_COLS)
    snap["criteria_version"] = C.CRITERIA_VERSION
    store.save_snapshot(today, snap)
    new, exits = report.diff(passed, prev_df, companies, store.load_snapshot(prev_day))

    # 8) 메일
    holdings = store.load_holdings()
    watch = store.load_holdings("watchlist.txt")
    watch_px = {}
    need = sorted(t for t in watch if t not in px)
    if need:
        try:
            watch_px = prices.fetch_prices(need)
        except Exception as e:  # noqa: BLE001 - 관심종목 주가 실패로 메일이 멈추지 않게
            log(f"관심종목 주가 실패: {e}")
    html_body = report.render(today, prev_day, passed, new, exits, holdings, companies,
                              {"universe": len(universe), "refreshed": len(to_refresh)},
                              watch=watch, watch_px=watch_px)
    out = Path(store.ROOT) / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "latest.html").write_text(html_body, encoding="utf-8")
    subject = f"{screen.M.SUBJECT} {today} · 통과 {len(passed)}"
    if new is not None:
        subject += f" · 신규 {len(new)} · 이탈 {len(exits)}"
    if os.environ.get("SKIP_MAIL") == "1":
        mail_status = "skipped (skip_mail)"
    else:
        from . import mailer
        try:
            mailer.send(subject, html_body, [res_path])
            mail_status = "sent"
        except Exception as e:  # noqa: BLE001 - 결과 저장은 계속하고 실패를 기록·경고
            mail_status = f"failed: {type(e).__name__}: {e}"
            # GitHub Actions 화면에 경고로 표시
            print(f"::warning title=메일 발송 실패::{mail_status}", flush=True)

    state["fetched"] = fetched
    state["last_index_date"] = today.isoformat()
    store.save_state(state)

    # 실행 요약: 로그 없이도 결과를 확인할 수 있게 저장소에 남긴다
    summary = {
        "run_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "screen_date": today.isoformat(),
        "max_companies": limit or None,
        "targets": len(targets),
        "refreshed": {"new": len(missing), "recent_filers": len(filed), "stale": len(stale)},
        "with_financials": len(companies),
        "with_prices": len(px),
        "universe": len(universe),
        "passed": len(passed),
        "lanes": {k: sum(c["lane"] == k for c in passed) for k in ("G", "C", "T", "R")},
        "priority": sum(bool(c.get("priority")) for c in passed),
        "new": None if new is None else len(new),
        "exits": None if exits is None else len(exits),
        "date": today.isoformat(), "mail": mail_status,
        "yahoo": yahoo_diag,
        "sec_requests": client.request_count,
        "cap_fixes": cap_fixes,
        "price_splits": price_splits,
    }
    store.save_run_summary(summary)
    log(f"완료 (SEC 요청 {client.request_count:,}건, 메일 {mail_status})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
