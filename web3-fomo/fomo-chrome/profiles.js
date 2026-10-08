import {beijing,formatMoney,formatPercent,holdingCount,num,ratio} from './core.js';
import {createAvatar} from './avatars.js';

const element=(tag,text,className)=>{
  const node=document.createElement(tag);if(text!=null)node.textContent=text;if(className)node.className=className;return node;
};
const money=value=>num(value)==null?'--':formatMoney(value);

// Each label and value share one grid cell; never position them in separate rows.
export function createProfileRow({handle,account={},signalCount=0,onRemove=()=>{},onImageFailure=()=>{}}){
  const row=element('div',null,'profile'),line=element('div',null,'profile-line');
  const identity=element('div',null,'profile-identity'),name=element('b',handle,'profile-name');
  name.title=`${account.displayName||handle} · ${account.error||(account.lastSync?'最近同步 '+beijing(account.lastSync):'等待开始监控')}`;
  identity.append(createAvatar(account.imageUrl,handle,onImageFailure),name);
  const totalIssue=account.totalError||account.valuationIssues?.join('；');
  const cash=account.cashStatus==='available'?num(account.cashUsd):null,cashRatio=ratio(cash,account.total);
  const cashNote=account.cashError||account.cashSource||'等待现有持仓响应返回USDC现金余额；不额外请求';
  const scroll=element('div',null,'profile-stats-scroll');scroll.dataset.scrollKey='profile:'+handle;
  scroll.tabIndex=0;scroll.setAttribute('aria-label',`${handle}账户统计，窄屏可横向滚动`);
  const stats=element('dl',null,'profile-stats');
  const fields=[
    ['cash','可用',money(cash),cashNote],
    ['total','总资产',money(account.total),totalIssue||account.equitySource||'账户总资产（FOMO网页口径）'],
    ['cash-ratio','可用占比',cashRatio==null?'--':formatPercent(cashRatio),'可用现金 ÷ 同次持仓响应的账户总资产 × 100%；总资产未知或为0时不计算'],
    ['holdings','持仓',String(holdingCount(account.positions)??'--'),'非零且计入净值的持仓数，不受低价值展示筛选影响'],
    ['signals','新信号',String(signalCount),'该用户本地保留的买入/卖出新信号数']
  ];
  for(const [key,label,value,note] of fields){
    const item=element('div',null,'profile-stat');item.dataset.stat=key;
    const title=element('dt',label),number=element('dd',value);title.title=note;number.title=value+' · '+note;
    if((key==='total'&&totalIssue)||(key==='cash'&&['invalid','error'].includes(account.cashStatus)))item.classList.add('stat-error');
    item.append(title,number);stats.append(item);
  }
  scroll.append(stats);
  const remove=element('button','×','remove-profile');remove.type='button';remove.title='移除 '+handle;
  remove.setAttribute('aria-label','移除 '+handle);remove.onclick=()=>onRemove(handle);
  line.append(identity,scroll,remove);row.append(line);
  const issue=account.error||totalIssue||(['invalid','error'].includes(account.cashStatus)?account.cashError:'');
  if(issue)row.append(element('small',issue,'error'));
  return row;
}
