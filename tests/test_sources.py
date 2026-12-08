import datetime as dt
import unittest

from pipeline import compute, dates, run
from pipeline.sources import macro, nasdaq, sec, yahoo

from . import fakes

D = dt.date
AS_OF = D(2026, 11, 13)


class ChartTest(unittest.TestCase):
    def fields(self, **kw):
        meta, bars, divs = yahoo.parse_chart(fakes.chart_payload(AS_OF, **kw))
        return yahoo.quote_fields(meta, bars, divs, AS_OF)

    def test_price_is_the_as_of_close_not_a_later_bar(self):
        out = self.fields(price=100.0)
        self.assertEqual(out["price"], 100.0)            # the next trading day's bar (300.0) is ignored
        self.assertEqual(out["pdate"], "2026-11-13")
        self.assertNotIn("plag", out)
        self.assertAlmostEqual(out["chg1d"], 100.0 / 99.99 - 1, places=6)
        self.assertAlmostEqual(out["chg1w"], 100.0 / 99.95 - 1, places=6)   # Fri Nov 6: five sessions back

    def test_identity_fields(self):
        out = self.fields(exchange="NMS", name="Sanofi")
        self.assertEqual(out["exch"], "NASDAQ")
        self.assertEqual(out["yname"], "Sanofi")
        self.assertEqual(out["cur"], "USD")
        self.assertEqual(self.fields(exchange="PNK")["exch"], "OTC")
        self.assertEqual(self.fields(exchange="OID")["exch"], "OTC")
        self.assertEqual(self.fields(exchange="TEX")["exch"], "TXSE")
        meta, bars, divs = yahoo.parse_chart(fakes.chart_payload(AS_OF, exchange="ZZZ"))
        meta["fullExchangeName"] = "OTC Markets Something New"
        self.assertEqual(yahoo.quote_fields(meta, bars, divs, AS_OF)["exch"], "OTC")

    def test_range_and_one_year_return(self):
        out = self.fields(price=100.0)
        in_year = [d for d in fakes.trading_days_back(AS_OF, 300) if d > AS_OF - dt.timedelta(days=365)]
        oldest_back = len(in_year) - 1
        self.assertAlmostEqual(out["hi52"], 102.0, places=3)
        self.assertAlmostEqual(out["lo52"], round(100 * (1 - 0.0001 * oldest_back), 4) * 0.98, places=3)
        # a year back is Thu Nov 13 2025, one session before the oldest bar inside the 52-week window
        self.assertAlmostEqual(out["ret1y"], 100.0 / (100 * (1 - 0.0001 * (oldest_back + 1))) - 1, places=4)

    def test_dividends(self):
        out = self.fields(price=100.0, dividend=0.25)
        self.assertAlmostEqual(out["div_ttm"], 1.0)
        self.assertAlmostEqual(out["dy"], 0.01)
        self.assertAlmostEqual(out["dg5"], 0.05, places=3)
        self.assertEqual(out["div_freq"], 4)

    def test_non_payer(self):
        out = self.fields(dividend=0)
        self.assertEqual(out["dy"], 0.0)
        self.assertNotIn("dg5", out)

    def test_source_gap_leaves_yield_blank(self):
        out = self.fields(dividend=0.25, last_div=D(2025, 3, 31))
        self.assertNotIn("dy", out)
        self.assertEqual(out["div_gap"], 1)
        self.assertEqual(out["div_last"], "2025-03-31")
        self.assertAlmostEqual(out["dg5"], 0.05, places=3)     # growth up to the last payment on record ...
        self.assertEqual(out["dg5_old"], 1)                    # ... flagged as out of date

    def test_stale_price_is_flagged(self):
        payload = fakes.chart_payload(AS_OF)
        res = payload["chart"]["result"][0]
        quote = res["indicators"]["quote"][0]
        for key in ("close", "high", "low"):
            quote[key][-2] = None    # no trade on the as-of day
            quote[key][-3] = None    # ... nor the day before
        meta, bars, divs = yahoo.parse_chart(payload)
        out = yahoo.quote_fields(meta, bars, divs, AS_OF)
        self.assertEqual(out["plag"], 2)
        self.assertEqual(out["pdate"], "2026-11-11")

    def test_a_holiday_is_not_counted_as_a_missed_trading_day(self):
        friday_after_thanksgiving = D(2026, 11, 27)
        payload = fakes.chart_payload(D(2026, 11, 25))      # last bar Wed Nov 25; Thu Nov 26 is a holiday
        res = payload["chart"]["result"][0]
        res["timestamp"].pop()                               # drop the fixture's next-day bar (Fri Nov 27 itself)
        for key in ("close", "high", "low"):
            res["indicators"]["quote"][0][key].pop()
        meta, bars, divs = yahoo.parse_chart(payload)
        out = yahoo.quote_fields(meta, bars, divs, friday_after_thanksgiving)
        self.assertEqual(out["plag"], 1)                     # only Friday itself is missing

    def test_live_point_is_merged_into_its_day(self):
        payload = fakes.chart_payload(AS_OF)
        res = payload["chart"]["result"][0]
        friday_close = dates.to_epoch(AS_OF) + 21 * 3600   # Friday 16:00 New York
        res["timestamp"].insert(-1, friday_close)
        for key, value in (("close", 101.5), ("high", 101.5), ("low", 101.5)):
            res["indicators"]["quote"][0][key].insert(-1, value)
        meta, bars, divs = yahoo.parse_chart(payload)
        out = yahoo.quote_fields(meta, bars, divs, AS_OF)
        self.assertEqual(out["price"], 101.5)
        self.assertAlmostEqual(out["chg1d"], 101.5 / 99.99 - 1, places=4)   # still compared with the previous session

    def test_intraday_bar_for_a_later_day_is_ignored(self):
        # a retry while the market is open sees today's partial bar: the as-of close must still be reported
        out = self.fields(price=100.0)
        self.assertEqual(out["price"], 100.0)

    def test_unusable_payloads_raise(self):
        with self.assertRaises(ValueError):
            yahoo.parse_chart({"chart": {"result": None, "error": {"description": "No data found"}}})
        with self.assertRaises(ValueError):
            yahoo.parse_chart({"chart": {"result": [{"meta": {}, "timestamp": [], "indicators": {"quote": [{}]}}]}})
        with self.assertRaises(ValueError):
            yahoo.parse_chart({})

    def test_symbol_forms(self):
        self.assertEqual(yahoo.yahoo_symbol("BF/B"), "BF-B")
        self.assertEqual(yahoo.yahoo_symbol(" mog/a "), "MOG-A")
        self.assertEqual(nasdaq.forecast_symbol("BF/B"), "BF.B")
        self.assertEqual(yahoo.split_currency("GBp"), ("GBP", 0.01))
        self.assertEqual(yahoo.split_currency("EUR"), ("EUR", 1.0))
        self.assertEqual(yahoo.split_currency(None), (None, 1.0))


