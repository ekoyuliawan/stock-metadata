# Credits are reserved per Item up front and refunded by compare-and-swap

When a Batch is submitted, each Item's Credits are reserved at its Model's Tier price (BYOK Connections cost 0). A failed, canceled, or interrupted Item is refunded exactly once through an atomic compare-and-swap on the Item; completed Items keep the charge. Reserving up front stops a contributor from queuing more background work than their balance covers, and the compare-and-swap keeps Refunds idempotent when the worker, Recovery, and cancellation race on the same Item.

## Consequences

- Auto-Fallback stays within the same Tier, so a Reservation never needs repricing mid-run; choosing a Fallback Offer of another Tier happens through Retry, which refunds and re-reserves at the new price.
