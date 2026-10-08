// Protocol reference: GMGNAI/gmgn-skills src/client/{OpenApiClient,signer}.ts.
// Only these read routes and an explicitly armed market BUY can reach GMGN.
export const GMGN_ORIGIN='https://openapi.gmgn.ai';
const READ=new Set(['/v1/user/info','/v1/user/wallet_token_balance','/v1/token/info','/v1/trade/quote','/v1/trade/query_order']);
export function sortedQuery(query){return Object.keys(query).sort().flatMap(k=>(Array.isArray(query[k])?[...query[k]].sort():[query[k]]).map(v=>`${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`)).join('&');}
export function signatureMessage(path,query,body=''){return `${path}:${sortedQuery(query)}:${body}:${query.timestamp}`;}
export async function importSigningKey(pem,subtle=crypto.subtle){
  const match=String(pem).trim().match(/^-----BEGIN PRIVATE KEY-----\s*([A-Za-z0-9+/=\s]+)\s*-----END PRIVATE KEY-----$/);
  if(!match)throw new Error('请导入 GMGN API 签名用 PKCS#8 PEM（BEGIN PRIVATE KEY），不是钱包助记词或钱包私钥');
  let bytes;try{bytes=Uint8Array.from(atob(match[1].replace(/\s/g,'')),c=>c.charCodeAt(0));}catch{throw new Error('PEM 编码无效');}
  for(const algorithm of [{name:'RSA-PSS',hash:'SHA-256'},{name:'Ed25519'}]){
    try{return await subtle.importKey('pkcs8',bytes,algorithm,false,['sign']);}catch{}
  }
  throw new Error('签名密钥不受支持：需要 RSA 或 Ed25519 PKCS#8；Ed25519 需较新 Chrome');
}
export async function signMessage(key,message,subtle=crypto.subtle){
  const algorithm=key.algorithm.name==='RSA-PSS'?{name:'RSA-PSS',saltLength:32}:{name:'Ed25519'};
  const bytes=new Uint8Array(await subtle.sign(algorithm,key,new TextEncoder().encode(message)));
  return btoa(String.fromCharCode(...bytes));
}
export class GmgnError extends Error{constructor(message,unknown=false){super(message);this.unknown=unknown;}}
// Shape-only diagnostics: no API key, PEM, signature, or server-reflected text.
export function responseShape(value,depth=0){
  if(depth>3)return Array.isArray(value)?'array':typeof value;
  if(Array.isArray(value))return {length:value.length,sample:value.length?responseShape(value[0],depth+1):null};
  if(value&&typeof value==='object')return Object.fromEntries(Object.entries(value).slice(0,35).map(([k,v])=>[k.slice(0,60),/key|token$|secret|authorization|signature|cookie|pem/i.test(k)?'[隐藏]':responseShape(v,depth+1)]));
  return value===null?'null':typeof value;
}
export class GmgnApi{
  constructor({credentials,fetcher=(...args)=>fetch(...args),now=()=>Date.now(),log=()=>{}}){Object.assign(this,{credentials,fetcher,now,log});this.cooldownUntil=0;}
  async request(path,{query={},body=null,authorize=()=>true}={}){
    const post=body!==null;
    if(post?path!=='/v1/trade/swap':!READ.has(path))throw new Error('不允许的 GMGN 接口');
    if(this.now()<this.cooldownUntil)throw new GmgnError('GMGN 正在限流冷却，请稍后再试');
    const {apiKey,key}=await this.credentials();
    if(!apiKey)throw new GmgnError('请先保存 GMGN API Key');
    const signed=post||path==='/v1/trade/query_order';
    if(signed&&!key)throw new GmgnError('真实下单及订单查询需要导入 GMGN API 签名密钥');
    const params={...Object.fromEntries(Object.entries(query).filter(([,v])=>v!==undefined&&v!==null)),timestamp:Math.floor(this.now()/1000),client_id:crypto.randomUUID()};
    const json=post?JSON.stringify(body):'',headers={'X-APIKEY':apiKey};
    if(post)headers['Content-Type']='application/json';
    if(signed)headers['X-Signature']=await signMessage(key,signatureMessage(path,params,json));
    if(!authorize())throw new GmgnError('跟单已停止，未提交订单');
    const started=this.now();this.log('INFO','GMGN 请求',`${post?'POST':'GET'} ${path}；链=${query.chain||body?.chain||'全部'}；凭证/签名不记录${post?`；input_amount=${body.input_amount}；output_token=${body.output_token}`:''}`);
    let res,data;
    try{
      res=await this.fetcher(`${GMGN_ORIGIN}${path}?${sortedQuery(params)}`,{method:post?'POST':'GET',headers,body:post?json:undefined,credentials:'omit',redirect:'error',cache:'no-store',signal:AbortSignal.timeout(15000)});
      const reset=Number(res.headers.get('X-RateLimit-Reset'))*1000;
      if(res.status===429)this.cooldownUntil=Math.max(this.now()+30000,Number.isFinite(reset)?reset:0);
      data=await res.json();
    }catch{
      this.log('ERROR','GMGN 响应',`${path}；网络/解析失败${post?'；订单结果未知，禁止自动重发':''}`);
      throw new GmgnError(post?'订单结果未知：网络或响应异常；请在 GMGN 核对，不会自动重发':'GMGN 网络或响应格式异常',post);
    }
    const reset=Number(data?.reset_at)*1000;
    if(Number.isFinite(reset)&&reset>this.now())this.cooldownUntil=Math.max(this.cooldownUntil,reset+1000);
    this.log(res.ok&&String(data?.code)==='0'?'INFO':'ERROR','GMGN 响应',`${path}；HTTP ${res.status}；${this.now()-started}ms；结构=${JSON.stringify(responseShape(data))}`);
    if(!res.ok||String(data?.code)!=='0'||data?.data==null){
      // A timeout/5xx/malformed success cannot prove a POST was rejected.
      const unknown=post&&(res.status>=500||res.ok&&(data?.code==null||String(data.code)==='0'));
      const code=/^[0-9_-]{1,24}$/.test(String(data?.code))?String(data.code):'未知';
      const help=res.status===401||res.status===403?'；检查 API Key、公钥绑定、IP 白名单和本机时间':res.status===429?'；已进入限流冷却':'';
      throw new GmgnError(`GMGN HTTP ${res.status} / 业务码 ${code}${help}${unknown?'；订单结果未知，禁止重发':''}`,unknown);
    }
    return data.data;
  }
}