class FundamentalsTest(unittest.TestCase):
    def series(self, **kw):
        return yahoo.parse_timeseries(fakes.timeseries_payload(fakes.company_series(AS_OF, **kw)))

    def test_usd_company(self):
        out = yahoo.fundamentals_fields(self.series(), AS_OF, price=100.0)
        self.assertEqual(out["eps_a"], {"2022": 4.0, "2023": 4.4, "2024": 4.8, "2025": 5.2})
        self.assertNotIn("fcur", out)
        self.assertEqual(out["mcap"], 2500)
        self.assertEqual(out["ev"], 2800)
        self.assertEqual(out["ebitda"], 270)                 # normalized, trailing twelve months
        self.assertTrue(out["ebitda_b"].startswith("TTM "))
        self.assertEqual(out["fcf"], 120)
        self.assertEqual(out["fpe"], 16.0)
        self.assertAlmostEqual(out["feps"], 6.25)
        self.assertNotIn("unit_flag", out)                   # 100 / 5.4 = 18.5, matching Yahoo's own P/E
        z, _, _ = compute.altman_z(380, 2200, 720, 200, 2500, 910, 1150)
        self.assertAlmostEqual(out["z"], z, places=3)
        self.assertEqual(out["f"], 9)
        self.assertEqual(out["ft"], "111111111")

    def test_foreign_reporter_is_converted(self):
        fx = compute.FxBook("USD")
        fx.add("EUR", [(AS_OF - dt.timedelta(days=7 * i), 1.10) for i in range(330)])
        out = yahoo.fundamentals_fields(self.series(currency="EUR"), AS_OF, price=100.0, fx=fx)
        self.assertEqual(out["fcur"], "EUR")
        self.assertAlmostEqual(out["fx"], 1.10)
        self.assertAlmostEqual(out["eps_a"]["2025"], 5.72)   # 5.2 EUR at the year's average rate
        self.assertEqual(out["eps_ar"]["2025"], 5.2)
        self.assertAlmostEqual(out["ebitda"], 297.0)
        self.assertEqual(out["mcap"], 2500)                  # already quoted in USD
        z, _, _ = compute.altman_z(380, 2200, 720, 200, 2500 / 1.10, 910, 1150)
        self.assertAlmostEqual(out["z"], z, places=3)        # market value moved into EUR, not statements into USD

    def test_missing_exchange_rate_leaves_money_blank_rather_than_wrong(self):
        out = yahoo.fundamentals_fields(self.series(currency="EUR"), AS_OF, price=100.0, fx=compute.FxBook("USD"))
        self.assertEqual(out["fx_missing"], 1)
        self.assertNotIn("eps_a", out)
        self.assertNotIn("ebitda", out)
        self.assertNotIn("z", out)

    def test_dividend_yield_from_the_cash_flow_statement(self):
        out = yahoo.fundamentals_fields(self.series(), AS_OF, price=100.0)
        self.assertAlmostEqual(out["dy_cf"], 55 / 2500.0)
        self.assertTrue(out["dy_cf_b"].startswith("TTM "))
        fx = compute.FxBook("USD")
        fx.add("EUR", [(AS_OF - dt.timedelta(days=7 * i), 1.10) for i in range(330)])
        eur = yahoo.fundamentals_fields(self.series(currency="EUR"), AS_OF, price=100.0, fx=fx)
        self.assertAlmostEqual(eur["dy_cf"], 55 * 1.10 / 2500.0)                    # converted before dividing by a USD market cap

    def test_dividend_yield_falls_back_to_the_last_fiscal_year(self):
        raw = fakes.company_series(AS_OF)
        raw["trailingCashDividendsPaid"] = [((AS_OF - dt.timedelta(days=500)).isoformat(), -55, "USD")]
        out = yahoo.fundamentals_fields(yahoo.parse_timeseries(fakes.timeseries_payload(raw)), AS_OF, price=100.0)
        self.assertAlmostEqual(out["dy_cf"], 52 / 2500.0)
        self.assertEqual(out["dy_cf_b"], "FY 2025-12-31")

    def test_z_score_uses_reserves_when_retained_earnings_are_not_reported(self):
        series = self.series(with_retained=False, with_equity=True)
        out = yahoo.fundamentals_fields(series, AS_OF, price=100.0)
        z, _, _ = compute.altman_z(380, 2200, 1290 - 100 - 300 + 50, 200, 2500, 910, 1150)
        self.assertAlmostEqual(out["z"], z, places=3)
        self.assertEqual(out["z_est"], 1)
        self.assertNotIn("z_est", yahoo.fundamentals_fields(self.series(with_equity=True), AS_OF, price=100.0))   # reported figure wins

    def test_z_score_reports_missing_inputs(self):
        out = yahoo.fundamentals_fields(self.series(with_retained=False), AS_OF, price=100.0)
        self.assertNotIn("z", out)
        self.assertEqual(out["z_miss"], ["retained earnings"])
        self.assertEqual(out["f"], 9)

    def test_unit_mismatch_is_flagged(self):
        out = yahoo.fundamentals_fields(self.series(), AS_OF, price=400.0)   # price implies P/E 74 vs Yahoo's 18.5
        self.assertEqual(out["unit_flag"], 1)

    def test_stale_trailing_figures_fall_back_to_last_fiscal_year(self):
        raw = fakes.company_series(AS_OF)
        old = (AS_OF - dt.timedelta(days=400)).isoformat()
        for key in ("trailingNormalizedEBITDA", "trailingEBITDA", "trailingFreeCashFlow"):
            raw[key] = [(old, raw[key][0][1], "USD")]
        out = yahoo.fundamentals_fields(yahoo.parse_timeseries(fakes.timeseries_payload(raw)), AS_OF, price=100.0)
        self.assertEqual(out["ebitda"], 260)
        self.assertEqual(out["ebitda_b"], "FY 2025-12-31")
        self.assertEqual(out["fcf"], 115)

    def test_stray_interim_rows_are_not_fiscal_years(self):
        raw = fakes.company_series(AS_OF, fy_month_end="03-31")
        raw["annualDilutedEPS"] = [("2025-03-31", 159.47, "USD"), ("2025-06-30", 159.52, "USD"),
                                   ("2025-09-30", 164.67, "USD"), ("2026-03-31", 212.33, "USD")]
        series = yahoo.parse_timeseries(fakes.timeseries_payload(raw))
        self.assertEqual([d.isoformat() for d in yahoo.fiscal_year_ends(series)],
                         ["2022-03-31", "2023-03-31", "2024-03-31", "2025-03-31"])

    def test_eps_falls_back_to_income_over_shares(self):
        raw = fakes.company_series(AS_OF)
        raw["annualDilutedEPS"] = raw["annualDilutedEPS"][:3]     # latest year missing
        out = yahoo.fundamentals_fields(yahoo.parse_timeseries(fakes.timeseries_payload(raw)), AS_OF, price=100.0)
        self.assertAlmostEqual(out["eps_a"]["2025"], round(130 / 24.8, 4), places=3)

    def test_year_end_just_after_new_year_keeps_its_label(self):
        ends = [D(2023, 12, 30), D(2024, 12, 28), D(2026, 1, 3)]
        self.assertEqual([dates.fiscal_label_year(d) for d in ends], [2023, 2024, 2025])

    def test_layout_change_raises(self):
        with self.assertRaises(ValueError):
            yahoo.parse_timeseries({"finance": {"error": "nope"}})
        self.assertEqual(yahoo.parse_timeseries({"timeseries": {"result": []}}), {})


