import sys
import math
import json
import av

from PyQt6.QtWidgets import (
    QApplication, QWidget, QLabel,
    QFileDialog, QVBoxLayout, QMainWindow,
    QPushButton, QHBoxLayout, QSlider, QStatusBar
)
from PyQt6.QtGui import QImage, QPixmap, QAction
from PyQt6.QtCore import QTimer, Qt, QSize

from klvdata.streamparser import StreamParser


# ─────────────────────────────────────────────
#  Footprint Calculator (modèle terre plate)
# ─────────────────────────────────────────────

class FootprintCalculator:
    """
    Calcule le footprint au sol (zone observée par le capteur)
    à partir des métadonnées MISB ST 0601.

    Modèle : terre locale plate, sans DEM.
    """

    EARTH_RADIUS_M = 6_371_000.0
    M_PER_DEG_LAT  = 111_320.0  # mètres par degré de latitude

    def __init__(self):
        self.last_footprint = None  # liste de (lat, lon) ou None

    # --------------------------------------------------

    def meters_to_deg_lat(self, meters: float) -> float:
        return meters / self.M_PER_DEG_LAT

    def meters_to_deg_lon(self, meters: float, latitude_deg: float) -> float:
        cos_lat = math.cos(math.radians(latitude_deg))
        if abs(cos_lat) < 1e-9:
            return 0.0
        return meters / (self.M_PER_DEG_LAT * cos_lat)

    # --------------------------------------------------

    def compute(self, meta: dict) -> dict | None:
        """
        Retourne un dict GeoJSON-ready avec le footprint et le point capteur,
        ou None si les métadonnées sont insuffisantes.

        Clés retournées :
          - sensor_lat, sensor_lon, sensor_alt
          - heading, pitch, roll, fov_h
          - slant_range   : distance oblique capteur → sol (m)
          - ground_range  : distance au nadir projeté (m)
          - footprint_width  : largeur au sol (m)
          - footprint_polygon : liste de 4 (lat, lon) dans l'ordre NO, NE, SE, SO
        """
        try:
            lat  = float(meta.get("SensorLatitude",           0))
            lon  = float(meta.get("SensorLongitude",          0))
            alt  = float(meta.get("SensorTrueAltitude",       0))   # mètres MSL
            hdg  = float(meta.get("PlatformHeadingAngle",     0))   # degrés, 0=Nord
            ptch = float(meta.get("PlatformPitchAngle",       0))   # degrés, + = nez haut
            fov  = float(meta.get("SensorHorizontalFieldOfView", 45))  # degrés
        except (TypeError, ValueError):
            return None

        if alt <= 0:
            return None

        # --- Angle de dépression effectif (regardant vers le bas) ---
        # Le capteur regarde vers l'avant-bas selon le pitch de la plateforme.
        # On suppose ici que la caméra regarde à nadir + pitch platform.
        depression_angle = 90.0 + ptch   # ptch négatif (nez bas) → > 90° par rapport au sol
        depression_deg   = max(1.0, min(89.0, depression_angle))  # clamp

        # --- Slant range (distance oblique) ---
        slant_range = alt / math.sin(math.radians(depression_deg))

        # --- Ground range (distance horizontale au centre de l'image) ---
        ground_range = slant_range * math.cos(math.radians(depression_deg))

        # --- Largeur au sol selon le FOV ---
        footprint_width  = 2.0 * slant_range * math.tan(math.radians(fov / 2.0))

        # --- Centre projeté au sol (le long du heading) ---
        hdg_rad = math.radians(hdg)
        d_north_center = ground_range * math.cos(hdg_rad)
        d_east_center  = ground_range * math.sin(hdg_rad)

        center_lat = lat + self.meters_to_deg_lat(d_north_center)
        center_lon = lon + self.meters_to_deg_lon(d_east_center, lat)

        # --- Vecteur perpendiculaire au heading (pour la largeur) ---
        perp_rad = hdg_rad + math.pi / 2.0
        half_w   = footprint_width / 2.0

        d_north_perp = half_w * math.cos(perp_rad)
        d_east_perp  = half_w * math.sin(perp_rad)

        # --- Profondeur (dimension avant/arrière) : approximée = footprint_width * ratio ---
        # On prend un aspect ratio 16/9 pour l'empreinte
        footprint_depth = footprint_width * (9.0 / 16.0)
        half_d = footprint_depth / 2.0

        d_north_fwd = half_d * math.cos(hdg_rad)
        d_east_fwd  = half_d * math.sin(hdg_rad)

        # --- 4 coins du polygone (NO, NE, SE, SO dans le repère heading) ---
        corners = []
        for (sign_fwd, sign_lat) in [(+1, -1), (+1, +1), (-1, +1), (-1, -1)]:
            cn = center_lat + self.meters_to_deg_lat(
                sign_fwd * d_north_fwd + sign_lat * d_north_perp
            )
            ce = center_lon + self.meters_to_deg_lon(
                sign_fwd * d_east_fwd + sign_lat * d_east_perp,
                lat
            )
            corners.append((cn, ce))

        self.last_footprint = corners

        return {
            "sensor_lat":        lat,
            "sensor_lon":        lon,
            "sensor_alt":        alt,
            "heading":           hdg,
            "pitch":             ptch,
            "fov_h":             fov,
            "slant_range":       round(slant_range, 1),
            "ground_range":      round(ground_range, 1),
            "footprint_width":   round(footprint_width, 1),
            "footprint_polygon": corners,
        }

    # --------------------------------------------------

    def to_geojson(self, result: dict) -> str:
        """Sérialise le footprint en GeoJSON (FeatureCollection)."""
        if not result:
            return "{}"

        polygon_coords = [
            [lon, lat]
            for lat, lon in result["footprint_polygon"]
        ]
        polygon_coords.append(polygon_coords[0])  # fermeture du polygone

        feature = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [result["sensor_lon"], result["sensor_lat"]]
                    },
                    "properties": {
                        "type":    "sensor_position",
                        "alt":     result["sensor_alt"],
                        "heading": result["heading"],
                    }
                },
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [polygon_coords]
                    },
                    "properties": {
                        "type":            "footprint",
                        "slant_range_m":   result["slant_range"],
                        "ground_range_m":  result["ground_range"],
                        "width_m":         result["footprint_width"],
                        "fov_h_deg":       result["fov_h"],
                    }
                }
            ]
        }
        return json.dumps(feature, indent=2)


