const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, 'vercel');
const old = fs.readFileSync(path.join(__dirname, '.deploy.js'), 'utf8');
const token = old.match(/const TOKEN = ['"]([^'"]+)['"]/)[1];
const config = JSON.parse(fs.readFileSync(path.join(root, '.vercel/project.json')));
const headers = {Authorization: `Bearer ${token}`, 'Content-Type':'application/json'};
async function main() {
 const check=await fetch(`https://api.vercel.com/v9/projects/${config.projectId}?teamId=${config.orgId}`,{headers});
 const project=await check.json();
 if(!check.ok || project.name!=='live.limefinance.org') throw new Error('Project identity check failed: '+check.status);
 const files=[];
 for(const folder of ['api','lib','static']) {
  function walk(dir) { for(const item of fs.readdirSync(dir,{withFileTypes:true})) {
   const p=path.join(dir,item.name);
   if(item.isDirectory()) walk(p);
   else files.push({file:path.relative(root,p).replaceAll('\\','/'),data:fs.readFileSync(p).toString('base64'),encoding:'base64'});
  }} walk(path.join(root,folder));
 }
 for(const file of ['package.json','package-lock.json','vercel.json']) files.push({file,data:fs.readFileSync(path.join(root,file),'utf8')});
 const r=await fetch(`https://api.vercel.com/v13/deployments?teamId=${config.orgId}`,{method:'POST',headers,body:JSON.stringify({name:project.name,project:config.projectId,target:'production',files,projectSettings:{framework:null,serverlessFunctionRegion:'hnd1'}})});
 const d=await r.json();
 if(!r.ok) throw new Error(JSON.stringify(d));
 fs.writeFileSync(path.join(root,'.vercel/history-deployment.json'),JSON.stringify({id:d.id,url:d.url,previous:'dpl_5VVTcmULgAS1Wpnz5VuQ6Q6nYVsC'}));
 console.log(JSON.stringify({id:d.id,url:d.url,state:d.readyState,files:files.length}));
}
main().catch(e=>{console.error(e.message);process.exitCode=1;});
