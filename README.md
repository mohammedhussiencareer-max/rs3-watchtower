# The Watchtower — RS3 Multi-Client Command Center (Windows 11)

**The Watchtower** is a lightweight, open-source Windows 11 multi-client alert & attention manager built for **RuneScape 3** players running multiple maximized clients in the background while browsing or watching videos in front.

Built because Alt1 has stopped receiving regular updates and many of its alerts broke — while Jagex's new built-in **Plugin Hub** (such as **Watchdog** and similar official plugins) runs strictly inside the game window and cannot flash your Windows taskbar, play custom MP3/WAV sounds, show a mouse-cursor tag, or switch between background clients.

---

## Highlights

- **Windows 11 Solid Red Taskbar Alerts (No Repeating Spam):** Turns the exact alerting client's Windows 11 taskbar tab solid red once (`Alert Once Until Focused`), clearing automatically the moment you switch to it.
- **GPU Hover Peek & Live Wall (`Alt + W`):**
  - **Hover Peek:** Hover any client pill on the floating Watchtower Strip to preview that background RS3 client live via Windows DWM (`DwmRegisterThumbnail`) right over Chrome/YouTube — without switching windows.
  - **The Wall:** Press `Alt + W` to display all active RS3 clients live in one grid, then press `Alt + 1..5` (or click a tile) to jump straight in.
- **Smart Jump & Return (`Alt + Q`):** One global hotkey jumps straight to the highest-priority alert (`Seren Spirit` → `Artefact` → `Custom Snip` → `Inventory Full` → `Crafting Done` → `Logout` → `Audio/Flash`), then the next alerting client, and pressing it once more teleports you **right back to Chrome / YouTube / your previous window**.
- **Honest 15-Notch Logout Fuse & `Up Next` Forecast:**
  - Each client card and strip pill shows a 15-notch logout fuse burning down minute-by-minute, reset **only on real keyboard/mouse input** (`GetLastInputInfo`) while that client is focused.
  - The **Up Next** tile predicts Make-X crafting finish times and merges them with your logout fuses so you see what needs you before it happens.
- **Built-In Auto-Locating Detectors (Works Behind Chrome on Every Client):**
  - **Seren Spirits** (`A Seren spirit appears...` cyan chat line with locked chatbox ROI & timestamp deduplication)
  - **Archaeology Artefact Popup** (`You find: ... (damaged)!` — tint-invariant grayscale detection anywhere on screen)
  - **Inventory Full** (`You don't have enough inventory space...` in chat)
  - **Make-X Progress Bar + Live ETA** (auto-locates the progress bar at any coordinates per account and tracks live `%` + time left)
  - **Watchdog Screen Flash / Pop-up Color** (works with RS3 100% muted)
  - **Per-Client Audio Onset (WASAPI)** (monitors each `rs2client.exe` PID independently over an adaptive floor)
- **In-Dashboard `Snip from Frame` Builder:** Freeze any background client's WGC frame right inside the dashboard (even behind Chrome), drag a box around any popup, chat line, or buff icon, see live match scores across all active accounts before saving, and trigger on either **Appears** or **Disappears** (e.g., Porter or Overload expiry).
- **Alert History ("Why did this fire?"):** Keeps local frame snapshots of recent triggers (capped at 200 alerts / 100 MB) with a **False Alarm** button to tighten sensitivity.
- **Zero-Focus Pure Win32 Overlays & Disposable WebView2 Dashboard:**
  - Closing the dashboard completely frees Edge WebView2 RAM while the lightweight core keeps watching from the System Tray.
  - Pure Win32 overlays (Watchtower Strip, Stacked Corner Toasts with double-click swallow guard, and click-through Mouse Cursor Tag) never steal focus.

---

## Quick Install & Run (Windows 11)

### Requirements
- **Windows 11** (Edge WebView2 is built-in)
- **Python 3.10 – 3.12** ([python.org/downloads](https://www.python.org/downloads/) — check **"Add python.exe to PATH"** during setup)
- **Recommended Windows Taskbar setting:** `Taskbar Settings → Taskbar behaviors → Combine taskbar buttons and hide labels → Never` so each RS3 client has its own visible taskbar button.

### Setup (2 Steps)
1. Click **Code → Download ZIP** (or `git clone https://github.com/mohammedhussiencareer-max/rs3-watchtower.git`) and extract the folder.
2. Double-click **`Install.bat`** once to install the required Python packages.
3. Double-click **`Run_Watchtower.bat`** to launch!

*(If you run RuneScape as Administrator, launch `Run_Watchtower.bat` as Administrator too so Windows allows taskbar flashing and window switching across privilege levels.)*

---

## Bridging with Jagex's Built-In Plugin Hub (Watchdog & Official Plugins)

The Watchtower pairs seamlessly with RS3's built-in **Watchdog** plugin (and similar official Jagex plugins):
- **Muted / Visual Bridge:** Mute RS3 completely, add an `action.screen_flash` node in Watchdog (e.g., bright **Magenta `#FF00FF`** or **Red `#FF0000`**), and pick the same color in The Watchtower's **Rules → Screen Flash** detector.
- **Audio Bridge:** Mute RS3 Music/Ambient and keep Watchdog's sound alert active on the `Master` bus — The Watchtower's per-PID WASAPI detector pinpoints which exact client played the sound and turns its taskbar tab red + plays your custom MP3/WAV or TTS.

**Have ideas for deeper Watchdog / Plugin Hub integrations?** Open a GitHub Issue or comment on the post — we're actively building new community ideas!

---

## Default Controls & Hotkeys

| Action | Default |
|---|---|
| **Smart Jump & Return** (Jump to alert → next alert → back to Chrome) | `Alt + Q` |
| **Live GPU Wall** (Show all clients live, then `Alt + 1..5` to jump) | `Alt + W` |
| **GPU Hover Peek** | Hover any client on the floating Watchtower Strip |
| **Mute / Unmute a single client** | Right-click its pill on the Strip (or right-click its card) |
| **Reopen Dashboard from Tray** | Double-click the Watchtower eye icon near the clock |

---

## Safety & Rules Disclaimer

The Watchtower is strictly **passive and read-only**: it uses standard Windows OS APIs (`Windows.Graphics.Capture`, WASAPI audio session peak meters, `DwmRegisterThumbnail`, `FlashWindowEx`, and `SetForegroundWindow`). It performs **no memory reading, no DLL injection, no game file modification, and no automated in-game clicking or input forwarding** (one keypress causes at most one OS window focus switch). As with any third-party tool, Jagex sets the final game rules — please use at your own discretion.

---

## Contributing & Feature Requests

Got an idea for a new detector, UI tweak, or a clever way to bridge Jagex's built-in plugins with The Watchtower? Feel free to open an **Issue** or **Pull Request**!
