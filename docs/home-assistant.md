# Home Assistant

Home Assistant is optional. The bridge works without it.

## The oven's state as entities

Add these to `~/.config/anova-oven-bridge/anova.env` and restart the bridge:

```
HASS_URL=http://homeassistant.local:8123
HASS_TOKEN=<a Home Assistant long-lived access token>
```

The bridge then writes the oven's state to Home Assistant through its REST interface, whenever something changes and at least once a minute. The entities are listed at the end of this page. They are states set from outside, not a Home Assistant integration: they have no device page, and after a Home Assistant restart they reappear when the bridge next publishes.

`binary_sensor.kitchen_anova_oven_data_fresh` says whether the readings are current. An idle oven reports only about every four minutes, so use this entity, not the age of a reading, to decide whether to trust the others.

## Scripts that control the oven

If Home Assistant runs on a different machine from the bridge, set these in `anova.env` and restart the bridge:

```
ANOVA_BRIDGE_HTTP_BIND=<the bridge machine's own address on your network>
ANOVA_BRIDGE_HA_SOURCE=<Home Assistant's address>
```

Then, in Home Assistant:

1. Make sure `configuration.yaml` loads packages:

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```

2. Copy `examples/home-assistant/anova_oven_stop.yaml` and `examples/home-assistant/anova_oven_controls.yaml` into the `packages` folder, and replace `BRIDGE_ADDRESS` in both with the bridge's address.

3. Add the token to `secrets.yaml`. The value is the word `Bearer`, a space, and the bridge's `ANOVA_BRIDGE_COMMAND_TOKEN`:

   ```yaml
   anova_oven_bridge_bearer: "Bearer <your command token>"
   ```

4. Check the configuration and restart Home Assistant, or reload scripts and REST commands.

You then have:

- `script.anova_oven_cook`: fields `style`, `temperature`, `unit`, `minutes`, `steam`, `when_done`.
- `script.anova_oven_adjust`: fields `temperature`, `unit`, `steam`, `fan`, `elements`, `when_done`. Give only what should change.
- `script.anova_oven_set_timer`: fields `minutes`, `add`, `when_done`. With `add: true` the minutes are added to the time left instead of replacing it.
- `script.anova_oven_light`: field `on`.
- `script.anova_oven_stop`.

Each script waits for the oven and returns a receipt with `state` (`confirmed`, `rejected` or `outcome_unknown`) and `reason`. Call a script with a response variable to use the receipt in an automation.

In `script.anova_oven_cook`, `when_done` defaults to `off`: a timed cook started from Home Assistant switches the oven off at the end unless you pass `hold`.

A note on YAML: an unquoted `off` in a service call is read as the boolean false. The scripts accept that for `when_done`, but quoting it as `"off"` is clearer.

## Entities the bridge publishes

- `sensor.kitchen_anova_oven_current_temperature`
- `sensor.kitchen_anova_oven_target_temperature`
- `sensor.kitchen_anova_oven_mode`
- `sensor.kitchen_anova_oven_cook_stage`
- `sensor.kitchen_anova_oven_door_state`
- `sensor.kitchen_anova_oven_timer`
- `sensor.kitchen_anova_oven_connectivity`
- `sensor.kitchen_anova_oven_dry_temperature`
- `sensor.kitchen_anova_oven_wet_temperature`
- `sensor.kitchen_anova_oven_display_temperature`
- `binary_sensor.kitchen_anova_oven_probe_connected`
- `sensor.kitchen_anova_oven_probe_temperature`
- `sensor.kitchen_anova_oven_steam`
- `sensor.kitchen_anova_oven_element_power`
- `sensor.kitchen_anova_oven_fan`
- `sensor.kitchen_anova_oven_water_tanks`
- `sensor.kitchen_anova_oven_lamps`
- `sensor.kitchen_anova_oven_cook_session`
- `sensor.kitchen_anova_oven_device_information`
- `binary_sensor.kitchen_anova_oven_data_fresh`
- `binary_sensor.kitchen_anova_oven_stop_available`
- `sensor.kitchen_anova_oven_last_command`
- `binary_sensor.kitchen_anova_oven_door_open`
- `binary_sensor.kitchen_anova_oven_app_control_available`
- `sensor.kitchen_anova_oven_authentication`
- `sensor.kitchen_anova_oven_active_stage`
- `binary_sensor.kitchen_anova_oven_camera_streaming`
