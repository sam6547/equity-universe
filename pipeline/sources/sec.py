"""Reported EPS from SEC EDGAR's XBRL data (free, official; US companies and foreign SEC filers).

    https://www.sec.gov/files/company_tickers.json          ticker -> CIK, one call per run
    https://data.sec.gov/api/xbrl/companyconcept/CIK##########/<taxonomy>/<tag>.json
                                                             every value a company has filed for one item

The SEC asks automated clients to say who they are: every request carries a User-Agent with a
contact email (config.SEC_CONTACT, set from the SEC_CONTACT secret). Without one, this source is
skipped. Limit: 10 requests a second (the job paces itself well below that).
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Dict, Optional, Tuple

from .. import compute, config, dates, net
from ..result import Result

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
CONCEPT_URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK%010d/%s/%s.json"

# Tried in order; the first with annual figures wins. Diluted before basic, US GAAP before IFRS.
EPS_TAGS = (("us-gaap", "EarningsPerShareDiluted"), ("ifrs-full", "DilutedEarningsLossPerShare"),
            ("us-gaap", "EarningsPerShareBasicAndDiluted"), ("us-gaap", "EarningsPerShareBasic"),
            ("ifrs-full", "BasicEarningsLossPerShare"))
ANNUAL_FORMS = ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-KT")


def enabled():
    return bool(config.SEC_CONTACT)


def sec_key(symbol):
    """Our symbol -> the SEC's ticker spelling (BRK/B -> BRK-B)."""
    return symbol.replace("/", "-").replace(".", "-").upper()


def parse_tickers(payload):
    # type: (dict) -> Dict[str, int]
    if not isinstance(payload, dict):
        raise ValueError("unexpected ticker list layout")
    out = {}
    for item in payload.values():
        ticker, cik = str(item.get("ticker") or "").upper(), item.get("cik_str")
        if ticker and isinstance(cik, int) and ticker not in out:
            out[ticker] = cik
    return out


def fetch_tickers(client):
    # type: (net.Client) -> Tuple[Optional[Dict[str, int]], str]
    resp = client.get(TICKERS_URL)
    if not resp.ok:
        return None, resp.describe()
    try:
        return parse_tickers(json.loads(resp.body.decode("utf-8", "replace"))), ""
    except Exception as exc:  # noqa: BLE001
        return None, "unexpected ticker list format: %s" % exc


def parse_concept(payload):
    # type: (dict) -> Optional[dict]
    """companyconcept answer -> {"cur": "USD", "by_end": {"2025-09-27": 7.46, ...}} for full fiscal years.

    Keeps values from annual reports covering 330-400 days; where a year was filed more than once
    (restated, or repeated as a comparative), the latest filing wins.
    """
    units = (payload or {}).get("units")
    if not isinstance(units, dict):
        raise ValueError("unexpected concept layout")
    best = None
    for unit, facts in units.items():
        if not unit.endswith("/shares") or not isinstance(facts, list):
            continue
        by_end = {}
        for f in facts:
            if f.get("form") not in ANNUAL_FORMS or not compute.is_num(f.get("val")):
                continue
            try:
                start, end = dates.parse_date(f["start"]), dates.parse_date(f["end"])
            except (KeyError, ValueError):
                continue
            if not 330 <= (end - start).days <= 400:
                continue
            key = end.isoformat()
            filed = f.get("filed") or ""
            if key not in by_end or filed >= by_end[key][1]:
                by_end[key] = (float(f["val"]), filed)
        if by_end and (best is None or len(by_end) > len(best["by_end"])):
            best = {"cur": unit.split("/")[0].upper(), "by_end": {k: v[0] for k, v in by_end.items()}}
    return best


def fetch_eps(client, cik, as_of):
    # type: (net.Client, int, dt.date) -> Result
    """Annual EPS as filed -> Result.ok({"eps_sec": {...}, "eps_sec_cur": "USD", "cik": cik})."""
    for taxonomy, tag in EPS_TAGS:
        resp = client.get(CONCEPT_URL % (cik, taxonomy, tag))
        if resp.kind == net.NOT_FOUND:
            continue
        if not resp.ok:
            return Result.failed(resp)
        try:
            found = parse_concept(json.loads(resp.body.decode("utf-8", "replace")))
        except Exception as exc:  # noqa: BLE001
            return Result.broken("unexpected SEC format: %s" % type(exc).__name__)
        if not found:
            continue
        recent = {d: v for d, v in found["by_end"].items() if (as_of - dates.parse_date(d)).days <= 6 * 366}
        if recent:
            return Result.ok({"eps_sec": recent, "eps_sec_cur": found["cur"], "cik": cik})
    return Result.no_data("no annual EPS in this company's SEC filings")
