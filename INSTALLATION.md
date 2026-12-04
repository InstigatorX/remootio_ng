# Installation

Add this integration from HACS, or copy `custom_components/remootio` into Home Assistant's `custom_components` directory and restart.

Then open **Settings → Devices & services → Add integration**, search for Remootio, and enter:

- the device IP address or hostname
- the API Secret Key from the device app
- the API Auth Key from the device app

Both keys are 64-character hexadecimal strings. The form masks them, and Home Assistant stores them in the config entry. Do not paste the keys into `configuration.yaml`, into a file you commit, or into a support request.

This integration does not send email. Notification automations belong in Home Assistant itself. Keep mail passwords in Home Assistant's secret store, not in this repository.

Older revisions of this guide described a YAML `remootio_custom` component and a Gmail app password in `configuration.yaml`. That setup is not part of this version. Remove those entries if they are still in your configuration.
