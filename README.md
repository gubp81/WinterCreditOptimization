# HydroQC Winter Credit automation

Turns Hydro-Québec **Winter Credit** peak events into actions on a **Google Nest** thermostat and a **Tesla**, using a single Python function on the Google Cloud free tier. The default strategy aims to maximize the credit:

1. **As soon as an event is announced** (usually the day before), the thermostat drops to `MIN_TEMP_C`.
2. **From the start of the anchor window until the event**, it heats to `MAX_TEMP_C`. Energy used in the anchor window above your usual level raises your reference, and with it your credit.
3. **During the event**, it holds `MIN_TEMP_C`. Tesla charging is paused.
4. **After the event**, it restores your setpoint and resumes charging. It only resumes charging it stopped itself.

Every value is a parameter. You can change any strategy parameter at runtime without redeploying, and the function only ever acts on announced events.

> Independent project. Not affiliated with Hydro-Québec, Google or Tesla. Use at your own risk.

A showcase of the same design on SAP Integration Suite, with generated iFlows, lives in [WinterCreditSAP](https://github.com/gubp81/WinterCreditSAP).

## How it works

```mermaid
flowchart LR
  S[Cloud Scheduler<br/>every 5 min, Nov-Mar] -->|OIDC| F[Cloud Run function<br/>reconcile]
  F -->|GET events<br/>public API| HQ[Hydro-Québec open data<br/>evenements-pointe]
  F -->|setpoint / Eco| N[Google Nest<br/>SDM API]
  F -->|signed charge_stop / charge_start| T[Tesla Fleet API]
  F <-->|state, runtime settings,<br/>rotating Tesla token| DB[(Firestore)]
  SM[(Secret Manager)] -->|secrets as env vars| F
  F -.->|plan and alerts| P[ntfy]
```

Each run works out the phase the house should be in, compares it with what it applied last, and sends a command only when that changes. A missed run catches up on the next one. The setpoint you had before is saved when the first phase starts and restored at the end.

| Phase | Morning event (06:00–10:00) | Evening event (16:00–20:00) | Thermostat |
|---|---|---|---|
| Notice | from the announcement to 01:00 | from the announcement to 12:00 | `MIN_TEMP_C` |
| Anchor window (part of the pre-heat) | 01:00–04:00 | 12:00–14:00 | `MAX_TEMP_C` |
| Pre-heat | 01:00–06:00 | 12:00–16:00 | `MAX_TEMP_C` |
| Event | 06:00–10:00 | 16:00–20:00 | `MIN_TEMP_C` |
| Back to normal | 10:00 | 20:00 | saved setpoint (or `RESTORE_C`) |

The notice setback pauses during 06:00–10:00 and 16:00–20:00 on days without an event (`NOTICE_SKIP_PEAK_HOURS`). Those hours feed the reference of future events, so cutting them would shrink your future credits.

### Why this earns more (2026 rates, Rate D, chapter 2, section 8)

- **The credit:** **58.490¢ per kWh** you cut during the event.
- **Your reference:** for each event hour, your consumption on the 5 previous non-event days of the same type, with the highest and lowest values dropped and the rest averaged.
- **The temperature adjustment:** your consumption in the **anchor window** on the event day minus your usual consumption in that window. This is added to the reference. The window starts 5 h before a morning event and lasts 3 h, or starts 4 h before an evening event and lasts 2 h.
- **Heating to `MAX_TEMP_C` across the anchor window** therefore raises the reference. Each extra kWh there costs about 11¢ at Rate D and is credited at 58.49¢. The rate text also prorates the adjustment by the event's hours without stating the factor.
- **Dropping to `MIN_TEMP_C` from the announcement** cools the house before the anchor window, so the anchor heating runs longer. It also stores heat right before the event, which then runs at the minimum.
- **The cap:** when more than 40 kWh is cut, Hydro-Québec caps the adjustment at 2 × your usual anchor consumption.
- **How much you gain depends on your heating capacity.** A heater already at full power can't use more energy in the window.
- **`TESLA_ANCHOR_CHARGE=true`** (opt-in) also starts charging the car in the anchor window if it's plugged in, which adds a lot of energy there. The same cap applies.
- **Enrolment:** only Rate D contracts that already had the option on March 31, 2026 keep it. Rate Flex D uses the same windows; set `HQ_OFFER` to its code.

These are the published 2026 rules, and Hydro-Québec can revise them each April. The anchor windows and peak hours are parameters, so a rule change is a configuration change.

## Repository layout

| Path | What |
|---|---|
| `main.py` | Cloud Run function entry point (`reconcile`, `?task=status`, `?task=keepalive`) |
| `hydroqc/planner.py` | Pure timing logic: phases, anchor windows, peak hours (unit-tested) |
| `hydroqc/reconciler.py` | Desired-state transitions for Nest and Tesla |
| `hydroqc/hq.py`, `nest.py`, `tesla.py` | API clients (Tesla commands signed with [`tesla-fleet-api`](https://pypi.org/project/tesla-fleet-api/)) |
| `hydroqc/config.py` | Every parameter, validation, and runtime overrides |
| `deploy/` | `deploy.sh`, `add-secret.sh`, `config.env.example` |
| `tools/settings.py` | Show or change runtime parameters |
| `tools/oauth_bootstrap.py` | One-time OAuth helpers (Google, Tesla login, Tesla partner registration) |
| `postman/` | Parameterized Postman collection and an empty environment template |
| `tests/` | Unit tests (standard library only) |

## Parameters

Nothing private is stored in this repository. Deploy-time settings live in `deploy/config.env`, which is git-ignored and created from [`deploy/config.env.example`](deploy/config.env.example). Secrets live in **Secret Manager**.

### Strategy (runtime-adjustable)

| Setting | Default | What |
|---|---|---|
| `MIN_TEMP_C` | `17` | Setpoint after the announcement and during the event |
| `MAX_TEMP_C` | `23` | Pre-heat setpoint |
| `PREHEAT_START` | `anchor` | `anchor` = from the anchor window start; or a number of minutes before the event |
| `PREHEAT_DELTA_C` | `0` | `0` = heat to `MAX_TEMP_C`. Above 0 = saved setpoint + delta, capped at `MAX_TEMP_C` |
| `NOTICE_SETBACK` | `true` | Drop to `MIN_TEMP_C` as soon as the event is announced |
| `NOTICE_SETBACK_MAX_HOURS` | `0` | `0` = from the announcement; N = at most N hours before the pre-heat |
| `NOTICE_SKIP_PEAK_HOURS` | `true` | Normal heating during peak hours of days without an event |
| `SETBACK_MODE` | `setpoint` | `setpoint` uses `MIN_TEMP_C`; `eco` uses the Eco temperature set in the Nest app |
| `ENFORCE_PHASES` | `preheat,event` | Phases where drift is corrected, for example when the Nest schedule changes the setpoint. In the other phases a manual change is kept until the next phase. `all` or `none` also work |
| `RESTORE_C` | (empty) | Fixed temperature after the event; empty = the setpoint saved before |
| `TESLA_HOLD_DURING_EVENT` | `true` | Stop charging during the event |
| `TESLA_ANCHOR_CHARGE` | `false` | Start charging in the anchor window if plugged in |
| `DRY_RUN` | `true` | Log intended commands only. Set `false` to go live |
| `AUTOMATION_ENABLED`, `PAUSE_UNTIL` | `true`, (empty) | Kill switch; do nothing until a local date and time |
| `NOTIFY_ON_NEW_EVENT` | `true` | Push the plan when an event is announced |
| `HQ_OFFER`, `HQ_REFRESH_MINUTES`, `TIMEZONE` | `CPC-D`, `15`, `America/Toronto` | Event feed and local time |
| `PEAK_HOURS`, `ANCHOR_*` | 2026 values | Tariff rules: `06-10,16-20`; morning anchor 5 h before, 3 h long; evening 4 h before, 2 h long |
| `NEST_ENABLED`, `TESLA_MODE` | `true`, `disabled` | Turn each device on or off |

### Secrets and identifiers (deploy-time)

| Secret (Secret Manager) | Needed when | What |
|---|---|---|
| `GOOGLE_CLIENT_SECRET` | Nest enabled | OAuth client secret from your Google Cloud project |
| `GOOGLE_REFRESH_TOKEN` | Nest enabled | From `tools/oauth_bootstrap.py google` |
| `TESLA_PRIVATE_KEY` | `TESLA_MODE=fleet` | EC prime256v1 private key (PEM) registered with Tesla |
| `TESLA_REFRESH_TOKEN` | Tesla enabled | Seed only. Tesla rotates it on every refresh; the live copy is kept in Firestore |
| `TESLA_PROXY_TOKEN` | Optional | Static token for a signing relay |
| `NOTIFY_URL`, `NOTIFY_TOKEN` | Optional | ntfy topic URL and token. The topic name acts like a password |

Identifiers in `config.env`: `NEST_PROJECT_ID`, `NEST_DEVICE_ID` (optional), `GOOGLE_CLIENT_ID`, `TESLA_VIN`, `TESLA_CLIENT_ID`, `TESLA_PROXY_URL`. Public API base URLs have defaults and can be overridden (see the end of `config.env.example`).

### Changing parameters at runtime

The function reads the Firestore document `hydroqc/settings` on every run. Any strategy parameter set there overrides `config.env` from the next run, with no redeploy:

```bash
python3 tools/settings.py set MIN_TEMP_C 16
```
```bash
python3 tools/settings.py set PAUSE_UNTIL 2026-12-15T22:00
```
```bash
python3 tools/settings.py show
```

You can also edit the document in the Firestore console, which works from a phone. Invalid values are ignored as a whole: the deployed settings stay in force, and you get a notification. Identifiers, secrets and endpoints can't change at runtime.

To see the effective settings and the plan for each announced event:

```bash
curl -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$(gcloud functions describe hydroqc-reconciler --gen2 --region=$REGION --format='value(serviceConfig.uri)')?task=status"
```

## Setup

Run these in [Cloud Shell](https://shell.cloud.google.com), which already has `gcloud`, `python3` and `openssl`.

### 1. Google Cloud project

1. Create or choose a project with billing enabled. The free tier needs a billing account. Add a **budget alert** (e.g. $1).
2. Copy the configuration: `cp deploy/config.env.example deploy/config.env`, then fill it in as you go through the steps below.
3. Load it into your shell so the helper tools pick up your IDs:
   ```bash
   set -a; source deploy/config.env; set +a
   ```

### 2. Google Nest

1. Register for [Device Access](https://developers.google.com/nest/device-access) (one-time fee) and create a project. Its ID is `NEST_PROJECT_ID`.
2. In Google Cloud, create an OAuth client (Web application) and add an authorized redirect URI, for example `https://www.google.com`. Put its ID in `GOOGLE_CLIENT_ID`.
3. **Set the OAuth consent screen to _In production_.** While it is in "Testing", refresh tokens expire after 7 days.
4. Store the secrets:
   ```bash
   ./deploy/add-secret.sh GOOGLE_CLIENT_SECRET
   ```
   ```bash
   python3 tools/oauth_bootstrap.py google | ./deploy/add-secret.sh GOOGLE_REFRESH_TOKEN
   ```
   The tool reads `GOOGLE_CLIENT_ID` and `NEST_PROJECT_ID` from your shell. It asks for the client secret at a hidden prompt and prints a link to open in your browser.

### 3. Tesla (optional)

Most Teslas only accept **signed** commands. With `TESLA_MODE=fleet`, the function signs them itself.

1. Create an app on [developer.tesla.com](https://developer.tesla.com). Note its client ID, set an allowed origin (your domain) and a redirect URI (for example `https://<your-domain>/callback`; the page doesn't need to exist).
2. Generate a key pair:
   ```bash
   openssl ecparam -name prime256v1 -genkey -noout -out tesla-private-key.pem
   ```
   ```bash
   openssl ec -in tesla-private-key.pem -pubout -out com.tesla.3p.public-key.pem
   ```
3. Publish the **public** key at `https://<your-domain>/.well-known/appspecific/com.tesla.3p.public-key.pem`. A GitHub Pages user site (`<user>.github.io` with an empty `.nojekyll` file) works.
4. Register the domain, store the private key, and authorize:
   ```bash
   python3 tools/oauth_bootstrap.py tesla-register --domain <your-domain>
   ```
   ```bash
   ./deploy/add-secret.sh TESLA_PRIVATE_KEY tesla-private-key.pem
   ```
   ```bash
   python3 tools/oauth_bootstrap.py tesla-login --redirect-uri "https://<your-domain>/callback" | ./deploy/add-secret.sh TESLA_REFRESH_TOKEN
   ```
   Set `TESLA_CLIENT_ID` in `config.env` and reload it first. The tools ask for the Tesla client secret at a hidden prompt.
5. Pair the virtual key: on your phone, near the car, open `https://tesla.com/_ak/<your-domain>`.
6. Keep a backup of `tesla-private-key.pem` in a password manager, then remove it from Cloud Shell.
7. Set `TESLA_MODE=fleet`, `TESLA_VIN` and `TESLA_CLIENT_ID` in `config.env`.

Fleet API usage is billed by Tesla. A few commands and status checks per event stay within the monthly discount Tesla gives individual developers.

### 4. Deploy

```bash
./deploy/deploy.sh
```

The script enables the APIs and creates the Firestore `(default)` database and two service accounts (runtime and scheduler). It mounts every secret that has a version, deploys a private (`--no-allow-unauthenticated`) function, and creates the two scheduler jobs. Re-run it when you change identifiers or add a secret version. Strategy parameters can change at runtime instead.

## Testing

```bash
python3 -m unittest discover -s tests -t . -v
```

- **Unit tests** need only the standard library. They cover the full maximize sequence (announcement, pause during reference-day peak hours, pre-heat over the anchor window, event, restore), the anchor windows, daylight-saving time, enforced versus kept changes, retries, pause and dry run. They also cover Tesla hold, resume and anchor charging, runtime overrides, and Tesla token rotation.
- **Dry run:** deploy with `DRY_RUN=true` (the default), run the job (`gcloud scheduler jobs run hydroqc-reconcile --location=$REGION`) and read the logs. Every intended command shows up as `DRY-RUN …`, and the announcement notification shows the plan.
- **Before December:** Hydro-Québec sometimes publishes test offers in the same feed. Point `HQ_OFFER` at one at runtime to watch a full cycle, then set it back to `CPC-D`.
- **Postman:** import `postman/HydroQC-WinterCredit.postman_collection.json` and the example environment, then fill the environment in Postman only.

## Operations

| Task | Command |
|---|---|
| Status and plan | `?task=status` (see "Changing parameters at runtime") |
| Pause until a time | `python3 tools/settings.py set PAUSE_UNTIL 2026-12-15T22:00` |
| Logs | `gcloud functions logs read hydroqc-reconciler --gen2 --region=$REGION --limit=20` |
| Stop the scheduler | `gcloud scheduler jobs pause hydroqc-reconcile --location=$REGION` |
| Rotate a secret | `./deploy/add-secret.sh NAME`, then `./deploy/deploy.sh` |

The monthly keep-alive job uses both refresh tokens all year. Google tokens expire after 6 months unused, and Tesla's after 3 months.

## Costs

Designed to stay within the free tiers: 3 Cloud Scheduler jobs per billing account, Cloud Run functions' monthly free requests and compute, and Firestore's free quota on the `(default)` database. The function runs every 5 minutes from November to March. November is included so that an event announced on November 30 is caught. Secret Manager charges a few cents beyond 6 active secret versions; destroy old versions you no longer need. Check current prices on the Google Cloud pricing pages, and keep the budget alert.

The strategy itself uses more energy before events (pre-heat) and less during them. The net effect on your bill depends on your house. Watch the credits on your first bills and adjust `MIN_TEMP_C`, `MAX_TEMP_C` and `NOTICE_SETBACK_MAX_HOURS`.

## Security

- No secrets, private IDs or private URIs are in the code. `.gitignore` blocks `config.env`, `*.pem`, Postman environments and exported collections, and CI runs [gitleaks](https://github.com/gitleaks/gitleaks) on every push.
- Only the scheduler's service account can invoke the function.
- The function's service account can read the secrets and Firestore, nothing else.
- Firestore holds the rotating Tesla tokens and the runtime settings. Restrict who has access to the project.
- If a secret ever leaks, revoke or rotate it at the provider (Google Cloud credentials, Tesla developer portal), then add the new value.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Google `invalid_grant` after about a week | The OAuth consent screen is still in "Testing". Publish it, then redo the Google bootstrap |
| Setpoint keeps changing back during the notice phase | That phase isn't in `ENFORCE_PHASES`, so a change made by the Nest schedule or a person is kept. Add `notice`, or use `SETBACK_MODE=eco`, which the Nest schedule can't override |
| `runtime settings ignored` notification | A value in `hydroqc/settings` is invalid. `tools/settings.py show`, then fix or `unset` it |
| Tesla `vehicle command protocol required` | You're sending unsigned commands. Use `TESLA_MODE=fleet` (or a signing proxy) |
| Tesla `key not paired` / unknown key | Open `https://tesla.com/_ak/<your-domain>` on your phone near the car |
| Tesla refresh fails after a long pause | The 3-month chain expired. Run `tesla-login` again and add the new `TESLA_REFRESH_TOKEN` |
| First deploy fails with a Cloud Build permission error | New projects can require granting `roles/cloudbuild.builds.builder` to the default compute service account |
| `found N thermostats` | Set `NEST_DEVICE_ID` (use the Postman "List devices" request) |

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
