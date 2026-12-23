import {
  Check,
  FlaskConical,
  Loader2,
  Newspaper,
  Plus,
  Radar,
  Trash2,
  TrendingDown,
  TrendingUp,
  X,
} from 'lucide-react'
import { useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { EmptyState } from '@/components/ui/empty-state'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import type {
  CatalystItem,
  EngineBias,
  EngineStrategy,
  StrategyCatalogItem,
  TradingEnginePendingResponse,
  TradingEngineWatchlistResponse,
  WatchlistEntry,
} from '@/types/trading-engine'
import { showToast } from '@/utils/toast'

interface ScannerWatchlistPanelProps {
  watchlist?: TradingEngineWatchlistResponse
  pending?: TradingEnginePendingResponse
  strategies?: StrategyCatalogItem[]
  isLoading: boolean
  busyKey: string | null
  onRunScanner: (demo: boolean) => Promise<void>
  onApproveAll: () => Promise<void>
  onRejectAll: () => Promise<void>
  onApproveCatalyst: (symbol: string, bias: EngineBias, category?: string) => Promise<void>
  onIgnoreCatalyst: (symbol: string) => Promise<void>
  onAddWatchlist: (payload: {
    symbol: string
    strategy: EngineStrategy
    product: 'CNC' | 'MIS'
    interval: string | null
  }) => Promise<void>
  onRemoveWatchlist: (symbol: string) => Promise<void>
}

function normalizeEntries(raw: Array<WatchlistEntry | string> | undefined): WatchlistEntry[] {
  if (!raw) return []
  return raw.map((item) => (typeof item === 'string' ? { symbol: item } : item))
}

export function ScannerWatchlistPanel({
  watchlist,
  pending,
  strategies,
  isLoading,
  busyKey,
  onRunScanner,
  onApproveAll,
  onRejectAll,
  onApproveCatalyst,
  onIgnoreCatalyst,
  onAddWatchlist,
  onRemoveWatchlist,
}: ScannerWatchlistPanelProps) {
  const [newSymbol, setNewSymbol] = useState('')
  const [newStrategy, setNewStrategy] = useState<EngineStrategy>('ema_crossover')
  const [newProduct, setNewProduct] = useState<'CNC' | 'MIS'>('CNC')
  const [newInterval, setNewInterval] = useState<string>('AUTO')

  const coreEntries = normalizeEntries(watchlist?.watchlist.core_stocks)
  const newsEntries = normalizeEntries(watchlist?.watchlist.news_stocks)
  const newsDetails = watchlist?.watchlist.news_details || []

  const pendingCards: CatalystItem[] =
    pending?.pending_details && pending.pending_details.length > 0
      ? pending.pending_details
      : (pending?.pending_symbols || []).map((sym) => ({ symbol: sym }))

  const handleAddCore = async (e: React.FormEvent) => {
    e.preventDefault()
    const sym = newSymbol.trim().toUpperCase()
    if (!sym) {
      showToast.error('Enter an NSE symbol to add to the core watchlist.')
      return
    }
    const effectiveProduct: 'CNC' | 'MIS' = newStrategy === 'swing_momentum' ? 'CNC' : newProduct
    if (effectiveProduct === 'MIS' && !['5m', '15m', '30m'].includes(newInterval)) {
      showToast.error('Choose 5m, 15m, or 30m interval for MIS monitoring.')
      return
    }
    await onAddWatchlist({
      symbol: sym,
      strategy: newStrategy,
      product: effectiveProduct,
      interval: newInterval === 'AUTO' ? null : newInterval,
    })
    setNewSymbol('')
  }

  return (
    <div className="space-y-6">
      {/* Catalyst Scanner Controls & Pending Queue */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <CardTitle className="text-base flex items-center gap-2">
                <Radar className="h-4 w-4" />
                Pre-Market & Intraday Catalyst Scanner
              </CardTitle>
              <CardDescription className="mt-1">
                Scans NSE and BSE filings for order wins, government tenders, buybacks and
                regulatory catalysts. Approved stocks start as {pending?.approved_product || 'MIS'}{' '}
                {pending?.approved_interval || '15m'} tasks.
              </CardDescription>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                onClick={() => void onRunScanner(false)}
                disabled={busyKey !== null}
              >
                {busyKey === 'scan-live' ? (
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                ) : (
                  <Radar className="mr-2 h-4 w-4" />
                )}
                Scan NSE/BSE Now
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void onRunScanner(true)}
                disabled={busyKey !== null}
              >
                {busyKey === 'scan-demo' ? (
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                ) : (
                  <FlaskConical className="mr-2 h-4 w-4" />
                )}
                Demo Scan
              </Button>
              {pendingCards.length > 0 && (
                <>
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => void onApproveAll()}
                    disabled={busyKey !== null}
                  >
                    {busyKey === 'approve-all' ? (
                      <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                    ) : (
                      <Check className="mr-2 h-4 w-4" />
                    )}
                    Approve All ({pendingCards.length})
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => void onRejectAll()}
                    disabled={busyKey !== null}
                  >
                    <X className="mr-1 h-4 w-4" />
                    Skip All
                  </Button>
                </>
              )}
            </div>
          </div>
        </CardHeader>
        <CardContent>
          {isLoading ? (
            <div className="h-24 rounded-md bg-muted animate-pulse" />
          ) : pendingCards.length === 0 ? (
            <EmptyState
              icon={Newspaper}
              title="No pending catalysts awaiting review"
              description="Run a scan to check recent NSE and BSE filings, or use Demo Scan outside market hours."
            />
          ) : (
            <div className="grid gap-3 md:grid-cols-2">
              {pendingCards.map((item) => {
                const isBearish = item.direction?.toUpperCase() === 'BEARISH'
                const dealCr = item.deal_value_cr ?? 0
                return (
                  <div
                    key={item.symbol}
                    className="rounded-lg border p-3.5 flex flex-col justify-between gap-3"
                  >
                    <div className="space-y-1.5">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="font-semibold">{item.symbol}</span>
                          {item.category && (
                            <Badge variant="outline" className="text-[11px]">
                              {item.category}
                            </Badge>
                          )}
                          {item.direction && (
                            <Badge
                              variant={isBearish ? 'destructive' : 'default'}
                              className="text-[11px]"
                            >
                              {item.direction}
                            </Badge>
                          )}
                          {item.is_fno && (
                            <Badge variant="secondary" className="text-[11px]">
                              F&O
                            </Badge>
                          )}
                        </div>
                        {dealCr > 0 && (
                          <span className="text-xs font-mono font-medium">
                            ₹{dealCr.toLocaleString('en-IN')} Cr
                          </span>
                        )}
                      </div>
                      {item.company_name && (
                        <p className="text-xs text-muted-foreground">{item.company_name}</p>
                      )}
                      {item.headline && <p className="text-xs leading-5">{item.headline}</p>}
                      {(item.source || item.timestamp) && (
                        <p className="text-[11px] text-muted-foreground">
                          {[item.source, item.timestamp].filter(Boolean).join(' | ')}
                        </p>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-2 pt-1 border-t">
                      <Button
                        size="sm"
                        variant={isBearish ? 'outline' : 'default'}
                        disabled={busyKey !== null}
                        onClick={() => void onApproveCatalyst(item.symbol, 'LONG', item.category)}
                      >
                        <TrendingUp className="mr-1.5 h-3.5 w-3.5" />
                        Approve Long
                      </Button>
                      <Button
                        size="sm"
                        variant={isBearish ? 'destructive' : 'outline'}
                        disabled={busyKey !== null}
                        onClick={() => void onApproveCatalyst(item.symbol, 'SHORT', item.category)}
                      >
                        <TrendingDown className="mr-1.5 h-3.5 w-3.5" />
                        Approve Short
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={busyKey !== null}
                        onClick={() => void onIgnoreCatalyst(item.symbol)}
                      >
                        Ignore
                      </Button>
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </CardContent>
      </Card>

      {/* Dynamic Watchlist: Core + Approved News */}
      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="text-base">Core Watchlist ({coreEntries.length})</CardTitle>
            <CardDescription>
              Permanent symbols persisted in watchlist.json. Adding a symbol also starts monitoring.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <form onSubmit={handleAddCore} className="grid grid-cols-1 sm:grid-cols-12 gap-2">
              <Input
                className="sm:col-span-4"
                placeholder="Symbol (e.g. TCS)"
                value={newSymbol}
                onChange={(e) => setNewSymbol(e.target.value.toUpperCase())}
                autoComplete="off"
              />
              <Select
                value={newStrategy}
                onValueChange={(v) => {
                  const next = v as EngineStrategy
                  setNewStrategy(next)
                  if (next === 'swing_momentum') {
                    setNewProduct('CNC')
                    setNewInterval('AUTO')
                  }
                }}
              >
                <SelectTrigger className="sm:col-span-3">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {(strategies && strategies.length > 0
                    ? strategies.filter((s) => s.supports_tasks && s.valid)
                    : [
                        { key: 'ema_crossover', label: 'EMA 9/21' },
                        { key: 'swing_momentum', label: 'Swing' },
                      ]
                  ).map((s) => (
                    <SelectItem key={s.key} value={s.key}>
                      {s.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Select
                value={newStrategy === 'swing_momentum' ? 'CNC' : newProduct}
                disabled={newStrategy === 'swing_momentum'}
                onValueChange={(v) => {
                  const next = v as 'CNC' | 'MIS'
                  setNewProduct(next)
                  if (next === 'MIS' && newInterval === 'AUTO') setNewInterval('15m')
                }}
              >
                <SelectTrigger className="sm:col-span-2">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="CNC">CNC</SelectItem>
                  <SelectItem value="MIS">MIS</SelectItem>
                </SelectContent>
              </Select>
              <Button
                type="submit"
                size="sm"
                className="sm:col-span-3 h-9"
                disabled={busyKey !== null}
              >
                {busyKey === 'wl-add' ? (
                  <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                ) : (
                  <Plus className="mr-1.5 h-4 w-4" />
                )}
                Add & Start
              </Button>
            </form>

            {coreEntries.length === 0 ? (
              <p className="text-sm text-muted-foreground py-4 text-center">
                No core symbols configured yet.
              </p>
            ) : (
              <div className="flex flex-wrap gap-2">
                {coreEntries.map((entry) => (
                  <div
                    key={entry.symbol}
                    className="inline-flex items-center gap-2 rounded-md border px-2.5 py-1.5 text-sm"
                  >
                    <span className="font-medium">{entry.symbol}</span>
                    {entry.bias && (
                      <Badge variant="secondary" className="text-[10px]">
                        {entry.bias}
                      </Badge>
                    )}
                    <button
                      type="button"
                      aria-label={`Remove ${entry.symbol} from watchlist`}
                      className="text-muted-foreground hover:text-destructive transition-colors"
                      disabled={busyKey !== null}
                      onClick={() => void onRemoveWatchlist(entry.symbol)}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-base">
              Today&apos;s Approved News Stocks ({newsEntries.length})
            </CardTitle>
            <CardDescription>
              Temporary intraday catalyst stocks automatically cleared after the 15:35 IST reset.
            </CardDescription>
          </CardHeader>
          <CardContent>
            {newsEntries.length === 0 ? (
              <p className="text-sm text-muted-foreground py-8 text-center">
                No approved news stocks for today&apos;s session.
              </p>
            ) : (
              <div className="space-y-2.5">
                {newsEntries.map((entry) => {
                  const detail = newsDetails.find(
                    (d) => d.symbol.toUpperCase() === entry.symbol.toUpperCase()
                  )
                  return (
                    <div
                      key={entry.symbol}
                      className="flex items-start justify-between gap-2 rounded-md border p-2.5"
                    >
                      <div className="space-y-1">
                        <div className="flex items-center gap-2">
                          <span className="font-medium text-sm">{entry.symbol}</span>
                          {entry.bias && (
                            <Badge variant="outline" className="text-[11px]">
                              {entry.bias}
                            </Badge>
                          )}
                          {detail?.category && (
                            <Badge variant="secondary" className="text-[11px]">
                              {detail.category}
                            </Badge>
                          )}
                        </div>
                        {detail?.headline && (
                          <p className="text-xs text-muted-foreground">{detail.headline}</p>
                        )}
                      </div>
                      <Button
                        size="icon"
                        variant="ghost"
                        className="h-7 w-7 shrink-0 text-muted-foreground hover:text-destructive"
                        aria-label={`Remove ${entry.symbol} from news watchlist`}
                        disabled={busyKey !== null}
                        onClick={() => void onRemoveWatchlist(entry.symbol)}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  )
                })}
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  )
}
