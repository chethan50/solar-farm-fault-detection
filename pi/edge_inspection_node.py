"""
Solar Guardian - Raspberry Pi edge inspection node.

Runs on the Pi next to the panels:
  * RGB camera + YOLO model: finds solar panels and dust/soiling, numbers and crops each panel
  * MLX90640 thermal camera: adaptive-baseline hotspot analysis (mild / severe / critical)
  * RGB + thermal fusion: health score, priority and recommended action per scan
  * Optional local LLM (Ollama phi3:mini) writes a plain-English fault report
  * Live dashboard on port 5001 (Flask + Socket.IO) and sync of every scan to the
    Solar Guardian server (SOLAR_SERVER_URL)

Configuration comes from environment variables:
  SOLAR_MODEL_PATH, SOLAR_SERVER_URL, FLASK_SECRET_KEY
"""
import cv2
import threading
import time
import os
import base64
from datetime import datetime
from flask import Flask, render_template_string, jsonify, request, send_file
from flask_socketio import SocketIO, emit
from ultralytics import YOLO
import numpy as np
# THERMAL IMPORTS from work27.py
import board
import busio
import adafruit_mlx90640
import logging
from scipy import ndimage
import pickle
from collections import deque
import requests  # For GenAI
import json  # For GenAI
import queue
import copy
import socketio as sio_client  # For laptop sync

# =====================================================
# LOGGING SETUP (from work27.py)
# =====================================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# =====================================================
# WEBSOCKET LOW LATENCY CONFIGURATION (from work83.py - UNCHANGED)
# =====================================================
MODEL_PATH = os.getenv("SOLAR_MODEL_PATH", "/home/kali/models/best-10.pt")
CAMERA_ID = 0

# Performance settings
IMG_SIZE = 320  # Smaller = faster
CONF_THRESHOLD = 0.30
IOU_THRESHOLD = 0.45

# Critical settings
JPEG_QUALITY = 45
PROCESS_EVERY_N_FRAMES = 2
CAMERA_WIDTH = 640
CAMERA_HEIGHT = 480

# Save directories (disabled by default)
ENABLE_SAVING = False
BASE_DIR = "/home/kali/solar_yolo"
SAVE_DIR = os.path.join(BASE_DIR, "detections")

# =====================================================
# THERMAL CONFIGURATION (from work27.py)
# =====================================================
THERMAL_JPEG_QUALITY = 60
THERMAL_UPDATE_HZ = 2

# ADAPTIVE THERMAL BASELINE LEARNING
BASELINE_LEARNING_ENABLED = True
BASELINE_SAMPLES_REQUIRED = 20
BASELINE_UPDATE_INTERVAL = 300

# THERMAL THRESHOLDS
TEMP_NORMAL_DEVIATION = 3.0
TEMP_ELEVATED_DEVIATION = 6.0
TEMP_WARNING_DEVIATION = 10.0

ABSOLUTE_NORMAL_DELTA = 8.0
ABSOLUTE_ELEVATED_DELTA = 12.0
ABSOLUTE_WARNING_DELTA = 18.0

HOTSPOT_MILD_THRESHOLD = 6.0
HOTSPOT_SEVERE_THRESHOLD = 10.0
HOTSPOT_CRITICAL_THRESHOLD = 15.0

MIN_HOTSPOT_SIZE = 25
HOTSPOT_AREA_SEVERE = 0.08
HOTSPOT_AREA_CRITICAL = 0.15

# GenAI Settings (from work27.py)
LLM_MODEL ="phi3:mini"
OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_TIMEOUT = 180  # Increased from 20 to 60 seconds
GENAI_TEMPERATURE = 0.3
GENAI_MAX_TOKENS = 400

# Thermal directories
THERMAL_SAVE_DIR = os.path.join(BASE_DIR, "thermal_hotspot")
FUSION_SAVE_DIR = os.path.join(BASE_DIR, "fusion_reports")
BASELINE_FILE = os.path.join(BASE_DIR, "thermal_baseline.pkl")

# NEW: Panel crops directory and captured images
PANEL_CROPS_DIR = os.path.join(BASE_DIR, "panel_crops")
CAPTURED_IMAGES_DIR = os.path.join(BASE_DIR, "captured_images")

# NEW: Local analysis records saved on Pi
ANALYSIS_RECORDS_DIR = os.path.join(BASE_DIR, "analysis_records")

for directory in [THERMAL_SAVE_DIR, FUSION_SAVE_DIR, PANEL_CROPS_DIR, CAPTURED_IMAGES_DIR, ANALYSIS_RECORDS_DIR]:
    os.makedirs(directory, exist_ok=True)

# =====================================================
# LAPTOP SYNC CONFIGURATION  ← CHANGE IP TO YOUR LAPTOP
# =====================================================
LAPTOP_URL = os.getenv("SOLAR_SERVER_URL", "http://localhost:3000")   # Solar Guardian server (port 3000)
ENABLE_LAPTOP_SYNC = True

# =====================================================
# LAPTOP SYNC CLIENT (sends RGB + thermal + report)
# =====================================================
class LaptopSyncClient:
    def __init__(self, laptop_url):
        self.laptop_url = laptop_url
        self.sio = None
        self.connected = False

    def connect(self):
        try:
            logger.info(f"🔌 Connecting to laptop at {self.laptop_url}...")
            self.sio = sio_client.Client(
                reconnection=True,
                reconnection_attempts=0,
                reconnection_delay=5
            )

            @self.sio.on('connect')
            def on_connect():
                self.connected = True
                logger.info(f"✅ Connected to laptop at {self.laptop_url}")

            @self.sio.on('disconnect')
            def on_disconnect():
                self.connected = False
                logger.warning("⚠️ Disconnected from laptop")

            try:
                self.sio.connect(self.laptop_url, transports=['websocket', 'polling'])
            except Exception:
                self.sio.connect(self.laptop_url, transports=['polling'])
            return True
        except Exception as e:
            logger.error(f"❌ Failed to connect to laptop: {e}")
            self.connected = False
            return False

    def send_analysis_result(
        self,
        capture_id,
        report,
        frame_path,
        panel_crops,
        thermal_image_bytes,
        thermal_data,
        alert_id=None,
        panel_id=None,
        row_number=None
    ):
        """Send RGB image + thermal image + panel crops + report to laptop"""
        if not self.connected or not self.sio:
            logger.warning("⚠️ Not connected to laptop, skipping send")
            return False
        try:
            # Encode main RGB captured image
            with open(frame_path, 'rb') as f:
                frame_b64 = base64.b64encode(f.read()).decode('utf-8')

            # Encode thermal image (from in-memory bytes captured at analysis time)
            thermal_b64 = base64.b64encode(thermal_image_bytes).decode('utf-8') \
                          if thermal_image_bytes else None

            # Decode thermal snapshot once so we can build thermal crops per panel
            thermal_img = None
            if thermal_image_bytes:
                try:
                    thermal_np = np.frombuffer(thermal_image_bytes, dtype=np.uint8)
                    thermal_img = cv2.imdecode(thermal_np, cv2.IMREAD_COLOR)
                except Exception:
                    thermal_img = None

            # Encode individual panel crop images
            crops_data = []
            for panel in panel_crops:
                rgb_crop_b64 = None
                if panel.get('crop_path') and os.path.exists(panel['crop_path']):
                    with open(panel['crop_path'], 'rb') as f:
                        rgb_crop_b64 = base64.b64encode(f.read()).decode('utf-8')

                x1 = y1 = x2 = y2 = 0
                bbox = panel.get('bbox')
                if bbox and len(bbox) == 4:
                    x1, y1, x2, y2 = [int(v) for v in bbox]

                thermal_crop_b64 = None
                if thermal_img is not None and x2 > x1 and y2 > y1:
                    h, w = thermal_img.shape[:2]
                    x1c = max(0, min(x1, w - 1))
                    y1c = max(0, min(y1, h - 1))
                    x2c = max(0, min(x2, w))
                    y2c = max(0, min(y2, h))
                    if x2c > x1c and y2c > y1c:
                        thermal_crop = thermal_img[y1c:y2c, x1c:x2c]
                        ok, buf = cv2.imencode('.jpg', thermal_crop, [cv2.IMWRITE_JPEG_QUALITY, 85])
                        if ok:
                            thermal_crop_b64 = base64.b64encode(buf.tobytes()).decode('utf-8')

                crops_data.append({
                    'panel_number': panel['panel_number'],
                    'status': panel['status'],
                    'has_dust': panel['has_dust'],
                    'image_b64': rgb_crop_b64,
                    'thermal_image_b64': thermal_crop_b64,
                    'x1': x1,
                    'y1': y1,
                    'x2': x2,
                    'y2': y2
                })

            # Thermal stats for display on laptop
            thermal_stats = None
            if thermal_data:
                thermal_stats = {
                    'fault':                   thermal_data.get('fault', 'N/A'),
                    'severity':                thermal_data.get('severity', 'N/A'),
                    'risk_score':              thermal_data.get('risk_score', 0),
                    'min_temp':                thermal_data.get('min_temp', 0),
                    'max_temp':                thermal_data.get('max_temp', 0),
                    'delta':                   thermal_data.get('delta', 0),
                    'mean_temp':               thermal_data.get('mean_temp', 0),
                    'hotspot_critical_ratio':  thermal_data.get('hotspot_critical_ratio', 0),
                    'hotspot_severe_ratio':    thermal_data.get('hotspot_severe_ratio', 0),
                    'baseline_delta':          thermal_data.get('baseline_delta'),
                }

            # FIX: compute correct RGB stats directly from panel_crops list
            total_panels = len(panel_crops)
            clean_panels = sum(1 for p in panel_crops if not p['has_dust'])
            dusty_panels = sum(1 for p in panel_crops if p['has_dust'])

            normalized_alert_id = (str(alert_id).strip().upper() if alert_id else "")
            normalized_panel_id = (str(panel_id).strip().upper() if panel_id else "")
            inferred_row_number = row_number
            if inferred_row_number is None and normalized_panel_id:
                digits = ''.join(ch for ch in normalized_panel_id if ch.isdigit())
                if digits:
                    try:
                        inferred_row_number = int(digits)
                    except Exception:
                        inferred_row_number = None

            data_package = {
                'capture_id':    capture_id,
                'timestamp':     report.get('capture_timestamp', datetime.now().isoformat()),
                'alert_id':      normalized_alert_id or None,
                'panel_id':      normalized_panel_id or None,
                'row_number':    inferred_row_number,
                'frame_b64':     frame_b64,
                'thermal_b64':   thermal_b64,      # thermal image
                'thermal_stats': thermal_stats,    # thermal numbers (legacy key)
                'thermal':       thermal_stats,    # NEW: website expects 'thermal' key
                'server_base_url': LAPTOP_URL,     # NEW: tell website its own URL for absolute image paths
                'report': {
                    'health_score':            report['health_score'],
                    'priority':                report['priority'],
                    'recommendation':          report['recommendation'],
                    'summary':                 report['summary'],
                    'root_cause':              report['root_cause'],
                    'impact_assessment':       report['impact_assessment'],
                    'timeframe':               report['timeframe'],
                    'source':                  report['source'],
                    'baseline_aware':          report.get('baseline_aware', False),
                    'deviation_from_baseline': report.get('deviation_from_baseline', 'N/A'),
                    'genai_insights':          report.get('genai_insights', ''),  # NEW: GenAI text for website
                    'alert_id':                normalized_alert_id or None,
                    'panel_id':                normalized_panel_id or None,
                    'row_number':              inferred_row_number,
                },
                'panel_crops': crops_data,
                # FIX: correct RGB counts
                'rgb_stats': {
                    'total':  total_panels,
                    'clean':  clean_panels,
                    'dusty':  dusty_panels,
                }
            }

            self.sio.emit('pi_analysis_result', data_package)
            logger.info(f"📤 Sent capture #{capture_id} to laptop "
                        f"(RGB + {'Thermal' if thermal_b64 else 'NO thermal'} "
                        f"+ {len(crops_data)} crops, "
                        f"total={total_panels} clean={clean_panels} dusty={dusty_panels})")
            return True
        except Exception as e:
            logger.error(f"❌ Error sending to laptop: {e}")
            return False

    def disconnect(self):
        if self.sio:
            self.sio.disconnect()
            self.connected = False

# =====================================================
# THERMAL BASELINE MANAGEMENT (from work27.py)
# =====================================================
class ThermalBaseline:
    def __init__(self):
        self.baseline_delta = None
        self.baseline_mean_temp = None
        self.baseline_std = None
        self.baseline_samples = deque(maxlen=BASELINE_SAMPLES_REQUIRED)
        self.is_calibrated = False
        self.last_update = 0
        self.load_baseline()
    
    def add_sample(self, thermal_data):
        """Add a thermal sample from GREEN panel to baseline"""
        if thermal_data and thermal_data.get('severity') in ['LOW', 'MODERATE']:
            sample = {
                'delta': thermal_data['delta'],
                'mean_temp': thermal_data['mean_temp'],
                'std_temp': thermal_data['std_temp'],
                'timestamp': time.time()
            }
            self.baseline_samples.append(sample)
            logger.info(f"📊 Baseline sample {len(self.baseline_samples)}/{BASELINE_SAMPLES_REQUIRED} collected")
            
            if len(self.baseline_samples) >= BASELINE_SAMPLES_REQUIRED:
                self.update_baseline()
    
    def update_baseline(self):
        """Calculate baseline from collected samples"""
        if len(self.baseline_samples) < 5:
            return
        
        deltas = [s['delta'] for s in self.baseline_samples]
        mean_temps = [s['mean_temp'] for s in self.baseline_samples]
        stds = [s['std_temp'] for s in self.baseline_samples]
        
        self.baseline_delta = np.median(deltas)
        self.baseline_mean_temp = np.median(mean_temps)
        self.baseline_std = np.median(stds)
        self.is_calibrated = True
        self.last_update = time.time()
        
        logger.info(f"✅ BASELINE CALIBRATED: Delta={self.baseline_delta:.1f}°C, Mean={self.baseline_mean_temp:.1f}°C")
        self.save_baseline()
    
    def get_deviation(self, current_delta):
        """Calculate deviation from baseline"""
        if not self.is_calibrated:
            return None
        return abs(current_delta - self.baseline_delta)
    
    def save_baseline(self):
        """Save baseline to file"""
        try:
            data = {
                'delta': self.baseline_delta,
                'mean_temp': self.baseline_mean_temp,
                'std': self.baseline_std,
                'calibrated': self.is_calibrated,
                'timestamp': self.last_update
            }
            with open(BASELINE_FILE, 'wb') as f:
                pickle.dump(data, f)
            logger.info(f"💾 Baseline saved to {BASELINE_FILE}")
        except Exception as e:
            logger.error(f"Failed to save baseline: {e}")
    
    def load_baseline(self):
        """Load baseline from file"""
        try:
            if os.path.exists(BASELINE_FILE):
                with open(BASELINE_FILE, 'rb') as f:
                    data = pickle.load(f)
                self.baseline_delta = data.get('delta')
                self.baseline_mean_temp = data.get('mean_temp')
                self.baseline_std = data.get('std')
                self.is_calibrated = data.get('calibrated', False)
                self.last_update = data.get('timestamp', 0)
                logger.info(f"✅ Baseline loaded: Delta={self.baseline_delta:.1f}°C (calibrated={self.is_calibrated})")
        except Exception as e:
            logger.warning(f"No baseline found, will calibrate: {e}")
    
    def reset_baseline(self):
        """Reset baseline (for recalibration)"""
        self.baseline_delta = None
        self.baseline_mean_temp = None
        self.baseline_std = None
        self.baseline_samples.clear()
        self.is_calibrated = False
        logger.info("🔄 Baseline reset for recalibration")

