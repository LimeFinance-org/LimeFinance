(function () {
  'use strict';

  const I18N = {
    zh_CN: {
      window_title_short: '带单监控', brand_subtitle: '一键跟单｜币安已满员带单员',
      idle: '未启动', monitoring: '监控中', checking: '检测中', opening_allowed: '允许开仓', opening_blocked: '暂停开仓',
      export_excel: '导出 Excel', stop_monitor: '停止监控', start_monitor: '开始监控', start_follow: '开始跟单', stop_follow: '停止跟单',
      source_section: '带单来源', live: '实时', link: '链接：', note: '备注：', added_sources: '已添加来源：', add_source: '添加来源',
      source_activation: '止盈激活', source_callback: '回撤', source_max_margin: '最大保证金', source_margin_share: '投入占比', source_inherit: '全局', source_unlimited: '不限', source_save: '保存', source_saved: '来源设置已保存',
      follow_settings: '自动跟单设置', entry_mode: '开仓方式', immediate: '立即跟单', callback: '等待回调', auto: '自动', threshold: '回调阈值',
      open_amount: '开仓金额', ratio: '按比例', fixed: '固定金额', ratio_multiplier: '比例倍数', first_base: '首单基准',
      trailing: '移动止盈', enabled: '启用', other_coins: '其他币种', activation: '激活', callback_rate: '回调', margin_threshold: '保证金率阈值',
      total_margin_balance: '总保证金余额', current_margin_rate: '当前保证金率', risk_threshold: '风控阈值', opening_status: '开仓状态',
      signals: '信号列表', logs: '运行日志', position_count: '持仓数', position_symbols: '持仓币种',
      link_short: '链接', note_short: '备注', add_short: '添加',
      window_minimize: '最小化', window_maximize: '最大化', window_restore: '还原', window_close: '关闭',
      table_time: '时间', table_source: '来源备注', table_symbol: '币种', table_action: '操作', table_direction: '方向', table_qty: '数量', table_price: '价格', table_leader_ratio: '带单比例', table_capital: '资金变化（USDT名义）', table_leader_pnl: '带单者盈亏', table_follower_pnl: '跟单盈亏', table_follow: '跟单状态', trailing_short: '移止', pnl_pending_short: '待同步', follower_pnl_tip: '我方平仓订单成交明细中的 realizedPnl 累计值；不含手续费及资金费。',
      credentials_title: '填写运行凭证', credentials_help: '配置文件中缺少凭证。只保存在本机 Python 后端，不会发送到网页。',
      cancel: '取消', save_start: '保存并开始', confirm_title: '确认开启自动跟单', confirm_help: '开始后将按当前设置向币安合约账户提交真实市价单，是否继续？', confirm_start: '确认开始',
      source_normal: '正常', source_monitoring: '监控中', empty_sources: '暂无带单来源', empty_signals: '暂无信号记录', empty_logs: '暂无运行日志',
      saved: '已保存', add_ok: '带单来源已添加', delete_ok: '带单来源已删除', export_ok: 'Excel 已导出', runtime: 'WebView2',
      current_ratio: '当前比例', leader_margin: '带单保证金', mine_margin: '我的保证金', detecting_margin: '保证金率检测中',
      invalid_response: '后端返回格式异常', start_failed: '启动失败', update_failed: '设置未生效',
      leverage_title: '账户杠杆调整', leverage_help: '只调整自己的币安合约账户杠杆，不按带单来源区分。开始执行后会读取当前全部可交易的 USDT 永续合约：BTC/ETH 设置为 100×，其他合约设置为 20×；若交易对最高杠杆较低，将自动按最高值设置。不写入配置文件。', leverage_btc_eth: 'BTC / ETH', leverage_other: '其他 USDT 永续合约', leverage_execute: '开始执行', leverage_running: '正在执行…', leverage_ready: '点击“开始执行”，自动读取并设置全部当前可交易的 USDT 永续合约。', leverage_done: '账户杠杆调整完成', leverage_partial: '部分交易对调整失败', leverage_summary: '已完成 {success}/{total} 个交易对',
    },
    zh_TW: {
      window_title_short: '帶單監控', brand_subtitle: '一鍵跟單｜幣安已滿員帶單員',
      idle: '未啟動', monitoring: '監控中', checking: '檢測中', opening_allowed: '允許開倉', opening_blocked: '暫停開倉',
      export_excel: '匯出 Excel', stop_monitor: '停止監控', start_monitor: '開始監控', start_follow: '開始跟單', stop_follow: '停止跟單',
      source_section: '帶單來源', live: '即時', link: '連結：', note: '備註：', added_sources: '已新增來源：', add_source: '新增來源',
      source_activation: '止盈啟動', source_callback: '回撤', source_max_margin: '最大保證金', source_margin_share: '投入佔比', source_inherit: '全域', source_unlimited: '不限', source_save: '儲存', source_saved: '來源設定已儲存',
      follow_settings: '自動跟單設定', entry_mode: '開倉方式', immediate: '立即跟單', callback: '等待回調', auto: '自動', threshold: '回調閾值',
      open_amount: '開倉金額', ratio: '按比例', fixed: '固定金額', ratio_multiplier: '比例倍數', first_base: '首單基準',
      trailing: '移動止盈', enabled: '啟用', other_coins: '其他幣種', activation: '啟動', callback_rate: '回調', margin_threshold: '保證金率閾值',
      total_margin_balance: '總保證金餘額', current_margin_rate: '目前保證金率', risk_threshold: '風控閾值', opening_status: '開倉狀態',
      signals: '訊號列表', logs: '執行日誌', position_count: '持倉數', position_symbols: '持倉幣種',
      link_short: '連結', note_short: '備註', add_short: '新增',
      window_minimize: '最小化', window_maximize: '最大化', window_restore: '還原', window_close: '關閉',
      table_time: '時間', table_source: '來源備註', table_symbol: '幣種', table_action: '操作', table_direction: '方向', table_qty: '數量', table_price: '價格', table_leader_ratio: '帶單比例', table_capital: '資金變化（USDT名義）', table_leader_pnl: '帶單者盈虧', table_follower_pnl: '跟單盈虧', table_follow: '跟單狀態', trailing_short: '移止', pnl_pending_short: '待同步', follower_pnl_tip: '我方平倉訂單成交明細中的 realizedPnl 累計值；不含手續費及資金費。',
      credentials_title: '填寫執行憑證', credentials_help: '設定檔中缺少憑證。只保存在本機 Python 後端，不會傳送到網頁。',
      cancel: '取消', save_start: '儲存並開始', confirm_title: '確認開啟自動跟單', confirm_help: '開始後將按目前設定向幣安合約帳戶提交真實市價單，是否繼續？', confirm_start: '確認開始',
      source_normal: '正常', source_monitoring: '監控中', empty_sources: '暫無帶單來源', empty_signals: '暫無訊號記錄', empty_logs: '暫無執行日誌',
      saved: '已儲存', add_ok: '帶單來源已新增', delete_ok: '帶單來源已刪除', export_ok: 'Excel 已匯出', runtime: 'WebView2',
      current_ratio: '目前比例', leader_margin: '帶單保證金', mine_margin: '我的保證金', detecting_margin: '保證金率檢測中',
      invalid_response: '後端回傳格式異常', start_failed: '啟動失敗', update_failed: '設定未生效',
      leverage_title: '帳戶槓桿調整', leverage_help: '只調整自己的幣安合約帳戶槓桿，不按帶單來源區分。開始執行後會讀取目前全部可交易的 USDT 永續合約：BTC/ETH 設為 100×，其他合約設為 20×；若交易對最高槓桿較低，將自動按最高值設定。不寫入設定檔。', leverage_btc_eth: 'BTC / ETH', leverage_other: '其他 USDT 永續合約', leverage_execute: '開始執行', leverage_running: '執行中…', leverage_ready: '點擊「開始執行」，自動讀取並設定全部目前可交易的 USDT 永續合約。', leverage_done: '帳戶槓桿調整完成', leverage_partial: '部分交易對調整失敗', leverage_summary: '已完成 {success}/{total} 個交易對',
    },
    en: {
      window_title_short: 'Copy Trading Monitor', brand_subtitle: 'One-click copy trading | Binance signal sources',
      idle: 'Idle', monitoring: 'Monitoring', checking: 'Checking', opening_allowed: 'Entries allowed', opening_blocked: 'Entries paused',
      export_excel: 'Export Excel', stop_monitor: 'Stop monitoring', start_monitor: 'Start monitoring', start_follow: 'Start copy trading', stop_follow: 'Stop copy trading',
      source_section: 'Signal sources', live: 'LIVE', link: 'Link:', note: 'Note:', added_sources: 'Added sources:', add_source: 'Add source',
      source_activation: 'TP activation', source_callback: 'Retrace', source_max_margin: 'Max margin', source_margin_share: 'Margin share', source_inherit: 'Global', source_unlimited: 'Unlimited', source_save: 'Save', source_saved: 'Source settings saved',
      follow_settings: 'Copy-trading settings', entry_mode: 'Entry mode', immediate: 'Immediate', callback: 'Wait for callback', auto: 'Auto', threshold: 'Callback threshold',
      open_amount: 'Entry amount', ratio: 'By ratio', fixed: 'Fixed amount', ratio_multiplier: 'Ratio multiplier', first_base: 'First-entry base',
      trailing: 'Trailing take profit', enabled: 'Enabled', other_coins: 'Other symbols', activation: 'Activation', callback_rate: 'Callback', margin_threshold: 'Margin threshold',
      total_margin_balance: 'Total margin balance', current_margin_rate: 'Margin ratio', risk_threshold: 'Risk threshold', opening_status: 'Entry status',
      signals: 'Signals', logs: 'Run log', position_count: 'Positions', position_symbols: 'Open symbols',
      link_short: 'Link', note_short: 'Note', add_short: 'Add',
      window_minimize: 'Minimize', window_maximize: 'Maximize', window_restore: 'Restore', window_close: 'Close',
      table_time: 'Time', table_source: 'Source note', table_symbol: 'Symbol', table_action: 'Action', table_direction: 'Direction', table_qty: 'Quantity', table_price: 'Price', table_leader_ratio: 'Leader ratio', table_capital: 'Capital change (USDT notional)', table_leader_pnl: 'Leader PnL', table_follower_pnl: 'Follower PnL', table_follow: 'Copy status', trailing_short: 'Trail TP', pnl_pending_short: 'Pending', follower_pnl_tip: 'Cumulative realizedPnl from follower close-order fills; excludes commission and funding fees.',
      credentials_title: 'Enter runtime credentials', credentials_help: 'Credentials are missing from config.json. They stay in the local Python backend and are never sent to the page.',
      cancel: 'Cancel', save_start: 'Save and start', confirm_title: 'Confirm automatic copy trading', confirm_help: 'Starting will submit real market orders to the Binance futures account using the current settings. Continue?', confirm_start: 'Confirm start',
      source_normal: 'Ready', source_monitoring: 'Monitoring', empty_sources: 'No signal sources', empty_signals: 'No signal records', empty_logs: 'No run log yet',
      saved: 'Saved', add_ok: 'Signal source added', delete_ok: 'Signal source removed', export_ok: 'Excel exported', runtime: 'WebView2',
      current_ratio: 'Current ratio', leader_margin: 'Leader margin', mine_margin: 'My margin', detecting_margin: 'Margin ratio is being checked',
      invalid_response: 'Invalid backend response', start_failed: 'Start failed', update_failed: 'Settings were not applied',
      leverage_title: 'Account leverage', leverage_help: 'Adjusts only your Binance futures account leverage; it is not tied to signal sources. Start reads every currently tradable USDT perpetual: BTC/ETH are set to 100× and all other contracts to 20×. A lower exchange maximum is used automatically. Nothing is written to config.json.', leverage_btc_eth: 'BTC / ETH', leverage_other: 'Other USDT perpetuals', leverage_execute: 'Start', leverage_running: 'Running…', leverage_ready: 'Start to read and set every currently tradable USDT perpetual.', leverage_done: 'Account leverage updated', leverage_partial: 'Some symbols failed', leverage_summary: 'Completed {success}/{total} symbols',
    },
  };

  let state = null;
  let language = 'zh_CN';
  let refreshTimer = null;
  let settingsTimer = null;
  let toastTimer = null;
  let lastLogLength = 0;
  let windowMaximized = false;

  const $ = (id) => document.getElementById(id);
  const t = (key) => (I18N[language] && I18N[language][key]) || I18N.zh_CN[key] || key;
  const esc = (value) => String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#039;');

  function callApi(name, ...args) {
    if (!window.pywebview || !window.pywebview.api || typeof window.pywebview.api[name] !== 'function') {
      return Promise.reject(new Error('WebView API is not ready'));
    }
    return window.pywebview.api[name](...args);
  }

  function iconSvg(name) {
    if (name === 'moon') {
      return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 15.3A8.5 8.5 0 0 1 8.7 4a8.5 8.5 0 1 0 11.3 11.3Z" fill="currentColor" stroke="none"/></svg>';
    }
    if (name === 'globe') {
      return '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.4 3.5 5.4 3.5 9s-1 6.6-3.5 9c-2.5-2.4-3.5-5.4-3.5-9S9.5 5.4 12 3Z"/></svg>';
    }
    if (name === 'leverage') {
      return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 17a8 8 0 0 1 16 0"/><path d="m12 13 4.2-4.2"/><circle cx="12" cy="13" r="1.15"/><path d="M4 19h16"/></svg>';
    }
    if (name === 'window-minimize') {
      return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14"/></svg>';
    }
    if (name === 'window-maximize') {
      return '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="1"/></svg>';
    }
    if (name === 'window-restore') {
      return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 8h11v11H8z"/><path d="M5 16V5h11"/></svg>';
    }
    if (name === 'window-close') {
      return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg>';
    }
    return '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>';
  }

  function updateWindowControls() {
    const labels = {
      windowMinimizeBtn: t('window_minimize'),
      windowMaximizeBtn: windowMaximized ? t('window_restore') : t('window_maximize'),
      windowCloseBtn: t('window_close'),
    };
    const icons = {
      windowMinimizeBtn: 'window-minimize',
      windowMaximizeBtn: windowMaximized ? 'window-restore' : 'window-maximize',
      windowCloseBtn: 'window-close',
    };
    Object.keys(labels).forEach((id) => {
      const element = $(id);
      if (!element) return;
      element.innerHTML = iconSvg(icons[id]);
      element.title = labels[id];
      element.setAttribute('aria-label', labels[id]);
    });
  }

  function updateLeverageButton() {
    const element = $('leverageBtn');
    if (!element) return;
    element.innerHTML = iconSvg('leverage');
    element.title = t('leverage_title');
    element.setAttribute('aria-label', t('leverage_title'));
  }

  function applyLanguage() {
    document.documentElement.lang = language === 'en' ? 'en' : 'zh-CN';
    document.querySelectorAll('[data-i18n]').forEach((node) => {
      const key = node.getAttribute('data-i18n');
      node.textContent = t(key);
    });
    document.querySelectorAll('[data-i18n-placeholder]').forEach((node) => {
      const key = node.getAttribute('data-i18n-placeholder');
      node.placeholder = t(key);
    });
    const langLabels = { zh_CN: '简体中文', zh_TW: '繁體中文', en: 'English' };
    $('languageBtn').innerHTML = iconSvg('globe');
    $('languageBtn').title = langLabels[language] || 'Language';
    $('languageBtn').setAttribute('aria-label', langLabels[language] || 'Language');
    $('sourceUrl').placeholder = language === 'en' ? 'lead-details/portfolioId' : 'lead-details/带单者 ID';
    $('sourceNote').placeholder = language === 'en' ? 'e.g. source note' : '例如：熬鹰资本';
    updateWindowControls();
    updateLeverageButton();
    if (state) renderState(state);
  }

  function applyTheme(theme) {
    const normalized = theme === 'dark' ? 'dark' : 'light';
    document.body.dataset.theme = normalized;
    $('themeBtn').innerHTML = iconSvg(normalized === 'light' ? 'sun' : 'moon');
    $('themeBtn').title = normalized === 'light' ? (language === 'en' ? 'Switch to dark mode' : '切换到深色模式') : (language === 'en' ? 'Switch to light mode' : '切换到浅色模式');
  }

  function showToast(message, error) {
    const toast = $('toast');
    toast.textContent = message || '';
    toast.classList.toggle('error', !!error);
    toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove('show'), 3200);
  }

  function openModal(id) {
    $('modalLayer').classList.remove('hidden');
    document.querySelectorAll('.modal').forEach((node) => node.classList.add('hidden'));
    $(id).classList.remove('hidden');
  }

  function closeModal() {
    $('modalLayer').classList.add('hidden');
    document.querySelectorAll('.modal').forEach((node) => node.classList.add('hidden'));
  }

  function setLeverageExecutionState(message, kind) {
    const element = $('leverageExecutionState');
    if (!element) return;
    element.textContent = message || '';
    element.classList.toggle('error', kind === 'error');
    element.classList.toggle('success', kind === 'success');
  }

  function leverageSummary(result) {
    const total = Number(result && result.total) || 0;
    const success = Number(result && result.success) || 0;
    const failed = Number(result && result.failed) || 0;
    let text = t('leverage_summary')
      .replace('{success}', String(success))
      .replace('{total}', String(total));
    if (failed) text += language === 'en' ? `; ${failed} failed` : `，失败 ${failed} 个`;
    return text;
  }

  async function openLeverageModal() {
    try {
      const result = await callApi('get_leverage_settings');
      if (!result || !result.ok) {
        showToast((result && result.error) || t('update_failed'), true);
        return;
      }
      const lastRun = result.last_run;
      setLeverageExecutionState(
        lastRun ? leverageSummary(lastRun) : t('leverage_ready'),
        lastRun && lastRun.failed ? 'error' : (lastRun ? 'success' : '')
      );
      openModal('leverageModal');
    } catch (error) {
      showToast(error && error.message ? error.message : t('update_failed'), true);
    }
  }

  async function applyLeverageSettings() {
    const button = $('applyLeverageBtn');
    button.disabled = true;
    button.textContent = t('leverage_running');
    setLeverageExecutionState(t('leverage_running'), '');
    try {
      const result = await callApi('update_leverage_settings', {});
      if (result && (result.total != null || result.success != null)) {
        setLeverageExecutionState(
          leverageSummary(result),
          result.ok ? 'success' : 'error'
        );
      } else if (!result || !result.ok) {
        setLeverageExecutionState((result && result.error) || t('leverage_partial'), 'error');
      }
      if (!result || !result.ok) {
        showToast((result && result.error) || t('leverage_partial'), true);
        return;
      }
      showToast(t('leverage_done'));
      await refresh();
    } catch (error) {
      const message = error && error.message ? error.message : t('update_failed');
      setLeverageExecutionState(message, 'error');
      showToast(message, true);
    } finally {
      button.disabled = false;
      button.textContent = t('leverage_execute');
    }
  }

  function renderSources(data) {
    $('sourceCount').textContent = String((data.sources || []).length);
    const list = $('sourcesList');
    if (!data.sources || !data.sources.length) {
      list.innerHTML = `<div class="source-empty">${esc(t('empty_sources'))}</div>`;
      return;
    }
    const activeElement = document.activeElement;
    const activeIndex = activeElement && activeElement.dataset
      ? activeElement.dataset.sourceIndex
      : null;
    const activeField = activeElement && activeElement.dataset
      ? activeElement.dataset.sourceField
      : null;
    const activeValue = activeElement && typeof activeElement.value === 'string'
      ? activeElement.value
      : null;
    list.innerHTML = data.sources.map((source) => `
      <div class="source-item" data-source-index="${Number(source.index)}">
        <div class="source-head">
          <span class="source-check">✓</span>
          <div class="source-name-wrap">
            <span class="source-note" title="${esc(source.note)}">${esc(source.note)}</span>
            <span class="source-margin-share" title="${esc(t('source_margin_share'))}">${esc(t('source_margin_share'))}:${esc(source.position_margin_pct || '0.00')}%</span>
          </div>
          <span class="source-id" title="${esc(source.id)}">${esc(source.id)}</span>
          <button class="source-remove" data-source-index="${Number(source.index)}" ${data.running ? 'disabled' : ''} title="${esc(t('delete_ok'))}">×</button>
        </div>
        <div class="source-settings" data-source-index="${Number(source.index)}">
          <label><span>${esc(t('source_activation'))}</span><input type="number" min="0.1" max="99.9" step="0.1" data-source-index="${Number(source.index)}" data-source-field="trailing_activation_pct" value="${esc(source.trailing_activation_pct || '')}" placeholder="${esc(t('source_inherit'))}"><i>%</i></label>
          <label><span>${esc(t('source_callback'))}</span><input type="number" min="0.1" max="10" step="0.1" data-source-index="${Number(source.index)}" data-source-field="trailing_callback_rate" value="${esc(source.trailing_callback_rate || '')}" placeholder="${esc(t('source_inherit'))}"><i>%</i></label>
          <label><span>${esc(t('source_max_margin'))}</span><input type="number" min="0" max="100" step="0.1" data-source-index="${Number(source.index)}" data-source-field="max_margin_pct" value="${esc(source.max_margin_pct || '')}" placeholder="${esc(t('source_unlimited'))}"><i>%</i></label>
          <button class="source-save" data-source-index="${Number(source.index)}" title="${esc(t('source_save'))}">✓</button>
        </div>
      </div>`).join('');
    if (activeIndex != null && activeField) {
      const restored = list.querySelector(`[data-source-index="${activeIndex}"][data-source-field="${activeField}"]`);
      if (restored) {
        if (activeValue != null) restored.value = activeValue;
        restored.focus();
      }
    }
    list.querySelectorAll('.source-remove').forEach((button) => {
      button.addEventListener('click', async () => {
        const result = await callApi('remove_source', Number(button.dataset.sourceIndex));
        if (result && result.ok) { showToast(t('delete_ok')); await refresh(); }
        else showToast((result && result.error) || t('update_failed'), true);
      });
    });
    list.querySelectorAll('.source-save').forEach((button) => {
      button.addEventListener('click', async () => {
        const row = button.closest('.source-item');
        if (!row) return;
        const payload = {};
        row.querySelectorAll('[data-source-field]').forEach((input) => {
          payload[input.dataset.sourceField] = input.value;
        });
        const result = await callApi('update_source_settings', Number(button.dataset.sourceIndex), payload);
        if (result && result.ok) { showToast(t('source_saved')); await refresh(); }
        else showToast((result && result.error) || t('update_failed'), true);
      });
    });
    list.querySelectorAll('[data-source-field]').forEach((input) => {
      input.addEventListener('change', () => {
        const row = input.closest('.source-item');
        const save = row && row.querySelector('.source-save');
        if (save) save.click();
      });
      input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
          event.preventDefault();
          const row = input.closest('.source-item');
          const save = row && row.querySelector('.source-save');
          if (save) save.click();
        }
      });
    });
  }

  function syncInput(id, value, force = false) {
    const element = $(id);
    if (!element || (!force && document.activeElement === element)) return;
    if (value != null) element.value = value;
  }

  function renderSettings(settings, force = false) {
    settings = settings || {};
    document.querySelectorAll('[data-entry-mode]').forEach((button) => button.classList.toggle('active', button.dataset.entryMode === settings.entry_mode));
    document.querySelectorAll('[data-amount-mode]').forEach((button) => button.classList.toggle('active', button.dataset.amountMode === settings.open_amount_mode));
    syncInput('autoThreshold', settings.auto_callback_threshold_pct, force);
    syncInput('ratioMultiplier', settings.ratio_multiplier, force);
    syncInput('fixedNotional', settings.fixed_open_notional, force);
    syncInput('trailingActivation', settings.trailing_activation_pct, force);
    syncInput('trailingCallback', settings.trailing_callback_rate, force);
    syncInput('btcActivation', settings.btc_eth_trailing_activation_pct, force);
    syncInput('btcCallback', settings.btc_eth_trailing_callback_rate, force);
    syncInput('marginThreshold', settings.margin_threshold_pct, force);
    $('trailingEnabled').checked = !!settings.trailing_tp_enabled;
    const fixed = settings.open_amount_mode === 'fixed';
    $('ratioMultiplier').disabled = fixed;
    $('fixedNotional').disabled = !fixed;
    const trailingDisabled = !settings.trailing_tp_enabled;
    ['trailingActivation', 'trailingCallback', 'btcActivation', 'btcCallback'].forEach((id) => { $(id).disabled = trailingDisabled; });
  }

  function followerPnlDisplay(row) {
    const parts = [];
    const eventCount = Number(row.follower_pnl_event_count || 0);
    const trailingCount = Number(row.follower_trailing_count || 0);
    const pendingCount = Number(row.follower_pnl_pending_count || 0);
    const rawValue = String(row.follower_pnl_value == null ? '0' : row.follower_pnl_value);
    if (eventCount > 0) {
      const numeric = Number(rawValue);
      const prefix = Number.isFinite(numeric) && numeric > 0 ? '+' : '';
      parts.push(`${prefix}${rawValue} USDT`);
    }
    if (trailingCount > 0) parts.push(`${t('trailing_short')}×${trailingCount}`);
    if (pendingCount > 0) parts.push(`${t('pnl_pending_short')}×${pendingCount}`);
    return parts.join(' · ');
  }

  function renderOperations(operations) {
    const body = $('signalsBody');
    if (!operations || !operations.length) {
      body.innerHTML = `<tr><td colspan="12" class="empty-cell">${esc(t('empty_signals'))}</td></tr>`;
      return;
    }
    body.innerHTML = operations.map((row) => {
      const action = String(row.action || '');
      let actionClass = '';
      if (action.includes('开仓') || action.includes('補倉') || action.toLowerCase().includes('open') || action.toLowerCase().includes('add')) actionClass = 'action-open';
      if (action.includes('减仓') || action.includes('平仓') || action.includes('減倉') || action.includes('平倉') || action.toLowerCase().includes('close') || action.toLowerCase().includes('reduce')) actionClass = 'action-close';
      const followerPnl = followerPnlDisplay(row);
      const followerValue = Number(row.follower_pnl_value || 0);
      const followerClass = Number(row.follower_pnl_event_count || 0) > 0
        ? (followerValue > 0 ? 'pnl-profit' : (followerValue < 0 ? 'pnl-loss' : ''))
        : '';
      return `<tr class="${row.new ? 'new-row' : ''}">
        <td>${esc(row.time)}</td><td class="source-cell" title="${esc(row.source)}">${esc(row.source)}</td><td>${esc(row.symbol)}</td><td class="${actionClass}">${esc(row.action)}</td><td>${esc(row.type)}</td><td>${esc(row.qty)}</td><td>${esc(row.price)}</td><td>${esc(row.leader_ratio)}</td><td>${esc(row.capital)}</td><td>${esc(row.leader_pnl)}</td><td class="${followerClass}" title="${esc(t('follower_pnl_tip'))}">${esc(followerPnl)}</td><td title="${esc(row.follow)}">${esc(row.follow)}</td>
      </tr>`;
    }).join('');
  }

  function renderMargin(margin, settings) {
    margin = margin || {}; settings = settings || {};
    const mine = margin.mine ? `${margin.mine} USDT` : '—';
    const ratio = margin.ratio ? `${margin.ratio}%` : '—';
    const threshold = margin.threshold ? `${margin.threshold}%` : `${settings.margin_threshold_pct || '18'}%`;
    $('metricBalance').textContent = mine;
    $('metricRatio').textContent = ratio;
    $('metricThreshold').textContent = threshold;
    $('metricRatio').classList.toggle('good', !margin.blocked);
    const openingText = !margin.ready ? t('checking') : (margin.blocked ? t('opening_blocked') : t('opening_allowed'));
    $('metricOpening').textContent = openingText;
    $('metricOpening').classList.toggle('good', !!margin.ready && !margin.blocked);
    $('metricOpening').classList.toggle('blocked', !!margin.ready && !!margin.blocked);
    const marginSummary = $('marginSummary');
    if (marginSummary) marginSummary.textContent = !margin.ready ? t('detecting_margin') : `${ratio} / ${threshold} · ${margin.blocked ? t('opening_blocked') : t('opening_allowed')}`;
    $('mineSummary').textContent = mine;
    const leaders = Object.keys(margin.leader_margins || {});
    $('leaderSummary').textContent = leaders.length ? `${leaders.length} ${language === 'en' ? 'source(s)' : '个来源'}` : '—';
    const ratios = Object.values(margin.ratios || {});
    $('ratioSummary').textContent = ratios.length ? `${ratios.map((v) => `${(Number(v) * 100).toFixed(3)}%`).join(' / ')}` : '—';
  }

  function renderLogs(logs) {
    logs = Array.isArray(logs) ? logs : [];
    const text = logs.join('\n');
    const element = $('logsBody');
    const shouldStick = element.scrollTop + element.clientHeight >= element.scrollHeight - 40;
    element.textContent = text || t('empty_logs');
    if (shouldStick || logs.length !== lastLogLength) element.scrollTop = element.scrollHeight;
    lastLogLength = logs.length;
  }

  function renderPositionTicker(symbols) {
    const track = $('positionTickerTrack');
    if (!track) return;
    const values = Array.isArray(symbols)
      ? symbols.map((symbol) => String(symbol || '').replace(/USDT$/i, '').trim()).filter(Boolean)
      : [];
    if (!values.length) {
      track.textContent = '—';
      track.classList.add('empty');
      return;
    }
    const text = values.join('  ·  ');
    // Duplicate the run so the right-to-left marquee has no blank gap when it
    // loops. The ticker is kept compact so it fits below the position count.
    track.innerHTML = `<span>${esc(text)}</span><span aria-hidden="true">${esc(text)}</span>`;
    track.classList.remove('empty');
  }

  function renderState(data) {
    state = data || state;
    if (!state) return;
    language = state.language || language;
    applyTheme(state.theme || 'light');
    const running = !!state.running;
    $('monitorChip').textContent = running ? t('monitoring') : (state.status_error ? t('start_failed') : t('idle'));
    $('monitorChip').className = `status-chip ${state.status_error ? 'error' : (running ? 'running' : 'idle')}`;
    $('pollText').textContent = `${language === 'en' ? 'Poll' : '轮询'}：${state.poll_seconds || 3} s · ${state.source_count || 0} × 3 s`;
    const statusText = String(state.status || '');
    const isInitialReady = !running && !state.status_error && statusText.indexOf('就绪：点击“开始监控”') === 0;
    $('statusLine').textContent = isInitialReady ? '' : statusText;
    $('statusLine').classList.toggle('hidden', isInitialReady || !statusText);
    $('statusLine').classList.toggle('error', !!state.status_error);
    $('metricPositions').textContent = String(state.position_count || 0);
    const followToggleBtn = $('followToggleBtn');
    followToggleBtn.className = `btn ${running ? 'btn-danger' : 'btn-primary'}`;
    $('followToggleIcon').textContent = running ? '■' : '▶';
    $('followToggleLabel').textContent = running ? t('stop_follow') : t('start_follow');
    $('addSourceBtn').disabled = running;
    $('sourceUrl').disabled = running;
    $('sourceNote').disabled = running;
    $('exportBtn').disabled = false;
    renderSources(state);
    renderSettings(state.settings);
    renderMargin(state.margin, state.settings);
    renderOperations(state.operations);
    renderLogs(state.logs);
    renderPositionTicker(state.position_symbols);
  }

  async function refresh() {
    try {
      const result = await callApi('get_state');
      if (result && result.running !== undefined) renderState(result);
    } catch (error) {
      // The initial page can paint before pywebviewready.  Do not overwrite a
      // useful state message on transient bridge startup errors.
      if (!state) {
        $('statusLine').textContent = '正在连接本地 Python 后端…';
        $('statusLine').classList.remove('hidden');
      }
    }
  }

  function settingsFromDom() {
    const entry = document.querySelector('[data-entry-mode].active');
    const amount = document.querySelector('[data-amount-mode].active');
    return {
      entry_mode: entry ? entry.dataset.entryMode : 'auto',
      auto_callback_threshold_pct: $('autoThreshold').value,
      open_amount_mode: amount ? amount.dataset.amountMode : 'ratio',
      fixed_open_notional: $('fixedNotional').value,
      ratio_multiplier: $('ratioMultiplier').value,
      trailing_tp_enabled: $('trailingEnabled').checked,
      trailing_activation_pct: $('trailingActivation').value,
      trailing_callback_rate: $('trailingCallback').value,
      btc_eth_trailing_activation_pct: $('btcActivation').value,
      btc_eth_trailing_callback_rate: $('btcCallback').value,
      margin_threshold_pct: $('marginThreshold').value,
    };
  }

  function scheduleSettingsUpdate() {
    clearTimeout(settingsTimer);
    settingsTimer = setTimeout(async () => {
      const result = await callApi('update_settings', settingsFromDom());
      if (result && result.settings) renderSettings(result.settings, true);
      if (result && result.ok === false) showToast(result.error || t('update_failed'), true);
      await refresh();
    }, 320);
  }

  async function startMonitor() {
    const result = await callApi('start_monitor');
    if (result && result.needs_credentials) {
      openModal('credentialsModal');
      showToast(language === 'en' ? 'Credentials are required before monitoring starts' : '开始监控前需要填写凭证', true);
      return;
    }
    if (!result || !result.ok) {
      showToast((result && result.error) || t('start_failed'), true);
      await refresh();
      return;
    }
    closeModal();
    showToast(t('monitoring'));
    await refresh();
  }

  async function toggleMonitor() {
    if (state && state.running) {
      const result = await callApi('stop_monitor');
      if (result && result.ok) await refresh();
      else showToast((result && result.error) || t('update_failed'), true);
      return;
    }
    await startMonitor();
  }

  function bindEvents() {
    $('windowMinimizeBtn').addEventListener('click', async () => {
      const result = await callApi('window_minimize');
      if (result && result.ok === false) showToast(result.error || t('update_failed'), true);
    });
    $('windowMaximizeBtn').addEventListener('click', async () => {
      const result = await callApi('window_toggle_maximize');
      if (result && result.ok) {
        windowMaximized = !!result.maximized;
        updateWindowControls();
      } else if (result && result.error) {
        showToast(result.error, true);
      }
    });
    $('windowCloseBtn').addEventListener('click', async () => {
      const result = await callApi('window_close');
      if (result && result.ok === false) showToast(result.error || t('update_failed'), true);
    });
    $('themeBtn').addEventListener('click', async () => {
      const next = document.body.dataset.theme === 'light' ? 'dark' : 'light';
      applyTheme(next);
      const result = await callApi('set_theme', next);
      if (!result || !result.ok) showToast((result && result.error) || t('update_failed'), true);
    });
    $('languageBtn').addEventListener('click', () => $('languageMenu').classList.toggle('hidden'));
    document.addEventListener('click', (event) => {
      if (!$('languageMenu').contains(event.target) && event.target !== $('languageBtn')) $('languageMenu').classList.add('hidden');
    });
    $('languageMenu').addEventListener('click', async (event) => {
      const button = event.target.closest('[data-language]');
      if (!button) return;
      const result = await callApi('set_language', button.dataset.language);
      if (result && result.ok) { language = button.dataset.language; $('languageMenu').classList.add('hidden'); applyLanguage(); await refresh(); }
    });
    $('followToggleBtn').addEventListener('click', toggleMonitor);
    $('leverageBtn').addEventListener('click', openLeverageModal);
    $('confirmStartBtn').addEventListener('click', startMonitor);
    $('applyLeverageBtn').addEventListener('click', applyLeverageSettings);
    $('exportBtn').addEventListener('click', async () => { const result = await callApi('export_xlsx'); if (result && result.ok) showToast(`${t('export_ok')}：${result.path}`); else showToast((result && result.error) || t('update_failed'), true); });
    $('addSourceBtn').addEventListener('click', async () => {
      const result = await callApi('add_source', $('sourceUrl').value, $('sourceNote').value);
      if (result && result.ok) { $('sourceUrl').value = ''; $('sourceNote').value = ''; showToast(t('add_ok')); await refresh(); }
      else showToast((result && result.error) || t('update_failed'), true);
    });
    ['sourceUrl', 'sourceNote'].forEach((id) => $(id).addEventListener('keydown', (event) => { if (event.key === 'Enter') $('addSourceBtn').click(); }));
    document.querySelectorAll('[data-entry-mode]').forEach((button) => button.addEventListener('click', () => { document.querySelectorAll('[data-entry-mode]').forEach((item) => item.classList.remove('active')); button.classList.add('active'); scheduleSettingsUpdate(); }));
    document.querySelectorAll('[data-amount-mode]').forEach((button) => button.addEventListener('click', () => { document.querySelectorAll('[data-amount-mode]').forEach((item) => item.classList.remove('active')); button.classList.add('active'); scheduleSettingsUpdate(); }));
    ['autoThreshold', 'ratioMultiplier', 'fixedNotional', 'trailingActivation', 'trailingCallback', 'btcActivation', 'btcCallback', 'marginThreshold'].forEach((id) => $(id).addEventListener('input', scheduleSettingsUpdate));
    $('trailingEnabled').addEventListener('change', scheduleSettingsUpdate);
    document.querySelectorAll('[data-tab]').forEach((button) => button.addEventListener('click', () => {
      document.querySelectorAll('[data-tab]').forEach((item) => item.classList.toggle('active', item === button));
      document.querySelectorAll('.tab-view').forEach((view) => view.classList.toggle('active', view.id === `${button.dataset.tab}View`));
      $('exportBtn').classList.toggle('hidden', button.dataset.tab !== 'signals');
    }));
    document.querySelectorAll('[data-close-modal]').forEach((button) => button.addEventListener('click', closeModal));
    $('saveCredentialsBtn').addEventListener('click', async () => {
      const result = await callApi('save_credentials', $('apiKeyInput').value, $('secretInput').value, $('telegramInput').value);
      if (!result || !result.ok) { showToast((result && result.error) || t('update_failed'), true); return; }
      $('apiKeyInput').value = ''; $('secretInput').value = ''; $('telegramInput').value = '';
      await startMonitor();
    });
  }

  async function initialize() {
    try {
      const result = await callApi('get_bootstrap');
      state = result;
      language = result.language || 'zh_CN';
      if (result.logo_data_uri) $('logo').src = result.logo_data_uri;
      const options = result.language_options || [{ value: 'zh_CN', label: '简体中文' }, { value: 'zh_TW', label: '繁體中文' }, { value: 'en', label: 'English' }];
      $('languageMenu').innerHTML = options.map((option) => `<button data-language="${esc(option.value)}">${esc(option.label)}</button>`).join('');
      applyLanguage();
      renderState(result);
      bindEvents();
      refreshTimer = setInterval(refresh, 700);
    } catch (error) {
      $('statusLine').textContent = `WebView 初始化失败：${error && error.message ? error.message : error}`;
      $('statusLine').classList.add('error');
    }
  }

  // pywebview exposes the API only after its bridge is ready.  The fallback
  // timeout also makes local browser-based UI inspection less surprising.
  window.addEventListener('pywebviewready', initialize, { once: true });
  setTimeout(() => { if (!state) initialize(); }, 1200);
})();
