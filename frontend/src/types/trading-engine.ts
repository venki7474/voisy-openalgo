export type EngineProduct = 'CNC' | 'MIS' | 'NRML'
export type EngineStrategy = string
export type EngineTaskStatus = 'ACTIVE' | 'IN_POSITION' | 'STOPPED'
export type EnginePositionSide = 'LONG' | 'SHORT' | 'FLAT'
export type EnginePositionStatus = 'OPEN' | 'CLOSED' | 'RECONCILED_CLOSED'
export type EngineBias = 'LONG' | 'SHORT' | 'BOTH'
export type GateState = 'pass' | 'fail' | 'wait' | 'warn' | 'info'

export interface TradingEngineSettings {
  configured: boolean
  url: string
  token_configured: boolean
  timeout_seconds: number
  connection_mode?: 'managed' | 'external'
  engine_dir?: string
  engine_dir_valid?: boolean
}

export type ManagedProcessId = 'service_runner' | 'orchestrator' | 'backtest_ema' | 'backtest_swing'

export type ManagedProcessStatus = 'running' | 'stopped' | 'completed' | 'exited'

export interface ManagedProcessInfo {
  id: ManagedProcessId
  name: string
  script: string
  kind: 'service' | 'job'
  description: string
  status: ManagedProcessStatus
  pid: number | null
  started_at: string | null
  stopped_at: string | null
  uptime_seconds: number
  exit_code: number | null
  execution_mode: 'dry_run' | 'live' | null
  command_summary: string | null
  log_size_bytes: number
}

export interface ManagedProcessActionResult {
  message: string
  process: ManagedProcessInfo
}

export interface ProcessLogsResponse {
  process_id: ManagedProcessId
  log_file: string
  size_bytes: number
  lines: string[]
  content: string
}

export interface RuntimeConfig {
  connection_mode: 'managed' | 'external'
  engine_dir: string
  engine_dir_valid: boolean
  engine_dir_reason: string
  python_executable: string | null
  external_url: string
  execution_mode: 'dry_run' | 'live'
  api_host: string
  api_port: number
  has_engine_api_token: boolean
  openalgo_host: string
  use_openalgo_session_key: boolean
  has_openalgo_api_key: boolean
  log_level: 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR'
  telegram_enabled: boolean
  has_telegram_bot_token: boolean
  telegram_allowed_chat_ids: string
  telegram_default_chat_id: string
  slm_enabled: boolean
  ollama_host: string
  slm_model: string
  active_control_url: string
}

export interface RuntimeConfigUpdate {
  connection_mode?: 'managed' | 'external'
  engine_dir?: string
  external_url?: string
  execution_mode?: 'dry_run' | 'live'
  api_host?: string
  api_port?: number
  engine_api_token?: string
  regenerate_engine_api_token?: boolean
  clear_engine_api_token?: boolean
  openalgo_host?: string
  use_openalgo_session_key?: boolean
  openalgo_api_key?: string
  clear_openalgo_api_key?: boolean
  log_level?: 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR'
  telegram_enabled?: boolean
  telegram_bot_token?: string
  clear_telegram_bot_token?: boolean
  telegram_allowed_chat_ids?: string
  telegram_default_chat_id?: string
  slm_enabled?: boolean
  ollama_host?: string
  slm_model?: string
}

export interface EngineYamlConfig {
  path: string
  raw_yaml: string
  parsed: Record<string, unknown>
  message?: string
}

export interface StrategyCatalogItem {
  key: string
  label: string
  filename: string
  class_name: string | null
  builtin: boolean
  valid: boolean
  errors: string[]
  description: string
  products: string[]
  supports_tasks: boolean
  supports_orchestrator: boolean
  enabled: boolean
  symbols: string[]
  product: string
  size_bytes: number
}

export interface StrategySourceDetail {
  key: string
  filename: string
  builtin: boolean
  label: string
  class_name: string | null
  valid: boolean
  errors: string[]
  warnings: string[]
  description: string
  code: string
  config: Record<string, unknown>
}

export interface StrategyValidationResult {
  valid: boolean
  errors: string[]
  warnings: string[]
  class_name: string | null
  strategy_key: string | null
  label: string | null
  products: string[]
  description: string
}

export interface StrategyTemplate {
  id: string
  name: string
  description: string
  default_key: string
  default_product: 'CNC' | 'MIS'
  code: string
}

export interface TradingEngineHealth {
  status: string
  timestamp_ist: string
  mode: 'DRY_RUN' | 'LIVE' | string
  market_active: boolean
  market_window: string
  intraday_square_off_ist: string
  broker_session_valid: boolean | null
  broker_session_status: string
  broker_session_detail: string
  last_token_check_ist: string | null
  runnable_tasks: string[]
  open_positions_count: number
  auth_required?: boolean
}

export interface TradingEngineMetrics {
  timestamp_ist: string
  realized_pnl_today: number
  trades_today: number
  unrealized_pnl: number
  open_positions: number
  task_counts: Record<string, number>
  total_tasks: number
  limits: {
    max_daily_loss: number
    max_trades_per_day: number
    max_concurrent_positions: number
    max_loss_per_trade: number
  }
}

