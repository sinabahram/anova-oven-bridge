# Anova Precision Oven 2.0 (`oven_v2`): what the cloud protocol actually does

Everything in this document was observed directly, on one oven, through its owner's own Anova account. It is the evidence behind this bridge's behaviour, written down so that nobody has to find the same traps twice.

Anova documents part of this protocol officially, at https://developer.anovaculinary.com/docs/intro. That documentation covers connecting with a Personal Access Token, the state events, and starting and stopping a cook. Changing a running cook, the way timers behave, and the oven's list of processed commands are not in it.

Limits of the evidence: one appliance, one firmware version, one day. Read each statement as "this happened", not as a promise from Anova. "The bridge" means the software in this repository.

No credential, device identifier or raw frame appears in this document.

## Measured on a live oven (2026-12-05)

Appliance under test: cloud type `oven_v2`, firmware `11_239_1.4.10_01.01.32`, hardware `nxpke1-i500`. All timings were taken from a host on the same LAN as the oven, over Anova's cloud.

### V1. Connection and principals

- Endpoint: `wss://devices.anovaculinary.io/?token=<token>&supportedAccessories=APO&platform=android`, WebSocket subprotocol `ANOVA_V2`.
- Two kinds of token work in the `token` parameter: a Firebase ID token for the owner's Anova account (the "app" principal) and an Anova Personal Access Token (the "PAT" principal).
- On open the cloud sends, unprompted and within about 50 ms: `EVENT_APO_WIFI_LIST`, `EVENT_USER_STATE`, then one `EVENT_APO_STATE`.
- **That first state is the cloud's cached copy.** Its `updatedTimestamp` is the time of the oven's last report, not the time of connection. Reconnecting never produces a new measurement.
- Several sockets can be open at once for the same account, on either principal, without disturbing each other. Every socket receives every state frame.

### V2. How often the oven reports

- Idle: about every 242 seconds.
- Cooking: about once a second, with gaps of up to five seconds.
- Immediately after it processes any command (see V3).

### V3. A fresh reading on demand

There is no dedicated "send state now" command, but one is not needed.

- **The oven publishes its full state as soon as it has processed any command.**
- `CMD_APO_SET_TEMPERATURE_UNIT` with the unit the oven already reports changes nothing on the appliance and is the read-only way to trigger a report.
- Timing, repeated many times: provider `RESPONSE` with `status: "ok"` about 0.1 s after the send; a fresh `EVENT_APO_STATE` on every open socket 0.4 to 1.0 s after the send, with a device timestamp under 0.1 s old on arrival.
- Both principals may send it.
- Caution: it is still a command the appliance processes and records. Use it on demand. Do not send it on a timer.

Frame:

```json
{"command": "CMD_APO_SET_TEMPERATURE_UNIT",
 "requestId": "<uuid-v4>",
 "payload": {"id": "<cookerId>", "type": "CMD_APO_SET_TEMPERATURE_UNIT",
             "payload": {"temperatureUnit": "F"}}}
```

`CMD_APO_HEALTHCHECK` was tried as an alternative. On the app principal it returned `ok`, did not appear in the processed list, and a state frame followed about ten seconds later in the single trial. It is slower and leaves no evidence, so it is not used. On the PAT principal it is refused (see V5).

### V4. Device-side proof that a command ran

- Every `oven_v2` state carries `state.processedCommandIds`: the `requestId` of each of the last ten commands the oven itself processed, most recent first.
- The state published right after a command lists that command's id first. This held for START, STOP, SET_TEMPERATURE_UNIT, SET_TEMPERATURE_BULBS, SET_TIMER, SET_FAN and SET_LAMP.
- **The oven does not de-duplicate request ids.** The same id was sent twice with different bodies; both were processed and the id appears twice in the list. Resending a command with the same id is therefore not idempotent.
- Consequence: to learn whether a command ran, look for its id in the list. If the list shows a command sent later and not the one in question, the earlier one was not processed.

### V5. `RESPONSE` frames

