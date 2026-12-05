# HTTP interface

The bridge listens on `ANOVA_BRIDGE_HTTP_BIND`, port `ANOVA_BRIDGE_HTTP_PORT` (default 8787). `anova-oven-control` uses this interface, and so can anything else on the same machine. It is plain HTTP with no encryption, meant for the local machine or a trusted home network.

## Who may call it

- Callers whose source address is the bridge's own bind address, which is how programs on the same machine reach it.
- Callers whose source address is `ANOVA_BRIDGE_HA_SOURCE`, if that is set.

Everyone else gets `403` with reason `source_forbidden`.

## Every request

- Method `POST`.
- `Authorization: Bearer <ANOVA_BRIDGE_COMMAND_TOKEN>`.
- `Content-Type: application/json`.
- A JSON body of at most 8192 bytes. Routes that take no fields need the empty object `{}`.

Optional headers:

- `X-Anova-Operation-Id: <lowercase UUID>`: your own id for this request. The answer carries it back as `client_operation_id`, and the status file records the operation under it, so a caller that loses the reply can still find out what happened. A request that repeats an id is answered from the record of the first one; the command is not sent twice.
- `X-Anova-Wait: true`: on the routes marked "returns early" below, hold the reply until the outcome is known.

A caller may send 30 commands a minute. STOP and refresh are counted separately, so a burst of other commands cannot use up the allowance for a STOP.

## Routes

| Route | Body | What it does |
|---|---|---|
| `/v1/oven/stop` | `{}` | Stops the oven. Waits for the oven to confirm. |
| `/v1/oven/refresh` | `{}` | Asks the oven to report now. No effect on cooking. |
| `/v1/oven/cook/start` | a cook, see below | Starts a cook. Returns early. |
| `/v1/oven/cook/adjust` | any of `temperature`, `steam`, `fan`, `elements`, `when_done` | Changes the running cook in place. Returns early. |
| `/v1/oven/cook/temperature` | `temperature` | Changes only the temperature of the running cook. Returns early. |
| `/v1/oven/timer` | `seconds` or `add_seconds`, optionally `when_done` | With `seconds`, the running cook's current stage ends that many seconds from now, or that long after preheat if its timer has not started. With `add_seconds`, that much is added to the time the timer has left. Returns early. |
| `/v1/oven/lamp` | `on` (true or false) | Door light. Returns early. |
| `/v1/oven/stage/advance` | `{}` | Moves a multi-stage cook to its next stage. |
| `/v1/oven/presets/<name>/start` | `{}` | Starts one of the fixed cooks in `lib/presets.json`. |

"Returns early" means that without `X-Anova-Wait: true` the reply is `202` as soon as the command has gone out, and the outcome is then read from the status file. With the header, the reply is the outcome.

## The cook body

```json
{
  "stages": [
    {"style": "bake", "temperature": {"value": 350, "unit": "F"}, "timer": {"seconds": 1200}}
  ],
  "when_done": "off"
}
```

`stages` holds one to five stages, run in order. Each stage may have:

- `style`: one of the names printed by `anova-oven-control styles`, or one of their aliases. A style supplies the heating elements, fan, humidity and, for some, a default temperature. Anything else the stage states wins over the style.
- `temperature`: `{"value": number, "unit": "C" or "F"}`. 25 to 250 °C. Required unless the style has a default.
- `timer`: `{"seconds": 60 to 86400, "start": "when-preheated" or "immediately"}`. `start` defaults to `when-preheated`.
- `steam`: 0 to 100. Shorthand for `humidity` with that percentage.
- `humidity`: `{"mode": "steam-percentage" or "relative-humidity", "percent": 0 to 100}`. Relative humidity belongs to wet-bulb stages.
- `probe`: `{"value": number, "unit": "C" or "F"}`, 30 to 100 °C and below the stage temperature. The stage ends when the probe reaches it. A stage cannot have both a timer and a probe target.
- `fan`: 0 to 100.
- `elements`: a string such as `"top+bottom"`, `"rear"`, `"top"`, `"bottom"`, `"top+rear"`, `"bottom+rear"`, or an object `{"top": true, "bottom": true, "rear": false}`. The oven runs one or two elements at a time.
- `mode`: `"dry"` or `"wet"` (wet-bulb control, as used for sous-vide and proofing; at most 100 °C).
- `exit_temperature`: `true` to end the stage when the oven reaches the temperature. Not together with a timer or probe.

`when_done` is `"hold"` (the default: after the last timer or probe target the oven keeps holding the temperature) or `"off"` (it switches its heat and fan off).

Whatever a stage leaves out is filled in, and combinations the oven would refuse are resolved. Each such change is listed in that stage's `adjusted`:

- The rear element with the fan at 0 gets the fan at 100.
- Any steam above 0 with the fan below 100 gets the fan at 100.
- Fan 0 with no elements named means top and bottom heat.
- Humidity at 0 percent is dry heat and needs no water.

Still refused, because no cook can honour them: a temperature outside 25 to 250 °C, a wet-bulb stage above 100 °C, the bottom element alone above 230 °C, and all three elements together or none.

## Bodies for changing a running cook

- Adjust: `{"temperature": {"value": 375, "unit": "F"}, "steam": 20, "fan": 100, "elements": "rear", "when_done": "off"}`, with any subset of those fields.
- Timer: `{"seconds": 900}` to set the time left, or `{"add_seconds": 300}` to add to it; one of the two, never both. Either may carry `"when_done": "off"` or `"hold"`. 1 to 359940 seconds. Adding time when the cook has no timer, or its timer has finished, starts a timer of that length. Both are reported as the operation `set-timer`.
- Lamp: `{"on": true}`.

All but the lamp need a cook to be running; otherwise the answer is `rejected` with `cook_not_active`.

## Answers

Every answer is a JSON object with at least `operation`, `state` and `reason`.

| HTTP status | `state` | Meaning |
|---|---|---|
| 200 | `confirmed` | The oven reported the change. |
| 202 | `sent` or `acknowledged` | The command has gone out; the outcome is not known yet. Only on routes that return early, without `X-Anova-Wait`. |
| 409 | `rejected` | The bridge did not send it, or Anova's cloud refused it. `reason` says why. |
| 504 | `outcome_unknown` | The command went out and the oven did not report the expected result in time. |
| 400, 401, 403, 404, 405, 413, 415, 429 | `rejected` | The request itself was not acceptable: bad body, wrong token, wrong caller, unknown route, wrong method, too large, wrong content type, too many requests. |

After `outcome_unknown`, read the oven's state before sending anything again. A command may have taken effect.

## The status file

The bridge writes `status.json` in `~/.local/share/anova-oven-bridge/` (or `ANOVA_BRIDGE_STATE_DIR`) each time the oven reports. It holds the latest oven state in normalized form, the `readout` described in the README, and the recent operations with their outcomes. `anova-oven-control status` and `anova-oven-control result` read it. The file is replaced atomically, so a reader never sees half of it.
