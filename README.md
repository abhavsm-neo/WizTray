# WizTray

Control a WiZ smart bulb (Philips Smart Wi-Fi, WiZ platform) from the Windows system tray, global hotkeys and a desktop widget. It talks to the bulb directly over your local network, so there's no cloud account and no lag.

![The WizTray desktop widget: warm white, a color, and collapsed to an orb](docs/widget.png)

## Features

- **Tray icon** tinted with the bulb's current color (grey when off, a red ✕ when it can't reach the bulb). Right-click for on/off, brightness presets, warm to cool whites, colors, all 32 WiZ scenes and a color picker.
- **Control panel** with brightness and white-temperature sliders, color swatches, a custom color picker, and scenes with speed.
- **Desktop widget** that sits on the desktop layer, behind every app window, so it never covers a game or steals focus. It stays visible after Win+D.
  - Click the bulb to toggle, drag the slider or scroll for brightness, Shift+scroll for warmer or cooler white, click a swatch for a preset.
  - Double-click the background to collapse it to a small glowing orb, and double-click again to expand.
  - Right-click for size (75–150%), opacity, lock position and hide.
- **Global hotkeys**, configurable in Settings:

  | Shortcut | Action |
  |---|---|
  | Ctrl+Alt+L | Toggle on/off |
  | Ctrl+Alt+Up / Down | Brighter / dimmer (hold to repeat) |
  | Ctrl+Alt+W / C | Warm / cool white |
  | Ctrl+Alt+K | Show/hide control panel |

- **Lock and sleep handling:** optionally dim or turn off the light when the PC locks or sleeps, and restore it when you're back.
- **Finds the bulb by itself:** on first run, and whenever the saved IP stops answering, it searches the local network and picks the bulb up again by its MAC address.
- **Launch at startup** through a scheduled task. It starts at sign-in and comes back after unlock or wake if it isn't running, on battery too.

## Requirements

- Windows 10 or 11 (the widget's rounded corners need Windows 11).
- A WiZ bulb on the same network as the PC.
- In the WiZ app: **Settings → Security → Allow local communication** turned on.
- Your Wi-Fi network set to **Private** in Windows, so the firewall allows local UDP traffic.

## Install

Download `WizTray.exe` from the [latest release](https://github.com/abhavsm-neo/WizTray/releases/latest) and run it. It's a single file with nothing to install, so put it wherever you like. To start it with Windows, right-click the tray icon and tick **Launch at startup**.

The exe isn't code-signed, so Windows SmartScreen may say "Windows protected your PC" the first time. Click **More info → Run anyway**.

### Build from source

With Python 3.10 or newer:

```
git clone https://github.com/abhavsm-neo/WizTray.git
cd WizTray
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python build.py
```

This produces `dist\WizTray.exe`.

To run from source without building: `.venv\Scripts\python run.py`.

## First run

The app searches your network for the bulb. With one bulb it's picked up automatically. With several, open **Settings → Find bulbs** and choose one. You can also type its IP there; reserving that IP in your router keeps it stable.

Settings and logs live in `%APPDATA%\WizTray\` (`config.json`, `wiztray.log`, `crash.log`).

## Troubleshooting

- **"Bulb not reachable"**: check that *Allow local communication* is on in the WiZ app, that the PC and bulb share a network, and that the network is set to Private. Then try **Find bulb on network** in the tray menu.
- **A shortcut doesn't work**: another app may already use it. Pick a different one in Settings.
- **Something crashed**: details are in `%APPDATA%\WizTray\wiztray.log` and `crash.log`.

## How it works

WiZ bulbs accept JSON commands over UDP port 38899 (`setPilot`, `getPilot`). WizTray uses [pywizlight](https://github.com/sbidy/pywizlight) for that protocol and discovery, [pystray](https://github.com/moses-palmer/pystray) for the tray icon, [pynput](https://github.com/moses-palmer/pynput) for global hotkeys, and Tk for the windows and widget. PyInstaller packages it into one exe.

| File | Purpose |
|---|---|
| `wiztray/bulb.py` | Bulb client on its own asyncio thread, with discovery fallback |
| `wiztray/hotkeys.py` | Global hotkeys, matched on virtual-key codes |
| `wiztray/winsys.py` | Startup task, single instance, lock/sleep notifications, desktop pinning |
| `wiztray/ui.py` | Control panel, settings and color picker |
| `wiztray/widget.py` | The desktop widget |
| `wiztray/app.py` | Tray menu and wiring |

## License

MIT. See [LICENSE](LICENSE).
