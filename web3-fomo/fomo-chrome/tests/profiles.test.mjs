import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createProfileRow} from '../profiles.js';

function setup(t){
  globalThis.document={createElement(tag){
    const node={tag,children:[],attrs:{},dataset:{},className:'',setAttribute(k,v){this.attrs[k]=v;},append(...items){this.children.push(...items);},remove(){}};
    node.classList={add(...names){node.className=[...new Set([...node.className.split(' '),...names])].filter(Boolean).join(' ');},remove(){}};return node;
  }};
  t.after(()=>delete globalThis.document);
}
const fields=row=>row.children[0].children[1].children[0].children;
const values=row=>fields(row).map(n=>[n.children[0].textContent,n.children[1].textContent]);

test('five stats bind each label and value in the same cell, in requested order',t=>{
  setup(t);const row=createProfileRow({handle:'unipcs',account:{cashStatus:'available',cashUsd:1000,total:10000,positions:[{quantity:1,include:true},{quantity:0}]},signalCount:7});
  assert.deepEqual(values(row),[['可用','$1,000'],['总资产','$10,000'],['可用占比','10.00%'],['持仓','1'],['新信号','7']]);
  for(const item of fields(row)){assert.equal(item.children[0].tag,'dt');assert.equal(item.children[1].tag,'dd');assert.equal(item.children.length,2);}
  assert.equal(row.children[0].children[1].dataset.scrollKey,'profile:unipcs');
});

test('cash absent or request failed shows placeholders while total/count columns keep their labels',t=>{
  setup(t);
  for(const cashStatus of [undefined,'missing','invalid','error']){
    const row=createProfileRow({handle:'u',account:{cashUsd:1000,cashStatus,total:2000,positions:[]}});
    assert.deepEqual(values(row),[['可用','--'],['总资产','$2,000'],['可用占比','--'],['持仓','0'],['新信号','0']]);
  }
});

test('zero cash is shown, zero or missing equity makes available percentage unknown',t=>{
  setup(t);
  for(const total of [0,null]){
    const row=createProfileRow({handle:'u',account:{cashStatus:'available',cashUsd:0,total}});
    assert.equal(values(row)[0][1],'$0');assert.equal(values(row)[2][1],'--');
  }
});

test('large equity stays intact and tiny cash percentage uses the nonzero threshold label',t=>{
  setup(t);const row=createProfileRow({handle:'u',account:{cashStatus:'available',cashUsd:369.354,total:27194335.35}});
  assert.deepEqual(values(row).slice(0,3),[['可用','$369.35'],['总资产','$27,194,335.35'],['可用占比','<0.01%']]);
});

test('names and errors remain plain text; remove targets the correct handle',t=>{
  setup(t);let removed;
  const row=createProfileRow({handle:'<img onerror=bad>',account:{totalError:'<script>bad</script>'},onRemove:h=>removed=h});
  assert.equal(row.children[0].children[0].children[1].textContent,'<img onerror=bad>');
  assert.equal(row.children[1].textContent,'<script>bad</script>');
  row.children[0].children[2].onclick();assert.equal(removed,'<img onerror=bad>');
});
