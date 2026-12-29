# A change to how a page looks

Follow this beside the steps of `docs/agents/delivery-workflow.md` whenever a change touches `app/templates/`, `app/static/css/` or `app/static/img/`, or changes what a page shows. The look itself is decided: `DESIGN.md` and the images in `docs/design/k2/screens/`. A new look, a kind of page without an image, or an audit goes through `.claude/skills/rancang-tampilan/SKILL.md` first.

1. **Before the first test**, open the K2 images of the page. When the issue asks for something no image has a place for, show Eko a picture of where you would put it.
2. **Before `code-review`**, take screenshots with `scripts/check.py shots <paths> --measure` and compare them with the K2 images part by part: header, title, controls, content, status, spacing. `shots` shows a page as it opens; open dialogs, menus and running states in a browser yourself. **Done when every difference is fixed or listed in the PR with its reason, and every `measured` line is fixed or explained.**
3. **Worst case, with the `break-ui` skill.** Use `scripts/check.py shots <paths> --worst --measure` in place of the skill's toggle: the data is in `scripts/demo_data.py`, and a value the page shows that is not strained there is added there. Look at the images, because the script only sees what sticks out on the right. Fix each real break in the same branch.
4. **Tinjauan tampilan, with `impeccable`.** Read `reference/operate.md` and `reference/critique-rubric.md` in `.claude/skills/impeccable/`, then look at every screenshot and answer:
   - What differs from the K2 image, and what does it cost the user?
   - What slows down or misleads a contributor who is making titles, keywords and categories for a pile of photos?

   Rate each finding P0 (blocks the work), P1 (serious) or P2 (hinders, there is a way round), with its image and place. Propose fixes inside `DESIGN.md`. Fix P0 and P1 on the branch; fix P2 or give the reason in the PR. One round. You answer it yourself, without a subagent; when the change needs the one reviewer of `delivery-workflow.md` step 4 anyway, add these questions to its prompt.

**Done when the PR body has a section `## Uji tampilan` with a line for `break-ui` and a line for `Tinjauan tampilan`**, each saying what was found and what became of it, or "tidak ada temuan". A change too small for one of them (a corrected word, one icon) says so on that line with the reason. The CI job "Uji tampilan" fails without both lines; editing the PR body runs it again.

The design skills copied from others help, and lose wherever they differ from `ahli-ui-ux`, `DESIGN.md` or this file: `impeccable` must not create `PRODUCT.md` or rewrite `DESIGN.md`, and `frontend-design` chooses no new typeface or palette here.
