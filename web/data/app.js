(() => {
  "use strict";

  const BINANCE_BASE = "https://fapi.binance.com";
  const USE_NATIVE_CHARTS = true;
  const EXCHANGE_INFO_URL = `${BINANCE_BASE}/fapi/v1/exchangeInfo`;
  const TICKER_URL = `${BINANCE_BASE}/fapi/v1/ticker/24hr`;
  const BINANCE_TV_SYMBOL_PREFIX = "BINANCE:";
  // Binance can expose a human-readable Chinese contract code while
  // TradingView lists the same perpetual under its Latin ticker.
  const BINANCE_TV_SYMBOL_ALIASES = Object.freeze({
    "牛来USDT": "NIULAIUSDT",
  });
  const TV_WIDGET_SRC = "https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js";
  const STORAGE_KEY = "lime-contract-radar:v1";
  const TOOLBAR_POSITION_KEY = "lime-contract-radar:toolbar-position:v3";
  const RANK_REFRESH_SECONDS = 30;
  const MAX_WATCHLIST = 8;
  // TradingView 每个 Widget 都会创建自己的 iframe 和历史数据连接。
  // 全历史 1 分钟图的请求量很大，降低并发可以避免首屏把浏览器和
  // TradingView 的连接池一次性打满；队列仍会继续初始化所有卡片。
  const WIDGET_BATCH_SIZE = 2;
  const WIDGET_BATCH_DELAY = 250;
  const DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"];
  const RANK_INTERVALS = ["1", "3", "5", "15", "D"];
  const INTERVALS = ["1", "3", "5", "15", "30", "60", "240", "D"];
  const DEFAULT_MULTI_INTERVALS = {
    6: ["1", "5", "15", "60", "240", "D"],
  };
  let nextWatchId = 0;

  function createWatchItem(symbol, interval = "15") {
    return { id: String(++nextWatchId), symbol, interval };
  }

  const state = {
    activeView: "overview",
    rankingSide: "gainers",
    interval: "1",
    rankIntervals: {},
    autoRefresh: true,
    locked: false,
    rankings: { gainers: [], losers: [] },
    latestRankings: null,
    pendingRankings: null,
    eligibleSymbols: [],
    detailSymbol: "BTCUSDT",
    multiLayout: 6,
    multiIntervals: {
      6: [...DEFAULT_MULTI_INTERVALS[6]],
    },
    multiIndicators: "none",
    watchlist: DEFAULT_SYMBOLS.map((symbol) => createWatchItem(symbol)),
    countdown: RANK_REFRESH_SECONDS,
    loading: false,
    lastUpdated: null,
  };

  const symbolMeta = new Map();
  const widgetTokens = { overview: 0, multi: 0, watch: 0 };
  const viewReady = { overview: false, multi: false, watch: false };
  const MAX_CACHED_WIDGETS = 24;
  let cacheSequence = 0;
  let exchangeInfoPromise = null;

  const $ = (id) => document.getElementById(id);

  // Data 页与官网、Live 共用同一套语言键和导航顺序。
  const GLOBAL_LANG_LIST = [
    ["en", "English"], ["zh", "简体中文"], ["zh-TW", "繁體中文"], ["es", "Español"],
    ["pt-BR", "Português"], ["fr", "Français"], ["de", "Deutsch"], ["ja", "日本語"],
    ["ko", "한국어"], ["ru", "Русский"], ["ar", "العربية"], ["hi", "हिन्दी"],
    ["tr", "Türkçe"], ["id", "Bahasa Indonesia"], ["vi", "Tiếng Việt"], ["it", "Italiano"],
    ["th", "ไทย"], ["nl", "Nederlands"],
  ];
  const SITE_NAV_COPY = {
    en: { home: "Home", live: "Live", ecosystem: "Web3 Ecosystem", data: "TradingData", cloud: "Cloud", business: "Business", token: "$LIME", trust: "Trust principles" },
    zh: { home: "首页", live: "Live", ecosystem: "Web3 生态", data: "指标数据", cloud: "Cloud", business: "Business", token: "$LIME", trust: "可信原则" },
    "zh-TW": { home: "首頁", live: "Live", ecosystem: "Web3 生態", data: "指標數據", cloud: "Cloud", business: "Business", token: "$LIME", trust: "可信原則" },
  };

  function detectGlobalLanguage() {
    let saved = "";
    try { saved = window.localStorage.getItem("lime-lang") || ""; } catch (_) {}
    if (GLOBAL_LANG_LIST.some(([code]) => code === saved)) return saved;
    const browser = String(navigator.languages?.[0] || navigator.language || "en").toLowerCase();
    const exact = GLOBAL_LANG_LIST.find(([code]) => browser === code.toLowerCase());
    if (exact) return exact[0];
    if (browser.startsWith("zh-tw") || browser.startsWith("zh-hk") || browser.startsWith("zh-mo")) return "zh-TW";
    if (browser.startsWith("zh")) return "zh";
    const prefix = GLOBAL_LANG_LIST.find(([code]) => browser.startsWith(code.split("-")[0].toLowerCase()));
    return prefix ? prefix[0] : "en";
  }

  function isChartCard(element) {
    return element instanceof HTMLElement && element.matches(".chart-card, .multi-card, .watch-card");
  }

  function getChartCacheRoot() {
    return $("chart-cache");
  }

  function trimChartCache() {
    const cache = getChartCacheRoot();
    if (!cache) return;
    while (cache.children.length > MAX_CACHED_WIDGETS) {
      cache.firstElementChild?.remove();
    }
  }

  function parkChartCard(card) {
    const cache = getChartCacheRoot();
    if (!cache || !isChartCard(card)) {
      card.remove();
      return;
    }

    cache.appendChild(card);
    card.classList.add("is-cached");
    card.dataset.cacheSequence = String(++cacheSequence);
    trimChartCache();
  }

  function replaceGridContents(container, ...children) {
    [...container.children].forEach((child) => {
      if (isChartCard(child)) {
        parkChartCard(child);
      } else {
        child.remove();
      }
    });
    container.append(...children);
  }

  function getCachedCardByKey(selector, key) {
    const cache = getChartCacheRoot();
    if (!cache) return null;
    return [...cache.querySelectorAll(selector)].find((card) => card.dataset.slotKey === key) || null;
  }

  function updateSiteBranding() {
    const globalLanguage = detectGlobalLanguage();
    const isChinese = globalLanguage === "zh" || globalLanguage === "zh-TW";
    const isTraditional = globalLanguage === "zh-TW";
    const navCopy = SITE_NAV_COPY[globalLanguage] || SITE_NAV_COPY.en;
    const name = isChinese ? (isTraditional ? "指標數據" : "指标数据") : "TradingData";
    const homeLabel = isChinese ? (isTraditional ? "返回 LimeFinance 官網" : "返回 LimeFinance 官网") : "Back to LimeFinance";
    const nameElement = $("product-name");
    if (nameElement) {
      nameElement.textContent = name;
      nameElement.lang = isChinese ? (isTraditional ? "zh-TW" : "zh-CN") : "en";
    }
    const homeLink = $("site-home-link");
    if (homeLink) {
      homeLink.title = homeLabel;
      homeLink.setAttribute("aria-label", homeLabel);
    }
    const languageCurrent = $("data-language-current");
    if (languageCurrent) languageCurrent.textContent = GLOBAL_LANG_LIST.find(([code]) => code === globalLanguage)?.[1] || "English";
    document.querySelectorAll("#data-language-menu [data-lang]").forEach((option) => {
      const active = option.dataset.lang === globalLanguage;
      option.classList.toggle("active", active);
      option.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll("[data-site-nav]").forEach((element) => {
      const label = navCopy[element.dataset.siteNav];
      if (label) element.textContent = label;
    });
    document.title = `${name} | LimeFinance`;
  }

  function bindSiteNavigation() {
    const languageSwitch = $("data-language-switch");
    const languageToggle = $("data-language-toggle");
    const languageMenu = $("data-language-menu");
    const closeLanguageMenu = () => {
      if (!languageSwitch || !languageToggle || !languageMenu) return;
      languageSwitch.classList.remove("open");
      languageToggle.setAttribute("aria-expanded", "false");
      languageMenu.hidden = true;
    };

    if (languageSwitch && languageToggle && languageMenu) {
      languageToggle.addEventListener("click", () => {
        const open = !languageMenu.hidden;
        languageSwitch.classList.toggle("open", !open);
        languageToggle.setAttribute("aria-expanded", String(!open));
        languageMenu.hidden = open;
      });
      languageMenu.querySelectorAll("[data-lang]").forEach((option) => option.addEventListener("click", () => {
        try { window.localStorage.setItem("lime-lang", option.dataset.lang); } catch (_) {}
        updateSiteBranding();
        closeLanguageMenu();
      }));
      document.addEventListener("click", (event) => {
        if (!languageSwitch.contains(event.target)) closeLanguageMenu();
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") closeLanguageMenu();
      });
    }

    const mobileToggle = $("data-mobile-toggle");
    const mobilePanel = $("data-mobile-panel");
    if (mobileToggle && mobilePanel) {
      const closeMobileMenu = () => {
        mobilePanel.classList.remove("open");
        mobileToggle.setAttribute("aria-expanded", "false");
      };
      mobileToggle.addEventListener("click", () => {
        const open = mobilePanel.classList.toggle("open");
        mobileToggle.setAttribute("aria-expanded", String(open));
      });
      mobilePanel.querySelectorAll("a").forEach((link) => link.addEventListener("click", closeMobileMenu));
    }
  }

  function numberOrZero(value) {
    const number = Number(value);
    return Number.isFinite(number) ? number : 0;
  }

  function formatPct(value) {
    const number = numberOrZero(value);
    if (number === 0) return "0.00%";
    return `${number > 0 ? "+" : ""}${number.toFixed(2)}%`;
  }

  function formatPrice(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return "—";

    const digits = Math.abs(number) >= 1000 ? 2 : Math.abs(number) >= 1 ? 4 : 6;
    return number.toLocaleString("en-US", {
      maximumFractionDigits: digits,
      minimumFractionDigits: digits,
    });
  }

  function formatCompact(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return "—";
    return new Intl.NumberFormat("en-US", {
      notation: "compact",
      maximumFractionDigits: 1,
    }).format(number);
  }

  function formatTime(timestamp) {
    if (!timestamp) return "等待首个快照";
    return new Date(timestamp).toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
      timeZone: "Asia/Shanghai",
    });
  }

  function formatInterval(interval) {
    const labels = {
      "1": "1m",
      "3": "3m",
      "5": "5m",
      "15": "15m",
      "30": "30m",
      "60": "1h",
      "240": "4h",
      D: "1D",
    };
    return labels[interval] || interval;
  }

  function formatRankInterval(interval) {
    return interval === "D" ? "1d" : formatInterval(interval);
  }

  const INDICATOR_PRESETS = Object.freeze({
    none: [],
    trend: ["MASimple@tv-basicstudies"],
    ema: ["MAExp@tv-basicstudies"],
    bollinger: ["BB@tv-basicstudies"],
    rsi: ["RSI@tv-basicstudies"],
    macd: ["MACD@tv-basicstudies"],
    stochastic: ["Stochastic@tv-basicstudies"],
    atr: ["ATR@tv-basicstudies"],
    momentum: ["RSI@tv-basicstudies", "MACD@tv-basicstudies"],
    trendRsi: ["MAExp@tv-basicstudies", "RSI@tv-basicstudies"],
    bollingerRsi: ["BB@tv-basicstudies", "RSI@tv-basicstudies"],
  });

  function getStudies() {
    return [...(INDICATOR_PRESETS[state.multiIndicators] || [])];
  }

  function getWidgetKey(symbol, interval, studies = []) {
    return `${symbol}|${interval}|${studies.join(",")}`;
  }

  function getTradingViewSymbol(symbol) {
    const normalized = String(symbol).toUpperCase();
    return BINANCE_TV_SYMBOL_ALIASES[normalized] || normalized;
  }

  function getWidgetConfig(symbol, interval, studies, hostWidth = 600) {
    // Reserve roughly 20% of the plot for future bars. The price axis uses
    // about 70px; TradingView expresses the right margin in bar units.
    const barSpacing = 3;
    const plotWidth = Math.max(120, hostWidth - 70);
    return {
      autosize: true,
      symbol: `${BINANCE_TV_SYMBOL_PREFIX}${getTradingViewSymbol(symbol)}.P`,
      interval,
      // Let the widget anchor its initial viewport to the latest bar.
      // An all-history range object produced a viewport dominated by blank space.
      overrides: {
        "timeScale.barSpacing": barSpacing,
        "timeScale.rightOffset": Math.round(plotWidth * 0.2 / barSpacing),
      },
      timezone: "Asia/Shanghai",
      theme: "dark",
      style: "1",
      locale: "zh_CN",
      enable_publishing: false,
      allow_symbol_change: false,
      hide_top_toolbar: true,
      hide_side_toolbar: true,
      hide_legend: false,
      hide_volume: false,
      withdateranges: false,
      save_image: false,
      calendar: false,
      details: false,
      hotlist: false,
      studies,
    };
  }

  function setConnectionStatus(message, kind = "loading") {
    const dot = $("connection-dot");
    const status = $("connection-status");
    if (dot) dot.className = `state-dot is-${kind}`;
    if (status) status.textContent = message;
  }

  function setRankingStatus(message) {
    const status = $("ranking-status");
    if (status) status.textContent = message;
  }

  function updateLastUpdated() {
    const lastUpdated = $("last-updated");
    if (lastUpdated) {
      lastUpdated.textContent = state.lastUpdated ? `快照 ${formatTime(state.lastUpdated)}` : "等待首个快照";
    }
  }

  function updateCountdown() {
    const countdown = $("countdown");
    if (countdown) countdown.textContent = String(Math.max(0, state.countdown));
  }

  function showToast(message, type = "info") {
    const region = $("toast-region");
    if (!region) return;

    const toast = document.createElement("div");
    toast.className = `toast${type === "error" ? " is-error" : type === "success" ? " is-success" : ""}`;
    toast.textContent = message;
    region.appendChild(toast);

    window.setTimeout(() => {
      toast.remove();
    }, 4600);
  }

  function wait(milliseconds) {
    return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
  }

  async function fetchJson(url, timeoutMs = 12000) {
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);

    try {
      const response = await fetch(url, {
        cache: "no-store",
        signal: controller.signal,
      });

      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }

      return await response.json();
    } catch (error) {
      if (error && error.name === "AbortError") {
        throw new Error("请求超时，请检查网络或币安访问状态");
      }
      throw error;
    } finally {
      window.clearTimeout(timeoutId);
    }
  }

  function loadPreferences() {
    try {
      const saved = JSON.parse(window.localStorage.getItem(window.LimeAccount?.storageKey || STORAGE_KEY) || "null");
      if (!saved || typeof saved !== "object") return;
      state.pinePreferences = saved.pinePreferences;

      // A previous version used 15m as the first-visit default. Only restore
      // a global interval when the current version explicitly saved it.
      if (saved.intervalExplicit === true && INTERVALS.includes(String(saved.interval))) {
        state.interval = String(saved.interval);
      }
      if (saved.rankIntervals && typeof saved.rankIntervals === "object" && !Array.isArray(saved.rankIntervals)) {
        Object.entries(saved.rankIntervals).forEach(([symbol, interval]) => {
          const normalizedSymbol = String(symbol).toUpperCase();
          const normalizedInterval = String(interval);
          if (normalizedSymbol && RANK_INTERVALS.includes(normalizedInterval)) {
            state.rankIntervals[normalizedSymbol] = normalizedInterval;
          }
        });
      }
      if (["gainers", "losers"].includes(saved.rankingSide)) state.rankingSide = saved.rankingSide;
      // The multi-timeframe workspace is intentionally fixed to six charts.
      // Ignore the old four-chart preference when migrating local storage.
      state.multiLayout = 6;
      if (Object.hasOwn(INDICATOR_PRESETS, saved.multiIndicators)) {
        state.multiIndicators = saved.multiIndicators;
      }
      if (saved.detailSymbol && typeof saved.detailSymbol === "string") {
        state.detailSymbol = saved.detailSymbol.toUpperCase();
      }

      if (saved.multiIntervals && typeof saved.multiIntervals === "object") {
        const candidate = saved.multiIntervals[6];
        if (Array.isArray(candidate) && candidate.length >= 6) {
          state.multiIntervals[6] = candidate
            .slice(0, 6)
            .map(String)
            .map((interval) => (INTERVALS.includes(interval) ? interval : "15"));
        }
      }

      if (Array.isArray(saved.watchlist)) {
        const restored = saved.watchlist
          .filter((item) => item && typeof item.symbol === "string")
          .slice(0, MAX_WATCHLIST)
          .map((item) => createWatchItem(
            item.symbol.toUpperCase(),
            INTERVALS.includes(String(item.interval)) ? String(item.interval) : "15",
          ));
        state.watchlist = restored;
      }
    } catch (error) {
      console.warn("无法读取本地看盘偏好：", error);
    }
  }

  function savePreferences() {
    try {
      window.localStorage.setItem(
        window.LimeAccount?.storageKey || STORAGE_KEY,
        JSON.stringify({
          interval: state.interval,
          intervalExplicit: true,
          rankIntervals: state.rankIntervals,
          rankingSide: state.rankingSide,
          detailSymbol: state.detailSymbol,
          multiLayout: state.multiLayout,
          multiLayoutExplicit: true,
          multiIntervals: state.multiIntervals,
          multiIndicators: state.multiIndicators,
          watchlist: state.watchlist,
          pinePreferences: state.pinePreferences,
        }),
      );
      const key = window.LimeAccount?.storageKey || STORAGE_KEY;
      window.dispatchEvent(new CustomEvent("lime-preferences-saved", {
        detail: { key, value: window.localStorage.getItem(key) },
      }));
    } catch (error) {
      console.warn("无法保存本地看盘偏好：", error);
    }
  }

  async function loadExchangeInfo() {
    if (exchangeInfoPromise) return exchangeInfoPromise;

    exchangeInfoPromise = fetchJson(EXCHANGE_INFO_URL).then((data) => {
      const symbols = Array.isArray(data && data.symbols) ? data.symbols : [];
      const baseCandidates = symbols.filter(
        (item) =>
          item &&
          item.status === "TRADING" &&
          item.contractType === "PERPETUAL" &&
          item.quoteAsset === "USDT" &&
          typeof item.symbol === "string",
      );

      const underlyingCandidates = baseCandidates.filter(
        (item) => !item.underlyingType || item.underlyingType === "COIN",
      );
      // Keep the source strict: only Binance USDⓈ-M USDT crypto perpetuals
      // from exchangeInfo may enter rankings, selectors, or Widget configs.
      const eligible = underlyingCandidates;

      symbolMeta.clear();
      eligible.forEach((item) => symbolMeta.set(item.symbol, item));
      state.eligibleSymbols = eligible.map((item) => item.symbol).sort((a, b) => a.localeCompare(b));

      if (state.eligibleSymbols.length && !state.eligibleSymbols.includes(state.detailSymbol)) {
        state.detailSymbol = state.eligibleSymbols[0];
      }
      const eligibleSet = new Set(state.eligibleSymbols);
      state.watchlist = state.watchlist.filter((item) => eligibleSet.has(item.symbol));
      state.rankIntervals = Object.fromEntries(
        Object.entries(state.rankIntervals).filter(([symbol]) => eligibleSet.has(symbol)),
      );
      savePreferences();

      return state.eligibleSymbols;
    });

    try {
      return await exchangeInfoPromise;
    } catch (error) {
      exchangeInfoPromise = null;
      throw error;
    }
  }

  async function loadTickerSnapshot() {
    const rows = await fetchJson(TICKER_URL);
    if (!Array.isArray(rows)) throw new Error("币安返回的行情格式异常");

    const eligibleSet = new Set(state.eligibleSymbols);
    const normalized = rows
      .filter((item) => eligibleSet.has(item && item.symbol))
      .map((item) => ({
        symbol: item.symbol,
        changePct: Number(item.priceChangePercent),
        lastPrice: Number(item.lastPrice),
        quoteVolume: Number(item.quoteVolume),
        count: Number(item.count),
        highPrice: Number(item.highPrice),
        lowPrice: Number(item.lowPrice),
      }))
      .filter((item) => Number.isFinite(item.changePct));

    const byGainers = [...normalized].sort((left, right) => {
      return (
        right.changePct - left.changePct ||
        numberOrZero(right.quoteVolume) - numberOrZero(left.quoteVolume) ||
        left.symbol.localeCompare(right.symbol)
      );
    });

    const byLosers = [...normalized].sort((left, right) => {
      return (
        left.changePct - right.changePct ||
        numberOrZero(right.quoteVolume) - numberOrZero(left.quoteVolume) ||
        left.symbol.localeCompare(right.symbol)
      );
    });

    return {
      gainers: byGainers.filter((item) => item.changePct > 0).slice(0, 20),
      losers: byLosers.filter((item) => item.changePct < 0).slice(0, 20),
    };
  }

  async function refreshRankings({ force = false } = {}) {
    if (state.locked) return;
    if (state.loading && !force) return;
    if (state.loading) return;

    state.loading = true;
    setConnectionStatus("正在刷新币安榜单", "loading");
    setRankingStatus("正在读取 USDT 永续合约快照…");

    try {
      if (!state.eligibleSymbols.length) await loadExchangeInfo();
      const snapshot = await loadTickerSnapshot();
      state.latestRankings = snapshot;
      state.lastUpdated = Date.now();
      state.countdown = RANK_REFRESH_SECONDS;

      if (state.locked) {
        state.pendingRankings = snapshot;
        setRankingStatus("榜单已锁定 · 新快照待应用");
      } else {
        state.rankings = snapshot;
        state.pendingRankings = null;
        renderOverview();
        setRankingStatus(`已更新 ${formatTime(state.lastUpdated)} · 30s 后刷新`);
      }

      updateLastUpdated();
      updateCountdown();
      setConnectionStatus("币安行情在线", "online");
    } catch (error) {
      console.error("榜单刷新失败：", error);
      state.countdown = RANK_REFRESH_SECONDS;
      updateCountdown();
      setConnectionStatus("币安行情连接失败", "error");
      setRankingStatus("更新失败 · 保留上一份快照");
      showToast(`榜单刷新失败：${error.message || "未知网络错误"}`, "error");
    } finally {
      state.loading = false;
    }
  }

  function getSymbolChoices() {
    const allowed = new Set(state.eligibleSymbols);
    if (!allowed.size) return [];

    const ranked = [...state.rankings.gainers, ...state.rankings.losers].map((item) => item.symbol);
    const all = [...ranked, ...state.eligibleSymbols, state.detailSymbol, ...state.watchlist.map((item) => item.symbol)];
    return [...new Set(all.filter((symbol) => allowed.has(symbol)))];
  }

  function getRankInterval(symbol) {
    const candidate = state.rankIntervals[symbol];
    return RANK_INTERVALS.includes(candidate) ? candidate : state.interval;
  }

  function setRankInterval(symbol, interval) {
    if (!RANK_INTERVALS.includes(interval)) return;

    if (interval === state.interval) {
      delete state.rankIntervals[symbol];
    } else {
      state.rankIntervals[symbol] = interval;
    }
    savePreferences();
    renderOverview();
  }

  function closeSymbolSearch() {
    const input = $("multi-symbol");
    const results = $("multi-symbol-results");
    const toggle = $("multi-symbol-search-toggle");
    if (!input || !results) return;
    results.hidden = true;
    input.setAttribute("aria-expanded", "false");
    if (toggle) toggle.setAttribute("aria-expanded", "false");
  }

  function normalizeSymbolQuery(value) {
    return String(value || "").trim().toUpperCase().replace(/\.P$/, "");
  }

  function selectMultiSymbol(symbol) {
    if (!state.eligibleSymbols.includes(symbol)) return;
    state.detailSymbol = symbol;
    const input = $("multi-symbol");
    if (input) input.value = symbol;
    closeSymbolSearch();
    savePreferences();
    renderMultiView();
  }

  function renderSymbolSearchResults(query = "") {
    const input = $("multi-symbol");
    const results = $("multi-symbol-results");
    if (!input || !results) return;

    const normalizedQuery = normalizeSymbolQuery(query);
    const matches = getSymbolChoices()
      .filter((symbol) => !normalizedQuery || symbol.toUpperCase().includes(normalizedQuery))
      .slice(0, 14);

    results.replaceChildren();
    if (!matches.length) {
      const empty = document.createElement("div");
      empty.className = "symbol-search-empty";
      empty.textContent = "没有匹配的币安合约";
      empty.setAttribute("role", "option");
      results.appendChild(empty);
    } else {
      matches.forEach((symbol) => {
        const option = document.createElement("button");
        option.type = "button";
        option.className = "symbol-search-option";
        option.dataset.symbol = symbol;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", String(symbol === state.detailSymbol));
        option.textContent = `${symbol}.P`;
        option.addEventListener("mousedown", (event) => event.preventDefault());
        option.addEventListener("click", () => selectMultiSymbol(symbol));
        results.appendChild(option);
      });
    }

    results.hidden = false;
    input.setAttribute("aria-expanded", "true");
    const toggle = $("multi-symbol-search-toggle");
    if (toggle) toggle.setAttribute("aria-expanded", "true");
  }

  function handleMultiSymbolInput(event) {
    const value = normalizeSymbolQuery(event.target.value);
    renderSymbolSearchResults(value);
    if (state.eligibleSymbols.includes(value)) selectMultiSymbol(value);
  }

  function handleMultiSymbolKeydown(event) {
    if (event.key === "Escape") {
      closeSymbolSearch();
      event.target.value = state.detailSymbol;
      return;
    }
    if (event.key !== "Enter") return;

    event.preventDefault();
    const value = normalizeSymbolQuery(event.target.value);
    const exact = state.eligibleSymbols.find((symbol) => symbol === value);
    const firstMatch = $("multi-symbol-results")?.querySelector("[data-symbol]")?.dataset.symbol;
    selectMultiSymbol(exact || firstMatch || state.detailSymbol);
  }

  function appendOptions(select, options, selectedValue) {
    const fragment = document.createDocumentFragment();
    options.forEach((optionValue) => {
      const option = document.createElement("option");
      option.value = optionValue;
      option.textContent = optionValue;
      fragment.appendChild(option);
    });
    select.replaceChildren(fragment);
    if (options.includes(selectedValue)) {
      select.value = selectedValue;
    } else if (options.length) {
      select.value = options[0];
    }
  }

  function appendIntervalOptions(select, selectedValue, className = "") {
    const fragment = document.createDocumentFragment();
    INTERVALS.forEach((interval) => {
      const option = document.createElement("option");
      option.value = interval;
      option.textContent = formatInterval(interval);
      fragment.appendChild(option);
    });
    select.replaceChildren(fragment);
    if (className) select.className = className;
    select.value = INTERVALS.includes(selectedValue) ? selectedValue : "15";
  }

  function createRankCard(item, side, rank) {
    const card = document.createElement("article");
    card.className = "chart-card";
    card.dataset.symbol = item.symbol;
    card.dataset.interval = getRankInterval(item.symbol);

    const header = document.createElement("header");
    header.className = "card-header";

    const titleLine = document.createElement("div");
    titleLine.className = "card-title-line";

    const badge = document.createElement("span");
    badge.className = "rank-badge";
    badge.dataset.role = "rank";
    titleLine.appendChild(badge);

    const symbol = document.createElement("span");
    symbol.className = "card-symbol";
    symbol.dataset.role = "symbol";
    titleLine.appendChild(symbol);

    const focusButton = document.createElement("button");
    focusButton.type = "button";
    focusButton.className = "card-action";
    focusButton.textContent = "多周期";
    focusButton.title = "在单币多周期视图打开";
    focusButton.addEventListener("click", (event) => {
      event.stopPropagation();
      openMultiView(item.symbol);
    });
    titleLine.appendChild(focusButton);

    const intervalGroup = document.createElement("div");
    intervalGroup.className = "rank-intervals";
    intervalGroup.dataset.role = "rank-intervals";
    intervalGroup.setAttribute("role", "group");
    intervalGroup.setAttribute("aria-label", `${item.symbol} 快速切换周期`);
    RANK_INTERVALS.forEach((interval) => {
      const intervalButton = document.createElement("button");
      intervalButton.type = "button";
      intervalButton.className = "rank-interval-button";
      intervalButton.dataset.role = "rank-interval";
      intervalButton.dataset.rankInterval = interval;
      intervalButton.textContent = formatRankInterval(interval);
      intervalButton.title = `切换到 ${formatRankInterval(interval)}`;
      intervalButton.addEventListener("click", (event) => {
        event.stopPropagation();
        setRankInterval(item.symbol, interval);
      });
      intervalGroup.appendChild(intervalButton);
    });
    titleLine.appendChild(intervalGroup);

    const meta = document.createElement("div");
    meta.className = "card-meta";

    const price = document.createElement("span");
    price.dataset.role = "price";
    meta.appendChild(price);

    const separator = document.createElement("span");
    separator.textContent = "·";
    meta.appendChild(separator);

    const percent = document.createElement("span");
    percent.dataset.role = "percent";
    meta.appendChild(percent);

    const volumeSeparator = document.createElement("span");
    volumeSeparator.textContent = "·";
    meta.appendChild(volumeSeparator);

    const volume = document.createElement("span");
    volume.dataset.role = "volume";
    meta.appendChild(volume);

    header.append(titleLine, meta);

    const host = document.createElement("div");
    host.className = "chart-host";
    host.dataset.role = "chart-host";
    host.setAttribute("aria-label", `${item.symbol} ${formatRankInterval(getRankInterval(item.symbol))} K线图`);

    card.append(header, host);
    card.addEventListener("click", (event) => {
      if (!event.target.closest("button")) openMultiView(item.symbol);
    });

    updateRankCard(card, item, side, rank, getRankInterval(item.symbol));
    return card;
  }

  function updateRankCard(card, item, side, rank, interval = getRankInterval(item.symbol)) {
    card.dataset.symbol = item.symbol;
    card.dataset.interval = interval;
    card.dataset.slotKey = getWidgetKey(item.symbol, interval);
    card.querySelector('[data-role="rank"]').textContent = String(rank).padStart(2, "0");
    card.querySelector('[data-role="symbol"]').textContent = `${item.symbol}.P`;
    card.querySelector('[data-role="price"]').textContent = formatPrice(item.lastPrice);
    card.querySelector('[data-role="percent"]').textContent = formatPct(item.changePct);
    card.querySelector('[data-role="percent"]').className = `${side} card-percent`;
    card.querySelector('[data-role="volume"]').textContent = `Vol ${formatCompact(item.quoteVolume)}`;
    card.querySelector('[data-role="rank-intervals"]').setAttribute(
      "aria-label",
      `${item.symbol} 快速切换周期，当前 ${formatRankInterval(interval)}`,
    );
    card.querySelectorAll('[data-role="rank-interval"]').forEach((button) => {
      const active = button.dataset.rankInterval === interval;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    card.querySelector('[data-role="chart-host"]').setAttribute(
      "aria-label",
      `${item.symbol} ${formatRankInterval(interval)} K线图`,
    );
  }

  function createEmptyState(message) {
    const empty = document.createElement("div");
    empty.className = "grid-empty-state";
    empty.textContent = message;
    return empty;
  }

  function getCardsByKey(container, selector) {
    const cardsByKey = new Map();
    const cache = getChartCacheRoot();
    const cachedCards = cache ? [...cache.querySelectorAll(selector)] : [];
    const cards = [...container.querySelectorAll(selector), ...cachedCards]
      .sort((left, right) => {
        const leftCached = left.parentElement === cache;
        const rightCached = right.parentElement === cache;
        if (leftCached !== rightCached) return leftCached ? 1 : -1;
        if (!leftCached) return Number(left.style.order) - Number(right.style.order);
        return Number(left.dataset.cacheSequence) - Number(right.dataset.cacheSequence);
      });
    cards.forEach((card) => {
      const key = card.dataset.slotKey;
      if (!cardsByKey.has(key)) cardsByKey.set(key, []);
      cardsByKey.get(key).push(card);
    });
    return cardsByKey;
  }

  function syncGridCards(container, cards) {
    const retained = new Set(cards);
    [...container.children].forEach((child) => {
      if (retained.has(child)) return;
      if (isChartCard(child)) {
        parkChartCard(child);
      } else {
        child.remove();
      }
    });
    cards.forEach((card, index) => {
      // Moving a connected card into a DocumentFragment unloads its iframe,
      // even when tvKey and the DOM node stay the same. Reorder with CSS only.
      card.style.order = String(index);
      card.classList.remove("is-cached");
      if (card.parentElement !== container) container.appendChild(card);
    });
  }

  function takeMultiCard(cardsByKey, key, index, desiredKeys) {
    const candidates = cardsByKey.get(key) || [];
    let match = candidates.findIndex((card) => Number(card.dataset.index) === index);
    if (match === -1) {
      // Reserve unchanged slots before reusing a matching period elsewhere.
      // Editing slot 0 to slot 1's period must not steal slot 1's iframe.
      match = candidates.findIndex((card) => desiredKeys[Number(card.dataset.index)] !== key);
    }
    return match === -1 ? null : candidates.splice(match, 1)[0];
  }

  function renderRankGrid(container, items, side) {
    const entries = [];
    if (!items.length) {
      replaceGridContents(container, createEmptyState("等待币安行情快照…"));
      return entries;
    }

    const existingByKey = getCardsByKey(container, ".chart-card");
    const cards = [];

    items.forEach((item, index) => {
      const interval = getRankInterval(item.symbol);
      const widgetKey = getWidgetKey(item.symbol, interval);
      const oldCard = existingByKey.get(widgetKey)?.shift();
      const card = oldCard || createRankCard(item, side, index + 1);
      updateRankCard(card, item, side, index + 1, interval);
      cards.push(card);

      const host = card.querySelector('[data-role="chart-host"]');
      if (host.dataset.tvKey !== widgetKey) {
        entries.push({ host, symbol: item.symbol, interval, studies: [] });
      }
    });

    syncGridCards(container, cards);
    return entries;
  }

  function publishPineRanking() {
    window.LimeRankingContext = {
      side: state.rankingSide,
      rankings: Object.fromEntries(["gainers", "losers"].map(side => [side,
        state.rankings[side].slice(0, 20).map(item => ({ symbol: item.symbol,
          interval: state.rankIntervals[item.symbol] || state.interval }))])),
    };
    window.dispatchEvent(new CustomEvent("lime-ranking-context", { detail: window.LimeRankingContext }));
  }

  function renderOverview() {
    publishPineRanking();
    if (USE_NATIVE_CHARTS) {
      scheduleWidgetEntries([], "overview");
      viewReady.overview = true;
      return;
    }
    const visibleCount = 20;
    const gainersGrid = $("gainers-grid");
    const losersGrid = $("losers-grid");
    if (!gainersGrid || !losersGrid) return;

    gainersGrid.className = "chart-grid density-40";
    losersGrid.className = "chart-grid density-40";

    const gainerEntries = renderRankGrid(
      gainersGrid,
      state.rankings.gainers.slice(0, visibleCount),
      "positive",
    );
    const loserEntries = renderRankGrid(
      losersGrid,
      state.rankings.losers.slice(0, visibleCount),
      "negative",
    );
    // Prioritize the currently visible side so the first 20 charts become
    // usable sooner; the other side is still initialized in the same queue.
    const entries = state.rankingSide === "losers"
      ? [...loserEntries, ...gainerEntries]
      : [...gainerEntries, ...loserEntries];
    scheduleWidgetEntries(entries, "overview");
    viewReady.overview = true;
  }

  function syncChartHost(host, symbol, interval, studies = [], attempt = 0) {
    if (!host.isConnected) return;
    const widgetKey = getWidgetKey(symbol, interval, studies);
    if (host.dataset.tvKey === widgetKey) return;

    host.replaceChildren();
    host.dataset.tvKey = widgetKey;

    const loading = document.createElement("div");
    loading.className = "widget-loading";
    loading.textContent = "正在加载 K 线";
    host.appendChild(loading);

    let observedFrame = null;
    let loadingFinished = false;
    let active = true;
    let observer = null;
    const finishLoading = () => {
      if (loadingFinished) return;
      loadingFinished = true;
      active = false;
      observer?.disconnect();
      window.setTimeout(() => {
        if (loading.isConnected && host.dataset.tvKey === widgetKey) loading.remove();
      }, 250);
    };
    const observeFrame = () => {
      const frame = host.querySelector("iframe");
      if (!frame || frame === observedFrame) return Boolean(frame);
      observedFrame = frame;
      frame.addEventListener("load", finishLoading, { once: true });
      // The iframe owns the actual TradingView loading state. Reveal it as
      // soon as the widget has created the iframe instead of covering its
      // first paint until the remote data connection finishes.
      window.setTimeout(finishLoading, 350);
      return true;
    };
    observer = new MutationObserver(() => {
      if (observeFrame()) observer.disconnect();
    });
    observer.observe(host, { childList: true, subtree: true });

    const retryOrFail = () => {
      if (!active || !host.isConnected || host.dataset.tvKey !== widgetKey) return;
      if (attempt < 1) {
        active = false;
        loading.textContent = "连接重试中…";
        window.setTimeout(() => {
          if (!host.isConnected || host.dataset.tvKey !== widgetKey) return;
          observer?.disconnect();
          host.dataset.tvKey = "";
          syncChartHost(host, symbol, interval, studies, attempt + 1);
        }, 1200);
        return;
      }
      active = false;
      observer?.disconnect();
      loading.textContent = "TradingView 图表加载失败";
      loading.classList.add("negative");
    };

    const script = document.createElement("script");
    script.type = "text/javascript";
    script.async = true;
    script.textContent = JSON.stringify(getWidgetConfig(symbol, interval, studies, host.clientWidth || 600));
    script.addEventListener("load", () => {
      observeFrame();
      // The external script can finish before it has appended its iframe.
      // Keep the status visible until the iframe itself fires load, and retry
      // once when a blocked or interrupted widget never creates an iframe.
      window.setTimeout(() => {
        if (!active || !host.isConnected || host.dataset.tvKey !== widgetKey) return;
        if (!host.querySelector("iframe")) retryOrFail();
      }, 8000);
    });
    script.addEventListener("error", () => {
      retryOrFail();
    });
    script.src = TV_WIDGET_SRC;
    host.appendChild(script);
  }

  function scheduleWidgetEntries(entries, viewName) {
    const token = ++widgetTokens[viewName];
    if (!entries.length) return;

    void (async () => {
      for (let index = 0; index < entries.length; index += WIDGET_BATCH_SIZE) {
        if (token !== widgetTokens[viewName]) return;
        const batch = entries.slice(index, index + WIDGET_BATCH_SIZE);
        batch.forEach((entry) => {
          try {
            syncChartHost(entry.host, entry.symbol, entry.interval, entry.studies);
          } catch (error) {
            console.error("TradingView 图表加载失败：", error);
          }
        });
        if (index + WIDGET_BATCH_SIZE < entries.length) await wait(WIDGET_BATCH_DELAY);
      }
    })();
  }

  function createMultiCard(symbol, interval, index) {
    const card = document.createElement("article");
    card.className = "multi-card";
    card.dataset.index = String(index);

    const header = document.createElement("header");
    header.className = "multi-card-header";

    const title = document.createElement("div");
    title.className = "multi-card-title";

    const intervalChip = document.createElement("span");
    intervalChip.className = "interval-chip";
    intervalChip.dataset.role = "interval-chip";
    title.appendChild(intervalChip);

    const symbolText = document.createElement("span");
    symbolText.className = "multi-card-symbol";
    symbolText.dataset.role = "symbol";
    title.appendChild(symbolText);

    const intervalSelect = document.createElement("select");
    intervalSelect.className = "multi-interval-select";
    intervalSelect.dataset.role = "interval-select";
    intervalSelect.setAttribute("aria-label", "选择周期");
    intervalSelect.addEventListener("change", () => {
      const layoutIntervals = state.multiIntervals[state.multiLayout];
      layoutIntervals[Number(card.dataset.index)] = intervalSelect.value;
      savePreferences();
      renderMultiView();
    });

    header.append(title, intervalSelect);

    const host = document.createElement("div");
    host.className = "chart-host";
    host.dataset.role = "chart-host";
    host.setAttribute("aria-label", `${symbol} ${formatInterval(interval)} K线图`);
    card.append(header, host);

    updateMultiCard(card, symbol, interval, index);
    return card;
  }

  function updateMultiCard(card, symbol, interval, index) {
    card.dataset.index = String(index);
    card.dataset.slotKey = getWidgetKey(symbol, interval, getStudies());
    card.querySelector('[data-role="interval-chip"]').textContent = formatInterval(interval);
    card.querySelector('[data-role="symbol"]').textContent = `${symbol}.P`;
    appendIntervalOptions(card.querySelector('[data-role="interval-select"]'), interval, "multi-interval-select");
    card.querySelector('[data-role="chart-host"]').setAttribute(
      "aria-label",
      `${symbol} ${formatInterval(interval)} K线图`,
    );
  }

  function renderMultiView() {
    const searchInput = $("multi-symbol");
    const grid = $("multi-grid");
    if (!searchInput || !grid) return;

    const layout = 6;
    state.multiLayout = layout;
    const choices = getSymbolChoices();
    if (!choices.length) {
      searchInput.value = "";
      closeSymbolSearch();
      grid.className = `multi-grid layout-${layout}`;
      replaceGridContents(grid, createEmptyState("等待币安合约白名单…"));
      scheduleWidgetEntries([], "multi");
      viewReady.multi = true;
      return;
    }

    if (!choices.includes(state.detailSymbol)) state.detailSymbol = choices[0];
    searchInput.value = state.detailSymbol;

    const intervals = state.multiIntervals[layout] || [...DEFAULT_MULTI_INTERVALS[layout]];
    state.multiIntervals[layout] = intervals;
    window.LimeMultiContext = { symbol: state.detailSymbol, intervals: [...intervals] };
    window.dispatchEvent(new CustomEvent("lime-multi-context", { detail: window.LimeMultiContext }));
    if (USE_NATIVE_CHARTS) {
      scheduleWidgetEntries([], "multi");
      viewReady.multi = true;
      return;
    }
    const studies = getStudies();
    const desiredKeys = intervals.map((interval) => getWidgetKey(state.detailSymbol, interval, studies));
    const existingByKey = getCardsByKey(grid, ".multi-card");
    const cards = [];
    const entries = [];

    grid.className = `multi-grid layout-${layout}`;

    const indicatorSelect = $("multi-indicators");
    if (indicatorSelect) indicatorSelect.value = state.multiIndicators;

    intervals.forEach((interval, index) => {
      const widgetKey = getWidgetKey(state.detailSymbol, interval, studies);
      const oldCard = takeMultiCard(existingByKey, widgetKey, index, desiredKeys);
      const card = oldCard || createMultiCard(state.detailSymbol, interval, index);
      updateMultiCard(card, state.detailSymbol, interval, index);
      cards.push(card);

      const host = card.querySelector('[data-role="chart-host"]');
      if (host.dataset.tvKey !== widgetKey) {
        entries.push({ host, symbol: state.detailSymbol, interval, studies });
      }
    });

    syncGridCards(grid, cards);
    scheduleWidgetEntries(entries, "multi");
    viewReady.multi = true;
  }

  function createWatchCard(item, index) {
    const card = document.createElement("article");
    card.className = "watch-card";
    card.dataset.index = String(index);

    const header = document.createElement("header");
    header.className = "watch-card-header";

    const title = document.createElement("div");
    title.className = "watch-card-title";

    const badge = document.createElement("span");
    badge.className = "rank-badge";
    badge.textContent = String(index + 1).padStart(2, "0");
    title.appendChild(badge);

    const symbolText = document.createElement("span");
    symbolText.className = "watch-card-symbol";
    symbolText.dataset.role = "symbol";
    title.appendChild(symbolText);

    const selects = document.createElement("div");
    selects.className = "watch-card-selects";

    const symbolSelect = document.createElement("select");
    symbolSelect.className = "watch-symbol-select";
    symbolSelect.dataset.role = "symbol-select";
    symbolSelect.setAttribute("aria-label", "选择观察合约");
    symbolSelect.addEventListener("change", () => {
      state.watchlist[Number(card.dataset.index)].symbol = symbolSelect.value;
      savePreferences();
      renderWatchView();
    });

    const intervalSelect = document.createElement("select");
    intervalSelect.className = "watch-interval-select";
    intervalSelect.dataset.role = "interval-select";
    intervalSelect.setAttribute("aria-label", "选择观察周期");
    intervalSelect.addEventListener("change", () => {
      state.watchlist[Number(card.dataset.index)].interval = intervalSelect.value;
      savePreferences();
      renderWatchView();
    });

    selects.append(symbolSelect, intervalSelect);

    const removeButton = document.createElement("button");
    removeButton.type = "button";
    removeButton.className = "remove-watch-button";
    removeButton.textContent = "×";
    removeButton.title = "移除观察格";
    removeButton.setAttribute("aria-label", "移除观察格");
    removeButton.addEventListener("click", () => {
      state.watchlist.splice(Number(card.dataset.index), 1);
      savePreferences();
      renderWatchView();
    });

    header.append(title, selects, removeButton);

    const host = document.createElement("div");
    host.className = "chart-host";
    host.dataset.role = "chart-host";
    card.append(header, host);
    updateWatchCard(card, item, index);
    return card;
  }

  function updateWatchCard(card, item, index) {
    const symbol = item.symbol.toUpperCase();
    const interval = INTERVALS.includes(String(item.interval)) ? String(item.interval) : "15";
    card.dataset.index = String(index);
    card.dataset.watchId = item.id;
    card.dataset.slotKey = getWidgetKey(symbol, interval);
    card.querySelector(".rank-badge").textContent = String(index + 1).padStart(2, "0");
    card.querySelector('[data-role="symbol"]').textContent = `${symbol}.P`;
    appendOptions(card.querySelector('[data-role="symbol-select"]'), getSymbolChoices(), symbol);
    appendIntervalOptions(card.querySelector('[data-role="interval-select"]'), interval, "watch-interval-select");
    card.querySelector('[data-role="chart-host"]').setAttribute(
      "aria-label",
      `${symbol} ${formatInterval(interval)} K线图`,
    );
  }

  function renderWatchView() {
    if (USE_NATIVE_CHARTS) {
      window.LimeWatchContext = { items: state.watchlist.slice(0, MAX_WATCHLIST).map(item => ({ ...item })), symbols: getSymbolChoices() };
      window.dispatchEvent(new CustomEvent('lime-watch-context', { detail: window.LimeWatchContext }));
      scheduleWidgetEntries([], 'watch');
      viewReady.watch = true;
      return;
    }
    const grid = $("watch-grid");
    if (!grid) return;

    if (!state.eligibleSymbols.length) {
      replaceGridContents(grid, createEmptyState("等待币安合约白名单…"));
      scheduleWidgetEntries([], "watch");
      viewReady.watch = true;
      return;
    }

    const existingById = new Map([...grid.querySelectorAll(".watch-card")]
      .map((card) => [card.dataset.watchId, card]));
    const cards = [];
    const entries = [];

    if (!state.watchlist.length) {
      replaceGridContents(grid, createEmptyState("还没有观察格，点击右上角添加合约。"));
      scheduleWidgetEntries([], "watch");
      viewReady.watch = true;
      return;
    }

    state.watchlist.slice(0, MAX_WATCHLIST).forEach((item, index) => {
      const symbol = item.symbol.toUpperCase();
      const interval = INTERVALS.includes(String(item.interval)) ? String(item.interval) : "15";
      const widgetKey = getWidgetKey(symbol, interval);
      let card = existingById.get(item.id);
      const existingHost = card?.querySelector('[data-role="chart-host"]');
      if (card && existingHost?.dataset.tvKey && existingHost.dataset.tvKey !== widgetKey) {
        // Keep the previous watch widget mounted so switching back to the
        // same symbol/period can reuse its existing TradingView iframe.
        parkChartCard(card);
        card = null;
      }
      if (!card) card = getCachedCardByKey(".watch-card", widgetKey) || createWatchCard(item, index);
      updateWatchCard(card, item, index);
      cards.push(card);

      const host = card.querySelector('[data-role="chart-host"]');
      if (host.dataset.tvKey !== widgetKey) {
        entries.push({ host, symbol, interval, studies: [] });
      }
    });

    syncGridCards(grid, cards);
    scheduleWidgetEntries(entries, "watch");
    viewReady.watch = true;
  }

  function openMultiView(symbol) {
    const symbolChanged = state.detailSymbol !== symbol;
    state.detailSymbol = symbol;
    savePreferences();
    setActiveView("multi", { forceRender: symbolChanged });
  }

  function setRankingSide(side) {
    state.rankingSide = side === "losers" ? "losers" : "gainers";
    publishPineRanking();
    const rankingToggle = $("ranking-toggle");
    if (rankingToggle) {
      rankingToggle.dataset.rankingSide = state.rankingSide;
      rankingToggle.querySelectorAll("[data-ranking-arrow]").forEach((arrow) => {
        arrow.classList.toggle("is-active", arrow.dataset.rankingArrow === state.rankingSide);
      });
    }
    document.querySelectorAll("[data-ranking-panel]").forEach((panel) => {
      const active = panel.dataset.rankingPanel === state.rankingSide;
      panel.hidden = !active;
      panel.setAttribute("aria-hidden", String(!active));
    });
    document.querySelectorAll("[data-ranking-side]").forEach((button) => {
      const active = button.dataset.rankingSide === state.rankingSide;
      const isGainers = button.dataset.rankingSide === "gainers";
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", String(active));
      button.setAttribute("aria-pressed", String(active));
      button.setAttribute(
        "aria-label",
        active
          ? `当前为${isGainers ? "涨幅榜前20" : "跌幅榜前20"}，点击切换${isGainers ? "跌幅榜前20" : "涨幅榜前20"}`
          : `切换到${isGainers ? "涨幅榜前20" : "跌幅榜前20"}`,
      );
      button.title = active
        ? `当前显示${isGainers ? "涨幅榜前20" : "跌幅榜前20"}，点击切换${isGainers ? "跌幅榜前20" : "涨幅榜前20"}`
        : `切换到${isGainers ? "涨幅榜前20" : "跌幅榜前20"}`;
    });
  }

  function setActiveView(view, options = {}) {
    const nextView = ["overview", "multi", "watch"].includes(view) ? view : "overview";
    const forceRender = options.forceRender === true;
    state.activeView = nextView;

    document.querySelectorAll(".view-tab").forEach((tab) => {
      const active = tab.dataset.rankingSide
        ? nextView === "overview" && tab.dataset.rankingSide === state.rankingSide
        : tab.dataset.view === nextView;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
    });

    document.querySelectorAll("[data-view-panel]").forEach((panel) => {
      const active = panel.dataset.viewPanel === nextView;
      panel.classList.toggle("is-active", active);
      panel.setAttribute("aria-hidden", String(!active));
    });

    document.querySelectorAll(".overview-only-control").forEach((control) => {
      control.hidden = nextView !== "overview";
    });
    if (nextView === "overview" && (forceRender || !viewReady.overview)) renderOverview();
    if (nextView === "multi" && (forceRender || !viewReady.multi)) renderMultiView();
    if (nextView === "watch" && (forceRender || !viewReady.watch)) renderWatchView();
    window.dispatchEvent(new CustomEvent("lime-active-view", { detail: nextView }));
  }

  function updateRefreshControls() {
    const hidden = state.locked;
    const refreshGroup = document.querySelector(".auto-refresh-control");
    const refreshButton = $("refresh-button");
    if (refreshGroup) {
      refreshGroup.hidden = hidden;
      refreshGroup.setAttribute("aria-hidden", String(hidden));
    }
    if (refreshButton) {
      refreshButton.hidden = hidden;
      refreshButton.disabled = hidden;
      refreshButton.setAttribute("aria-hidden", String(hidden));
    }
  }

  function updateLockButton() {
    const button = $("lock-button");
    const icon = button && button.querySelector(".lock-icon");
    if (!button) return;

    button.classList.toggle("is-locked", state.locked);
    button.setAttribute("aria-pressed", String(state.locked));
    button.setAttribute("aria-label", state.locked ? "已锁定，点击解锁并恢复榜单刷新" : "锁定，点击暂停榜单倒计时和刷新");
    button.title = state.locked ? "解锁并恢复榜单刷新" : "锁定并暂停榜单倒计时和刷新";
    if (icon) icon.setAttribute("data-state", state.locked ? "locked" : "open");
    updateRefreshControls();
  }

  function toggleLock() {
    if (state.locked) {
      state.locked = false;
      state.countdown = RANK_REFRESH_SECONDS;
      if (state.pendingRankings) {
        state.rankings = state.pendingRankings;
        state.pendingRankings = null;
        renderOverview();
        setRankingStatus(`已应用锁定期间快照 ${formatTime(state.lastUpdated)}`);
        showToast("已应用锁定期间的最新榜单", "success");
      } else {
        setRankingStatus(state.lastUpdated ? `已更新 ${formatTime(state.lastUpdated)} · 30s 后刷新` : "榜单初始化中");
      }
    } else {
      state.locked = true;
      setRankingStatus("榜单已锁定 · 已暂停刷新");
      showToast("榜单已锁定，刷新不会移动当前图表", "success");
    }
    updateLockButton();
    updateCountdown();
  }

  function handleFullscreen() {
    if (document.fullscreenElement) {
      void document.exitFullscreen();
    } else if (document.documentElement.requestFullscreen) {
      void document.documentElement.requestFullscreen();
    }
  }

  function updateFullscreenButton() {
    const button = $("fullscreen-button");
    if (!button) return;
    const isFullscreen = Boolean(document.fullscreenElement);
    const label = isFullscreen ? "退出全屏" : "进入全屏";
    button.title = label;
    button.setAttribute("aria-label", label);
    const icon = button.querySelector(".fullscreen-icon");
    if (icon) icon.setAttribute("data-state", isFullscreen ? "exit" : "enter");
  }

  function addWatchCard() {
    if (state.watchlist.length >= MAX_WATCHLIST) {
      showToast("自选对比最多保留 8 个观察格", "info");
      return;
    }

    const used = new Set(state.watchlist.map((item) => item.symbol));
    const candidate = getSymbolChoices().find((symbol) => !used.has(symbol));
    if (!candidate) {
      showToast("暂未获取到可用的币安合约", "info");
      return;
    }
    state.watchlist.push(createWatchItem(candidate));
    savePreferences();
    renderWatchView();
  }

  function resetWatchlist() {
    const allowed = new Set(state.eligibleSymbols);
    const defaults = DEFAULT_SYMBOLS.filter((symbol) => allowed.has(symbol));
    if (!defaults.length) {
      showToast("暂未获取到可用的币安合约", "info");
      return;
    }
    state.watchlist = defaults.map((symbol) => createWatchItem(symbol));
    savePreferences();
    renderWatchView();
    showToast("已恢复 BTC / ETH / SOL / BNB 默认观察格", "success");
  }

  function bindToolbarDrag() {
    const toolbar = document.querySelector(".topbar");
    if (!toolbar) return;

    const interactiveSelector = "button, select, input, textarea, a, option, [role=button], [role=tab], [role=combobox]";
    let dragState = null;

    const clampPosition = (left, top) => {
      const maxLeft = Math.max(8, window.innerWidth - toolbar.offsetWidth - 8);
      const maxTop = Math.max(8, window.innerHeight - toolbar.offsetHeight - 8);
      const nextLeft = Math.min(Math.max(8, left), maxLeft);
      const nextTop = Math.min(Math.max(8, top), maxTop);
      toolbar.style.left = `${nextLeft}px`;
      toolbar.style.top = `${nextTop}px`;
      toolbar.style.right = "auto";
      toolbar.style.transform = "none";
    };

    const floatToolbarAt = (rect) => {
      if (toolbar.classList.contains("is-floating")) return;
      toolbar.classList.add("is-floating");
      toolbar.style.left = `${rect.left}px`;
      toolbar.style.top = `${rect.top}px`;
    };

    const savePosition = () => {
      const left = Number.parseFloat(toolbar.style.left);
      const top = Number.parseFloat(toolbar.style.top);
      if (!Number.isFinite(left) || !Number.isFinite(top)) return;
      try {
        window.localStorage.setItem(TOOLBAR_POSITION_KEY, JSON.stringify({ left, top }));
      } catch (_) {}
    };

    const finishDrag = (event) => {
      if (!dragState || (event && event.pointerId !== dragState.pointerId)) return;
      try { toolbar.releasePointerCapture(dragState.pointerId); } catch (_) {}
      dragState = null;
      toolbar.classList.remove("is-dragging");
      savePosition();
    };

    toolbar.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      if (event.target instanceof Element && event.target.closest(interactiveSelector)) return;
      const rect = toolbar.getBoundingClientRect();
      floatToolbarAt(rect);
      dragState = {
        pointerId: event.pointerId,
        offsetX: event.clientX - rect.left,
        offsetY: event.clientY - rect.top,
      };
      toolbar.classList.add("is-dragging");
      try { toolbar.setPointerCapture(event.pointerId); } catch (_) {}
      event.preventDefault();
    });

    toolbar.addEventListener("pointermove", (event) => {
      if (!dragState || event.pointerId !== dragState.pointerId) return;
      clampPosition(event.clientX - dragState.offsetX, event.clientY - dragState.offsetY);
    });
    toolbar.addEventListener("pointerup", finishDrag);
    toolbar.addEventListener("pointercancel", finishDrag);
    window.addEventListener("resize", () => {
      if (!dragState && toolbar.classList.contains("is-floating")) {
        clampPosition(Number.parseFloat(toolbar.style.left), Number.parseFloat(toolbar.style.top));
      }
    });

    try {
      const saved = JSON.parse(window.localStorage.getItem(TOOLBAR_POSITION_KEY) || "null");
      if (Number.isFinite(saved?.left) && Number.isFinite(saved?.top)) {
        toolbar.classList.add("is-floating");
        clampPosition(saved.left, saved.top);
      }
    } catch (_) {}
  }

  function bindEvents() {
    document.querySelectorAll(".view-tab[data-view]").forEach((tab) => {
      tab.addEventListener("click", () => setActiveView(tab.dataset.view));
    });

    document.querySelectorAll("[data-ranking-side]").forEach((button) => {
      button.addEventListener("click", () => {
        setRankingSide(state.rankingSide === "gainers" ? "losers" : "gainers");
        setActiveView("overview");
        savePreferences();
      });
    });

    $("global-interval").addEventListener("change", (event) => {
      state.interval = event.target.value;
      state.rankIntervals = {};
      savePreferences();
      renderOverview();
    });

    $("refresh-button").addEventListener("click", () => {
      void refreshRankings({ force: true });
    });

    $("fullscreen-button").addEventListener("click", handleFullscreen);
    $("lock-button").addEventListener("click", toggleLock);

    const multiSymbolInput = $("multi-symbol");
    const multiSymbolToggle = $("multi-symbol-search-toggle");
    multiSymbolInput.addEventListener("input", handleMultiSymbolInput);
    multiSymbolInput.addEventListener("focus", () => {
      const query = multiSymbolInput.value === state.detailSymbol ? "" : multiSymbolInput.value;
      renderSymbolSearchResults(query);
    });
    multiSymbolInput.addEventListener("keydown", handleMultiSymbolKeydown);
    multiSymbolInput.addEventListener("blur", () => {
      window.setTimeout(closeSymbolSearch, 120);
    });
    multiSymbolToggle.addEventListener("mousedown", (event) => event.preventDefault());
    multiSymbolToggle.addEventListener("click", () => {
      const results = $("multi-symbol-results");
      if (results.hidden) {
        renderSymbolSearchResults("");
        multiSymbolInput.focus();
      } else {
        closeSymbolSearch();
      }
    });

    $("multi-indicators").addEventListener("change", (event) => {
      state.multiIndicators = event.target.value;
      savePreferences();
      renderMultiView();
    });

    $("add-watch-button").addEventListener("click", addWatchCard);
    $("reset-watch-button").addEventListener("click", resetWatchlist);
    document.addEventListener("fullscreenchange", updateFullscreenButton);
    window.addEventListener("online", () => setConnectionStatus("网络已恢复 · 等待刷新", "online"));
    window.addEventListener("offline", () => setConnectionStatus("浏览器当前离线", "error"));
    window.addEventListener("pagehide", savePreferences);
  }

  function startRefreshClock() {
    window.setInterval(() => {
      if (!state.autoRefresh || state.locked) return;
      state.countdown = Math.max(0, state.countdown - 1);
      updateCountdown();
      if (state.countdown === 0) {
        state.countdown = RANK_REFRESH_SECONDS;
        updateCountdown();
        void refreshRankings();
      }
    }, 1000);
  }

  async function init() {
    window.addEventListener('lime-pine-preferences-save', event => { state.pinePreferences = event.detail; savePreferences(); });
    window.addEventListener('lime-ranking-interval-change', event => {
      const { symbol, interval } = event.detail || {};
      if (typeof symbol === 'string' && RANK_INTERVALS.includes(interval)) setRankInterval(symbol, interval);
    });
    window.addEventListener('lime-ranking-multi-change', event => {
      const { symbol } = event.detail || {};
      if (typeof symbol === 'string' && state.eligibleSymbols.includes(symbol)) openMultiView(symbol);
    });
    window.addEventListener('lime-multi-interval-change', event => {
      const { index, interval } = event.detail || {};
      if (Number.isInteger(index) && index >= 0 && index < 6 && INTERVALS.includes(interval)) {
        state.multiIntervals[6][index] = interval;
        savePreferences();
      }
    });
    window.addEventListener('lime-watch-edit', event => {
      const { id, symbol, interval, remove } = event.detail;
      const index = state.watchlist.findIndex(item => item.id === id);
      if (index < 0) return;
      if (remove) state.watchlist.splice(index, 1);
      else {
        if (state.eligibleSymbols.includes(symbol)) state.watchlist[index].symbol = symbol;
        if (INTERVALS.includes(interval)) state.watchlist[index].interval = interval;
      }
      savePreferences(); renderWatchView();
    });
    window.addEventListener("lime-pine-ranking-disabled", renderOverview);
    window.addEventListener("lime-pine-show-ranking", () => { setActiveView("overview"); renderOverview(); });
    window.addEventListener("lime-pine-disabled", renderMultiView);
    await window.LimeAccount?.ready;
    updateSiteBranding();
    bindSiteNavigation();
    window.addEventListener("storage", (event) => {
      if (event.key === "lime-lang" || event.key === null) updateSiteBranding();
    });
    loadPreferences();
    $("global-interval").value = state.interval;
    updateLockButton();
    updateCountdown();
    updateLastUpdated();
    bindToolbarDrag();
    bindEvents();
    setRankingSide(state.rankingSide);
    setActiveView(state.activeView);
    startRefreshClock();
    await refreshRankings();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => void init(), { once: true });
  } else {
    void init();
  }
})();
