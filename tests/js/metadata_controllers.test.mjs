import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const WORKSPACE_JS_PATH = path.resolve(process.cwd(), 'app/static/js/workspace.js');

function loadWorkspaceMetadata() {
  const source = fs.readFileSync(WORKSPACE_JS_PATH, 'utf8');
  const windowObj = {};
  const sandbox = {
    window: windowObj,
    document: {
      documentElement: { classList: { add() {} } },
      cookie: '',
    },
    setTimeout,
    clearTimeout,
  };
  vm.runInNewContext(source, sandbox, { filename: WORKSPACE_JS_PATH });
  return windowObj.Metadata;
}

test('formatMetadataBundle uses Content Type label and UI_LABELS content_type group', () => {
  const Metadata = loadWorkspaceMetadata();
  Metadata.setLabels({
    content_type: {
      photos: 'Photos',
      illustrations: 'Illustrations',
      vectors: 'Vectors',
      videos: 'Videos',
    },
    input_mode: {
      media: 'Media',
      text: 'Text Concept',
    },
  });

  const bundle = Metadata.formatMetadataBundle({
    title: 'Flat vector business icon set on clean white background',
    keywords: 'vector, icon, business, minimalist',
    category: 'Graphic Resources',
    category_id: 8,
    content_type: 'Vectors',
  });

  assert.equal(
    bundle,
    [
      'Title: Flat vector business icon set on clean white background',
      'Keywords: vector, icon, business, minimalist',
      'Category: Graphic Resources (#8)',
      'Content Type: Vectors',
    ].join('\n'),
  );
  assert.doesNotMatch(bundle, /Media Type:/);
});

test('formatMetadataBundle formats all four canonical Content Types and falls back when labels unset', () => {
  const Metadata = loadWorkspaceMetadata();
  for (const contentType of ['Photos', 'Illustrations', 'Vectors', 'Videos']) {
    const out = Metadata.formatMetadataBundle({
      title: 'Sample title',
      keywords: 'sample, keyword',
      category: 'Business',
      category_id: 3,
      content_type: contentType,
    });
    assert.match(out, new RegExp(`Content Type: ${contentType}$`));
  }
});
