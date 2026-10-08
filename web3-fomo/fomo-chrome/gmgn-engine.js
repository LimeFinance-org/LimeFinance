import {GmgnApi,importSigningKey} from './gmgn-api.js';
import {gmgnDefaults,chainOf,chainLabel,addressKey,parseWallets,parseTokenInfo,parseBalance,findReportedBalance,parseReportedBalance,cashSummary,planBuy,validateQuote,validateRules,orderStatus,units} from './gmgn-core.js';
const day=time=>new Date(time).toLocaleDateString('en-CA',{timeZone:'Asia/Shanghai'});
const safeError=e=>String(e?.message||'操作失败').slice(0,300);
const pending=o=>['submitting','pending','unknown'].includes(o.status);
const SOLANA_RPC='https://api.mainnet-beta.solana.com';
export class CopyEngine{
  constructor({persist,session,log=()=>{},changed=()=>{},sound=()=>{},canTrade=()=>false,now=()=>Date.now(),fetcher}){
    Object.assign(this,{persist,session,log,changed,sound,canTrade,now});
    this.rules=structuredClone(gmgnDefaults);this.apiKey='';this.key=null;this.orders=[];this.wallets=[];
    this.armed=false;this.armedAt=0;this.epoch=0;this.busy=false;this.refreshing=null;this.queue=Promise.resolve();this.lastRefresh=0;this.lastStatus=0;this.lastAttempt=0;this.error='';this.tickQueued=false;
    this.api=new GmgnApi({credentials:async()=>({apiKey:this.apiKey,key:this.key}),log,now,fetcher});
  }
  async load(saved={}){
    this.apiKey=typeof saved.apiKey==='string'?saved.apiKey:'';
    try{this.rules=validateRules({...gmgnDefaults,...saved.rules});}catch{this.rules=structuredClone(gmgnDefaults);}
    this.orders=Array.isArray(saved.orders)?saved.orders:[];
    for(const o of this.orders)if(o.status==='submitting'){o.status='unknown';o.reason='扩展重启前已开始提交；结果未知，不重复下单';}
    const {gmgnSigningPem}=await this.session.get('gmgnSigningPem');
    if(gmgnSigningPem)try{this.key=await importSigningKey(gmgnSigningPem);}catch{await this.session.remove('gmgnSigningPem');}
    // Neither Chrome restart nor a side-panel reconnect re-arms real trading.
    if(this.orders.length)await this.save();
  }
  save(){return this.persist({apiKey:this.apiKey,rules:this.rules,orders:this.orders});}
  snapshot(){return {rules:this.rules,hasApiKey:!!this.apiKey,keyReady:!!this.key,armed:this.armed,armedAt:this.armedAt,busy:this.busy,refreshing:!!this.refreshing,wallets:this.wallets,orders:this.orders.slice(-100).reverse(),lastRefresh:this.lastRefresh,lastAttempt:this.lastAttempt,error:this.error,cooldownUntil:this.api.cooldownUntil};}
  async configure({apiKey,pem,clearKey=false}={}){
    if(this.busy||this.refreshing)throw new Error('GMGN 请求正在处理中，请稍后修改密钥');
    this.stop('修改 GMGN 认证，跟单已停止');
    let key=this.key;
    if(pem?.trim())key=await importSigningKey(pem);
    if(clearKey){this.apiKey='';key=null;await this.session.remove('gmgnSigningPem');}
    else if(apiKey?.trim()){
      const value=apiKey.trim();if(value.length>512||/[\r\n]/.test(value))throw new Error('API Key 格式无效');
      if(value!==this.apiKey&&!pem?.trim()){key=null;await this.session.remove('gmgnSigningPem');}
      this.apiKey=value;
    }
    if(!clearKey&&pem?.trim())await this.session.set({gmgnSigningPem:pem.trim()});
    this.key=key;this.wallets=[];this.lastRefresh=0;this.error='';
    await this.save();this.log('INFO','GMGN 设置','认证已更新；API Key 仅本地保存，签名私钥仅本次浏览器会话可用；未记录密钥');
  }
  async setRules(value){
    if(this.busy)throw new Error('订单处理中，请稍后修改规则');
    const rules=validateRules(value);this.stop('跟单规则已修改，需要重新启用');this.rules=rules;
    await this.save();this.log('INFO','GMGN 设置',`规则已保存；${rules.mode==='ratio'?'全链可用余额 × 对方账户占比':'固定金额 '+rules.fixedUsd}；单笔上限=${rules.maxOrderUsd}；每日上限=${rules.dailyBudgetUsd} USDT估值`);
  }
  async arm(){
    if(!this.canTrade())throw new Error('请先启动 FOMO 监控');
    if(!this.apiKey||!this.key)throw new Error('先设置 API Key 并导入匹配的 API 签名 PEM');
    if(pendingCount(this.orders))throw new Error('存在未确认的旧订单，请先在 GMGN 核对；不会重复下单');
    if(!this.lastRefresh||this.now()-this.lastRefresh>60000||!cashSummary(this.wallets,this.rules).complete)throw new Error('请先刷新完整的全链钱包余额');
    this.rules=validateRules(this.rules);this.armed=true;this.armedAt=this.now();this.epoch++;
    this.log('WARN','GMGN 跟单','用户启用真实买入；只接受此时之后的新买入信号，重启/停止后不自动恢复');this.changed();
  }
  stop(reason){const was=this.armed;this.armed=false;this.epoch++;if(was)this.log('INFO','GMGN 跟单',reason||'跟单已停止；已提交订单仍查询结果');}
  async refresh(){
    if(this.refreshing)return this.refreshing;
    if(this.now()<this.api.cooldownUntil)throw new Error('GMGN 限流冷却中');
    this.refreshing=this.refreshImpl();this.changed();
    try{return await this.refreshing;}finally{this.refreshing=null;this.changed();}
  }
  async readSolanaNativeBalance(address){
    const res=await this.api.fetcher(SOLANA_RPC,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({jsonrpc:'2.0',id:1,method:'getBalance',params:[address,{commitment:'confirmed'}]}),credentials:'omit',redirect:'error',cache:'no-store',signal:AbortSignal.timeout(15000)});
    if(!res.ok)throw new Error(`Solana RPC HTTP ${res.status}`);
    let data;try{data=await res.json();}catch{throw new Error('Solana RPC 返回格式无效');}
    const value=data?.result?.value;
    if(!/^\d{1,30}$/.test(String(value??'')))throw new Error('Solana RPC 未返回有效 lamports');
    return String(value);
  }
  async refreshImpl(){
    try{
      const data=await this.api.request('/v1/user/info');
      if(Array.isArray(data?.wallets)){
        const counts=new Map();for(const w of data.wallets){const name=chainLabel(w?.chain);counts.set(name,(counts.get(name)||0)+1);}
        this.log('INFO','GMGN 钱包链',`GET /v1/user/info；${data.wallets.length} 条钱包记录；返回链：${[...counts].slice(0,20).map(([name,count])=>`${name} × ${count}`).join('、')||'无'}${counts.size>20?'（仅列前20种）':''}`);
      }
      const wallets=parseWallets(data);
      const infos=new Map();
      for(const w of wallets){
        const c=chainOf(w.chain);
        if(w.supported===false||!c){this.log('WARN','GMGN 余额',w.error);continue;}
        const currencies=[
          {address:c.native,priceAddress:c.nativePrice||c.native,symbol:c.symbol},
          ...(c.usdc?[{address:c.usdc,symbol:c.usdcSymbol||'USDC'}]:[]),
          ...(c.usdt?[{address:c.usdt,symbol:'USDT'}]:[])
        ];
        try{
          for(const currency of currencies){
            const priceAddress=currency.priceAddress||currency.address;
            const id=`${c.key}:${currency.address}:${priceAddress}`;
            if(!infos.has(id)){
              const response=await this.api.request('/v1/token/info',{query:{chain:c.key,address:priceAddress}});
              // Native precision is fixed by the chain. Pass the override into
              // parseTokenInfo so nested {token:{decimals:0}} responses are
              // corrected too; changing only the outer object is insufficient.
              const info=parseTokenInfo(response,c.key,priceAddress,currency.address===c.native?c.decimals:undefined);
              if(priceAddress!==currency.address)info.address=addressKey(c.key,currency.address);
              infos.set(id,info);
            }
            const info=infos.get(id);
            const symbol=info.symbol.toUpperCase();
            const nativeSymbols=currency.symbol==='SOL'?['SOL','WSOL']:currency.symbol==='BNB'?['BNB','WBNB']:['ETH','WETH'];
            if(currency.symbol===c.symbol&&!nativeSymbols.includes(symbol))throw new Error(`${c.name} 原生资产报价返回 ${info.symbol||'空'}，未纳入可用资金`);
            if(currency.address===c.usdc||currency.address===c.usdt){if(symbol!==currency.symbol)throw new Error('现金代币符号与已确认的合约不符，不能纳入可用资金');}
            // GMGN's /v1/user/wallet_token_balance treats the native SOL
            // mint as a token lookup and can return a valid-looking zero.
            // Prefer the main/native balance already returned by
            // /v1/user/info; use the token endpoint for USDC/USDT and as a
            // compatibility fallback when an older response has no native row.
            const source=currency.address===c.native?findReportedBalance(w.sourceBalances,info,w.address,currency.symbol):null;
            if(source){
              const fields=Object.keys(source).filter(k=>!/(authorization|signature|cookie|secret|password|pem)/i.test(k)).slice(0,30).join(',');
              this.log('INFO','GMGN 原生余额行',`${c.name} ${w.address}；字段=${fields||'无'}`);
            }
            let asset,assetSource;
            if(source){
              asset=parseReportedBalance(source,info,w.address);
              assetSource='/v1/user/info wallets[].balances';
            }else{
              const data=await this.api.request('/v1/user/wallet_token_balance',{query:{chain:c.key,wallet_address:w.address,token_address:currency.address}});
              try{
                asset=parseBalance(data,info,w.address);
                assetSource='/v1/user/wallet_token_balance';
              }catch(e){
                // GMGN can reject a native SOL lookup by returning a different
                // token row (for example a wrapped-SOL/token record).  That
                // endpoint is not authoritative for native SOL, so verify the
                // native balance directly instead of marking the whole wallet
                // as broken.
                const solNative=c.key==='sol'&&currency.address===c.native;
                if(!solNative||!String(e?.message||'').includes('余额返回了其他代币'))throw e;
                const lamports=await this.readSolanaNativeBalance(w.address);
                asset=parseReportedBalance({chain:c.key,wallet_address:w.address,token_address:c.native,native_balance:lamports},info,w.address);
                assetSource='/solana getBalance';
                this.log('INFO','SOL 原生余额',`${w.address}；代币余额接口返回其他代币，改用链上核验 lamports=${lamports}`);
              }
            }
            // GMGN may return the wrapped-SOL row with balance=0 even when the
            // wallet has native SOL. Verify only that native SOL zero case on
            // chain; never use a token endpoint's zero placeholder as truth.
            if(c.key==='sol'&&currency.address===c.native&&asset.raw==='0'&&assetSource!=='/solana getBalance'){
              const lamports=await this.readSolanaNativeBalance(w.address);
              asset=parseReportedBalance({chain:c.key,wallet_address:w.address,token_address:c.native,native_balance:lamports},info,w.address);
              assetSource='/solana getBalance';
              this.log('INFO','SOL 原生余额',`${w.address}；链上核验 lamports=${lamports}`);
            }
            asset.symbol=currency.symbol;asset.source=assetSource;w.assets.push(asset);
          }
          w.updatedAt=this.now();
          const nativeSource=w.assets.find(a=>a.address===addressKey(c.key,c.native))?.source;
          this.log('INFO','GMGN 余额',`${c.name} ${w.address}；${w.assets.map(a=>`${a.symbol}=${a.usd} USD（数量 ${a.raw} / ${a.decimals} 位）`).join('；')}；${nativeSource?'原生余额来源 /v1/user/info':'原生余额未在 /v1/user/info 找到，使用兼容接口'}`);
        }catch(e){w.assets=[];w.error=safeError(e);this.log('WARN','GMGN 余额',`${c.name} ${w.address}；${w.error}`);}
      }
      this.wallets=wallets;this.lastRefresh=this.now();
      const summary=cashSummary(wallets,this.rules),unknown=summary.unsupportedChains;
      this.error=!wallets.length?'API Key 未绑定钱包':summary.complete?'':`${unknown.length?'未接入链：'+unknown.slice(0,10).join('、')+'。':''}已读取 ${summary.readyWallets}/${summary.totalWallets} 个钱包；全链资金不完整，真实跟单已暂停。详见钱包明细/运行日志`;
      this.log(summary.complete?'INFO':'WARN','GMGN 余额汇总',`${summary.complete?'全链可用合计':'已读取可用小计（非全链）'}=${summary.knownCashUsd??'未知'} USD；完整钱包=${summary.readyWallets}/${summary.totalWallets}${unknown.length?'；未接入链='+unknown.slice(0,10).join('、'):''}`);
      if(this.error)this.stop(this.error);
      return wallets;
    }catch(e){this.error=safeError(e);this.wallets=[];this.lastRefresh=0;this.stop(this.error);throw e;}
  }
  enqueue(signal){
    if(!this.armed||signal.action!=='BUY')return;
    const epoch=this.epoch,copy=structuredClone(signal);
    this.queue=this.queue.catch(()=>{}).then(()=>this.execute(copy,epoch)).catch(e=>{this.error=safeError(e);this.stop('跟单内部异常，已停止');this.log('ERROR','GMGN 跟单',this.error);this.changed();});
  }
  async execute(signal,epoch){
    const allowed=()=>this.armed&&this.epoch===epoch&&this.canTrade();
    if(!allowed()||this.orders.some(o=>o.signalId===signal.id||o.swapId===signal.swapId))return;
    if(this.orders.length>=5000){this.stop('跟单台账已满5000条，请先归档；不会删除防重复记录');this.changed();return;}
    const order={id:crypto.randomUUID(),signalId:signal.id,swapId:signal.swapId,profile:signal.profile,symbol:signal.symbol,address:signal.address,network:signal.network,createdAt:this.now(),status:'skipped',reason:''};
    this.orders.push(order);this.busy=true;this.changed();
    let sent=false;
    try{
      if(pendingCount(this.orders))throw new Error('尚有未确认订单，暂停新买入以避免重复占用资金');
      // Read again before every BUY. Never spend against a pre-trade cached balance.
      await this.refresh();if(!allowed())throw new Error('跟单已停止，未提交');
      const plan=planBuy(signal,this.wallets,this.rules,this.now(),this.armedAt);
      Object.assign(order,{chain:plan.chain,wallet:plan.wallet,usd:plan.usd,allCashUsd:plan.allCashUsd,inputSymbol:plan.inputSymbol,inputToken:plan.body.input_token,inputRawBefore:plan.inputRawBefore});
      // Some balance endpoints lag confirmation. Until the debit appears, don't
      // spend that previous balance again (new income may conservatively delay).
      for(const previous of this.orders.filter(o=>o!==order&&o.status==='confirmed'&&this.now()-o.confirmedAt<60000&&o.inputRawBefore&&o.inputAmount)){
        const w=this.wallets.find(w=>w.chain===previous.chain&&w.address===previous.wallet),a=w?.assets.find(a=>a.address===previous.inputToken);
        if(!a||BigInt(a.raw)>BigInt(previous.inputRawBefore)-BigInt(previous.inputAmount))throw new Error('上一笔成交的资金扣减尚未体现在余额，跳过本次以防重复占用资金');
      }
      const today=this.orders.filter(o=>o!==order&&day(o.createdAt)===day(this.now())&&['submitting','pending','unknown','confirmed'].includes(o.status)).reduce((s,o)=>s+units(o.usd||'0',8),0n);
      if(today+units(plan.usd,8)>units(this.rules.dailyBudgetUsd,8))throw new Error('超过北京时间当天的跟单预算，已跳过');
      const {chain,from_address,input_token,output_token,input_amount,slippage}=plan.body;
      const quote=await this.api.request('/v1/trade/quote',{query:{chain,from_address,input_token,output_token,input_amount,slippage}});
      const quoteAt=this.now();
      const body=validateQuote(quote,plan.body);
      if(!allowed()||this.now()-(typeof signal.createdAt==='number'?signal.createdAt:Date.parse(signal.createdAt))>this.rules.maxAgeSeconds*1000)throw new Error('跟单已停止或信号已过期，未提交');
      order.status='submitting';order.reason='已保存防重复台账，准备提交';order.inputAmount=body.input_amount;
      // This durable write MUST succeed before sending money. An unknown outcome
      // keeps this key forever; neither clearing signals nor restart retries it.
      await this.save();this.changed();
      const result=await this.api.request('/v1/trade/swap',{body,authorize:()=>{if(!allowed()||this.now()-quoteAt>15000||this.now()-(typeof signal.createdAt==='number'?signal.createdAt:Date.parse(signal.createdAt))>this.rules.maxAgeSeconds*1000)return false;sent=true;return true;}});
      if(typeof result.order_id==='string'||typeof result.order_id==='number')order.orderId=String(result.order_id);
      if(!order.orderId){order.status='unknown';order.reason='提交响应缺少订单ID；请到 GMGN 核对，禁止自动重发';this.stop(order.reason);}
      else this.applyResult(order,result);
    }catch(e){
      if(!sent&&e.funding)Object.assign(order,e.funding);
      order.status=sent?(e.unknown!==false?'unknown':'failed'):/跨链调资/.test(safeError(e))?'funding_required':'skipped';order.reason=safeError(e);
      if(sent)this.stop('订单提交出现异常，已停止新买入，请核对 GMGN');
    }finally{
      this.busy=false;await this.save();this.log(order.status==='confirmed'?'INFO':order.status==='skipped'?'WARN':'INFO','GMGN 跟单',`${order.profile} ${order.symbol}；${order.chain||order.network}；${order.status}；${order.reason}`);this.changed();
      if(order.status==='confirmed')this.sound(order.id);
    }
  }
  applyResult(order,data){
    if(data.order_id!=null&&String(data.order_id)!==order.orderId)throw new Error('订单查询返回了不匹配的订单ID');
    if(data.report?.output_token&&addressKey(order.chain,data.report.output_token)!==addressKey(order.chain,order.address))throw new Error('订单成交币种与信号不一致');
    order.status=orderStatus(data);order.checkedAt=this.now();
    order.hash=typeof data.hash==='string'?data.hash.slice(0,160):order.hash;
    order.reason=order.status==='confirmed'?'GMGN 已确认成交':order.status==='failed'?'GMGN 返回交易失败或已过期':'已提交，等待链上确认';
    if(order.status==='confirmed')order.confirmedAt=this.now();
  }
  tick(){
    if(this.tickQueued)return;
    this.tickQueued=true;
    this.queue=this.queue.catch(()=>{}).then(()=>this.tickImpl()).catch(e=>{this.error=safeError(e);this.log('ERROR','GMGN 后台',this.error);}).finally(()=>{this.tickQueued=false;});
  }
  async tickImpl(){
    if(this.busy||this.refreshing||this.now()<this.api.cooldownUntil)return;
    if(this.key&&this.now()-this.lastStatus>=5000&&this.orders.some(o=>o.orderId&&pending(o))){
      this.lastStatus=this.now();this.busy=true;
      try{
        for(const order of this.orders.filter(o=>o.orderId&&pending(o)).slice(0,3)){
          try{
            const data=await this.api.request('/v1/trade/query_order',{query:{order_id:order.orderId,chain:order.chain}});
            this.applyResult(order,data);await this.save();
            if(order.status==='confirmed'){this.log('INFO','GMGN 成交',`${order.chain} ${order.symbol}；order_id=${order.orderId}；hash=${order.hash||'未返回'}`);this.sound(order.id);}
            if(this.now()-order.createdAt>180000&&order.status==='pending'){order.status='unknown';order.reason='确认超时，继续只读查询；不自动重发';this.stop(order.reason);}
          }catch(e){order.reason=safeError(e);this.log('WARN','GMGN 订单查询',order.reason);}
        }
      }finally{this.busy=false;await this.save();this.changed();}
    }else if(this.apiKey&&this.now()-this.lastRefresh>=60000&&this.now()-this.lastAttempt>=60000){
      this.lastAttempt=this.now();try{await this.refresh();}catch(e){this.log('WARN','GMGN 余额',safeError(e));}
    }
  }
}
function pendingCount(orders){return orders.filter(pending).length;}
