import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Info,
  Play,
  RefreshCw,
  ShieldCheck,
  XCircle,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { EmptyState } from '@/components/ui/empty-state'
import { Progress } from '@/components/ui/progress'
import type { GateState, TaskGateAnalysis } from '@/types/trading-engine'
import { formatPrice, formatStrategyLabel } from './formatters'

interface GateAnalysisPanelProps {
  items: TaskGateAnalysis[]
  isLoading: boolean
  selectedSymbol?: string | null
  onClearSelection?: () => void
  onRunCycle: () => void
  isRunningCycle: boolean
}

function GateIcon({ state }: { state: GateState }) {
  switch (state) {
    case 'pass':
      return <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
    case 'fail':
      return <XCircle className="h-4 w-4 shrink-0 text-red-600 dark:text-red-400" />
    case 'warn':
      return <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
    case 'wait':
      return <Clock className="h-4 w-4 shrink-0 text-muted-foreground" />
    default:
      return <Info className="h-4 w-4 shrink-0 text-muted-foreground" />
  }
}

function asNumber(value: unknown): number | null {
  if (typeof value === 'number' && !Number.isNaN(value)) return value
  if (typeof value === 'string' && value.trim() !== '') {
    const n = Number(value)
    return Number.isNaN(n) ? null : n
  }
  return null
}

