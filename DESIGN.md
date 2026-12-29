# Design: K2 "Galeri Malam"

The approved look of every page (27 December 2026). Read it before you change a template, a stylesheet or a page controller.

| Look at | For |
| --- | --- |
| `docs/design/k2/screens/` | How it must look. Open the images of your page first |
| `docs/design/k2/source/` | Exact CSS values and markup of those images. Its `README.md` explains the notation |
| `.claude/skills/ahli-ui-ux/SKILL.md` | Eko's taste. It wins over general design advice |

The idea: a compact work tool in a photo gallery at night. One large area has strong colour (the wall behind the photo, or the light behind a page title). Everything else is calm and neutral, and one yellow button per screen says what to do next. It must never look like a game: no 3D icons, no glowing or oversized buttons, no extra-bold type.

## Tokens

Defined once in `app/static/css/ui.css`. Pages use the variables, never raw colours.

| Token | Dark (`html.dark`) | Light | Use |
| --- | --- | --- | --- |
| `--bg` | `#141119` | `#efecf3` | Page |
| `--pan` | `#1c1824` | `#ffffff` | Header, cards, panels, dock |
| `--el` | `#282233` | `#f1edf6` | Secondary buttons, chips, selected rows |
| `--hov` | `#332c41` | `#e5dfee` | Hover |
| `--ln` | `rgba(255,255,255,.1)` | `rgba(36,18,60,.13)` | Hairlines |
| `--bd` | `#81778f` | `#867c96` | Borders of inputs |
| `--tx` / `--mu` | `#f4f1f8` / `#b5adc3` | `#1c1526` / `#5f566e` | Text, secondary text |
| `--ac` / `--ona` | `#ffc83d` / `#1e1500` | same | Primary button and its text |
| `--fo` | `#ffc83d` | `#5b34c9` | Focus ring, selected outline |
| `--vi --co --gr --bl --am --pk` | `#b9a0ff #ff9580 #56dc9d #72b8ff #ffc83d #ff92ca` | `#6a3fe0 #cf3f22 #0b7f4b #1767c4 #a86400 #c22a7f` | Coloured icons and status |
| `--on` / `--red` | `#26b877` / `#ff9a93` | `#12905a` / `#b3261e` | Switch on, destructive text |

Icon tiles have the same colour in both themes: violet `#7a4df0`, blue `#2380e8`, green `#14935a`, pink `#d8408f`, orange `#e2532f`, amber `#f0a800` with icon `#2a1b00`.

Wall and title light (`--room`): API Connections and the default `#7a34e6`, History `#2380e8`, Admin `#d63a7c`. Studio takes the colour from the photo. The light of History and Admin is dimmed a little so that the sentence under the title keeps 4.5:1.

- **Type:** Instrument Sans only, self-hosted, weights 500 and 600. Body 14.5/1.45 (15 on phones), small text 13, never below 12. Page title 28, card title 20 or 21, photo title in Studio 21. Numbers use `tabular-nums` and thousands separators (`Metadata.formatNumber`, or the `number` filter in templates). System monospace only for JSON, prompts and rules.
- **Radius:** buttons and inputs 9, cards 14, dialogs and dock 16, chips and tiles 7.
- **Height:** button 36, small button 32, primary in a page title 40, input 42, list row 52 to 62, header 56. Below 900 px every target is at least 44 px and inputs use 16 px type.
- **Breakpoints:** 1180, 1100, 900 (phone layout), 380.

## Icons

Phosphor (`@phosphor-icons/core` 2.1.1, MIT), `fill` style, `bold` for thin shapes such as arrows, plus, x, check, copy and download. 15 to 20 px, inline SVG, `aria-hidden`, always beside a visible label. An icon may stand alone only for close, previous, next, theme and "more", with an `aria-label`.

- Pages and sections: icon in a 24 px tile. Studio `images-square` violet, History `clock-counter-clockwise` blue, API Connections `plugs-connected` green, Admin `shield-star` pink. Title `text-t` orange, Keywords `tag` pink, Category `squares-four` blue, API keys `key` green, Models `cube` violet.
- Tiers: Lite `paper-plane-tilt` blue, Flash `lightning` amber, Pro `sketch-logo` pink, own key `key` green.
- Status always has icon, colour and word: ready `check-circle` green, waiting `circle-dashed` muted, needs action `warning-circle` amber, failed `x-circle` red, resting `moon` violet.
- AI services use their real logo (`@lobehub/icons-static-svg` 1.107.0, MIT) on a white 28 to 44 px tile. A service without a logo gets its initial.

## Components

- **Header:** brand, main menu with tiles, credits (links to `/history`), theme, avatar menu. Below 900 px the main menu becomes a bottom bar with icon and label.
- **Page title:** `h1` and one short sentence over the gallery light, the primary button on the right. Content below is at most 1180 px wide.
- **Buttons:** one yellow primary per screen. Others use `--el` or no background. Destructive actions are quiet red text and always ask first.
- **Continue with Google:** Google's own button (white, `#747775` border, four-colour G), the same in dark and light, as high as the submit button, above the sign-in and register forms with "or use your email" under it.
- **Dialogs:** native `<dialog>`, radius 16, at most 520 px wide, title 20, close button top right, actions at the bottom: back or cancel on the left, primary on the right.
- **Menus:** open from their button towards free space, 12 px radius, rows 38 px (54 with a description), close on Escape, outside click and choice, and return focus.
- **Tables:** a list with hairlines and a sticky header. Below 900 px each row becomes a two-line item. A page never scrolls sideways.
- **Empty states:** icon, one line that says what will be here, and one button that starts it.
- **Errors:** next to what caused them, in words that say what to do.

## Placement

1. A control sits next to the thing it changes. No crowded toolbar above the content.
2. Data about a photo sits with the photo: file name and size under it (`name.jpg (18.2 MB)`), position on the right (`1 of 12`).
3. Never put two unrelated numbers side by side.
4. Each metadata block has a header row (tile, name, count, Copy) and its value on the next line. Order: Title, Keywords, Category.
5. Rare settings are behind "Advanced settings" or a "more" menu, not on the first view.

## Words

English, short and plain. Use the words of `GLOSSARY.md`, but explain before you name: "Use your own AI account" rather than "BYOK pool". No HTTP codes, slugs or ids on the first view; they may be in details.

## Motion

Only as an answer to an action or to mark something as finished: 120 to 200 ms, `cubic-bezier(.23,1,.32,1)`, transform and opacity only. The spotlight that comes on when a photo is done lasts 700 ms. Respect `prefers-reduced-motion`.

## Definition of done for a page

How to check each point, and what the PR must report: `docs/agents/ui-ticket.md`.

1. Compared with its image in `docs/design/k2/screens/` at 1366×860 and 390×844, in dark and light.
2. Checked with the worst-case demo data (`break-ui`): long names, zero items, 50 items, large numbers. Nothing overflows or is cut without an ellipsis.
3. Every function of the old page still works, by keyboard too, with a visible focus ring. Text contrast is at least 4.5:1.
4. No new inline `style`, raw colour or remote asset.
5. Reviewed against the K2 image and the `impeccable` rubric (Tinjauan tampilan), with no P0 or P1 left.
