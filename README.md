# anova-oven-bridge

Control an Anova Precision Oven 2.0 from a terminal, a script, Home Assistant or an AI assistant. Every command comes back with a plain-text answer that says what the oven itself confirmed.

This is an unofficial project. It is not affiliated with or endorsed by Anova.

## Why it exists

It was built so that a blind cook could run this oven without sight. Nothing here needs a screen: you type a command, or an assistant types it for you, and you get one line of text back that a screen reader, a braille display or a voice assistant can read. "Bake at 350 for 20 minutes, then switch off" is one command. So is "make it 375", "ten more minutes" and "is it preheated yet".

Getting there took a lot of measuring on a real oven, because several of the oven's own commands do not behave the way their names suggest. The findings are written down in [docs/protocol.md](docs/protocol.md) so nobody has to repeat that work.

## What it does

- Starts a cook by style: bake, convection, broil, bottom, air-fry, steam, steam-bake, sous-vide, proof, dehydrate, keep-warm. All eleven were run on a real oven.
- Takes a temperature in Fahrenheit or Celsius, an optional timer, steam level, probe target, fan speed and heating elements, and up to five steps in one cook.
- Changes a running cook without stopping it: temperature, steam, fan, heating elements, and whether the oven switches off or holds its temperature at the end.
- Sets the timer, or adds time to it, in any situation: a cook with no timer, a timer still waiting for preheat, a timer that is counting, and a timer that has already finished.
- Switches the door light, and stops the oven.
- Reports status in display terms: temperature in both units, target, whether it is preheated, time left, steam, fan, door, water tank, and what happens when the cook ends.
- Fills in whatever a request leaves out, and resolves combinations the oven would refuse, instead of failing. Each such change is listed in the answer. For example, the oven refuses steam unless its fan is on high, so the bridge raises the fan and says so. Steam at 0 percent is plain dry heat and never asks for water.
- Confirms every command against the oven's own report. An answer is `confirmed`, `rejected` (with the reason) or `outcome_unknown`. It never says "done" on the strength of a network reply alone.
- Optionally publishes the oven's state to Home Assistant and offers Home Assistant scripts for cooking, adjusting, timing, the light and stop.

## What you need

- An Anova Precision Oven 2.0. The first-generation oven uses a different format and is not supported.
- An Anova account that signs in with an email address and a password.
- A Personal Access Token from the Anova Oven app. Anova's instructions are at https://developer.anovaculinary.com/docs/devices/wifi/personal-access-tokens
- A computer that stays on, with Node.js 22 or later and Python 3.9 or later. It was developed and tested on Linux. macOS has not been tried. Windows is not supported, because the sign-in storage relies on POSIX file permissions.
- An internet connection. The oven has no local control interface; everything goes through Anova's cloud.

There are no packages to install. The bridge uses only what ships with Node.js.

## Setup

1. Get the code.

   ```sh
   git clone https://github.com/sinabahram/anova-oven-bridge.git
   cd anova-oven-bridge
   ```

2. Create the settings file.

   ```sh
   mkdir -p ~/.config/anova-oven-bridge
   cp examples/anova.env.example ~/.config/anova-oven-bridge/anova.env
   chmod 600 ~/.config/anova-oven-bridge/anova.env
   ```

3. Open `~/.config/anova-oven-bridge/anova.env` in an editor and fill in two values:
   - `ANOVA_PAT`: your Personal Access Token.
   - `ANOVA_BRIDGE_COMMAND_TOKEN`: a long random secret of your own. This command prints one:

     ```sh
     node -e "console.log(require('node:crypto').randomBytes(32).toString('hex'))"
     ```

4. Sign in to your Anova account once.

   ```sh
   bin/anova-oven-auth-enroll
   ```

   It asks for your Anova email and password. The password is not echoed and is not stored. Only a refresh token is kept, in `~/.config/anova-oven-bridge/auth/refresh-token.json`, readable only by you.

