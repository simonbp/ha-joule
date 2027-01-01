# Home Assistant Joule Integration (`ha-joule`), patched copy

This is a changed copy of [arcsur/ha-joule](https://github.com/arcsur/ha-joule) 1.0.4. arcsur did the original work. This is not an official release. I tested the changes on one original ChefSteps Joule with firmware 123. The Breville Joule Turbo probably does not work. See [Joule Turbo: testers wanted](#joule-turbo-testers-wanted).

**What this copy adds or changes**

- **Connection:** It uses one connection at a time and recovers faster after a drop. It shows no state until it gets new readings.
- **Stop reason:** Sensors show why and when the last cook stopped. Error notices give the cause when the Joule reports it.
- **Cook times:** After a drop, it reads the cook times from the Joule again.
- **Stop with the button:** Hold the top button for about 2 seconds. A short press does not stop the Joule that I tested. Home Assistant shows a normal stop, not an error.
- **Target temperature:** The temperature of the last cook is the default for the next one. You can change it until the timer ends. A change does not end the timer.
- **Cook time:** The Joule gets the cook time at the start and runs the timer itself. If Home Assistant stops, press **Food added** when it is back. If the Joule refuses the cook time at the start, Home Assistant keeps it until you add food.
- **Power cut:** If the Joule loses power during a cook, it stays off when the power returns. Home Assistant does not start it again. A notice tells you this and, if it is known, how long the power was off. The **Time without power** sensor shows the same time. Check the food before you start again.
- **Restart:** A button restarts the Joule, as if you unplug it for a moment. It does not work during a cook.
- **Last restart:** A sensor shows when the Joule last got power or restarted.
- **Connected:** A sensor shows if Home Assistant can reach the Joule. It is useful for an alert.
- **Pair again:** If the Joule refuses the saved key two times in a row, Home Assistant asks you to pair it again. Your settings stay.
- **Saved Wi-Fi:** A sensor shows how many networks the Joule has saved. `joule.forget_wifi` can erase them. Then you can control the Joule only over Bluetooth. You cannot undo this. To use Wi-Fi again, set it up in the Breville app.
- **Light:** `joule.display_light` shows a color for the time you choose (10 seconds by default). A new color replaces the old one. To end a light early, use `joule.cancel_light` or press the top button once. Then the Joule shows its own light again.
- **Wear counters:** There are nine diagnostic sensors. They are off by default.
- **Failed commands:** If a command does not work, Home Assistant shows an error. A script can then act on it.
- **Automatic timer:** If the timer does not start by itself, Home Assistant tries again. If that also fails, a notice tells you to press **Food added**.
- **Unknown, not off:** When the Joule is off, Home Assistant disconnects after 5 minutes. You can change that time. The status then shows *unknown*, because Home Assistant cannot see the Joule. Controls still work.
- **Device triggers:** The triggers for water ready, cook completed and low water now work.

**Before you use a light**

- Your light covers the Joule's own lights, also a red warning. Be careful with long times. Home Assistant still shows the real status and the errors.
- During a light, the first short press of the top button only ends the light. If you must press the button to confirm a cook, cancel the light first.
- To stop a cook during a light, hold the top button for about 2 seconds. I tested this.

**Known limits**

- This version needs Home Assistant 2026.11 or later.
- I have not seen an automatic low-water stop with this version. Do not rely on it for safety.
- Home Assistant can restart after the timer ends, while the Joule still holds the temperature. Then a "timer finished" automation can run a second time. If it restarts while the Joule waits for food, a "water is ready" automation can also run a second time.
- If Home Assistant stops without a normal shutdown while the timer runs, it can forget the cook time. The timer continues. But you cannot change the target until the timer ends, because that would end the timer.
- The first time that this version sees a Joule that has had power for more than 49 days, the **Last restart** time can be wrong. The clock in the Joule starts again after that time.
- **Time without power** can be about one minute too long. It is unknown if Home Assistant does not know when the cook started. It does not include the time after the power returned.
- While the Joule has no power, Home Assistant sees only a lost connection. It cannot know the cause.
- After the timer ends, the Joule holds the temperature. It does not stop by itself.

The rest of this page is the original description.

[![HACS Custom Component](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/default)
[![GitHub Release](https://img.shields.io/github/v/release/arcsur/ha-joule)](https://github.com/arcsur/ha-joule/releases)
[![License](https://img.shields.io/github/license/arcsur/ha-joule)](LICENSE)

Complete Home Assistant integration for **ChefSteps** and **Breville Joule** sous vide immersion circulators over local Bluetooth Low Energy (BLE), powered by a [changed copy](https://github.com/simonbp/joule-ble/tree/patched) of [`joule-ble`](https://github.com/arcsur/joule-ble).

---

## Supported Hardware

| Model | Status |
|---|---|
| **Original ChefSteps Joule** (`CS10001`, `CS20001`) | Works. I tested one with firmware 123. |
| **Breville Joule Turbo** (`CS30001` in the original project, `BSV600` at Breville) | Not tested. It probably does not work. |

### Joule Turbo: testers wanted

The original project lists the Joule Turbo as supported. I found no report of a test on a real one. This integration sends the same message format to both models. I do not know if a Turbo understands it. I think that it probably does not. I do not have a Turbo.

You can try it. Setup tells you that the Turbo is not tested. Then you can continue or stop. Saved Wi-Fi, light, restart, stop reason, cook times and wear counters work only on the original Joule.

**Be careful:** Put the Turbo in water. Stay next to it during a test. Be ready to stop it by hand.

Do these tests in this order. Stop at the first test that fails.

1. Set up the Turbo. If setup fails, write down the text after "Setup stopped at".
2. Look at the water temperature. Make sure that it shows and changes.
3. Start a cook at a low temperature. Then stop it from Home Assistant.
4. Start a cook again and change the target temperature.
5. Start a cook with a timer.

Then [open an issue](https://github.com/simonbp/ha-joule/issues). Give the test that failed and the firmware version of your Turbo. If setup finished, add the diagnostics file: **Settings > Devices & services > Joule > ⋮ > Download diagnostics**. The Joule part of the file has no address, serial number, key, device name or Wi-Fi name. Home Assistant adds details about your system. Read the file before you share it.

---

## Key Features

- ⚡ **100% Local BLE Control**: Zero cloud dependencies or accounts required.
- 🔍 **Interactive Setup & In-Flow Pairing**: Discovered automatically by Home Assistant's Bluetooth integration with interactive pairing.
- 🌡️ **Thermostat / Climate Control**:
  - Full climate card support with setpoint dials and HVAC modes (`Heat` / `Off`).
  - Target temperature precision of 0.1°C / 0.5°F (Range: 20.0°C – 98.0°C).
- ⏱️ **Intelligent Cook Timers & "Add Food Now" Workflow**:
  - **Preheating Phase**: The circulator brings the water bath up to setpoint temperature.
  - **Add Food Now**: When the target temperature is reached, Joule enters `Add Food Now` (`WAITING_FOR_FOOD`) and beeps/alerts.
  - **Food Added Confirmation**: Tap the **Food Added (Start Timer)** button in Home Assistant (or press the button on the Joule) to start the cook timer.
  - **Auto-start Timer Option**: Toggle the `Auto-start Timer when at Temp` switch to automatically advance from preheating to active cook timer as soon as water is up to temperature.
  - **Live UI Countdown**: Dedicated `Cook Finish Time` timestamp sensor renders automatic live countdowns (`in 45 minutes`) on dashboards.
- 📊 **Telemetry & Diagnostic Suite**:
  - Water Bath Temperature
  - Heater Temperature & Power PWM (%)
  - Internal Electronics / Board PCB Temperatures (Upper & Lower)
  - Motor Speed (RPM)
  - Fault Detection (Low Water Level & Motor Stalls)
- 🔔 **Native Device Automations & Triggers**:
  - Trigger when water reaches target temperature (`water_at_temperature`).
  - Trigger when cook timer completes (`cook_completed`).
  - Trigger when low water is detected (`low_water_detected`).
- 🔋 **Smart BLE Connection Lifecycle**: Keeps an active, low-latency telemetry connection while cooking, and cleanly disconnects after an idle timeout to conserve Bluetooth adapter / proxy bandwidth.

---

## Exposed Entities

| Platform | Entity Name | Description |
| :--- | :--- | :--- |
| **Climate** | `climate.<name>_circulator` | Main dial for target temperature and start / stop. The highest temperature is what the Joule allows where you are. |
| **Sensor** | `sensor.<name>_water_temperature` | Live water temperature (°C). |
| **Sensor** | `sensor.<name>_cook_status` | Status: `Idle`, `Preheating`, `Add Food Now`, `Cooking`, `Ready to Remove`, `Error`. |
| **Sensor** | `sensor.<name>_cook_finish_time` | Timestamp sensor for live countdown timer. |
| **Sensor** | `sensor.<name>_time_remaining` | Cook time remaining in seconds. |
| **Sensor** *(Diag)* | `sensor.<name>_heater_temperature` | Internal heater thermistor temperature. |
| **Sensor** *(Diag)* | `sensor.<name>_heater_power` | Heater PWM output percentage (0–100%). |
| **Sensor** *(Diag)* | `sensor.<name>_motor_rpm` | Impeller motor speed in RPM. |
| **Sensor** *(Diag)* | `sensor.<name>_upper_board_temperature` | Upper PCB microcontroller temperature. |
| **Sensor** *(Diag)* | `sensor.<name>_lower_board_temperature` | Lower PCB thermistor temperature. |
| **Sensor** *(Diag)* | `sensor.<name>_error_severity` | Error state (`Normal`, `Soft Fault`, `Hardware Failure`). |
| **Sensor** *(Diag)* | `sensor.<name>_last_restart` | When the Joule last got power or restarted. Original Joule only. |
| **Sensor** *(Diag)* | `sensor.<name>_time_without_power` | How long the power was off, if that ended the last cook. Original Joule only. |
| **Sensor** *(Diag)* | `sensor.<name>_signal_strength` | Bluetooth signal strength. Off by default. Unknown if the last signal is older than 5 minutes. |
| **Sensor** *(Diag)* | `sensor.<name>_air_pressure` | Air pressure, if the Joule sends it. Off by default. Original Joule only. |
| **Binary Sensor** *(Diag)* | `binary_sensor.<name>_connected` | On when Home Assistant can reach the Joule. |
| **Binary Sensor** | `binary_sensor.<name>_heating` | Active when heater is warming water. |
| **Binary Sensor** | `binary_sensor.<name>_low_water_level` | Warning when water level is below minimum intake. |
| **Binary Sensor** | `binary_sensor.<name>_motor_fault` | Warning if circulator motor is stalled or blocked. |
| **Button** | `button.<name>_food_added` | Confirms food dropped and starts cook timer. |
| **Button** | `button.<name>_identify_device` | Flashes indicator LED and beeps circulator. |
| **Button** | `button.<name>_clear_error` | Clears soft errors / faults. |
| **Button** | `button.<name>_restart` | Restarts the Joule. Not during a cook. Original Joule only. |
| **Number** | `number.<name>_target_cook_time` | Desired cook timer duration in minutes. |
| **Number** | `number.<name>_holding_temperature` | Temperature to hold after the timer. Original Joule only. |
| **Select** | `select.<name>_after_the_timer` | Keep cooking, or hold another temperature. Choose it before the start. It goes back to "Keep cooking" when the cook ends. Original Joule only. |
| **Text** *(Config)* | `text.<name>_joule_name` | The name saved in the Joule, up to 10 characters. A change also renames the device here. Original Joule only. |
| **Switch** | `switch.<name>_auto_start_timer_when_at_temp` | Automatically start cook timer once water reaches temp. |

---

## Custom Services

### `joule.start_cook`
Starts a cook with a temperature and a cook time. With `holding_temperature`, an original Joule changes to that temperature when the timer ends. An original Joule can't wait before it heats, so the action refuses `delayed_start`. Neither is tested on a Joule Turbo.

```yaml
service: joule.start_cook
data:
  target_temperature: 54.5
  cook_time: 90 # minutes
```

### `joule.drop_food`
Confirms food has been added and advances from preheating to active cooking.

```yaml
service: joule.drop_food
```

---

## Automation Example: Add Food Notification

```yaml
alias: "Joule: Water Up to Temperature Notification"
trigger:
  - platform: device
    domain: joule
    device_id: YOUR_JOULE_DEVICE_ID
    type: water_at_temperature
action:
  - service: notify.notify
    data:
      title: "Joule Sous Vide"
      message: "Water is at {{ trigger.event.data.target_temp_c }}°C! Drop your food and press Food Added."
      data:
        actions:
          - action: "JOULE_FOOD_ADDED"
            title: "Food Added"
```

---

## Installation

### Via HACS (Recommended)

1. Open **HACS** > **Integrations** > **Custom repositories**.
2. Add repository URL: `https://github.com/simonbp/ha-joule` with category **Integration**.
3. Click **Download**, then restart Home Assistant.

### Manual Installation

1. Download the latest release `.zip` from GitHub.
2. Extract the `custom_components/joule/` folder into `<config>/custom_components/joule/`.
3. Restart Home Assistant.
