# FusionSolar Charging Sessions (Home Assistant / HACS)

Sidebar dashboard for your Huawei FusionSolar EV charger, with the cost per session.

- Pick a period first, then see kWh and cost per user, a per-day chart (all users or one user)
  and the session list (day, start, end, user, kWh, rate, cost).
- **Cost (CREG)**: select the entity that holds your monthly CREG price per kWh. Each session is
  priced with the rate of its own month. The running month follows the entity; a finished month
  keeps the rate it had (saved permanently). Past months without a saved rate are looked up once
  in the recorder history (mid-month value). Units in cents (`c€/kWh`, `ct/kWh`) are converted to EUR.
- **Permanent session store**: every session fetched from FusionSolar is saved in Home Assistant
  storage and is **never removed**. A refresh only adds new sessions or updates existing ones
  (matched on session ID), so sessions that FusionSolar drops later, or that are outside a
  refresh, stay. If FusionSolar is unreachable, everything saved is shown with a warning.
- **Saved data first**: the dashboard uses the saved data until you press **Force refresh**.
  Months that were never fetched are fetched once.
- **Automatic refresh**: every hour or every day (Configure > Automatic refresh, default daily, or
  off). It refreshes the previous and the running month, and catches up shortly after a restart.
- **Nicknames and merging**: give an account ID a nickname (Names card), or rename a single
  session with ✎ in the table (clear the field to undo). Everything with the same nickname
  (case-insensitive) is combined into one user in the tiles, chart, table and exports.
  Administrators only.
- **Filtered exports**: tick the users to include, then export CSV or Excel (sessions with kWh and totals;
  per-user totals). Exports contain no prices. Account IDs stay in their own column.
- **Login problems**: clear messages (wrong password, captcha, network). A wrong password
  starts Home Assistant's re-authentication prompt and stops further login attempts
  until you enter the new password, so the account isn't locked.

## Install
1. Put this repository on GitHub (replace `YOUR_USER` in `manifest.json`).
2. HACS > Integrations > ⋮ > Custom repositories > add the repo URL, category **Integration**.
3. Download it in HACS and restart Home Assistant.
4. Settings > Devices & services > Add integration > **FusionSolar Charging Sessions**:
   owner username/password, portal subdomain (e.g. `uni004eu5`), charger ID (`dnId`) and
   optionally the CREG tariff entity.
5. Change the tariff entity or the automatic refresh later with **Configure** on the integration.
6. Open **EV charging** in the sidebar.

## Notes
- Uses the unofficial portal API (via `fusion_solar_py`); Huawei may change it.
- Credentials are stored in Home Assistant's config entry storage.
- CSV uses `;` separators and decimal commas (Belgian Excel).
- Upgrading from 0.3.x: restart Home Assistant. Existing saved sessions are kept; the HomeWizard
  column is gone (the HomeWizard integration is no longer used).
