# ChartAudit backend

Flask service that reconciles three things for a manuscript:

1. what the **figure** actually draws (read from PDF geometry and rendered pixels),
2. what the **source table** (CSV / XLSX) says, recomputed under the same
   aggregation and unit,
3. what the **body text** claims about the figure.

Every result keeps its provenance: PDF page + normalised bbox (and the text line
number for sentences), plus the Excel sheet and A1 range.

## Run

    python -m backend.app

Defaults to `http://127.0.0.1:8765` and serves `frontend/dist` with SPA
fallback. The backend never copies frontend files. The admin token is **not**
printed; read it from the environment or from `.runtime/admin-token`.

### Environment

| variable | meaning | default |
| --- | --- | --- |
| `CHARTAUDIT_DATA_DIR` | data root (sqlite, uploads, key files) | `<repo>/.runtime` |
| `CHARTAUDIT_FRONTEND_DIST` | built frontend directory | `<repo>/frontend/dist` |
| `CHARTAUDIT_ADMIN_TOKEN` | token for write endpoints | generated in `.runtime/admin-token` |
| `CHARTAUDIT_AI_KEY` | preconfigured ecloud API key | unset |
| `CHARTAUDIT_HOST` / `CHARTAUDIT_PORT` | bind address | `127.0.0.1` / `8765` |
| `CHARTAUDIT_DEMO_PDF` / `CHARTAUDIT_DEMO_SOURCE` | override the demo pair | `论文/…` |

## API

| method | path | notes |
| --- | --- | --- |
| GET | `/api/health` | |
| GET | `/api/providers` | `{providers:[{id,name,base_url,model,has_key}], default_id}` |
| POST | `/api/providers` | `X-Admin-Token`, JSON `{name,base_url,model,api_key}` |
| DELETE | `/api/providers/<id>` | `X-Admin-Token` |
| POST | `/api/audits` | multipart `pdf`, optional `source`, `provider_id`, `mode`, `mapping` |
| POST | `/api/demo` | queue the bundled open-access paper (503 when absent) |
| GET | `/api/audits/<id>` | `{id,status,error,pdf_name,source_name,findings,events}` |
| GET | `/api/audits/<id>/pdf` | original PDF |
| GET | `/api/audits/<id>/source` | `{sheets:[{name,rows}]}`, `sheets: []` when none |
| POST | `/api/audits/<id>/resolve` | JSON `{finding_id,action:'ai'|'human',choice?}` |

Status: `queued | running | awaiting_review | completed | failed`.

## How a figure is read

No model is used to obtain numbers.

* **Vector bar charts.** Ticks come from the PDF text layer, the value axis is
  fitted by least squares over *all* readable ticks, and each bar is read twice:
  once from the drawing rectangle and once by scanning the rendered bitmap
  upward from the baseline. A disagreement above the axis-span tolerance marks
  the item `review`.
* **Composite figures.** Thin vertical strokes carrying major/minor tick marks
  are detected as axes and grouped into panels (A/B/C/D). When a figure has two
  or more panels its numbers are **not** guessed: one `composite` finding reports
  the panels and asks for a mapping.
* **Raster figures.** A figure with no vector geometry is reported as
  `review`/`structure` with "no numeric check performed" — it is never turned
  into invented series or readings.

## Sub-chart mapping (ROI + source columns)

A mapping says *where* to look and *what to compare*. The value is still
measured from the graphics; the mapping never supplies a reading.

```json
{
  "id": "elife-103497-fig2b-t60",
  "pdf_sha256": "63ad…b81f",
  "figure_number": "2",
  "page": 6,
  "roi": [0.2794, 0.2753, 0.4248, 0.4444],
  "axis_tick_values": [100, 50, 0],
  "bar_index": 1,
  "group": "cmk-1(syb1633)",
  "group_label": "cmk-1(gf) (T60)",
  "sheet": "Figure 2a",
  "column": "P",
  "rows": [4, 109],
  "unit": "%"
}
```

* `roi` — normalised page rectangle (0..1, origin top-left) around one sub-chart.
* `axis_tick_values` — the printed values of the major ticks, **top to bottom**;
  the tick *rows* are located in the drawing, so this only calibrates them.
* `bar_index` — which bar inside the ROI (left to right, 0-based).
* `sheet`, `column`, `rows` — the Excel range that defines the expected mean.

Mappings are merged from: built-ins (`backend/profiles.py`), then
`$CHARTAUDIT_DATA_DIR/profiles.json`, then the `mapping` form field. Matching is
by `pdf_sha256` + `figure_number` (+ `page`), so a different PDF version simply
does not match and the figure stays a plain composite.

## Security

* Provider keys are encrypted with Fernet; the key lives in
  `.runtime/master.key`, never in the database, and is never returned or logged.
* Outbound AI calls are restricted to public https targets, reject redirects and
  always set connect/read timeouts.
* No real model call happens unless a key is configured.
