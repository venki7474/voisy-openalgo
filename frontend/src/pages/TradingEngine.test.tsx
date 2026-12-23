import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TradingEngineApiError, tradingEngineApi } from '@/api/trading-engine'
import type { ManagedProcessInfo, RuntimeConfig } from '@/types/trading-engine'
import TradingEngine from './TradingEngine'

vi.mock('@/api/trading-engine', async () => {
  const actual =
    await vi.importActual<typeof import('@/api/trading-engine')>('@/api/trading-engine')
  return {
    ...actual,
    tradingEngineApi: {
      getSettings: vi.fn(),
      getRuntimeConfig: vi.fn(),
      saveRuntimeConfig: vi.fn(),
      getYamlConfig: vi.fn(),
      saveYamlConfig: vi.fn(),
      getProcesses: vi.fn(),
      startProcess: vi.fn(),
      stopProcess: vi.fn(),
      restartProcess: vi.fn(),
      getProcessLogs: vi.fn(),
      clearProcessLogs: vi.fn(),
      getStrategies: vi.fn(),
      getStrategyTemplates: vi.fn(),
      getStrategySource: vi.fn(),
      validateStrategy: vi.fn(),
      createStrategy: vi.fn(),
      updateStrategy: vi.fn(),
      deleteStrategy: vi.fn(),
      getOverview: vi.fn(),
      getStatus: vi.fn(),
      getPositions: vi.fn(),
      getAnalysis: vi.fn(),
      getWatchlist: vi.fn(),
      getPendingCatalysts: vi.fn(),
      getConfig: vi.fn(),
      startTask: vi.fn(),
      takeoverTask: vi.fn(),
      stopTask: vi.fn(),
      exitTask: vi.fn(),
      cleanupTasks: vi.fn(),
      runCycle: vi.fn(),
      reconcile: vi.fn(),
      checkSession: vi.fn(),
      runCommand: vi.fn(),
      runScanner: vi.fn(),
      approvePending: vi.fn(),
      rejectPending: vi.fn(),
      approveCatalyst: vi.fn(),
      ignoreCatalyst: vi.fn(),
      addWatchlist: vi.fn(),
      removeWatchlist: vi.fn(),
    },
  }
})

const BASE_RUNTIME: RuntimeConfig = {
  connection_mode: 'managed',
  engine_dir: '/Users/test/TradingEngine',
  engine_dir_valid: true,
  engine_dir_reason: '',
  python_executable: '/Users/test/TradingEngine/.venv/bin/python',
  external_url: '',
  execution_mode: 'dry_run',
  api_host: '127.0.0.1',
  api_port: 8787,
  has_engine_api_token: true,
  openalgo_host: 'http://127.0.0.1:5000',
  use_openalgo_session_key: true,
  has_openalgo_api_key: false,
  log_level: 'INFO',
  telegram_enabled: false,
  has_telegram_bot_token: false,
  telegram_allowed_chat_ids: '',
  telegram_default_chat_id: '',
  slm_enabled: false,
  ollama_host: 'http://localhost:11434',
  slm_model: 'qwen2.5:1.5b',
  active_control_url: 'http://127.0.0.1:8787',
}

function makeProcesses(serviceStatus: 'running' | 'stopped'): ManagedProcessInfo[] {
  return [
    {
      id: 'service_runner',
      name: 'Trading Engine Service',
      script: 'service_runner.py',
      kind: 'service',
      description: 'Continuous CNC/Swing/MIS runner',
      status: serviceStatus,
      pid: serviceStatus === 'running' ? 43210 : null,
      started_at: serviceStatus === 'running' ? '2026-12-23T09:00:00Z' : null,
      stopped_at: null,
      uptime_seconds: serviceStatus === 'running' ? 120 : 0,
      exit_code: null,
      execution_mode: 'dry_run',
      command_summary: 'service_runner.py --dry-run --port 8787',
      log_size_bytes: 128,
    },
    {
      id: 'orchestrator',
      name: 'Multi-Strategy Loop',
      script: 'main.py',
      kind: 'service',
      description: 'Multi-strategy loop',
      status: 'stopped',
      pid: null,
      started_at: null,
      stopped_at: null,
      uptime_seconds: 0,
      exit_code: null,
      execution_mode: null,
      command_summary: null,
      log_size_bytes: 0,
    },
  ]
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <TradingEngine />
      </MemoryRouter>
    </QueryClientProvider>
  )
}