class SearchTest(unittest.TestCase):
    def test_exact_symbol_match(self):
        out = yahoo.parse_search(fakes.search_payload("SNY", "Healthcare", "Drug Manufacturers—General"), "SNY")
        self.assertEqual(out, {"ysector": "Healthcare", "yindustry": "Drug Manufacturers - General"})

    def test_class_share_symbol(self):
        out = yahoo.parse_search(fakes.search_payload("BF-B"), "BF/B")
        self.assertEqual(out["ysector"], "Industrials")

    def test_no_match(self):
        self.assertIsNone(yahoo.parse_search({"quotes": [{"symbol": "OTHER", "sector": "X"}]}, "SNY"))
        with self.assertRaises(ValueError):
            yahoo.parse_search({"nope": 1}, "SNY")


class NasdaqTest(unittest.TestCase):
    def test_forecast_rows(self):
        out = nasdaq.parse_forecast(fakes.forecast_payload(2026, month="Oct"))
        self.assertEqual(out, {"2026": [6.0, 8], "2027": [6.6, 6], "2028": [7.3, 4], "2029": [8.1, 2]})

    def test_unknown_symbol_is_no_data(self):
        self.assertIsNone(nasdaq.parse_forecast(fakes.FORECAST_UNKNOWN))

    def test_known_symbol_without_analyst_coverage_is_no_data(self):
        payload = {"data": {"symbol": "l", "quarterlyForecast": None, "yearlyForecast": None}, "status": {"rCode": 200}}
        self.assertIsNone(nasdaq.parse_forecast(payload))
        with self.assertRaises(ValueError):
            nasdaq.parse_forecast({"data": {"symbol": "l", "yearlyForecast": ["surprise"]}, "status": {"rCode": 200}})

    def test_text_numbers_and_blanks(self):
        payload = fakes.forecast_payload(2026)
        payload["data"]["yearlyForecast"]["rows"][0]["consensusEPSForecast"] = "$1,234.50"
        payload["data"]["yearlyForecast"]["rows"][1]["consensusEPSForecast"] = "N/A"
        out = nasdaq.parse_forecast(payload)
        self.assertEqual(out["2026"][0], 1234.5)
        self.assertNotIn("2027", out)

    def test_layout_change_raises(self):
        with self.assertRaises(ValueError):
            nasdaq.parse_forecast({"unexpected": True})
        with self.assertRaises(ValueError):
            nasdaq.parse_forecast({"status": {}, "data": {"somethingElse": 1}})

    def test_growth_feed(self):
        parsed = nasdaq.parse_growth(fakes.growth_payload(2026, growth=10.87, pe_actual=30.94, pe_estimate=27.9))
        self.assertEqual(parsed["actual_year"], "2025")
        self.assertEqual(parsed["pe"]["2025"], 30.94)
        self.assertEqual(parsed["growth"]["2026"], 10.87)
        self.assertIsNone(nasdaq.parse_growth(fakes.FORECAST_UNKNOWN))
        self.assertIsNone(nasdaq.parse_growth({"status": {}, "data": {"per": {"peRatioChart": []}, "gr": {"peGrowthChart": []}}}))
        with self.assertRaises(ValueError):
            nasdaq.parse_growth({"status": {}, "data": {"somethingElse": 1}})
        with self.assertRaises(ValueError):
            nasdaq.parse_growth(["nope"])

    def test_adjusted_last_year_from_growth_and_pe(self):
        # Agilent: consensus 6.20 for 2026, expected growth 10.87%, P/E 30.94 on 2025 actual and 27.90 on 2026.
        parsed = nasdaq.parse_growth(fakes.growth_payload(2026, growth=10.87, pe_actual=30.94, pe_estimate=27.9))
        estimates = {"2026": [6.2, 8], "2027": [6.75, 8]}
        self.assertEqual(nasdaq.adjusted_last_year(parsed, estimates), ("2025", 5.592))

    def test_adjusted_last_year_with_only_one_route(self):
        parsed = nasdaq.parse_growth(fakes.growth_payload(2027, growth=9.19, pe_actual=0.0, pe_estimate=0.0))   # no P/Es published
        self.assertEqual(nasdaq.adjusted_last_year(parsed, {"2027": [1.67, 6]}), ("2026", 1.529))
        falling = nasdaq.parse_growth(fakes.growth_payload(2026, growth=-56.19, pe_actual=11.67, pe_estimate=26.64))
        self.assertEqual(nasdaq.adjusted_last_year(falling, {"2026": [2.97, 3]})[0], "2025")
        self.assertAlmostEqual(nasdaq.adjusted_last_year(falling, {"2026": [2.97, 3]})[1], 6.78, places=2)

    def test_adjusted_last_year_is_withheld_when_unsure(self):
        parsed = nasdaq.parse_growth(fakes.growth_payload(2026, growth=10.0, pe_actual=40.0, pe_estimate=20.0))
        self.assertIsNone(nasdaq.adjusted_last_year(parsed, {"2026": [6.0, 5]}))     # the two routes disagree
        good = nasdaq.parse_growth(fakes.growth_payload(2026))
        self.assertIsNone(nasdaq.adjusted_last_year(good, {"2027": [6.0, 5]}))       # no estimate for the first year
        self.assertIsNone(nasdaq.adjusted_last_year(good, None))
        self.assertIsNone(nasdaq.adjusted_last_year(None, {"2026": [6.0, 5]}))
        self.assertIsNone(nasdaq.adjusted_last_year(good, {"2026": [-0.5, 5]}))      # growth from a loss means nothing
        collapsing = nasdaq.parse_growth(fakes.growth_payload(2026, growth=-99.0, pe_actual=0, pe_estimate=0))
        self.assertIsNone(nasdaq.adjusted_last_year(collapsing, {"2026": [0.1, 2]}))

    def test_screener(self):
        listing = nasdaq.parse_screener(fakes.screener_payload({
            "BF/B": ("United States", "", "", ""), "LEN.B": ("United States", "Consumer Discretionary", "Homebuilding", 3e10),
            "ABC^A": ("United States", "", "", "")}))
        self.assertNotIn("ABC^A", listing)                       # preferred shares skipped
        self.assertEqual(nasdaq.screener_lookup(listing, "BF/B")["country"], "United States")
        self.assertEqual(nasdaq.screener_lookup(listing, "LEN/B")["mcap"], 3e10)
        self.assertIsNone(nasdaq.screener_lookup(listing, "MOG/A"))

    def test_truncated_screener_is_rejected(self):
        with self.assertRaises(ValueError):
            nasdaq.parse_screener({"data": {"rows": [{"symbol": "A", "country": "United States"}]}})


