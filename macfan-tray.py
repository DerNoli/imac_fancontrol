#!/usr/bin/python3
# macfan-tray - Tray-Anzeige zu macfan (applesmc-hwmon-ABI, Linux 7.3+)
#
# Rein lesend, braucht kein root. Die Soll-Drehzahl wird direkt aus
# fan1_target gelesen (das, was der Kernel wirklich übernommen hat) statt
# die Kurve aus macfan nachzurechnen - so passt die Anzeige auch dann, wenn
# der Kernel Werte oberhalb von fan1_max (read-only ab 7.3) begrenzt.
#
# Muss zu macfan passen: Labels, Gewichte, COOL_BELOW, HOT_FROM.
#
# Icon-Anzeige:
#   - Füllhöhe  : gewichtete Temperatur (ICON_MIN_TEMP .. ICON_MAX_TEMP)
#   - Füllfarbe : Hitzegrad (HEAT_LEVELS, 6 Stufen blau -> grün -> gelb ->
#                 orange -> rot -> magenta)
#   - Skalenstriche rechts: so viele leuchten in Stufenfarbe, wie der Hitzegrad hoch ist
#   - Pfeil links: Temperatur steigt (▲) bzw. fällt (▼) spürbar
#   - Stufe "Kritisch": Füllung blinkt
# Abfrage: schnell (ACTIVE_MS), solange sich etwas tut oder es warm ist,
# sonst sparsam (IDLE_MS). Das Icon wird nur neu gezeichnet, wenn sich etwas ändert.

import sys
import os
import glob
import time
import signal
import subprocess
import configparser
import xml.etree.ElementTree as ET
from collections import deque

from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QMenu
from PyQt6.QtGui import (QIcon, QPixmap, QPainter, QPainterPath, QColor, QPen,
                         QPolygonF, QGuiApplication)
from PyQt6.QtCore import QTimer, Qt, QRectF, QPointF

# ---------------------------------------------------------
# CONFIG (muss zu macfan passen)
# ---------------------------------------------------------
CPU_LABEL = "TCXc"
GPU_LABEL = "TG0d"
CPU_FALLBACK = "temp17_input"
GPU_FALLBACK = "temp25_input"

# Gewichte in Prozent (40 = 0.4, 70 = 0.7), identisch zu macfan
CPU_WEIGHT = 40
GPU_WEIGHT = 70

# Profil-Anzeige (gewichtete Temperatur), identisch zu macfan
COOL_BELOW = 45
HOT_FROM = 70

HWMON_ROOT = os.environ.get("MACFAN_HWMON_ROOT", "/sys/class/hwmon")

# ---------------------------------------------------------
# CONFIG (nur Anzeige)
# ---------------------------------------------------------
# Hitzegrade: (ab gewichteter Temperatur in °C, Name, RGB) - aufsteigend sortiert.
# Beliebig anpassbar; die Skalenstriche im Icon passen sich der Stufenzahl an.
# "Heiß" beginnt bewusst bei HOT_FROM, "Kühl" endet bei COOL_BELOW.
HEAT_LEVELS = [
    (0,  "Kühl",     (66, 165, 245)),    # blau
    (45, "Normal",   (67, 190, 90)),     # grün
    (52, "Warm",     (250, 215, 40)),    # gelb
    (60, "Erhöht",   (255, 150, 30)),    # orange
    (70, "Heiß",     (235, 60, 50)),     # rot
    (80, "Kritisch", (190, 30, 120)),    # magenta, blinkt
]
LEVEL_HYST = 1                  # °C Hysterese beim Abkühlen (verhindert Flackern an Grenzen)
BLINK_ALT = (255, 235, 235)     # Wechselfarbe beim Blinken (Stufe "Kritisch")
BLINK_MS = 500

# Füllhöhe des Thermometers
ICON_MIN_TEMP = 35              # darunter: Kugel gefüllt, Röhre leer
ICON_MAX_TEMP = 85              # darüber: Röhre voll

# Benachrichtigungen: nur noch bei "Kritisch", und höchstens alle NOTIFY_COOLDOWN_S Sekunden.
# Profilwechsel (COOL/NORMAL/HOT) werden nicht mehr gemeldet - das Icon zeigt sie ohnehin.
NOTIFY_CRITICAL = True
NOTIFY_COOLDOWN_S = 600

