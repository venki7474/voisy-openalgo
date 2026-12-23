import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertCircle,
  ArrowDownUp,
  Briefcase,
  Code2,
  Cpu,
  KeyRound,
  Layers,
  Loader2,
  Play,
  Plus,
  Power,
  RefreshCw,
  RotateCw,
  Search,
  Server,
  Settings,
  ShieldCheck,
  Square,
  Terminal,
  Trash2,
  TrendingUp,
  XOctagon,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { tradingEngineApi } from '@/api/trading-engine'
import { ConsoleConfigPanel } from '@/components/trading-engine/ConsoleConfigPanel'
import { EngineSettingsPanel } from '@/components/trading-engine/EngineSettingsPanel'
import {
  formatInr,
  formatModeLabel,
  formatPrice,
  formatStrategyLabel,
  formatTimeShort,
  pnlClass,
} from '@/components/trading-engine/formatters'
import { GateAnalysisPanel } from '@/components/trading-engine/GateAnalysisPanel'
import { ProcessControlPanel } from '@/components/trading-engine/ProcessControlPanel'
import { ScannerWatchlistPanel } from '@/components/trading-engine/ScannerWatchlistPanel'
import { StrategyManagerPanel } from '@/components/trading-engine/StrategyManagerPanel'
import {
  ExitPositionDialog,
  StartTaskDialog,
  TakeoverDialog,
} from '@/components/trading-engine/TaskDialogs'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { EmptyState } from '@/components/ui/empty-state'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import type {
  EngineBias,
  EngineStrategy,
  EngineTaskStatus,
  ManagedProcessId,
  RuntimeConfigUpdate,
  StartTaskPayload,
  TakeoverTaskPayload,
  TradingEngineTask,
} from '@/types/trading-engine'
import { showToast } from '@/utils/toast'

const REFRESH_INTERVAL_MS = 10_000
const PROCESS_REFRESH_MS = 5_000

function taskStatusBadgeVariant(
  status: EngineTaskStatus
): 'default' | 'secondary' | 'outline' | 'destructive' {
  switch (status) {
    case 'IN_POSITION':
      return 'default'
    case 'ACTIVE':
      return 'secondary'
    default:
      return 'outline'
  }
}

