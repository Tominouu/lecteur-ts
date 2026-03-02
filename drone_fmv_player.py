"""
Drone FMV Player — PyQt6 + PyAV + klvdata + Leaflet
Lecture vidéo MPEG-TS avec métadonnées KLV (MISB ST 0601)
et carte géospatiale intégrée.
"""

from curses import meta
import sys
import math
import json
import os

import av

from PyQt6.QtWidgets import (
    QApplication, QWidget, QLabel,
    QFileDialog, QVBoxLayout, QMainWindow,
    QPushButton, QHBoxLayout, QStatusBar,
    QSplitter
)
from PyQt6.QtGui import QImage, QPixmap, QAction
from PyQt6.QtCore import QTimer, Qt

from klvdata.streamparser import StreamParser
from map_widget import MapWidget


# ─────────────────────────────────────────────
#  Footprint Calculator
# ─────────────────────────────────────────────

class FootprintCalculator:
    M_PER_DEG_LAT = 111_320.0

    def meters_to_deg_lat(self, m):
        return m / self.M_PER_DEG_LAT

    def meters_to_deg_lon(self, m, lat_deg):
        cos_lat = math.cos(math.radians(lat_deg))
        return 0.0 if abs(cos_lat) < 1e-9 else m / (self.M_PER_DEG_LAT * cos_lat)

    def compute(self, meta: dict) -> dict | None:
        try:
            lat   = float(meta.get("SensorLatitude",               0))
            lon   = float(meta.get("SensorLongitude",              0))
            alt   = float(meta.get("SensorTrueAltitude",           0))
            hdg   = float(meta.get("PlatformHeadingAngle",         0))
            fov_h = float(meta.get("SensorHorizontalFieldOfView", 45))
        except (TypeError, ValueError):
            return None

        if alt <= 0 or (lat == 0 and lon == 0):
            return None

        # ── 1. Angle de dépression réel du capteur ───────────────────────────
        # Priorité 1 : SlantRange + position au sol (le plus précis)
        # Priorité 2 : SensorRelativeElevationAngle (angle gimbal)
        # Priorité 3 : SensorElevationAngle
        # Fallback   : on suppose nadir (-90°), ground_range = 0

        slant_range_klv = meta.get("SlantRange")  # en mètres si présent

        sensor_rel_el = meta.get("SensorRelativeElevationAngle")  # degrés, -90=nadir
        sensor_el     = meta.get("SensorElevationAngle")          # degrés absolus

        if slant_range_klv is not None:
            # Slant range direct → on en déduit la dépression
            try:
                sr = float(slant_range_klv)
                if sr > 0:
                    sin_dep = min(1.0, alt / sr)
                    depression_deg = math.degrees(math.asin(sin_dep))
                else:
                    depression_deg = 90.0
            except (TypeError, ValueError):
                depression_deg = 90.0

        elif sensor_rel_el is not None:
            # SensorRelativeElevationAngle : -90 = nadir, 0 = horizontal
            try:
                el = float(sensor_rel_el)
                depression_deg = max(1.0, min(89.9, -el))  # nadir = 90°
            except (TypeError, ValueError):
                depression_deg = 90.0

        elif sensor_el is not None:
            # Angle d'élévation absolu
            try:
                el = float(sensor_el)
                depression_deg = max(1.0, min(89.9, -el))
            except (TypeError, ValueError):
                depression_deg = 90.0

        else:
            # Fallback : caméra nadir (très courant sur les drones FMV)
            depression_deg = 89.9  # quasi-vertical, ground_range ≈ 0

        depression_rad = math.radians(depression_deg)

        # ── 2. Géométrie ─────────────────────────────────────────────────────
        slant_range  = alt / math.sin(depression_rad)
        ground_range = alt / math.tan(depression_rad)  # peut être ~0 si nadir

        # FOV vertical déduit (aspect ratio 16:9)
        fov_v = 2 * math.degrees(
            math.atan(math.tan(math.radians(fov_h / 2)) * (9.0 / 16.0))
        )

        fp_width = 2.0 * slant_range * math.tan(math.radians(fov_h / 2.0))

        half_fov_v = fov_v / 2.0
        dep_far    = max(0.1,  depression_deg - half_fov_v)
        dep_near   = min(89.9, depression_deg + half_fov_v)

        range_far   = alt / math.tan(math.radians(dep_far))
        range_near  = alt / math.tan(math.radians(dep_near))

        half_d_far  = range_far  - ground_range
        half_d_near = ground_range - range_near

        # ── 3. Polygone ──────────────────────────────────────────────────────
        hdg_rad  = math.radians(hdg)
        perp_rad = hdg_rad + math.pi / 2.0
        half_w   = fp_width / 2.0

        offsets = [
            (+half_d_far,  -half_w),
            (+half_d_far,  +half_w),
            (-half_d_near, +half_w),
            (-half_d_near, -half_w),
        ]

        corners = []
        for d_fwd, d_lat in offsets:
            cn = lat + self.meters_to_deg_lat(
                d_fwd * math.cos(hdg_rad) + d_lat * math.cos(perp_rad)
            )
            ce = lon + self.meters_to_deg_lon(
                d_fwd * math.sin(hdg_rad) + d_lat * math.sin(perp_rad),
                lat
            )
            corners.append((cn, ce))

        return {
            "sensor_lat": lat, "sensor_lon": lon, "sensor_alt": alt,
            "heading": hdg, "fov_h": fov_h, "fov_v": round(fov_v, 2),
            "slant_range":       round(slant_range, 1),
            "ground_range":      round(ground_range, 1),
            "footprint_width":   round(fp_width, 1),
            "footprint_depth":   round(half_d_far + half_d_near, 1),
            "footprint_polygon": corners,
        }

    def to_geojson(self, result: dict) -> str:
        coords = [[lon, lat] for lat, lon in result["footprint_polygon"]]
        coords.append(coords[0])
        return json.dumps({
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point",
                                 "coordinates": [result["sensor_lon"], result["sensor_lat"]]},
                    "properties": {"type": "sensor", "alt": result["sensor_alt"],
                                   "heading": result["heading"]}
                },
                {
                    "type": "Feature",
                    "geometry": {"type": "Polygon", "coordinates": [coords]},
                    "properties": {"type": "footprint",
                                   "slant_range_m":  result["slant_range"],
                                   "ground_range_m": result["ground_range"],
                                   "width_m":        result["footprint_width"],
                                   "fov_h_deg":      result["fov_h"]}
                }
            ]
        }, indent=2)