class MacroTest(unittest.TestCase):
    def test_treasury_csv(self):
        points = macro.parse_treasury_csv(fakes.treasury_csv(AS_OF, 5.15))
        self.assertEqual(points[-1], (AS_OF, 5.15))
        with self.assertRaises(ValueError):
            macro.parse_treasury_csv("<html>maintenance</html>")

    def test_cpi_year_over_year(self):
        monthly = {(2025, 10): 300.0, (2026, 9): 308.0, (2026, 10): 309.0}
        out = macro.cpi_from_monthly(monthly, AS_OF)
        self.assertAlmostEqual(out["yoy"], 0.03)
        self.assertEqual(out["month"], "2026-10")
        self.assertNotIn("note", out)

    def test_cpi_with_an_unpublished_base_month(self):
        monthly = {(2025, 9): 324.245, (2025, 11): 325.063, (2026, 10): 337.511}
        out = macro.cpi_from_monthly(monthly, AS_OF)
        self.assertAlmostEqual(out["yoy"], 337.511 / (324.245 * 325.063) ** 0.5 - 1, places=5)
        self.assertIn("never published", out["note"])

    def test_cpi_too_old_or_incomplete(self):
        self.assertIsNone(macro.cpi_from_monthly({(2025, 1): 300.0, (2026, 1): 309.0}, AS_OF))
        self.assertIsNone(macro.cpi_from_monthly({(2026, 10): 309.0}, AS_OF))
        self.assertIsNone(macro.cpi_from_monthly({}, AS_OF))


