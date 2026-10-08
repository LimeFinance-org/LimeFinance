// Local visual fixture only. Does not contact FOMO or receive real credentials.
import http from 'node:http';
import fs from 'node:fs';
import {swapSignal,reconcileSignal} from '../core.js';
import {memeBuy,ethSale,legacyMemeSignal} from './fixtures/unipcs-swaps.mjs';
import {gmgnDefaults,GMGN_CHAINS,units,parseWallets} from '../gmgn-core.js';
const root=new URL('../',import.meta.url);
const now=Date.now();
const state={settings:{profiles:['unipcs'],interval:3,minimum:1000,lowValue:true,telegram:{enabled:false,token:'',chatId:'-1004446627093',topicId:'1369'}},running:true,busy:false,auth:{available:true,capturedAt:now,expiresAt:now+3600000},events:[],logs:[{time:now,level:'INFO',operation:'预览',message:'视觉测试数据，不是真实监控结果'}],logCount:1,accounts:{unipcs:{total:100000,displayName:'Unipcs',lastSync:now,positions:[{symbol:'PONS',address:'0x0123456789abcdef0123456789abcdef01234567',network:'4663',chain:'链 4663',quantity:100000,price:.62,value:62000},{symbol:'USDC',address:'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',network:'1399811149',chain:'SOL',quantity:38000,price:1,value:38000}],recent:[]}}};
state.backoffUntil=0;state.backoffReason='';
state.gmgn={rules:structuredClone(gmgnDefaults),hasApiKey:false,keyReady:false,armed:false,busy:false,refreshing:false,wallets:[],orders:[],lastRefresh:0,error:''};
const previewWallet='0x1111111111111111111111111111111111111111';
for(const [index,c] of GMGN_CHAINS.slice(0,4).entries()){
  const cash=[150,405,205,260][index],price=c.key==='sol'?'100':'1000';
  state.gmgn.wallets.push({chain:c.key,address:c.key==='sol'?c.native:previewWallet,updatedAt:now,error:'',assets:[{address:c.native,symbol:c.symbol,price,decimals:c.decimals,raw:units(String(cash/Number(price)),c.decimals).toString(),usd:String(cash)}]});
  state.gmgn.rules.wallets[c.key]=c.key==='sol'?c.native:previewWallet;
}
state.gmgn.lastRefresh=now;
// Optional incomplete-wallet fixture; never a claim about the user's actual chains.
if(process.argv.includes('--unknown-chain')){
  state.gmgn.wallets.push(...parseWallets({wallets:[{chain:'newchain',address:previewWallet}]}));
  state.gmgn.error='未接入链：newchain。已读取 4/5 个钱包；全链资金不完整，真实跟单已暂停。详见钱包明细/运行日志';
}
state.gmgn.orders=[{id:'mock',symbol:'示例币',profile:'示例用户',network:'1399811149',chain:'sol',usd:'100',status:'skipped',createdAt:now,reason:'仅为界面演示：目标链不足，待跨链调资；未发送订单'}];
state.accounts.unipcs.updatedAt=now;
state.accounts.unipcs.positions[0].chain='Robinhood';
state.accounts.unipcs.positions[1].quantity=25700;state.accounts.unipcs.positions[1].value=25700;
state.accounts.unipcs.positions.push({symbol:'微价测试币',address:'0x1111111111111111111111111111111111111111',network:'56',chain:'BSC',quantity:100000000,price:0.000123,value:12300});
state.accounts.unipcs.recent=[{id:'preview1',profile:'unipcs',action:'BUY',symbol:'MEME',network:'4663',chain:'Robinhood',address:'0x1111111111111111111111111111111111111111',quantity:1000000,value:123,ratio:0.123,price:0.000123,priceAt:now,priceSource:'头寸行情',createdAt:now},{id:'preview2',profile:'unipcs',action:'SELL',symbol:'无行情测试币',network:'1399811149',chain:'SOL',address:'PreviewAddressCaseSensitive',quantity:1000000,value:0.0000123,ratio:0.0000000123,price:null,executionPrice:1.23e-11,createdAt:now}];
state.events=[{...state.accounts.unipcs.recent[0],telegram:'未启用（预览）'}];
state.settings.profiles.push('LongPreviewUsername');
state.accounts.LongPreviewUsername={total:25000000,positions:[],recent:[],lastSync:now};
Object.assign(state.accounts.unipcs,{cashStatus:'available',cashUsd:369.354,total:27194335.35,cashSource:'视觉测试：复用balances中的USDC现金余额'});
state.accounts.LongPreviewUsername.cashStatus='missing';
// Public token image already observed in API data; only a visual sample, not a claim about this mock position.
state.accounts.unipcs.positions[0].imageUrl='https://token-media.defined.fi/4663_0x39dbed3a2bd333467115de45665cc57f813c4571_large_4d07826ce769.png';
state.accounts.unipcs.imageUrl='https://prod-fomo-profile-pics.s3.amazonaws.com/685a72bf4e0ab7095593e7618caa5c8e.jpg?k=2491U1yg3kjOfMEJb0F4EipwA';
state.accounts.unipcs.positions[0].imageUrls=['https://token-media.defined.fi/4663_0x39dbed3a2bd333467115de45665cc57f813c4571_small_bd2a5c52259a.png',state.accounts.unipcs.positions[0].imageUrl];
Object.assign(state.accounts.unipcs.positions[1],{symbol:'USELESS',address:'Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk',imageUrls:['https://token-media.defined.fi/1399811149_Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk_small_6557ea8f1aea.png','https://token-media.defined.fi/1399811149_Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk_large_58f7beba4ac6.png']});
Object.assign(state.accounts.unipcs.positions[2],{symbol:'MarsCoin',address:'0xfe189e97832da1573e4e4ff034f4ffc3a15c7777',imageUrls:['https://token-media.defined.fi/56_0xfe189e97832da1573e4e4ff034f4ffc3a15c7777_small_93267a079dfe.png','https://token-media.defined.fi/56_0xfe189e97832da1573e4e4ff034f4ffc3a15c7777_large_35df6bcc1128.png']});
for(const signal of [state.accounts.unipcs.recent[0],state.events[0]]){
  const sample=state.accounts.unipcs.positions[2];Object.assign(signal,{symbol:sample.symbol,address:sample.address,network:sample.network,chain:sample.chain,imageUrls:sample.imageUrls});
}
Object.assign(state.accounts.unipcs.recent[1],{symbol:'USELESS',imageUrls:state.accounts.unipcs.positions[1].imageUrls});
state.accounts.unipcs.recent.push({id:'preview-pair',profile:'unipcs',action:'SWAP',symbol:'PONS → MarsCoin',metadataPending:false,inSymbol:'PONS',outSymbol:'MarsCoin',inAddress:state.accounts.unipcs.positions[0].address,outAddress:state.accounts.unipcs.positions[2].address,inNetwork:'4663',outNetwork:'56',inQuantity:10,outQuantity:20,imageUrls:state.accounts.unipcs.positions[0].imageUrls,imageUrl:state.accounts.unipcs.positions[0].imageUrl,createdAt:now});
const signalAccount={total:100000,updatedAt:now,positions:[{network:'4663',address:memeBuy.outTokenAddress,symbol:'MEME',price:0.05},{network:'4663',address:ethSale.inTokenAddress,symbol:'WETH',price:2500}]};
const repaired=legacyMemeSignal();reconcileSignal(repaired,memeBuy,signalAccount);
state.events.push(repaired,{...swapSignal(ethSale,'unipcs',signalAccount),telegram:'未启用（预览）'});
// Intentionally seed hidden legacy/transfer rows to test the panel's own gate too.
state.events.push({...state.accounts.unipcs.recent[2],telegram:'未启用（预览）'},{...state.accounts.unipcs.recent[0],id:'preview-transfer',action:'TRANSFER_IN',symbol:'不应显示的转入'});
function mockRuntime(initial){
  const state=initial,key='fomo-panel-preview-0.1.3',saved=JSON.parse(sessionStorage.getItem(key)||'null');
  if(saved)state.settings=saved;
  const emit=fn=>fn({type:'state',state:structuredClone(state)});
  globalThis.chrome={runtime:{connect(){
    let listener=()=>{};
    return {postMessage(m){
      if(m.type==='tick')return;
      if(m.type==='gmgn-rules')Object.assign(state.gmgn,{rules:m.value});
      if(m.type==='gmgn-refresh')state.gmgn.lastRefresh=Date.now();
      if(m.type==='gmgn-auth'){listener({type:'error',message:'这是本地模拟预览，请勿输入真实 API Key；不保存认证、不连接 GMGN'});return;}
      if(m.type==='gmgn-arm'){listener({type:'error',message:'本地预览不能启用真实交易'});return;}
      if(m.type==='start')state.running=true;
      else if(m.type==='stop')state.running=false;
      else if(m.type==='clear-events')state.events=[];
      else if(m.type==='filter')Object.assign(state.settings,{lowValue:!!m.value.lowValue,minimum:Number(m.value.minimum)});
      else if(m.type==='settings')Object.assign(state.settings,{interval:Number(m.value.interval),telegram:m.value.telegram});
      else if(m.type==='add'&&!state.settings.profiles.includes(m.value))state.settings.profiles.push(m.value);
      else if(m.type==='remove')state.settings.profiles=state.settings.profiles.filter(h=>h!==m.value);
      state.logs.unshift({time:Date.now(),level:'INFO',operation:'预览操作',message:m.type==='open-token'?`查看 ${m.value.site}（模拟，不打开真实网页）`:m.type});
      state.logCount=state.logs.length;
      sessionStorage.setItem(key,JSON.stringify(state.settings));
      if(['filter','settings','gmgn-rules'].includes(m.type))listener({type:'saved',operation:m.type,requestId:m.requestId});
      emit(listener);
    },onMessage:{addListener(fn){listener=fn;setTimeout(()=>emit(fn),20);}},onDisconnect:{addListener(){}}};
  }}};
}
const mock=`(${mockRuntime.toString()})(${JSON.stringify(state)});`;
http.createServer((req,res)=>{
  const path=new URL(req.url,'http://localhost').pathname.slice(1)||'panel.html';
  if(!['panel.html','panel.js','panel.css','theme.css','core.js','avatars.js','headlines.js','profiles.js','gmgn-panel.js','gmgn-panel.css','gmgn-core.js','preview-mock.js','assets/lime-logo.png','assets/trade-success.mp3',...GMGN_CHAINS.map(c=>'assets/chains/'+c.key+'.svg')].includes(path)){res.writeHead(404);res.end();return;}
  if(path.endsWith('.svg')||path.endsWith('.mp3')){res.setHeader('Content-Type',path.endsWith('.svg')?'image/svg+xml':'audio/mpeg');res.end(fs.readFileSync(new URL(path,root)));return;}
  if(path.endsWith('.png')){res.setHeader('Content-Type','image/png');res.end(fs.readFileSync(new URL(path,root)));return;}
  let text=path==='preview-mock.js'?mock:fs.readFileSync(new URL(path,root),'utf8');
  if(path==='panel.html')text=text.replace('<script type="module" src="panel.js">','<script src="preview-mock.js"></script><script type="module" src="panel.js">');
  res.setHeader('Content-Type',path.endsWith('.html')?'text/html; charset=utf-8':path.endsWith('.css')?'text/css':'text/javascript');res.end(text);
}).listen(19245,'127.0.0.1',()=>console.log('Visual fixture: http://127.0.0.1:19245 (no real API calls)'));
