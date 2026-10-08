// 通过 Vercel REST API 直接上传文件创建部署
const fs = require('fs');
const path = require('path');

const TOKEN = 'vcp_5XDprxoqPu8Y1AHR1xoUyJUv4l4bOzs4XtQECHOZRGLFhFOLRJ0sno8H';
const TEAM_ID = 'team_W5YhwcxS5rFFgFPO2kHs7PR6';
const PROJECT_ID = 'prj_16VtbuxHboY7MsbEq8LzkkTQQ06g';
const ROOT = 'c:/Users/baby/Desktop/LimeFinance/web2/vercel';

const textFiles = [
  'api/index.js',
  'lib/position-history.js',
  'static/index.html',
  'static/binance-icon.svg',
  'static/x-icon.svg',
  'static/telegram-icon.svg',
  'package.json',
  'package-lock.json',
  'vercel.json',
];

// 语言包 JSON（static/lang/*.json 动态加入）
for (const f of fs.readdirSync(path.join(ROOT, 'static/lang'))) {
  if (f.endsWith('.json')) textFiles.push('static/lang/' + f);
}

const files = textFiles.map((f) => ({
  file: f,
  data: fs.readFileSync(path.join(ROOT, f), 'utf8'),
}));
files.push({
  file: 'static/logo.png',
  data: fs.readFileSync(path.join(ROOT, 'static/logo.png')).toString('base64'),
  encoding: 'base64',
});

const body = {
  name: 'live.limefinance.org',
  target: 'production',
  files,
  projectSettings: {
    framework: null,
    serverlessFunctionRegion: 'hnd1',
  },
};

async function main() {
  console.log('上传文件数:', files.length);
  const resp = await fetch(
    `https://api.vercel.com/v13/deployments?teamId=${TEAM_ID}`,
    {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${TOKEN}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(body),
    },
  );
  const data = await resp.json();
  if (!resp.ok) {
    console.error('部署失败:', resp.status, JSON.stringify(data, null, 2));
    process.exit(1);
  }
  console.log('部署已创建:');
  console.log('  id:', data.id);
  console.log('  url:', data.url);
  console.log('  readyState:', data.readyState);

  // 轮询等待部署就绪
  const deployId = data.id;
  for (let i = 0; i < 60; i++) {
    await new Promise((r) => setTimeout(r, 5000));
    const st = await fetch(
      `https://api.vercel.com/v13/deployments/${deployId}?teamId=${TEAM_ID}`,
      { headers: { Authorization: `Bearer ${TOKEN}` } },
    );
    const sd = await st.json();
    console.log(`  [${i + 1}] readyState: ${sd.readyState}`);
    if (sd.readyState === 'READY') {
      console.log('部署就绪!');
      console.log('  生产 URL: https://' + (sd.alias && sd.alias[0] ? sd.alias[0] : sd.url));
      break;
    }
    if (sd.readyState === 'ERROR' || sd.readyState === 'CANCELED') {
      console.error('部署失败:', sd.readyState);
      process.exit(1);
    }
  }
}

main().catch((e) => {
  console.error('错误:', e);
  process.exit(1);
});