- Success: `{"command": "RESPONSE", "requestId": "<same id>", "payload": {"status": "ok"}}`, about 0.1 s after the send. It means the cloud accepted the frame. It arrives before the oven acts.
- Refusal, captured live: `{"command": "RESPONSE", "requestId": "<same id>", "payload": {"status": "error", "error": "unauthorized"}}`. This was the answer to `CMD_APO_HEALTHCHECK` on the PAT principal, which confirms that PATs are limited to the documented commands.
- A `RESPONSE` for a request id the client does not recognise can be ignored safely.

### V6. START

- Sent on the app principal with the stage structure shown under “Frames the bridge sends” below.
- Within about one second the oven publishes a state with `state.mode: "cook"`, the START's id first in the processed list, and a `cook` object carrying the same `cookId`, stage ids and stage settings that were sent.
- Element power appears in `nodes.heatingElements` about three seconds after the send (1,200 W top plus 600 W bottom for a top-and-bottom bake).
- End to end through the bridge, from a stale idle oven: confirmed in 2.7 to 2.9 seconds in four trials.

### V7. STOP

- The oven publishes `state.mode: "idle"` with no `cook` object and the STOP's id processed within about one second.
- Element watt readings do not fall at once. In four trials a non-zero reading (600 W on the bottom element, or the last cooking values) persisted for about 30 seconds after the oven reported idle, then read zero.
- A controller that waits for zero watts on all three elements therefore confirms a STOP 30 to 31 seconds after sending it.
- Those readings are stale, not heating. In a capture, the last readings taken during the cook (400 W top, 300 W bottom) were repeated unchanged in six consecutive idle reports over ten seconds, five of them requested with the V3 report request, then read zero in a further report 21 seconds later, about 31 seconds after the STOP. The elements' `on` flags are likewise the last commanded values and stay `true` on an idle oven.
- The bridge now confirms a STOP from the first idle, no-cook, no-timer state that lists the STOP's id as processed: about one second.
- A STOP sent to an idle oven is processed and listed like any other command.

### V8. Changing a running cook

All sent on the app principal during a dry bake. Each returned `ok`, and each produced a state about one second later with its id first in the processed list.

