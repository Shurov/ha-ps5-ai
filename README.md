# PS5 AI controlled via Home Assistant

[![HACS validation](https://github.com/Shurov/ha-ps5-ai/actions/workflows/hacs-validation.yml/badge.svg)](https://github.com/Shurov/ha-ps5-ai/actions/workflows/hacs-validation.yml)
[![Hassfest validation](https://github.com/Shurov/ha-ps5-ai/actions/workflows/hassfest-validation.yaml/badge.svg)](https://github.com/Shurov/ha-ps5-ai/actions/workflows/hassfest-validation.yaml)
[![Tests](https://github.com/Shurov/ha-ps5-ai/actions/workflows/tests.yml/badge.svg)](https://github.com/Shurov/ha-ps5-ai/actions/workflows/tests.yml)
[![Upstream sync](https://github.com/Shurov/ha-ps5-ai/actions/workflows/sync-ps5lm-upstream.yml/badge.svg)](https://github.com/Shurov/ha-ps5-ai/actions/workflows/sync-ps5lm-upstream.yml)

Run local text inference and image generation on a single PS5, on demand, from Home Assistant. This fork extends [phoinixgrr’s PS5LM integration](https://github.com/phoinixgrr/ps5lm_ha) with support for [PS5SD](https://github.com/Darkatek7/PS5SD), a separate image-generation title, alongside [PS5LM](https://github.com/cobanov/PS5LM), which runs llama.cpp on the GPU of a jailbroken PS5 and provides an OpenAI-compatible API.

- Wake the console, sign in, launch an AI title, or send the console back to rest mode when it is no longer needed.
- The **App** selector chooses PS5LM, PS5SD or Off. App Off closes the detected AI title without putting the console to sleep; the **Console** switch separately controls power state.
- The **Model** selector follows the detected active app and selects a PS5LM GGUF model or PS5SD checkpoint/preset.
- Shared model, readiness, queue and hardware sensors expose the active application's status; legacy PS5LM entities remain available.
- Everything runs on the local network with no extra Python package requirements for the integration. Inference still goes through PS5LM or PS5SD's own APIs: this integration manages the console and models; it is not itself a conversation agent or image generation engine.

One PS5 runs one AI title at a time. Switching titles, stopping an app or entering rest mode can interrupt outstanding work, including work started outside Home Assistant. Check the console and workload before automating these operations.

## Requirements

- Home Assistant 2025.1.0 or later.
- A jailbroken PS5 with [Payload Manager](https://github.com/itsPLK/ps5-payload-manager) installed and the [ps5-payload-websrv](https://github.com/ps5-payload-dev/websrv) payload loaded (port 8080 by default).
- PS5LM (title `PPSA99575`, or `PPSA99581` for PS5LM Plus) and/or PS5SD (title `PPSA99576`) installed, with the models you want to use installed on the console. Both titles are needed to switch between them.
- [PS5 web file manager](https://github.com/owendswang/ps5-web-file-manager) payload loaded (port 8888), required for changing PS5LM models via `app-args.txt`.
- [ps5-exporter](https://github.com/Marice/ps5-exporter) for console metrics and additional evidence of which title is running. SoC power reporting requires exporter 0.3.0 or later.
- Register the console for Remote Play using [chiaki-ng](https://github.com/streetpea/chiaki-ng). On the PS5, enable **Turning On PS5 from Network** (Settings > System > Power Saving > Features Available in Rest Mode) and **Log In to PS5 Automatically** (Settings > Users and Accounts > Login Settings).
- Home Assistant must be able to reach the console over the local network, including Remote Play discovery/control and the required app/payload ports.

Keep the console on a trusted network. websrv does not authenticate API requests. PS5LM v0.13 and later supports an optional API key, disabled by default; configure the same key in the integration options. PS5SD also supports an optional API key. Direct HTTP sends keys without encryption: keep traffic on a trusted LAN or use a certificate-verified HTTPS reverse proxy for the PS5LM API URL. Do not expose these services to the Internet or share keys in logs or issue reports.

## Installation and upgrades

### HACS / Home Assistant Marketplace

1. Add `https://github.com/Shurov/ha-ps5-ai` as a custom repository, category **Integration**.
2. Install **PS5 AI controlled via Home Assistant** and restart Home Assistant.
3. Updates are offered when a new fork release is published. See [releases](https://github.com/Shurov/ha-ps5-ai/releases).

### Manual installation

Download the source ZIP of a [fork release](https://github.com/Shurov/ha-ps5-ai/releases) with PS5SD support (starting with `v0.3.8.1`). Copy `custom_components/ps5_launcher/` to the `custom_components/` directory in the Home Assistant configuration folder and restart Home Assistant. For manual upgrades, back up the old folder outside `custom_components/` before replacing it.

The upstream integration and this fork both use the same `ps5_launcher` domain. Do not install them simultaneously. If you already use upstream PS5LM, back up your Home Assistant configuration, switch to this fork instead of installing a second copy, and review existing automations after the upgrade. The original entity unique IDs remain stable, though your registered entity IDs/names may differ from a new install.

## Configuration

1. Get your Remote Play keys from chiaki-ng with `python3 tools/chiaki_keys.py` (in the source checkout).
2. With the PS5 awake or in rest mode, go to **Settings > Devices & services > Add integration > PS5 AI controlled via Home Assistant**. Enter the PS5 hostname or IP address and the Remote Play regist and morning keys.
3. The second settings screen is prefilled with defaults. Change them only if your setup differs:

| Option | Default / purpose |
|---|---|
| PS5LM title ID | `PPSA99575` (`PPSA99581` for PS5LM Plus) |
| PS5LM API URL | `http://<host>:8081` |
| PS5LM API key | Empty; supply the key if authentication is enabled in PS5LM |
| PS5SD API URL | Empty; defaults to `http://<host>:7860`, or set a certificate-verified HTTPS proxy URL (including any path prefix) |
| PS5SD API key | Empty; supply a key if authentication is enabled in PS5SD |
| PS5SD progress and job events | Off; enable the optional event stream on supported PS5SD versions |
| websrv port | `8080` |
| ps5-exporter port | `9100` |
| Update interval | `30 s` |
| Console metrics interval | `120 s` |
| Read model server metrics | On; PS5LM speed, request and token metrics |
| Read console metrics | On; console temperature, fan, power, memory and storage where available |

Everything except the console hostname/address can be changed later under **Configure**. PS5SD's API URL is derived from the console host and fixed to port 7860; the PS5SD title ID is fixed to `PPSA99576`.

## How app and model control works

The shared console launcher sends a wake packet over Remote Play discovery (UDP 9302), then signs a user in over a Remote Play control connection so websrv can launch the requested title. The Remote Play code derives from chiaki-ng; the regular HA operations do not require chiaki-ng to be running. Rest mode uses a Remote Play control message.

### PS5LM

PS5LM's `/health` endpoint indicates model readiness. Selecting a model writes its arguments to `app-args.txt` via the web file manager and restarts the app, because a model cannot be swapped in place. A tuned command line per model can be saved as `/data/PS5LM/profiles/<model>.args`; otherwise the existing arguments are reused with the new model and a smaller context. Cold model loading can take several minutes.

### PS5SD

The [PS5SD web UI and API](https://github.com/Darkatek7/PS5SD/blob/main/docs/API.md) use port 7860. Select **PS5SD** with the App entity; the Model selector then lists loadable installed checkpoints and complete presets. Incomplete presets, component files and unsupported formats are normally excluded. A PS5SD model switch uses its own API and waits for confirmation that the requested model loaded rather than restarting the title through websrv.

If PS5SD requires authentication, configure the API key in the integration options. A rejected or rate-limited key pauses authenticated library polling while HA continues checking the public auth endpoint. Check **Status** for errors. Launching PS5SD waits for its public `/ps5sd/v1/auth` endpoint to answer; that only confirms the service is responding, not that a model is loaded or the key was accepted. Wait for **Active model ready** before making inference requests.

Enable **PS5SD progress and job events** in the integration settings to use the event stream (PS5SD 0.9.15 or newer). The **PS5SD phase progress** sensor shows the current phase's percentage, with `step`, `steps`, `kind`, optional `job_id`, and optional `phase_eta_seconds` attributes. Loading, sampling, decoding and upscaling can each start a new phase, so the percentage can go backwards and the ETA is only for the current phase. Synchronous requests can have no job ID and emit no completion event; old progress expires after 45 seconds without an update. A long step can therefore temporarily make the sensor unavailable.

The `ps5_launcher_ps5sd_job` Home Assistant event contains `config_entry_id`, `job_id`, `kind` and `status` (`completed`, `failed`, or `cancelled`). It omits prompts, images, filenames and error messages. It is emitted only for identified job events received while connected; the stream has no replay cursor, so events during disconnects can be missed. Repeated job IDs are suppressed in memory across reconnects, up to 1,024 jobs; restarting the integration clears that history. Periodic polling continues to reconcile current workload state, but cannot recreate missed completion events. Unsupported streams leave the sensor unavailable and do not interrupt polling. The stream closes on rest, stopping, title changes or integration unload; external title changes are detected on the next poll.

For automations, the Model select entity exposes `model_id` for the currently loaded model and `model_ids`, a mapping of dropdown labels to qualified IDs. Use the `ps5_launcher.select_model_id` action with the Model select entity as its target and a `model_id` from that mapping, such as `ps5sd:flux`. The active backend must match and the model must still be loadable. PS5SD IDs survive display-name changes; PS5LM IDs use the model filename without `.gguf`, so renaming that file changes its ID. A loaded PS5SD model missing from the library still reports its ID but cannot be selected until it is loadable again.

If titles are changed with the controller, the integration attempts to follow the external change on the next scan. When the active title cannot be confirmed, the App selector reports an unknown state and model selection is unavailable until detection recovers. The Status sensor exposes `app_identity` and, when applicable, a stale `last_confirmed_app`. While APIs are unavailable or a model loads, detection may remain unknown until an API responds; polling does not read title mounts when workload activity is unknown. The observed state can change between polls, so confirm the active title before stopping it.

Stopping checks title-specific evidence again before asking websrv to close the foreground app, and verifies that the title disappears afterward. If the title or its disappearance cannot be verified, the operation reports an error. The legacy PS5LM stop service and switch only target PS5LM. In rest mode no foreground close is sent; a suspended title may resume when the console wakes. Websrv has no title-specific close command, so a controller or another client can still change the foreground app between the final check and the close request.

## Entities

| Scope | Entity | Meaning |
|---|---|---|
| Console | **Console** switch | On when awake; turn off for rest mode |
| Active app | **App** select | `Off`, `PS5LM`, `PS5SD`; Off requests closure of a detected AI title |
| Active app | **Model** select | Available models and the currently loaded model when reported |
| Active app | **Model** sensor | Name of the active loaded model |
| Active app | **Status** sensor | Console/app/model progress and failures; attributes include `active_app`, `active_title_id`, `loading_model`, `model_family`, `fan_mode`, `last_result` and `last_operation` |
| Active app | **Active model ready** binary sensor | Active app has a usable model; off for PS5SD standby/auth failures and PS5LM fleet workers |
| Active app | **Job queue count** sensor | Waiting work: deferred prompt requests in PS5LM (if model metrics enabled), queued asynchronous jobs in PS5SD |
| PS5LM only | **Server** switch | Legacy start/stop PS5LM, leaving the console awake; hidden by default for new installs |
| PS5LM only | **Model ready** binary sensor | PS5LM model health; off for a fleet worker |
| PS5LM only | Model metrics | Context size, generation/prompt speed, active/queued requests, token counters, cache hit rate |
| Console | Hardware metrics | CPU and hottest SoC temperature, fan duty cycle (percentage of duty, not measured RPM), SoC power, PS5LM memory, uptime, internal and USB free space where reported |

The legacy Server switch and Model ready binary sensor remain available for older PS5LM automations; do not use them to control PS5SD. Hide the Server switch in its entity settings if you prefer the unified App selector.

Job queue count does not include work already running. A count of zero does **not** prove the console is idle; in particular, synchronous PS5SD requests are not listed in its asynchronous job queue. If an app does not expose a queue or telemetry is unavailable, the sensor is unavailable (not zero).

The **Busy** binary sensor combines PS5SD's asynchronous job list with its one-second job-load sample, or uses PS5LM's active and queued request counts. It is unavailable when activity cannot be determined. **Active job count** is available for PS5LM when its request metrics are available; PS5SD does not expose a total that includes synchronous requests. PS5SD's load is a delayed sample, and polling is not atomic with a new request: neither an idle reading nor an empty queue guarantees that it is safe to stop the console. Expensive exporter reads are skipped during known activity or when activity is unknown; PS5SD's own console readings continue to update when console telemetry is enabled.

Console metrics are polled at the configured interval; when enabled, PS5SD can supplement temperature and fan readings. Start, model switching, and Off may read the exporter to confirm title mounts even when regular console telemetry is disabled; these explicit control operations can still stall inference. SoC power is the exporter’s total-watts metric (SoC and memory, not wall power). Some metric fields can be unavailable or retain a previous reading until the next applicable scan. The Fan duty cycle sensor retains the existing `fan_pct` unique ID; its percentage is a commanded duty ratio, not a measured fan speed in RPM.

## Actions for automations

The integration registers these actions under `ps5_launcher`. If more than one PS5 is configured, pass `config_entry_id` to choose a console.

| Action | Behavior |
|---|---|
| `ps5_launcher.wake` | Wake the console. `wait: true` waits until awake; defaults to false. |
| `ps5_launcher.standby` | Put the console into rest mode, interrupting a running title. |
| `ps5_launcher.start_app` | Wake, sign in and launch. Optional `title_id` (defaults to configured PS5LM), `ready_url` (see below), `wait` (defaults to false). |
| `ps5_launcher.stop_app` | Legacy action for stopping PS5LM. Use the App selector's `Off` option for the detected active AI app. |
| `ps5_launcher.ensure_model` | Ensure a named model is ready, using a workload policy and returning a structured result. |

`ensure_model` takes `app` (`PS5LM` or `PS5SD`), a backend `model_id` (either unqualified or the matching qualified ID from the Model selector), and `busy_policy`: `reject` (the default), `wait`, or `force`. `wait` waits for confirmed idle; missing telemetry or an unknown foreground title is not considered idle. `force` explicitly permits a transition even when work or the foreground title is unknown, and can interrupt another workload or app. A model already confirmed ready is left alone, even when busy. The action serializes integration operations for the full transition; independent clients and controller actions cannot be locked, and workload polling is not atomic with those clients. It stops if it observes the title change while waiting.

The default `wait: true` returns `ready`, `app`, `model_id`, `changed`, `status` (`ready`, `failed`, or `timeout`) and, on failure, `error`. `changed` includes attempted changes that may have partially succeeded. `timeout` defaults to 900 seconds; a blocking console call must finish before the operation lock can be released. With `wait: false`, the action returns `status: started` and runs in the background. After a wake, a confirmed suspended target can be resumed by signing in without relaunching it. If the foreground cannot be identified, the action will not launch another title under `wait` or `reject`.

Before a non-forced launch, the integration rechecks the foreground title using the console exporter and, when replacing an AI title, rechecks its workload. A PS5LM model change also needs exporter process data to confirm that the foreground is clear after stopping PS5LM. If those readings are unavailable, the action fails rather than guessing; `force` bypasses this check.

```yaml
action: ps5_launcher.ensure_model
data:
  app: PS5SD
  model_id: flux3-klein-q4
  busy_policy: wait
  timeout: 900
  wait: true
response_variable: model_result
```

When `start_app` is called with `wait: true`, it waits for the launch sequence and the readiness URL (or RPC endpoint for a PS5LM fleet worker). PS5LM normally uses its `/health` route. PS5SD defaults to its configured API URL's public `/ps5sd/v1/auth` route, as described above; use the Active model ready sensor to check the model afterward. A custom readiness URL overrides the default. Set `wait_for: model` to require an authenticated, loaded PS5SD model; standby, authentication and load errors are reported. PS5LM fleet workers have no local model and cannot satisfy model readiness. An explicit readiness URL is still checked before model readiness.

### Ready on demand

Replace all example entity IDs, the `notify` service and conversation agent with your own. The examples below assume the corresponding app is intended for use and no other work or game needs to be preserved. The integration does not arbitrate requests from independent clients for you.

These scripts start either title, then wait for the corresponding model readiness. They time out if the model is not ready. The PS5LM script assumes a regular model server (not a fleet worker), and the PS5SD script assumes a default model is configured in PS5SD. For a different model, select it using the Model entity after the expected title and its model list have been detected.

```yaml
script:
  ps5lm_ready:
    alias: PS5LM ready
    mode: queued
    sequence:
      - action: ps5_launcher.start_app
        data:
          wait: true
      - wait_template: >-
          {{ is_state('select.ps5_ai_app', 'PS5LM')
             and is_state('binary_sensor.ps5_ai_active_model_ready', 'on') }}
        timeout: "00:07:00"
        continue_on_timeout: false
  ps5sd_ready:
    alias: PS5SD ready
    mode: queued
    sequence:
      - action: ps5_launcher.start_app
        data:
          title_id: PPSA99576
          wait: true
      - wait_template: >-
          {{ is_state('select.ps5_ai_app', 'PS5SD')
             and is_state('binary_sensor.ps5_ai_active_model_ready', 'on') }}
        timeout: "00:07:00"
        continue_on_timeout: false
```

### Ask the local model, then optionally sleep again

For a dedicated AI workload where the automation is the only client, this example wakes PS5LM, asks a separately configured HA conversation agent using its API, and then requests rest mode if the console was initially asleep and PS5LM is still detected. Do not use the final rest-mode step if independent clients or people might have started work in the meantime.

```yaml
- alias: PS5LM morning briefing
  triggers:
    - trigger: time
      at: "07:30:00"
  actions:
    - variables:
        was_asleep: "{{ state_attr('sensor.ps5_ai_status', 'console') == 'standby' }}"
    - action: script.ps5lm_ready
    - action: conversation.process
      data:
        agent_id: conversation.your_ps5lm_agent
        text: "Two short lines: today's weather and anything in the house that needs attention."
      response_variable: answer
    - action: notify.notify
      data:
        title: Good morning
        message: "{{ answer.response.speech.plain.speech }}"
    - if:
        - condition: template
          value_template: "{{ was_asleep }}"
        - condition: state
          entity_id: select.ps5_ai_app
          state: PS5LM
        - condition: state
          entity_id: binary_sensor.ps5_ai_active_model_ready
          state: "on"
        - condition: numeric_state
          entity_id: sensor.ps5_ai_active_requests
          below: 1
        - condition: numeric_state
          entity_id: sensor.ps5_ai_queued_requests
          below: 1
      then:
        - action: ps5_launcher.standby
```

### Rest mode when PS5LM is idle

This polling-based example requests rest mode after two hours without a new generated token, if both PS5LM request counts are known and zero. It checks every ten minutes rather than waiting with `for:`, because a Home Assistant restart cancels a `for:` wait and an idle model never changes its token counter again.

Use only for a dedicated PS5LM workload, with model metrics enabled. It deliberately does not attempt to infer PS5SD idleness from its job queue. The observations are not atomic with the shutdown action, so this still cannot guarantee another client has not started new work.

```yaml
- alias: PS5LM idle to rest mode
  triggers:
    - trigger: time_pattern
      minutes: "/10"
  conditions:
    - condition: state
      entity_id: select.ps5_ai_app
      state: PS5LM
    - condition: state
      entity_id: binary_sensor.ps5_ai_model_ready
      state: "on"
    - condition: numeric_state
      entity_id: sensor.ps5_ai_active_requests
      below: 1
    - condition: numeric_state
      entity_id: sensor.ps5_ai_queued_requests
      below: 1
    - condition: template
      value_template: >-
        {{ has_value('sensor.ps5_ai_tokens_generated')
           and now() - states.sensor.ps5_ai_tokens_generated.last_changed > timedelta(hours=2)
           and now() - states.switch.ps5_ai_console.last_changed > timedelta(hours=2) }}
  actions:
    - action: ps5_launcher.standby
```

For a dedicated AI-only console you can also trigger `ps5_launcher.standby` when `zone.home` has been empty for 15 minutes. This is a deliberate power policy, not an idle check: do not use it to automatically interrupt ongoing work or a game on a shared console.

### Temperature, ready and failure alerts

A temperature warning can be automated without closing a game or interrupting an image job. Choose the temperature threshold for your own installation; it is not a hardware safety rating or a substitute for the console's built-in protections. To intentionally stop a detected AI title, select Off on the App entity after reviewing the workload.

```yaml
- alias: PS5 temperature warning
  triggers:
    - trigger: numeric_state
      entity_id: sensor.ps5_ai_soc_temperature_hottest
      above: 85
      for: "00:02:00"
  actions:
    - action: notify.notify
      data:
        message: >-
          PS5 SoC at {{ states('sensor.ps5_ai_soc_temperature_hottest') }} °C,
          fan duty {{ states('sensor.ps5_ai_fan_speed') }}%.

- alias: PS5 active model ready
  triggers:
    - trigger: state
      entity_id: binary_sensor.ps5_ai_active_model_ready
      from: "off"
      to: "on"
  actions:
    - action: notify.notify
      data:
        message: "{{ states('sensor.ps5_ai_model') }} is ready."

- alias: PS5 operation failed
  triggers:
    - trigger: state
      entity_id: sensor.ps5_ai_status
      attribute: last_result
  conditions:
    - "{{ (trigger.to_state.attributes.last_result or '').startswith('failed') }}"
  actions:
    - action: notify.notify
      data:
        message: "PS5: {{ trigger.to_state.attributes.last_result }}"
```

## Fleet worker mode (PS5LM)

PS5LM v0.11 can run as an RPC worker for another machine's llama.cpp (see the [fleet documentation](https://github.com/cobanov/PS5LM/blob/main/docs/FLEET.md)). Put `/data/PS5LM/fleet-worker.txt` on the console. Its first line is `ip:port`; the app serves an RPC endpoint instead of a model API.

- Launching a fleet worker waits for the RPC endpoint to accept a connection instead of `/health`. Status reports Starting the fleet worker and Fleet worker ready.
- Both model-ready sensors stay off; a worker has no local model API. The idle example above deliberately excludes workers.
- Model selection is refused while PS5LM is configured as a worker. Remove `fleet-worker.txt` and restart PS5LM to return to a normal server.
- A worker file without a valid endpoint fails the start rather than waiting seven minutes for a model API.
- Stop and Rest mode cancel a pending app-start readiness wait. An in-progress model switch is a separate operation and may block other operations until it finishes or times out.
- The RPC endpoint has no authentication; it is periodically probed with a plain TCP connection. Keep it on a trusted network.

## Troubleshooting and compatibility

- Only one Remote Play session can be connected. Close chiaki-ng, the PS Remote Play app or another session if sign-in/rest mode is refused. The integration retries; Status can report `Failed: Remote Play is in use` while the failure is current.
- With PS5LM installed on internal storage (`/data`), rest mode can suspend the app and preserve the loaded model. A subsequent start signs in and tries to resume it; if it does not respond within 40 seconds after sign-in, the launcher attempts to start it again.
- Console exporter reads can stall inference briefly. Keep the console metric interval conservative. The integration attempts to avoid reads while work is detected, but not all active jobs are visible to it.
- A console that was fully powered off needs the jailbreak (e.g. etaHEN) and websrv loaded again. Never use a power-cutting smart plug to stop inference or enter rest mode.
- Upstream [PS5LM HA](https://github.com/phoinixgrr/ps5lm_ha) reports hardware testing with PS5LM 0.9.1, websrv 0.34, filemanager 1.12, ps5-exporter 0.2.0, a CFI-1216A console and Home Assistant 2026.10. Those are upstream results, not a hardware certification of this fork.
- The automated fork tests use simulated console endpoints and synthetic payload fixtures; no PS5SD or PS5LM console app version has been verified by those tests on physical hardware. PS5SD's documented API contract was reviewed against [PS5SD 1.12.1](https://github.com/Darkatek7/PS5SD/blob/e504a2c/docs/API.md); the earliest compatible PS5SD version and an end-to-end hardware compatibility matrix have not been established. If reporting a problem, include the integration, HA, PS5LM/PS5SD, websrv, filemanager and exporter versions relevant to your setup, and redact credentials.

## Releases and development

The fork follows stable releases of the upstream **PS5LM Home Assistant integration**, not PS5LM or PS5SD title releases. The [upstream sync workflow](https://github.com/Shurov/ha-ps5-ai/actions/workflows/sync-ps5lm-upstream.yml) checks daily for new releases. It prepares the merge candidate, runs tests and validation, and publishes only after its release checks pass. The HACS check verifies repository and published-release metadata, rather than the unpublished candidate; a merge conflict or failed check requires manual intervention.

Fork version numbers use `upstream-major.minor.patch.fork-revision`. Upstream merges retain the fork revision: `0.3.8.2` becomes `0.3.9.2`. To publish additional fork changes, run the sync workflow manually with a higher **Fork revision**. Use **Test current fork** (`test_current`) to test the fork tip even when there is no new upstream release. Do not hand-push release tags; use the tested-candidate workflow to publish.

### Manual hardware smoke checklist

Run this separately from automated tests on a console you can recover. Record the date, integration commit or release, Home Assistant version, PS5 firmware, PS5LM and PS5SD versions, and websrv, filemanager and exporter versions. Record each step as pass, fail, or not tested with observed behavior and sanitized logs; never include API keys or Remote Play credentials. No hardware run is implied by the checklist or synthetic fixtures.

- [ ] Put the console into rest mode and wake it. Confirm the power and status entities follow the console.
- [ ] Start PS5LM, switch to PS5SD and then back to PS5LM. Confirm the active app, model and readiness entities after each transition.
- [ ] Configure an invalid API key, confirm the authentication error and recovery after restoring the correct key.
- [ ] Trigger a model load failure and confirm it is reported, then successfully load a valid model.
- [ ] Start a workload, observe busy/queue telemetry, request stop, and verify the actual console and application state. An idle sample does not guarantee no work is in flight.
- [ ] Change the active game or app externally with the controller and verify Home Assistant eventually reflects the observed state.

Results: no versioned physical-console smoke run is recorded here yet. Add dated results with the versions above after an actual run.

The test suite can be run with `python -m pip install -r requirements_test.txt` and `python -m pytest` in a development environment compatible with the selected HA release. CI checks the minimum and current HA versions and runs lifecycle tests separately on HA 2026.10.4 using the pinned Home Assistant test fixture. Hardware tests remain separate. On Linux, run those lifecycle tests in a separate Python 3.14 environment after installing `pytest-homeassistant-custom-component==0.13.375` with `python -m pytest lifecycle_tests/`.

## Credits and license

This repository is a fork of [phoinixgrr/ps5lm_ha](https://github.com/phoinixgrr/ps5lm_ha). Thanks to the original author and contributors for the console launcher, Remote Play lifecycle, PS5LM integration, tests and documentation, and to the authors of [PS5LM](https://github.com/cobanov/PS5LM), [PS5SD](https://github.com/Darkatek7/PS5SD), [chiaki-ng](https://github.com/streetpea/chiaki-ng), [ps5-payload-websrv](https://github.com/ps5-payload-dev/websrv), [PS5 web file manager](https://github.com/owendswang/ps5-web-file-manager) and [ps5-exporter](https://github.com/Marice/ps5-exporter).

[AGPL-3.0](LICENSE), because the Remote Play code is derived from chiaki-ng. Not affiliated with Sony Interactive Entertainment.
