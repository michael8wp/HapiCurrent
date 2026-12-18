// Bundled with the app. Stable IDs link the same explanation to every entry point.
export const topics = [
    {id: "shortfall", title: "Inventory shortfall", related: "authority",
        brief: "The book cannot cover all managed positions or their linked sale holds.",
        body: "Compare Short now with Peak shortage. Open journal history to see when coverage broke. A candidate position is a lead, not proof of ownership. If you do nothing, the discrepancy stays unresolved. This review does not stop orders or repair the ledger."},
    {id: "authority", title: "Management authority", related: "unallocated",
        brief: "A replacement purchase can restore a balance without restoring the original position’s claim.",
        body: "For example, a sale consumes a managed asset. Later you buy the same amount for another purpose. The balance is back, but that does not tell the bot which units it can manage. Compare journal entries before and after the gap. This screen cannot assign ownership."},
    {id: "unallocated", title: "Unallocated inventory", related: "shortfall",
        brief: "Ledger free can include assets already claimed by a managed position.",
        body: "Unallocated subtracts managed claims not already covered by linked holds. A negative amount signals missing coverage. Check overcommitted holds separately. Do not add the columns or treat a positive number as permission to sell."},
    {id: "preview", title: "Unsigned investigation preview", related: "identity",
        brief: "Your reason goes to the local paper service for a preview. It does not submit a decision.",
        body: "The preview describes the selected book, not just one bot. It cannot move funds, change ownership or override a rule. Editing the reason clears the preview. Closing the workspace or hiding this tab discards the note. No decision is saved."},
    {id: "identity", title: "Reviewer fingerprint", related: "digest",
        brief: "This is a simulated reviewer label supplied automatically by the app. You cannot edit it.",
        body: "A real fingerprint identifies a key, not consent. Here no personal key is used and no signature is created. The simulated label is not proof of identity and cannot authorize an action."},
    {id: "digest", title: "Statement digest and signature", related: "preview",
        brief: "A SHA-256 digest identifies the contents of a statement. It is not a signature.",
        body: "Changing the reason or preparation time changes the statement and normally its digest. A signature would provide evidence that the corresponding private key signed those contents. Neither a digest nor a fingerprint establishes permission."},
    {id: "stale", title: "Stale or incomplete evidence", related: "shortfall",
        brief: "The book may have changed, or some records could not be verified.",
        body: "Refresh and check the account, book and journal sequence again. A restart invalidates earlier snapshots. If evidence is still incomplete, do not interpret missing figures as zero. Opening Help never renews a snapshot."},
];

export const byId = new Map(topics.map(topic => [topic.id, topic]));