| Command and body | Observed effect |
|---|---|
| `CMD_APO_SET_TEMPERATURE_BULBS` `{"mode": "dry", "dry": {"setpoint": {"celsius": 176.66667}}}` | Cavity setpoint changed in both `nodes.temperatureBulbs.dry.setpoint` and the active stage. `cook.activeStageMode` went from `running` to `entering` while the oven heated to the new target. The cook and its ids were kept. The bridge exposes this as `anova-oven-control set-temperature`. |
| `CMD_APO_SET_TIMER` `{"initial": 900}` | `nodes.timer` became `{"initial": 900, "startedAtTimestamp": "<now>", "mode": "running"}`. The timer starts at once. The stage itself gained no timer. |
| `CMD_APO_SET_FAN` `{"speed": 33}` | Stage fan speed 33, `nodes.fan.speed: "min"`. **Side effect:** the timer set eight seconds earlier changed to `{"initial": 0, "mode": "completed"}`. Treat a fan change as clearing a timer that was set with SET_TIMER. |
| `CMD_APO_SET_LAMP` `{"on": true}` then `{"on": false}` | Both accepted and listed as processed. During a cook `nodes.doorLamp.on` follows within a second, both ways; `nodes.cavityLamp.on` stays `false`. The oven turns the door lamp on by itself about a second after a cook starts (`doorLamp.preferences: "on"`). On an idle oven `on` took effect within 7 seconds in one trial, after 19 seconds in another and not at all in a third; `off` was ignored; and the lamp went out by itself 60 seconds after it lit. |
| `CMD_APO_SET_STEAM_GENERATORS` `{"mode": "steam-percentage", "steamPercentage": {"setpoint": 20}}` | Node and active stage both changed. Tested with the fan at 100. |
| `CMD_APO_SET_HEATING_ELEMENTS` `{"top": {"on": true}, "bottom": {"on": true}, "rear": {"on": false}}` | Node and active stage both changed. |
| `CMD_APO_UPDATE_COOK_STAGES` `{"stages": [...]}` with the active stage modified (setpoint, fan, steam, elements, and the temperature thresholds in `entry` and `do.timer.entry`) | Accepted. The cook id and stage ids are kept and the active stage carries the new settings within a second. A stage timer that was already counting kept its start time. A stage whose entry threshold is now met goes `running` and its waiting timer starts. |
| `CMD_APO_SET_TIMER` `{"initial": 60}` on a stage whose own timer is still waiting for preheat | **Ends the cook.** The stage's `do.timer.initial` changed to 60 and stayed waiting, but `nodes.timer` went `{"mode": "running", "initial": 0}`, then `{"mode": "completed", "initial": 0}`, and stayed there. The stage exits on `nodes.timer.mode = completed`, so when the oven reached temperature four and a half minutes later the stage exited without the timer ever running, and the stop stage behind it switched the oven off. |
| `CMD_APO_SET_TIMER` `{"initial": 40}` on a stage whose own timer is counting | **Ends the cook.** `nodes.timer` read `{"mode": "completed", "initial": 0}` two seconds later and the oven was idle three seconds after that. |
| `CMD_APO_SET_TIMER` `{"initial": 20}` on a plain cook with no stage timer | Nothing. `nodes.timer` stayed `idle` (the 900-second case above, earlier the same day, did start). |
| `CMD_APO_UPDATE_COOK_STAGES` changing only `do.timer.initial` of a stage whose timer waits for preheat | Stage timer and `nodes.timer` both carry the new length; `nodes.timer.mode` stays `idle`, as after a START. The timer ran after preheat and the cook ended normally. |
| The same on a stage whose timer is counting | `nodes.timer.initial` changes and `startedAtTimestamp` does not: the new length is counted from the original start. Sending 60 about 24 seconds in left about 36 seconds; the oven went idle 65 seconds after the original start. Raising the length adds exactly that much: a 240-second timer with 235 seconds left, raised to 360, had 353 seconds left two seconds later. The same holds while the timer is still waiting for preheat (180 raised to 240, still `idle`). |
| The same on a stage whose timer has finished (cook holding, `nodes.timer` back to `{"mode": "idle"}` with no `initial`) | Nothing. The timer did not start again. |
| `CMD_APO_UPDATE_COOK_STAGES` adding a stage behind a stage whose timer has finished | The oven moves to the added stage at once. A copy of the cook stage with a fresh timer starts counting within a few seconds; a stop stage switches the oven off. |
| `CMD_APO_UPDATE_COOK_STAGES` adding `do.timer: {"initial": 20}` and an exit on the timer to a running stage that had no timer | The stage carries the timer, `nodes.timer` stays `idle`, nothing counts. With a stop stage added in the same rewrite the oven went idle at once. |
| The same with a start condition: `do.timer.entry` and stage `entry` both `{"conditions": {"and": {"nodes.temperatureBulbs.dry.current.celsius": {">=": <setpoint>}}}}` | Works. With the cavity already at the setpoint the timer started at once; below it the stage went `entering` and waited. A threshold of 30 °C on a stage heating to 190 °C started the timer at once, so the threshold need not be the setpoint. |
| `CMD_APO_UPDATE_COOK_STAGES` adding or removing a trailing stop stage while the stage timer is counting | Accepted both ways; the timer keeps counting, and with the stop stage present the oven switched off when it completed. |

Two things the firmware does with `CMD_APO_SET_TEMPERATURE_BULBS` on a stage that has temperature thresholds: on a raise it rewrote or added `stage.entry` at the new setpoint but left `do.timer.entry` at the old one, and on a later lowering it left `entry` at the old value too, so a timer waiting for preheat never started. `CMD_APO_UPDATE_COOK_STAGES` with all three rewritten is the reliable way to change the temperature of such a stage.

### V9. The network side

- The oven has no local control surface on the network: no open TCP or UDP port and no advertised service. It behaves as an outbound cloud client only.
- It keeps one long-lived TLS connection to `iot-prod.anovaculinary.io` and, during cooks, makes repeated short connections to `iot-api-prod.anovaculinary.io`. Clients (the phone app, the bridge) use `devices.anovaculinary.io` instead.
- Bluetooth LE was not examined. The app appears to use it for provisioning and pairing only.

### V10. Stages, heating styles and what the cloud enforces

