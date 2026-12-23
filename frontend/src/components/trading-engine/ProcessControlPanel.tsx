import { useQuery } from '@tanstack/react-query'
import {
  FileText,
  Loader2,
  Play,
  RefreshCw,
  RotateCw,
  Search,
  Server,
  Square,
  Trash2,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { tradingEngineApi } from '@/api/trading-engine'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import type {
  ManagedProcessId,
  ManagedProcessInfo,
  ManagedProcessStatus,
  RuntimeConfig,
  StrategyCatalogItem,
} from '@/types/trading-engine'
import { formatModeLabel, formatTimeShort } from './formatters'

interface ProcessControlPanelProps {
  processes: ManagedProcessInfo[]
  runtimeConfig?: RuntimeConfig
  strategies?: StrategyCatalogItem[]
  isLoading: boolean
  busyKey: string | null
  autoRefresh: boolean
  onStart: (processId: ManagedProcessId, options?: Record<string, unknown>) => Promise<void>
  onStop: (processId: ManagedProcessId) => Promise<void>
  onRestart: (processId: ManagedProcessId, options?: Record<string, unknown>) => Promise<void>
  onClearLogs: (processId: ManagedProcessId) => Promise<void>
  onOpenConfig: () => void
}

const DEFAULT_ORCHESTRATOR_STRATEGIES = [
  { id: 'ema_crossover', label: 'EMA 9/21' },
  { id: 'basket_momentum', label: 'Basket Momentum' },
  { id: 'vwap_breakout', label: 'VWAP Breakout' },
  { id: 'liquidity_sweep', label: 'Liquidity Sweep' },
]

function statusBadgeVariant(
  status: ManagedProcessStatus
): 'default' | 'secondary' | 'outline' | 'destructive' {
  switch (status) {
    case 'running':
      return 'default'
    case 'completed':
      return 'secondary'
    case 'exited':
      return 'destructive'
    default:
      return 'outline'
  }
}

function formatUptime(seconds: number): string {
  if (seconds <= 0) return '-'
  const h = Math.floor(seconds / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  const s = seconds % 60
  if (h > 0) return `${h}h ${m}m ${s}s`
  if (m > 0) return `${m}m ${s}s`
  return `${s}s`
}

function parseSymbols(raw: string): string[] {
  return raw
    .split(/[,\s]+/)
    .map((s) => s.trim().toUpperCase())
    .filter(Boolean)
}

export function ProcessControlPanel({
  processes,
  runtimeConfig,
  strategies,
  isLoading,
  busyKey,
  autoRefresh,
  onStart,
  onStop,
  onRestart,
  onClearLogs,
  onOpenConfig,
}: ProcessControlPanelProps) {
  const orchestratorOptions = useMemo(() => {
    if (!strategies || strategies.length === 0) return DEFAULT_ORCHESTRATOR_STRATEGIES
    return strategies
      .filter((s) => s.supports_orchestrator && s.valid)
      .map((s) => ({ id: s.key, label: s.label }))
  }, [strategies])

  const [selectedLogProc, setSelectedLogProc] = useState<ManagedProcessId>('service_runner')
  const [tailLines, setTailLines] = useState('300')
  const [logSearch, setLogSearch] = useState('')

  // Launch options per process
  const [serviceMode, setServiceMode] = useState<'default' | 'dry_run' | 'live'>('default')

  const [orchMode, setOrchMode] = useState<'default' | 'dry_run' | 'live'>('default')
  const [orchIntraday, setOrchIntraday] = useState(false)
  const [orchIgnoreHours, setOrchIgnoreHours] = useState(false)
  const [orchStrategies, setOrchStrategies] = useState<string[]>([
    'ema_crossover',
    'basket_momentum',
    'vwap_breakout',
    'liquidity_sweep',
  ])
  const [orchSymbols, setOrchSymbols] = useState('')

  const [emaWeeks, setEmaWeeks] = useState('12')
  const [emaIntraday, setEmaIntraday] = useState(false)
  const [emaSymbols, setEmaSymbols] = useState('')

  const [swingWeeks, setSwingWeeks] = useState('54')
  const [swingSymbols, setSwingSymbols] = useState('')

  const logsQuery = useQuery({
    queryKey: ['trading-engine', 'process-logs', selectedLogProc, tailLines],
    queryFn: () => tradingEngineApi.getProcessLogs(selectedLogProc, Number(tailLines) || 300),
    refetchInterval: autoRefresh ? 4000 : false,
  })

  const filteredLogContent = useMemo(() => {
    const lines = logsQuery.data?.lines || []
    const q = logSearch.trim().toLowerCase()
    if (!q) return lines.join('\n')
    return lines.filter((line) => line.toLowerCase().includes(q)).join('\n')
  }, [logsQuery.data?.lines, logSearch])

  const dirValid = Boolean(runtimeConfig?.engine_dir_valid)

  const buildStartOptions = (id: ManagedProcessId): Record<string, unknown> => {
    if (id === 'service_runner') {
      return serviceMode === 'default' ? {} : { execution_mode: serviceMode }
    }
    if (id === 'orchestrator') {
      const syms = parseSymbols(orchSymbols)
      return {
        ...(orchMode === 'default' ? {} : { execution_mode: orchMode }),
        intraday: orchIntraday,
        ignore_market_hours: orchIgnoreHours,
        ...(orchStrategies.length > 0 && orchStrategies.length < orchestratorOptions.length
          ? { strategies: orchStrategies }
          : {}),
        ...(syms.length > 0 ? { symbols: syms } : {}),
      }
    }
    if (id === 'backtest_ema') {
      const syms = parseSymbols(emaSymbols)
      return {
        weeks: Number(emaWeeks) || 12,
        intraday: emaIntraday,
        ...(syms.length > 0 ? { symbols: syms } : {}),
      }
    }
    const syms = parseSymbols(swingSymbols)
    return {
      weeks: Number(swingWeeks) || 54,
      ...(syms.length > 0 ? { symbols: syms } : {}),
    }
  }

  const toggleStrategy = (id: string) => {
    setOrchStrategies((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]
    )
  }

  return (
    <div className="space-y-6">
      {!dirValid && (
        <Card className="border-amber-500/50 bg-amber-500/5">
          <CardContent className="flex flex-wrap items-center justify-between gap-3 py-4">
            <div className="space-y-0.5">
              <p className="text-sm font-medium">TradingEngine directory not configured yet</p>
              <p className="text-xs text-muted-foreground">
                {runtimeConfig?.engine_dir_reason ||
                  'Point OpenAlgo to your local TradingEngine folder in the Configuration tab to start and stop processes here.'}
              </p>
            </div>
            <Button size="sm" onClick={onOpenConfig}>
              Open Configuration
            </Button>
          </CardContent>
        </Card>
      )}

      {/* Process Cards Grid */}
      <div className="grid gap-4 lg:grid-cols-2">
        {isLoading
          ? [1, 2, 3, 4].map((k) => (
              <Card key={k} className="animate-pulse">
                <CardHeader>
                  <div className="h-5 w-48 rounded bg-muted" />
                  <div className="h-4 w-72 rounded bg-muted mt-1" />
                </CardHeader>
                <CardContent>
                  <div className="h-20 rounded bg-muted" />
                </CardContent>
              </Card>
            ))
          : processes.map((proc) => {
              const isRunning = proc.status === 'running'
              const isStarting = busyKey === `proc-start:${proc.id}`
              const isStopping = busyKey === `proc-stop:${proc.id}`
              const isRestarting = busyKey === `proc-restart:${proc.id}`
              return (
                <Card key={proc.id} className="flex flex-col">
                  <CardHeader className="pb-3">
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <CardTitle className="text-base flex items-center gap-2">
                          <Server className="h-4 w-4 text-primary" />
                          {proc.name}
                          <Badge variant={statusBadgeVariant(proc.status)} className="capitalize">
                            {proc.status}
                          </Badge>
                        </CardTitle>
                        <CardDescription className="mt-1 text-xs">
                          {proc.description}
                        </CardDescription>
                      </div>
                      <Badge variant="outline" className="font-mono text-[11px] shrink-0">
                        {proc.script}
                      </Badge>
                    </div>
                  </CardHeader>

                  <CardContent className="space-y-3 flex-1 flex flex-col justify-between">
                    {/* Runtime telemetry strip */}
                    <div className="grid grid-cols-3 gap-2 rounded-md bg-muted/40 p-2.5 text-xs">
                      <div>
                        <div className="text-muted-foreground">PID / Exit</div>
                        <div className="font-mono font-medium">
                          {isRunning
                            ? `PID ${proc.pid}`
                            : proc.exit_code !== null
                              ? `Exit ${proc.exit_code}`
                              : '-'}
                        </div>
                      </div>
                      <div>
                        <div className="text-muted-foreground">Uptime</div>
                        <div className="font-mono font-medium">
                          {isRunning
                            ? formatUptime(proc.uptime_seconds)
                            : formatTimeShort(proc.stopped_at)}
                        </div>
                      </div>
                      <div>
                        <div className="text-muted-foreground">Mode</div>
                        <div className="font-medium truncate">
                          {proc.execution_mode ? formatModeLabel(proc.execution_mode) : '-'}
                        </div>
                      </div>
                    </div>

                    {/* Per-process launch options */}
                    {proc.id === 'service_runner' && (
                      <div className="grid grid-cols-2 gap-2 items-end text-xs">
                        <div className="space-y-1">
                          <Label className="text-xs">Launch Mode</Label>
                          <Select
                            value={serviceMode}
                            onValueChange={(v) =>
                              setServiceMode(v as 'default' | 'dry_run' | 'live')
                            }
                            disabled={isRunning}
                          >
                            <SelectTrigger className="h-8 text-xs">
                              <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                              <SelectItem value="default">
                                Config default ({formatModeLabel(runtimeConfig?.execution_mode)})
                              </SelectItem>
                              <SelectItem value="dry_run">Dry Run (No Orders)</SelectItem>
                              <SelectItem value="live">Live Execution</SelectItem>
                            </SelectContent>
                          </Select>
                        </div>
                        <div className="text-xs text-muted-foreground rounded-md border px-2.5 py-1.5">
                          Control API:{' '}
                          <span className="font-mono">
                            {runtimeConfig?.api_host || '127.0.0.1'}:
                            {runtimeConfig?.api_port || 8787}
                          </span>
                        </div>
                      </div>
                    )}

                    {proc.id === 'orchestrator' && (
                      <div className="space-y-2.5 text-xs">
                        <div className="grid grid-cols-2 gap-2">
                          <div className="space-y-1">
                            <Label className="text-xs">Mode</Label>
                            <Select
                              value={orchMode}
                              onValueChange={(v) =>
                                setOrchMode(v as 'default' | 'dry_run' | 'live')
                              }
                              disabled={isRunning}
                            >
                              <SelectTrigger className="h-8 text-xs">
                                <SelectValue />
                              </SelectTrigger>
                              <SelectContent>
                                <SelectItem value="default">Config default</SelectItem>
                                <SelectItem value="dry_run">Dry Run (No Orders)</SelectItem>
                                <SelectItem value="live">Live Execution</SelectItem>
                              </SelectContent>
                            </Select>
                          </div>
                          <div className="space-y-1">
                            <Label className="text-xs">Symbols (optional)</Label>
                            <Input
                              className="h-8 text-xs"
                              placeholder="RELIANCE, HAL"
                              value={orchSymbols}
                              onChange={(e) => setOrchSymbols(e.target.value)}
                              disabled={isRunning}
                            />
                          </div>
                        </div>
                        <div className="flex flex-wrap gap-3">
                          {orchestratorOptions.map((s) => (
                            <label
                              key={s.id}
                              className="inline-flex items-center gap-1.5 cursor-pointer"
                            >
                              <Checkbox
                                checked={orchStrategies.includes(s.id)}
                                onCheckedChange={() => toggleStrategy(s.id)}
                                disabled={isRunning}
                              />
                              <span>{s.label}</span>
                            </label>
                          ))}
                        </div>
                        <div className="flex flex-wrap gap-4">
                          <label className="inline-flex items-center gap-2 cursor-pointer">
                            <Switch
                              checked={orchIntraday}
                              onCheckedChange={setOrchIntraday}
                              disabled={isRunning}
                            />
                            <span>Intraday MIS</span>
                          </label>
                          <label className="inline-flex items-center gap-2 cursor-pointer">
                            <Switch
                              checked={orchIgnoreHours}
                              onCheckedChange={setOrchIgnoreHours}
                              disabled={isRunning}
                            />
                            <span>Ignore market hours</span>
                          </label>
                        </div>
                      </div>
                    )}

                    {proc.id === 'backtest_ema' && (
                      <div className="grid grid-cols-3 gap-2 items-end text-xs">
                        <div className="space-y-1">
                          <Label className="text-xs">Weeks</Label>
                          <Input
                            className="h-8 text-xs"
                            type="number"
                            min={1}
                            max={104}
                            value={emaWeeks}
                            onChange={(e) => setEmaWeeks(e.target.value)}
                            disabled={isRunning}
                          />
                        </div>
                        <div className="space-y-1">
                          <Label className="text-xs">Symbols (opt)</Label>
                          <Input
                            className="h-8 text-xs"
                            placeholder="All default"
                            value={emaSymbols}
                            onChange={(e) => setEmaSymbols(e.target.value)}
                            disabled={isRunning}
                          />
                        </div>
                        <label className="inline-flex items-center gap-2 h-8 cursor-pointer">
                          <Switch
                            checked={emaIntraday}
                            onCheckedChange={setEmaIntraday}
                            disabled={isRunning}
                          />
                          <span>Intraday MIS</span>
                        </label>
                      </div>
                    )}

                    {proc.id === 'backtest_swing' && (
                      <div className="grid grid-cols-2 gap-2 text-xs">
                        <div className="space-y-1">
                          <Label className="text-xs">Weeks</Label>
                          <Input
                            className="h-8 text-xs"
                            type="number"
                            min={1}
                            max={104}
                            value={swingWeeks}
                            onChange={(e) => setSwingWeeks(e.target.value)}
                            disabled={isRunning}
                          />
                        </div>
                        <div className="space-y-1">
                          <Label className="text-xs">Symbols (optional)</Label>
                          <Input
                            className="h-8 text-xs"
                            placeholder="All default"
                            value={swingSymbols}
                            onChange={(e) => setSwingSymbols(e.target.value)}
                            disabled={isRunning}
                          />
                        </div>
                      </div>
                    )}

                    {/* Actions */}
                    <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t">
                      <div className="flex items-center gap-2">
                        {!isRunning ? (
                          <Button
                            size="sm"
                            disabled={!dirValid || busyKey !== null}
                            onClick={() => {
                              setSelectedLogProc(proc.id)
                              void onStart(proc.id, buildStartOptions(proc.id))
                            }}
                          >
                            {isStarting ? (
                              <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                            ) : (
                              <Play className="mr-1.5 h-3.5 w-3.5" />
                            )}
                            Start
                          </Button>
                        ) : (
                          <>
                            <Button
                              size="sm"
                              variant="destructive"
                              disabled={busyKey !== null}
                              onClick={() => void onStop(proc.id)}
                            >
                              {isStopping ? (
                                <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                              ) : (
                                <Square className="mr-1.5 h-3.5 w-3.5" />
                              )}
                              Stop
                            </Button>
                            {proc.kind === 'service' && (
                              <Button
                                size="sm"
                                variant="outline"
                                disabled={busyKey !== null}
                                onClick={() => {
                                  setSelectedLogProc(proc.id)
                                  void onRestart(proc.id, buildStartOptions(proc.id))
                                }}
                              >
                                {isRestarting ? (
                                  <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                                ) : (
                                  <RotateCw className="mr-1.5 h-3.5 w-3.5" />
                                )}
                                Restart
                              </Button>
                            )}
                          </>
                        )}
                      </div>

                      <Button
                        size="sm"
                        variant={selectedLogProc === proc.id ? 'secondary' : 'ghost'}
                        className="h-8 text-xs"
                        onClick={() => setSelectedLogProc(proc.id)}
                      >
                        <FileText className="mr-1.5 h-3.5 w-3.5" />
                        View Logs
                      </Button>
                    </div>
                  </CardContent>
                </Card>
              )
            })}
      </div>

      {/* Live Process Logs */}
      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
            <div>
              <CardTitle className="text-base flex items-center gap-2">
                <FileText className="h-4 w-4" />
                Live Process Logs
              </CardTitle>
              <CardDescription className="text-xs mt-0.5">
                {logsQuery.data?.log_file ? (
                  <span className="font-mono">{logsQuery.data.log_file}</span>
                ) : (
                  'Select a process above to inspect its stdout/stderr output.'
                )}
              </CardDescription>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <Select
                value={selectedLogProc}
                onValueChange={(v) => setSelectedLogProc(v as ManagedProcessId)}
              >
                <SelectTrigger className="h-8 w-48 text-xs">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {processes.map((p) => (
                    <SelectItem key={p.id} value={p.id}>
                      {p.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>

              <Select value={tailLines} onValueChange={setTailLines}>
                <SelectTrigger className="h-8 w-28 text-xs">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="100">Last 100</SelectItem>
                  <SelectItem value="300">Last 300</SelectItem>
                  <SelectItem value="1000">Last 1000</SelectItem>
                </SelectContent>
              </Select>

              <div className="relative w-44">
                <Search className="absolute left-2.5 top-2 h-3.5 w-3.5 text-muted-foreground" />
                <Input
                  className="h-8 pl-8 text-xs"
                  placeholder="Filter log lines..."
                  value={logSearch}
                  onChange={(e) => setLogSearch(e.target.value)}
                />
              </div>

              <Button
                size="sm"
                variant="outline"
                className="h-8"
                onClick={() => void logsQuery.refetch()}
                disabled={logsQuery.isFetching}
              >
                <RefreshCw
                  className={`mr-1.5 h-3.5 w-3.5 ${logsQuery.isFetching ? 'animate-spin' : ''}`}
                />
                Refresh
              </Button>

              <Button
                size="sm"
                variant="outline"
                className="h-8"
                disabled={busyKey !== null}
                onClick={() => void onClearLogs(selectedLogProc)}
              >
                <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                Clear
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent>
          <pre className="h-[340px] overflow-auto rounded-md border bg-zinc-950 text-zinc-100 p-3 font-mono text-xs leading-5 whitespace-pre-wrap break-words">
            {logsQuery.isLoading
              ? 'Loading logs...'
              : filteredLogContent || 'No log output yet. Start the process to stream logs here.'}
          </pre>
        </CardContent>
      </Card>
    </div>
  )
}
