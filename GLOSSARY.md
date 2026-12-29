# AIdoforyou Stock Metadata

Generates submission-ready stock metadata (Adobe Stock first) for contributors' works from browser-made previews, using platform-operated or contributor-owned AI providers, and exports it as CSV.

## Language

### Contributors & Roles

**Contributor**:
A person who submits **Batches** of **Items** to generate **Metadata**.
_Avoid_: user, member, customer

**Admin**:
An operator who manages the **Platform Catalog**, **Base Prompt**, **Prompt Modules**, **Plans**, and **Credit** adjustments.
_Avoid_: superuser, staff

### Assets & Transit

**Asset**:
A **Contributor**'s original stock work (photo, illustration, vector, or video file). It never leaves the **Contributor**'s browser.
_Avoid_: source file, master file, upload

**Temporary Preview**:
A small raster preview that the browser derives from an **Asset** and that the server holds briefly in **Transit** for AI inspection. It backs at most one **Item**.
_Avoid_: Inspection Proxy, proxy, ephemeral asset, optimized asset, upload, transit file, bare "preview"

**Video Storyboard**:
The **Temporary Preview** of a video **Asset**: one image of six numbered, chronological frames from the clip.
_Avoid_: collage, contact sheet, thumbnail grid

**Transit**:
The short-lived storage on the server's own host, shared by the web app, worker, and scheduler, where **Temporary Previews** wait to be inspected.
_Avoid_: bucket, object storage, upload folder

**Purge**:
Immediate removal of a **Temporary Preview** from **Transit** once its **Item** completes or the **Contributor** deletes it.
_Avoid_: cleanup, GC

**Expiry**:
Removal of a **Temporary Preview** whose 30-minute lifetime ran out without a **Purge**, such as one kept after its **Item** failed or was canceled so it could be retried.
_Avoid_: GC, cleanup, TTL deletion

### Batches & Items

**Batch**:
One **Contributor** submission of one or more **Items**, run with a single chosen **Model** and optional **Contributor Context**.
_Avoid_: job, generation batch, run

**Item**:
One unit of **Metadata** generation inside a **Batch**, for exactly one **Asset** or one **Text Concept**.
_Avoid_: asset, file, task

**Text Concept**:
An **Item** whose input is a written description instead of an **Asset**.
_Avoid_: text mode, prompt

**Contributor Context**:
Optional free-text guidance supplied by a **Contributor** for a **Batch** to steer its commercial angle or subject focus.
_Avoid_: user context, additional context, prompt

**Context Preset**:
A saved **Contributor Context** template that a **Contributor** can reuse across **Batches**.
_Avoid_: prompt preset, template

**Partial Failure**:
The final state of a **Batch** with at least one completed and at least one failed **Item**.

**Canceled Batch**:
A **Batch** the **Contributor** stopped before all its **Items** ran, with no failed **Item**; it may still hold completed **Items**.

**Interrupted Item**:
An **Item** marked failed by **Recovery** or worker teardown because its processing stopped or stalled; its **Reservation** is refunded.
_Avoid_: stuck item, zombie item

**Recovery**:
The sweep that finds **Items** stranded mid-processing, or still waiting in a **Batch** that stopped running, and turns them into **Interrupted Items**.
_Avoid_: watchdog, cleanup

**Retry**:
Re-running only the failed **Items** of a finished **Batch**, optionally on a different **Model**.

**Regenerate**:
Re-running every **Item** of a finished **Batch** whose input is still available (in practice, **Text Concepts**), at most three times per **Batch**.
_Avoid_: rerun, redo

### Metadata & Pipeline

**Metadata**:
The generated output for an **Item**: title, keywords, category, and **Content Type**.

**Content Type**:
The Adobe Stock classification of an **Asset**'s form supported by the app: Photos, Illustrations, Vectors, or Videos.
_Avoid_: media type, asset type

**Single-Phase Cognitive Pipeline**:
The generation approach in which one **Model** call per **Item** produces the **Pre-Generation Audit** and the **Metadata** together.
_Avoid_: two-phase, analyze-then-write

**Pre-Generation Audit**:
The structured plan a **Model** writes before the **Metadata** in the same response: visual evidence, IP neutralization, commercial concept, applied **Prompt Modules**, and title and keyword strategy.

