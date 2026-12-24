/* Client-side zero-raw AI preview pipeline (HD images, vector previews & 6-frame video storyboards). */
(function () {
  'use strict';

  const SUPPORTED_MIME_SET = new Set([
    'image/jpeg',
    'image/png',
    'image/webp',
    'image/svg+xml',
    'video/mp4',
    'video/quicktime',
    'video/webm',
  ]);
  const SUPPORTED_EXT_RE = /\.(jpe?g|png|webp|svg|mp4|mov|webm)$/i;
  const VIDEO_EXT_RE = /\.(mp4|mov|webm)$/i;
  const PREVIEW_PASSES = [
    { maxDim: 1600, quality: 0.84 },
    { maxDim: 1280, quality: 0.75 },
    { maxDim: 1024, quality: 0.65 },
    { maxDim: 768, quality: 0.55 },
  ];
  const STORYBOARD_OFFSETS = [0.1, 0.26, 0.42, 0.58, 0.74, 0.9];
  const STORYBOARD_GUTTER = 4;
  const STORYBOARD_PASSES = [
    { maxTileEdge: 800, maxSheetEdge: 1600, quality: 0.82 },
    { maxTileEdge: 640, maxSheetEdge: 1280, quality: 0.72 },
    { maxTileEdge: 480, maxSheetEdge: 960, quality: 0.6 },
  ];
  const SUPPORTED_MEDIA_HINT = 'Supported formats: JPG, PNG, WEBP, SVG, MP4, MOV, or WEBM.';

  let worker = null;
  let seq = 0;
  const pending = new Map();

  function getWorker() {
    if (worker || typeof Worker === 'undefined') return worker;
    try {
      worker = new Worker('/static/js/media-worker.js');
      worker.onmessage = (ev) => {
        const msg = ev.data || {};
        const entry = pending.get(msg.id);
        if (!entry) return;
        pending.delete(msg.id);
        entry.resolve(msg);
      };
      worker.onerror = () => {
        for (const [, entry] of pending) {
          entry.reject(new Error('Browser image compression worker failed.'));
        }
        pending.clear();
        worker = null;
      };
    } catch {
      worker = null;
    }
    return worker;
  }

  function isSupportedMediaFile(file) {
    if (!file) return false;
    const mime = String(file.type || '').toLowerCase();
    if (SUPPORTED_MIME_SET.has(mime)) return true;
    if (!mime || mime === 'application/octet-stream') {
      return SUPPORTED_EXT_RE.test(String(file.name || ''));
    }
    return false;
  }

  function _isSvg(file) {
    const mime = String(file?.type || '').toLowerCase();
    return mime === 'image/svg+xml' || /\.svg$/i.test(String(file?.name || ''));
  }

  function _isVideo(file) {
    const mime = String(file?.type || '').toLowerCase();
    return mime.startsWith('video/') || VIDEO_EXT_RE.test(String(file?.name || ''));
  }

  function _canvasToJpegBlob(canvas, quality) {
    return new Promise((resolve, reject) => {
      canvas.toBlob(
        (blob) => (blob ? resolve(blob) : reject(new Error('Canvas JPEG encoding failed.'))),
        'image/jpeg',
        quality,
      );
    });
  }

  async function _encodeSourceStepDown(source, srcW, srcH, maxBytes, mode) {
    const maxSource = Math.max(srcW, srcH, 1);
    for (const pass of PREVIEW_PASSES) {
      const scale = Math.min(1, pass.maxDim / maxSource);
      const w = Math.max(1, Math.round(srcW * scale));
      const h = Math.max(1, Math.round(srcH * scale));
      const canvas = document.createElement('canvas');
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error('Browser 2D canvas context is unavailable.');
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, w, h);
      ctx.drawImage(source, 0, 0, w, h);
      const blob = await _canvasToJpegBlob(canvas, pass.quality);
      if (blob.size <= maxBytes) {
        return { blob, mime: 'image/jpeg', compressed: true, origSize: null, mode };
      }
    }
    const limitMb = Math.max(1, Math.round(maxBytes / (1024 * 1024)));
    throw new Error(`The temporary preview exceeds the ${limitMb} MB server limit after maximum compression.`);
  }

  function _loadImageFromUrl(url, errMsg) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error(errMsg));
      img.src = url;
    });
  }

  async function _rasterizeSvgPreview(file, maxBytes) {
    const svgText = await file.text();
    if (!/<svg[\s>]/i.test(svgText)) {
      throw new Error('SVG file is malformed or unreadable in the browser.');
    }
    const svgBlob = new Blob([svgText], { type: 'image/svg+xml;charset=utf-8' });
    const url = URL.createObjectURL(svgBlob);
    try {
      const img = await _loadImageFromUrl(
        url,
        'Could not rasterize this SVG locally. Export it as PNG or JPG and retry.',
      );
      const w = Math.max(1, img.naturalWidth || 1024);
      const h = Math.max(1, img.naturalHeight || 1024);
      const out = await _encodeSourceStepDown(img, w, h, maxBytes, 'svg_rasterized');
      return { ...out, origSize: file.size };
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  async function _compressRasterMainCanvas(file, maxBytes) {
    const url = URL.createObjectURL(file);
    try {
      const img = await _loadImageFromUrl(
        url,
        'Browser could not decode this image locally. Re-save as standard JPG or PNG and retry.',
      );
      const w = Math.max(1, img.naturalWidth || img.width);
      const h = Math.max(1, img.naturalHeight || img.height);
      const out = await _encodeSourceStepDown(img, w, h, maxBytes, 'main_canvas');
      return { ...out, origSize: file.size };
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  async function _compressRasterWithWorker(file, maxBytes) {
    const w = getWorker();
    if (!w) return null;
    const buffer = await file.arrayBuffer();
    const id = ++seq;
    const res = await new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      w.postMessage(
        { id, buffer, mime: file.type || 'image/jpeg', maxDim: 1600, maxBytes },
        [buffer],
      );
    });
    if (res.ok) {
      return {
        blob: new Blob([res.buffer], { type: res.mime }),
        mime: res.mime,
        compressed: true,
        origSize: file.size,
        mode: 'worker',
      };
    }
    if (res.reason === 'preview_too_large') {
      throw new Error(res.error || 'The temporary preview exceeds server limit.');
    }
    return null;
  }

  function _seekVideoFrame(video, targetTime) {
    return new Promise((resolve) => {
      let done = false;
      const timer = setTimeout(() => {
        if (done) return;
        done = true;
        resolve();
      }, 2500);
      const onSeeked = () => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        resolve();
      };
      video.addEventListener('seeked', onSeeked, { once: true });
      try {
        video.currentTime = targetTime;
      } catch {
        onSeeked();
      }
    });
  }

  function computeStoryboardLayout(
    videoWidth,
    videoHeight,
    maxTileEdge = 800,
    maxSheetEdge = 1600,
    gutter = STORYBOARD_GUTTER,
  ) {
    const w = Math.max(1, Number(videoWidth) || 1);
    const h = Math.max(1, Number(videoHeight) || 1);
    const cols = w >= h ? 2 : 3;
    const rows = w >= h ? 3 : 2;
    const scale = Math.min(1, maxTileEdge / Math.max(w, h), maxSheetEdge / (cols * w), maxSheetEdge / (rows * h));
    const tileW = Math.max(1, Math.floor(w * scale));
    const tileH = Math.max(1, Math.floor(h * scale));
    const gridW = cols * tileW;
    const gridH = rows * tileH;
    return {
      cols,
      rows,
      tileW,
      tileH,
      gutter,
      gridW,
      gridH,
      sheetW: gridW + (cols - 1) * gutter,
      sheetH: gridH + (rows - 1) * gutter,
    };
  }

  function _drawStoryboardBadge(ctx, x, y, num, tileW, tileH) {
    const label = `#${num}`;
    const fontSize = Math.max(13, Math.min(24, Math.round(Math.min(tileW, tileH) * 0.08)));
    const padX = Math.round(fontSize * 0.45);
    const padY = Math.round(fontSize * 0.25);
    ctx.save();
    ctx.font = `700 ${fontSize}px system-ui, -apple-system, sans-serif`;
    const boxW = Math.ceil(ctx.measureText(label).width) + padX * 2;
    const boxH = fontSize + padY * 2;
    const bx = x + Math.max(6, Math.round(fontSize * 0.35));
    const by = y + Math.max(6, Math.round(fontSize * 0.35));
    ctx.fillStyle = 'rgba(15, 23, 42, 0.84)';
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.45)';
    ctx.lineWidth = 1.5;
    if (typeof ctx.roundRect === 'function') {
      ctx.beginPath();
      ctx.roundRect(bx, by, boxW, boxH, 6);
      ctx.fill();
      ctx.stroke();
    } else {
      ctx.fillRect(bx, by, boxW, boxH);
    }
    ctx.fillStyle = '#ffffff';
    ctx.textBaseline = 'top';
    ctx.fillText(label, bx + padX, by + padY);
    ctx.restore();
  }

  function _loadLocalVideo(video, url) {
    video.src = url;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Timed out reading local video metadata.')), 15000);
      video.onloadedmetadata = () => {
        clearTimeout(timer);
        resolve();
      };
      video.onerror = () => {
        clearTimeout(timer);
        reject(
          new Error(
            'Browser could not decode this video codec locally to build an optimized video. Convert to H.264 MP4 and retry.',
          ),
        );
      };
    });
  }

  async function _captureStoryboardSheet(video, layout) {
    const dur = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : 1;
    const sheet = document.createElement('canvas');
    sheet.width = layout.sheetW;
    sheet.height = layout.sheetH;
    const sctx = sheet.getContext('2d');
    if (!sctx) throw new Error('Browser 2D canvas context is unavailable.');
    sctx.fillStyle = '#0f172a';
    sctx.fillRect(0, 0, sheet.width, sheet.height);

    for (let i = 0; i < STORYBOARD_OFFSETS.length; i++) {
      const target = Math.min(Math.max(0, dur * STORYBOARD_OFFSETS[i]), Math.max(0, dur - 0.05));
      await _seekVideoFrame(video, target);
      const x = (i % layout.cols) * (layout.tileW + layout.gutter);
      const y = Math.floor(i / layout.cols) * (layout.tileH + layout.gutter);
      sctx.drawImage(video, x, y, layout.tileW, layout.tileH);
      _drawStoryboardBadge(sctx, x, y, i + 1, layout.tileW, layout.tileH);
    }
    return sheet;
  }

  async function _encodeStoryboardPasses(sheet, videoWidth, videoHeight, maxBytes, origSize) {
    for (let i = 0; i < STORYBOARD_PASSES.length; i++) {
      const pass = STORYBOARD_PASSES[i];
      let targetCanvas = sheet;
      if (i > 0) {
        const nextLayout = computeStoryboardLayout(videoWidth, videoHeight, pass.maxTileEdge, pass.maxSheetEdge);
        targetCanvas = document.createElement('canvas');
        targetCanvas.width = nextLayout.sheetW;
        targetCanvas.height = nextLayout.sheetH;
        const tctx = targetCanvas.getContext('2d');
        if (!tctx) throw new Error('Browser 2D canvas context is unavailable.');
        tctx.drawImage(sheet, 0, 0, nextLayout.sheetW, nextLayout.sheetH);
      }
      const blob = await _canvasToJpegBlob(targetCanvas, pass.quality);
      if (blob.size <= maxBytes) {
        return { blob, mime: 'image/jpeg', compressed: true, origSize, mode: 'storyboard' };
      }
    }
    const limitMb = Math.max(1, Math.round(maxBytes / (1024 * 1024)));
    throw new Error(`Optimized video exceeds the ${limitMb} MB server limit.`);
  }

  async function _createVideoStoryboardPreview(file, maxBytes) {
    const video = document.createElement('video');
    video.preload = 'auto';
    video.muted = true;
    video.playsInline = true;
    const url = URL.createObjectURL(file);
    try {
      await _loadLocalVideo(video, url);
      if (!video.videoWidth || !video.videoHeight) {
        throw new Error('Video stream has no readable visual frames for local video optimization.');
      }
      const basePass = STORYBOARD_PASSES[0];
      const layout = computeStoryboardLayout(
        video.videoWidth,
        video.videoHeight,
        basePass.maxTileEdge,
        basePass.maxSheetEdge,
      );
      const sheet = await _captureStoryboardSheet(video, layout);
      return await _encodeStoryboardPasses(sheet, video.videoWidth, video.videoHeight, maxBytes, file.size);
    } finally {
      URL.revokeObjectURL(url);
      video.removeAttribute('src');
      if (typeof video.load === 'function') video.load();
    }
  }

  async function prepareMediaForUpload(file, opts = {}) {
    if (!isSupportedMediaFile(file)) {
      throw new Error(`Unsupported file "${file?.name || 'unknown'}". ${SUPPORTED_MEDIA_HINT}`);
    }
    const maxMb = Number(opts.maxMb) > 0 ? Number(opts.maxMb) : 5;
    const maxBytes = maxMb * 1024 * 1024;
    if (_isVideo(file)) {
      return _createVideoStoryboardPreview(file, maxBytes);
    }
    if (_isSvg(file)) {
      return _rasterizeSvgPreview(file, maxBytes);
    }
    const workerOut = await _compressRasterWithWorker(file, maxBytes);
    if (workerOut) return workerOut;
    return _compressRasterMainCanvas(file, maxBytes);
  }

  class WakeLockGuard {
    constructor() {
      this._sentinel = null;
      this._active = false;
      this._onVis = () => {
        if (this._active && typeof document !== 'undefined' && document.visibilityState === 'visible') {
          this.start();
        }
      };
    }

    async start() {
      this._active = true;
      try {
        if (typeof navigator !== 'undefined' && navigator.wakeLock?.request) {
          this._sentinel = await navigator.wakeLock.request('screen');
        }
        if (typeof document !== 'undefined' && document.addEventListener) {
          document.addEventListener('visibilitychange', this._onVis);
        }
      } catch {
        this._sentinel = null;
      }
    }

    async stop() {
      this._active = false;
      try {
        if (typeof document !== 'undefined' && document.removeEventListener) {
          document.removeEventListener('visibilitychange', this._onVis);
        }
        if (this._sentinel && typeof this._sentinel.release === 'function') {
          await this._sentinel.release();
        }
      } catch {
      } finally {
        this._sentinel = null;
      }
    }
  }

  if (typeof window !== 'undefined') {
    window.Metadata = window.Metadata || {};
    window.Metadata.SUPPORTED_MEDIA_HINT = SUPPORTED_MEDIA_HINT;
    window.Metadata.STORYBOARD_OFFSETS = STORYBOARD_OFFSETS;
    window.Metadata.STORYBOARD_PASSES = STORYBOARD_PASSES;
    window.Metadata.computeStoryboardLayout = computeStoryboardLayout;
    window.Metadata.isSupportedMediaFile = isSupportedMediaFile;
    window.Metadata.prepareMediaForUpload = prepareMediaForUpload;
    window.Metadata.WakeLockGuard = WakeLockGuard;
  }
})();
