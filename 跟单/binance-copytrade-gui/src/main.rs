//! 币安公开带单数据下载器。
//!
//! 这个程序不使用币安 API Key。它调用带单网页所使用的公开 BAPI 接口，
//! 将榜单全量数据导出为 Excel，并对自动筛选候选人抓取仓位历史和最近 30 天
//! 的操作记录。网络和 Excel 写入都在后台线程执行，界面始终保持可操作。

use std::{
    cmp::Ordering,
    collections::{HashMap, HashSet, VecDeque},
    fs,
    io::Cursor,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering as AtomicOrdering},
        Arc,
    },
    thread,
    time::Duration,
};

use anyhow::{anyhow, Context, Result};
use chrono::{Local, TimeZone};
use crossbeam_channel::{unbounded, Receiver, Sender};
use eframe::egui;
use image::{DynamicImage, ImageOutputFormat, Rgba, RgbaImage};
use rayon::prelude::*;
use rayon::ThreadPoolBuilder;
use reqwest::{
    blocking::Client,
    header::{HeaderMap, HeaderValue, ACCEPT, CONTENT_TYPE, ORIGIN, REFERER, USER_AGENT},
};
use rust_xlsxwriter::{Color, Format, FormatAlign, Image as XlsxImage, Workbook};
use serde_json::{json, Value};

const LIST_API: &str =
    "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/home-page/query-list";
const POSITION_API: &str = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/position-history";
const ORDER_API: &str = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history";

const PAGE_SIZE: usize = 20;
const POSITION_PAGE_SIZE: usize = 200;
const ORDER_PAGE_SIZE: usize = 500;
const RECENT_OPERATION_DAYS: i64 = 30;
const SPARKLINE_WIDTH: u32 = 200;
const SPARKLINE_HEIGHT: u32 = 80;

const ALL_HEADERS: &[&str] = &[
    "组合ID",
    "组合类型",
    "组合类型代码",
    "主页",
    "昵称",
    "头像URL",
    "当前跟随",
    "最大跟随",
    "收益率%",
    "盈亏额",
    "资产管理规模",
    "最大回撤%",
    "胜率%",
    "跟随者盈亏",
    "夏普比率",
    "API标签",
    "TradFi标签",
    "徽章",
    "徽章修改时间",
    "徽章跟随人数",
    "开始时间",
    "带单时长(天)",
    "AI摘要",
    "涨跌幅曲线",
    "曲线类型",
    "曲线点数",
    "曲线起点值",
    "曲线最新值",
    "曲线最低值",
    "曲线最高值",
];

const FILTERED_HEADERS: &[&str] = &[
    "来源",
    "主页",
    "昵称",
    "当前跟随",
    "最大跟随",
    "收益率%",
    "盈亏额",
    "资产管理规模",
    "最大回撤%",
    "胜率%",
    "跟随者盈亏",
    "夏普比率",
    "API标签",
    "TradFi标签",
    "徽章",
    "徽章修改时间",
    "徽章跟随人数",
    "开始时间",
    "带单时长(天)",
    "AI摘要",
    "仓位样本单数",
    "已平仓样本单数",
    "平均持仓时长",
    "平均每单收益率",
    "平均每单盈亏(100元)",
    "每单金额占账户比例",
    "最近30日操作数",
    "最近30日加仓判断",
    "加仓说明",
    "涨跌幅曲线",
];

#[derive(Clone, Debug)]
struct ExportConfig {
    output_dir: PathBuf,
    time_range: String,
    min_days: i64,
    min_roi: f64,
    max_mdd: f64,
    list_workers: usize,
    analysis_workers: usize,
    include_charts: bool,
    include_auto_filter: bool,
}

impl Default for ExportConfig {
    fn default() -> Self {
        Self {
            output_dir: PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("exports"),
            time_range: "365D".to_owned(),
            min_days: 60,
            min_roi: 100.0,
            max_mdd: 15.0,
            list_workers: 8,
            analysis_workers: 6,
            include_charts: true,
            include_auto_filter: true,
        }
    }
}

#[derive(Clone, Debug)]
struct ProgressState {
    phase: String,
    current: usize,
    total: usize,
}

impl Default for ProgressState {
    fn default() -> Self {
        Self {
            phase: "等待开始".to_owned(),
            current: 0,
            total: 0,
        }
    }
}

#[derive(Clone, Debug)]
struct ExportSummary {
    output_file: PathBuf,
    all_count: usize,
    base_candidate_count: usize,
    filtered_count: usize,
    skipped_count: usize,
}

enum WorkerEvent {
    Log(String),
    Progress(ProgressState),
    Finished(Result<ExportSummary, String>),
}

#[derive(Clone, Debug)]
struct ChartPoint {
    timestamp: i64,
    value: f64,
    data_type: String,
}

#[derive(Clone, Debug)]
struct PositionStats {
    total_positions: usize,
    closed_positions: usize,
    average_duration_ms: Option<f64>,
    average_roi_pct: Option<f64>,
    average_pnl_100: Option<f64>,
    average_margin_ratio_pct: Option<f64>,
}

impl PositionStats {
    fn no_data(total_positions: usize) -> Self {
        Self {
            total_positions,
            closed_positions: 0,
            average_duration_ms: None,
            average_roi_pct: None,
            average_pnl_100: None,
            average_margin_ratio_pct: None,
        }
    }
}

#[derive(Clone, Debug)]
struct GridResult {
    is_grid_or_martin: bool,
    add_count: usize,
    reason: String,
}

#[derive(Clone, Debug)]
struct AnalysisResult {
    item: Value,
    stats: PositionStats,
    recent_order_count: usize,
    grid: GridResult,
}

#[derive(Clone, Debug)]
enum Cell {
    Text(String),
    Number(f64),
    Url(String),
    Empty,
}

#[derive(Clone, Debug)]
struct SheetRow {
    cells: Vec<Cell>,
    chart: Vec<ChartPoint>,
}

struct CopyTradeApp {
    output_dir: String,
    time_range: String,
    min_days: i64,
    min_roi: f64,
    max_mdd: f64,
    list_workers: usize,
    analysis_workers: usize,
    include_charts: bool,
    include_auto_filter: bool,
    receiver: Option<Receiver<WorkerEvent>>,
    cancel: Option<Arc<AtomicBool>>,
    running: bool,
    progress: ProgressState,
    logs: VecDeque<String>,
    last_result: String,
}

impl CopyTradeApp {
    fn new(_cc: &eframe::CreationContext<'_>) -> Self {
        let config = ExportConfig::default();
        let mut logs = VecDeque::new();
        logs.push_back("就绪：点击“导出全部数据”开始抓取。".to_owned());
        logs.push_back("说明：最新操作记录始终只抓取最近 30 天。".to_owned());
        Self {
            output_dir: config.output_dir.display().to_string(),
            time_range: config.time_range,
            min_days: config.min_days,
            min_roi: config.min_roi,
            max_mdd: config.max_mdd,
            list_workers: config.list_workers,
            analysis_workers: config.analysis_workers,
            include_charts: config.include_charts,
            include_auto_filter: config.include_auto_filter,
            receiver: None,
            cancel: None,
            running: false,
            progress: ProgressState::default(),
            logs,
            last_result: String::new(),
        }
    }

    fn config(&self) -> ExportConfig {
        ExportConfig {
            output_dir: PathBuf::from(self.output_dir.trim()),
            time_range: self.time_range.clone(),
            min_days: self.min_days.max(0),
            min_roi: self.min_roi,
            max_mdd: self.max_mdd.max(0.0),
            list_workers: self.list_workers.clamp(1, 32),
            analysis_workers: self.analysis_workers.clamp(1, 16),
            include_charts: self.include_charts,
            include_auto_filter: self.include_auto_filter,
        }
    }