# ─────────────────────────────────────────────
#  Drone FMV Player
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
        self.resize(1100, 750)

        self.fp_calc = FootprintCalculator()

        self._build_ui()
        self._init_player()

    # --------------------------------------------------

    def _build_ui(self):
        self.central = QWidget()
        self.setCentralWidget(self.central)
        self.main_layout = QVBoxLayout(self.central)
        self.main_layout.setContentsMargins(4, 4, 4, 4)

        # --- Video area ---
        self.video_label = QLabel()
        self.video_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video_label.setStyleSheet("background-color: black;")
        self.video_label.setMinimumSize(640, 360)
        self.main_layout.addWidget(self.video_label, stretch=1)

        # --- Overlay (HUD) ---
        self.overlay_label = QLabel(self.video_label)
        self.overlay_label.setStyleSheet("""
            color: #00ff88;
            font-family: 'Courier New', monospace;
            font-size: 13px;
            background: rgba(0, 0, 0, 170);
            border: 1px solid #00ff88;
            border-radius: 4px;
            padding: 8px 12px;
        """)
        self.overlay_label.move(12, 12)
        self.overlay_label.raise_()

        # --- Footprint overlay (bottom-right) ---
        self.fp_overlay = QLabel(self.video_label)
        self.fp_overlay.setStyleSheet("""
            color: #ffaa00;
            font-family: 'Courier New', monospace;
            font-size: 12px;
            background: rgba(0, 0, 0, 170);
            border: 1px solid #ffaa00;
            border-radius: 4px;
            padding: 6px 10px;
        """)
        self.fp_overlay.raise_()

        # --- Controls ---
        ctrl = QHBoxLayout()
        self.main_layout.addLayout(ctrl)

        self.play_button = QPushButton("⏸ Pause")
        self.play_button.setFixedWidth(90)
        self.play_button.clicked.connect(self.toggle_play)
        ctrl.addWidget(self.play_button)

        self.export_btn = QPushButton("💾 Export GeoJSON")
        self.export_btn.clicked.connect(self.export_geojson)
        self.export_btn.setEnabled(False)
        ctrl.addWidget(self.export_btn)

        ctrl.addStretch()

        # --- Status bar ---
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("Aucun fichier chargé.")

        # --- Menu ---
        menu = self.menuBar()
        file_menu = menu.addMenu("Fichier")

        open_act = QAction("Ouvrir un fichier .ts…", self)
        open_act.setShortcut("Ctrl+O")
        open_act.triggered.connect(self.open_file)
        file_menu.addAction(open_act)

        export_act = QAction("Exporter le footprint GeoJSON…", self)
        export_act.triggered.connect(self.export_geojson)
        file_menu.addAction(export_act)

        file_menu.addSeparator()
        quit_act = QAction("Quitter", self)
        quit_act.setShortcut("Ctrl+Q")
        quit_act.triggered.connect(self.close)
        file_menu.addAction(quit_act)

    # --------------------------------------------------

    def _init_player(self):
        self.container       = None
        self.video_stream    = None
        self.data_stream     = None
        self.demux           = None
        self.latest_metadata = {}
        self.last_fp_result  = None
        self.playing         = False
        self.current_pixmap  = None
        self.frame_duration_ms = 33  # ~30 fps par défaut

        self.timer = QTimer()
        self.timer.timeout.connect(self.next_packet)

    # --------------------------------------------------
    #  File handling
    # --------------------------------------------------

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
            self.status.showMessage(f"Erreur : {e}")
            return

        streams = self.container.streams

        try:
            self.video_stream = next(s for s in streams if s.type == "video")
        except StopIteration:
            self.status.showMessage("Aucun flux vidéo trouvé dans ce fichier.")
            return

        self.data_stream = next((s for s in streams if s.type == "data"), None)

        # Calcul de la durée de frame pour le timer
        if self.video_stream.average_rate:
            fps = float(self.video_stream.average_rate)
            self.frame_duration_ms = max(1, int(1000 / fps))
        else:
            self.frame_duration_ms = 33

        to_demux = [self.video_stream]
        if self.data_stream:
            to_demux.append(self.data_stream)
        self.demux = self.container.demux(*to_demux)

        self.latest_metadata = {}
        self.last_fp_result  = None
        self.export_btn.setEnabled(False)
        self.playing = True
        self.play_button.setText("⏸ Pause")

        import os
        self.status.showMessage(f"Lecture : {os.path.basename(filename)}")
        self.timer.start(self.frame_duration_ms)

    # --------------------------------------------------
    #  Playback
    # --------------------------------------------------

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

    # --------------------------------------------------

    def _handle_video_packet(self, packet):
        try:
            for frame in packet.decode():
                img = frame.to_ndarray(format="rgb24")
                h, w, _ = img.shape
                qt_img = QImage(img.data, w, h, 3 * w, QImage.Format.Format_RGB888)
                self.current_pixmap = QPixmap.fromImage(qt_img)
                self.update_video_display()
                self.update_overlay()
        except Exception as e:
            self.status.showMessage(f"Erreur décodage vidéo : {e}")

    def _handle_data_packet(self, packet):
        raw = bytes(packet)
        if not raw:
            return
        try:
            for klv in StreamParser(raw):
                for element in klv.items.values():
                    name  = element.name
                    value = element.value
                    # Extraire la valeur numérique si disponible
                    if hasattr(value, "value"):
                        value = value.value
                    self.latest_metadata[name] = value
        except Exception:
            pass  # Paquet corrompu ou format inconnu

        # Recalcul du footprint à chaque nouveau paquet KLV
        self.last_fp_result = self.fp_calc.compute(self.latest_metadata)
        if self.last_fp_result:
            self.export_btn.setEnabled(True)
        self.update_overlay()

    # --------------------------------------------------
    #  Display
    # --------------------------------------------------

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
        """Place le footprint overlay en bas à droite de la video_label."""
        self.fp_overlay.adjustSize()
        vw = self.video_label.width()
        fh = self.fp_overlay.height()
        fw = self.fp_overlay.width()
        self.fp_overlay.move(vw - fw - 12, self.video_label.height() - fh - 12)

    def update_overlay(self):
        # --- HUD principal (gauche) ---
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

        # --- Footprint overlay (droite) ---
        fp = self.last_fp_result
        if fp:
            fp_lines = [
                "── FOOTPRINT ──────────────────",
                f"  Slant range  : {fp['slant_range']:>8.1f} m",
                f"  Ground range : {fp['ground_range']:>8.1f} m",
                f"  Largeur sol  : {fp['footprint_width']:>8.1f} m",
                f"  FOV horiz.   : {fp['fov_h']:>8.1f} °",
            ]
            self.fp_overlay.setText("\n".join(fp_lines))
        else:
            self.fp_overlay.setText("")

        self._reposition_fp_overlay()

    # --------------------------------------------------
    #  GeoJSON export
    # --------------------------------------------------

    def export_geojson(self):
        if not self.last_fp_result:
            self.status.showMessage("Aucun footprint disponible à exporter.")
            return

        path, _ = QFileDialog.getSaveFileName(
            self, "Enregistrer le footprint GeoJSON",
            "footprint.geojson", "GeoJSON (*.geojson);;JSON (*.json)"
        )
        if not path:
            return

        geojson_str = self.fp_calc.to_geojson(self.last_fp_result)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(geojson_str)
            self.status.showMessage(f"GeoJSON exporté : {path}")
        except OSError as e:
            self.status.showMessage(f"Erreur export : {e}")


# ─────────────────────────────────────────────

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setApplicationName("Drone FMV Viewer")
    player = DronePlayer()
    player.show()
    sys.exit(app.exec())