# =====================================================
# FLASK + SOCKETIO (from work83.py - UNCHANGED)
# =====================================================
app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv("FLASK_SECRET_KEY", os.urandom(24).hex())
socketio = SocketIO(app, cors_allowed_origins="*", 
                   async_mode='threading',
                   ping_timeout=60,
                   ping_interval=25)

# =====================================================
# LOAD MODEL (from work83.py - UNCHANGED)
# =====================================================
print("🔄 Loading model...")
model = YOLO(MODEL_PATH, verbose=False)
print("✅ Model loaded")

# Auto-detect classes
PANEL_CLASS = None
DUST_CLASS = None

for class_id, class_name in model.names.items():
    name_lower = class_name.lower()
    if "panel" in name_lower or "clean" in name_lower:
        PANEL_CLASS = class_id
    if "dust" in name_lower or "dirt" in name_lower or "bird" in name_lower:
        DUST_CLASS = class_id

# =====================================================
# NEW: CAPTURE QUEUE FOR SEQUENTIAL ANALYSIS
# =====================================================
class CaptureQueue:
    def __init__(self):
        self.queue = queue.Queue()
        self.results = []
        self.lock = threading.Lock()
        self.next_id = 1
        self.awaiting_user_input = {}
        
    def add_capture(self, frame, panel_data, thermal_data):
        """Add a new capture to the queue"""
        capture_id = self.next_id
        self.next_id += 1
        
        timestamp = datetime.now()
        timestamp_str = timestamp.strftime("%Y%m%d_%H%M%S")
        
        # Save the captured RGB frame
        capture_filename = f"capture_{capture_id}_{timestamp_str}.jpg"
        capture_path = os.path.join(CAPTURED_IMAGES_DIR, capture_filename)
        cv2.imwrite(capture_path, frame, [cv2.IMWRITE_JPEG_QUALITY, 95])

        # Snapshot and save the thermal image at the same moment
        thermal_snap_path = None
        with state.thermal_lock:
            thermal_bytes_now = state.thermal_image_bytes
        if thermal_bytes_now:
            thermal_snap_filename = f"thermal_snap_{capture_id}_{timestamp_str}.jpg"
            thermal_snap_path = os.path.join(CAPTURED_IMAGES_DIR, thermal_snap_filename)
            with open(thermal_snap_path, 'wb') as _tf:
                _tf.write(thermal_bytes_now)
        
        capture_item = {
            'id': capture_id,
            'timestamp': timestamp.isoformat(),
            'frame_path': capture_path,
            'thermal_snap_path': thermal_snap_path,   # <-- thermal image saved at capture time
            'panel_data': panel_data,
            'thermal_data': thermal_data,
            'status': 'queued'
        }
        
        self.queue.put(capture_item)
        logger.info(f"📸 Capture {capture_id} added to queue")
        return capture_id
    
    def get_queue_status(self):
        """Get current queue status"""
        with self.lock:
            return {
                'queue_size': self.queue.qsize(),
                'total_analyzed': len([r for r in self.results if r['status'] == 'completed']),
                'results': self.results.copy()
            }

capture_queue = CaptureQueue()

# =====================================================
# GLOBAL STATE (EXTENDED with thermal from work27.py)
# =====================================================
class SystemState:
    def __init__(self):
        # RGB state (from work83.py - UNCHANGED)
        self.latest_frame_b64 = None
        self.lock = threading.Lock()
        self.total_panels = 0
        self.clean_panels = 0
        self.dusty_panels = 0
        self.fps = 0
        self.fps_counter = 0
        self.last_fps_time = time.time()
        self.clients_connected = 0
        
        # THERMAL STATE (from work27.py)
        self.thermal_data = None
        self.thermal_image = None
        self.thermal_image_bytes = None   # raw JPEG bytes for laptop sync
        self.thermal_lock = threading.Lock()
        self.last_thermal_save = 0
        self.baseline = ThermalBaseline()
        self.fps_thermal = 0
        
        # GENAI STATE (from work27.py)
        self.fusion_history = deque(maxlen=20)
        self.genai_available = True
        self.genai_consecutive_failures = 0
        
        # NEW: Panel tracking for numbering and cropping
        self.current_frame = None
        self.panel_data = []  # List of panel info with bbox, number, crop path
        self.frame_lock = threading.Lock()
        self.thermal_array_raw = None  # Raw 24x32 thermal array for per-panel hotspot mapping

state = SystemState()

# Initialize laptop sync client and connect in background
laptop_sync = None
if ENABLE_LAPTOP_SYNC:
    laptop_sync = LaptopSyncClient(LAPTOP_URL)
    def _try_connect():
        time.sleep(2)   # wait for Flask to start first
        laptop_sync.connect()
    threading.Thread(target=_try_connect, daemon=True).start()

# =====================================================
# THERMAL CAMERA INITIALIZATION (from work27.py)
# =====================================================
def init_thermal():
    try:
        logger.info("🌡 Initializing thermal camera...")
        i2c = busio.I2C(board.SCL, board.SDA)
        mlx = adafruit_mlx90640.MLX90640(i2c)
        mlx.refresh_rate = adafruit_mlx90640.RefreshRate.REFRESH_2_HZ
        logger.info("✅ Thermal camera initialized")
        return mlx
    except Exception as e:
        logger.error(f"❌ Thermal camera initialization failed: {e}")
        raise

mlx = init_thermal()
thermal_raw = [0] * 768

# =====================================================
# THERMAL ANALYSIS FUNCTIONS (from work27.py)
# =====================================================
def detect_spatial_hotspots(thermal_array, mean_t):
    try:
        mild_hotspot_mask = thermal_array > (mean_t + HOTSPOT_MILD_THRESHOLD)
        severe_hotspot_mask = thermal_array > (mean_t + HOTSPOT_SEVERE_THRESHOLD)
        critical_hotspot_mask = thermal_array > (mean_t + HOTSPOT_CRITICAL_THRESHOLD)
        
        labeled_critical, num_critical = ndimage.label(critical_hotspot_mask)
        labeled_severe, num_severe = ndimage.label(severe_hotspot_mask)
        labeled_mild, num_mild = ndimage.label(mild_hotspot_mask)
        
        hotspots = {
            "critical": {
                "count": num_critical,
                "coverage": float(np.sum(critical_hotspot_mask) / thermal_array.size),
                "max_size": 0
            },
            "severe": {
                "count": num_severe,
                "coverage": float(np.sum(severe_hotspot_mask) / thermal_array.size),
                "max_size": 0
            },
            "mild": {
                "count": num_mild,
                "coverage": float(np.sum(mild_hotspot_mask) / thermal_array.size),
                "max_size": 0
            }
        }
        
        if num_critical > 0:
            sizes = ndimage.sum(critical_hotspot_mask, labeled_critical, range(1, num_critical + 1))
            hotspots["critical"]["max_size"] = int(np.max(sizes))
        
        if num_severe > 0:
            sizes = ndimage.sum(severe_hotspot_mask, labeled_severe, range(1, num_severe + 1))
            hotspots["severe"]["max_size"] = int(np.max(sizes))
        
        if num_mild > 0:
            sizes = ndimage.sum(mild_hotspot_mask, labeled_mild, range(1, num_mild + 1))
            hotspots["mild"]["max_size"] = int(np.max(sizes))
        
        return hotspots
        
    except Exception as e:
        logger.error(f"Spatial hotspot detection error: {e}")
        return None

def analyze_thermal_data(thermal_array, rgb_label="NO PANEL"):
    """Comprehensive thermal analysis with adaptive baseline (from work27.py)"""
    try:
        # Basic statistics
        min_t = float(np.min(thermal_array))
        max_t = float(np.max(thermal_array))
        mean_t = float(np.mean(thermal_array))
        std_t = float(np.std(thermal_array))
        median_t = float(np.median(thermal_array))
        delta = max_t - min_t
        
        # Spatial hotspot detection
        hotspots = detect_spatial_hotspots(thermal_array, mean_t)
        
        # Hotspot metrics
        hotspot_mild = np.sum(thermal_array > (mean_t + HOTSPOT_MILD_THRESHOLD))
        hotspot_severe = np.sum(thermal_array > (mean_t + HOTSPOT_SEVERE_THRESHOLD))
        hotspot_critical = np.sum(thermal_array > (mean_t + HOTSPOT_CRITICAL_THRESHOLD))
        
        hotspot_mild_ratio = float(hotspot_mild / thermal_array.size)
        hotspot_severe_ratio = float(hotspot_severe / thermal_array.size)
        hotspot_critical_ratio = float(hotspot_critical / thermal_array.size)
        
        uniformity_score = (std_t / mean_t) * 100 if mean_t > 0 else 0
        
        # ADAPTIVE CLASSIFICATION WITH BASELINE
        fault = "NORMAL"
        severity = "LOW"
        risk_score = 0
        baseline_status = "NO_BASELINE"
        
        # Check if we have a calibrated baseline
        if state.baseline.is_calibrated and rgb_label == "GREEN":
            deviation = state.baseline.get_deviation(delta)
            baseline_status = f"BASELINE_CALIBRATED (Expected: {state.baseline.baseline_delta:.1f}°C)"
            
            if deviation is not None:
                if hotspot_critical_ratio > HOTSPOT_AREA_CRITICAL or (hotspots and hotspots["critical"]["count"] > 1):
                    fault = "CRITICAL_HOTSPOT"
                    severity = "CRITICAL"
                    risk_score = 95
                elif hotspot_severe_ratio > HOTSPOT_AREA_SEVERE or (hotspots and hotspots["severe"]["count"] > 2):
                    fault = "SEVERE_HOTSPOT_DETECTED"
                    severity = "CRITICAL"
                    risk_score = 85
                elif deviation > TEMP_WARNING_DEVIATION:
                    fault = "ABNORMAL_THERMAL_PATTERN"
                    severity = "HIGH"
                    risk_score = 75
                elif deviation > TEMP_ELEVATED_DEVIATION:
                    if hotspot_severe_ratio > 0.03:
                        fault = "ELEVATED_WITH_HOTSPOT"
                        severity = "MODERATE"
                        risk_score = 60
                    else:
                        fault = "ELEVATED_THERMAL_VARIATION"
                        severity = "MODERATE"
                        risk_score = 50
                elif deviation > TEMP_NORMAL_DEVIATION:
                    fault = "MINOR_DEVIATION"
                    severity = "LOW"
                    risk_score = 30
                else:
                    fault = "NORMAL_OPERATION"
                    severity = "LOW"
                    risk_score = 10
        else:
            baseline_status = "LEARNING_BASELINE" if rgb_label == "GREEN" else "NO_PANEL_DETECTED"
            
            if hotspot_critical_ratio > HOTSPOT_AREA_CRITICAL:
                fault = "CRITICAL_HOTSPOT"
                severity = "CRITICAL"
                risk_score = 95
            elif delta > ABSOLUTE_WARNING_DELTA:
                if hotspot_severe_ratio > HOTSPOT_AREA_SEVERE:
                    fault = "SEVERE_HOTSPOT_DETECTED"
                    severity = "CRITICAL"
                    risk_score = 90
                else:
                    fault = "EXTREME_TEMP_GRADIENT"
                    severity = "HIGH"
                    risk_score = 80
            elif delta > ABSOLUTE_ELEVATED_DELTA:
                if hotspot_severe_ratio > 0.05:
                    fault = "LOCALIZED_HOTSPOT"
                    severity = "HIGH"
                    risk_score = 70
                else:
                    fault = "THERMAL_VARIATION"
                    severity = "MODERATE"
                    risk_score = 50
            elif delta > ABSOLUTE_NORMAL_DELTA:
                fault = "NORMAL_PANEL_VARIATION"
                severity = "LOW"
                risk_score = 20
            else:
                fault = "UNIFORM_TEMPERATURE"
                severity = "LOW"
                risk_score = 5
        
        thermal_data = {
            "min_temp": round(min_t, 2),
            "max_temp": round(max_t, 2),
            "mean_temp": round(mean_t, 2),
            "median_temp": round(median_t, 2),
            "std_temp": round(std_t, 2),
            "delta": round(delta, 2),
            "hotspot_mild_ratio": round(hotspot_mild_ratio, 3),
            "hotspot_severe_ratio": round(hotspot_severe_ratio, 3),
            "hotspot_critical_ratio": round(hotspot_critical_ratio, 3),
            "hotspot_mild_count": int(hotspot_mild),
            "hotspot_severe_count": int(hotspot_severe),
            "hotspot_critical_count": int(hotspot_critical),
            "spatial_hotspots": hotspots,
            "uniformity_score": round(uniformity_score, 2),
            "fault": fault,
            "severity": severity,
            "risk_score": risk_score,
            "baseline_status": baseline_status,
            "baseline_delta": state.baseline.baseline_delta,
            "timestamp": datetime.now().isoformat()
        }
        
        return thermal_data
        
    except Exception as e:
        logger.error(f"❌ Thermal analysis error: {e}")
        return None