    fn start_export(&mut self) {
        if self.output_dir.trim().is_empty() {
            self.last_result = "请先填写导出目录。".to_owned();
            return;
        }
        let config = self.config();
        let (sender, receiver) = unbounded();
        let cancel = Arc::new(AtomicBool::new(false));
        let worker_cancel = Arc::clone(&cancel);
        self.receiver = Some(receiver);
        self.cancel = Some(cancel);
        self.running = true;
        self.progress = ProgressState {
            phase: "准备中".to_owned(),
            current: 0,
            total: 0,
        };
        self.last_result.clear();
        self.push_log(format!(
            "开始导出：榜单周期 {}，目录 {}",
            config.time_range,
            config.output_dir.display()
        ));

        thread::spawn(move || {
            let result = run_export(config, sender.clone(), worker_cancel)
                .map_err(|error| format!("{error:#}"));
            let _ = sender.send(WorkerEvent::Finished(result));
        });
    }

    fn push_log(&mut self, message: impl Into<String>) {
        self.logs.push_back(message.into());
        while self.logs.len() > 1_000 {
            self.logs.pop_front();
        }
    }

    fn poll_worker(&mut self) {
        let mut drained = Vec::new();
        if let Some(receiver) = &self.receiver {
            while let Ok(event) = receiver.try_recv() {
                drained.push(event);
            }
        }
        for event in drained {
            match event {
                WorkerEvent::Log(message) => self.push_log(message),
                WorkerEvent::Progress(progress) => self.progress = progress,
                WorkerEvent::Finished(result) => {
                    self.running = false;
                    self.cancel = None;
                    self.receiver = None;
                    match result {
                        Ok(summary) => {
                            self.last_result = format!(
                                "已完成：全量 {} 条，基础候选 {} 条，自动筛选 {} 条；文件：{}",
                                summary.all_count,
                                summary.base_candidate_count,
                                summary.filtered_count,
                                summary.output_file.display()
                            );
                            self.push_log(format!(
                                "完成：自动筛选跳过 {} 条（无完整仓位数据、近30天加仓过多或平均每单收益为负）。",
                                summary.skipped_count
                            ));
                        }
                        Err(error) => {
                            self.last_result = format!("导出未完成：{error}");
                            self.push_log(
                                "任务已停止。请根据上方最后一条错误日志调整后重试。".to_owned(),
                            );
                        }
                    }
                }
            }
        }
    }
}

impl eframe::App for CopyTradeApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.poll_worker();
        if self.running {
            ctx.request_repaint_after(Duration::from_millis(100));
        }

        egui::TopBottomPanel::top("title").show(ctx, |ui| {
            ui.add_space(8.0);
            ui.heading("币安带单数据下载器");
            ui.label("公开数据整理工具 · Rust 原生 GUI · 全量导出时显示实时日志与进度");
            ui.add_space(6.0);
        });

        egui::CentralPanel::default().show(ctx, |ui| {
            ui.add_enabled_ui(!self.running, |ui| {
                ui.group(|ui| {
                    ui.heading("导出设置");
                    egui::Grid::new("settings_grid").num_columns(2).spacing([12.0, 8.0]).show(ui, |ui| {
                        ui.label("导出目录");
                        ui.add(egui::TextEdit::singleline(&mut self.output_dir).desired_width(f32::INFINITY));
                        ui.end_row();

                        ui.label("榜单收益周期");
                        egui::ComboBox::from_id_source("time_range")
                            .selected_text(&self.time_range)
                            .show_ui(ui, |ui| {
                                for value in ["7D", "30D", "90D", "365D"] {
                                    ui.selectable_value(&mut self.time_range, value.to_owned(), value);
                                }
                            });
                        ui.end_row();

                        ui.label("最少带单天数");
                        ui.add(egui::DragValue::new(&mut self.min_days).speed(1).clamp_range(0..=10_000));
                        ui.end_row();

                        ui.label("最低收益率 %");
                        ui.add(egui::DragValue::new(&mut self.min_roi).speed(1.0).suffix(" %"));
                        ui.end_row();

                        ui.label("最高最大回撤 %");
                        ui.add(egui::DragValue::new(&mut self.max_mdd).speed(0.5).clamp_range(0.0..=100.0).suffix(" %"));
                        ui.end_row();

                        ui.label("列表并发数");
                        ui.add(egui::DragValue::new(&mut self.list_workers).speed(1).clamp_range(1..=32));
                        ui.end_row();

                        ui.label("分析并发数");
                        ui.add(egui::DragValue::new(&mut self.analysis_workers).speed(1).clamp_range(1..=16));
                        ui.end_row();
                    });
                    ui.horizontal(|ui| {
                        ui.checkbox(&mut self.include_charts, "在 Excel 嵌入 200×80 曲线图");
                        ui.checkbox(&mut self.include_auto_filter, "生成自动筛选结果工作表");
                    });
                });
            });

            ui.add_space(8.0);
            ui.group(|ui| {
                ui.heading("数据口径");
                ui.label("“全部带单数据”按上方榜单周期抓取所有列表页；“最新操作记录”无论榜单周期为何，始终固定为最近 30 天。");
                ui.label("自动筛选：排除私有组合，符合基础阈值后抓取仓位历史和最近30日操作，剔除疑似网格/马丁及平均每单收益为负的组合。");
            });

            ui.add_space(10.0);
            ui.horizontal(|ui| {
                if ui.add_enabled(!self.running, egui::Button::new("导出全部数据").min_size(egui::vec2(150.0, 32.0))).clicked() {
                    self.start_export();
                }
                if ui.add_enabled(self.running, egui::Button::new("请求取消").min_size(egui::vec2(100.0, 32.0))).clicked() {
                    if let Some(cancel) = &self.cancel {
                        cancel.store(true, AtomicOrdering::SeqCst);
                        self.push_log("已请求取消：当前网络请求或 Excel 写入完成后会停止。".to_owned());
                    }
                }
                if self.running {
                    ui.spinner();
                    ui.label("后台任务运行中");
                }
            });

            ui.add_space(8.0);
            let fraction = if self.progress.total == 0 { 0.0 } else { self.progress.current as f32 / self.progress.total as f32 };
            ui.add(egui::ProgressBar::new(fraction.clamp(0.0, 1.0)).text(format!(
                "{}  {}/{}", self.progress.phase, self.progress.current, self.progress.total
            )));
            if !self.last_result.is_empty() {
                ui.add_space(5.0);
                ui.label(&self.last_result);
            }

            ui.add_space(10.0);
            ui.separator();
            ui.label("运行日志");
            egui::ScrollArea::vertical().stick_to_bottom(true).max_height(250.0).show(ui, |ui| {
                for line in &self.logs {
                    ui.monospace(line);
                }
            });
        });
    }
}

fn main() -> eframe::Result<()> {
    let native_options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([920.0, 760.0])
            .with_min_inner_size([760.0, 600.0]),
        ..Default::default()
    };
    eframe::run_native(
        "币安带单数据下载器",
        native_options,
        Box::new(|cc| Box::new(CopyTradeApp::new(cc))),
    )
}

#[derive(Clone)]
struct ApiClient {
    client: Client,
    cancel: Arc<AtomicBool>,
}

impl ApiClient {
    fn new(cancel: Arc<AtomicBool>) -> Result<Self> {
        let mut headers = HeaderMap::new();
        headers.insert(USER_AGENT, HeaderValue::from_static("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0 Safari/537.36"));
        headers.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        headers.insert(ACCEPT, HeaderValue::from_static("application/json"));
        headers.insert(ORIGIN, HeaderValue::from_static("https://www.binance.com"));
        headers.insert(
            REFERER,
            HeaderValue::from_static("https://www.binance.com/zh-CN/copy-trading"),
        );
        headers.insert("lang", HeaderValue::from_static("zh-CN"));
        let client = Client::builder()
            .default_headers(headers)
            .timeout(Duration::from_secs(35))
            .build()
            .context("无法初始化 HTTPS 客户端")?;
        Ok(Self { client, cancel })
    }

