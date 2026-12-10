/**
 * Collapse behaviour for the datacenter / cluster groups.
 *
 * The script under test is the one actually served: it is extracted from
 * `src/Views/_vm_grouping.php`, not copied, so this cannot drift from what the
 * browser runs. It is executed against a hand-built DOM model that mirrors the
 * table the view renders — a fake, because no DOM library is installed here.
 * That means it exercises the traversal and state logic, which is where the
 * bugs would be (nested collapse is easy to get wrong); it does not prove
 * anything about real browser rendering or events.
 *
 * Run with:  node frontend/tests/collapse.test.js
 */

'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const PARTIAL = path.join(__dirname, '..', 'src', 'Views', '_vm_grouping.php');

function extractScript() {
  const source = fs.readFileSync(PARTIAL, 'utf8');
  const match = source.match(/<script>([\s\S]*?)<\/script>/);
  if (!match) {
    throw new Error('no <script> block found in the grouping partial');
  }
  return match[1];
}

// -- a minimal DOM -----------------------------------------------------------

class FakeClassList {
  constructor(row) {
    this.row = row;
  }
  contains(name) {
    return this.row._classes.includes(name);
  }
}

class FakeRow {
  constructor(classes, key) {
    this._classes = classes.split(' ');
    this.classList = new FakeClassList(this);
    this.hidden = false;
    this.button = key ? new FakeButton(key) : null;
  }
  querySelector(selector) {
    return selector === '.group-toggle' ? this.button : null;
  }
}

class FakeButton {
  constructor(key) {
    this.attrs = { 'data-group-key': key, 'aria-expanded': 'true' };
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }
}

class FakeTbody {
  constructor(rows) {
    this.rows = rows;
  }
}

class FakeTable {
  constructor(bodies) {
    this.tBodies = bodies;
    this.listeners = [];
  }
  addEventListener(type, handler) {
    if (type === 'click') this.listeners.push(handler);
  }
  contains() {
    return true;
  }
  click(button) {
    this.listeners.forEach((handler) => handler({ target: { closest: () => button } }));
  }
}

function fakeStorage(seed) {
  const data = new Map(Object.entries(seed || {}));
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => data.set(key, String(value)),
    raw: data,
  };
}

/** The structure the view renders for DC-A (two clusters) and DC-B (one). */
function buildTable() {
  const rows = {
    a: new FakeRow('', null),
    aC1: new FakeRow('group-cluster', 'cl|DC-A|C1'),
    a1: new FakeRow('', null),
    aC2: new FakeRow('group-cluster', 'cl|DC-A|C2'),
    a2: new FakeRow('', null),
    b: new FakeRow('', null),
    bC1: new FakeRow('group-cluster', 'cl|DC-B|C1'),
    b1: new FakeRow('', null),
  };
  rows.a._classes = ['group-dc'];
  rows.a.button = new FakeButton('dc|DC-A');
  rows.b._classes = ['group-dc'];
  rows.b.button = new FakeButton('dc|DC-B');

  const table = new FakeTable([
    new FakeTbody([rows.a, rows.aC1, rows.a1, rows.aC2, rows.a2]),
    new FakeTbody([rows.b, rows.bC1, rows.b1]),
  ]);
  return { table, rows };
}

const STORAGE_KEY = 'vmbackup.groups.v1';

function run(seed) {
  const { table, rows } = buildTable();
  const storage = fakeStorage(seed);
  const context = {
    document: { querySelector: () => table },
    window: { localStorage: storage },
    JSON,
  };
  vm.runInNewContext(extractScript(), context);
  return { table, rows, storage };
}

// -- assertions --------------------------------------------------------------

let passed = 0;
const failures = [];

function check(label, condition, detail) {
  if (condition) {
    passed += 1;
    return;
  }
  failures.push(label + (detail ? ' — ' + detail : ''));
}

function visibility(rows) {
  return Object.fromEntries(Object.entries(rows).map(([k, row]) => [k, row.hidden]));
}

// 1. Nothing is collapsed on a fresh browser.
{
  const { rows } = run({});
  check('a fresh browser shows every row',
    Object.values(visibility(rows)).every((hidden) => hidden === false),
    JSON.stringify(visibility(rows)));
  check('toggles start expanded',
    rows.a.button.getAttribute('aria-expanded') === 'true');
}

