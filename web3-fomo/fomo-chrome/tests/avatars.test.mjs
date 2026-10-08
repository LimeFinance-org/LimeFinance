import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createAvatar} from '../avatars.js';

function setup(t){
  const element=tag=>({tag,children:[],attrs:{},classList:{add(){},remove(){}},setAttribute(k,v){this.attrs[k]=v;},append(...children){this.children.push(...children);},remove(){this.removed=true;}});
  globalThis.document={createElement:element};t.after(()=>delete globalThis.document);
}
test('user and token avatars are plain images, not CORS requests requiring CDN opt-in',t=>{
  setup(t);
  for(const label of ['unipcs','PONS']){
    const a=createAvatar('https://images.example/'+label+'.png',label),img=a.children.find(n=>n.tag==='img');
    assert.equal(img.src,'https://images.example/'+label+'.png');assert.equal(img.crossOrigin,undefined);assert.equal(img.attrs.crossorigin,undefined);assert.equal(img.referrerPolicy,'no-referrer');
  }
});
test('failed small image falls back to large image and remembers the working URL',t=>{
  setup(t);const urls=['https://images.example/fallback-small.png','https://images.example/fallback-large.png'],failures=[];
  const a=createAvatar(urls,'TOKEN',e=>failures.push(e)),img=a.children.find(n=>n.tag==='img');
  assert.equal(img.src,urls[0]);img.onerror();assert.equal(img.src,urls[1]);img.onload();assert.equal(failures.length,0);
  const again=createAvatar(urls,'TOKEN');assert.equal(again.children.find(n=>n.tag==='img').src,urls[1]);
});
test('all-image failure logs host only and backs off without endlessly retrying on render',t=>{
  setup(t);const failures=[],url='https://images.example/fails.png?private=do-not-log';
  const a=createAvatar(url,'Bad',e=>failures.push(e)),img=a.children.find(n=>n.tag==='img');img.onerror();
  assert.equal(img.removed,true);assert.deepEqual(failures,[{label:'Bad',host:'images.example'}]);
  const again=createAvatar(url,'Bad',e=>failures.push(e));assert.equal(again.children.find(n=>n.tag==='img').src,undefined);assert.equal(failures.length,1);
});