    fn check_cancelled(&self) -> Result<()> {
        if self.cancel.load(AtomicOrdering::SeqCst) {
            Err(anyhow!("用户取消了导出"))
        } else {
            Ok(())
        }
    }

    fn post_data(&self, endpoint: &str, payload: &Value) -> Result<Value> {
        let mut last_error = String::new();
        for attempt in 1..=3 {
            self.check_cancelled()?;
            let response = self.client.post(endpoint).json(payload).send();
            match response {
                Ok(response) => {
                    let status = response.status();
                    match response.text() {
                        Ok(body) if status.is_success() => {
                            match serde_json::from_str::<Value>(&body) {
                                Ok(value) if api_success(&value) => {
                                    return Ok(value.get("data").cloned().unwrap_or(Value::Null))
                                }
                                Ok(value) => {
                                    last_error = format!(
                                        "接口返回 code={} message={}",
                                        json_string(value.get("code").unwrap_or(&Value::Null)),
                                        json_string(value.get("message").unwrap_or(&Value::Null))
                                    );
                                }
                                Err(error) => last_error = format!("接口响应不是 JSON：{error}"),
                            }
                        }
                        Ok(body) => {
                            last_error =
                                format!("HTTP {}：{}", status, truncate_for_log(&body, 240))
                        }
                        Err(error) => last_error = format!("读取响应失败：{error}"),
                    }
                }
                Err(error) => last_error = format!("网络请求失败：{error}"),
            }
            if attempt < 3 {
                thread::sleep(Duration::from_millis(600 * attempt));
            }
        }
        Err(anyhow!(
            "请求 {} 失败（重试 3 次）：{}",
            endpoint,
            last_error
        ))
    }
}

fn run_export(
    config: ExportConfig,
    sender: Sender<WorkerEvent>,
    cancel: Arc<AtomicBool>,
) -> Result<ExportSummary> {
    emit_log(&sender, "初始化公开接口客户端…");
    let api = ApiClient::new(Arc::clone(&cancel))?;

    emit_progress(&sender, "抓取全量带单列表", 0, 0);
    let mut all_items = fetch_all_portfolios(&api, &config, &sender)?;
    check_cancel(&cancel)?;
    sort_items(&mut all_items);
    emit_log(
        &sender,
        format!("全量列表完成：{} 个唯一带单组合。", all_items.len()),
    );

    let base_candidates: Vec<Value> = all_items
        .iter()
        .filter(|item| passes_base_filter(item, &config))
        .cloned()
        .collect();
    emit_log(
        &sender,
        format!(
            "基础筛选完成：{} / {} 条进入深度分析。",
            base_candidates.len(),
            all_items.len()
        ),
    );

    let analyses = if config.include_auto_filter && !base_candidates.is_empty() {
        analyze_candidates(&api, base_candidates.clone(), &config, &sender)?
    } else {
        if config.include_auto_filter {
            emit_log(
                &sender,
                "没有符合基础阈值的组合，自动筛选表将为空。".to_owned(),
            );
        } else {
            emit_log(
                &sender,
                "已关闭自动筛选：仅导出全量带单数据和导出说明。".to_owned(),
            );
        }
        Vec::new()
    };
    check_cancel(&cancel)?;

    let filtered: Vec<AnalysisResult> = analyses
        .iter()
        .filter(|analysis| is_auto_selected(analysis))
        .cloned()
        .collect();
    let skipped_count = base_candidates.len().saturating_sub(filtered.len());
    emit_log(
        &sender,
        format!(
            "自动筛选完成：{} 条保留，{} 条未保留。",
            filtered.len(),
            skipped_count
        ),
    );

    let all_rows = build_all_rows(&all_items, &config.time_range);
    let filtered_rows = build_filtered_rows(&filtered, &config.time_range);
    let output_file = choose_output_path(&config.output_dir)?;
    emit_log(
        &sender,
        format!("开始写入 Excel：{}", output_file.display()),
    );
    write_workbook(
        &output_file,
        &config,
        &all_rows,
        if config.include_auto_filter {
            Some(&filtered_rows)
        } else {
            None
        },
        &sender,
        &cancel,
    )?;
    emit_log(&sender, format!("已保存 Excel：{}", output_file.display()));

    Ok(ExportSummary {
        output_file,
        all_count: all_items.len(),
        base_candidate_count: base_candidates.len(),
        filtered_count: filtered.len(),
        skipped_count,
    })
}

fn fetch_all_portfolios(
    api: &ApiClient,
    config: &ExportConfig,
    sender: &Sender<WorkerEvent>,
) -> Result<Vec<Value>> {
    let first = fetch_list_page(api, &config.time_range, 1)?;
    let total = json_usize(first.get("total")).unwrap_or(0);
    let pages = ((total + PAGE_SIZE.saturating_sub(1)) / PAGE_SIZE).max(1);
    let mut items = json_list(&first, "list");
    emit_log(
        sender,
        format!("列表接口返回 total={}，计划抓取 {} 页。", total, pages),
    );
    emit_progress(sender, "抓取全量带单列表", 1, pages);

    if pages > 1 {
        let completed = AtomicUsize::new(1);
        let pool = ThreadPoolBuilder::new()
            .num_threads(config.list_workers)
            .build()
            .context("无法创建列表抓取线程池")?;
        let remaining: Vec<Vec<Value>> = pool.install(|| {
            (2..=pages)
                .into_par_iter()
                .map(|page| {
                    if api.cancel.load(AtomicOrdering::SeqCst) {
                        return Vec::new();
                    }
                    let page_items = match fetch_list_page(api, &config.time_range, page) {
                        Ok(data) => json_list(&data, "list"),
                        Err(error) => {
                            emit_log(sender, format!("列表第 {page} 页失败，已跳过：{error:#}"));
                            Vec::new()
                        }
                    };
                    let done = completed.fetch_add(1, AtomicOrdering::SeqCst) + 1;
                    if done % 10 == 0 || done == pages {
                        emit_progress(sender, "抓取全量带单列表", done, pages);
                    }
                    page_items
                })
                .collect()
        });
        check_cancel(&api.cancel)?;
        for page_items in remaining {
            items.extend(page_items);
        }
    }

    let raw_count = items.len();
    let mut seen = HashSet::new();
    items.retain(|item| {
        let id = json_string(item.get("leadPortfolioId").unwrap_or(&Value::Null));
        !id.is_empty() && seen.insert(id)
    });
    let duplicate_count = raw_count.saturating_sub(items.len());
    if duplicate_count > 0 {
        emit_log(
            sender,
            format!("翻页过程中发现 {duplicate_count} 条重复组合，已按组合 ID 去重。"),
        );
    }
    if total > 0 && total != items.len() {
        emit_log(
            sender,
            format!(
                "提示：初始 total={total}，实际唯一组合={}；榜单实时变动可能导致差异。",
                items.len()
            ),
        );
    }
    Ok(items)
}

fn fetch_list_page(api: &ApiClient, time_range: &str, page_number: usize) -> Result<Value> {
    let payload = json!({
        "pageNumber": page_number,
        "pageSize": PAGE_SIZE,
        "timeRange": time_range,
        "dataType": "PNL",
        "favoriteOnly": false,
        "hideFull": false,
        "nickname": "",
        "order": "DESC",
        "userAsset": 0,
        "portfolioType": "ALL",
        "useAiRecommended": false,
    });
    api.post_data(LIST_API, &payload)
}

