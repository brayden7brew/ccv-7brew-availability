const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('full date stops submission immediately and clears when dates or hours change', () => {
  const handlers = {};
  const first = {value: '2027-02-10'};
  const last = {value: ''};
  const full_day = {checked: true};
  const multiple_days = {checked: false};
  const from = {value: ''};
  const to = {value: '', setCustomValidity() {}};
  const submit = {}, warning = {};
  const form = {
    elements: {first, last, full_day, multiple_days, from, to},
    dataset: {fullDates: JSON.stringify([{day:'2027-02-10', start:'05:00', end:'22:00', message:'Full. Holiday.'}])},
    querySelector: key => key === 'button' ? submit : key === '[data-blackout-warning]' ? warning : {},
    addEventListener: (name, fn) => {handlers[name]=fn;}
  };
  const document = {
    querySelector: key => key === '[data-time-off-form]' ? form : null,
    querySelectorAll: () => [], addEventListener() {}
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../app/static/time-off.js'),'utf8'),
    {document, window: {addEventListener() {}}});
  assert.equal(submit.disabled, true);
  assert.equal(warning.textContent,'Full. Holiday.');
  let prevented = false;
  handlers.submit({preventDefault(){prevented=true;}});
  assert.equal(prevented,true);
  full_day.checked=false;
  from.value='22:00'; to.value='23:00'; handlers.input();
  assert.equal(submit.disabled,false);
  from.value='21:00'; handlers.change();
  assert.equal(submit.disabled,true);
  first.value='2027-02-09'; last.value='2027-02-11'; multiple_days.checked=true;
  handlers.change({target:multiple_days});
  assert.equal(submit.disabled,true);
  last.value='2027-02-09'; handlers.change();
  assert.equal(submit.disabled,false);
  assert.equal(warning.hidden,true);
});
