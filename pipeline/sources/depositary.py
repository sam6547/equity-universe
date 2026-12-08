"""ADR ratios from J.P. Morgan's DR directory (adr.com), which lists every depositary's programs.

    drUniverse                one call: every DR program with ticker, CUSIP, depositary, the
                              company's global market cap and the DR price
    dr/xid/<cusip>            -> the directory's internal id
    dr/programDetails/<xid>   -> program details, including the ratio ("1 : 4" = one DR for four shares)

These are the JSON endpoints adr.com's own pages read; they answer a plainly identified script.
The ratio tells how many traded units (DRs) one ordinary share is worth, which is what turns
Yahoo's share count into a market cap for an ADR, and per-share figures into per-ADR ones.
Ratios rarely change, so they are kept in site/data/adr_ratios.json and re-checked monthly.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Dict, Optional, Tuple

from .. import compute, config, dates, net

BASE = "https://adr.api.wsod.com/jpmadr-public/v1/"
RECHECK_DAYS = 30
MAX_LOOKUPS_PER_RUN = 400      # 2 requests each (about 7 minutes); the rest are picked up by the next runs

_RATIO = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*$")


def parse_ratio(text):
    # type: (Optional[str]) -> Optional[float]
    """'1 : 4' (one DR for four shares) -> 0.25 DRs per share; '8:1' -> 8.0. None if unreadable."""
    m = _RATIO.match(str(text or ""))
    if not m:
        return None
    dr, shares = float(m.group(1)), float(m.group(2))
    if dr <= 0 or shares <= 0:
        return None
    return dr / shares


def parse_universe(payload):
    # type: (dict) -> Dict[str, dict]
    """drUniverse answer -> {ticker: {"cusip", "depositary", "gmc", "price"}}. Raises ValueError on an unknown layout."""
    items = ((payload or {}).get("data") or {}).get("items")
    if not isinstance(items, list):
        raise ValueError("unexpected directory layout")
    out = {}
    for item in items:
        ticker = str(item.get("ticker") or "").strip().upper()
        if not ticker or not item.get("cusip"):
            continue
        out[ticker] = {"cusip": item["cusip"], "depositary": item.get("depositary"),
                       "gmc": item.get("globalMarketCap") if compute.is_num(item.get("globalMarketCap")) else None,
                       "price": item.get("price") if compute.is_num(item.get("price")) else None}
    return out


def fetch_universe(client):
    # type: (net.Client) -> Tuple[Optional[Dict[str, dict]], str]
    resp = client.get(BASE + "drUniverse?offset=0&limit=5000")
    if not resp.ok:
        return None, resp.describe()
    try:
        return parse_universe(json.loads(resp.body.decode("utf-8", "replace"))), ""
    except Exception as exc:  # noqa: BLE001
        return None, "unexpected directory format: %s" % exc


def fetch_program(client, cusip):
    # type: (net.Client, str) -> Tuple[Optional[dict], str]
    """-> ({"ratio": "1 : 4", "k": 0.25, ...}, "") or (None, error)."""
    resp = client.get(BASE + "dr/xid/" + cusip)
    if not resp.ok:
        return None, resp.describe()
    try:
        xid = (json.loads(resp.body.decode("utf-8", "replace")).get("data") or {}).get("xid")
    except Exception:  # noqa: BLE001
        return None, "unexpected id format"
    if not xid:
        return None, "not in the directory"
    resp = client.get(BASE + "dr/programDetails/%s" % xid)
    if not resp.ok:
        return None, resp.describe()
    try:
        data = json.loads(resp.body.decode("utf-8", "replace")).get("data") or {}
    except Exception:  # noqa: BLE001
        return None, "unexpected program format"
    k = parse_ratio(data.get("ratio"))
    if k is None:
        return None, "no ratio published"
    return {"ratio": data.get("ratio"), "k": k, "cusip": cusip, "depositary": data.get("depositary"),
            "program": data.get("program"), "underlying": data.get("underlying")}, ""


# --------------------------------------------------------------------------
# the stored table
# --------------------------------------------------------------------------
def table_path():
    return config.DATA_DIR / "adr_ratios.json"


def load_table():
    # type: () -> Dict[str, dict]
    try:
        data = json.loads(table_path().read_text(encoding="utf-8"))
        return data.get("ratios", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_table(table):
    path = table_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"source": "J.P. Morgan DR directory (adr.com)", "note": "k = traded units (DRs) per ordinary share",
            "ratios": {s: table[s] for s in sorted(table)}}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, indent=1, sort_keys=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def refresh(client, table, directory, symbols, as_of, log=lambda m: None):
    # type: (net.Client, Dict[str, dict], Dict[str, dict], list, dt.date, object) -> int
    """Look up ratios that are missing or due a re-check, at most MAX_LOOKUPS_PER_RUN. -> lookups made."""
    due = []
    for symbol in symbols:
        entry = directory.get(symbol)
        if not entry:
            continue
        have = table.get(symbol)
        if have is None:
            due.append((0, symbol))
        else:
            age = (as_of - dates.parse_date(have.get("checked") or "2000-01-01")).days
            if age >= RECHECK_DAYS or have.get("cusip") != entry["cusip"]:
                due.append((1, symbol))
    due.sort()
    done = 0
    for _prio, symbol in due[:MAX_LOOKUPS_PER_RUN]:
        if client.out_of_time():
            break
        found, err = fetch_program(client, directory[symbol]["cusip"])
        done += 1
        if found:
            found["checked"] = as_of.isoformat()
            table[symbol] = found
        elif err in ("not in the directory", "no ratio published"):
            table.pop(symbol, None)
        else:
            log("  ADR ratio %s: %s" % (symbol, err))
    if due:
        log("ADR ratios: %d looked up, %d still due, %d on file" % (done, max(0, len(due) - done), len(table)))
    return done