fn analyze_candidates(
    api: &ApiClient,
    candidates: Vec<Value>,
    config: &ExportConfig,
    sender: &Sender<WorkerEvent>,
) -> Result<Vec<AnalysisResult>> {
    let total = candidates.len();
    emit_progress(sender, "分析自动筛选候选", 0, total);
    let completed = AtomicUsize::new(0);
    let pool = ThreadPoolBuilder::new()
        .num_threads(config.analysis_workers)
        .build()
        .context("无法创建带单分析线程池")?;

    let results: Vec<Option<AnalysisResult>> = pool.install(|| {
        candidates
            .into_par_iter()
            .map(|item| {
                let id = json_string(item.get("leadPortfolioId").unwrap_or(&Value::Null));
                let nickname = json_string(item.get("nickname").unwrap_or(&Value::Null));
                let analysis = analyze_candidate(api, item);
                let done = completed.fetch_add(1, AtomicOrdering::SeqCst) + 1;
                if done % 5 == 0 || done == total {
                    emit_progress(sender, "分析自动筛选候选", done, total);
                }
                match analysis {
                    Ok(analysis) => {
                        emit_log(
                            sender,
                            format!(
                                "已分析 {done}/{total}：{} ({})",
                                display_name(&nickname),
                                id
                            ),
                        );
                        Some(analysis)
                    }
                    Err(error) => {
                        emit_log(
                            sender,
                            format!(
                                "分析失败，已不纳入自动筛选：{} ({})：{error:#}",
                                display_name(&nickname),
                                id
                            ),
                        );
                        None
                    }
                }
            })
            .collect()
    });
    check_cancel(&api.cancel)?;
    Ok(results.into_iter().flatten().collect())
}

fn analyze_candidate(api: &ApiClient, item: Value) -> Result<AnalysisResult> {
    api.check_cancelled()?;
    let portfolio_id = json_string(item.get("leadPortfolioId").unwrap_or(&Value::Null));
    if portfolio_id.is_empty() {
        return Err(anyhow!("组合 ID 为空"));
    }
    let positions = fetch_all_positions(api, &portfolio_id)?;
    let stats = analyze_positions(&positions, json_f64(item.get("aum")));
    let orders = fetch_recent_orders(api, &portfolio_id, now_millis())?;
    let grid = detect_grid_or_martin(&orders);
    Ok(AnalysisResult {
        item,
        stats,
        recent_order_count: orders.len(),
        grid,
    })
}

fn fetch_all_positions(api: &ApiClient, portfolio_id: &str) -> Result<Vec<Value>> {
    let first = fetch_position_page(api, portfolio_id, 1)?;
    let total = json_usize(first.get("total")).unwrap_or(0);
    let pages = ((total + POSITION_PAGE_SIZE.saturating_sub(1)) / POSITION_PAGE_SIZE).max(1);
    let mut positions = json_list(&first, "list");
    for page in 2..=pages {
        api.check_cancelled()?;
        let data = fetch_position_page(api, portfolio_id, page)?;
        let page_positions = json_list(&data, "list");
        if page_positions.is_empty() {
            break;
        }
        positions.extend(page_positions);
    }
    Ok(positions)
}

fn fetch_position_page(api: &ApiClient, portfolio_id: &str, page_number: usize) -> Result<Value> {
    let payload = json!({
        "pageNumber": page_number,
        "pageSize": POSITION_PAGE_SIZE,
        "portfolioId": portfolio_id,
        "sort": "OPENING",
    });
    api.post_data(POSITION_API, &payload)
}

fn build_recent_orders_payload(portfolio_id: &str, end_time: i64) -> Value {
    json!({
        "portfolioId": portfolio_id,
        "startTime": end_time - RECENT_OPERATION_DAYS * 24 * 60 * 60 * 1000,
        "endTime": end_time,
        "pageSize": ORDER_PAGE_SIZE,
    })
}

fn fetch_recent_orders(api: &ApiClient, portfolio_id: &str, end_time: i64) -> Result<Vec<Value>> {
    let payload = build_recent_orders_payload(portfolio_id, end_time);
    let data = api.post_data(ORDER_API, &payload)?;
    Ok(json_list(&data, "list"))
}

fn analyze_positions(positions: &[Value], aum: Option<f64>) -> PositionStats {
    let mut total_duration = 0.0;
    let mut duration_count = 0usize;
    let mut total_roi = 0.0;
    let mut total_pnl_100 = 0.0;
    let mut total_margin_ratio = 0.0;
    let mut valid_closed_count = 0usize;

    for position in positions {
        let status = json_string(position.get("status").unwrap_or(&Value::Null));
        if !status.eq_ignore_ascii_case("All Closed") {
            continue;
        }

        let Some(avg_cost) = json_f64(position.get("avgCost")) else {
            continue;
        };
        let Some(avg_close) = json_f64(position.get("avgClosePrice")) else {
            continue;
        };
        if avg_cost <= 0.0 || avg_close <= 0.0 {
            continue;
        }
        let leverage = json_f64(position.get("leverage")).unwrap_or(1.0).max(1.0);
        let side = json_string(position.get("side").unwrap_or(&Value::Null));
        let raw_return = if side.eq_ignore_ascii_case("Short") {
            (avg_cost - avg_close) / avg_cost
        } else {
            (avg_close - avg_cost) / avg_cost
        };
        let leveraged_return = raw_return * leverage;
        total_roi += leveraged_return;
        total_pnl_100 += leveraged_return * 100.0;
        valid_closed_count += 1;

        let opened = json_i64(position.get("opened"));
        let closed = json_i64(position.get("closed"));
        if let (Some(opened), Some(closed)) = (opened, closed) {
            if closed >= opened {
                total_duration += (closed - opened) as f64;
                duration_count += 1;
            }
        }

        if let (Some(max_open_interest), Some(aum)) =
            (json_f64(position.get("maxOpenInterest")), aum)
        {
            if aum > 0.0 {
                let margin = avg_cost * max_open_interest / leverage;
                total_margin_ratio += margin / aum;
            }
        }
    }

    if valid_closed_count == 0 {
        return PositionStats::no_data(positions.len());
    }

    PositionStats {
        total_positions: positions.len(),
        closed_positions: valid_closed_count,
        average_duration_ms: (duration_count > 0).then_some(total_duration / duration_count as f64),
        average_roi_pct: Some(total_roi / valid_closed_count as f64 * 100.0),
        average_pnl_100: Some(total_pnl_100 / valid_closed_count as f64),
        average_margin_ratio_pct: aum
            .filter(|value| *value > 0.0)
            .map(|_| total_margin_ratio / valid_closed_count as f64 * 100.0),
    }
}

