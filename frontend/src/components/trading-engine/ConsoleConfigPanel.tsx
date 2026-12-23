import { Loader2, Send, Settings2, Terminal } from 'lucide-react'
import { useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import type { TradingEngineConfig } from '@/types/trading-engine'
import { formatInr, formatModeLabel } from './formatters'

interface ConsoleEntry {
  id: number
  command: string
  reply: string
  timestamp: string
}

interface ConsoleConfigPanelProps {
  config?: TradingEngineConfig
  onRunCommand: (command: string) => Promise<string>
  isRunningCommand: boolean
}

const QUICK_COMMANDS = ['STATUS ALL', 'ANALYZE ALL', 'WATCHLIST', 'HEALTH', 'REFRESH', 'HELP']

export function ConsoleConfigPanel({
  config,
  onRunCommand,
  isRunningCommand,
}: ConsoleConfigPanelProps) {
  const [commandInput, setCommandInput] = useState('')
  const [history, setHistory] = useState<ConsoleEntry[]>([])

  const execute = async (raw: string) => {
    const cmd = raw.trim()
    if (!cmd) return
    const reply = await onRunCommand(cmd)
    setHistory((prev) => [
      {
        id: Date.now(),
        command: cmd,
        reply,
        timestamp: new Date().toLocaleTimeString('en-IN', { hour12: false }),
      },
      ...prev.slice(0, 19),
    ])
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!commandInput.trim() || isRunningCommand) return
    const cmd = commandInput
    setCommandInput('')
    await execute(cmd)
  }

  const intervalEntries = config ? Object.entries(config.cnc_interval_map) : []

  return (
    <div className="grid gap-6 lg:grid-cols-12">
      {/* Command Console */}
      <Card className="lg:col-span-7 flex flex-col">
        <CardHeader>
          <CardTitle className="text-base flex items-center gap-2">
            <Terminal className="h-4 w-4" />
            Engine Command Console
          </CardTitle>
          <CardDescription>
            Run the exact same commands supported by Telegram and the engine REPL (for example START
            BHARTIARTL SWING, STATUS ALL, TAKEOVER RELIANCE MIS 15m).
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 flex-1 flex flex-col">
          <div className="flex flex-wrap gap-1.5">
            {QUICK_COMMANDS.map((cmd) => (
              <Button
                key={cmd}
                type="button"
                size="sm"
                variant="outline"
                className="h-7 text-xs font-mono"
                disabled={isRunningCommand}
                onClick={() => void execute(cmd)}
              >
                {cmd}
              </Button>
            ))}
          </div>

          <form onSubmit={handleSubmit} className="flex gap-2">
            <Input
              className="font-mono text-sm"
              placeholder="Type a command, e.g. START BHARTIARTL or STATUS ALL"
              value={commandInput}
              onChange={(e) => setCommandInput(e.target.value)}
              disabled={isRunningCommand}
              autoComplete="off"
            />
            <Button type="submit" disabled={isRunningCommand || !commandInput.trim()}>
              {isRunningCommand ? (
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              ) : (
                <Send className="mr-2 h-4 w-4" />
              )}
              Run
            </Button>
          </form>

          <div className="flex-1 min-h-[260px] max-h-[440px] overflow-y-auto rounded-md border bg-muted/30 p-3 space-y-3 font-mono text-xs">
            {history.length === 0 ? (
              <p className="text-muted-foreground">
                No commands run in this session yet. Click a quick command above or enter one to
                interact with the engine.
              </p>
            ) : (
              history.map((item) => (
                <div key={item.id} className="space-y-1 border-b pb-3 last:border-b-0 last:pb-0">
                  <div className="flex items-center justify-between text-foreground font-semibold">
                    <span>&gt; {item.command}</span>
                    <span className="text-[11px] font-normal text-muted-foreground">
                      {item.timestamp}
                    </span>
                  </div>
                  <pre className="whitespace-pre-wrap break-words text-muted-foreground leading-5">
                    {item.reply}
                  </pre>
                </div>
              ))
            )}
          </div>
        </CardContent>
      </Card>

      {/* Engine Configuration Summary */}
      <Card className="lg:col-span-5">
        <CardHeader>
          <CardTitle className="text-base flex items-center gap-2">
            <Settings2 className="h-4 w-4" />
            Active Engine Configuration
          </CardTitle>
          <CardDescription>
            Read-only snapshot from the connected Trading Engine settings.yaml.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 text-sm">
          {!config ? (
            <p className="text-muted-foreground text-sm">Configuration not loaded yet.</p>
          ) : (
            <>
              <div className="grid grid-cols-2 gap-2 text-xs">
                <div className="rounded-md border p-2.5">
                  <div className="text-muted-foreground">Execution Mode</div>
                  <div className="font-medium mt-0.5">{formatModeLabel(config.mode)}</div>
                </div>
                <div className="rounded-md border p-2.5">
                  <div className="text-muted-foreground">Default Exchange / CNC TF</div>
                  <div className="font-medium mt-0.5">
                    {config.exchange} / {config.default_cnc_interval}
                  </div>
                </div>
              </div>

              <div className="space-y-1.5">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  Market Schedule (IST)
                </h4>
                <div className="grid grid-cols-2 gap-y-1 text-xs rounded-md bg-muted/40 p-2.5">
                  <span className="text-muted-foreground">Active Window</span>
                  <span className="font-mono text-right">
                    {config.session.active_start} - {config.session.active_end}
                  </span>
                  <span className="text-muted-foreground">Cash Order Window</span>
                  <span className="font-mono text-right">
                    {config.session.order_start} - {config.session.order_end}
                  </span>
                  <span className="text-muted-foreground">MIS Entry Window</span>
                  <span className="font-mono text-right">
                    {config.session.intraday_entry_start} - {config.session.intraday_entry_cutoff}
                  </span>
                  <span className="text-muted-foreground">MIS Auto Square-Off</span>
                  <span className="font-mono text-right">{config.session.intraday_square_off}</span>
                  <span className="text-muted-foreground">Morning Token Check</span>
                  <span className="font-mono text-right">{config.session.token_check_time}</span>
                </div>
              </div>

              <div className="space-y-1.5">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  Risk Limits
                </h4>
                <div className="grid grid-cols-2 gap-y-1 text-xs rounded-md bg-muted/40 p-2.5">
                  <span className="text-muted-foreground">Max Daily Loss</span>
                  <span className="font-mono text-right">
                    {formatInr(config.risk.max_daily_loss)}
                  </span>
                  <span className="text-muted-foreground">Max Loss / Trade</span>
                  <span className="font-mono text-right">
                    {formatInr(config.risk.max_loss_per_trade)}
                  </span>
                  <span className="text-muted-foreground">Max Concurrent Positions</span>
                  <span className="font-mono text-right">
                    {config.risk.max_concurrent_positions}
                  </span>
                  <span className="text-muted-foreground">Max Trades / Day</span>
                  <span className="font-mono text-right">{config.risk.max_trades_per_day}</span>
                  <span className="text-muted-foreground">Cooldown</span>
                  <span className="font-mono text-right">{config.risk.cooldown_seconds}s</span>
                </div>
              </div>

              {intervalEntries.length > 0 && (
                <div className="space-y-1.5">
                  <h4 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                    Calibrated CNC Intervals
                  </h4>
                  <div className="flex flex-wrap gap-1.5">
                    {intervalEntries.map(([sym, tf]) => (
                      <Badge key={sym} variant="outline" className="font-mono text-[11px]">
                        {sym}: {tf}
                      </Badge>
                    ))}
                  </div>
                </div>
              )}
            </>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
