"""FusionSolar charge-record client: permanent session store, CREG cost, nicknames, exports."""
from __future__ import annotations

import asyncio
import calendar
import csv
import io
import logging
import threading
from datetime import date, datetime, time, timedelta
from functools import partial
from zoneinfo import ZoneInfo

import requests
from fusion_solar_py.client import FusionSolarClient
from fusion_solar_py.exceptions import (
    AuthenticationException,
    CaptchaRequiredException,
)

DOMAIN = "fusionsolar_charging"
PATH = "/rest/neteco/web/homemgr/v2/charger/list-charge-record"
INTERVALS = {"hourly": timedelta(hours=1), "daily": timedelta(days=1)}
_LOGGER = logging.getLogger(__name__)


class LoginError(Exception):
    """Error with a kind (auth, captcha, network, api) and a readable message."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind, self.message = kind, message


def explain(err: Exception) -> LoginError:
    if isinstance(err, LoginError):
        return err
    if isinstance(err, CaptchaRequiredException):
        return LoginError("captcha", "FusionSolar asks for a captcha at login. "
                          "Log in once in a browser on the FusionSolar website, "
                          "then try again later.")
    if isinstance(err, AuthenticationException):
        return LoginError("auth", "FusionSolar rejected the login. Check the "
                          "username, password and subdomain.")
    if isinstance(err, (requests.ConnectionError, requests.Timeout)):
        return LoginError("network", "Could not reach FusionSolar. Try again "
                          "in a minute.")
    return LoginError("api", f"FusionSolar returned an error: {err}")


def login_client(username, password, subdomain):
    return FusionSolarClient(username, password, huawei_subdomain=subdomain)


def _month_end(m: str) -> date:
    y, mo = map(int, m.split("-"))
    return date(y, mo, calendar.monthrange(y, mo)[1])


def _months(s: date, e: date) -> list[str]:
    out, d = [], s.replace(day=1)
    while d <= e:
        out.append(d.strftime("%Y-%m"))
        d = (d + timedelta(days=32)).replace(day=1)
    return out


def _rate(state) -> float | None:
    """Tariff in EUR/kWh from a state object (cents/kWh units are converted)."""
    if state is None or state.state in ("unknown", "unavailable", "", None):
        return None
    try:
        v = float(str(state.state).replace(",", "."))
    except ValueError:
        return None
    unit = str(state.attributes.get("unit_of_measurement") or "").lower()
    if unit.startswith("c") or "cent" in unit:
        v /= 100
    return v


class Api:
    def __init__(self, hass, entry, store):
        d = entry.data
        self.hass, self.entry, self.store = hass, entry, store
        self.username, self.password = d["username"], d["password"]
        self.sub, self.dn_id = d["subdomain"], int(d["dn_id"])
        self.tariff_entity = (entry.options["tariff_entity"]
                              if "tariff_entity" in entry.options
                              else d.get("tariff_entity")) or None
        self.auto = entry.options.get("auto_refresh", "daily")
        self.tz_name = hass.config.time_zone
        self.tz = ZoneInfo(self.tz_name)
        self.client = None
        self.lock = threading.Lock()
        self.alock = asyncio.Lock()
        # months: "YYYY-MM" -> {fetched, complete, sessions[]}  (permanent, merge-only)
        # names: account ID -> nickname; overrides: session ID -> nickname
        # tariffs: "YYYY-MM" -> EUR/kWh snapshot; meta: misc (last_auto)
        self.data = {"months": {}, "names": {}, "overrides": {},
                     "tariffs": {}, "meta": {}}
        self.blocked = None  # (LoginError, until or None)

    async def async_load(self):
        saved = await self.store.async_load()
        if saved:
            for k in self.data:
                self.data[k] = saved.get(k, {})

    # ---- blocking part (executor) ----
    def _epoch(self, day: date, end=False) -> int:
        t = time(23, 59, 59) if end else time(0, 0, 0)
        return int(datetime.combine(day, t, tzinfo=self.tz).timestamp())

    def _pages(self, start: date, end: date):
        offset = int(datetime.now(self.tz).utcoffset().total_seconds() // 60)
        rows, page = [], 1
        while True:
            r = self.client._session.post(
                f"https://{self.sub}.fusionsolar.huawei.com{PATH}",
                json={"startTime": str(self._epoch(start)),
                      "endTime": str(self._epoch(end, True)),
                      "pageNo": page, "pageSize": 1000,
                      "dnId": self.dn_id, "timeZoneId": self.tz_name},
                headers={"X-Timezone-Offset": str(offset)}, timeout=30)
            d = r.json()
            if d.get("code") != 0:
                raise ValueError(d.get("description") or "unknown API error")
            recs = (d.get("data") or {}).get("records") or []
            rows += recs
            if len(recs) < 1000:
                return rows
            page += 1

    def _fetch(self, start: date, end: date):
        with self.lock:
            for attempt in (0, 1):
                try:
                    if self.client is None or attempt:
                        self.client = login_client(
                            self.username, self.password, self.sub)
                    return self._pages(start, end)
                except (AuthenticationException, CaptchaRequiredException):
                    raise
                except Exception:  # noqa: BLE001  (session may have expired)
                    if attempt:
                        raise

    def _session(self, r) -> dict:
        s = datetime.fromtimestamp(int(r["startTime"]), self.tz)
        e = datetime.fromtimestamp(int(r["stopTime"]), self.tz)
        return {"id": r.get("orderNumber") or r.get("serialNumber")
                or str(r["startTime"]),
                "day": s.strftime("%Y-%m-%d"),
                "start": s.strftime("%H:%M"), "end": e.strftime("%H:%M"),
                "endDay": e.strftime("%Y-%m-%d"),
                "user": r.get("accountId") or "unknown",
                "kwh": float(r.get("totalPower") or 0),  # exact, never rounded
                "minutes": r.get("totalTime")}

    # ---- tariff (CREG) ----
    def _read_tariff(self) -> float | None:
        if not self.tariff_entity:
            return None
        return _rate(self.hass.states.get(self.tariff_entity))

    async def _history_tariff(self, month: str) -> float | None:
        """Best effort: tariff of a past month from the recorder history."""
        if not self.tariff_entity or "recorder" not in self.hass.config.components:
            return None
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.history import (
                state_changes_during_period,
            )
            y, mo = map(int, month.split("-"))
            s = datetime(y, mo, 1, tzinfo=self.tz)
            e = datetime(y, mo, 15, 23, 59, tzinfo=self.tz)
            res = await get_instance(self.hass).async_add_executor_job(
                partial(state_changes_during_period, self.hass, s, e,
                        self.tariff_entity, include_start_time_state=True))
            for st in reversed(res.get(self.tariff_entity, [])):
                v = _rate(st)
                if v is not None:
                    return v
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Tariff history lookup failed", exc_info=True)
        return None

    async def _update_tariffs(self, months: list[str]):
        """Running month follows the live entity; past months are frozen."""
        t, cur = self.data["tariffs"], datetime.now(self.tz).strftime("%Y-%m")
        changed = False
        live = self._read_tariff()
        if live is not None and t.get(cur) != live:
            t[cur], changed = live, True
        for m in months:
            if m < cur and m not in t:
                v = await self._history_tariff(m)
                if v is not None:
                    t[m], changed = v, True
        if changed:
            await self.store.async_save(self.data)

    # ---- async part ----
    async def _refresh_months(self, need: list[str], now: datetime):
        if self.blocked and (self.blocked[1] is None or now < self.blocked[1]):
            raise self.blocked[0]
        first = date.fromisoformat(min(need) + "-01")
        last = _month_end(max(need))
        try:
            raw = await self.hass.async_add_executor_job(self._fetch, first, last)
        except Exception as err:  # noqa: BLE001
            le = explain(err)
            if le.kind == "auth":
                self.blocked = (le, None)  # don't hammer a wrong password
                self.entry.async_start_reauth(self.hass)
            elif le.kind == "captcha":
                self.blocked = (le, now + timedelta(minutes=30))
            raise le from err
        self.blocked = None
        by = {m: [] for m in need}
        for r in raw:
            s = self._session(r)
            if s["day"][:7] in by:
                by[s["day"][:7]].append(s)
        today = now.date()
        for m in need:
            # MERGE: stored sessions are never removed, only added or updated.
            merged = {s["id"]: s
                      for s in self.data["months"].get(m, {}).get("sessions", [])}
            for s in by[m]:
                merged[s["id"]] = s
            self.data["months"][m] = {
                "fetched": now.isoformat(), "complete": today > _month_end(m),
                "sessions": sorted(merged.values(),
                                   key=lambda x: (x["day"], x["start"]))}
        await self.store.async_save(self.data)

    async def async_auto_refresh(self):
        """Scheduled refresh of the previous and the running month."""
        async with self.alock:
            now = datetime.now(self.tz)
            prev = now.date().replace(day=1) - timedelta(days=1)
            need = [prev.strftime("%Y-%m"), now.strftime("%Y-%m")]
            await self._update_tariffs(need)
            try:
                await self._refresh_months(need, now)
                _LOGGER.debug("Automatic refresh done")
            except LoginError as le:
                _LOGGER.warning("Automatic refresh failed: %s", le.message)
            self.data["meta"]["last_auto"] = now.isoformat()
            await self.store.async_save(self.data)

    def auto_due(self, every: timedelta) -> bool:
        last = self.data["meta"].get("last_auto")
        if not last:
            return True
        return datetime.now(self.tz) - datetime.fromisoformat(last) >= every

    async def async_sessions(self, start: str, end: str, refresh=False):
        s, e = date.fromisoformat(start), date.fromisoformat(end)
        months = _months(s, e)
        fresh: set[str] = set()
        warning = None
        async with self.alock:
            now = datetime.now(self.tz)
            # Saved data is used until a refresh is forced (or auto refresh runs).
            need = [m for m in months
                    if refresh or m not in self.data["months"]]
            if need:
                try:
                    await self._refresh_months(need, now)
                    fresh = set(need)
                except LoginError as le:
                    if any(m not in self.data["months"] for m in months):
                        raise
                    warning = le.message  # keep and serve everything saved
            await self._update_tariffs(months)
        names, ov = self.data["names"], self.data["overrides"]
        rates = self.data["tariffs"]
        disp: dict[str, str] = {}  # same nickname (any case) -> one spelling

        def label(x) -> str:
            v = (ov.get(x["id"]) or names.get(x["user"]) or x["user"]).strip()
            v = v or x["user"]
            return disp.setdefault(v.casefold(), v)

        out = []
        for m in months:
            c = self.data["months"].get(m) or {}
            rate = rates.get(m)
            for x in c.get("sessions", []):
                if start <= x["day"] <= end:
                    out.append(dict(
                        x, name=label(x), renamed=x["id"] in ov,
                        rate=rate,
                        cost=None if rate is None else x["kwh"] * rate,
                        source="live" if m in fresh else "cache",
                        fetched=c.get("fetched")))
        out.sort(key=lambda x: (x["day"], x["start"]))
        fetched = [self.data["months"][m]["fetched"] for m in months
                   if m in self.data["months"]]
        return {"sessions": out, "names": dict(names),
                "updated": max(fetched) if fetched else None,
                "source": "live" if fresh else "cache",
                "tariffs": {m: rates.get(m) for m in months},
                "tariff_entity": self.tariff_entity,
                "auto": self.auto, "last_auto": self.data["meta"].get("last_auto"),
                "warning": warning}

    # ---- nicknames ----
    def _canon(self, value) -> str:
        """Clean a nickname; reuse an existing spelling so 'jan' == 'Jan'."""
        v = " ".join(str(value or "").split())
        if not v:
            return ""
        for e in [*self.data["names"].values(), *self.data["overrides"].values()]:
            if e.casefold() == v.casefold():
                return e
        return v

    async def async_set_names(self, names: dict) -> dict:
        for k, v in names.items():
            k, v = str(k).strip(), self._canon(v)
            if v:
                self.data["names"][k] = v
            else:
                self.data["names"].pop(k, None)
        await self.store.async_save(self.data)
        return dict(self.data["names"])

    async def async_set_override(self, session_id: str, name: str) -> str:
        name = self._canon(name)
        if name:
            self.data["overrides"][str(session_id)] = name
        else:
            self.data["overrides"].pop(str(session_id), None)
        await self.store.async_save(self.data)
        return name


# ---- exports ----
def filter_rows(rows, users):
    """Keep rows whose (merged) user name is in users; no users = keep all."""
    if not users:
        return rows
    want = {u.casefold() for u in users}
    return [r for r in rows if r["name"].casefold() in want]


def _cost_sum(rows) -> float:
    return sum(r.get("cost") or 0 for r in rows)


def summarize(rows):
    """Per merged user: (name, account IDs, sessions, kWh, cost), biggest first."""
    agg = {}
    for r in rows:
        a = agg.setdefault(r["name"], [set(), 0, 0.0, 0.0])
        a[0].add(r["user"])
        a[1] += 1
        a[2] += r["kwh"]
        a[3] += r.get("cost") or 0
    return sorted(((n, ", ".join(sorted(a[0])), a[1], a[2], a[3])
                   for n, a in agg.items()), key=lambda x: -x[3])


def _n(x, d=None):
    """Exact value with decimal comma (Belgian Excel); no rounding to d digits.

    Only float noise beyond 10 decimals is trimmed (0.1+0.2 -> 0,3)."""
    if x is None:
        return ""
    s = f"{float(x):.10f}".rstrip("0").rstrip(".")
    return (s or "0").replace(".", ",")


HEAD = ["Date", "Start", "End", "End date", "User", "Account ID",
        "Duration (min)", "kWh", "Rate (EUR/kWh)", "Cost (EUR)", "Session ID"]


def make_csv(rows) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(HEAD)
    for r in rows:
        w.writerow([r["day"], r["start"], r["end"], r["endDay"], r["name"],
                    r["user"], r["minutes"], _n(r["kwh"]),
                    _n(r.get("rate")), _n(r.get("cost")), r["id"]])
    w.writerow(["TOTAL", "", "", "", "", "", "",
                _n(sum(r["kwh"] for r in rows)), "",
                _n(_cost_sum(rows)), f"{len(rows)} sessions"])
    w.writerow([])
    w.writerow(["Totals per user"])
    w.writerow(["User", "Account ID(s)", "Sessions", "kWh", "Cost (EUR)"])
    for n, u, c, k, p in summarize(rows):
        w.writerow([n, u, c, _n(k), _n(p)])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def make_xlsx(rows, period: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Sessions"
    ws.append(HEAD)
    for r in rows:
        ws.append([date.fromisoformat(r["day"]), r["start"], r["end"],
                   date.fromisoformat(r["endDay"]), r["name"], r["user"],
                   r["minutes"], r["kwh"], r.get("rate"), r.get("cost"),
                   r["id"]])
    n = len(rows) + 1
    ws.append(["TOTAL", "", "", "", "", "", "",
               f"=SUM(H2:H{n})" if rows else 0, "",
               f"=SUM(J2:J{n})" if rows else 0, f"{len(rows)} sessions"])
    for row in ws.iter_rows(min_row=2, max_row=n):
        row[0].number_format = row[3].number_format = "yyyy-mm-dd"
        row[7].number_format = "0.000#######"
        row[8].number_format = "0.0000######"
        row[9].number_format = "0.00######"
    ws.cell(n + 1, 8).number_format = "0.000#######"
    ws.cell(n + 1, 10).number_format = "0.00######"
    for c in ws[1] + ws[n + 1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for col, wd in zip("ABCDEFGHIJK", (12, 8, 8, 12, 22, 16, 15, 10, 14, 11, 34)):
        ws.column_dimensions[col].width = wd

    s2 = wb.create_sheet("Per user")
    s2.append([f"Period {period}"])
    s2.append(["User", "Account ID(s)", "Sessions", "kWh", "Cost (EUR)"])
    summ = summarize(rows)
    for item in summ:
        s2.append(list(item))
    last = len(summ) + 2
    s2.append(["TOTAL", "", f"=SUM(C3:C{last})" if summ else 0,
               f"=SUM(D3:D{last})" if summ else 0,
               f"=SUM(E3:E{last})" if summ else 0])
    for row in s2.iter_rows(min_row=3, max_row=last + 1, min_col=4, max_col=5):
        row[0].number_format = "0.000#######"
        row[1].number_format = "0.00######"
    for c in s2[2] + s2[last + 1]:
        c.font = Font(bold=True)
    s2["A1"].font = Font(bold=True)
    for col, wd in zip("ABCDE", (24, 22, 10, 10, 12)):
        s2.column_dimensions[col].width = wd
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
