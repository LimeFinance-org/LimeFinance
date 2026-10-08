import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

test('closed PnL display matches screenshot precision without changing raw values', () => {
  const html=fs.readFileSync(new URL('../static/index.html',import.meta.url),'utf8');
  const functions=html.slice(html.indexOf('function fmtNum('),html.indexOf('function fmtPrice('));
  const context=vm.createContext({});
  vm.runInContext(functions,context);
  assert.equal(context.fmtClosedPnl(-118.76438048000003),'-118.77');
  assert.equal(context.fmtClosedPnl(0.62319128),'0.62');
  assert.equal(context.fmtClosedPnl(-1.00000000000001),'-1.00');
  assert.equal(context.fmtClosedPnl(null),'—');
});