export interface TradingEngineOverview {
  health: TradingEngineHealth
  metrics: TradingEngineMetrics
}

export interface TradingEngineTask {
  symbol: string
  exchange: string
  strategy_name: string
  product: EngineProduct
  interval: string
  status: EngineTaskStatus
  chat_id: string | null
  created_at: string
  updated_at: string
  last_checked_at: string | null
  last_price: number | null
  last_signal_summary: string
  metadata: Record<string, unknown>
}

export interface TradingEnginePosition {
  position_id: string
  strategy_name: string
  symbol: string
  exchange: string
  instrument_type: string
  side: EnginePositionSide
  quantity: number
  entry_price: number
  current_price: number
  stop_loss: number | null
  take_profit: number | null
  trailing_stop: number | null
  highest_price: number
  lowest_price: number
  product: EngineProduct
  status: EnginePositionStatus
  entry_order_id: string | null
  exit_order_id: string | null
  opened_at: string
  closed_at: string | null
  exit_price: number | null
  realized_pnl: number
  unrealized_pnl?: number
  exit_reason: string | null
  metadata: Record<string, unknown>
}

export interface TradingEngineStatusResponse {
  timestamp_ist: string
  mode: string
  market_active: boolean
  market_window: string
  intraday_square_off_ist: string
  tasks: TradingEngineTask[]
  open_positions: TradingEnginePosition[]
  text: string
}

export interface TradingEnginePositionsResponse {
  open: TradingEnginePosition[]
  closed: TradingEnginePosition[]
}

export interface GateItem {
  state: GateState
  label: string
}

export interface TaskGateAnalysis {
  symbol: string
  strategy: string
  product: string
  interval: string
  status: string
  ltp: number
  has_telemetry: boolean
  indicators?: Record<string, unknown>
  passed_gates: number
  total_gates: number
  score_pct: number
  gates: string[]
  gate_items?: GateItem[]
  blockers?: string[]
  position_insight: string | null
  verdict: string
  last_note?: string
}

export interface TradingEngineAnalysisResponse {
  timestamp_ist: string
  items: TaskGateAnalysis[]
}

export interface CatalystItem {
  symbol: string
  company_name?: string
  category?: string
  direction?: string
  deal_value_cr?: number
  mcap_ratio_pct?: number
  is_fno?: boolean
  headline?: string
  timestamp?: string
  source?: string
  bias?: string
  pdf_url?: string | null
  filing_id?: string | null
}

export interface WatchlistEntry {
  symbol: string
  bias?: string
  is_fno?: boolean
  category?: string
}

export interface WatchlistData {
  core_stocks: Array<WatchlistEntry | string>
  news_stocks: Array<WatchlistEntry | string>
  news_details?: CatalystItem[]
  pending_news_stocks?: string[]
  pending_news_details?: CatalystItem[]
  paused?: boolean
}

export interface TradingEngineWatchlistResponse {
  watchlist: WatchlistData
  active_symbols: string[]
  text: string
}

export interface TradingEnginePendingResponse {
  pending_symbols: string[]
  pending_details: CatalystItem[]
  last_scan_winners: CatalystItem[]
  approved_product: string
  approved_interval: string
}

export interface TradingEngineConfig {
  mode: string
  exchange: string
  strategies: Array<{
    name: string
    label: string
    products: string[]
  }>
  valid_intervals: string[]
  valid_intraday_intervals: string[]
  default_cnc_interval: string
  cnc_interval_map: Record<string, string>
  session: {
    active_start: string
    active_end: string
    order_start: string
    order_end: string
    intraday_entry_start: string
    intraday_entry_cutoff: string
    intraday_square_off: string
    token_check_time: string
  }
  risk: {
    max_daily_loss: number
    max_trades_per_day: number
    max_concurrent_positions: number
    cooldown_seconds: number
    max_loss_per_trade: number
    default_trailing_sl_pct: number
  }
  premarket_scanner: {
    enabled: boolean
    scan_time: string
    reset_time: string
    min_order_value_cr: number
    max_shortlisted: number
    require_approval: boolean
    approved_product: string
    approved_interval: string
    max_gap_up_pct: number
  }
}

export interface StartTaskPayload {
  strategy: EngineStrategy
  product: 'CNC' | 'MIS'
  interval?: string | null
  auto_takeover?: boolean
  tolerance_pct?: number | null
}

export interface TakeoverTaskPayload {
  strategy: EngineStrategy
  product?: 'CNC' | 'MIS' | null
  interval?: string | null
  quantity?: number | null
  average_price?: number | null
  side?: 'LONG' | 'SHORT'
}

export interface TaskActionResult {
  message: string
  task: TradingEngineTask | null
}

export interface CycleResult {
  cycle_stats: Record<string, number>
  status_text: string
}

export interface ReconcileResult {
  local_open_count: number
  broker_open_count: number | null
  verified: string[]
  reconciled_closed: string[]
  quantity_updated: string[]
  runnable_tasks: string[]
}

export interface TokenCheckResult {
  valid: boolean
  status: string
  detail: string
}

export interface CommandResult {
  command: string
  reply: string
}

export interface ScannerRunResult {
  count: number
  winners: CatalystItem[]
  briefing: string
  watchlist: WatchlistData
}
