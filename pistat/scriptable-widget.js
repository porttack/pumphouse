// Pumphouse Tank Status - Scriptable Widget for iPhone
//
// Shows the e-paper tank status image as a Medium or Large iPhone widget. Large
// adds a reservations calendar below the same image (tapping the calendar opens
// the owner dashboard). Tappable zones are mapped to the regions of the JPG:
//
//   ┌─────────────────────────────────────────────┐
//   │  1,234 gal        available        87%       │  header
//   │  └─► /water                    └─► owner dash│
//   │                                               │
//   │              [ camera + graph ]               │  graph
//   │                 └─► /weather                  │
//   │                                               │
//   │  3d ago                          7/15 3:40 PM │  x-axis
//   │  └─► toggle 3d ⇄ 6h                            │
//   └─────────────────────────────────────────────┘
//
// TAP ZONES:
//   - gallons (top-left)   → /water page (full view when logged in)
//   - percent (top-right)  → owner dashboard  (also the whole-widget fallback)
//   - graph   (center)     → /weather page
//   - "3d ago" (bot-left)  → cycle the widget's graph window 3d ⇄ 6h
//
// NOTE on the timeframe toggle: Scriptable widgets can't run code in place on
// tap (no App Intents), so tapping "3d ago" briefly opens the Scriptable app,
// flips a stored hours value, then you return to the home screen. The widget
// picks up the new window on its next refresh (up to a few minutes). An instant
// in-place toggle would require a native WidgetKit widget with an App Intent.
//
// Setup:
//   1. Install "Scriptable" from the App Store (free)
//   2. Open Scriptable, tap "+", paste this file
//   3. Rename the script (the toggle deep-link uses its name automatically)
//   4. Long-press home screen → "+" → Scriptable → add a Medium or Large widget
//   5. Long-press the widget → "Edit Widget" → choose this script

// Everything (image fetch + tap-zone pages) goes through one host. The server
// fills this in when you copy the script from /scriptable, using whichever host
// you opened that page on -- open it at https://onblackberryhill.com/scriptable
// so the widget goes through Cloudflare (works on any network, no :6443).
//   - /api/epaper.jpg needs no login
//   - /weather is public
//   - /water shows the full owner view once you've signed in with your passkey
//   - /dashboard needs your passkey (a session lasts weeks per hostname)
const BASE = "https://onblackberryhill.com";

// Unlocks the Large widget's calendar image. Filled in by /scriptable; keep it
// private, and don't commit a copy that has it.
const CALENDAR_KEY = "";

const URL_WATER   = `${BASE}/water`;
const URL_WEATHER = `${BASE}/weather`;
const URL_OWNER   = `${BASE}/dashboard`;

// ── Timeframe state (cycled by tapping the "3d ago" label) ──────────────────
const HOURS_3D = 72;   // "3d ago"
const HOURS_6H = 6;    // "6h ago"
const fm = FileManager.local();
const hoursPath = fm.joinPath(fm.documentsDirectory(), "glimpse_hours.txt");

function readHours() {
  try {
    const v = parseInt(fm.readString(hoursPath), 10);
    return v === HOURS_6H ? HOURS_6H : HOURS_3D;
  } catch (e) {
    return HOURS_3D;
  }
}
function writeHours(h) {
  try { fm.writeString(hoursPath, String(h)); } catch (e) {}
}

// If launched from the toggle deep-link, flip the stored window and exit early
// (nothing else to do — the home-screen widget refreshes on its own timeline).
if (args.queryParameters && args.queryParameters.toggle) {
  const cur = readHours();
  writeHours(cur === HOURS_3D ? HOURS_6H : HOURS_3D);
  Script.complete();
} else {
  await buildWidget();
}