**Base Prompt**:
The **Admin**-maintained universal rules that every generation follows. The real text is confidential and lives outside the repository.
_Avoid_: system prompt

**Prompt Module**:
An **Admin**-maintained conditional rule block that the **Model** applies only when its trigger matches the **Item**.
_Avoid_: plugin, rule set

**Export Format**:
A stock agency's CSV layout (Adobe Stock, Shutterstock, Freepik) into which completed **Metadata** is exported.

### Providers & Models

**Provider**:
An AI endpoint plus its API keys, speaking one **Protocol**.
_Avoid_: vendor

**Protocol**:
The API dialect a **Provider** speaks: Gemini native, OpenAI-compatible, or Anthropic native.

**AI Gateway**:
A **Provider** that routes requests to many upstream models, such as 9Router, OpenRouter, or LiteLLM.
_Avoid_: aggregator, router

**Model**:
A registered upstream model on a **Provider**, assigned a **Tier** and capability flags.

**Tier**:
The price-and-capability class of a **Model**: Lite Tier, Flash Tier, or Pro Tier.
_Avoid_: bare "Pro", level

**Platform Catalog**:
The **Providers** and **Models** operated by the **Admin**; generating with them costs **Credits**.
_Avoid_: system providers, default providers

**BYOK Connection**:
A **Provider** owned by a **Contributor**, with their own API keys; generating with it costs no **Credits**.
_Avoid_: user provider, custom provider, own key

**Connection Test**:
A check that a **Provider** and an API key are reachable, discoverable, and able to answer a test message.
_Avoid_: probe, ping, health check

**Peak RPM**:
The maximum generation requests per minute the app sends through one **Provider**'s keys. It paces generation only, not **Connection Tests** or image capability checks. An **Item** waits for a free slot, and that wait is not part of its time limit.
_Avoid_: rate limit

**Key Rotation**:
Switching between API keys within one **Provider** when a key fails or is cooling down.

**Auto-Fallback**:
Automatically moving an **Item** to another **Model** of the same **Tier** within the same catalog (the **Platform Catalog**, or the same **Contributor**'s **BYOK Connections**), possibly on another **Provider**.
_Avoid_: failover

**Fallback Offer**:
After every **Auto-Fallback** candidate fails, the list of other accessible **Models**—across any **Tier**, lower, same, or higher—within the same catalog that the **Contributor** can pick for a **Retry**.

**Fallback Chain**:
The recorded trail of every **Model** attempt made for an **Item**.

### Credits & Plans

**Credit**:
The platform's unit of payment for generating with the **Platform Catalog**; the price per **Item** depends on the **Model**'s **Tier** and never expires.

**Reservation**:
Setting aside an **Item**'s **Credits** when its **Batch** is submitted.
_Avoid_: charge, deduct, debit

**Refund**:
Returning an **Item**'s **Reservation**, exactly once, when the **Item** fails, is canceled, or becomes an **Interrupted Item**. Completed **Items** are never refunded.

**Credit Ledger**:
The append-only history of every **Credit** change for a **Contributor**.

**Plan**:
A **Contributor**'s subscription level, which governs **Plan Allowance** and **Platform Catalog** access.

**Plan Allowance**:
The recurring **Credits** a paid **Plan** grants per billing period.
_Avoid_: monthly credits

**Trial**:
The initial **Plan** given at registration, pairing a **Trial Grant** with a **Trial Window** and excluding the **Pro Tier** on the **Platform Catalog**.

**Trial Window**:
The 14-day period during which a **Contributor** on **Trial** may use the **Platform Catalog**; once it ends, remaining **Credits** stay in their balance until they move to a paid **Plan**.

**Trial Grant**:
The initial 20 **Credits** given to a new **Contributor** on **Trial** who registers with Google. An Admin can give them to email registrations too.

**BYOK Free**:
The free **Plan** limited strictly to **BYOK Connections**, with no **Platform Catalog** access even if the **Contributor** holds unused **Credits**.

**Pro Plan**:
The paid **Plan** named "Pro". Unrelated to the **Pro Tier**.

### Runtime

**Local Mode**:
The single-process way of running the app, where web requests and **Batch** processing share one process.
_Avoid_: dev mode, standalone mode

**Production Mode**:
The way of running the app where **Batches** are processed by a separate worker and scheduler, and progress streams to the browser live.
