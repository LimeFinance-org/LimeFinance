/* LimeBusiness catalog renderer. The catalog data is shared with the public /b page. */
(function () {
  var CATS = window.BUSINESS_CATEGORIES || [];
  var tabsEl = document.getElementById("business-tabs");
  var contentEl = document.getElementById("business-content");
  if (!CATS.length || !tabsEl || !contentEl) return;

  // The latest traditional table adds the "解封类" rows 41–54. Keep the
  // interactive catalog in sync with that source while preserving the
  // generated catalog file as the base dataset.
  var archiveCat = CATS.filter(function (cat) { return cat.id === "archive"; })[0];
  if (archiveCat) {
    var hasUnlockSub = (archiveCat.subcategories || []).some(function (sub) { return sub.id === "unlock"; });
    if (!hasUnlockSub) archiveCat.subcategories.push({ id: "unlock", icon: "fa-unlock-alt", title: { en: "Account Unblock", tw: "解封類", zh: "解封类" } });
    var unlockServices = [
      ["微信解封｜非好友解封", "手机号", "非好友解封（不需要是微信好友也可以解封）", "1500", "3-7天", ""],
      ["微信解封｜普通解封", "手机号", "微信里没好友只能解开，对账号没影响", "2000", "3-5天", ""],
      ["微信解封｜社交场景限制", "账号密码、手机号、实名信息、常用地区", "永久限制社交场景（发消息、朋友圈、加入、群聊）", "3000", "2-3天", ""],
      ["微信解封｜永久禁止登录", "账号密码、手机号、实名信息、常用地区", "永久禁止登录（显示不可解封）", "5000", "2-3天", ""],
      ["微信解封｜加好友限制", "微信号", "微信加好友时被封", "1000", "2-3天", ""],
      ["微信解封｜人脸验证", "账号实名信息", "人脸验证（适用于买号的）", "2000", "1天", "需要上号操作"],
      ["微信解封｜支付功能限制", "账号密码、手机号、常用地区", "支付功能限制、收款限制、支付限制、支付功能关闭", "3000", "2天", ""],
      ["抖音解封｜禁言", "抖音号、实名、手机号、常用地区", "禁言（点赞、评论、收藏都不可用）且申诉失败", "1000", "1天内", ""],
      ["抖音解封｜永久禁止登录", "抖音号、实名、手机号、常用地区", "永久禁止登录且申诉失败", "3000", "1天内", ""],
      ["抖音解封｜作品限流", "抖音号、实名、手机号、常用地区", "禁止发作品、限流", "2000", "1天内", ""],
      ["抖音解封｜直播限制", "抖音号、实名、手机号、常用地区", "禁止直播（永久禁播）、七天禁播、三十天禁播", "2000", "1天内", ""],
      ["QQ解封", "账号密码、常用地区", "冻结时间 7、30、90 天", "1000", "1天内", ""],
      ["小红书解封｜禁言", "账号密码、手机号、常用地区", "禁言（私信、评论、发帖都不可用）且申诉失败", "3000", "3-5天", ""],
      ["小红书解封｜无法登录", "账号密码、手机号、常用地区", "无法登录、解封失败", "2000", "3-5天", ""]
    ];
    var existingUnlockTitles = (archiveCat.services || []).map(function (service) { return service.title && service.title.zh; });
    unlockServices.forEach(function (row) {
      if (existingUnlockTitles.indexOf(row[0]) !== -1) return;
      archiveCat.services.push({
        sub: "unlock", icon: row[0].indexOf("微信") === 0 ? "fa-weixin" : (row[0].indexOf("抖音") === 0 ? "fa-music" : (row[0].indexOf("QQ") === 0 ? "fa-qq" : "fa-book")),
        title: { en: row[0], tw: row[0], zh: row[0] }, info: { en: row[1], tw: row[1], zh: row[1] },
        result: { en: row[2], tw: row[2], zh: row[2] }, price: row[3], duration: row[4], note: row[5], desc: { en: row[2], tw: row[2], zh: row[2] }
      });
    });
    var cohabitationService = (archiveCat.services || []).filter(function (service) {
      return service.title && service.title.zh === "开房+同住纪录(全国）";
    })[0];
    if (cohabitationService) cohabitationService.price = "CNY 15000";
  }

  var BIZ_I18N = {
    en: {
      "hero.home": "Home", "hero.crumb": "Services", "hero.badge": "Full-Spectrum Professional Services",
      "hero.title1": "Explore Our", "hero.title2": "Professional Ecosystem",
      "hero.sub": "From records check to tech development, legal consulting to business advisory — we deliver one-stop professional solutions.",
      "hero.s1": "Categories", "hero.s2": "Services", "hero.s3": "Support",
      "arch.disclaimer": "All data is sourced from legitimate channels. Prices and turnaround times are for reference only and may vary by requirement complexity.",
      "arch.traditional": "Traditional View", "arch.table": "Table", "side.title": "Categories", "side.cta.t": "Need customisation?",
      "side.cta.d": "Contact our advisors for tailored solutions", "side.cta.b": "Get in touch",
      "cta.title": "Can't find what you need?", "cta.desc": "We offer custom solutions tailored to your unique requirements, no matter how specific.", "cta.contact": "Contact Us",
      "cat.services": "Services Include", "cat.empty": "No services in this category",
      "contact.title": "Contact Us", "contact.sub": "Choose the channel that works for you — we usually reply within 24 hours.",
      "contact.wechat.l": "WeChat", "contact.telegram.l": "Telegram", "contact.email.l": "Email", "contact.copyHint": "Click to copy", "contact.close": "Close"
    },
    zh: {
      "hero.home": "首页", "hero.crumb": "服务项目", "hero.badge": "全方位专业服务",
      "hero.title1": "探索我们的", "hero.title2": "专业服务生态",
      "hero.sub": "从查档到技术开发，从法律咨询到商业顾问，我们为您提供一站式专业解决方案。",
      "hero.s1": "业务类别", "hero.s2": "服务项目", "hero.s3": "专业支持",
      "arch.disclaimer": "所有数据来源正规渠道，价格与时长仅供参考，实际视需求复杂度而定。",
      "arch.traditional": "传统视图", "arch.table": "表格", "side.title": "服务类别", "side.cta.t": "需要定制？",
      "side.cta.d": "联系我们的顾问获取专属方案", "side.cta.b": "立即咨询",
      "cta.title": "找不到您要的服务？", "cta.desc": "我们提供定制化解决方案，无论您的需求多特殊，都能为您量身打造。", "cta.contact": "联系我们",
      "cat.services": "服务内容", "cat.empty": "该分类暂无服务",
      "contact.title": "联系我们", "contact.sub": "选择您方便的联系方式 — 我们通常在 24 小时内回复。",
      "contact.wechat.l": "微信", "contact.telegram.l": "Telegram", "contact.email.l": "邮箱", "contact.copyHint": "点击复制", "contact.close": "关闭"
    },
    tw: {
      "hero.home": "首頁", "hero.crumb": "服務項目", "hero.badge": "全方位專業服務",
      "hero.title1": "探索我們的", "hero.title2": "專業服務生態",
      "hero.sub": "從查檔到技術開發，從法律諮詢到商業顧問，我們為您提供一站式專業解決方案。",
      "hero.s1": "業務類別", "hero.s2": "服務項目", "hero.s3": "專業支援",
      "arch.disclaimer": "所有資料來源正規管道，價格與時長僅供參考，實際依需求複雜度為準。",
      "arch.traditional": "傳統檢視", "arch.table": "表格", "side.title": "服務類別", "side.cta.t": "需要客製化？",
      "side.cta.d": "聯繫我們的顧問獲取專屬方案", "side.cta.b": "立即諮詢",
      "cta.title": "找不到您要的服務？", "cta.desc": "我們提供客製化解決方案，無論您的需求多特殊，都能為您量身打造。", "cta.contact": "聯繫我們",
      "cat.services": "服務內容", "cat.empty": "該分類暫無服務",
      "contact.title": "聯繫我們", "contact.sub": "選擇您方便的聯繫方式 — 我們通常在 24 小時內回覆。",
      "contact.wechat.l": "微信", "contact.telegram.l": "Telegram", "contact.email.l": "郵箱", "contact.copyHint": "點擊複製", "contact.close": "關閉"
    }
  };

  var LANG_MAP = { zh: "zh", "zh-TW": "tw", tw: "tw" };
  var lang;
  try { lang = LANG_MAP[localStorage.getItem("lime-lang")] || "zh"; } catch (e) { lang = "zh"; }
  var activeCat = CATS[0].id;
  var activeSub = "all";

  function t(key) {
    var dict = BIZ_I18N[lang] || BIZ_I18N.zh;
    return dict[key] || BIZ_I18N.en[key] || key;
  }
  function pick(obj) {
    if (!obj) return "";
    return obj[lang] || obj.zh || obj.tw || obj.en || "";
  }
  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }
  function currentCat() {
    for (var i = 0; i < CATS.length; i++) if (CATS[i].id === activeCat) return CATS[i];
    return CATS[0];
  }
  function bind(root, selector, handler) {
    Array.prototype.forEach.call(root.querySelectorAll(selector), function (node) {
      node.addEventListener("click", function () { handler(node); });
    });
  }
  function translateStatic() {
    Array.prototype.forEach.call(document.querySelectorAll("#view-business [data-biz-i18n]"), function (el) {
      el.textContent = t(el.getAttribute("data-biz-i18n"));
    });
  }
  function renderTabs() {
    tabsEl.innerHTML = CATS.map(function (c) {
      var active = c.id === activeCat;
      return '<button type="button" class="biz-cat' + (active ? " active" : "") + '" data-cat="' + esc(c.id) + '" title="' + esc(pick(c.title)) + '">' +
        '<span class="biz-cat-icon"><i class="fa ' + esc(c.icon) + '" aria-hidden="true"></i></span>' +
        '<span class="biz-cat-text"><span class="biz-cat-title">' + esc(pick(c.title)) + '</span><span class="biz-cat-tag">' + esc(pick(c.tag)) + "</span></span>" +
        '<span class="biz-cat-mobile-title">' + esc(pick(c.title)) + "</span></button>";
    }).join("");
    bind(tabsEl, "[data-cat]", function (node) {
      activeCat = node.getAttribute("data-cat");
      activeSub = "all";
      renderTabs();
      renderContent();
    });
  }
  function visibleServices() {
    var list = currentCat().services || [];
    return activeSub === "all" ? list : list.filter(function (s) { return s.sub === activeSub; });
  }
  function priceHTML(s) {
    if (!s.price || s.hidePrice) return "";
    if (s.price.length > 18) {
      return '<div class="price-marquee"><div class="price-track"><span>' + esc(s.price) + ' &nbsp;•&nbsp; </span><span>' + esc(s.price) + ' &nbsp;•&nbsp; </span></div></div>';
    }
    return '<div class="biz-card-price-value">' + esc(s.price) + "</div>";
  }
  function cardHTML(s) {
    var info = pick(s.info);
    return '<article class="service-card biz-card">' +
      '<div class="biz-card-head"><div class="biz-card-identity"><span class="biz-card-icon"><i class="fa ' + esc(s.icon) + '" aria-hidden="true"></i></span><h4>' + esc(pick(s.title)) + "</h4></div>" +
      (((s.price && !s.hidePrice) || s.duration) ? '<div class="biz-card-pricing">' + priceHTML(s) + (s.duration && s.duration !== '-' ? '<span class="biz-card-duration"><i class="fa fa-clock-o" aria-hidden="true"></i>' + esc(s.duration) + "</span>" : "") + "</div>" : "") + "</div>" +
      (info && info !== "-" ? '<div class="biz-card-info"><i class="fa fa-info-circle" aria-hidden="true"></i><span>' + esc(info) + "</span></div>" : "") +
      '<p class="biz-card-desc">' + esc(pick(s.desc)) + "</p>" +
      (s.note ? '<div class="biz-card-note"><i class="fa fa-exclamation-circle" aria-hidden="true"></i><span>' + esc(s.note) + "</span></div>" : "") +
      "</article>";
  }
  function renderContent() {
    var c = currentCat();
    var subs = c.subcategories || [];
    var list = visibleServices();
    var html = '<div class="cat-content"><div class="biz-banner">' +
      '<div class="biz-banner-glow biz-banner-glow-right" aria-hidden="true"></div><div class="biz-banner-glow biz-banner-glow-left" aria-hidden="true"></div>' +
      '<div class="biz-banner-inner"><div class="biz-banner-row"><div class="biz-banner-identity"><div class="biz-banner-icon"><i class="fa ' + esc(c.icon) + '" aria-hidden="true"></i></div><div><span class="biz-banner-tag">' + esc(pick(c.tag)) + "</span><h2>" + esc(pick(c.title)) + "</h2></div></div>" +
      (c.id === "archive" ? '<div class="biz-traditional-wrap"><button type="button" class="biz-traditional" onclick="openChaImage()" title="' + esc(t("arch.traditional")) + '"><i class="fa fa-file-image-o" aria-hidden="true"></i><span>' + esc(t("arch.traditional")) + '</span></button><span class="biz-traditional-caption" data-biz-i18n="arch.table">' + esc(t("arch.table")) + '</span></div>' : "") +
      '</div><p>' + esc(pick(c.desc)) + "</p></div></div>";
    if (subs.length) {
      html += '<div class="biz-subnav"><div class="biz-subgrid">' + subs.map(function (s) {
        return '<button type="button" class="sub-card biz-sub' + (s.id === activeSub ? " active" : "") + '" data-sub="' + esc(s.id) + '"><span class="biz-sub-icon"><i class="fa ' + esc(s.icon) + '" aria-hidden="true"></i></span><span>' + esc(pick(s.title)) + "</span></button>";
      }).join("") + '</div></div><div class="biz-sub-spacer"></div>';
    }
    html += '<div class="biz-gridhead"><span class="biz-gridhead-mark"></span><h3>' + esc(t("cat.services")) + '</h3><span class="biz-count"><b>' + list.length + "</b> " + esc(t("hero.s2")) + "</span></div>";
    html += '<div class="biz-grid" data-services-grid>' + (list.length ? list.map(cardHTML).join("") : '<p class="biz-empty">— ' + esc(t("cat.empty")) + " —</p>") + "</div></div>";
    contentEl.innerHTML = html;
    bind(contentEl, "[data-sub]", function (node) {
      activeSub = node.getAttribute("data-sub");
      renderContent();
    });
  }
  function renderAll() {
    translateStatic();
    renderTabs();
    renderContent();
  }

  window.openChaImage = function () {
    var modal = document.getElementById("image-lightbox");
    if (modal) { modal.hidden = false; document.body.classList.add("biz-modal-open"); }
  };
  window.closeChaImage = function () {
    var modal = document.getElementById("image-lightbox");
    if (modal) { modal.hidden = true; document.body.classList.remove("biz-modal-open"); }
  };
  window.openContact = function () {
    var modal = document.getElementById("contact-modal");
    if (modal) { modal.hidden = false; document.body.classList.add("biz-modal-open"); }
  };
  window.closeContact = function () {
    var modal = document.getElementById("contact-modal");
    if (modal) { modal.hidden = true; document.body.classList.remove("biz-modal-open"); }
  };
  window.copyContact = function (value) {
    var done = function () {
      var toast = document.getElementById("biz-copy-toast");
      if (!toast) return;
      toast.hidden = false;
      window.clearTimeout(window.__bizToastTimer);
      window.__bizToastTimer = window.setTimeout(function () { toast.hidden = true; }, 2200);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(value).then(done, done);
    } else {
      done();
    }
  };
  var lightbox = document.getElementById("image-lightbox");
  if (lightbox) lightbox.addEventListener("click", window.closeChaImage);
  var contactModal = document.getElementById("contact-modal");
  if (contactModal) contactModal.addEventListener("click", function (event) {
    if (event.target === contactModal) window.closeContact();
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      window.closeContact();
      window.closeChaImage();
    }
  });

  renderAll();
  window.addEventListener("lime:langchange", function (event) {
    lang = LANG_MAP[event.detail] || "zh";
    renderAll();
  });
})();
