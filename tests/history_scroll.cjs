const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const code = fs.readFileSync(process.argv[2], 'utf8');
const source = code.slice(code.indexOf('// Append complete calendar weeks;'));
(async () => {
  let observer, resolveFetch, calls = 0, appended = 0, fail = false;
  const link = {href:'http://localhost/history?person=alice&before=2026-09-14', removed:false,
    addEventListener(name, callback) {this[name] = callback;},
    setAttribute() {}, removeAttribute() {}, remove() {this.removed = true;}};
  const container = {querySelector() {return link.removed ? null : link;}, append() {appended++;}};
  const status = {textContent:''};
  class IntersectionObserver {
    constructor(callback) {this.callback = callback; observer = this;}
    observe() {} disconnect() {}
  }
  const context = {URL, window:{IntersectionObserver}, IntersectionObserver,
    document:{getElementById(id) {return id === 'history-weeks' ? container : status;},
      createElement() {return {content:{}, innerHTML:''};}},
    fetch: async url => {
      calls++;
      assert.equal(url.searchParams.get('partial'), '1');
      assert.equal(url.searchParams.get('person'), 'alice');
      await new Promise(resolve => {resolveFetch = resolve;});
      return {ok:!fail, text:async () => '<section>older weeks</section>'};
    }};
  vm.runInNewContext(source, context);
  observer.callback([{isIntersecting:true}]);
  observer.callback([{isIntersecting:true}]);
  assert.equal(calls, 1, 'Concurrent intersections must not duplicate a request');
  fail = true;
  resolveFetch();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(status.textContent, /retry/);
  assert.equal(link.removed, false);
  fail = false;
  link.click({preventDefault() {}});
  assert.equal(calls, 2);
  resolveFetch();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(appended, 1);
  assert.equal(link.removed, true);
  assert.equal(status.textContent, '');
  console.log('History scroll checks passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
