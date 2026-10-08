import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createHeadline} from '../headlines.js';

function setup(t){
  globalThis.document={createElement(tag){
    const node={tag,children:[],attrs:{},dataset:{},className:'',setAttribute(k,v){this.attrs[k]=v;},append(...items){this.children.push(...items);},remove(){}};
    node.classList={add(...names){node.className=[...new Set([...node.className.split(' '),...names])].filter(Boolean).join(' ');},remove(){}};return node;
  }};
  t.after(()=>delete globalThis.document);
}
const sample={symbol:'PONS',profile:'unipcs',profileImage:'https://images.example/user.png',tokenImages:['https://images.example/token.png'],value:1000,key:'position:unipcs:4663:address'};
const hasClass=(node,name)=>node.className.split(' ').includes(name);
const text=node=>(node.textContent||'')+node.children.map(text).join('');

test('holding headline starts with a small trader avatar then token avatar/name, not a handle',t=>{
  setup(t);const row=createHeadline(sample),[owner,scroll,value]=row.children;
  assert.ok(hasClass(owner,'owner-avatar'));assert.ok(hasClass(scroll.children[0],'token-avatar'));
  assert.equal(scroll.children[1].textContent,'PONS');assert.equal(scroll.children.length,2);
  assert.ok(!text(row).includes('unipcs'));assert.equal(owner.attrs['aria-label'],'用户：unipcs');assert.equal(owner.attrs['aria-hidden'],'false');
  assert.equal(owner.children[1].src,sample.profileImage);assert.equal(scroll.children[0].children[1].src,sample.tokenImages[0]);
  assert.equal(scroll.dataset.scrollKey,sample.key);assert.ok(value.textContent.includes('1,000'));
});

test('buy/sell/swap signals place the action before the token image and retain Beijing time without its prefix',t=>{
  setup(t);
  for(const [action,label,color] of [['BUY','买入','buy'],['SELL','卖出','sell'],['SWAP','换币','neutral']]){
    const row=createHeadline({...sample,action,createdAt:'2026-09-06T00:41:28Z'}),scroll=row.children[1];
    assert.equal(scroll.children[0].textContent,label);assert.ok(hasClass(scroll.children[0],color));
    assert.ok(hasClass(scroll.children[1],'token-avatar'));assert.equal(scroll.children[2].textContent,'PONS');
    assert.match(scroll.children[3].textContent,/08:41:28/);assert.ok(!text(row).includes('北京时间'));assert.ok(!text(row).includes('unipcs'));
    assert.ok(scroll.attrs['aria-label'].includes('unipcs'));
  }
});

test('missing avatars keep identifiable initial placeholders without dropping the signal',t=>{
  setup(t);const row=createHeadline({...sample,profileImage:'',tokenImages:[],action:'BUY',createdAt:'2026-09-06T00:41:28Z'});
  const [owner,scroll]=row.children;
  assert.equal(owner.children[0].textContent,'U');assert.ok(owner.title.includes('unipcs'));assert.equal(scroll.children[1].children[0].textContent,'P');assert.equal(scroll.children[2].textContent,'PONS');
});

test('headline labels are plain text and never interpreted as HTML',t=>{
  setup(t);const symbol='<img src=x onerror=alert(1)>',row=createHeadline({...sample,symbol});
  assert.equal(row.children[1].children[1].textContent,symbol);assert.equal(row.children[1].children[1].innerHTML,undefined);
});
