# ShivaiSalesBg

Standalone FastAPI backend for **ShivAi Sales Automation**. The React frontend lives separately at [Athar9909/ShivaiSales](https://github.com/Athar9909/ShivaiSales).

The backend includes sample-workspace authentication, role and tenant checks, RFQ preparation, quotation calculations and PDFs, approval gates, stock/BOM availability and reservations, four simulated mailboxes, digital and voice employee scenarios, recurring preparation batches, and approved follow-up scheduling. Mail delivery, ERP connections and voice calls are simulated; no customer system is contacted.

## Run locally

Use Python 3.12:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Health check: `GET http://127.0.0.1:8000/api/health`.

The first start seeds the sample workspace. Demo login uses `admin@shivai.local` / `ShivAi@2026!`; the other role accounts use the same sample password. These are deliberately public demo credentials. The backend does not contain a frontend build.

## Deploy the service

Run this backend as a persistent Python process, or build the included Docker image. Its SQLite database, sessions, audit history, schedules and uploads live under `SHIVAI_DATA_DIR` (default: `./data`). Mount persistent storage there. Run one application worker against that local database. The heartbeat continues batch preparation and due simulated replies while the process remains running.

Start command:

```sh
python -m uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
```

Docker example:

```sh
docker build -t shivai-sales-backend .
docker run --rm -p 8000:8000 -v shivai-sales-data:/app/data -e SHIVAI_ALLOWED_ORIGINS=https://shivai-sales.vercel.app shivai-sales-backend
```

Ordinary serverless deployments with temporary local files do not preserve this application's state or guarantee its continuous heartbeat. A serverless adaptation requires shared durable storage and a managed scheduler/worker.

## Connect the Vercel frontend

After deploying this service to an HTTPS backend URL, configure the **frontend project's** `/api/:path*` rewrite to proxy to `https://YOUR-BACKEND-HOST/api/:path*`. Keep the frontend API requests relative to `/api`, so session cookies remain on the frontend origin.

The deployed demo frontend `https://shivai-sales.vercel.app` is trusted by default when `SHIVAI_ALLOWED_ORIGINS` is unset. Set this variable explicitly to replace that default, for example `SHIVAI_ALLOWED_ORIGINS=https://shivai-sales.vercel.app`, when configuring proxied writes. Multiple explicitly trusted origins may be comma-separated. This setting validates request origins; it does not enable cross-origin browser access. Local Vite development can proxy `/api` to `http://127.0.0.1:8000`.

This repository supplies the backend service. Creating it does not automatically connect an existing frontend deployment.

## Verify

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

The suite covers authentication, isolation, pricing, approvals, PDFs, reservations, prepared replies, scheduling, and repeating batches. Real environment files, source-project credentials, local databases and uploaded documents are excluded from Git.
