#!/usr/bin/python3
# macfan-tray - Tray-Anzeige zu macfan (applesmc-hwmon-ABI, Linux 7.3+)
#
# Rein lesend, braucht kein root. Die Soll-Drehzahl wird direkt aus
# fan1_target gelesen (das, was der Kernel wirklich übernommen hat) statt
# die Kurve aus macfan nachzurechnen - so passt die Anzeige auch dann, wenn
# der Kernel Werte oberhalb von fan1_max (read-only ab 7.3) begrenzt.
#
# Muss zu macfan passen: Labels, Gewichte, MIN_TEMP, MAX_TEMP.

import sys
import os
import glob
import signal
import subprocess
import configparser
import xml.etree.ElementTree as ET

from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QMenu
from PyQt6.QtGui import QIcon, QPixmap, QPainter, QPainterPath, QColor, QPen, QGuiApplication
from PyQt6.QtCore import QTimer, Qt, QRectF

# ---------------------------------------------------------
# CONFIG (muss zu macfan passen)
# ---------------------------------------------------------
CPU_LABEL = "TCXc"
GPU_LABEL = "TG0d"
CPU_FALLBACK = "temp17_input"
GPU_FALLBACK = "temp25_input"

MIN_TEMP = 40
MAX_TEMP = 65

# Gewichte in Prozent (40 = 0.4, 70 = 0.7), identisch zu macfan
CPU_WEIGHT = 40
GPU_WEIGHT = 70

# Profil-Anzeige (gewichtete Temperatur)
COOL_BELOW = 45
HOT_FROM = 70

UPDATE_MS = 2000
HWMON_ROOT = os.environ.get("MACFAN_HWMON_ROOT", "/sys/class/hwmon")

# Icon: wie fein der Füllstand abgestuft wird (Anzahl Schritte)
ICON_STEPS = 24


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
# DYNAMIC THERMOMETER ICON
# ---------------------------------------------------------
def temp_fraction(weighted):
    """Gewichtete Temperatur auf 0.0 .. 1.0 abbilden (MIN_TEMP .. MAX_TEMP)."""
    frac = (weighted - MIN_TEMP) / (MAX_TEMP - MIN_TEMP)
    return max(0.0, min(1.0, frac))


def fill_color(frac):
    """Grün (kalt) -> Gelb -> Rot (heiß)."""
    hue = int(round(120 * (1.0 - frac)))
    return QColor.fromHsv(hue, 220, 235)


def build_icon(frac, dark):
    """Thermometer zeichnen; die Füllung steigt mit der Temperatur.
    frac=None: kein Messwert -> leeres Thermometer."""
    size = 64
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    outline = QColor(235, 235, 235) if dark else QColor(55, 55, 55)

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

    if frac is not None:
        # Füllung: Kugel immer gefüllt, Röhre steigt mit frac
        level_empty = 46.0   # Oberkante der Kugel
        level_full = 8.0     # Oberkante der Röhre
        level_y = level_empty - frac * (level_empty - level_full)
        p.save()
        p.setClipPath(inner)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fill_color(frac))
        p.drawRect(QRectF(0, level_y, size, size - level_y))
        p.restore()

    # Umriss
    pen = QPen(outline)
    pen.setWidthF(4.0)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(outer)

    # Skalenstriche rechts der Röhre
    tick_pen = QPen(outline)
    tick_pen.setWidthF(3.0)
    tick_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(tick_pen)
    for y in (12, 22, 32):
        p.drawLine(46, y, 54, y)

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

        self.icon_cache = {}
        self.last_icon_key = None
        self.last_mode = None

        self.timer = QTimer()
        self.timer.timeout.connect(self.update)
        self.timer.start(UPDATE_MS)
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

    def set_fill_icon(self, weighted):
        """Icon setzen; neu zeichnen nur, wenn sich Stufe oder Theme ändern.
        weighted=None: kein Messwert."""
        dark = self.theme.is_dark()
        step = None if weighted is None else int(round(temp_fraction(weighted) * ICON_STEPS))
        key = (step, dark)
        if key == self.last_icon_key:
            return
        if key not in self.icon_cache:
            frac = None if step is None else step / ICON_STEPS
            self.icon_cache[key] = build_icon(frac, dark)
        self.tray.setIcon(self.icon_cache[key])
        self.last_icon_key = key

    def update(self):
        if not self.hw_valid():
            self.resolve_paths()
        if not self.hw:
            self.set_fill_icon(None)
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
            # Kein Messwert: nichts anzeigen, was wie 'kalt' aussieht
            self.set_fill_icon(None)
            text = f"Sensor nicht lesbar | Fan: {fan_txt} | {ctrl}"
            self.info_action.setText(text)
            self.tray.setToolTip(text.replace(" | ", "\n"))
            return

        cpu = cpu_raw // 1000
        gpu = gpu_raw // 1000
        weighted = weighted_temp(cpu, gpu)

        self.set_fill_icon(weighted)

        mode = "COOL" if weighted < COOL_BELOW else "NORMAL" if weighted < HOT_FROM else "HOT"

        self.info_action.setText(
            f"CPU: {cpu}°C | GPU: {gpu}°C | Fan: {fan_txt} | Target: {target_txt} | {mode} | {ctrl}"
        )
        self.tray.setToolTip(
            f"CPU: {cpu}°C\nGPU: {gpu}°C\nFan: {fan_txt}\nTarget: {target_txt}\n"
            f"Mode: {mode}\nSteuerung: {ctrl}"
        )

        if mode != self.last_mode:
            if self.last_mode is not None:
                self.tray.showMessage(
                    "MacFanTray",
                    f"Profil gewechselt: {mode}\nCPU {cpu}°C | GPU {gpu}°C | Fan {fan_txt} | Ziel {target_txt}",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000
                )
            self.last_mode = mode

    def run(self):
        sys.exit(self.app.exec())


if __name__ == "__main__":
    MacFanTray().run()