5. Start the bridge and leave it running.

   ```sh
   bin/anova-oven-bridge
   ```

   To run it as a service that starts by itself, see [examples/systemd/anova-oven-bridge.service](examples/systemd/anova-oven-bridge.service).

6. In another terminal, ask the oven how it is.

   ```sh
   bin/anova-oven-control status
   ```

The bridge finds the oven on your account by itself. If the account has more than one Precision Oven 2.0, it uses the first one the cloud lists.

### Updating

```sh
git pull
```

Then restart the bridge. Settings and the sign-in are kept outside the repository, so an update does not touch them.

### Keeping settings somewhere else

Every path has a default under your home directory and a setting that overrides it. Set these in the environment of the bridge and of the command line tool, not in the settings file:

- `ANOVA_OVEN_ENV_FILE`: the settings file, in place of `~/.config/anova-oven-bridge/anova.env`.
- `ANOVA_BRIDGE_STATE_DIR`: the folder for `status.json`, in place of `~/.local/share/anova-oven-bridge`. The bridge writes it and the command line tool reads it, so give both the same value.
- `ANOVA_APP_REFRESH_TOKEN_FILE`: where the bridge reads the sign-in credential. The sign-in command always writes to the default place; move the file afterwards if you keep it elsewhere.
- `ANOVA_HISTORY_ENV_FILE`: a different file to read `HASS_URL` and `HASS_TOKEN` from, used only by `anova-oven-control history`.

A value that is already in the environment wins over the settings file, so a service manager can supply any setting itself.

## Using it

Each command prints one line of JSON. The exit code is 0 when the oven confirmed it and non-zero otherwise.

Start a cook:

```sh
bin/anova-oven-control start --style bake --temperature 350F
bin/anova-oven-control start --style bake --temperature 350F --minutes 20 --when-done off
bin/anova-oven-control start --style steam --minutes 12 --when-done off
bin/anova-oven-control start --style air-fry --temperature 400F
bin/anova-oven-control start --style convection --temperature 325F --probe 145F --when-done off
bin/anova-oven-control start --style steam --minutes 10 --then --style convection --temperature 425F --minutes 25 --when-done off
```

Change the running cook:

```sh
bin/anova-oven-control adjust --temperature 375F
bin/anova-oven-control adjust --steam 20
bin/anova-oven-control adjust --fan high --elements rear
bin/anova-oven-control set-timer --minutes 15
bin/anova-oven-control set-timer --minutes 10 --when-done off
bin/anova-oven-control add-time --minutes 5
bin/anova-oven-control adjust --when-done hold
bin/anova-oven-control light on
```

`set-timer` says how long the cook has left from now. `add-time` adds to whatever is left, which is what "five more minutes" means.

Stop, and look:

```sh
bin/anova-oven-control stop
bin/anova-oven-control status
bin/anova-oven-control styles
```

`anova-oven-control help` prints every option. `compile` takes the same options as `start`, checks them and prints the cook it would send, without contacting anything.

### Reading the answers

A status answer for an idle oven looks like this:

```json
{"operation":"status","read_only":true,"fresh":true,"mode":"idle","door":"closed","connectivity":"connected","readout":{"mode":"idle","display_unit":"F","temperature":{"c":56,"f":133},"timer":{"mode":"idle","remaining_seconds":null,"initial_seconds":null},"door":"closed","door_light":"off","water":"ok"}}
```

(Some fields are left out here.) `readout` is the part meant for people. While a cook is running it also has `cook`, with the target, `at_temperature`, the stage, heating elements, fan, steam, the timer and `when_done`.

A command answer has `state` and `reason`:

- `confirmed`: the oven reported the change. For a START that means the oven is in cook mode with exactly the stages that were sent.
- `rejected`: nothing was sent, or the oven's cloud refused it. `reason` names why, for example `door_open`, `fresh_water_unavailable`, `cook_not_active`, `temperature_out_of_range`.
- `outcome_unknown`: the command went out but the oven did not report the expected result in time. Run `status` to see what the oven is actually doing before sending anything again.

