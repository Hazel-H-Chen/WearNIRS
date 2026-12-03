# fNIRS Monitor — Setup

## Install dependencies
```
pip install -r requirements.txt
```

## Run
```
cd fnirs_app
uvicorn backend:app --reload
```

Then open http://localhost:8000 in a browser.

## File structure
```
fnirs_app/
├── backend.py        # FastAPI server + BLE
├── requirements.txt
├── static/
│   └── index.html    # Frontend
└── sessions/         # CSV files saved here (auto-created)
```

## CSV format
Each session saves to `sessions/YYYYMMDD_HHMMSS_label.csv`:
```
time_s, HbO_uM, HbR_uM
0.000,  1.234,  -0.456
...
```