fn detect_grid_or_martin(orders: &[Value]) -> GridResult {
    if orders.is_empty() {
        return GridResult {
            is_grid_or_martin: false,
            add_count: 0,
            reason: String::new(),
        };
    }

    let mut by_symbol: HashMap<String, Vec<&Value>> = HashMap::new();
    for order in orders {
        let symbol = json_string(order.get("symbol").unwrap_or(&Value::Null));
        if !symbol.is_empty() {
            by_symbol.entry(symbol).or_default().push(order);
        }
    }

    let mut all_adds = 0usize;
    let mut subthreshold_reasons = Vec::new();
    for (symbol, symbol_orders) in &mut by_symbol {
        symbol_orders.sort_by_key(|order| order_timestamp(order));
        let mut long_open = false;
        let mut short_open = false;
        let mut last_long_open = 0i64;
        let mut last_short_open = 0i64;
        let mut long_adds = 0usize;
        let mut short_adds = 0usize;

        for order in symbol_orders {
            let side = json_string(order.get("side").unwrap_or(&Value::Null)).to_uppercase();
            let position_side =
                json_string(order.get("positionSide").unwrap_or(&Value::Null)).to_uppercase();
            let pnl = json_f64(order.get("totalPnl")).unwrap_or(0.0);
            let order_time = order_timestamp(order);
            let long_side = position_side == "LONG" || position_side == "BOTH";
            let short_side = position_side == "SHORT" || position_side == "BOTH";

            let is_open_long = side == "BUY" && long_side && pnl.abs() < f64::EPSILON;
            let is_open_short = side == "SELL" && short_side && pnl.abs() < f64::EPSILON;
            let is_close_long = side == "SELL" && long_side && pnl.abs() >= f64::EPSILON;
            let is_close_short = side == "BUY" && short_side && pnl.abs() >= f64::EPSILON;

            if is_open_long {
                if long_open {
                    if order_time - last_long_open > 60_000 {
                        long_adds += 1;
                        last_long_open = order_time;
                    }
                } else {
                    long_open = true;
                    last_long_open = order_time;
                }
            }
            if is_open_short {
                if short_open {
                    if order_time - last_short_open > 60_000 {
                        short_adds += 1;
                        last_short_open = order_time;
                    }
                } else {
                    short_open = true;
                    last_short_open = order_time;
                }
            }
            if is_close_long {
                long_open = false;
            }
            if is_close_short {
                short_open = false;
            }
        }

        let symbol_adds = long_adds + short_adds;
        all_adds += symbol_adds;
        if symbol_adds >= 5 {
            let mut pieces = Vec::new();
            if long_adds > 0 {
                pieces.push(format!("多 {} 次", long_adds));
            }
            if short_adds > 0 {
                pieces.push(format!("空 {} 次", short_adds));
            }
            return GridResult {
                is_grid_or_martin: true,
                add_count: all_adds,
                reason: format!("{symbol} 在最近30日检测到加仓：{}", pieces.join("；")),
            };
        }
        if symbol_adds > 0 {
            subthreshold_reasons.push(format!("{symbol} {symbol_adds} 次"));
        }
    }

    GridResult {
        is_grid_or_martin: false,
        add_count: all_adds,
        reason: if subthreshold_reasons.is_empty() {
            "未发现补仓".to_owned()
        } else {
            format!(
                "检测到补仓但未达到 5 次阈值：{}",
                subthreshold_reasons.join("；")
            )
        },
    }
}

fn order_timestamp(order: &Value) -> i64 {
    json_i64(order.get("orderTime"))
        .or_else(|| json_i64(order.get("orderUpdateTime")))
        .unwrap_or(0)
}

fn is_auto_selected(analysis: &AnalysisResult) -> bool {
    analysis.stats.closed_positions > 0
        && !analysis.grid.is_grid_or_martin
        && analysis.stats.average_roi_pct.unwrap_or(f64::NEG_INFINITY) >= 0.0
}

fn passes_base_filter(item: &Value, config: &ExportConfig) -> bool {
    let portfolio_type = json_string(item.get("portfolioType").unwrap_or(&Value::Null));
    if portfolio_type.eq_ignore_ascii_case("PRIVATE") {
        return false;
    }
    let Some(roi) = json_f64(item.get("roi")) else {
        return false;
    };
    let Some(mdd) = json_f64(item.get("mdd")) else {
        return false;
    };
    let Some(days) = days_since(json_i64(item.get("startTime"))) else {
        return false;
    };
    roi > config.min_roi && mdd <= config.max_mdd && days >= config.min_days as f64
}

fn sort_items(items: &mut [Value]) {
    items.sort_by(|left, right| {
        let right_roi = json_f64(right.get("roi")).unwrap_or(f64::NEG_INFINITY);
        let left_roi = json_f64(left.get("roi")).unwrap_or(f64::NEG_INFINITY);
        right_roi
            .partial_cmp(&left_roi)
            .unwrap_or(Ordering::Equal)
            .then_with(|| {
                let left_mdd = json_f64(left.get("mdd")).unwrap_or(f64::INFINITY);
                let right_mdd = json_f64(right.get("mdd")).unwrap_or(f64::INFINITY);
                left_mdd.partial_cmp(&right_mdd).unwrap_or(Ordering::Equal)
            })
    });
}

fn build_all_rows(items: &[Value], time_range: &str) -> Vec<SheetRow> {
    items
        .iter()
        .map(|item| {
            let id = json_string(item.get("leadPortfolioId").unwrap_or(&Value::Null));
            let chart = chart_points(item);
            let chart_summary = summarize_chart(&chart);
            SheetRow {
                cells: vec![
                    Cell::Text(id.clone()),
                    Cell::Text(
                        portfolio_type_name(&json_string(
                            item.get("portfolioType").unwrap_or(&Value::Null),
                        ))
                        .to_owned(),
                    ),
                    Cell::Text(json_string(
                        item.get("portfolioType").unwrap_or(&Value::Null),
                    )),
                    optional_url(&id, time_range),
                    text_cell(item.get("nickname")),
                    text_cell(item.get("avatarUrl")),
                    number_cell(item.get("currentCopyCount")),
                    number_cell(item.get("maxCopyCount")),
                    number_cell(item.get("roi")),
                    number_cell(item.get("pnl")),
                    number_cell(item.get("aum")),
                    number_cell(item.get("mdd")),
                    number_cell(item.get("winRate")),
                    number_cell(item.get("copierPnl")),
                    number_cell(item.get("sharpRatio")),
                    text_cell(item.get("apiKeyTag")),
                    text_cell(item.get("tradFiTag")),
                    text_cell(item.get("badgeName")),
                    time_cell(item.get("badgeModifyTime")),
                    number_cell(item.get("badgeCopierCount")),
                    time_cell(item.get("startTime")),
                    days_cell(item.get("startTime")),
                    text_cell(item.get("aiSummary")),
                    Cell::Empty,
                    Cell::Text(chart_summary.types),
                    Cell::Number(chart_summary.count as f64),
                    option_number_cell(chart_summary.first),
                    option_number_cell(chart_summary.latest),
                    option_number_cell(chart_summary.minimum),
                    option_number_cell(chart_summary.maximum),
                ],
                chart,
            }
        })
        .collect()
}

