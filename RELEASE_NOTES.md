## AO Smith Local BLE 3.0.5

Home Assistant now recognizes the mixed-case iCOMM Bluetooth name during
automatic discovery. When a scan finds no heaters, the setup screen offers
another scan and manual address entry.

A failed setup writes a single **AO Smith pairing report** to **Settings →
System → Logs** at the default log level. The report distinguishes first-time
enrollment from a retry or an existing pairing and includes elapsed time,
Bluetooth writes, reply status and notification counts. It omits the PIN,
pairing identifier, heater name, address and packet contents.

First-time setup enables notifications before sending the PIN, following the
successful manual enrollment on the HPS10-80H45DV. If the heater reports that
the pairing window expired, setup explains how to retry. If a write may already have stored the
identifier, retrying in the same setup flow reuses it.

Update through HACS and restart Home Assistant Core before retrying setup.
Support for the newly reported heater and firmware combinations is still under investigation.