def analyze_panel_thermal_hotspot(thermal_array, panel_bbox_rgb, rgb_frame_shape):
    """
    Map an RGB bounding box onto the thermal array (24x32) and detect hotspots
    within that panel region specifically.

    Returns a dict with:
      - has_hotspot (bool)
      - hotspot_severity: 'NONE' | 'MILD' | 'SEVERE' | 'CRITICAL'
      - hotspot_location: 'TOP' | 'BOTTOM' | 'LEFT' | 'RIGHT' | 'CENTER' | 'NONE'
      - panel_max_temp, panel_mean_temp, panel_delta
      - hotspot_ratio (fraction of panel pixels above threshold)
    """
    try:
        rgb_h, rgb_w = rgb_frame_shape[:2]
        thermal_h, thermal_w = thermal_array.shape  # 24, 32

        px1, py1, px2, py2 = panel_bbox_rgb

        # Map RGB bbox coords → thermal array indices
        tx1 = int(px1 / rgb_w * thermal_w)
        ty1 = int(py1 / rgb_h * thermal_h)
        tx2 = int(px2 / rgb_w * thermal_w)
        ty2 = int(py2 / rgb_h * thermal_h)

        # Clamp
        tx1 = max(0, min(tx1, thermal_w - 1))
        tx2 = max(tx1 + 1, min(tx2, thermal_w))
        ty1 = max(0, min(ty1, thermal_h - 1))
        ty2 = max(ty1 + 1, min(ty2, thermal_h))

        panel_region = thermal_array[ty1:ty2, tx1:tx2]

        if panel_region.size == 0:
            return {'has_hotspot': False, 'hotspot_severity': 'NONE',
                    'hotspot_location': 'NONE', 'panel_max_temp': 0,
                    'panel_mean_temp': 0, 'panel_delta': 0, 'hotspot_ratio': 0}

        panel_max  = float(np.max(panel_region))
        panel_min  = float(np.min(panel_region))
        panel_mean = float(np.mean(panel_region))
        panel_delta = panel_max - panel_min

        # Hotspot = pixels significantly hotter than the panel's own mean
        mild_mask     = panel_region > (panel_mean + HOTSPOT_MILD_THRESHOLD)
        severe_mask   = panel_region > (panel_mean + HOTSPOT_SEVERE_THRESHOLD)
        critical_mask = panel_region > (panel_mean + HOTSPOT_CRITICAL_THRESHOLD)

        total_pixels = panel_region.size
        critical_ratio = float(np.sum(critical_mask) / total_pixels)
        severe_ratio   = float(np.sum(severe_mask)   / total_pixels)
        mild_ratio     = float(np.sum(mild_mask)     / total_pixels)

        # Determine severity
        if critical_ratio > 0.03:
            severity = 'CRITICAL'
            has_hotspot = True
            active_mask = critical_mask
        elif severe_ratio > 0.05:
            severity = 'SEVERE'
            has_hotspot = True
            active_mask = severe_mask
        elif mild_ratio > 0.08:
            severity = 'MILD'
            has_hotspot = True
            active_mask = mild_mask
        else:
            severity = 'NONE'
            has_hotspot = False
            active_mask = mild_mask

        # Determine hotspot location within the panel
        location = 'NONE'
        if has_hotspot and np.any(active_mask):
            rows, cols = np.where(active_mask)
            ph, pw = panel_region.shape
            cy = np.mean(rows) / ph  # 0=top, 1=bottom
            cx = np.mean(cols) / pw  # 0=left, 1=right

            if cy < 0.35:
                location = 'TOP'
            elif cy > 0.65:
                location = 'BOTTOM'
            elif cx < 0.35:
                location = 'LEFT'
            elif cx > 0.65:
                location = 'RIGHT'
            else:
                location = 'CENTER'

        return {
            'has_hotspot':        has_hotspot,
            'hotspot_severity':   severity,
            'hotspot_location':   location,
            'panel_max_temp':     round(panel_max, 1),
            'panel_mean_temp':    round(panel_mean, 1),
            'panel_delta':        round(panel_delta, 1),
            'hotspot_ratio':      round(critical_ratio if critical_ratio > 0 else severe_ratio if severe_ratio > 0 else mild_ratio, 3),
        }

    except Exception as e:
        logger.error(f"Per-panel thermal hotspot error: {e}")
        return {'has_hotspot': False, 'hotspot_severity': 'NONE',
                'hotspot_location': 'NONE', 'panel_max_temp': 0,
                'panel_mean_temp': 0, 'panel_delta': 0, 'hotspot_ratio': 0}


    """Create enhanced thermal visualization (from work27.py)"""
    try:
        min_t = thermal_data["min_temp"]
        max_t = thermal_data["max_temp"]
        delta = thermal_data["delta"]
        
        if delta > 0.5:
            normalized = (thermal_array - min_t) / delta
        else:
            normalized = thermal_array * 0
        
        gray = (normalized * 255).astype(np.uint8)
        colored = cv2.applyColorMap(gray, cv2.COLORMAP_INFERNO)
        image = cv2.resize(colored, (640, 480), interpolation=cv2.INTER_CUBIC)
        
        overlay_y = 25
        line_height = 25
        
        # Temperature range
        cv2.putText(image, f"Min: {min_t:.1f}C | Max: {max_t:.1f}C | Delta: {delta:.1f}C",
                   (10, overlay_y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2)
        overlay_y += line_height
        
        # Fault status
        severity_colors = {
            "LOW": (0, 255, 0),
            "MODERATE": (0, 200, 255),
            "HIGH": (0, 100, 255),
            "CRITICAL": (0, 0, 255)
        }
        fault_color = severity_colors.get(thermal_data["severity"], (255, 255, 255))
        
        cv2.putText(image, f"{thermal_data['fault']} ({thermal_data['severity']})",
                   (10, overlay_y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, fault_color, 2)
        overlay_y += line_height
        
        # Baseline status
        baseline_text = thermal_data.get("baseline_status", "NO_BASELINE")
        if "CALIBRATED" in baseline_text:
            cv2.putText(image, f"Baseline: {state.baseline.baseline_delta:.1f}C",
                       (10, overlay_y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
        else:
            cv2.putText(image, baseline_text,
                       (10, overlay_y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 200, 200), 1)
        overlay_y += line_height
        
        # Hotspot warning
        if thermal_data["hotspot_critical_ratio"] > 0.01:
            cv2.putText(image, f"CRITICAL Hotspot: {thermal_data['hotspot_critical_ratio']*100:.1f}%",
                       (10, overlay_y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 2)
        elif thermal_data["hotspot_severe_ratio"] > 0.03:
            cv2.putText(image, f"Severe Hotspot: {thermal_data['hotspot_severe_ratio']*100:.1f}%",
                       (10, overlay_y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 100, 255), 2)
        
        # Risk score bar
        risk_score = thermal_data["risk_score"]
        bar_width = int((risk_score / 100) * 200)
        bar_color = (0, 255, 0) if risk_score < 30 else \
                    (0, 200, 255) if risk_score < 60 else \
                    (0, 100, 255) if risk_score < 80 else (0, 0, 255)
        
        cv2.rectangle(image, (10, 450), (210, 470), (50, 50, 50), -1)
        cv2.rectangle(image, (10, 450), (10 + bar_width, 470), bar_color, -1)
        cv2.putText(image, f"Risk: {risk_score}/100",
                   (220, 467), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
        
        return image
        
    except Exception as e:
        logger.error(f"❌ Thermal visualization error: {e}")
        return None

# =====================================================
# NEW: COMPOSE SIDE-BY-SIDE FRAME (RGB + Thermal)
# =====================================================
def compose_dual_frame(rgb_frame, thermal_frame):
    """
    Stitch RGB frame and thermal frame side-by-side into one combined image.
    Both frames are resized to the same height before stitching.
    Per-panel thermal hotspot borders are drawn on the thermal side:
      - GREEN border = panel thermal is NORMAL
      - RED border   = hotspot detected inside panel
    Returns the combined frame (numpy array, BGR).
    """
    TARGET_H = 480  # common height for both panels
    TARGET_W = 640  # width for each panel

    # Resize RGB
    rgb_resized = cv2.resize(rgb_frame, (TARGET_W, TARGET_H))

    # Resize thermal (or create placeholder if not available)
    if thermal_frame is not None:
        thermal_resized = cv2.resize(thermal_frame, (TARGET_W, TARGET_H))
    else:
        thermal_resized = np.zeros((TARGET_H, TARGET_W, 3), dtype=np.uint8)
        cv2.putText(thermal_resized, "Thermal Initializing...",
                    (80, TARGET_H // 2), cv2.FONT_HERSHEY_SIMPLEX,
                    0.9, (180, 180, 180), 2)

    # ── Draw per-panel thermal hotspot borders on thermal side ────────────
    with state.frame_lock:
        panel_data = state.panel_data.copy() if state.panel_data else []
    with state.thermal_lock:
        thermal_array_raw = None
        if state.thermal_data is not None:
            # Re-read from the raw array stored in state if available
            pass

    # We need the raw thermal array — grab it from the thermal worker via state
    raw_thermal = getattr(state, 'thermal_array_raw', None)

    if raw_thermal is not None and len(panel_data) > 0:
        orig_rgb_h, orig_rgb_w = rgb_frame.shape[:2]
        scale_x = TARGET_W / orig_rgb_w
        scale_y = TARGET_H / orig_rgb_h

        for panel in panel_data:
            px1, py1, px2, py2 = panel['bbox']
            hotspot_info = analyze_panel_thermal_hotspot(
                raw_thermal, (px1, py1, px2, py2), rgb_frame.shape
            )

            # Scale bbox to match resized thermal frame
            tx1 = int(px1 * scale_x)
            ty1 = int(py1 * scale_y)
            tx2 = int(px2 * scale_x)
            ty2 = int(py2 * scale_y)

            if hotspot_info['has_hotspot']:
                border_color = (0, 0, 255)   # RED = hotspot
                sev = hotspot_info['hotspot_severity']
                loc = hotspot_info['hotspot_location']
                label1 = f"🔥 HOTSPOT-{sev}"
                label2 = f"Loc:{loc} ΔT:{hotspot_info['panel_delta']:.1f}°C"
                thickness = 3
            else:
                border_color = (0, 255, 0)   # GREEN = normal
                label1 = f"✓ NORMAL"
                label2 = f"ΔT:{hotspot_info['panel_delta']:.1f}°C"
                thickness = 2

            cv2.rectangle(thermal_resized, (tx1, ty1), (tx2, ty2), border_color, thickness)
            cv2.putText(thermal_resized, panel['panel_number'],
                        (tx1 + 4, ty1 + 18),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, border_color, 2)
            cv2.putText(thermal_resized, label1,
                        (tx1 + 4, ty2 - 22),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, border_color, 1)
            cv2.putText(thermal_resized, label2,
                        (tx1 + 4, ty2 - 6),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.40, (255, 255, 255), 1)
    # ──────────────────────────────────────────────────────────────────────

    # Draw a 4-pixel white divider
    divider = np.full((TARGET_H, 4, 3), 200, dtype=np.uint8)

    # Concatenate horizontally: RGB | divider | Thermal
    combined = np.concatenate([rgb_resized, divider, thermal_resized], axis=1)

    # Add subtle label banners at the top of each panel
    label_h = 28
    banner_rgb    = np.zeros((label_h, TARGET_W, 3), dtype=np.uint8)
    banner_divider= np.full((label_h, 4, 3), 200, dtype=np.uint8)
    banner_thermal= np.zeros((label_h, TARGET_W, 3), dtype=np.uint8)

    cv2.putText(banner_rgb,    "📷 RGB Detection",
                (10, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 180), 2)
    cv2.putText(banner_thermal, "🌡 Thermal Analysis",
                (10, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 200, 255), 2)

    banner = np.concatenate([banner_rgb, banner_divider, banner_thermal], axis=1)
    combined = np.concatenate([banner, combined], axis=0)

    return combined


# =====================================================
# THERMAL WORKER THREAD (from work27.py)
# =====================================================
def thermal_worker():
    logger.info("✅ Thermal worker thread started")
    last_frame_time = time.time()
    
    while True:
        try:
            mlx.getFrame(thermal_raw)
            thermal_array = np.reshape(thermal_raw, (24, 32))
            
            rgb_label = "NO PANEL"
            
            thermal_data = analyze_thermal_data(thermal_array, rgb_label)
            
            if thermal_data is None:
                time.sleep(0.1)
                continue
            
            # Store raw array for per-panel hotspot mapping in compose_dual_frame
            state.thermal_array_raw = thermal_array.copy()
            
            # Add to baseline if learning mode
            if BASELINE_LEARNING_ENABLED:
                if not state.baseline.is_calibrated or (time.time() - state.baseline.last_update > BASELINE_UPDATE_INTERVAL):
                    state.baseline.add_sample(thermal_data)
            
            thermal_image = create_thermal_visualization(thermal_array, thermal_data)
            
            if thermal_image is None:
                time.sleep(0.1)
                continue
            
            with state.thermal_lock:
                state.thermal_data = thermal_data
                state.thermal_image = thermal_image.copy()
                # Store encoded JPEG bytes so analysis_worker can grab them instantly
                _, _jpeg = cv2.imencode('.jpg', thermal_image,
                                        [cv2.IMWRITE_JPEG_QUALITY, THERMAL_JPEG_QUALITY])
                state.thermal_image_bytes = _jpeg.tobytes()
            
            current_time = time.time()
            if ENABLE_SAVING and current_time - state.last_thermal_save >= 5.0:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = os.path.join(THERMAL_SAVE_DIR,
                    f"thermal_{thermal_data['severity']}_{thermal_data['fault']}_{timestamp}.jpg")
                cv2.imwrite(filename, thermal_image)
                logger.info(f"💾 Thermal: {thermal_data['fault']} (Risk: {thermal_data['risk_score']})")
                state.last_thermal_save = current_time
            
            frame_time = time.time() - last_frame_time
            state.fps_thermal = 1.0 / frame_time if frame_time > 0 else 0
            last_frame_time = time.time()
            
            time.sleep(1.0 / THERMAL_UPDATE_HZ)
            
        except Exception as e:
            logger.error(f"❌ Thermal worker error: {e}")
            time.sleep(0.5)

# =====================================================
# THERMAL WEBSOCKET BROADCAST
# =====================================================
def thermal_broadcast_worker():
    logger.info("🌡️ Thermal broadcast worker started")
    
    encode_params = [cv2.IMWRITE_JPEG_QUALITY, THERMAL_JPEG_QUALITY]
    
    while True:
        try:
            if state.clients_connected == 0:
                time.sleep(0.5)
                continue
            
            with state.thermal_lock:
                if state.thermal_image is None or state.thermal_data is None:
                    time.sleep(0.1)
                    continue
                
                thermal_img = state.thermal_image.copy()
                thermal_data = state.thermal_data.copy()
            
            # Encode
            _, jpeg = cv2.imencode('.jpg', thermal_img, encode_params)
            thermal_b64 = base64.b64encode(jpeg).decode('utf-8')
            
            # Broadcast
            socketio.emit('thermal_frame', {
                'image': thermal_b64,
                'fault': thermal_data['fault'],
                'risk': thermal_data['risk_score'],
                'delta': thermal_data['delta'],
                'min_temp': thermal_data['min_temp'],
                'max_temp': thermal_data['max_temp']
            }, namespace='/')
            
            time.sleep(1.0 / THERMAL_UPDATE_HZ)
            
        except Exception as e:
            logger.error(f"❌ Thermal broadcast error: {e}")
            time.sleep(0.5)

# Start thermal threads
thermal_thread = threading.Thread(target=thermal_worker, daemon=True)
thermal_thread.start()

thermal_broadcast_thread = threading.Thread(target=thermal_broadcast_worker, daemon=True)
thermal_broadcast_thread.start()

# =====================================================
# NEW: PANEL CROPPING FUNCTION
# =====================================================
def crop_panel(frame, bbox, panel_number, timestamp_str):
    """
    Crop individual panel from frame and save
    Returns: path to saved crop image
    """
    try:
        x1, y1, x2, y2 = bbox
        
        # Add some padding (5% on each side)
        padding_x = int((x2 - x1) * 0.05)
        padding_y = int((y2 - y1) * 0.05)
        
        # Ensure we don't go out of bounds
        h, w = frame.shape[:2]
        x1_pad = max(0, x1 - padding_x)
        y1_pad = max(0, y1 - padding_y)
        x2_pad = min(w, x2 + padding_x)
        y2_pad = min(h, y2 + padding_y)
        
        # Crop the panel
        cropped = frame[y1_pad:y2_pad, x1_pad:x2_pad].copy()
        
        # Save the cropped image
        crop_filename = f"panel_{panel_number}_{timestamp_str}.jpg"
        crop_path = os.path.join(PANEL_CROPS_DIR, crop_filename)
        cv2.imwrite(crop_path, cropped, [cv2.IMWRITE_JPEG_QUALITY, 85])
        
        return crop_path
        
    except Exception as e:
        logger.error(f"Error cropping panel {panel_number}: {e}")
        return None

# =====================================================
# FAST DETECTION (ENHANCED with panel numbering and cropping)
# =====================================================
def detect_fast(frame):
    """Ultra-fast detection with panel numbering and cropping"""
    # Resize for speed
    small = cv2.resize(frame, (IMG_SIZE, IMG_SIZE))
    
    # YOLO inference
    results = model(small, imgsz=IMG_SIZE, conf=CONF_THRESHOLD, 
                   iou=IOU_THRESHOLD, verbose=False)
    
    if len(results) == 0 or results[0].boxes is None:
        return frame, 0, 0, 0, []
    
    boxes = results[0].boxes
    classes = boxes.cls.cpu().numpy().astype(int)
    coords = boxes.xyxy.cpu().numpy()
    
    # Scale back to original
    h, w = frame.shape[:2]
    scale_x = w / IMG_SIZE
    scale_y = h / IMG_SIZE
    
    panels = []
    dust = []
    
    for cls_id, coord in zip(classes, coords):
        x1 = int(coord[0] * scale_x)
        y1 = int(coord[1] * scale_y)
        x2 = int(coord[2] * scale_x)
        y2 = int(coord[3] * scale_y)
        
        if cls_id == PANEL_CLASS:
            # Calculate panel area
            panel_width = x2 - x1
            panel_height = y2 - y1
            panel_area = panel_width * panel_height
            
            panels.append({
                'bbox': (x1, y1, x2, y2),
                'area': panel_area,
                'width': panel_width,
                'height': panel_height
            })
        elif cls_id == DUST_CLASS:
            dust.append((x1, y1, x2, y2))
    
    # FILTER OUT HALF PANELS: Keep only panels with area >= 60% of largest panel
    if len(panels) > 0:
        # Find the largest panel area
        max_area = max(p['area'] for p in panels)
        
        # Filter: Keep only panels that are at least 60% of the largest panel size
        MIN_PANEL_RATIO = 0.60  # 60% threshold
        filtered_panels = [p for p in panels if p['area'] >= (max_area * MIN_PANEL_RATIO)]
        
        # Log filtered panels for debugging
        if len(filtered_panels) < len(panels):
            removed_count = len(panels) - len(filtered_panels)
            logger.info(f"🚫 Filtered out {removed_count} half/partial panel(s)")
        
        panels = filtered_panels
    
    # Sort panels left-to-right for consistent numbering
    panels.sort(key=lambda p: p['bbox'][0])  # Sort by x1 coordinate
    
    # Create timestamp for this frame
    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    
    # Track panel data for GenAI
    panel_data_list = []
    
    # Quick drawing with panel numbers
    dusty = 0
    clean = 0
    
    for idx, panel in enumerate(panels, start=1):
        px1, py1, px2, py2 = panel['bbox']
        panel_number = f"P{idx}"
        
        # Check if panel has dust
        has_dust = any(px1 <= dx1 and dx2 <= px2 and py1 <= dy1 and dy2 <= py2 
                      for dx1, dy1, dx2, dy2 in dust)
        
        status = "DUSTY" if has_dust else "CLEAN"
        
        if has_dust:
            dusty += 1
            color = (0, 215, 255)  # Yellow (BGR) for dusty
            label = f"{panel_number}-D"
        else:
            clean += 1
            color = (0, 255, 0)  # Green for clean
            label = f"{panel_number}-C"
        
        # Draw rectangle
        cv2.rectangle(frame, (px1, py1), (px2, py2), color, 2)
        
        # Draw panel number (larger and more visible)
        cv2.putText(frame, panel_number, (px1, py1-10), 
                   cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2)
        cv2.putText(frame, status, (px1, py2+20), 
                   cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1)
        
        # Crop this panel
        crop_path = crop_panel(frame, (px1, py1, px2, py2), panel_number, timestamp_str)

        # Per-panel thermal hotspot analysis
        raw_thermal = getattr(state, 'thermal_array_raw', None)
        hotspot_info = {}
        if raw_thermal is not None:
            hotspot_info = analyze_panel_thermal_hotspot(
                raw_thermal, (px1, py1, px2, py2), frame.shape
            )

        # Store panel data
        panel_data_list.append({
            'panel_number': panel_number,
            'bbox': (px1, py1, px2, py2),
            'status': status,
            'has_dust': has_dust,
            'crop_path': crop_path,
            'thermal_hotspot': hotspot_info.get('has_hotspot', False),
            'thermal_hotspot_severity': hotspot_info.get('hotspot_severity', 'NONE'),
            'thermal_hotspot_location': hotspot_info.get('hotspot_location', 'NONE'),
            'thermal_panel_delta': hotspot_info.get('panel_delta', 0),
            'thermal_panel_max': hotspot_info.get('panel_max_temp', 0),
        })
        logger.info(f"🔍 Detected and stored: {panel_number} - {status}")
    
    logger.info(f"🔍 Total panels detected: {len(panel_data_list)}")
    
    # Draw dust
    for dx1, dy1, dx2, dy2 in dust:
        cv2.rectangle(frame, (dx1, dy1), (dx2, dy2), (255, 0, 255), 1)
    
    return frame, len(panels), clean, dusty, panel_data_list

# =====================================================
# CAMERA + WEBSOCKET BROADCAST
# ★ MODIFIED: broadcast combined RGB+Thermal side-by-side frame
# =====================================================
def camera_worker():
    print("📷 Camera starting...")
    
    cap = cv2.VideoCapture(CAMERA_ID)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAMERA_WIDTH)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAMERA_HEIGHT)
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
    
    if not cap.isOpened():
        print("❌ Camera failed")
        return
    
    print("✅ Camera ready")
    
    frame_count = 0
    encode_params = [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]
    
    while True:
        try:
            # Fast grab
            cap.grab()
            frame_count += 1
            
            # Process every Nth frame
            if frame_count % PROCESS_EVERY_N_FRAMES != 0:
                continue
            
            ret, frame = cap.retrieve()
            if not ret:
                continue
            
            # Detect with panel numbering and cropping
            processed, total, clean, dusty, panel_data = detect_fast(frame)
            
            # Store frame and panel data for GenAI / capture
            with state.frame_lock:
                state.current_frame = processed.copy()
                state.panel_data = panel_data
            
            # Update stats
            state.total_panels = total
            state.clean_panels = clean
            state.dusty_panels = dusty
            
            # Add info overlay to RGB frame
            cv2.putText(processed, f"Panels:{total} Clean:{clean} Dusty:{dusty} FPS:{state.fps}", 
                       (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
            
            # ── COMPOSE DUAL FRAME ──────────────────────────────────
            with state.thermal_lock:
                thermal_img = state.thermal_image.copy() if state.thermal_image is not None else None
            
            combined_frame = compose_dual_frame(processed, thermal_img)
            # ────────────────────────────────────────────────────────

            # Encode combined frame
            _, jpeg = cv2.imencode('.jpg', combined_frame, encode_params)
            b64 = base64.b64encode(jpeg).decode('utf-8')
            
            # Broadcast combined frame via WebSocket (only if clients connected)
            if state.clients_connected > 0:
                socketio.emit('frame', {
                    'image': b64,
                    'total': total,
                    'clean': clean,
                    'dusty': dusty,
                    'fps': state.fps
                }, namespace='/')
            
            # FPS
            state.fps_counter += 1
            current_time = time.time()
            if current_time - state.last_fps_time >= 1.0:
                state.fps = state.fps_counter
                state.fps_counter = 0
                state.last_fps_time = current_time
            
        except Exception as e:
            print(f"Error: {e}")
            time.sleep(0.1)

# =====================================================
# NEW: SEQUENTIAL ANALYSIS WORKER
# =====================================================
def analysis_worker():
    """Process captures from queue sequentially"""
    logger.info("🔬 Analysis worker started")
    
    while True:
        try:
            # Get next item from queue (blocking)
            capture_item = capture_queue.queue.get()
            
            logger.info(f"🔬 Analyzing capture {capture_item['id']}")
            
            # Update status to processing
            capture_item['status'] = 'processing'
            with capture_queue.lock:
                capture_queue.results.append(capture_item.copy())
            
            # Emit status update
            socketio.emit('capture_status', capture_queue.get_queue_status(), namespace='/')
            
            # Perform analysis
            panel_data = capture_item['panel_data']
            thermal_data = capture_item['thermal_data']
            
            # Determine RGB label (for overall summary only)
            dusty_count = sum(1 for p in panel_data if p['has_dust'])
            clean_count = len(panel_data) - dusty_count

            if dusty_count > 0:
                rgb_label = "DUSTY"
                rgb_conf = 0.8
            elif clean_count > 0:
                rgb_label = "CLEAN"
                rgb_conf = 0.8
            else:
                rgb_label = "NO PANEL"
                rgb_conf = 0.0

            # Generate ONE overall report (used for health score / summary display)
            report = generate_fusion_report(rgb_label, rgb_conf, thermal_data, panel_data)
            report["capture_id"] = capture_item['id']
            report["capture_timestamp"] = capture_item['timestamp']
            report["frame_path"] = capture_item['frame_path']
            report["thermal_snap_path"] = capture_item.get('thermal_snap_path')
            report["rgb_panels_total"] = len(panel_data)
            report["rgb_clean"] = clean_count
            report["rgb_dusty"] = dusty_count
            if thermal_data:
                report["thermal_fault"]     = thermal_data.get("fault", "N/A")
                report["thermal_severity"]  = thermal_data.get("severity", "N/A")
                report["thermal_risk"]      = thermal_data.get("risk_score", 0)
                report["thermal_min_temp"]  = thermal_data.get("min_temp", 0)
                report["thermal_max_temp"]  = thermal_data.get("max_temp", 0)
                report["thermal_delta"]     = thermal_data.get("delta", 0)
                report["thermal_mean_temp"] = thermal_data.get("mean_temp", 0)
                report["baseline_delta"]    = thermal_data.get("baseline_delta")

            # ── GENERATE SEPARATE GENAI REPORT FOR EACH PANEL ────────
            per_panel_reports = {}
            for pd in panel_data:
                panel_label = "DUSTY" if pd['has_dust'] else "CLEAN"
                logger.info(f"🤖 Generating GenAI report for {pd['panel_number']} ({panel_label})...")
                single_panel_report = generate_fusion_report(panel_label, 0.9, thermal_data, [pd])
                single_panel_report["capture_id"] = capture_item['id']
                single_panel_report["capture_timestamp"] = capture_item['timestamp']
                single_panel_report["frame_path"] = capture_item['frame_path']
                single_panel_report["thermal_snap_path"] = capture_item.get('thermal_snap_path')
                single_panel_report["rgb_panels_total"] = 1
                single_panel_report["rgb_clean"] = 0 if pd['has_dust'] else 1
                single_panel_report["rgb_dusty"] = 1 if pd['has_dust'] else 0
                if thermal_data:
                    single_panel_report["thermal_fault"]     = thermal_data.get("fault", "N/A")
                    single_panel_report["thermal_severity"]  = thermal_data.get("severity", "N/A")
                    single_panel_report["thermal_risk"]      = thermal_data.get("risk_score", 0)
                    single_panel_report["thermal_min_temp"]  = thermal_data.get("min_temp", 0)
                    single_panel_report["thermal_max_temp"]  = thermal_data.get("max_temp", 0)
                    single_panel_report["thermal_delta"]     = thermal_data.get("delta", 0)
                    single_panel_report["thermal_mean_temp"] = thermal_data.get("mean_temp", 0)
                    single_panel_report["baseline_delta"]    = thermal_data.get("baseline_delta")
                per_panel_reports[pd['panel_number']] = single_panel_report
                logger.info(f"✅ Per-panel report done for {pd['panel_number']} ({panel_label})")
            # ─────────────────────────────────────────────────────────

            capture_item['per_panel_reports'] = per_panel_reports

            # Update capture item with results
            capture_item['report'] = report
            capture_item['status'] = 'completed'
            
            # Update results list
            with capture_queue.lock:
                for i, result in enumerate(capture_queue.results):
                    if result['id'] == capture_item['id']:
                        capture_queue.results[i] = capture_item
                        break
            
            logger.info(f"✅ Completed analysis for capture {capture_item['id']}")

            # NEW FLOW: wait for alert/panel input before sending to laptop
            capture_item['status'] = 'awaiting_input'
            capture_item['input_required'] = True

            with capture_queue.lock:
                # update result row
                for i, result in enumerate(capture_queue.results):
                    if result['id'] == capture_item['id']:
                        capture_queue.results[i] = capture_item
                        break
                # keep in pending map
                capture_queue.awaiting_user_input[capture_item['id']] = capture_item

            socketio.emit('capture_status', capture_queue.get_queue_status(), namespace='/')
            socketio.emit(
                'analysis_requires_input',
                {
                    'capture_id': capture_item['id'],
                    'detected_panels': [
                        {
                            'panel_number': p.get('panel_number', f'P{idx+1}'),
                            'has_dust': p.get('has_dust', False)
                        }
                        for idx, p in enumerate(capture_item.get('panel_data', []))
                    ]
                },
                namespace='/'
            )
            
            # Mark task as done
            capture_queue.queue.task_done()
            
        except Exception as e:
            logger.error(f"❌ Analysis worker error: {e}")
            time.sleep(0.5)

# Start analysis worker thread
analysis_thread = threading.Thread(target=analysis_worker, daemon=True)
analysis_thread.start()

# =====================================================
# GENAI FUSION ANALYSIS (ENHANCED with proper health scoring)
# =====================================================
def generate_fusion_report(rgb_label, rgb_conf, thermal_data, panel_data):
    """Generate fusion report with proper health scoring based on dust and thermal issues"""
    
    if thermal_data is None:
        return {
            "error": "Thermal data not available",
            "health_score": 0,
            "recommendation": "WAIT_FOR_THERMAL",
            "timestamp": datetime.now().isoformat()
        }
    
    thermal_risk = thermal_data["risk_score"]
    thermal_fault = thermal_data["fault"]
    thermal_severity = thermal_data["severity"]
    delta = thermal_data["delta"]
    baseline_delta = thermal_data.get("baseline_delta")
    
    # Count dusty vs clean panels
    dusty_count = sum(1 for p in panel_data if p['has_dust'])
    clean_count = len(panel_data) - dusty_count
    total_panels = len(panel_data)
    
    # Calculate deviation if baseline exists
    deviation = abs(delta - baseline_delta) if baseline_delta else None
    
    # IMPROVED HEALTH SCORE CALCULATION
    if thermal_risk > 80:
        health = 20
        priority = "HIGH"
        rec = "IMMEDIATE_INSPECTION_REQUIRED"
        summary = f"CRITICAL: {thermal_fault} detected with risk score {thermal_risk}/100"
        root = "Severe thermal anomaly indicating potential cell damage or electrical fault"
        impact = f"System performance severely degraded. Thermal risk: {thermal_risk}/100"
        timeframe = "URGENT - Inspect within 24 hours"
    elif thermal_risk > 60:
        health = 40
        priority = "HIGH"
        rec = "SCHEDULE_URGENT_MAINTENANCE"
        summary = f"WARNING: {thermal_fault} with elevated risk"
        root = "Moderate thermal variation requires immediate attention"
        impact = f"Performance impacted. Thermal risk: {thermal_risk}/100"
        timeframe = "Within 48 hours"
    elif dusty_count > 0:
        dusty_percentage = (dusty_count / total_panels * 100) if total_panels > 0 else 0
        health = 70 - (dusty_count * 10)
        health = max(50, health)
        priority = "MEDIUM"
        rec = "CLEANING_REQUIRED"
        summary = f"{dusty_count} of {total_panels} panel(s) require cleaning ({dusty_percentage:.0f}% dusty)"
        root = f"Surface contamination detected on {dusty_count} panel(s)"
        impact = f"Reduced efficiency due to dust accumulation. Estimated loss: {dusty_percentage * 0.5:.1f}%"
        timeframe = "Schedule cleaning within 1-2 weeks"
    elif clean_count > 0 and thermal_risk <= 30:
        health = 95
        priority = "NORMAL"
        rec = "CONTINUE_MONITORING"
        summary = "All panels clean and operating normally"
        root = "All parameters within expected range"
        impact = "Optimal performance - no issues detected"
        timeframe = "Next routine inspection cycle"
    else:
        health = 85
        priority = "NORMAL"
        rec = "CONTINUE_MONITORING"
        summary = "System operating within normal parameters"
        root = "No significant issues detected"
        impact = f"Minor thermal variation (risk: {thermal_risk}/100) within tolerance"
        timeframe = "Next routine inspection"
    
    # Enhanced prompt with baseline context
    baseline_context = ""
    if baseline_delta:
        baseline_context = f"""
=== BASELINE CONTEXT ===
Learned Normal Delta: {baseline_delta:.1f}°C
Current Delta: {delta:.1f}°C
Deviation from Baseline: {deviation:.1f}°C
Baseline Status: Panel has established thermal signature
"""
    else:
        baseline_context = """
=== BASELINE CONTEXT ===
Baseline Status: Still learning normal thermal pattern
Note: Solar panels naturally have 5-15°C gradients during normal operation
Current reading may represent normal operational characteristics
"""
    
    # Build panel-specific information
    panel_summary = ""
    for pd in panel_data:
        panel_summary += f"\n{pd['panel_number']}: {pd['status']}"
    
    prompt = f"""You are an expert solar panel diagnostics AI analyzing panel health.

=== RGB VISUAL ANALYSIS ===
Panel Status: {rgb_label}
Detection Confidence: {rgb_conf:.2%}
Total Panels: {total_panels}
Clean Panels: {clean_count}
Dusty Panels: {dusty_count}
Individual Panels: {panel_summary}

=== THERMAL ANALYSIS ===
Fault Classification: {thermal_fault}
Severity Level: {thermal_severity}
Temperature Delta: {delta:.1f}°C
{baseline_context}

Hotspot Analysis:
- Critical Hotspots: {thermal_data.get('hotspot_critical_ratio', 0)*100:.1f}%
- Severe Hotspots: {thermal_data.get('hotspot_severe_ratio', 0)*100:.1f}%

Risk Score: {thermal_risk}/100

=== HEALTH SCORING RULES ===
- NORMAL (90-100): All panels clean, thermal risk < 30
- MEDIUM (50-89): Dust detected OR moderate thermal risk (30-60)
- HIGH (0-49): Critical thermal issue (risk > 60)

Priority Levels:
- NORMAL: Clean panels, routine monitoring
- MEDIUM: Dust present, cleaning needed
- HIGH: Thermal issues, urgent action required

=== YOUR ANALYSIS ===
Based on the data:
- Health Score: {health}/100
- Priority: {priority}
- Recommendation: {rec}
- Summary: {summary}

Provide additional insights on maintenance needs."""

    # Try GenAI
    if state.genai_available:
        try:
            logger.info("🤖 Attempting to connect to Ollama...")
            
            response = requests.post(
                OLLAMA_URL,
                json={
                    "model": LLM_MODEL,
                    "prompt": prompt,
                    "stream": False,
                    "options": {
                        "temperature": GENAI_TEMPERATURE,
                        "num_predict": GENAI_MAX_TOKENS
                    }
                },
                timeout=OLLAMA_TIMEOUT
            )
            
            if response.status_code == 200:
                output = response.json().get("response", "")
                logger.info(f"✅ GenAI response received: {len(output)} chars")
                
                report = {
                    "health_score": health,
                    "recommendation": rec,
                    "summary": summary,
                    "priority": priority,
                    "root_cause": root,
                    "impact_assessment": impact,
                    "timeframe": timeframe,
                    "source": "genai",
                    "genai_insights": output[:500],
                    "baseline_aware": baseline_delta is not None,
                    "fault_confidence": 0.9
                }
                
                if deviation:
                    report["deviation_from_baseline"] = f"{deviation:.1f}°C"
                
                state.genai_consecutive_failures = 0
                logger.info(f"✅ GenAI: {report.get('recommendation')}")
                
                report["individual_panels"] = []
                for pd in panel_data:
                    panel_result = {
                        "panel_number": pd['panel_number'],
                        "status": pd['status'],
                        "has_dust": pd['has_dust'],
                        "crop_image": pd['crop_path'],
                        "bbox": pd['bbox']
                    }
                    report["individual_panels"].append(panel_result)
                    logger.info(f"✅ Added panel to report: {pd['panel_number']} - {pd['status']}")
                
                logger.info(f"📊 Total panels in report: {len(report['individual_panels'])}")
                return report
            else:
                raise Exception(f"HTTP {response.status_code}")
                
        except requests.exceptions.ConnectionError:
            logger.warning("❌ Cannot connect to Ollama")
            state.genai_available = False
            state.genai_consecutive_failures += 1
        except Exception as e:
            logger.error(f"❌ GenAI error: {e}")
            state.genai_consecutive_failures += 1
            if state.genai_consecutive_failures >= 3:
                state.genai_available = False
    
    # FALLBACK REPORT
    logger.info("⚠️ Using fallback report (GenAI unavailable)")
    
    report = {
        "health_score": health,
        "recommendation": rec,
        "summary": summary,
        "priority": priority,
        "root_cause": root,
        "impact_assessment": impact,
        "timeframe": timeframe,
        "source": "fallback",
        "baseline_aware": baseline_delta is not None,
        "genai_insights": "",
        "fault_confidence": 0.85
    }
    
    if deviation:
        report["deviation_from_baseline"] = f"{deviation:.1f}°C"
    
    report["individual_panels"] = []
    for pd in panel_data:
        panel_result = {
            "panel_number": pd['panel_number'],
            "status": pd['status'],
            "has_dust": pd['has_dust'],
            "crop_image": pd['crop_path'],
            "bbox": pd['bbox']
        }
        report["individual_panels"].append(panel_result)
        logger.info(f"✅ Added panel to report: {pd['panel_number']} - {pd['status']}")
    
    logger.info(f"📊 Total panels in report: {len(report['individual_panels'])}")
    return report

# =====================================================
# WEBSOCKET EVENTS (from work83.py - UNCHANGED)
# =====================================================
@socketio.on('connect')
def on_connect():
    state.clients_connected += 1
    print(f"✅ Client connected (total: {state.clients_connected})")

@socketio.on('disconnect')
def on_disconnect():
    state.clients_connected = max(0, state.clients_connected - 1)
    print(f"🔌 Client disconnected (total: {state.clients_connected})")

# =====================================================
# WEB INTERFACE
# ★ MODIFIED: single wide feed instead of two separate camera boxes
# =====================================================
@app.route("/")
def index():
    return render_template_string("""<!DOCTYPE html>
<html>
<head>
    <title>🌞 Solar Panel AI - Dual Camera</title>
    <script src="https://cdn.socket.io/4.5.4/socket.io.min.js"></script>
    <style>
        body {
            margin: 0;
            padding: 20px;
            background: #0a0a0a;
            color: #ffffff;
            font-family: 'Segoe UI', Arial, sans-serif;
        }
        .container {
            max-width: 1400px;
            margin: 0 auto;
        }
        h1 {
            text-align: center;
            font-size: 2em;
            margin-bottom: 10px;
            text-shadow: 2px 2px 4px rgba(0,0,0,0.5);
        }
        /* ── DUAL FEED BOX ─────────────────────────────────── */
        .dual-feed-box {
            background: #1a1a1a;
            border-radius: 12px;
            padding: 15px;
            margin-bottom: 20px;
            box-shadow: 0 4px 10px rgba(0,0,0,0.3);
        }
        .dual-feed-title {
            font-size: 1.2em;
            font-weight: bold;
            margin-bottom: 10px;
            text-align: center;
            color: #00f2fe;
        }
        #dualImg {
            width: 100%;
            height: auto;
            border-radius: 8px;
            border: 2px solid #333;
            display: block;
        }
        /* ── STATS ROW BELOW DUAL FEED ─────────────────────── */
        .dual-stats {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 15px;
            margin-top: 12px;
        }
        .stats-panel {
            background: #222;
            border-radius: 8px;
            padding: 10px 14px;
        }
        .stats-panel h4 {
            margin: 0 0 8px 0;
            font-size: 0.95em;
            color: #aaa;
            border-bottom: 1px solid #333;
            padding-bottom: 4px;
        }
        .stat-row {
            display: flex;
            justify-content: space-between;
            margin: 5px 0;
            font-size: 0.9em;
        }
        .label { color: #888; }
        .value { font-weight: bold; }
        .green  { color: #00ff88; }
        .red    { color: #ff4444; }
        .yellow { color: #ffaa00; }
        .orange { color: #ff9900; }
        /* ── REST ───────────────────────────────────────────── */
        .controls {
            display: flex;
            gap: 15px;
            justify-content: center;
            margin-bottom: 20px;
            flex-wrap: wrap;
        }
        button {
            padding: 12px 30px;
            font-size: 1.1em;
            border: none;
            border-radius: 8px;
            cursor: pointer;
            font-weight: bold;
            transition: all 0.3s;
            box-shadow: 0 3px 8px rgba(0,0,0,0.3);
        }
        button:hover {
            transform: translateY(-2px);
            box-shadow: 0 5px 12px rgba(0,0,0,0.4);
        }
        .btn-primary  { background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; }
        .btn-secondary{ background: linear-gradient(135deg, #f093fb 0%, #f5576c 100%); color: white; }
        .btn-info     { background: linear-gradient(135deg, #4facfe 0%, #00f2fe 100%); color: white; }
        .btn-warning  { background: linear-gradient(135deg, #fa709a 0%, #fee140 100%); color: white; }
        .btn-success  { background: linear-gradient(135deg, #84fab0 0%, #8fd3f4 100%); color: #333; }
        .fusion-report {
            background: #1a1a1a;
            border-radius: 12px;
            padding: 20px;
            margin-top: 20px;
            max-height: 0;
            overflow: hidden;
            transition: max-height 0.5s ease;
            box-shadow: 0 4px 10px rgba(0,0,0,0.3);
        }
        .fusion-report.show { max-height: 3000px; }
        .report-title {
            font-size: 1.3em;
            font-weight: bold;
            margin-bottom: 15px;
            text-align: center;
            color: #00ff88;
        }
        pre {
            background: #0a0a0a;
            padding: 15px;
            border-radius: 8px;
            overflow-x: auto;
            font-size: 0.9em;
            line-height: 1.6;
            border: 1px solid #333;
        }
        .status-bar {
            background: #1a1a1a;
            padding: 10px 20px;
            border-radius: 8px;
            display: flex;
            justify-content: space-around;
            margin-bottom: 20px;
            box-shadow: 0 2px 6px rgba(0,0,0,0.3);
        }
        .status-item { text-align: center; }
        .panel-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(420px, 1fr));
            gap: 20px;
            margin-top: 20px;
        }
        .panel-card {
            background: #222;
            border-radius: 8px;
            padding: 14px;
            text-align: center;
        }
        .panel-card-images {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 8px;
            margin-top: 8px;
        }
        .panel-img-block {
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 4px;
        }
        .panel-img-block span {
            font-size: 0.75em;
            color: #aaa;
            font-weight: bold;
        }
        .panel-card img { width: 100%; border-radius: 4px; object-fit: cover; }
        .queue-status {
            background: #1a1a1a;
            border-radius: 8px;
            padding: 15px;
            margin-bottom: 20px;
        }
        .capture-results { margin-top: 20px; }
        .capture-item {
            background: #222;
            border-radius: 8px;
            padding: 15px;
            margin-bottom: 15px;
        }
        .capture-item.processing     { border: 2px solid #ffaa00; }
        .capture-item.completed      { border: 2px solid #00ff88; }
        .capture-item.awaiting_input { border: 2px solid #4facfe; }

        /* ── INPUT MODAL OVERLAY ──────────────────────────────── */
        #inputModalOverlay {
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(0,0,0,0.75);
            z-index: 9999;
            align-items: center;
            justify-content: center;
        }
        #inputModalOverlay.active { display: flex; }
        #inputModal {
            background: #1a1a1a;
            border: 2px solid #4facfe;
            border-radius: 14px;
            padding: 30px 36px;
            min-width: 380px;
            max-width: 500px;
            width: 90%;
            box-shadow: 0 8px 32px rgba(0,0,0,0.6);
        }
        #inputModal h2 {
            margin: 0 0 6px;
            font-size: 1.2em;
            color: #4facfe;
        }
        #inputModal .modal-subtitle {
            color: #aaa;
            font-size: 0.88em;
            margin-bottom: 20px;
        }
        #inputModal .modal-panel-label {
            font-size: 1em;
            font-weight: bold;
            color: #fff;
            margin: 18px 0 10px;
            padding: 6px 10px;
            background: #2a2a2a;
            border-radius: 6px;
        }
        #inputModal label {
            display: block;
            font-size: 0.85em;
            color: #aaa;
            margin-bottom: 4px;
            margin-top: 10px;
        }
        #inputModal input[type=text] {
            width: 100%;
            box-sizing: border-box;
            padding: 10px 12px;
            border-radius: 7px;
            border: 1px solid #444;
            background: #111;
            color: #fff;
            font-size: 1em;
        }
        #inputModal input[type=text]:focus {
            outline: none;
            border-color: #4facfe;
        }
        #inputModal .modal-progress {
            font-size: 0.82em;
            color: #888;
            margin-bottom: 6px;
        }
        #inputModal .modal-btns {
            display: flex;
            gap: 12px;
            margin-top: 22px;
        }
        #inputModal .modal-btns button {
            flex: 1;
            padding: 11px;
            font-size: 1em;
        }
        #btnModalNext  { background: linear-gradient(135deg,#4facfe,#00f2fe); color:#111; }
        #btnModalSkip  { background: #333; color: #aaa; }
    </style>
</head>
<body>
    <div class="container">
        <h1>🌞 Solar Panel AI - Dual Camera System</h1>
        
        <div class="status-bar">
            <div class="status-item">
                <div class="label">RGB FPS</div>
                <div class="value" id="fps">0</div>
            </div>
            <div class="status-item">
                <div class="label">Thermal FPS</div>
                <div class="value" id="fps-thermal">0</div>
            </div>
            <div class="status-item">
                <div class="label">Baseline</div>
                <div class="value" id="baseline">Loading...</div>
            </div>
            <div class="status-item">
                <div class="value" id="genai-status">🤖 GenAI: Checking...</div>
            </div>
        </div>

        <!-- ── SINGLE DUAL FEED ─────────────────────────────── -->
        <div class="dual-feed-box">
            <div class="dual-feed-title">📷 RGB Detection &nbsp;|&nbsp; 🌡️ Thermal Analysis</div>
            <img id="dualImg"
                 src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
                 alt="Dual Feed">

            <!-- Stats below the dual feed -->
            <div class="dual-stats">
                <div class="stats-panel">
                    <h4>📷 RGB Stats</h4>
                    <div class="stat-row">
                        <span class="label">Total Panels:</span>
                        <span class="value" id="total">0</span>
                    </div>
                    <div class="stat-row">
                        <span class="label">Clean:</span>
                        <span class="value green" id="clean">0</span>
                    </div>
                    <div class="stat-row">
                        <span class="label">Dusty:</span>
                        <span class="value red" id="dusty">0</span>
                    </div>
                </div>
                <div class="stats-panel">
                    <h4>🌡️ Thermal Stats</h4>
                    <div class="stat-row">
                        <span class="label">Fault:</span>
                        <span class="value" id="fault">-</span>
                    </div>
                    <div class="stat-row">
                        <span class="label">Risk Score:</span>
                        <span class="value" id="risk">0/100</span>
                    </div>
                    <div class="stat-row">
                        <span class="label">Temp Range:</span>
                        <span class="value" id="temp-range">-</span>
                    </div>
                </div>
            </div>
        </div>
        <!-- ────────────────────────────────────────────────── -->
        
        <div class="controls">
            <button class="btn-success"   onclick="captureAndAnalyze()">📸 Capture & Analyze</button>
            <button class="btn-primary"   onclick="getFusionReport()">📊 Generate Instant Report</button>
            <button class="btn-secondary" onclick="document.getElementById('fusionReport').classList.remove('show')">✖️ Close Report</button>
            <button class="btn-info"      onclick="testGenAI()">🔧 Test GenAI</button>
            <button class="btn-warning"   onclick="resetBaseline()">🔄 Reset Baseline</button>
        </div>
        
        <div class="queue-status">
            <h3>📋 Capture Queue Status</h3>
            <div class="stat-row">
                <span class="label">Queue Size:</span>
                <span class="value" id="queue-size">0</span>
            </div>
            <div class="stat-row">
                <span class="label">Total Analyzed:</span>
                <span class="value green" id="total-analyzed">0</span>
            </div>
        </div>
        
        <div class="capture-results" id="captureResults">
            <h3>📊 Sequential Analysis Results</h3>
            <div id="resultsList"></div>
        </div>
        
        <div class="fusion-report" id="fusionReport">
            <div class="report-title">🤖 AI Fusion Analysis Report</div>
            <pre id="fusionContent">Click 'Generate Instant Report' or 'Capture & Analyze' to start...</pre>
            <div id="panelDetails"></div>
        </div>
    </div>

    <!-- ── PANEL INPUT MODAL ────────────────────────────────────── -->
    <div id="inputModalOverlay">
        <div id="inputModal">
            <h2>📝 Panel Details Required</h2>
            <div class="modal-subtitle">Analysis complete — enter details to send to scan section</div>
            <div class="modal-progress" id="modalProgress"></div>
            <div class="modal-panel-label" id="modalPanelLabel"></div>
            <label>Alert ID</label>
            <input type="text" id="modalAlertId" placeholder="e.g. ALERT-A-01" autocomplete="off">
            <label>Panel Number</label>
            <input type="text" id="modalPanelNumber" placeholder="e.g. P1" autocomplete="off">
            <div class="modal-btns">
                <button id="btnModalSkip"  onclick="modalSkip()">⏭ Skip Panel</button>
                <button id="btnModalNext"  onclick="modalNext()">✅ Next / Submit</button>
            </div>
        </div>
    </div>
    <!-- ──────────────────────────────────────────────────────────── -->

    <script>
        const socket = io();
        let captures = {};

        // ── MODAL STATE ──────────────────────────────────────────
        let modalQueue    = [];   // list of {capture_id, detected_panels}
        let modalCurrent  = null; // current capture being filled
        let modalPanelIdx = 0;    // current panel index within capture
        let modalInputs   = [];   // accumulated inputs for current capture

        function modalOpen(captureData) {
            modalCurrent  = captureData;
            modalPanelIdx = 0;
            modalInputs   = [];
            modalShowPanel();
        }

        function modalShowPanel() {
            if (!modalCurrent) return;
            const panels = modalCurrent.detected_panels || [];
            if (modalPanelIdx >= panels.length) {
                // all panels done for this capture → submit
                modalSubmit();
                return;
            }
            const p = panels[modalPanelIdx];
            document.getElementById('modalProgress').textContent =
                `Capture #${modalCurrent.capture_id}  —  Panel ${modalPanelIdx + 1} of ${panels.length}`;
            const statusLabel = p.has_dust ? '🔴 DUSTY PANEL' : '🟢 CLEAN PANEL';
            document.getElementById('modalPanelLabel').textContent =
                `${p.panel_number}  —  ${statusLabel}`;
            document.getElementById('modalAlertId').placeholder = `Alert ID for ${p.has_dust ? 'DUSTY' : 'CLEAN'} panel ${p.panel_number}`;
            document.getElementById('modalAlertId').value    = '';
            document.getElementById('modalPanelNumber').value = p.panel_number || '';
            document.getElementById('inputModalOverlay').classList.add('active');
            document.getElementById('modalAlertId').focus();
        }

        function modalNext() {
            const panels = modalCurrent ? (modalCurrent.detected_panels || []) : [];
            if (modalPanelIdx >= panels.length) return;
            const p = panels[modalPanelIdx];

            const alertId     = document.getElementById('modalAlertId').value.trim();
            const panelNumber = document.getElementById('modalPanelNumber').value.trim();

            if (!alertId) {
                document.getElementById('modalAlertId').style.border = '2px solid #ff4444';
                document.getElementById('modalAlertId').placeholder  = '⚠️ Alert ID is required!';
                return;
            }
            document.getElementById('modalAlertId').style.border = '';

            if (!panelNumber) {
                document.getElementById('modalPanelNumber').style.border = '2px solid #ff4444';
                document.getElementById('modalPanelNumber').placeholder  = '⚠️ Panel number is required!';
                return;
            }
            document.getElementById('modalPanelNumber').style.border = '';

            modalInputs.push({
                detected_panel_number: p.panel_number,
                alert_id:    alertId,
                panel_number: panelNumber
            });

            modalPanelIdx++;
            modalShowPanel();
        }

        function modalSkip() {
            // skip this panel — move to next without saving input
            if (!modalCurrent) return;
            const panels = modalCurrent.detected_panels || [];
            if (modalPanelIdx < panels.length) {
                modalPanelIdx++;
                modalShowPanel();
            }
        }

        async function modalSubmit() {
            document.getElementById('inputModalOverlay').classList.remove('active');

            if (!modalCurrent || modalInputs.length === 0) {
                modalNext_capture();
                return;
            }

            try {
                const res = await fetch('/submit_panel_inputs', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({
                        capture_id:  modalCurrent.capture_id,
                        panel_inputs: modalInputs
                    })
                });
                const out = await res.json();
                if (out.status === 'success') {
                    // brief non-blocking success toast
                    showToast(`✅ Sent ${out.sent_panels} panel(s) to scan section`);
                } else {
                    showToast(`❌ Failed: ${out.message || 'unknown error'}`, true);
                }
            } catch (e) {
                showToast('❌ Error submitting panel inputs: ' + e.message, true);
            }

            modalCurrent = null;
            modalInputs  = [];
            modalNext_capture();
        }

        function modalNext_capture() {
            if (modalQueue.length > 0) {
                modalOpen(modalQueue.shift());
            }
        }

        function enqueueModalCapture(data) {
            if (!modalCurrent) {
                modalOpen(data);
            } else {
                // don't add duplicate capture_ids
                const already = modalQueue.some(q => q.capture_id === data.capture_id)
                             || (modalCurrent && modalCurrent.capture_id === data.capture_id);
                if (!already) modalQueue.push(data);
            }
        }

        // Enter key submits
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && document.getElementById('inputModalOverlay').classList.contains('active')) {
                modalNext();
            }
        });

        // Simple toast notification (non-blocking)
        function showToast(msg, isError = false) {
            const t = document.createElement('div');
            t.textContent = msg;
            t.style.cssText = `
                position:fixed;bottom:30px;right:30px;z-index:99999;
                background:${isError ? '#7f1d1d' : '#064e3b'};
                color:#fff;padding:14px 20px;border-radius:10px;
                font-size:1em;box-shadow:0 4px 16px rgba(0,0,0,0.5);
                max-width:340px;word-wrap:break-word;
            `;
            document.body.appendChild(t);
            setTimeout(() => t.remove(), 4000);
        }

        // ── On page load: check if any captures are already pending input ──
        (async () => {
            try {
                const res  = await fetch('/get_pending_inputs');
                const data = await res.json();
                if (data.status === 'ok' && data.pending && data.pending.length > 0) {
                    data.pending.forEach(p => enqueueModalCapture(p));
                }
            } catch(e) {}
        })();
        // ────────────────────────────────────────────────────────

        // ── Single frame event now carries the combined RGB+Thermal image ──
        socket.on('frame', (data) => {
            document.getElementById('dualImg').src = 'data:image/jpeg;base64,' + data.image;
            document.getElementById('total').textContent = data.total;
            document.getElementById('clean').textContent = data.clean;
            document.getElementById('dusty').textContent = data.dusty;
            document.getElementById('fps').textContent   = data.fps;
        });
        
        // Thermal stats still update via separate event (no separate img needed)
        socket.on('thermal_frame', (data) => {
            document.getElementById('fault').textContent      = data.fault;
            document.getElementById('risk').textContent       = data.risk + '/100';
            document.getElementById('temp-range').textContent =
                data.min_temp.toFixed(1) + '°C – ' + data.max_temp.toFixed(1) + '°C';
        });
        
        // Capture status updates
        socket.on('capture_status', (data) => {
            document.getElementById('queue-size').textContent    = data.queue_size;
            document.getElementById('total-analyzed').textContent = data.total_analyzed;
            
            const resultsList = document.getElementById('resultsList');
            resultsList.innerHTML = '';
            
            data.results.forEach(result => {
                const item = document.createElement('div');
                item.className = 'capture-item ' + result.status;
                item.id = 'capture-' + result.id;
                
                let statusIcon = result.status === 'completed'      ? '✅' :
                                 result.status === 'processing'     ? '⏳' :
                                 result.status === 'awaiting_input' ? '📝' : '⏸️';
                
                item.innerHTML = `
                    <h4>${statusIcon} Capture #${result.id} - ${result.status.toUpperCase()}</h4>
                    <p>Timestamp: ${result.timestamp}</p>
                    ${result.status === 'awaiting_input' ? `
                        <p style="color:#4facfe;font-weight:bold;">⏳ Waiting for Alert ID &amp; Panel Number input</p>
                        <button onclick="reOpenModal(${result.id})" style="margin-top:8px;background:linear-gradient(135deg,#4facfe,#00f2fe);color:#111;">
                            📝 Enter Details
                        </button>
                    ` : ''}
                    ${result.report ? `
                        <div style="margin-top: 10px;">
                            <strong>Health Score: ${result.report.health_score}/100</strong><br>
                            <strong class="${result.report.priority === 'HIGH' ? 'red' :
                                            result.report.priority === 'MEDIUM' ? 'orange' : 'green'}">
                                Priority: ${result.report.priority}
                            </strong><br>
                            <strong>Recommendation: ${result.report.recommendation}</strong>
                        </div>
                        <button onclick="showCaptureDetails(${result.id})" style="margin-top: 10px;">View Full Report</button>
                    ` : ''}
                `;
                resultsList.appendChild(item);
                captures[result.id] = result;
            });
        });

        // Re-open modal for a specific capture (from "Enter Details" button)
        async function reOpenModal(captureId) {
            try {
                const res  = await fetch('/get_pending_inputs');
                const data = await res.json();
                if (data.status === 'ok') {
                    const found = data.pending.find(p => p.capture_id === captureId);
                    if (found) enqueueModalCapture(found);
                }
            } catch(e) { showToast('Error: ' + e.message, true); }
        }
        
        socket.on('analysis_complete', (data) => {
            const item = document.getElementById('capture-' + data.capture_id);
            if (item) item.scrollIntoView({ behavior: 'smooth', block: 'center' });
        });

        // Incoming: analysis finished, show modal
        socket.on('analysis_requires_input', (data) => {
            enqueueModalCapture(data);
        });
        
        // Poll for baseline / genai status
        setInterval(async () => {
            try {
                const res  = await fetch('/status');
                const data = await res.json();
                document.getElementById('baseline').textContent =
                    data.baseline_calibrated ? data.baseline_delta.toFixed(1) + '°C' : 'Learning';
                
                const genaiStatus = document.getElementById('genai-status');
                if (data.genai_available) {
                    genaiStatus.textContent = '🤖 GenAI: Online';
                    genaiStatus.style.color = '#00ff88';
                } else {
                    genaiStatus.textContent = `🤖 GenAI: Offline (${data.genai_failures} failures) - Using Fallback`;
                    genaiStatus.style.color = '#ff9900';
                }
                document.getElementById('fps-thermal').textContent = data.fps_thermal.toFixed(1);
            } catch(e) {}
        }, 2000);
        
        async function captureAndAnalyze() {
            try {
                const res  = await fetch('/capture');
                const data = await res.json();
                if (data.status === 'success') {
                    alert(`✅ Capture #${data.capture_id} added to queue!\\n\\nPosition: ${data.queue_position}\\nEstimated: ${data.queue_position * 5}s`);
                } else {
                    alert('❌ Error: ' + data.message);
                }
            } catch(e) { alert('Error capturing: ' + e.message); }
        }
        
        function showCaptureDetails(captureId) {
            const capture = captures[captureId];
            if (!capture || !capture.report) return;
            const report = capture.report;
            renderReport(report, `📸 CAPTURE #${captureId}`);
        }
        
        async function getFusionReport() {
            const reportDiv   = document.getElementById('fusionReport');
            const contentPre  = document.getElementById('fusionContent');
            const panelDetails= document.getElementById('panelDetails');
            
            contentPre.textContent = 'Generating AI analysis...';
            panelDetails.innerHTML = '';
            reportDiv.classList.add('show');
            
            try {
                const res  = await fetch('/fusion');
                const data = await res.json();
                renderReport(data, '⏰ INSTANT REPORT');
            } catch(e) {
                document.getElementById('fusionContent').textContent = 'Error: ' + e.message;
            }
        }
        
        function renderReport(data, header) {
            const reportDiv    = document.getElementById('fusionReport');
            const contentPre   = document.getElementById('fusionContent');
            const panelDetails = document.getElementById('panelDetails');
            
            const formatted = `
${header}
⏰ TIMESTAMP: ${data.capture_timestamp || data.timestamp || ''}

🏥 HEALTH SCORE: ${data.health_score}/100
📊 PRIORITY: ${data.priority}
⚡ RECOMMENDATION: ${data.recommendation}

📝 SUMMARY:
${data.summary}

🔍 ROOT CAUSE:
${data.root_cause}

📈 IMPACT ASSESSMENT:
${data.impact_assessment}

⏰ TIMEFRAME:
${data.timeframe}

📷 RGB DATA:
- Total Panels: ${data.rgb_panels_total || 0}
- Clean:        ${data.rgb_clean  || 0}
- Dusty:        ${data.rgb_dusty  || 0}

🌡️ THERMAL DATA:
- Fault:        ${data.thermal_fault    || 'N/A'}
- Severity:     ${data.thermal_severity || 'N/A'}
- Risk Score:   ${data.thermal_risk !== undefined ? data.thermal_risk + '/100' : 'N/A'}
- Min Temp:     ${data.thermal_min_temp !== undefined ? data.thermal_min_temp.toFixed(1) + '°C' : 'N/A'}
- Max Temp:     ${data.thermal_max_temp !== undefined ? data.thermal_max_temp.toFixed(1) + '°C' : 'N/A'}
- Temp Range:   ${data.thermal_min_temp !== undefined ?
                  data.thermal_min_temp.toFixed(1) + '°C – ' + data.thermal_max_temp.toFixed(1) + '°C'
                  : 'N/A'}
- Delta:        ${data.thermal_delta    !== undefined ? data.thermal_delta.toFixed(1)    + '°C' : 'N/A'}
- Mean Temp:    ${data.thermal_mean_temp !== undefined ? data.thermal_mean_temp.toFixed(1) + '°C' : 'N/A'}
- Baseline Δ:   ${data.baseline_delta != null ? data.baseline_delta.toFixed(1) + '°C' : 'Not calibrated yet'}

🤖 SOURCE: ${data.source}
📊 Baseline Aware: ${data.baseline_aware ? 'Yes' : 'No'}
${data.deviation_from_baseline ? '📐 Deviation from Baseline: ' + data.deviation_from_baseline : ''}
`;
            contentPre.textContent = formatted;
            
            if (data.individual_panels && data.individual_panels.length > 0) {
                // Thermal snap path is stored on the report object (same image for all panels)
                const thermalSnapPath = data.thermal_snap_path || null;
                let html = '<div class="report-title">📋 Individual Panel Analysis</div><div class="panel-grid">';
                for (const panel of data.individual_panels) {
                    const cls = panel.status === 'CLEAN' ? 'green' : 'red';
                    const borderColor = panel.status === 'CLEAN' ? '#00ff88' : '#ff4444';

                    const rgbImgHTML = panel.crop_image
                        ? `<img src="/panel_crop?path=${encodeURIComponent(panel.crop_image)}"
                                alt="${panel.panel_number} RGB"
                                style="border:2px solid ${borderColor};"
                                onerror="this.parentElement.innerHTML='<p style=color:#888>No RGB image</p>'">`
                        : '<p style="color:#888;">No RGB image</p>';

                    const thermalImgHTML = thermalSnapPath
                        ? `<img src="/thermal_snap?path=${encodeURIComponent(thermalSnapPath)}"
                                alt="Thermal"
                                style="border:2px solid #ff9900;"
                                onerror="this.parentElement.innerHTML='<p style=color:#888>No thermal</p>'">`
                        : '<p style="color:#888;">No thermal image</p>';

                    html += `
                        <div class="panel-card">
                            <h3 style="margin:0 0 4px;">${panel.panel_number}</h3>
                            <p class="${cls}" style="margin:2px 0;">Status: ${panel.status}</p>
                            <p style="margin:2px 0;color:#aaa;font-size:0.85em;">Has Dust: ${panel.has_dust ? 'Yes' : 'No'}</p>
                            <div class="panel-card-images">
                                <div class="panel-img-block">
                                    <span>📷 RGB</span>
                                    ${rgbImgHTML}
                                </div>
                                <div class="panel-img-block">
                                    <span>🌡️ Thermal</span>
                                    ${thermalImgHTML}
                                </div>
                            </div>
                        </div>`;
                }
                html += '</div>';
                panelDetails.innerHTML = html;
            }
            
            reportDiv.classList.add('show');
            reportDiv.scrollIntoView({ behavior: 'smooth' });
        }
        
        async function testGenAI() {
            const reportDiv  = document.getElementById('fusionReport');
            const contentPre = document.getElementById('fusionContent');
            contentPre.textContent = 'Testing Ollama connection...';
            reportDiv.classList.add('show');
            try {
                const res  = await fetch('/test_genai');
                const data = await res.json();
                contentPre.textContent = data.status === 'success'
                    ? `✅ SUCCESS!\\n\\nOllama is working!\\nModel: ${data.model}\\nResponse: ${data.response}`
                    : `❌ ERROR!\\n\\n${data.message}\\n\\nTo fix:\\n1. Install Ollama: https://ollama.ai\\n2. Pull model: ollama pull tinyllama:latest\\n3. Start server: ollama serve`;
            } catch(e) {
                document.getElementById('fusionContent').textContent = `❌ ERROR!\\n\\n${e.message}`;
            }
        }
        
        async function resetBaseline() {
            try {
                const res  = await fetch('/reset_baseline');
                const data = await res.json();
                alert(data.status);
            } catch(e) { alert('Error resetting baseline: ' + e.message); }
        }
    </script>
</body>
</html>""")

@app.route("/fusion")
def fusion():
    """Generate instant fusion report"""
    try:
        with state.thermal_lock:
            thermal_data = state.thermal_data
        
        with state.frame_lock:
            panel_data = state.panel_data.copy() if state.panel_data else []
        
        if state.dusty_panels > 0:
            rgb_label = "DUSTY"
            rgb_conf = 0.8
        elif state.clean_panels > 0:
            rgb_label = "CLEAN"
            rgb_conf = 0.8
        else:
            rgb_label = "NO PANEL"
            rgb_conf = 0.0
        
        report = generate_fusion_report(rgb_label, rgb_conf, thermal_data, panel_data)
        report["timestamp"] = datetime.now().isoformat()
        report["rgb_panels_total"] = state.total_panels
        report["rgb_clean"] = state.clean_panels
        report["rgb_dusty"] = state.dusty_panels
        if thermal_data:
            report["thermal_fault"]     = thermal_data.get("fault", "N/A")
            report["thermal_severity"]  = thermal_data.get("severity", "N/A")
            report["thermal_risk"]      = thermal_data.get("risk_score", 0)
            report["thermal_min_temp"]  = thermal_data.get("min_temp", 0)
            report["thermal_max_temp"]  = thermal_data.get("max_temp", 0)
            report["thermal_delta"]     = thermal_data.get("delta", 0)
            report["thermal_mean_temp"] = thermal_data.get("mean_temp", 0)
            report["baseline_delta"]    = thermal_data.get("baseline_delta")
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        with open(os.path.join(FUSION_SAVE_DIR, f"fusion_{timestamp}.json"), 'w') as f:
            json.dump(report, f, indent=4)
        
        state.fusion_history.append(report)
        return jsonify(report)
    except Exception as e:
        logger.error(f"Fusion error: {e}")
        return jsonify({"error": str(e)}), 500

@app.route("/capture")
def capture():
    """Capture current frame and add to analysis queue"""
    try:
        with state.frame_lock:
            if state.current_frame is None:
                return jsonify({"status": "error", "message": "No frame available"}), 400
            frame = state.current_frame.copy()
            panel_data = state.panel_data.copy() if state.panel_data else []
        
        with state.thermal_lock:
            thermal_data = state.thermal_data.copy() if state.thermal_data else None
        
        capture_id = capture_queue.add_capture(frame, panel_data, thermal_data)
        
        return jsonify({
            "status": "success",
            "capture_id": capture_id,
            "queue_position": capture_queue.queue.qsize(),
            "message": f"Capture #{capture_id} added to queue"
        })
        
    except Exception as e:
        logger.error(f"Capture error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/submit_panel_inputs", methods=["POST"])
def submit_panel_inputs():
    """
    payload:
    {
      "capture_id": 12,
      "panel_inputs": [
        {"detected_panel_number":"P1","alert_id":"ALERT-A-01","panel_number":"P1"},
        {"detected_panel_number":"P2","alert_id":"ALERT-A-01","panel_number":"P2"}
      ]
    }
    """
    try:
        payload = request.get_json(force=True) or {}
        capture_id = payload.get("capture_id")
        panel_inputs = payload.get("panel_inputs", [])

        if capture_id is None or not isinstance(panel_inputs, list) or len(panel_inputs) == 0:
            return jsonify({"status": "error", "message": "capture_id and panel_inputs are required"}), 400

        with capture_queue.lock:
            capture_item = capture_queue.awaiting_user_input.get(capture_id)

        if not capture_item:
            return jsonify({"status": "error", "message": "Capture not waiting for input"}), 404

        panel_data = capture_item.get("panel_data", [])
        report_base = capture_item.get("report", {})
        per_panel_reports = capture_item.get("per_panel_reports", {})  # NEW: per-panel GenAI reports
        frame_path = capture_item.get("frame_path")
        thermal_snap_path = capture_item.get("thermal_snap_path")
        thermal_data_snapshot = capture_item.get("thermal_data") or state.thermal_data

        thermal_bytes_snapshot = None
        if thermal_snap_path and os.path.exists(thermal_snap_path):
            with open(thermal_snap_path, "rb") as f:
                thermal_bytes_snapshot = f.read()
        else:
            with state.thermal_lock:
                thermal_bytes_snapshot = state.thermal_image_bytes

        sent_count = 0
        send_errors = []

        if ENABLE_LAPTOP_SYNC and laptop_sync and not laptop_sync.connected:
            laptop_sync.connect()

        for idx, inp in enumerate(panel_inputs):
            detected_panel = str(inp.get("detected_panel_number", "")).strip()
            alert_id = str(inp.get("alert_id", "")).strip()
            final_panel_number = str(inp.get("panel_number", "")).strip()

            if not alert_id or not final_panel_number:
                send_errors.append(f"Panel input #{idx+1}: alert_id/panel_number missing")
                continue

            # match detected panel from panel_data
            matched = None
            for p in panel_data:
                if str(p.get("panel_number", "")).strip() == detected_panel:
                    matched = copy.deepcopy(p)
                    break

            if matched is None and idx < len(panel_data):
                matched = copy.deepcopy(panel_data[idx])

            if matched is None:
                send_errors.append(f"Could not map detected panel '{detected_panel}'")
                continue

            matched["panel_number"] = final_panel_number

            # Use per-panel GenAI report if available, else fall back to report_base
            panel_key = str(matched.get("panel_number") or detected_panel).strip()
            # Try the original detected panel key before rename
            orig_key = str(inp.get("detected_panel_number", "")).strip()
            if orig_key in per_panel_reports:
                single_report = copy.deepcopy(per_panel_reports[orig_key])
                logger.info(f"✅ Using per-panel GenAI report for {orig_key} ({panel_key})")
            elif panel_key in per_panel_reports:
                single_report = copy.deepcopy(per_panel_reports[panel_key])
            else:
                # fallback: copy overall report
                logger.warning(f"⚠️ No per-panel report found for '{orig_key}', using overall report")
                single_report = copy.deepcopy(report_base)
            single_report["alert_id"] = alert_id
            single_report["entered_panel_number"] = final_panel_number
            single_report["individual_panels"] = [{
                "panel_number": final_panel_number,
                "has_dust": matched.get("has_dust", False),
                "status": "DUSTY" if matched.get("has_dust", False) else "CLEAN",
                "crop_image": matched.get("crop_path")
            }]
            single_report["rgb_panels_total"] = 1
            single_report["rgb_clean"] = 0 if matched.get("has_dust", False) else 1
            single_report["rgb_dusty"] = 1 if matched.get("has_dust", False) else 0

            if ENABLE_LAPTOP_SYNC and laptop_sync and laptop_sync.connected:
                unique_capture_id = f"{capture_id}_{final_panel_number}_{idx+1}"
                panel_digits = ''.join(ch for ch in final_panel_number if ch.isdigit())
                row_number = int(panel_digits) if panel_digits else None
                ok = laptop_sync.send_analysis_result(
                    unique_capture_id,
                    single_report,
                    frame_path,
                    [matched],
                    thermal_bytes_snapshot,
                    thermal_data_snapshot,
                    alert_id=alert_id,
                    panel_id=final_panel_number,
                    row_number=row_number
                )
                if ok:
                    sent_count += 1
                else:
                    send_errors.append(f"Failed to send panel {final_panel_number}")
            else:
                send_errors.append("Laptop sync not connected")

        # mark done and remove waiting item
        capture_item["status"] = "completed"
        capture_item["input_required"] = False
        capture_item["sent_panels"] = sent_count
        capture_item["send_errors"] = send_errors

        with capture_queue.lock:
            capture_queue.awaiting_user_input.pop(capture_id, None)
            for i, result in enumerate(capture_queue.results):
                if result["id"] == capture_id:
                    capture_queue.results[i] = capture_item
                    break

        # ── SAVE ANALYSIS RECORD TO PI ──────────────────────────────
        try:
            record = {
                "capture_id":        capture_id,
                "timestamp":         capture_item.get("timestamp", datetime.now().isoformat()),
                "submitted_at":      datetime.now().isoformat(),
                "frame_path":        capture_item.get("frame_path"),
                "thermal_snap_path": capture_item.get("thermal_snap_path"),
                "sent_panels":       sent_count,
                "send_errors":       send_errors,
                "panel_inputs":      panel_inputs,
                "report_summary": {
                    "health_score":    report_base.get("health_score"),
                    "priority":        report_base.get("priority"),
                    "recommendation":  report_base.get("recommendation"),
                    "summary":         report_base.get("summary"),
                    "root_cause":      report_base.get("root_cause"),
                    "impact_assessment": report_base.get("impact_assessment"),
                    "timeframe":       report_base.get("timeframe"),
                    "source":          report_base.get("source"),
                    "thermal_fault":   report_base.get("thermal_fault"),
                    "thermal_severity":report_base.get("thermal_severity"),
                    "thermal_risk":    report_base.get("thermal_risk"),
                    "thermal_min_temp":report_base.get("thermal_min_temp"),
                    "thermal_max_temp":report_base.get("thermal_max_temp"),
                    "thermal_delta":   report_base.get("thermal_delta"),
                    "thermal_mean_temp":report_base.get("thermal_mean_temp"),
                    "baseline_delta":  report_base.get("baseline_delta"),
                    "rgb_panels_total":report_base.get("rgb_panels_total"),
                    "rgb_clean":       report_base.get("rgb_clean"),
                    "rgb_dusty":       report_base.get("rgb_dusty"),
                    "genai_insights":  report_base.get("genai_insights", ""),
                },
                "panel_details": [
                    {
                        "detected_panel_number": inp.get("detected_panel_number"),
                        "alert_id":              inp.get("alert_id"),
                        "panel_number":          inp.get("panel_number"),
                    }
                    for inp in panel_inputs
                ]
            }
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            record_filename = f"analysis_{capture_id}_{ts}.json"
            record_path = os.path.join(ANALYSIS_RECORDS_DIR, record_filename)
            with open(record_path, 'w') as _rf:
                json.dump(record, _rf, indent=4)
            logger.info(f"💾 Analysis record saved: {record_path}")
        except Exception as save_err:
            logger.error(f"Failed to save analysis record: {save_err}")
        # ────────────────────────────────────────────────────────────

        socketio.emit('capture_status', capture_queue.get_queue_status(), namespace='/')

        return jsonify({
            "status": "success",
            "capture_id": capture_id,
            "sent_panels": sent_count,
            "errors": send_errors
        })

    except Exception as e:
        logger.error(f"submit_panel_inputs error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/get_pending_inputs")
def get_pending_inputs():
    """Return all captures currently awaiting user input (alert ID + panel number)"""
    try:
        with capture_queue.lock:
            pending = []
            for capture_id, capture_item in capture_queue.awaiting_user_input.items():
                pending.append({
                    'capture_id': capture_id,
                    'detected_panels': [
                        {
                            'panel_number': p.get('panel_number', f'P{idx+1}'),
                            'has_dust': p.get('has_dust', False)
                        }
                        for idx, p in enumerate(capture_item.get('panel_data', []))
                    ]
                })
        return jsonify({"status": "ok", "pending": pending})
    except Exception as e:
        logger.error(f"get_pending_inputs error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/panel_crop")
def panel_crop():
    """Serve individual panel crop images"""
    try:
        crop_path = request.args.get('path')
        if crop_path and os.path.exists(crop_path):
            return send_file(crop_path, mimetype='image/jpeg')
        else:
            return "Image not found", 404
    except Exception as e:
        logger.error(f"Error serving crop: {e}")
        return str(e), 500

@app.route("/thermal_snap")
def thermal_snap():
    """Serve thermal snapshot images saved at capture time"""
    try:
        snap_path = request.args.get('path')
        if snap_path and os.path.exists(snap_path):
            return send_file(snap_path, mimetype='image/jpeg')
        else:
            return "Thermal snap not found", 404
    except Exception as e:
        logger.error(f"Error serving thermal snap: {e}")
        return str(e), 500

@app.route("/laptop_status")
def laptop_status():
    return jsonify({
        "connected": laptop_sync.connected if laptop_sync else False,
        "enabled": ENABLE_LAPTOP_SYNC,
        "url": LAPTOP_URL if ENABLE_LAPTOP_SYNC else None
    })

@app.route("/status")
def status():
    with state.thermal_lock:
        thermal_data = state.thermal_data
    
    return jsonify({
        "status": "running",
        "total_panels": state.total_panels,
        "clean_panels": state.clean_panels,
        "dusty_panels": state.dusty_panels,
        "fps_rgb": state.fps,
        "thermal_fault": thermal_data["fault"] if thermal_data else None,
        "thermal_risk": thermal_data["risk_score"] if thermal_data else 0,
        "baseline_calibrated": state.baseline.is_calibrated,
        "baseline_delta": state.baseline.baseline_delta,
        "baseline_samples": len(state.baseline.baseline_samples),
        "fps_thermal": state.fps_thermal,
        "genai_available": state.genai_available,
        "genai_failures": state.genai_consecutive_failures
    })

@app.route("/reset_baseline")
def reset_baseline():
    state.baseline.reset_baseline()
    return jsonify({"status": "Baseline reset, will recalibrate"})

@app.route("/test_genai")
def test_genai():
    """Test GenAI connection"""
    try:
        logger.info("Testing Ollama connection...")
        response = requests.post(
            OLLAMA_URL,
            json={
                "model": LLM_MODEL,
                "prompt": "Say 'Hello' in one word.",
                "stream": False,
                "options": {
                    "temperature": 0.1,
                    "num_predict": 10
                }
            },
            timeout=10
        )
        
        if response.status_code == 200:
            output = response.json().get("response", "")
            state.genai_available = True
            state.genai_consecutive_failures = 0
            return jsonify({
                "status": "success",
                "message": "Ollama is working!",
                "response": output,
                "model": LLM_MODEL
            })
        else:
            return jsonify({
                "status": "error",
                "message": f"Ollama returned status {response.status_code}"
            }), 500
    except requests.exceptions.ConnectionError:
        return jsonify({
            "status": "error",
            "message": "Cannot connect to Ollama. Is it running? Start with: ollama serve"
        }), 500
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500

# =====================================================
# MAIN
# =====================================================
if __name__ == "__main__":
    print("=" * 60)
    print("⚡ DUAL CAMERA WEBSOCKET LOW LATENCY MODE")
    print("=" * 60)
    print(f"RGB Model: {MODEL_PATH}")
    print(f"IMG_SIZE: {IMG_SIZE}")
    print(f"JPEG Quality: {JPEG_QUALITY}")
    print(f"Process every {PROCESS_EVERY_N_FRAMES} frames")
    print(f"Thermal Baseline Learning: {'ENABLED' if BASELINE_LEARNING_ENABLED else 'DISABLED'}")
    print(f"Panel Crops Directory: {PANEL_CROPS_DIR}")
    print(f"Captured Images Directory: {CAPTURED_IMAGES_DIR}")
    print("=" * 60)
    
    # Start camera
    camera_thread = threading.Thread(target=camera_worker, daemon=True)
    camera_thread.start()
    
    print("🌐 Server: http://0.0.0.0:5000")
    print("💡 Using WebSocket for minimal latency!")
    print("📷 RGB + 🌡️ Thermal cameras composited side-by-side")
    print("🔢 Panel numbering enabled (P1, P2, P3...)")
    print("✂️ Panel cropping enabled")
    print("📸 Capture & Sequential Analysis enabled")
    print("=" * 60)
    
    try:
        socketio.run(app, host="0.0.0.0", port=5001, debug=False)
    except KeyboardInterrupt:
        print("\n🛑 Stopped")
