import {imageCandidates} from './core.js';

const failed=new Map(),preferred=new Map();
function remember(cache,key,value){cache.delete(key);cache.set(key,value);if(cache.size>500)cache.delete(cache.keys().next().value);}

export function createAvatar(values,label,onFailure=()=>{}){
  const wrap=document.createElement('span'),fallback=document.createElement('span');
  wrap.className='avatar';wrap.setAttribute('aria-hidden','true');
  fallback.className='avatar-fallback';fallback.textContent=Array.from(label||'?')[0].toUpperCase();wrap.append(fallback);
  const sources=imageCandidates(values),key=sources.join('\n'),best=preferred.get(key);
  if(!sources.length){wrap.title=label+'：接口暂未提供头像';return wrap;}
  const urls=best?[best,...sources.filter(url=>url!==best)]:sources;
  const img=document.createElement('img');
  img.alt='';img.width=23;img.height=23;img.loading='lazy';img.decoding='async';img.referrerPolicy='no-referrer';
  // Display-only images do NOT require CORS permission or pixel/canvas access.
  // Do not add crossorigin: public profile/token CDNs may not send ACAO headers.
  let index=0,current='',attempted=false;
  function next(){
    while(index<urls.length){const url=urls[index++];if((failed.get(url)||0)>Date.now())continue;current=url;attempted=true;img.src=url;return;}
    img.remove();wrap.classList.remove('has-image');wrap.title=label+'：图片加载失败，稍后重试';
    if(attempted)onFailure({label:String(label).slice(0,128),host:new URL(current).hostname});
  }
  img.onload=()=>{failed.delete(current);remember(preferred,key,current);wrap.classList.add('has-image');wrap.title=label;};
  img.onerror=()=>{remember(failed,current,Date.now()+60000);next();};
  wrap.append(img);next();return wrap;
}