- **Stage state.** A stage with an `entry` condition reports `cook.activeStageMode: "entering"` until the condition is met, then `running`. A stage with no entry condition reports `running` at once, even while the oven is still cold.
- **Rounding.** The oven echoes temperatures as 32-bit floats: `176.66667` for `176.66666666666666`, `121.111115` for `121.11111111111111`. This applies to bulb and probe setpoints and to the thresholds inside `entry`, `exit` and `do.timer.entry` conditions.
- **End of a stage timer.** When the last stage's timer completes (exit condition `nodes.timer.mode = completed`), the timer returns to idle and the oven keeps holding the temperature. The cook continues until STOP.
- **Stop stage.** A final stage `{"do": {"type": "stop", "fan": {"speed": 0}, "heatingElements": all off, "exhaustVent": {"state": "closed"}, "temperatureBulbs": {"mode": "dry", "dry": {"setpoint": {"celsius": 25}}}}, "exit": {"conditions": {"and": {}}}}` makes the oven go `mode: "idle"` with elements and fan off when the previous stage exits. A START sent afterwards is accepted normally.
- **Steam needs the fan at 100.** Top and bottom heat, fan 0, steam 10% was refused by the cloud (`RESPONSE` error, reported by the bridge as `provider_denied`). The same cook with the fan at 100 ran. The app's own interface allows steam only with the fan on high.
- **Element and fan combinations run on the oven** (each confirmed by its echoed stage graph): top and bottom with fan 0 at 350°F; top only with fan 0 at 250 °C (1,600 W); bottom only with fan 33 and with fan 0 at 350°F; top and rear with fan 100 at 400°F; rear with fan 75 and fan 100; rear with 100% steam at 100 °C; rear with 30% steam at 350°F; wet bulb at 60 °C with 100% relative humidity; wet bulb at 30 °C with 70%.
- **Two stages.** A steam stage with a one-minute timer followed by a top-and-bottom stage advanced by itself when the timer completed.
- **What a report leaves out.** `cook.stages` in a report never carries the `description` or `rackPosition` a stage was sent with.
- **A finished timer.** In a cook with no stop stage, `nodes.timer` returns to `{"mode": "idle"}` with no `initial` a few seconds after the countdown completes, and the stage keeps running at its setpoint.
- **A START right after the stop stage.** Once in thirteen tries, a START sent two seconds after a stop stage had switched the oven off was listed in `processedCommandIds` and the oven reported the new `cookId`, but `state.mode` stayed `idle` through four reports over twenty seconds. The other twelve, with delays from half a second to four seconds, started normally.
- **A zero temperature reading.** Six of about 800 captured reports, all six during a cook, carried `nodes.temperatureBulbs.dry.current.celsius: 0` between two ordinary readings a second apart (207.8, 0, 206.35). The wet bulb and every other node in those reports were ordinary.
- **Temperature reading after switch-off.** After a top-and-bottom bake with the fan on low ended in the stop stage, the dry-bulb reading kept climbing with the fan stopped, from 159.7 °C to about 199 °C over two minutes, faster than it had risen under power, then fell slowly. The elements were off; this is heat already in the elements and walls reaching the sensor once the air stops moving.

### V11. Still untested

- `CMD_APO_SET_REPORT_STATE_RATE` and `CMD_APO_SET_REPORT_STATE_RATE_DEFAULT`. They may change the idle reporting interval. The unit of the numbers is unknown, a wrong value could silence or flood the oven's reporting, and the on-demand report in V3 already solves the problem they would address.
- `CMD_APO_SET_PROBE`, `CMD_APO_SET_VENT` and `CMD_APO_SET_LAMP_PREFERENCE`. A cook with a probe target has not been run end to end with the probe plugged in.
- Whether `CMD_APO_UPDATE_COOK_STAGES` can change the bulb mode (dry to wet) of the active stage, or add and remove stages around it, without restarting the cook.
- Whether a START sent while a cook is running replaces that cook.
- `CMD_APO_REQUEST_DIAGNOSTIC` and `CMD_APO_SET_CONFIGURATION` were deliberately not sent: what they do to the appliance is unknown.

## Frames the bridge sends

Every command is one JSON text frame with the same envelope:

```json
{"command": "<NAME>", "requestId": "<uuid-v4>",
 "payload": {"id": "<cookerId>", "type": "<NAME>", "payload": { }}}
```

