# ☀️ Solar Guardian: Drone-Based Solar Farm Fault Detection

> 🏆 **L&T Techgium: Semi-Finalist.** An operator watches the whole solar farm from a dashboard, and a drone inspects only the rows that need attention. A Raspberry Pi analyses every panel with RGB and thermal cameras, and a local GenAI model explains what went wrong and how to fix it.

`Python` `YOLOv8` `Raspberry Pi` `Ollama (Phi-3)` `MLX90640` `ESP32` `React` `Express` `PostgreSQL` · Feb 2026 – May 2026

<p align="center">
  <img src="docs/sample-captures/rgb_capture.jpg" width="32%" alt="RGB capture"/>
  <img src="docs/sample-captures/thermal_capture.jpg" width="32%" alt="Thermal capture"/>
  <img src="docs/sample-captures/panel_crop.jpg" width="32%" alt="Cropped panel"/>
</p>

## Workflow

1. **Monitor**: the dashboard shows every panel in 🟢 **green** (healthy), 🟠 **orange** (a problem but still working, needs a look) or 🔴 **red** (critical failure, needs immediate attention).
2. **Alert**: when panels start underperforming (seen in the ESP32 power readings), the **Alerts** page names the **exact row**.
3. **Inspect**: the **drone flies to that row** and photographs every panel (for example all 10 panels) with an **RGB camera and a thermal camera**.
4. **Analyse on the edge**: a **Raspberry Pi** processes the images and checks each panel for the **4 faults we monitor**:
   - dust and bird droppings
   - leaves on the panel
   - unusual or uneven heating
   - circuit failure
5. **Explain**: **Phi-3 running on Ollama** reasons about why the panel is underperforming and writes a detailed report with suggested fixes.
6. **Act**: the result comes back to the website automatically. Every scan appears on the **Scans** page, a **ticket is created and assigned to an available technician**, and it is cleared once the panel is fixed.

## Team and my role

This was a team project, and everyone contributed across sections. My main areas were **data collection and annotation** (1,500+ images), **YOLOv8 panel detection** (fine-tuning and making it run on the Pi), and the **GenAI layer**: Phi-3 on Ollama reasoning and report generation, with a rule-based fallback.

## How it works (technical)


```mermaid
flowchart LR
  subgraph Field
    ESP[ESP32 + INA219<br/>voltage / current / power<br/>every 5 s]
    PI[Raspberry Pi<br/>RGB camera + YOLO<br/>MLX90640 thermal]
  end
  subgraph Server[Solar Guardian server - Express + Socket.IO]
    API[REST API]
    WS[Live events]
  end
  DB[(PostgreSQL / Prisma)]
  UI[React dashboard]
  ESP -->|POST /api/panels/sensor-update| API
  PI -->|RGB + thermal + fusion report| WS
  API --> DB
  WS --> DB
  API --> UI
  WS --> UI
```

1. **Electrical monitoring**: each ESP32 reads an INA219 sensor and posts voltage, current and power every 5 seconds. The server maps devices to panels. A panel shows **offline** when its sensor goes silent and **warning** when its share of the voltage drops below a healthy minimum.
2. **Visual inspection (YOLOv8)**: a custom YOLOv8 model, trained on **1,500+ self-collected and annotated images** and optimised for edge inference (320 px input, frame skipping), on the Pi finds every panel and any dust or soiling, then numbers and crops each panel (`P1`, `P2`, …).
3. **Thermal inspection**: the MLX90640 (32×24) frame is checked for hotspots at three levels: mild (+6 °C), severe (+10 °C) and critical (+15 °C) above the mean. Hotspot area ratios are measured too. The node **learns a per-site thermal baseline** from 20 healthy scans, so it flags real deviations rather than sunny days.
4. **Fusion and report**: RGB and thermal results are combined into a **health score (0–100)**, a priority, a root cause, an impact and a recommended action. A local LLM (Ollama `phi3:mini`) can write a plain-English report, with a rule-based fallback.
5. **Operations dashboard**: live panel grid, scans with RGB/thermal images, alerts, analytics (power, efficiency by zone, fault trends), weather, technicians and **tickets** created from faults.

## Tech stack

| Layer | Technologies |
|---|---|
| Edge AI | Raspberry Pi, Python, OpenCV, Ultralytics YOLO, MLX90640 thermal camera, SciPy, Flask-SocketIO, Ollama |
| Sensors | ESP32-WROOM / ESP32-C6, INA219, Arduino C++ |
| Backend | Node.js, Express, TypeScript, Socket.IO, Prisma ORM, PostgreSQL (Neon) |
| Frontend | React, Vite, TypeScript, Tailwind CSS, shadcn/ui, Recharts |

## Repository layout

| Path | Contents |
|---|---|
| `src/` | React dashboard: Dashboard, Panel Grid, Scans, Alerts, Analytics, Tickets, Technicians, Settings |
| `server/` | Express API (`panels`, `solar-scans`, `faults`, `tickets`, `technicians`, `weather`, `analytics`), Socket.IO, Prisma schema and seed |
| `pi/` | Raspberry Pi edge inspection node and laptop receiver ([details](pi/README.md)) |
| `firmware/` | ESP32 + INA219 sketches (set your Wi-Fi and server IP before flashing) |
| `docs/` | database tables, setup guide, sample captures |

## Run it

```bash
npm install && (cd server && npm install)
copy .env.example .env               # set DATABASE_URL (PostgreSQL) and VITE_API_URL
copy server\.env.example server\.env
cd server && npx prisma generate && npx prisma db push && npx prisma db seed && cd ..
npm run dev:all                      # dashboard http://localhost:8080 · API http://localhost:3000
```

For the hardware, flash `firmware/*` to the ESP32 boards and start `pi/edge_inspection_node.py` on the Raspberry Pi (see [pi/README.md](pi/README.md)).