export function GateAnalysisPanel({
  items,
  isLoading,
  selectedSymbol,
  onClearSelection,
  onRunCycle,
  isRunningCycle,
}: GateAnalysisPanelProps) {
  const visible = selectedSymbol
    ? items.filter((i) => i.symbol.toUpperCase() === selectedSymbol.toUpperCase())
    : items

  if (isLoading) {
    return (
      <div className="grid gap-4 md:grid-cols-2">
        {[1, 2].map((k) => (
          <Card key={k} className="animate-pulse">
            <CardHeader>
              <div className="h-5 w-32 rounded bg-muted" />
              <div className="h-4 w-48 rounded bg-muted mt-1" />
            </CardHeader>
            <CardContent className="space-y-2">
              <div className="h-3 w-full rounded bg-muted" />
              <div className="h-3 w-4/5 rounded bg-muted" />
              <div className="h-3 w-3/4 rounded bg-muted" />
            </CardContent>
          </Card>
        ))}
      </div>
    )
  }

  if (items.length === 0) {
    return (
      <Card>
        <CardContent className="pt-6">
          <EmptyState
            icon={ShieldCheck}
            title="No strategy gates to inspect"
            description="Start a task first, then run a monitoring cycle to populate live EMA, RSI, ADX and RVOL gate diagnostics."
          />
        </CardContent>
      </Card>
    )
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <p className="text-sm text-muted-foreground">
            Gate-by-gate strategy evaluation for {visible.length} monitored symbol
            {visible.length === 1 ? '' : 's'}.
          </p>
          {selectedSymbol && onClearSelection && (
            <Button variant="ghost" size="sm" onClick={onClearSelection}>
              Show all ({items.length})
            </Button>
          )}
        </div>
        <Button size="sm" variant="outline" onClick={onRunCycle} disabled={isRunningCycle}>
          {isRunningCycle ? (
            <RefreshCw className="mr-2 h-4 w-4 animate-spin" />
          ) : (
            <Play className="mr-2 h-4 w-4" />
          )}
          Refresh Candles Now
        </Button>
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        {visible.map((item) => {
          const ind = item.indicators || {}
          const emaFast = asNumber(ind.ema_fast)
          const emaSlow = asNumber(ind.ema_slow)
          const emaTrend = asNumber(ind.ema_trend)
          const rsi = asNumber(ind.rsi)
          const rvol = asNumber(ind.rvol)
          const dailyAdx = asNumber(ind.daily_adx)
          const rsNifty = asNumber(ind.rs_vs_nifty)

          const gateItems =
            item.gate_items && item.gate_items.length > 0
              ? item.gate_items
              : item.gates.map((label) => ({ state: 'info' as GateState, label }))

          return (
            <Card key={item.symbol} className="flex flex-col">
              <CardHeader className="pb-3">
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <CardTitle className="text-base flex items-center gap-2">
                      <span>{item.symbol}</span>
                      <Badge variant="outline">{formatStrategyLabel(item.strategy)}</Badge>
                      <Badge variant="secondary">
                        {item.product} {item.interval}
                      </Badge>
                    </CardTitle>
                    <CardDescription className="mt-1">
                      LTP: {item.ltp > 0 ? `₹${formatPrice(item.ltp)}` : 'Awaiting feed'} | Status:{' '}
                      {item.status}
                    </CardDescription>
                  </div>
                  <div className="text-right">
                    <div className="text-sm font-semibold">
                      {item.total_gates > 0
                        ? `${item.passed_gates}/${item.total_gates} gates`
                        : 'Pending'}
                    </div>
                    <div className="text-xs text-muted-foreground">
                      {item.total_gates > 0 ? `${item.score_pct.toFixed(0)}% ready` : 'No candles'}
                    </div>
                  </div>
                </div>
                {item.total_gates > 0 && <Progress value={item.score_pct} className="h-1.5 mt-2" />}
              </CardHeader>

              <CardContent className="space-y-3 flex-1">
                {item.has_telemetry && (
                  <div className="grid grid-cols-3 sm:grid-cols-5 gap-2 rounded-md bg-muted/40 p-2 text-xs">
                    <div>
                      <div className="text-muted-foreground">EMA 9</div>
                      <div className="font-mono font-medium">{formatPrice(emaFast)}</div>
                    </div>
                    <div>
                      <div className="text-muted-foreground">EMA 21</div>
                      <div className="font-mono font-medium">{formatPrice(emaSlow)}</div>
                    </div>
                    <div>
                      <div className="text-muted-foreground">EMA 50</div>
                      <div className="font-mono font-medium">{formatPrice(emaTrend)}</div>
                    </div>
                    <div>
                      <div className="text-muted-foreground">RSI</div>
                      <div className="font-mono font-medium">
                        {rsi !== null ? rsi.toFixed(1) : '-'}
                      </div>
                    </div>
                    <div>
                      <div className="text-muted-foreground">RVOL</div>
                      <div className="font-mono font-medium">
                        {rvol !== null ? `${rvol.toFixed(2)}x` : '-'}
                      </div>
                    </div>
                    {dailyAdx !== null && (
                      <div>
                        <div className="text-muted-foreground">Daily ADX</div>
                        <div className="font-mono font-medium">{dailyAdx.toFixed(1)}</div>
                      </div>
                    )}
                    {rsNifty !== null && (
                      <div>
                        <div className="text-muted-foreground">20d RS</div>
                        <div className="font-mono font-medium">
                          {rsNifty >= 0 ? `+${rsNifty.toFixed(1)}%` : `${rsNifty.toFixed(1)}%`}
                        </div>
                      </div>
                    )}
                  </div>
                )}

                <ul className="space-y-1.5 text-sm">
                  {gateItems.map((gate, idx) => (
                    <li key={`${item.symbol}-g-${idx}`} className="flex items-start gap-2">
                      <span className="mt-0.5">
                        <GateIcon state={gate.state} />
                      </span>
                      <span className="text-xs leading-5">{gate.label}</span>
                    </li>
                  ))}
                </ul>

                <div className="rounded-md border bg-muted/20 p-2.5 text-xs">
                  <div className="font-medium text-foreground">{item.verdict}</div>
                  {item.last_note && item.last_note !== item.verdict && (
                    <div className="text-muted-foreground mt-1">{item.last_note}</div>
                  )}
                </div>
              </CardContent>
            </Card>
          )
        })}
      </div>
    </div>
  )
}