// 2. Collapsing a datacenter hides its cluster headers as well as its VMs.
{
  const { table, rows } = run({});
  table.click(rows.a.button);

  check('a collapsed datacenter hides its own VMs', rows.a1.hidden && rows.a2.hidden);
  check('a collapsed datacenter also hides its cluster headers',
    rows.aC1.hidden && rows.aC2.hidden);
  check('the datacenter header itself stays visible', rows.a.hidden === false);
  check('the other datacenter is untouched', rows.b1.hidden === false);
  check('the toggle reports the collapsed state',
    rows.a.button.getAttribute('aria-expanded') === 'false');
}

// 3. Expanding it again.
{
  const { table, rows } = run({});
  table.click(rows.a.button);
  table.click(rows.a.button);

  check('expanding a datacenter restores every row',
    Object.values(visibility(rows)).every((hidden) => hidden === false));
}

// 4. A collapsed cluster hides only its own VMs.
{
  const { table, rows } = run({});
  table.click(rows.aC1.button);

  check('a collapsed cluster hides its VMs', rows.a1.hidden === true);
  check('a collapsed cluster leaves the sibling cluster alone', rows.a2.hidden === false);
  check('a collapsed cluster stays visible itself', rows.aC1.hidden === false);
  check('a collapsed cluster leaves the datacenter header alone', rows.a.hidden === false);
}

// 5. The nesting case, which is the easy one to get wrong: collapsing the
//    datacenter must not forget which clusters were collapsed inside it.
{
  const { table, rows } = run({});
  table.click(rows.aC1.button);   // collapse cluster C1
  table.click(rows.a.button);     // collapse the whole datacenter
  table.click(rows.a.button);     // expand it again

  check('expanding a datacenter restores the cluster that was collapsed',
    rows.a1.hidden === true);
  check('expanding a datacenter restores the cluster that was expanded',
    rows.a2.hidden === false);
  check('cluster headers are visible again', rows.aC1.hidden === false);
}

// 6. The same cluster name in two datacenters must collapse independently.
{
  const { table, rows } = run({});
  table.click(rows.aC1.button);   // DC-A / C1

  check('collapsing DC-A/C1 does not collapse DC-B/C1', rows.b1.hidden === false);
}

// 7. State is written, so it survives a reload.
{
  const { table, rows, storage } = run({});
  table.click(rows.aC1.button);

  const saved = JSON.parse(storage.getItem(STORAGE_KEY));
  check('the collapsed group is recorded', saved['cl|DC-A|C1'] === true,
    JSON.stringify(saved));

  // Untoggling clears the key rather than storing false, so the default
  // ("expanded") is the absence of a record and cannot drift out of step.
  table.click(rows.aC1.button);
  const after = JSON.parse(storage.getItem(STORAGE_KEY));
  check('expanding removes the record rather than storing false',
    after['cl|DC-A|C1'] === undefined, JSON.stringify(after));
}

// 8. A returning visit applies the saved state during parsing, before paint.
{
  const saved = JSON.stringify({ 'dc|DC-A': true, 'cl|DC-B|C1': true });
  const { rows } = run({ [STORAGE_KEY]: saved });

  check('a saved datacenter collapse survives a reload', rows.a1.hidden && rows.aC1.hidden);
  check('a saved cluster collapse survives a reload', rows.b1.hidden === true);
  check('an unrecorded group still starts expanded', rows.b.hidden === false);
}

// 9. Storage that cannot be used must not break the page.
{
  const { rows } = run({ [STORAGE_KEY]: '{not json' });
  check('corrupt stored state renders expanded instead of throwing',
    Object.values(visibility(rows)).every((hidden) => hidden === false));
}

// 10. The contract between the view and this script. Keys are opaque strings,
//     so the only things that must agree are the attribute and class names; a
//     rename on either side would otherwise fail silently in the browser.
{
  const view = fs.readFileSync(
    path.join(__dirname, '..', 'src', 'Views', '_vm_table.php'), 'utf8');
  const script = extractScript();

  // The dashboard groups by agent, one level, so it emits no cluster rows; the
  // script still handles a second level for any table that has one.
  ['data-group-key', 'group-toggle', 'group-dc'].forEach((token) => {
    check(`the view emits ${token}`, view.includes(token), 'not found in the view');
  });
  ['data-group-key', 'group-toggle', 'group-dc', 'group-cluster'].forEach((token) => {
    check(`the script reads ${token}`, script.includes(token), 'not found in the script');
  });
  check('the table is marked with data-grouping',
    view.includes('data-grouping') && script.includes('data-grouping'));
}

// -- report ------------------------------------------------------------------

if (failures.length) {
  console.error('FAILURES:');
  failures.forEach((failure) => console.error('  - ' + failure));
}
console.log(`${passed} passed, ${failures.length} failed`);
process.exit(failures.length === 0 ? 0 : 1);
