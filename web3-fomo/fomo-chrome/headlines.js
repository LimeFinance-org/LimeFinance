import {beijing,formatMoney} from './core.js';
import {createAvatar} from './avatars.js';

const element=(tag,text,className)=>{
  const node=document.createElement(tag);if(text!=null)node.textContent=text;if(className)node.className=className;return node;
};

// Keep the trader identifiable by avatar/accessible name, without a visible handle.
export function createHeadline({symbol,rawSymbol,profile,profileImage,tokenImages,value,key,action,createdAt},onImageFailure=()=>{}){
  const row=element('div',null,'headline'),scroll=element('div',null,'headline-scroll');
  const owner=createAvatar(profileImage,profile,onImageFailure);
  owner.classList.add('owner-avatar');owner.setAttribute('aria-hidden','false');owner.setAttribute('role','img');owner.setAttribute('aria-label',`用户：${profile}`);
  const token=createAvatar(tokenImages,symbol,onImageFailure);token.classList.add('token-avatar');
  const direction=action==='BUY'?'买入':action==='SELL'?'卖出':action?'换币':'';
  const time=createdAt!=null?beijing(createdAt):'';
  const description=[profile,direction,symbol,time].filter(Boolean).join(' · ');
  scroll.tabIndex=0;scroll.dataset.scrollKey=key;scroll.title=description;scroll.setAttribute('aria-label',description);
  if(direction)scroll.append(element('b',direction,'headline-action '+(action==='BUY'?'buy':action==='SELL'?'sell':'neutral')));
  const name=element('b',symbol,'headline-name');
  if(rawSymbol&&rawSymbol!==symbol)name.title=`官网交易名称：${symbol}；链上名称：${rawSymbol}`;
  scroll.append(token,name);
  if(time)scroll.append(element('span',time,'headline-meta'));
  row.append(owner,scroll,element('b',value==null?'--':formatMoney(value),'headline-value'));
  return row;
}
