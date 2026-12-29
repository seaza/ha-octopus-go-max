# Home Assistant: Intelligent Octopus Go Max and Happy Hours

Home Assistant packages that coordinate electric vehicle charging with a house battery on **Intelligent Octopus Go Max**, including **Octopus Happy Hours** and reconciled billing. EV1 is the primary car; EV2 is optional and disabled by default.

This is a sanitised copy of a working home installation. It still refers to some sensors and planner services from that home, listed under [External dependencies](#external-dependencies). Review and adapt those before enabling control. Some entity names retain the historical `agile_` prefix.

## What it does

- **One-hour Ready-By slot steering.** Octopus still plans the charging dispatches. Between 05:30 and 23:30, Home Assistant moves the Octopus Ready-By time in one-hour steps to request cheap bonus slots when the car or house battery needs them. Steering writes the Octopus charge target as 100% to trigger slots; a separate Home Assistant target and Leave-By time determine how much charge the car actually needs. It yields if you change the Ready-By time or target yourself in the Octopus app.
- **Dynamic amp steering.** Changes charging current to spread the car's energy across more cheap half-hours. The six-hour allowance runs from midday to midday. Octopus plans on a 32 A basis, while the controller lowers current to stretch charging and raises it when needed to reach the car's target by Leave-By. If the house battery can cover the house until 23:30, capacity can be held for the following morning.
- **Overnight handover and handback.** From 23:30 to 05:30, neither slot steering nor amp steering runs. If the car cannot otherwise reach its target by Leave-By, Home Assistant turns Octopus smart charging off and charges at full rate. At 05:30 it stops any manual charge and turns Octopus smart charging back on in every case. The house battery keeps its own overnight off-peak schedule; these packages do not schedule a default 05:30 battery charge.
- **House battery cover planning and bonus-slot arming.** Estimates the cheap half-hours needed to carry the house to 23:30 near the battery floor. A bonus half-hour counts as cheap for the house only when a car charges during an Octopus SMART dispatch, confirmed by charger power. Confirmed windows request a fresh battery plan so the battery can charge during that slot.
- **Octopus Happy Hours.** Ranks offered Happy Hours against battery, household and EV demand and the available tokens, with optional automatic booking. On Go Max, booking avoids the overnight cheap window and planned Octopus bonus dispatches. During a booked hour, cars at home can be handed to local EV charging control, then returned to Octopus afterwards.
- **Reconciled billing display.** Fetches Octopus half-hourly cost data, retains provider revisions and exposes cost sensors for dashboards.

All times are UK local time (`Europe/London`).

## Files

| File | Purpose |
| --- | --- |
| `packages/energy_import_tariff.yaml` | Tariff selector (`input_select.energy_import_tariff`) and rate-feed refresh automations. |
| `packages/go_max_shared_helpers.yaml` | Shared input helpers, phone notification script, Tesla command permission sensor, and portable command-logging and stop-charging scripts. |
| `packages/evplan_fleet.yaml` | Switch indicating whether the second car is present (`input_boolean.evplan_ev2_present`). |
| `packages/evplan_wall_connectors.yaml` | Maps each Wall Connector's power to the car plugged into it using the reported VIN. |
| `packages/evplan_dispatch_steering.yaml` | Main Ready-By slot steering, slot maximisation, dry-run suggestions and yielding to manual changes. |
| `packages/evplan_battery_cover.yaml` | House-battery cover plan for evening and morning cheap slots. |
| `packages/evplan_bonus_battery_arm.yaml` | Battery charge windows for confirmed bonus slots, battery replanning requests and low-battery alerts. |
| `packages/evplan_amp_controller.yaml` | Dynamic EV charging-current controller. |
| `packages/evplan_octopus_confirm.yaml` | Reports confirmation status for Octopus preferences and snapshots the overnight target at 22:30. |
| `packages/evplan_overnight_handover.yaml` | 23:30 overnight manual charging and 05:30 handback to Octopus, including emergency handback. |
| `packages/evplan_overnight_schedule.yaml` | One-time Tesla schedule backstop for overnight charging and its 05:30 cleanup. |
| `packages/evplan_overnight_display.yaml` | Read-only display of the overnight charging plan. |
| `packages/iog_ev_handover.yaml` | Octopus preference writes, control ownership between Octopus and Home Assistant, and missed-dispatch alerts. |
| `packages/iog_grid_aware_battery.yaml` | Determines when the house battery may treat electricity as cheap and calculates reserves for Saving Sessions. |
| `packages/iog_octopus_dispatch_feed.yaml` | Reloads the Octopus integration if dispatch data becomes stale. |
| `packages/iog_shared_ev_allowance_metered.yaml` | Sensor for measured shared smart-charging time since midday. |
| `packages/octopus_happy_hours.yaml` | Happy Hours selector, booking and rescheduling automations, appliance settings and watchdog. |
| `packages/octopus_happy_hours_gomax.yaml` | Hands EVs to local control for a booked Go Max Happy Hour and restores previous control afterwards. |
| `packages/octopus_billing_reconciliation.yaml` | Enables the billing reconciliation sensor. |
| `packages/octopus_reconciled_cost_display.yaml` | Reporting-only cost entities for dashboards. |
| `scripts/agile_shared_ev_allowance.py` | Self-contained reader of the Home Assistant SQLite recorder database; counts the time when one or both cars charge during Octopus dispatches. |
| `scripts/agile_happy_hours.py` | Happy Hours recommendation and booking executor. |
| `scripts/agile_happy_hours_ev.py` | Happy Hours EV allocation. |
| `scripts/agile_happy_hours_generation.py` | Loads and revalidates the planning snapshot used for Happy Hours. |
| `scripts/agile_happy_hours_tokens.py` | Happy Hours token pricing and budgeting. |
| `scripts/home_assistant_access.py` | Reads a Home Assistant access token from a local private file or environment variable. |
| `custom_components/octopus_billing_reconciliation/` | Custom integration that retrieves and reports reconciled Octopus costs. |
| `custom_components/agile_tesla_current/` | Tesla Fleet service for requesting 32 A charging. |
| `custom_components/evplan_tesla_schedule/` | Tesla Fleet services for adding and removing one-time charging schedules. |

## Prerequisites

- **Home Assistant** with packages enabled, the recorder using SQLite for the allowance script, and Python 3 available to Home Assistant. Set the time zone to `Europe/London`.
- **[BottlecapDave Octopus Energy](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy)** configured for your Intelligent Octopus Go Max tariff and each car. Enable the intelligent dispatch, target time, charge target and smart charging entities, the dispatch-data diagnostic sensor, and the Octoplus events and Happy Hours token entities if using Happy Hours.
- **An EV integration.** The original setup uses Home Assistant **Tesla Fleet**, with command permissions, and Tesla Wall Connector data for per-connector power and VINs. The bundled Tesla services depend on Tesla Fleet internals. For another EV integration, remap the vehicle entities and replace or omit the two Tesla custom services and the Tesla schedule backstop.
- **GivTCP** or another battery inverter integration that provides equivalent battery state, power and charging entities. Map the `givtcp_` entities to your inverter.
- Optionally, the **Home Assistant mobile app** for push notifications.

## Placeholders

Replace these across `packages/`, `scripts/` and `custom_components/`. Entity IDs must be lowercase.

| Placeholder | Replace with |
| --- | --- |
| `YOUR_EV1_VIN` | Uppercase VIN of the first car. |
| `YOUR_EV2_VIN` | Uppercase VIN of the second car. Use a distinct unused value if you only have one car. |
| `your_octopus_ev1_device_id` | First car's Octopus intelligent device ID, as it appears in Octopus Energy entity IDs (hyphens become underscores). |
| `your_octopus_ev2_device_id` | Second car's Octopus intelligent device ID, in the same form. |
| `your_ev2_legacy_device_id` | Prefix of the second car's status entity; alternatively replace the whole `binary_sensor.your_ev2_legacy_device_id_status` entity with your car's status sensor. |
| `your_legacy_octopus_device_1`, `your_legacy_octopus_device_2` | Old Octopus device identifiers to ignore if stale. You can leave these unused or remove them from the list in `packages/iog_ev_handover.yaml`. |
| `your_octopus_config_entry_id` | Config entry ID of your Octopus Energy integration, used to reload it when dispatch data is stale. |
| `A-YOURACCOUNT` | Your Octopus account number, for example `A-` followed by the account characters. |
| `a_youraccount` | Your Octopus account number in lowercase, with the hyphen replaced by an underscore. |
| `your_meter_serial` | Electricity import meter serial, lowercase. |
| `your_import_mpan` | Electricity import MPAN. |
| `your_inverter_serial` | GivTCP inverter serial, lowercase. |
| `notify.mobile_app_your_phone` | Your Home Assistant mobile app notification action. |

Then map the vehicle and charger entities. EV1 entities generally start with `ev1_`, such as `sensor.ev1_battery_level`, `number.ev1_charge_current` and `switch.ev1_charge`. EV2 uses generic names such as `sensor.battery_level`, `number.charge_current` and `switch.charge`. Map the corresponding entities in both the YAML and the `VEHICLES` dictionaries of the two Tesla custom components. Also check `device_tracker.ev1_location`, `device_tracker.ev1_unifi`, `device_tracker.ev2_unifi`, `device_tracker.location`, and the two Wall Connectors (`sensor.wall_connector_power`, `sensor.wall_connector_vehicle` and their `_2` counterparts).

For billing, set `FIRST_DAY` and `TARIFF_PREFIX` in `custom_components/octopus_billing_reconciliation/provider.py`, and `BACKFILL` in `reporting.py`, to the start date and product prefix of your Go Max tariff. The billing integration reads Octopus credentials from your local Octopus Energy config entry at runtime.

## Installation and safe rollout

1. **Back up Home Assistant** and customise a local copy. Do not commit your customised personal identifiers or tokens to a public repository.
2. Copy the contents of `packages/` to `/config/packages/`, `scripts/` to `/config/scripts/`, and the folders in `custom_components/` to `/config/custom_components/`. Merge with your existing `configuration.yaml`, or add:

   ```yaml
   homeassistant:
     time_zone: Europe/London
     packages: !include_dir_named packages

   agile_tesla_current:
   evplan_tesla_schedule:
   ```

   If you already use packages, add these files to your existing packages directory instead of adding a second packages entry.
3. If installing Happy Hours, create a long-lived access token in your Home Assistant user profile and save it to `/config/ha_go_max_token`, readable only by the user running Home Assistant (`chmod 600`). Adjust `AGILE_HA_URL` in `packages/octopus_happy_hours.yaml` to your Home Assistant address. Happy Hours also requires the planner adapters described below; omit the two Happy Hours packages until those are available.
4. Run **Settings → Developer tools → Check configuration** (or `ha core check`). Restart once to load the new packages and custom integrations.
5. **Keep control disabled initially.** Confirm these master switches are off:
   - `input_boolean.evplan_steer_enabled`
   - `input_boolean.evplan_slot_max_enabled`
   - `input_boolean.evplan_amp_enabled`
   - `input_boolean.evplan_amp_gomax_agreed`
   - `input_boolean.evplan_handover_enabled`
   - `input_boolean.evplan_backstop_enabled`
   - `input_boolean.evplan_bonus_arm_enabled`
   - `input_boolean.iog_ev_preference_write_enabled`
   - `input_boolean.agile_energy_live_mode`
   - `input_boolean.agile_happy_hours_auto_booking`

   Turn on `input_boolean.evplan_steer_dry_run`. The first-boot steering defaults also turn dry run on. In this public copy, the Octopus preference-write switch no longer forces itself on at startup. The Happy Hours EV handover starts whenever a booked hour is detected, so disable `automation.go_max_happy_hour_hand_evs_to_agile_control_for_booked_hour` and `automation.go_max_happy_hour_return_evs_to_octopus_after_booked_hour` until you are ready to test that handover.
6. Turn on `input_boolean.agile_control_paused` while checking the installation. Set `input_select.energy_import_tariff` to **Intelligent Go Max**. Set each car's Leave-By time and target in `input_datetime.evplan_ev1_leave_by` and `input_number.evplan_ev1_leave_target` (and the EV2 equivalents if used), battery capacities, charger power and electrical limits. Verify all mapped entities show current values.
7. **Observe a dry run.** Turn off `input_boolean.agile_control_paused`, enable steering with dry run still on, and inspect `input_text.evplan_steer_suggestion`, `sensor.evplan_cover_plan`, Octopus planned dispatches and the Home Assistant logs. Dry run applies to slot steering only; leave the other masters off.
8. **Enable one feature at a time**, watching a full charging cycle before moving on: turn on the Octopus-managed flag for the car (`input_boolean.iog_octopus_managed_ev1`) and `input_boolean.iog_ev_preference_write_enabled`, then turn off steering dry run. Next enable amp control with both amp switches, then the overnight handover, the schedule backstop and battery arming as needed.
9. Leave Happy Hours automatic booking off until its recommendations look correct and your planner adapter supplies valid snapshots.

To stop control, turn off the master switches. Check that each car's Octopus smart charging is on and that no leftover charging schedule remains. Turning off the overnight handover master hands the cars back.

## External dependencies

The original installation had a larger household energy planner that is not included here. Supply equivalent entities or adapt the templates:

- **Rate and forecast feeds:** `sensor.agile_import_rates_projected_feed` is the main projected import-price feed. Also referenced are `sensor.agile_export_rates_projected_feed`, `sensor.agile_household_load_forecast_profile`, `sensor.agile_household_load_actual_today`, `sensor.agile_solar_forecast_profile`, `sensor.agile_battery_solar_recovery_time`, battery capacity, floor, power-limit and target sensors (`sensor.agile_battery_*`), and `sensor.agile_battery_slot_plan_feed`.
- **EV context:** `binary_sensor.agile_ev_home_charge_context`, per-car slot commitment sensors, energy-needed sensors, next Ready-By sensors and persistent battery state sensors. The original installation populated cached car values and last-home helpers from its other automations; provide equivalent updates for fallback behaviour when a car sleeps.
- **Battery controller:** The included packages calculate windows and request planning. The original battery controller consumed `binary_sensor.evplan_bonus_charge_window_now` and related entities and wrote to the inverter. `shell_command.agile_generation_request` asked that planner to run again. Connect these signals to your own inverter control or battery planner.
- **Happy Hours:** `scripts/agile_happy_hours_ev.py` imports `agile_battery_slot_plan`, `agile_ev_joint` and `agile_joint_optimizer`. `scripts/agile_happy_hours_generation.py` imports `agile_generation_store`, `agile_heating_plan`, `agile_heating_value` and `agile_ev_immediate`. Provide compatible adapters before enabling that package. `scripts/agile_happy_hours_tokens.py` is independent. The Go Max Happy Hour handover also enables the original installation's local EV charging automations (the `autos` list in `packages/octopus_happy_hours_gomax.yaml`); replace that list with your own automations that wake, start and stop charging during free hours.
- **Saving Sessions:** `binary_sensor.agile_savings_session_power_down_active` is an optional signal from separate Saving Sessions automations.
- **Hot water, heating and appliances:** Hot-water, heating, dishwasher and tumble-dryer sensors are used mainly by Happy Hours demand estimates.
- **Cost history:** Dashboard cost entities also read earlier daily, weekly, monthly and yearly import, export and standing-charge sensors. The reconciled billing integration itself is included.

Recorder-based scripts expect the default database at `/config/home-assistant_v2.db`. For a different SQLite location, set `AGILE_RECORDER_DB` for the allowance script and review the billing integration's database paths.

## License

[MIT](LICENSE). This project is not affiliated with Octopus Energy, Tesla or GivEnergy. Tariff rules can change; check your own tariff terms.
