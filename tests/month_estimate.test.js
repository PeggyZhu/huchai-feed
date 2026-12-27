const assert = require("node:assert/strict");
const {monthEstimate, estimateComparison} = require("../site/app.js");
const project = (through, deals, monthly = [], extra = {}) =>
  monthEstimate({mtd: {through, deals, partial: true, complete: true, ...extra}, monthly});
const dec = project("2026-12-25", 19260, [{key: "2026-11", deals: 26499}]);
assert.equal(dec.deals, 23882);
assert.equal(dec.change, -9.9);
assert.match(estimateComparison(dec), /环比 -9.9%/);
assert.equal(project("2024-02-10", 1000).deals, 2900);
assert.equal(project("2026-01-10", 1000, [{key: "2025-12", deals: 2500}]).change, 24);
for (const row of [{key:"2026-10", deals:100}, {key:"2026-11", deals:0}, {key:"2026-11", deals:100, partial:true}]) {
  assert.equal(project("2026-12-10", 100, [row]).change, null);
}
for (const extra of [{complete:false}, {partial:false}, {deals:null}]) {
  assert.equal(project("2026-12-10", 100, [], extra), null);
}
assert.equal(project("2026-12-31", 100), null);
assert.equal(project("2026-12-10", 100, [{key:"2026-12", deals:200}]), null);
