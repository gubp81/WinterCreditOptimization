# HydroQC Winter Credit automation

Turns Hydro-Québec **Winter Credit** peak events into actions on a **Google Nest** thermostat and a **Tesla**, using a single Python function on the Google Cloud free tier. The default strategy aims to maximize the credit:

1. **As soon as an event is announced** (before 15:00 the day before), the thermostat drops to `MIN_TEMP_C`.
2. **From the start of the anchor window until the event**, it heats to `MAX_TEMP_C`. Energy used in the anchor window above your usual level raises your reference, and with it your credit.
3. **During the event**, it holds `MIN_TEMP_C`. Tesla charging is paused.
4. **After the event**, it restores your setpoint and resumes charging. It only resumes charging it stopped itself.

Every value is a parameter. You can change any strategy parameter at runtime without redeploying, and the function only ever acts on announced events.

> Independent project. Not affiliated with Hydro-Québec, Google or Tesla. Use at your own risk. The open-data feed is raw data (CC BY-NC 4.0); Hydro-Québec's email or push notice prevails, so keep it on.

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

The notice setback pauses during 06:00–10:00 and 16:00–20:00 on days without an event (`NOTICE_SKIP_PEAK_HOURS`). Those hours feed the reference of future events, so cutting them would shrink your future credits. December 24, 25, 26 and 31, January 1 and 2, Good Friday and Easter Monday have no peak hours and no events.

### Why this earns more (2026 rates, Rate D, chapter 2, section 8)

- **The credit:** **58.490¢ per kWh** you cut during the event.
- **Your reference:** for each event hour, your consumption on the 5 previous non-event days of the same type, with the highest and lowest values dropped and the rest averaged.
- **The temperature adjustment:** your consumption in the **anchor window** on the event day minus your usual consumption in that window. This is added to the reference. The window starts 5 h before a morning event and lasts 3 h, or starts 4 h before an evening event and lasts 2 h.
- **Heating to `MAX_TEMP_C` across the anchor window** therefore raises the reference. Each extra kWh there costs about 11¢ at Rate D and is credited at 58.49¢. The rate text also prorates the adjustment by the event's hours without stating the factor.
- **Dropping to `MIN_TEMP_C` from the announcement** cools the house before the anchor window, so the anchor heating runs longer. It also stores heat right before the event, which then runs at the minimum.
- **The cap:** when more than 40 kWh is cut, Hydro-Québec caps the adjustment at 2 × your usual anchor consumption.
- **How much you gain depends on your heating capacity.** A heater already at full power can't use more energy in the window.
- **`TESLA_ANCHOR_CHARGE=true`** (opt-in) also starts charging the car in the anchor window if it's plugged in, which adds a lot of energy there. The same cap applies.
- **Enrolment:** only Rate D contracts that already had the option on March 31, 2026 keep it. Rate Flex D, open to new sign-ups, has the same peak hours but no reference or temperature adjustment: event kWh cost 46.463¢ instead of 4.886¢ or 9.103¢ (2026). For it, set `HQ_OFFER=TPC-DPC` and `PREHEAT_START` to a number of minutes, since anchor windows don't apply.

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
| `HQ_OFFER`, `HQ_REFRESH_MINUTES`, `TIMEZONE` | `CPC-D`, `15`, `America/Toronto` | Event feed and local time. `CPC-D` also matches its 2026-2027 name, "Crédit hivernal Résidentiel (CPC-D)" |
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
curl -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$(gcloud functions describe hydroqc-reconciler --region=$REGION --format='value(serviceConfig.uri)')?task=status"
```

## Setup

Run the setup in [Cloud Shell](https://shell.cloud.google.com), which has `gcloud`, `git`, `python3` and `openssl`, or on your own computer with the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install). On Windows, install it with `winget install --id Google.CloudSDK -e` and run the scripts from Git Bash. The repository is private, so cloning it in Cloud Shell needs a GitHub token with read access to it, or an SSH key.

### 1. Google Cloud project

1. Create a project and link a billing account; builds and the free tiers need one. If the billing account is a new Free Trial, upgrade it before its 90 days end, or the function stops in the middle of winter.
2. Add a budget with alerts (for example $1). Alert-only budgets don't cap spending.
3. Sign in, select the project and enable the two APIs needed before the first deploy:
   ```bash
   gcloud auth login
   ```
   ```bash
   gcloud config set project <PROJECT_ID>
   ```
   ```bash
   gcloud services enable secretmanager.googleapis.com smartdevicemanagement.googleapis.com
   ```
4. Copy the configuration: `cp deploy/config.env.example deploy/config.env`, then fill it in as you go through the steps below. Load it into your shell so the helper tools pick up your IDs:
   ```bash
   set -a; source deploy/config.env; set +a
   ```

### 2. Google Nest

1. **Google Auth Platform** (Google Cloud console > Google Auth Platform):
   - *Get started*: app name, support email, audience *External*, contact email. Leave the logo empty, because a logo triggers verification.
   - *Audience* > *Publish app*, so the status reads *In production*. In *Testing*, refresh tokens expire after 7 days. Verification isn't needed for personal use.
   - *Clients* > *Create client* > *Web application*, with the authorized redirect URI `https://www.google.com`. Copy the client secret right away: Google shows it only once. Put the client ID in `GOOGLE_CLIENT_ID`. A new redirect URI can take from 5 minutes to a few hours to apply.
