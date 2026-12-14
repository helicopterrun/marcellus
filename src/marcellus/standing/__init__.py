"""Standing things: parked vehicles remembered across Frigate's short events.

`rules` is the pure decision logic, `store` the SQLite table, `runtime` the
wiring (MQTT frames, polling, the background loop). Shadow mode only: nothing
here is served by any route yet. See docs/standing-state.md.
"""
