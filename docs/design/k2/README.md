# K2 reference

`screens/` holds images of the approved mockups, `source/` the CSS and markup behind them. Both are a reference for values and structure, not code to paste: the app uses Jinja and Alpine, readable class names with the `ui-` prefix, and the real data. When an image and `DESIGN.md` differ, `DESIGN.md` wins.

## Notation in `source/`

| Written | Means |
| --- | --- |
| `%%INC file%%` | Contents of that file |
| `[[p:key 18]]`, `[[p:plus 16 bold]]` | Phosphor icon, size in px, style (`fill` unless given) |
| `@@wall-on` | `app/static/img/wall-on.webp`, and so on |
| `{{value}}`, `<sc-if>`, `<sc-for>` | A value, a condition, a loop |
| Part before `=====` | CSS of the page, on top of `base.css` |

Short class names: `b` button, `pr` primary, `gh` ghost, `sm` small, `ib` icon button, `tl` icon tile, `tv tb1 tg tk tc ta` tile colours, `lg` logo tile, `el` ellipsis, `n` tabular numbers, `mu` secondary text, `sw` switch, `fld` field, `lt` light theme.

In `studio.html`: `stage` the wall, `wl` its light, `fg0` photo with caption, `film` thumbnails, `dock` the floating menu, `qm` the quality menu, `ins` the metadata panel, `lst` the list view, `vp`/`vl` photo or list view. Later rules override earlier ones; the last value counts.

## Images

- `app/static/img/wall-off.webp`, `wall-on.webp`: transparent shadows drawn over the `--room` colour, without and with the spotlight. Made for this project.
- `app/static/img/gallery-violet.webp`: gallery room for the sign-in pages. Made for this project; the photos on its walls are CC0. The `signin` images still show an earlier version with other photos; use this file.
- Sample photos in `screens/` must not be used in the app. Dahlia by Tj Holowaychuk, jellyfish by RaDu GaLaN, maple by Deacon MacMillan, tower by sarcasmrules2011, Mount Fuji by amaral, dunes by Matthias Siewert, aurora by mizuno, succulent by Simon Schlegl (CC BY-SA 3.0). Kingfisher by sudhir reddy, beach chair by Siddharth Arya (CC BY-SA 4.0). Espresso and green tea are CC0. Mountain ridge by Simon Berger (Unsplash).
