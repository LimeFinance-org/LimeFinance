const form = document.getElementById('server-form');
const hostInput = document.getElementById('server-ip');
const userInput = document.getElementById('server-user');
const status = document.getElementById('deployment-status');

function validIp(value) {
  if (value.includes(':')) {
    if (!/^[0-9a-f:]+$/i.test(value)) return false;
    try { return new URL(`http://[${value}]/`).hostname.startsWith('['); }
    catch { return false; }
  }
  const parts = value.split('.');
  return parts.length === 4 && parts.every(part => /^(0|[1-9]\d{0,2})$/.test(part) && Number(part) <= 255);
}

form.addEventListener('submit', event => {
  event.preventDefault();
  const host = hostInput.value.trim();
  hostInput.setCustomValidity(validIp(host) ? '' : '请输入有效的 IPv4 或 IPv6 地址。');
  userInput.setCustomValidity(userInput.value.trim() ? '' : '请输入用户名。');
  if (!form.reportValidity()) return;
  status.textContent = '服务器信息校验通过，等待配置部署任务；尚未连接服务器。';
});
hostInput.addEventListener('input', () => hostInput.setCustomValidity(''));
userInput.addEventListener('input', () => userInput.setCustomValidity(''));
form.addEventListener('reset', () => {
  hostInput.setCustomValidity('');
  userInput.setCustomValidity('');
  status.textContent = '信息已清空，等待填写服务器信息。';
});
window.addEventListener('pagehide', () => {
  form.reset();
});
