# Zone Inspect

Visual inspection and defect analysis system powered by neural networks.

## Overview

Zone Inspect is a web-based inspection platform that uses neural network analysis (EfficientNet-B4) to detect defects and deviations by comparing photographed assemblies against reference templates. Originally designed for PCB inspection, the system is equally effective for mechanical assemblies, wire harnesses, connectors, and any production component that can be visually compared to a reference.

## Key Features

- **Template-based inspection** -- define zones on a reference image, inspect against live photos
- **Neural network analysis** -- EfficientNet-B4 model for defect detection with configurable sensitivity
- **Subzone decomposition** -- automatic splitting of large zones for granular analysis
- **Mobile camera support** -- use a phone as a wireless camera via QR-code pairing
- **Role-based access control** -- admin / lead / operator roles with group isolation
- **External API** -- RESTful API (v1) for integration with MES and other systems
- **Inspection history** -- full audit trail with images stored in Cloudflare R2
- **Bilingual documentation** -- built-in EN/RU doc page

## How It Works

The inspection pipeline runs in several stages for each uploaded photo:

### 1. Global Alignment

The input photo is aligned to the reference image using SIFT feature matching (5000 keypoints) with FLANN-based matching and RANSAC homography. This produces a warped image that overlaps precisely with the reference, compensating for camera angle, position, and scale differences.

### 2. Zone Matching

Each defined zone is extracted from the warped image and ranked against the reference zone crops:

- **SSIM pre-ranking** — all zones are scored quickly via structural similarity; top-3 candidates advance.
- **Neural scoring** — EfficientNet-B4 computes global cosine similarity (pooled layer-7 features) for the top candidates. Best match above 0.55 threshold wins.
- **Fallback strategies** — if global homography fails, the system tries local SIFT alignment per zone, then OpenCV template matching.

### 3. Defect Detection (Neural Mode)

The matched zone pair (reference crop vs. extracted crop) is analyzed for defects:

1. **Preprocessing** — CLAHE contrast normalization on both images.
2. **Global similarity** — cosine similarity on EfficientNet-B4 layer-7 features (semantic level).
3. **SSIM map** — structural similarity computed per pixel to find difference regions.
4. **Patch CNN similarity** — layer-5 spatial feature maps are compared patch-by-patch, producing a similarity heatmap.
5. **Texture weighting** — flat/uniform regions are down-weighted to reduce false positives on backgrounds.
6. **Verdict** — weighted defect percentage is compared against sensitivity-dependent thresholds to produce OK / WARN / DEFECT status.

The final similarity score combines 50% global cosine (layer 7) + 50% patch cosine (layer 5).

### 4. Subzone Analysis

If a zone has subzones defined, each subzone is analyzed separately with stricter thresholds and an additional HSV histogram comparison to catch completely different components. The zone verdict = worst status across all subzones.

### 5. OpenCV Fallback

When the neural engine is unavailable, the system falls back to: CLAHE normalization, SSIM, absolute difference, edge analysis, adaptive thresholding, and contour-based defect measurement.

### 6. Reference Blending

The auto-blend module aligns multiple photos of the same object using SIFT (with barcode/QR anchor detection as fallback) and pixel-averages them to produce a clean, noise-reduced reference image.

## Tech Stack

| Layer     | Technology                              |
|-----------|-----------------------------------------|
| Backend   | Python, Flask, Gunicorn                 |
| ML Engine | PyTorch, EfficientNet-B4, OpenCV, SSIM  |
| Database  | MongoDB                                 |
| Storage   | Cloudflare R2 (S3-compatible)           |
| Frontend  | Vanilla JS, HTML/CSS                    |
| Server    | GCP VM, Debian, nginx                   |

## Project Structure

```
app.py                 Main Flask application (~2200 lines)
nn_engine.py           Neural network inference engine
auto_blend.py          Automatic image blending utilities
inspection_config.py   Inspection configuration defaults
r2_storage.py          Cloudflare R2 storage client
r2_config.json         R2 credentials (not in repo)
auth_keys.json         User/API keys (not in repo)
zi_keys.py             Issue, replace and revoke access keys (run on the server)
gunicorn.conf.py       Gunicorn configuration
static/                Frontend assets (JS, CSS)
templates/             HTML templates (index, login, doc, mobile)
deploy/                Deployment scripts
ROADMAP.md             Development roadmap
```

## Deployment

```bash
# Local
./run-local.sh

# Production
./deploy/deploy.sh deploy
```

## Model weights

The neural engine uses fixed EfficientNet-B4 weights (78 MB, not stored in git).
The app never downloads them: it reads `models/efficientnet_b4_rwightman-23ab8bcd.pth`
next to the code, verifies its SHA-256, and otherwise falls back to the copy that
older installs have in the torch download cache. `MODEL_WEIGHTS=/path/to/file`
overrides both.

```bash
./run-fetch-model.sh          # on a machine with internet: download + verify
./run-fetch-model.sh verify   # check the file already in models/
```

If the file is missing or wrong, the app logs the reason at startup and
`/healthz` returns 503 with `"nn_weights": "missing or invalid"`.

## Configuration

Sensitive files excluded from the repository:

- `auth_keys.json` -- user keys, roles, groups, API keys; changed with `zi_keys.py`, see /doc section 12
- `r2_config.json` -- Cloudflare R2 credentials
- `.env` -- environment variables

## License

Proprietary. See [LICENSE](LICENSE) for details.

Copyright (c) 2024-2026 MetaProdTrace. All rights reserved.
