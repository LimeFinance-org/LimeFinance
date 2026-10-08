// Explicitly invoked read-only diagnostic. Never loads signing keys or arms trades.
import {readFile} from 'node:fs/promises';
import {CopyEngine} from '../gmgn-engine.js';
import {decimal} from '../gmgn-core.js';
const engine=new CopyEngine({persist:async()=>{},session:{get:async()=>({})},canTrade:()=>false});
engine.apiKey=(await readFile(process.argv[2],'utf8')).trim();
try{
  await engine.refresh();
  console.log(JSON.stringify(engine.wallets.map(w=>({chain:w.chain,address:w.address,error:w.error,assets:w.assets.map(a=>({symbol:a.symbol,address:a.address,amount:decimal(a.raw,a.decimals),usd:a.usd,source:a.source}))})),null,2));
  if(engine.error)process.exitCode=1;
}catch{console.error('Read-only wallet check failed; no credential output.');process.exitCode=1;}