# Abfrageintervalle
IDLE_MS = 1000                  # alles ruhig und kühl
ACTIVE_MS = 500                 # Temperatur ändert sich oder Stufe >= ACTIVE_FROM_LEVEL
ACTIVE_FROM_LEVEL = 3           # Index in HEAT_LEVELS (3 = "Erhöht")

# Trendpfeil: Änderung >= TREND_DELTA °C innerhalb TREND_WINDOW_S Sekunden
TREND_WINDOW_S = 10.0
TREND_DELTA = 2


# ---------------------------------------------------------
# HWMON HANDLING
# ---------------------------------------------------------
def read_str(path):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except OSError:
        return None


def read_int(path):
    """Ganzzahl lesen; None bei Fehler (nicht 0 - sonst wirkt ein Ausfall wie 'kalt')."""
    val = read_str(path)
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def find_hwmon():
    """hwmon-Verzeichnis des applesmc anhand des Namens finden."""
    for d in sorted(glob.glob(os.path.join(HWMON_ROOT, "hwmon*"))):
        if read_str(os.path.join(d, "name")) == "applesmc":
            return d
    return None


def find_temp(hw, label, fallback):
    """temp*_input-Datei zu einem SMC-Key-Label finden (case-sensitiv)."""
    for f in glob.glob(os.path.join(hw, "temp*_label")):
        if read_str(f) == label:
            return f[:-len("_label")] + "_input"
    return os.path.join(hw, fallback)


def weighted_temp(cpu, gpu):
    """Gewichtete Temperatur, kaufmännisch gerundet - identisch zu macfan (Integer-Mathe)."""
    return (cpu * CPU_WEIGHT + gpu * GPU_WEIGHT + 50) // 100


# ---------------------------------------------------------
# HITZEGRADE
# ---------------------------------------------------------
def heat_level(weighted, prev=None):
    """Index in HEAT_LEVELS zur gewichteten Temperatur.
    Mit Hysterese: Zurückschalten erst LEVEL_HYST °C unter der Stufengrenze."""
    lvl = 0
    for i, (start, _name, _rgb) in enumerate(HEAT_LEVELS):
        if weighted >= start:
            lvl = i
    if prev is not None and lvl < prev and weighted >= HEAT_LEVELS[prev][0] - LEVEL_HYST:
        lvl = prev
    return lvl


def is_critical(level):
    return level is not None and level == len(HEAT_LEVELS) - 1


# ---------------------------------------------------------
# DYNAMIC THERMOMETER ICON
# ---------------------------------------------------------
def temp_fraction(weighted):
    """Gewichtete Temperatur auf 0.0 .. 1.0 abbilden (ICON_MIN_TEMP .. ICON_MAX_TEMP)."""
    frac = (weighted - ICON_MIN_TEMP) / (ICON_MAX_TEMP - ICON_MIN_TEMP)
    return max(0.0, min(1.0, frac))