export default function TradingEngine() {
  const queryClient = useQueryClient()

  const [activeTab, setActiveTab] = useState('processes')
  const [autoRefresh, setAutoRefresh] = useState(true)
  const [taskFilter, setTaskFilter] = useState<'ALL' | EngineTaskStatus>('ALL')
  const [taskSearch, setTaskSearch] = useState('')
  const [selectedGateSymbol, setSelectedGateSymbol] = useState<string | null>(null)

  // Dialog states
  const [startDialogOpen, setStartDialogOpen] = useState(false)
  const [startInitialSymbol, setStartInitialSymbol] = useState('')
  const [takeoverDialogOpen, setTakeoverDialogOpen] = useState(false)
  const [exitSymbol, setExitSymbol] = useState<string | null>(null)

  // Busy key for buttons
  const [busyKey, setBusyKey] = useState<string | null>(null)

  // 1. Runtime configuration & managed process list (always available locally in OpenAlgo)
  const runtimeQuery = useQuery({
    queryKey: ['trading-engine', 'runtime-config'],
    queryFn: tradingEngineApi.getRuntimeConfig,
    staleTime: 15_000,
  })

  const processesQuery = useQuery({
    queryKey: ['trading-engine', 'processes'],
    queryFn: tradingEngineApi.getProcesses,
    refetchInterval: autoRefresh ? PROCESS_REFRESH_MS : false,
  })

  const strategiesQuery = useQuery({
    queryKey: ['trading-engine', 'strategies'],
    queryFn: tradingEngineApi.getStrategies,
    enabled: Boolean(runtimeQuery.data?.engine_dir_valid),
    staleTime: 30_000,
  })

  const runtimeConfig = runtimeQuery.data
  const processes = processesQuery.data?.processes || []
  const strategies = strategiesQuery.data?.strategies || []
  const serviceProc = processes.find((p) => p.id === 'service_runner')
  const serviceRunning = serviceProc?.status === 'running'
  const runningProcessCount = processes.filter((p) => p.status === 'running').length

  const isManagedMode = (runtimeConfig?.connection_mode ?? 'managed') === 'managed'
  const hasControlUrl = Boolean(runtimeConfig?.active_control_url)

  // Poll the TradingEngine HTTP control API whenever either:
  // - External mode has a URL configured, OR
  // - Managed mode has service_runner running (or even if an external instance is already listening on that port).
  const shouldProbeApi =
    hasControlUrl && (!isManagedMode || serviceRunning || activeTab !== 'config')
  const pollInterval = autoRefresh && shouldProbeApi ? REFRESH_INTERVAL_MS : false

  const overviewQuery = useQuery({
    queryKey: ['trading-engine', 'overview'],
    queryFn: tradingEngineApi.getOverview,
    enabled: shouldProbeApi,
    refetchInterval: pollInterval,
    retry: false,
  })

  const engineReachable = overviewQuery.isSuccess

  const statusQuery = useQuery({
    queryKey: ['trading-engine', 'status'],
    queryFn: tradingEngineApi.getStatus,
    enabled: engineReachable,
    refetchInterval: autoRefresh && engineReachable ? REFRESH_INTERVAL_MS : false,
  })

  const positionsQuery = useQuery({
    queryKey: ['trading-engine', 'positions'],
    queryFn: () => tradingEngineApi.getPositions(50),
    enabled: engineReachable,
    refetchInterval: autoRefresh && engineReachable ? REFRESH_INTERVAL_MS : false,
  })

  const analysisQuery = useQuery({
    queryKey: ['trading-engine', 'analyze'],
    queryFn: tradingEngineApi.getAnalysis,
    enabled: engineReachable && (activeTab === 'gates' || Boolean(selectedGateSymbol)),
    refetchInterval:
      activeTab === 'gates' && autoRefresh && engineReachable ? REFRESH_INTERVAL_MS : false,
  })

  const watchlistQuery = useQuery({
    queryKey: ['trading-engine', 'watchlist'],
    queryFn: tradingEngineApi.getWatchlist,
    enabled: engineReachable && activeTab === 'scanner',
  })

  const pendingQuery = useQuery({
    queryKey: ['trading-engine', 'pending'],
    queryFn: tradingEngineApi.getPendingCatalysts,
    enabled: engineReachable,
    refetchInterval: autoRefresh && engineReachable ? REFRESH_INTERVAL_MS : false,
  })

  const configQuery = useQuery({
    queryKey: ['trading-engine', 'config'],
    queryFn: tradingEngineApi.getConfig,
    enabled: engineReachable,
    staleTime: 60_000,
  })

  const invalidateAll = async () => {
    await queryClient.invalidateQueries({ queryKey: ['trading-engine'] })
  }

  const runAction = async <T,>(
    key: string,
    fn: () => Promise<T>,
    successMsg?: (res: T) => string
  ): Promise<T | undefined> => {
    setBusyKey(key)
    try {
      const res = await fn()
      if (successMsg) {
        showToast.success(successMsg(res))
      }
      await invalidateAll()
      return res
    } catch (err) {
      const msg =
        err instanceof Error ? err.message : 'Could not complete that action on the Trading Engine.'
      showToast.error(msg)
      return undefined
    } finally {
      setBusyKey(null)
    }
  }

  // Process lifecycle handlers
  const handleStartProcess = async (
    processId: ManagedProcessId,
    options?: Record<string, unknown>
  ) => {
    const res = await runAction(
      `proc-start:${processId}`,
      () => tradingEngineApi.startProcess(processId, options),
      (r) => r.message
    )
    if (res && processId === 'service_runner') {
      // Give FastAPI a brief moment to bind its port, then re-probe overview/status
      window.setTimeout(() => {
        void invalidateAll()
      }, 1800)
    }
  }

  const handleStopProcess = async (processId: ManagedProcessId) => {
    await runAction(
      `proc-stop:${processId}`,
      () => tradingEngineApi.stopProcess(processId),
      (r) => r.message
    )
  }

  const handleRestartProcess = async (
    processId: ManagedProcessId,
    options?: Record<string, unknown>
  ) => {
    const res = await runAction(
      `proc-restart:${processId}`,
      () => tradingEngineApi.restartProcess(processId, options),
      (r) => r.message
    )
    if (res && processId === 'service_runner') {
      window.setTimeout(() => {
        void invalidateAll()
      }, 1800)
    }
  }

  const handleClearLogs = async (processId: ManagedProcessId) => {
    await runAction(
      `proc-clear:${processId}`,
      () => tradingEngineApi.clearProcessLogs(processId),
      (r) => r.message
    )
  }

  const handleSaveRuntimeConfig = async (payload: RuntimeConfigUpdate) => {
    await runAction(
      'save-runtime',
      () => tradingEngineApi.saveRuntimeConfig(payload),
      () => 'Saved runtime settings. Restart the Trading Engine Service if it is already running.'
    )
  }

  const handleSaveYamlConfig = async (payload: {
    raw_yaml?: string
    patch?: Record<string, unknown>
  }) => {
    await runAction(
      'save-yaml',
      () => tradingEngineApi.saveYamlConfig(payload),
      (r) => r.message || 'Saved settings.yaml.'
    )
  }

  // Strategy library CRUD handlers
  const handleCreateStrategy = async (payload: {
    name: string
    code: string
    symbols?: string
    product?: 'CNC' | 'MIS'
    quantity?: number
    enabled?: boolean
    register_in_yaml?: boolean
  }): Promise<boolean> => {
    const res = await runAction(
      'strat-create',
      () => tradingEngineApi.createStrategy(payload),
      (r) => r.message
    )
    return Boolean(res)
  }

  const handleUpdateStrategy = async (
    filename: string,
    payload: { code?: string; enabled?: boolean }
  ): Promise<boolean> => {
    const res = await runAction(
      'strat-update',
      () => tradingEngineApi.updateStrategy(filename, payload),
      (r) => r.message
    )
    return Boolean(res)
  }

  const handleDeleteStrategy = async (filename: string): Promise<boolean> => {
    const res = await runAction(
      `strat-del:${filename}`,
      () => tradingEngineApi.deleteStrategy(filename),
      (r) => r.message
    )
    return Boolean(res)
  }

  // Trading workflow handlers
  const handleStartTask = async (symbol: string, payload: StartTaskPayload) => {
    const res = await runAction(
      `start:${symbol}`,
      () => tradingEngineApi.startTask(symbol, payload),
      (r) => r.message.split('\n')[0] || `Started monitoring ${symbol}`
    )
    if (res) {
      setStartDialogOpen(false)
    }
  }

  const handleQuickResume = async (task: TradingEngineTask) => {
    await runAction(
      `resume:${task.symbol}`,
      () =>
        tradingEngineApi.startTask(task.symbol, {
          strategy: (task.strategy_name === 'swing_momentum'
            ? 'swing_momentum'
            : 'ema_crossover') as EngineStrategy,
          product: task.product === 'MIS' ? 'MIS' : 'CNC',
          interval: task.interval,
          auto_takeover: true,
        }),
      (r) => r.message.split('\n')[0] || `Resumed ${task.symbol}`
    )
  }

  const handleTakeover = async (symbol: string, payload: TakeoverTaskPayload) => {
    const res = await runAction(
      `takeover:${symbol}`,
      () => tradingEngineApi.takeoverTask(symbol, payload),
      (r) => r.message.split('\n')[0] || `Position takeover processed for ${symbol}`
    )
    if (res) {
      setTakeoverDialogOpen(false)
    }
  }

  const handleStopTask = async (symbol: string) => {
    await runAction(
      `stop:${symbol}`,
      () => tradingEngineApi.stopTask(symbol),
      (r) => r.message.split('\n')[0] || `Stopped ${symbol}`
    )
  }

  const handleConfirmExit = async (symbol: string) => {
    const res = await runAction(
      `exit:${symbol}`,
      () => tradingEngineApi.exitTask(symbol),
      (r) => r.message.split('\n')[0] || `Exited ${symbol}`
    )
    if (res) {
      setExitSymbol(null)
    }
  }

  const handleCleanupStopped = async () => {
    await runAction(
      'cleanup',
      () => tradingEngineApi.cleanupTasks(),
      (r) => r.message
    )
  }

  const handleRunCycle = async () => {
    await runAction(
      'cycle',
      () => tradingEngineApi.runCycle(),
      (r) => {
        const s = r.cycle_stats || {}
        return `Cycle complete: ${s.tasks_checked ?? 0} checked, ${s.entries_executed ?? 0} entries, ${s.exits_executed ?? 0} exits`
      }
    )
  }

  const handleReconcile = async () => {
    await runAction(
      'reconcile',
      () => tradingEngineApi.reconcile(),
      (r) =>
        `Reconciled positions (${r.verified?.length ?? 0} verified, ${r.reconciled_closed?.length ?? 0} closed, ${r.runnable_tasks?.length ?? 0} active tasks)`
    )
  }

  const handleCheckToken = async () => {
    await runAction(
      'check-token',
      () => tradingEngineApi.checkSession(),
      (r) =>
        r.valid
          ? `Broker session is valid (${r.status})`
          : `Broker session check: ${r.status} - ${r.detail}`
    )
  }

  const handleRunScanner = async (demo: boolean) => {
    await runAction(
      demo ? 'scan-demo' : 'scan-live',
      () => tradingEngineApi.runScanner({ demo, notify: false }),
      (r) =>
        r.count > 0
          ? `Scanner shortlisted ${r.count} catalyst stock${r.count === 1 ? '' : 's'}`
          : 'Scanner completed with no new qualifying catalysts'
    )
  }

  const handleApproveAll = async () => {
    await runAction(
      'approve-all',
      () => tradingEngineApi.approvePending(),
      (r) => r.message.split('\n')[0] || 'Approved pending catalysts'
    )
  }

  const handleRejectAll = async () => {
    await runAction(
      'reject-all',
      () => tradingEngineApi.rejectPending(),
      (r) => r.message
    )
  }

  const handleApproveCatalyst = async (symbol: string, bias: EngineBias, category?: string) => {
    await runAction(
      `cat-approve:${symbol}`,
      () => tradingEngineApi.approveCatalyst(symbol, bias, category),
      (r) => r.message
    )
  }

  const handleIgnoreCatalyst = async (symbol: string) => {
    await runAction(
      `cat-ignore:${symbol}`,
      () => tradingEngineApi.ignoreCatalyst(symbol),
      (r) => r.message
    )
  }

  const handleAddWatchlist = async (payload: {
    symbol: string
    strategy: EngineStrategy
    product: 'CNC' | 'MIS'
    interval: string | null
  }) => {
    await runAction(
      'wl-add',
      () => tradingEngineApi.addWatchlist(payload),
      (r) => r.message.split('\n')[0] || `Added ${payload.symbol} to core watchlist`
    )
  }

  const handleRemoveWatchlist = async (symbol: string) => {
    await runAction(
      `wl-rem:${symbol}`,
      () => tradingEngineApi.removeWatchlist(symbol),
      (r) => r.message.split('\n')[0] || `Removed ${symbol}`
    )
  }

  const handleRunCommand = async (cmd: string): Promise<string> => {
    const res = await runAction('command', () => tradingEngineApi.runCommand(cmd))
    return res?.reply || 'Command could not be completed.'
  }

  // Derived data
  const tasks = statusQuery.data?.tasks || []
  const openPositions = positionsQuery.data?.open || statusQuery.data?.open_positions || []
  const closedPositions = positionsQuery.data?.closed || []
  const stoppedCount = useMemo(() => tasks.filter((t) => t.status === 'STOPPED').length, [tasks])
  const pendingCount = pendingQuery.data?.pending_symbols?.length || 0

  const filteredTasks = useMemo(() => {
    const q = taskSearch.trim().toUpperCase()
    return tasks.filter((task) => {
      if (taskFilter !== 'ALL' && task.status !== taskFilter) return false
      if (q && !task.symbol.toUpperCase().includes(q)) return false
      return true
    })
  }, [tasks, taskFilter, taskSearch])

  const health = overviewQuery.data?.health
  const metrics = overviewQuery.data?.metrics

  if (runtimeQuery.isLoading) {
    return (
      <div className="space-y-6">
        <div className="flex items-center justify-between">
          <Skeleton className="h-8 w-56" />
          <Skeleton className="h-9 w-56" />
        </div>
        <div className="grid gap-4 md:grid-cols-4">
          {[1, 2, 3, 4].map((i) => (
            <Skeleton key={i} className="h-28" />
          ))}
        </div>
        <Skeleton className="h-96" />
      </div>
    )
  }

  const renderEngineOfflineNotice = (featureLabel: string) => (
    <Card>
      <CardContent className="pt-6">
        <EmptyState
          icon={Power}
          title="Trading Engine Service is not running"
          description={`Start the Trading Engine Service to access ${featureLabel}.`}
          action={
            <div className="flex flex-wrap items-center justify-center gap-2 mt-4">
              {isManagedMode && runtimeConfig?.engine_dir_valid && (
                <Button
                  size="sm"
                  disabled={busyKey !== null}
                  onClick={() => void handleStartProcess('service_runner')}
                >
                  {busyKey === 'proc-start:service_runner' ? (
                    <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                  ) : (
                    <Play className="mr-1.5 h-4 w-4" />
                  )}
                  Start Trading Engine
                </Button>
              )}
              <Button size="sm" variant="outline" onClick={() => setActiveTab('config')}>
                <Settings className="mr-1.5 h-4 w-4" />
                Open Configuration
              </Button>
            </div>
          }
        />
      </CardContent>
    </Card>
  )

  return (
    <div className="space-y-6">
      {/* Header + Engine Lifecycle Controls */}
      <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-2xl font-bold tracking-tight flex items-center gap-2">
              <Cpu className="h-6 w-6 text-primary" />
              Trading Engine
            </h1>
            {isManagedMode ? (
              <Badge variant={serviceRunning ? 'default' : 'outline'}>
                {serviceRunning ? `Engine Running (PID ${serviceProc?.pid})` : 'Engine Stopped'}
              </Badge>
            ) : (
              <Badge variant={engineReachable ? 'default' : 'outline'}>
                {engineReachable ? 'External Connected' : 'External Disconnected'}
              </Badge>
            )}
            {health && (
              <>
                <Badge
                  variant={health.mode === 'LIVE' ? 'default' : 'secondary'}
                  className="font-medium"
                >
                  {formatModeLabel(health.mode)}
                </Badge>
                <Badge variant={health.market_active ? 'default' : 'outline'}>
                  {health.market_window}
                </Badge>
                <Badge
                  variant={
                    health.broker_session_valid === true
                      ? 'secondary'
                      : health.broker_session_valid === false
                        ? 'destructive'
                        : 'outline'
                  }
                >
                  Session: {health.broker_session_status}
                </Badge>
              </>
            )}
          </div>
          <p className="text-sm text-muted-foreground">
            {isManagedMode ? (
              <>
                Managed process control
                {runtimeConfig?.active_control_url ? (
                  <>
                    {' '}
                    | API{' '}
                    <span className="font-mono text-xs">{runtimeConfig.active_control_url}</span>
                  </>
                ) : null}
              </>
            ) : (
              <>
                External engine{' '}
                <span className="font-mono text-xs">
                  {runtimeConfig?.active_control_url || 'Not configured'}
                </span>
              </>
            )}
            {health?.intraday_square_off_ist && (
              <> | MIS auto square-off at {health.intraday_square_off_ist} IST</>
            )}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-2 rounded-md border px-2.5 py-1.5 mr-1">
            <Switch id="te-auto-refresh" checked={autoRefresh} onCheckedChange={setAutoRefresh} />
            <Label htmlFor="te-auto-refresh" className="text-xs cursor-pointer">
              Auto-refresh
            </Label>
          </div>

          <Button
            size="sm"
            variant="outline"
            onClick={() => void invalidateAll()}
            disabled={overviewQuery.isFetching || processesQuery.isFetching}
          >
            <RefreshCw
              className={`mr-1.5 h-4 w-4 ${
                overviewQuery.isFetching || processesQuery.isFetching ? 'animate-spin' : ''
              }`}
            />
            Refresh
          </Button>

          {/* Primary Start / Stop / Restart Engine Buttons */}
          {isManagedMode &&
            (!serviceRunning ? (
              <Button
                size="sm"
                disabled={!runtimeConfig?.engine_dir_valid || busyKey !== null}
                onClick={() => void handleStartProcess('service_runner')}
              >
                {busyKey === 'proc-start:service_runner' ? (
                  <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                ) : (
                  <Play className="mr-1.5 h-4 w-4" />
                )}
                Start Engine
              </Button>
            ) : (
              <>
                <Button
                  size="sm"
                  variant="destructive"
                  disabled={busyKey !== null}
                  onClick={() => void handleStopProcess('service_runner')}
                >
                  {busyKey === 'proc-stop:service_runner' ? (
                    <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                  ) : (
                    <Square className="mr-1.5 h-4 w-4" />
                  )}
                  Stop Engine
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={busyKey !== null}
                  onClick={() => void handleRestartProcess('service_runner')}
                >
                  {busyKey === 'proc-restart:service_runner' ? (
                    <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                  ) : (
                    <RotateCw className="mr-1.5 h-4 w-4" />
                  )}
                  Restart
                </Button>
              </>
            ))}

          {/* Live Engine Workflow Actions */}
          {engineReachable && (
            <>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void handleCheckToken()}
                disabled={busyKey !== null}
              >
                {busyKey === 'check-token' ? (
                  <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                ) : (
                  <KeyRound className="mr-1.5 h-4 w-4" />
                )}
                Check Session
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void handleReconcile()}
                disabled={busyKey !== null}
              >
                {busyKey === 'reconcile' ? (
                  <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                ) : (
                  <ArrowDownUp className="mr-1.5 h-4 w-4" />
                )}
                Reconcile
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void handleRunCycle()}
                disabled={busyKey !== null}
              >
                {busyKey === 'cycle' ? (
                  <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                ) : (
                  <Play className="mr-1.5 h-4 w-4" />
                )}
                Run Cycle
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => setTakeoverDialogOpen(true)}
                disabled={busyKey !== null}
              >
                <Briefcase className="mr-1.5 h-4 w-4" />
                Takeover
              </Button>
              <Button
                size="sm"
                onClick={() => {
                  setStartInitialSymbol('')
                  setStartDialogOpen(true)
                }}
                disabled={busyKey !== null}
              >
                <Plus className="mr-1.5 h-4 w-4" />
                Start Task
              </Button>
            </>
          )}
        </div>
      </div>

      {/* Show connection error alert only when we expect the API to be reachable (external mode or managed service is running) */}
      {overviewQuery.isError && (!isManagedMode || serviceRunning) && (
        <Alert variant="destructive">
          <AlertCircle className="h-4 w-4" />
          <AlertTitle>Trading Engine Connection Issue</AlertTitle>
          <AlertDescription className="flex flex-wrap items-center justify-between gap-3 mt-1">
            <span>
              {overviewQuery.error instanceof Error
                ? overviewQuery.error.message
                : 'The Trading Engine is not reachable right now.'}
            </span>
            <Button
              size="sm"
              variant="outline"
              onClick={() => void overviewQuery.refetch()}
              disabled={overviewQuery.isFetching}
            >
              Retry Connection
            </Button>
          </AlertDescription>
        </Alert>
      )}

      {/* Broker session expired warning */}
      {health && health.broker_session_valid === false && (
        <Alert variant="destructive">
          <AlertCircle className="h-4 w-4" />
          <AlertTitle>Broker Session Needs Re-Login</AlertTitle>
          <AlertDescription>
            {health.broker_session_detail ||
              'The Trading Engine detected an expired broker session. Sign in to your broker in OpenAlgo and click Check Session.'}
          </AlertDescription>
        </Alert>
      )}

      {/* KPI Summary Cards */}
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-2 space-y-0">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              Engine Processes
            </CardTitle>
            <Server className="h-4 w-4 text-muted-foreground" />
          </CardHeader>
          <CardContent>
            <div className="text-2xl font-bold">
              {runningProcessCount}
              <span className="text-sm font-normal text-muted-foreground">
                {' '}
                / {processes.length || 4} running
              </span>
            </div>
            <p className="text-xs text-muted-foreground mt-1">
              {serviceRunning
                ? `Service online (PID ${serviceProc?.pid})`
                : engineReachable
                  ? 'Connected to running engine'
                  : 'Service stopped - start from header'}
            </p>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-2 space-y-0">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              Monitored Tasks
            </CardTitle>
            <Layers className="h-4 w-4 text-muted-foreground" />
          </CardHeader>
          <CardContent>
            <div className="text-2xl font-bold">
              {metrics
                ? (metrics.task_counts.ACTIVE ?? 0) + (metrics.task_counts.IN_POSITION ?? 0)
                : '-'}
              {metrics && (
                <span className="text-sm font-normal text-muted-foreground">
                  {' '}
                  / {metrics.total_tasks} total
                </span>
              )}
            </div>
            <p className="text-xs text-muted-foreground mt-1">
              {metrics
                ? `${metrics.task_counts.IN_POSITION ?? 0} in position, ${metrics.task_counts.ACTIVE ?? 0} scanning`
                : 'Start engine to monitor tasks'}
            </p>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-2 space-y-0">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              Open Positions & uPnL
            </CardTitle>
            <TrendingUp className="h-4 w-4 text-muted-foreground" />
          </CardHeader>
          <CardContent>
            <div
              className={`text-2xl font-bold font-mono ${
                metrics ? pnlClass(metrics.unrealized_pnl) : 'text-muted-foreground'
              }`}
            >
              {metrics ? formatInr(metrics.unrealized_pnl, true) : '-'}
            </div>
            <p className="text-xs text-muted-foreground mt-1">
              {metrics
                ? `${metrics.open_positions} / ${metrics.limits.max_concurrent_positions} concurrent cap`
                : 'No live telemetry yet'}
            </p>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-2 space-y-0">
            <CardTitle className="text-sm font-medium text-muted-foreground">
              Today&apos;s Realized PnL
            </CardTitle>
            <ShieldCheck className="h-4 w-4 text-muted-foreground" />
          </CardHeader>
          <CardContent>
            <div
              className={`text-2xl font-bold font-mono ${
                metrics ? pnlClass(metrics.realized_pnl_today) : 'text-muted-foreground'
              }`}
            >
              {metrics ? formatInr(metrics.realized_pnl_today, true) : '-'}
            </div>
            <p className="text-xs text-muted-foreground mt-1">
              {metrics
                ? `${metrics.trades_today} / ${metrics.limits.max_trades_per_day} trades | Cap ${formatInr(metrics.limits.max_daily_loss)}`
                : 'Awaiting engine start'}
            </p>
          </CardContent>
        </Card>
      </div>

      {/* Main Control Center Tabs */}
      <Tabs value={activeTab} onValueChange={setActiveTab} className="space-y-4">
        <TabsList className="flex flex-wrap h-auto">
          <TabsTrigger value="processes">
            <Server className="mr-1.5 h-3.5 w-3.5" />
            Processes & Logs
            {runningProcessCount > 0 && (
              <Badge variant="default" className="ml-1.5 h-5 px-1.5 text-[10px]">
                {runningProcessCount}
              </Badge>
            )}
          </TabsTrigger>
          <TabsTrigger value="strategies">
            <Code2 className="mr-1.5 h-3.5 w-3.5" />
            Strategies ({strategies.length})
          </TabsTrigger>
          <TabsTrigger value="tasks">Tasks ({tasks.length})</TabsTrigger>
          <TabsTrigger value="positions">Positions ({openPositions.length} open)</TabsTrigger>
          <TabsTrigger value="gates">Gate Diagnostics</TabsTrigger>
          <TabsTrigger value="scanner">
            Scanner & Watchlist
            {pendingCount > 0 && (
              <Badge variant="default" className="ml-1.5 h-5 px-1.5 text-[10px]">
                {pendingCount}
              </Badge>
            )}
          </TabsTrigger>
          <TabsTrigger value="console">
            <Terminal className="mr-1.5 h-3.5 w-3.5" />
            Console
          </TabsTrigger>
          <TabsTrigger value="config">
            <Settings className="mr-1.5 h-3.5 w-3.5" />
            Configuration
          </TabsTrigger>
        </TabsList>

        {/* TAB 1: PROCESSES & LOGS */}
        <TabsContent value="processes">
          <ProcessControlPanel
            processes={processes}
            runtimeConfig={runtimeConfig}
            strategies={strategies}
            isLoading={processesQuery.isLoading}
            busyKey={busyKey}
            autoRefresh={autoRefresh}
            onStart={handleStartProcess}
            onStop={handleStopProcess}
            onRestart={handleRestartProcess}
            onClearLogs={handleClearLogs}
            onOpenConfig={() => setActiveTab('config')}
          />
        </TabsContent>

        {/* TAB 2: STRATEGIES LIBRARY & EDITOR */}
        <TabsContent value="strategies">
          <StrategyManagerPanel
            strategies={strategies}
            isLoading={strategiesQuery.isLoading}
            busyKey={busyKey}
            onCreateStrategy={handleCreateStrategy}
            onUpdateStrategy={handleUpdateStrategy}
            onDeleteStrategy={handleDeleteStrategy}
          />
        </TabsContent>

        {/* TAB 2: TASKS */}
        <TabsContent value="tasks" className="space-y-4">
          {!engineReachable ? (
            renderEngineOfflineNotice('monitored symbol tasks')
          ) : (
            <Card>
              <CardHeader className="pb-3">
                <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                  <div>
                    <CardTitle className="text-base">Monitored Symbol Tasks</CardTitle>
                    <CardDescription>
                      Tasks persist in the engine&apos;s SQLite store and resume automatically each
                      NSE trading day at 09:00 IST.
                    </CardDescription>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="relative w-44">
                      <Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
                      <Input
                        placeholder="Filter symbol..."
                        value={taskSearch}
                        onChange={(e) => setTaskSearch(e.target.value)}
                        className="pl-8 h-9"
                      />
                    </div>
                    <div className="flex rounded-md border p-0.5 text-xs">
                      {(['ALL', 'ACTIVE', 'IN_POSITION', 'STOPPED'] as const).map((status) => (
                        <button
                          key={status}
                          type="button"
                          onClick={() => setTaskFilter(status)}
                          className={`rounded px-2 py-1 transition-colors ${
                            taskFilter === status
                              ? 'bg-primary text-primary-foreground font-medium'
                              : 'text-muted-foreground hover:text-foreground'
                          }`}
                        >
                          {status === 'ALL'
                            ? 'All'
                            : status === 'IN_POSITION'
                              ? 'In Position'
                              : status === 'ACTIVE'
                                ? 'Active'
                                : 'Stopped'}
                        </button>
                      ))}
                    </div>
                    {stoppedCount > 0 && (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => void handleCleanupStopped()}
                        disabled={busyKey !== null}
                      >
                        <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                        Clear Stopped ({stoppedCount})
                      </Button>
                    )}
                  </div>
                </div>
              </CardHeader>
              <CardContent>
                {statusQuery.isLoading ? (
                  <Skeleton className="h-48" />
                ) : filteredTasks.length === 0 ? (
                  <EmptyState
                    icon={Cpu}
                    title={tasks.length === 0 ? 'No tasks running yet' : 'No matching tasks'}
                    description={
                      tasks.length === 0
                        ? 'Start a CNC, Swing Momentum, or MIS intraday task, or take over an existing broker position.'
                        : 'Try clearing the search box or switching the status filter.'
                    }
                    action={
                      tasks.length === 0 ? (
                        <Button className="mt-4" size="sm" onClick={() => setStartDialogOpen(true)}>
                          <Plus className="mr-1.5 h-4 w-4" />
                          Start First Task
                        </Button>
                      ) : undefined
                    }
                  />
                ) : (
                  <div className="rounded-md border overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>Symbol</TableHead>
                          <TableHead>Strategy</TableHead>
                          <TableHead>Mode / TF</TableHead>
                          <TableHead>Status</TableHead>
                          <TableHead className="text-right">LTP</TableHead>
                          <TableHead>Last Check</TableHead>
                          <TableHead>Latest Summary</TableHead>
                          <TableHead className="text-right">Actions</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {filteredTasks.map((task) => {
                          const isStopped = task.status === 'STOPPED'
                          const isInPos = task.status === 'IN_POSITION'
                          return (
                            <TableRow key={task.symbol}>
                              <TableCell className="font-semibold">
                                <div>{task.symbol}</div>
                                <div className="text-[11px] font-normal text-muted-foreground">
                                  {task.exchange}
                                </div>
                              </TableCell>
                              <TableCell>{formatStrategyLabel(task.strategy_name)}</TableCell>
                              <TableCell>
                                <Badge variant="outline" className="font-mono text-xs">
                                  {task.product} {task.interval}
                                </Badge>
                              </TableCell>
                              <TableCell>
                                <Badge variant={taskStatusBadgeVariant(task.status)}>
                                  {task.status === 'IN_POSITION' ? 'In Position' : task.status}
                                </Badge>
                              </TableCell>
                              <TableCell className="text-right font-mono">
                                {task.last_price ? `₹${formatPrice(task.last_price)}` : '-'}
                              </TableCell>
                              <TableCell className="text-xs text-muted-foreground whitespace-nowrap">
                                {formatTimeShort(task.last_checked_at)}
                              </TableCell>
                              <TableCell className="max-w-xs text-xs text-muted-foreground">
                                <span className="line-clamp-2">{task.last_signal_summary}</span>
                              </TableCell>
                              <TableCell className="text-right whitespace-nowrap">
                                <div className="inline-flex items-center gap-1">
                                  <Button
                                    size="sm"
                                    variant="ghost"
                                    className="h-7 px-2 text-xs"
                                    onClick={() => {
                                      setSelectedGateSymbol(task.symbol)
                                      setActiveTab('gates')
                                    }}
                                  >
                                    Gates
                                  </Button>
                                  {isStopped ? (
                                    <Button
                                      size="sm"
                                      variant="outline"
                                      className="h-7 px-2 text-xs"
                                      disabled={busyKey !== null}
                                      onClick={() => void handleQuickResume(task)}
                                    >
                                      <Play className="mr-1 h-3 w-3" />
                                      Resume
                                    </Button>
                                  ) : (
                                    <Button
                                      size="sm"
                                      variant="outline"
                                      className="h-7 px-2 text-xs"
                                      disabled={busyKey !== null}
                                      onClick={() => void handleStopTask(task.symbol)}
                                    >
                                      <Square className="mr-1 h-3 w-3" />
                                      Stop
                                    </Button>
                                  )}
                                  {isInPos && (
                                    <Button
                                      size="sm"
                                      variant="destructive"
                                      className="h-7 px-2 text-xs"
                                      disabled={busyKey !== null}
                                      onClick={() => setExitSymbol(task.symbol)}
                                    >
                                      <XOctagon className="mr-1 h-3 w-3" />
                                      Exit
                                    </Button>
                                  )}
                                </div>
                              </TableCell>
                            </TableRow>
                          )
                        })}
                      </TableBody>
                    </Table>
                  </div>
                )}
              </CardContent>
            </Card>
          )}
        </TabsContent>

        {/* TAB 3: POSITIONS & HISTORY */}
        <TabsContent value="positions" className="space-y-6">
          {!engineReachable ? (
            renderEngineOfflineNotice('open positions and trade history')
          ) : (
            <>
              <Card>
                <CardHeader>
                  <CardTitle className="text-base">
                    Open Engine Positions ({openPositions.length})
                  </CardTitle>
                  <CardDescription>
                    Positions actively managed by the Trading Engine, including taken-over broker
                    positions and holdings.
                  </CardDescription>
                </CardHeader>
                <CardContent>
                  {positionsQuery.isLoading ? (
                    <Skeleton className="h-40" />
                  ) : openPositions.length === 0 ? (
                    <EmptyState
                      icon={Briefcase}
                      title="No open engine positions"
                      description="Open trades entered by the engine or taken over from your broker will appear here with live stop levels and unrealized PnL."
                    />
                  ) : (
                    <div className="rounded-md border overflow-x-auto">
                      <Table>
                        <TableHeader>
                          <TableRow>
                            <TableHead>Symbol</TableHead>
                            <TableHead>Strategy</TableHead>
                            <TableHead>Product / Side</TableHead>
                            <TableHead className="text-right">Qty</TableHead>
                            <TableHead className="text-right">Entry</TableHead>
                            <TableHead className="text-right">Current</TableHead>
                            <TableHead className="text-right">Stop / Trail</TableHead>
                            <TableHead className="text-right">Unrealized PnL</TableHead>
                            <TableHead className="text-right">Action</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {openPositions.map((pos) => {
                            const effSl = pos.trailing_stop ?? pos.stop_loss
                            const uPnl =
                              pos.unrealized_pnl ??
                              (pos.side === 'SHORT'
                                ? (pos.entry_price - pos.current_price) * pos.quantity
                                : (pos.current_price - pos.entry_price) * pos.quantity)
                            return (
                              <TableRow key={pos.position_id}>
                                <TableCell className="font-semibold">{pos.symbol}</TableCell>
                                <TableCell>{formatStrategyLabel(pos.strategy_name)}</TableCell>
                                <TableCell>
                                  <div className="flex items-center gap-1.5">
                                    <Badge variant="outline" className="text-xs">
                                      {pos.product}
                                    </Badge>
                                    <Badge
                                      variant={pos.side === 'SHORT' ? 'destructive' : 'secondary'}
                                      className="text-xs"
                                    >
                                      {pos.side}
                                    </Badge>
                                  </div>
                                </TableCell>
                                <TableCell className="text-right font-mono">
                                  {pos.quantity}
                                </TableCell>
                                <TableCell className="text-right font-mono">
                                  ₹{formatPrice(pos.entry_price)}
                                </TableCell>
                                <TableCell className="text-right font-mono">
                                  ₹{formatPrice(pos.current_price)}
                                </TableCell>
                                <TableCell className="text-right font-mono text-xs">
                                  {effSl ? `₹${formatPrice(effSl)}` : '-'}
                                  {pos.trailing_stop ? (
                                    <span className="block text-[10px] text-muted-foreground">
                                      Trailing
                                    </span>
                                  ) : null}
                                </TableCell>
                                <TableCell
                                  className={`text-right font-mono font-medium ${pnlClass(uPnl)}`}
                                >
                                  {formatInr(uPnl, true)}
                                </TableCell>
                                <TableCell className="text-right">
                                  <Button
                                    size="sm"
                                    variant="destructive"
                                    className="h-7 px-2 text-xs"
                                    disabled={busyKey !== null}
                                    onClick={() => setExitSymbol(pos.symbol)}
                                  >
                                    Exit Now
                                  </Button>
                                </TableCell>
                              </TableRow>
                            )
                          })}
                        </TableBody>
                      </Table>
                    </div>
                  )}
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <CardTitle className="text-base">
                    Recent Closed Trades ({closedPositions.length})
                  </CardTitle>
                  <CardDescription>
                    Most recently closed or broker-reconciled trades from the engine&apos;s SQLite
                    ledger.
                  </CardDescription>
                </CardHeader>
                <CardContent>
                  {closedPositions.length === 0 ? (
                    <p className="text-sm text-muted-foreground py-6 text-center">
                      No closed trades recorded yet.
                    </p>
                  ) : (
                    <div className="rounded-md border overflow-x-auto">
                      <Table>
                        <TableHeader>
                          <TableRow>
                            <TableHead>Symbol</TableHead>
                            <TableHead>Strategy</TableHead>
                            <TableHead>Product / Side</TableHead>
                            <TableHead className="text-right">Qty</TableHead>
                            <TableHead className="text-right">Entry -&gt; Exit</TableHead>
                            <TableHead className="text-right">Realized PnL</TableHead>
                            <TableHead>Exit Reason</TableHead>
                            <TableHead>Closed At</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {closedPositions.map((pos) => (
                            <TableRow key={pos.position_id}>
                              <TableCell className="font-semibold">{pos.symbol}</TableCell>
                              <TableCell>{formatStrategyLabel(pos.strategy_name)}</TableCell>
                              <TableCell className="text-xs">
                                {pos.product} {pos.side}
                              </TableCell>
                              <TableCell className="text-right font-mono">{pos.quantity}</TableCell>
                              <TableCell className="text-right font-mono text-xs whitespace-nowrap">
                                ₹{formatPrice(pos.entry_price)} -&gt; ₹
                                {formatPrice(pos.exit_price ?? pos.current_price)}
                              </TableCell>
                              <TableCell
                                className={`text-right font-mono font-medium ${pnlClass(pos.realized_pnl)}`}
                              >
                                {formatInr(pos.realized_pnl, true)}
                              </TableCell>
                              <TableCell className="max-w-xs text-xs text-muted-foreground">
                                {pos.exit_reason || pos.status}
                              </TableCell>
                              <TableCell className="text-xs text-muted-foreground whitespace-nowrap">
                                {formatTimeShort(pos.closed_at || pos.opened_at)}
                              </TableCell>
                            </TableRow>
                          ))}
                        </TableBody>
                      </Table>
                    </div>
                  )}
                </CardContent>
              </Card>
            </>
          )}
        </TabsContent>

        {/* TAB 4: GATE DIAGNOSTICS */}
        <TabsContent value="gates">
          {!engineReachable ? (
            renderEngineOfflineNotice('live strategy gate diagnostics')
          ) : (
            <GateAnalysisPanel
              items={analysisQuery.data?.items || []}
              isLoading={analysisQuery.isLoading}
              selectedSymbol={selectedGateSymbol}
              onClearSelection={() => setSelectedGateSymbol(null)}
              onRunCycle={() => void handleRunCycle()}
              isRunningCycle={busyKey === 'cycle'}
            />
          )}
        </TabsContent>

        {/* TAB 5: SCANNER & WATCHLIST */}
        <TabsContent value="scanner">
          {!engineReachable ? (
            renderEngineOfflineNotice('the catalyst scanner and dynamic watchlist')
          ) : (
            <ScannerWatchlistPanel
              watchlist={watchlistQuery.data}
              pending={pendingQuery.data}
              strategies={strategies}
              isLoading={watchlistQuery.isLoading || pendingQuery.isLoading}
              busyKey={busyKey}
              onRunScanner={handleRunScanner}
              onApproveAll={handleApproveAll}
              onRejectAll={handleRejectAll}
              onApproveCatalyst={handleApproveCatalyst}
              onIgnoreCatalyst={handleIgnoreCatalyst}
              onAddWatchlist={handleAddWatchlist}
              onRemoveWatchlist={handleRemoveWatchlist}
            />
          )}
        </TabsContent>

        {/* TAB 6: CONSOLE */}
        <TabsContent value="console">
          {!engineReachable ? (
            renderEngineOfflineNotice('the interactive command console')
          ) : (
            <ConsoleConfigPanel
              config={configQuery.data}
              onRunCommand={handleRunCommand}
              isRunningCommand={busyKey === 'command'}
            />
          )}
        </TabsContent>

        {/* TAB 7: CONFIGURATION */}
        <TabsContent value="config">
          <EngineSettingsPanel
            runtimeConfig={runtimeConfig}
            isLoading={runtimeQuery.isLoading}
            busyKey={busyKey}
            onSaveRuntime={handleSaveRuntimeConfig}
            onSaveYaml={handleSaveYamlConfig}
          />
        </TabsContent>
      </Tabs>

      {/* Dialogs */}
      <StartTaskDialog
        open={startDialogOpen}
        onOpenChange={setStartDialogOpen}
        onSubmit={handleStartTask}
        isSubmitting={Boolean(busyKey?.startsWith('start:'))}
        config={configQuery.data}
        strategies={strategies}
        initialSymbol={startInitialSymbol}
      />
      <TakeoverDialog
        open={takeoverDialogOpen}
        onOpenChange={setTakeoverDialogOpen}
        onSubmit={handleTakeover}
        isSubmitting={Boolean(busyKey?.startsWith('takeover:'))}
        strategies={strategies}
      />
      <ExitPositionDialog
        symbol={exitSymbol}
        onClose={() => setExitSymbol(null)}
        onConfirm={handleConfirmExit}
        isSubmitting={Boolean(busyKey?.startsWith('exit:'))}
      />
    </div>
  )
}