# ─────────────────────────────────────────────
#  Main Window
# ─────────────────────────────────────────────

class DronePlayer(QMainWindow):

    OVERLAY_KEYS = [
        "PrecisionTimeStamp",
        "SensorLatitude",
        "SensorLongitude",
        "SensorTrueAltitude",
        "PlatformHeadingAngle",
        "PlatformPitchAngle",
        "PlatformRollAngle",
        "SensorHorizontalFieldOfView",
    ]

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Drone FMV Viewer")
        self.resize(1400, 800)

        self.fp_calc = FootprintCalculator()
        self._build_ui()
        self._init_player()

    # ── UI ──────────────────────────────────────────────────────────────────

    def _build_ui(self):
        self.central = QWidget()
        self.setCentralWidget(self.central)
        root_layout = QVBoxLayout(self.central)
        root_layout.setContentsMargins(4, 4, 4, 4)
        root_layout.setSpacing(4)

        # ── QSplitter : vidéo (gauche) | carte (droite) ──────────────────
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        root_layout.addWidget(self.splitter, stretch=1)

        # -- Panneau vidéo --
        video_panel = QWidget()
        video_layout = QVBoxLayout(video_panel)
        video_layout.setContentsMargins(0, 0, 0, 0)
        video_layout.setSpacing(0)

        self.video_label = QLabel()
        self.video_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video_label.setStyleSheet("background-color: black;")
        self.video_label.setMinimumSize(480, 270)
        video_layout.addWidget(self.video_label)

        # Overlay HUD (haut-gauche de la vidéo)
        self.overlay_label = QLabel(self.video_label)
        self.overlay_label.setStyleSheet("""
            color: #00ff88;
            font-family: 'Courier New', monospace;
            font-size: 12px;
            background: rgba(0,0,0,170);
            border: 1px solid #00ff88;
            border-radius: 4px;
            padding: 6px 10px;
        """)
        self.overlay_label.move(10, 10)
        self.overlay_label.raise_()

        # Overlay footprint (bas-droite de la vidéo)
        self.fp_overlay = QLabel(self.video_label)
        self.fp_overlay.setStyleSheet("""
            color: #ffaa00;
            font-family: 'Courier New', monospace;
            font-size: 11px;
            background: rgba(0,0,0,170);
            border: 1px solid #ffaa00;
            border-radius: 4px;
            padding: 6px 10px;
        """)
        self.fp_overlay.raise_()

        self.splitter.addWidget(video_panel)

        # -- Panneau carte --
        map_panel = QWidget()
        map_layout = QVBoxLayout(map_panel)
        map_layout.setContentsMargins(0, 0, 0, 0)
        map_layout.setSpacing(0)

        # Label titre carte
        map_title = QLabel("  🗺  Carte géospatiale — OpenStreetMap")
        map_title.setStyleSheet("""
            background: #1e1e2e;
            color: #888;
            font-family: monospace;
            font-size: 11px;
            padding: 4px 8px;
            border-bottom: 1px solid #333;
        """)
        map_layout.addWidget(map_title)

        self.map_widget = MapWidget()
        map_layout.addWidget(self.map_widget)

        self.splitter.addWidget(map_panel)
        self.splitter.setSizes([700, 700])   # 50/50 au démarrage
        self.splitter.setStyleSheet("QSplitter::handle { background: #333; }")

        # ── Barre de contrôles ───────────────────────────────────────────
        ctrl = QHBoxLayout()
        root_layout.addLayout(ctrl)

        self.play_button = QPushButton("⏸ Pause")
        self.play_button.setFixedWidth(90)
        self.play_button.clicked.connect(self.toggle_play)
        ctrl.addWidget(self.play_button)

        self.export_fp_btn = QPushButton("💾 Footprint GeoJSON")
        self.export_fp_btn.clicked.connect(self.export_footprint_geojson)
        self.export_fp_btn.setEnabled(False)
        ctrl.addWidget(self.export_fp_btn)

        self.export_track_btn = QPushButton("🛤 Track GeoJSON")
        self.export_track_btn.clicked.connect(self.export_track_geojson)
        ctrl.addWidget(self.export_track_btn)

        ctrl.addStretch()

        # ── Barre de statut ──────────────────────────────────────────────
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("Aucun fichier chargé — Fichier > Ouvrir un fichier .ts")

        # ── Menu ─────────────────────────────────────────────────────────
        menu = self.menuBar()
        file_menu = menu.addMenu("Fichier")

        open_act = QAction("Ouvrir un fichier .ts…", self)
        open_act.setShortcut("Ctrl+O")
        open_act.triggered.connect(self.open_file)
        file_menu.addAction(open_act)

        file_menu.addSeparator()

        exp_fp = QAction("Exporter footprint GeoJSON…", self)
        exp_fp.triggered.connect(self.export_footprint_geojson)
        file_menu.addAction(exp_fp)

        exp_tr = QAction("Exporter trajectoire GeoJSON…", self)
        exp_tr.triggered.connect(self.export_track_geojson)
        file_menu.addAction(exp_tr)

        file_menu.addSeparator()

        quit_act = QAction("Quitter", self)
        quit_act.setShortcut("Ctrl+Q")
        quit_act.triggered.connect(self.close)
        file_menu.addAction(quit_act)

        view_menu = menu.addMenu("Vue")

        toggle_map_act = QAction("Afficher / Masquer la carte", self)
        toggle_map_act.setShortcut("Ctrl+M")
        toggle_map_act.triggered.connect(self.toggle_map)
        view_menu.addAction(toggle_map_act)

    # ── Player init ──────────────────────────────────────────────────────────

    def _init_player(self):
        self.container           = None
        self.video_stream        = None
        self.data_stream         = None
        self.demux               = None
        self.latest_metadata     = {}
        self.last_fp_result      = None
        self.playing             = False
        self.current_pixmap      = None
        self.frame_duration_ms   = 33
        self._map_update_counter = 0
        self._MAP_UPDATE_EVERY   = 5   # mise à jour carte tous les 5 paquets KLV

        self.timer = QTimer()
        self.timer.timeout.connect(self.next_packet)

    # ── Fichier ──────────────────────────────────────────────────────────────

    def open_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Ouvrir un fichier TS", "",
            "TS Files (*.ts);;All Files (*)"
        )
        if path:
            self.load_video(path)

    def load_video(self, filename: str):
        self.timer.stop()
        if self.container:
            self.container.close()

        try:
            self.container = av.open(filename)
        except Exception as e:
            self.status.showMessage(f"Erreur ouverture : {e}")
            return

        try:
            self.video_stream = next(
                s for s in self.container.streams if s.type == "video"
            )
        except StopIteration:
            self.status.showMessage("Aucun flux vidéo trouvé.")
            return

        self.data_stream = next(
            (s for s in self.container.streams if s.type == "data"), None
        )

        if self.video_stream.average_rate:
            fps = float(self.video_stream.average_rate)
            self.frame_duration_ms = max(1, int(1000 / fps))
        else:
            self.frame_duration_ms = 33

        streams = [self.video_stream]
        if self.data_stream:
            streams.append(self.data_stream)
        self.demux = self.container.demux(*streams)

        self.latest_metadata     = {}
        self.last_fp_result      = None
        self._map_update_counter = 0
        self.export_fp_btn.setEnabled(False)
        self.playing = True
        self.play_button.setText("⏸ Pause")
        self.status.showMessage(f"Lecture : {os.path.basename(filename)}")
        self.map_widget.clear_track()
        self.timer.start(self.frame_duration_ms)

    # ── Lecture ──────────────────────────────────────────────────────────────

    def toggle_play(self):
        if self.playing:
            self.timer.stop()
            self.play_button.setText("▶ Play")
            self.playing = False
        else:
            if self.demux:
                self.timer.start(self.frame_duration_ms)
                self.play_button.setText("⏸ Pause")
                self.playing = True

    def next_packet(self):
        if not self.demux:
            return
        try:
            packet = next(self.demux)
        except StopIteration:
            self.timer.stop()
            self.play_button.setText("▶ Play")
            self.playing = False
            self.status.showMessage("Fin de fichier.")
            return

        if packet.stream.type == "video":
            self._handle_video_packet(packet)
        elif packet.stream.type == "data":
            self._handle_data_packet(packet)

    def _handle_video_packet(self, packet):
        try:
            for frame in packet.decode():
                img    = frame.to_ndarray(format="rgb24")
                h, w, _ = img.shape
                qt_img = QImage(img.data, w, h, 3 * w, QImage.Format.Format_RGB888)
                self.current_pixmap = QPixmap.fromImage(qt_img)
                self.update_video_display()
                self.update_overlay()
        except Exception as e:
            self.status.showMessage(f"Erreur vidéo : {e}")

    def _handle_data_packet(self, packet):
        raw = bytes(packet)
        if not raw:
            return
        try:
            for klv in StreamParser(raw):
                for element in klv.items.values():
                    val = element.value
                    if hasattr(val, "value"):
                        val = val.value
                    self.latest_metadata[element.name] = val
        except Exception:
            pass

        # Footprint
        self.last_fp_result = self.fp_calc.compute(self.latest_metadata)
        if self.last_fp_result:
            self.export_fp_btn.setEnabled(True)

        # Mise à jour carte (throttlée)
        self._map_update_counter += 1
        if self._map_update_counter >= self._MAP_UPDATE_EVERY:
            self._map_update_counter = 0
            self._push_to_map()

        self.update_overlay()

    # ── Carte ────────────────────────────────────────────────────────────────

    def _push_to_map(self):
        """Envoie la position + footprint courants à la carte Leaflet."""
        fp = self.last_fp_result
        if not fp:
            return

        self.map_widget.update_position(
            lat               = fp["sensor_lat"],
            lon               = fp["sensor_lon"],
            alt               = fp["sensor_alt"],
            heading           = fp["heading"],
            footprint_polygon = fp["footprint_polygon"],
            slant_range       = fp["slant_range"],
            ground_range      = fp["ground_range"],
            fp_width          = fp["footprint_width"],
        )

    def toggle_map(self):
        """Affiche/masque le panneau carte."""
        map_panel = self.splitter.widget(1)
        map_panel.setVisible(not map_panel.isVisible())

    # ── Affichage vidéo ──────────────────────────────────────────────────────

    def update_video_display(self):
        if not self.current_pixmap:
            return
        scaled = self.current_pixmap.scaled(
            self.video_label.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.video_label.setPixmap(scaled)

    def resizeEvent(self, event):
        self.update_video_display()
        self._reposition_fp_overlay()
        super().resizeEvent(event)

    def _reposition_fp_overlay(self):
        self.fp_overlay.adjustSize()
        vw = self.video_label.width()
        fh = self.fp_overlay.height()
        fw = self.fp_overlay.width()
        self.fp_overlay.move(vw - fw - 10, self.video_label.height() - fh - 10)

    def update_overlay(self):
        # Dans update_overlay(), ajoute ces champs de debug :
        DEBUG_KEYS = [
            "SlantRange",
            "SensorRelativeElevationAngle", 
            "SensorElevationAngle",
            "PlatformPitchAngle",
        ]
        if not self.latest_metadata:
            self.overlay_label.setText("")
            self.fp_overlay.setText("")
            return

        lines = []
        for key in self.OVERLAY_KEYS:
            val = self.latest_metadata.get(key)
            if val is not None:
                lines.append(f"{key:>34s}: {val}")
        self.overlay_label.setText("\n".join(lines))
        self.overlay_label.adjustSize()

        fp = self.last_fp_result
        if fp:
            self.fp_overlay.setText(
                "── FOOTPRINT ──────────────────\n"
                f"  Slant range  : {fp['slant_range']:>8.1f} m\n"
                f"  Ground range : {fp['ground_range']:>8.1f} m\n"
                f"  Largeur sol  : {fp['footprint_width']:>8.1f} m\n"
                f"  FOV horiz.   : {fp['fov_h']:>8.1f} °"
            )
        else:
            self.fp_overlay.setText("")
        self._reposition_fp_overlay()

    # ── Exports ──────────────────────────────────────────────────────────────

    def export_footprint_geojson(self):
        if not self.last_fp_result:
            self.status.showMessage("Aucun footprint disponible.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Exporter le footprint", "footprint.geojson",
            "GeoJSON (*.geojson);;JSON (*.json)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.fp_calc.to_geojson(self.last_fp_result))
            self.status.showMessage(f"Footprint exporté : {path}")
        except OSError as e:
            self.status.showMessage(f"Erreur export : {e}")

    def export_track_geojson(self):
        """Récupère la trajectoire depuis le JS et l'enregistre."""
        def _save(geojson_str: str):
            if not geojson_str or geojson_str == "{}":
                self.status.showMessage("Trajectoire vide, rien à exporter.")
                return
            path, _ = QFileDialog.getSaveFileName(
                self, "Exporter la trajectoire", "track.geojson",
                "GeoJSON (*.geojson);;JSON (*.json)"
            )
            if not path:
                return
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(geojson_str)
                self.status.showMessage(f"Trajectoire exportée : {path}")
            except OSError as e:
                self.status.showMessage(f"Erreur export : {e}")

        self.map_widget.get_track_geojson(_save)


# ─────────────────────────────────────────────

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setApplicationName("Drone FMV Viewer")
    player = DronePlayer()
    player.show()
    sys.exit(app.exec())