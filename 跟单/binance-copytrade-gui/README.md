# 币安带单数据下载器

这是一个 Rust 原生桌面 GUI，用于下载币安公开带单数据并导出 Excel。

## 运行

直接双击：

```text
target\release\binance-copytrade-gui.exe
```

或在本目录执行：

```powershell
cargo run --release
```

## 功能

- `portfolioType=ALL` 分页抓取全量带单列表，并按 `leadPortfolioId` 去重；
- 导出 `全部带单数据`、`自动筛选结果`、`导出说明` 工作表；
- 自动筛选候选人的仓位历史和操作记录；
- “最新操作记录”固定为当前时间往前 30 天，与榜单周期无关；
- 可选嵌入 200×80 PNG 曲线图；
- 导出期间在窗口中持续显示日志、阶段进度和取消按钮；
- 自动筛选会标注最近 30 天疑似补仓／网格／马丁行为。

## 构建环境

项目已在 Windows Rust 1.75 + Visual Studio 2022 Build Tools 下通过 `cargo check`、`cargo test` 和 `cargo build --release`。

若重新编译，建议从 “x64 Native Tools Command Prompt for VS 2022” 执行 Cargo 命令，以确保 `kernel32.lib` 等 Windows SDK 库在链接器环境中可见。

接口参数和字段说明见上级目录的 [相关接口.md](../筛选/相关接口.md)。
