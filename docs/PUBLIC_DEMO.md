# Public demo (demo.hashforgamers.com)

`services/demo_mode.py` (same module in every backend) is installed in `create_app`:

- Demo tokens (`demo: true`, `scope: "demo_read"`, from hfg-login-service) cannot write:
  `403 {"demo": true, "message": "Demo mode: changes are not saved"}`.
- The demo cafes (`DEMO_VENDOR_IDS`, default `41,98`) are hidden from the Hash app:
  cafe extras, extra services and reviews (`PUBLIC_DEMO_HIDDEN_PATHS` in `app/__init__.py`)
  answer 404 unless a cafe session asks; `/user/available_passes` leaves out their passes
  and `/passes/<id>` answers 404 for them.