if __name__ == "__main__":
    unittest.main()


GONE = ("TotalRevenue", "DilutedEPS", "BasicEPS", "DilutedAverageShares", "BasicAverageShares", "EBITDA", "MarketCap",
        "EnterpriseValue", "PeRatio", "ForwardPeRatio", "PegRatio")


class RestrictedFeedTest(unittest.TestCase):
    """Since 7 Dec 2026 Yahoo withholds revenue, EPS, average shares, market cap and EV from scripts."""

    def series(self, financial=False, **kw):
        raw = fakes.company_series(AS_OF, **kw)
        for name in list(raw):
            if name in {p + g for p in ("annual", "quarterly", "trailing") for g in GONE}:
                del raw[name]
        q = (AS_OF - dt.timedelta(days=45)).isoformat()
        cur = kw.get("currency", "USD")
        fy = sorted(d for d, _v, _c in raw["annualNetIncome"])
        raw["annualOperatingRevenue"] = [(d, v, cur) for d, v in zip(fy, (900, 950, 1000, 1100))]
        raw["trailingOperatingRevenue"] = [(q, 1150.0, cur)]
        raw["trailingNetIncomeCommonStockholders"] = [(q, 125.0, cur)]
        raw["quarterlyOrdinarySharesNumber"] = [(q, 25.0, cur)]
        raw["quarterlyTotalDebt"] = [(q, 500.0, cur)]
        raw["quarterlyCashAndCashEquivalents"] = [(q, 150.0, cur)]
        raw["quarterlyCashCashEquivalentsAndShortTermInvestments"] = [(q, 200.0, cur)]
        if financial:
            for name in [n for n in raw if "CurrentAssets" in n or "WorkingCapital" in n]:
                del raw[name]
        return yahoo.parse_timeseries(fakes.timeseries_payload(raw))

    def test_ordinary_share_rebuilt_from_share_count(self):
        out = yahoo.fundamentals_fields(self.series(), AS_OF, price=100.0)
        self.assertEqual(out["mcap"], 2500)                    # 25 shares x 100
        self.assertEqual(out["mcap_how"], "shares")
        self.assertEqual(out["ev"], 2800)                       # + debt 500 - cash and short-term investments 200
        self.assertEqual(out["ev_calc"], 1)
        self.assertEqual(out["eps_a"], {"2022": 4.0, "2023": 4.4, "2024": 4.8, "2025": 5.2})   # net income / shares
        self.assertEqual(out["eps_calc"], 1)
        self.assertEqual(out["eps_ttm"], 5.0)
        self.assertEqual(out["pe"], 20.0)                       # 2500 / 125
        self.assertIsNotNone(out.get("z"))                      # revenue comes from operating revenue
        self.assertIsNotNone(out.get("f"))

    def test_financial_company_subtracts_cash_only(self):
        out = yahoo.fundamentals_fields(self.series(financial=True), AS_OF, price=100.0)
        self.assertEqual(out["ev"], 2850)                       # 2500 + 500 - 150

    def test_adr_ratio_from_an_earlier_market_cap(self):
        # an earlier market cap implies 100 traded units over 25 ordinary shares: 4 ADRs per share
        out = yahoo.fundamentals_fields(self.series(), AS_OF, price=25.0, cap_hints=[(101.0, "2026-11-23", "hist")],
                                        is_adr=True)
        self.assertEqual(out["adr_k"], 4.0)
        self.assertEqual(out["mcap"], 2500)                     # 25 shares x 4 x 25
        self.assertEqual(out["mcap_how"], "hist")
        self.assertEqual(out["eps_a"]["2025"], 1.3)             # 130 / (25 x 4)
        self.assertEqual(out["eps_ttm"], 1.25)

    def test_unusual_ratio_keeps_the_exact_units(self):
        out = yahoo.fundamentals_fields(self.series(), AS_OF, price=10.0, cap_hints=[(34.0, "2026-11-23", "hist")],
                                        is_adr=True)
        self.assertEqual(out["mcap"], 340)
        self.assertAlmostEqual(out["adr_k"], 34.0 / 25, places=5)

    def test_adr_without_anything_to_go_on_has_no_market_cap(self):
        out = yahoo.fundamentals_fields(self.series(), AS_OF, price=25.0, is_adr=True)
        self.assertNotIn("mcap", out)
        self.assertNotIn("ev", out)
        self.assertEqual(out["eps_a"]["2025"], 5.2)             # per ordinary share, as there is no ratio

    def test_ratio_from_price_to_sales(self):
        series = self.series()
        day = AS_OF - dt.timedelta(days=45)
        series["quarterlyPsRatio"] = [yahoo.Point(day, 2500.0 * 1.04 / 1150.0, None)]   # a bit off, as in practice
        closes = [(day, 100.0), (AS_OF, 110.0)]
        out = yahoo.fundamentals_fields(series, AS_OF, price=27.5, closes=[(d, c / 4) for d, c in closes], is_adr=True)
        self.assertEqual(out["adr_k"], 4.0)
        self.assertEqual(out["mcap_how"], "ps")
        self.assertEqual(out["mcap"], 2750)

    def test_units_per_share(self):
        self.assertEqual(yahoo.units_per_share(1e9, 4e9), 0.25)
        self.assertEqual(yahoo.units_per_share(4.1e9, 4e9), 1.0)
        self.assertIsNone(yahoo.units_per_share(1.37e9, 1e9))
        self.assertEqual(yahoo.units_per_share(0.58, 1.0, tolerance=0.2), 0.5)
        self.assertIsNone(yahoo.units_per_share(0.41, 1.0, tolerance=0.2))   # between 1/2 and 1/3: ambiguous
        self.assertIsNone(yahoo.units_per_share(None, 1.0))


