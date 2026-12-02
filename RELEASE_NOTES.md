## AO Smith Local BLE 3.0.4

Clock synchronization now detects tariff changes that happen early, including
the roughly one-hour shift seen after daylight saving time ended. Its sensor
shows when the change was scheduled, when the heater changed and how far ahead
it was. The existing checks for missed transitions and variable Load up starts
remain in place.

Automatic correction still requires a matching tariff read directly from the
heater and fresh, eligible demand-response readings. One accepted clock write
requires a subsequent on-time tariff transition for verification.

Update through HACS and restart Home Assistant Core to load the integration.
