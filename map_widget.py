"""
MapWidget : carte Leaflet/OpenStreetMap intégrée via QWebEngineView.

Fonctionnalités :
  - Affiche la position du capteur (marker bleu)
  - Affiche le footprint au sol (polygone orange)
  - Trace la trajectoire GPS (polyline verte)
  - Centrage automatique sur la position courante
  - Bouton "Centrer" pour recaler la vue
"""

import json
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtCore import QUrl, pyqtSlot, QObject
from PyQt6.QtWidgets import QWidget, QVBoxLayout, QPushButton, QHBoxLayout


# ── HTML + JS de la carte (injecté en mémoire) ──────────────────────────────

MAP_HTML = """
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>FMV Map</title>

  <!-- Leaflet CSS -->
  <link rel="stylesheet"
        href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>

  <style>
    * { margin: 0; padding: 0; box-sizing: border-box; }
    html, body, #map { width: 100%; height: 100%; background: #1a1a2e; }

    #controls {
      position: absolute;
      top: 10px; right: 10px;
      z-index: 1000;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .ctrl-btn {
      background: rgba(0,0,0,0.75);
      color: #00ff88;
      border: 1px solid #00ff88;
      border-radius: 4px;
      padding: 6px 10px;
      cursor: pointer;
      font-family: monospace;
      font-size: 12px;
    }
    .ctrl-btn:hover { background: rgba(0,255,136,0.15); }

    #info-box {
      position: absolute;
      bottom: 10px; left: 10px;
      z-index: 1000;
      background: rgba(0,0,0,0.75);
      color: #00ff88;
      border: 1px solid #00ff88;
      border-radius: 4px;
      padding: 8px 12px;
      font-family: monospace;
      font-size: 11px;
      min-width: 220px;
      display: none;
    }
  </style>
</head>
<body>

<div id="map"></div>

<div id="controls">
  <button class="ctrl-btn" onclick="centerOnSensor()">⊕ Centrer</button>
  <button class="ctrl-btn" onclick="toggleTrack()">⟳ Traj.</button>
  <button class="ctrl-btn" onclick="clearTrack()">✕ Effacer traj.</button>
</div>

<div id="info-box" id="info-box"></div>

<!-- Leaflet JS -->
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>

<script>
// ── Initialisation de la carte ───────────────────────────────────────────
var map = L.map('map', {
  center: [48.8566, 2.3522],
  zoom: 14,
  zoomControl: true,
  attributionControl: false
});

// Tuile sombre (CartoDB Dark) — fonctionne offline si mise en cache
L.tileLayer('https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png', {
  maxZoom: 19,
  subdomains: 'abcd'
}).addTo(map);

// Fallback OSM standard
// L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png').addTo(map);

// ── Couches ─────────────────────────────────────────────────────────────
var sensorMarker   = null;
var footprintLayer = null;
var headingArrow   = null;
var trackLine      = null;
var trackCoords    = [];
var trackVisible   = true;
var autoCenter     = true;
var lastLat        = null;
var lastLon        = null;

// ── Icône capteur personnalisée ─────────────────────────────────────────
var sensorIcon = L.divIcon({
  className: '',
  html: '<div style="width:14px;height:14px;background:#00aaff;border:2px solid white;border-radius:50%;box-shadow:0 0 6px #00aaff;"></div>',
  iconSize: [14, 14],
  iconAnchor: [7, 7]
});

// ── Mise à jour principale ───────────────────────────────────────────────
function updateMap(data) {
  var d = JSON.parse(data);

  lastLat = d.lat;
  lastLon = d.lon;

  // -- Marker capteur --
  if (!sensorMarker) {
    sensorMarker = L.marker([d.lat, d.lon], {icon: sensorIcon})
      .addTo(map)
      .bindPopup('');
  } else {
    sensorMarker.setLatLng([d.lat, d.lon]);
  }
  sensorMarker.setPopupContent(
    '<b>Capteur</b><br>' +
    'Lat: ' + d.lat.toFixed(6) + '<br>' +
    'Lon: ' + d.lon.toFixed(6) + '<br>' +
    'Alt: ' + d.alt.toFixed(1) + ' m<br>' +
    'Hdg: ' + d.heading.toFixed(1) + '°'
  );

  // -- Flèche cap (heading) --
  if (headingArrow) { map.removeLayer(headingArrow); }
  var arrowLen = 0.003; // degrés (~300m) pour la longueur de la flèche
  var hdgRad   = d.heading * Math.PI / 180;
  var endLat   = d.lat + arrowLen * Math.cos(hdgRad);
  var endLon   = d.lon + arrowLen * Math.sin(hdgRad);
  headingArrow = L.polyline(
    [[d.lat, d.lon], [endLat, endLon]],
    {color: '#00aaff', weight: 2, opacity: 0.8}
  ).addTo(map);

  // -- Footprint polygon --
  if (footprintLayer) { map.removeLayer(footprintLayer); }
  if (d.footprint && d.footprint.length === 4) {
    var latlngs = d.footprint.map(function(p){ return [p[0], p[1]]; });
    footprintLayer = L.polygon(latlngs, {
      color:       '#ff8800',
      weight:      2,
      opacity:     0.9,
      fillColor:   '#ff8800',
      fillOpacity: 0.15
    }).addTo(map);
  }

  // -- Trajectoire --
  trackCoords.push([d.lat, d.lon]);
  if (trackLine) { map.removeLayer(trackLine); }
  if (trackVisible && trackCoords.length > 1) {
    trackLine = L.polyline(trackCoords, {
      color: '#00ff88', weight: 2, opacity: 0.6, dashArray: '4 4'
    }).addTo(map);
  }

  // -- Auto-center --
  if (autoCenter) {
    map.setView([d.lat, d.lon], map.getZoom());
  }

  // -- Info box --
  var box = document.getElementById('info-box');
  box.style.display = 'block';
  box.innerHTML =
    '<b>Footprint</b><br>' +
    'Slant range : ' + (d.slant_range  || '—') + ' m<br>' +
    'Ground range: ' + (d.ground_range || '—') + ' m<br>' +
    'Largeur sol : ' + (d.fp_width     || '—') + ' m<br>' +
    'Traj. pts   : ' + trackCoords.length;
}

function centerOnSensor() {
  if (lastLat !== null) {
    map.setView([lastLat, lastLon], 15);
    autoCenter = true;
  }
}

function toggleTrack() {
  trackVisible = !trackVisible;
  if (!trackVisible && trackLine) {
    map.removeLayer(trackLine);
    trackLine = null;
  }
}

function clearTrack() {
  trackCoords = [];
  if (trackLine) { map.removeLayer(trackLine); trackLine = null; }
}

// Désactive l'auto-center si l'utilisateur déplace la carte manuellement
map.on('dragstart', function() { autoCenter = false; });

// ── Export GeoJSON depuis JS ─────────────────────────────────────────────
function getTrackGeoJSON() {
  if (trackCoords.length < 2) return '{}';
  return JSON.stringify({
    type: 'Feature',
    geometry: {
      type: 'LineString',
      coordinates: trackCoords.map(function(p){ return [p[1], p[0]]; })
    },
    properties: { name: 'sensor_track' }
  });
}
</script>
</body>
</html>
"""