class ForwardEpsFallbackTest(unittest.TestCase):
    def test_nasdaq_consensus_fills_next_year(self):
        series = RestrictedFeedTest().series()
        row = {"s": "TEST", "price": 120.0, "cur": "USD", "eps_e": {"2026": [6.0, 5], "2027": [6.6, 4]}}
        outcome = run.build_fundamentals(series, AS_OF, row, {}, set())
        self.assertEqual(outcome.data["feps"], 6.0)
        self.assertEqual(outcome.data["feps_src"], "nq")
        self.assertEqual(outcome.data["fpe"], 20.0)


class CapHintOrderTest(unittest.TestCase):
    def test_yahoo_history_beats_nasdaq_and_survives_as_carried(self):
        class History(object):
            def get(self, symbol):
                return (2500.0, "2026-11-02", 100.0, "2026-11-06")      # Yahoo's own: 25 units at 100
        row = {"s": "T", "price": 100.0, "cur": "USD", "nmcap": 5000.0}  # Nasdaq says twice that
        hints = run.cap_hints(row, None, History())
        self.assertEqual([h[2] for h in hints], ["hist", "nq"])
        out = yahoo.fundamentals_fields(RestrictedFeedTest().series(), AS_OF, price=100.0, cap_hints=hints)
        self.assertEqual(out["mcap"], 2500)
        self.assertEqual(out["mcap_how"], "hist")
        later = run.cap_hints({"s": "T", "price": 100.0, "cur": "USD", "nmcap": 5000.0}, out, type(
            "Empty", (), {"get": lambda self, s: None})())
        self.assertEqual(later[0][2], "hist")                       # the ratio's origin is remembered

    def test_best_hint_without_clean_ratio_is_kept_exactly(self):
        hints = [(34.0, "2026-11-02", "hist"), (25.0, None, "nq")]
        out = yahoo.fundamentals_fields(RestrictedFeedTest().series(), AS_OF, price=10.0, cap_hints=hints)
        self.assertEqual(out["mcap"], 340)                          # not Nasdaq's clean-looking 250