describe('TradingEngine Control Center', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(tradingEngineApi.getProcessLogs).mockResolvedValue({
      process_id: 'service_runner',
      log_file: 'log/trading_engine/service_runner.log',
      size_bytes: 42,
      lines: ['Trading Engine Service ONLINE'],
      content: 'Trading Engine Service ONLINE',
    })
    vi.mocked(tradingEngineApi.getStrategies).mockResolvedValue({
      strategies: [
        {
          key: 'ema_crossover',
          label: 'EMA 9/21 Crossover',
          filename: 'ema_crossover.py',
          class_name: 'EMACrossoverStrategy',
          builtin: true,
          valid: true,
          errors: [],
          description: 'Position-aware EMA 9/21 strategy.',
          products: ['CNC', 'MIS'],
          supports_tasks: true,
          supports_orchestrator: true,
          enabled: true,
          symbols: ['BHARTIARTL'],
          product: 'CNC',
          size_bytes: 1024,
        },
      ],
    })
    vi.mocked(tradingEngineApi.getStrategyTemplates).mockResolvedValue({
      templates: [
        {
          id: 'blank_equity',
          name: 'Blank Equity Strategy',
          description: 'Minimal template',
          default_key: 'custom_equity',
          default_product: 'MIS',
          code: 'class CustomEquityStrategy(StrategyBase):\n    def generate_signal(self, m): return None\n    def should_exit(self, m, p): return False\n',
        },
      ],
    })
    vi.mocked(tradingEngineApi.getStrategySource).mockResolvedValue({
      key: 'ema_crossover',
      filename: 'ema_crossover.py',
      builtin: true,
      label: 'EMA 9/21 Crossover',
      class_name: 'EMACrossoverStrategy',
      valid: true,
      errors: [],
      warnings: [],
      description: 'Position-aware EMA 9/21 strategy.',
      code: '# EMA 9/21 source',
      config: { enabled: true },
    })
  })

  it('lets the user start the Trading Engine directly when stopped', async () => {
    vi.mocked(tradingEngineApi.getRuntimeConfig).mockResolvedValue(BASE_RUNTIME)
    vi.mocked(tradingEngineApi.getProcesses).mockResolvedValue({
      processes: makeProcesses('stopped'),
    })
    vi.mocked(tradingEngineApi.getOverview).mockRejectedValue(
      new TradingEngineApiError('Not reachable', 'unreachable')
    )
    vi.mocked(tradingEngineApi.startProcess).mockResolvedValue({
      message: 'Started Trading Engine Service (PID 43210).',
      process: makeProcesses('running')[0],
    })

    const user = userEvent.setup()
    renderPage()

    expect(await screen.findByText('Engine Stopped')).toBeInTheDocument()
    expect(screen.getAllByText('Trading Engine Service').length).toBeGreaterThanOrEqual(1)

    await user.click(screen.getByRole('button', { name: /Start Engine/i }))
    await waitFor(() => {
      expect(tradingEngineApi.startProcess).toHaveBeenCalledWith('service_runner', undefined)
    })
  })

  it('shows a trader-friendly error banner when an external engine is unreachable', async () => {
    vi.mocked(tradingEngineApi.getRuntimeConfig).mockResolvedValue({
      ...BASE_RUNTIME,
      connection_mode: 'external',
      external_url: 'http://127.0.0.1:8787',
    })
    vi.mocked(tradingEngineApi.getProcesses).mockResolvedValue({
      processes: makeProcesses('stopped'),
    })
    vi.mocked(tradingEngineApi.getOverview).mockRejectedValue(
      new TradingEngineApiError('The Trading Engine is not reachable.', 'unreachable')
    )

    renderPage()

    expect(await screen.findByText('Trading Engine Connection Issue')).toBeInTheDocument()
    expect(screen.getByText('The Trading Engine is not reachable.')).toBeInTheDocument()
  })

  it('shows running PID, Stop Engine button, tasks and Start Task dialog when running', async () => {
    vi.mocked(tradingEngineApi.getRuntimeConfig).mockResolvedValue(BASE_RUNTIME)
    vi.mocked(tradingEngineApi.getProcesses).mockResolvedValue({
      processes: makeProcesses('running'),
    })
    vi.mocked(tradingEngineApi.getOverview).mockResolvedValue({
      health: {
        status: 'ok',
        timestamp_ist: '2026-12-23T10:00:00+05:30',
        mode: 'DRY_RUN',
        market_active: true,
        market_window: 'LIVE WINDOW (09:00-16:00 IST)',
        intraday_square_off_ist: '15:10',
        broker_session_valid: true,
        broker_session_status: 'VALID',
        broker_session_detail: 'OK',
        last_token_check_ist: '2026-12-23T08:50:00+05:30',
        runnable_tasks: ['BHARTIARTL'],
        open_positions_count: 1,
      },
      metrics: {
        timestamp_ist: '2026-12-23T10:00:00+05:30',
        realized_pnl_today: 1250.5,
        trades_today: 2,
        unrealized_pnl: 450.0,
        open_positions: 1,
        task_counts: { ACTIVE: 0, IN_POSITION: 1, STOPPED: 0 },
        total_tasks: 1,
        limits: {
          max_daily_loss: 15000,
          max_trades_per_day: 12,
          max_concurrent_positions: 3,
          max_loss_per_trade: 4000,
        },
      },
    })
    vi.mocked(tradingEngineApi.getStatus).mockResolvedValue({
      timestamp_ist: '2026-12-23T10:00:00+05:30',
      mode: 'DRY_RUN',
      market_active: true,
      market_window: 'LIVE WINDOW',
      intraday_square_off_ist: '15:10',
      tasks: [
        {
          symbol: 'BHARTIARTL',
          exchange: 'NSE',
          strategy_name: 'ema_crossover',
          product: 'CNC',
          interval: '1h',
          status: 'IN_POSITION',
          chat_id: 'openalgo',
          created_at: '2026-12-23T09:15:00Z',
          updated_at: '2026-12-23T10:00:00Z',
          last_checked_at: '2026-12-23T10:00:00Z',
          last_price: 2093.5,
          last_signal_summary: 'Managing open CNC LONG (10 qty)',
          metadata: {},
        },
      ],
      open_positions: [],
      text: 'BHARTIARTL',
    })
    vi.mocked(tradingEngineApi.getPositions).mockResolvedValue({ open: [], closed: [] })
    vi.mocked(tradingEngineApi.getPendingCatalysts).mockResolvedValue({
      pending_symbols: [],
      pending_details: [],
      last_scan_winners: [],
      approved_product: 'MIS',
      approved_interval: '15m',
    })
    vi.mocked(tradingEngineApi.getConfig).mockResolvedValue({
      mode: 'DRY_RUN',
      exchange: 'NSE',
      strategies: [],
      valid_intervals: ['5m', '15m', '30m', '1h', 'D'],
      valid_intraday_intervals: ['5m', '15m', '30m'],
      default_cnc_interval: '1h',
      cnc_interval_map: { BHARTIARTL: '1h' },
      session: {
        active_start: '09:00',
        active_end: '16:00',
        order_start: '09:15',
        order_end: '15:25',
        intraday_entry_start: '09:25',
        intraday_entry_cutoff: '14:45',
        intraday_square_off: '15:10',
        token_check_time: '08:50',
      },
      risk: {
        max_daily_loss: 15000,
        max_trades_per_day: 12,
        max_concurrent_positions: 3,
        cooldown_seconds: 180,
        max_loss_per_trade: 4000,
        default_trailing_sl_pct: 0.005,
      },
      premarket_scanner: {
        enabled: true,
        scan_time: '08:45',
        reset_time: '15:35',
        min_order_value_cr: 25,
        max_shortlisted: 10,
        require_approval: true,
        approved_product: 'MIS',
        approved_interval: '15m',
        max_gap_up_pct: 6.5,
      },
    })

    const user = userEvent.setup()
    renderPage()

    expect(await screen.findByText('Engine Running (PID 43210)')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Stop Engine/i })).toBeInTheDocument()

    // Switch to Tasks tab and verify BHARTIARTL row
    const tasksTab = await screen.findByRole('tab', { name: /Tasks \(1\)/i })
    await user.click(tasksTab)
    expect(await screen.findByText('BHARTIARTL')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Start Task/i }))
    await waitFor(() => {
      expect(screen.getByText('Start Monitoring Task')).toBeInTheDocument()
    })
  })

  it('lets the user browse strategies and create a new custom strategy', async () => {
    vi.mocked(tradingEngineApi.getRuntimeConfig).mockResolvedValue(BASE_RUNTIME)
    vi.mocked(tradingEngineApi.getProcesses).mockResolvedValue({
      processes: makeProcesses('stopped'),
    })
    vi.mocked(tradingEngineApi.getOverview).mockRejectedValue(
      new TradingEngineApiError('Not reachable', 'unreachable')
    )
    vi.mocked(tradingEngineApi.createStrategy).mockResolvedValue({
      message: "Created strategy 'custom_equity.py'.",
      strategy: {
        key: 'custom_equity',
        filename: 'custom_equity.py',
        builtin: false,
        label: 'Custom Equity',
        class_name: 'CustomEquityStrategy',
        valid: true,
        errors: [],
        warnings: [],
        description: '',
        code: 'class CustomEquityStrategy(StrategyBase): pass',
        config: { enabled: true },
      },
    })

    const user = userEvent.setup()
    renderPage()

    const stratTab = await screen.findByRole('tab', { name: /Strategies \(1\)/i })
    await user.click(stratTab)

    expect(await screen.findByText('Strategy Library (1)')).toBeInTheDocument()

    // View/edit strategy editor fills its parent card (flex-1 + absolute inset-0) while remaining scrollable
    const sourceEditorBox = await screen.findByTestId('strategy-source-editor')
    expect(sourceEditorBox).toHaveClass('relative', 'flex-1')
    const viewEditor = await waitFor(() => {
      const el = sourceEditorBox.querySelector('.cm-editor') as HTMLElement | null
      expect(el).not.toBeNull()
      return el!
    })
    const viewScroller = sourceEditorBox.querySelector('.cm-scroller') as HTMLElement
    expect(window.getComputedStyle(viewEditor).height).toBe('100%')
    expect(window.getComputedStyle(viewScroller).overflow).toBe('auto')

    await user.click(screen.getByRole('button', { name: /New/i }))
    expect(await screen.findByText('Add New Trading Strategy')).toBeInTheDocument()

    const createEditorBox = await screen.findByTestId('strategy-create-editor')
    expect(createEditorBox).toHaveClass('relative', 'flex-1')
    const createEditor = await waitFor(() => {
      const el = createEditorBox.querySelector('.cm-editor') as HTMLElement | null
      expect(el).not.toBeNull()
      return el!
    })
    const createScroller = createEditorBox.querySelector('.cm-scroller') as HTMLElement
    expect(window.getComputedStyle(createEditor).height).toBe('100%')
    expect(window.getComputedStyle(createScroller).overflow).toBe('auto')

    await user.click(screen.getByRole('button', { name: /Create Strategy/i }))
    await waitFor(() => {
      expect(tradingEngineApi.createStrategy).toHaveBeenCalledWith(
        expect.objectContaining({
          name: 'custom_equity',
          product: 'MIS',
        })
      )
    })
  })
})
