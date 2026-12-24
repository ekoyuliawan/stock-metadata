'use strict';

const PREVIEW_PASSES = [
  { maxDim: 1600, quality: 0.84 },
  { maxDim: 1280, quality: 0.75 },
  { maxDim: 1024, quality: 0.65 },
  { maxDim: 768, quality: 0.55 },
];

self.onmessage = async (ev) => {
  const { id, buffer, mime, maxDim = 1600, maxBytes = 5 * 1024 * 1024 } = ev.data || {};
  let bmp = null;
  try {
    if (typeof OffscreenCanvas === 'undefined' || typeof createImageBitmap === 'undefined') {
      self.postMessage({ id, ok: false, reason: 'worker_unsupported', error: 'OffscreenCanvas unavailable' });
      return;
    }
    const blob = new Blob([buffer], { type: mime });
    bmp = await createImageBitmap(blob);
    const maxSource = Math.max(bmp.width, bmp.height, 1);

    for (const pass of PREVIEW_PASSES) {
      const capDim = Math.min(maxDim, pass.maxDim);
      const scale = Math.min(1, capDim / maxSource);
      const w = Math.max(1, Math.round(bmp.width * scale));
      const h = Math.max(1, Math.round(bmp.height * scale));
      const canvas = new OffscreenCanvas(w, h);
      const ctx = canvas.getContext('2d');
      if (!ctx) {
        self.postMessage({ id, ok: false, reason: 'worker_error', error: '2D context unavailable' });
        return;
      }
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, w, h);
      ctx.drawImage(bmp, 0, 0, w, h);
      const outBlob = await canvas.convertToBlob({ type: 'image/jpeg', quality: pass.quality });
      if (outBlob.size <= maxBytes) {
        const outBuf = await outBlob.arrayBuffer();
        self.postMessage(
          {
            id,
            ok: true,
            buffer: outBuf,
            mime: 'image/jpeg',
            size: outBlob.size,
            origSize: buffer.byteLength,
            width: w,
            height: h,
          },
          [outBuf],
        );
        return;
      }
    }

    const limitMb = Math.max(1, Math.round(maxBytes / (1024 * 1024)));
    self.postMessage({
      id,
      ok: false,
      reason: 'preview_too_large',
      error: `The temporary preview still exceeds the ${limitMb} MB server limit after compression.`,
    });
  } catch (err) {
    self.postMessage({
      id,
      ok: false,
      reason: 'worker_error',
      error: err instanceof Error ? err.message : String(err),
    });
  } finally {
    if (bmp && typeof bmp.close === 'function') bmp.close();
  }
};
