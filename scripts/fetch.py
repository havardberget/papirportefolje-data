#!/usr/bin/env python3
"""Henter sluttkurser og utbytte for papirporteføljen fra EODHD.

Modi:
  prices     sluttkurs for siste fullførte børsdag (MÅLDAGEN): aksjene i
             config/daily.txt + OBX + fond + oljepris; er måldagen en fredag,
             alle aksjene i config/universe.csv. Hull fylles i samme kall.
  dividends  utbytte for aksjene i config/daily.txt (søndag) + eventuelle kurshull
  all        prices + dividends (manuell kjøring)
  (prices-daily og prices-full godtas fortsatt og betyr prices)

Hver ticker koster ett kall per kjøring, og bare hvis den mangler kurs for
måldagen. Kjøringen holder seg innenfor dagens gratiskvote (20 kall per
UTC-døgn). Bonuskall brukes bare til fredagskursene ukesrapporten trenger,
og aldri slik at bonusen går under BONUS_FLOOR. Det som ikke rekkes, hentes
ved neste kjøring.

Bare standardbiblioteket brukes. API-nøkkelen leses fra miljøvariabelen
EODHD_API_TOKEN og skrives aldri ut.
"""
import csv
import datetime as dt
import json
import os
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

BASE = "https://eodhd.com/api"
START = "2026-10-30"
DIV_FROM = "2026-10-01"      # utbytte med ex-dato fra og med denne lagres
DIV_HISTORY = "2024-01-01"   # lengre historikk brukes bare til å flagge avvikende beløp
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = os.environ.get("EODHD_API_TOKEN", "")
MODES = {"prices", "dividends", "all", "prices-daily", "prices-full"}
OSLO = ZoneInfo("Europe/Oslo")
READY_HOUR = 18              # sluttkurs regnes som tilgjengelig fra kl. 18 norsk tid
BONUS_FLOOR = 40             # bonuskall under dette brukes aldri
ALWAYS = ["OBX", "DNBGI", "BRENT"]   # hentes alltid (indeks, fond, oljepris)
# Børsfri hverdager på Oslo Børs i perioden
HOLIDAYS = {"2026-12-24", "2026-12-25", "2026-12-31", "2027-01-01",
            "2027-03-25", "2027-03-26", "2027-03-29"}

calls = 0
skipped = 0
errors = []
notes = []
budget = {"free": 0, "extra": 0}


class LimitReached(Exception):
    pass


def path(*parts):
    return os.path.join(ROOT, *parts)


def spend(use_bonus):
    """Trekker ett kall fra budsjettet. False hvis kallet ikke skal gjøres."""
    if budget["free"] > 0:
        budget["free"] -= 1
        return True
    if use_bonus and budget["extra"] > BONUS_FLOOR:
        budget["extra"] -= 1
        return True
    return False