async function buildWidget() {
  const hours = readHours();
  // Running inside the app (not on the home screen) previews the Large version.
  const large = config.runsInWidget ? config.widgetFamily === "large" : true;

  const bucket = Math.floor(Date.now() / 300000);   // new URL every 5 min -> CDN can cache within a bucket
  const imgUrl = `${BASE}/api/epaper.jpg?tenant=no&scale=4&hours=${hours}&_t=${bucket}`
    + (large ? `&size=large&key=${encodeURIComponent(CALENDAR_KEY)}` : "");
  const toggleUrl =
    `scriptable:///run/${encodeURIComponent(Script.name())}?toggle=1`;

  let widget = new ListWidget();
  widget.setPadding(0, 0, 0, 0);
  widget.url = URL_OWNER;   // fallback for any gap / dead area

  // ── Fetch image, fall back to cache ───────────────────────────────────────
  const cachePath = fm.joinPath(fm.documentsDirectory(), large ? "water_system_large_cache.jpg" : "water_system_cache.jpg");
  let image = null;
  let isError = false;
  try {
    let req = new Request(imgUrl);
    req.timeoutInterval = 25;   // a cold render on the Pi can take ~10 s
    image = await req.loadImage();
    fm.writeImage(cachePath, image);
  } catch (error) {
    if (fm.fileExists(cachePath)) {
      image = fm.readImage(cachePath);
      isError = true;
    }
  }

  if (!image) {
    widget.backgroundColor = new Color("#7b2d2d");
    let t = widget.addText("Unable to load water system data");
    t.textColor = Color.white();
    t.font = Font.systemFont(12);
    finish(widget, large);
    return;
  }

  widget.backgroundImage = image;

  let gradient = new LinearGradient();
  gradient.colors = isError
    ? [new Color("#7b2d2d", 0.4), new Color("#9e4a4a", 0.35), new Color("#c46b6b", 0.3)]
    : [new Color("#2d5a7b", 0.3), new Color("#4a7c9e", 0.25), new Color("#6b9dc4", 0.2)];
  gradient.locations = [0.0, 0.5, 1.0];
  gradient.startPoint = new Point(0, 0);
  gradient.endPoint = new Point(1, 1);
  widget.backgroundGradient = gradient;

  // ── Transparent tap-zone overlay ──────────────────────────────────────────
  // Sizes are a reference design for a ~329×155pt Medium widget; the e-paper
  // JPG has a near-identical 250:122 (≈2.05:1) aspect, so zones line up with the
  // image bands well enough across devices. Corners are the robust targets.
  const W = 329;
  const H_HEADER = 36;   // ~23% — gallons / percent row
  const H_GRAPH  = 92;   // ~59% — camera + chart
  const H_XAXIS  = 27;   // ~18% — "3d ago" / timestamp row
  const H_CALENDAR = 183;  // Large only: reservations calendar

  const addZone = (row, w, h, url) => {
    const cell = row.addStack();
    cell.size = new Size(w, h);
    if (url) cell.url = url;
    return cell;
  };

  const col = widget.addStack();
  col.layoutVertically();
  col.spacing = 0;

  // Header row: gallons (left) → water ; percent (right) → owner
  const header = col.addStack();
  header.layoutHorizontally();
  addZone(header, 125, H_HEADER, URL_WATER);   // "1,234 gal"
  header.addSpacer();                            // "available water" — dead → owner
  addZone(header, 115, H_HEADER, URL_OWNER);     // "87%"

  // Graph row: whole camera/chart band → weather
  const graph = col.addStack();
  graph.layoutHorizontally();
  addZone(graph, W, H_GRAPH, URL_WEATHER);

  // X-axis row: "3d ago" (left) → toggle window ; timestamp (right) — dead
  const xaxis = col.addStack();
  xaxis.layoutHorizontally();
  addZone(xaxis, 140, H_XAXIS, toggleUrl);       // "3d ago" / "6h ago"
  xaxis.addSpacer();                             // timestamp — dead → owner

  // Large only: filler under the top image so its zones stay at the top.
  if (large) addZone(col.addStack(), W, H_CALENDAR, URL_OWNER);

  finish(widget, large);
}

function finish(widget, large) {
  widget.refreshAfterDate = new Date(Date.now() + 5 * 60 * 1000);
  Script.setWidget(widget);
  Script.complete();
  if (!config.runsInWidget) {
    if (large) widget.presentLarge(); else widget.presentMedium();
  }
}