class BankAndRatioTest(unittest.TestCase):
    def test_bank_gets_no_enterprise_value(self):
        series = RestrictedFeedTest().series(financial=True)
        series["annualNetInterestIncome"] = [yahoo.Point(dt.date(2025, 12, 31), 50.0, "USD")]
        self.assertNotIn("ev", yahoo.fundamentals_fields(series, AS_OF, price=100.0))
        series["annualTotalPremiumsEarned"] = [yahoo.Point(dt.date(2025, 12, 31), 80.0, "USD")]   # an insurer
        self.assertEqual(yahoo.fundamentals_fields(series, AS_OF, price=100.0)["ev"], 2850)

    def test_published_adr_ratio(self):
        out = yahoo.fundamentals_fields(RestrictedFeedTest().series(), AS_OF, price=25.0, is_adr=True, adr_ratio=4.0)
        self.assertEqual((out["mcap"], out["mcap_how"], out["adr_k"]), (2500, "dr", 4.0))
        # the directory's own market cap disagrees by far more than 25%: Yahoo counts shares differently
        out = yahoo.fundamentals_fields(RestrictedFeedTest().series(), AS_OF, price=25.0, is_adr=True, adr_ratio=0.25,
                                        cap_hints=[(100.0, None, "dr")])
        self.assertEqual(out["mcap"], 2500)
        self.assertEqual(out["adr_k"], 4.0)
        # Yahoo's own past market cap outranks the directory
        out = yahoo.fundamentals_fields(RestrictedFeedTest().series(), AS_OF, price=25.0, is_adr=True, adr_ratio=8.0,
                                        cap_hints=[(100.0, "2026-11-02", "hist")])
        self.assertEqual(out["mcap_how"], "hist")

    def test_parse_ratio(self):
        from pipeline.sources import depositary
        self.assertEqual(depositary.parse_ratio("1 : 4"), 0.25)
        self.assertEqual(depositary.parse_ratio("100:1"), 100.0)
        self.assertIsNone(depositary.parse_ratio("n/a"))
        self.assertIsNone(depositary.parse_ratio("0:1"))