# ── Widget Python ────────────────────────────────────────────────────────────

class MapWidget(QWidget):
    """
    Widget PyQt6 encapsulant une carte Leaflet/OSM.
    Communique avec le JS via page().runJavaScript().
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.web = QWebEngineView()
        self.web.setHtml(MAP_HTML, QUrl("about:blank"))
        layout.addWidget(self.web)

    # --------------------------------------------------

    def update_position(
        self,
        lat: float,
        lon: float,
        alt: float,
        heading: float,
        footprint_polygon: list | None = None,
        slant_range: float | None = None,
        ground_range: float | None = None,
        fp_width: float | None = None,
    ):
        """
        Envoie les données de position + footprint à la carte JS.

        :param footprint_polygon: liste de 4 tuples (lat, lon)
        """
        payload = {
            "lat":          lat,
            "lon":          lon,
            "alt":          alt,
            "heading":      heading,
            "footprint":    [list(p) for p in footprint_polygon] if footprint_polygon else [],
            "slant_range":  round(slant_range,  1) if slant_range  is not None else None,
            "ground_range": round(ground_range, 1) if ground_range is not None else None,
            "fp_width":     round(fp_width,     1) if fp_width     is not None else None,
        }
        js_data = json.dumps(payload)
        self.web.page().runJavaScript(f"updateMap({json.dumps(js_data)});")

    # --------------------------------------------------

    def get_track_geojson(self, callback):
        """
        Récupère la trajectoire GPS depuis le JS sous forme de GeoJSON string.
        :param callback: fonction(str) appelée avec le GeoJSON
        """
        self.web.page().runJavaScript("getTrackGeoJSON();", callback)

    def clear_track(self):
        self.web.page().runJavaScript("clearTrack();")