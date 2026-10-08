# 聪明钱信号监控启动脚本（Windows PowerShell）
# 用法: .\run.ps1 [watch|scan|fetch|audit] [参数...]
# 作用: 切换控制台为 UTF-8，避免中文乱码，然后运行 CLI
chcp 65001 | Out-Null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = "utf-8"
python -m smart_money.cli @args
