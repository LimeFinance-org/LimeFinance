# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\app.py'],
    pathex=[
        'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\vendor_pywebview',
    ],
    binaries=[],
    datas=[
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\assets\\Lime.png',
            'assets',
        ),
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\assets\\Lime.ico',
            'assets',
        ),
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\assets\\NotoSansSC-Regular.ttf',
            'assets',
        ),
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\assets\\NotoSansSC-LICENSE.txt',
            'assets',
        ),
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\assets\\MicrosoftEdgeWebView2Setup.exe',
            'assets',
        ),
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\webui\\index.html',
            'webui',
        ),
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\webui\\styles.css',
            'webui',
        ),
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\webui\\app.js',
            'webui',
        ),
        (
            'C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\webui\\NotoSansSC-Regular.ttf',
            'webui',
        ),
    ],
    hiddenimports=['web_app'],
    hookspath=['C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\hooks'],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    # 版本化发布名称；下一次发布递增为 SignalMonitorV28、SignalMonitorV29……
    name='SignalMonitorV27',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    uac_admin=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    icon='C:\\Users\\baby\\Desktop\\LimeFinance\\跟单\\指定跟单\\assets\\Lime.ico',
    codesign_identity=None,
    entitlements_file=None,
)