def build_icon(weighted, level, trend, alt, dark):
    """Thermometer zeichnen.
    weighted/level = None: kein Messwert -> leeres Thermometer ohne Farbe.
    trend: +1 steigt, -1 fällt, 0 stabil.  alt: Wechselfarbe (Blinkphase)."""
    size = 64
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    outline = QColor(235, 235, 235) if dark else QColor(55, 55, 55)
    color = None
    if level is not None:
        color = QColor(*(BLINK_ALT if alt else HEAT_LEVELS[level][2]))

    # Außenform: Röhre + Kugel
    outer = QPainterPath()
    outer.addRoundedRect(QRectF(23, 3, 18, 44), 9, 9)
    outer.addEllipse(QRectF(19, 37, 26, 26))
    outer = outer.simplified()

    # Innenform (Füllbereich): Röhre + Kugel
    inner = QPainterPath()
    inner.addRoundedRect(QRectF(28, 8, 8, 42), 4, 4)
    inner.addEllipse(QRectF(24, 42, 16, 16))
    inner = inner.simplified()

    if weighted is not None and color is not None:
        # Füllung: Kugel immer gefüllt, Röhre steigt mit der Temperatur
        level_empty = 46.0   # Oberkante der Kugel
        level_full = 8.0     # Oberkante der Röhre
        level_y = level_empty - temp_fraction(weighted) * (level_empty - level_full)
        p.save()
        p.setClipPath(inner)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawRect(QRectF(0, level_y, size, size - level_y))
        p.restore()

    # Umriss
    pen = QPen(outline)
    pen.setWidthF(4.0)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(outer)

    # Skalenstriche rechts: von unten nach oben so viele farbig, wie der Hitzegrad hoch ist
    n_ticks = len(HEAT_LEVELS) - 1
    lit = level if level is not None else 0
    step = 36.0 / max(1, n_ticks - 1)
    for i in range(n_ticks):
        y = 44.0 - i * step
        a, b = QPointF(50, y), QPointF(58, y)
        if i < lit:
            border = QPen(outline)          # dunkle/helle Kante, damit Gelb auf Hell lesbar bleibt
            border.setWidthF(5.0)
            border.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(border)
            p.drawLine(a, b)
            core = QPen(color)
            core.setWidthF(2.6)
            core.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(core)
            p.drawLine(a, b)
        else:
            dim = QColor(outline)
            dim.setAlpha(90)
            tick = QPen(dim)
            tick.setWidthF(3.0)
            tick.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(tick)
            p.drawLine(a, b)

    # Trendpfeil links der Röhre
    if trend:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(outline)
        if trend > 0:
            pts = [QPointF(3, 25), QPointF(15, 25), QPointF(9, 11)]
        else:
            pts = [QPointF(3, 11), QPointF(15, 11), QPointF(9, 25)]
        p.drawPolygon(QPolygonF(pts))

    p.end()
    return QIcon(pm)


# ---------------------------------------------------------
# UNIVERSAL THEME DETECTION
# ---------------------------------------------------------
class ThemeDetector:
    def __init__(self):
        self.cached_dark = False
        self.update_theme()
        # Qt >= 6.5 meldet Theme-Wechsel selbst; sonst reicht der Timer
        try:
            QGuiApplication.styleHints().colorSchemeChanged.connect(
                lambda *_: self.update_theme())
        except AttributeError:
            pass
        self.timer = QTimer()
        self.timer.timeout.connect(self.update_theme)
        self.timer.start(60000)

    @staticmethod
    def _get_gsettings(schema, key):
        try:
            out = subprocess.check_output(
                ["gsettings", "get", schema, key],
                stderr=subprocess.DEVNULL, timeout=2)
            return out.decode().strip().strip("'")
        except Exception:
            return None

    def detect_qt_dark(self):
        try:
            scheme = QGuiApplication.styleHints().colorScheme()
        except AttributeError:      # Qt < 6.5
            return None
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
        return None                 # Unknown -> weitere Detektoren fragen

    def detect_gnome_dark(self):
        scheme = self._get_gsettings("org.gnome.desktop.interface", "color-scheme")
        if scheme == "prefer-dark":
            return True
        if scheme == "prefer-light":
            return False
        # 'default' sagt nichts: das Schema existiert auch unter KDE & Co.
        return None

    def detect_cinnamon_dark(self):
        theme = self._get_gsettings("org.cinnamon.desktop.interface", "gtk-theme")
        if theme:
            return "dark" in theme.lower()
        return None

    def detect_mate_dark(self):
        theme = self._get_gsettings("org.mate.interface", "gtk-theme")
        if theme:
            return "dark" in theme.lower()
        return None

    def detect_kde_dark(self):
        path = os.path.expanduser("~/.config/kdeglobals")
        if not os.path.exists(path):
            return None
        cfg = configparser.ConfigParser(strict=False, interpolation=None)
        try:
            cfg.read(path)
            return "dark" in cfg["General"]["ColorScheme"].lower()
        except Exception:
            return None

    def detect_xfce_dark(self):
        path = os.path.expanduser("~/.config/xfce4/xfconf/xfce-perchannel-xml/xsettings.xml")
        if not os.path.exists(path):
            return None
        try:
            root = ET.parse(path).getroot()
            for prop in root.iter("property"):
                if prop.get("name") == "ThemeName":
                    return "dark" in prop.get("value", "").lower()
        except Exception:
            pass
        return None

    def detect_lxqt_dark(self):
        path = os.path.expanduser("~/.config/lxqt/session.conf")
        if not os.path.exists(path):
            return None
        cfg = configparser.ConfigParser(strict=False, interpolation=None)
        try:
            cfg.read(path)
            return "dark" in cfg["General"]["theme"].lower()
        except Exception:
            return None

    def detect_env_dark(self):
        for var in ["GTK_THEME", "QT_QPA_PLATFORMTHEME"]:
            if var in os.environ and "dark" in os.environ[var].lower():
                return True
        return None

    def update_theme(self):
        detectors = [
            self.detect_qt_dark,
            self.detect_gnome_dark,
            self.detect_cinnamon_dark,
            self.detect_mate_dark,
            self.detect_kde_dark,
            self.detect_xfce_dark,
            self.detect_lxqt_dark,
            self.detect_env_dark,
        ]
        for fn in detectors:
            result = fn()
            if result is not None:
                self.cached_dark = result
                return
        self.cached_dark = False

    def is_dark(self):
        return self.cached_dark