fn build_filtered_rows(results: &[AnalysisResult], time_range: &str) -> Vec<SheetRow> {
    let mut rows: Vec<SheetRow> = results
        .iter()
        .map(|result| {
            let item = &result.item;
            let id = json_string(item.get("leadPortfolioId").unwrap_or(&Value::Null));
            let chart = chart_points(item);
            let grid_label = if result.grid.is_grid_or_martin {
                format!("疑似网格/马丁（{} 次）", result.grid.add_count)
            } else if result.grid.add_count > 0 {
                format!("未发现（{} 次，未达阈值）", result.grid.add_count)
            } else {
                "未发现（0 次）".to_owned()
            };
            SheetRow {
                cells: vec![
                    Cell::Text(
                        if json_string(item.get("portfolioType").unwrap_or(&Value::Null))
                            == "SIGNAL"
                        {
                            "信号".to_owned()
                        } else {
                            "带单列表".to_owned()
                        },
                    ),
                    optional_url(&id, time_range),
                    text_cell(item.get("nickname")),
                    number_cell(item.get("currentCopyCount")),
                    number_cell(item.get("maxCopyCount")),
                    number_cell(item.get("roi")),
                    number_cell(item.get("pnl")),
                    number_cell(item.get("aum")),
                    number_cell(item.get("mdd")),
                    number_cell(item.get("winRate")),
                    number_cell(item.get("copierPnl")),
                    number_cell(item.get("sharpRatio")),
                    text_cell(item.get("apiKeyTag")),
                    text_cell(item.get("tradFiTag")),
                    text_cell(item.get("badgeName")),
                    time_cell(item.get("badgeModifyTime")),
                    number_cell(item.get("badgeCopierCount")),
                    time_cell(item.get("startTime")),
                    days_cell(item.get("startTime")),
                    text_cell(item.get("aiSummary")),
                    Cell::Number(result.stats.total_positions as f64),
                    Cell::Number(result.stats.closed_positions as f64),
                    result
                        .stats
                        .average_duration_ms
                        .map(format_duration)
                        .map(Cell::Text)
                        .unwrap_or_else(|| Cell::Text("无已平仓数据".to_owned())),
                    option_number_cell(result.stats.average_roi_pct),
                    option_number_cell(result.stats.average_pnl_100),
                    option_number_cell(result.stats.average_margin_ratio_pct),
                    Cell::Number(result.recent_order_count as f64),
                    Cell::Text(grid_label),
                    Cell::Text(result.grid.reason.clone()),
                    Cell::Empty,
                ],
                chart,
            }
        })
        .collect();
    rows.sort_by(|left, right| {
        let left_roi = match left.cells.get(5) {
            Some(Cell::Number(value)) => *value,
            _ => f64::NEG_INFINITY,
        };
        let right_roi = match right.cells.get(5) {
            Some(Cell::Number(value)) => *value,
            _ => f64::NEG_INFINITY,
        };
        right_roi.partial_cmp(&left_roi).unwrap_or(Ordering::Equal)
    });
    rows
}

#[derive(Default)]
struct ChartSummary {
    types: String,
    count: usize,
    first: Option<f64>,
    latest: Option<f64>,
    minimum: Option<f64>,
    maximum: Option<f64>,
}

fn chart_points(item: &Value) -> Vec<ChartPoint> {
    let Some(points) = item.get("chartItems").and_then(Value::as_array) else {
        return Vec::new();
    };
    let mut parsed: Vec<ChartPoint> = points
        .iter()
        .enumerate()
        .filter_map(|(index, point)| {
            let value = json_f64(point.get("value"))?;
            value.is_finite().then(|| ChartPoint {
                timestamp: json_i64(point.get("dateTime")).unwrap_or(index as i64),
                value,
                data_type: json_string(point.get("dataType").unwrap_or(&Value::Null)),
            })
        })
        .collect();
    parsed.sort_by_key(|point| point.timestamp);
    parsed
}

fn summarize_chart(points: &[ChartPoint]) -> ChartSummary {
    if points.is_empty() {
        return ChartSummary::default();
    }
    let mut types = Vec::new();
    for point in points {
        if !point.data_type.is_empty() && !types.iter().any(|value| value == &point.data_type) {
            types.push(point.data_type.clone());
        }
    }
    let values: Vec<f64> = points.iter().map(|point| point.value).collect();
    ChartSummary {
        types: types.join(", "),
        count: values.len(),
        first: values.first().copied(),
        latest: values.last().copied(),
        minimum: values.iter().copied().reduce(f64::min),
        maximum: values.iter().copied().reduce(f64::max),
    }
}