`requestId` is a new UUID for each frame. It is the id that later appears in `state.processedCommandIds`. `cookerId` is the oven's id, taken from `EVENT_APO_WIFI_LIST`. The inner `payload` is left out for commands that have none.

| Command | Inner payload |
|---|---|
| `CMD_APO_START` | The cook, shown below. |
| `CMD_APO_STOP` | None. |
| `CMD_APO_UPDATE_COOK_STAGES` | `{"stages": [...]}`: the complete stage list of the running cook, each stage in the same form as in a START and carrying the stage id the oven reported. |
| `CMD_APO_SET_TEMPERATURE_BULBS` | `{"mode": "dry", "dry": {"setpoint": {"celsius": 176.66667}}}` |
| `CMD_APO_SET_LAMP` | `{"on": true}` |
| `CMD_APO_START_STAGE` | `{"stageId": "<id of the stage to move to>"}` |
| `CMD_APO_SET_TEMPERATURE_UNIT` | `{"temperatureUnit": "F"}`. The bridge sends it only as the report request described in V3. |

A START for "bake at 350°F for 20 minutes once preheated, then switch off", exactly as `lib/presets.js` builds it:

```json
{
  "command": "CMD_APO_START",
  "requestId": "<uuid-1>",
  "payload": {
    "id": "<cookerId>",
    "type": "CMD_APO_START",
    "payload": {
      "stages": [
        {
          "id": "<uuid-3>",
          "do": {
            "type": "cook",
            "fan": {
              "speed": 0
            },
            "heatingElements": {
              "top": {
                "on": true
              },
              "bottom": {
                "on": true
              },
              "rear": {
                "on": false
              }
            },
            "exhaustVent": {
              "state": "closed"
            },
            "temperatureBulbs": {
              "mode": "dry",
              "dry": {
                "setpoint": {
                  "celsius": 176.66666666666666
                }
              }
            },
            "timer": {
              "initial": 1200,
              "entry": {
                "conditions": {
                  "and": {
                    "nodes.temperatureBulbs.dry.current.celsius": {
                      ">=": 176.66666666666666
                    }
                  }
                }
              }
            }
          },
          "exit": {
            "conditions": {
              "and": {
                "nodes.timer.mode": {
                  "=": "completed"
                }
              }
            }
          },
          "title": "Typed dry stage 1",
          "description": "",
          "rackPosition": 3,
          "entry": {
            "conditions": {
              "and": {
                "nodes.temperatureBulbs.dry.current.celsius": {
                  ">=": 176.66666666666666
                }
              }
            }
          }
        },
        {
          "id": "<uuid-4>",
          "do": {
            "type": "stop",
            "fan": {
              "speed": 0
            },
            "heatingElements": {
              "top": {
                "on": false
              },
              "bottom": {
                "on": false
              },
              "rear": {
                "on": false
              }
            },
            "exhaustVent": {
              "state": "closed"
            },
            "temperatureBulbs": {
              "mode": "dry",
              "dry": {
                "setpoint": {
                  "celsius": 25
                }
              }
            }
          },
          "exit": {
            "conditions": {
              "and": {}
            }
          },
          "title": "Off",
          "description": "",
          "rackPosition": 3
        }
      ],
      "cookId": "<uuid-2>",
      "cookerId": "<cookerId>",
      "cookableId": "",
      "title": "Typed Anova cook",
      "type": "oven_v2",
      "originSource": "android",
      "cookableType": "manual"
    }
  }
}
```

What to notice in it:

- The timer is part of the stage (`do.timer`). It starts when its own `entry` condition is met, and the stage ends on `nodes.timer.mode = completed`.
- The stage's `entry` condition is what makes the oven report the stage as `entering` until it is hot.
- The second stage is the stop stage. It is what "switch off when done" means. Without it the oven keeps holding the temperature after the timer.
- `description` and `rackPosition` are accepted but never come back in the oven's reports.

## Related work

- Anova's developer documentation: https://developer.anovaculinary.com/docs/intro
- [bogd/anova-oven-api](https://github.com/bogd/anova-oven-api) and [mcolyer's notes](https://mcolyer.github.io/anova-oven-api), on the first-generation oven.
- [andr83/hacs-anova-oven](https://github.com/andr83/hacs-anova-oven), a Home Assistant integration.