# ---------------------------------------------------------
# MAIN APP
# ---------------------------------------------------------
TREND_TEXT = {1: "▲ steigt", -1: "▼ fällt", 0: "● stabil"}
TREND_SYM = {1: "▲", -1: "▼", 0: ""}


class MacFanTray:
    def __init__(self):
        self.app = QApplication(sys.argv)
        self.app.setQuitOnLastWindowClosed(False)
        signal.signal(signal.SIGTERM, lambda *_: self.app.quit())
        signal.signal(signal.SIGINT, lambda *_: self.app.quit())

        self.theme = ThemeDetector()

        self.hw = None
        self.cpu_path = None
        self.gpu_path = None
        self.resolve_paths()

        self.menu = QMenu()
        self.info_action = self.menu.addAction("Loading…")
        self.info_action.setDisabled(True)
        self.menu.addSeparator()
        refresh_action = self.menu.addAction("Refresh Now")
        refresh_action.triggered.connect(self.update)
        quit_action = self.menu.addAction("Quit")
        quit_action.triggered.connect(self.app.quit)

        if not QSystemTrayIcon.isSystemTrayAvailable():
            print("macfan-tray: kein System-Tray verfügbar "
                  "(GNOME: AppIndicator-Extension nötig).", file=sys.stderr)

        self.tray = QSystemTrayIcon()
        self.tray.setContextMenu(self.menu)

        # Anzeigezustand
        self.icon_cache = {}
        self.last_icon_key = None
        self.last_notify = None         # monotonic-Zeit der letzten Meldung
        self.cur_weighted = None
        self.level = None
        self.trend_dir = 0
        self.history = deque()          # (monotonic-Zeit, gewichtete Temperatur)
        self.blink_alt = False

        self.blink_timer = QTimer()
        self.blink_timer.timeout.connect(self.on_blink)

        self.timer = QTimer()
        self.timer.timeout.connect(self.update)
        self.timer.start(IDLE_MS)
        self.update()                 # setzt das erste Icon ...
        self.tray.setVisible(True)    # ... bevor der Tray sichtbar wird

    def resolve_paths(self):
        self.hw = find_hwmon()
        if self.hw:
            self.cpu_path = find_temp(self.hw, CPU_LABEL, CPU_FALLBACK)
            self.gpu_path = find_temp(self.hw, GPU_LABEL, GPU_FALLBACK)
        else:
            self.cpu_path = self.gpu_path = None

    def hw_valid(self):
        """hwmonN kann sich nach Modul-Reload ändern - Name prüfen, nicht nur Existenz."""
        return bool(self.hw) and read_str(os.path.join(self.hw, "name")) == "applesmc"

    # --- Icon -------------------------------------------------
    def apply_icon(self):
        """Icon setzen; neu zeichnen nur, wenn sich Füllstand, Stufe, Trend, Blinkphase
        oder Theme ändern."""
        dark = self.theme.is_dark()
        w = None
        if self.cur_weighted is not None:
            w = max(ICON_MIN_TEMP, min(ICON_MAX_TEMP, self.cur_weighted))
        alt = self.blink_alt and is_critical(self.level)
        key = (w, self.level, self.trend_dir, alt, dark)
        if key == self.last_icon_key:
            return
        if key not in self.icon_cache:
            if len(self.icon_cache) > 400:      # Speicher begrenzen
                self.icon_cache.clear()
            self.icon_cache[key] = build_icon(w, self.level, self.trend_dir, alt, dark)
        self.tray.setIcon(self.icon_cache[key])
        self.last_icon_key = key

    def on_blink(self):
        self.blink_alt = not self.blink_alt
        self.apply_icon()

    def update_blink(self):
        if is_critical(self.level):
            if not self.blink_timer.isActive():
                self.blink_alt = True
                self.blink_timer.start(BLINK_MS)
        elif self.blink_timer.isActive():
            self.blink_timer.stop()
            self.blink_alt = False

    def set_interval(self, ms):
        if self.timer.interval() != ms:
            self.timer.setInterval(ms)

    def reset_state(self):
        """Kein Messwert: nichts anzeigen, was wie 'kalt' aussieht."""
        self.cur_weighted = None
        self.level = None
        self.trend_dir = 0
        self.history.clear()
        self.update_blink()
        self.apply_icon()
        self.set_interval(IDLE_MS)

    # --- Update -----------------------------------------------
    def update(self):
        if not self.hw_valid():
            self.resolve_paths()
        if not self.hw:
            self.reset_state()
            self.info_action.setText("applesmc hwmon nicht gefunden")
            self.tray.setToolTip("applesmc hwmon nicht gefunden")
            return

        cpu_raw = read_int(self.cpu_path)
        gpu_raw = read_int(self.gpu_path)
        fan = read_int(os.path.join(self.hw, "fan1_input"))
        target = read_int(os.path.join(self.hw, "fan1_target"))
        pwm = read_str(os.path.join(self.hw, "pwm1_enable"))

        # Steuerung: 1 = manuell, 2 (bzw. 0) = SMC-Automatik
        ctrl = "manuell" if pwm == "1" else "Automatik" if pwm in ("0", "2") else "?"
        fan_txt = f"{fan} RPM" if fan is not None else "?"
        target_txt = f"{target} RPM" if target is not None else "?"

        if cpu_raw is None or gpu_raw is None:
            self.reset_state()
            text = f"Sensor nicht lesbar | Fan: {fan_txt} | {ctrl}"
            self.info_action.setText(text)
            self.tray.setToolTip(text.replace(" | ", "\n"))
            return

        cpu = cpu_raw // 1000
        gpu = gpu_raw // 1000
        weighted = weighted_temp(cpu, gpu)

        # Trend über ein gleitendes Zeitfenster
        now = time.monotonic()
        self.history.append((now, weighted))
        while now - self.history[0][0] > TREND_WINDOW_S:
            self.history.popleft()
        delta = weighted - self.history[0][1]
        self.trend_dir = 1 if delta >= TREND_DELTA else -1 if delta <= -TREND_DELTA else 0

        prev_level = self.level
        self.level = heat_level(weighted, prev_level)
        self.cur_weighted = weighted
        level_name = HEAT_LEVELS[self.level][1]

        self.update_blink()
        self.apply_icon()

        # Schnell abfragen, solange etwas passiert oder es warm ist
        active = self.level >= ACTIVE_FROM_LEVEL or delta != 0
        self.set_interval(ACTIVE_MS if active else IDLE_MS)

        mode = "COOL" if weighted < COOL_BELOW else "NORMAL" if weighted < HOT_FROM else "HOT"

        head = f"{level_name} {TREND_SYM[self.trend_dir]}".strip()
        self.info_action.setText(
            f"{head} | CPU: {cpu}°C | GPU: {gpu}°C | Fan: {fan_txt} | "
            f"Target: {target_txt} | {mode} | {ctrl}"
        )
        self.tray.setToolTip(
            f"Hitzegrad: {level_name} ({TREND_TEXT[self.trend_dir]})\n"
            f"CPU: {cpu}°C\nGPU: {gpu}°C\nGewichtet: {weighted}°C\n"
            f"Fan: {fan_txt}\nTarget: {target_txt}\n"
            f"Mode: {mode}\nSteuerung: {ctrl}"
        )

        if (NOTIFY_CRITICAL and is_critical(self.level) and not is_critical(prev_level)
                and (self.last_notify is None or now - self.last_notify >= NOTIFY_COOLDOWN_S)):
            self.last_notify = now
            self.tray.showMessage(
                "MacFanTray",
                f"Kritische Temperatur: {weighted}°C\nCPU {cpu}°C | GPU {gpu}°C | Fan {fan_txt}",
                QSystemTrayIcon.MessageIcon.Warning,
                6000
            )

    def run(self):
        sys.exit(self.app.exec())


if __name__ == "__main__":
    MacFanTray().run()