fn write_workbook(
    output_path: &Path,
    config: &ExportConfig,
    all_rows: &[SheetRow],
    filtered_rows: Option<&[SheetRow]>,
    sender: &Sender<WorkerEvent>,
    cancel: &Arc<AtomicBool>,
) -> Result<()> {
    let mut workbook = Workbook::new();
    let chart_total = if config.include_charts {
        all_rows.len() + filtered_rows.map_or(0, |rows| rows.len())
    } else {
        0
    };
    let mut chart_progress = 0usize;

    write_data_sheet(
        &mut workbook,
        "全部带单数据",
        ALL_HEADERS,
        all_rows,
        config.include_charts,
        &mut chart_progress,
        chart_total,
        sender,
        cancel,
    )?;
    if let Some(filtered_rows) = filtered_rows {
        write_data_sheet(
            &mut workbook,
            "自动筛选结果",
            FILTERED_HEADERS,
            filtered_rows,
            config.include_charts,
            &mut chart_progress,
            chart_total,
            sender,
            cancel,
        )?;
    }
    write_notes_sheet(
        &mut workbook,
        config,
        all_rows.len(),
        filtered_rows.map_or(0, |rows| rows.len()),
    )?;

    check_cancel(cancel)?;
    emit_progress(sender, "保存 Excel 文件", 0, 1);
    workbook
        .save(output_path)
        .with_context(|| format!("无法保存 Excel：{}", output_path.display()))?;
    emit_progress(sender, "保存 Excel 文件", 1, 1);
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn write_data_sheet(
    workbook: &mut Workbook,
    name: &str,
    headers: &[&str],
    rows: &[SheetRow],
    include_charts: bool,
    chart_progress: &mut usize,
    chart_total: usize,
    sender: &Sender<WorkerEvent>,
    cancel: &Arc<AtomicBool>,
) -> Result<()> {
    let header_format = Format::new()
        .set_bold()
        .set_font_color(Color::RGB(0xFFFFFF))
        .set_background_color(Color::RGB(0x1F4E78))
        .set_align(FormatAlign::Center)
        .set_text_wrap();
    let text_format = Format::new().set_text_wrap();
    let number_format = Format::new().set_num_format("#,##0.00");
    let integer_format = Format::new().set_num_format("#,##0");
    let worksheet = workbook.add_worksheet();
    worksheet.set_name(name)?;
    worksheet.set_freeze_panes(1, 0)?;
    worksheet.set_row_height(0, 28.0)?;

    for (column, header) in headers.iter().enumerate() {
        worksheet.write_string_with_format(0, column as u16, *header, &header_format)?;
        worksheet.set_column_width(column as u16, column_width(header))?;
    }

    let chart_column = headers
        .iter()
        .position(|header| *header == "涨跌幅曲线")
        .map(|column| column as u16);
    let sheet_total = rows.len();
    emit_progress(sender, format!("写入工作表：{name}"), 0, sheet_total);
    for (index, row) in rows.iter().enumerate() {
        check_cancel(cancel)?;
        let row_number = index as u32 + 1;
        for (column, cell) in row.cells.iter().enumerate() {
            write_cell(
                worksheet,
                row_number,
                column as u16,
                cell,
                &text_format,
                &number_format,
                &integer_format,
            )?;
        }
        if include_charts {
            if let Some(chart_column) = chart_column {
                worksheet.set_row_height(row_number, 61.0)?;
                match make_sparkline(&row.chart) {
                    Ok(png) => {
                        let image = XlsxImage::new_from_buffer(&png).context("无法读取曲线图片")?;
                        worksheet.insert_image(row_number, chart_column, &image)?;
                    }
                    Err(error) => emit_log(
                        sender,
                        format!("{name} 第 {} 行曲线生成失败：{error:#}", index + 1),
                    ),
                }
                *chart_progress += 1;
                if *chart_progress % 20 == 0 || *chart_progress == chart_total {
                    emit_progress(sender, "嵌入 200×80 曲线图", *chart_progress, chart_total);
                }
            }
        }
        if (index + 1) % 250 == 0 || index + 1 == sheet_total {
            emit_progress(
                sender,
                format!("写入工作表：{name}"),
                index + 1,
                sheet_total,
            );
        }
    }
    if !rows.is_empty() {
        worksheet.autofilter(
            0,
            0,
            rows.len() as u32,
            headers.len().saturating_sub(1) as u16,
        )?;
    }
    Ok(())
}

fn write_cell(
    worksheet: &mut rust_xlsxwriter::Worksheet,
    row: u32,
    column: u16,
    cell: &Cell,
    text_format: &Format,
    number_format: &Format,
    integer_format: &Format,
) -> Result<()> {
    match cell {
        Cell::Text(value) => {
            worksheet.write_string_with_format(row, column, truncate_cell(value), text_format)?;
        }
        Cell::Number(value) => {
            let integer_like = value.is_finite() && (value.round() - value).abs() < 0.000_000_1;
            let format = if integer_like {
                integer_format
            } else {
                number_format
            };
            worksheet.write_number_with_format(row, column, *value, format)?;
        }
        Cell::Url(url) => {
            worksheet.write_url_with_text(row, column, url.as_str(), "打开主页")?;
        }
        Cell::Empty => {
            worksheet.write_blank(row, column, text_format)?;
        }
    }
    Ok(())
}

fn write_notes_sheet(
    workbook: &mut Workbook,
    config: &ExportConfig,
    all_count: usize,
    filtered_count: usize,
) -> Result<()> {
    let title_format = Format::new()
        .set_bold()
        .set_font_color(Color::RGB(0xFFFFFF))
        .set_background_color(Color::RGB(0x1F4E78));
    let label_format = Format::new().set_bold();
    let text_format = Format::new().set_text_wrap();
    let worksheet = workbook.add_worksheet();
    worksheet.set_name("导出说明")?;
    worksheet.set_column_width(0, 24.0)?;
    worksheet.set_column_width(1, 72.0)?;
    worksheet.write_string_with_format(0, 0, "项目", &title_format)?;
    worksheet.write_string_with_format(0, 1, "内容", &title_format)?;

    let details = [
        ("导出时间", Local::now().format("%Y-%m-%d %H:%M:%S").to_string()),
        ("榜单统计周期", config.time_range.clone()),
        ("全量带单数据", format!("{} 条唯一组合", all_count)),
        ("自动筛选结果", if config.include_auto_filter { format!("{} 条", filtered_count) } else { "本次未生成".to_owned() }),
        ("最新操作记录", "固定最近 30 天：startTime = endTime - 30 × 24 × 60 × 60 × 1000。".to_owned()),
        ("基础筛选", format!("非私有组合；带单时长不少于 {} 天；收益率大于 {}%；最大回撤不高于 {}%。", config.min_days, config.min_roi, config.max_mdd)),
        ("深度筛选", "存在可计算的已平仓仓位、平均每单收益率不为负，并且最近30日未检测到同币种同方向加仓达到5次的疑似网格／马丁行为。".to_owned()),
        ("曲线图片", if config.include_charts { "已嵌入 200×80 PNG 曲线图。".to_owned() } else { "本次未嵌入曲线图。".to_owned() }),
        ("接口说明", "请查看同目录的 相关接口.md。".to_owned()),
    ];
    for (index, (label, value)) in details.iter().enumerate() {
        let row = index as u32 + 1;
        worksheet.write_string_with_format(row, 0, *label, &label_format)?;
        worksheet.write_string_with_format(row, 1, value.as_str(), &text_format)?;
    }
    worksheet.autofilter(0, 0, details.len() as u32, 1)?;
    worksheet.set_freeze_panes(1, 0)?;
    Ok(())
}

fn make_sparkline(points: &[ChartPoint]) -> Result<Vec<u8>> {
    let mut image = RgbaImage::from_pixel(
        SPARKLINE_WIDTH,
        SPARKLINE_HEIGHT,
        Rgba([255, 255, 255, 255]),
    );
    let values: Vec<f64> = points
        .iter()
        .map(|point| point.value)
        .filter(|value| value.is_finite())
        .collect();
    if values.is_empty() {
        for x in 8..(SPARKLINE_WIDTH as i32 - 8) {
            put_pixel(
                &mut image,
                x,
                SPARKLINE_HEIGHT as i32 / 2,
                Rgba([170, 170, 170, 255]),
            );
        }
    } else {
        let minimum = values.iter().copied().reduce(f64::min).unwrap_or(0.0);
        let maximum = values.iter().copied().reduce(f64::max).unwrap_or(0.0);
        let range = (maximum - minimum).max(f64::EPSILON);
        let pad = 4i32;
        let usable_width = SPARKLINE_WIDTH as i32 - pad * 2 - 1;
        let usable_height = SPARKLINE_HEIGHT as i32 - pad * 2 - 1;
        let mut coordinates = Vec::with_capacity(values.len());
        for (index, value) in values.iter().enumerate() {
            let x = pad
                + ((index as f64 * usable_width as f64)
                    / (values.len().saturating_sub(1).max(1) as f64))
                    .round() as i32;
            let y = pad + usable_height
                - (((value - minimum) / range) * usable_height as f64).round() as i32;
            coordinates.push((x, y));
        }
        for (x, y) in &coordinates {
            for fill_y in *y..(SPARKLINE_HEIGHT as i32 - pad) {
                put_pixel(&mut image, *x, fill_y, Rgba([225, 237, 252, 255]));
            }
        }
        for pair in coordinates.windows(2) {
            draw_line(&mut image, pair[0], pair[1], Rgba([30, 90, 200, 255]));
        }
        if let Some((x, y)) = coordinates.first() {
            draw_dot(&mut image, *x, *y, Rgba([31, 150, 76, 255]));
        }
        if let Some((x, y)) = coordinates.last() {
            draw_dot(&mut image, *x, *y, Rgba([192, 0, 0, 255]));
        }
    }
    let mut output = Cursor::new(Vec::new());
    DynamicImage::ImageRgba8(image)
        .write_to(&mut output, ImageOutputFormat::Png)
        .context("无法编码曲线 PNG")?;
    Ok(output.into_inner())
}

fn put_pixel(image: &mut RgbaImage, x: i32, y: i32, color: Rgba<u8>) {
    if x >= 0 && y >= 0 && x < image.width() as i32 && y < image.height() as i32 {
        image.put_pixel(x as u32, y as u32, color);
    }
}

fn draw_line(image: &mut RgbaImage, start: (i32, i32), end: (i32, i32), color: Rgba<u8>) {
    let (mut x0, mut y0) = start;
    let (x1, y1) = end;
    let dx = (x1 - x0).abs();
    let step_x = if x0 < x1 { 1 } else { -1 };
    let dy = -(y1 - y0).abs();
    let step_y = if y0 < y1 { 1 } else { -1 };
    let mut error = dx + dy;
    loop {
        put_pixel(image, x0, y0, color);
        if x0 == x1 && y0 == y1 {
            break;
        }
        let twice_error = error * 2;
        if twice_error >= dy {
            error += dy;
            x0 += step_x;
        }
        if twice_error <= dx {
            error += dx;
            y0 += step_y;
        }
    }
}

fn draw_dot(image: &mut RgbaImage, x: i32, y: i32, color: Rgba<u8>) {
    for dy in -2..=2 {
        for dx in -2..=2 {
            if dx * dx + dy * dy <= 4 {
                put_pixel(image, x + dx, y + dy, color);
            }
        }
    }
}

fn choose_output_path(directory: &Path) -> Result<PathBuf> {
    fs::create_dir_all(directory)
        .with_context(|| format!("无法创建导出目录：{}", directory.display()))?;
    let timestamp = Local::now().format("%Y%m%d_%H%M%S");
    let stem = format!("币安带单全量导出_{timestamp}");
    let mut candidate = directory.join(format!("{stem}.xlsx"));
    let mut suffix = 2usize;
    while candidate.exists() {
        candidate = directory.join(format!("{stem}_{suffix}.xlsx"));
        suffix += 1;
    }
    Ok(candidate)
}

fn column_width(header: &str) -> f64 {
    match header {
        "组合ID" => 22.0,
        "主页" => 12.0,
        "头像URL" => 42.0,
        "AI摘要" => 40.0,
        "涨跌幅曲线" => 29.0,
        "加仓说明" => 40.0,
        "平均持仓时长" => 16.0,
        "最近30日加仓判断" => 18.0,
        "开始时间" | "徽章修改时间" => 20.0,
        "API标签" | "TradFi标签" | "徽章" => 18.0,
        _ => 14.0,
    }
}

fn optional_url(portfolio_id: &str, time_range: &str) -> Cell {
    if portfolio_id.is_empty() {
        Cell::Empty
    } else {
        Cell::Url(format!(
            "https://www.binance.com/zh-CN/copy-trading/lead-details/{portfolio_id}?timeRange={time_range}"
        ))
    }
}

fn text_cell(value: Option<&Value>) -> Cell {
    match value {
        Some(value) => {
            let text = json_string(value);
            if text.is_empty() {
                Cell::Empty
            } else {
                Cell::Text(text)
            }
        }
        None => Cell::Empty,
    }
}

fn number_cell(value: Option<&Value>) -> Cell {
    option_number_cell(json_f64(value))
}

fn option_number_cell(value: Option<f64>) -> Cell {
    value
        .filter(|value| value.is_finite())
        .map(Cell::Number)
        .unwrap_or(Cell::Empty)
}

fn time_cell(value: Option<&Value>) -> Cell {
    json_i64(value)
        .and_then(format_timestamp)
        .map(Cell::Text)
        .unwrap_or(Cell::Empty)
}

fn days_cell(value: Option<&Value>) -> Cell {
    days_since(json_i64(value))
        .map(Cell::Number)
        .unwrap_or(Cell::Empty)
}

fn portfolio_type_name(portfolio_type: &str) -> &'static str {
    match portfolio_type {
        "PUBLIC" => "公开带单",
        "PRIVATE" => "私有带单",
        "SIGNAL" => "信号",
        _ => "未知",
    }
}