When the bridge changed something on your behalf, the answer lists it under `adjusted`, for example `fan_set_to_100_for_steam`.

### How a timed cook ends

Left alone, the oven keeps holding its temperature after a timer or probe target is reached. `--when-done off` makes it switch its heat and fan off instead. `--when-done hold` is the same as leaving the option out. You can change this on a running cook with `adjust --when-done off` or `adjust --when-done hold`. A cook with no timer and no probe target runs until you stop it.

## Things the oven does that are worth knowing

All of these were measured; details are in [docs/protocol.md](docs/protocol.md).

- Steam needs the fan on high. The oven's cloud refuses any other combination.
- A timer set at the start counts from when the oven reaches temperature, unless you pass `--timer-start immediately`. A timer given at the start must be at least one minute.
- The door light is dependable only during a cook. On an idle oven it may come on late or not at all, and it switches itself off after about a minute.
- After a cook ends, the temperature reading can keep climbing for a couple of minutes even though the heat is off. With the fan stopped, heat stored in the elements and walls reaches the sensor.
- An idle oven reports only about every four minutes. `status` asks it for a fresh reading, which takes under a second.
- Switching a running cook between dry heat and sous-vide mode needs a stop and a new start.

## Home Assistant

Optional. See [docs/home-assistant.md](docs/home-assistant.md). In short: add `HASS_URL` and `HASS_TOKEN` to the settings file and the bridge publishes the oven's state as `sensor.kitchen_anova_oven_*` entities; copy the two files in [examples/home-assistant](examples/home-assistant) into your packages folder to get scripts for cook, adjust, timer, light and stop.

## AI assistants and voice

An assistant that can run commands on the machine where the bridge lives can drive the oven with `anova-oven-control` alone. [examples/assistant-instructions.md](examples/assistant-instructions.md) is a set of instructions to give such an assistant, based on what went wrong before the instructions existed.

## HTTP interface

The command line tool talks to the bridge over a small HTTP interface that other programs can use too. See [docs/http-api.md](docs/http-api.md).

## Camera

Optional, and less tested than everything else. While a cook is running, the bridge can serve the oven's camera at `/v1/camera/snapshot` and `/v1/camera/stream`, to the address in `ANOVA_BRIDGE_HA_SOURCE` only. It needs a Python environment with the packages pinned in `requirements/anova-camera.lock`, named in `ANOVA_CAMERA_PYTHON`. If the Anova account has no camera access the bridge reports `subscription_required`.

## Safety and limits

- This starts a heating appliance remotely. Whoever can reach the bridge's HTTP port with the command token can start your oven. Keep the token secret, keep the settings file private, and leave the bridge on `127.0.0.1` unless you need Home Assistant on another machine to reach it. It has no encryption of its own; do not expose it to the internet.
- The bridge checks what the oven reports, such as an open door or an empty water tank when steam is asked for. It cannot see what is inside the oven.
- It depends on Anova's cloud and on parts of it that Anova has not documented. Anova can change those at any time, and a change could break this project without warning.
- It was measured on one oven, firmware `11_239_1.4.10_01.01.32`. Other firmware may differ.
- A cook with a probe target has automated tests but has not been run with a probe plugged in.
- It is provided as is, with no warranty. See [LICENSE](LICENSE).

## Tests

```sh
python3 -m pip install pytest
python3 -m pytest tests -q
```

The tests need Node.js on the PATH. They drive the real Node.js code against synthetic oven reports. They never contact Anova or an oven, and they run with a temporary home directory, so they cannot touch your settings or a running bridge.

## Related work

- Anova's developer documentation: https://developer.anovaculinary.com/docs/intro
- [bogd/anova-oven-api](https://github.com/bogd/anova-oven-api) and [mcolyer's notes](https://mcolyer.github.io/anova-oven-api), which document the first-generation oven.
- [andr83/hacs-anova-oven](https://github.com/andr83/hacs-anova-oven), a Home Assistant integration with sensors and start and stop services.

## License

MIT. See [LICENSE](LICENSE).
