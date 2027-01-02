# Clawdmeter on Android

A phone version of [Clawdmeter](https://github.com/HermannBjorgvin/Clawdmeter): Claude Code session/weekly usage,
the computers and projects Claude is working on. It can also show over the lock screen (off by default).

## Install

Download the latest files from the [Releases page](https://github.com/protik09/clawdmeter-android/releases/latest).

| Device | File | How |
|---|---|---|
| Android phone | `clawdmeter-protik09-<version>.apk` | sideload (Android 13+) |
| Linux | `clawdbridge-install-linux.sh` | `sh clawdbridge-install-linux.sh` |
| macOS | `clawdbridge-install-macos.command` | double-click (or `sh clawdbridge-install-macos.command`) |
| Windows | `clawdbridge-install-windows.cmd` | double-click |

### The tray icon

While the bridge runs, a small Clawd sits in the system tray (Windows, Linux) or the menu bar (macOS). It turns grey
when the bridge runs but has no current usage; its tooltip (on Linux also its menu) says why. Its menu has:

- **Update to ...:** only when there's a newer version; see [*Updates*](#updates).
- **Restart:** starts the bridge afresh.
- **Exit:** stops the bridge, and its icon, until you next sign in. To start it sooner, run the installer again.

On Windows a new icon may start out behind the taskbar's **^**; drag it out to keep it in view. On Linux the desktop
needs a StatusNotifier tray: KDE, Cinnamon and Xfce have one, and GNOME needs the AppIndicator extension (Ubuntu
includes it). Without one, the bridge works the same, just without an icon.

### Start at login

The installer turns this on, in the place each system's own tools manage:

| System | Turn it off or on in | Entry |
|---|---|---|
| Windows | Task Manager → Startup apps (or Settings → Apps → Startup) | `Clawdbridge` |
| macOS | System Settings → General → Login Items, *Allow in the Background* (it may be listed as Python) | `com.clawdmeter.bridge` LaunchAgent |
| Linux with systemd | `systemctl --user disable clawdbridge` (or `enable`) | `clawdbridge.service` user unit |
| Linux without systemd | `crontab -e`, or the desktop's startup applications | see *Platform notes* below |

### Updates

**The bridge** checks the Releases page when it starts and once a day. When there's a new version it shows the release
notes and asks: a dialog on Windows and macOS, a notification with buttons on Linux. Nothing is installed until you
choose *Update* (*Yes* on Windows), which downloads and runs that release's installer. After *Not now* (*No*) it
doesn't ask about that version again, but the icon's menu keeps *Update to ...*. Without a desktop it only writes the
new version to its log. Bridges up to 0.6.1 don't check: run the new installer once.

**The app** checks the Releases page when it starts and once a day. When there's a new version it shows the release
notes and asks; nothing is installed until you tap *Update*, every time.

- **Not now:** it doesn't ask about that version again, but a dot on ☰ says it's waiting, and ☰ → *Update* opens the
  question. Unanswered, the question goes away after 5 minutes and comes back with the next check.
- **First time:** after you tap *Update*, Android asks whether Clawdmeter may show notifications, then opens its
  *Install unknown apps* switch for Clawdmeter. Turn it on and go back; the update continues.
- **Installing closes the app for a moment.** As the Home app ([kiosk mode](#running-it-unattended)) Android
  reopens it. Otherwise Android usually doesn't let it reopen itself: tap the *Clawdmeter updated* notification.
- ☰ shows the version and the last check, and has *Check* (or *Update*) and a
  *Check for updates automatically* switch.
- **Coming from 0.4.0 or older:** uninstall the app once, then install the new APK. Each of those versions was
  signed with a throwaway key, and Android only replaces an app with one signed by the same key. This resets the
  app's settings.

### Uninstall the bridge

| System | How |
|---|---|
| Windows | Settings → Apps → Installed apps → *Clawdmeter bridge* → Uninstall |
| macOS | `cd ~/Library/"Application Support"/clawdbridge && venv/bin/python clawdbridge.py uninstall` |
| Linux | `cd ~/.local/share/clawdbridge && venv/bin/python clawdbridge.py uninstall` |

- **Bridges up to 0.7.0** don't delete their own files: run the current installer once, then uninstall.
- **Firewall rules:** Windows asks for permission to remove the bridge's rules; Linux asks for your password, and only
  the rules that the installer added are removed. If you say no, it tells you how to remove them yourself. Linux
  installers up to 0.7.0 kept no note of their rules: use `sudo ufw delete allow 8787/tcp`, or
  `sudo firewall-cmd --permanent --remove-port=8787/tcp && sudo firewall-cmd --reload`. On macOS, if you turned the
  firewall on, remove Python in System Settings → Network → Firewall → Options.
- **Left in place:** `settings.json.bak-clawdbridge`, the backup of your Claude Code settings from before the install.

## Links

- **Platform notes:**
  - macOS bridges are Wi-Fi only: Bluetooth needs an app bundle with a usage description.
  - Windows asks once whether Python may use the network; allow Private networks.
  - Linux: if `ufw` or `firewalld` is on, the installer offers the command that opens TCP 8787 and mDNS.
  - Linux without systemd (Alpine, Void, Devuan…): the bridge starts from an `@reboot` crontab line when a cron
    daemon runs, otherwise from a desktop autostart entry. The installer says which, or that nothing will.
  - Headless Linux with systemd (a Pi over SSH): run `loginctl enable-linger` once, or the bridge stops at logout.
  - WSL and ChromeOS's Linux sit behind NAT with no Bluetooth, so the phone can't reach them as is.

## Running it unattended

- **Kiosk mode (recommended for a spare phone):** set Clawdmeter as the Home app (Settings → Apps → Default apps →
  Home app). Android then relaunches it after a reboot, after it updates itself, and after a WebView update, which
  closes every app that uses WebView.
- **Lock screen:** ☰ → *Show over the lock screen* makes the power button wake the phone straight to the meters,
  and keeps them up after a reboot, without unlocking. It's off by default: anyone who picks up the phone can then
  see the meters and open the settings. Up to 0.5.0 the app always showed over the lock screen; after updating,
  turn the switch on to keep that.
- **Power:** the screen redraws only when something changes and runs at 60 Hz. At rest, the app uses about 1–2% of a
  CPU core (about 4% with an older bridge), and about 14% while Claude works and the spinner turns. A current bridge
  answers the phone only when something changes, or every 10 seconds, so the phone's Wi-Fi can sleep; older ones are
  asked every second. In the background or with the screen off, the app stops polling, drawing, and looking for
  computers. The display uses the most: tap the clock to dim it.
- **Burn-in:** the layout shifts a few pixels every minute.

## Troubleshooting

- **Bluetooth connects, then drops, or never connects**, and the bridge log mentions pairing: the phone is paired
  with that computer (for example from upstream's app). Forget the pairing on both sides: the phone's Bluetooth
  settings, and the computer's (`bluetoothctl remove <phone address>` on Linux). The bridge doesn't need pairing,
  and Linux often can't reach a paired Android phone's private address.
- **Logs:** `journalctl --user -u clawdbridge -f` (Linux with systemd), `~/.config/clawdmeter/bridge.log` (macOS,
  Linux without systemd) or
  `%LOCALAPPDATA%\Clawdmeter\bridge.log` (Windows).

## Phone controls

- Tap the clock: brightness (system → 50% → 20% → 5%).
- Tap ☰ (top right), or long-press the clock: settings. They hold the *Interface* (Wi-Fi or Bluetooth), the list
  of computers (add or remove by address), the Bluetooth computer choice, a test alert, how to install the bridge,
  [*Show over the lock screen*](#running-it-unattended), the app version and [updates](#updates), and *About*.
- No computer found for 10 seconds: Clawd's area shows *Install the bridge ›*. It opens a QR code and the address
  of the Releases page, to type on the computer.
- Tap anywhere: dismiss an alert (the computer that raised it is told), or make Clawd hop.
- Status line (bottom):
  - While any session is working (a prompt or tool ran and it hasn't stopped), a spinner and Claude's verbs.
  - When Claude has finished or is waiting on you, `Done 3:12 AM`, the time the last turn ended.
  - `Idle` after 12 hours.
  - An interrupted turn sends no Stop, so it also counts as finished after 15 quiet minutes.

## Build

```sh
python3 bridge/clawdbridge.py selftest           # bridge checks (usage parsing, activity, hooks, settings merge)
export JAVA_HOME=~/.local/opt/jdk17 ANDROID_HOME=~/Android/Sdk
(cd android && ~/.local/opt/gradle-8.14.3/bin/gradle assembleDebug)
python3 bridge/build_installers.py               # dist/: the three installers + clawdmeter-protik09-dev.apk
```

Signing: release CI signs every APK with one permanent key, from the repo secrets `CLAWDMETER_KEYSTORE_B64`
(a base64 PKCS12 file, alias `clawdmeter`) and `CLAWDMETER_KEYSTORE_PASSWORD`.

Local builds are version `dev`, which never checks for updates; its menu has a **Switch to release** button
that installs the latest published release. If `~/.clawdmeter-signing/clawdmeter.p12` and `password.txt` exist, local
builds are signed with the release key (so they install over a release, and the button works); otherwise with your
own debug key. `CLAWDMETER_KEYSTORE` and `CLAWDMETER_KEYSTORE_PASSWORD` override those paths. To try an update
without publishing one, build two versions against a local feed, e.g.
`-PappVersion=0.4.1 -PappVersionCode=401 -PupdateFeed=http://127.0.0.1:8765/latest.json`. Then serve a copy of
GitHub's `releases/latest` JSON there, pointing at the newer APK, and run `adb reverse tcp:8765 tcp:8765`.
For the bridge, set `VERSION` to a version number and run `serve` with `CLAWDBRIDGE_UPDATE_FEED` set to such a feed.

## License

The code is under Apache-2.0 ([LICENSE](LICENSE)), except for these files:

- The Clawd sprites (`android/app/src/main/assets/clawd/*.png`) and the launcher icon are Anthropic's Clawd
  character. The sprites were extracted from upstream Clawdmeter, which has no license.
- `DejaVuSansMono.ttf` is under the Bitstream Vera license, which is embedded in the font file.