fn format_duration(milliseconds: f64) -> String {
    if milliseconds <= 0.0 || !milliseconds.is_finite() {
        return "0秒".to_owned();
    }
    let seconds = milliseconds / 1_000.0;
    if seconds < 60.0 {
        format!("{seconds:.0}秒")
    } else if seconds < 3_600.0 {
        format!("{:.1}分钟", seconds / 60.0)
    } else if seconds < 86_400.0 {
        format!("{:.1}小时", seconds / 3_600.0)
    } else {
        format!("{:.1}天", seconds / 86_400.0)
    }
}

fn api_success(value: &Value) -> bool {
    match value.get("code") {
        Some(Value::String(code)) => code == "000000" || code == "0",
        Some(Value::Number(code)) => code.as_i64() == Some(0) || code.as_u64() == Some(0),
        _ => false,
    }
}

fn json_list(value: &Value, key: &str) -> Vec<Value> {
    value
        .get(key)
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
}

fn json_string(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(text) => text.clone(),
        Value::Number(number) => number.to_string(),
        Value::Bool(boolean) => boolean.to_string(),
        Value::Array(values) => values
            .iter()
            .map(json_string)
            .filter(|text| !text.is_empty())
            .collect::<Vec<_>>()
            .join(", "),
        Value::Object(_) => serde_json::to_string(value).unwrap_or_default(),
    }
}

fn json_f64(value: Option<&Value>) -> Option<f64> {
    match value? {
        Value::Number(number) => number.as_f64(),
        Value::String(text) => text.trim().parse::<f64>().ok(),
        _ => None,
    }
}

fn json_i64(value: Option<&Value>) -> Option<i64> {
    match value? {
        Value::Number(number) => number
            .as_i64()
            .or_else(|| number.as_f64().map(|value| value as i64)),
        Value::String(text) => text
            .trim()
            .parse::<i64>()
            .ok()
            .or_else(|| text.trim().parse::<f64>().ok().map(|value| value as i64)),
        _ => None,
    }
}

fn json_usize(value: Option<&Value>) -> Option<usize> {
    json_i64(value).and_then(|value| usize::try_from(value).ok())
}

fn format_timestamp(timestamp: i64) -> Option<String> {
    let timestamp_ms = if timestamp.abs() < 10_000_000_000 {
        timestamp.saturating_mul(1_000)
    } else {
        timestamp
    };
    Local
        .timestamp_millis_opt(timestamp_ms)
        .single()
        .map(|time| time.format("%Y-%m-%d %H:%M:%S").to_string())
}

fn days_since(timestamp: Option<i64>) -> Option<f64> {
    let timestamp = timestamp?;
    let timestamp_ms = if timestamp.abs() < 10_000_000_000 {
        timestamp.saturating_mul(1_000)
    } else {
        timestamp
    };
    let elapsed = now_millis().saturating_sub(timestamp_ms);
    (elapsed >= 0).then_some(elapsed as f64 / 86_400_000.0)
}

fn now_millis() -> i64 {
    Local::now().timestamp_millis()
}

fn truncate_for_log(value: &str, max_characters: usize) -> String {
    let mut chars = value.chars();
    let result: String = chars.by_ref().take(max_characters).collect();
    if chars.next().is_some() {
        format!("{result}…")
    } else {
        result
    }
}

fn truncate_cell(value: &str) -> String {
    truncate_for_log(value, 32_000)
}

fn display_name(value: &str) -> &str {
    if value.trim().is_empty() {
        "未命名带单员"
    } else {
        value
    }
}

fn check_cancel(cancel: &AtomicBool) -> Result<()> {
    if cancel.load(AtomicOrdering::SeqCst) {
        Err(anyhow!("用户取消了导出"))
    } else {
        Ok(())
    }
}

fn emit_log(sender: &Sender<WorkerEvent>, message: impl Into<String>) {
    let line = format!("[{}] {}", Local::now().format("%H:%M:%S"), message.into());
    let _ = sender.send(WorkerEvent::Log(line));
}

fn emit_progress(
    sender: &Sender<WorkerEvent>,
    phase: impl Into<String>,
    current: usize,
    total: usize,
) {
    let _ = sender.send(WorkerEvent::Progress(ProgressState {
        phase: phase.into(),
        current,
        total,
    }));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recent_operation_window_is_exactly_thirty_days() {
        let end = 1_800_000_000_000i64;
        let payload = build_recent_orders_payload("abc", end);
        assert_eq!(json_i64(payload.get("endTime")), Some(end));
        assert_eq!(
            json_i64(payload.get("startTime")),
            Some(end - 30 * 24 * 60 * 60 * 1_000)
        );
        assert_eq!(json_usize(payload.get("pageSize")), Some(ORDER_PAGE_SIZE));
    }

    #[test]
    fn grid_detection_flags_five_spaced_additions() {
        let mut orders = Vec::new();
        for index in 0..6i64 {
            orders.push(json!({
                "symbol": "BTCUSDT",
                "side": "BUY",
                "positionSide": "LONG",
                "totalPnl": "0",
                "orderTime": 1_000_000 + index * 120_000
            }));
        }
        let result = detect_grid_or_martin(&orders);
        assert!(result.is_grid_or_martin);
        assert_eq!(result.add_count, 5);
    }

    #[test]
    fn curve_is_png_at_requested_size() {
        let bytes = make_sparkline(&[
            ChartPoint {
                timestamp: 1,
                value: 1.0,
                data_type: "ROI".to_owned(),
            },
            ChartPoint {
                timestamp: 2,
                value: 2.0,
                data_type: "ROI".to_owned(),
            },
        ])
        .unwrap();
        let image = image::load_from_memory(&bytes).unwrap();
        assert_eq!(image.width(), SPARKLINE_WIDTH);
        assert_eq!(image.height(), SPARKLINE_HEIGHT);
    }
}