2. **Device Access** ([console](https://console.nest.google.com/device-access)): registration costs US$5 once and needs a consumer Google account (not Google Workspace). Create a project, or open your existing one, and enter the OAuth client ID. A client ID can belong to only one Device Access project. Choose *Disable* for events, since the function polls. Put the project ID (a UUID, not the Google Cloud project ID) in `NEST_PROJECT_ID`.
3. Store the secret and get the refresh token:
   ```bash
   ./deploy/add-secret.sh GOOGLE_CLIENT_SECRET
   ```
   ```bash
   python3 tools/oauth_bootstrap.py google | ./deploy/add-secret.sh GOOGLE_REFRESH_TOKEN
   ```
   The tool reads `GOOGLE_CLIENT_ID` and `NEST_PROJECT_ID` from your shell, asks for the client secret at a hidden prompt and prints a link. On the Google Nest page, allow the home and the thermostat. If Google says it hasn't verified the app, choose *Advanced* > *Go to the app (unsafe)*. Paste the whole `https://www.google.com/?code=…` address back. The tool then lists your thermostats, which also completes the Device Access authorization; put the thermostat's ID in `NEST_DEVICE_ID`.

### 3. Tesla (optional)

Most Teslas only accept **signed** commands. With `TESLA_MODE=fleet`, the function signs them itself.

1. **A domain for your public key.** Tesla reads it from `https://<domain>/.well-known/appspecific/com.tesla.3p.public-key.pem`, at the root of the domain. A GitHub Pages *user* site works: a public repository named `<user>.github.io` with an empty `.nojekyll` file. A project site (`<user>.github.io/<repo>`) can't serve that path. Keep the site published, because Tesla requires the key to stay online.
2. **An app** on [developer.tesla.com](https://developer.tesla.com). The Tesla account needs a verified email and multi-factor authentication. Request an application (your own name works as the business details) with:
   - grant type *Authorization Code and Machine-to-Machine*;
   - allowed origin `https://<domain>`, in lowercase;
   - redirect URI `https://<domain>/callback` (the page doesn't need to exist);
   - scopes *Vehicle Information* and *Vehicle Charging Management*.

   Note the client ID and secret, and set `TESLA_CLIENT_ID` in `config.env`.
3. **Billing:** under *Billing and usage*, add a payment method and raise the billing limit from its default of $0. Tesla disables apps that have no payment method. See [Costs](#costs).
4. Generate the key pair outside the repository folder, so it can never be uploaded:
   ```bash
   openssl ecparam -name prime256v1 -genkey -noout -out ~/tesla-private-key.pem
   ```
   ```bash
   openssl ec -in ~/tesla-private-key.pem -pubout -out ~/com.tesla.3p.public-key.pem
   ```
   Publish **only** `com.tesla.3p.public-key.pem` at the path above, and check in a browser that the URL shows it.
5. Register the domain, store the private key, and authorize. Each tool asks for the Tesla client secret at a hidden prompt:
   ```bash
   python3 tools/oauth_bootstrap.py tesla-register --domain <domain>
   ```
   ```bash
   ./deploy/add-secret.sh TESLA_PRIVATE_KEY ~/tesla-private-key.pem
   ```
   ```bash
   python3 tools/oauth_bootstrap.py tesla-login --redirect-uri "https://<domain>/callback" | ./deploy/add-secret.sh TESLA_REFRESH_TOKEN
   ```
6. **Pair the virtual key**, after the login: on your phone, near the car, open `https://tesla.com/_ak/<domain>`. Add `?vin=<VIN>` if your account has several cars.
7. Back up `~/tesla-private-key.pem` in a password manager, then delete the file.
8. Set `TESLA_MODE=fleet` and `TESLA_VIN` in `config.env`.

Pre-2021 Model S and X don't use signed commands. Skip the private key and the pairing, and set `TESLA_MODE=proxy` with `TESLA_PROXY_URL=https://fleet-api.prd.na.vn.cloud.tesla.com`. The domain registration is still required.

### 4. Deploy

```bash
./deploy/deploy.sh
```

The script enables the APIs and creates the Firestore `(default)` database and three service accounts (runtime, scheduler and build). It mounts every secret that has a version, deploys a private (`--no-allow-unauthenticated`) function, sets a cleanup policy on its image repository, and creates the two scheduler jobs. Re-run it when you change identifiers or add a secret version. Strategy parameters can change at runtime instead.

## Testing

```bash
python3 -m unittest discover -s tests -t . -v
```

- **Unit tests** need only the standard library. They cover the full maximize sequence (announcement, pause during reference-day peak hours, pre-heat over the anchor window, event, restore), the anchor windows, daylight-saving time, enforced versus kept changes, retries, pause and dry run. They also cover Tesla hold, resume and anchor charging, runtime overrides, Tesla token rotation, and both names of the Winter Credit offer.
- **Credentials:** outside an event, a run doesn't call Nest or Tesla. Check both tokens with the keep-alive job, `gcloud scheduler jobs run hydroqc-keepalive --location=$REGION`, then look for `"refreshed": ["google", "tesla"]` in the logs.
- **Dry run:** deploy with `DRY_RUN=true` (the default), run `gcloud scheduler jobs run hydroqc-reconcile --location=$REGION` and read the logs. With no event announced, the report shows the phase `NORMAL`. During an event, every intended command shows up as `DRY-RUN …`, and the announcement notification shows the plan. A dry run still reads the Tesla during an event: the state check is free, and a charge-state read costs $0.002.
- **A full cycle before winter:** Hydro-Québec sends test notices (offer `Essai_Mardis_Nov`, business sector) on the first and third Tuesdays of November. Point `HQ_OFFER` at that offer at runtime to watch a cycle, then set it back. After November, redeploy temporarily with `HQ_API_URL` pointing at a static JSON file that returns `{"results":[{"offre":"CPC-D","datedebut":"<UTC time with +00:00>","datefin":"…"}]}`, then redeploy with the default URL.
- **Postman:** import `postman/HydroQC-WinterCredit.postman_collection.json` and the example environment, then fill the environment in Postman only.

## Operations

| Task | Command |
|---|---|
| Status and plan | `?task=status` (see "Changing parameters at runtime") |
| Pause until a time | `python3 tools/settings.py set PAUSE_UNTIL 2026-12-15T22:00` |
| Logs | `gcloud functions logs read hydroqc-reconciler --gen2 --region=$REGION --limit=20` |
| Stop the scheduler | `gcloud scheduler jobs pause hydroqc-reconcile --location=$REGION` |
| Rotate a secret | `./deploy/add-secret.sh NAME`, then `./deploy/deploy.sh` |

The monthly keep-alive job uses both refresh tokens all year. Google tokens expire after 6 months unused, and Tesla's after 3 months. It also keeps the Google OAuth client in use, since Google deletes clients unused for 6 months.

## Costs

Google Cloud stays within the free tiers, which are counted per billing account (Firestore's per project):

- **Cloud Run functions**, billed at Cloud Run prices: 2 million requests, 180,000 vCPU-seconds and 360,000 GiB-seconds a month in Tier 1 regions such as `us-central1`. The function runs every 5 minutes from November to March, about 8,900 calls a month. November is included so that an event announced on November 30 is caught.
- **Cloud Scheduler:** 3 jobs per billing account, paused jobs included. This uses 2.
- **Firestore:** 50,000 reads and 20,000 writes a day on the project's first database. This uses about 3,000 reads a day.
- **Secret Manager:** 6 active secret versions and 10,000 accesses a month. Disabled versions still count, so destroy old versions after a rotation.
- **Artifact Registry:** 0.5 GB of images; `deploy.sh` sets a cleanup policy. **Cloud Build:** 2,500 build-minutes a month.

Keep the budget alert. Alert-only budgets don't cap spending; spend caps exist for Cloud Run functions, but a cap pauses the function.

Tesla's Fleet API is pay-per-use: commands cost $1 per 1,000, `vehicle_data` reads $1 per 500 and wakes $1 per 50, while the vehicle-state check is free. Each account gets a $10 monthly discount. A 4-hour event costs at most about $0.13 (charge-state reads while the car is online, the stop, then a wake, a read and a start to resume), far under the discount even over a winter of events.

The strategy itself uses more energy before events (pre-heat) and less during them. The net effect on your bill depends on your house. Watch the credits on your first bills and adjust `MIN_TEMP_C`, `MAX_TEMP_C` and `NOTICE_SETBACK_MAX_HOURS`.

## Security

- No secrets, private IDs or private URIs are in the code. `.gitignore` blocks `config.env`, `*.pem`, OAuth client files, Postman environments and exported collections, and CI runs [gitleaks](https://github.com/gitleaks/gitleaks) on every push. `.gcloudignore` keeps key files out of the uploaded source too.
- Only the scheduler's service account can invoke the function.
- The function's service account can read the secrets and Firestore, nothing else.
- Firestore holds the rotating Tesla tokens and the runtime settings. Restrict who has access to the project.
- If a secret ever leaks, revoke or rotate it at the provider (Google Cloud credentials, Tesla developer portal), then add the new value.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Google `invalid_grant` | The app is still in Testing (tokens last 7 days), access was removed in the Nest Partner Connections Manager or at myaccount.google.com/permissions, or the token went unused for 6 months. Publish the app if needed, then redo the Google bootstrap |
| Google `invalid_client` | Wrong or disabled client secret: `./deploy/add-secret.sh GOOGLE_CLIENT_SECRET`, then `./deploy/deploy.sh` |
| Google `deleted_client` | Google deletes OAuth clients unused for 6 months. Restore it from the deleted credentials within 30 days; the monthly keep-alive prevents this |
| `redirect_uri_mismatch` | Add exactly `https://www.google.com` to the OAuth client and wait: changes take from 5 minutes to a few hours |
| "No access to partner" on the Nest page | The account isn't a member of the home in Google Home |
| `Could not list the devices` after the Google bootstrap | Enable the Smart Device Management API in the OAuth client's project |
| Setpoint keeps changing back during the notice phase | That phase isn't in `ENFORCE_PHASES`, so a change made by the Nest schedule or a person is kept. Add `notice`. `SETBACK_MODE=eco` also resists the schedule on the Nest Learning Thermostat (3rd gen or earlier) and the Thermostat E, but not on the Nest Thermostat (2020) |
| `runtime settings ignored` notification | A value in `hydroqc/settings` is invalid. `tools/settings.py show`, then fix or `unset` it |
| Tesla `vehicle command protocol required` | You're sending unsigned commands. Use `TESLA_MODE=fleet` (or a signing proxy) |
| Tesla `key not paired` / unknown key | Open `https://tesla.com/_ak/<your-domain>` on your phone near the car |
| Tesla refresh fails (401 `login_required`) | The 3-month chain expired, or the Tesla password changed. Run `tesla-login` again, add the new `TESLA_REFRESH_TOKEN`, then `./deploy/deploy.sh` |
| First deploy stops right after creating service accounts | IAM hadn't caught up yet. Run `./deploy/deploy.sh` again |
| Build fails with a missing permission | The build runs as `hydroqc-build`; check its three roles in `deploy.sh`. As a fallback, grant `roles/cloudbuild.builds.builder` to the Compute Engine default service account |
| `found N thermostats` | Set `NEST_DEVICE_ID`; the Google bootstrap lists the IDs |

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
