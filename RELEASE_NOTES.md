## AO Smith Local BLE 3.0.6

New pairing checks whether the heater responds before attempting enrollment.
After enabling notifications and writing the PIN, setup sends the F2 slot check,
then the F0 enrollment request. Existing pairings skip the check.

The **AO Smith pairing report** records whether F2 received a reply and its
status. Status 08 means the heater replied that the key was missing. If the F2
write completes and the reply times out, setup proceeds to F0 if the heater is
still connected. The report omits the slot contents and pairing credentials.

Update through HACS and restart Home Assistant Core. To test the new sequence,
start a fresh setup flow and select **Create a new local pairing**. If setup
fails, copy the **AO Smith pairing report** line from **Settings → System → Logs**.