class SecEpsTest(unittest.TestCase):
    """Diluted EPS as filed with the SEC fills the years Yahoo no longer sends EPS for."""

    def setUp(self):
        self.series = RestrictedFeedTest().series()
        self.fy = sorted(p[0] for p in self.series["annualNetIncome"])

    def filed(self, cur="USD"):
        return {"cur": cur, "by_end": {self.fy[-1].isoformat(): 5.05, (self.fy[-2] + dt.timedelta(days=3)).isoformat(): 4.31}}

    def test_filed_figures_win_over_the_worked_out_ones(self):
        out = yahoo.fundamentals_fields(self.series, AS_OF, price=100.0, reported_eps=self.filed())
        self.assertEqual(out["eps_a"]["2025"], 5.05)
        self.assertEqual(out["eps_a"]["2024"], 4.31)            # a few days off the fiscal year end still matches
        self.assertEqual(out["eps_a"]["2023"], 4.4)             # not filed: net income / shares
        self.assertEqual(out["eps_how"], {"2025": "sec", "2024": "sec", "2023": "calc", "2022": "calc"})
        self.assertEqual(out["eps_calc"], 1)

    def test_all_years_filed_leaves_nothing_worked_out(self):
        by_end = {d.isoformat(): 4.1 + 0.4 * i for i, d in enumerate(self.fy)}
        out = yahoo.fundamentals_fields(self.series, AS_OF, price=100.0, reported_eps={"cur": "USD", "by_end": by_end})
        self.assertEqual(set(out["eps_how"].values()), {"sec"})
        self.assertEqual(out["eps_a"]["2025"], 5.3)

    def test_filed_eps_per_share_becomes_per_adr(self):
        out = yahoo.fundamentals_fields(self.series, AS_OF, price=25.0, cap_hints=[(101.0, "2026-11-23", "hist")],
                                        is_adr=True, reported_eps=self.filed())
        self.assertEqual(out["eps_a"]["2025"], 1.2625)          # 5.05 per share / 4 ADRs per share

    def test_figure_for_another_share_class_is_not_used(self):
        by_end = {self.fy[-1].isoformat(): 7800.0}               # e.g. per Class A share, 1,500 B shares each
        out = yahoo.fundamentals_fields(self.series, AS_OF, price=100.0, reported_eps={"cur": "USD", "by_end": by_end})
        self.assertEqual(out["eps_a"]["2025"], 5.2)
        self.assertEqual(out["eps_how"]["2025"], "calc")

    def test_figures_in_a_third_currency_are_not_used(self):
        out = yahoo.fundamentals_fields(self.series, AS_OF, price=100.0, reported_eps=self.filed("GBP"))
        self.assertEqual(out["eps_a"]["2025"], 5.2)
        self.assertEqual(out["eps_how"]["2025"], "calc")


class SecParseTest(unittest.TestCase):
    def fact(self, start, end, val, form="10-K", filed="2025-02-01"):
        return {"start": start, "end": end, "val": val, "form": form, "filed": filed}

    def test_full_years_only_latest_filing_wins(self):
        payload = {"units": {"USD/shares": [
            self.fact("2023-01-01", "2023-12-31", 2.10, filed="2024-02-01"),
            self.fact("2023-01-01", "2023-12-31", 2.05, filed="2025-02-01"),     # restated as a comparative
            self.fact("2024-01-01", "2024-12-31", 2.50),
            self.fact("2024-10-01", "2024-12-31", 0.70),                         # a quarter inside the 10-K
            self.fact("2024-01-01", "2024-06-30", 1.20, form="10-Q"),
        ]}}
        self.assertEqual(sec.parse_concept(payload), {"cur": "USD", "by_end": {"2023-12-31": 2.05, "2024-12-31": 2.50}})

    def test_foreign_filer_currency(self):
        payload = {"units": {"JPY/shares": [self.fact("2024-04-01", "2025-03-31", 310.5, form="20-F")]}}
        self.assertEqual(sec.parse_concept(payload)["cur"], "JPY")

    def test_unknown_layout_raises(self):
        with self.assertRaises(ValueError):
            sec.parse_concept({"facts": {}})

    def test_ticker_list(self):
        payload = {"0": {"cik_str": 320193, "ticker": "AAPL"}, "1": {"cik_str": 1067983, "ticker": "BRK-B"},
                   "2": {"cik_str": 999, "ticker": "AAPL"}}
        self.assertEqual(sec.parse_tickers(payload), {"AAPL": 320193, "BRK-B": 1067983})
        self.assertEqual(sec.sec_key("BRK/B"), "BRK-B")


class SecFetchTest(unittest.TestCase):
    def client(self, responses):
        from . import test_net
        return test_net.make(responses)

    def test_next_tag_tried_when_one_is_missing(self):
        body = ('{"units": {"USD/shares": [{"start": "2025-01-01", "end": "2025-12-31", "val": 3.0, '
                '"form": "10-K", "filed": "2026-02-01"}]}}').encode()
        client, transport, _ = self.client([(404, b"{}"), (200, body)])
        found = sec.fetch_eps(client, 320193, AS_OF)
        self.assertTrue(found.is_ok)
        self.assertEqual(found.data["eps_sec"], {"2025-12-31": 3.0})
        self.assertIn("CIK0000320193/us-gaap/EarningsPerShareDiluted", transport.calls[0][0])
        self.assertIn("ifrs-full/DilutedEarningsLossPerShare", transport.calls[1][0])

    def test_contact_sent_to_the_sec_only(self):
        from pipeline import config
        saved = config.SEC_CONTACT
        config.SEC_CONTACT = "someone@example.com"
        try:
            client, transport, _ = self.client([(200, b"{}")])
            client.get(sec.TICKERS_URL)
            client.get("https://query1.finance.yahoo.com/v8/finance/chart/A")
        finally:
            config.SEC_CONTACT = saved
        self.assertTrue(transport.calls[0][1]["User-Agent"].endswith(" someone@example.com"))
        self.assertNotIn("@", transport.calls[1][1]["User-Agent"])
