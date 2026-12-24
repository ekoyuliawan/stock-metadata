# Zero-raw Temporary Previews in local Transit, no object storage

Contributors' Assets never leave the browser: the browser renders a small Temporary Preview (raster, at most 10 MB; a Video Storyboard for videos), and the server keeps it only in Transit, a local tmpfs volume shared by the web app, worker, and scheduler. A preview is Purged when its Item completes and Expires after 30 minutes otherwise. We dropped S3 / Cloudflare R2 because object storage did not save server bandwidth: the worker still has to download every preview to forward it to the AI Provider.

## Considered Options

- **Upload originals**: rejected; originals are large and privacy-sensitive.
- **S3 / Cloudflare R2 object storage**: rejected; no bandwidth saving, plus an extra external dependency.

## Consequences

- Retry and Regenerate only work while the preview is still in Transit; a completed media Item's preview is already Purged, so it cannot be regenerated without uploading again.
- Transit is bounded by the tmpfs size and lives on one host, so the web app, worker, and scheduler cannot be split across machines without revisiting this decision.
