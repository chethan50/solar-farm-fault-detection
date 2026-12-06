# Raspberry Pi components

| File | Runs on | Purpose |
|---|---|---|
| `edge_inspection_node.py` | Raspberry Pi (camera + MLX90640) | YOLO panel/dust detection, thermal hotspot analysis, RGB+thermal fusion report, local LLM summary, live dashboard on :5001, sync to the Solar Guardian server |
| `laptop_receiver.py` | Laptop | Optional Flask/Socket.IO relay that receives Pi results |
| `test_pi_sender.py` | Laptop | Sends fake Pi results to test the pipeline without hardware |

### Edge node quick start (on the Pi)

```bash
pip install -r requirements-edge.txt
export SOLAR_MODEL_PATH=/home/pi/models/best.pt        # trained YOLO weights (panel, dust)
export SOLAR_SERVER_URL=http://<laptop-ip>:3000         # Solar Guardian backend
python edge_inspection_node.py                          # dashboard: http://<pi-ip>:5001
```

Optional: run `ollama serve` with `phi3:mini` on the Pi for AI-written fault reports.

---

## Laptop receiver

This directory contains the Flask-based receiver server that communicates with Raspberry Pi devices for solar panel analysis.

## Setup

1. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## Running the Server

```bash
python laptop_receiver.py
```

The server will start on `http://localhost:5001` and listen for Socket.IO connections from:
- Raspberry Pi devices (sending analysis results)
- Frontend clients (receiving live scan updates)

## API

### Health Check
- `GET /health` - Returns server status

### Socket.IO Events

#### From Raspberry Pi
- `pi_analysis_result` - Send analysis data with the following structure:
  ```json
  {
    "capture_id": "unique_capture_id",
    "timestamp": "2024-01-01T12:00:00Z",
    "report": {
      "health_score": 85.5,
      "priority": "HIGH",
      "recommendation": "Clean panels",
      "timeframe": "immediate",
      "summary": "Analysis complete",
      "root_cause": "dust accumulation",
      "impact_assessment": "reduced efficiency"
    },
    "rgb_stats": {
      "total": 20,
      "clean": 15,
      "dusty": 5
    },
    "frame_b64": "base64_encoded_main_image",
    "panel_crops": [
      {
        "panel_number": "P1",
        "status": "CLEAN",
        "has_dust": false,
        "image_b64": "base64_encoded_crop"
      }
    ]
  }
  ```

#### To Frontend Clients
- `new_result` - Broadcasts processed analysis results to connected clients
- `pi-analysis-received` - Confirmation sent back to Pi after processing

## Image Storage

Received images are automatically saved to:
- `../server/received_from_pi/captures/` - Main frame images
- `../server/received_from_pi/panel_crops/` - Individual panel crop images

Images are accessible via the main server at `/api/pi-images/...`

## Integration

The frontend automatically connects to this server at startup and displays live Pi scans alongside stored API scans in the Scans page.
