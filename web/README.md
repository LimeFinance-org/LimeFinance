# LimeFinance

A modern, fully responsive static website for LimeFinance — an AI-driven cryptocurrency trading automation platform. **Pure static HTML** — no build step, no dependencies. Just open `index.html` in any browser.

## ✨ Features

- **Single-file deployment** — One `index.html` with everything inlined
- **Zero dependencies** — All libraries loaded from CDN (Tailwind, Font Awesome, Google Fonts)
- **Multi-language** — English / 简体中文 / 繁體中文 with persistent language switcher
- **Fully responsive** — Mobile drawer menu, breakpoint-aware layout (sm/md/lg)
- **Accessible** — Semantic HTML, ARIA labels, `prefers-reduced-motion` respected
- **Cloudflare Pages ready** — Drop into a GitHub repo and Cloudflare serves it directly

## 🚀 Quick Start

### Local Preview
Just open the file in a browser — that's it:

- **Windows**: Double-click `index.html`
- **Mac**: `open index.html`
- **Linux**: `xdg-open index.html`

Or right-click → "Open with browser".

### Cloudflare Pages Deployment

1. Push this repo to GitHub.
2. Cloudflare Dashboard → **Workers & Pages** → **Create** → **Pages** → **Connect to Git**.
3. Select your repository.
4. Use these build settings:
   - **Framework preset**: None
   - **Build command**: *(leave empty)*
   - **Build output directory**: `/` (project root)
5. Click **Save and Deploy**. Cloudflare will serve `index.html` directly — no build needed.

## 📁 Project Structure

```
.
├── .gitignore      # Node/IDE ignores (kept for hygiene)
├── README.md       # This file
└── index.html      # The entire site (HTML + CSS + JS + i18n data)
```

## 🌐 Languages

| Code | Language       | Default |
|------|----------------|---------|
| `tw` | 繁體中文        | ✓       |
| `en` | English        |         |

The user's language preference is saved in `localStorage` under the key `lime-lang`. Default language is Traditional Chinese.

## 🎨 Color Theme

The site uses a single **emerald / lime-green** palette (`#22c55e` family):

```
primary-50  #f0fdf4   primary-500 #22c55e   primary-900 #14532d
primary-100 #dcfce7   primary-600 #16a34a   primary-950 #052e16
primary-200 #bbf7d0   primary-700 #15803d
primary-300 #86efac   primary-800 #166534
primary-400 #4ade80
```

## 📱 Responsive Breakpoints

| Breakpoint | Width       | Usage                              |
|------------|-------------|------------------------------------|
| *(default)* | < 640px     | Phones (portrait)                  |
| `sm`       | ≥ 640px     | Phones (landscape) / small tablets |
| `md`       | ≥ 768px     | Tablets                            |
| `lg`       | ≥ 1024px    | Laptops / desktops                 |

## 🔧 Customization

All content is in **`index.html`**:

- **Translations**: Edit the `I18N` object near the bottom
- **Team members**: Edit the `TEAM` array
- **Platforms**: Edit the `PLATFORMS` array
- **Pricing**: Edit the `plans` array in `renderPricing()`
- **Color theme**: Edit the `tailwind.config` block + the `:root` CSS variables

## 🛡️ Browser Support

- Chrome / Edge (latest 2 versions)
- Firefox (latest 2 versions)
- Safari 14+ (iOS 14+)

## 📞 Contact

- **Address**: 123 Financial Street, London, EC2V 8EH, United Kingdom
- **Phone**: +44 (0) 20 7123 4567
- **Email**: e@limefinance.org

## 📄 License

Proprietary and for demonstration purposes only.
