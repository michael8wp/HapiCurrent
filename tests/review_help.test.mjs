import test from "node:test";
import assert from "node:assert/strict";
import { topics, byId } from "../frontend/js/pages/help/topics.js";

test("bundled Help has unique, linkable IDs and resolves every related article", () => {
    assert.equal(byId.size, topics.length);
    for (const topic of topics) {
        assert.match(topic.id, /^[a-z][a-z0-9-]*$/);
        assert.ok(topic.title.trim() && topic.brief.trim() && topic.body.trim());
        assert.notEqual(topic.related, topic.id);
        assert.ok(byId.has(topic.related), topic.related);
    }
    for (const id of ["preview", "shortfall", "authority", "identity", "digest", "stale", "unallocated"]) {
        assert.ok(byId.has(id), id);
    }
});