def get(endpoint, use_bonus=False, free_call=False, **params):
    """Ett API-kall. Returnerer JSON eller None. Kaster LimitReached ved kvote brukt opp."""
    global calls, skipped
    if not free_call and not spend(use_bonus):
        skipped += 1
        return None
    params.update(api_token=TOKEN, fmt="json")
    url = f"{BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    if not free_call:
        calls += 1
    req = urllib.request.Request(url, headers={"User-Agent": "papirportefolje-data/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:160].replace(TOKEN, "***")
        errors.append(f"{endpoint}: HTTP {e.code} {body}")
        if e.code in (402, 429):
            raise LimitReached()
        return None
    except Exception as e:  # nettverksfeil o.l. – ikke skriv ut URL (inneholder nøkkel)
        errors.append(f"{endpoint}: {type(e).__name__}")
        return None
    try:
        return json.loads(text)
    except ValueError:
        errors.append(f"{endpoint}: ikke JSON: {text[:160]}")
        return None


def read_csv(name):
    with open(path("data", name), newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(name, fields, rows):
    with open(path("data", name), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def load_universe():
    with open(path("config", "universe.csv"), newline="", encoding="utf-8") as f:
        return {r["ticker"]: r["symbol"].split("|") for r in csv.DictReader(f)}


def load_daily():
    with open(path("config", "daily.txt"), encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip() and not l.startswith("#")]


def oslo_now():
    return dt.datetime.now(OSLO)


def is_trading_day(d):
    return d.weekday() < 5 and d.isoformat() not in HOLIDAYS


def prev_trading_day(d):
    d -= dt.timedelta(days=1)
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def target_day():
    """Siste børsdag med ferdig sluttkurs: i dag etter kl. 18, ellers forrige børsdag."""
    now = oslo_now()
    d = now.date()
    if is_trading_day(d) and now.hour >= READY_HOUR:
        return d
    return prev_trading_day(d)


def last_friday_trading(d):
    """Siste børsdag i uken (normalt fredag) som er passert per d; ellers forrige ukes."""
    friday = d + dt.timedelta(days=4 - d.weekday())
    while True:
        end = friday
        while not is_trading_day(end):
            end -= dt.timedelta(days=1)
        if end <= d:
            return end
        friday -= dt.timedelta(days=7)


def num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


# ---------------------------------------------------------------- kurser
def update_prices(daily, universe):
    rows = read_csv("prices.csv")
    have = {(r["date"], r["ticker"]) for r in rows}
    last = {}
    for r in rows:
        if r["date"] > last.get(r["ticker"], ""):
            last[r["ticker"]] = r["date"]
    target = target_day()
    target_s = target.isoformat()
    week_end = last_friday_trading(target)
    week_end_s = week_end.isoformat()
    added = []

    def add(date, ticker, close):
        day = dt.date.fromisoformat(date)
        if (date, ticker) in have or date < START or date > target_s or not is_trading_day(day):
            return
        have.add((date, ticker))
        new = {"date": date, "ticker": ticker, "close": f"{close:g}", "source": "eod"}
        rows.append(new)
        added.append(new)

    core = [t for t in daily + ALWAYS if t in universe]
    others = [t for t in universe if t not in core]
    # (ticker, dag den skal ha kurs for, kan bruke bonus)
    jobs = []
    friday_target = target == week_end
    for t in core:
        want = target
        if universe[t][0].endswith(".EUFUND"):
            want = prev_trading_day(target)   # fondskursen (NAV) kommer dagen etter
        jobs.append((t, want, friday_target))
    for t in others:
        # Aksjer ingen eier: bare ukens siste børsdag (det ukesrapporten handler på)
        jobs.append((t, week_end, True))

    for t, want, bonus in jobs:
        want_s = want.isoformat()
        lt = last.get(t, "")
        if lt >= want_s:
            continue
        frm = START if not lt else (dt.date.fromisoformat(lt) + dt.timedelta(days=1)).isoformat()
        for sym in universe[t]:
            data = get(f"eod/{sym}", use_bonus=bonus, **{"from": frm, "to": want_s})
            if isinstance(data, list) and data:
                for d in data:
                    c = num(d.get("close"))
                    if c:
                        add(d["date"][:10], t, c)
                if len(universe[t]) > 1:
                    notes.append(f"{t} hentet som {sym}")
                break

    missing = [t for t, want, _ in jobs if (want.isoformat(), t) not in have and last.get(t, "") < want.isoformat()]
    if missing:
        notes.append(f"Mangler fortsatt kurs for {', '.join(missing)} (hentes neste kjøring)")
    rows.sort(key=lambda r: (r["date"], r["ticker"]))
    write_csv("prices.csv", ["date", "ticker", "close", "source"], rows)
    return added, target_s


# ---------------------------------------------------------------- utbytte
def fx_rate(pair, date, cache):
    key = (pair, date)
    if key in cache:
        return cache[key]
    d = dt.date.fromisoformat(date)
    data = get(f"eod/{pair}.FOREX", **{"from": (d - dt.timedelta(days=7)).isoformat(), "to": date})
    rate = None
    if isinstance(data, list) and data:
        rate = num(data[-1].get("close"))
    cache[key] = rate
    return rate


def update_dividends(tickers, universe):
    old = read_csv("dividends.csv")
    done = set()
    cache = {}
    new_rows = []
    for t in tickers:
        sym = universe[t][0]
        data = get(f"div/{sym}", **{"from": DIV_HISTORY})
        if not isinstance(data, list):
            continue  # gamle rader for denne tickeren beholdes
        done.add(t)
        rows_t = []
        for d in data:
            v = num(d.get("value"))
            if not v:
                continue
            cur = (d.get("currency") or "NOK").upper()
            ex = (d.get("date") or "")[:10]
            if cur == "NOK":
                fx = 1.0
            elif ex >= DIV_FROM:
                fx = fx_rate(f"{cur}NOK", min(ex, oslo_now().date().isoformat()), cache)
            else:
                fx = None  # eldre utbytte i annen valuta trengs ikke omregnet
            rows_t.append({
                "ticker": t, "ex_date": ex, "pay_date": (d.get("paymentDate") or "")[:10],
                "declared": (d.get("declarationDate") or "")[:10], "value": f"{v:g}",
                "currency": cur, "fx": "" if fx is None else f"{fx:g}",
                "value_nok": "" if fx is None else f"{round(v * fx, 4):g}", "flag": "",
            })
        # Flagg beløp som avviker kraftig fra tidligere utbytte i samme valuta (f.eks. feil valuta)
        for r in rows_t:
            same = [float(x["value"]) for x in rows_t if x["currency"] == r["currency"]]
            med = statistics.median(same) if len(same) >= 3 else None
            v = float(r["value"])
            if not r["value_nok"]:
                r["flag"] = "mangler valutakurs"
            elif med and (v < med / 4 or v > med * 4):
                r["flag"] = "sjekk beløp/valuta"
        new_rows += [r for r in rows_t if r["ex_date"] >= DIV_FROM]
    keep = [r for r in old if r["ticker"] not in done]
    rows = sorted(keep + new_rows, key=lambda r: (r["ex_date"], r["ticker"]))
    write_csv("dividends.csv", ["ticker", "ex_date", "pay_date", "declared", "value",
                                "currency", "fx", "value_nok", "flag"], rows)
    return new_rows


# ---------------------------------------------------------------- kvote
def account_usage():
    """Leser kontoens kallteller. Bare tall lagres – aldri navn eller e-post."""
    data = get("user", free_call=True)
    if not isinstance(data, dict):
        return None
    return {k: data.get(k) for k in ("apiRequests", "apiRequestsDate", "dailyRateLimit", "extraLimit")}


def counted(before, after):
    """Kall trukket denne kjøringen: økning i dagstelleren + nedgang i bonusen (extraLimit)."""
    try:
        return (int(after["apiRequests"]) - int(before["apiRequests"])) + \
               (int(before.get("extraLimit") or 0) - int(after.get("extraLimit") or 0))
    except (TypeError, ValueError, KeyError):
        return ""


def log_usage(mode, before, after, own_calls):
    fields = ["run_at_utc", "mode", "script_requests", "api_before", "api_after",
              "counted_this_run", "daily_limit", "extra_limit"]
    file = path("data", "usage.csv")
    rows = []
    if os.path.exists(file):
        with open(file, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    b = (before or {}).get("apiRequests")
    a = (after or {}).get("apiRequests")
    same_day = before and after and before.get("apiRequestsDate") == after.get("apiRequestsDate")
    rows.append({
        "run_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": mode, "script_requests": own_calls,
        "api_before": "" if b is None else b, "api_after": "" if a is None else a,
        "counted_this_run": counted(before, after) if same_day else "",
        "daily_limit": (after or before or {}).get("dailyRateLimit", ""),
        "extra_limit": (after or before or {}).get("extraLimit", ""),
    })
    with open(file, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- main
def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "prices"
    if mode not in MODES:
        sys.exit(f"Ukjent modus: {mode}")
    if mode in ("prices-daily", "prices-full"):
        mode = "prices"
    if not TOKEN:
        sys.exit("EODHD_API_TOKEN mangler (legg den inn som repository secret).")
    universe = load_universe()
    daily = [t for t in load_daily() if t in universe and t not in ALWAYS]
    result = {}
    before = account_usage()
    if before:
        utc_today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        limit = int(before.get("dailyRateLimit") or 20)
        used = int(before.get("apiRequests") or 0) if before.get("apiRequestsDate") == utc_today else 0
        budget["free"] = max(0, limit - used)
        budget["extra"] = int(before.get("extraLimit") or 0)
    else:
        budget["free"], budget["extra"] = 10, 0
        notes.append("Fikk ikke lest kvoten; bruker høyst 10 kall.")
    result["budget_start"] = dict(budget)
    try:
        added, target = update_prices(daily, universe)
        result["target_date"] = target
        result["prices_added"] = len(added)
        if mode in ("dividends", "all"):
            result["dividend_rows"] = len(update_dividends(daily, universe))
    except LimitReached:
        errors.append("API-kvoten for i dag er brukt opp; resten hentes neste kjøring.")
    if skipped:
        notes.append(f"{skipped} kall utsatt for å holde kvoten")
    after = account_usage()
    log_usage(mode, before, after, calls)
    result["account"] = after
    status = {
        "run_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": mode, "api_calls": calls, **result, "notes": notes, "errors": errors,
    }
    with open(path("data", "status.json"), "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps(status, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
